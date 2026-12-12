"""Real startup matrix, on the isolated app image and private project only."""
import json
import re
import secrets
import subprocess
from contextlib import contextmanager

import fixtures
from guard import SAFE, ROOT, cmd, require, save
from competition import check
from lab import probe, wait_until


@contextmanager
def boot(lab, unset, auto=False):
    require(set(unset)<=set(['JWT_SECRET','TOTP_ENCRYPTION_KEY','MULTI_INSTANCE_ENABLED']),
            'unexpected environment override')
    # B has no persisted admin config. Each process has a fresh writable layer
    # for DATA_DIR. No host mounts and no global or external volume are added.
    script='set -eu; unset '+' '.join(unset)+'; mkdir /tmp/lab-data; export DATA_DIR=/tmp/lab-data; exec /app/server'
    cid=lab.dc('run','-d','--no-deps','--use-aliases','--entrypoint','/bin/sh',
               '-e','SKIP_SETUP='+('false' if auto else 'true'),
               '-e','AUTO_SETUP='+('true' if auto else 'false'),'b','-c',script)
    require(re.fullmatch('[a-f0-9]{64}',cid),'bad one-off ID')
    fmt='{{index .Config.Labels "sub2lab.run"}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}'
    identity=lab.docker('inspect','--format',fmt,cid).split()
    require(identity[:3]==[lab.id,lab.project,'b'] and identity[3:] in ([],[lab.project+'_lab']),
            'foreign process')
    try:
        yield cid
    finally:
        if lab.docker('inspect','--format','{{.State.Running}}',cid)=='true':
            lab.docker('stop','-t','45',cid)
        lab.docker('rm',cid)


def single(lab):
    info=fixtures.seed(lab,case='single')
    with boot(lab,['MULTI_INSTANCE_ENABLED','JWT_SECRET','TOTP_ENCRYPTION_KEY']) as cid:
        wait_until(lambda: probe('b','/readyz')[0]==200,30,'single instance failed')
        address=lab.docker('inspect','--format','{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}',cid)
        lab.ctl('mock',op='peer',instance='b',address=address)
        status,data=probe('b','/health')
        check(status==200 and json.loads(data)=={'status':'ok'},'incompatible /health')
        check(probe('a','/health')[0]==0,'A still running')
        rid='single-'+secrets.token_hex(5)
        result=fixtures.request(lab,info,'b',rid)
        check(result['status']==200,'single request failed')
        audit=lab.ctl('mock',op='state')
        events=[(e['event'],e['instance']) for e in audit['events'] if e['id']==rid]
        check(events==[('entered','b'),('ended','b')],'single request not proven')
        return dict(active=1,health=status,body=json.loads(data),business=result['status'],upstream=events)


def missing(lab,name,auto):
    with boot(lab,[name],auto) as cid:
        wait_until(lambda: lab.docker('inspect','--format','{{.State.Running}}',cid)=='false',
                   12,'missing key did not prevent startup')
        code=int(lab.docker('inspect','--format','{{.State.ExitCode}}',cid))
        logs=subprocess.run(['docker','--context',lab.context,'logs',cid],env=SAFE,timeout=8,
                            stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        marker='multi-instance requires '+name
        check(0<code<125 and logs.returncode==0 and marker.encode() in logs.stdout,
              'missing key rejection not proven for '+name)
        return dict(removed=name,auto_setup=auto,exit=code,diagnostic=marker)


def a11(lab,case_dir):
    lab.owned()
    pools={node:int(lab.dc('exec','-T',node,'sh','-ec','printf "%s" "$DATABASE_MAX_OPEN_CONNS"'))
           for node in ('a','b')}
    lab.dc('stop','caddy','a','b',timeout=60)
    try:
        check(not set(lab.running()).intersection(('a','b','caddy')),'previous app still running')
        profile=single(lab)
        save(case_dir/'single.json',profile)
        failures={}
        for name in ('JWT_SECRET','TOTP_ENCRYPTION_KEY'):
            for auto in (False,True):
                mode='auto' if auto else 'skip'
                item=missing(lab,name,auto)
                failures[name+'-'+mode]=item
                save(case_dir/(name+'-'+mode+'.json'),item)
        require(not cmd('git','diff','--check',cwd=ROOT),'unclean diff')
        changed=cmd('git','status','--short','-uall',cwd=ROOT).splitlines()
        require(all(row.split()[-1].startswith(('backend/','docs/multi-instance-','deploy/multi-instance/'))
                    or row.split()[-1]=='.gitignore' for row in changed),'unrelated edits')
        max_connections=int(fixtures.sql(lab,'SHOW max_connections;'))
        check(min(pools.values())>0 and sum(pools.values())+10<=max_connections,'PG connection pool budget')
        scope=dict(files=changed,max_connections=max_connections,reserved=10,per_backend=pools,
                   regression='separate mandatory same-candidate unit and integration reports')
        save(case_dir/'scope.json',scope)
        return dict(single=profile,missing_keys=failures,scope=scope)
    finally:
        for node in ('a','b','caddy'):
            lab.start(node)
