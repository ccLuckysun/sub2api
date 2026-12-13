import contextlib
import io
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import business
import clients
import host
import offline
import recovery
import release
from core import (
    IP,
    LOCK,
    NS,
    PHASE,
    RUN,
    Blocked,
    K,
    cmd,
    digest,
    environment,
    identity,
    latest,
    mutex,
    save,
    validate_cluster,
)


class Guards(unittest.TestCase):
    def setUp(self):
        self.node = {
            "metadata": {"name": "us2", "labels": {"sub2api.io/site": "us2"}},
            "status": {"addresses": [{"type": "InternalIP", "address": IP}]},
        }
        self.args = [
            {"clusterUID": "system", "namespaceUID": "lab"},
            {
                "current-context": NS,
                "clusters": [{"cluster": {"server": "https://10.88.0.2:6443"}}],
            },
            {"metadata": {"uid": "system"}},
            {"metadata": {"uid": "lab", "labels": PHASE}},
            [self.node],
        ]

    def test_identity(self):
        validate_cluster(*self.args)
        self.node["metadata"]["name"] = "other"
        self.assertRaises(Blocked, validate_cluster, *self.args)

    def test_cluster_drift(self):
        self.args[0]["clusterUID"] = "other"
        self.assertRaises(Blocked, validate_cluster, *self.args)

    def test_missing_namespace(self):
        self.args[0].pop("namespaceUID")
        self.assertRaises(Blocked, validate_cluster, *self.args)

    def test_context(self):
        self.args[1]["current-context"] = "default"
        self.assertRaises(Blocked, validate_cluster, *self.args)

    def test_plan_does_not_connect(self):
        with (
            patch("subprocess.run", side_effect=AssertionError),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            for p in ("network", "storage", "k3s", "backup"):
                host.plan(p)

    def test_unowned_ssh(self):
        self.assertRaises(Blocked, identity, {"tunnel": "10.88.0.1"}, False)

    def test_empty_target(self):
        with patch.dict(os.environ, TARGET=""):
            self.assertRaises(Blocked, environment)

    def test_unexpected_schema(self):
        release.verify_migrations({"a": "1"}, {"a": "1"})
        self.assertRaises(Blocked, release.verify_migrations, {"a": "1"}, {"b": "1"})

    def test_missing_old_image(self):
        with patch("release.ssh", side_effect=Blocked("missing")):
            self.assertRaises(Blocked, release.remote_image, "local.invalid/app:absent")

    def test_exclusive_lock(self):
        with mutex("test"), self.assertRaises(BlockingIOError), mutex("test"):
            pass

    def test_billing(self):
        row = {
            "valid": 1,
            "unique": 1,
            "clientFingerprints": 0,
            "claims": ["1"],
            "logs": ["1"],
            "balance": "999.99880000",
        }
        business.verify_ledger(row, ["1"])
        row["logs"] = []
        self.assertRaises(Blocked, business.verify_ledger, row, ["1"])

    def test_profile(self):
        with tempfile.TemporaryDirectory() as tmp, patch("offline.E", Path(tmp)):
            path = Path(tmp) / "load-profile.json"
            path.write_bytes((K / "env/reference.json").read_bytes())
            path.with_suffix(".sha256").write_text(digest(path))
            offline.profile(path)
            path.write_text("{}")
            self.assertRaises(Blocked, offline.profile, path)

    def test_unsafe_database(self):
        for bad in ("p2a", "p2a_restore_123", "p2a_restore_20261111235959;"):
            self.assertRaises(Blocked, recovery.restore_name, bad)

    def test_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            self.assertRaises(Blocked, recovery.check_space, path, 2**62)
            path.chmod(0o500)
            self.assertRaises(Blocked, recovery.check_space, path, 0)

    def test_encryption(self):
        with tempfile.TemporaryDirectory() as temp:
            d = Path(temp)
            for n in ["a", "b"]:
                cmd("age-keygen", "-o", d / n)
            with tarfile.open(d / "in.tar", "w") as f:
                f.add(K / "env/reference.json", "unexpected")
            cmd(
                "age",
                "-r",
                cmd("age-keygen", "-y", d / "a"),
                "-o",
                d / "a.age",
                d / "in.tar",
            )
            enc = d / "a.age"
            for key in ["b", "a"]:
                out = d / ("out" + key)
                out.mkdir()
                self.assertRaises(
                    Blocked, recovery.unpack, enc, digest(enc), d / key, out
                )
            h = digest(enc)
            enc.write_bytes(enc.read_bytes()[:-1])
            self.assertRaises(Blocked, recovery.unpack, enc, h, d / "a", d)

    def test_payload(self):
        for length in (4096, 1048576):
            self.assertEqual(len(clients.body("abc", size=length)), length)

    def test_bootstrap(self):
        self.assertIn(
            "ADMIN_PASSWORD", offline.render("app", "--set", "bootstrap=true")
        )
        self.assertNotIn("ADMIN_PASSWORD", offline.render("app"))

    def test_wrong_token(self):
        cfg = offline.render("edge")
        self.assertIn('header.X-Probe-Token} == "{$PROBE_TOKEN}"', cfg)
        self.assertIn("respond 404", cfg)
        self.assertRaises(
            Blocked,
            cmd,
            "helm",
            "template",
            "edge",
            K / "charts/edge",
            "-f",
            K / "env/2a.yaml",
            "--set",
            "PROBE_TOKEN=invalid",
        )

    def test_offline_config(self):
        self.assertRaises(
            Blocked,
            cmd,
            "helm",
            "template",
            "app",
            K / "charts/app",
            "-f",
            K / "env/2a.yaml",
            "--set",
            "images.app=invalid",
        )

    def test_reentrant_file_guard(self):
        # Run the exact file-management functions against an isolated temp tree.
        script = (K / "bootstrap/host.sh").read_text()
        functions = script[
            script.index("put() {") : script.index('case "$action-$part"')
        ]
        test = r"""
dir=$(mktemp -d); trap 'rm -rf "$dir"' EXIT
echo one > "$dir/src"
put "$dir/src" "$dir/target"
put "$dir/src" "$dir/target"
test -z "$(find "$dir" -name '*.bak')"
echo two > "$dir/src"
put "$dir/src" "$dir/target"
restore "$dir/target"
grep -qx one "$dir/target"
echo foreign > "$dir/other"
if (put "$dir/src" "$dir/other"); then exit 2; fi
grep -qx foreign "$dir/other"
echo drift > "$dir/target"
if (put "$dir/src" "$dir/target"); then exit 3; fi
grep -qx drift "$dir/target"
"""
        cmd(
            "docker",
            "--context",
            "desktop-linux",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "-i",
            "--entrypoint",
            "bash",
            LOCK["images"]["pg"],
            "-eu",
            data=functions + test,
        )

    def test_missing_verdict(self):
        with tempfile.TemporaryDirectory() as tmp, patch("core.E", Path(tmp)):
            path = Path(tmp) / "check" / "1"
            path.mkdir(parents=True)
            self.assertRaises(FileNotFoundError, latest, "check")
            save(
                path / "verdict.json",
                {
                    "status": "PASS",
                    "exit": 0,
                    "case": "check",
                    "actual": {},
                    "run": RUN,
                    "recovered": False,
                    "evidence": {},
                },
            )
            self.assertRaises(Blocked, latest, "check")

    def test_wg_config_reuse(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("host.P", Path(tmp)),
            patch("host.ssh", return_value="eth0"),
        ):
            root = Path(tmp)
            for n in ["mac", "server"]:
                key = cmd("wg", "genkey")
                (root / (n + ".key")).write_text(key + "\n")
                (root / (n + ".pub")).write_text(
                    cmd("wg", "pubkey", data=key + "\n") + "\n"
                )
            t = {"publicIP": "192.0.2.1", "source": "192.0.2.2/32"}
            (root / "staging").mkdir()

            def generate():
                shutil.copy(host.BOOT / "network.nft", root / "staging/network.nft")
                host.stage("network", t, root / "staging")

            generate()
            value = digest(root / "p2amac.conf")
            generate()
            self.assertEqual(digest(root / "p2amac.conf"), value)
            t["publicIP"] = "192.0.2.3"
            self.assertRaises(Blocked, generate)
            self.assertEqual(digest(root / "p2amac.conf"), value)

    def test_helm4_history_flags(self):
        # --help verifies argument parsing on the installed CLI without loading a cluster.
        def parse(*args):
            cmd("helm", *args, "--help")
            return "[]"

        with patch("release.helm", side_effect=parse):
            self.assertEqual(release.history("data"), [])

    def test_loopback_http(self):
        with patch("http.client.HTTPConnection") as client:
            client.return_value.getresponse.return_value.status = 200
            with clients.http("GET", "/livez", port=18082) as r:
                self.assertEqual(r.status, 200)
            client.assert_called_once_with("127.0.0.1", 18082, timeout=60)
            client.return_value.close.assert_called_once()

    def test_app_dependencies(self):
        import yaml

        pod = next(
            x
            for x in yaml.safe_load_all(offline.render("app"))
            if x["kind"] == "Deployment"
        )["spec"]["template"]["spec"]
        (init,) = pod["initContainers"]
        self.assertEqual(init["image"], LOCK["images"]["mock"])
        self.assertEqual(init["env"], [{"name": "REDIS_HOST", "value": "redis"}])
        self.assertNotIn("volumeMounts", init)
        self.assertIn("5432", init["command"][-1])
        self.assertIn("6379", init["command"][-1])

    def test_linux_backup_to_mac(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            host.age_binary(d)
            cmd("age-keygen", "-o", d / "identity")
            (d / "recipient").write_text(cmd("age-keygen", "-y", d / "identity") + "\n")
            payload = b"2a roundtrip"
            from core import E, read

            data = cmd(
                "docker",
                "--context",
                "desktop-linux",
                "run",
                "-i",
                "--platform",
                "linux/amd64",
                "--user",
                "0:0",
                "--network",
                "none",
                "--pull",
                "never",
                "--rm",
                "--entrypoint",
                "/verify/age",
                "-v",
                tmp + "/age:/verify/age:ro",
                "-v",
                tmp + "/recipient:/verify/recipient:ro",
                read(E / "app-rebuild.json")["ref"],
                "-R",
                "/verify/recipient",
                data=payload,
                binary=True,
            )
            self.assertEqual(
                cmd("age", "-d", "-i", d / "identity", data=data, binary=True), payload
            )

    def test_pinned_remote_dns(self):
        with (
            patch(
                "clients.read",
                return_value={
                    "publicIP": "192.0.2.3",
                    "tunnel": "10.88.0.2",
                    "client": "mac-netstack",
                },
            ),
            patch("clients.server_dns", return_value={"192.0.2.3"}) as dns,
        ):
            self.assertEqual(clients.test_address(), ("127.0.0.1", 18443))
            dns.return_value = {"192.0.2.3", "192.0.2.4"}
            self.assertRaises(Blocked, clients.pinned)

    def test_prepare_does_not_touch_network(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("release.P", Path(tmp)),
            patch("release.latest"),
            patch("release.sys.stdin.isatty", return_value=True),
            patch("release.getpass.getpass", return_value="Z" * 40),
            patch("release.guard", side_effect=AssertionError),
            patch("release.kub", side_effect=AssertionError),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            release.create_secrets("edge", True)
            self.assertTrue((Path(tmp) / "secret-edge.json").is_file())
