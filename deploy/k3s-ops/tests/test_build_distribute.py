"""Offline Docker, OCI, release history, SSH and dual-node distribution fixtures."""

from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import check
from k3s_ops import _relay, builder, distribute, ledger, shortcuts
from k3s_ops.config import (
    OpsLayout, ViewConfig, atomic_write_0600, ensure_ops_dirs, ensure_releases_dir,
    load_or_init_view_config, verify_controlled_dir, verify_controlled_file,
)
from k3s_ops.errors import AuditError, BuildError, ConfigIsolationError, DistributeError

COMMIT = "175d491b92ea" + "c" * 28
TAG = COMMIT[:12] + "-r1"
REF = f"{builder.LOCAL_REPO}:{TAG}"
BAD_ID = "sha256:" + "0" * 64


def encoded(obj):
    return json.dumps(obj).encode()


def write_tar(tar, files):
    for name, payload in files.items():
        member = tarfile.TarInfo(name)
        member.size = len(payload)
        tar.addfile(member, io.BytesIO(payload))


def image(path, ref=REF, *, arch="amd64", corrupt=None, index_ref=None):
    files = {}

    def blob(kind, payload):
        key = hashlib.sha256(payload).hexdigest()
        name = "blobs/sha256/" + key
        files[name] = b"X" + payload[1:] if corrupt == kind else payload
        return {"digest": "sha256:" + key, "size": len(payload)}, name

    config, name = blob("config", encoded({"os": "linux", "architecture": arch}))
    layer, layer_name = blob("layer", b"layer data")
    manifest, _ = blob("manifest", encoded({"config": config, "layers": [layer]}))
    manifest["annotations"] = {"io.containerd.image.name": index_ref or ref}
    files["index.json"] = encoded({"manifests": [manifest]})
    files["manifest.json"] = encoded([{"RepoTags": [ref], "Config": name, "Layers": [layer_name]}])
    with tarfile.open(path, "w") as archive:
        write_tar(archive, files)
        if corrupt == "duplicate":
            write_tar(archive, {"index.json": files["index.json"]})
    return config["digest"], manifest["digest"]


class Offline(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        self.layout = OpsLayout(self.root)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.files = {"Dockerfile": b"RUN corepack prepare pnpm@9 --activate\n",
                      ".dockerignore": b"ignored", "deploy/docker-entrypoint.sh": b"#!/bin/sh",
                      "frontend/source": b"app", "backend/cmd/server/VERSION": b"0.2.28\n",
                      "docs/legal/example": b"example"}
        for name, data in self.files.items():
            dest = self.repo / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(data)
        pin = self.repo / builder.RELEASE_PIN_PATH
        pin.parent.mkdir(parents=True)
        pin.write_bytes((ROOT.parents[1] / builder.RELEASE_PIN_PATH).read_bytes())
        self.commands = []
        self.dirty = self.inputs_dirty = False
        self.collisions = set()
        self.invalid = None
        self.builder = builder.ImageBuilder(self.repo, docker_resolver=lambda: "/mock/bin/docker",
                                            runner=self.run_tool)

    def run_tool(self, argv, **kwargs):
        self.commands.append(argv)
        output = ""
        if argv[0] == "git":
            if argv[1] == "rev-parse":
                output = COMMIT
            elif argv[1] == "status":
                if self.inputs_dirty or (self.dirty and "--" not in argv):
                    output = " M frontend/source"
            elif argv[1] == "ls-files":
                output = "\0".join(self.files) + "\0"
            elif argv[1] == "archive":
                self.assertEqual(argv[2:], ["HEAD", "--", *builder.SOURCES])
                with tarfile.open(fileobj=kwargs["stdout"], mode="w") as tar:
                    write_tar(tar, self.files)
            else:
                self.fail(argv)
        else:
            self.assertEqual(argv[:3], ["/mock/bin/docker", "--context", "desktop-linux"])
            self.assertEqual(kwargs["env"], {"HOME": str(self.layout.home_dir),
                                             "PATH": "/mock/bin:/usr/bin:/bin"})
            cmd = argv[3]
            if cmd == "context":
                output = "remote" if self.invalid == cmd else "unix:///docker.sock"
            elif cmd == "images":
                output = "existing" if argv[-1] in self.collisions else ""
            elif cmd == "buildx":
                ctx = Path(argv[-1])
                self.assertIn("pnpm@9.15.9 --activate", (ctx / "Dockerfile").read_text())
                self.assertEqual((ctx / "deploy/docker-entrypoint.sh").stat().st_mode & 0o777, 0o755)
                self.assertIn("COMMIT=" + COMMIT, argv)
                self.assertIn("--provenance=false", argv)
                self.assertIn("--load", argv)
                self.assertEqual(argv[argv.index("--platform") + 1], "linux/amd64")
                self.assertEqual(len([v for v in argv if "_IMAGE=" in v and "@sha256:" in v]), 4)
                self.version = next(v[8:] for v in argv if v.startswith("VERSION="))
            elif cmd == "run":
                self.assertEqual(argv[4:-2], ["--rm", "--network=none", "--pull=never", "--platform",
                                              "linux/amd64", "--user", "1000:1000"])
                self.assertEqual(argv[-1], "--version")
                version = self.version + ("0" if self.invalid == "revision" else "")
                output = version + ("" if self.invalid == cmd else " commit: " + COMMIT)
            elif cmd == "save":
                self.ids = image(Path(argv[argv.index("-o") + 1]), argv[-1])
            elif cmd == "image":
                output = BAD_ID if self.invalid == cmd else self.ids[1]
            else:
                self.fail(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=output)

    def error(self, cls, code, fn, *args, **kwargs):
        with self.assertRaises(cls) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)


class BuildTests(Offline):
    def test_clean_archive_version_and_permissions(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "ignored", "DOCKER_HOST": "ignored"}):
            result = self.builder.build(self.layout)
        self.assertEqual(result["app_version"], "0.2.28-prod." + TAG)
        self.assertEqual(result["ref"], REF)
        self.assertFalse(result["dirty"])
        self.assertFalse(result["deployed_verified"])
        dest = self.layout.releases_dir / TAG
        verify_controlled_dir(dest)
        verify_controlled_file(self.layout.ledger_file)
        info = builder.verify_release_dir(dest, REF)
        self.assertEqual((info["config_id"], info["manifest_id"]), self.ids)
        self.assertEqual(info["archive_sha256"], hashlib.sha256((dest / "app.tar").read_bytes()).hexdigest())
        self.assertEqual(ledger.get_release(self.layout, ref=REF), result)
        self.assertIn(["git", "archive", "HEAD", "--", *builder.SOURCES], self.commands)

    def test_dirty_requires_opt_in_even_outside_sources(self):
        self.dirty = True
        for opt in (False, 1, "true"):
            self.error(BuildError, "DIRTY_WORKTREE", self.builder.build, self.layout, allow_dirty=opt)
        result = self.builder.build(self.layout, allow_dirty=True)
        self.assertEqual(result["tag"], TAG + "-dirty")
        self.assertTrue(result["dirty"])
        self.assertTrue(any(cmd[1] == "archive" for cmd in self.commands))

    def test_dirty_source_copy_and_escape(self):
        self.inputs_dirty = True
        result = self.builder.build(self.layout, allow_dirty=True)
        self.assertTrue(result["dirty"])
        self.assertFalse(any(cmd[1] == "archive" for cmd in self.commands))
        source = self.repo / "frontend/source"
        source.unlink()
        source.symlink_to(self.layout.ledger_file)
        self.error(BuildError, "SOURCE_INVALID", self.builder.build, self.layout, allow_dirty=True)

    def test_collision_and_tag_validation(self):
        ensure_releases_dir(self.layout)
        (self.layout.releases_dir / TAG).mkdir(mode=0o700)
        self.collisions.add(REF[:-1] + "2")
        self.error(BuildError, "IMAGE_EXISTS", self.builder.build, self.layout, tag=TAG[:-1] + "2")
        result = self.builder.build(self.layout)
        self.assertEqual(result["tag"], TAG[:-1] + "3")
        for value in ("a", "x:y", "bad/dir", "prod2a", "a..b", "-oops", "X1", "x" * 65):
            self.error(BuildError, "TAG_INVALID", self.builder.resolve_tag, COMMIT, tag=value)

    def test_local_context_and_export_failures_leave_no_record(self):
        for self.invalid, code in (("context", "DOCKER_CONTEXT"), ("run", "VERSION_MISMATCH"),
                                   ("revision", "VERSION_MISMATCH"),
                                   ("image", "IMAGE_ID_MISMATCH")):
            self.error(BuildError, code, self.builder.build, self.layout)
            self.assertFalse((self.layout.releases_dir / TAG).exists())
            self.assertEqual(ledger.load_ledger(self.layout), [])

    def test_explicit_binary_must_be_trusted(self):
        docker = self.root / "docker"
        docker.touch(mode=0o700)
        self.assertEqual(builder.resolve_docker_binary(docker), str(docker))
        docker.chmod(0o777)
        self.error(BuildError, "DOCKER_MISSING", builder.resolve_docker_binary, docker)

    def test_corrupt_blobs_duplicates_arch_and_ref(self):
        path = self.root / "image.tar"
        for opts in ({"arch": "arm64"}, {"ref": REF + "x"}, {"index_ref": REF + "x"},
                     *({"corrupt": kind} for kind in ("config", "manifest", "layer", "duplicate"))):
            with self.subTest(opts=opts):
                image(path, **opts)
                self.error(BuildError, "ARCHIVE_INVALID", builder.inspect_oci_archive, path, REF)
        for ref in ("somewhere/app:tag", builder.LOCAL_REPO + ":test2a"):
            image(path, ref)
            self.error(BuildError, "ARCHIVE_INVALID", builder.inspect_oci_archive, path)
        path.write_bytes(b"broken")
        self.error(BuildError, "ARCHIVE_INVALID", builder.inspect_oci_archive, path)

    def test_sidecar_tampering_and_permissions(self):
        self.builder.build(self.layout)
        folder = self.layout.releases_dir / TAG
        for name in ("app.sha256", "app.id", "app.manifest", "manifest.json"):
            path = folder / name
            data = path.read_bytes()
            path.write_bytes(b"{}")
            self.error(BuildError, "ARCHIVE_INVALID", builder.verify_release_dir, folder)
            path.write_bytes(data)
        (folder / "app.tar").chmod(0o644)
        with self.assertRaises(ConfigIsolationError):
            builder.verify_release_dir(folder)

    def test_ledger_history_and_corruption(self):
        first = self.builder.build(self.layout)
        second = self.builder.build(self.layout, tag="next")
        for entry in (first, second):
            entry.update(deployed_verified=True, verified_at=entry["built_at"])
            ledger.upsert_release(self.layout, entry)
        self.assertEqual(ledger.latest_built_release(self.layout), second)
        self.assertEqual(ledger.previous_verified_release(self.layout, current_ref=second["ref"]), first)
        for change in ({"dirty": 1}, {"size_bytes": True}, {"config_id": BAD_ID},
                       {"archive_path": "../app.tar"}, {"unexpected": True}, {"tag": "other"}):
            self.error(BuildError, "LEDGER_INVALID", ledger.upsert_release, self.layout, first | change)
        for data in (b"{", b'{"version":1,"version":1,"entries":[]}', encoded({"version": 2, "entries": []}),
                     encoded({"version": 1, "entries": [first, first]})):
            self.layout.ledger_file.write_bytes(data)
            self.error(BuildError, "LEDGER_INVALID", ledger.load_ledger, self.layout)

    def test_dry_runs_do_not_even_access_layout(self):
        with check._offline(), patch.object(Path, "open", side_effect=AssertionError):
            build = builder.ImageBuilder().build(None, dry_run=True)
            plan = distribute.ImageDistributor().distribute(None, dry_run=True, wg_relay=True)
        self.assertTrue(build["dry_run"] and plan["dry_run"])
        self.assertEqual((build["platform"], build["registry"]), ("linux/amd64", "none"))
        self.assertEqual(plan["nodes"], ["us2", "us1"])


class IsolationTests(Offline):
    def test_old_view_and_probe_resolution(self):
        layout = self.layout
        ensure_ops_dirs(layout)
        atomic_write_0600(layout.view_config_file, b'{"tunnel_ssh_port":22882}')
        self.assertEqual(load_or_init_view_config(layout), ViewConfig())
        self.assertFalse(layout.releases_dir.exists())
        self.assertEqual(layout.resolve_probe_token_path(), layout.ops_dir / "probe.token")
        for folder in (layout.private_dir, layout.private_dir / "host", layout.ops_dir):
            folder.mkdir(mode=0o700, exist_ok=True)
            path = folder / "probe.token"
            path.touch(mode=0o600)
            self.assertEqual(layout.resolve_probe_token_path(), path)
        for opts in ({"us1_mem_min_mib": True}, {"us1_mem_min_mib": 255},
                     {"ssh_us1_host_alias": ViewConfig().ssh_host_alias}, {"ssh_us1_host_alias": "a2a"},
                     {"us1_probe_host": "bad..org"}, {"us2_probe_host": "Bad.org"}, {"main_domain": "-bad.org"}):
            with self.assertRaises(ConfigIsolationError):
                ViewConfig(**opts)

    def test_us1_config_rejects_unsafe_raw_and_effective_settings(self):
        layout = self.layout
        ensure_ops_dirs(layout)
        cfg = layout.resolve_us1_ssh_config_path()
        key = layout.ops_dir / "identity"
        key.touch(mode=0o600)
        host = "controlled.internal"
        base = (f"identityfile {key}\nuserknownhostsfile {key}\nhostname {host}\nport 22\n"
                "stricthostkeychecking yes\npreferredauthentications publickey\n")
        atomic_write_0600(cfg, base.encode())
        runner = Mock(return_value=Mock(returncode=0, stdout=base))
        view = ViewConfig()
        self.assertEqual(shortcuts.validate_us1_ssh_config(layout, view, runner=runner), cfg)
        self.assertEqual(runner.call_args.args[1][-1], view.ssh_us1_host_alias)
        for bad in ("Match exec danger", "Include elsewhere", "ProxyJump x", "controlpersist yes",
                    "localforward x", "IdentityFile /tmp/outside", "knownhostscommand x"):
            runner.reset_mock()
            cfg.write_text(base + bad)
            self.error(ConfigIsolationError, "SSH_CONFIG_INVALID", shortcuts.validate_us1_ssh_config,
                       layout, view, runner=runner)
            runner.assert_not_called()
        cfg.write_text(base)
        for bad in ("hostname localhost", "port 0", "port 65536", "stricthostkeychecking no",
                    "preferredauthentications password", "proxycommand x"):
            runner.return_value.stdout = base + bad
            with self.assertRaises(ConfigIsolationError) as caught:
                shortcuts.validate_us1_ssh_config(layout, view, runner=runner)
            self.assertNotIn(host, str(caught.exception))

    def test_control_socket_and_own_child_cleanup_on_error(self):
        ensure_ops_dirs(self.layout)
        child = Mock(pid=921, **{"poll.return_value": None})
        child.wait.side_effect = [subprocess.TimeoutExpired("ssh", 1), 0]
        control = Mock(return_value=Mock(returncode=0))
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)

        def spawn(argv, **kwargs):
            sock.bind(argv[argv.index("-S") + 1])
            sock.close()
            return child

        master = distribute.NodeSession(self.layout, "us1", ViewConfig().ssh_us1_host_alias,
                                        self.layout.resolve_us1_ssh_config_path(), spawner=spawn, control=control)
        with patch.object(subprocess, "run", return_value=Mock(returncode=1)) as run:
            with self.assertRaises(DistributeError), master:
                master.run("exit 1")
        self.assertFalse(master.sock.exists())
        child.terminate.assert_called_once()
        self.assertIn("exit", control.call_args.args[1])
        self.assertEqual(run.call_args.kwargs["input"], b"exit 1")
        for flag in ("BatchMode=yes", "ClearAllForwardings=yes", "StrictHostKeyChecking=yes",
                     "PreferredAuthentications=publickey"):
            self.assertIn(flag, run.call_args.args[0])


class SimulatedNodes:
    def __init__(self, entry):
        self.entry = entry
        self.events = []
        self.present = set()
        self.fault = None
        self.ready, self.stop = threading.Event(), threading.Event()
        self.scripts = {}

    @contextmanager
    def open(self, layout, view, configs):
        self.events.append("open")
        try:
            yield
        finally:
            self.events.append("close")

    def run(self, node, script, *, archive=None, timeout=None):
        def event(action):
            self.events.append(f"{node}/{action}")

        if script.endswith("ctr images ls -q"):
            event("list")
            return REF if node in self.present else ""
        if script.endswith("crictl inspecti -o json " + REF):
            event("inspect")
            tags = [REF + "x"] if self.fault == node + "/tags" else [REF]
            ident = BAD_ID if self.fault == node + "/id" else self.entry["config_id"]
            return json.dumps({"status": {"id": ident, "repoTags": tags}})
        if "mktemp -d" in script:
            event("mktemp")
            return "/run/k3s-ops-img.1234abcd"
        if archive is not None:
            event("upload")
            assert archive.name == "app.tar" and "trap " in script and "cat >" in script
        elif script.startswith("sha256sum "):
            event("sha")
            digest = "0" * 64 if self.fault == node + "/sha" else self.entry["archive_sha256"]
            return digest + "  " + script.split()[1]
        elif "ctr images import --platform linux/amd64 " in script:
            event("import")
            if self.fault == node + "/import":
                raise DistributeError("IMPORT_FAILED", "模拟导入中断")
            self.present.add(node)
        elif script.startswith("rm -rf -- /run/k3s-ops-img."):
            event("remove")
        elif "\nserve('/run/" in script:
            event("serve")
            self.scripts["serve"] = script
            self.ready.set()
            if not self.stop.wait(3):
                raise AssertionError("relay not stopped")
        elif script.startswith("if test -f "):
            if not self.ready.wait(3):
                raise AssertionError("relay not ready")
            return "18444"
        elif "curl -q " in script:
            event("curl")
            self.scripts["curl"] = script
            if self.fault == "curl":
                raise DistributeError("TRANSFER_FAILED", "模拟传输中断")
        elif script.startswith("touch "):
            event("stop")
            self.stop.set()
        elif "\nremove_rule('k3s-ops-img." in script:
            event("remove-nft")
        else:
            raise AssertionError("unrecognized SSH command")
        return ""


class DistributionTests(Offline):
    def setUp(self):
        super().setUp()
        self.entry = self.builder.build(self.layout)
        self.folder = self.layout.releases_dir / TAG
        self.nodes = SimulatedNodes(self.entry)
        self.manager = Mock()
        self.manager.stop_tunnel.return_value = {"stopped": True}
        self.tunnel = Mock(reused=False, owned=True, pid=123)
        self.session = Mock(return_value=(self.tunnel, Mock(verified=True)))
        self.auditor = Mock()
        self.auditor.audit.return_value.clean = True
        self.us1 = self.enterContext(patch.object(distribute, "validate_us1_ssh_config"))
        self.us2 = self.enterContext(patch.object(distribute, "validate_prod_ssh_config"))
        self.client = distribute.ImageDistributor(ssh_runner=self.nodes, tunnel_mgr=self.manager,
                                                  session_factory=self.session, auditor=self.auditor)
        atomic_write_0600(self.layout.state_file, b"{}")

    def test_import_in_order_then_commit(self):
        result = self.client.distribute(self.layout, self.folder)
        self.assertEqual(self.nodes.events, [
            "open", "us2/list", "us2/mktemp", "us2/upload", "us2/sha", "us2/import", "us2/list",
            "us2/inspect", "us1/list", "us1/mktemp", "us1/upload", "us1/sha", "us1/import",
            "us1/list", "us1/inspect", "us1/remove", "us2/remove", "close"])
        self.assertEqual(result, ledger.get_release(self.layout, tag=TAG))
        self.assertFalse(result["deployed_verified"])
        self.assertEqual(result["distributed_nodes"].keys(), {"us1", "us2"})
        for data in result["distributed_nodes"].values():
            self.assertTrue(data["verified"])
            self.assertFalse(data["already_present"])
            self.assertEqual(data["config_id"], self.entry["config_id"])
        self.session.assert_called_once_with(self.layout, ViewConfig(), self.manager, include_pods=False)
        self.us2.assert_called_once()
        self.us1.assert_called_once()
        self.manager.stop_tunnel.assert_called_once_with(only_if_owned=True)
        self.assertFalse(self.layout.state_file.exists())
        self.auditor.audit.assert_called_once_with(allow_unowned_tunnel=False, unowned_tunnel_pids=())

    def test_skip_and_preserve_external_tunnel(self):
        self.tunnel.reused, self.tunnel.owned = True, False
        self.nodes.present.update(("us1", "us2"))
        result = self.client.distribute(self.layout, tag=TAG, wg_relay=True)
        self.assertEqual(self.nodes.events, ["open", "us2/list", "us2/inspect", "us1/list", "us1/inspect", "close"])
        self.assertTrue(all(v["already_present"] for v in result["distributed_nodes"].values()))
        self.manager.stop_tunnel.assert_not_called()
        self.assertTrue(self.layout.state_file.exists())
        self.auditor.audit.assert_called_once_with(allow_unowned_tunnel=True, unowned_tunnel_pids=(123,))

    def test_preexisting_drift_stops_before_transfer(self):
        self.nodes.present.add("us2")
        self.nodes.fault = "us2/id"
        self.error(DistributeError, "CRI_IMAGE_DRIFT", self.client.distribute, self.layout)
        self.assertEqual(self.nodes.events, ["open", "us2/list", "us2/inspect", "close"])
        self.assertEqual(self.entry, ledger.latest_built_release(self.layout))

    def test_bad_tag_after_import_aborts_second_node(self):
        self.nodes.fault = "us2/tags"
        self.error(DistributeError, "CRI_IMAGE_DRIFT", self.client.distribute, self.layout)
        self.assertEqual(self.nodes.events[-3:], ["us2/inspect", "us2/remove", "close"])
        self.assertNotIn("us1/list", self.nodes.events)
        self.assertEqual(self.entry, ledger.latest_built_release(self.layout))

    def test_sha_failure_prevents_import_and_cleans_up(self):
        self.nodes.fault = "us1/sha"
        self.error(DistributeError, "TRANSFER_MISMATCH", self.client.distribute, self.layout)
        self.assertNotIn("us1/import", self.nodes.events)
        self.assertEqual(self.nodes.events[-3:], ["us1/remove", "us2/remove", "close"])
        self.manager.stop_tunnel.assert_called_once_with(only_if_owned=True)
        self.auditor.audit.assert_called_once()
        self.assertEqual(self.entry, ledger.latest_built_release(self.layout))

    def test_import_failure_preserves_reused_session(self):
        self.tunnel.reused = True
        self.nodes.fault = "us2/import"
        self.error(DistributeError, "IMPORT_FAILED", self.client.distribute, self.layout)
        self.assertEqual(self.nodes.events[-2:], ["us2/remove", "close"])
        self.manager.stop_tunnel.assert_not_called()
        self.auditor.audit.assert_called_once_with(allow_unowned_tunnel=True, unowned_tunnel_pids=(123,))

    def test_local_verification_before_tunnel(self):
        (self.folder / "app.id").write_text(BAD_ID + "\n")
        self.error(BuildError, "ARCHIVE_INVALID", self.client.distribute, self.layout)
        self.session.assert_not_called()
        self.us1.assert_not_called()
        self.error(DistributeError, "RELEASE_INVALID", self.client.distribute, self.layout, self.root)

    def test_ssh_config_failure_still_audited(self):
        self.us1.side_effect = ConfigIsolationError("SSH_CONFIG_INVALID", "模拟校验失败")
        with self.assertRaises(ConfigIsolationError):
            self.client.distribute(self.layout)
        self.assertFalse(self.nodes.events)
        self.manager.stop_tunnel.assert_called_once_with(only_if_owned=True)
        self.auditor.audit.assert_called_once()

    def test_failed_audit_blocks_ledger_update(self):
        self.auditor.audit.return_value.clean = False
        self.error(AuditError, "RESIDUE_DETECTED", self.client.distribute, self.layout)
        self.assertEqual(self.entry, ledger.latest_built_release(self.layout))

    def test_wg_relay_one_upload_and_cleanup(self):
        self.client.distribute(self.layout, wg_relay=True)
        events = self.nodes.events
        self.assertEqual(events.count("us2/upload"), 1)
        self.assertNotIn("us1/upload", events)
        self.assertLess(events.index("us2/serve"), events.index("us1/curl"))
        self.assertLess(events.index("us1/curl"), events.index("us2/remove-nft"))
        self.assertLess(events.index("us1/sha"), events.index("us1/import"))
        request = self.nodes.scripts["curl"]
        self.assertIn("--interface wg0", request)
        self.assertIn("http://10.88.0.2:18444/app.tar", request)
        header = re.search(r"X-Transfer-Token: ([0-9a-f]{64})", request)[1]
        self.assertIn(header, self.nodes.scripts["serve"])
        self.assertNotIn(header, self.layout.ledger_file.read_text())

    def test_relay_failure_cleans_rule_and_both_staging_dirs(self):
        self.nodes.present.add("us2")
        self.nodes.fault = "curl"
        self.error(DistributeError, "TRANSFER_FAILED", self.client.distribute, self.layout, wg_relay=True)
        self.assertIn("us2/upload", self.nodes.events)
        self.assertNotIn("us1/import", self.nodes.events)
        self.assertEqual(self.nodes.events[-5:], ["us2/stop", "us2/remove-nft", "us2/remove",
                                                 "us1/remove", "close"])
        self.assertEqual(self.entry, ledger.latest_built_release(self.layout))

    def test_remote_cleanup_selects_only_own_firewall_handle(self):
        label = "k3s-ops-img.1234abcd"
        rules = [{"rule": {"handle": i, "comment": name}} for i, name in enumerate(["other", label])]
        with patch.object(subprocess, "check_output", return_value=encoded({"nftables": rules})), \
                patch.object(subprocess, "run") as run:
            _relay.remove_rule(label)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-2:], ["handle", "1"])


class RelayHelperTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "app.tar").write_bytes(b"verified archive")
        self.http = self.enterContext(patch.object(_relay, "HTTPServer"))
        self.server = self.http.return_value.__enter__.return_value
        self.server.server_port = 18444
        self.insert = self.enterContext(patch.object(subprocess, "run"))
        self.remove = self.enterContext(patch.object(_relay, "remove_rule"))
        self.enterContext(patch.object(_relay, "signal"))
        self.enterContext(patch.object(socket, "SO_BINDTODEVICE", 25, create=True))
        self.secret = os.urandom(32).hex()

    def request(self, source, key):
        handler = Mock(client_address=(source, 2000), path="/app.tar", server=self.server,
                       headers={"X-Transfer-Token": key}, wfile=io.BytesIO())
        self.http.call_args.args[1].do_GET(handler)
        return handler

    def test_only_authorized_peer_receives_archive(self):
        def requests():
            for source, key in [("10.88.0.3", self.secret), ("10.88.0.1", "")]:
                handler = self.request(source, key)
                handler.send_error.assert_called_once_with(403)
                self.assertFalse(handler.wfile.getvalue())
                self.assertFalse(self.server.complete)
            handler = self.request("10.88.0.1", self.secret)
            self.assertEqual(handler.wfile.getvalue(), b"verified archive")

        self.server.handle_request.side_effect = requests
        _relay.serve(self.root, self.secret)
        self.server.handle_request.assert_called_once()
        self.assertEqual(self.http.call_args.args[0], ("10.88.0.2", 0))
        args = self.insert.call_args.args[0]
        self.assertIn("iifname wg0 ip saddr 10.88.0.1 ip daddr 10.88.0.2 tcp dport 18444 accept",
                      " ".join(args))
        self.assertNotIn(self.secret, " ".join(args))
        self.remove.assert_called_once_with(self.root.name)

    def test_server_failure_removes_firewall_rule(self):
        self.server.handle_request.side_effect = OSError
        with self.assertRaises(OSError):
            _relay.serve(self.root, self.secret)
        self.remove.assert_called_once_with(self.root.name)
