"""Production-only paths, permissions, kubeconfig parsing and local state."""

import base64
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import sys
from typing import Any
from uuid import UUID

from .errors import ConfigIsolationError, PrivilegeError

PRODUCTION = "sub2api-prod"
LOOPBACK = "127.0.0.1"
TLS_NAME = "10.88.0.2"
_NODES = {"us1": "10.88.0.1", "us2": TLS_NAME}
_REPO = Path(__file__).resolve().parents[3]


def require_unprivileged() -> None:
    if not os.getuid() or not os.geteuid() or "SUDO_UID" in os.environ:
        raise PrivilegeError("NO_SUDO", "请以当前普通用户运行，禁止使用 sudo 或 root。")


def ensure_operator_env(allow_non_darwin: bool = False) -> None:
    os.umask(0o077)
    require_unprivileged()
    if sys.platform != "darwin" and not allow_non_darwin:
        raise PrivilegeError("MAC_ONLY", "请在 Mac 本地运行。")


def clean_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    blocked = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "KUBERNETES_MASTER", "KUBECONFIG"}
    return {k: v for k, v in (dict(os.environ) | (extra or {})).items() if k.upper() not in blocked}


def _require(ok: bool, message: str, code: str = "CONFIG_ISOLATION") -> None:
    if not ok:
        raise ConfigIsolationError(code, message)


def _owned(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError:
        raise ConfigIsolationError("PATH_INVALID", "受控路径缺失或不可访问。") from None
    _require(info.st_uid == os.getuid() and not stat.S_ISLNK(info.st_mode),
             "受控路径必须归当前用户所有且不能是符号链接。")
    return info


def verify_controlled_dir(path: Path, allow_parent_rx: bool = False) -> None:
    info = _owned(path)
    mode = stat.S_IMODE(info.st_mode)
    safe = not (mode & 0o022) if allow_parent_rx else mode == 0o700
    _require(stat.S_ISDIR(info.st_mode) and safe, "受控目录权限不合规，请检查目录及其父目录。")


def verify_controlled_file(path: Path) -> None:
    info = _owned(path)
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and stat.S_IMODE(info.st_mode) == 0o600, "受控文件必须是无硬链接的 0600 普通文件。")


def _isolated(path: Path) -> None:
    _require(not any(part.casefold() in {"sub2api-2a", ".kube"} for part in path.parts),
             "生产配置必须与历史环境和默认 Kubernetes 目录隔离。")


@dataclass(frozen=True, init=False)
class OpsLayout:
    base_dir: Path
    home_dir: Path

    def __init__(self, base_dir: Path | None = None) -> None:
        require_unprivileged()
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        root = base_dir if base_dir is not None else os.environ.get("SUB2API_OPS_ROOT")
        raw = Path(root or home / ".local/share" / PRODUCTION).absolute()
        _isolated(raw)
        _require(".." not in raw.parts and not raw.is_symlink(), "禁止路径回溯或链接到生产目录。")
        # macOS temporary directories can start with /var instead of /private/var.
        base = raw.parent.resolve() / raw.name
        _isolated(base)
        _require(not base.is_relative_to(_REPO) and not any(
            os.path.lexists(p / ".git") for p in (base, *base.parents)
        ), "生产配置不得放在源代码仓库中。")
        if raw.is_relative_to(home):
            for ancestor in reversed(raw.parents):
                if ancestor.is_relative_to(home) and os.path.lexists(ancestor):
                    verify_controlled_dir(ancestor, allow_parent_rx=True)
        object.__setattr__(self, "home_dir", home)
        object.__setattr__(self, "base_dir", base)

    @property
    def private_dir(self) -> Path:
        return self.base_dir / "private"

    @property
    def cluster_uid_file(self) -> Path:
        return self.private_dir / "host/cluster.uid"

    @property
    def namespace_uid_file(self) -> Path:
        return self.private_dir / "host/namespace.uid"

    @property
    def ops_dir(self) -> Path:
        return self.base_dir / "ops"

    @property
    def runtime_dir(self) -> Path:
        return self.ops_dir / "runtime"

    @property
    def releases_dir(self) -> Path:
        return self.ops_dir / "releases"

    @property
    def ledger_file(self) -> Path:
        return self.releases_dir / "ledger.json"

    @property
    def headlamp_dir(self) -> Path:
        return self.ops_dir / "headlamp"

    @property
    def k9s_dir(self) -> Path:
        return self.ops_dir / "k9s"

    @property
    def view_config_file(self) -> Path:
        return self.ops_dir / "view.json"

    @property
    def state_file(self) -> Path:
        return self.runtime_dir / "state.json"

    def check_dirs(self) -> None:
        verify_controlled_dir(self.base_dir)
        for path in (self.private_dir, self.ops_dir, self.runtime_dir, self.headlamp_dir,
                     self.k9s_dir, self.releases_dir):
            if os.path.lexists(path):
                verify_controlled_dir(path)

    def _preferred(self, name: str) -> Path:
        first, fallback = self.ops_dir / name, self.private_dir / name
        if not os.path.lexists(self.base_dir):
            return first
        self.check_dirs()
        if os.path.lexists(first) or not os.path.lexists(fallback):
            return first
        return fallback

    def resolve_kubeconfig_path(self) -> Path:
        return self._preferred("kubeconfig")

    def resolve_ssh_config_path(self) -> Path:
        return self._preferred("ssh_config")

    def resolve_us1_ssh_config_path(self) -> Path:
        return self._preferred("ssh_us1_config")

    def resolve_probe_token_path(self) -> Path:
        first = self.ops_dir / "probe.token"
        if os.path.lexists(self.base_dir):
            self.check_dirs()
            if not os.path.lexists(first):
                host = self.private_dir / "host"
                if os.path.lexists(host):
                    verify_controlled_dir(host)
                    if os.path.lexists(host / "probe.token"):
                        return host / "probe.token"
                return self._preferred("probe.token")
        return first

    def resolve_wg_binary(self, override: Path | None = None) -> Path:
        explicit = override or os.environ.get("SUB2API_WG_BIN")
        candidates = [Path(explicit)] if explicit else [
            self.base_dir / "bin/us2-wireguard",
            self.home_dir / ".local/share/sub2api-2a/cache/us2-wireguard",
        ]
        for path in candidates:
            if path.parent == self.base_dir / "bin" and os.path.lexists(path.parent):
                verify_controlled_dir(path.parent, allow_parent_rx=True)
            if os.path.lexists(path):
                info = _owned(path)
                _require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o022
                         and os.access(path, os.X_OK), "隧道程序权限不安全。")
                return path.absolute()
        raise ConfigIsolationError("WG_MISSING", "未找到可用的 us2-wireguard。")

    def read(self, path: Path) -> bytes:
        _isolated(path)
        _require(path.is_relative_to(self.base_dir) and ".." not in path.parts,
                 "配置文件必须在生产目录中。")
        for parent in reversed(path.parents):
            if parent.is_relative_to(self.base_dir):
                verify_controlled_dir(parent)
        verify_controlled_file(path)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            return stream.read()


def ensure_ops_dirs(layout: OpsLayout) -> None:
    require_unprivileged()
    layout.check_dirs()
    for path in (layout.ops_dir, layout.runtime_dir, layout.headlamp_dir, layout.k9s_dir):
        if not os.path.lexists(path):
            path.mkdir(mode=0o700, exist_ok=True)
        verify_controlled_dir(path)


def ensure_releases_dir(layout: OpsLayout) -> None:
    ensure_ops_dirs(layout)
    layout.releases_dir.mkdir(mode=0o700, exist_ok=True)
    verify_controlled_dir(layout.releases_dir)


def write_exclusive(path: Path, data: bytes) -> None:
    """Create one new owner-only file. Remove incomplete output on failure."""
    require_unprivileged()
    verify_controlled_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        verify_controlled_file(path)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def atomic_write_0600(path: Path, data: bytes) -> None:
    if os.path.lexists(path):
        verify_controlled_file(path)
    temp = path.with_name("." + secrets.token_hex(16))
    write_exclusive(temp, data)
    try:
        os.replace(temp, path)
        verify_controlled_file(path)
    finally:
        temp.unlink(missing_ok=True)


def _unique(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError("non-finite number")


def _json(text: str) -> dict:
    obj = json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid_constant)
    if not isinstance(obj, dict):
        raise ValueError("expected object")
    return obj


def _uncomment(text: str) -> str:
    quote = ""
    escaped = False
    for i, char in enumerate(text):
        if escaped:
            escaped = False
        elif quote == '"' and char == "\\":
            escaped = True
        elif quote:
            if char == quote == "'" and text[i:i+2] == "''":
                escaped = True
            elif char == quote:
                quote = ""
        elif char == "#" and (i == 0 or text[i-1].isspace()):
            return text[:i].rstrip()
        elif char in "'\"" and (i == 0 or text[i-1].isspace()):
            quote = char
    return text.rstrip()


def _scalar(value: str) -> Any:
    if value.startswith('"'):
        return json.loads(value)
    if value.startswith("'"):
        if not re.fullmatch(r"'(?:[^']|'')*'", value):
            raise ValueError("invalid quoted scalar")
        return value[1:-1].replace("''", "'")
    if value == "{}":
        return {}
    if value == "[]":
        return []
    if value.lower() in ("null", "~"):
        return None
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    if re.fullmatch(r"[-+]?[0-9]+", value):
        return int(value)
    if value[0] in "{}[]!&*|>%" or re.search(r":(?:\s|$)", value):
        raise ValueError("unsupported YAML syntax")
    return value


# Only block maps, sequences and scalars are accepted. No tags, merges or aliases.
_PAIR = re.compile(r"""^("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[\w./-]+):(?:\s+(.*)|$)""")
type _Line = tuple[int, str | None, Any]


def _block(lines: list[str], start: int, parent: int, style: str) -> tuple[str, int]:
    indent = None
    parts = []
    i = start
    while i < len(lines):
        line = lines[i]
        if line.strip():
            width = len(line) - len(line.lstrip(" "))
            if width <= parent:
                break
            if indent is None:
                indent = width
            if width < indent:
                raise ValueError("invalid scalar indentation")
            parts.append(line[indent:])
        else:
            parts.append("")
        i += 1
    text = "\n".join(parts).rstrip("\n")
    if style.startswith(">"):
        def fold(match: re.Match[str]) -> str:
            return " " if len(match[0]) == 1 else match[0][1:]

        text = re.sub(r"(?<=\S)\n+(?=\S)", fold, text)
    if text and not style.endswith("-"):
        text += "\n"
    return text, i


def _yaml_lines(text: str) -> list[_Line]:
    lines = text.splitlines()
    tokens: list[_Line] = []
    i = 0
    marker = False
    while i < len(lines):
        line = _uncomment(lines[i])
        i += 1
        if not line:
            continue
        if line == "---" and not tokens and not marker:
            marker = True
            continue
        item = line.lstrip(" ")
        indent = len(line) - len(item)
        if item.startswith("\t"):
            raise ValueError("tab indentation")
        sequence = item == "-" or item.startswith("- ")
        pair = None
        value = ""
        if sequence:
            value = item[1:].lstrip(" ")
            pair = _PAIR.fullmatch(value)
            if pair:
                # Expand "- key: ..." to a sequence marker and a nested map.
                tokens.append((indent, None, ...))
                indent += len(item) - len(value)
        else:
            pair = _PAIR.fullmatch(item)
            if not pair:
                raise ValueError("expected key")
        key = None
        if pair:
            key = _scalar(pair[1])
            if not isinstance(key, str) or not key:
                raise ValueError("invalid key")
            value = pair[2] or ""
        if value in {"|", ">", "|-", ">-"}:
            scalar, i = _block(lines, i, indent, value)
        else:
            scalar = _scalar(value) if value else ...
        tokens.append((indent, key, scalar))
    return tokens


def _yaml_group(lines: list[_Line], index: int) -> tuple[Any, int]:
    indent, first_key, _ = lines[index]
    sequence = first_key is None
    result: Any = [] if sequence else {}
    while index < len(lines):
        width, key, value = lines[index]
        if width != indent or (key is None) != sequence:
            break
        index += 1
        if value is ...:
            value = None
            if index < len(lines):
                child_width, child_key, _ = lines[index]
                # Kubernetes often writes an indentless list below a map key.
                if child_width > indent or (not sequence and child_width == indent and child_key is None):
                    value, index = _yaml_group(lines, index)
        if sequence:
            result.append(value)
        elif key in result:
            raise ValueError("duplicate key")
        else:
            result[key] = value
    return result, index


def parse_kubeconfig(raw_text: str) -> dict:
    try:
        if raw_text.lstrip().startswith("{"):
            return _json(raw_text)
        lines = _yaml_lines(raw_text)
        result, end = _yaml_group(lines, 0)
        if end != len(lines) or not isinstance(result, dict):
            raise ValueError("invalid root")
        return result
    except (ValueError, IndexError, RecursionError):
        raise ConfigIsolationError("KUBECONFIG_PARSE", "无法解析 kubeconfig，请检查语法和重复字段。") from None


@dataclass(frozen=True)
class ValidatedKubeconfig:
    path: Path
    context_name: str
    cluster_name: str
    user_name: str
    namespace: str
    server_url: str
    connect_host: str
    connect_port: int
    tls_server_name: str
    ca_pem: bytes = field(repr=False)
    client_cert_pem: bytes | None = field(default=None, repr=False)
    client_key_pem: bytes | None = field(default=None, repr=False)
    bearer_token: str | None = field(default=None, repr=False)


def _production_name(name: object) -> bool:
    # The product name itself contains the substring '2a'.
    return (isinstance(name, str) and bool(name.strip())
            and "2a" not in name.casefold().replace("sub2api", ""))


def _entry(doc: dict, section: str, key: str) -> tuple[str, dict]:
    message = "生产 kubeconfig 必须仅包含单一生产上下文，严禁混入 2A 或其他集群上下文。"
    entries = doc.get(section)
    _require(isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict), message)
    name = entries[0].get("name")
    _require(_production_name(name), message)
    content = entries[0].get(key)
    _require(isinstance(content, dict), message)
    return name, content


def _material(layout: OpsLayout, root: Path, obj: dict, key: str) -> bytes | None:
    encoded = key + "-data"
    if encoded in obj:
        _require(key not in obj and isinstance(obj[encoded], str), "证书数据来源不明确。")
        return base64.b64decode("".join(obj[encoded].split()), validate=True)
    if key in obj:
        _require(isinstance(obj[key], str) and bool(obj[key]), "文件引用无效。")
        return layout.read(root / obj[key])
    return None


def validate_prod_kubeconfig(layout: OpsLayout, expected_api_port: int = 16443) -> ValidatedKubeconfig:
    path = layout.resolve_kubeconfig_path()
    try:
        doc = parse_kubeconfig(layout.read(path).decode("utf-8"))
        context_name, context = _entry(doc, "contexts", "context")
        cluster_name, cluster = _entry(doc, "clusters", "cluster")
        user_name, user = _entry(doc, "users", "user")
        _require(doc.get("current-context") == context_name == PRODUCTION
                 and context.get("namespace") == PRODUCTION and context.get("cluster") == cluster_name
                 and context.get("user") == user_name, "生产上下文、命名空间或引用不匹配。")
        _require(_port(expected_api_port), "API 端口无效。")
        url = f"https://{LOOPBACK}:{expected_api_port}"
        _require(cluster.get("server") == url and cluster.get("tls-server-name") == TLS_NAME
                 and cluster.get("insecure-skip-tls-verify", False) is False and "proxy-url" not in cluster,
                 "仅允许通过指定的回环隧道和生产 TLS 身份连接。")
        forbidden = {"exec", "auth-provider", "username", "password", "as", "as-groups", "as-user-extra"}
        _require(forbidden.isdisjoint(user), "禁止外部认证插件、身份模拟或非指定认证方式。")
        ca = _material(layout, path.parent, cluster, "certificate-authority")
        cert = _material(layout, path.parent, user, "client-certificate")
        key = _material(layout, path.parent, user, "client-key")
        if ca is None or b"-----BEGIN CERTIFICATE-----" not in ca:
            raise ConfigIsolationError("CA_INVALID", "缺少有效的生产 CA。")
        if cert is not None or key is not None:
            _require(cert is not None and b"-----BEGIN CERTIFICATE-----" in cert
                     and key is not None and b"PRIVATE KEY-----" in key, "客户端证书与私钥必须成对提供。")
        token = user.get("token")
        if "tokenFile" in user:
            ref = user["tokenFile"]
            _require("token" not in user and isinstance(ref, str) and bool(ref), "令牌来源不明确。")
            token = layout.read(path.parent / ref).decode("ascii").strip()
        if token is not None:
            _require(isinstance(token, str) and bool(re.fullmatch(r"[!-~]+", token)), "认证令牌无效。")
        _require(cert is not None or bool(token), "缺少生产客户端认证信息。")
        return ValidatedKubeconfig(path, context_name, cluster_name, user_name, PRODUCTION,
                                   url, LOOPBACK, expected_api_port, TLS_NAME, ca, cert, key, token)
    except (ValueError, OSError):
        raise ConfigIsolationError("KUBECONFIG_INVALID", "配置或证书文件编码无效。") from None


def _uid(data: bytes) -> str:
    try:
        text = data.decode("ascii").strip()
        uid = UUID(text)
        if str(uid) == text and uid.int:
            return text
    except ValueError:
        pass
    raise ConfigIsolationError("INVALID_UID", "生产 UID 必须是规范的非零 UUID。")


def load_expected_uids(layout: OpsLayout) -> tuple[str, str | None]:
    cluster = _uid(layout.read(layout.cluster_uid_file))
    namespace = None
    if os.path.lexists(layout.namespace_uid_file):
        namespace = _uid(layout.read(layout.namespace_uid_file))
        _require(namespace != cluster, "命名空间与集群 UID 不能相同。")
    return cluster, namespace


def _port(value: object) -> bool:
    return type(value) is int and 1024 <= value <= 65535


@dataclass(frozen=True)
class ViewConfig:
    namespace: str = PRODUCTION
    expected_nodes: dict[str, str] = field(default_factory=_NODES.copy)
    core_workloads: tuple[str, ...] = ("prod-app-a", "prod-app-b", "prod-pg-0", "prod-redis-0")
    tunnel_api_port: int = 16443
    tunnel_ssh_port: int = 22882
    headlamp_port: int = 14466
    prometheus_local_port: int = 19090
    prometheus_remote_port: int = 19090
    alertmanager_local_port: int = 19093
    alertmanager_remote_port: int = 19093
    tunnel_duration: str = "120m"
    ssh_host_alias: str = "sub2api-us2-prod"
    ssh_us1_host_alias: str = "sub2api-us1-prod"
    us1_mem_min_mib: int = 384
    main_domain: str = "xiaohust.dpdns.org"
    us1_probe_host: str = "us1.xiaohust.dpdns.org"
    us2_probe_host: str = "us2.xiaohust.dpdns.org"

    def __post_init__(self) -> None:
        local = (self.tunnel_api_port, self.tunnel_ssh_port, self.headlamp_port,
                 self.prometheus_local_port, self.alertmanager_local_port)
        _require(all(map(_port, (*local, self.prometheus_remote_port, self.alertmanager_remote_port)))
                 and len(set(local)) == len(local), "端口无效或本地端口冲突。")
        _require(self.namespace == PRODUCTION and self.expected_nodes == _NODES, "生产拓扑或命名空间不匹配。")
        _require(isinstance(self.core_workloads, (list, tuple)) and bool(self.core_workloads)
                 and all(isinstance(x, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", x)
                         for x in self.core_workloads), "核心工作负载列表无效。")
        object.__setattr__(self, "core_workloads", tuple(self.core_workloads))
        _require(_production_name(self.ssh_host_alias) and bool(re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", self.ssh_host_alias)), "SSH 别名无效。")
        alias = self.ssh_us1_host_alias
        _require(_production_name(alias) and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", alias))
                 and alias.lower() != self.ssh_host_alias.lower(), "US1 SSH 别名无效或重复。")
        _require(type(self.us1_mem_min_mib) is int and self.us1_mem_min_mib >= 256,
                 "US1 内存阈值无效。")
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        for domain in (self.main_domain, self.us1_probe_host, self.us2_probe_host):
            _require(_production_name(domain) and len(domain) <= 253 and bool(re.fullmatch(
                rf"(?:{label}\.)+[a-z]{{2,63}}", domain)), "生产域名无效。")
        duration = self.tunnel_duration
        _require(isinstance(duration, str) and bool(re.fullmatch(r"[0-9]{1,4}[mh]", duration))
                 and 0 < int(duration[:-1]) <= (26 if duration[-1] == "h" else 1560),
                 "隧道时长必须大于零且不超过 26 小时。")


@dataclass
class RuntimeState:
    tunnel_pid: int | None = None
    tunnel_owned: bool = False
    tunnel_started_at: str | None = None
    headlamp_pid: int | None = None
    headlamp_port: int | None = None
    ssh_forward_pid: int | None = None
    ssh_control_socket: str | None = None
    forwarded_ports: list[int] = field(default_factory=list)
    verified_cluster_uid: str | None = None
    updated_at: str | None = None

    def validate(self) -> None:
        pids = (self.tunnel_pid, self.headlamp_pid, self.ssh_forward_pid)
        strings = (self.tunnel_started_at, self.ssh_control_socket, self.verified_cluster_uid, self.updated_at)
        _require(all(pid is None or (type(pid) is int and pid > 1) for pid in pids)
                 and type(self.tunnel_owned) is bool and (not self.tunnel_owned or self.tunnel_pid is not None)
                 and all(s is None or isinstance(s, str) for s in strings)
                 and (self.headlamp_port is None or _port(self.headlamp_port))
                 and isinstance(self.forwarded_ports, list) and all(map(_port, self.forwarded_ports)),
                 "运行状态字段无效。")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load[T: (ViewConfig, RuntimeState)](layout: OpsLayout, path: Path, cls: type[T]) -> T:
    layout.check_dirs()
    if not os.path.lexists(path):
        return cls()
    try:
        return cls(**_json(layout.read(path).decode("utf-8")))
    except (ValueError, TypeError, RecursionError):
        raise ConfigIsolationError("INVALID_JSON", "本地配置或运行状态格式无效。") from None


def load_or_init_view_config(layout: OpsLayout, persist: bool = False) -> ViewConfig:
    view = _load(layout, layout.view_config_file, ViewConfig)
    if persist and not os.path.lexists(layout.view_config_file):
        ensure_ops_dirs(layout)
        atomic_write_0600(layout.view_config_file, json.dumps(asdict(view), indent=2).encode())
    return view


def load_runtime_state(layout: OpsLayout) -> RuntimeState:
    state = _load(layout, layout.state_file, RuntimeState)
    state.validate()
    return state


def save_runtime_state(layout: OpsLayout, state: RuntimeState) -> None:
    state.validate()
    ensure_ops_dirs(layout)
    state.updated_at = utc_now()
    atomic_write_0600(layout.state_file, json.dumps(asdict(state)).encode())


def clear_runtime_state(layout: OpsLayout) -> None:
    require_unprivileged()
    layout.check_dirs()
    if os.path.lexists(layout.state_file):
        verify_controlled_file(layout.state_file)
        layout.state_file.unlink()
