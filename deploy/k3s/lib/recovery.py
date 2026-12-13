"""Encrypted, allow-listed backups and restore to a fresh logical database."""

import base64
import datetime
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

import build
import yaml
from core import (
    BASE,
    LOCK,
    NS,
    PHASE,
    RUN,
    K,
    P,
    cmd,
    digest,
    get,
    kub,
    latest,
    need,
    private,
    read,
    save,
    ssh,
)

FILES = {
    "p2a.dump",
    "toc",
    "roles",
    "migrations",
    "timestamp",
    "image",
    "config.tar",
    "config.yaml",
    "pg.json",
    "app.json",
    "redis.json",
    "admin.json",
}


def check_space(folder, size):
    need(
        folder.is_dir()
        and folder.stat().st_mode & 0o200
        and shutil.disk_usage(folder).free > 3 * size + 2**30,
        "backup space/permissions",
    )


def unpack(source, expected, key, dest):
    need(digest(source) == expected, "ciphertext digest")
    check_space(dest, source.stat().st_size)
    path = dest / "payload.tar"
    cmd("age", "-d", "-i", key, "-o", path, source, timeout=900)
    with tarfile.open(path, mode="r:") as tar:
        files = tar.getmembers()
        need(
            len(files) == len(FILES) + 1
            and {f.name for f in files} == FILES | {"SHA256SUMS"}
            and all(f.isfile() and f.size > 0 for f in files),
            "incomplete or unsafe archive",
        )
        check_space(dest, sum(f.size for f in files))
        for item in files:
            with (dest / item.name).open("xb") as out:
                shutil.copyfileobj(tar.extractfile(item), out)
    lines = (dest / "SHA256SUMS").read_text().splitlines()
    need(
        len(lines) == len(FILES)
        and set(lines) == {digest(dest / f) + "  " + f for f in FILES},
        "archive manifest",
    )
    with (dest / "p2a.dump").open("rb") as f:
        need(f.read(5) == b"PGDMP", "invalid pg_dump")
    need("TABLE DATA public users" in (dest / "toc").read_text(), "missing users table")
    for group, keys in {
        "app": {"JWT_SECRET", "TOTP_ENCRYPTION_KEY", "DATABASE_PASSWORD"},
        "redis": {"REDIS_PASSWORD"},
        "pg": {"POSTGRES_PASSWORD"},
        "admin": {"ADMIN_PASSWORD"},
    }.items():
        values = read(dest / (group + ".json"))
        need(
            set(values) == keys
            and all(
                len(base64.b64decode(v, validate=True)) >= 32 for v in values.values()
            ),
            "secret whitelist or size",
        )
    return (dest / "timestamp").read_text().splitlines()[0]


def backup_now():
    ssh("sudo -n systemctl start sub2api-2a-backup.service", timeout=930)
    return remote_copy()


def remote_copy():
    line = ssh(
        'cd /srv/sub2api-2a/backups && f=$(ls -1 *.sha256 | tail -1) && sha256sum -c "$f" >/dev/null && cat "$f"',
        timeout=300,
    )
    need(
        re.fullmatch(r"[a-f0-9]{64}  \d{8}T\d{6}Z.age", line),
        "no complete remote backup",
    )
    h, f = line.split()
    return {"sha256": h, "file": f}


def verify_local_dump(path):
    # Keep plaintext on this Mac. The source timer already checks the US2 TOC.
    # Exercise both directory and data blocks on the independently pulled copy.
    base = [
        *build.DOCKER,
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        "--platform",
        "linux/amd64",
        "-i",
        "--entrypoint",
        "pg_restore",
        LOCK["images"]["pg"],
    ]
    with path.open("rb") as fd:
        toc = cmd(*base, "--list", stdin=fd, binary=True, timeout=300)
    need(
        all(
            b"TABLE DATA public " + name + b" " in toc
            for name in (b"users", b"usage_logs", b"usage_billing_dedup")
        ),
        "incomplete local dump",
    )
    with path.open("rb") as fd:
        cmd(*base, "--file=/dev/null", stdin=fd, binary=True, timeout=300)
    return len(toc.splitlines())


def acknowledge_copy(remote):
    # Use the source snapshot's creation time. A repeat download must not
    # make an old snapshot fresh. Never send keys or plaintext back to US2.
    name = remote["file"]
    checksum = remote["sha256"]
    need(
        re.fullmatch(r"\d{8}T\d{6}Z[.]age", name)
        and re.fullmatch("[a-f0-9]{64}", checksum),
        "invalid backup receipt",
    )
    stamp = int(
        datetime.datetime.strptime(name, "%Y%m%dT%H%M%SZ.age")
        .replace(tzinfo=datetime.UTC)
        .timestamp()
    )
    ssh(
        "sudo -n bash -se",
        data=f"""set -euo pipefail
cd /srv/sub2api-2a/backups
test -f '{name}' && test ! -L '{name}' || exit 1
echo '{checksum}  {name}' | sha256sum -c - >/dev/null
cd ../metrics
umask 077
exec 7>/run/sub2api-2a-receipt.lock
flock -w 10 7
if test -f offsite.prom; then
  old=$(awk '$1=="p2a_offsite_backup_timestamp" {{print $2}}' offsite.prom)
  [[ "$old" =~ ^[0-9]+$ ]] || exit 1
  if (( old > {stamp} )); then exit 1; fi
fi
tmp=$(mktemp .offsite.XXXXXXXX)
trap 'rm -f "$tmp"' EXIT
echo 'p2a_offsite_backup_timestamp {stamp}' > "$tmp"
chmod 644 "$tmp"
mv "$tmp" offsite.prom
""",
    )
    return stamp


def pull():
    remote = remote_copy()
    directory = BASE / "archives"
    directory.mkdir(exist_ok=True)
    private(directory, True)
    path = directory / remote["file"]
    start = time.monotonic()
    with tempfile.TemporaryDirectory(dir=P) as temp:
        folder = Path(temp)
        if not path.exists():
            check_space(directory, 0)
            tmp = folder / "download.age"
            with tmp.open("xb") as out:
                ssh(
                    "cat /srv/sub2api-2a/backups/" + path.name,
                    stdout=out,
                    binary=True,
                    timeout=900,
                )
            need(digest(tmp) == remote["sha256"], "transport mismatch")
            os.link(tmp, path)
        timestamp = unpack(path, remote["sha256"], P / "recovery.agekey", folder)
        need(timestamp + ".age" == path.name, "mismatched archive id")
        toc_lines = verify_local_dump(folder / "p2a.dump")
        snapshot_time = acknowledge_copy(remote)
        elapsed = time.monotonic() - start
        return dict(
            remote,
            seconds=elapsed,
            bytes=path.stat().st_size,
            verified=time.time(),
            localTocLines=toc_lines,
            localDataRead=True,
            offsiteSnapshotTime=snapshot_time,
        )


def restore_name(name):
    need(
        re.fullmatch("p2a_restore_[0-9]{14}", name) and name != "p2a",
        "unsafe restore database",
    )
    return name


def quiescent():
    need(
        get("deploy", "app-b")["spec"]["replicas"] == 0
        and not get("pods", "-l", "instance=b")["items"],
        "stop B and drain before restoring",
    )


def restore():
    import business

    quiescent()
    meta = latest("backup-pull")
    need(
        latest("backup-now")["sha256"] == meta["sha256"], "newest snapshot not verified"
    )
    name = restore_name(
        "p2a_restore_" + datetime.datetime.now(datetime.UTC).strftime("%Y%m%d%H%M%S")
    )
    source = BASE / "archives" / meta["file"]
    need(
        source.parent == BASE / "archives"
        and re.fullmatch(r"\d{8}T\d{6}Z.age", source.name),
        "unregistered copy",
    )
    started = time.time()
    with tempfile.TemporaryDirectory(dir=P) as folder:
        folder = Path(folder)
        unpack(source, meta["sha256"], P / "recovery.agekey", folder)
        need(
            not business.sql(f"SELECT 1 FROM pg_database WHERE datname='{name}'"),
            "database already exists",
        )
        baseline = business.snapshot()
        # A separate owner has no CONNECT on p2a, even if restore-b is misconfigured.
        password = secrets.token_hex(32)
        business.sql(
            f"CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '{password}';"
        )
        need(
            business.sql(f"SELECT has_database_privilege('{name}','p2a','CONNECT')")
            == "f",
            "restore role can access source",
        )
        kub(
            "exec",
            "pg-0",
            "--",
            "createdb",
            "-U",
            "postgres",
            "-O",
            name,
            "-T",
            "template0",
            name,
        )
        with (folder / "p2a.dump").open("rb") as fd:
            kub(
                "exec",
                "-i",
                "pg-0",
                "--",
                "pg_restore",
                "-U",
                "postgres",
                "--role=" + name,
                "--exit-on-error",
                "--single-transaction",
                "--no-owner",
                "--no-privileges",
                "-d",
                name,
                stdin=fd,
                binary=True,
                timeout=1500,
            )
        need(
            baseline == business.snapshot(name) == business.snapshot(),
            "logical restore diverged",
        )
        values = {
            k: base64.b64decode(v).decode()
            for k, v in read(folder / "app.json").items()
        }
        values.update(DATABASE_PASSWORD=password, REDIS_PASSWORD=secrets.token_hex(32))
        save(P / (name + ".json"), values)
        return {
            "database": name,
            "source": baseline,
            "seconds": time.time() - started,
            "sha256": meta["sha256"],
        }


def restore_smoke():
    import business
    import release

    quiescent()
    result = latest("restore")
    name = restore_name(result["database"])
    need(
        business.snapshot() == business.snapshot(name) == result["source"],
        "source or copy drift before smoke",
    )
    secret = "p2a-" + name.replace("_", "-")
    values = read(P / (name + ".json"))
    docs = [release.secret_object(secret[4:], values)]
    image = get("deployment", "app-b")["spec"]["template"]["spec"]["containers"][0][
        "image"
    ]
    for chart, old, new in [
        ("data", "redis", "restore-redis"),
        ("app", "app-b", "restore-b"),
    ]:
        objs = list(
            yaml.safe_load_all(
                cmd(
                    "helm",
                    "template",
                    chart,
                    K / "charts" / chart,
                    "-n",
                    NS,
                    "-f",
                    K / "env/2a.yaml",
                )
            )
        )
        pod = next(
            o
            for o in objs
            if o["kind"] in ("Deployment", "StatefulSet")
            and o["metadata"]["name"] == old
        )
        labels = dict(PHASE, app=new)
        spec = pod["spec"]["template"]["spec"]
        spec["volumes"] = [{"name": "data", "emptyDir": {"sizeLimit": "256Mi"}}]
        c = spec["containers"][0]
        if old == "app-b":
            c["image"] = image
            for init in spec.get("initContainers", []):
                for item in init.get("env", []):
                    if item["name"] == "REDIS_HOST":
                        item["value"] = "restore-redis"
        for e in c["env"]:
            if "valueFrom" in e:
                e["valueFrom"]["secretKeyRef"]["name"] = secret
            if e["name"] in ("DATABASE_DBNAME", "DATABASE_USER"):
                e["value"] = name
            if e["name"] == "REDIS_HOST":
                e["value"] = "restore-redis"
            if e["name"] == "INSTANCE_ID":
                e["value"] = "restore-b"
        meta = {"name": new, "labels": labels}
        policy = next(
            o
            for o in objs
            if o["kind"] == "NetworkPolicy" and o["metadata"]["name"] == old
        )
        policy["metadata"] = meta
        policy["spec"]["podSelector"]["matchLabels"] = labels
        if old == "redis":
            policy["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"][
                "app"
            ] = "restore-b"
            docs.append(
                {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "metadata": meta,
                    "spec": {"selector": labels, "ports": [{"port": 6379}]},
                }
            )
        else:
            policy["spec"]["ingress"] = []
            for rule in policy["spec"]["egress"]:
                match = rule["to"][0]["podSelector"]["matchLabels"]
                if match.get("app") == "redis":
                    match["app"] = "restore-redis"
        docs.extend(
            [
                policy,
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": meta,
                    "spec": {
                        "replicas": 1,
                        "selector": {"matchLabels": labels},
                        "template": {"metadata": {"labels": labels}, "spec": spec},
                    },
                },
            ]
        )
    kub("create", "-f", "-", data=yaml.safe_dump_all(docs))
    kub("rollout", "status", "deploy/restore-b", "--timeout=180s", timeout=190)
    with business.forward("deploy/restore-b", 8080) as port:
        business.login(read(P / ("identity-" + RUN + ".json")), port=port)
        business.bill(1, port=port, db=name)
    need(
        business.snapshot() == result["source"]
        and business.snapshot(name) != result["source"],
        "restore write isolation",
    )
    return {"sourceUnchanged": True, "login": True, "charge": True}


def stop():
    for n in ("restore-b", "restore-redis"):
        dep = get("deployment", n)
        need(
            dep["metadata"]["labels"].items() >= PHASE.items()
            and dep["spec"]["selector"]["matchLabels"]["app"] == n,
            "wrong temporary deployment",
        )
        kub("scale", "deploy/" + n, "--replicas=0")
        kub(
            "wait",
            "--for=delete",
            "pod",
            "-l",
            "app=" + n,
            "--timeout=90s",
            timeout=100,
        )
    return {"replicas": 0}
