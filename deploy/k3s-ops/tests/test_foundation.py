"""Isolated tests. No real tunnel, system kubeconfig or non-loopback endpoints."""

import base64
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from k3s_ops import config, errors, identity, tunnel
from k3s_ops.config import (
    LOOPBACK, PRODUCTION, TLS_NAME, OpsLayout, ViewConfig, atomic_write_0600,
    ensure_ops_dirs, load_expected_uids, load_or_init_view_config, load_runtime_state,
    parse_kubeconfig, save_runtime_state, validate_prod_kubeconfig,
)
from k3s_ops.errors import ConfigIsolationError, IdentityMismatchError, PrivilegeError, TunnelError


def encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def issue_certs(directory: Path) -> None:
    def openssl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=directory, check=True, capture_output=True,
                       env={"HOME": str(directory), "PATH": os.environ["PATH"]})

    options = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")
    openssl("req", "-x509", "-days", "1", *options, "-subj", "/CN=Offline CA",
            "-keyout", "ca.key", "-out", "ca.crt", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    for name in ("server", "client", "loopback"):
        openssl("req", "-new", *options, "-subj", f"/CN={name}",
                "-keyout", name + ".key", "-out", name + ".csr")
        role = "client" if name == "client" else "server"
        usage = f"extendedKeyUsage={role}Auth\nbasicConstraints=critical,CA:FALSE\n"
        if role == "server":
            ip = TLS_NAME if name == "server" else LOOPBACK
            usage += f"subjectAltName=IP:{ip}\n"
        (directory / "extensions").write_text(usage)
        openssl("x509", "-req", "-days", "1", "-in", name + ".csr", "-CA", "ca.crt",
                "-CAkey", "ca.key", "-CAcreateserial", "-extfile", "extensions", "-out", name + ".crt")


class Sandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"SUB2API_WG_BIN": "", "SSLKEYLOGFILE": ""}))
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.layout = OpsLayout(self.tmp / "prod")
        self.layout.base_dir.mkdir(mode=0o700)
        ensure_ops_dirs(self.layout)
        self.view = ViewConfig()
        self.path = self.layout.resolve_kubeconfig_path()
        self.bin = self.layout.base_dir / "bin/us2-wireguard"
        self.bin.parent.mkdir(mode=0o700)
        self.bin.touch(mode=0o700)

    def write(self, path: Path, text: str) -> None:
        atomic_write_0600(path, text.encode())

    def uids(self) -> None:
        self.layout.private_dir.mkdir(mode=0o700)
        self.layout.cluster_uid_file.parent.mkdir(mode=0o700)
        self.cluster, self.namespace = str(uuid4()), str(uuid4())
        self.write(self.layout.cluster_uid_file, self.cluster + "\n")
        self.write(self.layout.namespace_uid_file, self.namespace + "\n")


class LayoutTests(Sandbox):
    def test_root_platform_and_env(self) -> None:
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        for function in ("getuid", "geteuid"):
            with patch.object(os, function, return_value=0), self.assertRaises(PrivilegeError) as caught:
                config.ensure_operator_env(True)
            self.assertEqual(caught.exception.code, "NO_SUDO")
        with patch.dict(os.environ, {"SUDO_UID": ""}), self.assertRaises(PrivilegeError):
            config.ensure_operator_env(True)
        with patch.object(sys, "platform", "linux"):
            with self.assertRaises(PrivilegeError):
                config.ensure_operator_env()
            config.ensure_operator_env(True)
        self.assertEqual(os.umask(previous), 0o077)
        variables = {k: "x" for k in ("HTTP_PROXY", "https_proxy", "ALL_PROXY", "KUBERNETES_MASTER")}
        with patch.dict(os.environ, variables):
            env = config.clean_subprocess_env({"http_proxy": "x", "LC_ALL": "C"})
        self.assertFalse(set(variables) & env.keys())
        self.assertNotIn("http_proxy", env)
        self.assertEqual(env["LC_ALL"], "C")

    def test_path_isolation(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()
        (repo / ".git").touch()
        alias = self.tmp / "link"
        alias.symlink_to(self.layout.base_dir)
        for path in (self.tmp / "SUB2API-2A/sub", self.tmp / ".Kube", repo / "other",
                     Path(__file__).parent, alias):
            with self.subTest(path=path), self.assertRaises(ConfigIsolationError):
                OpsLayout(path)
        with patch.dict(os.environ, {"SUB2API_OPS_ROOT": str(self.layout.base_dir)}):
            self.assertEqual(OpsLayout(), self.layout)

    def test_unsafe_permissions_are_not_repaired(self) -> None:
        self.uids()
        for folder in (self.layout.base_dir, self.layout.private_dir, self.layout.ops_dir, self.layout.runtime_dir):
            folder.chmod(0o755)
            with self.assertRaises(ConfigIsolationError):
                ensure_ops_dirs(self.layout)
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755)
            folder.chmod(0o700)
        self.path.touch()
        self.path.chmod(0o644)
        with self.assertRaises(ConfigIsolationError):
            validate_prod_kubeconfig(self.layout)
        with self.assertRaises(ConfigIsolationError):
            self.write(self.path, "")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)
        with patch.object(os, "getuid", return_value=os.getuid() + 1), self.assertRaises(ConfigIsolationError):
            config.verify_controlled_dir(self.layout.base_dir)

    def test_symlinks_and_hardlinks(self) -> None:
        self.uids()
        backup = self.layout.private_dir / "kubeconfig"
        self.write(backup, "{}")
        self.assertEqual(self.layout.resolve_kubeconfig_path(), backup)
        self.path.symlink_to(self.tmp / "missing")
        self.assertEqual(self.layout.resolve_kubeconfig_path(), self.path)
        with self.assertRaises(ConfigIsolationError):
            validate_prod_kubeconfig(self.layout)
        self.path.unlink()
        os.link(backup, self.path)
        with self.assertRaises(ConfigIsolationError):
            config.verify_controlled_file(self.path)
        self.layout.k9s_dir.rmdir()
        self.layout.k9s_dir.symlink_to(self.layout.private_dir)
        with self.assertRaises(ConfigIsolationError):
            ensure_ops_dirs(self.layout)

    def test_binary(self) -> None:
        self.assertEqual(self.layout.resolve_wg_binary(), self.bin)
        alias = self.tmp / "alias"
        alias.symlink_to(self.bin)
        with self.assertRaises(ConfigIsolationError):
            self.layout.resolve_wg_binary(alias)
        for mode in (0o600, 0o777):
            self.bin.chmod(mode)
            with self.assertRaises(ConfigIsolationError):
                self.layout.resolve_wg_binary()

    def test_preference_and_transport_fallback_in_fake_home(self) -> None:
        home = self.tmp / "home"
        cached = home / ".local/share/sub2api-2a/cache/us2-wireguard"
        cached.parent.mkdir(parents=True)
        cached.touch(mode=0o700)
        with patch.object(config.pwd, "getpwuid", return_value=Mock(pw_dir=str(home))):
            layout = OpsLayout(self.layout.base_dir)
        self.assertEqual(layout.resolve_wg_binary(), self.bin)
        self.bin.unlink()
        self.assertEqual(layout.resolve_wg_binary(), cached)
        self.uids()
        for resolve, name in ((layout.resolve_ssh_config_path, "ssh_config"),
                              (layout.resolve_kubeconfig_path, "kubeconfig")):
            self.assertEqual(resolve(), layout.ops_dir / name)
            self.write(layout.private_dir / name, "")
            self.assertEqual(resolve(), layout.private_dir / name)
            self.write(layout.ops_dir / name, "")
            self.assertEqual(resolve(), layout.ops_dir / name)

    def test_registered_uids(self) -> None:
        self.uids()
        self.assertEqual(load_expected_uids(self.layout), (self.cluster, self.namespace))
        for value in (self.cluster, str(config.UUID(int=0)), "bad", str(uuid4()).replace("-", "")):
            self.write(self.layout.namespace_uid_file, value)
            with self.assertRaises(ConfigIsolationError):
                load_expected_uids(self.layout)
        self.layout.namespace_uid_file.unlink()
        self.assertEqual(load_expected_uids(self.layout), (self.cluster, None))
        self.layout.cluster_uid_file.parent.chmod(0o755)
        with self.assertRaises(ConfigIsolationError):
            load_expected_uids(self.layout)

    def test_view_and_state(self) -> None:
        self.assertEqual(load_or_init_view_config(self.layout), self.view)
        self.assertFalse(self.layout.view_config_file.exists())
        load_or_init_view_config(self.layout, persist=True)
        config.verify_controlled_file(self.layout.view_config_file)
        self.assertEqual(load_or_init_view_config(self.layout), self.view)
        for item in ({"namespace": "test"}, {"headlamp_port": 16443}, {"tunnel_api_port": 80},
                     {"tunnel_duration": "0m"}, {"tunnel_duration": "27h"}, {"expected_nodes": {}},
                     {"prometheus_remote_port": 65536}, {"tunnel_duration": "10s"}):
            self.write(self.layout.view_config_file, json.dumps(item))
            with self.assertRaises(ConfigIsolationError):
                load_or_init_view_config(self.layout)
        state = config.RuntimeState(headlamp_pid=100, forwarded_ports=[19090])
        save_runtime_state(self.layout, state)
        config.verify_controlled_file(self.layout.state_file)
        self.assertEqual(load_runtime_state(self.layout), state)
        self.write(self.layout.state_file, json.dumps({"tunnel_owned": "false"}))
        with self.assertRaises(ConfigIsolationError):
            load_runtime_state(self.layout)
        config.clear_runtime_state(self.layout)
        self.assertFalse(self.layout.state_file.exists())

    def test_atomic_update_failure(self) -> None:
        self.write(self.path, "old")
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            self.write(self.path, "new")
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(list(self.path.parent.glob(".*")), [])

    def test_dry_run_without_configuration(self) -> None:
        empty = OpsLayout(self.tmp / "absent")
        with patch.object(socket, "create_connection", side_effect=AssertionError):
            status, report = identity.establish_verified_session(empty, dry_run=True)
            self.assertTrue(status.dry_run and report.dry_run and report.verified)
            with self.assertRaises(ConfigIsolationError):
                identity.establish_verified_session(empty, dry_run=True, allow_missing_in_dry_run=False)
        self.assertFalse(empty.base_dir.exists())


class Certificates(Sandbox):
    @classmethod
    def setUpClass(cls) -> None:
        cls.certs = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        issue_certs(cls.certs)

    def setUp(self) -> None:
        super().setUp()
        self.uids()
        self.ca = (self.certs / "ca.crt").read_bytes()
        self.cert = (self.certs / "client.crt").read_bytes()
        self.key = (self.certs / "client.key").read_bytes()
        self.token = secrets.token_urlsafe()
        self.endpoint = {
            "server": f"https://{LOOPBACK}:{self.view.tunnel_api_port}",
            "tls-server-name": TLS_NAME, "certificate-authority-data": encode(self.ca),
        }
        self.auth = {"client-certificate-data": encode(self.cert), "client-key-data": encode(self.key)}
        self.context = {"namespace": PRODUCTION, "cluster": PRODUCTION, "user": PRODUCTION}
        self.doc = {
            "apiVersion": "v1", "kind": "Config", "current-context": PRODUCTION,
            "clusters": [{"cluster": self.endpoint, "name": PRODUCTION}],
            "contexts": [{"name": PRODUCTION, "context": self.context}],
            "users": [{"name": PRODUCTION, "user": self.auth}],
        }

    def save(self) -> None:
        self.write(self.path, json.dumps(self.doc))


class KubeTests(Certificates):
    def test_generated_yaml_and_json(self) -> None:
        self.save()
        parsed = validate_prod_kubeconfig(self.layout)
        self.assertEqual(parsed.client_key_pem, self.key)
        self.assertNotIn(encode(self.key), repr(parsed))
        ca = encode(self.ca)
        # Build a kubeconfig exclusively from ephemeral test credentials.
        lines = ["---", "# Kubernetes", "kind: Config", "preferences: {}", "clusters:",
                 "- cluster:", "    certificate-authority-data: |-", "      " + ca[:64],
                 "      " + ca[64:], "    server: " + self.endpoint["server"] + " # local",
                 "    tls-server-name: " + json.dumps(TLS_NAME), "  name: '" + PRODUCTION + "'",
                 "contexts:", "  - name: " + PRODUCTION, "    context:"]
        lines += [f"      {k}: {v}" for k, v in self.context.items()]
        lines += ["current-context: " + PRODUCTION, "users:", "- name: " + PRODUCTION, "  user:"]
        lines += [f"    {k}: {v}" for k, v in self.auth.items()]
        self.write(self.path, "\n".join(lines))
        self.assertEqual(validate_prod_kubeconfig(self.layout), parsed)

    def test_yaml_subset_and_duplicate_keys(self) -> None:
        raw = r"""a: 'it''s # ok' # note
b:
- 1
- true
- false
- ~
- null
- []
c: >-
  hello
  world
d: |
  foo
  bar
e: "line\nescape"
"""
        self.assertEqual(parse_kubeconfig(raw), {
            "a": "it's # ok", "b": [1, True, False, None, None, []],
            "c": "hello world", "d": "foo\nbar\n", "e": "line\nescape",
        })
        for invalid in ("", "- item", "a: '", "a: [", "a: 1\na: 2", '{"a":1,"a":2}',
                        "a:\n- key: 1\n  key: 2", "a: x\n  b: y", "a: ok\n---\na: y", "a: &here"):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigIsolationError) as caught:
                parse_kubeconfig(invalid)
            self.assertEqual(caught.exception.code, "KUBECONFIG_PARSE")

    def test_production_only(self) -> None:
        for target, change in (
            (self.context, {"namespace": "sub2api-2a"}), (self.context, {"user": "wrong"}),
            (self.doc, {"current-context": "sub2api-2a"}), (self.doc, {"contexts": self.doc["contexts"] * 2}),
            (self.doc, {"clusters": []}), (self.doc["users"][0], {"name": "test-2A"}),
            (self.endpoint, {"server": f"https://{TLS_NAME}:6443"}),
            (self.endpoint, {"tls-server-name": LOOPBACK}), (self.endpoint, {"tls-server-name": None}),
            (self.endpoint, {"insecure-skip-tls-verify": True}), (self.endpoint, {"proxy-url": ""}),
            (self.auth, {"exec": {}}), (self.auth, {"auth-provider": {}}),
            (self.auth, {"client-key-data": ""}), (self.auth, {"token": self.token + "\n"}),
        ):
            with patch.dict(target, change), self.assertRaises(ConfigIsolationError):
                self.save()
                validate_prod_kubeconfig(self.layout)
        for target, key in ((self.endpoint, "tls-server-name"), (self.auth, "client-key-data")):
            with patch.dict(target), self.assertRaises(ConfigIsolationError):
                target.pop(key)
                self.save()
                validate_prod_kubeconfig(self.layout)

    def test_material_files_and_token(self) -> None:
        self.endpoint.pop("certificate-authority-data")
        self.endpoint["certificate-authority"] = "ca"
        atomic_write_0600(self.path.parent / "ca", self.ca)
        self.auth.clear()
        for data, key in ((self.cert, "client-certificate"), (self.key, "client-key")):
            atomic_write_0600(self.path.parent / key, data)
            self.auth[key] = key
        self.save()
        self.assertEqual(validate_prod_kubeconfig(self.layout).client_cert_pem, self.cert)
        self.auth.clear()
        self.save()
        with self.assertRaises(ConfigIsolationError):
            validate_prod_kubeconfig(self.layout)
        self.auth["token"] = self.token
        self.save()
        self.assertEqual(validate_prod_kubeconfig(self.layout).bearer_token, self.token)
        self.auth.clear()
        self.auth["tokenFile"] = "auth"
        file = self.path.parent / "auth"
        self.write(file, self.token + "\n")
        self.save()
        self.assertEqual(validate_prod_kubeconfig(self.layout).bearer_token, self.token)
        file.chmod(0o644)
        with self.assertRaises(ConfigIsolationError):
            validate_prod_kubeconfig(self.layout)
        for ref in (str(self.tmp / "outside"), "../outside", "alias/auth"):
            if ref.startswith("alias"):
                (self.path.parent / "alias").symlink_to(self.tmp)
            self.auth["tokenFile"] = ref
            self.save()
            with self.assertRaises(ConfigIsolationError):
                validate_prod_kubeconfig(self.layout)


class FakeTunnel:
    """Fake clock, process table and loopback listener ownership."""

    def __init__(self, layout: OpsLayout, view: ViewConfig):
        self.time = 0.0
        self.pids: list[int] = []
        self.ports: dict[int, int] = {}
        self.signals = []
        self.stubborn = False
        self.process = Mock(pid=101)
        self.process.poll.side_effect = lambda: None if 101 in self.pids else 0
        self.process.terminate.side_effect = lambda: self.signal(101, signal.SIGTERM)
        self.spawn = Mock(side_effect=self.start)
        self.manager = tunnel.TunnelManager(
            layout, view, wg_finder=lambda: self.pids.copy(), port_prober=lambda p: p in self.ports,
            port_owner_checker=lambda p: self.ports.get(p), spawner=self.spawn, killer=self.signal,
            clock=lambda: self.time, sleeper=self.sleep,
        )

    def start(self, *args, **kwargs):
        self.pids.append(101)
        return self.process

    def sleep(self, seconds: float) -> None:
        self.time += seconds
        if 101 in self.pids:
            self.listen(101)

    def listen(self, pid: int) -> None:
        self.ports = dict.fromkeys(self.manager.ports, pid)

    def signal(self, pid: int, sig: int) -> None:
        self.signals.append((pid, sig))
        if not self.stubborn or sig == signal.SIGKILL:
            self.pids.remove(pid)
            self.ports = {port: owner for port, owner in self.ports.items() if owner != pid}


class TunnelTests(Sandbox):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeTunnel(self.layout, self.view)
        self.manager = self.fake.manager

    def test_reuse_then_stop_external(self) -> None:
        self.fake.pids.append(202)
        self.fake.listen(202)
        status = self.manager.ensure_tunnel()
        self.assertTrue(status.ports_ready and status.reused)
        self.assertFalse(status.owned)
        self.assertTrue(self.manager.stop_tunnel(only_if_owned=True)["skipped_unowned"])
        self.assertEqual(self.fake.signals, [])
        self.fake.spawn.assert_not_called()
        self.assertTrue(self.manager.stop_tunnel()["stopped"])
        self.assertEqual(self.fake.signals, [(202, signal.SIGTERM)])

    def test_owned_lifecycle(self) -> None:
        status = self.manager.ensure_tunnel()
        self.assertTrue(status.owned and status.ports_ready and not status.reused)
        args, kwargs = self.fake.spawn.call_args
        self.assertEqual(args[0], [str(self.bin), "-duration", self.view.tunnel_duration])
        self.assertEqual(kwargs["env"], {"HOME": str(self.layout.home_dir), "PATH": "/usr/bin:/bin"})
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(all(kwargs[k] == subprocess.DEVNULL for k in ("stdin", "stdout", "stderr")))
        state = load_runtime_state(self.layout)
        self.assertTrue(state.tunnel_owned and state.tunnel_started_at)
        self.assertTrue(self.manager.ensure_tunnel().owned)
        self.assertTrue(self.manager.stop_tunnel(only_if_owned=True)["stopped"])
        self.assertIsNone(load_runtime_state(self.layout).tunnel_pid)
        self.assertEqual(self.fake.pids, [])
        self.assertEqual(self.fake.ports, {})

    def test_stop_escalates_but_respects_ownership(self) -> None:
        self.manager.ensure_tunnel()
        self.fake.stubborn = True
        self.fake.pids.append(202)
        with self.assertRaises(TunnelError):
            self.manager.stop_tunnel(only_if_owned=True, stop_timeout=0.2)
        self.assertEqual(self.fake.signals, [(101, signal.SIGTERM), (101, signal.SIGKILL)])
        self.assertEqual(self.fake.pids, [202])
        self.assertFalse(load_runtime_state(self.layout).tunnel_owned)

    def test_degraded_and_conflict(self) -> None:
        self.fake.ports[self.view.tunnel_ssh_port] = 333
        for pids in ([], [202]):
            self.fake.pids = pids
            with self.assertRaises(TunnelError) as caught:
                self.manager.ensure_tunnel()
            self.assertEqual(caught.exception.code, "PORT_CONFLICT")
        self.fake.ports.clear()
        with self.assertRaises(TunnelError) as caught:
            self.manager.ensure_tunnel()
        self.assertEqual(caught.exception.code, "TUNNEL_DEGRADED")
        self.assertEqual(self.fake.time, 1.5)
        self.fake.spawn.assert_not_called()

    def test_start_failure_cleanup(self) -> None:
        with self.assertRaises(TunnelError) as caught:
            self.manager.ensure_tunnel(startup_timeout=0)
        self.assertEqual(caught.exception.code, "TUNNEL_START_FAILED")
        self.assertFalse(self.fake.pids)
        self.fake.process.poll.side_effect = None
        self.fake.process.poll.return_value = 1
        with self.assertRaises(TunnelError) as caught:
            self.manager.ensure_tunnel()
        self.assertEqual(caught.exception.code, "TUNNEL_START_FAILED")
        self.assertEqual(self.fake.signals, [(101, signal.SIGTERM)])

    def test_dry_run_has_no_side_effects(self) -> None:
        self.manager.find = self.manager.probe = Mock(side_effect=AssertionError)
        with patch.object(tunnel, "load_runtime_state", side_effect=AssertionError):
            self.assertTrue(self.manager.ensure_tunnel(dry_run=True).dry_run)
            self.assertTrue(self.manager.stop_tunnel(dry_run=True)["dry_run"])
        self.assertFalse(self.layout.state_file.exists())
        self.fake.spawn.assert_not_called()

    def test_listener_requires_loopback(self) -> None:
        port = self.view.tunnel_api_port
        fields = ["p101", "cus2-wireguard", f"n{LOOPBACK}:{port}"]
        with patch.object(tunnel, "_query", return_value=fields):
            self.assertEqual(tunnel._listener(port), 101)
            fields[-1] = f"n*:{port}"
            self.assertIsNone(tunnel._listener(port))

    def test_split_listeners_are_not_reused(self) -> None:
        self.fake.pids = [201, 202]
        self.fake.ports = dict(zip(self.manager.ports, self.fake.pids))
        with self.assertRaises(TunnelError) as caught:
            self.manager.ensure_tunnel()
        self.assertEqual(caught.exception.code, "PORT_CONFLICT")
        self.fake.spawn.assert_not_called()

    def test_start_state_failure_cleans_up_child(self) -> None:
        with patch.object(tunnel, "save_runtime_state", side_effect=OSError), self.assertRaises(OSError):
            self.manager.ensure_tunnel()
        self.assertFalse(self.fake.pids)
        self.assertFalse(self.fake.ports)


class IdentityTests(Certificates):
    def setUp(self) -> None:
        super().setUp()
        self.requests = []
        self.status_code = 200
        self.observed = []
        self.ready = {"conditions": [{"type": "Ready", "status": "True"}]}
        self.nodes = [{
            "metadata": {"name": name, "labels": {"sub2api.io/site": name}},
            "status": {**self.ready, "addresses": [{"type": "InternalIP", "address": ip}],
                       "nodeInfo": {"kubeletVersion": "test"}},
        } for name, ip in self.view.expected_nodes.items()]
        self.ns = {"name": PRODUCTION, "uid": self.namespace, "labels": {}}
        self.system = {"name": "kube-system", "uid": self.cluster}
        self.docs = {
            identity._SYSTEM: {"kind": "Namespace", "metadata": self.system},
            identity._NAMESPACE: {"kind": "Namespace", "metadata": self.ns, "status": {"phase": "Active"}},
            identity._NODES: {"items": self.nodes},
            identity._PODS: {"items": [{
                "metadata": {"name": name},
                "spec": {"nodeName": "us1", "containers": [{"image": "app:test", "env": [self.token]}],
                         "volumes": [{"secret": self.token}]},
                "status": {**self.ready, "phase": "Running", "containerStatuses": [
                    {"restartCount": 1}, {"restartCount": 2}]},
            } for name in ("prod-app-a-abc", "prod-app-b-xyz", "prod-pg-0", "prod-redis-0",
                           "prod-pg-01", "unrelated")]},
        }
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                test.requests.append(self.path)
                test.observed.append((bool(self.connection.getpeercert()),
                                      list(test.layout.runtime_dir.glob("*.pem")),
                                      self.headers.get("Authorization") == "Bearer " + test.token))
                data = json.dumps(test.docs.get(self.path, {})).encode()
                self.send_response(test.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = self.enterContext(HTTPServer((LOOPBACK, 0), Handler))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_context = ctx
        ctx.load_cert_chain(self.certs / "server.crt", self.certs / "server.key")
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cafile=self.certs / "ca.crt")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.view = replace(self.view, tunnel_api_port=server.server_port)
        self.write(self.layout.view_config_file, json.dumps(asdict(self.view)))
        self.endpoint["server"] = f"https://{LOOPBACK}:{server.server_port}"
        self.auth["token"] = self.token
        self.save()
        self.fake = FakeTunnel(self.layout, self.view)

    def session(self, **kwargs):
        return identity.establish_verified_session(self.layout, tunnel_mgr=self.fake.manager, **kwargs)

    def test_mtls_and_summaries(self) -> None:
        create = socket.create_connection

        def checked_connect(address, *args, **kwargs):
            self.assertEqual(address, (LOOPBACK, self.view.tunnel_api_port))
            self.assertFalse(list(self.layout.runtime_dir.glob("*.pem")))
            return create(address, *args, **kwargs)

        with patch.object(socket, "create_connection", side_effect=checked_connect):
            status, report = self.session()
        self.assertTrue(status.owned and report.verified)
        self.assertEqual(self.requests, list(self.docs))
        self.assertEqual(self.observed, [(True, [], True)] * 4)
        self.assertEqual(report.cluster_uid, self.cluster)
        self.assertEqual(report.namespace_uid, self.namespace)
        self.assertEqual({n.name: n.internal_ip for n in report.nodes}, self.view.expected_nodes)
        self.assertTrue(all(n.ready and n.name == n.site_label for n in report.nodes))
        self.assertEqual(len(report.core_pods), 4)
        self.assertEqual(report.core_pods[0], identity.PodSummary(
            "prod-app-a-abc", "us1", "Running", True, 3, ("app:test",)))
        self.assertNotIn(self.token, repr(report))
        self.assertEqual(load_runtime_state(self.layout).verified_cluster_uid, self.cluster)
        self.assertFalse(self.session(include_pods=False)[1].core_pods)
        self.assertEqual(self.requests.count(identity._PODS), 1)

    def test_rollback_after_uid_mismatch(self) -> None:
        self.system["uid"] = str(uuid4())
        with self.assertRaises(IdentityMismatchError) as caught:
            self.session()
        self.assertEqual(caught.exception.code, "CLUSTER_UID_MISMATCH")
        self.assertEqual(self.requests, [identity._SYSTEM])
        self.assertEqual(self.fake.signals, [(101, signal.SIGTERM)])
        self.assertFalse(self.fake.pids)
        self.assertIsNone(load_runtime_state(self.layout).verified_cluster_uid)

    def test_trusted_loopback_san_is_not_production(self) -> None:
        self.server_context.load_cert_chain(self.certs / "loopback.crt", self.certs / "loopback.key")
        with self.assertRaises(IdentityMismatchError) as caught:
            self.session()
        self.assertEqual(caught.exception.code, "API_FAILURE")
        self.assertFalse(self.requests)
        self.assertFalse(self.fake.pids)

    def test_key_logging_rejected_offline(self) -> None:
        log = self.tmp / "log"
        with patch.dict(os.environ, {"SSLKEYLOGFILE": str(log)}), self.assertRaises(ConfigIsolationError):
            self.session()
        self.assertFalse(log.exists())
        self.fake.spawn.assert_not_called()

    def test_namespace_and_topology_failures_keep_reused_tunnel(self) -> None:
        self.fake.pids.append(202)
        self.fake.listen(202)
        for obj, change, code in (
            (self.ns, {"labels": {"sub2api.io/phase": "2a"}}, "TEST_ENV_DETECTED"),
            (self.ns, {"uid": str(uuid4())}, "NAMESPACE_UID_MISMATCH"),
            (self.docs[identity._NODES], {"items": self.nodes[1:]}, "NODE_TOPOLOGY_MISMATCH"),
            (self.nodes[0]["metadata"]["labels"], {"sub2api.io/site": "us2"}, "NODE_TOPOLOGY_MISMATCH"),
            (self.nodes[0]["metadata"]["labels"], {"sub2api.io/phase": "2a"}, "TEST_ENV_DETECTED"),
            (self.nodes[0]["status"]["addresses"][0], {"address": TLS_NAME}, "NODE_TOPOLOGY_MISMATCH"),
        ):
            with patch.dict(obj, change), self.assertRaises(IdentityMismatchError) as caught:
                self.session()
            self.assertEqual(caught.exception.code, code)
        self.assertFalse(self.fake.signals)
        self.assertNotIn(identity._PODS, self.requests)

    def test_no_redirect_or_mutating_requests(self) -> None:
        verifier = identity.ClusterIdentityVerifier(self.layout)
        with self.assertRaises(IdentityMismatchError):
            verifier._get_json(identity._SYSTEM, "POST")
        self.status_code = 302
        with self.assertRaises(IdentityMismatchError) as caught:
            self.session()
        self.assertEqual(caught.exception.code, "API_STATUS")
        self.assertEqual(self.requests, [identity._SYSTEM])

    def test_local_validation_and_key_cleanup_before_start(self) -> None:
        self.path.chmod(0o644)
        for dry in (False, True):
            with self.assertRaises(ConfigIsolationError):
                self.session(dry_run=dry)
        self.path.chmod(0o600)
        self.auth["client-key-data"] = encode((self.certs / "server.key").read_bytes())
        self.save()
        with self.assertRaises(ConfigIsolationError):
            self.session()
        self.assertFalse(list(self.layout.runtime_dir.glob("*.pem")))
        self.fake.spawn.assert_not_called()
        self.assertFalse(self.requests)

    def test_unexpected_failure_also_rolls_back(self) -> None:
        with patch.object(identity.ClusterIdentityVerifier, "verify", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.session()
        self.assertEqual(self.fake.signals, [(101, signal.SIGTERM)])


class RedactionTests(unittest.TestCase):
    def test_sanitize(self) -> None:
        secret = secrets.token_hex(20)
        while True:
            ip = IPv4Address(secrets.randbits(32))
            if ip.is_global:
                public = str(ip)
                break
        label = "SAMPLE"
        pem = f"-----BEGIN {label}-----\n{secret}\n-----END {label}-----"
        text = " ".join((pem, "Bearer " + secret, "sk-" + secret, "token=" + secret,
                         "AGE-SECRET-KEY-1" + secret.upper(), "token: " + secret, public, LOOPBACK,
                         *ViewConfig().expected_nodes.values()))
        safe = str(errors.OpsError("TEST", text, "Bearer " + secret))
        self.assertNotIn(secret, safe.lower())
        self.assertNotIn(public, safe)
        self.assertIn("[REDACTED-PEM]", safe)
        self.assertIn("[REDACTED-PUBLIC-IP]", safe)
        self.assertEqual(safe.count("[REDACTED-SECRET]"), 6)
        self.assertNotIn(secret, errors.redact_sensitive("token: Bearer " + secret))
        for address in (LOOPBACK, *ViewConfig().expected_nodes.values()):
            self.assertIn(address, safe)
