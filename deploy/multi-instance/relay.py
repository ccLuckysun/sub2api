"""Docker Desktop loopback ingress for the lab's internal-only network.

A single non-TTY exec carries framed connections. Its peer can only open the
three fixed HTTP destinations. No request data is decoded, logged or stored.
"""
import asyncio
import fcntl
import inspect
import os
import re
import secrets
import subprocess
import sys
import time

from guard import HERE, PORTS, SAFE, Lab, require


async def tunnel(reader=None, writer=None, ports=None, stop_file=None):
    # This function also runs in the mock container; keep it self-contained.
    import asyncio
    import contextlib
    import itertools
    import struct
    import sys

    remote = ports is None
    hosts = ('caddy', 'a', 'b')
    if remote:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
        transport, protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, sys.stdout.buffer)
        writer = asyncio.StreamWriter(transport, protocol, None, loop)

    # (command, channel number, byte count). Each write is atomic on this loop.
    header = struct.Struct('!BIH')
    open_codes = range(len(hosts))
    data, close = 3, 4
    channels = {}
    tasks = set()
    counter = itertools.count(1)

    def emit(op, channel, payload=b''):
        writer.write(header.pack(op, channel, len(payload)) + payload)

    async def write_socket(queue, sock):
        while chunk := await queue.get():
            sock.write(chunk)
            await sock.drain()

    async def session(channel, queue, index, source, dest):
        async def read_socket():
            while chunk := await source.read(32768):
                emit(data, channel, chunk)
                await writer.drain()

        pumps = []
        try:
            if remote:
                source, dest = await asyncio.wait_for(
                    asyncio.open_connection(hosts[index], 8080), timeout=2)
            pumps = [asyncio.create_task(read_socket()),
                     asyncio.create_task(write_socket(queue, dest))]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except OSError:
            pass
        finally:
            channels.pop(channel, None)
            if dest:
                dest.close()
            for p in pumps:
                p.cancel()
            if not writer.is_closing():
                emit(close, channel)
            await asyncio.gather(*pumps, return_exceptions=True)

    def register(index, source=None, dest=None, channel=None):
        if not remote:
            channel = next(counter)
            emit(index, channel)
        queue = asyncio.Queue(maxsize=128)
        task = asyncio.create_task(session(channel, queue, index, source, dest))
        channels[channel] = (queue, task)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def dispatch():
        while True:
            op, channel, size = header.unpack(await reader.readexactly(header.size))
            payload = await reader.readexactly(size)
            if remote and op in open_codes:
                register(op, channel=channel)
            elif op in (data, close):
                state = channels.get(channel)
                if state is None:  # The local socket already closed.
                    continue
                queue, task = state
                if queue.full():
                    task.cancel()  # A slow client must not block other channels.
                else:
                    queue.put_nowait(payload if op == data else None)
            else:
                raise ValueError('invalid relay command')

    async def stopping():
        while not stop_file.exists():
            await asyncio.sleep(.1)

    ready = b'lab-relay-v1\n'
    if remote:
        writer.write(ready)
        await writer.drain()
        with contextlib.suppress(asyncio.IncompleteReadError):
            await dispatch()
        return

    if await asyncio.wait_for(reader.readexactly(len(ready)), 8) != ready:
        raise ValueError('invalid relay handshake')
    async with contextlib.AsyncExitStack() as stack:
        for i, host in enumerate(hosts):
            server = await asyncio.start_server(
                lambda r, w, i=i: register(i, r, w), '127.0.0.1', ports[host],
                reuse_address=True)
            await stack.enter_async_context(server)
        stop_file.with_suffix('.ready').touch(exist_ok=False)
        workers = [asyncio.create_task(dispatch()), asyncio.create_task(stopping())]
        await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
        for task in [*workers, *tasks]:
            task.cancel()
        await asyncio.gather(*workers, *tasks, return_exceptions=True)


def mock_id(lab):
    require(lab.context == 'desktop-linux', 'nonlocal relay context')
    cid = lab.dc('ps', '-q', 'mock')
    require(re.fullmatch('[0-9a-f]{64}', cid), 'expected one running mock')
    identity = lab.docker(
        'inspect', '--format', '{{.State.Running}} {{index .Config.Labels "sub2lab.run"}} '
        '{{index .Config.Labels "com.docker.compose.project"}} '
        '{{index .Config.Labels "com.docker.compose.service"}} '
        '{{range $k,$_ := .NetworkSettings.Networks}}{{$k}}{{end}}', cid)
    network = lab.project + '_lab'
    require(identity == f'true {lab.id} {lab.project} mock {network}', 'foreign mock')
    require(lab.docker('network', 'inspect', '--format',
                       '{{.Internal}} {{index .Labels "sub2lab.run"}}', network)
            == 'true ' + lab.id, 'unsafe relay network')
    return cid


async def daemon(lab, token):
    code = 'import asyncio\n' + inspect.getsource(tunnel) + '\nasyncio.run(tunnel())'
    proc = await asyncio.create_subprocess_exec(
        'docker', '--context', lab.context, 'exec', '-i', mock_id(lab),
        'python', '-B', '-u', '-c', code, env=SAFE,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        await tunnel(proc.stdout, proc.stdin, PORTS, lab.path / (token + '.stop'))
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 3)
        except TimeoutError:
            proc.kill()
            await proc.wait()


def running(lab):
    """Only the relay holds the private lock after launch. Never signal a PID."""
    lab.values()
    path = lab.path / 'relay.lock'
    if not path.exists():
        return False
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def start(lab):
    lab.values()
    token = 'relay-' + secrets.token_hex(12)
    fd = os.open(lab.path / 'relay.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.truncate(0)
        lock.write(token)
        lock.flush()
        proc = subprocess.Popen(
            [sys.executable, '-B', '-E', '-s', str(HERE / 'relay.py'), lab.id, token, str(fd)],
            cwd=HERE, env=SAFE, start_new_session=True, pass_fds=(fd,),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and proc.poll() is None:
        if (lab.path / (token + '.ready')).exists() and running(lab):
            return
        time.sleep(.05)
    stop(lab)
    raise RuntimeError('BLOCKED: relay failed ownership, handshake or loopback binding')


def stop(lab):
    if not running(lab):
        return
    token = (lab.path / 'relay.lock').read_text()
    require(re.fullmatch('relay-[0-9a-f]{24}', token), 'invalid relay owner')
    (lab.path / (token + '.stop')).touch(mode=0o600)
    deadline = time.monotonic() + 10
    while running(lab):
        require(time.monotonic() < deadline, 'relay did not stop')
        time.sleep(.05)


if __name__ == '__main__':
    _, run_id, token, fd = sys.argv
    lab = Lab(run_id)
    lab.values()
    require(re.fullmatch('relay-[0-9a-f]{24}', token), 'invalid relay token')
    path = lab.path / 'relay.lock'
    require(os.path.samestat(os.fstat(int(fd)), path.stat()) and path.read_text() == token,
            'relay lock mismatch')
    fcntl.flock(int(fd), fcntl.LOCK_EX | fcntl.LOCK_NB)
    asyncio.run(daemon(lab, token))
