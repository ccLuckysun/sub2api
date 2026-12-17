"""Local userspace tunnel lifecycle. No host network configuration."""

from collections.abc import Callable
from dataclasses import dataclass
import os
import signal
import socket
import subprocess
import time

from .config import (
    LOOPBACK, OpsLayout, RuntimeState, ViewConfig, clean_subprocess_env,
    ensure_operator_env, ensure_ops_dirs, load_runtime_state, require_unprivileged, save_runtime_state, utc_now,
)
from .errors import TunnelError

_PROGRAM = "us2-wireguard"


@dataclass(frozen=True)
class TunnelStatus:
    running: bool
    reused: bool
    owned: bool
    pid: int | None
    api_port: int
    ssh_port: int
    ports_ready: bool
    binary_path: str | None
    dry_run: bool = False


def _query(*args: str) -> list[str]:
    ensure_operator_env()
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=3,
                                env=clean_subprocess_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise TunnelError("INSPECTION_FAILED", "无法检查本地隧道。") from None
    if result.returncode == 1 and not result.stdout:
        return []
    if result.returncode:
        raise TunnelError("INSPECTION_FAILED", "无法确认隧道进程或监听端口归属。")
    return result.stdout.splitlines()


def _find() -> list[int]:
    return [int(line) for line in _query("/usr/bin/pgrep", "-x", _PROGRAM)]


def _probe(port: int) -> bool:
    try:
        with socket.create_connection((LOOPBACK, port), timeout=0.5):
            return True
    except OSError:
        return False


def _listener(port: int) -> int | None:
    lines = _query("/usr/sbin/lsof", "-nP", "+c", "0", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpcn")
    pids = [int(line[1:]) for line in lines if line.startswith("p")]
    names = [line[1:] for line in lines if line.startswith("n")]
    if len(pids) == 1 and names == [f"{LOOPBACK}:{port}"] and f"c{_PROGRAM}" in lines:
        return pids[0]
    return None


class TunnelManager:
    def __init__(
        self, layout: OpsLayout, view: ViewConfig, *,
        wg_finder: Callable[[], list[int]] = _find,
        port_prober: Callable[[int], bool] = _probe,
        port_owner_checker: Callable[[int], int | str | None] = _listener,
        spawner: Callable[..., subprocess.Popen] | None = None,
        killer: Callable[[int, int], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.layout, self.view = layout, view
        self.ports = (view.tunnel_api_port, view.tunnel_ssh_port)
        self.find, self.probe, self.owner = wg_finder, port_prober, port_owner_checker
        self.spawn = subprocess.Popen if spawner is None else spawner
        self.kill = os.kill if killer is None else killer
        self.clock, self.sleep = clock, sleeper
        self._child: subprocess.Popen | None = None

    def _pids(self) -> list[int]:
        if self._child is not None and self._child.poll() is not None:
            self._child = None
        pids = self.find()
        if self._child is not None and self._child.pid not in pids:
            # A live Popen handle also identifies our child during pgrep races.
            return [*pids, self._child.pid]
        return pids

    def _ready_pid(self, pids: list[int]) -> int | None:
        """Both ports must be on loopback and belong to the same live tunnel."""
        ready = []
        for port in self.ports:
            if not self.probe(port):
                continue
            owner = self.owner(port) if pids else None
            # A process-name-only checker is unambiguous for one candidate.
            if (owner is True or owner == _PROGRAM) and len(pids) == 1:
                owner = pids[0]
            if type(owner) is not int or owner not in pids or (ready and owner != ready[0]):
                raise TunnelError("PORT_CONFLICT", f"回环端口 {port} 已被占用或归属不明。")
            ready.append(owner)
        return ready[0] if len(ready) == 2 else None

    def inspect_status(self) -> TunnelStatus:
        require_unprivileged()
        state = load_runtime_state(self.layout)
        pids = self._pids()
        ready = self._ready_pid(pids)
        pid = ready or (state.tunnel_pid if state.tunnel_pid in pids else next(iter(pids), None))
        owned = state.tunnel_owned and pid is not None and state.tunnel_pid == pid
        return TunnelStatus(bool(pids), ready is not None, owned, pid, *self.ports, ready is not None, None)

    def _record(self, status: TunnelStatus) -> None:
        state = load_runtime_state(self.layout)
        if not status.reused:
            state.tunnel_started_at = utc_now()
        elif not status.owned:
            state.tunnel_started_at = None
        state.tunnel_pid = status.pid
        state.tunnel_owned = status.owned
        state.verified_cluster_uid = None
        save_runtime_state(self.layout, state)

    def ensure_tunnel(self, dry_run: bool = False, startup_timeout: float = 25.0) -> TunnelStatus:
        require_unprivileged()
        if dry_run:
            path = os.environ.get("SUB2API_WG_BIN") or str(self.layout.base_dir / "bin" / _PROGRAM)
            return TunnelStatus(True, False, True, None, *self.ports, True, path, True)

        status = self.inspect_status()
        if status.running:
            if not status.ports_ready:
                self.sleep(1.5)
                status = self.inspect_status()
            if not status.ports_ready:
                raise TunnelError("TUNNEL_DEGRADED", "检测到已有 us2-wireguard 进程但本地回环端口未就绪，请先审计或关闭残留进程。")
            self._record(status)
            return status

        binary = str(self.layout.resolve_wg_binary())
        ensure_ops_dirs(self.layout)
        try:
            proc = self.spawn(
                [binary, "-duration", self.view.tunnel_duration], start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={"HOME": str(self.layout.home_dir), "PATH": "/usr/bin:/bin"},
            )
        except OSError:
            raise TunnelError("TUNNEL_START_FAILED", "无法启动本地隧道程序。") from None
        self._child = proc
        try:
            deadline = self.clock() + startup_timeout
            while proc.poll() is None:
                if self._ready_pid([proc.pid]) == proc.pid and proc.poll() is None:
                    status = TunnelStatus(True, False, True, proc.pid, *self.ports, True, binary)
                    self._record(status)
                    return status
                if self.clock() >= deadline:
                    break
                self.sleep(0.1)
            raise TunnelError("TUNNEL_START_FAILED", "隧道提前退出或启动超时。")
        except BaseException:
            self._terminate_child()
            raise

    def _terminate_child(self) -> None:
        # State may not have been saved or may no longer be readable.
        proc = self._child
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        self._child = None

    def _wait(self, targets: set[int], timeout: float) -> list[int]:
        deadline = self.clock() + timeout
        while True:
            pids = self._pids()
            if not targets.intersection(pids) or self.clock() >= deadline:
                return pids
            self.sleep(0.1)

    def _signal(self, targets: set[int], sig: signal.Signals) -> None:
        for pid in targets:
            if pid <= 1:
                raise TunnelError("INVALID_PID", "隧道进程号无效。")
            try:
                self.kill(pid, sig)
            except ProcessLookupError:
                pass
            except OSError:
                raise TunnelError("TUNNEL_STOP_FAILED", "无法向隧道进程发送停止信号。") from None

    def stop_tunnel(self, only_if_owned: bool = False, dry_run: bool = False,
                    stop_timeout: float = 5.0) -> dict:
        require_unprivileged()
        if dry_run:
            return {"stopped": True, "skipped_unowned": False, "dry_run": True}
        try:
            state = load_runtime_state(self.layout)
            pids = self._pids()
        except Exception:
            self._terminate_child()
            raise
        if only_if_owned and (not state.tunnel_owned or state.tunnel_pid not in pids):
            return {"stopped": False, "skipped_unowned": True, "remaining_pids": pids}

        targets = {pid for pid in pids if not only_if_owned or pid == state.tunnel_pid}
        self._signal(targets, signal.SIGTERM)
        remaining = self._wait(targets, stop_timeout)
        if targets.intersection(remaining):
            self._signal(targets.intersection(remaining), signal.SIGKILL)
            remaining = self._wait(targets, 2.0)

        open_ports = [port for port in self.ports if self.probe(port)]
        if not targets.intersection(remaining):
            self._clear_tunnel(state)
        if remaining or open_ports:
            raise TunnelError("TUNNEL_STOP_FAILED", "清理后仍有隧道进程或回环端口监听，请审计。")
        return {"stopped": True, "skipped_unowned": False, "remaining_pids": remaining,
                "open_ports": open_ports}

    def _clear_tunnel(self, state: RuntimeState) -> None:
        state.tunnel_pid = state.tunnel_started_at = state.verified_cluster_uid = None
        state.tunnel_owned = False
        save_runtime_state(self.layout, state)
