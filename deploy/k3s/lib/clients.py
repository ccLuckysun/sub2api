"""Synthetic traffic only. Never reuse credentials outside the fixed lab endpoint."""

import contextlib
import json
import queue
import re
import secrets
import socket
import ssl
import time
from functools import lru_cache
from http import client as http_client

from core import FQDN, P, need, read, ssh
from websockets.sync.client import connect


@lru_cache(maxsize=2)
def server_dns(minute):
    # The Mac VPN synthesizes DNS answers. Resolve the fixed test name on US2.
    # This check never determines where credentials are sent: the peer is fixed.
    return set(
        ssh(
            "python3 -c 'import socket; print(*sorted(set(r[4][0] for r in socket.getaddrinfo(\""
            + FQDN
            + "\",443,type=socket.SOCK_STREAM))))'"
        ).split()
    )


_load_dns = None


@contextlib.contextmanager
def load_dns():
    """One DNS result for the traffic workers. Only the audit worker refreshes it."""
    global _load_dns
    need(_load_dns is None, "DNS validation already active")
    _load_dns = (0, None)
    try:
        yield
    finally:
        _load_dns = None


def refresh_load_dns():
    global _load_dns
    need(_load_dns is not None, "outside load window")
    start = time.monotonic()
    address = read(P / "target.json")["publicIP"]
    try:
        need(server_dns(("load", start)) == {address}, "unexpected test DNS address")
        need(time.monotonic() - start < 60, "stale test DNS")
    except BaseException:
        _load_dns = (0, None)
        raise
    _load_dns = (start + 60, address)
    return time.monotonic() - start


def pinned():
    t = read(P / "target.json")
    validated = _load_dns
    if validated is not None:
        expiry, address = validated
        need(
            time.monotonic() < expiry and address == t["publicIP"],
            "expired or changed test DNS",
        )
        return t["tunnel"]
    need(
        server_dns(int(time.monotonic() // 60)) == {t["publicIP"]},
        "unexpected test DNS address",
    )
    return t["tunnel"]


def test_address():
    tunnel = pinned()
    return (
        ("127.0.0.1", 18443)
        if read(P / "target.json").get("client") == "mac-netstack"
        else (tunnel, 443)
    )


class LoadConnections:
    """Exclusive HTTP/1.1 leases for one synthetic window, with no POST retries."""

    def __init__(self):
        self.idle = queue.LifoQueue()

    def take(self, addr):
        while True:
            try:
                peer, end, conn = self.idle.get_nowait()
            except queue.Empty:
                return None
            if peer == addr and time.monotonic() - end < 10 and conn.sock is not None:
                return conn
            conn.close()

    def put(self, addr, conn):
        self.idle.put((addr, time.monotonic(), conn))

    def close(self):
        while not self.idle.empty():
            self.idle.get_nowait()[2].close()


@contextlib.contextmanager
def http(
    method, path, payload=None, token=None, port=None, headers=(), timeout=60, pool=None
):
    reused = False
    if port:
        need(pool is None, "no reuse on local control ports")
        need(1024 <= port <= 65535, "invalid loopback port")
        conn = http_client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    else:
        addr = test_address()
        conn = pool.take(addr) if pool else None
        if conn is None:
            conn = http_client.HTTPSConnection(FQDN, timeout=timeout)
            conn._create_connection = lambda address, timeout, source_address: (
                socket.create_connection(addr, timeout)
            )
        else:
            reused = True
            conn.sock.settimeout(timeout)
    try:
        conn.putrequest(method, path)
        conn.putheader("Connection", "keep-alive" if pool else "close")
        if token:
            conn.putheader("Authorization", "Bearer " + token)
        for key, val in headers:
            conn.putheader(key, val)
        if payload is not None:
            if not isinstance(payload, bytes):
                payload = json.dumps(payload, separators=(",", ":")).encode()
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(payload)))
        conn.endheaders(payload)
        response = conn.getresponse()
        response.reused = reused
        yield response
        if (
            pool
            and response.isclosed()
            and not response.will_close
            and conn.sock is not None
        ):
            pool.put(addr, conn)
            conn = None
    finally:
        if conn is not None:
            conn.close()


def api(path, method="GET", data=None, token=None, port=None):
    with http(method, "/api/v1/" + path, data, token, port) as r:
        need(
            200 <= r.status < 300,
            "API " + method + " " + path.split("/")[0] + " status " + str(r.status),
        )
        return json.load(r)["data"]


def probe(port=None, path="/readyz"):
    headers = (
        [] if port else [("X-Probe-Token", read(P / "secret-edge.json")["PROBE_TOKEN"])]
    )
    with http("GET", path, port=port, headers=headers, timeout=4) as r:
        if r.status == 200:
            need(
                json.load(r)["status"] == ("ready" if path == "/readyz" else "ok"),
                "unexpected probe body",
            )
        return r.status


def body(marker, stream=False, size=0):
    data = {
        "model": "gpt-5.4-mini",
        "input": [{"role": "user", "content": "labid_" + marker + " "}],
        "stream": stream,
        "store": False,
    }
    raw = json.dumps(data, separators=(",", ":")).encode()
    if size:
        need(len(raw) <= size <= 64 * 1024 * 1024, "invalid payload size")
        raw = raw.replace(b' "}', b" " + b"x" * (size - len(raw)) + b'"}', 1)
        need(len(raw) == size, "payload size mismatch")
    return raw


def post(
    info,
    port=None,
    size=0,
    stream=0,
    marker=None,
    on_delta=None,
    pool=None,
    timeout=60,
    on_stream=None,
):
    marker = marker or secrets.token_hex(12)
    start = time.monotonic()
    with http(
        "POST",
        "/v1/responses",
        body(marker, bool(stream), size),
        info["key"],
        port,
        timeout=max(timeout, stream + 15),
        pool=pool,
    ) as r:
        need(r.status == 200, "business response " + str(r.status))
        rid = r.getheader("X-Client-Request-ID", "")
        need(re.fullmatch("[0-9a-f-]{36}", rid), "client ID")
        delta = []
        first = time.monotonic()
        if stream:
            completed = False
            offsets = []
            for line in r:
                if not line.startswith(b"data: ") or b"[DONE]" in line:
                    continue
                d = json.loads(line[6:])
                if d["type"] == "response.output_text.delta":
                    if not delta:
                        first = time.monotonic()
                        if on_delta:
                            on_delta()
                    delta.append(d["delta"])
                    offsets.append(round((time.monotonic() - start) * 1000, 2))
                if d["type"] == "response.completed":
                    completed = True
            ordered = delta == ["seq:" + str(i + 1) for i in range(stream)]
            span = time.monotonic() - first
            if on_stream:
                on_stream(
                    {
                        "marker": marker,
                        "id": "client:" + rid,
                        "expected": stream,
                        "received": len(delta),
                        "complete": completed,
                        "ordered": ordered,
                        "spanSeconds": span,
                        "deltaMs": offsets,
                    }
                )
            need(completed, "missing SSE completion")
            need(ordered, "incomplete or disordered SSE")
            need(span >= stream - 2, "SSE delivery span too short")
        else:
            data = json.load(r)
            need(
                data["status"] == "completed"
                and data["output"][0]["content"][0]["text"] == "ok",
                "mock response",
            )
    return {
        "marker": marker,
        "id": "client:" + rid,
        "key": info["api_key_id"],
        "first_ms": (first - start) * 1000,
        "reused": r.reused,
        "ms": (time.monotonic() - start) * 1000,
        "completed": time.monotonic(),
    }


def ws(info):
    sock = socket.create_connection(test_address(), timeout=10)
    headers = {"Authorization": "Bearer " + info["key"]} if info else {}
    return connect(
        "wss://" + FQDN + "/v1/responses",
        sock=sock,
        ssl=ssl.create_default_context(),
        server_hostname=FQDN,
        additional_headers=headers,
        proxy=None,
        open_timeout=10,
        close_timeout=5,
    )


def exchange(w):
    m = secrets.token_hex(12)
    w.send(json.dumps(dict(json.loads(body(m, True)), type="response.create")))
    for event in [
        "response.created",
        "response.output_text.delta",
        "response.completed",
    ]:
        data = json.loads(w.recv(timeout=15))
        need(data["type"] == event, "WSS sequence")
        if event == "response.created":
            rid = data["response"]["id"]
        if event == "response.completed":
            need(rid == data["response"]["id"], "WSS response ID")
    return {"marker": m, "id": rid}
