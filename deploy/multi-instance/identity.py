"""A02: cross-process login, revoked-key enforcement and a real TOTP round trip."""
import base64
import hashlib
import hmac
import json
import struct
import time

import fixtures
from guard import require


# Healthy Redis and no in-flight lookups. Verify mandatory L2 eviction, then
# allow for a lost pub/sub delivery: max L1 = 15s * (1 + .10), +1.5s to poll.
K = 18


def _totp(secret):
    raw = base64.b32decode(secret + "=" * (-len(secret) % 8))
    counter = struct.pack(">Q", int(time.time()) // 30)
    digest = hmac.digest(raw, counter, "sha1")
    i = digest[-1] & 15
    truncated = int.from_bytes(digest[i:i + 4], "big") & 0x7fffffff
    return f"{truncated % 1000000:06d}"


def _check(ok, reason):
    if not ok:
        raise RuntimeError("A02: " + reason)


def a02(lab, case_dir):
    info = fixtures.seed(lab, "a02")
    password = lab.values()["ADMIN_PASSWORD"]
    trace = case_dir / "identity.jsonl"
    start = time.monotonic()

    def note(event, **fields):
        with trace.open("a") as f:
            f.write(json.dumps(dict(event=event, ms=round((time.monotonic() - start) * 1000),
                                    **fields)) + "\n")

    def panel(node, path, data=None, token=None, method="POST"):
        r = fixtures.api(node, method, "/api/v1/" + path, data, token, timeout=5)
        note("panel", node=node, path=path, status=r["status"])
        _check(r["status"] == 200, f"{path} on {node} returned {r['status']}")
        payload = json.loads(r["body"])
        _check(payload.get("code") == 0, "panel rejected " + path)
        return payload["data"]

    def login(node, suffix=""):
        return panel(node, "auth/login", {"email": info["email" + suffix], "password": password})

    def verify(target, session, user_id):
        token = session["access_token"]
        _check(session["user"]["id"] == user_id and bool(token), "unexpected login identity")
        me = panel(target, "auth/me", token=token, method="GET")
        _check(me["id"] == user_id, "session resolved to a different user")
        return token

    def business(node, label, control=False, timeout=5):
        rid = f"a02-{label}-{node}"
        r = fixtures.request(lab, info, node, rid, second=control, timeout=timeout)
        note("gateway", node=node, id=rid, status=r["status"], control=control)
        if r["status"] == 401:
            _check(json.loads(r["body"]).get("code") == "INVALID_API_KEY",
                   "rejection did not identify a revoked key")
        else:
            _check(r["status"] == 200, "unexpected gateway response")
        return r["status"]

    note("start", run=lab.id, clock="monotonic_ms", K=K, l1_seconds=15, jitter_percent=10, l2_seconds=300)
    token = verify("b", login("a"), info["user_id"])
    verify("a", login("b", "2"), info["user2_id"])
    jwt = {"a_to_b": info["user_id"], "b_to_a": info["user2_id"]}

    for node in ("a", "b"):
        _check(business(node, "warm") == 200, "primary key was not active")
        _check(business(node, "control", True) == 200, "control was not active")
    fixtures.settle(lab, case_dir/"settle-before-revocation.jsonl", 20)
    cache_key = "apikey:auth:" + hashlib.sha256(info["key"].encode()).hexdigest()
    ttl_before = int(lab.redis("PTTL", cache_key))
    _check(ttl_before > 0, "positive Redis cache not populated")
    panel("b", f"keys/{info['api_key_id']}", token=token, method="DELETE")
    revoked = time.monotonic()
    ttl_after = int(lab.redis("PTTL", cache_key))
    note("revoked", node="b", before_ms=ttl_before, after_ms=ttl_after)
    _check(ttl_after == -2, "L2 eviction failed after deletion")
    rejected = {}
    attempt = 0
    while len(rejected) < 2:
        for node in ("a", "b"):
            if node in rejected:
                continue
            left = K - (time.monotonic() - revoked)
            _check(left > 0, f"{node} did not reject within K")
            status = business(node, f"poll-{attempt}", timeout=min(5, left))
            elapsed = time.monotonic() - revoked
            _check(elapsed <= K, f"{node} response exceeded K")
            if status == 401:
                rejected[node] = round(elapsed * 1000, 3)
        if len(rejected) < 2:
            time.sleep(.2)
        attempt += 1
    controls = {}
    for node in ("a", "b"):
        controls[node] = business(node, "active", True)
        _check(controls[node] == 200, "valid control rejected")
        _check(business(node, "confirm") == 401, "revoked key became usable again")
    revocation = dict(K=K, revoked_via="b", l2_before_ms=ttl_before, l2_after_ms=ttl_after,
                      rejected_ms=rejected, control_status=controls, confirmed_status=401)

    # Enable 2FA for this isolated fixture only. Use real setup and verification
    # endpoints. B encrypts the secret and A must decrypt it after a login on B.
    previous = fixtures.sql(lab, "SELECT value FROM settings WHERE key='totp_enabled';")
    require(previous in ("", "true", "false"), "unexpected TOTP setting in isolated lab")
    fixtures.sql(lab, """INSERT INTO settings (key,value) VALUES ('totp_enabled','true')
                        ON CONFLICT (key) DO UPDATE SET value='true', updated_at=NOW();""")
    try:
        setup = panel("a", "user/totp/setup", {"password": password}, token)
        enabled = panel("b", "user/totp/enable",
                        {"setup_token": setup["setup_token"], "totp_code": _totp(setup["secret"])}, token)
        _check(enabled["success"] is True, "TOTP enrollment failed")
        challenge = login("b")
        _check(challenge.get("requires_2fa") is True and not challenge.get("access_token"),
               "login bypassed TOTP")
        completed = panel("a", "auth/login/2fa",
                          {"temp_token": challenge["temp_token"], "totp_code": _totp(setup["secret"])})
        verify("b", completed, info["user_id"])
        totp = dict(setup="a", encrypted_by="b", challenge="b", verified_by="a",
                    session_checked_on="b", user_id=info["user_id"])
    finally:
        if previous:
            fixtures.sql(lab, f"UPDATE settings SET value='{previous}', updated_at=NOW() WHERE key='totp_enabled';")
        else:
            fixtures.sql(lab, "DELETE FROM settings WHERE key='totp_enabled';")
    return dict(jwt=jwt, revocation=revocation, totp=totp)
