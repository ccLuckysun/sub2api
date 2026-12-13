"""Authenticated synthetic cases. Evidence excludes request/response bodies and keys."""

import base64
import collections
import contextlib
import gzip
import hmac
import json
import re
import secrets
import shlex
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import clients as c
from core import (
    KUBE,
    PHASE,
    RUN,
    Blocked,
    E,
    K,
    P,
    cluster,
    get,
    kub,
    latest,
    mutex,
    need,
    read,
    save,
    ssh,
    wait,
)
from websockets.exceptions import InvalidStatus

sys.path.insert(0, str(K.parent / "multi-instance"))
import fixtures


def sql(query, db="p2a"):
    if db != "p2a":
        from recovery import restore_name

        restore_name(db)
    return kub(
        "exec",
        "-i",
        "pg-0",
        "--",
        "psql",
        "-XqAt",
        "-U",
        "postgres",
        "-d",
        db,
        "-v",
        "ON_ERROR_STOP=1",
        data=query + "\n",
        timeout=180,
    )


class Database:
    def __init__(self, db):
        self.db = db

    def dc(self, *args, data, **kwargs):
        return sql(data, self.db)


def seed(case, db="p2a", limit=30):
    return fixtures.seed(Database(db), case, limit, limit, websocket=True)


def ctl(op, *, port=None, **kwargs):
    if port is not None:
        # Share mock's existing loopback control server. Ten concurrent
        # kubectl exec Python processes would exceed the fixture's 96 MiB.
        with c.http(
            "POST", "/", dict(op=op, **kwargs), port=port, timeout=12
        ) as response:
            need(response.status == 200, "fixture control status")
            result = json.load(response)
            need(result["ok"], "fixture rejected control or lost events")
            return result
    return json.loads(
        kub(
            "exec",
            "-i",
            "deploy/mock",
            "--",
            "python",
            "-B",
            "/test/mock.py",
            "ctl",
            data=json.dumps(dict(op=op, **kwargs)),
        )
    )


def audit(folder, port=None):
    state = ctl("state", port=port)
    events = state["events"]
    if events:
        with (folder / "upstream.jsonl").open("a") as log:
            for event in events:
                log.write(json.dumps(event) + "\n")
        ctl("ack", port=port, seq=events[-1]["seq"])
    return events


@contextlib.contextmanager
def forward(resource, remote):
    proc = subprocess.Popen(
        [*KUBE, "port-forward", "--address", "127.0.0.1", resource, ":" + str(remote)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        import select

        need(select.select([proc.stdout], [], [], 20)[0], "forward failed")
        match = re.search(r"127.0.0.1:(\d+)", proc.stdout.readline())
        need(match, "no forwarding port")
        # kubectl writes a status line on every new connection. Drain stdout
        # for the lifetime of the tunnel so long tests cannot fill its pipe.
        threading.Thread(target=proc.stdout.read, daemon=True).start()
        yield int(match[1])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


SNAPSHOT_DIGEST = """
import hashlib, json, sys
h = hashlib.sha256()
totals = []
for index, raw in enumerate(sys.stdin.buffer):
    row = raw.rstrip(b"\\n")
    if index < 3:
        totals.append(row.decode())
    if index:
        h.update(b"\\n")
    h.update(row)
print(json.dumps({"totals":totals,"sha256":h.hexdigest()}))
"""


def report_sql(query, db, *, summarize=False):
    # Keep the Kubernetes stream on the verified single node for large
    # reports. All writes keep their original path and are never replayed.
    if db != "p2a":
        from recovery import restore_name

        restore_name(db)
    pipeline = (
        "sudo -n /usr/local/bin/k3s kubectl -n sub2api-2a exec -i pg-0 -- "
        "env PGOPTIONS='-c default_transaction_read_only=on' "
        "psql -XqAt -U postgres -d " + db + " -v ON_ERROR_STOP=1"
    )
    if summarize:
        pipeline += " | python3 -c " + shlex.quote(SNAPSHOT_DIGEST)
    pipeline += " | gzip -1c"
    compressed = ssh(
        "bash -o pipefail -c " + shlex.quote(pipeline),
        data=(query + "\n").encode(),
        binary=True,
        timeout=180,
    )
    return gzip.decompress(compressed).decode().strip()


def snapshot(db="p2a"):
    # All logical hashes computed inside one repeatable-read transaction.
    result = report_sql(
        """BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
    SELECT 'totals',count(*),coalesce(sum(balance),0) FROM users;
    SELECT 'billed',count(*),coalesce(sum(actual_cost),0) FROM usage_logs;
    WITH claims AS (SELECT api_key_id,request_id FROM usage_billing_dedup UNION ALL SELECT api_key_id,request_id FROM usage_billing_dedup_archive),
    c AS (SELECT api_key_id,request_id,count(*) n FROM claims GROUP BY 1,2),
    l AS (SELECT api_key_id,request_id,count(*) n FROM usage_logs GROUP BY 1,2)
    SELECT 'differences',count(*) FROM c FULL JOIN l USING(api_key_id,request_id) WHERE coalesce(c.n,0)<>1 OR coalesce(l.n,0)<>1;
    SELECT 'user',id,balance FROM users ORDER BY id;
    SELECT 'log',api_key_id,request_id,user_id,account_id,input_tokens,output_tokens,actual_cost FROM usage_logs ORDER BY 2,3;
    SELECT 'claim',api_key_id,request_id,request_fingerprint FROM
    (SELECT api_key_id,request_id,request_fingerprint FROM usage_billing_dedup UNION ALL SELECT api_key_id,request_id,request_fingerprint FROM usage_billing_dedup_archive) all_claims ORDER BY 2,3,4;
    SELECT 'schema',filename,checksum FROM schema_migrations ORDER BY filename;
    COMMIT;""",
        db,
        summarize=True,
    )
    snapshot_data = json.loads(result)
    rows = snapshot_data["totals"]
    need(
        len(rows) == 3
        and rows[0].startswith("totals|")
        and rows[1].startswith("billed|")
        and rows[2] == "differences|0"
        and re.fullmatch("[a-f0-9]{64}", snapshot_data["sha256"]),
        "billing discrepancy",
    )
    return snapshot_data


def ledger(info, db):
    key = info["api_key_id"]
    uid = info["user_id"]
    return json.loads(
        report_sql(
            f"""WITH l AS (SELECT * FROM usage_logs WHERE api_key_id={key}),
      c AS (SELECT request_id,request_fingerprint FROM usage_billing_dedup WHERE api_key_id={key}
      UNION ALL SELECT request_id,request_fingerprint FROM usage_billing_dedup_archive WHERE api_key_id={key})
      SELECT json_build_object('balance',balance::text,'logs',(SELECT json_agg(request_id ORDER BY request_id) FROM l),
      'claims',(SELECT json_agg(request_id ORDER BY request_id) FROM c),
      'unique',(SELECT count(DISTINCT request_id) FROM c WHERE request_fingerprint ~ '^[0-9a-f]{{64}}$'),
      'clientFingerprints',(SELECT count(DISTINCT request_fingerprint) FROM c WHERE request_id LIKE 'client:%'),
      'valid',(SELECT count(*) FROM l WHERE user_id={uid} AND account_id={info["account_id"]}
      AND input_tokens=1000 AND output_tokens=100 AND rate_multiplier=1 AND total_cost=0.0012 AND actual_cost=0.0012))
      FROM users WHERE id={uid}""",
            db,
        )
    )


def verify_ledger(rows, ids):
    n = len(ids)
    # Billing claims use (request_id, api_key_id). WS turns with equal usage
    # can share a fingerprint. Keep the additional client payload check.
    need(
        n
        and n == len(set(ids)) == rows["valid"] == rows["unique"]
        and sum(i.startswith("client:") for i in ids) == rows["clientFingerprints"]
        and sorted(ids) == rows["claims"] == rows["logs"]
        and Decimal(rows["balance"]) == 1000 - Decimal("0.0012") * n,
        "missing, duplicate or incorrect bill",
    )
    return True


def bill(n, port=None, db="p2a"):
    info = seed("billing", db)
    with ThreadPoolExecutor(max_workers=n) as pool:
        posts = list(pool.map(lambda _: c.post(info, port), range(n)))
    ids = [p["id"] for p in posts]
    start = min(p["completed"] for p in posts)

    def settled():
        row = ledger(info, db)
        if len(row["logs"] or []) < n or len(row["claims"] or []) < n:
            return False
        verify_ledger(row, ids)
        return row

    row = wait(settled, 20 - (time.monotonic() - start), 0.3)
    elapsed = time.monotonic() - start
    events = ctl("state")["events"]
    for kind in ("entered", "ended"):
        counter = collections.Counter(e["id"] for e in events if e["event"] == kind)
        need(
            all(counter[p["marker"]] == 1 for p in posts),
            "physical request count mismatch",
        )
    return {
        "count": n,
        "balance": row["balance"],
        "seconds": elapsed,
        "ids": ids,
        "key": info["api_key_id"],
        "uid": info["user_id"],
        "account": info["account_id"],
        "markers": [p["marker"] for p in posts],
    }


def reconcile(compare=False):
    result = snapshot()
    if (E / "billing").exists():
        b = latest("billing")
        info = {"api_key_id": b["key"], "user_id": b["uid"], "account_id": b["account"]}
        verify_ledger(ledger(info, "p2a"), b["ids"])
        if compare:
            db = latest("restore")["database"]
            need(snapshot(db) == result, "restored data drift")
            verify_ledger(ledger(info, db), b["ids"])
    else:
        raise Blocked("T02 evidence required")
    return result


def totp(secret):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    h = hmac.digest(key, struct.pack(">Q", int(time.time()) // 30), "sha1")
    offset = h[-1] & 15
    return (
        f"{(int.from_bytes(h[offset : offset + 4], 'big') & 0x7FFFFFFF) % 1000000:06d}"
    )


def login(info, port=None):
    password = read(P / "secret-admin.json")["ADMIN_PASSWORD"]
    data = c.api(
        "auth/login", "POST", {"email": info["email"], "password": password}, port=port
    )
    if "totp" in info:
        need(data.get("requires_2fa"), "2FA challenge absent")
        data = c.api(
            "auth/login/2fa",
            "POST",
            {"temp_token": data["temp_token"], "totp_code": totp(info["totp"])},
            port=port,
        )
    return data["access_token"]


def restart(name):
    kub("rollout", "restart", "deploy/" + name)
    kub("rollout", "status", "deploy/" + name, "--timeout=180s", timeout=200)


def identity_case():
    info = seed("identity")
    sql(
        "INSERT INTO settings(key,value) VALUES ('totp_enabled','true') ON CONFLICT(key) DO UPDATE SET value=excluded.value;"
    )
    token = login(info)
    name = "p2a-" + secrets.token_hex(6)
    c.api("user", "PUT", {"username": name}, token)
    setup = c.api(
        "user/totp/setup",
        "POST",
        {"password": read(P / "secret-admin.json")["ADMIN_PASSWORD"]},
        token,
    )
    info["totp"] = setup["secret"]
    c.api(
        "user/totp/enable",
        "POST",
        {"totp_code": totp(info["totp"]), "setup_token": setup["setup_token"]},
        token,
    )
    save(P / ("identity-" + RUN + ".json"), info, True)
    restart("app-b")
    wait(ready, 30)
    need(c.api("user/profile", token=token)["username"] == name, "profile/JWT drift")
    time.sleep(31 - time.time() % 30)
    token = login(info)
    c.post(info)
    c.api("keys/" + str(info["api_key_id"]), "DELETE", token=token)
    start = time.monotonic()

    def rejected():
        with c.http(
            "POST", "/v1/responses", c.body(secrets.token_hex(12)), info["key"]
        ) as r:
            need(r.status in (200, 401, 403), "unexpected revoke response")
            return r.status in (401, 403)

    wait(rejected, 18)
    revoked = time.monotonic() - start
    need(all(rejected() for _ in range(3)), "revoked key accepted")
    c.post(seed("fresh"))
    return {
        "revocationSeconds": revoked,
        "totp": True,
        "profile": True,
    }


def ready():
    try:
        if c.probe() != 200:
            return False
        # The dedicated probe bypasses the business upstream's health cache.
        # Wait on a read-only route before issuing any non-repeatable request.
        with c.http("GET", "/api/v1/user/profile", timeout=4) as r:
            return r.status == 401
    except (OSError, TimeoutError):
        return False


def streams():
    info = seed("stream")
    m = secrets.token_hex(12)
    ctl("set", id=m, mode="stream", seconds=20)
    post = c.post(info, stream=20, marker=m)
    wait(lambda: ledger(info, "p2a")["valid"] == 1, 20)
    verify_ledger(ledger(info, "p2a"), [post["id"]])
    with c.ws(info) as w:
        c.exchange(w)
    try:
        with c.ws(None):
            raise Blocked("unauthenticated WSS")
    except InvalidStatus as err:
        need(err.response.status_code in (401, 403), "unexpected denial")
    return {"sse": post, "ws": 101, "unauthenticated": "denied"}


def smoke():
    with forward("deploy/app-b", 8080) as port:
        need(c.probe(port) == 200 and c.probe(port, "/livez") == 200, "probe failure")
        with c.http("GET", "/setup/status", port=port) as r:
            need(json.load(r)["data"]["needs_setup"] is False, "setup still active")
        login({"email": "admin@lab.invalid"}, port)
        internal = not (E / "edge").exists()
        return bill(1, port if internal else None)


def fault(dep, folder):
    need(dep in ("pg", "redis"), "one dependency required")
    need(
        time.time() - latest("backup-pull")["verified"] < 1800,
        "fresh decrypted snapshot required",
    )
    need(ready(), "baseline not ready")
    for name in ("pg", "redis"):
        sts = get("sts", name)
        need(
            sts["spec"]["replicas"] == sts["status"]["readyReplicas"] == 1
            and sts["metadata"]["labels"].items() >= PHASE.items(),
            "dependency not owned/ready",
        )
    pod = get("pods", "-l", "instance=b")["items"][0]
    unit = "p2a-resume-" + dep + "-" + str(int(time.time()))
    timeline = {}
    with mutex("fault", True), forward("pod/" + pod["metadata"]["name"], 8080) as port:
        need(c.probe(port) == 200, "pod unavailable")
        ssh(
            "sudo -n systemd-run --unit="
            + unit
            + " --on-active=90s /usr/local/bin/k3s kubectl -n sub2api-2a scale sts/"
            + dep
            + " --replicas=1"
        )
        marker = P / "fault.active"
        save(marker, {"unit": unit, "dep": dep})
        start = time.monotonic()
        try:
            kub("scale", "sts/" + dep, "--replicas=0")
            timeline["injected"] = time.monotonic() - start
            kub(
                "wait", "--for=delete", "pod/" + dep + "-0", "--timeout=60s", timeout=65
            )
            timeline["absent"] = time.monotonic() - start
            wait(lambda: c.probe(port) == 503, 5, 0.2)
            timeline["notReady"] = time.monotonic() - start
            need(
                c.probe(port, "/livez") == 200 and c.probe() in (502, 503),
                "false health",
            )
        finally:
            cluster(read(P / "target.json"))
            kub("scale", "sts/" + dep, "--replicas=1")
            kub("rollout", "status", "sts/" + dep, "--timeout=180s", timeout=190)
            timeline["available"] = time.monotonic() - start
            wait(lambda: c.probe(port) == 200, 10, 0.25)
            timeline["ready"] = time.monotonic() - start
            save(folder / "timeline.json", timeline)
            ssh("sudo -n systemctl stop " + unit + ".timer")
            marker.unlink()
        before = pod["status"]["containerStatuses"][0]
        after = get("pod", pod["metadata"]["name"])["status"]["containerStatuses"][0]
        need(
            before["containerID"] == after["containerID"]
            and before["restartCount"] == after["restartCount"],
            "B restarted",
        )
    wait(ready, 20)
    return {"timeline": timeline, "bill": bill(1)}
