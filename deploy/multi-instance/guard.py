"""Fail closed before creating or reusing any local lab resources."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SAFE = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR') if k in os.environ}
SAFE.update(COMPOSE_DISABLE_ENV_FILE='1', GOENV='off', GOWORK='off')
PORTS = {'caddy': 18080, 'a': 18081, 'b': 18082}
VOLUMES = {'a_data': '/app/data', 'b_data': '/app/data', 'pg': '/var/lib/postgresql',
           'redis': '/data', 'caddy_data': '/data', 'caddy_config': '/config'}
FILES = {'mock': 'mock.py', 'fault': 'fault.py', 'caddy': 'Caddyfile'}
SECRET_NAMES = ['ADMIN_PASSWORD', 'JWT_SECRET', 'TOTP_ENCRYPTION_KEY', 'POSTGRES_PASSWORD', 'REDIS_PASSWORD']


def require(ok, reason):
    if not ok:
        raise RuntimeError('BLOCKED: ' + reason)


def cmd(*args, cwd=HERE, data=None, timeout=90, env=SAFE):
    # Never echo arguments, raw config, stderr or service logs into evidence.
    p = subprocess.run(args, cwd=cwd, input=data, text=True, capture_output=True,
                       env=env, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f'{args[0]} failed ({p.returncode})')
    return p.stdout.strip()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, obj):
    with path.open('x') as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write('\n')


def go_local(*args, env=SAFE, **kw):
    # Resolve the project-selected cached toolchain without downloading it.
    directory = cmd('go', 'env', 'GOROOT', cwd=ROOT/'backend', env=dict(SAFE, GOPROXY='off'))
    return cmd(str(Path(directory)/'bin/go'), *args, cwd=ROOT/'backend',
               env=dict(env, GOTOOLCHAIN='local', GOPROXY='off'), **kw)


class Lab:
    def __init__(self, rid):
        os.umask(0o077)
        require(re.fullmatch(r'r[0-9a-f]{20}', rid), 'invalid run ID')
        self.id, self.project = rid, 'sub2lab-' + rid
        self.path = Path(SAFE['TMPDIR']).resolve() / 'sub2api-lab' / rid
        self.file = self.path / 'lab.env'
        self.context = cmd('docker', 'context', 'show')
        self.endpoint = cmd('docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}', self.context)
        sock = Path.home() / '.docker/run/docker.sock'
        require(self.context == 'desktop-linux' and self.endpoint == 'unix://' + str(sock)
                and sock.is_socket() and sock.owner() == Path.home().owner(), 'local Docker Desktop required')
        require(self.docker('info', '--format', '{{.OperatingSystem}}') == 'Docker Desktop', 'local engine')
        manifest = HERE / 'compose.yaml'
        # Reject unreviewed changes before Compose can resolve includes or env_file.
        require(not manifest.is_symlink() and sha(manifest) ==
                '91f68a92371a74962c900c55ac95743cbdef915fc4b65476d84bfe2845f9413c',
                'review compose.yaml and update the approved manifest digest')
        self.compose = ['compose', '--project-directory', str(HERE), '-p', self.project,
                        '-f', str(HERE / 'compose.yaml'), '--env-file', str(self.file)]

    def docker(self, *args, **kwargs):
        return cmd('docker', '--context', self.context, *args, **kwargs)

    def dc(self, *args, **kwargs):
        return self.docker(*self.compose, *args, **kwargs)

    def prepare(self, probe):
        require(probe in ('/health', '/readyz'), 'unsupported probe')
        for path in (self.path.parent, self.path):
            path.mkdir(mode=0o700, exist_ok=True)
            require(not path.is_symlink() and path.stat().st_uid == os.getuid()
                    and path.stat().st_mode & 0o077 == 0, 'private run directory')
        with self.file.open('x') as f:
            f.write(f'RUN_ID={self.id}\nPROBE={probe}\n')
            for k in SECRET_NAMES:
                f.write(f'{k}={secrets.token_hex(32)}\n')

    def values(self):
        for path in (self.path.parent, self.path, self.file):
            require(not path.is_symlink() and path.stat().st_uid == os.getuid()
                    and path.stat().st_mode & 0o077 == 0, 'not private')
        require(self.file.is_file() and self.file.stat().st_nlink == 1, 'invalid env path')
        require(not self.file.is_symlink() and self.file.stat().st_mode & 0o077 == 0, 'unsafe env file')
        v = dict(line.split('=', 1) for line in self.file.read_text().splitlines())
        require(set(v) == set(SECRET_NAMES + ['RUN_ID', 'PROBE']) and v['RUN_ID'] == self.id
                and v['PROBE'] in ('/health','/readyz') and all(re.fullmatch('[a-f0-9]{64}', v[k])
                for k in SECRET_NAMES), 'unexpected lab env')
        return v

    def preflight(self, fresh=True):
        v = self.values()
        cfg = json.loads(self.dc('config', '--format', 'json'))
        require(cfg['name'] == self.project and set(cfg['networks']) == {'lab'}
                and set(cfg['volumes']) == set(VOLUMES), 'resource set mismatch')
        require(cfg['networks']['lab']['internal'] is True, 'network not internal')
        for kind in ('volumes','networks'):
            for key, spec in cfg[kind].items():
                require(set(spec) <= {'name','labels','internal','ipam'} and not spec.get('ipam') and spec['name'] == self.project+'_'+key
                        and spec['labels']['sub2lab.run'] == self.id, 'unexpected resource')
        if fresh:
            for obj in ('volume', 'network', 'container'):
                require(not self.docker(obj,'ls','-q', *(['-a'] if obj=='container' else []),
                                        '--filter','name='+self.project), 'name collision')
            for port in PORTS.values():
                with socket.socket() as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind(('127.0.0.1',port))
        services = cfg['services']
        require(set(services) == {'a','b','mock','fault','pg','redis','caddy'}, 'service mismatch')
        proof = {}
        for name, spec in services.items():
            require(set(spec) <= {'image','networks','labels','environment','ports','volumes','command','entrypoint',
                                  'logging','restart','stop_grace_period','pull_policy'}
                    and spec.get('entrypoint') is None and set(spec['networks']) == {'lab'} and spec['restart'] == 'no'
                    and spec['pull_policy'] == 'never' and spec['labels']['sub2lab.run'] == self.id,
                    'unexpected service options: '+name)
            ports = [(p['host_ip'],int(p['published']),p['target'],p['protocol']) for p in spec.get('ports',[])]
            require(not ports,
                    'unsafe ports')
            wanted = {k for k in VOLUMES if k.split('_')[0] == name}
            mounts = []
            for m in spec.get('volumes',[]):
                src = m['source']
                if m['type']=='volume':
                    require(src in wanted and m['target']==VOLUMES[src], 'wrong volume')
                    wanted.remove(src)
                else:
                    require(m['type']=='bind' and name in FILES and m.get('read_only')
                            and src==str(HERE/FILES[name]) and not Path(src).is_symlink(), 'unsafe mount')
                mounts.append([m['type'],Path(src).name,m['target'],bool(m.get('read_only'))])
            require(not wanted, 'missing volume')
            image = spec['image']
            digest = self.docker('image','inspect','--format','{{.Id}}', image)
            refs = json.loads(self.docker('image','inspect','--format','{{json .RepoDigests}}',image))
            if name in ('a','b'):
                e = spec['environment']
                require(image == 'sub2lab:'+self.id and e['INSTANCE_ID']==name
                        and e['DATABASE_HOST']==('fault' if name=='a' else 'pg')
                        and e['REDIS_HOST']==('fault' if name=='a' else 'redis')
                        and e['DATABASE_DBNAME']=='lab' and e['DATABASE_PASSWORD']==v['POSTGRES_PASSWORD']
                        and all(e[k]==v[k] for k in ('JWT_SECRET','TOTP_ENCRYPTION_KEY','REDIS_PASSWORD')),
                        'unsafe app dependencies')
            else:
                require(image in refs, 'unverified image')
            proof[name] = dict(source=image,image=digest, refs=refs, ports=ports, mounts=mounts,
                               relay=('127.0.0.1:'+str(PORTS[name]) if name in PORTS else None))
        require(services['pg']['environment']['POSTGRES_PASSWORD']==v['POSTGRES_PASSWORD']
                and services['redis']['environment']['REDIS_PASSWORD']==v['REDIS_PASSWORD']
                and services['caddy']['environment']['PROBE']==v['PROBE']
                and services['a']['environment']['ADMIN_PASSWORD']==v['ADMIN_PASSWORD'], 'env mismatch')
        require(not cmd('git','status','--short','--','deploy/docker-compose.yml',
                        'deploy-us1.sh','frontend',cwd=ROOT), 'out-of-scope changes')
        require(proof['a']['image']==proof['b']['image'], 'image mismatch')
        revision = self.docker('image','inspect','--format',
                               '{{index .Config.Labels "org.opencontainers.image.revision"}}',
                               'sub2lab:'+self.id)
        require(re.fullmatch('[a-f0-9]{40}',revision), 'missing revision')
        return dict(revision=revision,run=self.id,project=self.project,context=self.context,endpoint=self.endpoint,
                    branch=cmd('git','branch','--show-current'),commit=cmd('git','rev-parse','HEAD'),
                    changes=cmd('git','status','--short','-uall',cwd=ROOT).splitlines(),
                    go=go_local('version'),
                    host_go=cmd('go','version', env=dict(SAFE,GOTOOLCHAIN='local')),compose=self.docker('compose','version'),
                    network=cfg['networks']['lab'],services=proof,probe=v['PROBE'],
                    volumes=cfg['volumes'],lab_env_names=sorted(v),fresh=fresh,
                    service_networks={k:list(s['networks']) for k,s in services.items()},
                    intended_dependencies=['caddy -> a,b','a -> fault -> pg,redis','b -> pg,redis','a,b -> mock'],
                    manifest=sha(HERE/'compose.yaml'), env_source='private generated lab.env',
                    network_policy='internal network only; no inter-service filtering',
                    build_hashes={p.name:sha(p) for p in (self.path/'build').iterdir() if p.is_file()},
                    filtered_shell_names=sorted(k for k in os.environ if k.startswith(
                        ('DOCKER_', 'COMPOSE_', 'DATABASE_', 'POSTGRES_', 'REDIS_', 'JWT_', 'TOTP_'))),
                    child_env_names=sorted(SAFE))
