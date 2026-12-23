"""Offline production rollout simulations with real ledger, archive, gates and CLI."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote_plus

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import check
from test_build_distribute import Offline, REF, TAG, SimulatedNodes
from k3s_ops import cleanup, cli, distribute, ledger, release
from k3s_ops.cleanup import AuditReport
from k3s_ops.config import ViewConfig, atomic_write_0600, ensure_ops_dirs
from k3s_ops.errors import AuditError, BuildError, ConfigIsolationError, DistributeError, ReleaseError

A, B = "prod-app-a", "prod-app-b"
OLD = ledger.LOCAL_REPO + ":older"
OLD_ID = "sha256:" + "c" * 64
SITES = {A: "us1", B: "us2"}
CREDENTIAL = "p" * 24
VIEW = ViewConfig()


def nft_table(addr):
    dest = ".".join(map(str, (10, 43, 0, 7)))
    return f"""table inet prod20261215t002706z {{
    chain localout {{
        type filter hook output priority filter; policy accept;
        ct original ip daddr {dest} tcp dport 8080 meta skuid != 1001 reject
        ip daddr {addr} tcp dport 8080 meta skuid != {{ 0, 1001 }} reject with icmp port-unreachable
        ct original ip daddr {dest} tcp dport 9091 meta skuid != 1002 reject
        ip daddr {addr} tcp dport 9091 meta skuid != {{ 0, 1002 }} reject with icmp port-unreachable
    }}
}}"""


def deployment(name):
    return {"metadata": {"name": name, "annotations": {"deployment.kubernetes.io/revision": "5"}},
            "spec": {"replicas": 1, "strategy": {"type": "Recreate"},
                     "template": {"spec": {"nodeSelector": {"sub2api.io/site": SITES[name]},
                                           "containers": [{"name": name, "image": OLD, "imagePullPolicy": "Never"}]}}}}


def pod(name, ref=OLD, config=OLD_ID, revision=5):
    suffix = "-pod" if name in SITES else ""
    return {"metadata": {"name": name + suffix, "uid": f"{name}-{revision}", "labels": {"app": name}},
            "spec": {"nodeName": SITES.get(name, "us2"), "containers": [{"image": ref}]},
            "status": {"phase": "Running", "podIP": f"10.42.0.{revision}",
                       "conditions": [{"type": "Ready", "status": "True"}],
                       "containerStatuses": [{"restartCount": 0, "name": name, "ready": True,
                                              "image": ref, "imageID": "containerd://" + config}]}}


def terminating(old, phase="Running"):
    return old | {
        "metadata": old["metadata"] | {"deletionTimestamp": "2026-12-17T08:34:36Z"},
        "status": {"phase": phase, "conditions": [{"type": "Ready", "status": "False"}],
                   "containerStatuses": [{"ready": False, "state": {"terminated": {"exitCode": 0}}}]},
    }


def pending(new):
    return new | {"status": {"phase": "Pending"}}


def exited(new, restarts=0):
    status = new["status"]
    container = status["containerStatuses"][0] | {
        "restartCount": restarts, "ready": False, "state": {"terminated": {"exitCode": 1}}}
    return new | {"status": status | {"conditions": [{"type": "Ready", "status": "False"}],
                                      "containerStatuses": [container]}}


class Cluster(SimulatedNodes):
    """Simulate Recreate snapshots, optionally retaining the stopped Pod during replacement."""

    def __init__(self, entry):
        super().__init__(entry)
        self.present.update(SITES.values())
        self.cached = set(SITES.values())
        self.deployments = {name: deployment(name) for name in SITES}
        self.pods = {name: pod(name) for name in (*SITES, "prod-pg-0", "prod-redis-0")}
        self.new_restarts = {}
        self.retiring_phase = None
        self.patches, self.pending = [], []
        self.failure = None
        self.probes = []
        self.pg_reads = self.acls = 0

    @property
    def fault_now(self):
        if self.failure and len(self.patches) == self.failure[0]:
            return self.failure[1]

    def get_deployment(self, name):
        return self.deployments[name]

    def patch_deployment(self, name, ref, action, revision):
        self.patches.append((name, ref, action))
        self.events.append(name)
        dep = self.deployments[name]
        dep["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = str(
            revision + (2 if self.fault_now == "revision" else 1))
        dep["spec"]["template"]["spec"]["containers"][0]["image"] = ref
        old = self.pods.pop(name)
        others = list(self.pods.values())
        new = pod(name, ref, OLD_ID if ref == OLD else self.entry["config_id"], revision + 1)
        if self.retiring_phase:
            retired = terminating(old, self.retiring_phase)
            self.pending = [[*others, retired], [*others, retired, pending(new)]]
            others.append(retired)
        else:
            self.pending = [[*others, old], others]
        self.pods[name] = new
        container = new["status"]["containerStatuses"][0]
        container["restartCount"] = self.new_restarts.get(name, 0)
        if container["restartCount"] == 1:
            self.pending.append([*others, exited(new)])
            container["state"] = {"running": {}}
        if self.retiring_phase:
            self.pending.append([new, *others])
        fault = self.fault_now
        if fault == "overlap":
            self.pending.insert(0, [*self.pods.values(), old])
        elif fault == "node":
            new["spec"]["nodeName"] = "elsewhere"
        elif fault == "image":
            container["imageID"] = OLD_ID
        elif fault == "timeout":
            container["ready"] = False
        elif fault in ("ErrImageNeverPull", "ImagePullBackOff", "CrashLoopBackOff"):
            new["status"]["phase"] = "Pending"
            container["state"] = {"waiting": {"reason": fault}}
        elif fault in ("prod-pg-0", "prod-redis-0"):
            self.pods[fault]["status"]["containerStatuses"][0]["restartCount"] += 1
        elif fault == "pg_uid":
            self.pods["prod-pg-0"]["metadata"]["uid"] += "new"

    def list_pods(self):
        return self.pending.pop(0) if self.pending else list(self.pods.values())

    def probe(self, host, credential):
        assert credential == CREDENTIAL
        site = host.split(".")[0]
        self.probes.append(site)
        self.events.append("probe-" + site)
        return 503 if self.fault_now == "probe-" + site else 200

    def run(self, node, script, **kwargs):
        if script.endswith("ctr images ls -q"):
            return "\n".join(([OLD] if node in self.cached else []) + ([REF] if node in self.present else []))
        if script.endswith("inspecti -o json " + OLD):
            return json.dumps({"status": {"id": OLD_ID, "repoTags": [OLD]}})
        if "ctr " in script or "crictl " in script or "app.tar" in script or "k3s-ops-img" in script:
            return super().run(node, script, **kwargs)
        assert node == "us2" and CREDENTIAL not in script
        fault = self.fault_now
        if "kubectl" in script:
            assert "exec -i prod-pg-0 -- psql -XwqAt -v ON_ERROR_STOP=1 -U postgres -d sub2api_prod" in script
            assert "BEGIN READ ONLY;" in script and "statement_timeout='5s'" in script
            assert "usage_billing_dedup" in script and "pg_stat_activity" in script and "COMMIT;" in script
            self.pg_reads += 1
            return {"billing": "27|26|3", "busy": "27|27|55"}.get(fault, "27|27|4")
        if script == "/usr/bin/python3 -IB /usr/local/lib/sub2api-prod/runtime/host_runtime.py ready prom":
            self.acls += 1
            self.events.append("acl")
            if fault == "runtime":
                raise DistributeError("SSH_REMOTE_FAILED", "failed")
            return ""
        if script == "/usr/sbin/nft list table inet prod20261215t002706z":
            self.events.append("nft")
            ip = self.pods[B]["status"]["podIP"]
            return nft_table(ip + "0" if fault == "nft" else ip)
        assert "curl -q --noproxy '*' -fsS" in script and "127.0.0.1:19090/api/v1/" in script
        if "/targets" in script:
            data = {"activeTargets": [{"health": "up"}] * 6 + [{"health": "down" if fault == "prom" else "up"}]}
        elif "/alerts" in script:
            data = {"alerts": [{"state": "firing" if fault == "alert" else "pending"}]}
        elif 'node_memory_MemAvailable_bytes{job="us1-host"}' in unquote_plus(script):
            data = {"result": [{"value": [1, str((383 if fault == "memory" else 384) * 2**20)]}]}
        else:
            assert "sum(increase(alertmanager_notifications_failed_total[5m])) or vector(0)" in unquote_plus(script)
            data = {"result": [{"value": [1, "1" if fault == "notify" else "0"]}]}
        return json.dumps({"status": "success", "data": data})


class ReleaseTests(Offline):
    def setUp(self):
        super().setUp()
        self.entry = self.builder.build(self.layout)
        atomic_write_0600(self.layout.ops_dir / "probe.token", CREDENTIAL.encode() + b"\n")
        atomic_write_0600(self.layout.state_file, b"{}")
        self.enterContext(patch.object(distribute, "validate_prod_ssh_config"))
        self.enterContext(patch.object(distribute, "validate_us1_ssh_config"))
        self.manager = Mock()
        self.manager.stop_tunnel.return_value = {"stopped": True}
        self.tunnel = Mock(reused=False, owned=True, pid=222)
        self.session = Mock(return_value=(self.tunnel, Mock(verified=True)))
        self.audit = Mock()
        self.audit.audit.return_value = AuditReport(True, (), {}, (), (), ())
        self.reset()

    def reset(self):
        self.cluster = Cluster(self.entry)
        self.now = 0

        def sleep(amount):
            self.now += amount

        self.engine = release.ReleaseOrchestrator(
            builder=self.builder, tunnel_mgr=self.manager, session_factory=self.session, ssh_runner=self.cluster,
            kube_factory=lambda layout, view: self.cluster, probe_checker=self.cluster.probe, auditor=self.audit,
            clock=lambda: self.now, sleeper=sleep, wait_timeout=2, prom_timeout=2, progress=Mock())

    def deploy(self):
        return self.engine.deploy(self.layout, skip_build=True)

    def test_deploy_rollback_and_archive_recovery(self):
        report = self.deploy()
        self.assertEqual(self.cluster.patches, [(A, REF, "deploy"), (B, REF, "deploy")])
        self.assertEqual(self.cluster.probes, ["us1", "us2", "us1"])
        self.assertEqual(self.cluster.pg_reads, 2)
        self.assertEqual([e for e in self.cluster.events if "/" not in e],
                         ["open", A, "probe-us1", B, "acl", "nft", "probe-us2", "probe-us1", "close"])
        self.session.assert_called_once()
        self.manager.stop_tunnel.assert_called_once_with(only_if_owned=True)
        self.assertFalse(self.layout.state_file.exists())
        self.assertFalse(report["tunnel_preserved"])
        self.assertTrue(report["audit"]["clean"])
        for key in ("stage1_us1", "stage2_us2"):
            stage = report[key]
            self.assertEqual((stage["max_pods_seen"], stage["max_running_seen"], stage["revision"]), (1, 1, 6))
            self.assertEqual(stage["prometheus"]["targets_up"], 7)
        self.assertEqual(self.layout.ledger_file.stat().st_mode & 0o777, 0o600)
        old = ledger.get_release(self.layout, ref=OLD)
        self.assertEqual(old["source"], "observed_baseline")
        self.assertTrue(old["deployed_verified"])
        self.assertIsNone(old["archive_path"])
        self.assertEqual(ledger.get_release(self.layout, ref=REF)["previous_verified_ref"], OLD)
        self.error(DistributeError, "RELEASE_MISSING", distribute._resolve, self.layout, None, "older")
        rollback = self.engine.rollback(self.layout)
        self.assertEqual(rollback["previous_verified_ref"], REF)
        self.assertEqual(self.cluster.patches[-2:], [(A, OLD, "rollback"), (B, OLD, "rollback")])
        self.assertEqual(self.cluster.acls, 2)
        self.assertEqual(self.cluster.pg_reads, 4)
        self.assertEqual(self.cluster.probes, ["us1", "us2", "us1"] * 2)
        self.cluster.present.remove("us1")
        self.engine.rollback(self.layout, to_tag=TAG)
        self.assertIn("us1/import", self.cluster.events)
        self.assertNotIn("us2/import", self.cluster.events)
        self.cluster.cached.remove("us2")
        self.error(ReleaseError, "ROLLBACK_TARGET_UNAVAILABLE", self.engine.rollback, self.layout)
        self.assertEqual(len(self.cluster.patches), 6)

    def test_deploy_and_rollback_during_terminating_pod_gc(self):
        for phase in ("Running", "Succeeded"):
            with self.subTest(phase=phase):
                self.cluster.retiring_phase = phase
                deployed = self.deploy()
                restored = self.engine.rollback(self.layout)
                self.assertEqual((deployed["target"], restored["target"]), (REF, OLD))
                for report in (deployed, restored):
                    for key in ("stage1_us1", "stage2_us2"):
                        stage = report[key]
                        self.assertEqual((stage["max_pods_seen"], stage["max_running_seen"]), (1, 1))

    def test_default_build_and_existing_built_baseline(self):
        old = self.builder.build(self.layout, tag="older")
        for name in SITES:
            self.cluster.pods[name] = pod(name, OLD, old["config_id"])
        with patch.object(self.builder, "build", return_value=self.entry) as build:
            self.engine.deploy(self.layout, tag=TAG, allow_dirty=True)
        build.assert_called_once_with(self.layout, tag=TAG, allow_dirty=True)
        saved = ledger.get_release(self.layout, ref=OLD)
        self.assertTrue(saved["deployed_verified"])
        self.assertEqual(saved["source"], "built")

    def test_baseline_gate_and_safety(self):
        for issue, expected in (("memory", "US1_MEMORY_LOW"), ("billing", "PG_BILLING_DELTA"),
                                ("busy", "PG_CONNECTIONS"), ("prom", "PROM_TARGETS_DOWN"),
                                ("alert", "FIRING_ALERTS"), ("notify", "NOTIFICATION_FAILURES")):
            with self.subTest(issue=issue):
                self.cluster.failure = (0, issue)
                self.error(ReleaseError, expected, self.deploy)
                self.assertFalse(self.cluster.patches)
                self.assertIsNone(ledger.get_release(self.layout, ref=OLD))
        for issue, code in (("strategy", "STRATEGY_NOT_RECREATE"), ("replicas", "UNEXPECTED_REPLICAS"),
                            ("selector", "NODE_SELECTOR_MISMATCH"), ("policy", "UNSAFE_CONTAINER"),
                            ("sidecar", "UNSAFE_CONTAINER")):
            with self.subTest(issue=issue):
                self.reset()
                spec = self.cluster.deployments[B]["spec"]
                template = spec["template"]["spec"]
                if issue == "strategy":
                    spec["strategy"]["type"] = "RollingUpdate"
                elif issue == "replicas":
                    spec["replicas"] = 2
                elif issue == "selector":
                    template["nodeSelector"].clear()
                elif issue == "policy":
                    template["containers"][0]["imagePullPolicy"] = "Always"
                else:
                    template["containers"].append({})
                self.error(ReleaseError, code, self.deploy)
                self.assertFalse(self.cluster.patches)

    def test_single_restart_during_network_policy_propagation(self):
        self.cluster.new_restarts = {A: 1, B: 1}
        deployed = self.deploy()
        restored = self.engine.rollback(self.layout)
        for report in (deployed, restored):
            for key, name in (("stage1_us1", A), ("stage2_us2", B)):
                self.assertEqual(report[key]["deployment"], name)
                self.assertEqual(report[key]["restarts"], 1)
            self.assertTrue(report["stage2_us2"]["acl_refreshed"])
        self.assertTrue(ledger.get_release(self.layout, ref=REF)["deployed_verified"])

    def test_excess_restarts_stop_before_stage_gates(self):
        for name in (A, B):
            for restarts in (2, 3):
                with self.subTest(deployment=name, restarts=restarts):
                    self.reset()
                    self.cluster.new_restarts[name] = restarts
                    self.error(ReleaseError, "POD_RESTART_EXCEEDED", self.deploy)
                    self.assertEqual([p[0] for p in self.cluster.patches], [A] if name == A else [A, B])
                    self.assertEqual(self.cluster.probes, [] if name == A else ["us1"])
                    self.assertEqual(self.cluster.acls, 0)
                    self.assertEqual(self.cluster.events[-2:], [name, "close"])
                    self.assertFalse(ledger.get_release(self.layout, ref=REF)["deployed_verified"])
                    self.assertEqual(self.audit.audit.call_count, self.session.call_count)

    def test_serial_fail_fast_and_cleanup(self):
        both = {"overlap": "COEXISTENCE_VIOLATION",
                "image": "POD_IMAGE_DRIFT", "revision": "REVISION_DRIFT", "node": "POD_NODE_MISMATCH",
                "ErrImageNeverPull": "POD_FAILED", "ImagePullBackOff": "POD_FAILED",
                "CrashLoopBackOff": "POD_FAILED", "timeout": "POD_TIMEOUT", "prom": "PROM_TARGETS_DOWN",
                "probe-us1": "PROBE_FAILED", "prod-pg-0": "DATA_POD_CHANGED", "pg_uid": "DATA_POD_CHANGED",
                "prod-redis-0": "DATA_POD_CHANGED", "alert": "FIRING_ALERTS", "notify": "NOTIFICATION_FAILURES"}
        second = {"nft": "US2_ACL_REFRESH_FAILED", "runtime": "US2_ACL_REFRESH_FAILED",
                  "billing": "PG_BILLING_DELTA", "busy": "PG_CONNECTIONS", "probe-us2": "PROBE_FAILED"}
        for stage, cases in [(1, both | {"memory": "US1_MEMORY_LOW"}), (2, both | second)]:
            for fault, code in cases.items():
                with self.subTest(stage=stage, failure=fault):
                    self.reset()
                    self.cluster.failure = (stage, fault)
                    self.error(ReleaseError, code, self.deploy)
                    self.assertEqual([p[0] for p in self.cluster.patches], [A, B][:stage])
                    self.assertEqual(self.cluster.events[-1], "close")
                    self.assertFalse(ledger.get_release(self.layout, ref=REF)["deployed_verified"])
                    self.assertEqual(self.audit.audit.call_count, self.session.call_count)
                    if stage == 1:
                        self.assertEqual(self.cluster.acls, 0)

    def test_partial_upgrade_can_roll_back(self):
        self.cluster.failure = (1, "memory")
        self.error(ReleaseError, "US1_MEMORY_LOW", self.deploy)
        self.cluster.failure = None
        self.error(ReleaseError, "BASELINE_SPLIT", self.deploy)
        self.assertEqual(self.cluster.patches, [(A, REF, "deploy")])
        self.assertFalse(ledger.get_release(self.layout, ref=REF)["deployed_verified"])
        report = self.engine.rollback(self.layout)
        self.assertEqual(report["target"], OLD)
        self.assertEqual(self.cluster.patches[1:], [(A, OLD, "rollback"), (B, OLD, "rollback")])
        self.assertTrue(report["stage2_us2"]["acl_refreshed"])
        self.assertTrue(report["audit"]["clean"])

    def test_skip_build_missing_release_or_archive_before_tunnel(self):
        archive = self.layout.releases_dir / TAG / "app.tar"
        archive.unlink()
        self.error(ConfigIsolationError, "PATH_INVALID", self.deploy)
        self.layout.ledger_file.unlink()
        self.error(DistributeError, "RELEASE_MISSING", self.deploy)
        self.session.assert_not_called()
        self.assertEqual(self.cluster.events, [])

    def test_reuse_and_failed_audit(self):
        self.tunnel.reused = True
        self.assertTrue(self.engine.deploy(self.layout, skip_build=True, respect_external_tunnel=True)["tunnel_preserved"])
        self.manager.stop_tunnel.assert_not_called()
        self.audit.audit.assert_called_once_with(allow_unowned_tunnel=True, unowned_tunnel_pids=(222,))
        self.assertTrue(self.layout.state_file.exists())
        self.audit.audit.return_value = AuditReport(False, (), {}, ("residue",), (), ())
        self.error(AuditError, "RESIDUE_DETECTED", self.engine.rollback, self.layout)
        self.manager.stop_tunnel.assert_not_called()
        self.assertEqual(self.cluster.events[-1], "close")

    def test_retry_only_transient_propagation(self):
        original = release.query_prometheus
        calls = []

        def recovering(ssh, view):
            calls.append(len(self.cluster.patches))
            report = original(ssh, view)
            if calls.count(1) == 1:
                report["targets_up"] = 6
            return report

        self.engine.probe = Mock(side_effect=[503, 200, 200, 200])
        with patch.object(release, "query_prometheus", side_effect=recovering):
            result = self.deploy()
        self.assertEqual(calls, [0, 1, 1, 2])
        self.assertEqual(self.engine.probe.call_count, 4)
        self.assertEqual(result["stage1_us1"]["prometheus"]["targets_up"], 7)

    def test_reject_unverified_and_drifted_targets(self):
        self.error(ReleaseError, "ROLLBACK_TARGET_UNAVAILABLE", self.engine.rollback, self.layout, to_tag=TAG)
        self.cluster.fault = "us1/id"
        self.error(DistributeError, "CRI_IMAGE_DRIFT", self.deploy)
        self.assertFalse(self.cluster.patches)
        self.assertEqual(self.cluster.events[-1], "close")
        self.assertFalse(ledger.get_release(self.layout, ref=REF)["deployed_verified"])

    def test_upgrade_observation_requires_same_config_and_verified_build(self):
        release._record_baseline(self.layout, OLD, self.entry["config_id"])
        built = self.entry | {"ref": OLD, "tag": "older", "archive_path": "older/app.tar"}
        self.error(BuildError, "LEDGER_INVALID", ledger.upsert_release, self.layout, built)
        built.update(deployed_verified=True, verified_at=built["built_at"])
        self.error(BuildError, "LEDGER_INVALID", ledger.upsert_release, self.layout, built | {"config_id": OLD_ID})
        ledger.upsert_release(self.layout, built)
        self.assertEqual(ledger.get_release(self.layout, ref=OLD), built)

    def test_invalid_ledger_fields(self):
        release._record_baseline(self.layout, OLD, OLD_ID)
        old = ledger.get_release(self.layout, ref=OLD)
        for change in ({"config_id": None}, {"commit": "xyz"}, {"archive_path": "other"},
                       {"size_bytes": -1}, {"manifest_id": "bad"}, {"app_version": ""}):
            self.error(BuildError, "LEDGER_INVALID", ledger.upsert_release, self.layout, old | change)
        for key in ("commit", "manifest_id", "archive_path", "archive_sha256", "size_bytes"):
            self.error(BuildError, "LEDGER_INVALID", ledger.upsert_release, self.layout,
                       self.entry | {key: 0 if key == "size_bytes" else None})


class BoundaryTests(Offline):
    def setUp(self):
        super().setUp()
        ensure_ops_dirs(self.layout)

    def test_first_exit_waits_but_cannot_take_traffic(self):
        new = exited(pod(A))
        self.assertIsNone(release._app_status(new, A, OLD))
        self.error(ReleaseError, "APP_NOT_READY", release._live_app, [new], A, OLD)
        self.error(ReleaseError, "POD_IMAGE_DRIFT", release._app_status, new, A, REF)
        new["spec"]["restartPolicy"] = "Always"
        new["status"]["conditions"][0]["status"] = "True"
        new["status"]["containerStatuses"][0]["ready"] = True
        self.error(ReleaseError, "APP_NOT_READY", release._live_app, [new], A, OLD)

    def test_second_exit_fails_before_another_restart(self):
        new = exited(pod(A), restarts=1)
        self.error(ReleaseError, "POD_FAILED", release._app_status, new, A, OLD)
        self.error(ReleaseError, "POD_FAILED", release._live_app, [new], A, OLD)

    def test_first_exit_requires_active_pod_with_always_policy(self):
        for section, key, value in (
            ("metadata", "deletionTimestamp", "2026-12-17T08:47:52Z"),
            ("spec", "restartPolicy", "Never"),
            ("spec", "restartPolicy", "OnFailure"),
            ("status", "phase", "Failed"),
            ("status", "phase", "Succeeded"),
        ):
            with self.subTest(key=key, value=value):
                new = exited(pod(A))
                new[section][key] = value
                self.error(ReleaseError, "POD_FAILED", release._app_status, new, A, OLD)

    def test_terminal_waiting_reasons_fail_before_first_restart(self):
        for reason in ("ErrImageNeverPull", "ErrImagePull", "ImagePullBackOff", "CrashLoopBackOff",
                       "CreateContainerConfigError", "CreateContainerError", "InvalidImageName"):
            with self.subTest(reason=reason):
                new = pod(A)
                new["status"]["containerStatuses"][0].update(ready=False, state={"waiting": {"reason": reason}})
                self.error(ReleaseError, "POD_FAILED", release._app_status, new, A, OLD)

    def test_retired_pod_is_never_selected(self):
        old = terminating(pod(A))
        new = pod(A, revision=6)
        self.assertEqual(release._app_pods([old], A), [])
        self.error(ReleaseError, "APP_NOT_READY", release._live_app, [old], A, OLD)
        for replacement in (pending(new), new):
            self.assertEqual(release._app_pods([old, replacement], A), [replacement])
        self.assertEqual(release._live_app([new, old], A, OLD).uid, new["metadata"]["uid"])

    def test_terminal_phase_can_confirm_retirement_without_container_statuses(self):
        for phase in ("Succeeded", "Failed"):
            with self.subTest(phase=phase):
                old = terminating(pod(A), phase)
                del old["status"]["containerStatuses"]
                self.assertEqual(release._app_pods([old], A), [])

    def test_terminating_pod_must_be_confirmed_stopped(self):
        old = terminating(pod(A))
        stopped = old["status"]["containerStatuses"][0]
        running = {"ready": False, "state": {"running": {}}}
        new = pod(A, revision=6)
        for change in (
            {"conditions": [{"type": "Ready", "status": "True"}]},
            {"containerStatuses": []},
            {"containerStatuses": [{"ready": False, "state": {"waiting": {}}}]},
            {"containerStatuses": [running]},
            {"containerStatuses": [stopped | {"ready": True}]},
            {"containerStatuses": [stopped, running]},
            {"containerStatuses": [{"ready": False, "state": {"running": {}, "terminated": {}}}]},
            {"phase": "Succeeded", "containerStatuses": [running]},
        ):
            for replacement in (pending(new), new):
                with self.subTest(change=change, phase=replacement["status"]["phase"]):
                    retiring = old | {"status": old["status"] | change}
                    self.error(ReleaseError, "COEXISTENCE_VIOLATION", release._app_pods, [retiring, replacement], A)

    def test_non_terminating_pods_always_count(self):
        old, new = pod(A), pod(A, revision=6)
        stopped = old | {"status": terminating(old, "Succeeded")["status"]}
        retired = terminating(pod(A, revision=4))
        for items in ([pending(old), pending(new)], [old, pending(new)], [stopped, new], [retired, old, new]):
            with self.subTest(phases=[p["status"]["phase"] for p in items]):
                self.error(ReleaseError, "COEXISTENCE_VIOLATION", release._app_pods, items, A)

    def test_token_permissions_encoding_and_length(self):
        path = self.layout.ops_dir / "probe.token"
        self.error(ConfigIsolationError, "PROBE_TOKEN_INVALID", release.load_probe_token, self.layout)
        for raw in (b"", b"x" * 15, b"x" * 257, b"x" * 16 + b" ", b"x" * 16 + b"\n\n",
                    b"x" * 20 + b"\x7f", b"x" * 17 + b"\xff"):
            atomic_write_0600(path, raw)
            self.error(ConfigIsolationError, "PROBE_TOKEN_INVALID", release.load_probe_token, self.layout)
        atomic_write_0600(path, CREDENTIAL.encode() + b"\r\n")
        self.assertEqual(release.load_probe_token(self.layout), CREDENTIAL)
        path.chmod(0o644)
        self.error(ConfigIsolationError, "PROBE_TOKEN_INVALID", release.load_probe_token, self.layout)

    def test_https_sni_doh_and_redaction(self):
        host = VIEW.us1_probe_host
        address = ".".join(["8"] * 4)
        lookup = self.enterContext(patch.object(socket, "getaddrinfo"))
        lookup.return_value = [(0, 0, 0, "", ("127.0.0.1", 443))]
        doh = self.enterContext(patch.object(release, "build_opener"))
        doh.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(
            {"Answer": [{"type": 1, "data": address}]})
        connect = self.enterContext(patch.object(socket, "create_connection"))
        connect.return_value.getpeername.return_value = (address, 443)
        tls = self.enterContext(patch.object(release.ssl, "create_default_context")).return_value
        conn = self.enterContext(patch.object(release.http.client, "HTTPSConnection")).return_value
        conn.getresponse.return_value.__enter__.return_value.status = 200
        self.assertEqual(release.probe_readyz(host, CREDENTIAL), 200)
        connect.assert_called_once_with((address, 443), timeout=8.0)
        self.assertEqual(tls.wrap_socket.call_args.kwargs["server_hostname"], host)
        conn.request.assert_called_once_with("GET", "/readyz", headers={"Connection": "close",
                                                                      "X-Probe-Token": CREDENTIAL})
        self.assertEqual(doh.call_args.args[0].proxies, {})
        lookup.side_effect = socket.gaierror()
        connect.side_effect = OSError(address + CREDENTIAL)
        with self.assertRaises(ReleaseError) as error:
            release.probe_readyz(host, CREDENTIAL)
        self.assertEqual(error.exception.code, "PROBE_FAILED")
        self.assertNotIn(address, str(error.exception))
        self.assertNotIn(CREDENTIAL, str(error.exception))

    def test_kube_allowlist_and_payload(self):
        cfg = self.enterContext(patch.object(release, "validate_prod_kubeconfig"))
        cfg.return_value.bearer_token = None
        self.enterContext(patch.object(release, "_context"))
        conn = self.enterContext(patch.object(release, "_LoopbackHTTPS")).return_value
        response = conn.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = json.dumps(deployment(A)).encode()
        client = release.LoopbackKubeClient(self.layout, VIEW)
        path = "/apis/apps/v1/namespaces/sub2api-prod/deployments/" + A
        for method, resource in [("PUT", path), ("DELETE", path), ("POST", path),
                                 ("PATCH", release._PODS), ("GET", "/api/v1/nodes"),
                                 ("GET", path + "/scale"), ("PATCH", path + "?x=y"),
                                 ("GET", "/api/v1/namespaces/sub2api-prod/secrets")]:
            self.error(ReleaseError, "FORBIDDEN_KUBE_MUTATION", client._request, method, resource,
                       ref=REF, action="deploy", revision=5)
        conn.request.assert_not_called()
        client.patch_deployment(A, REF, "deploy", 5)
        self.assertEqual([c.args for c in conn.request.call_args_list], [("GET", path), ("PATCH", path)])
        kwargs = conn.request.call_args.kwargs
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/strategic-merge-patch+json")
        self.assertEqual(json.loads(kwargs["body"]), {"spec": {"template": {
            "metadata": {"annotations": {"sub2api.io/release-tag": TAG, "sub2api.io/release-action": "deploy",
                                         "sub2api.io/release-seq": "6"}},
            "spec": {"containers": [{"name": A, "image": REF}]}}}})
        self.error(ReleaseError, "REVISION_DRIFT", client.patch_deployment, A, REF, "deploy", 4)
        self.assertEqual(conn.request.call_args.args[0], "GET")

    def assert_acl_failed(self, rules, ip="10.42.0.86"):
        ssh = Mock()
        ssh.run.side_effect = ["", rules]
        self.error(ReleaseError, "US2_ACL_REFRESH_FAILED", release.refresh_us2_acl, ssh, ip)

    def test_acl_matches_host_rules_with_comments(self):
        ip = "10.42.0.86"
        rules = nft_table(ip).replace("1001", "2345").replace("{ 0, 2345 }", "{ 2345 0 }")
        rules = rules.replace("port-unreachable", f'port-unreachable comment "}}; ip daddr {ip} drop"')
        rules = rules.replace("policy accept;", f"policy accept; # policy drop; ip daddr {ip} reject")
        ssh = Mock()
        ssh.run.side_effect = ["", rules]
        release.refresh_us2_acl(ssh, ip)

    def test_acl_rejects_bad_ips_and_wrong_rules(self):
        ssh = Mock()
        for value in ("10.88.0.1", "localhost", "::1", None, 0x0A2A0001):
            self.error(ReleaseError, "US2_ACL_REFRESH_FAILED", release.refresh_us2_acl, ssh, value)
        ssh.run.assert_not_called()
        ip = "10.42.0.86"
        rules = nft_table(ip)
        for original, wrong in (
            (ip, ip + "0"), (ip, "!= " + ip), ("ip daddr " + ip, "ct original ip daddr " + ip),
            ("tcp dport 8080", "tcp dport 80800"), ("tcp dport 9091", "udp dport 9091"),
            ("reject with icmp port-unreachable", "accept"), ("reject with icmp port-unreachable", "drop"),
            ("1002", "1001"), ("{ 0, 1001 }", "{ 0 }"), ("{ 0, 1001 }", "{ 0, -1 }"),
        ):
            with self.subTest(wrong=wrong):
                self.assert_acl_failed(rules.replace(original, wrong))

    def test_acl_requires_both_direct_pod_guards_in_localout(self):
        ip = "10.42.0.86"
        rules = nft_table(ip)
        for port in (8080, 9091):
            guard = next(line.strip() for line in rules.splitlines() if f"{ip} tcp dport {port}" in line)
            for replacement in ("", f'comment "{guard}"', f"# {guard}", f"}}\nchain other {{\n{guard}"):
                with self.subTest(port=port, replacement=replacement):
                    self.assert_acl_failed(rules.replace(guard, replacement))
        self.assert_acl_failed(rules.replace("chain localout", "chain localout { policy accept; }\nchain other"))

    def test_acl_requires_localout_policy_accept(self):
        for policy in ("", "policy drop;", 'comment "policy accept;"', "# policy accept;"):
            with self.subTest(policy=policy):
                self.assert_acl_failed(nft_table("10.42.0.86").replace("policy accept;", policy))

    def test_acl_rejects_additional_blocks_even_after_valid_guards(self):
        ip = "10.42.0.86"
        for addr in (ip, f"{{ 10.42.0.5, {ip} }}"):
            for block in ("drop", "tcp dport 9091 reject", "meta skuid != { 1001 } drop",
                          "tcp dport 8080 meta skuid != { 0, 3000 } reject",
                          "meta skuid != { 0 } reject", 'reject comment "meta skuid != { 0, 1002 }"'):
                with self.subTest(addr=addr, block=block):
                    rules = nft_table(ip).replace("\n    }", f"\n        ip daddr {addr} {block}\n    }}")
                    self.assert_acl_failed(rules)

    def test_acl_inline_set_requires_exact_member_in_localout(self):
        ssh = Mock()
        rules = nft_table("{ 10.42.0.5, 10.42.0.9 }").replace(" with icmp port-unreachable", "")
        ssh.run.return_value = rules
        for ip in ("10.42.0.5", "10.42.0.9"):
            with self.subTest(ip=ip):
                release.refresh_us2_acl(ssh, ip)
        self.assert_acl_failed(rules, "10.42.0.8")
        self.assert_acl_failed(rules.replace("10.42.0.9", "10.42.0.90"), "10.42.0.9")

    def test_remote_queries_reject_malformed_output(self):
        ssh = Mock()
        for row in ("", "3|3|3\n4|4|4", "2|2|-1", "3|4"):
            ssh.run.return_value = row
            self.error(ReleaseError, "PG_QUERY_FAILED", release.query_pg_ledger, ssh)
        for invalid in ("NaN", "Inf", "-1"):
            ssh.run.side_effect = [json.dumps({"status": "success", "data": obj}) for obj in (
                {"activeTargets": []}, {"alerts": []}, {"result": [{"value": [0, invalid]}]})]
            self.error(ReleaseError, "PROM_QUERY_FAILED", release.query_prometheus, ssh, VIEW)

    def test_real_auditor_scopes_reused_viewer(self):
        head = self.enterContext(patch.object(cleanup, "HeadlampManager")).return_value
        head.inspect_status.return_value = {"running": True, "port": VIEW.headlamp_port}
        head.owner.return_value = 17
        forward = self.enterContext(patch.object(cleanup, "MonitoringForwarder")).return_value
        forward.inspect_status.return_value = {"running": True, "pid": 22, "forwarded_ports": [19090]}
        forward.sock = self.layout.runtime_dir / "ctl.sock"
        ports = {16443: "us2-wireguard pid=33", 14466: "headlamp-server pid=17", 19090: "ssh pid=22"}
        sockets = ["ops/runtime/ctl.sock"]
        auditor = cleanup.ZeroResidueAuditor(self.layout, VIEW, wg_finder=lambda: [33],
                                            port_inspector=lambda _: ports, ssh_proc_finder=lambda *_: [22],
                                            fs_scanner=lambda _: (sockets, ()))

        def clean():
            return auditor.audit(allow_unowned_tunnel=True, unowned_tunnel_pids=(33,)).clean

        self.assertFalse(clean())
        auditor.remember_viewer()
        self.assertTrue(clean())
        sockets.append("ops/runtime/ops-us1.sock")
        self.assertFalse(clean())
        sockets.pop()
        ports[14466] = "other pid=99"
        self.assertFalse(clean())

    @patch.object(sys, "platform", "darwin")
    def test_releases_verify_detects_archive_drift(self):
        self.builder.build(self.layout)
        release._record_baseline(self.layout, OLD, OLD_ID)
        with patch.object(cli, "OpsLayout", return_value=self.layout):
            code, out, _ = invoke("releases", "--verify", "--json")
            self.assertEqual(code, 0)
            built, observed = json.loads(out)["releases"]
            self.assertTrue(built["archive_verified"])
            self.assertNotIn("archive_verified", observed)
            (self.layout.releases_dir / TAG / "app.id").write_text(OLD_ID)
            self.assertEqual(invoke("releases", "--verify")[0], 3)


def invoke(*args):
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        code = cli.main(list(args))
    return code, out.getvalue(), err.getvalue()


class CommandTests(unittest.TestCase):
    commands = (("build", "--allow-dirty", "--tag", TAG),
                ("distribute", "--tag", TAG, "--release-dir", "/offline/example", "--wg-relay"),
                ("deploy", "--tag", TAG, "--skip-build", "--wg-relay", "--respect-external-tunnel"),
                ("rollback", "--to-tag", TAG, "--wg-relay", "--respect-external-tunnel"),
                ("releases", "--verify"))

    def test_offline_no_io(self):
        with check._offline(), patch.object(cli, "OpsLayout", side_effect=AssertionError), \
                patch.object(Path, "open", side_effect=AssertionError):
            for cmd in self.commands:
                with self.subTest(command=cmd[0]):
                    code, out, err = invoke(*cmd, "--dry-run")
                    self.assertEqual((code, err), (0, ""))
                    self.assertIn("dry_run  True", out)
                    code, out, err = invoke("--dry-run", "--json", *cmd)
                    self.assertEqual((code, err), (0, ""))
                    data = json.loads(out)
                    self.assertTrue(data["dry_run"])
                    if cmd[0] == "releases":
                        self.assertEqual(data, {"dry_run": True, "releases": []})
                    if cmd[0] in ("deploy", "rollback"):
                        self.assertEqual(data["stage1_us1"]["deployment"], A)
                        self.assertIn("localout", data["stage2_us2"]["steps"])
            for method in ("deploy", "rollback"):
                plan = getattr(release.ReleaseOrchestrator(), method)(None, dry_run=True)
                self.assertEqual(plan["action"], method)

    @patch.object(sys, "platform", "darwin")
    def test_mocked_commands_redaction_and_exit_codes(self):
        layout = self.enterContext(patch.object(cli, "OpsLayout")).return_value
        builder = self.enterContext(patch.object(cli, "ImageBuilder")).return_value
        dist = self.enterContext(patch.object(cli, "ImageDistributor")).return_value
        engine = self.enterContext(patch.object(cli, "ReleaseOrchestrator")).return_value
        entries = self.enterContext(patch.object(cli, "load_ledger", return_value=[]))
        methods = (builder.build, dist.distribute, engine.deploy, engine.rollback, entries)
        for cmd, method in zip(self.commands, methods):
            if method is not entries:
                method.return_value = {"value": "Bearer " + CREDENTIAL, "probe_token": CREDENTIAL,
                                       "audit": {"clean": True}}
            for flags in ((), ("--json",)):
                code, out, err = invoke(*cmd, *flags)
                self.assertEqual((code, err), (0, ""))
                self.assertNotIn(CREDENTIAL, out)
                if flags:
                    json.loads(out)
            self.assertEqual(method.call_count, 2)
        engine.deploy.assert_called_with(layout, skip_build=True, tag=TAG, allow_dirty=False,
                                         respect_external_tunnel=True, wg_relay=True, dry_run=False)
        engine.rollback.assert_called_with(layout, to_tag=TAG, respect_external_tunnel=True,
                                           wg_relay=True, dry_run=False)
        dist.distribute.assert_called_with(layout, release_dir=Path("/offline/example"), tag=TAG,
                                           wg_relay=True, dry_run=False)
        engine.deploy.return_value = {"audit": {"clean": False}}
        self.assertEqual(invoke("deploy")[0], 4)
        for cls, code in ((BuildError, 3), (DistributeError, 3), (ReleaseError, 3),
                          (AuditError, 4), (ConfigIsolationError, 2)):
            engine.deploy.side_effect = cls("FAILURE", "Bearer " + CREDENTIAL)
            actual, out, err = invoke("deploy", "--json")
            self.assertEqual((actual, out), (code, ""))
            self.assertNotIn(CREDENTIAL, err)
            self.assertEqual(json.loads(err)["error"], "FAILURE")
        self.assertEqual(invoke("rollback", "--tag", TAG)[0], 2)
