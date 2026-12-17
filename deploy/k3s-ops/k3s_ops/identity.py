"""Read-only Kubernetes production identity checks over the loopback tunnel."""

from contextlib import ExitStack
from dataclasses import dataclass, replace
import http.client
import json
import os
import secrets
import socket
import ssl
from uuid import UUID

from .config import (
    LOOPBACK, PRODUCTION, TLS_NAME, OpsLayout, ValidatedKubeconfig, ViewConfig,
    ensure_ops_dirs, load_expected_uids, load_or_init_view_config, load_runtime_state,
    require_unprivileged, save_runtime_state, validate_prod_kubeconfig, write_exclusive,
)
from .errors import ConfigIsolationError, IdentityMismatchError, redact_sensitive
from .tunnel import TunnelManager, TunnelStatus

_SYSTEM = "/api/v1/namespaces/kube-system"
_NAMESPACE = f"/api/v1/namespaces/{PRODUCTION}"
_NODES = "/api/v1/nodes"
_PODS = _NAMESPACE + "/pods"
_PHASE = "sub2api.io/phase"
_SITE = "sub2api.io/site"


@dataclass(frozen=True)
class NodeSummary:
    name: str
    internal_ip: str
    site_label: str
    ready: bool
    kubelet_version: str


@dataclass(frozen=True)
class PodSummary:
    name: str
    node_name: str
    phase: str
    ready: bool
    restarts: int
    images: tuple[str, ...]


@dataclass(frozen=True)
class IdentityReport:
    verified: bool
    cluster_uid: str
    namespace: str
    namespace_uid: str
    nodes: tuple[NodeSummary, ...]
    core_pods: tuple[PodSummary, ...]
    dry_run: bool = False


def _context(layout: OpsLayout, kube: ValidatedKubeconfig) -> ssl.SSLContext:
    # create_default_context honors SSLKEYLOGFILE before returning to us.
    if os.environ.get("SSLKEYLOGFILE"):
        raise ConfigIsolationError("TLS_KEY_LOG", "请先禁用 TLS 会话密钥日志。")
    if (kube.connect_host != LOOPBACK or kube.tls_server_name != TLS_NAME
            or kube.server_url != f"https://{LOOPBACK}:{kube.connect_port}"):
        raise ConfigIsolationError("UNSAFE_ENDPOINT", "仅允许通过本机生产隧道访问。")
    try:
        ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH, cadata=kube.ca_pem.decode("ascii"))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        if kube.client_cert_pem is not None or kube.client_key_pem is not None:
            if not kube.client_cert_pem or not kube.client_key_pem:
                raise ValueError("incomplete pair")
            ensure_ops_dirs(layout)
            with ExitStack() as cleanup:
                cert = layout.runtime_dir / (secrets.token_hex(16) + ".pem")
                key = layout.runtime_dir / (secrets.token_hex(16) + ".pem")
                for path, pem in ((cert, kube.client_cert_pem), (key, kube.client_key_pem)):
                    write_exclusive(path, pem)
                    cleanup.callback(path.unlink, missing_ok=True)
                # Never prompt on the operator's terminal for an encrypted key.
                ctx.load_cert_chain(certfile=cert, keyfile=key, password=lambda: b"")
        elif not kube.bearer_token:
            raise ValueError("missing auth")
        return ctx
    except (OSError, ValueError):
        raise ConfigIsolationError("TLS_CONFIG", "无法加载生产 CA 或客户端证书与私钥。") from None


class _LoopbackHTTPS(http.client.HTTPSConnection):
    """Keep TCP destination and certificate verification name separate."""

    def __init__(self, kube: ValidatedKubeconfig, context: ssl.SSLContext, timeout: float) -> None:
        super().__init__(kube.connect_host, kube.connect_port, context=context, timeout=timeout)
        self.tls_name = kube.tls_server_name

    def connect(self) -> None:
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as raw:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.tls_name)


def _ready(status: dict) -> bool:
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in status.get("conditions", []))


def _safe(value: str) -> str:
    return redact_sensitive("".join(c for c in value if c.isprintable()))


def _production(labels: dict) -> None:
    if labels.get(_PHASE, "").casefold() == "2a":
        raise IdentityMismatchError("TEST_ENV_DETECTED", "发现测试环境标签，已阻断连接。")


def _nodes(doc: dict, view: ViewConfig) -> tuple[NodeSummary, ...]:
    error = IdentityMismatchError("NODE_TOPOLOGY_MISMATCH", "生产节点缺失、地址或站点标签不匹配。")
    nodes = {}
    for item in doc.get("items", []):
        meta = item["metadata"]
        name = meta["name"]
        labels = meta.get("labels", {})
        _production(labels)
        if name not in view.expected_nodes:
            continue
        status = item["status"]
        ips = [a["address"] for a in status.get("addresses", []) if a.get("type") == "InternalIP"]
        if (name in nodes or ips != [view.expected_nodes[name]] or labels.get(_SITE, name) != name):
            raise error
        nodes[name] = NodeSummary(name, ips[0], labels.get(_SITE, ""), _ready(status),
                                  _safe(status.get("nodeInfo", {}).get("kubeletVersion", "")))
    if nodes.keys() != view.expected_nodes.keys():
        raise error
    return tuple(nodes[name] for name in view.expected_nodes)


def _pods(doc: dict, view: ViewConfig) -> tuple[PodSummary, ...]:
    pods = []
    for item in doc["items"]:
        name = item["metadata"]["name"]
        if not any(name == key or (key in ("prod-app-a", "prod-app-b") and name.startswith(key))
                   for key in view.core_workloads):
            continue
        spec = item.get("spec", {})
        status = item.get("status", {})
        pods.append(PodSummary(
            _safe(name), _safe(spec.get("nodeName", "")), _safe(status.get("phase", "")), _ready(status),
            sum(c.get("restartCount", 0) for c in status.get("containerStatuses", [])),
            tuple(_safe(c["image"]) for c in spec.get("containers", [])),
        ))
    return tuple(pods)


class ClusterIdentityVerifier:
    def __init__(
        self, layout: OpsLayout, view: ViewConfig | None = None, kube: ValidatedKubeconfig | None = None,
        expected_cluster_uid: str | None = None, expected_namespace_uid: str | None = None, *,
        validate_local: bool = True, allow_missing_in_dry_run: bool = True, timeout: float = 5.0,
    ) -> None:
        self.layout = layout
        self.view = replace(view, expected_nodes=view.expected_nodes.copy()) if view else None
        self.kube = kube
        self.expected_cluster_uid = expected_cluster_uid
        self.expected_namespace_uid = expected_namespace_uid
        self.validate_local = validate_local
        self.allow_missing_in_dry_run = allow_missing_in_dry_run
        self.timeout = timeout
        self._tls: ssl.SSLContext | None = None

    def prepare(self, dry_run: bool = False) -> ViewConfig:
        """Finish all local checks before starting a real tunnel."""
        require_unprivileged()
        optional = dry_run and self.allow_missing_in_dry_run
        if dry_run and (not self.validate_local or (optional and not os.path.lexists(self.layout.base_dir))):
            return self.view or ViewConfig()
        self.layout.check_dirs()
        if self.view is None:
            self.view = load_or_init_view_config(self.layout)
        if self.expected_cluster_uid is None:
            host = self.layout.cluster_uid_file.parent
            if not optional or os.path.lexists(host):
                self.expected_cluster_uid, self.expected_namespace_uid = load_expected_uids(self.layout)
        if self.kube is None and (not optional or os.path.lexists(self.layout.resolve_kubeconfig_path())):
            self.kube = validate_prod_kubeconfig(self.layout, self.view.tunnel_api_port)
        if self.kube is not None and self.kube.connect_port != self.view.tunnel_api_port:
            raise ConfigIsolationError("PORT_MISMATCH", "API 端口与视图配置不匹配。")
        if not dry_run and self._tls is None:
            if self.kube is None:
                raise ConfigIsolationError("KUBECONFIG_MISSING", "缺少生产 kubeconfig。")
            self._tls = _context(self.layout, self.kube)
        return self.view

    def _get_json(self, path: str, method: str = "GET") -> dict:
        if method != "GET" or path not in (_SYSTEM, _NAMESPACE, _NODES, _PODS):
            raise IdentityMismatchError("READ_ONLY", "仅允许读取指定的集群身份资源。")
        if self.kube is None or self._tls is None:
            raise ConfigIsolationError("TLS_CONFIG", "尚未校验本地配置。")
        headers = {"Accept": "application/json", "Connection": "close"}
        if self.kube.bearer_token:
            headers["Authorization"] = "Bearer " + self.kube.bearer_token
        conn = _LoopbackHTTPS(self.kube, self._tls, self.timeout)
        try:
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as response:
                if response.status != 200:
                    raise IdentityMismatchError("API_STATUS", f"集群身份查询失败（HTTP {response.status}）。")
                doc = json.load(response)
                if not isinstance(doc, dict):
                    raise ValueError
                return doc
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise IdentityMismatchError("API_FAILURE", "集群 TLS 连接失败或响应无效。") from None
        finally:
            conn.close()

    def verify(self, include_pods: bool = True, dry_run: bool = False) -> IdentityReport:
        view = self.prepare(dry_run)
        if dry_run:
            nodes = tuple(NodeSummary(name, ip, name, True, "") for name, ip in view.expected_nodes.items())
            pods = tuple(PodSummary(name, "", "Running", True, 0, ()) for name in view.core_workloads)
            return IdentityReport(True, str(UUID(int=1)), PRODUCTION, str(UUID(int=2)), nodes,
                                  pods if include_pods else (), True)
        try:
            return self._verify_remote(view, include_pods)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            raise IdentityMismatchError("API_FORMAT", "集群身份响应字段无效。") from None

    def _verify_remote(self, view: ViewConfig, include_pods: bool) -> IdentityReport:
        system = self._get_json(_SYSTEM)
        meta = system.get("metadata", {})
        if (system.get("kind") != "Namespace" or meta.get("name") != "kube-system"
                or meta.get("uid") != self.expected_cluster_uid):
            raise IdentityMismatchError(
                "CLUSTER_UID_MISMATCH", "远端 kube-system UID 与本地登记的生产集群 UID 不一致，已阻断连接以防误连测试集群。")
        cluster_uid = meta["uid"]
        namespace = self._get_json(_NAMESPACE)
        meta = namespace.get("metadata", {})
        _production(meta.get("labels", {}))
        if meta.get("name") != PRODUCTION or namespace.get("status", {}).get("phase") != "Active":
            raise IdentityMismatchError("NAMESPACE_INACTIVE", "未发现活跃的生产命名空间。")
        uid = meta.get("uid")
        if (not isinstance(uid, str) or uid == cluster_uid
                or (self.expected_namespace_uid is not None and uid != self.expected_namespace_uid)):
            raise IdentityMismatchError("NAMESPACE_UID_MISMATCH", "生产命名空间 UID 不匹配。")
        try:
            parsed = UUID(uid)
            if not parsed.int or str(parsed) != uid:
                raise ValueError
        except ValueError:
            raise IdentityMismatchError("NAMESPACE_UID_MISMATCH", "生产命名空间 UID 无效。") from None
        nodes = _nodes(self._get_json(_NODES), view)
        pods = _pods(self._get_json(_PODS), view) if include_pods else ()
        return IdentityReport(True, cluster_uid, PRODUCTION, uid, nodes, pods)


def establish_verified_session(
    layout: OpsLayout, view: ViewConfig | None = None, tunnel_mgr: TunnelManager | None = None,
    include_pods: bool = True, dry_run: bool = False, *,
    validate_local: bool = True, allow_missing_in_dry_run: bool = True,
) -> tuple[TunnelStatus, IdentityReport]:
    verifier = ClusterIdentityVerifier(layout, view, validate_local=validate_local,
                                       allow_missing_in_dry_run=allow_missing_in_dry_run)
    view = verifier.prepare(dry_run)
    manager = tunnel_mgr or TunnelManager(layout, view)
    status = manager.ensure_tunnel(dry_run=dry_run)
    try:
        report = verifier.verify(include_pods=include_pods, dry_run=dry_run)
        if not dry_run:
            state = load_runtime_state(layout)
            state.verified_cluster_uid = report.cluster_uid
            save_runtime_state(layout, state)
        return status, report
    except BaseException as failure:
        if not dry_run and not status.reused:
            try:
                manager.stop_tunnel(only_if_owned=True)
            except Exception as cleanup_error:
                failure.add_note("回滚未通过，请立即审计本地隧道及监听端口。")
                raise failure from cleanup_error
        raise
