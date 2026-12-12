"""TCP switches for A only. Control is available inside this container via exec."""
import asyncio
import json
import socket
import sys
import time

CONTROL = ('127.0.0.1', 9001)


async def pump(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


class Switch:
    def __init__(self, target, port):
        self.target = target
        self.port = port
        self.cut = False
        self.connections = {}
        self.dropped = self.rejected = 0

    def snapshot(self):
        return dict(cut=self.cut, active=len(self.connections),
                    dropped=self.dropped, rejected=self.rejected)

    def set_cut(self, cut):
        self.cut = cut
        if cut:
            for task, streams in self.connections.items():
                # Includes clients waiting for name resolution / upstream connect.
                for writer in streams:
                    writer.transport.abort()
                task.cancel()
            self.dropped += len(self.connections)
            self.connections.clear()

    async def forward(self, reader, writer):
        if self.cut:
            self.rejected += 1
            writer.transport.abort()
            return
        streams = [writer]
        task = asyncio.current_task()
        self.connections[task] = streams
        pumps = []
        try:
            upstream, remote = await asyncio.wait_for(
                asyncio.open_connection(self.target, self.port), timeout=3)
            streams.append(remote)
            if task not in self.connections:
                return
            pumps = [asyncio.create_task(pump(reader, remote)),
                     asyncio.create_task(pump(upstream, writer))]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except OSError:
            pass
        finally:
            self.connections.pop(task, None)
            for stream in streams:
                stream.close()
            for p in pumps:
                p.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)


switches = {'pg': Switch('pg', 5432), 'redis': Switch('redis', 6379)}


async def control(reader, writer):
    try:
        data = json.loads(await asyncio.wait_for(reader.readline(), timeout=3))
        op = data['op']
        if op in ('cut', 'restore'):
            switches[data['target']].set_cut(op == 'cut')
        elif op != 'state':
            raise ValueError()
        reply = dict(ok=True, ts=time.time(), **{k: s.snapshot() for k, s in switches.items()})
    except (OSError, TypeError, KeyError, ValueError):
        reply = {'ok': False}
    writer.write(json.dumps(reply).encode() + b'\n')
    writer.close()


async def serve():
    proxies = [await asyncio.start_server(s.forward, '0.0.0.0', s.port)
               for s in switches.values()]
    async with await asyncio.start_server(control, *CONTROL) as ctl:
        await asyncio.gather(ctl.serve_forever(), *(p.serve_forever() for p in proxies))


if __name__ == '__main__':
    if sys.argv[1:] == ['ctl']:
        with socket.create_connection(CONTROL, timeout=4) as client:
            client.sendall(json.dumps(json.load(sys.stdin)).encode() + b'\n')
            result = json.load(client.makefile('r'))
        print(json.dumps(result))
        sys.exit(0 if result['ok'] else 1)
    asyncio.run(serve())
