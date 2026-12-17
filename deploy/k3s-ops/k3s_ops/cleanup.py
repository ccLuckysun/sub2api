"""Ordered shutdown and an independent, fail-closed local residue audit."""

from dataclasses import asdict, dataclass
import os
from pathlib import Path
import stat

from ._process import listening
from .config import (
    LOOPBACK, OpsLayout, RuntimeState, ViewConfig, clear_runtime_state,
    load_or_init_view_config, load_runtime_state,
)
from .errors import AuditError, OpsError, redact_sensitive
from .headlamp import HeadlampManager
from .shortcuts import MonitoringForwarder, remove_dead_socket
from .tunnel import TunnelManager, _find, _probe, _query


@dataclass(frozen=True)
class AuditReport:
    clean: bool
    wg_pids: tuple[int, ...]
    listening_ports: dict[int, str]
    ssh_sockets: tuple[str, ...]
    ssh_pids: tuple[int, ...]
    temp_files: tuple[str, ...]
    dry_run: bool = False


def _inspect_ports(ports):
    found = {}
    for port in sorted(ports):
        fields = listening(port)
        reachable = _probe(port)
        if not (fields or reachable):
            continue
        commands = [f[1:] for f in fields if f.startswith("c")]
        pids = [f[1:] for f in fields if f.startswith("p")]
        addresses = [f[1:] for f in fields if f.startswith("n")]
        if len(commands) == len(pids) == 1 and addresses == [f"{LOOPBACK}:{port}"]:
            found[port] = redact_sensitive(f"{commands[0]} pid={pids[0]}")
        else:
            found[port] = "unidentified"
    return found


def _ssh_pids(layout, view):
    rows = _query("/bin/ps", "-ww", "-u", str(os.getuid()), "-o", "pid=,ucomm=,args=")
    markers = (str(layout.base_dir), f"{LOOPBACK}:{view.tunnel_ssh_port}",
               "ctl.sock", view.ssh_host_alias, view.ssh_us1_host_alias,
               "ops-us1.sock", "ops-us2.sock")
    pids = []
    for line in rows:
        fields = line.split(None, 2)
        if (len(fields) == 3 and Path(fields[1]).name == "ssh"
                and any(marker in fields[2] for marker in markers)):
            pids.append(int(fields[0]))
    return tuple(pids)


def _scan(layout):
    sockets, temps = [], []
    if not os.path.lexists(layout.base_dir):
        return (), ()
    layout.check_dirs()
    if not layout.ops_dir.exists():
        return (), ()

    def failed(error):
        raise error

    for directory, _, files in os.walk(layout.ops_dir, followlinks=False, onerror=failed):
        for name in files:
            path = Path(directory) / name
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            relative = redact_sensitive(str(path.relative_to(layout.base_dir)))
            if stat.S_ISSOCK(mode):
                sockets.append(relative)
            if (path.is_relative_to(layout.runtime_dir)
                    and (name.endswith(".pem") or name.startswith("."))):
                temps.append(relative)
    return tuple(sorted(sockets)), tuple(sorted(temps))


def _ports(view, state):
    ports = {view.tunnel_api_port, view.tunnel_ssh_port, 18443, view.headlamp_port,
             view.prometheus_local_port, view.alertmanager_local_port, *state.forwarded_ports}
    if state.headlamp_port:
        ports.add(state.headlamp_port)
    return ports


class ZeroResidueAuditor:
    def __init__(self, layout: OpsLayout, view: ViewConfig | None = None, *, wg_finder=_find,
                 port_inspector=_inspect_ports, ssh_proc_finder=_ssh_pids, fs_scanner=_scan,
                 extra_ports=()):
        self.layout, self.view = layout, view
        self.wg_finder, self.inspect = wg_finder, port_inspector
        self.ssh_finder, self.scan = ssh_proc_finder, fs_scanner
        self.extra_ports = set(extra_ports)
        self._viewer = None

    def _viewer_resources(self):
        """Only independently identified Stage 1 processes can be preserved."""
        view = self.view
        ports, pids, sockets = {}, set(), set()
        desktop = HeadlampManager(self.layout, view)
        head = desktop.inspect_status()
        if head["running"] and head["port"] == view.headlamp_port:
            ports[head["port"]] = desktop.owner(head["port"])
        forward = MonitoringForwarder(self.layout, view)
        status = forward.inspect_status()
        if status["running"] and set(status["forwarded_ports"]) <= {
                view.prometheus_local_port, view.alertmanager_local_port}:
            pids.add(status["pid"])
            sockets.add(str(forward.sock.relative_to(self.layout.base_dir)))
            ports.update(dict.fromkeys(status["forwarded_ports"], status["pid"]))
        return ports, pids, sockets

    def remember_viewer(self):
        self._viewer = self._viewer_resources()

    def audit(self, *, allow_unowned_tunnel: bool = False, unowned_tunnel_pids: tuple[int, ...] = (),
              dry_run: bool = False) -> AuditReport:
        if dry_run:
            return AuditReport(True, (), {}, (), (), (), True)
        exists = os.path.lexists(self.layout.base_dir)
        view = self.view or (load_or_init_view_config(self.layout) if exists else ViewConfig())
        state = load_runtime_state(self.layout) if exists else RuntimeState()
        wg = tuple(self.wg_finder())
        ports = self.inspect(_ports(view, state) | self.extra_ports)
        sockets, temps = self.scan(self.layout)
        ssh = tuple(self.ssh_finder(self.layout, view))
        allowed = set(unowned_tunnel_pids).intersection(wg) if allow_unowned_tunnel else set()
        owners = {f"us2-wireguard pid={pid}" for pid in allowed}
        unexpected = {p for p, name in ports.items()
                      if p not in (view.tunnel_api_port, view.tunnel_ssh_port, 18443)
                      or name not in owners}
        remaining_ssh, remaining_sockets = set(ssh), set(sockets)
        if allowed and self._viewer is not None and self._viewer == self._viewer_resources():
            listeners, masters, paths = self._viewer
            for port, pid in listeners.items():
                if pid and ports.get(port, "").endswith(f" pid={pid}"):
                    unexpected.discard(port)
            remaining_ssh -= masters
            remaining_sockets -= paths
        clean = not (set(wg) - allowed or unexpected or remaining_sockets or remaining_ssh or temps)
        return AuditReport(clean, wg, ports, tuple(sockets), ssh, tuple(temps))


def _remove_runtime_files(layout):
    layout.check_dirs()
    if not layout.runtime_dir.exists():
        return
    for path in layout.runtime_dir.iterdir():
        info = path.lstat()
        if stat.S_ISSOCK(info.st_mode):
            remove_dead_socket(path)
        elif (path.name.endswith(".pem") and stat.S_ISREG(info.st_mode)
              and info.st_uid == os.getuid()):
            path.unlink(missing_ok=True)


def shutdown_and_audit(layout: OpsLayout, *, respect_external_tunnel: bool = False,
                       dry_run: bool = False, view=None, forwarder=None, headlamp=None,
                       tunnel_mgr=None, auditor=None) -> dict:
    if dry_run:
        view, state = ViewConfig(), RuntimeState()
    else:
        view = view or load_or_init_view_config(layout)
        state = load_runtime_state(layout)
    forwarder = forwarder or MonitoringForwarder(layout, view)
    headlamp = headlamp or HeadlampManager(layout, view)
    tunnel_mgr = tunnel_mgr or TunnelManager(layout, view)
    # Keep the old port set even if stop() or clear_runtime_state removes it.
    auditor = auditor or ZeroResidueAuditor(layout, view, extra_ports=_ports(view, state))
    failures = []

    def attempt(action, **kwargs):
        try:
            return action(**kwargs)
        except (OpsError, OSError) as error:
            failures.append(error)
            return {}

    forwards = attempt(forwarder.stop, dry_run=dry_run)
    desktop = attempt(headlamp.stop, dry_run=dry_run)
    if not dry_run:
        attempt(lambda: _remove_runtime_files(layout))
    tunnel = attempt(tunnel_mgr.stop_tunnel, only_if_owned=respect_external_tunnel, dry_run=dry_run)
    external = ()
    if respect_external_tunnel and tunnel.get("skipped_unowned"):
        external = tuple(tunnel.get("remaining_pids", ()))
    if not dry_run and tunnel.get("stopped"):
        attempt(lambda: clear_runtime_state(layout))
    report = auditor.audit(allow_unowned_tunnel=bool(external), unowned_tunnel_pids=external,
                           dry_run=dry_run)
    if not report.clean:
        raise AuditError("RESIDUE_DETECTED",
                         f"残留检查未通过。隧道 {len(report.wg_pids)}，端口 {sorted(report.listening_ports)}，"
                         f"SSH 套接字 {len(report.ssh_sockets)}，SSH 进程 {len(report.ssh_pids)}，"
                         f"临时文件 {len(report.temp_files)}。")
    if failures:
        raise failures[0]
    return {"forward": forwards, "headlamp": desktop, "tunnel": tunnel, "dry_run": dry_run,
            "preserved_external_tunnel": bool(external), "audit": asdict(report)}
