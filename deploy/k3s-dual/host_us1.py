"""US1 local operations only. Import is explicit. All other checks use snapshots."""

import hashlib
import json
import math
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
K3S = "/usr/local/bin/k3s"
BUDGETS = json.loads((HERE / "chart/release.json").read_text())["budgets"]
STOPPED = ("sub2api", "postgres", "redis", "grafana", "prometheus", "alertmanager")
LEGACY = ("data", "postgres_data", "redis_data", "caddy_data", "caddy_config")
APP = "/srv/sub2api-prod/app"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def query(*args):
    return subprocess.check_output(args, text=True, timeout=40).strip()


def import_image(archive_path):
    path = Path(archive_path)
    pin = json.loads((HERE / "transport.json").read_text())
    ref = pin["ref"]
    require(ref == "local.invalid/sub2api-prod:175d491b92ea-r1", "image reference")
    with path.open("rb") as archive:
        require(hashlib.file_digest(archive, "sha256").hexdigest() == pin["archive"],
                "transfer mismatch")
    if ref not in query(K3S, "ctr", "images", "ls", "-q").splitlines():
        subprocess.run(
            [K3S, "ctr", "images", "import", "--platform", "linux/amd64", str(path)],
            check=True, timeout=300,
        )
    status = json.loads(query(K3S, "crictl", "inspecti", "-o", "json", ref))["status"]
    require(ref in status["repoTags"] and status["id"] == pin["config"], "CRI image drift")


def verify_old_compose_archive(services_state, volumes_state):
    """Compare absolute paths, device/inode and archive evidence supplied by the host."""
    for name in STOPPED:
        require(services_state.get(name) in ("stopped", "exited"), "not stopped: " + name)
    require(services_state.get("sub2api-caddy") == "running", "legacy forwarder")
    identities = set()
    for path in [*(f"/opt/sub2api/{name}" for name in LEGACY), APP]:
        volume = volumes_state.get(path, {})
        require(
            volume.get("is_dir") is True and volume.get("is_symlink") is False
            and volume.get("realpath") == path,
            "missing or aliased directory: " + path,
        )
        identity = (volume.get("dev"), volume.get("ino"))
        require(all(type(x) is int and x >= 0 for x in identity)
                and identity not in identities, "invalid or shared inode")
        identities.add(identity)
        if path != APP:
            require(volume.get("untouched") is True, "legacy volume changed: " + path)
    return True


def finite(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def check_link_budget(direction, total_bytes, duration_sec, us2_new_5xx, us2_p95_ratio,
                      us2_mem_avail_mib, us1_mem_avail_mib, hash_match, timeouts):
    """One cumulative sample per direction. A rejected sample ends the whole test."""
    reasons = []
    if direction not in ("us1->us2", "us2->us1"):
        reasons.append("direction")
    if type(total_bytes) is not int or not 0 <= total_bytes <= BUDGETS["linkMaxBytesPerDirection"]:
        reasons.append("bytes")
    if not finite(duration_sec) or duration_sec > BUDGETS["linkMaxDurationSec"]:
        reasons.append("duration")
    if type(us2_new_5xx) is not int or us2_new_5xx != 0:
        reasons.append("US2 5xx")
    if not finite(us2_p95_ratio) or us2_p95_ratio > 1.5:
        reasons.append("US2 p95")
    if not finite(us2_mem_avail_mib) or us2_mem_avail_mib < 768:
        reasons.append("US2 memory")
    if not finite(us1_mem_avail_mib) or us1_mem_avail_mib < 384:
        reasons.append("US1 memory")
    if hash_match is not True:
        reasons.append("hash")
    if type(timeouts) is not int or timeouts != 0:
        reasons.append("timeouts")
    return not reasons, reasons


def evaluate_failover_drill(events):
    """One ingress, monotonic seconds, one revoke/restore cycle and final ledger check."""
    result = {"failures": 0, "duplicates": 0}
    seen = set()
    phase = None
    previous = 0
    for event in events:
        ts = event.get("ts")
        require(finite(ts) and ts >= previous, "unordered drill timestamps")
        previous = ts
        kind = event.get("type")
        if kind in ("revoke", "restore"):
            if kind == "revoke":
                require(phase is None, "unexpected revoke")
                phase = "peer"
            else:
                require(phase == "peer" and "peer_sec" in result, "premature restore")
                phase = "local"
            start, streak = ts, 0
        elif kind == "request":
            require(phase in ("peer", "local"), "request outside drill")
            key = event.get("id")
            require(isinstance(key, str) and key and type(event.get("ok")) is bool,
                    "invalid request")
            duplicate = key in seen
            seen.add(key)
            result["duplicates"] += duplicate
            result["failures"] += not event["ok"]
            if event["ok"]:
                require(event.get("node") in ("peer", "local"), "unknown responder")
            if event["ok"] and not duplicate and event["node"] == phase:
                streak += 1
                if streak == 3:
                    result.setdefault(phase + "_sec", ts - start)
            else:
                streak = 0
        elif kind == "billing":
            require(phase == "local" and "local_sec" in result, "incomplete recovery")
            require(finite(event.get("delta")) and event["delta"] == 0, "billing delta")
            result["billing_delta"] = 0
            phase = "done"
        else:
            raise ValueError("unknown drill event")
    require(phase == "done", "missing drill evidence")
    return result
