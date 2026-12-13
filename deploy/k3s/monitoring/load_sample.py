"""Read-only US2 sample, passed over the registered SSH tunnel. No host files written."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def kube(*args):
    return subprocess.check_output(
        ["sudo", "-n", "k3s", "kubectl", "-n", "sub2api-2a", *args],
        text=True,
        timeout=4,
    )


def kv(path):
    return dict(row.split() for row in path.read_text().splitlines())


def collect():
    # Query only the test namespace. Container IDs locate the actual cgroup v2
    # memory counters. Neither the Pod specifications nor IDs leave US2.
    pods = json.loads(kube("get", "pods", "-o", "json"))["items"]
    groups = {
        d.name: d
        for d in Path("/sys/fs/cgroup/kubepods.slice").rglob("cri-containerd-*.scope")
    }
    ts = time.time()
    mem = next(
        int(line.split()[1])
        for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith("MemAvailable:")
    )
    disk = os.statvfs("/")
    working = {}
    restarts = 0
    for pod in pods:
        status = pod["status"]
        if status["phase"] != "Running" or pod["metadata"].get("deletionTimestamp"):
            raise ValueError("unexpected pod state")
        for item in status["containerStatuses"]:
            name = item["name"]
            if name in working or not item["ready"] or "running" not in item["state"]:
                raise ValueError("unexpected container state")
            restarts += item["restartCount"]
            cid = item["containerID"].removeprefix("containerd://")
            group = groups[f"cri-containerd-{cid}.scope"]
            if int(kv(group / "memory.events")["oom"]):
                raise ValueError("OOM event")
            used = int((group / "memory.current").read_text())
            inactive = int(kv(group / "memory.stat")["inactive_file"])
            working[name] = max(0, used - inactive) / 1048576
    pressure = kube(
        "get",
        "node",
        "us2",
        "-o",
        'jsonpath={.status.conditions[?(@.type=="MemoryPressure")].status}',
    )
    pg = kube(
        "exec",
        "pg-0",
        "--",
        "psql",
        "-XAt",
        "-U",
        "postgres",
        "-d",
        "p2a",
        "-c",
        "select count(*) from pg_stat_activity where backend_type='client backend'",
    )
    raw = kube(
        "exec",
        "redis-0",
        "--",
        "sh",
        "-ec",
        'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --raw INFO all',
    )
    redis = dict(line.split(":", 1) for line in raw.splitlines() if ":" in line)
    return {
        "ts": ts,
        "available": mem / 1024,
        "disk": disk.f_bavail / disk.f_blocks,
        "working": working,
        "restarts": restarts,
        "pressure": pressure.strip(),
        "pg": int(pg),
        "redis": int(redis["used_memory"]),
        "evictions": int(redis["evicted_keys"]),
        "redisOOM": redis.get("errorstat_OOM", "count=0"),
    }


def stream(slots):
    if not 1 <= slots <= 17280:
        raise ValueError("unexpected sample duration")
    print("ready", flush=True)
    if sys.stdin.readline().strip() != "start":
        return
    start = time.monotonic()
    slot = 0
    while slot < slots:
        time.sleep(max(0, start + slot * 5 - time.monotonic()))
        slot = int((time.monotonic() - start) // 5)
        if slot >= slots:
            break
        row = collect()
        print(json.dumps(dict(row, slot=slot)), flush=True)
        slot += 1
    print("done", flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps(collect()))
    else:
        stream(int(sys.argv[1]))
