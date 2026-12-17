"""Self-contained US2 helper, sent to python3 over an encrypted stdin stream."""

import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import time

# Existing production chain from the dual-node US2 peer template.
_CHAIN = ["inet", "sub2api_2a", "incoming"]
_HOST, _PEER = "10.88.0.2", "10.88.0.1"


def remove_rule(label):
    rules = subprocess.check_output(["nft", "-j", "-a", "list", "chain", *_CHAIN], timeout=8)
    for item in json.loads(rules)["nftables"]:
        rule = item.get("rule", {})
        if rule.get("comment") == label:
            subprocess.run(["nft", "delete", "rule", *_CHAIN, "handle", str(int(rule["handle"]))],
                           check=True, timeout=8)


def serve(folder, secret):
    root = Path(folder)
    archive = root / "app.tar"
    stop = root / "stop"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if (self.client_address[0] != _PEER or self.path != "/app.tar"
                    or not hmac.compare_digest(self.headers.get("X-Transfer-Token", ""), secret)):
                self.send_error(403)
                return
            with archive.open("rb") as stream:
                self.send_response(200)
                self.send_header("Content-Length", str(archive.stat().st_size))
                self.end_headers()
                shutil.copyfileobj(stream, self.wfile, length=1024 * 1024)
            self.server.complete = True

    def abort(*args):
        raise SystemExit(1)

    signal.signal(signal.SIGHUP, abort)
    signal.signal(signal.SIGTERM, abort)
    signal.signal(signal.SIGALRM, abort)
    signal.alarm(630)
    with HTTPServer((_HOST, 0), Handler, bind_and_activate=False) as server:
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"wg0\0")
        server.server_bind()
        server.server_activate()
        port = server.server_port
        server.timeout = 0.25
        server.complete = False
        try:
            subprocess.run(["nft", "insert", "rule", *_CHAIN, "iifname", "wg0", "ip", "saddr",
                            _PEER, "ip", "daddr", _HOST, "tcp", "dport", str(port), "accept",
                            "comment", '"' + root.name + '"'], check=True, timeout=8)
            (root / "port.tmp").write_text(str(port))
            (root / "port.tmp").replace(root / "port")
            deadline = time.monotonic() + 30
            while not server.complete and not stop.exists() and time.monotonic() < deadline:
                server.handle_request()
            if not server.complete and not stop.exists():
                raise TimeoutError
        finally:
            signal.alarm(0)
            remove_rule(root.name)
