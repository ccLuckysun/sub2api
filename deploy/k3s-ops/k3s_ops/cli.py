"""Command-line entry point for the Mac production cluster viewer and release tools."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys

from .builder import ImageBuilder
from .cleanup import ZeroResidueAuditor, shutdown_and_audit
from .config import (
    LOOPBACK, OpsLayout, ViewConfig, ensure_operator_env, load_expected_uids,
    load_or_init_view_config, load_runtime_state, validate_prod_kubeconfig,
)
from .distribute import ImageDistributor, verify_local_archive
from .errors import AuditError, ConfigIsolationError, OpsError, PrivilegeError, redact_sensitive
from .headlamp import HeadlampManager
from .identity import ClusterIdentityVerifier, establish_verified_session
from .ledger import load_ledger
from .release import ReleaseOrchestrator
from .shortcuts import K9sLauncher, MonitoringForwarder, validate_prod_ssh_config
from .tunnel import TunnelManager


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse echoes arbitrary argument values, including invalid ones.
        raise ConfigIsolationError("USAGE", "参数无效，请用 k3s-ops --help 查看用法。")


def _parser():
    shared = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    shared.add_argument("--dry-run", action="store_true", help="离线模拟，不读取生产配置")
    shared.add_argument("--json", action="store_true", help="输出 JSON")
    parser = _Parser(prog="k3s-ops", parents=[shared], allow_abbrev=False)
    subs = parser.add_subparsers(dest="action", required=True)

    def command(name, help_text):
        return subs.add_parser(name, help=help_text, parents=[shared], allow_abbrev=False)

    up = command("up", "校验集群并启动 Headlamp")
    up.add_argument("--with-monitoring", action="store_true")
    up.add_argument("--no-headlamp", action="store_true")
    for sub in (up, command("headlamp", "启动或复用 Headlamp")):
        sub.add_argument("--headless", action="store_true")
    k9s = command("k9s", "打开 k9s，默认为只读")
    k9s.add_argument("-A", "--all-namespaces", action="store_true")
    k9s.add_argument("--write", action="store_true")
    k9s.add_argument("-c", "--command")
    forward = command("forward", "管理监控回环转发")
    forward.add_argument("--target", choices=("all", "prometheus", "alertmanager"), default="all")
    forward.add_argument("--stop", action="store_true")
    command("status", "检查本地状态").add_argument("--verify-remote", action="store_true")
    command("down", "关闭并审计").add_argument("--respect-external-tunnel", action="store_true")
    command("audit", "检查进程、监听端口、套接字与临时文件")
    config = command("check-config", "离线检查生产配置")
    config.add_argument("--init-view", action="store_true")
    config.add_argument("--with-ssh", action="store_true")
    build = command("build", "构建并校验本地生产镜像")
    distribute = command("distribute", "经 WireGuard 分发并核验两端镜像")
    deploy = command("deploy", "构建、分发并依次替换 US1、US2 应用")
    rollback = command("rollback", "串行回滚至已验证版本")
    for sub in (build, distribute, deploy):
        sub.add_argument("--tag")
    for sub in (build, deploy):
        sub.add_argument("--allow-dirty", action="store_true")
    for sub in (distribute, deploy, rollback):
        sub.add_argument("--wg-relay", action="store_true")
    for sub in (deploy, rollback):
        sub.add_argument("--respect-external-tunnel", action="store_true", help="保留复用隧道（默认始终保留）")
    distribute.add_argument("--release-dir", type=Path)
    deploy.add_argument("--skip-build", action="store_true")
    rollback.add_argument("--to-tag")
    command("releases", "查看本地发布账本").add_argument("--verify", action="store_true",
                                                    help="复核所有本地构建归档")
    return parser


def _identity(report):
    return {"verified": report.verified, "cluster_uid_prefix": report.cluster_uid[:8],
            "namespace": report.namespace,
            "nodes": {node.name: node.ready for node in report.nodes},
            "core_pods": {pod.name: {"phase": pod.phase, "ready": pod.ready}
                          for pod in report.core_pods}}


def _tunnel(status):
    return {"running": status.running, "owned": status.owned, "reused": status.reused,
            "ports_ready": status.ports_ready, "pid": status.pid,
            "api": f"{LOOPBACK}:{status.api_port}", "ssh": f"{LOOPBACK}:{status.ssh_port}"}


def _launch(args, layout, view):
    dry = args.dry_run
    manager = TunnelManager(layout, view)
    desktop = HeadlampManager(layout, view)
    forwarder = MonitoringForwarder(layout, view)
    with_pods = args.action in ("up", "headlamp")
    tunnel, report = establish_verified_session(
        layout, view, manager, include_pods=with_pods, dry_run=dry, validate_local=not dry)
    rollback = []
    if not dry and not tunnel.reused and tunnel.owned:
        rollback.append(lambda: manager.stop_tunnel(only_if_owned=True))
    try:
        result = {"dry_run": dry, "tunnel": _tunnel(tunnel), "identity": _identity(report)}
        if args.action == "k9s":
            kube = None if dry else validate_prod_kubeconfig(layout, view.tunnel_api_port)
            result["k9s"] = K9sLauncher(layout, view).run(
                kube, all_namespaces=args.all_namespaces, writable=args.write,
                resource_cmd=args.command, dry_run=dry)
        if with_pods and not getattr(args, "no_headlamp", False):
            # launch() and start() unwind their own partial children on failure.
            head = desktop.launch(headless=args.headless, dry_run=dry)
            if not dry and not head.reused:
                rollback.append(desktop.stop)
            result["headlamp"] = {"running": head.running, "reused": head.reused,
                                  "pid": head.pid, "port": head.port, "headless": head.headless,
                                  "url": f"http://{LOOPBACK}:{head.port}"}
        if args.action == "forward" or getattr(args, "with_monitoring", False):
            forward = forwarder.start(getattr(args, "target", "all"), dry_run=dry)
            if not dry and not forward.reused:
                rollback.append(forwarder.stop)
            result["forward"] = {"running": forward.running, "reused": forward.reused,
                                 "pid": forward.pid, "endpoints": forward.endpoints}
        return result
    except BaseException as error:
        failed = False
        for stop in reversed(rollback):
            try:
                stop()
            except Exception:
                failed = True
        if failed:
            raise AuditError("ROLLBACK_FAILED", "启动回滚未完成，请运行 down 和 audit。") from error
        raise


def _release_command(args):
    dry = args.dry_run
    layout = None if dry else OpsLayout()
    if args.action == "build":
        return ImageBuilder().build(layout, tag=args.tag, allow_dirty=args.allow_dirty, dry_run=dry)
    if args.action == "distribute":
        return ImageDistributor().distribute(layout, release_dir=args.release_dir, tag=args.tag,
                                             wg_relay=args.wg_relay, dry_run=dry)
    if args.action == "releases":
        entries = [] if dry else load_ledger(layout)
        if args.verify:
            for entry in entries:
                if entry["source"] == "built":
                    verify_local_archive(layout, entry)
                    entry["archive_verified"] = True
        return {"dry_run": dry, "releases": entries}

    def progress(message):
        if not args.json:
            print(redact_sensitive(message), file=sys.stderr, flush=True)

    engine = ReleaseOrchestrator(progress=progress)
    common = {"wg_relay": args.wg_relay, "respect_external_tunnel": args.respect_external_tunnel,
              "dry_run": dry}
    if args.action == "deploy":
        return engine.deploy(layout, tag=args.tag, skip_build=args.skip_build,
                             allow_dirty=args.allow_dirty, **common)
    return engine.rollback(layout, to_tag=args.to_tag, **common)


def _dispatch(args):
    dry = args.dry_run
    ensure_operator_env(allow_non_darwin=dry)
    if args.action in ("build", "distribute", "deploy", "rollback", "releases"):
        return _release_command(args)
    # Never resolve the operator's production or historical roots for a rehearsal.
    layout = OpsLayout(Path("/offline/sub2api-prod")) if dry else OpsLayout()
    if args.action == "audit":
        return asdict(ZeroResidueAuditor(layout).audit(dry_run=dry))
    if args.action == "down":
        return shutdown_and_audit(layout, respect_external_tunnel=args.respect_external_tunnel,
                                  dry_run=dry)
    view = ViewConfig() if dry else load_or_init_view_config(
        layout, persist=args.action == "check-config" and args.init_view)
    if args.action == "check-config":
        if dry:
            return {"dry_run": True, "checks": ["view", "uids", "kubeconfig"]
                    + (["ssh"] if args.with_ssh else [])}
        load_expected_uids(layout)
        validate_prod_kubeconfig(layout, view.tunnel_api_port)
        ssh = args.with_ssh or os.path.lexists(layout.resolve_ssh_config_path())
        if ssh:
            validate_prod_ssh_config(layout, view)
        return {"dry_run": False, "valid": True, "ssh_checked": ssh}
    if args.action == "status":
        if dry:
            result = {"dry_run": True, "local_inspection": "skipped",
                      "tunnel": {"running": None, "api": f"{LOOPBACK}:{view.tunnel_api_port}",
                                 "ssh": f"{LOOPBACK}:{view.tunnel_ssh_port}"},
                      "headlamp": {"running": None, "port": view.headlamp_port},
                      "forward": {"running": None, "forwarded_ports": []}}
        else:
            result = {"dry_run": False, "tunnel": _tunnel(TunnelManager(layout, view).inspect_status()),
                      "headlamp": HeadlampManager(layout, view).inspect_status(),
                      "forward": MonitoringForwarder(layout, view).inspect_status(),
                      "last_verified": bool(load_runtime_state(layout).verified_cluster_uid)}
        if dry or args.verify_remote:
            verifier = ClusterIdentityVerifier(layout, view, validate_local=not dry)
            result["identity"] = _identity(verifier.verify(include_pods=True, dry_run=dry))
        return result
    if args.action == "forward" and args.stop:
        return MonitoringForwarder(layout, view).stop(dry_run=dry)
    return _launch(args, layout, view)


def _emit(data, machine, *, error=False):
    # Sanitize individual fields first: redaction must never consume JSON syntax.
    def sanitized(value):
        if isinstance(value, str):
            return redact_sensitive(value)
        if isinstance(value, dict):
            return {sanitized(k): "[REDACTED-SECRET]" if str(k).lower().endswith("token")
                    else sanitized(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [sanitized(item) for item in value]
        return value

    data = sanitized(data)
    if machine:
        text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    else:
        def lines(value, indent=""):
            for key, item in value.items():
                if isinstance(item, dict) and item:
                    yield f"{indent}{key}"
                    yield from lines(item, indent + "  ")
                elif isinstance(item, list) and item and all(isinstance(row, dict) for row in item):
                    yield f"{indent}{key}"
                    for index, row in enumerate(item, 1):
                        yield f"{indent}  [{index}]"
                        yield from lines(row, indent + "    ")
                else:
                    yield f"{indent}{key}  {item}"
        text = redact_sensitive("\n".join(lines(data)))
    print(text, file=sys.stderr if error else sys.stdout)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    machine = "--json" in argv
    try:
        args = _parser().parse_args(argv, namespace=argparse.Namespace(json=False, dry_run=False))
        data = _dispatch(args)
        _emit(data, args.json)
        if data.get("clean") is False or data.get("audit", {}).get("clean") is False:
            return 4
        if data.get("k9s", {}).get("exit_code", 0):
            return 3
        return 0
    except SystemExit as exit_request:
        return int(exit_request.code)
    except OpsError as error:
        _emit({"error": error.code, "message": str(error)}, machine, error=True)
        if isinstance(error, (ConfigIsolationError, PrivilegeError)):
            return 2
        return 4 if isinstance(error, AuditError) else 3
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        _emit({"error": "LOCAL_FAILURE", "message": "操作中断或本地调用失败，请检查运行状态。"},
              machine, error=True)
        return 3
