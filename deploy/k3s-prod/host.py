"""US2 only. No remote client, default action, service installation or notification."""

import datetime as dt
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import gmail

HERE = Path(__file__).resolve().parent
PRIVATE = Path("/etc/sub2api-prod")
BASE = Path("/srv/sub2api-prod")
NS = "sub2api-prod"
K3S = "/usr/local/bin/k3s"
AGE = "/usr/local/lib/sub2api-prod/age"
KUB = [K3S, "kubectl", "--kubeconfig=/etc/rancher/k3s/k3s.yaml", "-n", NS]


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def private_bytes(name):
    path = PRIVATE / name
    st = path.lstat()
    require(
        path.resolve() == path
        and stat.S_ISREG(st.st_mode)
        and st.st_nlink == 1
        and st.st_uid == 0
        and stat.S_IMODE(st.st_mode) == 0o600,
        "private file owner/mode/path",
    )
    return path.read_bytes()


def private(name):
    return private_bytes(name).decode("ascii").strip()


def check_gmail():
    # Match the Mac files byte-for-byte. Do not log addresses or password data.
    for old in ("alert.host", "alert.url"):
        require(not os.path.lexists(PRIVATE / old), "unexpected legacy alert files")
    try:
        sender = private_bytes("smtp.from").decode("ascii")
        recipient = private_bytes("smtp.to").decode("ascii")
        gmail.check_password(private_bytes("smtp.auth").decode("ascii"))
        expected = gmail.production_config(sender, recipient)
    except ValueError:
        raise ValueError("invalid private Gmail input") from None
    require(private_bytes("alertmanager.yml") == expected, "Gmail configuration drift")


def query(*args):
    return subprocess.check_output(args, text=True, timeout=40).strip()


def guard():
    require(os.geteuid() == 0, "US2 host administrator required")
    directory = PRIVATE.lstat()
    require(
        PRIVATE.resolve() == PRIVATE
        and stat.S_ISDIR(directory.st_mode)
        and directory.st_uid == 0
        and stat.S_IMODE(directory.st_mode) == 0o700,
        "private directory owner/mode/path",
    )
    for key, namespace in [("cluster.uid", "kube-system"), ("namespace.uid", NS)]:
        uid = private(key)
        require(
            re.fullmatch("[0-9a-f-]{36}", uid)
            and query(
                *KUB, "get", "namespace", namespace, "-o", "jsonpath={.metadata.uid}"
            )
            == uid,
            "identity mismatch",
        )
    require(
        query(*KUB, "get", "nodes", "-o", "name") == "node/us2", "expected single US2"
    )
    require(
        query(
            *KUB,
            "get",
            "namespace",
            NS,
            "-o",
            r"jsonpath={.metadata.labels.sub2api\.io/phase}",
        )
        == "prod",
        "phase mismatch",
    )
    check_gmail()
    require(
        re.fullmatch("age1[a-z0-9]{58}", private("recipient")),
        "expected production age recipient",
    )
    for name, owner in {
        "pg": (70, 70),
        "redis": (999, 1000),
        "app": (1000, 1000),
        "backups": (0, 0),
    }.items():
        path = BASE / name
        st = path.lstat()
        require(
            (st.st_uid, st.st_gid) == owner and stat.S_IMODE(st.st_mode) == 0o700,
            "directory owner/mode",
        )
        require(
            path.resolve() == path and path.is_dir() and not path.is_mount(),
            "unexpected production directory",
        )
    for name in ("pg", "redis", "app"):
        volume = json.loads(query(*KUB, "get", "pv", "prod-us2-" + name, "-o", "json"))
        pvc = json.loads(query(*KUB, "get", "pvc", "prod-" + name, "-o", "json"))
        spec = volume["spec"]
        require(
            spec["claimRef"]["namespace"] == NS
            and spec["claimRef"]["name"] == "prod-" + name
            and spec["claimRef"]["uid"] == pvc["metadata"]["uid"]
            and pvc["spec"]["volumeName"] == "prod-us2-" + name
            and pvc["status"]["phase"] == "Bound"
            and spec["local"]["path"] == str(BASE / name)
            and volume["status"]["phase"] == "Bound"
            and spec["persistentVolumeReclaimPolicy"] == "Retain",
            "volume mismatch",
        )


def import_image(path):
    pin = json.loads((HERE / "transport.json").read_text())
    ref = pin["ref"]
    require(
        re.fullmatch("local[.]invalid/sub2api-prod:[0-9a-f]{12}-r[0-9]+", ref),
        "wrong image repository",
    )
    with path.open("rb") as f:
        require(
            hashlib.file_digest(f, "sha256").hexdigest() == pin["archive"],
            "transfer mismatch",
        )
    refs = query(K3S, "ctr", "images", "ls", "-q").splitlines()
    if ref not in refs:
        subprocess.run(
            [K3S, "ctr", "images", "import", "--platform", "linux/amd64", str(path)],
            check=True,
            timeout=300,
        )
    status = json.loads(query(K3S, "crictl", "inspecti", "-o", "json", ref))["status"]
    require(
        ref in status["repoTags"] and status["id"] == pin["config"], "CRI image drift"
    )


def backup():
    # This command intentionally works only with a parked application and empty database.
    require(
        query(*KUB, "get", "deploy", "prod-app-b", "-o", "jsonpath={.spec.replicas}")
        == "0",
        "app not parked",
    )
    pg = [*KUB, "exec", "prod-pg-0", "--"]
    pod = json.loads(query(*KUB, "get", "pod", "prod-pg-0", "-o", "json"))
    (data,) = [vol for vol in pod["spec"]["volumes"] if vol["name"] == "data"]
    require(data["persistentVolumeClaim"]["claimName"] == "prod-pg", "wrong backup PVC")
    sql = "SELECT current_database(), count(*) FROM pg_catalog.pg_stat_user_tables"
    require(
        query(*pg, "psql", "-XAtw", "-U", "postgres", "-d", "sub2api_prod", "-c", sql)
        == "sub2api_prod|0",
        "database not empty",
    )
    out = BASE / "backups"
    name = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    archive = out / (name + ".dump.age")
    with (
        archive.open("xb") as target,
        subprocess.Popen(
            [*pg, "pg_dump", "-w", "-U", "postgres", "-Fc", "-d", "sub2api_prod"],
            stdout=subprocess.PIPE,
        ) as dump,
    ):
        result = subprocess.run(
            [AGE, "-R", str(PRIVATE / "recipient")],
            stdin=dump.stdout,
            check=False,
            stdout=target,
            timeout=120,
        )
        dump.stdout.close()
        require(
            dump.wait(timeout=15) == 0 and result.returncode == 0,
            "export failed, no checksum",
        )
    with archive.open("rb") as f:
        checksum = hashlib.file_digest(f, "sha256").hexdigest()
    with (out / (name + ".sha256")).open("x") as receipt:
        receipt.write(checksum + "  " + archive.name + "\n")
    print(archive.name, checksum)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] not in (["check"], ["backup"]) and not (
        len(sys.argv) == 3 and sys.argv[1] == "import"
    ):
        raise SystemExit("host.py check | import APP_TAR | backup")
    guard()
    if sys.argv[1] == "import":
        import_image(Path(sys.argv[2]))
    elif sys.argv[1] == "backup":
        backup()
    print("US2 production check passed")
