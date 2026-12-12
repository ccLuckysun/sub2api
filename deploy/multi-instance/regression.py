"""Compile on the Mac, run Go test binaries on the internal Compose network."""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tarfile
import time

from guard import HERE, ROOT, SAFE, cmd, require, save
from lab import Runtime, scripts
from evidence import revision
from competition import _owned_app
import fixtures

EXTERNAL=['TestJA3Fingerprint','TestAllProfiles','TestDialerBasicConnection']


def prepare(lab,cid):
    base=lab.path/'test-source.tar'
    names=cmd('git','ls-files','-co','--exclude-standard','--','backend',cwd=ROOT).splitlines()
    with tarfile.open(base,'x') as tar:
        goroot=Path(cmd('go','env','GOROOT',cwd=ROOT/'backend',env=dict(SAFE,GOPROXY='off')))
        tar.add(goroot/'lib/time/zoneinfo.zip',arcname='sub2reg/zoneinfo.zip',recursive=False)
        for name in sorted(set(names)):
            path=ROOT/name
            if not path.is_file() or path.is_symlink():
                continue
            if (path.suffix not in {'.go','.sql','.mod','.sum','.txt','.json','.proto','.md','.html'}
                    and path.name!='VERSION' and 'testdata' not in path.parts):
                continue
            require(not path.name.startswith('.env') and path.is_relative_to(ROOT/'backend'),
                    'unapproved test fixture')
            tar.add(path,arcname='sub2reg/'+name,recursive=False)
    with base.open('rb') as f:
        subprocess.run(['docker','--context',lab.context,'cp','-',cid+':/tmp'],
                       check=True,env=SAFE,stdin=f,capture_output=True)
    base.unlink()
    # Direct tests do not depend on production traffic or live API processes.
    fixtures.sql(lab,'CREATE DATABASE regression_'+lab.id+';')


def run(lab,mode,pattern=None):
    require(mode in ('unit','integration'),'unknown regression suite')
    proof=lab.verify()
    before=revision()
    require(json.loads((lab.path/'g0.json').read_text())['backend']==before,'stale regression build')
    tools=scripts()
    cid=_owned_app(lab,'b')['container']
    if not (lab.path/'test-runtime.json').exists():
        prepare(lab,cid)
        save(lab.path/'test-runtime.json',dict(container=cid,run_id=lab.id))
    require(json.loads((lab.path/'test-runtime.json').read_text())['container']==cid,'runtime changed')
    suite=mode+('-focused' if pattern else '')
    path=lab.path/suite
    path.mkdir()
    flags=['-mod=readonly','-p=1','-json','-count=1','-timeout=12m','-trimpath',
           '-skip=^('+'|'.join(EXTERNAL)+')$','-exec='+str(HERE/'go-exec')]
    if pattern:
        flags.append('-run='+pattern)
    env=dict(SAFE, CGO_ENABLED='0', GOMAXPROCS='4', GOOS='linux',
             GOARCH={'arm64':'arm64','x86_64':'amd64'}[platform.machine()],
             GOPROXY='off', GOFLAGS=' '.join(flags), SUB2LAB_RUN=lab.id,
             SUB2LAB_MODE=mode, SUB2LAB_TARGET=cid, CI='')
    args=['make','-C','backend','test-'+mode]
    if mode=='unit':
        # The Ent schema suite invokes Go during the test. Use the Mac toolchain
        # offline under a process-local profile, with no inherited user settings.
        flags=[f for f in flags if not f.startswith(('-exec=','-trimpath'))]
        flags.append('-exec='+str(HERE/'go-unit'))
        home=path/'home'
        home.mkdir()
        env=dict(SAFE,HOME=str(home),GOFLAGS=' '.join(flags),GOPROXY='off',
                 GOMAXPROCS='4',GOPATH=cmd('go','env','GOPATH'),GOCACHE=cmd('go','env','GOCACHE'))
        args=['/usr/bin/sandbox-exec','-f',str(HERE/'unit.sb'),*args]
    start=time.monotonic()
    seen=set()
    tests=Counter()
    packages=Counter()
    skips=[]
    failures=[]
    build=[]
    locations=defaultdict(set)
    with (path/'events.jsonl').open('x') as events:
        with subprocess.Popen(args,cwd=ROOT,env=env,stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT,text=True,errors='replace') as p:
            for line in p.stdout:
                try:
                    row=json.loads(line)
                except ValueError:
                    if 'failed' in line.lower() or 'invalid' in line.lower() or 'unknown' in line.lower():
                        print('Non-JSON build diagnostic received',flush=True)
                    continue
                if not isinstance(row,dict):
                    continue
                action=row.get('Action')
                pkg=row.get('Package',row.get('ImportPath','')).split('sub2api/')[-1]
                name=row.get('Test','')
                if action=='build-output':
                    detail=row.get('Output','')
                    if re.search(r'\.go:\d+:',detail):
                        # Compiler diagnostics only, never test output or raw logs.
                        loc=re.findall(r'[a-zA-Z0-9_-]+[.]go:[0-9]+',detail)
                        print('Build issue at',loc,flush=True)
                        build.extend(loc)
                if action=='output':
                    if name:
                        locations[(pkg,name)].update(re.findall(r'\b[\w-]+\.go:\d+',row.get('Output','')))
                    continue
                if action not in ('pass','skip','fail'):
                    continue
                item=dict(package=pkg,name=name,status=action,duration=row.get('Elapsed',0))
                if name:
                    tests[action]+=1
                    if action=='pass':
                        seen.add(name)
                    if action=='skip':
                        item['locations']=sorted(locations[(pkg,name)])
                        skips.append(item)
                else:
                    packages[action]+=1
                    print(pkg,action,dict(tests),flush=True)
                if action=='fail':
                    item['locations']=sorted(locations[(pkg,name)])
                    failures.append(item)
                    print('FAILED',pkg,name,item['locations'][:4],flush=True)
                events.write(json.dumps(item)+'\n')
            rc=p.wait()
    expected='TestConcurrencyCacheSuite' if mode=='integration' else 'TestLifecycleDrainSharesBudget'
    unchanged=revision()==before and scripts()==tools
    summary=dict(backend=before,scripts=tools,image=proof['services']['b']['image'],
                 sources_unchanged=unchanged,expected_test_seen=expected in seen,command=args,flags=flags,run_id=lab.id,mode=mode,exit=rc,tests=tests,
                 packages=packages,failures=failures,skips=skips,compile_errors=build,
                 excluded_external=EXTERNAL,duration=time.monotonic()-start)
    save(path/'summary.json',summary)
    print(suite,rc,dict(tests),len(failures))
    require(unchanged,'source changed during regression')
    require(rc==0 and tests['pass']>0 and not failures and not build
            and (pattern or expected in seen),'regression failed')


if __name__=='__main__':
    run(Runtime(os.environ['RUN_ID']),*sys.argv[1:])
