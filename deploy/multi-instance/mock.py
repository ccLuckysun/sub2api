"""Isolated OpenAI fixture. Evidence contains request markers and timing only."""
import base64
import hashlib
import http.client
import json
import re
import secrets
import select
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONTROL = ('127.0.0.1', 9001)
MAX_BODY = 2**20
ID = r'[a-zA-Z0-9_-]{1,100}'
USAGE = dict(input_tokens=1000, output_tokens=100, total_tokens=1100)
CHAT_USAGE = dict(prompt_tokens=1000, completion_tokens=100, total_tokens=1100)


def encode(data):
    return json.dumps(data, separators=(',', ':')).encode()


class Recorder:
    """Count each physical attempt. Never deduplicate repeated IDs or receivers."""
    def __init__(self):
        self.lock = threading.Lock()
        self.rules = {}
        self.events = []
        self.receipts = []
        self.peers = {}
        self.active = self.peak = 0

    def control(self, command):
        with self.lock:
            op = command['op']
            if op == 'peer':
                # Set only by the local control socket after an owned app starts.
                # Never resolve a stopped peer while serving the surviving app.
                address, instance = command['address'], command['instance']
                if instance not in ('a', 'b') or not re.fullmatch(r'[0-9.]+', address):
                    raise ValueError()
                self.peers = {k:v for k,v in self.peers.items() if v != instance}
                self.peers[address] = instance
            elif op == 'reset':
                if self.active:
                    return dict(ok=False, reason='requests in flight')
                self.peak = 0
                self.events.clear()
                self.receipts.clear()
                self.rules.clear()
            elif op in ('set', 'release'):
                key = command['id']
                if not re.fullmatch(ID, key):
                    raise ValueError()
                if op == 'release':
                    self.rules[key][2].set()
                else:
                    mode, seconds = command['mode'], command.get('seconds', 20)
                    if mode not in ('normal', 'hold', 'stream') or not 1 <= seconds <= 300:
                        raise ValueError()
                    if key in self.rules and not self.rules[key][2].is_set():
                        raise ValueError()
                    barrier = threading.Event()
                    if mode != 'hold':
                        barrier.set()
                    self.rules[key] = (mode, int(seconds), barrier)
            elif op != 'state':
                raise ValueError()
            return dict(ok=True, ts=time.time(), active=self.active, peak=self.peak,
                        events=self.events.copy(), receipts=self.receipts.copy())

    def record(self, meta, event):
        with self.lock:
            self.active += 1 if event == 'entered' else -1
            self.peak = max(self.peak, self.active)
            self.events.append(dict(**meta, event=event, ts=time.time(), active=self.active))
            return self.rules.get(meta['id'], ('normal', 1, None))


audit = Recorder()


def source(address):
    # Match the upstream TCP peer against the current internal Docker addresses.
    # No client-supplied routing header participates in the audit.
    with audit.lock:
        return audit.peers.get(address, 'unknown')


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 310

    def log_message(self, *args):
        pass

    def reply(self, data, status=200):
        content = encode(data)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(content)
        self.close_connection = True

    def body(self):
        if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            raw = bytearray()
            while True:
                size = int(self.rfile.readline(64).split(b';')[0], 16)
                if not 0 <= size <= MAX_BODY - len(raw):
                    raise ValueError()
                if not size:
                    self.rfile.readline(1024)
                    return bytes(raw)
                raw += self.rfile.read(size)
                if self.rfile.read(2) != b'\r\n':
                    raise ValueError()
        size = int(self.headers.get('Content-Length', '0'))
        if not 0 <= size <= MAX_BODY:
            raise ValueError()
        return self.rfile.read(size)

    def do_POST(self):
        self.close_connection = True
        path = self.path.partition('?')[0].rstrip('/')
        try:
            if self.server.server_address == CONTROL:
                return self.reply(audit.control(json.loads(self.body())))
            receiver = re.fullmatch('/receive/(' + ID + ')', path)
            if receiver:
                self.body()
                instance = source(self.client_address[0])
                with audit.lock:
                    audit.receipts.append(dict(id=receiver[1], ts=time.time(), instance=instance))
                return self.reply(dict(ok=True, code=0))
            if not path.endswith(('/responses', '/chat/completions')):
                # In particular, use Sub2API's bundled pricing fallback.
                return self.reply({}, 404)
            if self.command == 'GET' and self.headers.get('Upgrade', '').lower() == 'websocket':
                self.websocket()
            elif self.command == 'POST':
                self.generate(self.body(), chat=path.endswith('/chat/completions'))
            else:
                self.reply({}, 405)
        except (KeyError, TypeError, ValueError):
            self.reply(dict(ok=False), 400)
        except (OSError, EOFError):
            pass

    do_GET = do_POST

    def wait_until(self, deadline, barrier=None):
        while True:
            if barrier is not None and barrier.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if barrier is not None:
                    raise TimeoutError()
                return
            # Detect loss of the upstream socket even while no data is sent.
            if select.select([self.connection], [], [], min(remaining, .05))[0]:
                if not self.connection.recv(1, socket.MSG_PEEK):
                    raise EOFError()
                time.sleep(min(remaining, .05))

    def generate(self, raw, chat=False, ws=False):
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError()
        stream = ws or body.get('stream', False)
        marker = re.search(r'labid_(' + ID + r')(?![a-zA-Z0-9_-])', raw.decode())
        uid = secrets.token_hex(12)
        meta = dict(id=marker[1] if marker else 'unmarked-' + uid, attempt=uid,
                    transport='ws' if ws else 'sse' if stream else 'http',
                    instance=source(self.client_address[0]))
        mode, seconds, barrier = audit.record(meta, 'entered')
        outcome = 'cancelled'
        try:
            if mode == 'hold':
                self.wait_until(time.monotonic() + 300, barrier)
            info = dict(id=('chatcmpl-' if chat else 'resp_') + uid,
                        model=body.get('model', 'gpt-5.4-mini'))
            if not ws:
                self.send_response(200)
                self.send_header('X-Request-Id', 'req_' + uid)
                self.send_header('Content-Type', 'text/event-stream' if stream else 'application/json')
                self.send_header('Connection', 'close')
                self.end_headers()
            if stream:
                self.stream(info, seconds if mode == 'stream' else 0, chat, ws)
            elif chat:
                self.wfile.write(encode(dict(**info, object='chat.completion', usage=CHAT_USAGE,
                    choices=[dict(index=0, message=dict(role='assistant', content='ok'), finish_reason='stop')])))
            else:
                self.wfile.write(encode(self.completed(info, 'ok')))
            outcome = 'ended'
        finally:
            audit.record(meta, outcome)

    @staticmethod
    def completed(info, text):
        msg = dict(type='message', id='msg_' + info['id'], role='assistant', status='completed',
                   content=[dict(type='output_text', text=text, annotations=[])])
        return dict(**info, object='response', status='completed', output=[msg], usage=USAGE)

    def stream(self, info, seconds, chat, ws):
        def send(data, last=False):
            if ws:
                self.send_frame(1, encode(data))
            else:
                prefix = b'' if chat else b'event: ' + data['type'].encode() + b'\n'
                suffix = b'data: [DONE]\n\n' if last else b''
                self.wfile.write(prefix + b'data: ' + encode(data) + b'\n\n' + suffix)

        start = time.monotonic()
        if not chat:
            send(dict(type='response.created', sequence_number=0,
                      response=dict(**info, object='response', status='in_progress', output=[])))
        tokens = []
        for n in range(1, (seconds or 1) + 1):
            if seconds:
                self.wait_until(start + n)
            delta = f'seq:{n}'
            tokens.append(delta)
            if chat:
                send(dict(**info, object='chat.completion.chunk', sequence_number=n,
                          choices=[dict(index=0, delta=dict(content=delta), finish_reason=None)]))
            else:
                send(dict(type='response.output_text.delta', sequence_number=n, delta=delta,
                          item_id='msg_' + info['id'], output_index=0, content_index=0))
        if chat:
            send(dict(**info, object='chat.completion.chunk', usage=CHAT_USAGE,
                      choices=[dict(index=0, delta={}, finish_reason='stop')]), last=True)
        else:
            send(dict(type='response.completed', sequence_number=len(tokens) + 1,
                      response=self.completed(info, ''.join(tokens))), last=True)

    def send_frame(self, opcode, payload):
        length = len(payload)
        header = bytes([0x80 | opcode])
        header += bytes([length]) if length < 126 else struct.pack('!BH', 126, length)
        self.wfile.write(header + payload)

    def websocket(self):
        key = self.headers['Sec-WebSocket-Key']
        if not key or self.headers.get('Sec-WebSocket-Version') != '13':
            return self.reply({}, 400)
        digest = hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()
        self.send_response(101)
        self.send_header('Upgrade', 'websocket')
        self.send_header('Connection', 'Upgrade')
        self.send_header('Sec-WebSocket-Accept', base64.b64encode(digest).decode())
        self.end_headers()
        message = bytearray()
        while True:
            pair = self.rfile.read(2)
            if len(pair) < 2:
                return
            flags, size = pair
            opcode, length = flags & 15, size & 127
            if length in (126, 127):
                length = int.from_bytes(self.rfile.read(2 if length == 126 else 8), 'big')
            if not size & 128 or length > MAX_BODY - len(message) or (opcode >= 8 and length > 125):
                return self.send_frame(8, struct.pack('!H', 1002))
            mask, data = self.rfile.read(4), self.rfile.read(length)
            if len(mask) != 4 or len(data) != length:
                return
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 8:
                return self.send_frame(8, payload)
            if opcode == 9:
                self.send_frame(10, payload)
            if opcode in (0, 1, 2):
                message += payload
                if flags & 128:
                    self.generate(bytes(message), ws=True)
                    message.clear()


if __name__ == '__main__':
    if sys.argv[1:] == ['ctl']:
        client = http.client.HTTPConnection(*CONTROL, timeout=4)
        client.request('POST', '/', encode(json.load(sys.stdin)))
        result = json.load(client.getresponse())
        print(json.dumps(result))
        sys.exit(0 if result['ok'] else 1)
    with ThreadingHTTPServer(CONTROL, Handler) as ctl:
        threading.Thread(target=ctl.serve_forever, daemon=True).start()
        with ThreadingHTTPServer(('0.0.0.0', 9000), Handler) as server:
            server.serve_forever()
