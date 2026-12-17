"""Verify a local release, import US2 then US1, and audit temporary resources."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import time

from ._process import Background, check_args
from .builder import PLATFORM, verify_release_dir
from .cleanup import AuditReport, ZeroResidueAuditor
from .config import (
    OpsLayout, _json, clear_runtime_state, ensure_ops_dirs, load_or_init_view_config, utc_now,
)
from .errors import AuditError, DistributeError, OpsError, ReleaseError
from .identity import establish_verified_session
from .ledger import DIGEST, get_release, latest_built_release, upsert_release, valid_ref, valid_tag
from .shortcuts import (
    _SSH, _ssh_env, _ssh_run, is_socket, remove_dead_socket, validate_prod_ssh_config,
    validate_us1_ssh_config,
)
from .tunnel import TunnelManager

_K3S = "/usr/local/bin/k3s"
_NODES = ("us2", "us1")
# Privilege selection happens only on the SSH server. No password prompts.
_REMOTE = ('if [ "$(id -u)" -eq 0 ]; then exec bash -euo pipefail {args}; '
           'else exec sudo -n bash -euo pipefail {args}; fi')


class NodeSession(Background):
    def __init__(self, layout, node, alias, cfg, *, control=None, **hooks):
        super().__init__(**hooks)
        self.layout, self.alias, self.control = layout, alias, control or _ssh_run
        self.sock = layout.runtime_dir / f"ops-{node}.sock"
        self.argv = [_SSH, "-F", str(cfg), "-S", str(self.sock), "-T",
                     "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes",
                     "-o", "StrictHostKeyChecking=yes", "-o", "PreferredAuthentications=publickey",
                     "-o", "IdentitiesOnly=yes", "-o", "ForwardAgent=no", "-o", "ConnectTimeout=8",
                     "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]

    def _control(self, op):
        try:
            return self.control(self.layout, [*self.argv, "-O", op, self.alias]).returncode == 0
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return False

    def __enter__(self):
        if len(str(self.sock).encode()) >= 100:
            raise DistributeError("SOCKET_PATH_TOO_LONG", "SSH 控制套接字路径必须短于 100 字节。")
        remove_dead_socket(self.sock)
        if is_socket(self.sock):
            raise DistributeError("SOCKET_BUSY", "已有分发 SSH 会话，请先核验。")
        try:
            self.start_child([*self.argv, "-M", "-N", self.alias], _ssh_env(self.layout),
                             lambda pid: is_socket(self.sock) and self._control("check"),
                             lambda pid: None, 15, DistributeError("SSH_START", "SSH 主连接启动失败。"))
        except BaseException:
            remove_dead_socket(self.sock)
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.child.poll() is None:
                self._control("exit")
                try:
                    self.child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.child.terminate()
                    try:
                        self.child.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.child.kill()
                        self.child.wait(timeout=2)
        finally:
            remove_dead_socket(self.sock)
            if is_socket(self.sock):
                raise DistributeError("SSH_STOP", "SSH 控制套接字未清理。")

    def run(self, script, *, archive=None, timeout=60):
        if self.child.poll() is not None or not is_socket(self.sock):
            raise DistributeError("SSH_STOPPED", "SSH 主连接已断开。")
        # Only the fixed upload command uses argv. Relay credentials and scripts
        # go over stdin and never appear in an SSH or curl process listing.
        args = "-s" if archive is None else "-c " + shlex.quote(script)
        argv = [*self.argv, "-o", "ControlMaster=no", self.alias, _REMOTE.format(args=args)]
        check_args(argv)
        try:
            with ExitStack() as stack:
                stream = stack.enter_context(archive.open("rb")) if archive else None
                proc = subprocess.run(argv, env=_ssh_env(self.layout), timeout=timeout, check=False,
                                      capture_output=True, stdin=stream,
                                      input=None if stream else script.encode())
            if not proc.returncode:
                return proc.stdout.decode().strip()
        except (subprocess.SubprocessError, OSError, UnicodeError):
            pass
        raise DistributeError("SSH_REMOTE_FAILED", "远端命令失败或超时，请检查连接和免密执行权限。")


class DualSSHRunner:
    @contextmanager
    def open(self, layout, view, configs):
        aliases = {"us2": view.ssh_host_alias, "us1": view.ssh_us1_host_alias}
        with ExitStack() as stack:
            self.sessions = {node: stack.enter_context(NodeSession(layout, node, aliases[node], configs[node]))
                             for node in _NODES}
            yield

    def run(self, node, script, **kwargs):
        return self.sessions[node].run(script, **kwargs)


def _resolve(layout, directory, tag):
    layout.check_dirs()
    if directory is not None:
        if directory.parent != layout.releases_dir or (tag is not None and tag != directory.name):
            raise DistributeError("RELEASE_INVALID", "必须使用受控发布目录。")
        tag = directory.name
    if tag is not None and not valid_tag(tag):
        raise DistributeError("RELEASE_INVALID", "发布标签无效。")
    entry = get_release(layout, tag=tag) if tag else latest_built_release(layout)
    if entry is None or entry["source"] != "built":
        raise DistributeError("RELEASE_MISSING", "未找到本地构建记录。")
    return entry, verify_local_archive(layout, entry)


def verify_local_archive(layout: OpsLayout, entry: dict) -> Path:
    """Check the archive against the exact ledger snapshot being used."""
    if entry["source"] != "built" or not valid_tag(entry["tag"]):
        raise DistributeError("RELEASE_INVALID", "仅允许使用受控构建归档。")
    path = layout.releases_dir / entry["tag"] / "app.tar"
    info = verify_release_dir(path.parent, entry["ref"])
    if any(entry[key] != value for key, value in info.items()):
        raise DistributeError("RELEASE_DRIFT", "本地镜像归档与发布账本不符。")
    return path


@dataclass
class SessionResult:
    reused: bool = False
    audit: AuditReport | None = None


@contextmanager
def verified_transport(layout, view, *, manager, session, ssh, auditor):
    """Own the tunnel and both masters for the entire caller transaction."""
    ensure_ops_dirs(layout)
    manager = manager or TunnelManager(layout, view)
    audit = auditor or ZeroResidueAuditor(layout, view)
    tunnel = None
    result = SessionResult()
    try:
        tunnel, identity = session(layout, view, manager, include_pods=False)
        result.reused = tunnel.reused
        if not identity.verified:
            raise DistributeError("IDENTITY_INVALID", "生产集群身份未通过校验。")
        if result.reused and auditor is None:
            audit.remember_viewer()
        configs = {"us2": validate_prod_ssh_config(layout, view),
                   "us1": validate_us1_ssh_config(layout, view)}
        with ssh.open(layout, view, configs):
            yield result
    finally:
        try:
            if tunnel and not result.reused and tunnel.owned:
                if manager.stop_tunnel(only_if_owned=True).get("stopped"):
                    clear_runtime_state(layout)
        finally:
            result.audit = audit.audit(allow_unowned_tunnel=result.reused,
                                       unowned_tunnel_pids=(tunnel.pid,) if result.reused and tunnel.pid else ())
            if not result.audit.clean:
                raise AuditError("RESIDUE_DETECTED", "隧道、监听端口或 SSH 残留审计未通过。")


class ImageDistributor:
    def __init__(self, *, tunnel_mgr=None, session_factory=None, ssh_runner=None, auditor=None,
                 clock=time.monotonic, sleeper=time.sleep):
        self.manager, self.session = tunnel_mgr, session_factory or establish_verified_session
        self.ssh, self.auditor = ssh_runner or DualSSHRunner(), auditor
        self.clock, self.sleep = clock, sleeper

    def verify_remote_image(self, node: str, ref: str, expected_config_id: str) -> dict:
        if node not in _NODES or not valid_ref(ref) or not DIGEST.fullmatch(expected_config_id):
            raise DistributeError("IMAGE_INVALID", "远端节点、镜像引用或配置 ID 无效。")
        images = self.ssh.run(node, f"{_K3S} ctr images ls -q")
        if ref not in images.splitlines():
            return {"present": False, "matched": False, "config_id": None}
        raw = self.ssh.run(node, f"{_K3S} crictl inspecti -o json {ref}")
        try:
            status = _json(raw)["status"]
            tags = status["repoTags"]
            if isinstance(tags, list) and ref in tags and status["id"] == expected_config_id:
                return {"present": True, "matched": True, "config_id": status["id"]}
        except (ValueError, TypeError, KeyError, RecursionError):
            pass
        raise DistributeError("CRI_IMAGE_DRIFT", f"{node} 的 CRI 镜像标签或配置 ID 不符。")

    @contextmanager
    def _stage(self, node, size_bytes):
        # /run is typically a small tmpfs, especially on US1. Leave headroom
        # for the system even if creating an empty directory would succeed.
        required_kib = (size_bytes + 1023) // 1024 + 65536
        folder = self.ssh.run(node, f"""umask 077
if [ "$(df -Pk /run | awk 'END {{print $4}}')" -gt {required_kib} ] &&
   dir=$(mktemp -d /run/k3s-ops-img.XXXXXXXX); then
    :
else
    dir=$(mktemp -d /tmp/k3s-ops-img.XXXXXXXX)
fi
trap 'rm -rf -- "$dir"' ERR HUP INT TERM
printf '%s\\n' "$dir"
""")
        if not re.fullmatch(r"/(?:run|tmp)/k3s-ops-img\.[a-zA-Z0-9]{8}", folder):
            raise DistributeError("STAGING_INVALID", "远端暂存目录异常。")
        try:
            yield folder
        finally:
            self.ssh.run(node, f"rm -rf -- {folder}")

    def _upload(self, node, folder, archive):
        script = f"umask 077; trap 'rm -rf -- {folder}' ERR HUP INT TERM; cat > {folder}/app.tar"
        self.ssh.run(node, script, archive=archive, timeout=1200)

    def _check_sha(self, node, folder, expected):
        output = self.ssh.run(node, f"sha256sum {folder}/app.tar", timeout=180)
        if output != f"{expected}  {folder}/app.tar":
            raise DistributeError("TRANSFER_MISMATCH", f"{node} 归档 SHA-256 不符，已阻断导入。")

    def _relay(self, source, target):
        program = Path(__file__).with_name("_relay.py").read_text()
        secret = secrets.token_hex(32)
        start = f"umask 077\npython3 -IB - <<'PY'\n{program}\nserve({source!r}, {secret!r})\nPY\n"
        cleanup = f"python3 -IB - <<'PY'\n{program}\nremove_rule({Path(source).name!r})\nPY\n"
        with ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as shutdown:
            server = pool.submit(self.ssh.run, "us2", start, timeout=675)
            # LIFO: request stop, join the foreground SSH command, then check
            # for the exact rule again, even if the remote helper was killed.
            shutdown.callback(self.ssh.run, "us2", cleanup)
            shutdown.callback(server.result)
            shutdown.callback(self.ssh.run, "us2", f"touch {source}/stop")
            deadline = self.clock() + 20
            while True:
                if server.done():
                    server.result()
                    raise DistributeError("RELAY_FAILED", "中继提前退出。")
                port = self.ssh.run("us2", f"if test -f {source}/port; then cat {source}/port; fi")
                if port:
                    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1024 <= int(port) <= 65535:
                        raise DistributeError("RELAY_FAILED", "中继端口无效。")
                    break
                if self.clock() >= deadline:
                    raise DistributeError("RELAY_FAILED", "等待中继超时。")
                self.sleep(0.2)
            self.ssh.run("us1", f"""umask 077
trap 'rm -rf -- {target}' ERR HUP INT TERM
curl -q --fail --silent --noproxy '*' --interface wg0 --max-time 600 --header @- \
  --output {target}/app.tar http://10.88.0.2:{port}/app.tar <<'HEADER'
X-Transfer-Token: {secret}
HEADER
""", timeout=620)

    def _import_nodes(self, entry, archive, wg_relay, *, layout=None):
        ref, expected, digest = entry["ref"], entry["config_id"], entry["archive_sha256"]
        verified = {}
        with ExitStack() as stack:
            source = None
            for node in _NODES:
                result = self.verify_remote_image(node, ref, expected)
                present = result["present"]
                if not present:
                    # A rollback usually needs no local archive. Resolve and
                    # verify it lazily before the first missing-node import.
                    if archive is None:
                        try:
                            archive = verify_local_archive(layout, entry)
                        except (OpsError, OSError, ValueError):
                            raise ReleaseError("ROLLBACK_TARGET_UNAVAILABLE",
                                               f"{node} 缺少回滚镜像且没有匹配的本地归档。") from None
                    folder = stack.enter_context(self._stage(node, entry["size_bytes"]))
                    if node == "us1" and wg_relay:
                        if source is None:
                            source = stack.enter_context(self._stage("us2", entry["size_bytes"]))
                            self._upload("us2", source, archive)
                            self._check_sha("us2", source, digest)
                        self._relay(source, folder)
                    else:
                        self._upload(node, folder, archive)
                        if node == "us2":
                            source = folder
                    self._check_sha(node, folder, digest)
                    keep_source = node == "us2" and wg_relay
                    signals = "ERR HUP INT TERM" if keep_source else "EXIT HUP INT TERM"
                    self.ssh.run(node, f"trap 'rm -rf -- {folder}' {signals}\n"
                                 f"{_K3S} ctr images import --platform {PLATFORM} {folder}/app.tar", timeout=360)
                    result = self.verify_remote_image(node, ref, expected)
                if not result["matched"] or result["config_id"] != expected:
                    raise DistributeError("CRI_IMAGE_DRIFT", f"{node} 导入后镜像缺失或配置 ID 不符。")
                verified[node] = {"verified": True, "already_present": present,
                                  "config_id": result["config_id"], "verified_at": utc_now()}
        return verified

    def distribute_in_session(self, layout, entry, archive, *, wg_relay=False):
        nodes = self._import_nodes(entry, archive, wg_relay)
        return upsert_release(layout, {**entry, "distributed_nodes": nodes})

    def ensure_images_in_session(self, layout, ref, expected_config_id, *, wg_relay=False):
        entry = get_release(layout, ref=ref)
        if not entry or not entry["deployed_verified"] or entry["config_id"] != expected_config_id:
            raise ReleaseError("ROLLBACK_TARGET_UNAVAILABLE", "缺少匹配的已验证回滚记录。")
        nodes = self._import_nodes(entry, None, wg_relay, layout=layout)
        return upsert_release(layout, {**entry, "distributed_nodes": nodes})

    def distribute(self, layout: OpsLayout, release_dir: Path | None = None, *,
                   tag: str | None = None, wg_relay: bool = False, dry_run: bool = False) -> dict:
        if dry_run:
            return {"dry_run": True, "platform": PLATFORM, "registry": "none", "wg_relay": wg_relay,
                    "nodes": list(_NODES), "steps": ["verify", "identity", "transfer", "import", "cri", "audit"]}
        entry, archive = _resolve(layout, release_dir, tag)
        view = load_or_init_view_config(layout)
        with verified_transport(layout, view, manager=self.manager, session=self.session,
                                ssh=self.ssh, auditor=self.auditor):
            nodes = self._import_nodes(entry, archive, wg_relay)
        # Standalone distribution commits only after its exit audit passes.
        return upsert_release(layout, {**entry, "distributed_nodes": nodes})
