"""Serial production Recreate releases and verified image rollback."""

from dataclasses import asdict, dataclass, is_dataclass
import http.client
from ipaddress import IPv4Address, IPv4Network, ip_address
import json
import math
import os
import re
import shlex
import socket
import ssl
import time
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

from .builder import ImageBuilder
from .config import (
    LOOPBACK, PRODUCTION, OpsLayout, _json, load_or_init_view_config, utc_now, validate_prod_kubeconfig,
)
from .distribute import DualSSHRunner, ImageDistributor, _K3S, _resolve, verified_transport
from .errors import ConfigIsolationError, DistributeError, ReleaseError
from .identity import _LoopbackHTTPS, _context, _ready, establish_verified_session
from .ledger import (
    DIGEST, LOCAL_REPO, get_release, previous_verified_release, upsert_release, valid_ref, valid_tag,
)

_SITES = {"prod-app-a": "us1", "prod-app-b": "us2"}
_DATA = ("prod-pg-0", "prod-redis-0")
_APPS = f"/apis/apps/v1/namespaces/{PRODUCTION}/deployments/"
_DEPLOYMENTS = {_APPS + name: name for name in _SITES}
_PODS = f"/api/v1/namespaces/{PRODUCTION}/pods"
_FORMAT_ERRORS = (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError, RecursionError)


def _require(ok, code, message):
    if not ok:
        raise ReleaseError(code, message)


@dataclass(frozen=True)
class Deployment:
    image: str
    revision: int


def _deployment(name, doc):
    spec = doc["spec"]
    meta = doc["metadata"]
    _require(meta["name"] == name and meta.get("namespace", PRODUCTION) == PRODUCTION
             and not meta.get("deletionTimestamp") and not spec.get("paused"),
             "DEPLOYMENT_INVALID", f"{name} 身份或运行状态异常。")
    _require(spec.get("strategy", {}).get("type") == "Recreate",
             "STRATEGY_NOT_RECREATE", f"{name} 必须使用 Recreate。")
    _require(type(spec.get("replicas")) is int and spec["replicas"] == 1,
             "UNEXPECTED_REPLICAS", f"{name} 必须为单副本。")
    pod = spec["template"]["spec"]
    _require(pod.get("nodeSelector", {}).get("sub2api.io/site") == _SITES[name],
             "NODE_SELECTOR_MISMATCH", f"{name} 节点选择器不匹配。")
    containers = pod["containers"]
    _require(len(containers) == 1 and containers[0]["name"] == name
             and containers[0].get("imagePullPolicy") == "Never" and valid_ref(containers[0]["image"]),
             "UNSAFE_CONTAINER", f"{name} 容器、镜像或拉取策略不符合要求。")
    value = meta["annotations"]["deployment.kubernetes.io/revision"]
    _require(re.fullmatch(r"[1-9][0-9]*", value), "REVISION_INVALID", f"{name} 修订号无效。")
    return Deployment(containers[0]["image"], int(value))


class LoopbackKubeClient:
    """The transport constructs every mutation itself. No arbitrary request body."""

    def __init__(self, layout, view, timeout=8.0):
        _require(view.tunnel_api_port == 16443, "UNSAFE_ENDPOINT", "发版仅支持指定生产 API 端口。")
        self.kube = validate_prod_kubeconfig(layout, view.tunnel_api_port)
        self.tls = _context(layout, self.kube)
        self.timeout = timeout

    def _request(self, method, path, *, ref=None, action=None, revision=None):
        name = _DEPLOYMENTS.get(path)
        read = method == "GET" and (name or path == _PODS)
        write = method == "PATCH" and name and valid_ref(ref) and action in ("deploy", "rollback")
        _require(read or (write and type(revision) is int and revision > 0),
                 "FORBIDDEN_KUBE_MUTATION", "禁止访问该 Kubernetes 方法、资源或写入内容。")
        body = None
        headers = {"Accept": "application/json", "Connection": "close"}
        if self.kube.bearer_token:
            headers["Authorization"] = "Bearer " + self.kube.bearer_token
        if write:
            current = _deployment(name, self.get_deployment(name))
            _require(current.revision == revision, "REVISION_DRIFT", f"{name} 变更前修订号已漂移。")
            headers["Content-Type"] = "application/strategic-merge-patch+json"
            annotations = {"sub2api.io/release-tag": ref.partition(":")[2],
                           "sub2api.io/release-action": action, "sub2api.io/release-seq": str(revision + 1)}
            template = {"metadata": {"annotations": annotations},
                        "spec": {"containers": [{"name": name, "image": ref}]}}
            body = json.dumps({"spec": {"template": template}}).encode()
        conn = _LoopbackHTTPS(self.kube, self.tls, self.timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            with conn.getresponse() as response:
                _require(response.status == 200, "KUBE_STATUS", f"生产 API 返回 HTTP {response.status}。")
                return _json(response.read().decode())
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise ReleaseError("KUBE_FAILURE", "生产 API 连接或响应异常。") from None
        finally:
            conn.close()

    def list_pods(self):
        return self._request("GET", _PODS)["items"]

    def get_deployment(self, name):
        return self._request("GET", _APPS + name)

    def patch_deployment(self, name, ref, action, revision):
        return self._request("PATCH", _APPS + name,
                             ref=ref, action=action, revision=revision)


def load_probe_token(layout: OpsLayout) -> str:
    try:
        raw = layout.read(layout.resolve_probe_token_path()).decode("ascii")
        value = raw.removesuffix("\r\n") if raw.endswith("\r\n") else raw.removesuffix("\n")
        if re.fullmatch(r"[!-~]{16,256}", value):
            return value
    except (ConfigIsolationError, OSError, UnicodeError):
        pass
    raise ConfigIsolationError("PROBE_TOKEN_INVALID", "探针凭据缺失、权限或格式无效。")


def _public(address):
    ip = ip_address(address)
    return ip.is_global and not ip.is_multicast


def _probe_socket(host, timeout):
    # Resolve first and dial numeric addresses to avoid a second DNS lookup.
    # Check the actual TCP peer before handing a socket to TLS.
    def connect(address):
        raw = socket.create_connection((address, 443), timeout=timeout)
        try:
            if _public(raw.getpeername()[0]):
                return raw
        except BaseException:
            raw.close()
            raise
        raw.close()
        return None

    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        addresses = []
    for *_, address in addresses:
        if _public(address[0]):
            try:
                raw = connect(address[0])
                if raw is not None:
                    return raw
            except OSError:
                continue
    url = "https://dns.google/resolve?" + urlencode({"name": host, "type": "A"})
    with build_opener(ProxyHandler({})).open(url, timeout=timeout) as response:
        for answer in json.load(response)["Answer"]:
            if answer["type"] == 1:
                address = str(IPv4Address(answer["data"]))
                if _public(address):
                    raw = connect(address)
                    if raw is not None:
                        return raw
    raise ValueError


def probe_readyz(host: str, token: str, *, timeout: float = 8.0) -> int:
    try:
        if os.environ.get("SSLKEYLOGFILE") or not re.fullmatch(r"[!-~]{16,256}", token):
            raise ValueError
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection(host, timeout=timeout, context=context)
        try:
            with _probe_socket(host, timeout) as raw:
                conn.sock = context.wrap_socket(raw, server_hostname=host)
            conn.request("GET", "/readyz", headers={"Connection": "close", "X-Probe-Token": token})
            with conn.getresponse() as response:
                return response.status
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, *_FORMAT_ERRORS):
        raise ReleaseError("PROBE_FAILED", "HTTPS 就绪探针连接失败。") from None


def query_prometheus(ssh, view) -> dict:
    def query(endpoint, expression=None):
        url = f"http://{LOOPBACK}:{view.prometheus_remote_port}/api/v1/{endpoint}"
        if expression:
            url += "?" + urlencode({"query": expression})
        doc = _json(ssh.run("us2", f"curl -q --noproxy '*' -fsS --max-time 8 {shlex.quote(url)}"))
        if doc["status"] != "success":
            raise ValueError
        return doc["data"]

    def sample(expression, optional=False):
        rows = query("query", expression)["result"]
        if optional and rows == []:
            return None
        row, = rows
        value = float(row["value"][1])
        if not math.isfinite(value) or value < 0:
            raise ValueError
        return value

    try:
        targets = query("targets")["activeTargets"]
        alerts = query("alerts")["alerts"]
        if not isinstance(targets, list) or not isinstance(alerts, list):
            raise ValueError
        mem = sample('node_memory_MemAvailable_bytes{job="us1-host"}', optional=True)
        failed = sample("sum(increase(alertmanager_notifications_failed_total[5m])) or vector(0)")
        return {"targets_total": len(targets), "targets_up": sum(t["health"] == "up" for t in targets),
                "firing_alerts": sum(a["state"] == "firing" for a in alerts),
                "notif_failures": failed, "us1_mem_avail_mib": None if mem is None else mem / 2**20}
    except (DistributeError, *_FORMAT_ERRORS):
        raise ReleaseError("PROM_QUERY_FAILED", "US2 监控查询失败或采样值无效。") from None


def query_pg_ledger(ssh) -> dict:
    script = f"""{_K3S} kubectl -n sub2api-prod exec -i prod-pg-0 -- psql -XwqAt -v ON_ERROR_STOP=1 -U postgres -d sub2api_prod <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout='5s';
SELECT (select count(*) from usage_logs),(select count(*) from usage_billing_dedup),count(*)
  from pg_stat_activity where backend_type='client backend';
COMMIT;
SQL
"""
    try:
        row = ssh.run("us2", script).strip()
        if not re.fullmatch(r"[0-9]+\|[0-9]+\|[0-9]+", row):
            raise ValueError
        return dict(zip(("usage_logs", "usage_billing_dedup", "connections"), map(int, row.split("|"))))
    except (DistributeError, ValueError):
        raise ReleaseError("PG_QUERY_FAILED", "PG 只读账本查询失败或结果异常。") from None


def _localout_statements(rules: str) -> list[str]:
    # Remove comments before matching braces or splitting on statement delimiters.
    rules = re.sub(r'#.*|\bcomment[ \t]+"(?:[^"\\\n]|\\.)*"|\bcomment\b.*', "", rules)
    chain = re.search(r"\bchain\s+localout\s*\{((?:[^{}]|\{[^{}]*\})*)\}", rules)
    if not chain:
        return []
    return [" ".join(s.split()) for s in re.split(r"[;\n]", chain[1]) if s.strip()]


def _service_uids(rule: str) -> set[int]:
    match = re.search(r"\bmeta skuid != *\{([0-9, ]+)\}", rule)
    if not match:
        return set()
    uids = {int(uid) for uid in match[1].replace(",", " ").split()}
    return uids - {0} if 0 in uids else set()


def _valid_localout_acl(rules: str, pod_ip: str) -> bool:
    statements = _localout_statements(rules)
    if [s for s in statements if s.startswith("policy ")] != ["policy accept"]:
        return False

    guards = {}
    for rule in statements:
        dest = re.search(r"\bip daddr (\{[^{}]*\}|[0-9.]+)(?= |$)", rule)
        if not dest or pod_ip not in dest[1].strip("{}").replace(",", " ").split():
            continue
        verdict = re.search(r"\b(drop|reject)\b", rule)
        if not verdict:
            continue
        # Check every block, including ones following both expected guards.
        conditions = rule[:verdict.start()]
        uids = _service_uids(conditions)
        if not uids:
            return False
        # Only direct Pod rules count, never ct original (the Service address).
        port = re.search(r"\btcp dport (8080|9091) ", conditions)
        if dest.start() == 0 and port and verdict[1] == "reject":
            # A service UID must be exempt from every reject on its port.
            guards[port[1]] = guards.get(port[1], uids) & uids
    edge, prom = guards.get("8080", set()), guards.get("9091", set())
    return bool(edge and prom) and len(edge | prom) >= 2


def refresh_us2_acl(ssh, new_pod_ip: str) -> None:
    try:
        if not isinstance(new_pod_ip, str) or IPv4Address(new_pod_ip) not in IPv4Network("10.42.0.0/16"):
            raise ValueError
        ssh.run("us2", "/usr/bin/python3 -IB /usr/local/lib/sub2api-prod/runtime/host_runtime.py ready prom")
        rules = ssh.run("us2", "/usr/sbin/nft list table inet prod20261215t002706z")
        if _valid_localout_acl(rules, new_pod_ip):
            return
    except (ValueError, DistributeError):
        pass
    raise ReleaseError("US2_ACL_REFRESH_FAILED", "US2 就绪 ACL 刷新失败或 localout 新 Pod 端口规则异常。")


@dataclass(frozen=True)
class AppPod:
    uid: str
    config_id: str
    restarts: int
    ip: str | None


def _retired_terminating_pod(pod: dict) -> bool:
    """A stopped Pod can linger in the API while Recreate starts its replacement."""
    status = pod.get("status", {})
    if not pod["metadata"].get("deletionTimestamp") or _ready(status):
        return False
    statuses = status.get("containerStatuses") or []
    # Explicit signs of activity take precedence over a conflicting terminal phase.
    if any(c.get("ready") or "running" in c.get("state", {}) for c in statuses):
        return False
    if status.get("phase") in ("Succeeded", "Failed"):
        return True
    return bool(statuses) and all("terminated" in c.get("state", {}) for c in statuses)


def _app_pods(items, name):
    pods = []
    for pod in items:
        meta = pod["metadata"]
        if (meta.get("labels", {}).get("app") == name or meta["name"] == name
                or meta["name"].startswith(name + "-")):
            if not _retired_terminating_pod(pod):
                pods.append(pod)
    _require(len(pods) <= 1, "COEXISTENCE_VIOLATION", f"{name} 出现多个 Pod，已停止后续变更。")
    return pods


def _app_status(pod, name, ref, expected=None):
    meta, status, spec = pod["metadata"], pod.get("status", {}), pod["spec"]
    node = spec.get("nodeName")
    if node:
        _require(node == _SITES[name], "POD_NODE_MISMATCH", f"{name} 调度节点错误。")
    _require(status.get("phase") not in ("Failed", "Succeeded"),
             "POD_FAILED", f"{name} Pod 已终止。")
    statuses = status.get("containerStatuses", [])
    if not statuses:
        return None
    _require(len(statuses) == 1 and statuses[0].get("name", name) == name,
             "UNSAFE_CONTAINER", f"{name} Pod 容器不匹配。")
    container = statuses[0]
    restarts = container["restartCount"]
    _require(type(restarts) is int and 0 <= restarts <= 1, "POD_RESTART_EXCEEDED",
             f"{name} 容器重启次数异常。")
    state = container.get("state", {})
    reason = state.get("waiting", {}).get("reason")
    _require(reason not in ("ErrImageNeverPull", "ErrImagePull", "ImagePullBackOff", "CrashLoopBackOff",
                            "CreateContainerConfigError", "CreateContainerError", "InvalidImageName"),
             "POD_FAILED", f"{name} 镜像或容器启动失败。")
    terminated = "terminated" in state
    if terminated:
        # Kubelet can report the first exit before it starts the one permitted restart.
        _require(restarts == 0 and not meta.get("deletionTimestamp")
                 and spec.get("restartPolicy", "Always") == "Always",
                 "POD_FAILED", f"{name} 容器已终止。")
    image_id = container.get("imageID", "")
    config_id = image_id[image_id.rfind("sha256:"):]
    _require(spec["containers"][0]["image"] == ref and container.get("image", ref) == ref
             and (not image_id or (DIGEST.fullmatch(config_id) and expected in (None, config_id))),
             "POD_IMAGE_DRIFT", f"{name} Pod 镜像引用或配置 ID 不匹配。")
    if (terminated or meta.get("deletionTimestamp") or status.get("phase") != "Running" or not _ready(status)
            or container.get("ready") is not True or not node):
        return None
    _require(meta["uid"] and config_id, "POD_INVALID", f"{name} 缺少 UID 或配置 ID。")
    return AppPod(meta["uid"], config_id, restarts, status.get("podIP"))


def _live_app(items, name, ref, expected=None):
    pods = _app_pods(items, name)
    app = _app_status(pods[0], name, ref, expected) if pods else None
    _require(app, "APP_NOT_READY", f"{name} 未就绪，无法保证接管流量。")
    return app


def _data_status(items, baseline=None):
    result = {}
    for name in _DATA:
        pods = [pod for pod in items if pod["metadata"]["name"] == name]
        _require(len(pods) == 1, "DATA_POD_MISSING", f"{name} 缺失或重复。")
        meta, status = pods[0]["metadata"], pods[0]["status"]
        containers = status.get("containerStatuses", [])
        _require(meta.get("uid") and not meta.get("deletionTimestamp") and status["phase"] == "Running"
                 and _ready(status) and containers and all(c.get("ready") is True
                 and type(c["restartCount"]) is int and c["restartCount"] >= 0 for c in containers),
                 "DATA_POD_UNHEALTHY", f"{name} 未就绪。")
        result[name] = {"uid": meta["uid"], "restarts": tuple(c["restartCount"] for c in containers)}
        _require(baseline is None or result[name] == baseline[name],
                 "DATA_POD_CHANGED", f"{name} UID 或重启次数已变化。")
    return result


def _pg_gate(ssh):
    pg = query_pg_ledger(ssh)
    _require(pg["usage_logs"] == pg["usage_billing_dedup"], "PG_BILLING_DELTA", "PG 计费账差非零。")
    _require(pg["connections"] < 55, "PG_CONNECTIONS", "PG 客户端连接数达到上限。")
    return pg


def _record_baseline(layout, ref, config_id):
    existing = get_release(layout, ref=ref)
    now = utc_now()
    if existing:
        _require(existing["config_id"] == config_id, "BASELINE_IMAGE_DRIFT", "线上配置 ID 与账本不一致。")
        if existing["deployed_verified"]:
            return
    else:
        tag = ref.partition(":")[2]
        existing = {"ref": ref, "tag": tag, "config_id": config_id, "source": "observed_baseline",
                    "commit": None, "archive_sha256": None, "manifest_id": None, "archive_path": None,
                    "dirty": False, "app_version": tag, "built_at": now, "size_bytes": 0,
                    "distributed_nodes": {}, "previous_verified_ref": None}
    upsert_release(layout, {**existing, "deployed_verified": True, "verified_at": now})


def _rollback_target(layout, tag, current_ref):
    if tag is not None:
        entry = get_release(layout, tag=tag)
    else:
        entry = previous_verified_release(layout, current_ref=current_ref)
    _require(entry and entry["deployed_verified"] and entry["ref"] != current_ref,
             "ROLLBACK_TARGET_UNAVAILABLE", "找不到其他已验证的回滚版本。")
    return entry


def _preview(action, tag, skip_build, wg_relay, respect_external_tunnel):
    _require(tag is None or valid_tag(tag), "TAG_INVALID", "生产镜像标签无效。")
    image = f"{LOCAL_REPO}:{tag}" if tag else (
        "previous_verified_release" if action == "rollback" else "latest_build" if skip_build else "auto")
    common = ["Recreate", "single_pod", "ready", "cri_id", "revision"]
    return {"dry_run": True, "action": action, "target": image, "previous_verified_ref": None,
            "build": action == "deploy" and not skip_build, "wg_relay": wg_relay,
            "respect_external_tunnel": respect_external_tunnel,
            "preflight": ["identity", "ssh", "probe_credentials", "cri_us2", "cri_us1", "baseline", "pg", "prom"],
            "stage1_us1": {"deployment": "prod-app-a", "steps": common + [
                "readyz_us1", "memory", "prom_7/7", "pg_redis"]},
            "stage2_us2": {"deployment": "prod-app-b", "steps": common + [
                "host_runtime.py ready prom", "localout", "readyz_us2", "readyz_us1", "pg_redis", "billing",
                "prom_7/7", "notifications"]},
            "finish": ["ledger", "close_ssh", "stop_owned_tunnel", "audit"],
            "tunnel_preserved": None, "audit": {"dry_run": True, "clean": True}}


class ReleaseOrchestrator:
    def __init__(self, *, builder=None, distributor=None, tunnel_mgr=None, session_factory=None,
                 ssh_runner=None, kube_factory=None, probe_checker=None, auditor=None, progress=None,
                 clock=time.monotonic, sleeper=time.sleep, wait_timeout=120.0, prom_timeout=45.0):
        self.builder = builder or ImageBuilder()
        self.ssh = ssh_runner or getattr(distributor, "ssh", None) or DualSSHRunner()
        if isinstance(distributor, ImageDistributor) and distributor.ssh is not self.ssh:
            raise ValueError("分发与发版必须共用同一 SSH 会话。")
        self.distributor = distributor or ImageDistributor(ssh_runner=self.ssh, clock=clock, sleeper=sleeper)
        self.manager, self.session = tunnel_mgr, session_factory or establish_verified_session
        self.kube_factory, self.probe = kube_factory or LoopbackKubeClient, probe_checker or probe_readyz
        self.auditor, self.progress = auditor, progress or (lambda message: None)
        self.clock, self.sleep = clock, sleeper
        self.wait_timeout, self.prom_timeout = wait_timeout, prom_timeout

    def deploy(self, layout, *, tag=None, skip_build=False, allow_dirty=False, wg_relay=False,
               respect_external_tunnel=False, dry_run=False):
        if dry_run:
            return _preview("deploy", tag, skip_build, wg_relay, respect_external_tunnel)
        if not skip_build:
            self.progress("构建并校验 linux/amd64 镜像")
            tag = self.builder.build(layout, tag=tag, allow_dirty=allow_dirty)["tag"]
        entry, archive = _resolve(layout, None, tag)
        return self._run(layout, "deploy", wg_relay, entry=entry, archive=archive)

    def rollback(self, layout, *, to_tag=None, wg_relay=False, respect_external_tunnel=False, dry_run=False):
        if dry_run:
            return _preview("rollback", to_tag, True, wg_relay, respect_external_tunnel)
        _require(to_tag is None or valid_tag(to_tag), "ROLLBACK_TARGET_UNAVAILABLE", "回滚标签无效。")
        return self._run(layout, "rollback", wg_relay, to_tag=to_tag)

    def _run(self, layout, action, wg_relay, *, entry=None, archive=None, to_tag=None):
        view = load_or_init_view_config(layout)
        credential = load_probe_token(layout)
        self.progress("校验集群身份并建立双端 SSH 会话")
        # Reused tunnels always belong to the existing viewer for this invocation.
        with verified_transport(layout, view, manager=self.manager, session=self.session,
                                ssh=self.ssh, auditor=self.auditor) as transport:
            kube = self.kube_factory(layout, view)
            try:
                self.progress("核对两端 CRI 镜像与发布前基线")
                if action == "deploy":
                    target = self.distributor.distribute_in_session(layout, entry, archive, wg_relay=wg_relay)
                deployments = {n: _deployment(n, kube.get_deployment(n)) for n in _SITES}
                refs = {d.image for d in deployments.values()}
                current = next(iter(refs)) if len(refs) == 1 else None
                if action == "rollback":
                    entry = _rollback_target(layout, to_tag, current)
                    target = self.distributor.ensure_images_in_session(
                        layout, entry["ref"], entry["config_id"], wg_relay=wg_relay)
                else:
                    _require(current, "BASELINE_SPLIT", "两端版本不一致，请先回滚至已验证版本。")
                result = self._serial(layout, action, view, kube, credential, deployments, current, target)
            except _FORMAT_ERRORS:
                raise ReleaseError("RELEASE_FORMAT", "发版响应字段缺失或格式异常。") from None
            self.progress("关闭临时连接并审计本地残留")
        audit = transport.audit
        summary = asdict(audit) if is_dataclass(audit) else {"clean": audit.clean}
        return {**result, "tunnel_preserved": transport.reused, "audit": summary}

    def _serial(self, layout, action, view, kube, token, deployments, current, target):
        items = kube.list_pods()
        apps = {n: _live_app(items, n, d.image) for n, d in deployments.items()}
        data = _data_status(items)
        baseline = {"pg": _pg_gate(self.ssh), "prometheus": self._prom_gate(view, wait=False)}
        if current:
            ids = {pod.config_id for pod in apps.values()}
            _require(len(ids) == 1, "BASELINE_IMAGE_DRIFT", "两端同标签的镜像 ID 不一致。")
            _record_baseline(layout, current, ids.pop())
        ref = target["ref"]
        previous = current if current and current != ref else target["previous_verified_ref"]
        result = {"dry_run": False, "action": action, "target": ref, "config_id": target["config_id"],
                  "previous_verified_ref": previous, "baseline": baseline,
                  "distributed_nodes": target["distributed_nodes"]}
        for stage, (name, node) in enumerate(_SITES.items(), 1):
            self.progress(f"阶段 {stage}/2 · {node} {name} 串行替换")
            old = deployments[name]
            peer = next(n for n in _SITES if n != name)
            peer_ref = deployments[peer].image

            def guard(items):
                _data_status(items, data)
                other = _live_app(items, peer, peer_ref, apps[peer].config_id)
                _require(other.uid == apps[peer].uid, "PEER_CHANGED", f"{peer} 接管期间发生替换。")

            items = kube.list_pods()
            guard(items)
            _require(_live_app(items, name, old.image, apps[name].config_id).uid == apps[name].uid,
                     "APP_CHANGED", f"{name} 替换前 UID 已变化。")
            kube.patch_deployment(name, ref, action, old.revision)
            app, metrics = self._wait_ready(kube, name, apps[name].uid, target, guard)
            updated = _deployment(name, kube.get_deployment(name))
            _require(updated == Deployment(ref, old.revision + 1),
                     "REVISION_DRIFT", f"{name} 修订号或镜像不符合预期。")
            if node == "us2":
                self.progress("刷新并核对 US2 localout ACL")
                refresh_us2_acl(self.ssh, app.ip)
                metrics["acl_refreshed"] = True
            self.progress(f"阶段 {stage}/2 · {node} 探针与监控门禁")
            probes = {}
            if node == "us2":
                probes["us2"] = self._probe_gate(view.us2_probe_host, token, "us2")
            probes["us1"] = self._probe_gate(view.us1_probe_host, token, "us1")
            if node == "us2":
                _data_status(kube.list_pods(), data)
                metrics["pg"] = _pg_gate(self.ssh)
            prom = self._prom_gate(view, wait=True)
            items = kube.list_pods()
            guard(items)
            latest = _live_app(items, name, ref, target["config_id"])
            _require(latest.uid == app.uid and latest.ip == app.ip,
                     "APP_CHANGED", f"{name} 门禁期间发生替换。")
            deployments[name], apps[name] = updated, latest
            result[f"stage{stage}_{node}"] = {**metrics, "deployment": name, "revision": updated.revision,
                                              "restarts": latest.restarts, "readyz": probes,
                                              "prometheus": prom, "pg_redis_unchanged": True}
        upsert_release(layout, {**target, "deployed_verified": True, "verified_at": utc_now(),
                                "previous_verified_ref": previous})
        return result

    def _wait_ready(self, kube, name, old_uid, target, guard):
        deadline = self.clock() + self.wait_timeout
        metrics = {"max_pods_seen": 0, "max_running_seen": 0}
        while True:
            items = kube.list_pods()
            pods = _app_pods(items, name)
            guard(items)
            running = sum(p.get("status", {}).get("phase") == "Running" for p in pods)
            metrics["max_pods_seen"] = max(metrics["max_pods_seen"], len(pods))
            metrics["max_running_seen"] = max(metrics["max_running_seen"], running)
            if pods and pods[0]["metadata"]["uid"] != old_uid:
                app = _app_status(pods[0], name, target["ref"], target["config_id"])
                if app:
                    return app, metrics
            _require(self.clock() < deadline, "POD_TIMEOUT", f"{name} 等待新 Pod 就绪超时。")
            self.sleep(0.5)

    def _probe_gate(self, host, token, node):
        deadline = self.clock() + 10
        while True:
            try:
                if self.probe(host, token) == 200:
                    return 200
            except ReleaseError as error:
                if error.code != "PROBE_FAILED":
                    raise
            _require(self.clock() < deadline, "PROBE_FAILED", f"{node} 就绪探针未返回 200。")
            self.sleep(0.5)

    def _prom_gate(self, view, *, wait):
        deadline = self.clock() + self.prom_timeout
        while True:
            report = query_prometheus(self.ssh, view)
            mem = report["us1_mem_avail_mib"]
            _require(mem is not None and mem >= view.us1_mem_min_mib,
                     "US1_MEMORY_LOW", f"US1 可用内存不足 {view.us1_mem_min_mib} MiB 或无采样。")
            _require(report["firing_alerts"] == 0, "FIRING_ALERTS", "Prometheus 存在 firing 告警。")
            _require(report["notif_failures"] == 0, "NOTIFICATION_FAILURES", "近期告警通知失败。")
            if report["targets_up"] == report["targets_total"] == 7:
                return report
            _require(wait and self.clock() < deadline, "PROM_TARGETS_DOWN", "Prometheus 未达到 7/7。")
            self.sleep(1)
