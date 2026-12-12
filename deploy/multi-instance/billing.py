"""A09: pair genuine requests to charges, then replay at the repository boundary."""
import http.client
import json
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal

import fixtures
from competition import Trace, check
from guard import PORTS, require, save

# Isolated 10-request acceptance budget: usage worker task (5s) plus
# detached postUsageBillingTimeout (15s). Not a bound for a saturated queue.
D = 20
C = Decimal('0.00120000')


def _request(info, node, marker, barrier):
    # TestLabA09 reconstructs this exact compact serialization independently.
    data = json.dumps(dict(model=fixtures.MODEL,
                           input=[dict(role='user', content='labid_' + marker)],
                           stream=False, store=False), separators=(',', ':')).encode()
    headers = {'Authorization': 'Bearer ' + info['key'], 'Content-Type': 'application/json',
               'Connection': 'close'}
    with closing(http.client.HTTPConnection('127.0.0.1', PORTS[node], timeout=15)) as conn:
        barrier.wait(timeout=5)
        conn.request('POST', '/v1/responses', data, headers)
        response = conn.getresponse()
        client_id = response.getheader('X-Client-Request-ID', '')
        body = response.read()
        finished = time.monotonic()
        check(response.status == 200 and json.loads(body)['status'] == 'completed',
              'independent billable request failed on ' + node)
        check(re.fullmatch('[0-9a-f-]{36}', client_id), 'missing client correlation ID')
        return dict(instance=node, id=marker, request_id='client:' + client_id,
                    completed=finished, status=response.status)


def _ledger(lab, info, second=False):
    uid = info['user2_id' if second else 'user_id']
    key = info['api_key2_id' if second else 'api_key_id']
    account = info['account_id']
    # One snapshot. Keep PostgreSQL numeric values as text until Decimal conversion.
    raw = fixtures.sql(lab, f"""
        WITH logs AS (SELECT * FROM usage_logs WHERE api_key_id = {key}),
        claims AS (
            SELECT request_id,request_fingerprint,false archived
              FROM usage_billing_dedup WHERE api_key_id={key}
            UNION ALL
            SELECT request_id,request_fingerprint,true
              FROM usage_billing_dedup_archive WHERE api_key_id={key}
        )
        SELECT json_build_object(
            'balance',balance::text,
            'rows',(SELECT count(*) FROM logs),
            'valid',(SELECT count(*) FROM logs WHERE user_id={uid} AND account_id={account}
                AND input_tokens=1000 AND output_tokens=100 AND billing_type=0
                AND subscription_id IS NULL AND rate_multiplier=1
                AND total_cost={C} AND actual_cost={C}),
            'amount',(SELECT coalesce(sum(actual_cost),0)::text FROM logs),
            'active',(SELECT count(*) FROM claims WHERE NOT archived),
            'archive',(SELECT count(*) FROM claims WHERE archived),
            'distinct_fingerprints',(SELECT count(DISTINCT request_fingerprint) FROM claims),
            'matched',(SELECT count(*) FROM logs JOIN claims USING(request_id)),
            'ids',(SELECT json_agg(request_id ORDER BY request_id) FROM claims)
        ) FROM users WHERE id={uid};
    """)
    return json.loads(raw)


def a09(lab, case_dir):
    trace = Trace(lab, 'billing', case_dir)
    with closing(trace.file):
        trace.note('frozen', price=str(C), D=D, worker_task_seconds=5, billing_timeout_seconds=15)
        info = fixtures.seed(lab, case='a09')
        before = _ledger(lab, info)
        race_before = _ledger(lab, info, second=True)
        for ledger in (before, race_before):
            require(ledger['active'] == ledger['archive'] == ledger['rows'] == 0
                    and Decimal(ledger['balance']) == 1000, 'non-empty billing fixture')
        trace.note('before', first=before, independent=race_before)
        prefix = 'a09-' + secrets.token_hex(6) + '-'
        barrier = threading.Barrier(10)
        with ThreadPoolExecutor(max_workers=10) as pool:
            calls = [pool.submit(_request, info, n, prefix+n+str(i), barrier)
                     for i in range(5) for n in ('a', 'b')]
            hits = [f.result(timeout=22) for f in calls]
        trace.note('http', observations=hits)
        origin = min(h['completed'] for h in hits)
        ids = sorted(h['request_id'] for h in hits)
        check(len(set(ids)) == 10, 'billing correlation IDs reused')
        settled = trace.wait('settled', lambda: _ledger(lab, info), lambda l:
                             l['rows'] >= 10 and l['active'] + l['archive'] >= 10,
                             timeout=max(0, D - (time.monotonic() - origin)))
        elapsed = time.monotonic() - origin
        check(elapsed <= D and settled['rows'] == settled['valid'] == 10
              and settled['active'] == settled['matched'] == settled['distinct_fingerprints'] == 10
              and settled['archive'] == 0 and settled['ids'] == ids,
              'usage and dedup rows did not match all 10 independent requests')
        check(Decimal(before['balance']) - Decimal(settled['balance'])
              == Decimal(settled['amount']) == 10*C, 'incorrect wallet delta')
        audit = lab.ctl('mock', op='state')
        trace.note('upstream', observed=audit)
        expected = sorted((h['instance'], h['id']) for h in hits)
        for event in ('entered', 'ended'):
            actual = sorted((e['instance'], e['id']) for e in audit['events'] if e['event'] == event)
            check(actual == expected, 'upstream hit mismatch or retry')
        check(len(audit['events']) == 20 and audit['active'] == 0, 'incomplete upstream calls')
        # Only synthetic row IDs and a marker cross the process boundary.
        replay = hits[0]
        check(replay['instance'] == 'a', 'replay must originate from A')
        save(case_dir/'input.json', dict(key_id=info['api_key_id'], race_key_id=info['api_key2_id'],
                                         marker=replay['id']))
        proof = lab.component('A09')
        check(proof['observations'] == [
            'billing_replay applied=0 matched=1',
            'billing_request_id=' + replay['request_id'],
            'billing_concurrent submissions=2 applied=1 blocked=2',
        ], 'missing concurrency proof or replayed the wrong settlement')
        after = _ledger(lab, info)
        race_after = _ledger(lab, info, second=True)
        trace.note('after', first=after, independent=race_after)
        check(settled == after and lab.ctl('mock',op='state')['events'] == audit['events'],
              'replay changed ledger or reissued HTTP request')
        check(Decimal(race_before['balance']) - Decimal(race_after['balance']) == C
              and race_after['rows'] == race_after['archive'] == 0
              and race_after['active'] == race_after['distinct_fingerprints'] == 1
              and race_after['ids'] == ['lab-race-' + lab.id], 'independent race did not apply once')
        return dict(
            ten_requests=dict(by_instance={'a':5,'b':5}, D=D, settled_seconds=elapsed, price=str(C),
                              initial=before['balance'], final=settled['balance'], amount=settled['amount'],
                              logs=settled['rows'], dedup=settled['active'], archive=settled['archive']),
            replay=dict(layer=proof['layer'], origin='a', request_id=replay['request_id'],
                        fingerprint_recomputed=True, before=settled, after=after),
            concurrent=dict(layer=proof['layer'], submissions=2, applied=1,
                            before=race_before, after=race_after))
