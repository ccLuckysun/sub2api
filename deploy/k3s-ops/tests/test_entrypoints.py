"""Offline lifecycle tests with simulated processes and private Unix sockets."""

from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from k3s_ops import _process, cleanup, cli, shortcuts
from k3s_ops.cleanup import AuditReport, ZeroResidueAuditor, shutdown_and_audit
from k3s_ops.config import (
    LOOPBACK, PRODUCTION, TLS_NAME, OpsLayout, RuntimeState, ValidatedKubeconfig, ViewConfig,
    atomic_write_0600, ensure_ops_dirs, load_runtime_state, save_runtime_state,
    verify_controlled_dir, verify_controlled_file,
)
from k3s_ops.errors import AuditError, ConfigIsolationError, ForwardError, LauncherError
from k3s_ops.headlamp import HeadlampManager
from k3s_ops.identity import establish_verified_session
from k3s_ops.shortcuts import K9sLauncher, MonitoringForwarder, validate_prod_ssh_config


class Offline(unittest.TestCase):
    def setUp(self):
        # Short even with the macOS /private prefix.
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        self.layout = OpsLayout(root)
        self.view = ViewConfig()
        ensure_ops_dirs(self.layout)
        self.enterContext(patch.dict(os.environ, {"SUB2API_OPS_ROOT": str(root),
                                                 "KUBECONFIG": "ignored", "HTTPS_PROXY": "ignored"}))
        self.bin = root / "client"
        self.bin.touch(mode=0o700)
        self.kube = ValidatedKubeconfig(
            self.layout.resolve_kubeconfig_path(), PRODUCTION, PRODUCTION, PRODUCTION,
            PRODUCTION, f"https://{LOOPBACK}:16443", LOOPBACK, 16443, TLS_NAME, b"")
        self.sock = self.layout.runtime_dir / "ctl.sock"
        self.now = 0.0
        self.ports = {}
        self.pids = set()
        self.spawner = Mock(side_effect=self.spawn)
        self.killer = Mock(side_effect=self.kill)
        self.hooks = dict(spawner=self.spawner, killer=self.killer,
                          clock=lambda: self.now, sleeper=self.sleep, pid_checker=self.pids.__contains__,
                          port_prober=self.ports.__contains__, port_owner_checker=self.ports.get)
        self.state = RuntimeState(verified_cluster_uid=str(uuid4()))
        save_runtime_state(self.layout, self.state)
        self.block_start = False

    def sleep(self, seconds):
        self.now += seconds

    def unix_socket(self, path):
        sock = self.enterContext(socket.socket(socket.AF_UNIX))
        sock.bind(str(path))
        return sock

    def spawn(self, argv, **kwargs):
        pid = 100 + self.spawner.call_count
        self.pids.add(pid)
        proc = Mock(pid=pid)
        proc.poll.side_effect = lambda: None if pid in self.pids else 0
        proc.terminate.side_effect = lambda: self.kill(pid, signal.SIGTERM)
        if argv[0] == str(self.bin):
            if not self.block_start:
                self.ports[14466] = pid + 100
                self.pids.add(pid + 100)
        else:
            self.unix_socket(self.sock).close()
        return proc

    def kill(self, pid, sig):
        self.pids.discard(pid)
        for port, owner in list(self.ports.items()):
            if owner == pid:
                del self.ports[port]

    def client_env(self, invoked):
        args, kwargs = invoked.call_args
        argv = args[0]
        self.assertNotIn("kubeconfig", " ".join(argv).lower())
        self.assertNotIn("--token", argv)
        self.assertEqual(kwargs["env"]["KUBECONFIG"], str(self.kube.path))
        self.assertNotIn("HTTPS_PROXY", kwargs["env"])
        return argv, kwargs["env"]

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, "--json"])
        return code, json.loads(out.getvalue() or err.getvalue())


class DesktopTests(Offline):
    def setUp(self):
        super().setUp()
        self.desktop = HeadlampManager(self.layout, self.view, binary_resolver=lambda: self.bin,
                                       **self.hooks)

    def test_isolated_headlamp_reuse_and_stop_server(self):
        first = self.desktop.launch(self.kube, headless=True)
        self.assertFalse(first.reused)
        argv, env = self.client_env(self.spawner)
        self.assertEqual(env["SHELL"], "/bin/sh")
        self.assertEqual(env["HEADLAMP_CONFIG_KUBECONFIG"], str(self.kube.path))
        app = self.layout.headlamp_dir / "app-data"
        verify_controlled_dir(app)
        self.assertEqual(argv, [str(self.bin), f"--user-data-dir={app}", "--port=14466", "--headless"])
        kwargs = self.spawner.call_args.kwargs
        self.assertTrue(kwargs["start_new_session"])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(kwargs[stream], subprocess.DEVNULL)
        verify_controlled_file(self.layout.state_file)
        self.assertEqual(load_runtime_state(self.layout).headlamp_pid, first.pid)
        self.assertTrue(self.desktop.launch(self.kube).reused)
        self.assertTrue(self.desktop.inspect_status()["running"])
        self.spawner.assert_called_once()
        self.desktop.stop()
        self.assertFalse(self.pids or self.ports)
        self.assertIsNone(load_runtime_state(self.layout).headlamp_pid)

    def test_recycled_pid_and_unrelated_listener(self):
        self.state.headlamp_pid = 601
        save_runtime_state(self.layout, self.state)
        self.ports[14466] = 801
        with self.assertRaises(LauncherError) as error:
            self.desktop.launch(self.kube)
        self.assertEqual(error.exception.code, "HEADLAMP_PORT_CONFLICT")
        with self.assertRaises(LauncherError):
            self.desktop.stop(stop_timeout=0)
        self.killer.assert_not_called()
        self.spawner.assert_not_called()

    def test_name_and_user_check(self):
        for uid, name, expected in ((os.getuid(), "Headlamp", True),
                                    (os.getuid(), "headlamp-server", True),
                                    (0, "Headlamp", False), (os.getuid(), "unrelated", False)):
            with patch.object(_process, "_query", return_value=[f"{uid} S /bin/{name} {name}"]):
                self.assertEqual(HeadlampManager(self.layout, self.view).alive(101), expected)

    def test_escalation_rechecks_pid(self):
        self.state.headlamp_pid = 501
        save_runtime_state(self.layout, self.state)
        self.pids.add(501)
        self.killer.side_effect = lambda pid, sig: sig == signal.SIGKILL and self.kill(pid, sig)
        self.desktop.stop(stop_timeout=0)
        self.assertEqual(self.killer.call_args_list, [call(501, signal.SIGTERM), call(501, signal.SIGKILL)])

    def test_binary_checks_and_session_required(self):
        save_runtime_state(self.layout, RuntimeState())
        with self.assertRaises(LauncherError):
            self.desktop.launch()
        for mode in (0o600, 0o777, 0o775):
            self.bin.chmod(mode)
            with self.assertRaises(LauncherError):
                self.desktop.launch(self.kube)
        self.bin.unlink()
        self.bin.symlink_to("/bin/sh")
        with self.assertRaises(LauncherError):
            self.desktop.launch(self.kube)
        self.spawner.assert_not_called()

    def test_timeout_stops_child(self):
        self.block_start = True
        with self.assertRaises(LauncherError) as error:
            self.desktop.launch(self.kube, startup_timeout=0.1)
        self.assertEqual(error.exception.code, "HEADLAMP_START_FAILED")
        self.assertFalse(self.pids)

    def test_state_failure_reaps_embedded_server(self):
        with patch("k3s_ops.headlamp.save_runtime_state", side_effect=OSError), self.assertRaises(OSError):
            self.desktop.launch(self.kube)
        self.assertFalse(self.ports or self.pids)

    def test_k9s_readonly_and_write(self):
        run = Mock(return_value=Mock(returncode=0))
        k9s = K9sLauncher(self.layout, self.view, runner=run, binary_resolver=lambda: self.bin)
        self.assertEqual(k9s.run(self.kube)["exit_code"], 0)
        argv, env = self.client_env(run)
        self.assertEqual(argv[1:4], ["--readonly", "-n", PRODUCTION])
        self.assertEqual(env["K9S_CONFIG_DIR"], str(self.layout.k9s_dir / "config"))
        for name in ("config", "state", "data", "logs", "dumps"):
            verify_controlled_dir(self.layout.k9s_dir / name)
        k9s.run(self.kube, all_namespaces=True, writable=True, resource_cmd="deployments")
        argv, _ = self.client_env(run)
        self.assertEqual(argv[1:3], ["--write", "-A"])
        self.assertEqual(argv[-2:], ["-c", "deployments"])
        for invalid in ("", "a b", "p;ls", "a" * 41):
            with self.assertRaises(LauncherError):
                k9s.run(None, resource_cmd=invalid, dry_run=True)

    def test_offline_without_files(self):
        self.bin.unlink()
        self.assertTrue(self.desktop.launch(dry_run=True).dry_run)
        self.assertTrue(self.desktop.stop(dry_run=True)["stopped"])
        self.assertEqual(K9sLauncher(self.layout, self.view).run(None, dry_run=True)["mode"], "readonly")
        self.assertFalse(list(self.layout.k9s_dir.iterdir()) + list(self.layout.headlamp_dir.iterdir()))
        self.spawner.assert_not_called()


class SSHConfigTests(Offline):
    def setUp(self):
        super().setUp()
        self.cfg = self.layout.resolve_ssh_config_path()
        self.identity = self.layout.base_dir / "identity"
        hosts = self.layout.base_dir / "hosts"
        for path in (hosts, self.identity):
            atomic_write_0600(path, b"")
        self.text = (f"HostName {LOOPBACK}\nPort 22882\nStrictHostKeyChecking yes\n"
                     f"PreferredAuthentications publickey\nIdentityFile {self.identity}\n"
                     f"UserKnownHostsFile {hosts}\n")
        atomic_write_0600(self.cfg, self.text.encode())
        self.result = Mock(returncode=0, stdout=self.text.replace("yes", "true"))
        self.runner = Mock(return_value=self.result)

    def validate(self):
        return validate_prod_ssh_config(self.layout, self.view, runner=self.runner)

    def test_effective_config(self):
        self.assertEqual(self.validate(), self.cfg)
        self.assertEqual(self.runner.call_args.args[1],
                         ["/usr/bin/ssh", "-F", str(self.cfg), "-G", self.view.ssh_host_alias])
        for original, wrong in ((LOOPBACK, "localhost"), ("22882", "22"), ("yes", "ask"),
                                ("publickey", "publickey,password"), ("identity", "sub2api-2a/id")):
            self.result.stdout = self.text.replace(original, wrong)
            with self.assertRaises(ConfigIsolationError):
                self.validate()

    def test_forbidden_directives_rejected_before_ssh(self):
        for extra in ("ProxyJump hop", "ProxyCommand=cmd", "RemoteForward 12 34",
                      "DynamicForward 1234", "LocalForward 12 34", "Include other",
                      "Match exec true", "IdentityFile ~/sub2api-2a/file",
                      "UserKnownHostsFile ~/sub2api-2a/file"):
            atomic_write_0600(self.cfg, (self.text + extra).encode())
            with self.assertRaises(ConfigIsolationError):
                self.validate()
        self.runner.assert_not_called()

    def test_permissions_and_hardlink(self):
        for path in (self.cfg, self.identity):
            path.chmod(0o644)
            with self.assertRaises(ConfigIsolationError):
                self.validate()
            path.chmod(0o600)
        os.link(self.identity, self.layout.base_dir / "copy")
        with self.assertRaises(ConfigIsolationError):
            self.validate()
        self.runner.assert_not_called()


class ForwardTests(Offline):
    def setUp(self):
        super().setUp()
        self.control = Mock(side_effect=self.mux)
        self.validator = Mock(return_value=self.layout.resolve_ssh_config_path())
        self.forward = MonitoringForwarder(self.layout, self.view, control_runner=self.control,
                                             validator=self.validator, **self.hooks)

    def mux(self, layout, argv):
        operation = argv[argv.index("-O") + 1]
        if operation == "forward" and not self.block_start:
            for value in argv:
                if value.startswith(LOOPBACK + ":"):
                    self.ports[int(value.split(":")[1])] = max(self.pids)
        return Mock(returncode=0 if self.pids else 1)

    def test_start_reuse_upgrade_and_stop(self):
        first = self.forward.start("prometheus")
        self.assertFalse(first.reused)
        self.assertTrue(self.forward.start("prometheus").reused)
        self.spawner.assert_called_once()
        second = self.forward.start()
        self.assertNotEqual(first.pid, second.pid)
        self.assertTrue(self.forward.start("alertmanager").reused)
        self.assertTrue(self.forward.inspect_status()["running"])
        self.assertEqual(self.spawner.call_count, 2)
        argv = self.spawner.call_args.args[0]
        self.assertIn("-M", argv)
        self.assertNotIn("-f", argv)
        self.assertIn("ClearAllForwardings=yes", argv)
        pairs = [f"{LOOPBACK}:{port}:{LOOPBACK}:{port}" for port in (19090, 19093)]
        for pair in pairs:
            self.assertEqual(argv[argv.index(pair) - 1], "-L")
        self.assertTrue(any("forward" in a.args[1] and set(pairs) <= set(a.args[1])
                            for a in self.control.call_args_list))
        self.assertEqual(set(self.spawner.call_args.kwargs["env"]), {"HOME", "PATH"})
        self.assertLess(len(str(self.sock).encode()), 100)
        self.assertEqual(load_runtime_state(self.layout).forwarded_ports, [19090, 19093])
        self.forward.stop()
        self.assertTrue(any("exit" in a.args[1] for a in self.control.call_args_list))
        self.killer.assert_called_with(second.pid, signal.SIGTERM)
        self.assertFalse(self.sock.exists() or self.pids or self.ports)
        self.assertFalse(load_runtime_state(self.layout).forwarded_ports)

    def test_stale_socket_conflict_and_timeout(self):
        self.unix_socket(self.sock).close()
        self.ports[19090] = 500
        with self.assertRaises(ForwardError) as error:
            self.forward.start()
        self.assertEqual(error.exception.code, "FORWARD_PORT_CONFLICT")
        self.assertFalse(self.sock.exists())
        self.ports.clear()
        self.block_start = True
        with self.assertRaises(ForwardError) as error:
            self.forward.start(startup_timeout=0.2)
        self.assertEqual(error.exception.code, "FORWARD_START_FAILED")
        self.assertFalse(self.sock.exists() or self.pids)

    def test_restore_missing_state_from_live_control_master(self):
        first = self.forward.start()
        self.layout.state_file.unlink()
        restored = self.forward.start("prometheus")
        self.assertTrue(restored.reused)
        self.assertEqual(restored.pid, first.pid)
        self.assertEqual(load_runtime_state(self.layout).forwarded_ports, [19090, 19093])
        self.spawner.assert_called_once()
        self.forward.stop()
        self.assertFalse(self.ports or self.pids)

    def test_failed_upgrade_does_not_close_existing_forward_on_conflict(self):
        first = self.forward.start("prometheus")
        self.ports[19093] = 999
        with self.assertRaises(ForwardError):
            self.forward.start()
        self.assertEqual(self.ports[19090], first.pid)
        self.killer.assert_not_called()

    def test_recycled_pid_and_invalid_socket(self):
        self.state.ssh_forward_pid = 700
        save_runtime_state(self.layout, self.state)
        self.forward.stop()
        self.killer.assert_not_called()
        self.sock.symlink_to(self.bin)
        with self.assertRaises(ConfigIsolationError):
            self.forward.start()
        self.assertTrue(self.sock.is_symlink())

    def test_dry_run_and_path_limit(self):
        self.assertTrue(self.forward.start(dry_run=True).dry_run)
        self.assertTrue(self.forward.stop(dry_run=True)["stopped"])
        long = OpsLayout(self.layout.base_dir / ("长" * 40))
        with self.assertRaises(ForwardError) as error:
            MonitoringForwarder(long, self.view).start(dry_run=True)
        self.assertEqual(error.exception.code, "SOCKET_PATH_TOO_LONG")
        self.validator.assert_not_called()
        self.control.assert_not_called()
        self.spawner.assert_not_called()


class AuditTests(Offline):
    def setUp(self):
        super().setUp()
        self.wg = []
        self.ssh = []
        self.inspector = Mock(side_effect=lambda ports: {p: n for p, n in self.ports.items() if p in ports})
        self.audit = ZeroResidueAuditor(self.layout, wg_finder=lambda: self.wg,
                                        port_inspector=self.inspector,
                                        ssh_proc_finder=lambda *_: self.ssh)
        self.forward, self.desktop, self.tunnel = Mock(), Mock(), Mock()
        self.tunnel.stop_tunnel.return_value = {"stopped": True, "skipped_unowned": False}

    def shutdown(self, **kwargs):
        return shutdown_and_audit(self.layout, forwarder=self.forward, headlamp=self.desktop,
                                  tunnel_mgr=self.tunnel, auditor=self.audit, **kwargs)

    def test_independent_residues_and_old_ports(self):
        self.state.headlamp_port = 14567
        self.state.forwarded_ports = [19099]
        save_runtime_state(self.layout, self.state)
        self.assertTrue(self.audit.audit().clean)
        self.inspector.assert_called_with({16443, 22882, 18443, 14466, 19090, 19093, 14567, 19099})
        for group in (self.wg, self.ssh):
            group.append(555)
            self.assertFalse(self.audit.audit().clean)
            group.clear()
        self.ports[19099] = "unknown"
        self.assertFalse(self.audit.audit().clean)
        self.ports.clear()
        self.unix_socket(self.sock).close()
        self.assertEqual(self.audit.audit().ssh_sockets, ("ops/runtime/ctl.sock",))
        self.sock.unlink()
        for name in ("test.pem", ".temp"):
            path = self.layout.runtime_dir / name
            path.touch()
            report = self.audit.audit()
            self.assertFalse(report.clean)
            self.assertEqual(report.temp_files, ("ops/runtime/" + name,))
            path.unlink()
        self.assertTrue(self.audit.audit().clean)

    def test_probe_and_lsof_and_ssh_detection(self):
        with patch.object(cleanup, "listening", side_effect=[[], ["p33", "cssh", "n*:19093"]]), \
                patch.object(cleanup, "_probe", side_effect=[True, False]):
            self.assertEqual(set(cleanup._inspect_ports({19090, 19093})), {19090, 19093})
        with patch.object(cleanup, "_query", return_value=[
            f" 12 /usr/bin/ssh ssh -F {self.layout.base_dir}/test",
            " 13 ssh ssh -p 22 elsewhere", " 14 /bin/echo echo ctl.sock",
            " 15 ssh ssh 127.0.0.1:22882", f" 16 ssh ssh {self.view.ssh_host_alias}",
        ]):
            self.assertEqual(cleanup._ssh_pids(self.layout, self.view), (12, 15, 16))

    def test_shutdown_order(self):
        events = []
        self.unix_socket(self.sock).close()
        pem = self.layout.runtime_dir / "temp.pem"
        pem.touch()
        self.forward.stop.side_effect = lambda **_: events.append("forward")
        self.desktop.stop.side_effect = lambda **_: events.append("desktop")

        def stop(**kwargs):
            self.assertFalse(pem.exists() or self.sock.exists())
            events.append("tunnel")
            return {"stopped": True}

        self.tunnel.stop_tunnel.side_effect = stop
        original = self.audit.audit

        def check(**kwargs):
            self.assertFalse(self.layout.state_file.exists())
            events.append("audit")
            return original(**kwargs)

        self.audit.audit = check
        self.assertTrue(self.shutdown()["audit"]["clean"])
        self.assertEqual(events, ["forward", "desktop", "tunnel", "audit"])

    def test_preservation_only_exempts_identified_tunnel(self):
        self.wg.append(800)
        self.ports.update({16443: "us2-wireguard pid=800", 22882: "us2-wireguard pid=800"})
        self.tunnel.stop_tunnel.return_value = {"skipped_unowned": True, "remaining_pids": [800]}
        self.assertFalse(self.audit.audit().clean)
        result = self.shutdown(respect_external_tunnel=True)
        self.assertTrue(result["preserved_external_tunnel"] and result["audit"]["clean"])
        self.assertTrue(self.layout.state_file.exists())
        self.tunnel.stop_tunnel.assert_called_once_with(only_if_owned=True, dry_run=False)
        self.forward.stop.assert_called_once()
        self.desktop.stop.assert_called_once()
        self.ports[22882] = "other"
        with self.assertRaises(AuditError):
            self.shutdown(respect_external_tunnel=True)
        self.ports.clear()
        self.ports[19093] = "ssh"
        with self.assertRaises(AuditError):
            self.shutdown(respect_external_tunnel=True)

    def test_failure_still_closes_other_resources_and_audits(self):
        self.forward.stop.side_effect = ForwardError("FAILED", "failed")
        self.ssh.append(900)
        with self.assertRaises(AuditError) as error:
            self.shutdown()
        self.assertEqual(error.exception.code, "RESIDUE_DETECTED")
        self.desktop.stop.assert_called_once()
        self.tunnel.stop_tunnel.assert_called_once()

    def test_live_socket_not_removed(self):
        self.unix_socket(self.sock).listen()
        with self.assertRaises(AuditError):
            self.shutdown()
        self.assertTrue(self.sock.is_socket())


class CommandTests(Offline):
    def setUp(self):
        super().setUp()
        # Exercise the Mac operator commands on every CI host.
        self.enterContext(patch.object(sys, "platform", "darwin"))
        prev = os.umask(0o077)
        self.addCleanup(os.umask, prev)

    @patch.object(sys, "platform", "linux")
    def test_all_rehearsals_no_production_reads(self):
        with patch.object(OpsLayout, "read", side_effect=AssertionError), \
                patch.object(_process, "_query", side_effect=AssertionError), \
                patch.object(subprocess, "run", side_effect=AssertionError), \
                patch.object(socket, "create_connection", side_effect=AssertionError):
            code, result = self.invoke("status")
            self.assertEqual((code, result["error"]), (2, "MAC_ONLY"))
            for words in (["up", "--with-monitoring"], ["up", "--no-headlamp"],
                          ["headlamp", "--headless"], ["k9s", "-A", "--write", "-c", "pods"],
                          ["forward", "--target", "alertmanager"], ["forward", "--stop"],
                          ["status"], ["down", "--respect-external-tunnel"], ["audit"],
                          ["check-config", "--init-view", "--with-ssh"]):
                with self.subTest(words=words):
                    code, result = self.invoke("--dry-run", *words)
                    self.assertEqual(code, 0)
                    self.assertTrue(result["dry_run"])
                    if "--with-monitoring" in words:
                        self.assertEqual(len(result["forward"]["endpoints"]), 2)
                        self.assertEqual(set(result["identity"]["nodes"]), {"us1", "us2"})
                        self.assertEqual(len(result["identity"]["core_pods"]), 4)
                    if "--no-headlamp" in words:
                        self.assertNotIn("headlamp", result)
        self.assertFalse(self.layout.view_config_file.exists())

    def test_usage_and_error_codes_redacted(self):
        secret = secrets.token_hex()
        code, data = self.invoke("forward", "--target", secret)
        self.assertEqual(code, 2)
        self.assertNotIn(secret, str(data))
        for error, expected in ((ConfigIsolationError, 2), (LauncherError, 3),
                                (ForwardError, 3), (AuditError, 4)):
            with patch.object(cli, "_dispatch", side_effect=error("TEST", "Bearer " + secret)):
                code, data = self.invoke("audit")
                self.assertEqual(code, expected)
                self.assertNotIn(secret, str(data))

    def test_audit_exit_code(self):
        with patch.object(cli, "ZeroResidueAuditor") as auditor:
            auditor.return_value.audit.return_value = AuditReport(False, (), {19090: "ssh"}, (), (), ())
            code, result = self.invoke("audit")
            self.assertEqual(code, 4)
            self.assertEqual(result["listening_ports"], {"19090": "ssh"})

    def test_check_config_init_and_optional_ssh(self):
        with patch.object(cli, "validate_prod_kubeconfig") as check, \
                patch.object(cli, "load_expected_uids") as uids, \
                patch.object(cli, "validate_prod_ssh_config") as ssh:
            self.assertEqual(self.invoke("check-config", "--init-view")[0], 0)
            verify_controlled_file(self.layout.view_config_file)
            ssh.assert_not_called()
            check.assert_called_once_with(self.layout, 16443)
            uids.assert_called_once_with(self.layout)
            self.layout.resolve_ssh_config_path().touch()
            self.assertEqual(self.invoke("check-config")[0], 0)
            ssh.assert_called_once_with(self.layout, self.view)

    def test_forward_stop_without_session(self):
        with patch.object(cli, "MonitoringForwarder") as forward, \
                patch.object(cli, "establish_verified_session", side_effect=AssertionError):
            forward.return_value.stop.return_value = {"stopped": True}
            self.assertEqual(self.invoke("forward", "--stop")[0], 0)
            forward.return_value.stop.assert_called_once_with(dry_run=False)

    def test_local_status_only_verifies_on_request(self):
        status, report = establish_verified_session(self.layout, dry_run=True, validate_local=False)
        with patch.object(cli, "TunnelManager") as manager, \
                patch.object(cli, "ClusterIdentityVerifier") as verifier:
            manager.return_value.inspect_status.return_value = status
            verifier.return_value.verify.return_value = report
            code, result = self.invoke("status")
            self.assertEqual(code, 0)
            self.assertNotIn("identity", result)
            verifier.assert_not_called()
            code, result = self.invoke("status", "--verify-remote")
            self.assertTrue(result["identity"]["verified"])
            verifier.return_value.verify.assert_called_once_with(include_pods=True, dry_run=False)

    def test_k9s_uses_verified_session_without_pod_query(self):
        session_data = establish_verified_session(self.layout, dry_run=True, validate_local=False)
        with patch.object(cli, "establish_verified_session", return_value=session_data) as session, \
                patch.object(cli, "validate_prod_kubeconfig", return_value=self.kube), \
                patch.object(cli, "K9sLauncher") as client:
            client.return_value.run.return_value = {"exit_code": 0}
            self.assertEqual(self.invoke("k9s", "-A", "--write", "-c", "nodes")[0], 0)
            self.assertFalse(session.call_args.kwargs["include_pods"])
            client.return_value.run.assert_called_once_with(
                self.kube, all_namespaces=True, writable=True, resource_cmd="nodes", dry_run=False)

    def test_up_rollback_and_reuse(self):
        status, report = establish_verified_session(self.layout, dry_run=True, validate_local=False)
        for action, step, reused in (("up", "head", False), ("headlamp", "head", False),
                                      ("up", "forward", False), ("forward", "forward", False),
                                      ("up", "forward", True)):
            with self.subTest(action=action, step=step, reused=reused), \
                    patch.object(cli, "establish_verified_session") as session, \
                    patch.object(cli, "TunnelManager") as tunnel, \
                    patch.object(cli, "HeadlampManager") as head, \
                    patch.object(cli, "MonitoringForwarder") as forward:
                session.return_value = (replace(status, reused=reused, dry_run=False), report)
                if step == "head":
                    head.return_value.launch.side_effect = LauncherError("HEADLAMP_START_FAILED", "failed")
                else:
                    head.return_value.launch.return_value = Mock(reused=reused)
                    forward.return_value.start.side_effect = ForwardError("FORWARD_START_FAILED", "failed")
                args = ["--with-monitoring"] if action == "up" else []
                self.assertEqual(self.invoke(action, *args)[0], 3)
                self.assertEqual(session.call_args.kwargs["include_pods"], action != "forward")
                if reused:
                    tunnel.return_value.stop_tunnel.assert_not_called()
                    head.return_value.stop.assert_not_called()
                else:
                    tunnel.return_value.stop_tunnel.assert_called_once_with(only_if_owned=True)
                    if step == "forward" and action == "up":
                        head.return_value.stop.assert_called_once()
