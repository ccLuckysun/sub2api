"""Cluster, persistence, ingress and controlled release rehearsals."""

import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import business as b
import clients as c
import release
import yaml
from core import (
    CHARTS,
    FQDN,
    LOCK,
    NS,
    PHASE,
    RUN,
    Blocked,
    E,
    K,
    P,
    checked_attempt,
    cmd,
    digest,
    get,
    guard,
    kub,
    latest,
    mutex,
    need,
    read,
    save,
    sha,
    ssh,
    wait,
)


def roundtrip(data, deadline):
    # Independent SSH streams on the same pinned WG peer. Bound all four
    # transfers by a single deadline and hash the reassembled file in order.
    need(len(data) in (64 * 1024, 8 * 1024 * 1024), "unexpected verification size")
    block = len(data) // 4

    def transfer(offset):
        remaining = deadline - time.monotonic()
        need(remaining > 0, "tunnel transfer deadline")
        return ssh(
            'set -e; umask 077; f=$(mktemp); trap \'rm -f "$f"\' EXIT; cat > "$f"; cat "$f"',
            data=data[offset : offset + block],
            timeout=remaining,
            binary=True,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        returned = b"".join(pool.map(transfer, range(0, len(data), block)))
    need(
        len(returned) == len(data) and sha(returned) == sha(data),
        "tunnel transfer integrity",
    )
    return sha(returned)


def prior_transfer(number, binding):
    need(type(number) is int and number > 0, "positive cluster attempt required")
    path = E / "cluster" / str(number)
    result = checked_attempt("cluster", path)
    verdict = read(path / "verdict.json")
    need("transfer.json" in verdict["evidence"], "no verified file proof")
    transfer = read(path / "transfer.json")
    need(
        transfer["bytes"] == result["roundtripBytes"] == 8 * 1024 * 1024
        and transfer["sent"] == transfer["received"]
        and re.fullmatch(r"[a-f0-9]{64}", transfer["sent"])
        and transfer.get("binding") == binding,
        "full transfer or target binding mismatch",
    )
    return {
        "attempt": number,
        "verdict": digest(path / "verdict.json"),
        "sha256": transfer["sent"],
    }


def cluster_case(folder, reuse_transfer=None):
    need(kub("get", "--raw=/readyz") == "ok", "API not ready")
    core = json.loads(
        cmd(
            "kubectl",
            "--kubeconfig",
            P / "kubeconfig",
            "-n",
            "kube-system",
            "get",
            "pods",
            "-o",
            "json",
        )
    )["items"]
    names = [p["metadata"]["name"] for p in core]
    need(
        not any(n.startswith(("traefik", "svclb-")) for n in names),
        "unexpected bundles",
    )
    for prefix in ("coredns", "metrics-server"):
        need(
            any(
                p["metadata"]["name"].startswith(prefix)
                and all(x["ready"] for x in p["status"]["containerStatuses"])
                for p in core
            ),
            "core component not ready",
        )
    for f in [E / (n + ".yaml") for n in CHARTS] + [K / "storage/2a.yaml"]:
        kub("apply", "--dry-run=server", "-f", f)
    kub("top", "node", "us2")
    kub("apply", "-f", K / "bootstrap/view.yaml")
    token = kub("create", "token", "p2a-view", "--duration=1h")
    source = yaml.safe_load((P / "kubeconfig").read_text())
    cfg = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "p2a-view",
        "clusters": source["clusters"],
        "contexts": [
            {
                "name": "p2a-view",
                "context": {
                    "cluster": source["clusters"][0]["name"],
                    "user": "view",
                    "namespace": NS,
                },
            }
        ],
        "users": [{"name": "view", "user": {"token": token}}],
    }
    save(P / "view.yaml", cfg, True)
    links = json.loads(ssh("ip -j link show"))
    mtu = {
        i["ifname"]: i["mtu"]
        for i in links
        if i["ifname"] in ("wg0", "flannel.1", "cni0")
    }
    need(max(mtu["flannel.1"], mtu["cni0"]) <= mtu["wg0"] - 50, "MTU headroom")
    binding = sha(
        json.dumps(
            [
                mtu,
                *[
                    digest(P / file)
                    for file in (
                        "target.json",
                        "ssh_config",
                        "known_hosts",
                        "mac.pub",
                        "server.pub",
                    )
                ],
            ],
            sort_keys=True,
        ).encode()
    )
    reference = (
        prior_transfer(reuse_transfer, binding) if reuse_transfer is not None else None
    )
    data = os.urandom(64 * 1024 if reference else 8 * 1024 * 1024)
    started = time.monotonic()
    returned = roundtrip(data, started + 420)
    save(
        folder / "transfer.json",
        {
            "binding": binding,
            "fullReference": reference,
            "sent": sha(data),
            "received": returned,
            "bytes": len(data),
            "sshStreams": 4,
            "seconds": time.monotonic() - started,
        },
    )
    for i in range(20):
        sample = ssh(
            "awk '/^MemAvailable:/ {print $2}' /proc/meminfo; df --output=pcent /var | tail -1; head -1 /proc/stat"
        )
        with (folder / "idle.jsonl").open("a") as log:
            log.write(json.dumps([time.time(), sample]) + "\n")
        time.sleep(30)
    return {"mtu": mtu, "idleSamples": 20, "roundtripBytes": len(data)}


def persistence():
    for n in read(K / "bootstrap/volumes.json"):
        if n in ("backups", "metrics"):
            continue
        pv = get("pv", "p2a-us2-" + n)
        need(
            pv["spec"]["local"]["path"] == "/srv/sub2api-2a/" + n
            and pv["spec"]["claimRef"]["uid"] == get("pvc", n)["metadata"]["uid"]
            and pv["status"]["phase"] == "Bound",
            "wrong disk",
        )
    need(
        b.sql("show server_version").startswith("18.")
        and b.sql("show max_connections") == "100"
        and b.sql("show data_directory").startswith("/var/lib/postgresql/18/"),
        "PostgreSQL config",
    )

    def redis(*args):
        return kub(
            "exec",
            "redis-0",
            "--",
            "sh",
            "-ec",
            'export REDISCLI_AUTH="$REDIS_PASSWORD"; exec redis-cli --raw "$@"',
            "redis",
            *args,
        )

    info = redis(
        "CONFIG", "GET", "maxmemory", "maxmemory-policy", "appendonly"
    ).splitlines()
    need(
        all(s in info for s in ("268435456", "noeviction", "yes"))
        and "redis_version:8." in redis("INFO", "server"),
        "Redis settings",
    )
    marker = "p2a_marker_" + secrets.token_hex(8)
    b.sql(f"CREATE TABLE {marker}(id integer); INSERT INTO {marker} VALUES(42)")
    redis("SET", marker, "42", "EX", "600")
    time.sleep(2)
    for name in ("pg", "redis"):
        pod = name + "-0"
        uid = get("pod", pod)["metadata"]["uid"]
        kub("delete", "pod", pod, "--timeout=90s", timeout=100)
        kub("rollout", "status", "sts/" + name, "--timeout=180s", timeout=185)
        need(get("pod", pod)["metadata"]["uid"] != uid, "pod unchanged")
        need(
            b.sql("SELECT id FROM " + marker) == "42" and redis("GET", marker) == "42",
            "missing persisted marker",
        )
    b.sql("DROP TABLE " + marker)
    redis("DEL", marker)
    return {"pg": 18, "redis": 8, "volumes": 7}


def isolation():
    # Temporary app policy plus a synthetic diagnostic pod. No Internet/API credentials.
    import offline

    policy = next(
        o
        for o in yaml.safe_load_all(offline.render("app"))
        if o["kind"] == "NetworkPolicy"
    )
    policy["metadata"]["name"] = "p2a-policy-check"
    policy["spec"]["podSelector"]["matchLabels"] = {"app": "p2a-policy-check"}
    test = """import socket
for host,port in [('pg',5432),('redis',6379),('mock',9000)]:
    socket.create_connection((host,port),3).close()
try:socket.create_connection(('kubernetes.default.svc',443),3)
except OSError:pass
else:raise SystemExit(1)
"""
    labels = dict(PHASE, app="p2a-policy-check")
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "p2a-policy-check", "labels": labels},
        "spec": {
            "nodeSelector": {"sub2api.io/site": "us2"},
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "test",
                    "image": LOCK["images"]["mock"],
                    "command": ["python", "-c", test],
                    "resources": {"limits": {"memory": "32Mi"}},
                }
            ],
        },
    }
    # Use the actual app label to exercise both sides of the policy before B exists.
    pod["metadata"]["labels"]["app"] = "app-b"
    policy["spec"]["podSelector"]["matchLabels"] = {"app": "app-b"}
    need(not get("pods", "-l", "app=app-b")["items"], "isolation must precede B")
    kub("create", "-f", "-", data=json.dumps(policy))
    try:
        kub("create", "-f", "-", data=json.dumps(pod))
        try:
            kub(
                "wait",
                "--for=jsonpath={.status.phase}=Succeeded",
                "pod/p2a-policy-check",
                "--timeout=60s",
                timeout=70,
            )
        finally:
            kub("delete", "pod/p2a-policy-check")
    finally:
        kub("delete", "networkpolicy/p2a-policy-check")
    return {
        "dns": True,
        "allowed": ["pg", "redis", "mock"],
        "denied": "kubernetes.default.svc",
    }


def bootstrap():
    need(
        b.sql("SELECT count(*) FROM users WHERE role='admin' AND deleted_at IS NULL")
        == "1",
        "unexpected admin count",
    )
    return {"schema": release.schema(), "admins": 1}


def cert():
    with (
        socket.create_connection(c.test_address(), timeout=8) as s,
        ssl.create_default_context().wrap_socket(s, server_hostname=FQDN) as tls,
    ):
        info = tls.getpeercert()
        need(("DNS", FQDN) in info["subjectAltName"], "wrong SAN")
        return {
            "serial": info["serialNumber"],
            "expiry": info["notAfter"],
            "issuer": info["issuer"],
        }


def edge():
    info = cert()
    header = ("X-Probe-Token", read(P / "secret-edge.json")["PROBE_TOKEN"])
    for method, path, headers in [
        ("GET", "/readyz", []),
        ("GET", "/readyz", [(header[0], "invalid")]),
        ("POST", "/readyz", [header]),
        ("GET", "/readyz", [header, header]),
    ] + [
        ("GET", p, [header])
        for p in (
            "/readyz/",
            "//readyz",
            "/%72eadyz",
            "/livez",
            "/health",
            "/metrics",
            "/setup/status",
            "/api/v1/setup",
        )
    ]:
        with c.http(method, path, headers=headers) as r:
            need(
                r.status == 404 and r.getheader("X-P2A-Rejected") == "1",
                "edge probe matrix",
            )
    with c.http("GET", "/") as r:
        need(r.status == 200, "homepage")
    need(all(c.probe() == 200 for _ in range(20)), "probe stability")
    b.restart("caddy-b")
    wait(b.ready, 30)
    need(cert()["serial"] == info["serial"], "unexpected certificate reissue")
    return dict(info, validProbes=20, naturalRenewal="not observed")


def staging():
    # Validate ACME issuance from the on-disk public leaf. Never trust staging for business.
    result = ssh(
        "sudo -n find /srv/sub2api-2a/caddy/staging -name '"
        + FQDN
        + ".crt' -exec openssl x509 -noout -issuer -enddate -checkhost "
        + FQDN
        + " -in {} \\;"
    )
    need(
        "STAGING" in result.upper()
        and "does match" in result
        and "notAfter=" in result,
        "staging issuance not verified",
    )
    return {"stagingIssued": True, "publicTrust": False}


def prom(port, query):
    from urllib.parse import quote

    with c.http(
        "GET", "/api/v1/query?query=" + quote(query, safe=""), port=port
    ) as resp:
        need(resp.status == 200, "prometheus query")
        return json.load(resp)["data"]["result"]


def monitoring():
    with b.forward("svc/prometheus", 9090) as port:

        def up():
            rows = prom(port, "up")
            return {r["metric"]["job"] for r in rows if r["value"][1] == "1"} == {
                "prometheus",
                "alertmanager",
                "node",
                "sub2api",
                "kube-state-metrics",
            }

        wait(up, 90, 3)
        for _ in range(20):
            time.sleep(30)
            need(up(), "scrape gap")
    start = time.time()

    def seen(status):
        return any(
            x["id"] == RUN and x["ts"] >= start and x["status"] == status
            for x in b.ctl("state")["receipts"]
        )

    try:
        release.deploy("monitoring", alert=True)
        b.restart("prometheus")
        wait(lambda: seen("firing"), 180, 5)
    finally:
        release.deploy("monitoring")
        b.restart("prometheus")
    wait(lambda: seen("resolved"), 600, 5)
    return {"scrapeSeconds": 600, "alert": ["firing", "resolved"]}


def backup_gate():
    need(
        time.time() - latest("backup-pull")["verified"] < 1800
        and latest("backup-now")["sha256"] == latest("backup-pull")["sha256"],
        "recent verified backup required",
    )


def drain():
    from websockets.exceptions import ConnectionClosed

    backup_gate()
    times = {}
    for seconds in (20, 70, 0):
        info = b.seed("drain")
        m = secrets.token_hex(12)
        active = threading.Event()
        if seconds:
            b.ctl("set", id=m, mode="stream", seconds=seconds)

        def stream(seconds=seconds, info=info, m=m, active=active):
            if seconds:
                try:
                    return c.post(info, stream=seconds, marker=m, on_delta=active.set)
                except (Blocked, OSError):
                    if seconds <= 45:
                        raise
                    return "closed"
            with c.ws(info) as w:
                c.exchange(w)
                active.set()
                try:
                    w.recv(timeout=50)
                except ConnectionClosed as ex:
                    need(ex.rcvd and ex.rcvd.code == 1001, "wrong WS close")
                    return 1001
                raise Blocked("WS remained active")

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(stream)
            need(active.wait(15), "stream did not start")
            time.sleep(4 if seconds else 5)
            start = time.monotonic()
            kub("rollout", "restart", "deploy/app-b")
            outcome = future.result(timeout=45)
            times[str(seconds)] = time.monotonic() - start
            if seconds == 70:
                need(
                    outcome == "closed" and 25 <= times["70"] <= 45, "long drain timing"
                )
            if seconds == 20:
                wait(lambda info=info: b.ledger(info, "p2a")["valid"] == 1, 20)
                b.verify_ledger(b.ledger(info, "p2a"), [outcome["id"]])
            kub("rollout", "status", "deploy/app-b", "--timeout=180s", timeout=190)
            wait(b.ready, 30)
            if seconds == 0:
                with c.ws(info) as w:
                    c.exchange(w)
            need(
                len(b.ledger(info, "p2a")["logs"] or []) <= (1 if seconds else 2),
                "duplicate drain billing",
            )
    return times


def release_case(folder):
    backup_gate()
    old = release.history("app")[-1]["revision"]
    ids = lambda: (
        [get("sts", x)["metadata"]["uid"] for x in ("redis", "pg")]
        + [get("pvc", x)["metadata"]["uid"] for x in ("redis", "pg", "app")]
    )
    before = ids()
    stages = []
    # Import the verified V2 package while V1 continues to serve. Keep this
    # timing separate from the 180 s recovery deadline for every rollout.
    started = time.monotonic()
    with mutex("publish", True):
        guard()
        need(b.ready(), "V1 unavailable before staging")
        schema = release.schema()
        ref = release.transfer("app")
        package = max(
            (d for d in (E / "images").iterdir() if d.name.isdigit()),
            key=lambda d: int(d.name),
        )
        prepared = read(package / "package.json")
        need(
            prepared["ref"] == ref and release.remote_image(ref) == prepared["config"],
            "unverified staged app",
        )
        need(
            b.ready()
            and release.schema() == schema
            and release.history("app")[-1]["revision"] == old,
            "V1 changed during staging",
        )
        save(
            folder / "preparation.json",
            {
                "seconds": time.monotonic() - started,
                "package": str(package.relative_to(E)),
                "schema": schema,
                "ref": ref,
            },
        )
    backup_gate()

    def stage(**kwargs):
        start = time.monotonic()
        result = release.deploy("app", **kwargs)
        wait(b.ready, 30)
        elapsed = time.monotonic() - start
        stages.append(dict(result, recoverySeconds=elapsed))
        save(folder / ("stage-" + str(len(stages)) + ".json"), stages[-1])
        need(
            elapsed <= 180 and all(c.probe() == 200 for i in range(10)),
            "release probe deadline",
        )
        b.bill(1)
        return result

    new = stage(prepared=prepared)
    prior = stage(rollback=old)
    need(
        new["ref"] != prior["ref"] and new["imageID"] != prior["imageID"],
        "builds identical",
    )
    accepted = stage(rollback=new["revision"])
    need(
        accepted["ref"] == new["ref"] and accepted["imageID"] == new["imageID"],
        "restore release",
    )
    try:
        release.deploy("app", fail=True)
    except Blocked:
        failed = release.history("app")[-1]
        need(
            failed["status"] == "failed" and failed["revision"] > accepted["revision"],
            "no recorded failed deployment",
        )
        stage(rollback=accepted["revision"])
    else:
        raise Blocked("failed release accepted")
    need(before == ids(), "data recreated")
    b.reconcile()
    return {
        "previous": old,
        "new": new["revision"],
        "failed": failed["revision"],
        "final": release.history("app")[-1]["revision"],
        "totalSeconds": time.monotonic() - started,
        "stages": stages,
    }
