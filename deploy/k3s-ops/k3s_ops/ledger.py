"""Owner-only release history. A tag always identifies one immutable build."""

from datetime import datetime, timedelta
import fcntl
import json
import os
import re

from .config import OpsLayout, _json, _production_name, atomic_write_0600, ensure_releases_dir
from .errors import BuildError

LOCAL_REPO = "local.invalid/sub2api-prod"
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_BUILD = {"ref", "tag", "commit", "app_version", "dirty", "archive_sha256", "config_id",
          "manifest_id", "archive_path", "size_bytes", "built_at", "source"}
_FIELDS = _BUILD | {"distributed_nodes", "deployed_verified", "verified_at", "previous_verified_ref"}


def valid_tag(tag: object) -> bool:
    return (_production_name(tag) and ".." not in tag
            and bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,63}", tag)))


def valid_ref(ref: object) -> bool:
    return (isinstance(ref, str) and ref.startswith(LOCAL_REPO + ":")
            and valid_tag(ref.partition(":")[2]))


def _require(ok):
    if not ok:
        raise BuildError("LEDGER_INVALID", "发布账本格式或镜像记录无效。")


def _timestamp(value):
    _require(isinstance(value, str) and "T" in value)
    parsed = datetime.fromisoformat(value)
    _require(parsed.utcoffset() == timedelta(0))
    return parsed


def _validate(entry):
    _require(isinstance(entry, dict) and entry.keys() == _FIELDS)
    tag = entry["tag"]
    observed = entry["source"] == "observed_baseline"
    _require(valid_tag(tag) and entry["ref"] == f"{LOCAL_REPO}:{tag}"
             and entry["source"] in ("built", "observed_baseline")
             and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.+_-]*", entry["app_version"])
             and "-prod." not in entry["app_version"]
             and type(entry["dirty"]) is bool
             and DIGEST.fullmatch(entry["config_id"])
             and type(entry["size_bytes"]) is int and entry["size_bytes"] >= (0 if observed else 1)
             and type(entry["deployed_verified"]) is bool)
    for key, pattern in (("commit", r"[a-f0-9]{40}"), ("archive_sha256", r"[a-f0-9]{64}"),
                         ("manifest_id", DIGEST)):
        value = entry[key]
        _require((observed and value is None) or re.fullmatch(pattern, value))
    path = entry["archive_path"]
    _require((observed and path is None) or path == f"{tag}/app.tar")
    _timestamp(entry["built_at"])
    if observed and entry["deployed_verified"]:
        _require(entry["verified_at"] is not None)
    if entry["verified_at"] is not None:
        _timestamp(entry["verified_at"])
    previous = entry["previous_verified_ref"]
    _require(previous is None or (valid_ref(previous) and previous != entry["ref"]))
    nodes = entry["distributed_nodes"]
    _require(isinstance(nodes, dict) and nodes.keys() <= {"us1", "us2"})
    for node in nodes.values():
        _require(isinstance(node, dict)
                 and node.keys() == {"verified", "config_id", "already_present", "verified_at"}
                 and type(node["verified"]) is bool and type(node["already_present"]) is bool
                 and node["config_id"] == entry["config_id"])
        _timestamp(node["verified_at"])


def load_ledger(layout: OpsLayout) -> list[dict]:
    if not os.path.lexists(layout.base_dir):
        return []
    layout.check_dirs()
    if not os.path.lexists(layout.ledger_file):
        return []
    try:
        data = _json(layout.read(layout.ledger_file).decode())
        _require(data.keys() == {"version", "entries"} and type(data["version"]) is int
                 and data["version"] == 1 and isinstance(data["entries"], list))
        seen = set()
        for entry in data["entries"]:
            _validate(entry)
            _require(entry["ref"] not in seen)
            seen.add(entry["ref"])
        return data["entries"]
    except (ValueError, TypeError, RecursionError, OSError):
        raise BuildError("LEDGER_INVALID", "无法解析发布账本。") from None


def upsert_release(layout: OpsLayout, entry: dict) -> dict:
    try:
        _validate(entry)
    except (ValueError, TypeError, RecursionError):
        raise BuildError("LEDGER_INVALID", "发布记录字段无效。") from None
    ensure_releases_dir(layout)
    # Lock the stable directory inode across read/modify/atomic replacement.
    fd = os.open(layout.releases_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        entries = load_ledger(layout)
        for i, old in enumerate(entries):
            if old["ref"] == entry["ref"]:
                if old["source"] == entry["source"]:
                    _require(all(old[key] == entry[key] for key in _BUILD))
                else:
                    _require(old["source"] == "observed_baseline" and entry["deployed_verified"]
                             and entry["verified_at"] and old["config_id"] == entry["config_id"])
                entries[i] = entry
                break
        else:
            entries.append(entry)
        payload = json.dumps({"version": 1, "entries": entries}, indent=2, sort_keys=True)
        atomic_write_0600(layout.ledger_file, (payload + "\n").encode())
    finally:
        os.close(fd)
    return entry


def get_release(layout: OpsLayout, *, ref: str | None = None, tag: str | None = None) -> dict | None:
    if ref is None and tag is None:
        return None
    return next((e for e in load_ledger(layout) if (ref is None or e["ref"] == ref)
                 and (tag is None or e["tag"] == tag)), None)


def latest_built_release(layout: OpsLayout) -> dict | None:
    return max((e for e in load_ledger(layout) if e["source"] == "built"),
               key=lambda e: _timestamp(e["built_at"]), default=None)


def previous_verified_release(layout: OpsLayout, *, current_ref: str | None = None) -> dict | None:
    return max((e for e in load_ledger(layout) if e["deployed_verified"] and e["ref"] != current_ref),
               key=lambda e: _timestamp(e["verified_at"] or e["built_at"]), default=None)
