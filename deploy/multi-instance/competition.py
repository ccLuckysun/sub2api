"""Black-box startup competition. Only the mock, never a cache count, proves overlap."""

import http.client
import json
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import fixtures
from guard import HERE, PORTS, require, sha

# Capture both dimensions and their indexes in one atomic, read-only operation.
# A polling waiter may win immediately when a faulty startup removes the holder.
_SNAPSHOT = """
local now = redis.call('TIME')
local result = {seconds=tonumber(now[1]), microseconds=tonumber(now[2]),
    api_stats_count=redis.call('ZCARD', 'concurrency:api_key:' .. ARGV[3])}
for i, kind in ipairs({'user','account'}) do
    local id = ARGV[i]
    local key = 'concurrency:' .. kind .. ':'
    local wait = (i == 1 and 'concurrency:wait:' or 'wait:account:') .. id
    local typ = redis.call('TYPE', wait).ok
    local n = 0
    if typ == 'string' then n = tonumber(redis.call('GET', wait))
    elseif typ == 'zset' then n = redis.call('ZCARD', wait)
    elseif typ ~= 'none' then return redis.error_reply('unexpected wait type') end
    local leases = 'concurrency:wait_lease:' .. kind .. ':' .. id
    result[kind] = {
        members=redis.call('ZRANGE', key .. id, 0, -1),
        scored=redis.call('ZRANGE', key .. id, 0, -1, 'WITHSCORES'),
        queued=redis.call('ZRANGE', leases, 0, -1),
        index=redis.call('ZSCORE', key .. 'active_index', id),
        ttl_ms=redis.call('PTTL', key .. id),
        wait=n + redis.call('ZCARD', leases)
    }
end
return cjson.encode(result)
"""


def snapshot(lab, info):
    raw = lab.redis('EVAL_RO', _SNAPSHOT, '0', str(info['user_id']), str(info['account_id']),
                    str(info['api_key_id']))
    value = json.loads(raw)
    for kind in ('user', 'account'):
        # Redis Lua encodes an empty table as {}, not [].
        for field in ('members','queued','scored'):
            value[kind][field] = list(value[kind][field])
        require(value[kind]['wait'] >= 0, 'negative wait count')
    return value


def events(state, rid, event):
    return [e for e in state['events'] if e['id'] == rid and e['event'] == event]


class Trace:
    def __init__(self, lab, name, directory=None):
        self.start = time.monotonic_ns()
        self.path = (directory or lab.path) / f'{name}-{secrets.token_hex(5)}.jsonl'
        self.file = self.path.open('x', buffering=1)
        self.note('begin', run=lab.id, wall=time.time(),
                  clocks={'driver_ms': 'monotonic relative', 'mock': 'unix seconds',
                          'redis': 'unix seconds + microseconds'})

    def note(self, event, **fields):
        fields.update(event=event, driver_ms=(time.monotonic_ns() - self.start) // 1_000_000)
        self.file.write(json.dumps(fields, separators=(',', ':')) + '\n')

    def wait(self, event, sample, success, timeout=10):
        deadline = time.monotonic() + timeout
        while True:
            value = sample()
            if success(value):
                self.note(event, observed=value)
                return value
            if time.monotonic() >= deadline:
                self.note('timeout', awaiting=event, observed=value)
                raise RuntimeError('BLOCKED: no observation for ' + event)
            time.sleep(0.05)  # polling backoff, never a readiness criterion


def baseline(lab):
    """Run once on a fresh lab with only A started. Never pass on a guessed defect."""
    trace = Trace(lab, 'baseline')
    try:
        version = lab.preflight(fresh=False)
        trace.note('version', commit=version['commit'], manifest=version['manifest'],
                   images={n: version['services'][n]['image'] for n in ('a', 'b')},
                   scripts={f.name: sha(f) for pattern in ('*.py', '*.sh', 'Caddyfile')
                            for f in sorted(HERE.glob(pattern))})
        require(version['probe'] == '/health', 'baseline requires legacy /health')
        require(not lab.dc('ps', '--all', '-q', 'b'), 'baseline needs B never started')
        info = fixtures.seed(lab, case='baseline', user_limit=1, account_limit=20)
        trace.note('limits', user=1, account=20, user_id=info['user_id'],
                   account_id=info['account_id'], route='direct')
        prefix = 'base-' + secrets.token_hex(5) + '-'
        r1, waiter, r2 = [prefix + suffix for suffix in ('r1', 'wait', 'r2')]

        def request(node, rid):
            # Do not retain response bodies, headers, keys or raw exceptions.
            return fixtures.request(lab, info, node, rid, timeout=60)['status']

        def mock(op='state', **kwargs):
            state = lab.ctl('mock', op=op, **kwargs)
            require(state['ok'], 'mock rejected ' + op)
            return state

        def inspect():
            return {'redis': snapshot(lab, info), 'mock': mock()}

        def check(node, rid):
            status = request(node, rid)
            trace.note('business_probe', instance=node, id=rid, status=status)
            require(status == 200, node + ' business probe failed')
            trace.wait(node + '_probe_ended', mock, lambda s:
                       len(events(s, rid, 'ended')) == 1 and s['active'] == 0)

        check('a', prefix + 'warm')
        require(not mock('reset')['events'], 'mock history not reset')
        mock('set', id=r1, mode='hold')
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                trace.note('send', id=r1, instance='a')
                holder = pool.submit(request, 'a', r1)
                entered = trace.wait('holder_entered', inspect, lambda s: (
                    len(events(s['mock'], r1, 'entered')) == 1 and s['mock']['active'] == 1
                    and all(len(s['redis'][k]['members']) == 1 and s['redis'][k]['index']
                            for k in ('user', 'account'))))
                require(events(entered['mock'], r1, 'entered')[0]['instance'] == 'a',
                        'holder did not originate from A')
                trace.note('send', id=waiter, instance='a')
                queued = pool.submit(request, 'a', waiter)
                before = trace.wait('waiter_queued', inspect, lambda s: (
                    s['redis']['user']['wait'] == 1 and s['mock']['active'] == 1
                    and s['mock']['peak'] == 1 and not events(s['mock'], waiter, 'entered')))
                require(not queued.done() and not holder.done() and all(
                    before['redis'][k]['members'] == entered['redis'][k]['members']
                    and before['redis'][k]['index'] for k in ('user', 'account')),
                    'no live competition window')
                trace.note('start_b')
                lab.start('b')
                after = inspect()
                trace.note('b_ready', observed=after)
                require(not holder.done() and after['mock']['active'] >= 1,
                        'holder terminated before competition')
                trace.note('send', id=r2, instance='b')
                other = pool.submit(request, 'b', r2)
                observed = trace.wait('competition', inspect, lambda s: (
                    bool(events(s['mock'], r2, 'entered')) or s['redis']['user']['wait'] >= 2
                    or other.done()))
                require(not holder.done(), 'no R1/R2 overlap')
            finally:
                trace.note('release', id=r1, mock=mock('release', id=r1))
            statuses = {rid: fut.result(timeout=40)
                        for rid, fut in ((r1, holder), (waiter, queued), (r2, other))}
            trace.note('responses', statuses=statuses)
        final = trace.wait('drained', inspect, lambda s: (
            s['mock']['active'] == 0 and all(not s['redis'][k]['members']
                                            and s['redis'][k]['wait'] == 0
                                            for k in ('user', 'account'))))
        check('b', prefix + 'recovery')
        for rid in statuses:
            require(statuses[rid] == 200 and len(events(final['mock'], rid, 'entered')) == 1
                    and len(events(final['mock'], rid, 'ended')) == 1,
                    'business failure, unexpected retry or missing event for ' + rid)
        overlap = events(observed['mock'], r2, 'entered')
        old_member = before['redis']['user']['members'][0]
        result = dict(evidence=str(trace.path), peak=final['mock']['peak'], statuses=statuses,
                      holder_lost=old_member not in after['redis']['user']['members'],
                      wait_before=before['redis']['user']['wait'],
                      wait_after=after['redis']['user']['wait'],
                      r2_entered_while_held=bool(overlap and overlap[0]['instance'] == 'b'
                                                 and overlap[0]['active'] == 2))
        trace.note('observed', **result)
        require(result['holder_lost'] and result['wait_after'] == 0 and result['peak'] == 2
                and result['r2_entered_while_held'], 'E2E not reproduced, inspect timeline')
        trace.note('baseline_reproduced', layer='E2E')
        return dict(result, layer='E2E', reproduced=True)
    except Exception as exc:
        trace.note('blocked', error_type=type(exc).__name__)
        raise
    finally:
        trace.file.close()


def check(ok, reason):
    # Infrastructure faults are BLOCKED. A valid observation violating an
    # invariant is FAIL, even if another case would have passed independently.
    if not ok:
        raise RuntimeError(reason)


def _owned_app(lab, node):
    require(node in ('a', 'b'), 'unexpected target')
    lab.owned()
    cid = lab.dc('ps', '-q', node)
    require(re.fullmatch('[a-f0-9]{64}', cid), 'need one running app')
    labels = lab.docker('inspect', '--format',
                        '{{index .Config.Labels "sub2lab.run"}} '
                        '{{index .Config.Labels "com.docker.compose.project"}} '
                        '{{index .Config.Labels "com.docker.compose.service"}} '
                        '{{.HostConfig.RestartPolicy.Name}} {{.State.StartedAt}}', cid).split()
    require(labels[:4] == [lab.id, lab.project, node, 'no'], 'target mismatch or restart enabled')
    return dict(container=cid, started=labels[4], restart='no')


class Trial:
    def __init__(self, lab, folder, name, dimension='user'):
        self.lab, self.kind = lab, dimension
        self.trace = Trace(lab, name, folder)
        self.prefix = name + '-' + secrets.token_hex(5) + '-'
        self.held = set()
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.futures = {}

    def __enter__(self):
        try:
            require(not self.mock('reset')['events'], 'mock history not reset')
            limits = dict(user_limit=1, account_limit=20) if self.kind == 'user' else dict(
                user_limit=20, account_limit=1)
            self.info = fixtures.seed(self.lab, case=self.prefix, **limits)
            self.trace.note('limits', **limits, user_id=self.info['user_id'],
                            user2_id=self.info['user2_id'], account_id=self.info['account_id'])
            return self
        except BaseException:
            self.trace.file.close()
            raise

    def __exit__(self, *exc):
        try:
            for key in list(self.held):
                self.release(key)
        finally:
            self.pool.shutdown(wait=True)
            self.trace.file.close()

    def mock(self, op='state', **kwargs):
        return self.lab.ctl('mock', op=op, **kwargs)

    def data(self):
        return snapshot(self.lab, self.info)

    def observe(self):
        return dict(redis=self.data(), mock=self.mock())

    def hold(self, key):
        self.mock('set', id=self.prefix + key, mode='hold')
        self.held.add(key)

    def release(self, key):
        state = self.mock('release', id=self.prefix + key)
        self.held.remove(key)
        self.trace.note('release', id=self.prefix + key, mock=state)

    def submit(self, key, node, second=False, gate=None):
        rid = self.prefix + key
        self.trace.note('send', id=rid, node=node, second=second)

        def send():
            if gate:
                gate.wait(timeout=5)
            sent = time.monotonic_ns()
            result = fixtures.request(self.lab, self.info, node, rid, second=second, timeout=50)
            return dict(sent=sent, status=result['status'], node=node, id=rid)

        self.futures[key] = self.pool.submit(send)

    def enter(self, node):
        self.hold('r1')
        self.submit('r1', node)
        value = self.trace.wait('holder_entered', self.observe, lambda s: (
            len(events(s['mock'], self.prefix + 'r1', 'entered')) == 1
            and all(len(s['redis'][k]['members']) == 1 and s['redis'][k]['index']
                    for k in ('user', 'account'))))
        self.owner = value['redis'][self.kind]['members']
        self.assert_held(value, 0)

    def assert_held(self, value, expected_wait):
        slot, mock = value['redis'][self.kind], value['mock']
        check(slot['members'] == self.owner and slot['index'] and slot['wait'] == expected_wait
              and len(slot['queued']) == expected_wait,
              'lost slot, index or queue')
        check(mock['active'] == mock['peak'] == 1 and len(mock['events']) == 1
              and mock['events'][0]['id'] == self.prefix + 'r1'
              and all(not f.done() for f in self.futures.values()),
              'holder lost or competition ended prematurely')

    def queue(self, n, stage):
        value = self.trace.wait(stage, self.observe, lambda s: (
            s['redis'][self.kind]['wait'] == n or s['mock']['peak'] > 1
            or any(f.done() for f in self.futures.values())))
        self.assert_held(value, n)
        return value['redis'][self.kind]

    def finish(self, recover=None):
        responses = {key: f.result(timeout=40) for key, f in self.futures.items()}
        if recover:
            self.submit('recovery', recover)
            responses['recovery'] = self.futures['recovery'].result(timeout=40)
        self.trace.note('responses', responses=responses)
        final = self.trace.wait('drained', self.observe, drained)
        if self.kind == 'account':
            other = snapshot(self.lab, dict(self.info, user_id=self.info['user2_id'],
                                            api_key_id=self.info['api_key2_id']))
            self.trace.note('second_user', redis=other)
            check(not other['user']['members'] and not other['user']['wait']
                  and not other['api_stats_count'], 'second user residue')
        mock = final['mock']
        check(mock['peak'] == 1 and len(mock['events']) == len(responses) * 2, 'duplicate or overlap')
        for r in responses.values():
            check(r['status'] == 200, 'request did not recover')
            for event in ('entered', 'ended'):
                recorded = events(mock, r['id'], event)
                check(len(recorded) == 1 and recorded[0]['instance'] == r['node'],
                      'unexpected upstream origin or retry')
        return dict(peak=mock['peak'], requests=responses, timeline=self.trace.path.name)


def drained(s):
    return s['mock']['active'] == 0 and s['redis']['api_stats_count'] == 0 and all(
        not s['redis'][k]['members'] and not s['redis'][k]['index']
        and s['redis'][k]['wait'] == 0 for k in ('user', 'account'))


def a03(lab, case_dir):
    result = {}
    for kind in ('user', 'account'):
        for n, (a, b) in enumerate((('a','b'), ('a','b'), ('b','a')), 1):
            name = f'{kind}-{n}'
            with Trial(lab, case_dir, name, kind) as trial:
                prev = _owned_app(lab, b)
                trial.trace.note('stop', node=b, previous=prev, create=n == 1)
                require(trial.mock()['active'] == 0, 'outstanding mock calls before stop')
                lab.stop(b)
                try:
                    if n == 1:
                        lab.owned()
                        lab.dc('rm', '-f', '-s', b)  # named volume stays private to this run
                        require(not lab.dc('ps', '--all', '-q', b), 'old container still present')
                    trial.enter(a)
                    trial.submit('waiter', a, second=kind == 'account')
                    before = trial.queue(1, 'waiter_queued')
                    trial.trace.note('starting', node=b)
                    lab.start(b)
                    after = trial.observe()
                    trial.trace.note('ready', observed=after)
                    trial.assert_held(after, 1)
                    check(before['queued'] == after['redis'][kind]['queued'],
                          'original waiter replaced during startup')
                    now = _owned_app(lab, b)
                    trial.trace.note('started', node=b, current=now)
                    check((prev['container'] != now['container']) == (n == 1)
                          and prev['started'] != now['started'], 'wrong restart scenario')
                    trial.submit('r2', b, second=kind == 'account')
                    both = trial.queue(2, 'r2_queued')
                    check(set(before['queued']).issubset(both['queued']), 'old waiter disappeared')
                    trial.release('r1')
                    result[name] = dict(trial.finish(recover=b), holder=a, competitor=b,
                                        mode='create' if n == 1 else 'restart',
                                        wait=[before['wait'], after['redis'][kind]['wait'], both['wait'], 0])
                finally:
                    if b not in lab.running():
                        lab.start(b)
    return result


@contextmanager
def _open_request(trial, key, node, stream=False):
    """Send a real request and keep its socket for deterministic cancellation."""
    rid = trial.prefix + key
    trial.trace.note('open', node=node, id=rid, stream=stream)
    with closing(http.client.HTTPConnection('127.0.0.1', PORTS[node], timeout=15)) as conn:
        conn.request('POST', '/v1/responses', json.dumps({
            'model': fixtures.MODEL, 'input': [{'role':'user', 'content':'labid_' + rid}],
            'stream': stream, 'store': False
        }), {'Connection': 'close', 'Content-Type': 'application/json',
             'Authorization': 'Bearer ' + trial.info['key']})
        yield conn
    trial.trace.note('client_close', node=node, id=rid)


def a04(lab, case_dir):
    with Trial(lab, case_dir, 'cancel') as t:
        t.enter('a')
        with _open_request(t, 'cancelled', 'b'):
            first = t.queue(1, 'cancel_target_queued')
            t.submit('survivor', 'a')
            both = t.queue(2, 'both_queued')
        survivor = t.queue(1, 'after_close')
        check(set(both['queued']) - set(first['queued']) == set(survivor['queued']),
              'wrong waiter cancelled')
        t.release('r1')
        cancel = dict(t.finish(), wait=[both['wait'], survivor['wait'], 0])
    with Trial(lab, case_dir, 'race') as t:
        gate = threading.Barrier(2)
        for node in ('a', 'b'):
            t.hold(node)
        for node in ('a', 'b'):
            t.submit(node, node, gate=gate)
        race = t.trace.wait('race', t.observe, lambda s: (
            s['mock']['peak'] > 1 or (s['redis']['user']['wait'] == 1 and s['mock']['active'] == 1)
            or any(f.done() for f in t.futures.values())))
        check(race['mock']['peak'] == 1 and len(race['mock']['events']) == 1
              and len(race['redis']['user']['members']) == 1 and race['redis']['user']['wait'] == 1
              and all(not f.done() for f in t.futures.values()), 'last slot race violated')
        winner = race['mock']['events'][0]['instance']
        check(winner in ('a', 'b'), 'unknown winner')
        t.release('b' if winner == 'a' else 'a')
        t.release(winner)
        result = dict(t.finish(), winner=winner, admitted_while_held=1)
    component = lab.component('A04')
    require(component, 'missing duplicate cleanup evidence')
    return dict(cancel=cancel, race=result, duplicate_cleanup=component)


def _lease_boundary(t, stream, ttl, heartbeat, delta):
    """Read the SSE itself as a clocked barrier. Confirm actual Redis renewal scores."""
    previous, samples = 0, []
    deadline = time.monotonic() + ttl + 15
    checkpoints = (1, heartbeat + 2, 2 * heartbeat + 2, ttl - 10, ttl + 2)
    for expected in checkpoints:
        while previous < expected:
            require(time.monotonic() < deadline, 'SSE lease boundary not reached')
            line = stream.readline()
            check(line, 'SSE interrupted while A was alive')
            if not line.startswith(b'data:'):
                continue
            obj = json.loads(line[5:])
            if obj['type'] == 'response.output_text.delta':
                previous += 1
                check(obj['delta'] == 'seq:' + str(previous), 'wrong SSE sequence')
        observed = t.observe()
        t.trace.note('sse', seq=expected, observed=observed)
        r = observed['redis']
        if expected == 1:
            check(observed['mock']['events'][0]['instance'] == 'a', 'holder must run on A')
            t.owner = r['user']['members']
            require(len(t.owner) == 1, 'missing holder')
            account = r['account']['members']
            require(len(account) == 1, 'missing account')
        t.assert_held(observed, 0)
        check(account == r['account']['members'], 'account holder changed')
        scores = {k: float(r[k]['scored'][1]) for k in ('user','account')}
        if not samples:
            for k in scores:
                age = r['seconds'] + r['microseconds']/1e6 - scores[k]
                check(abs(r[k]['ttl_ms'] / 1000 + age - ttl) <= 1.1, 'unexpected slot TTL')
        elif expected in (heartbeat + 2, 2 * heartbeat + 2):
            for k in scores:
                diff = scores[k] - samples[-1][k]
                check(abs(diff - heartbeat) <= delta, 'missing or mistimed lease renewal')
        samples.append(dict(seq=expected, **scores))
        if expected in (ttl - 10, ttl + 2):
            phase = 'pre' if expected < ttl else 'post'
            with _open_request(t, phase, 'b'):
                t.queue(1, phase + '_queued')
                current = t.data()
                elapsed = current['seconds'] + current['microseconds']/1e6 - samples[0]['user']
                t.trace.note('competition_boundary', phase=phase, seconds_since_acquire=elapsed)
                check(elapsed < ttl if phase == 'pre' else elapsed > ttl,
                      'no actual competition across TTL boundary')
            t.queue(0, phase + '_cancelled')
    return samples


def _kill_and_claim(t, bound):
    lab = t.lab
    with _open_request(t, 'orphan', 'a'):
        orphan = t.queue(1, 'a_waiter_queued')
        owned = _owned_app(lab, 'a')
        t.trace.note('kill', node='a', signal='SIGKILL', target=owned)
        start = time.monotonic()
        lab.dc('kill', '-s', 'SIGKILL', 'a')
        state = lab.docker('inspect', '--format', '{{.State.ExitCode}} {{.State.Running}} '
                           '{{.State.OOMKilled}} {{.State.FinishedAt}}', owned['container'])
        t.trace.note('killed', state=state, elapsed=time.monotonic() - start)
        check(state.startswith('137 false false '), 'SIGKILL exit not proven')
    lost = t.trace.wait('holder_interrupted', t.observe, lambda s:
                        len(events(s['mock'], t.prefix + 'r1', 'cancelled')) == 1)
    check(lost['mock']['active'] == 0, 'unexpected request during crash')
    attempts = []
    # User-level waits time out at 30 seconds. A retry must be an explicitly
    # labelled new attempt, and only a concurrency timeout permits that retry.
    for n in range(1, 4):
        remaining = bound - (time.monotonic() - start)
        check(remaining > 0, 'recovery deadline exceeded')
        rid = t.prefix + 'claim-' + str(n)
        t.trace.note('claim', id=rid, node='b', elapsed=time.monotonic() - start)
        response = fixtures.request(lab, t.info, 'b', rid, timeout=remaining)
        elapsed = time.monotonic() - start
        item = dict(id=rid, status=response['status'], elapsed=elapsed)
        attempts.append(item)
        t.trace.note('claim_result', **item)
        if response['status'] == 200:
            break
        check(response['status'] == 429
              and json.loads(response['body'])['error']['code'] == 'gateway_concurrency_limit',
              'claim failed for non-concurrency reason')
    check(response['status'] == 200 and elapsed <= bound, 'B failed to reclaim within T')
    final = t.trace.wait('crash_drained', t.observe, drained,
                         timeout=max(0, bound - (time.monotonic() - start)))
    drained_at = time.monotonic() - start
    check(drained_at <= bound, 'residual records beyond T')
    audit = final['mock']
    check(len(audit['events']) == 4 and audit['peak'] == 1 and
          len(events(audit, rid, 'ended')) == 1 and
          [e['instance'] for e in events(audit, rid, 'entered')] == ['b'],
          'reclaim did not reach upstream once through B')
    check(orphan['wait'] == 1 and not final['redis']['user']['queued'], 'orphan retained')
    return dict(signal='SIGKILL', exit=137, attempts=attempts, success_seconds=elapsed,
                bound_seconds=bound, drained_seconds=drained_at, residual_slots=0, residual_waiters=0, peak=audit['peak'])


def a05(lab, case_dir):
    ttl, heartbeat, sweep, delta = 60, 20, 2, 3
    bound = ttl + sweep + delta
    with Trial(lab, case_dir, 'lease') as t:
        frozen = dict(L=ttl, H=heartbeat, S=sweep, delta=delta, T=bound)
        t.trace.note('budget', **frozen)
        t.mock('set', id=t.prefix + 'r1', mode='stream', seconds=180)
        try:
            with _open_request(t, 'r1', 'a', stream=True) as conn:
                with conn.getresponse() as stream:
                    require(stream.status == 200, 'no SSE holder')
                    samples = _lease_boundary(t, stream, ttl, heartbeat, delta)
                    crash = _kill_and_claim(t, bound)
        finally:
            if 'a' not in lab.running():
                lab.start('a')
        t.trace.note('restored', node='a', identity=_owned_app(lab, 'a'))
    component = lab.component('A05')
    require(component, 'missing late owner component evidence')
    return dict(renewal=dict(samples=samples, **frozen), crash=crash, late_owner=component)
