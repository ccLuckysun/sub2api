"""Disposable integration test. All containers share one networkless loopback only."""

import contextlib
import json
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

import business as b
import offline
import release
import yaml
from build import DOCKER
from core import LOCK, K, P, cmd, need, save, wait


@contextlib.contextmanager
def start(image, opts, args=()):
    cid = cmd(
        *DOCKER,
        "run",
        "--pull",
        "never",
        "--rm",
        "-d",
        "--log-driver",
        "none",
        *opts,
        image,
        *args,
    )
    try:
        yield cid
    finally:
        subprocess.run(
            [*DOCKER, "stop", "-t", "10", cid],
            check=False,
            capture_output=True,
            timeout=30,
        )


def execute(container, *args, data=None):
    return cmd(*DOCKER, "exec", "-i", container, *args, data=data, timeout=120)


def alive(cid):
    running = cmd(*DOCKER, "inspect", cid, "--format", "{{.State.Running}}")
    need(running == "true", "container exited")


def run(folder):
    with tempfile.TemporaryDirectory(dir=P) as tmp, contextlib.ExitStack() as stack:
        root = Path(tmp)
        im = LOCK["images"]
        data = list(yaml.safe_load_all(offline.render("data")))
        configs = {
            o["metadata"]["name"]: o["data"] for o in data if o["kind"] == "ConfigMap"
        }
        db = {
            o["metadata"]["name"]: o["spec"]["template"]["spec"]["containers"][0]
            for o in data
            if o["kind"] == "StatefulSet"
        }
        keys = {}

        def envfile(name, container):
            path = root / (name + ".env")
            with path.open("x") as f:
                for e in container["env"]:
                    k = e["name"]
                    v = (
                        e["value"]
                        if "value" in e
                        else keys.setdefault(k, secrets.token_hex(32))
                    )
                    f.write(k + "=" + v + "\n")
            return ["--env-file", str(path)]

        script = root / "init.sql"
        script.write_text(configs["pg-init"]["01-role.sql"])
        script.chmod(0o644)
        pg = stack.enter_context(
            start(
                im["pg"],
                [
                    "--network",
                    "none",
                    "--add-host",
                    "mock:127.0.0.1",
                    "--add-host",
                    "pg:127.0.0.1",
                    "--add-host",
                    "redis:127.0.0.1",
                    "--tmpfs",
                    "/var/lib/postgresql:uid=70,gid=70,mode=0700",
                    "--user",
                    "70:70",
                    "-v",
                    str(script) + ":/docker-entrypoint-initdb.d/01-role.sql:ro",
                ]
                + envfile("pg", db["pg"]),
                db["pg"]["args"],
            )
        )
        net = ["--network", "container:" + pg]
        redis = stack.enter_context(
            start(
                im["redis"],
                net
                + ["--tmpfs", "/data:uid=999,gid=1000,mode=0700", "--user", "999:1000"]
                + envfile("redis", db["redis"]),
                db["redis"]["command"],
            )
        )
        fixture = next(
            o
            for o in yaml.safe_load_all(offline.render("fixture"))
            if o["kind"] == "ConfigMap"
        )
        mount = root / "mock"
        mount.mkdir(mode=0o755)
        mount.chmod(0o755)
        for filename, content in fixture["data"].items():
            (mount / filename).write_text(content)
            (mount / filename).chmod(0o644)
        for source in [K / "tests/loopback.py"] + [
            K.parent / "multi-instance" / f
            for f in ["wscheck.py", "competition.py", "guard.py", "fixtures.py"]
        ]:
            (mount / source.name).write_bytes(source.read_bytes())
            (mount / source.name).chmod(0o644)
        mock = stack.enter_context(
            start(
                im["mock"],
                net + ["--user", "65534:65534", "-v", str(mount) + ":/test/lab:ro"],
                ["python", "-B", "/test/lab/server.py"],
            )
        )

        def sql(query):
            return execute(
                pg,
                "psql",
                "-XqAt",
                "-U",
                "postgres",
                "-d",
                "p2a",
                "-v",
                "ON_ERROR_STOP=1",
                data=query + "\n",
            )

        class Local:
            def dc(self, *args, data, **kwargs):
                return sql(data)

        def ok(container, script):
            alive(container)
            return (
                execute(
                    container,
                    "sh",
                    "-c",
                    script + " >/dev/null 2>&1 && echo yes || echo no",
                )
                == "yes"
            )

        wait(lambda: ok(pg, "pg_isready -h 127.0.0.1 -U postgres -d p2a"), 40)
        wait(
            lambda: ok(redis, db["redis"]["readinessProbe"]["exec"]["command"][-1]), 20
        )
        result = {}
        store = root / "app"
        store.mkdir()
        store.chmod(0o700)
        image = offline.image_input("app")["ref"]
        for stage in ("bootstrap", "steady"):
            app = next(
                o
                for o in yaml.safe_load_all(
                    offline.render(
                        "app", "--set", "bootstrap=" + str(stage == "bootstrap").lower()
                    )
                )
                if o["kind"] == "Deployment"
            )["spec"]["template"]["spec"]["containers"][0]
            opts = (
                net
                + [
                    "--platform",
                    "linux/amd64",
                    "--user",
                    "1000:1000",
                    "--memory",
                    "850m",
                    "-v",
                    str(store) + ":/app/data",
                ]
                + envfile(stage, app)
            )
            with start(image, opts) as cid:
                wait(lambda: ok(cid, "wget -q -O - http://127.0.0.1:8080/readyz"), 120)
                need(
                    sql("select count(*) from users where role='admin'") == "1",
                    "admin initialization",
                )
                actual = dict(
                    line.split("|")
                    for line in sql(
                        "select filename,checksum from schema_migrations"
                    ).splitlines()
                )
                release.verify_migrations(release.migrations(), actual)
                result[stage] = {"ready": True, "admins": 1, "migrations": len(actual)}
                if stage == "bootstrap":
                    continue
                info = b.fixtures.seed(Local(), "local")
                script = """import http.client,json,sys
data=json.load(sys.stdin)
def send(path,body,token=None):
    c=http.client.HTTPConnection('127.0.0.1',8080,timeout=15)
    h={'Content-Type':'application/json'}
    if token:h['Authorization']='Bearer '+token
    c.request('POST',path,json.dumps(body),h)
    r=c.getresponse()
    if r.status!=200:
        print('status',r.status)
        sys.exit(0)
    return json.load(r),r.getheader('X-Client-Request-ID')
login,_=send('/api/v1/auth/login',dict(email=data['email'],password=data['password']))
assert login['data']['access_token']
for marker in data['markers']:
    result,rid=send('/v1/responses',dict(model='gpt-5.4-mini',input=[dict(role='user',content='labid_'+marker)],stream=False,store=False),data['key'])
    assert result['status']=='completed' and rid
    print('client:'+rid)
"""
                markers = [secrets.token_hex(12) for _ in range(10)]
                payload = {
                    "email": info["email"],
                    "password": keys["ADMIN_PASSWORD"],
                    "markers": markers,
                    "key": info["key"],
                }
                start_time = time.monotonic()
                ids = execute(
                    mock, "python", "-B", "-c", script, data=json.dumps(payload)
                ).splitlines()
                need(
                    len(ids) == 10 and all(x.startswith("client:") for x in ids),
                    "synthetic POST "
                    + (
                        ids[-1]
                        if ids and ids[-1].startswith("status ")
                        else "invalid result"
                    ),
                )
                from unittest.mock import patch

                with patch.object(b, "report_sql", lambda q, db: sql(q)):
                    wait(lambda info=info: b.ledger(info, "p2a")["valid"] == 10, 20)
                    row = b.ledger(info, "p2a")
                    b.verify_ledger(row, ids)
                state = json.loads(
                    execute(
                        mock,
                        "python",
                        "-B",
                        "/test/lab/mock.py",
                        "ctl",
                        data='{"op":"state"}',
                    )
                )
                need(
                    sorted(x["id"] for x in state["events"] if x["event"] == "entered")
                    == sorted(markers),
                    "mock count",
                )
                need(time.monotonic() - start_time < 20, "settlement deadline")
                result["billing"] = {
                    "requests": 10,
                    "unique": row["unique"],
                    "balance": row["balance"],
                    "seconds": time.monotonic() - start_time,
                    "login": True,
                }
                stream = b.fixtures.seed(Local(), "local-stream", websocket=True)
                marker = secrets.token_hex(12)
                execute(
                    mock,
                    "python",
                    "-B",
                    "/test/lab/mock.py",
                    "ctl",
                    data=json.dumps(
                        {"op": "set", "id": marker, "mode": "stream", "seconds": 20}
                    ),
                )
                result["streams"] = json.loads(
                    execute(
                        mock,
                        "python",
                        "-B",
                        "/test/lab/loopback.py",
                        data=json.dumps({"key": stream["key"], "marker": marker}),
                    )
                )
        save(folder / "integration.json", result)
        return result
