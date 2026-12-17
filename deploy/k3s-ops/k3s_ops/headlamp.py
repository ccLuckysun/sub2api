"""Launch an isolated Headlamp instance on the verified production session."""

from dataclasses import dataclass
import os
from pathlib import Path

from ._process import Background, client_env, executable, listener_pid, matches, subdir
from .config import (
    OpsLayout, ValidatedKubeconfig, ViewConfig, ensure_ops_dirs, load_runtime_state,
    save_runtime_state, validate_prod_kubeconfig,
)
from .errors import LauncherError

_DEFAULT = "/Applications/Headlamp.app/Contents/MacOS/Headlamp"
_NAMES = {"Headlamp", "headlamp-server"}


@dataclass(frozen=True)
class HeadlampStatus:
    running: bool
    reused: bool
    pid: int | None
    port: int
    headless: bool
    binary_path: str
    dry_run: bool = False


class HeadlampManager(Background):
    def __init__(self, layout: OpsLayout, view: ViewConfig, *, binary_resolver=None,
                 port_owner_checker=None, pid_checker=None, **hooks):
        super().__init__(**hooks)
        self.layout, self.view = layout, view
        self.binary = os.environ.get("SUB2API_HEADLAMP_BIN") or _DEFAULT
        self.resolve = binary_resolver or (lambda: self.binary)
        self.owner = port_owner_checker or (lambda port: listener_pid(port, _NAMES))
        self.alive = pid_checker or (lambda pid: matches(pid, _NAMES))
        marker = f"--user-data-dir={layout.headlamp_dir / 'app-data'}"
        self.managed = pid_checker or (lambda pid: matches(pid, _NAMES, marker))

    def inspect_status(self) -> dict:
        state = load_runtime_state(self.layout)
        port = state.headlamp_port or self.view.headlamp_port
        running = bool(state.headlamp_pid and self.managed(state.headlamp_pid)
                       and self.probe(port) and self.owner(port))
        return {"running": running, "pid": state.headlamp_pid, "port": port}

    def launch(self, kube: ValidatedKubeconfig | None = None, *, headless: bool = False,
               dry_run: bool = False, startup_timeout: float = 15.0) -> HeadlampStatus:
        port = self.view.headlamp_port
        if dry_run:
            return HeadlampStatus(True, False, None, port, headless, self.binary, True)
        state = load_runtime_state(self.layout)
        if kube is None and state.verified_cluster_uid:
            kube = validate_prod_kubeconfig(self.layout, self.view.tunnel_api_port)
        if not isinstance(kube, ValidatedKubeconfig) or kube.connect_port != self.view.tunnel_api_port:
            raise LauncherError("SESSION_REQUIRED", "请先校验生产集群身份。")
        binary = executable(Path(self.resolve()))
        if self.probe(port):
            if (state.headlamp_pid and self.managed(state.headlamp_pid)
                    and state.headlamp_port in (None, port) and self.owner(port)):
                return HeadlampStatus(True, True, state.headlamp_pid, port, headless, binary)
            raise LauncherError("HEADLAMP_PORT_CONFLICT", f"Headlamp 回环端口 {port} 已占用或归属不明。")
        if state.headlamp_pid and self.managed(state.headlamp_pid):
            raise LauncherError("HEADLAMP_START_FAILED", "已有 Headlamp 未就绪或端口已变更，请先关闭。")

        ensure_ops_dirs(self.layout)
        app_data = subdir(self.layout.headlamp_dir, "app-data")
        env = client_env({
            "HOME": str(self.layout.home_dir), "SHELL": "/bin/sh",
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "KUBECONFIG": str(kube.path),
            "HEADLAMP_CONFIG_KUBECONFIG": str(kube.path),
        })
        argv = [binary, f"--user-data-dir={app_data}", f"--port={port}"]
        if headless:
            argv.append("--headless")

        def record(pid):
            state.headlamp_pid, state.headlamp_port = pid, port
            save_runtime_state(self.layout, state)

        failure = LauncherError("HEADLAMP_START_FAILED", "Headlamp 启动失败或超时。")
        self.child = None
        try:
            pid = self.start_child(argv, env, lambda _: self.probe(port) and self.owner(port),
                                   record, startup_timeout, failure)
        except BaseException:
            # The embedded server can outlive Electron, including on a failed state write.
            if self.child is not None:
                listener = self.owner(port)
                if type(listener) is int and listener != self.child.pid:
                    self.stop_pids({listener}, self.alive, 2.0, failure)
            raise
        return HeadlampStatus(True, False, pid, port, headless, binary)

    def stop(self, dry_run: bool = False, stop_timeout: float = 5.0) -> dict:
        if dry_run:
            return {"stopped": True, "dry_run": True}
        state = load_runtime_state(self.layout)
        port = state.headlamp_port or self.view.headlamp_port
        targets = {state.headlamp_pid} if state.headlamp_pid else set()
        listener = self.owner(port)
        if type(listener) is int:
            targets.add(listener)
        failure = LauncherError("HEADLAMP_STOP_FAILED", f"Headlamp 或端口 {port} 尚未关闭。")

        def managed(pid):
            return self.alive(pid) if pid == listener else self.managed(pid)

        self.stop_pids(targets, managed, stop_timeout, failure)
        if not self.wait_for(lambda: not self.probe(port), stop_timeout):
            raise failure
        state.headlamp_pid = state.headlamp_port = None
        save_runtime_state(self.layout, state)
        return {"stopped": True, "dry_run": False}
