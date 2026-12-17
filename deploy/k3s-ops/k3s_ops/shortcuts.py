"""Production k9s and loopback-only monitoring via a private SSH master."""

from dataclasses import dataclass
import errno
import os
from pathlib import Path
import re
import shlex
import socket
import stat
import subprocess

from ._process import Background, check_args, client_env, executable, listener_pid, matches, subdir
from .config import (
    LOOPBACK, OpsLayout, ValidatedKubeconfig, ViewConfig, _production_name, ensure_ops_dirs, load_runtime_state,
    save_runtime_state, verify_controlled_dir, verify_controlled_file,
)
from .errors import ConfigIsolationError, ForwardError, LauncherError, redact_sensitive

_SSH = "/usr/bin/ssh"


def _k9s_binary() -> Path:
    override = os.environ.get("SUB2API_K9S_BIN")
    if override:
        return Path(override)
    brew = Path("/opt/homebrew/bin/k9s")
    return brew if os.path.lexists(brew) else Path("/usr/local/bin/k9s")


class K9sLauncher:
    def __init__(self, layout: OpsLayout, view: ViewConfig, *, binary_resolver=_k9s_binary,
                 runner=None):
        self.layout, self.view = layout, view
        self.resolve, self.run_client = binary_resolver, runner or subprocess.run

    def run(self, kube: ValidatedKubeconfig | None, *, all_namespaces: bool = False,
            writable: bool = False, resource_cmd: str | None = None, dry_run: bool = False) -> dict:
        if resource_cmd is not None and (not re.fullmatch(r"[a-zA-Z0-9./_-]{1,40}", resource_cmd)
                                         or redact_sensitive(resource_cmd) != resource_cmd):
            raise LauncherError("INVALID_RESOURCE", "k9s 资源命令无效。")
        mode = "write" if writable else "readonly"
        plan = {"dry_run": dry_run, "mode": mode, "command": resource_cmd or "pods",
                "scope": "all-namespaces" if all_namespaces else self.view.namespace}
        if dry_run:
            return plan
        if not isinstance(kube, ValidatedKubeconfig) or kube.connect_port != self.view.tunnel_api_port:
            raise LauncherError("SESSION_REQUIRED", "请先校验生产集群身份。")
        binary = executable(Path(self.resolve()))
        ensure_ops_dirs(self.layout)
        dirs = {key: subdir(self.layout.k9s_dir, key)
                for key in ("config", "data", "state", "logs", "dumps")}
        argv = [binary, "--" + mode, *(["-A"] if all_namespaces else ["-n", self.view.namespace]),
                "--logFile", str(dirs["logs"] / "k9s.log"), "--screen-dump-dir", str(dirs["dumps"])]
        if resource_cmd:
            argv += ["-c", resource_cmd]
        check_args(argv)
        env = client_env({
            "HOME": str(self.layout.home_dir), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "TERM": os.environ.get("TERM", "xterm-256color"), "KUBECONFIG": str(kube.path),
            "K9S_CONFIG_DIR": str(dirs["config"]), "XDG_CONFIG_HOME": str(dirs["config"]),
            "XDG_DATA_HOME": str(dirs["data"]), "XDG_STATE_HOME": str(dirs["state"]),
        })
        try:
            result = self.run_client(argv, env=env, check=False)
        except OSError:
            raise LauncherError("K9S_START_FAILED", "无法启动 k9s。") from None
        return {**plan, "exit_code": result.returncode}


def _ssh_env(layout: OpsLayout) -> dict[str, str]:
    return {"HOME": str(layout.home_dir), "PATH": "/usr/bin:/bin"}


def _ssh_run(layout, argv, timeout=5):
    check_args(argv)
    return subprocess.run(argv, env=_ssh_env(layout), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, check=False, timeout=timeout)


def _check_reference(layout: OpsLayout, value: str) -> None:
    if value.startswith("~/"):
        value = str(layout.home_dir / value[2:])
    path = Path(value)
    if (not path.is_relative_to(layout.base_dir) or ".." in path.parts or "%" in value
            or "$" in value or "sub2api-2a" in value.casefold() or ".kube" in path.parts):
        raise ConfigIsolationError("SSH_PATH", "SSH 文件必须独立存放在受控生产目录。")
    for parent in reversed(path.parents):
        if parent.is_relative_to(layout.base_dir):
            verify_controlled_dir(parent)
    verify_controlled_file(path)


def _ssh_fields(layout, text, *, strict_paths=False):
    settings = {}
    if "\x00" in text:
        raise ValueError
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # Reject indirection before -G, which can itself evaluate Match exec.
        match = re.fullmatch(r"([a-zA-Z0-9]+)(?:\s*=\s*|\s+)(.*)", line)
        if not match:
            raise ValueError
        key, value = match[1].lower(), match[2]
        if key in {"match", "include", "proxycommand", "proxyjump", "remotecommand",
                   "localcommand", "knownhostscommand", "remoteforward", "dynamicforward",
                   "localforward", "pkcs11provider", "certificatefile"}:
            raise ValueError
        if key in {"identityfile", "userknownhostsfile"}:
            refs = shlex.split(value, comments=True)
            if not refs:
                raise ValueError
            for ref in refs:
                _check_reference(layout, ref)
                if strict_paths:
                    path = layout.home_dir / ref[2:] if ref.startswith("~/") else Path(ref)
                    relative = path.relative_to(layout.base_dir)
                    if not _production_name(str(relative)) or ".kube" in str(relative).casefold().split("/"):
                        raise ValueError
        if (key in {"canonicalizehostname", "forkafterauthentication", "controlpersist"}
                and value.lower() not in ("no", "false")):
            raise ValueError
        settings[key] = value
    return settings


def validate_prod_ssh_config(layout: OpsLayout, view: ViewConfig, *, runner=None) -> Path:
    cfg = layout.resolve_ssh_config_path()
    try:
        raw = _ssh_fields(layout, layout.read(cfg).decode())
        required = {"userknownhostsfile", "identityfile"}
        if not required <= raw.keys():
            raise ValueError
        argv = [_SSH, "-F", str(cfg), "-G", view.ssh_host_alias]
        check_args(argv)
        result = (runner or _ssh_run)(layout, argv)
        if result.returncode:
            raise ValueError
        fields = _ssh_fields(layout, result.stdout)
        if (not required <= fields.keys() or fields.get("hostname") != LOOPBACK
                or fields.get("port") != str(view.tunnel_ssh_port)
                or fields.get("stricthostkeychecking") not in {"yes", "true"}
                or fields.get("preferredauthentications") != "publickey"):
            raise ValueError
    except (ValueError, OSError, subprocess.SubprocessError):
        raise ConfigIsolationError("SSH_CONFIG_INVALID", "SSH 配置未通过生产隔离、回环端口或认证校验。") from None
    return cfg


def validate_us1_ssh_config(layout: OpsLayout, view: ViewConfig, *, runner=None) -> Path:
    cfg = layout.resolve_us1_ssh_config_path()
    try:
        raw = _ssh_fields(layout, layout.read(cfg).decode(), strict_paths=True)
        required = {"userknownhostsfile", "identityfile"}
        if not required <= raw.keys():
            raise ValueError
        argv = [_SSH, "-F", str(cfg), "-G", view.ssh_us1_host_alias]
        check_args(argv)
        result = (runner or _ssh_run)(layout, argv)
        if result.returncode:
            raise ValueError
        fields = _ssh_fields(layout, result.stdout, strict_paths=True)
        host, port = fields.get("hostname", ""), fields.get("port", "")
        if (not required <= fields.keys() or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host)
                or host.lower().rstrip(".") == "localhost"
                or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535
                or fields.get("stricthostkeychecking") not in {"yes", "true"}
                or fields.get("preferredauthentications") != "publickey"):
            raise ValueError
    except (ValueError, OSError, subprocess.SubprocessError, ConfigIsolationError):
        raise ConfigIsolationError("SSH_CONFIG_INVALID", "US1 SSH 配置未通过生产隔离或认证校验。") from None
    return cfg


@dataclass(frozen=True)
class ForwardStatus:
    running: bool
    reused: bool
    pid: int | None
    control_socket: str
    endpoints: dict[str, str]
    dry_run: bool = False


def is_socket(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ConfigIsolationError("SSH_SOCKET_INVALID", "控制路径不是当前用户拥有的套接字。")
    return True


def remove_dead_socket(path: Path) -> None:
    if not is_socket(path):
        return
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(0.5)
        result = client.connect_ex(str(path))
    if result == errno.ECONNREFUSED and is_socket(path):
        path.unlink(missing_ok=True)


class MonitoringForwarder(Background):
    def __init__(self, layout: OpsLayout, view: ViewConfig, *, validator=None, control_runner=None,
                 port_owner_checker=None, pid_checker=None, **hooks):
        super().__init__(**hooks)
        self.layout, self.view = layout, view
        self.sock = layout.runtime_dir / "ctl.sock"
        self.validate = validator or validate_prod_ssh_config
        self.control = control_runner or _ssh_run
        self.owner = port_owner_checker or (lambda port: listener_pid(port, {"ssh"}))
        self.pid_checker = pid_checker
        self.targets = {
            "prometheus": (view.prometheus_local_port, view.prometheus_remote_port),
            "alertmanager": (view.alertmanager_local_port, view.alertmanager_remote_port),
        }

    def _control(self, operation, *, cfg="/dev/null", forwards=(), sock=None) -> bool:
        argv = [_SSH, "-F", str(cfg), "-S", str(sock or self.sock), "-O", operation,
                *forwards, self.view.ssh_host_alias]
        try:
            return self.control(self.layout, argv).returncode == 0
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return False

    def _listening(self, ports, pid):
        return all(self.probe(p) and self.owner(p) == pid for p in ports)

    def _managed(self, pid, sockets):
        if self.pid_checker:
            return self.pid_checker(pid)
        return any(matches(pid, {"ssh"}, str(path)) for path in sockets)

    def inspect_status(self) -> dict:
        state = load_runtime_state(self.layout)
        pid, ports = state.ssh_forward_pid, state.forwarded_ports
        running = bool(pid and ports and is_socket(self.sock) and self._managed(pid, [self.sock])
                       and self._control("check") and self._listening(ports, pid))
        return {"running": running, "pid": pid, "forwarded_ports": ports}

    def start(self, target: str = "all", *, dry_run: bool = False,
              startup_timeout: float = 10.0) -> ForwardStatus:
        if target not in ("all", *self.targets):
            raise ForwardError("INVALID_TARGET", "监控转发目标无效。")
        if len(str(self.sock).encode()) >= 100:
            raise ForwardError("SOCKET_PATH_TOO_LONG", "SSH 控制套接字路径必须短于 100 字节。")
        pairs = self.targets if target == "all" else {target: self.targets[target]}
        urls = {name: f"http://{LOOPBACK}:{local}" for name, (local, _) in pairs.items()}
        ports = [local for local, _ in pairs.values()]
        if dry_run:
            return ForwardStatus(True, False, None, str(self.sock), urls, True)

        cfg = self.validate(self.layout, self.view)
        ensure_ops_dirs(self.layout)
        state = load_runtime_state(self.layout)
        if is_socket(self.sock):
            if self._control("check", cfg=cfg):
                # A previous invocation may have exited after binding but before
                # recording state. Only recover listeners of this exact master.
                owned = {}
                for port, _ in self.targets.values():
                    if self.probe(port):
                        owner = self.owner(port)
                        if type(owner) is int and self._managed(owner, [self.sock]):
                            owned[port] = owner
                        elif port in ports:
                            raise ForwardError("FORWARD_PORT_CONFLICT", f"监控回环端口 {port} 已占用。")
                if len(set(owned.values())) > 1:
                    raise ForwardError("FORWARD_PORT_CONFLICT", "监控端口由不同 SSH 进程占用。")
                if owned:
                    pid = next(iter(owned.values()))
                    state.ssh_forward_pid = pid
                    state.ssh_control_socket = str(self.sock)
                    state.forwarded_ports = sorted(set(state.forwarded_ports).union(owned))
                    save_runtime_state(self.layout, state)
                    if set(ports) <= owned.keys():
                        return ForwardStatus(True, True, pid, str(self.sock), urls)
                self.stop()
                state = load_runtime_state(self.layout)
            else:
                remove_dead_socket(self.sock)
                if is_socket(self.sock):
                    raise ForwardError("SOCKET_BUSY", "无法确认现有控制套接字的归属。")
        if state.ssh_forward_pid and self._managed(state.ssh_forward_pid, [self.sock]):
            raise ForwardError("FORWARD_START_FAILED", "已有 SSH 主进程未就绪，请先关闭。")
        for port in ports:
            if self.probe(port):
                raise ForwardError("FORWARD_PORT_CONFLICT", f"监控回环端口 {port} 已占用。")

        forwards = []
        for local, remote in pairs.values():
            forwards += ["-L", f"{LOOPBACK}:{local}:{LOOPBACK}:{remote}"]
        argv = [
            _SSH, "-F", str(cfg), "-M", "-S", str(self.sock), "-N", "-T",
            "-o", "ClearAllForwardings=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "PreferredAuthentications=publickey",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3", *forwards, self.view.ssh_host_alias,
        ]
        failure = ForwardError("FORWARD_START_FAILED", "监控转发启动失败或超时。")
        requested = False

        def ready(master):
            nonlocal requested
            if not is_socket(self.sock):
                return False
            if self._listening(ports, master):
                return True
            # OpenSSH clears even argv -L with ClearAllForwardings=yes. Add
            # only our explicit loopback pairs over the new mux socket.
            if not requested and self._control("check", cfg=cfg):
                if not self._control("forward", forwards=forwards):
                    raise failure
                requested = True
            return False

        def record(master):
            state.ssh_forward_pid = master
            state.ssh_control_socket = str(self.sock)
            state.forwarded_ports = ports
            save_runtime_state(self.layout, state)

        try:
            pid = self.start_child(argv, _ssh_env(self.layout), ready, record, startup_timeout, failure)
        except BaseException:
            remove_dead_socket(self.sock)
            raise
        return ForwardStatus(True, False, pid, str(self.sock), urls)

    def stop(self, dry_run: bool = False, stop_timeout: float = 5.0) -> dict:
        if dry_run:
            return {"stopped": True, "dry_run": True}
        state = load_runtime_state(self.layout)
        sockets = {self.sock}
        if state.ssh_control_socket:
            path = Path(state.ssh_control_socket)
            if ".." not in path.parts and path.is_relative_to(self.layout.base_dir):
                for parent in reversed(path.parents):
                    if parent.is_relative_to(self.layout.base_dir):
                        verify_controlled_dir(parent)
                sockets.add(path)
        for path in sockets:
            if is_socket(path):
                self._control("exit", sock=path)
        failure = ForwardError("FORWARD_STOP_FAILED", "SSH 进程、控制套接字或监控端口尚未关闭。")
        if state.ssh_forward_pid:
            self.stop_pids({state.ssh_forward_pid}, lambda pid: self._managed(pid, sockets),
                           stop_timeout, failure)
        for path in sockets:
            remove_dead_socket(path)
            if is_socket(path):
                raise failure
        if not self.wait_for(lambda: not any(map(self.probe, state.forwarded_ports)), stop_timeout):
            raise failure
        state.ssh_forward_pid = state.ssh_control_socket = None
        state.forwarded_ports = []
        save_runtime_state(self.layout, state)
        return {"stopped": True, "dry_run": False}
