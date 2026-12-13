"""Executed only within the offline fixture's shared loopback namespace."""

import http.client
import json
import sys
import time

import wscheck


class Trace:
    def note(self, *args, **kwargs):
        pass


def exercise(key, marker):
    trace = Trace()
    wscheck.PORTS["b"] = 8080
    with wscheck._handshake(trace, "b", None, 401):
        pass
    with wscheck._handshake(trace, "b", key, 101) as ws:
        wscheck._exchange(trace, ws, "b", "ws-" + marker)
        wscheck._send(ws[0], 8, (1000).to_bytes(2, "big"))
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=30)
    data = {
        "model": "gpt-5.4-mini",
        "input": [{"role": "user", "content": "labid_" + marker}],
        "stream": True,
        "store": False,
    }
    start = time.monotonic()
    conn.request(
        "POST",
        "/v1/responses",
        json.dumps(data),
        {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    r = conn.getresponse()
    if r.status != 200:
        raise ValueError()
    events = []
    completed = False
    for line in r:
        if not line.startswith(b"data: ") or b"[DONE]" in line:
            continue
        item = json.loads(line[6:])
        if item["type"] == "response.output_text.delta":
            if not events:
                first = time.monotonic()
            events.append(item["delta"])
        if item["type"] == "response.completed":
            completed = True
    if (
        not completed
        or events != [f"seq:{i + 1}" for i in range(20)]
        or time.monotonic() - first < 17
    ):
        raise ValueError()
    print(
        json.dumps(
            {
                "deltas": len(events),
                "firstMs": (first - start) * 1000,
                "ws": 101,
                "unauthenticated": 401,
            }
        )
    )


if __name__ == "__main__":
    exercise(**json.load(sys.stdin))
