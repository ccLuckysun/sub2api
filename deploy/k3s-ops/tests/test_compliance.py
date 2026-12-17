"""Offline acceptance tests and synthetic negative delivery fixtures."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import check
from k3s_ops import cli
from k3s_ops.errors import LauncherError, redact_sensitive


def capture(main, args):
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        code = main(args)
    return code, out.getvalue(), err.getvalue()


def ipv4(*octets):
    return ".".join(map(str, octets))


def credentials():
    payload = secrets.token_hex(24)
    for label in ("OPENSSH " + "PRIVATE KEY", "CERTIFICATE"):
        yield f"-----BEGIN {label}-----\n{payload}\n-----END {label}-----"
    yield "AGE-SECRET-" + "KEY-1" + payload.upper()
    yield "sk-" + payload
    yield "ghp_" + payload
    yield ".".join(("eyJ" + payload, "eyJ" + payload, payload))
    yield "Bearer " + payload
    yield "token=" + payload


class RehearsalTests(unittest.TestCase):
    def test_readme_matches_cli_contract(self):
        path = ROOT / "README.md"
        self.assertTrue(path.is_file())
        readme = path.read_text(encoding="utf-8")
        self.assertTrue(readme.strip())
        headings = re.findall(r"^## (.+)$", readme, re.MULTILINE)
        for topic in ("概览与安全边界", "前置准备", "一键启停", "Headlamp 视图核查",
                      "可选快捷查看", "收尾清零", "离线复验与常见故障排查"):
            self.assertTrue(any(topic in heading for heading in headings), topic)
        release_headings = [heading for heading in headings if "发版" in heading or "回滚" in heading]
        for topic in ("构建", "发版", "回滚", "Headlamp"):
            self.assertTrue(any(topic in heading for heading in release_headings), topic)

        parser = cli._parser()
        commands = next(action.choices for action in parser._actions if action.dest == "action")
        table = readme.partition("| 子命令 |")[2].partition("\n\n")[0]
        rows = dict(re.findall(r"^\| `([^`]+)` \| ([^|]+) \|", table, re.MULTILINE))
        self.assertEqual(rows.keys(), commands.keys())
        shared = set(parser._option_string_actions)
        for flag in shared:
            self.assertIn(f"`{flag}`", readme)
        for name, subparser in commands.items():
            with self.subTest(command=name):
                flags = set(subparser._option_string_actions) - shared
                self.assertEqual(set(re.findall(r"`(-[\w-]+)`", rows[name])), flags)

        view = cli.ViewConfig()
        for port in (view.tunnel_api_port, view.tunnel_ssh_port, view.headlamp_port,
                     view.prometheus_local_port, view.alertmanager_local_port):
            self.assertIn(f"`{cli.LOOPBACK}:{port}`", readme)
        for workload in view.core_workloads:
            self.assertIn(f"`{workload}`", readme)
        exits = readme.partition("| 退出码 |")[2].partition("\n\n")[0]
        codes = re.findall(r"^\| `(\d+)` \|", exits, re.MULTILINE)
        self.assertCountEqual(codes, ["0", "2", "3", "4"])

        for marker in ("SUB2API_DOCKER_BIN", "ops/ssh_us1_config", "ops/probe.token",
                       "ops/releases/ledger.json", "host_runtime.py ready prom", "localout",
                       "usage_logs == usage_billing_dedup"):
            self.assertIn(f"`{marker}`", readme)
        for error in ("DIRTY_WORKTREE", "CRI_IMAGE_DRIFT", "COEXISTENCE_VIOLATION",
                      "US2_ACL_REFRESH_FAILED", "PG_BILLING_DELTA", "ROLLBACK_TARGET_UNAVAILABLE"):
            self.assertIn(f"`{error}`", readme)
        for name in ("build", "distribute", "deploy", "rollback", "releases"):
            self.assertRegex(readme, rf"(?m)^deploy/k3s-ops/k3s-ops {name} .*--dry-run\b")

        # The JSON report counts files without listing their names.
        with patch.object(check, "_scan_text", wraps=check._scan_text) as scan:
            code, out, err = capture(check.main, ["--json"])
        self.assertEqual((code, err), (0, ""), out)
        report = json.loads(out)
        rehearsal = report["dry_run"]
        self.assertRegex(readme, rf"(?<!\d){rehearsal['commands']} 组命令")
        self.assertRegex(readme, rf"(?<!\d){rehearsal['invocations']} 次预演")
        hygiene = report["hygiene"]
        scanned = [call.args[0] for call in scan.call_args_list if isinstance(call.args[0], Path)]
        self.assertIn(path.relative_to(ROOT), scanned)
        self.assertEqual(hygiene["files"], len(scanned))
        self.assertEqual(hygiene["findings"], 0)

    def test_full_report(self):
        code, out, err = capture(check.main, ["--json"])
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertGreaterEqual(report["dry_run"]["commands"], 24)
        commands = next(action.choices for action in cli._parser()._actions if action.dest == "action")
        self.assertEqual({command.split()[0] for command in check.COMMANDS}, commands.keys())
        self.assertEqual(report["dry_run"]["invocations"], 2 * report["dry_run"]["commands"])
        self.assertEqual(report["dry_run"]["modes"], ["json", "text"])
        self.assertEqual(report["hygiene"]["findings"], 0)
        self.assertTrue(report["transport_match"])
        for name, count in (("k3s-prod", 19), ("k3s-dual", 27)):
            self.assertEqual(report["packages"][name], {"verified": count, "expected": count})
        code, out, err = capture(check.main, [])
        self.assertEqual((code, err), (0, ""))
        for marker in ("PASS", "dry-run", "0 findings", "k3s-prod 19/19", "k3s-dual 27/27"):
            self.assertIn(marker, out)

    def test_isolated_cli_process(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home.chmod(0o500)
        self.addCleanup(home.chmod, 0o700)
        before = home.stat()
        for command in ("up --with-monitoring", "k9s", "forward --target prometheus",
                        "status --verify-remote", "down", "audit", "build --allow-dirty",
                        "distribute --wg-relay", "deploy --skip-build", "rollback", "releases --verify"):
            with self.subTest(command=command):
                # Pin the running Python 3.12 interpreter. macOS /usr/bin/python3
                # can be older even though the child must have a system-only PATH.
                result = subprocess.run(
                    ["python3", "-I", "-B", str(ROOT / "k3s-ops"), *command.split(), "--dry-run", "--json"],
                    executable=sys.executable, cwd=home, env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertIs(json.loads(result.stdout)["dry_run"], True)
                self.assertEqual(list(home.iterdir()), [])
                self.assertEqual(home.stat().st_mtime_ns, before.st_mtime_ns)

    def test_process_network_and_signal_guards(self):
        for owner, name, reason in (
            (socket.socket, "connect", "network connection"),
            (socket.socket, "connect_ex", "network connection"),
            (socket, "create_connection", "network connection"),
            (socket, "getaddrinfo", "network connection"),
            (subprocess, "Popen", "external process"),
            (subprocess, "run", "external process"),
            (os, "kill", "process signal"),
        ):
            # Backstop every forbidden call with a harmless stub.
            with self.subTest(name=name), patch.object(owner, name) as stub, \
                    patch.object(cli, "_dispatch", side_effect=lambda _: getattr(owner, name)()):
                with self.assertRaisesRegex(AssertionError, reason):
                    check.verify_dry_run_closed_loop()
                self.assertIs(getattr(owner, name), stub)
                stub.assert_not_called()

    def test_guard_catches_late_tunnel_hooks_even_if_error_suppressed(self):
        original = cli._dispatch

        def dispatch(args):
            manager = cli.TunnelManager(None, cli.ViewConfig())
            try:
                manager.spawn([])
            except AssertionError:
                pass
            return original(args)

        with patch.object(subprocess, "Popen") as stub, patch.object(cli, "_dispatch", dispatch):
            with self.assertRaisesRegex(AssertionError, "external process"):
                check.verify_dry_run_closed_loop()
            stub.assert_not_called()

    def test_operator_path_guards(self):
        fake = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("sub2api-prod", "sub2api-2a"):
            path = fake / ".local/share" / name / "config"
            for operation in (lambda: os.open(os.fsencode(path), os.O_RDONLY), path.open,
                              path.mkdir, path.unlink, lambda: open(file=path), path.stat):
                with self.subTest(name=name, operation=operation), \
                        patch.object(cli, "_dispatch", side_effect=lambda _: operation()):
                    with self.assertRaisesRegex(AssertionError, "touched real operator directory"):
                        check.verify_dry_run_closed_loop()
        self.assertEqual(list(fake.iterdir()), [])

    def test_operator_path_guards_follow_symlink_aliases(self):
        fake = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("sub2api-prod", "sub2api-2a"):
            root = fake / ".local/share" / name
            root.mkdir(parents=True)
            alias = fake / name
            alias.symlink_to(root, target_is_directory=True)
            for operation in (alias.stat, lambda: os.lstat(alias / "config"),
                              lambda: (alias / "new").mkdir()):
                with self.subTest(name=name, operation=operation), \
                        self.assertRaisesRegex(check.DryRunViolation, "touched real operator directory"), \
                        check._offline():
                    operation()
            self.assertEqual(list(root.iterdir()), [])

    def test_invalid_rehearsal_output_or_semantics_rejected(self):
        for text in ("", "not json", '{"dry_run": true}', "sk-" + secrets.token_hex()):
            with self.subTest(), patch.object(cli, "main", side_effect=lambda _: print(text) or 0):
                with self.assertRaises(check.Rejected):
                    check.verify_dry_run_closed_loop()
        original = cli._dispatch

        def drift(args):
            result = original(args)
            if args.action == "up":
                result["identity"]["nodes"]["us2"] = False
            return result

        with patch.object(cli, "_dispatch", drift), self.assertRaisesRegex(check.Rejected, "identity"):
            check.verify_dry_run_closed_loop()

        for command, reason, mutate in (
            ("build", "platform", lambda data: data.update(platform="linux/arm64")),
            ("distribute --wg-relay", "relay", lambda data: data.update(wg_relay=1)),
            ("deploy", "stage2_us2", lambda data: data["stage2_us2"]["steps"].remove("host_runtime.py ready prom")),
            ("rollback --to-tag 175d491b92ea-r1", "target", lambda data: data.update(target="auto")),
            ("releases --verify", "releases", lambda data: data.update(releases=[{}])),
        ):
            def changed(args):
                result = original(args)
                mutate(result)
                return result

            with self.subTest(command=command), patch.object(check, "COMMANDS", (command,)), \
                    patch.object(cli, "_dispatch", changed), self.assertRaisesRegex(check.Rejected, reason):
                check.verify_dry_run_closed_loop()

        def text_drift(args):
            result = original(args)
            if not args.json:
                result["stage1_us1"]["steps"].remove("memory")
            return result

        with patch.object(check, "COMMANDS", ("deploy",)), patch.object(cli, "_dispatch", text_drift), \
                self.assertRaisesRegex(check.Rejected, "text differs"):
            check.verify_dry_run_closed_loop()

    def test_human_output(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        code, out, err = capture(cli.main, ["up", "--with-monitoring", "--dry-run"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("dry_run  True\n", out)
        self.assertIn("  nodes\n    us1  True\n    us2  True", out)
        self.assertIn("    prometheus  http://127.0.0.1:19090", out)
        self.assertEqual(out, redact_sensitive(out))
        code, out, err = capture(cli.main, ["deploy", "--dry-run"])
        self.assertEqual((code, err), (0, ""))
        for marker in ("dry_run  True", "action  deploy", "stage1_us1", "stage2_us2"):
            self.assertIn(marker, out.splitlines())
        self.assertEqual(out, redact_sensitive(out))

    def test_errors_and_interrupt_are_redacted(self):
        values = [*credentials(), ipv4(8, 8, 4, 4)]
        message = "\n".join(values)
        for error in (LauncherError("TEST", message), KeyboardInterrupt(message), OSError(message)):
            for flags in ([], ["--json"]):
                with self.subTest(error=type(error), flags=flags), patch.object(cli, "_dispatch", side_effect=error):
                    code, out, err = capture(cli.main, ["audit", "--dry-run", *flags])
                    self.assertEqual((code, out), (3, ""))
                    self.assertNotIn("Traceback", err)
                    for value in values:
                        self.assertNotIn(value, err)
                    expected = "TEST" if isinstance(error, LauncherError) else "LOCAL_FAILURE"
                    if flags:
                        self.assertEqual(json.loads(err)["error"], expected)
                    else:
                        self.assertIn(f"error  {expected}\nmessage  ", err)
                    if expected == "TEST":
                        for marker in ("[REDACTED-PEM]", "[REDACTED-SECRET]", "[REDACTED-PUBLIC-IP]"):
                            self.assertIn(marker, err)


class HygieneTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.launcher = self.root / "k3s-ops"
        shutil.copy2(ROOT / "k3s-ops", self.launcher)
        (self.root / "k3s_ops").mkdir()
        self.module = self.root / "k3s_ops/probe.py"
        self.module.write_text("import os\nfrom . import config\n")
        self.assertEqual(self.verify()["findings"], 0)

    def verify(self):
        return check.verify_desensitization_and_hygiene(self.root)

    def test_ipv4_in_source_and_docs(self):
        for path in (self.module, self.root / "guide.md"):
            for octets in ((8, 8, 8, 8), (192, 0, 2, 1), (198, 18, 0, 1),
                           (127, 0, 0, 2), (10, 88, 0, 4), (10, 42, 2, 0)):
                with self.subTest(path=path.name, octets=octets):
                    address = ipv4(*octets)
                    path.write_text(f"# a\n# {address}:443\n")
                    with self.assertRaises(check.Rejected) as caught:
                        self.verify()
                    self.assertIn(f"{path.name}:2:", str(caught.exception))
                    self.assertNotIn(address, str(caught.exception))
            path.unlink()

    def test_allowlist_and_cache_exclusions(self):
        (self.root / "notes.md").write_text(
            "0.46.0 1.36.7 127.0.0.1 10.88.0.0 10.88.0.3 10.42.0.0 10.42.1.255")
        for name in (".DS_Store", "a.pyc", "__pycache__/a", ".pytest_cache/a", ".ruff_cache/a"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(ipv4(8, 8, 8, 8))
        self.assertEqual(self.verify()["files"], 3)

    def test_credentials(self):
        header = "-----BEGIN RSA " + "PRIVATE KEY-----"
        for index, value in enumerate([header, *credentials()]):
            with self.subTest(index=index):
                (self.root / "fixture.txt").write_text("start\n" + value)
                with self.assertRaisesRegex(check.Rejected, "fixture.txt:2: embedded credential"):
                    self.verify()

    def test_imports_binaries_and_cli_secrets(self):
        cases = ["from requests.auth import AuthBase", "import json, yaml", "bad syntax !"]
        for command in ("sudo", "wg-quick", "networksetup", "scutil", "ifconfig", "route"):
            cases.append(f"subprocess.run(['/bin/{command}', 'arg'])")
        for option in ("--kubeconfig", "--token", "--token="):
            cases.append(f"argv.extend([{option!r}, path])")
        for line in cases:
            with self.subTest(line=line):
                self.module.write_text(line)
                with self.assertRaisesRegex(check.Rejected, "probe.py:1:"):
                    self.verify()

    def test_executable_permissions_and_symlink(self):
        for mode in (0o644, 0o775, 0o757):
            self.launcher.chmod(mode)
            with self.assertRaises(check.Rejected):
                self.verify()
        self.launcher.unlink()
        with self.assertRaises(check.Rejected):
            self.verify()
        self.launcher.symlink_to(ROOT / "k3s-ops")
        with self.assertRaises(check.Rejected):
            self.verify()

    def test_failure_reports_without_secret_echo(self):
        value = "sk-" + secrets.token_hex()
        (self.root / "notes.md").write_text(value)
        with patch.object(check, "HERE", self.root):
            for flags in ([], ["--json"]):
                code, out, err = capture(check.main, flags)
                self.assertEqual(code, 1)
                self.assertNotIn(value, out + err)
                self.assertIn("notes.md:1:", out + err)
                if flags:
                    self.assertFalse(json.loads(out)["ok"])
                else:
                    self.assertIn("REJECT", err)


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.deploy = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, count in (("k3s-prod", 19), ("k3s-dual", 27)):
            root = self.deploy / name
            (root / "chart").mkdir(parents=True)
            (root / "transport.json").write_bytes(b"{}\n")
            for n in range(count - 1):
                (root / "chart" / str(n)).write_bytes(bytes([n]))
            self.seal(root)
        self.prod = self.deploy / "k3s-prod"
        self.dual = self.deploy / "k3s-dual"
        self.verify()

    def seal(self, root):
        lines = []
        for path in sorted(root.rglob("*")):
            if path.is_file() and path.name != "SHA256SUMS":
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                lines.append(f"{digest}  {path.relative_to(root)}\n")
        (root / "SHA256SUMS").write_text("".join(lines))

    def verify(self):
        return check.verify_protected_packages(self.deploy)

    def test_byte_change(self):
        (self.prod / "chart/0").write_bytes(b"x")
        with self.assertRaisesRegex(check.Rejected, "SHA-256 mismatch"):
            self.verify()

    def test_missing(self):
        (self.dual / "chart/1").unlink()
        with self.assertRaisesRegex(check.Rejected, "missing"):
            self.verify()

    def test_extra_including_bytecode(self):
        (self.prod / "chart/extra.pyc").touch()
        with self.assertRaisesRegex(check.Rejected, "unlisted"):
            self.verify()

    def test_resealed_transport_drift(self):
        (self.dual / "transport.json").write_bytes(b"{}")
        self.seal(self.dual)
        with self.assertRaisesRegex(check.Rejected, "transport.json"):
            self.verify()

    def test_manifest_syntax_count_duplicates_and_escape(self):
        manifest = self.prod / "SHA256SUMS"
        lines = manifest.read_text().splitlines()
        digest, name = lines[0].split("  ")
        for first in ("bad", lines[1], f"{digest}  ../k3s-dual/{name}", f"{digest}  /{name}", None):
            with self.subTest(first=first):
                records = lines[1:] if first is None else [first, *lines[1:]]
                manifest.write_text("\n".join(records))
                with self.assertRaises(check.Rejected):
                    self.verify()
        manifest.unlink()
        with self.assertRaises(check.Rejected):
            self.verify()

    def test_refuse_symlinks_including_ancestors_and_manifest(self):
        for name in ("chart/0", "chart", "SHA256SUMS"):
            path = self.prod / name
            with self.subTest(name=name):
                moved = path.rename(self.deploy / "saved")
                path.symlink_to(moved)
                with self.assertRaises(check.Rejected):
                    self.verify()
                path.unlink()
                moved.rename(path)
