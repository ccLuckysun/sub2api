"""Common trust, invocation and evidence boundaries for the isolated 2A lab."""

import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

K = Path(__file__).resolve().parents[1]
ROOT = K.parents[1]
BASE = Path.home() / ".local/share/sub2api-2a"
P = BASE / "private"
RUN = os.environ.get("RUN", "")
E = BASE / "runs" / RUN
NS = "sub2api-2a"
TARGET = "sub2api-us2-2a"
FQDN = "p2a.xiaohust.dpdns.org"
IP = "10.88.0.2"
LOCK = json.loads((K / "versions.lock").read_text())
CHARTS = ("data", "fixture", "app", "edge", "monitoring")
PHASE = {"sub2api.io/phase": "2a"}
SSH = [
    "ssh",
    "-F",
    str(P / "ssh_config"),
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "PreferredAuthentications=publickey",
    TARGET,
]
KUBE = ["kubectl", "--kubeconfig", str(P / "kubeconfig"), "--context", NS, "-n", NS]
HELM = ["helm", "--kubeconfig", str(P / "kubeconfig"), "--kube-context", NS, "-n", NS]


class Blocked(Exception):
    pass


def need(condition, message):
    if not condition:
        raise Blocked(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(path):
    with path.open("rb") as fd:
        return hashlib.file_digest(fd, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_text())


def save(path, data, replace=False):
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if not replace:
        with path.open("x") as f:
            f.write(content)
    else:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
            f.write(content)
        os.replace(f.name, path)


def private(path, directory=False):
    st = path.lstat()
    need(
        (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode)
        and st.st_uid == os.getuid()
        and stat.S_IMODE(st.st_mode) == (0o700 if directory else 0o600),
        "private path owner/type/mode: " + path.name,
    )


def environment():
    os.umask(0o077)
    need(
        Path.cwd() == ROOT and re.fullmatch(r"\d{8}T\d{6}Z", RUN),
        "repository root and UTC RUN required",
    )
    for key, val in {
        "TARGET": TARGET,
        "NS": NS,
        "FQDN": FQDN,
        "P": P,
        "E": E,
        "KUBECONFIG": P / "kubeconfig",
    }.items():
        need(os.getenv(key) == str(val), "incorrect " + key)
    for path in (BASE, BASE / "runs", P, E):
        private(path, True)
    for path in P.iterdir():
        private(path, path.is_dir())
    for key in list(os.environ):
        if key.startswith(
            ("HELM_", "KUBERNETES_", "DOCKER_HOST", "BUILDX_BUILDER")
        ) or key.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            del os.environ[key]


def cmd(*args, data=None, timeout=60, binary=False, stdin=None, stdout=None):
    result = subprocess.run(
        args,
        input=data,
        stdin=stdin,
        stdout=stdout or subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        text=not binary,
        check=False,
    )
    need(result.returncode == 0, f"{Path(args[0]).name} failed ({result.returncode})")
    if stdout:
        return
    return result.stdout if binary else result.stdout.strip()


def ssh(script, **kwargs):
    return cmd(*SSH, script, **kwargs)


def kub(*args, **kwargs):
    return cmd(*KUBE, *args, **kwargs)


def get(*args):
    return json.loads(kub("get", *args, "-o", "json"))


def helm(*args, **kwargs):
    return cmd(*HELM, *args, **kwargs)


def identity(t, via_tunnel):
    need(
        t["tunnel"] == IP
        and re.fullmatch("[A-Za-z0-9-]+", t["asset"])
        and re.fullmatch("[A-Za-z0-9.-]+", t["hostname"]),
        "target identity",
    )
    need(
        ipaddress.IPv4Address(t["publicIP"]).is_global
        and t.get("access") == "host-nft-wg-roaming"
        and "source" not in t,
        "invalid host or source",
    )
    need(
        cmd("ssh-keygen", "-lf", P / "known_hosts").split()[1] == t["fingerprint"]
        and len((P / "known_hosts").read_text().splitlines()) == 1,
        "host fingerprint drift",
    )
    conf = dict(
        line.split(" ", 1)
        for line in cmd(*SSH[:-1], "-G", TARGET).splitlines()
        if " " in line
    )
    loopback = via_tunnel and t.get("client") == "mac-netstack"
    expected = ("127.0.0.1" if loopback else IP) if via_tunnel else t["publicIP"]
    need(
        conf["hostname"] == expected
        and conf["port"] == ("22882" if loopback else "22")
        and conf["hostkeyalias"] == t["publicIP"]
        and conf["userknownhostsfile"] == str(P / "known_hosts")
        and not {"proxyjump", "proxycommand", "localforward", "remoteforward"}
        & conf.keys(),
        "SSH alias drift",
    )
    host, version, source = ssh(
        'hostname; . /etc/os-release; echo "$VERSION_ID"; echo "$SSH_CONNECTION" | cut -d" " -f1'
    ).splitlines()
    need(
        host == t["hostname"]
        and version == "24.04"
        and (
            source == "10.88.0.3"
            if via_tunnel
            else ipaddress.IPv4Address(source).is_global
        ),
        "host, OS or source drift",
    )


def target(via_tunnel=True):
    t = read(P / "target.json")
    need(
        all(t.get(k) == v for k, v in read(P / "asset.json").items()), "asset mismatch"
    )
    identity(t, via_tunnel)
    return t


def checked_api(t, config):
    need(
        config["current-context"] == NS and len(config["clusters"]) == 1,
        "unexpected context",
    )
    entry = config["clusters"][0]["cluster"]
    local = t.get("client") == "mac-netstack"
    need(
        entry["server"]
        == ("https://127.0.0.1:16443" if local else "https://" + IP + ":6443")
        and (not local or entry.get("tls-server-name") == IP)
        and not entry.get("insecure-skip-tls-verify")
        and not entry.get("proxy-url"),
        "unexpected API or TLS settings",
    )


def validate_cluster(t, config, system, ns, nodes):
    checked_api(t, config)
    need(
        t.get("clusterUID")
        and t.get("namespaceUID")
        and t["clusterUID"] == system["metadata"]["uid"]
        and t["namespaceUID"] == ns["metadata"]["uid"]
        and ns["metadata"]["labels"].get("sub2api.io/phase") == "2a",
        "cluster/namespace UID mismatch",
    )
    need(len(nodes) == 1, "expected exactly one node")
    n = nodes[0]
    need(
        n["metadata"]["name"] == "us2"
        and n["metadata"]["labels"].get("sub2api.io/site") == "us2"
        and [
            a["address"] for a in n["status"]["addresses"] if a["type"] == "InternalIP"
        ]
        == [IP],
        "node mismatch",
    )


def cluster(t, register=False):
    private(P / "kubeconfig")
    config = json.loads(
        cmd(
            "kubectl",
            "--kubeconfig",
            P / "kubeconfig",
            "config",
            "view",
            "--minify",
            "-o",
            "json",
        )
    )
    checked_api(t, config)
    system, ns = get("ns", "kube-system"), get("ns", NS)
    if register:
        need(
            not t.get("clusterUID") and not t.get("namespaceUID"), "already registered"
        )
        uid = ssh(
            "sudo -n k3s kubectl get namespace kube-system -o jsonpath={.metadata.uid}"
        )
        t.update(clusterUID=uid, namespaceUID=ns["metadata"]["uid"])
    validate_cluster(t, config, system, ns, get("nodes")["items"])
    if register:
        save(P / "target.json", t, True)
    return t


def guard():
    latest("offline")
    return cluster(target())


@contextlib.contextmanager
def mutex(name, remote=False):
    with (P / (name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = "/run/sub2api-2a-" + name + ".lock"
        if remote:
            ssh("sudo -n mkdir " + path)
        try:
            yield
        finally:
            if remote:
                ssh("sudo -n rmdir " + path)


def evidence(case):
    root = E / case
    root.mkdir(exist_ok=True)
    private(root, True)
    index = max([0] + [int(x.name) for x in root.iterdir() if x.name.isdigit()])
    path = root / str(index + 1)
    path.mkdir()
    return path


def latest(case):
    path = max(
        (x for x in (E / case).iterdir() if x.name.isdigit()),
        key=lambda x: int(x.name),
        default=None,
    )
    need(path is not None, "no attempts for " + case)
    return checked_attempt(case, path)


def checked_attempt(case, path):
    need(
        path.parent == E / case and path.name.isdecimal() and not path.is_symlink(),
        "attempt outside RUN",
    )
    result = read(path / "verdict.json")
    need(
        result["status"] == "PASS"
        and result["exit"] == 0
        and result["run"] == RUN
        and result["case"] == case
        and result["recovered"]
        and result["actual"]
        and result["evidence"],
        "missing, failed or incomplete " + case,
    )
    for f, h in result["evidence"].items():
        need(Path(f).name == f and digest(path / f) == h, "evidence drift")
    if case == "offline":
        need(
            result["actual"].get("inputs") == source_digest(),
            "deployment inputs changed; rerun offline",
        )
    return result["actual"]


def wait(fn, limit, interval=1):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        value = fn()
        if value and time.monotonic() <= end:
            return value
        time.sleep(interval)
    raise TimeoutError()


def source_digest():
    """Invalidate prior offline evidence when any actual deployment input changes."""
    h = hashlib.sha256()
    for p in sorted(K.rglob("*")):
        if (
            not p.is_file()
            or set(p.parts) & {"__pycache__", ".ruff_cache"}
            or p.name in (".DS_Store", "README.md")
        ):
            continue
        h.update(str(p.relative_to(K)).encode() + b"\0" + digest(p).encode())
    return h.hexdigest()
