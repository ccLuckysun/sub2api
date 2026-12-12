"""Run real, compiled Go assertions inside lab B on the same internal network."""
import json
import platform
import re
import subprocess
import time

from guard import ROOT, SAFE, go_local, require, save, sha
from evidence import revision


def compile_tests(lab, tags):
    directory=lab.path/'tests'
    directory.mkdir(exist_ok=True)
    path=directory/('repository-'+tags+'.test')
    meta=path.with_suffix('.manifest.json')
    code=json.loads((lab.path/'g0.json').read_text())['backend']
    require(revision()==code, 'repository tests do not match app source')
    require(not path.is_symlink() and not meta.is_symlink(), 'unsafe component binary')
    if not path.exists():
        arch={'arm64':'arm64','x86_64':'amd64'}[platform.machine()]
        go_local('test','-c','-mod=readonly','-tags='+tags,'-trimpath','-ldflags=-s -w',
                 '-o',str(path),'./internal/repository',timeout=900,
                 env=dict(SAFE, CGO_ENABLED='0', GOOS='linux',GOARCH=arch))
        require(revision()==code, 'source changed during component compilation')
        save(meta,dict(run=lab.id,tags=tags,backend=code,sha256=sha(path)))
    require(meta.is_file() and json.loads(meta.read_text())==
            dict(run=lab.id,tags=tags,backend=code,sha256=sha(path)), 'stale component binary')
    return path


def run_go(lab, path, pattern, minutes, destination):
    lab.owned()
    cid=lab.dc('ps','-q','b')
    require(re.fullmatch('[a-f0-9]{64}',cid),'component needs a running B')
    labels=lab.docker('inspect','--format','{{index .Config.Labels "sub2lab.run"}} '
                      '{{index .Config.Labels "com.docker.compose.service"}} '
                      '{{range $k,$_ := .NetworkSettings.Networks}}{{$k}}{{end}}',cid)
    require(labels==f'{lab.id} b {lab.project}_lab','foreign test host')
    remote='/tmp/'+path.name
    digest=sha(path)
    lab.docker('cp',str(path),cid+':'+remote)
    require(lab.docker('exec',cid,'sha256sum',remote).split()[0]==digest,
            'component copy digest mismatch')
    extras=[]
    if pattern=='^TestLabA09$':
        file=lab.path/'cases/A09/input.json'
        data=json.loads(file.read_text())
        require(all(type(data[k]) is int and data[k]>0 for k in ('key_id','race_key_id'))
                and re.fullmatch('a09-[a-f0-9]{12}-a0',data['marker']),'invalid billing test arguments')
        for var,k in [('KEY','key_id'),('RACE_KEY','race_key_id'),('MARKER','marker')]:
            extras.extend(['-e',f'SUB2LAB_A09_{var}={data[k]}'])
    args=['docker','--context',lab.context,'exec','-e','SUB2LAB_RUN='+lab.id,*extras,cid,
          remote,'-test.run',pattern,'-test.count=1','-test.timeout='+str(minutes)+'m','-test.v']
    before=time.monotonic()
    p=subprocess.run(args,cwd=ROOT,env=SAFE,capture_output=True,timeout=minutes*60+15)
    # Only Go test names and the numeric status survive the raw test stream.
    out=p.stdout.decode(errors='replace')
    tests=re.findall(r'^\s*--- (PASS|FAIL|SKIP): ([\w./-]+) \(',out,re.M)
    proof=dict(layer='Go repository in isolated container B',binary=digest,
               filter=pattern,exit=p.returncode,seconds=round(time.monotonic()-before,3),
               tests=[dict(status=status,name=name) for status,name in tests])
    proof['observations']=re.findall(r'(?:user|account) (?:wait_sequence=\[[0-9 ]+\]|slot_late_refresh=(?:true|false) wait_late_refresh=(?:true|false) successor_intact=(?:true|false))',out)
    if pattern=='^TestLabA09$':
        proof['observations']=re.findall(r'billing_(?:request_id=client:[a-f0-9-]{36}|replay applied=\d+ matched=\d+|concurrent submissions=\d+ applied=\d+ blocked=\d+)',out)
    save(destination,proof)
    if not tests:
        raise RuntimeError('BLOCKED: zero parsed component assertions')
    if p.returncode!=0 or any(status!='PASS' for status,_ in tests):
        raise RuntimeError('failed component assertion '+pattern)
    return proof


def component(lab,case):
    require(case in ('A04','A05','A09'),'unknown component')
    test='TestLab'+case
    proof=run_go(lab,compile_tests(lab,'labtest'),'^'+test+'$',2,
                 lab.path/'cases'/case/'go-component.json')
    require(any(t['name']==test for t in proof['tests']),'missing component')
    if case in ('A04','A05'):
        expected=('wait_sequence=[2 1 1 0]' if case=='A04' else
                  'slot_late_refresh=false wait_late_refresh=false successor_intact=true')
        require(proof['observations']==[kind+' '+expected for kind in ('user','account')],
                'missing or incorrect user/account component evidence')
    return proof


def integration(lab, pattern='^TestConcurrencyCacheSuite$'):
    import fixtures
    # Repository tests get a new database, never the DB used for lab API requests.
    binary=compile_tests(lab,'integration,labtest')
    fixtures.sql(lab,'CREATE DATABASE regression_'+lab.id+';')
    return run_go(lab,binary,pattern,15,lab.path/'integration.json')
