"""Isolated Postgres fixtures and single-attempt HTTP requests for the local lab.

Seed and response dictionaries are private inputs to assertions. Do not serialize
them into evidence: they contain temporary keys, tokens and response bodies.
"""
import http.client
import json
import re
import secrets
import time

from guard import PORTS, require


MODEL = "gpt-5.4-mini"


def sql(lab, query):
    # Send queries on stdin. Never expose fixture values in argv or diagnostics.
    return lab.dc("exec", "-T", "pg", "psql", "-U", "lab", "-d", "lab",
                  "-X", "-qAt", "-v", "ON_ERROR_STOP=1", data=query)


def seed(lab, case="smoke", user_limit=20, account_limit=20, *, websocket=False):
    """Two independent users, one fresh group and exactly one eligible account."""
    require(re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", case), "invalid fixture name")
    for limit in (user_limit, account_limit):
        require(type(limit) is int and 1 <= limit <= 10000, "invalid concurrency")
    label = f"lab-{case.lower()}-{secrets.token_hex(8)}"
    email, email2 = (f"{label}-{n}@lab.invalid" for n in (1, 2))
    key, key2, mock_key = ("sk-" + secrets.token_hex(24) for _ in range(3))
    extra = {}
    if websocket:
        extra.update(openai_apikey_responses_websockets_v2_enabled=True,
                     openai_apikey_responses_websockets_v2_mode="passthrough")

    # Only the per-run fixture admin's synthetic hash is reused, inside Postgres.
    # \gset retains returned IDs inside psql. All SQL substitutions below are
    # generated hex, restricted labels, checked integers or constant JSON.
    result = sql(lab, rf"""
BEGIN;
SET LOCAL statement_timeout = '5s';
INSERT INTO groups (name, platform, rate_multiplier, status, subscription_type)
VALUES ('{label}', 'openai', 1, 'active', 'standard') RETURNING id AS gid \gset
INSERT INTO accounts (name, platform, type, credentials, extra, concurrency, schedulable)
VALUES ('{label}', 'openai', 'apikey',
        jsonb_build_object('base_url','http://mock:9000','api_key','{mock_key}'),
        '{json.dumps(extra)}'::jsonb, {account_limit}, true) RETURNING id AS aid \gset
INSERT INTO account_groups (account_id, group_id) VALUES (:aid, :gid);
INSERT INTO scheduler_outbox (event_type, account_id, payload)
VALUES ('account_changed', :aid, jsonb_build_object('group_ids', jsonb_build_array(:gid)));
INSERT INTO users (email, password_hash, balance, concurrency, balance_notify_enabled)
SELECT '{email}', password_hash, 1000, {user_limit}, false
FROM users WHERE email='admin@lab.invalid' AND role='admin' AND deleted_at IS NULL
RETURNING id AS uid1 \gset
INSERT INTO users (email, password_hash, balance, concurrency, balance_notify_enabled)
SELECT '{email2}', password_hash, 1000, {user_limit}, false FROM users WHERE id=:uid1
RETURNING id AS uid2 \gset
INSERT INTO api_keys (user_id, key, name, group_id)
VALUES (:uid1, '{key}', '{label}-1', :gid) RETURNING id AS kid1 \gset
INSERT INTO api_keys (user_id, key, name, group_id)
VALUES (:uid2, '{key2}', '{label}-2', :gid) RETURNING id AS kid2 \gset
SELECT :uid1, :uid2, :aid, :gid, :kid1, :kid2;
COMMIT;
""")
    fields = ("user_id", "user2_id", "account_id", "group_id", "api_key_id", "api_key2_id")
    ids = result.split("|")
    require(len(ids) == len(fields) and all(i.isdecimal() and int(i) > 0 for i in ids),
            "invalid fixture identifiers")
    return dict(zip(fields, map(int, ids)), key=key, key2=key2, email=email, email2=email2)


def api(node, method, path, data=None, token=None, timeout=90):
    """No redirects, retries, ambient HTTP proxies or persistent connections."""
    require(node in PORTS and path.startswith("/") and not path.startswith("//"),
            "invalid lab endpoint")
    headers = {"Connection": "close"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    conn = http.client.HTTPConnection("127.0.0.1", PORTS[node], timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        instance = response.getheader("X-Lab-Instance", "") if node == "caddy" else node
        return dict(status=response.status, instance=instance, body=response.read().decode(),
                    client_id=response.getheader("X-Client-Request-ID", ""))
    finally:
        conn.close()


def request(lab, info, node, rid, stream=False, second=False, timeout=90):
    require(re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", rid), "invalid mock request ID")
    result = api(node, "POST", "/v1/responses",
                 {"model": MODEL, "input": [{"role": "user", "content": "labid_" + rid}],
                  "stream": stream, "store": False},
                 info["key2" if second else "key"], timeout)
    if result["status"] == 200 and not stream:
        payload = json.loads(result["body"])
        if not (payload.get("status") == "completed" and
                any(c.get("type") == "output_text" and c.get("text") == "ok"
                    for item in payload.get("output", []) for c in item.get("content", []))):
            raise RuntimeError("incomplete mock business response")
        # Separate CLI invocations perform smoke and acceptance. Each successful
        # billable POST appends just one small, validated correlation record.
        client_id = result["client_id"]
        require(re.fullmatch(r"[0-9a-f-]{36}", client_id), "missing client correlation ID")
        record = dict(id=rid, key_id=info["api_key2_id" if second else "api_key_id"],
                      request_id="client:" + client_id)
        with (lab.path / "posted.jsonl").open("a") as f:
            f.write(json.dumps(record) + "\n")
    return result


def settle(lab, destination, timeout):
    """Wait for exactly the successful fixture POSTs, including smoke and retries.

    Raw sockets (cancelled/partial streams), WebSockets and scheduled account
    probes do not use request(). Never infer successful billing from their
    mock entry counts. A07 and A09 have separate explicit ledger assertions.
    """
    source = lab.path / "posted.jsonl"
    require(source.is_file() and not source.is_symlink(), "missing posted request audit")
    rows = [json.loads(line) for line in source.read_text().splitlines()]
    pairs = [(r["key_id"], r["request_id"]) for r in rows]
    require(pairs and len(set(pairs)) == len(pairs) and all(
        type(key) is int and key > 0 and re.fullmatch(r"client:[a-f0-9-]{36}", rid)
        for key, rid in pairs), "invalid or duplicate request correlation")
    values = ",".join(f"({key},'{rid}')" for key, rid in pairs)
    query = f"""
        SET statement_timeout='2s';
        WITH expected(api_key_id, request_id) AS (VALUES {values}),
        claims AS (
             SELECT api_key_id, request_id FROM usage_billing_dedup
             UNION ALL SELECT api_key_id, request_id FROM usage_billing_dedup_archive
        )
        SELECT count(*) FROM expected e WHERE
          (SELECT count(*) FROM usage_logs l WHERE l.api_key_id=e.api_key_id
             AND l.request_id=e.request_id)=1 AND
          (SELECT count(*) FROM claims d WHERE d.api_key_id=e.api_key_id
             AND d.request_id=e.request_id)=1;
    """
    start = time.monotonic()
    while True:
        remaining = timeout - (time.monotonic() - start)
        require(remaining > 0, "asynchronous settlement did not converge")
        observed = int(lab.dc("exec", "-T", "pg", "psql", "-U", "lab", "-d", "lab",
                              "-X", "-qAt", "-v", "ON_ERROR_STOP=1", data=query, timeout=remaining))
        elapsed = time.monotonic() - start
        with destination.open("a") as f:
            f.write(json.dumps(dict(expected=len(pairs), settled=observed, seconds=elapsed)) + "\n")
        if observed == len(pairs) and elapsed <= timeout:
            return
        time.sleep(min(.2, max(0, timeout - elapsed)))
