"""Offline regression tests. All host operations use synthetic snapshots or stubs."""

import copy
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check
import host_us1 as host
import smoke


class ReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = check.render()

    def setUp(self):
        self.docs = copy.deepcopy(type(self).docs)
        self.spec = {(d["kind"], d["metadata"]["name"]): d["spec"] for d in self.docs}
        self.app = self.spec["Deployment", "prod-app-a"]
        self.pod = self.app["template"]["spec"]
        self.container = self.pod["containers"][0]
        self.env = {e["name"]: e for e in self.container["env"]}
        self.a = self.spec["NetworkPolicy", "dual-app-a"]
        self.b = self.spec["NetworkPolicy", "dual-app-b-from-us1"]

    def rejected(self, reason=""):
        with self.assertRaisesRegex(ValueError, reason or "."):
            check.validate(self.docs)

    def test_release(self):
        check.verify_files()
        check.validate_templates()
        check.validate(self.docs)
        self.assertEqual(len(self.docs), 8)

    def test_duplicate_yaml(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            check.read_docs("spec: {replicas: 1, replicas: 0}")

    def test_lab_references(self):
        for value in ("sub2api-2a", "p2a", "mock", "fixture", "discard", "admin@lab",
                      "http://other:9000", "2a"):
            with self.subTest(value=value):
                self.env["DATABASE_HOST"]["value"] = value
                self.rejected("test resource")

    def test_extra_resource(self):
        self.docs.append(self.docs[-1])
        self.rejected("resources")

    def test_us2_selector(self):
        self.pod["nodeSelector"]["sub2api.io/site"] = "us2"
        self.rejected("placement")

    def test_rolling_update(self):
        self.app["strategy"]["type"] = "RollingUpdate"
        self.rejected("Recreate")

    def test_replica(self):
        self.app["replicas"] = 1
        self.rejected("parked")

    def test_memory(self):
        self.container["resources"]["limits"]["memory"] = "1025Mi"
        self.rejected("memory")

    def test_app_a_pool(self):
        self.env["DATABASE_MAX_OPEN_CONNS"]["value"] = "26"
        self.rejected("MAX_OPEN")

    def test_redis_min_idle_conns(self):
        self.env["REDIS_MIN_IDLE_CONNS"]["value"] = "33"
        self.rejected("REDIS_MIN_IDLE_CONNS exceeds REDIS_POOL_SIZE")
        self.env["REDIS_MIN_IDLE_CONNS"]["value"] = "3"
        self.rejected("REDIS_MIN_IDLE_CONNS")
        self.container["env"] = [e for e in self.container["env"]
                                 if e["name"] != "REDIS_MIN_IDLE_CONNS"]
        self.rejected("REDIS pool")

    def test_combined_pool(self):
        for key, value in (("appBMaxOpenConns", 31), ("pgReservedConns", 46)):
            with patch.dict(check.LOCK["budgets"], {key: value}):
                self.rejected("PG pool")

    def test_secret(self):
        self.env["JWT_SECRET"]["valueFrom"]["secretKeyRef"]["name"] = "foreign"
        self.rejected("secret")

    def test_private_host(self):
        self.env["SECURITY_URL_ALLOWLIST_ALLOW_PRIVATE_HOSTS"]["value"] = "true"
        self.rejected("ALLOW_PRIVATE")

    def test_unsafe_image(self):
        self.container["imagePullPolicy"] = "Always"
        self.rejected("image")

    def test_privileged(self):
        self.container["securityContext"]["capabilities"]["add"] = ["NET_ADMIN"]
        self.rejected("restricted")

    def test_pv_affinity(self):
        pv = self.spec["PersistentVolume", "prod-us1-app"]
        pv["nodeAffinity"]["required"]["nodeSelectorTerms"].append({})
        self.rejected("storage")

    def test_pvc_rebind(self):
        self.spec["PersistentVolumeClaim", "prod-app-a"]["volumeName"] = "prod-us2-app"
        self.rejected("storage")

    def test_world_ingress(self):
        self.a["ingress"][0]["from"][0]["ipBlock"]["cidr"] = "0.0.0.0/0"
        self.rejected("ingress")

    def test_metrics_a(self):
        self.a["ingress"][1]["from"].append({"ipBlock": {"cidr": "10.88.0.1/32"}})
        self.rejected("metrics")

    def test_us2_flannel_ingress(self):
        self.a["ingress"][0]["from"] = [
            s for s in self.a["ingress"][0]["from"]
            if s["ipBlock"]["cidr"] != "10.42.0.0/32"
        ]
        self.rejected("edge or metrics exposure")

    def test_metrics_b(self):
        self.b["ingress"][0]["ports"].append({"protocol": "TCP", "port": 9091})
        self.rejected("metrics")

    def test_private_egress(self):
        self.a["egress"][-1]["to"][0]["ipBlock"]["except"].remove("10.0.0.0/8")
        self.rejected("egress")

    def test_structural_drift(self):
        self.spec["Service", "prod-app-a"]["type"] = "NodePort"
        self.rejected("reviewed release")

    def test_alternate_subnet(self):
        docs = check.render(17)
        self.assertNotEqual(check.fingerprint(self.docs), check.fingerprint(docs))
        with self.assertRaisesRegex(ValueError, "exposure"):
            check.validate(docs)
        docs[0]["spec"]["ingress"][0]["ports"][0]["port"] = 8080
        with self.assertRaisesRegex(ValueError, "reviewed release"):
            check.validate(docs, 17)

    def test_helm_guards(self):
        for release, namespace, extra in (
            ("other", check.NS, []),
            (check.RELEASE, "default", []),
            (check.RELEASE, check.NS, ["--set", "replicas=1"]),
            (check.RELEASE, check.NS, ["--set", "images.app=mock"]),
            (check.RELEASE, check.NS, ["--set", "us2EdgeCidrs={10.88.0.1/32,10.42.0.1/32}"]),
            *((check.RELEASE, check.NS, ["--set", "us1EdgeCidrs={" + cidrs + "}"])
              for cidrs in (
                  "0.0.0.0/0", "10.88.0.1/32,10.42.0.0/32,10.42.0.1/32",
                  "10.88.0.1/32,10.42.2.0/32,10.42.3.1/32",
                  "10.88.0.1/32,10.42.2.0/24,10.42.2.1/32",
                  "10.88.0.1/32,10.42.256.0/32,10.42.256.1/32",
                  "10.88.0.1/32,10.42.1.0/32,10.42.1.1/32,10.88.0.3/32",
              )),
        ):
            with self.subTest(release=release, namespace=namespace, extra=extra):
                result = subprocess.run(
                    ["helm", "template", release, str(check.HERE / "chart"),
                     "-n", namespace, "--kube-version", "1.36.7", *extra],
                    capture_output=True, env=dict(os.environ, KUBECONFIG=os.devnull),
                    timeout=30,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)


class PackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "dual"
        shutil.copytree(check.HERE, self.root, symlinks=True)
        self.enterContext(patch.object(check, "HERE", self.root))

    def change(self, name, old, new):
        path = self.root / "templates" / name
        original = path.read_text()
        self.assertIn(old, original)
        try:
            path.write_text(original.replace(old, new))
            with self.assertRaises(ValueError):
                check.validate_templates()
        finally:
            path.write_text(original)

    def test_standalone(self):
        check.verify_files()
        check.validate_templates()
        check.render()

    def test_private_files(self):
        for name in check.FORBIDDEN:
            with self.subTest(name=name):
                path = self.root / "templates" / name
                path.touch()
                with self.assertRaisesRegex(ValueError, "private"):
                    check.verify_files()
                path.unlink()

    def test_symlink(self):
        (self.root / "alias").symlink_to("missing")
        with self.assertRaisesRegex(ValueError, "symlink"):
            check.verify_files()

    def test_checksum(self):
        (self.root / "README.md").write_text("changed")
        with self.assertRaisesRegex(ValueError, "drift"):
            check.verify_files()

    def test_transport_parity(self):
        prod = self.root.parent / "k3s-prod"
        prod.mkdir()
        (prod / "transport.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "US2 transport"):
            check.verify_files()

    def test_peer_probe(self):
        for site, local, peer in (("us1", "A", "B"), ("us2", "B", "A")):
            self.change(site + "-caddy-prod.Caddyfile.tmpl",
                        "@probe {$APP_" + local + "_UPSTREAM}",
                        "@probe {$APP_" + local + "_UPSTREAM} {$APP_" + peer + "_UPSTREAM}")

    def test_probe_auth(self):
        for fragment in ("X-Probe-Token", '{http.request.orig_uri} == "/readyz"',
                         "method GET", "respond 404"):
            self.change("us1-caddy-prod.Caddyfile.tmpl", fragment, "")

    def test_retries(self):
        for name in check.CADDY:
            self.change(name + ".Caddyfile.tmpl", "lb_retries 0", "lb_retries 1")

    def test_staging_ports(self):
        for port in (":443", ":80"):
            self.change("us1-caddy-staging.Caddyfile.tmpl", ":18443", port)

    def test_caddy_loop(self):
        self.change("us2-caddy-prod.Caddyfile.tmpl", "{$APP_A_UPSTREAM}",
                    "https://us1.xiaohust.dpdns.org:443")

    def test_drill_bind(self):
        self.change("drill-failover.Caddyfile.tmpl", "bind {$WG_BIND}", "bind {$PUBLIC_BIND}")

    def test_exporter(self):
        self.change("sub2api-prod-node-exporter.service", "10.88.0.1:9100", "0.0.0.0:9100")

    def test_public_access(self):
        for port in (9100, 10250, 8472, 8080, 9091):
            self.change("us1-network.nft.tmpl", "dport 443", f"dport {port}")

    def test_agent_identity(self):
        self.change("us1-k3s-agent-config.yaml", "site=us1", "site=us2")

    def test_wg_key_marker(self):
        self.change("us1-wg0.conf.tmpl", "{$US2_WG_PUBKEY}", "unexpected")

    def test_metrics_target(self):
        self.change("us2-prometheus-dual.yml.tmpl", "APP_A_METRICS", "APP_B_METRICS")

    def test_probe_ast(self):
        proxy = {"handler": "reverse_proxy", "load_balancing": {},
                 "headers": {"request": {"delete": ["X-Probe-Token"]}},
                 "upstreams": [{"dial": "local"}, {"dial": "peer"}]}
        with self.assertRaisesRegex(ValueError, "upstreams"):
            smoke.validate_proxy(proxy, ["local"])
        proxy["upstreams"].pop()
        proxy["load_balancing"]["retries"] = 1
        with self.assertRaisesRegex(ValueError, "replay"):
            smoke.validate_proxy(proxy, ["local"])


class ImportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.archive = root / "app.tar"
        self.archive.write_bytes(b"synthetic")
        pin = json.loads((host.HERE / "transport.json").read_text())
        pin["archive"] = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        (root / "transport.json").write_text(json.dumps(pin))
        self.ref = pin["ref"]
        self.status = {"status": {"repoTags": [self.ref], "id": pin["config"]}}
        self.enterContext(patch.object(host, "HERE", root))
        self.query = self.enterContext(patch.object(host, "query"))
        self.run = self.enterContext(patch.object(host.subprocess, "run"))

    def test_import(self):
        self.query.side_effect = ["", json.dumps(self.status)]
        host.import_image(self.archive)
        self.run.assert_called_once_with(
            [host.K3S, "ctr", "images", "import", "--platform", "linux/amd64", str(self.archive)],
            check=True, timeout=300,
        )
        self.query.assert_called_with(host.K3S, "crictl", "inspecti", "-o", "json", self.ref)

    def test_cached(self):
        self.query.side_effect = [self.ref, json.dumps(self.status)]
        host.import_image(self.archive)
        self.run.assert_not_called()

    def test_archive_changed(self):
        self.archive.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "transfer"):
            host.import_image(self.archive)
        self.query.assert_not_called()
        self.run.assert_not_called()

    def test_cri_changed(self):
        self.status["status"]["id"] = "other"
        self.query.side_effect = [self.ref, json.dumps(self.status)]
        with self.assertRaisesRegex(ValueError, "CRI"):
            host.import_image(self.archive)
        self.run.assert_not_called()


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.services = dict.fromkeys(host.STOPPED, "exited")
        self.services["sub2api-caddy"] = "running"
        paths = ["/opt/sub2api/" + name for name in host.LEGACY] + [host.APP]
        self.volumes = {
            path: dict(is_dir=True, is_symlink=False, realpath=path, dev=1, ino=i, untouched=True)
            for i, path in enumerate(paths, 1)
        }
        self.sample = dict(direction="us1->us2", total_bytes=33554432, duration_sec=900,
                           us2_new_5xx=0, us2_p95_ratio=1, us2_mem_avail_mib=1400,
                           us1_mem_avail_mib=800, hash_match=True, timeouts=0)

    def test_archive(self):
        self.assertTrue(host.verify_old_compose_archive(self.services, self.volumes))

    def test_running_pg(self):
        self.services["postgres"] = "running"
        with self.assertRaisesRegex(ValueError, "postgres"):
            host.verify_old_compose_archive(self.services, self.volumes)

    def test_legacy_caddy_required(self):
        self.services["sub2api-caddy"] = "stopped"
        with self.assertRaisesRegex(ValueError, "forwarder"):
            host.verify_old_compose_archive(self.services, self.volumes)

    def test_volume_evidence(self):
        for field, value in (("is_symlink", True), ("realpath", host.APP),
                             ("is_dir", False), ("untouched", False)):
            with patch.dict(self.volumes["/opt/sub2api/data"], {field: value}):
                with self.assertRaises(ValueError):
                    host.verify_old_compose_archive(self.services, self.volumes)

    def test_inode_overlap(self):
        self.volumes[host.APP]["ino"] = 1
        with self.assertRaisesRegex(ValueError, "inode"):
            host.verify_old_compose_archive(self.services, self.volumes)

    def test_link_caps_inclusive(self):
        for direction in ("us1->us2", "us2->us1"):
            self.sample["direction"] = direction
            self.assertEqual(host.check_link_budget(**self.sample), (True, []))

    def test_link_stop_conditions(self):
        for key, value in (("total_bytes", 33554433), ("duration_sec", 900.01),
                           ("us2_new_5xx", 1), ("us2_p95_ratio", 1.51),
                           ("us2_mem_avail_mib", 767), ("us1_mem_avail_mib", 383),
                           ("hash_match", False), ("timeouts", 1), ("direction", "other"),
                           ("duration_sec", float("nan")), ("total_bytes", -1)):
            with self.subTest(key=key):
                ok, reasons = host.check_link_budget(**(self.sample | {key: value}))
                self.assertFalse(ok)
                self.assertTrue(reasons)


class DrillTests(unittest.TestCase):
    def setUp(self):
        def request(ts, node, key=None):
            return dict(ts=ts, type="request", id=key or str(ts), node=node, ok=bool(node))

        self.events = [
            dict(ts=1, type="revoke"), request(2, "peer"), request(3, None),
            request(4, "peer"), request(5, "peer", "4"), request(6, "peer"),
            request(7, "peer"), request(8, "peer"), request(9, "peer"),
            dict(ts=10, type="restore"), request(11, "local"), request(12, "peer"),
            request(13, "local"), request(14, "local"), request(15, "local"),
            dict(ts=16, type="billing", delta=0),
        ]

    def test_timing_and_counts(self):
        self.assertEqual(host.evaluate_failover_drill(self.events), {
            "peer_sec": 7, "local_sec": 5, "failures": 1, "duplicates": 1, "billing_delta": 0,
        })

    def test_billing_delta(self):
        self.events[-1]["delta"] = 0.00000001
        with self.assertRaisesRegex(ValueError, "billing"):
            host.evaluate_failover_drill(self.events)

    def test_missing_evidence(self):
        for events in (self.events[:-1], self.events[:6] + self.events[9:],
                       self.events[:-2] + self.events[-1:]):
            with self.assertRaises(ValueError):
                host.evaluate_failover_drill(events)

    def test_unsorted(self):
        self.events[4]["ts"] = 1
        with self.assertRaisesRegex(ValueError, "unordered"):
            host.evaluate_failover_drill(self.events)


if __name__ == "__main__":
    unittest.main()
