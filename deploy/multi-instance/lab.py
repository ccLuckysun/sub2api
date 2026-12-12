"""Local-only lab. The only persistent input is a run ID, never a connection string."""
import argparse
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import time
import http.client

from evidence import revision
from guard import FILES, HERE, ROOT, SAFE, VOLUMES, PORTS, Lab, go_local, cmd, require, save, sha


def wait_until(f, seconds, description):
    deadline = time.monotonic() + seconds
    while True:
        if f():
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('timeout: ' + description)
        time.sleep(.2)


def probe(node, path, timeout=2):
    conn = http.client.HTTPConnection('127.0.0.1', PORTS[node], timeout=timeout)
    try:
        conn.request('GET', path)
        r = conn.getresponse()
        return r.status, r.read().decode()
    except (OSError, http.client.HTTPException):
        return 0, ''
    finally:
        conn.close()


def scripts():
    return {p.name: sha(p) for p in HERE.iterdir() if p.is_file() and not p.name.startswith('.')}


class Runtime(Lab):
    def build(self):
        arch = {'arm64':'arm64', 'x86_64':'amd64'}[platform.machine()]
        b = self.path / 'build'
        b.mkdir()
        mod = ROOT/'backend'
        env = dict(SAFE, GOOS='linux', GOARCH=arch, CGO_ENABLED='0')
        commit = cmd('git','rev-parse','HEAD')
        go_local('build','-mod=readonly','-buildvcs=false','-trimpath',
            '-ldflags=-s -w -X main.Commit='+commit,'-o',str(b/'server'),'./cmd/server',
            timeout=1200, env=env)
        for f, dest in ((HERE/'Dockerfile.lab','Dockerfile'),
                        (mod/'resources/model-pricing/model_prices_and_context_window.json',
                         'model_prices_and_context_window.json')):
            require(f.is_file() and not f.is_symlink(), 'unsafe build file')
            shutil.copyfile(f,b/dest)
        self.docker('build','--label','org.opencontainers.image.revision='+commit,'--network=none','--provenance=false','-t','sub2lab:'+self.id,
                    str(b),timeout=300)

    def init(self, legacy):
        require(not self.path.exists(), 'run directory already exists')
        self.prepare('/health' if legacy else '/readyz')
        before=revision()
        self.build()
        require(before==revision(),'backend changed during compilation')
        save(self.path/'g0.json',dict(self.preflight(),backend=before))

    def verify(self, fresh=False):
        old = json.loads((self.path/'g0.json').read_text())
        now = json.loads(json.dumps(self.preflight(fresh)))
        for k in ('run','project','context','endpoint','services','network','manifest','probe'):
            require(old[k]==now[k], 'preflight drift '+k)
        for name in FILES.values():
            p = HERE/name
            require(p.is_file() and not p.is_symlink(), 'missing or unsafe runtime file')
        self.values()
        return now

    def owned(self):
        result = {}
        for obj in ('volume','network','container'):
            ids = self.docker(obj,'ls','-q', *(['-a'] if obj=='container' else []),
                              '--filter','name='+self.project).splitlines()
            if not ids:
                result[obj] = []
                continue
            fmt = '{{json .Labels}}' if obj!='container' else '{{json .Config.Labels}}'
            labels = self.docker(obj,'inspect','--format',fmt,*ids).splitlines()
            require(len(labels)==len(ids),'resource disappeared')
            for line in labels:
                d = json.loads(line) or {}
                require(d.get('sub2lab.run')==self.id and d.get('com.docker.compose.project')==self.project,
                        'foreign '+obj)
            result[obj] = ids
        return result

    def ctl(self, service, **params):
        require(service in ('mock','fault'), 'invalid control target')
        raw = self.dc('exec','-T',service,'python','/'+service+'.py','ctl',
                      data=json.dumps(params)+'\n',timeout=8)
        state = json.loads(raw)
        require(state.get('ok') is True, 'control failed: '+service)
        return state

    def component(self,case):
        import components
        return components.component(self,case)

    def redis(self, *args):
        return self.dc('exec','-T','redis','sh','-ec',
                       'export REDISCLI_AUTH="$REDIS_PASSWORD"; exec redis-cli --raw "$@"',
                       'redis',*map(str,args),timeout=6)

    def stop(self, name):
        require(name in ('a','b'), 'not an app')
        self.dc('stop', name, timeout=55)

    def start(self, name):
        require(name in ('a','b','caddy'), 'not a public service')
        self.dc('up','--no-deps','-d',name)
        if name in ('a','b'):
            cid=self.dc('ps','-q',name)
            fmt='{{index .Config.Labels "sub2lab.run"}} {{index .Config.Labels "com.docker.compose.service"}} {{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{$v.IPAddress}}{{end}}'
            peer=self.docker('inspect','--format',fmt,cid).split()
            require(len(peer)==4 and peer[:3]==[self.id,name,self.project+'_lab'],'unknown upstream peer')
            self.ctl('mock',op='peer',instance=name,address=peer[3])
        path = self.values()['PROBE']
        wait_until(lambda: probe(name, path)[0] == 200, 80, 'health '+name)

    def running(self):
        return self.dc('ps','--status','running','--services').splitlines()

    def restore(self):
        for target in ('pg','redis'):
            s = self.ctl('fault',op='restore',target=target)
            require(not s[target]['cut'],'fault remains active')

    def down(self):
        self.owned()
        try:
            if 'fault' in self.running():
                self.restore()
        finally:
            import relay
            try:
                relay.stop(self)
            finally:
                self.dc('stop',timeout=120)
        require(not self.running(), 'containers still running')

    def clean(self):
        resources = self.owned()
        require(not self.running(), 'stop services first')
        require(all(v in {self.project+'_'+k for k in VOLUMES} for v in resources['volume']),
                'unexpected volume')
        self.dc('down','--volumes',timeout=120)
        require(not any(self.owned().values()), 'residual resources')

    def up(self, solo=False):
        proof = self.verify(fresh=True)
        save(self.path/'started.json',dict(scripts=scripts(), clock='unix', start=time.time(),
                                          binary=sha(self.path/'build/server'),g0=proof))
        self.dc('up','-d','pg','redis','mock','fault')
        def ready():
            try:
                return (self.redis('PING')=='PONG' and
                        'accepting connections' in self.dc('exec','-T','pg','pg_isready','-U','lab','-d','lab')
                        and self.ctl('fault',op='state')['ok'] and self.ctl('mock',op='state')['ok'])
            except RuntimeError:
                return False
        wait_until(ready, 60, 'isolated dependencies')
        net = self.docker('network','inspect',self.project+'_lab','--format','{{.Internal}}')
        require(net=='true','network mismatch')
        self.owned()
        import fixtures
        tables = fixtures.sql(self, "SELECT count(*) FROM pg_tables WHERE schemaname='public';")
        redis_size = self.redis('DBSIZE')
        require(tables=='0' and redis_size=='0','dependencies are not empty')
        save(self.path/'empty.json',dict(sampled_before='app startup',sampled_at=time.time(),pg_public_tables=int(tables),redis_keys=int(redis_size),
             max_connections=int(fixtures.sql(self,'SHOW max_connections;')),internal=True))
        import relay
        relay.start(self)
        self.start('a')
        if not solo:
            self.start('b')
            self.start('caddy')
        self.owned()
        self.check_network()

    def check_network(self):
        routes = {}
        for service in self.running():
            cid = self.dc('ps','-q',service)
            net = self.docker('inspect','--format',
                              '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}',cid)
            require(net==self.project+'_lab','wrong network '+service)
            raw = self.dc('exec','-T',service,'cat','/proc/net/route')
            default = any(row.split()[1]=='00000000' for row in raw.splitlines()[1:])
            require(not default,'unexpected default route '+service)
            routes[service] = dict(network=net,default_route=default)
        save(self.path/'routes.json',routes)

    def smoke(self):
        import fixtures
        info = fixtures.seed(self)
        self.ctl('mock',op='reset')
        hits = []
        for n,node in enumerate(['a','b','caddy','caddy','caddy','caddy']):
            rid = 'smoke'+str(n)
            res = fixtures.request(self,info,node,rid)
            hits.append(dict(node=node,status=res['status'],instance=res['instance'],id=rid))
            require(res['status']==200 and res['instance'] in ('a','b'), 'business probe '+node+' '+str(res['status']))
        require(set(h['instance'] for h in hits[2:])=={'a','b'}, 'round robin')
        state = self.ctl('mock',op='state')
        require(sorted(e['id'] for e in state['events'] if e['event']=='entered') ==
                sorted(h['id'] for h in hits), 'missing upstream events')
        save(self.path/'smoke.json',dict(hits=hits,mock=state))


def main():
    parser=argparse.ArgumentParser(prog='lab.sh')
    parser.add_argument('operation',choices=['new','preflight','up','baseline','test','status','down','clean'])
    parser.add_argument('case',nargs='?',choices=['all','concurrency','drain','business']+[f'A{i:02d}' for i in range(1,12)])
    parser.add_argument('--legacy',action='store_true')
    parser.add_argument('--confirm-delete')
    args=parser.parse_args()
    op=args.operation
    if op=='new':
        print('r'+secrets.token_hex(10))
        return
    lab=Runtime(os.environ.get('RUN_ID',''))
    if op=='preflight':
        if not lab.path.exists():
            lab.init(args.legacy)
        lab.verify(fresh=True)
    else:
        lab.verify()
        lab.owned()
        if op=='status':
            print(json.dumps(dict(running=lab.running(),resources=lab.owned())))
        elif op=='down':
            lab.down()
        elif op=='clean':
            require(args.confirm_delete==lab.id,'explicit --confirm-delete RUN_ID required')
            lab.clean()
        elif op in ('up','baseline'):
            if op=='baseline':
                require(lab.values()['PROBE']=='/health','legacy run required')
            try:
                lab.up(solo=op=='baseline')
                if op=='baseline':
                    from competition import baseline
                    result=baseline(lab)
                    save(lab.path/'baseline-result.json',result)
                else:
                    lab.smoke()
            except BaseException:
                if (lab.path/'started.json').exists():
                    lab.down()
                raise
        elif op=='test':
            require(args.case, 'test case required')
            from acceptance import run
            run(lab,args.case)
    print(op, 'OK',lab.path)


if __name__=='__main__':
    try:
        main()
    except Exception as e:
        # A traceback with file/line numbers is useful, credentials or response bodies are not.
        import traceback
        for frame in traceback.extract_tb(e.__traceback__):
            print(frame.name,frame.lineno,file=sys.stderr)
        print(type(e).__name__, str(e) if type(e) is RuntimeError else 'see failing line',file=sys.stderr)
        sys.exit(1)
