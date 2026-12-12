"""Evidence checks shared by targeted and full runs. Never export raw test streams."""
import hashlib
import json
import re
from datetime import datetime, timezone

from guard import ROOT, cmd, require, save, sha


def revision():
    files=cmd('git','diff','--name-only','HEAD','--','backend',cwd=ROOT).splitlines()
    files+=cmd('git','ls-files','--others','--exclude-standard','--','backend',cwd=ROOT).splitlines()
    entries={}
    for name in sorted(set(files)):
        path=ROOT/name
        require(path.suffix in ('.go','.sql') and not path.is_symlink(), 'unreviewed backend file type')
        entries[name]=sha(path) if path.exists() else 'deleted'
    payload=json.dumps(entries,sort_keys=True).encode()
    return dict(head=cmd('git','rev-parse','HEAD',cwd=ROOT),
                backend_diff_sha256=hashlib.sha256(payload).hexdigest(),files=entries)


def freeze(lab, selected):
    g0=json.loads((lab.path/'g0.json').read_text())
    started=json.loads((lab.path/'started.json').read_text())
    code=revision()
    require(g0.get('backend')==code and g0['revision']==code['head'],'backend changed since build')
    from lab import scripts
    require(started['scripts']==scripts(),'scripts changed since startup')
    params=dict(L=60,H=20,S=2,delta=3,T=65,T_rule='L + S + delta, atomic pruning on claim',
                limit=1, ws_ttl=60, ws_renew=20,probe=g0['probe'],
                caddy=dict(interval=1,timeout=1,passes=2,fails=2,max_switch_seconds=5),
                drain=30,grace=45,max_exit=32,pre_drain=2.5,ready_timeout=.75,
                normal_sse=20,normal_signal=5,long_sse=120,long_signal=62,
                K=18,D=20,C='0.00120000',input_tokens=1000,output_tokens=100,
                K_rule='L1 TTL 15s + 10% jitter + 1.5s observation; L2 invalidation required',
                D_rule='5s usage worker + 15s post-usage billing under lab load')
    frozen=dict(run_id=lab.id,start=datetime.now(timezone.utc).isoformat(),
                selected=selected,backend=code,scripts=started['scripts'],
                image=g0['services']['a']['image'],params=params)
    save(lab.path/'freeze.json',frozen)
    return frozen


# A summary of assertions is not a substitute for the raw observations.
# Timeline filenames include random suffixes to retain failed attempts.
RAW = {
    'A01': {'routes.json': ()},
    'A02': {'identity.jsonl': ('start', 'panel', 'gateway', 'revoked')},
    'A03': {f'{kind}-{n}-*.jsonl': ('holder_entered', 'waiter_queued', 'ready',
                                     'r2_queued', 'responses', 'drained')
            for kind in ('user', 'account') for n in range(1, 4)},
    'A04': {'cancel-*.jsonl': ('both_queued', 'after_close', 'drained'),
            'race-*.jsonl': ('race', 'drained'), 'go-component.json': ()},
    'A05': {'lease-*.jsonl': ('sse', 'competition_boundary', 'killed', 'claim_result',
                               'crash_drained', 'restored'), 'go-component.json': ()},
    'A06': {target+'-*.jsonl': ('cut', 'probes', 'still_cut', 'restore', 'mock')
            for target in ('redis','pg')},
    'A07': {'sse20-*.jsonl': ('created','sigterm','completed','exit','drain_markers',
                              'billing','restarted')},
    'A08': {'sse120-*.jsonl': ('created','sigterm','read_complete','exit','drain_markers','restarted'),
            'websocket-*.jsonl': ('handshake','renewal','close','release_a','exit_a','release_b','audit')},
    'A09': {'billing-*.jsonl': ('http','settled','upstream','after'), 'go-component.json': ()},
    'A10': {'scheduled-*.jsonl': ('contention','period','stopped','two_periods','claims')},
    'A11': {'single.json': (), 'scope.json': (), **{
        f'{name}-{mode}.json': () for name in ('JWT_SECRET','TOTP_ENCRYPTION_KEY')
        for mode in ('auto','skip')}},
}


def raw_files(folder, key):
    evidence = set()
    for pattern, events in RAW[key].items():
        matches = list(folder.glob(pattern))
        require(len(matches)==1, 'missing or duplicate raw evidence: '+pattern)
        path = matches[0]
        require(path.is_file() and not path.is_symlink() and path.stat().st_size,
                'empty raw evidence: '+pattern)
        if events:
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            require(set(events) <= {row['event'] for row in rows}, 'incomplete timeline: '+pattern)
            require(rows[0]['event']==('start' if key=='A02' else 'begin')
                    and rows[0]['run']==folder.parents[1].name,'foreign trace: '+pattern)
        else:
            require(json.loads(path.read_text()), 'empty JSON evidence: '+pattern)
        evidence.add(path.name)
    for when in ('before','after'):
        path = folder/f'settle-{when}.jsonl'
        require(path.is_file() and not path.is_symlink(), 'missing convergence evidence')
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        require(rows and rows[-1]['settled']==rows[-1]['expected']>0, 'incomplete convergence')
        evidence.add(path.name)
    return evidence


def check_redaction(lab):
    secrets = [s for s in lab.values().values() if len(s)==64]
    # Only public artifacts. Never inspect the private environment, binaries
    # or container logs here. Regression runs may have separate fresh IDs.
    for pattern in ('*.json','*.jsonl','summary.md','cases/**/*','unit*/*.json*','integration*/*.json*'):
        for path in lab.path.glob(pattern):
            require(not path.is_symlink(), 'unexpected evidence link')
            if path.is_file():
                raw = path.read_text()
                require(not any(s in raw for s in secrets) and not re.search(
                    r'(?i)bearer\s+[\w.-]{8,}|sk-[a-z0-9]{25,}|(?:postgres(?:ql)?|redis)://|eyJ\w{10,}\.',
                    raw), 'sensitive evidence detected')


def validate(lab,selected,results,required):
    from lab import scripts
    check_redaction(lab)
    frozen=json.loads((lab.path/'freeze.json').read_text())
    require(frozen['run_id']==lab.id and frozen['selected']==selected
            and frozen['backend']==revision() and frozen['scripts']==scripts(),
            'source, selection or scripts changed after freeze')
    # Normalize tuples in in-memory observations to their JSON representation.
    results=json.loads(json.dumps(results))
    require(results and results==json.loads((lab.path/'results.json').read_text()),
            'missing or stale case results')
    keys=set()
    for r in results:
        identity=(r['id'],r['subcase'])
        require(identity not in keys and r['run_id']==lab.id,'duplicate or foreign observation')
        keys.add(identity)
        require(r['evidence'] and r['expected'] and r['actual'],'empty evidence or observation')
        root=lab.path/'cases'/r['id']
        for entry in r['evidence']:
            file=lab.path/entry
            require(not file.is_symlink() and file.resolve().parent==root.resolve() and file.is_file()
                    and file.stat().st_size>0,'missing or foreign evidence')
    require({k for k,_ in keys}==set(selected),'missing test')
    require(all(r['status']=='PASS' for r in results),'mandatory case failed')
    for key in selected:
        require({s for k,s in keys if k==key}==required[key],'incomplete subcases for '+key)
        folder=lab.path/'cases'/key
        raws=raw_files(folder,key)
        verdict=[r for r in results if r['id']==key]
        require(json.loads((folder/'verdict.json').read_text())==verdict,'verdict mismatch')
        for item in verdict:
            require(raws <= {entry.split('/')[-1] for entry in item['evidence']},
                    'unlinked raw evidence for '+key)


def summary(lab,case,frozen,results):
    g0=json.loads((lab.path/'g0.json').read_text())
    args=' --legacy' if g0['probe']=='/health' else ''
    lines=['# Sub2API 本地实验', '',f"运行 `{lab.id}`，开始于 {frozen['start']}。",
           f"Git `{frozen['backend']['head']}`，后端差异 `{frozen['backend']['backend_diff_sha256']}`。",
           f"应用镜像 `{frozen['image']}`。",f"{g0['go']}，{g0['compose']}。",'',
           '## 冻结参数','', '```json',json.dumps(frozen['params'],indent=2),'```','',
           '## 实测记录','', '| 验收 | 子项 | 状态 | 累计耗时 ms | 证据 |','|---|---|---|---:|---|']
    for r in results:
        key=r['id']
        lines.append(f"| {key} | {r['subcase']} | {r['status']} | {r['duration_ms']} | [记录](cases/{key}/verdict.json) |")
    lines+=['','测量时钟和具体结果见各子项记录。放行还需同一版本的单元与集成回归、独立复验及资源收尾证据。通过后仅可进入隔离双机测试。','',
            '## 使用全新资源复跑','', '```sh',f'cd {ROOT}', 'lab=./deploy/multi-instance/lab.sh',
            'export RUN_ID=$("$lab" new)', f'"$lab" preflight{args} && "$lab" up && "$lab" test {case}',
            '"$lab" down', '"$lab" status','```','']
    with (lab.path/'summary.md').open('x') as f:
        f.write('\n'.join(lines))
