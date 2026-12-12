"""HTTP, SSE and per-instance dependency lifecycle acceptance."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import http.client
import json
import re
import secrets
import subprocess
import time

import fixtures
from competition import Trace, _owned_app, check
from guard import PORTS, SAFE, require
from lab import probe, wait_until


def endpoint(node, path):
    status, data = probe(node,path,timeout=1.3)
    if status:
        try:
            obj=json.loads(data)
        except ValueError:
            raise RuntimeError('probe returned non-JSON')
        check(set(obj)=={'status'} and obj['status'] in ('ok','ready','not_ready','alive'),
              'invalid probe payload')
    return status


def routed(lab,info,testid,trace):
    before=time.monotonic()
    try:
        res=fixtures.request(lab,info,'caddy',testid,timeout=3)
        status,instance=res['status'],res['instance']
    except (OSError,http.client.HTTPException):
        status,instance=0,''
    item=dict(id=testid,status=status,instance=instance,sent=before,received=time.monotonic())
    trace.note('proxy',**item)
    return item


def routing_proof(lab,trace,hits):
    mock=lab.ctl('mock',op='state')
    trace.note('mock',observed=mock)
    ids={h['id'] for h in hits}
    expected=sorted((h['id'],h['instance']) for h in hits)
    for event in ('entered','ended'):
        actual=sorted((e['id'],e['instance']) for e in mock['events']
                      if e['id'] in ids and e['event']==event)
        check(actual==expected, 'upstream instance or attempt count mismatch')


def a06(lab,case_dir):
    result={}
    for target in ('redis','pg'):
        trace=Trace(lab,target,case_dir)
        try:
            lab.ctl('mock',op='reset')
            info=fixtures.seed(lab,case='a06'+target)
            prefix=target+'-'+secrets.token_hex(4)+'-'
            hits=[]
            for node in ('a','b'):
                check(endpoint(node,'/readyz')==200,'unhealthy before injection')
                check(fixtures.request(lab,info,node,prefix+node)['status']==200,'precheck failed')
            n=0
            deadline=time.monotonic()+6
            while time.monotonic()<deadline and {h['instance'] for h in hits}!={'a','b'}:
                n+=1
                hits.append(routed(lab,info,prefix+str(n),trace))
                check(hits[-1]['status']==200,'proxy precheck failed')
                time.sleep(.1)
            require({h['instance'] for h in hits}=={'a','b'},'proxy not routing to both backends')
            fixtures.settle(lab,case_dir/('settle-before-'+target+'.jsonl'),20)
            before=lab.ctl('fault',op='state')
            require(before[target]['active']>0,'no open connections to sever')
            onset=time.monotonic()
            state=lab.ctl('fault',op='cut',target=target)
            trace.note('cut',target=target,state=state,clock=onset)
            check(state[target]['cut'] and state[target]['dropped']>before[target]['dropped'],
                  'old connections not closed')
            statuses=[endpoint('a','/livez'),endpoint('a','/readyz'),endpoint('b','/readyz')]
            trace.note('probes',codes=statuses)
            check(statuses==[200,503,200],'liveness or readiness mismatch')
            # Require a full sequence of routed calls spanning multiple probe
            # intervals, not a single lucky B hit. Count from the cut command.
            streak=[]
            while time.monotonic()-onset<5 and len(streak)<10:
                n+=1
                request=routed(lab,info,prefix+str(n),trace)
                if request['status']==200 and request['instance']=='b':
                    streak.append(request)
                else:
                    streak.clear()
                time.sleep(.12)
            check(len(streak)==10 and streak[-1]['received']-onset<=5,'removal or 10 B responses too slow')
            hits.extend(streak)
            severed=lab.ctl('fault',op='state')
            trace.note('still_cut',state=severed)
            check(severed[target]['rejected']>before[target]['rejected'],'new connections not rejected')
            check(endpoint('a','/readyz')==503 and endpoint('b','/readyz')==200,'isolation lost')
            restore=time.monotonic()
            trace.note('restore',clock=restore,state=lab.ctl('fault',op='restore',target=target))
            resumed=None
            while time.monotonic()-restore<5:
                ready=endpoint('a','/readyz')
                if ready==200:
                    n+=1
                    request=routed(lab,info,prefix+str(n),trace)
                    check(request['status']==200,'routing failed during recovery')
                    hits.append(request)
                    if request['instance']=='a':
                        resumed=request['received']-restore
                        break
                time.sleep(.1)
            check(resumed is not None and resumed<=5,'A did not return within 5s')
            routing_proof(lab,trace,hits)
            result[target]=dict(probes=statuses,first_of_ten_b=streak[0]['sent']-onset,
                                ten_b_complete=streak[-1]['received']-onset,restore_seconds=resumed,
                                timeline=trace.path.name)
        finally:
            try:
                lab.ctl('fault',op='restore',target=target)
            finally:
                trace.file.close()
    return result


def read_stream(info,rid,seconds,trace,started):
    c=http.client.HTTPConnection('127.0.0.1',PORTS['a'],timeout=45)
    events=[]
    complete=False
    created=None
    origin=time.monotonic()
    try:
        c.request('POST','/v1/responses',json.dumps(dict(model=fixtures.MODEL,
            input=[{'role':'user','content':'labid_'+rid}],stream=True,store=False)),
            {'Content-Type':'application/json','Authorization':'Bearer '+info['key']})
        response=c.getresponse()
        check(response.status==200,'SSE not admitted')
        while time.monotonic()-origin<seconds+10:
            line=response.readline()
            if not line:
                break
            if not line.startswith(b'data:'):
                continue
            if line.strip()==b'data: [DONE]':
                break
            payload=json.loads(line[5:])
            if payload['type']=='response.created':
                check(created is None and not events and payload['sequence_number']==0,
                      'missing, duplicate or out-of-order SSE start')
                created=time.monotonic()
                trace.note('created',clock=created,seq=0)
            elif payload['type']=='response.output_text.delta':
                n=len(events)+1
                check(created is not None and not complete and payload['sequence_number']==n
                      and payload['delta']==f'seq:{n}', 'gap or out-of-order SSE data')
                events.append(n)
                trace.note('delta',seq=n)
                if n==(5 if seconds==20 else 62):
                    started.set()
            elif payload['type']=='response.completed':
                check(not complete and len(events)==seconds and payload['sequence_number']==seconds+1
                      and payload['response']['status']=='completed', 'unexpected SSE completion')
                complete=True
                trace.note('completed',count=len(events),seq=payload['sequence_number'])
            elif payload['type'] in ('error','response.failed','response.incomplete'):
                raise RuntimeError('unexpected SSE failure')
    except (http.client.IncompleteRead,ConnectionResetError):
        trace.note('socket_closed')
    finally:
        c.close()
    return dict(events=events,complete=complete,started=origin,created=created,
                duration=time.monotonic()-origin)


def drain_markers(lab,owned,trace):
    # A container may have served several processes. Restrict evidence to
    # this process start and retain only the lifecycle marker names.
    p=subprocess.run(['docker','--context',lab.context,'logs','--since',
                      owned['started'],owned['container']],env=SAFE,timeout=8,
                     stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    require(p.returncode==0,'lifecycle log unavailable')
    markers=[v.decode('ascii') for v in re.findall(
        rb'\b(drain_started|usage_drain_completed|drain_completed|drain_budget_exhausted|drain_transport_error)\b',
        p.stdout)]
    trace.note('drain_markers',since=owned['started'],markers=markers)
    return markers


def ledger(lab,info):
    raw=fixtures.sql(lab,f"""SELECT balance,
        (SELECT count(*) FROM usage_billing_dedup WHERE api_key_id={info['api_key_id']}),
        (SELECT count(*) FROM usage_logs WHERE api_key_id={info['api_key_id']}),
        (SELECT coalesce(sum(actual_cost),0) FROM usage_logs WHERE api_key_id={info['api_key_id']})
        FROM users WHERE id={info['user_id']};""")
    bal,dedup,rows,amount=raw.split('|')
    return dict(balance=bal,settled=int(dedup),rows=int(rows),amount=amount)


def sse(lab,folder,seconds):
    import threading
    short=seconds==20
    trace=Trace(lab,'sse'+str(seconds),folder)
    rid='drain-'+secrets.token_hex(5)
    info=fixtures.seed(lab,case='stream'+str(seconds))
    other=fixtures.seed(lab,case='cutover')
    lab.ctl('mock',op='reset')
    lab.ctl('mock',op='set',id=rid,mode='stream',seconds=seconds)
    initial=ledger(lab,info)
    check(initial['settled']==initial['rows']==0,'not a fresh identity')
    owned=_owned_app(lab,'a')
    cid=owned['container']
    begin=threading.Event()
    hits=[]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            stream=pool.submit(read_stream,info,rid,seconds,trace,begin)
            require(begin.wait(12 if short else 72) and not stream.done(),'SSE signal checkpoint not reached')
            origin=time.monotonic()
            trace.note('sigterm',target=owned,clock=origin)
            signal=pool.submit(lab.docker,'kill','--signal=SIGTERM',cid,timeout=35)
            withdrawn=None
            n=0
            while time.monotonic()-origin<min(33,seconds+5):
                n+=1
                if withdrawn is None:
                    status=endpoint('a','/readyz')
                    trace.note('probe',code=status)
                    if status==503:
                        withdrawn=time.monotonic()-origin
                call=routed(lab,other,rid+'-route-'+str(n),trace)
                hits.append(call)
                check(call['status']==200,'request failed during drain')
                if call['sent']-origin>=2.5:
                    check(call['instance']=='b','new traffic after withdrawal window')
                if stream.done():
                    break
                time.sleep(.3 if short else .6)
            signal.result(timeout=3)
            output=stream.result(timeout=4)
            trace.note('read_complete',**output)
        check(withdrawn is not None and withdrawn<2.5,'no observable readiness withdrawal')
        code=lab.docker('wait',cid,timeout=max(.2,32-(time.monotonic()-origin)))
        elapsed=time.monotonic()-origin
        trace.note('exit',code=code,elapsed=elapsed)
        check(code=='0' and elapsed<=32,'unbounded or unclean exit')
        check(len(hits)>=10 and all(h['instance']=='b' for h in hits[-10:]),'B did not take over')
        routing_proof(lab,trace,hits)
        state=lab.ctl('mock',op='state')
        events=[e for e in state['events'] if e['id']==rid]
        check(len(events)==2 and events[0]['instance']=='a' and events[0]['event']=='entered',
              'stream routed incorrectly')
        signal_at=origin-output['started']
        markers=drain_markers(lab,owned,trace)
        result=dict(elapsed=elapsed,exit=int(code),withdrawn=withdrawn,stream=output,
                    signal_at=signal_at,markers=markers,proxy_hits=len(hits),timeline=trace.path.name)
        if not short:
            check(output['events'][:62]==list(range(1,63)) and output['duration']>=62,
                  'long stream did not cross 60 seconds')
        if short:
            check(5<=signal_at<6 and output['created']<=origin,
                  'signal not issued on fifth second of normal stream')
            check(output['complete'] and output['events']==list(range(1,21))
                  and events[1]['event']=='ended' and output['duration']>=20,
                  'normal SSE incomplete')
            check(markers==['drain_started','usage_drain_completed','drain_completed'],
                  'usage drain not completed before clean shutdown')
            after=ledger(lab,info)
            trace.note('billing',before=initial,after=after)
            check(after['settled']==after['rows']==1 and Decimal(after['amount'])>0 and
                  Decimal(initial['balance'])-Decimal(after['balance'])==Decimal(after['amount']),
                  'stream settlement not exactly once')
            result.update(before=initial,after=after)
        else:
            # An early stream cut followed by a stalled worker is not a
            # budget-limited stream. Check the stream itself within the
            # plan's two-second timing tolerance, independently of process exit.
            check(not output['complete'] and events[1]['event']=='cancelled'
                  and markers==['drain_started','drain_budget_exhausted']
                  and output['duration']-signal_at>=30-2,
                  'missing policy interruption or premature stream cutoff')
            result['reason']='drain_budget_exhausted'
        return result
    finally:
        try:
            if 'a' not in lab.running():
                lab.start('a')
            wait_until(lambda: endpoint('a','/readyz')==200,10,'A readiness after restart')
            now=_owned_app(lab,'a')
            check(now['started']!=owned['started'],'process did not restart')
            trace.note('restarted',identity=now)
            def rejoined():
                hit=routed(lab,other,'restart-'+secrets.token_hex(4),trace)
                if hit['status']==200 and hit['instance']=='a':
                    routing_proof(lab,trace,[hit])
                    return True
                return False
            wait_until(rejoined,6,'A rejoining proxy')
        finally:
            trace.file.close()


def a07(lab,case_dir):
    return {'normal_sse':sse(lab,case_dir,20)}


def a08(lab,case_dir):
    from wscheck import reconnect
    long_stream=sse(lab,case_dir,120)
    return dict(long_sse=long_stream,ws=reconnect(lab,case_dir))
