"""A10: exercise the two actual minute runners, their PG claims and mock effects."""
import json
import re
import secrets
import subprocess
import time

from competition import Trace, _owned_app, check
from fixtures import seed, sql
from guard import SAFE, require
from lab import probe, wait_until


def _contest(lab, plan):
    # Hold just the new synthetic row across the first scheduled scan. A plain
    # SELECT by either runner sees the same committed due time. Release when two
    # claim statements are actually blocked, never after a guessed sleep.
    # Only the count and timestamps leave Postgres. The psql session is private
    # and ON_ERROR_STOP closes/rolls it back on any error or statement timeout.
    return json.loads(sql(lab, rf"""
SET statement_timeout = '5s';
SET lock_timeout = '2s';
UPDATE scheduled_test_plans SET enabled=true,
       next_run_at=date_trunc('minute',clock_timestamp())+interval '1 minute'
WHERE id={plan} AND NOT enabled;
BEGIN;
SET LOCAL idle_in_transaction_session_timeout = '5s';
SET LOCAL statement_timeout = '80s';
SELECT id FROM scheduled_test_plans WHERE id={plan} AND enabled FOR UPDATE \gset
CREATE TEMP TABLE barrier AS
    SELECT next_run_at AS due, clock_timestamp() AS locked,
           0::integer AS contenders, NULL::timestamptz AS contested
    FROM scheduled_test_plans WHERE id={plan};
DO $barrier$
DECLARE
    stop_at timestamptz;
    n integer;
BEGIN
    SELECT due + interval '18 seconds' INTO stop_at FROM barrier;
    LOOP
        PERFORM pg_stat_clear_snapshot();
        WITH RECURSIVE blocked(pid) AS (
            SELECT pg_backend_pid()
            UNION
            SELECT a.pid FROM pg_stat_activity a JOIN blocked b
              ON b.pid=ANY(pg_blocking_pids(a.pid))
            WHERE a.datname=current_database() AND a.usename=current_user
              AND a.state='active' AND a.wait_event_type='Lock'
              AND strpos(a.query,'/*scheduled_test_claim*/')>0
        )
        SELECT count(*)-1 INTO n FROM blocked;
        EXIT WHEN n>=2 OR clock_timestamp()>=stop_at;
        PERFORM pg_sleep(0.1);
    END LOOP;
    UPDATE barrier SET contenders=n,contested=clock_timestamp();
END;
$barrier$;
COMMIT;
SELECT json_build_object('period',extract(epoch FROM due)::bigint,'contenders',contenders,
    'fixture_locked',extract(epoch FROM locked),'contested',extract(epoch FROM contested),
    'fixture_released_by',extract(epoch FROM clock_timestamp())) FROM barrier;
"""))


def _claims(lab, cid, plan, since):
    # The Docker log contains unrelated and potentially sensitive data. Keep
    # only the fixed claim fields for this synthetic ID, never the source lines.
    proc = subprocess.run(['docker', '--context', lab.context, 'logs', '--since', str(since), cid],
                          env=SAFE, timeout=10, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    require(proc.returncode == 0, 'claim outcomes unavailable')
    rows = re.findall(rb'\[ScheduledTestRunner\] claim plan=(\d+) period_us=(\d+) '
                      rb'attempt_us=(\d+) elapsed_us=(\d+) outcome=(won|lost|error)\b', proc.stdout)
    return [dict(plan=plan, period_us=int(period), attempt_us=int(attempt),
                 elapsed_us=int(elapsed), outcome=result.decode('ascii'))
            for pid, period, attempt, elapsed, result in rows if int(pid) == plan]


def _snapshot(lab, plan):
    return json.loads(sql(lab, f"""
SET statement_timeout='4s';
SELECT json_build_object(
    'clock',extract(epoch FROM clock_timestamp()),'enabled',enabled,
    'claimed',extract(epoch FROM last_run_at),'next',extract(epoch FROM next_run_at),
    'results',coalesce((SELECT json_agg(json_build_object(
       'started',extract(epoch FROM started_at),'finished',extract(epoch FROM finished_at),
       'success',status='success') ORDER BY id)
       FROM scheduled_test_results WHERE plan_id={plan}), '[]'::json))
FROM scheduled_test_plans WHERE id={plan};
"""))


def _observe(lab, trace, plan, marker, first, periods):
    due = first + 60 * (periods - 1)
    deadline = time.monotonic() + 78
    while True:
        state = _snapshot(lab, plan)
        if len(state['results']) >= periods or state['clock'] >= due + 30 or time.monotonic() >= deadline:
            break
        time.sleep(min(2, max(0.25, due + 9 - state['clock'])))
    mock = lab.ctl('mock', op='state')
    trace.note('period', due=due, state=state, mock=mock)
    check(state['enabled'] and state['next'] == due + 60 and due <= state['claimed'] < due + 60,
          'missing or incorrect next period')
    check(len(state['results']) == periods and len(mock['events']) == 2 * periods
          and mock['active'] == 0, 'incorrect effect or stored result count')
    entered, ended = mock['events'][-2:]
    result = state['results'][-1]
    check(result['success'] and due <= result['started'] <= result['finished'] < due + 60,
          'scheduled account probe did not succeed in period')
    check(entered['id'] == ended['id'] == marker and entered['event'] == 'entered'
          and ended['event'] == 'ended' and entered['attempt'] == ended['attempt']
          and entered['instance'] == ended['instance'] and entered['instance'] in ('a', 'b')
          and due <= entered['ts'] <= ended['ts'] < due + 60, 'invalid mock effect')
    return dict(period=due, instance=entered['instance'], entered=entered['ts'],
                attempt=entered['attempt'], result=result, next_period=state['next'])


def a10(lab, case_dir):
    trace = Trace(lab, 'scheduled', case_dir)
    marker = 'a10-' + secrets.token_hex(8)
    plan = stopped = None
    try:
        owners = {node: _owned_app(lab, node) for node in ('a', 'b')}
        require(sql(lab, 'SELECT count(*) FROM scheduled_test_plans WHERE enabled;') == '0',
                'unexpected existing scheduled work')
        account = seed(lab, case='a10')['account_id']
        plan = int(sql(lab, f"""
SET statement_timeout='5s';
INSERT INTO scheduled_test_plans(account_id,model_id,cron_expression,enabled,auto_recover)
VALUES ({account},'labid_{marker}','* * * * *',false,false) RETURNING id;
"""))
        trace.note('fixture', plan=plan, task='ScheduledTestRunnerService', identities=owners,
                   marker=marker, clock='Docker app, PostgreSQL and mock use Unix timestamps',
                   claim='PostgreSQL conditional UPDATE', deadline_seconds=5,
                   lock_ttl='transaction end', period_seconds=60, tick_offset_seconds=10)
        barrier = _contest(lab, plan)
        trace.note('contention', **barrier)
        require(barrier['contenders'] == 2, 'missing concurrent claim window')
        first = barrier['period']
        check(barrier['fixture_locked'] < first + 10 <= barrier['contested']
              <= barrier['fixture_released_by'] < first + 60, 'invalid contention timing')
        win = _observe(lab, trace, plan, marker, first, 1)
        winner = win['instance']
        survivor = 'b' if winner == 'a' else 'a'
        require(_owned_app(lab, winner) == owners[winner], 'winner identity changed')
        stopped = winner
        lab.stop(winner)
        state = _snapshot(lab, plan)
        trace.note('stopped', node=winner, state=state)
        check(winner not in lab.running() and win['entered'] <= state['clock'] < first + 60,
              'winner did not stop during the same period')
        takeover = _observe(lab, trace, plan, marker, first, 2)
        check(takeover['instance'] == survivor and takeover['attempt'] != win['attempt'],
              'no takeover in first eligible period')

        # Keep both complete minute windows under observation; disable the plan
        # at the boundary, before the third :10 tick. Use the database clock.
        end = first + 120
        deadline = time.monotonic() + 65
        while True:
            clock = float(sql(lab, 'SELECT extract(epoch FROM clock_timestamp());'))
            if clock >= end:
                break
            require(time.monotonic() < deadline, 'period boundary not observed')
            time.sleep(min(3, end - clock))
        final = _snapshot(lab, plan)
        sql(lab, f"SET statement_timeout='5s'; UPDATE scheduled_test_plans SET enabled=false WHERE id={plan};")
        mock = lab.ctl('mock', op='state')
        trace.note('two_periods', state=final, mock=mock)
        check(final['enabled'] and final['next'] == end and end <= final['clock'] < end + 10
              and len(final['results']) == 2 and len(mock['events']) == 4 and mock['active'] == 0,
              'late duplicate effect or unexpected period')
        check(_owned_app(lab, survivor) == owners[survivor] and winner not in lab.running(),
              'survivor restarted or winner returned')
        claims = {n: _claims(lab, ident['container'], plan, first - 1)
                  for n, ident in owners.items()}
        trace.note('claims', by_instance=claims)
        for node, outcomes in ((winner, ['won']), (survivor, ['lost', 'won'])):
            rows = claims[node]
            require(rows, 'missing runner attempts')
            check([r['outcome'] for r in rows] == outcomes, 'incorrect claim outcomes')
            for i, row in enumerate(rows):
                period_us = (first + 60 * i) * 1_000_000
                check(row['period_us'] == period_us and
                      period_us <= row['attempt_us'] < period_us + 60_000_000
                      and 0 <= row['elapsed_us'] < 5_000_000, 'claim outside correct period or budget')
        return dict(competition=dict(plan=plan, claims=claims, barrier=barrier, winner=win,
                                     lock='row lock until commit', claim_timeout_ms=5000, effects=1),
                    takeover=dict(plan=plan, stopped_at=state['clock'], survivor=takeover, effects=1,
                                  elapsed_ms=round((takeover['entered'] - state['clock']) * 1000),
                                  observed_through=final['clock']))
    finally:
        try:
            if plan is not None:
                sql(lab, f"SET statement_timeout='5s'; UPDATE scheduled_test_plans SET enabled=false WHERE id={plan};")
        finally:
            try:
                if stopped and stopped not in lab.running():
                    lab.start(stopped)
                    wait_until(lambda: probe(stopped, '/readyz')[0] == 200, 10, 'A10 winner readiness')
            finally:
                trace.file.close()
