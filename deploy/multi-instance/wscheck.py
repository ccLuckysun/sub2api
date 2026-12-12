"""A08 independent websocket handshakes, lease observation and graceful close."""
import base64
import hashlib
import http.client
import json
import secrets
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import fixtures
from competition import Trace, _owned_app, check
from guard import PORTS, require

_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
_MAX = 1024 * 1024


@contextmanager
def _handshake(trace, node, key, expected):
    """Use separate TCP connections without any redirect, proxy or reconnect."""
    require(node in ('a', 'b'), 'unexpected WS node')
    address = ('127.0.0.1', PORTS[node])
    nonce = base64.b64encode(secrets.token_bytes(16)).decode('ascii')
    with socket.create_connection(address, timeout=10) as sock, sock.makefile('rb') as reader:
        auth = f'Authorization: Bearer {key}\r\n' if key else ''
        request = ('GET /v1/responses HTTP/1.1\r\n'
                   f'Host: 127.0.0.1:{PORTS[node]}\r\n'
                   'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                   f'Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n'
                   f'{auth}\r\n')
        sock.sendall(request.encode('ascii'))
        line = reader.readline(1024).split()
        check(len(line) >= 2 and line[0] == b'HTTP/1.1', 'invalid upgrade response')
        status = int(line[1])
        headers = http.client.parse_headers(reader)
        trace.note('handshake', node=node, status=status, authenticated=bool(key))
        check(status == expected, f'WS {node} HTTP {status} expected {expected}')
        if status == 101:
            accept = base64.b64encode(hashlib.sha1((nonce + _GUID).encode('ascii')).digest())
            check(headers.get('Sec-WebSocket-Accept') == accept.decode('ascii')
                  and headers.get('Upgrade', '').lower() == 'websocket'
                  and 'upgrade' in headers.get('Connection', '').lower().split(','),
                  'WS upgrade validation failed')
        if status == 429:
            check(headers.get('Retry-After') == '5', 'unexpected denial reason')
        yield sock, reader


def _send(sock, opcode, payload):
    mask = secrets.token_bytes(4)
    size = len(payload)
    check(size <= 65535, 'oversized WS client message')
    length = bytes([128 | size]) if size < 126 else struct.pack('!BH', 254, size)
    data = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
    sock.sendall(bytes([128 | opcode]) + length + mask + data)


def _read(ws, deadline):
    sock, reader = ws

    def take(size):
        remaining = deadline - time.monotonic()
        check(remaining > 0, 'WS event deadline')
        sock.settimeout(remaining)
        data = reader.read(size)
        check(len(data) == size, 'WS disconnected without complete frame')
        return data

    message = bytearray()
    started = False
    while True:
        flags, size = take(2)
        opcode = flags & 15
        check(not flags & 112 and not size & 128, 'unexpected WS extension or mask')
        if size in (126, 127):
            size = int.from_bytes(take(2 if size == 126 else 8), 'big')
        check(size + len(message) <= _MAX, 'oversized WS message')
        if opcode >= 8:
            check(flags & 128 and size <= 125, 'malformed control frame')
        payload = take(size)
        if opcode == 9:
            _send(sock, 10, payload)
        elif opcode == 10:
            continue
        elif opcode == 8:
            return opcode, payload
        else:
            check(opcode == 0 if started else opcode == 1, 'invalid WS data frame')
            started = True
            message.extend(payload)
            if flags & 128:
                return 1, bytes(message)


def _exchange(trace, ws, node, rid):
    payload = dict(type='response.create', model=fixtures.MODEL, store=False, stream=True,
                   input=[dict(role='user', content='labid_' + rid)])
    _send(ws[0], 1, json.dumps(payload).encode('utf-8'))
    deadline = time.monotonic() + 15
    received = []
    response_id = None
    for expected in ('response.created', 'response.output_text.delta', 'response.completed'):
        op, data = _read(ws, deadline)
        if op == 8:
            trace.note('early_close', node=node, code=int.from_bytes(data[:2], 'big'))
            _send(ws[0], 8, data)
            raise RuntimeError('WS closed before response completed on ' + node)
        event = json.loads(data)
        check(event.get('type') == expected, 'unexpected WS response on ' + node)
        received.append(expected)
        if expected == 'response.created':
            response_id = event['response']['id']
            check(response_id.startswith('resp_'), 'missing response id')
        elif expected == 'response.output_text.delta':
            check(event['delta'] == 'seq:1', 'wrong mock delta')
        else:
            response = event['response']
            check(response['id'] == response_id and response['status'] == 'completed',
                  'mismatched WS response')
    trace.note('exchange', node=node, id=rid, messages=received)
    return response_id


def _lease(lab, key):
    raw = lab.redis('EVAL_RO', """
      local members = redis.call('ZRANGE', KEYS[1], 0, -1, 'WITHSCORES')
      return cjson.encode({ttl_ms=redis.call('PTTL', KEYS[1]), members=members})
    """, '1', key)
    data = json.loads(raw)
    pairs = iter(data['members'])
    owners = {hashlib.sha256(token.encode()).hexdigest()[:16]: float(score)
              for token, score in zip(pairs, pairs)}
    return dict(ttl_ms=data['ttl_ms'], owners=owners)


def _confirmed(lab, trace, key, node):
    lease = _lease(lab, key)
    trace.note('lease', node=node, observed=lease)
    check(len(lease['owners']) == 1 and 0 < lease['ttl_ms'] <= 60000,
          'missing or duplicate WS lease')
    return next(iter(lease['owners'].items()))


def _heartbeat(lab, trace, key, token, score):
    deadline = time.monotonic() + 24
    while True:
        lease = _lease(lab, key)
        check(list(lease['owners']) == [token], 'WS lease vanished or changed while idle')
        interval = lease['owners'][token] - score
        if interval > 0:
            trace.note('renewal', interval=interval, observed=lease)
            check(abs(interval - 20) <= 3 and 57000 <= lease['ttl_ms'] <= 60000,
                  'unexpected WS renewal period or TTL')
            return interval
        check(time.monotonic() < deadline, 'WS lease never renewed')
        time.sleep(.4)


def reconnect(lab, case_dir):
    trace = Trace(lab, 'websocket', case_dir)
    with closing(trace.file):
        # Trace.wait also records timeout samples. No network or Redis values
        # from outside the selected mock and this test's key enter the trace.
        return _reconnect(lab, trace)


def _reconnect(lab, trace):
    info = fixtures.seed(lab, case='a08ws', websocket=True)
    lease_key = 'concurrency:openai_ws_ingress:api_key:' + str(info['api_key_id'])
    rid = 'a08-' + secrets.token_hex(5) + '-'
    trace.note('identity', api_key_id=info['api_key_id'], user_id=info['user_id'])
    require(not _lease(lab, lease_key)['owners'], 'preexisting WS lease')
    require(not lab.ctl('mock', op='reset')['events'], 'mock reset failed')
    signalled = False
    try:
        with _handshake(trace, 'a', info['key'], 101) as first:
            a_token, initial = _confirmed(lab, trace, lease_key, 'a')
            a_response = _exchange(trace, first, 'a', rid + 'a')
            with _handshake(trace, 'b', info['key'], 429):
                pass
            interval = _heartbeat(lab, trace, lease_key, a_token, initial)
            target = _owned_app(lab, 'a')
            trace.note('terminate', node='a', target=target)
            started = time.monotonic()
            with ThreadPoolExecutor(max_workers=1) as pool:
                signalled = True
                sent = pool.submit(lab.docker, 'kill', '--signal=SIGTERM', target['container'],
                                   timeout=35)
                op, payload = _read(first, started + 32)
                check(op == 8 and len(payload) >= 2, 'no WS close frame')
                _send(first[0], 8, payload)
                code = int.from_bytes(payload[:2], 'big')
                reason = payload[2:].decode('utf-8')
                trace.note('close', node='a', code=code, acknowledged=True,
                           reason=reason if reason == 'server shutting down' else 'unexpected')
                check(code == 1001 and reason == 'server shutting down', 'wrong WS close code or reason')
                sent.result(timeout=35)
        trace.wait('release_a', lambda: _lease(lab, lease_key),
                   lambda s: not s['owners'] and s['ttl_ms'] == -2,
                   timeout=max(0, started + 32 - time.monotonic()))
        exit_state = trace.wait('exit_a', lambda: lab.docker(
            'inspect', '--format', '{{.State.Running}} {{.State.ExitCode}} {{.State.OOMKilled}}',
            target['container']), lambda s: s.startswith('false '),
            timeout=max(0, started + 32 - time.monotonic()))
        elapsed = time.monotonic() - started
        check(exit_state == 'false 0 false' and elapsed <= 32, 'unclean WS shutdown')
        with _handshake(trace, 'b', None, 401):
            pass
        with _handshake(trace, 'b', info['key'], 101) as second:
            b_token, _ = _confirmed(lab, trace, lease_key, 'b')
            check(b_token != a_token, 'reused an old WS lease')
            b_response = _exchange(trace, second, 'b', rid + 'b')
            check(b_response != a_response, 'replayed response')
            _send(second[0], 8, struct.pack('!H', 1000))
        trace.wait('release_b', lambda: _lease(lab, lease_key),
                   lambda s: not s['owners'] and s['ttl_ms'] == -2, timeout=12)
        state = lab.ctl('mock', op='state')
        trace.note('audit', observed=state)
        actual = [(e['id'], e['instance'], e['event'], e['transport']) for e in state['events']]
        expected = [(rid + n, n, event, 'ws') for n in ('a','b') for event in ('entered','ended')]
        check(actual == expected and state['active'] == 0, 'WS traffic not independently confirmed')
        return dict(trace=trace.path.name, handshakes=[101, 429, 401, 101],
                    close_code=code, close_reason=reason, exit_seconds=elapsed, exit_code=0,
                    lease_renew_seconds=interval, lease_reclaimed=True, same_key_reauthenticated=True,
                    upstream_messages={'a':1, 'b':1})
    finally:
        if signalled:
            lab.start('a')
            trace.note('restored', node='a', identity=_owned_app(lab, 'a'))
