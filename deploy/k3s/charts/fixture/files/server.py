"""Phase 1 protocol, with bounded evidence batches and large synthetic padding."""

import json
import re
import threading
from collections import deque

import mock  # noqa: UP026 - the bundled Phase 1 server


class Batch(mock.Recorder):
    def __init__(self):
        super().__init__()
        self.lock = threading.RLock()
        self.events = deque(maxlen=4096)
        self.receipts = deque(maxlen=256)
        self.lost = False
        self.seq = 0

    def record(self, meta, event):
        with self.lock:
            if len(self.events) == self.events.maxlen:
                self.lost = True
            self.seq += 1
            meta = dict(meta, seq=self.seq)
            if event != "entered":
                self.rules.pop(meta["id"], None)
            return super().record(meta, event)

    def control(self, command):
        if command["op"] in ("state", "ack"):
            with self.lock:
                if command["op"] == "ack":
                    while self.events and self.events[0]["seq"] <= command["seq"]:
                        self.events.popleft()
                return {
                    "ok": not self.lost,
                    "events": list(self.events),
                    "active": self.active,
                    "receipts": list(self.receipts),
                }
        result = super().control(command)
        return {"ok": result["ok"]}


class Handler(mock.Handler):
    def body(self):
        size = int(self.headers.get("Content-Length", 0))
        if size <= mock.MAX_BODY or self.server.server_address == mock.CONTROL:
            return super().body()
        if size > 64 * 1024 * 1024 or self.headers.get("Transfer-Encoding"):
            raise ValueError()
        # Only synthetic bodies with a marker near the beginning are allowed.
        prefix = self.rfile.read(65536)
        marker = re.search(rb"labid_([a-zA-Z0-9_-]{1,100})", prefix)
        if not marker:
            raise ValueError()
        left = size - len(prefix)
        while left:
            chunk = self.rfile.read(min(65536, left))
            if not chunk:
                raise EOFError()
            left -= len(chunk)
        return mock.encode({"input": marker[0].decode(), "stream": False})

    def do_POST(self):
        if re.fullmatch("/receive/[a-zA-Z0-9_-]{1,100}", self.path):
            data = json.loads(self.body())
            with mock.audit.lock:
                mock.audit.receipts.append(
                    {
                        "id": self.path.split("/")[-1],
                        "status": data.get("status"),
                        "ts": mock.time.time(),
                    }
                )
            return self.reply({"ok": True})
        super().do_POST()


if __name__ == "__main__":
    mock.audit = Batch()
    with mock.ThreadingHTTPServer(mock.CONTROL, Handler) as control:
        threading.Thread(target=control.serve_forever, daemon=True).start()
        with mock.ThreadingHTTPServer(("0.0.0.0", 9000), Handler) as server:
            server.serve_forever()
