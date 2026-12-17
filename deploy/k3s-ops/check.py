"""Offline release checks for the Mac operator. Run with python3 -I -B."""

import argparse
import ast
import builtins
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
import hashlib
import io
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
COMMANDS = (
    "check-config --with-ssh",
    "up --with-monitoring",
    "up --headless --no-headlamp",
    "headlamp --headless",
    "k9s",
    "k9s -A --write -c nodes",
    "forward --target all",
    "forward --target prometheus",
    "forward --target alertmanager",
    "forward --stop",
    "status --verify-remote",
    "down --respect-external-tunnel",
    "down",
    "audit",
    "build",
    "build --allow-dirty --tag 175d491b92ea-r2",
    "distribute",
    "distribute --tag 175d491b92ea-r2 --wg-relay",
    "deploy",
    "deploy --skip-build --tag 175d491b92ea-r2 --wg-relay --respect-external-tunnel",
    "rollback",
    "rollback --to-tag 175d491b92ea-r1 --wg-relay --respect-external-tunnel",
    "releases",
    "releases --verify",
)
LOCAL_IMAGE = "local.invalid/sub2api-prod:"
ENDPOINTS = {"prometheus": "http://127.0.0.1:19090", "alertmanager": "http://127.0.0.1:19093"}
PODS = {"prod-app-a", "prod-app-b", "prod-pg-0", "prod-redis-0"}
PACKAGES = {"k3s-prod": 19, "k3s-dual": 27}


class Rejected(ValueError):
    """Diagnostic safe to print without quoting file contents or CLI output."""


class DryRunViolation(AssertionError):
    """An offline guard intercepted a forbidden operation."""


def require(condition, message):
    if not condition:
        raise Rejected(message)


@contextmanager
def _offline():
    # Record attempts even if an inner error handler suppresses the assertion.
    attempts = []

    def deny(reason):
        def blocked(*args, **kwargs):
            attempts.append(reason)
            raise DryRunViolation(reason)
        return blocked

    touched = deny("dry-run touched real operator directory")
    protected = re.compile(r"/\.local/share/sub2api-(?:prod|2a)(?:/|$)", re.IGNORECASE)
    resolving = False

    def check_path(path):
        nonlocal resolving
        # Reject direct paths before any I/O. realpath itself calls lstat,
        # so keep checking each component without recursively resolving it.
        if protected.search(os.path.abspath(path)):
            touched()
        if not resolving:
            resolving = True
            try:
                if protected.search(os.path.realpath(path)):
                    touched()
            finally:
                resolving = False

    def guarded(original):
        def call(*args, **kwargs):
            path = args[0] if args else kwargs.get("path", kwargs.get("file"))
            if not isinstance(path, int):
                check_path(os.fsdecode(path))
            return original(*args, **kwargs)
        return call

    with ExitStack() as stack:
        stack.callback(os.umask, os.umask(0o077))
        network = deny("dry-run attempted network connection")
        process = deny("dry-run spawned external process")
        for owner, name, replacement in (
            (socket.socket, "connect", network), (socket.socket, "connect_ex", network),
            (socket, "create_connection", network), (socket, "getaddrinfo", network),
            (subprocess, "Popen", process), (subprocess, "run", process),
            (os, "kill", deny("dry-run sent process signal")),
        ):
            stack.enter_context(patch.object(owner, name, replacement))
        for owner, names in ((os, ("open", "stat", "lstat", "mkdir", "unlink")),
                             (Path, ("open", "mkdir", "unlink")), (builtins, ("open",)), (io, ("open",))):
            for name in names:
                stack.enter_context(patch.object(owner, name, guarded(getattr(owner, name))))
        yield
        if attempts:
            raise DryRunViolation(attempts[0])


def _verify_result(command, data):
    action, *flags = command.split()
    require(data["dry_run"] is True, f"{command}: dry_run")
    if action in ("build", "distribute"):
        require(data["platform"] == "linux/amd64", f"{command}: platform")
        require(data["registry"] == "none", f"{command}: registry")
        if action == "build":
            require(data["ref"].startswith(LOCAL_IMAGE), f"{command}: image")
            if "--tag" in flags:
                require(data["ref"] == LOCAL_IMAGE + flags[flags.index("--tag") + 1], f"{command}: tag")
            steps = ["git", "buildx", "version", "save", "verify", "ledger"]
        else:
            require(data["nodes"] == ["us2", "us1"], f"{command}: nodes")
            require(data["wg_relay"] is ("--wg-relay" in flags), f"{command}: relay")
            steps = ["verify", "identity", "transfer", "import", "cri", "audit"]
        require(data["steps"] == steps, f"{command}: steps")
        return
    if action in ("deploy", "rollback"):
        require(data["action"] == action, f"{command}: action")
        require(data["build"] is (action == "deploy" and "--skip-build" not in flags), f"{command}: build")
        require(data["wg_relay"] is ("--wg-relay" in flags), f"{command}: relay")
        require(data["respect_external_tunnel"] is ("--respect-external-tunnel" in flags),
                f"{command}: external tunnel")
        tag_flag = "--tag" if action == "deploy" else "--to-tag"
        if tag_flag in flags:
            target = LOCAL_IMAGE + flags[flags.index(tag_flag) + 1]
        elif action == "rollback":
            target = "previous_verified_release"
        else:
            target = "latest_build" if "--skip-build" in flags else "auto"
        require(data["target"] == target, f"{command}: target")
        for key, deployment, gates in (
            ("stage1_us1", "prod-app-a", ["Recreate", "readyz_us1", "memory", "prom_7/7"]),
            ("stage2_us2", "prod-app-b", ["Recreate", "host_runtime.py ready prom", "localout",
                                         "readyz_us2", "billing", "prom_7/7", "notifications"]),
        ):
            stage = data[key]
            require(stage["deployment"] == deployment, f"{command}: {key} deployment")
            steps = stage["steps"]
            require(isinstance(steps, list) and [step for step in steps if step in gates] == gates,
                    f"{command}: {key} steps")
        require(data["audit"]["clean"] is True, f"{command}: audit")
        return
    if action == "releases":
        require(data == {"dry_run": True, "releases": []}, f"{command}: releases")
        return
    if action == "check-config":
        require(data["checks"] == ["view", "uids", "kubeconfig", "ssh"], "check-config: checks")
        return
    if action in ("down", "audit"):
        audit = data["audit"] if action == "down" else data
        require(audit["clean"] is True and not any(audit[key] for key in
                ("wg_pids", "listening_ports", "ssh_sockets", "ssh_pids", "temp_files")),
                f"{command}: residue")
        if action == "down":
            require(all(data[key]["stopped"] is True for key in ("forward", "headlamp", "tunnel")),
                    f"{command}: shutdown")
        return
    if "--stop" in flags:
        require(data["stopped"] is True, "forward: stop")
        return

    if action != "status":
        require(data["tunnel"]["running"] is True and data["tunnel"]["ports_ready"] is True,
                f"{command}: tunnel")
    identity = data["identity"]
    require(identity["verified"] is True and identity["namespace"] == "sub2api-prod"
            and identity["nodes"] == {"us1": True, "us2": True}, f"{command}: identity")
    if action in ("up", "headlamp", "status"):
        pods = identity["core_pods"]
        require(pods.keys() == PODS and all(pod["ready"] is True and pod["phase"] == "Running"
                                           for pod in pods.values()), f"{command}: core pods")
        if "--no-headlamp" in flags:
            require("headlamp" not in data, f"{command}: unexpected Headlamp")
        else:
            require(data["headlamp"]["port"] == 14466, f"{command}: Headlamp port")
            if action != "status":
                require(data["headlamp"]["running"] is True
                        and data["headlamp"]["headless"] is ("--headless" in flags),
                        f"{command}: Headlamp mode")
    if action == "k9s":
        plan = data["k9s"]
        expected = ("write", "nodes", "all-namespaces") if flags else ("readonly", "pods", "sub2api-prod")
        require((plan["mode"], plan["command"], plan["scope"]) == expected, f"{command}: k9s")
    if action == "forward" or "--with-monitoring" in flags:
        target = flags[-1] if action == "forward" else "all"
        expected = ENDPOINTS if target == "all" else {target: ENDPOINTS[target]}
        require(data["forward"]["running"] is True and data["forward"]["endpoints"] == expected,
                f"{command}: monitoring endpoints")


def _verify_text(command, text, report):
    # JSON keys are sorted, while the human report uses presentation order.
    # Match every value under its own heading, including repeated step labels.
    lines = iter(text.splitlines())
    error = f"{command}: text differs from JSON report"

    def section(fields, indent):
        remaining = fields.copy()
        while remaining:
            line = next(lines, "")
            key, sep, value = line.removeprefix(indent).partition("  ")
            require(line.startswith(indent) and key in remaining, error)
            expected = remaining.pop(key)
            if isinstance(expected, dict) and expected:
                require(not sep, error)
                section(expected, indent + "  ")
            else:
                require(sep and value == str(expected), error)

    section(report, "")
    require(next(lines, None) is None, error)


def verify_dry_run_closed_loop():
    with _offline(), patch.object(sys, "path", [str(HERE), *sys.path]):
        from k3s_ops import cli
        from k3s_ops.errors import redact_sensitive

        for command in COMMANDS:
            for machine in (True, False):
                args = [*command.split(), "--dry-run"]
                if machine:
                    args.append("--json")
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    code = cli.main(args)
                text = out.getvalue()
                require(code == 0 and not err.getvalue(), f"{command}: CLI failed")
                require(text.strip() and redact_sensitive(text) == text, f"{command}: unsafe output")
                _scan_text(command, text)
                if machine:
                    try:
                        report = json.loads(text)
                        _verify_result(command, report)
                    except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
                        raise Rejected(f"{command}: invalid JSON report") from None
                else:
                    require("dry_run  True" in text.splitlines(), f"{command}: missing rehearsal marker")
                    _verify_text(command, text, report)
    return {"commands": len(COMMANDS), "invocations": 2 * len(COMMANDS), "modes": ["json", "text"]}


_IP = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
_TOPOLOGY = (IPv4Network("10.88.0.0/30"), IPv4Network("10.42.0.0/23"))
_SECRET = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|-----BEGIN (?P<label>[A-Z0-9 ]+)-----[\s\S]*?-----END (?P=label)-----"
    r"|AGE-SECRET-KEY-1[A-Z0-9]{20,}|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\."
    r"|(?i:\bBearer\s+[a-z0-9._~+/=-]{16,})"
    r"""|(?i:\btoken["']?\s*[:=]\s*["']?[a-z0-9_~+/=-]{16,})"""
)
_BINARY = re.compile(r"^(?:\S*/)?(?:sudo|wg-quick|networksetup|scutil|ifconfig|route)(?:\s|$)")
_FLAG = re.compile(r"(?:^|\s)--(?:kubeconfig|token)(?:=|\s|$)")


def _scan_text(name, text):
    match = _SECRET.search(text)
    if match:
        line = text.count("\n", 0, match.start()) + 1
        raise Rejected(f"{name}:{line}: embedded credential")
    for match in _IP.finditer(text):
        try:
            address = IPv4Address(match[0])
        except ValueError:
            continue
        if match[0] != "127.0.0.1" and not any(address in net for net in _TOPOLOGY):
            line = text.count("\n", 0, match.start()) + 1
            raise Rejected(f"{name}:{line}: IPv4 outside operator topology")


def _scan_python(name, text):
    try:
        tree = ast.parse(text)
    except SyntaxError as error:
        raise Rejected(f"{name}:{error.lineno}: invalid Python") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            imports = [node.module]
        elif isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            # Check the literals where argv is built, even in a helper or a
            # module constant separate from the eventual subprocess call.
            value = os.fsdecode(node.value).strip()
            if _BINARY.match(value) or _FLAG.search(value):
                raise Rejected(f"{name}:{node.lineno}: forbidden binary or credential option")
            continue
        else:
            continue
        for module in imports:
            root = module.partition(".")[0]
            if root != "k3s_ops" and root not in sys.stdlib_module_names:
                raise Rejected(f"{name}:{node.lineno}: non-standard import")


def _files(root, *, ops=False):
    require(stat.S_ISDIR(root.lstat().st_mode), f"{root.name}: expected real directory")
    for path in sorted(root.iterdir()):
        if path.name in (".DS_Store", "__pycache__"):
            continue
        if ops and (path.name in (".ruff_cache", ".pytest_cache") or path.name.endswith(".pyc")):
            continue
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            yield from _files(path, ops=ops)
        else:
            require(stat.S_ISREG(mode), f"{path.name}: expected regular file")
            yield path


def verify_desensitization_and_hygiene(ops_root: Path):
    count = modules = 0
    launcher = ops_root / "k3s-ops"
    found_launcher = False
    for path in _files(ops_root, ops=True):
        relative = path.relative_to(ops_root)
        if path == launcher:
            mode = path.lstat().st_mode
            require(mode & 0o111 and not mode & 0o022, "k3s-ops: unsafe executable")
            found_launcher = True
        text = path.read_text(encoding="utf-8")
        _scan_text(relative, text)
        count += 1
        if path == launcher or (path.suffix == ".py" and relative.parts[0] != "tests"):
            _scan_python(relative, text)
            modules += 1
    require(found_launcher, "k3s-ops: missing executable")
    return {"files": count, "modules": modules, "findings": 0}


def _verify_package(root, expected):
    files = {p.relative_to(root).as_posix(): p for p in _files(root)}
    manifest = files.pop("SHA256SUMS", None)
    require(manifest is not None, f"{root.name}: missing SHA256SUMS")
    hashes = {}
    for line, record in enumerate(manifest.read_text(encoding="utf-8").splitlines(), 1):
        match = re.fullmatch(r"([0-9a-fA-F]{64})  (\S.*)", record)
        require(match and match[2] not in hashes, f"{root.name}/SHA256SUMS:{line}: invalid entry")
        hashes[match[2]] = match[1].lower()
    require(len(hashes) == expected, f"{root.name}: expected {expected} entries")
    # Only open paths found by walking the real tree. Absolute, non-canonical
    # and parent-relative names in the manifest cannot select an outside file.
    require(hashes.keys() == files.keys(), f"{root.name}: missing or unlisted file")
    require("transport.json" in files, f"{root.name}: missing transport.json")
    transport = files["transport.json"].read_bytes()
    for name, path in files.items():
        content = transport if name == "transport.json" else path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        require(digest == hashes[name], f"{root.name}/{name}: SHA-256 mismatch")
    return transport


def verify_transport_consistency(prod: bytes, dual: bytes):
    require(prod == dual, "transport.json: protected packages disagree")


def verify_protected_packages(deploy_root: Path):
    transports = {name: _verify_package(deploy_root / name, expected)
                  for name, expected in PACKAGES.items()}
    verify_transport_consistency(transports["k3s-prod"], transports["k3s-dual"])
    return {name: {"verified": count, "expected": count} for name, count in PACKAGES.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--json", action="store_true", help="emit a structured report")
    args = parser.parse_args(argv)
    try:
        # Inspect source before importing the operator or running the rehearsal.
        hygiene = verify_desensitization_and_hygiene(HERE)
        packages = verify_protected_packages(HERE.parent)
        dry = verify_dry_run_closed_loop()
    except Exception as error:
        # Only our own diagnostics are suitable for the operator. Unexpected
        # exceptions may include arbitrary command output or configuration.
        message = str(error) if isinstance(error, (Rejected, DryRunViolation)) else type(error).__name__
        message = _IP.sub("[IP]", _SECRET.sub("[REDACTED]", message))
        if args.json:
            print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
        else:
            print("REJECT:", message, file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({"ok": True, "dry_run": dry, "hygiene": hygiene,
                          "packages": packages, "transport_match": True}, sort_keys=True))
    else:
        print(f"PASS dry-run {dry['commands']} commands (JSON + text), "
              f"{hygiene['files']} files, {hygiene['findings']} findings")
        counts = [f"{name} {entry['verified']}/{entry['expected']}" for name, entry in packages.items()]
        print("PASS SHA-256", ", ".join(counts), "and identical transport.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
