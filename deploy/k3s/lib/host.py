import re
import shlex
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from core import (
    BASE,
    IP,
    LOCK,
    K,
    P,
    cluster,
    cmd,
    digest,
    identity,
    latest,
    need,
    read,
    save,
    ssh,
    target,
)

BOOT = K / "bootstrap"


def plan(part):
    paths = {
        "https": ["nft inet sub2api_2a test_https (WG peer only)"],
        "network": ["/etc/wireguard/wg0.conf"],
        "firewall": [
            "/etc/sub2api-2a/network.nft",
            "/etc/systemd/system/sub2api-2a-net.service",
        ],
        "storage": ["/srv/sub2api-2a/" + n for n in read(BOOT / "volumes.json")],
        "k3s": [
            "/etc/rancher/k3s/config.yaml",
            "/etc/systemd/system/k3s.service.d/10-wireguard.conf",
            "/usr/local/bin/k3s",
        ],
        "backup": [
            "/etc/sub2api-2a/recipient",
            "/usr/local/lib/sub2api-2a/age",
            "/usr/local/sbin/sub2api-2a-backup",
            "/usr/local/sbin/sub2api-2a-metrics",
            "sub2api-2a-{backup,metrics}.timer",
        ],
    }
    if part == "k3s":
        for n, m in LOCK["downloads"].items():
            need(digest(BASE / "cache" / n) == m["sha256"], "unverified " + n)
    if part in ("network", "firewall"):
        print(
            "Requires verified asset.json, key-only rescue SSH, host nftables review, Mac and US2 public keys, two SSH sessions. Auto-restore in 5 min."
        )
    print(
        "Desired paths (local only, existing unowned files rejected):",
        *paths[part],
        sep="\n",
    )
    print("Target registration:", (P / "target.json").exists())


def public(p):
    v = p.read_text().strip()
    need(re.fullmatch("[A-Za-z0-9+/]{43}=", v), "invalid public key")
    return v


def age_binary(d):
    archive = BASE / "cache/age-linux.tar.gz"
    need(digest(archive) == LOCK["age"]["archive"], "unverified Linux age archive")
    with tarfile.open(archive, "r:gz") as src:
        (d / "age").write_bytes(src.extractfile("age/age").read())
    need(digest(d / "age") == LOCK["age"]["binary"], "Linux age binary drift")
    (d / "age").chmod(0o700)
    (d / "age.sha256").write_text(LOCK["age"]["binary"] + "  age\n")


def stage(part, t, d):
    if part == "k3s":
        (d / "checksums").write_text(
            "".join(m["sha256"] + "  " + n + "\n" for n, m in LOCK["downloads"].items())
        )
        for n in LOCK["downloads"]:
            shutil.copy(BASE / "cache" / n, d / n)
    if part == "network":
        peer = public(P / "mac.pub")
        need(
            cmd("wg", "pubkey", data=(P / "mac.key").read_text()) == peer,
            "Mac key mismatch",
        )
        srv = public(P / "server.pub")
        shutil.copy(P / "server.pub", d / "server.pub")
        (d / "wg0.tail").write_text(
            f"Address = 10.88.0.2/24\nListenPort = 51820\nMTU = 1380\n[Peer]\nPublicKey = {peer}\nAllowedIPs = 10.88.0.3/32\n"
        )
        cfg = f"[Interface]\nPrivateKey = {(P / 'mac.key').read_text().strip()}\nAddress = 10.88.0.3/32\nMTU = 1380\n[Peer]\nPublicKey = {srv}\nAllowedIPs = 10.88.0.2/32\nEndpoint = {t['publicIP']}:51820\nPersistentKeepalive = 25\n"
        path = P / "p2amac.conf"
        if path.exists():
            need(path.read_text() == cfg, "Mac config conflict")
        else:
            with path.open("x") as f:
                f.write(cfg)
    if part == "firewall":
        iface = ssh("ip -4 route show default | awk '{print $5}'")
        need(re.fullmatch("[a-zA-Z0-9_.-]+", iface), "unexpected default route")
        (d / "public.iface").write_text(iface + "\n")
        p = d / "network.nft"
        p.write_text(p.read_text().replace("PUBLIC_IF", iface))
    if part == "storage":
        (d / "volumes").write_text(
            "".join(
                f"{n} {id.replace(':', ' ')} {755 if n == 'metrics' else 700}\n"
                for n, id in read(BOOT / "volumes.json").items()
            )
        )
    if part == "backup":
        recipient = cmd("age-keygen", "-y", P / "recovery.agekey")
        need(
            recipient == (P / "recovery.pub").read_text().strip(),
            "recovery key mismatch",
        )
        shutil.copy(P / "recovery.pub", d / "recipient")
        age_binary(d)
        for folder in ["monitoring", "backup"]:
            for p in (K / folder).iterdir():
                if p.is_file():
                    shutil.copy(p, d / p.name)
        with tarfile.open(d / "config.tar", "w", dereference=True) as tar:
            for n in ["charts", "env", "versions.lock", "storage"]:
                tar.add(K / n, n)


def run(a):
    part = a.part
    if a.action == "plan":
        need(part != "cluster", "use register cluster")
        return plan(part)
    if part == "https":
        need(a.action in ("apply", "restore"), "use apply or restore for https")
        t = cluster(target())
        addr = "10.88.0.3"
        if a.action == "apply":
            import clients

            latest("monitoring")
            latest("acme-staging")
            need(
                clients.pinned() == t["tunnel"],
                "review test DNS and tunnel",
            )
            op = "add"
        else:
            op = "delete"
        ssh(
            "sudo -n nft "
            + op
            + " element inet sub2api_2a test_https '{ "
            + addr
            + " }'"
        )
        return
    if a.action == "register":
        if part == "cluster":
            return cluster(target(), True)
        need(
            part == "network" and a.host_firewall and a.rescue_verified,
            "verify console and host firewall mode before registering",
        )
        latest("offline")
        t = read(P / "asset.json")
        identity(t, False)
        need(
            ssh(
                "sudo -n sshd -T | grep -E '^(passwordauthentication|kbdinteractiveauthentication|pubkeyauthentication) ' | sort"
            )
            == "kbdinteractiveauthentication no\npasswordauthentication no\npubkeyauthentication yes",
            "key-only rescue login required",
        )
        save(P / "target.json", t)
        return
    if a.action == "confirm" and part == "firewall":
        need(a.rescue_verified, "independent SSH confirmation required")
        t = target(False)
        identity(t, False)
        ssh(
            "sudo -n /var/lib/sub2api-2a-host/firewall/recover confirm firewall "
            + t["asset"]
        )
        return
    if a.action == "confirm":
        need(
            part == "network" and a.rescue_verified,
            "two sessions and rescue path required",
        )
        t = target()
        for options in ([], ["-D", "-s", "1352"]):
            need(
                re.search(
                    r", 0(?:[.]0+)?% packet loss", cmd("ping", "-c", "10", *options, IP)
                ),
                "MTU or packet loss",
            )
        handshake = int(ssh("sudo -n wg show wg0 latest-handshakes | cut -f2"))
        need(0 <= time.time() - handshake < 180, "no recent handshake")
        ssh(
            "sudo -n /var/lib/sub2api-2a-host/network/recover confirm network "
            + t["asset"]
        )
        return
    need(
        part != "cluster" and not (part == "storage" and a.action == "restore"),
        "cannot restore storage automatically",
    )
    if a.action == "apply":
        latest("offline")
        plan(part)
    t = target(part not in ("network", "firewall"))
    if part in ("storage", "backup") or t.get("clusterUID"):
        cluster(t)
    with tempfile.TemporaryDirectory(dir=P) as tmp:
        d = Path(tmp) / "files"
        shutil.copytree(BOOT, d)
        if a.action == "apply":
            stage(part, t, d)
        path = Path(tmp) / "bundle.tar"
        with tarfile.open(path, "w") as tar:
            tar.add(d, ".")
        script = (
            'set -eu; umask 077; dir=$(mktemp -d); trap \'rm -rf -- "$dir"\' EXIT; cd "$dir"; tar xf -; sudo -n bash host.sh '
            + shlex.join([a.action, part, t["asset"]])
        )
        with path.open("rb") as fd:
            ssh(script, stdin=fd, binary=True, timeout=600)
