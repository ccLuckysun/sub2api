"""Check Gmail routing and run the rendered databases in isolated local containers."""

import os
import subprocess
import tempfile
from pathlib import Path

import check
import images


def run(db, script, init=None):
    pod = db["spec"]["template"]["spec"]
    container = pod["containers"][0]
    security = pod["securityContext"]
    data = container["volumeMounts"][0]["mountPath"]
    uid, gid = security["runAsUser"], security["runAsGroup"]
    cmd = [
        *images.DOCKER,
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--platform",
        "linux/amd64",
        "--user",
        f"{uid}:{gid}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--memory",
        container["resources"]["limits"]["memory"].lower().rstrip("i"),
        "--tmpfs",
        f"{data}:uid={uid},gid={gid},mode=0700",
        "--entrypoint",
        "sh",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        if init:
            path = Path(tmp) / "01-role.sql"
            path.write_text(init)
            os.chmod(path, 0o644)
            cmd.extend(
                [
                    "-v",
                    str(path) + ":/docker-entrypoint-initdb.d/01-role.sql:ro",
                    "-e",
                    "PGDATA=" + container["env"][0]["value"],
                ]
            )
        cmd.extend(
            [
                container["image"],
                "-ec",
                script,
                "smoke",
                container["readinessProbe"]["exec"]["command"][2],
                *container.get("args", container.get("command", [])),
            ]
        )
        subprocess.run(cmd, check=True, timeout=100)


# Throwaway inputs stay inside a networkless container, never in the release.
COMMON = r"""
probe=$1
shift
random_hex() { head -c32 /dev/urandom | sha256sum | cut -d' ' -f1; }
ready() {
  for i in $(seq 1 45); do
    if sh -ec "$probe" >/dev/null 2>&1; then return; fi
    kill -0 "$pid" || exit 1
    sleep 1
  done
  exit 1
}
"""
PG = (
    COMMON
    + r"""
export POSTGRES_PASSWORD=$(random_hex) DATABASE_PASSWORD=$(random_hex)
docker-entrypoint.sh "$@" >/tmp/init.log 2>&1 &
pid=$!
ready
test "$(psql -XAtw -U postgres -d sub2api_prod -c 'SELECT current_database(), count(*) FROM pg_catalog.pg_stat_user_tables')" = 'sub2api_prod|0'
test "$(psql -XAtw -U postgres -d sub2api_prod -c 'SHOW data_directory')" = "$PGDATA"
pg_dump -w -U postgres -Fc -d sub2api_prod > /tmp/empty.dump
pg_restore -l /tmp/empty.dump | grep -q 'dbname: sub2api_prod'
pg_restore --exit-on-error -f /dev/null /tmp/empty.dump
echo 'PG18: init, app role, readiness, empty database, full archive read OK'
"""
)
REDIS = (
    COMMON
    + r"""
export REDIS_PASSWORD=$(random_hex)
"$@" >/tmp/start.log 2>&1 &
pid=$!
ready
export REDISCLI_AUTH=$REDIS_PASSWORD
test "$(redis-cli DBSIZE)" = 0
test "$(redis-cli CONFIG GET maxmemory-policy | tail -1)" = noeviction
test "$(redis-cli CONFIG GET appendonly | tail -1)" = yes
test "$(redis-cli CONFIG GET dir | tail -1)" = /data
echo 'Redis: readiness, empty DB, noeviction and AOF OK'
"""
)
if __name__ == "__main__":
    check.verify_files()
    subprocess.run(
        [
            *images.DOCKER,
            "run",
            "--rm",
            "--network=none",
            "--pull=never",
            "-i",
            "--entrypoint",
            "/bin/amtool",
            "prom/alertmanager@sha256:27c475db5fb156cab31d5c18a4251ac7ed567746a2483ff264516437a39b15ba",
            "check-config",
            "/dev/stdin",
        ],
        input=check.gmail_fixture(),
        timeout=30,
        check=True,
    )
    docs = check.render()
    obj = {
        d["metadata"]["name"]: d
        for d in docs
        if d["kind"] in ("StatefulSet", "ConfigMap")
    }
    run(obj["prod-pg"], PG, obj["prod-pg-init"]["data"]["01-role.sql"])
    run(obj["prod-redis"], REDIS)
