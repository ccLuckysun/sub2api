"""One append-free directory per run. Only declared observations may pass."""
import importlib
import json
import time
import traceback
from pathlib import Path

from guard import require, save
import fixtures
import evidence

CASES = {
    'A01': ('acceptance', 'same image, direct A/B, 20/20 successful round-robin business calls on both'),
    'A02': ('identity', 'bidirectional login, revocation bound, active control and 2FA'),
    'A03': ('competition', 'three user and three account rounds with peak one'),
    'A04': ('competition', 'cancel twice, finish one waiter and race for final slot'),
    'A05': ('competition', 'renew beyond L and reclaim by T after SIGKILL'),
    'A06': ('drain', 'isolate Redis and PG independently and rejoin within 5s'),
    'A07': ('drain', 'complete 20s stream and one settlement with TERM at 5s'),
    'A08': ('drain', 'exit by 32s and reconnect WS on B'),
    'A09': ('billing', 'exact 10C delta, sequential and concurrent settlement replay'),
    'A10': ('leader', 'two contenders, one effect per period, takeover'),
    'A11': ('compat', 'single instance compatible, missing shared keys rejected, scope and pool budget; release requires separate Go regression evidence'),
}


def a01(lab, case_dir):
    identities = {}
    proof = json.loads((lab.path/'g0.json').read_text())
    for name in ('a','b'):
        cid = lab.dc('ps','-q',name)
        fmt = '{{.Image}} {{.State.Pid}} {{.State.StartedAt}}'
        image, pid, started = lab.docker('inspect','--format',fmt,cid).split()
        require(image == proof['services'][name]['image'] and int(pid)>0,'image or process mismatch')
        identities[name] = dict(container=cid, image=image, pid=pid, started=started)
    require(identities['a']['pid']!=identities['b']['pid'],'identical process IDs')
    info = fixtures.seed(lab,case='a01')
    hits = []
    for n,node in enumerate(['a','b']+['caddy']*20):
        rid = 'a01-'+str(n)
        r = fixtures.request(lab,info,node,rid)
        hits.append(dict(id=rid,node=node,status=r['status'],instance=r['instance'],ts=time.time()))
        require(r['status']==200 and r['instance'] in ('a','b'),'routing failed')
    state = lab.ctl('mock',op='state')
    save(case_dir/'routes.json',dict(hits=hits,processes=identities,upstream=state))
    for event in ('entered','ended'):
        observed = [(e['id'],e['instance']) for e in state['events'] if e['event']==event]
        require(observed==[(h['id'],h['instance']) for h in hits],'route mismatch at mock')
    counts = {k:sum(h['instance']==k for h in hits[2:]) for k in identities}
    require(min(counts.values())>0,'one backend only')
    return {'routes':dict(direct=2,via_proxy=counts)}


def run(lab, case):
    groups={'concurrency':['A03','A04','A05'],'drain':['A06','A07','A08'],
            'business':['A01','A02','A09','A10','A11'],'all':list(CASES)}
    selected = groups.get(case,[case])
    require(not (lab.path/'results.json').exists(),'use a new RUN_ID')
    frozen=evidence.freeze(lab, selected)
    directory=lab.path/'cases'
    directory.mkdir()
    results=[]
    required={'A01':{'routes'}, 'A03':{f'{k}-{i}' for k in ('user','account') for i in range(1,4)},
              'A04':{'cancel','race','duplicate_cleanup'},'A05':{'renewal','crash','late_owner'},
              'A06':{'redis','pg'},'A07':{'normal_sse'},'A08':{'long_sse','ws'},
              'A02':{'jwt','revocation','totp'},'A09':{'ten_requests','replay','concurrent'},
              'A10':{'competition','takeover'},'A11':{'single','missing_keys','scope'}}
    for key in selected:
        mod, expected = CASES[key]
        folder=directory/key
        folder.mkdir()
        start=time.monotonic()
        def record(subcase,status,actual,reason):
            results.append(dict(id=key,subcase=subcase,run_id=lab.id,status=status,
                                expected=expected,actual=actual,duration_ms=round((time.monotonic()-start)*1000),
                                evidence=[str(p.relative_to(lab.path)) for p in sorted(folder.rglob('*'))
                                          if p.is_file() and p.stat().st_size],reason=reason))
        try:
            lab.restore()
            fixtures.settle(lab,folder/'settle-before.jsonl',frozen['params']['D'])
            lab.ctl('mock',op='reset')
            execute=getattr(importlib.import_module(mod),key.lower())
            observation=execute(lab,folder)
            fixtures.settle(lab,folder/'settle-after.jsonl',frozen['params']['D'])
            evidence.raw_files(folder, key)
            require(type(observation) is dict and observation,'empty observations')
            if key in required:
                require(set(observation)==required[key],'required subcases missing')
            save(folder/'observations.json',observation)
            for subcase,actual in observation.items():
                require(actual,'missing observation')
                record(subcase,'PASS',actual,'')
        except Exception as exc:
            frames=[(f.name,f.lineno) for f in traceback.extract_tb(exc.__traceback__)]
            status='BLOCKED' if isinstance(exc,(ModuleNotFoundError,AttributeError)) or str(exc).startswith('BLOCKED:') else 'FAIL'
            reason=str(exc) if type(exc) is RuntimeError else type(exc).__name__
            save(folder/'failure.json',dict(reason=reason,frames=frames))
            record('incomplete',status,dict(frames=frames),reason)
        save(folder/'verdict.json',[item for item in results if item['id']==key])
        print(key,results[-1]['status'],results[-1]['reason'],flush=True)
    save(lab.path/'results.json',results)
    evidence.summary(lab,case,frozen,results)
    evidence.validate(lab,selected,results,required)
