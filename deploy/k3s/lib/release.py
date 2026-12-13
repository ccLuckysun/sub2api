"""One-release changes, local amd64 exports and positive rollback selection."""

import base64
import getpass
import gzip
import json
import re
import secrets
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

import build
from core import (
    CHARTS,
    NS,
    PHASE,
    ROOT,
    RUN,
    TARGET,
    E,
    K,
    P,
    cmd,
    digest,
    evidence,
    get,
    guard,
    helm,
    kub,
    latest,
    mutex,
    need,
    read,
    save,
    sha,
    ssh,
)


def secret_object(name, values):
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "p2a-" + name, "namespace": NS, "labels": PHASE},
        "immutable": True,
        "type": "Opaque",
        "stringData": values,
    }


def create_secrets(action, prepare_only=False):
    if prepare_only:
        need(action == "edge", "local preparation only applies to edge")
        latest("offline")
    else:
        guard()
    plans = {
        "init": {
            "pg": ["POSTGRES_PASSWORD"],
            "app": ["DATABASE_PASSWORD", "JWT_SECRET", "TOTP_ENCRYPTION_KEY"],
            "redis": ["REDIS_PASSWORD"],
            "admin": ["ADMIN_PASSWORD"],
        },
        "monitoring": {"grafana": ["GF_SECURITY_ADMIN_PASSWORD"]},
        "edge": {"edge": ["PROBE_TOKEN", "CF_API_TOKEN"]},
    }
    with mutex("secrets"):
        for group, keys in plans[action].items():
            p = P / ("secret-" + group + ".json")
            found = (
                ""
                if prepare_only
                else kub(
                    "get", "secret", "p2a-" + group, "--ignore-not-found", "-o", "json"
                )
            )
            if not p.exists():
                need(not found, "existing secret has no private record")
                values = {k: secrets.token_hex(32) for k in keys}
                if group == "edge":
                    need(sys.stdin.isatty(), "interactive Mac terminal required")
                    token = getpass.getpass("Cloudflare zone token (hidden): ")
                    need(
                        re.fullmatch(r"[a-zA-Z0-9_-]{40,256}", token),
                        "invalid CF token format",
                    )
                    values["CF_API_TOKEN"] = token
                save(p, values)
            values = read(p)
            need(set(values) == set(keys), "secret key mismatch")
            if prepare_only:
                print("Private input prepared locally. No cluster changes.")
                continue
            if found:
                meta = json.loads(found)
                need(
                    meta.get("immutable")
                    and meta["metadata"]["labels"].items() >= PHASE.items()
                    and {
                        k: base64.b64decode(v).decode() for k, v in meta["data"].items()
                    }
                    == values,
                    "refusing secret replacement",
                )
            else:
                kub("create", "-f", "-", data=json.dumps(secret_object(group, values)))
            if group == "edge":
                path = P / "probe.header"
                line = "X-Probe-Token: " + values["PROBE_TOKEN"] + "\n"
                if not path.exists():
                    with path.open("x") as f:
                        f.write(line)
                need(path.read_text() == line, "probe file drift")


def inspect_bundle(path, ref):
    with tarfile.open(path) as tar:
        manifest = json.load(tar.extractfile("manifest.json"))
        need(
            len(manifest) == 1 and manifest[0]["RepoTags"] == [ref],
            "unexpected image in package",
        )
        raw = tar.extractfile(manifest[0]["Config"]).read()
        cfg = json.loads(raw)
        need(
            cfg["architecture"] == "amd64"
            and cfg["os"] == "linux"
            and sha(raw) == Path(manifest[0]["Config"]).name,
            "wrong platform or configuration",
        )
        return "sha256:" + sha(raw)


def bundle(image, folder):
    ref = image["ref"]
    raw = folder / "image.tar"
    cmd(*build.DOCKER, "save", "--platform", "linux/amd64", "-o", raw, ref, timeout=300)
    config = inspect_bundle(raw, ref)
    path = folder / "image.tar.gz"
    with gzip.open(path, "wb", compresslevel=1) as out, raw.open("rb") as src:
        shutil.copyfileobj(src, out)
    return path, dict(
        image,
        index=image.get("index", image.get("config")),
        config=config,
        package=digest(path),
    )


def verify_package(path, info):
    need(
        digest(path) == info["package"]
        and inspect_bundle(path, info["ref"]) == info["config"],
        "image package drift",
    )


def remote_image(ref):
    need(
        re.fullmatch(r"local[.]invalid/(app|edge):[a-z0-9-]+", ref)
        and not ref.endswith(":offline"),
        "invalid ref",
    )
    info = json.loads(ssh("sudo -n k3s crictl inspecti -o json " + ref))
    status = info["status"]
    need(
        ref in status["repoTags"] and status["id"].startswith("sha256:"),
        "missing local image",
    )
    return status["id"]


def transfer(name, tested=False):
    if tested:
        approved = latest("offline")["images"][name]
        image = read(E / (name + "-rebuild.json"))
        need(
            image["ref"] == approved["ref"]
            and image["config"] == approved["index"]
            and image["commit"] == cmd("git", "rev-parse", "HEAD"),
            "offline build changed",
        )
    else:
        image = build.build(name, RUN)
    image["index"] = image.pop("config")
    with tempfile.TemporaryDirectory(dir=P) as folder:
        path, info = bundle(image, Path(folder))
        verify_package(path, info)
        if tested:
            need(info["config"] == approved["config"], "unverified config ID")
        ref = info["ref"]
        directory = ssh("umask 077; mktemp -d /tmp/p2a.XXXXXXXX")
        need(re.fullmatch("/tmp/p2a[.][a-zA-Z0-9]+", directory), "staging directory")
        try:
            cmd(
                "scp",
                "-F",
                P / "ssh_config",
                "-o",
                "ClearAllForwardings=yes",
                path,
                TARGET + ":" + directory + "/image.tar.gz",
                timeout=900,
            )
            ssh(
                f"""set -eu; cd {directory}
echo '{info["package"]}  image.tar.gz' | sha256sum -c -
sudo -n k3s ctr images ls -q > refs
if grep -Fxq '{ref}' refs; then exit 1; fi
gzip -dc image.tar.gz > image.tar
sudo -n k3s ctr images import --platform linux/amd64 image.tar""",
                timeout=400,
            )
            need(remote_image(ref) == info["config"], "remote config ID mismatch")
        finally:
            ssh(
                f"cd {directory} && rm -f image.tar.gz image.tar refs && rmdir {directory}"
            )
        save(evidence("images") / "package.json", info)
        return ref


def migrations():
    return {
        p.name: sha(p.read_text().strip().encode())
        for p in sorted((ROOT / "backend/migrations").glob("*.sql"))
        if p.read_text().strip()
    }


def verify_migrations(expected, actual):
    need(
        expected and expected == actual,
        "unexpected schema: separate migration review required",
    )


def schema():
    rows = kub(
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
        "SELECT filename,checksum FROM schema_migrations ORDER BY filename",
    )
    actual = dict(r.split("|") for r in rows.splitlines())
    verify_migrations(migrations(), actual)
    return sha(json.dumps(actual, sort_keys=True).encode())


def history(name):
    releases = json.loads(helm("list", "--filter", "^" + name + "$", "-o", "json"))
    return json.loads(helm("history", name, "-o", "json")) if releases else []


def revision(name, rev):
    values = json.loads(
        helm("get", "values", name, "--revision", str(rev), "-o", "json")
    )
    if name in ("app", "edge"):
        remote_image(values["images"][name])
    if name == "app":
        need(
            not values.get("probeFailure") and not values.get("bootstrap"),
            "refuse unsafe rollback",
        )
    return values


def deploy(
    name,
    bootstrap=False,
    acme=None,
    fail=False,
    alert=False,
    rollback=None,
    reuse_app=False,
    prepared=None,
):
    guard()
    need(
        prepared is None
        or (name == "app" and not (bootstrap or rollback or fail or reuse_app)),
        "prepared image only for standard app release",
    )
    need(
        name in CHARTS
        and (not bootstrap or name == "app")
        and (name == "edge") == bool(acme or rollback and name == "edge"),
        "use --acme only for edge",
    )
    with mutex("publish", True):
        need(
            not reuse_app or (name == "app" and not (bootstrap or rollback or fail)),
            "invalid configuration-only rollout",
        )
        h = history(name)
        old = next(
            (r for r in reversed(h) if r["status"] in ("deployed", "superseded")), None
        )
        record = {
            "release": name,
            "previous": old["revision"] if old else None,
            "commit": cmd("git", "rev-parse", "HEAD"),
        }
        path = evidence("publish")
        if name == "app":
            if bootstrap:
                latest("isolation")
                need(
                    not h
                    and kub(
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
                        "SELECT count(*) FROM pg_tables WHERE schemaname='public'",
                    )
                    == "0",
                    "bootstrap on non-empty target",
                )
            else:
                need(old, "bootstrap required")
                latest("bootstrap")
                record["schema"] = schema()
                previous = json.loads(
                    helm(
                        "get",
                        "values",
                        name,
                        "--revision",
                        str(old["revision"]),
                        "-o",
                        "json",
                    )
                )
                remote_image(previous["images"][name])
                if not previous.get("bootstrap"):
                    record["backup"] = latest("backup-pull")["sha256"]
        if name == "edge":
            latest("monitoring")
            if acme == "production":
                latest("acme-staging")
        if name == "edge" and old:
            revision(name, old["revision"])
        save(path / "before.json", record)
        if rollback:
            need(
                name in ("app", "edge", "monitoring")
                and any(
                    r["revision"] == rollback
                    and r["status"] in ("deployed", "superseded")
                    for r in h
                ),
                "unknown successful revision",
            )
            values = revision(name, rollback)
            if name == "app":
                need(
                    (P / f"app-{rollback}.schema").read_text() == record["schema"],
                    "rollback schema drift",
                )
            helm(
                "rollback",
                name,
                str(rollback),
                "--wait",
                "--timeout",
                "5m",
                timeout=340,
            )
        else:
            values = {
                "bootstrap": bootstrap,
                "probeFailure": fail,
                "alertTest": alert,
                "run": RUN,
                "acme": acme or "staging",
            }
            if name in ("app", "edge"):
                # Keep the exact validated binary through the setup-to-steady transition.
                if name == "app" and prepared is not None:
                    ref = prepared["ref"]
                    need(
                        ref.startswith("local.invalid/app:")
                        and prepared["commit"] == record["commit"]
                        and remote_image(ref) == prepared["config"],
                        "prepared image drift",
                    )
                elif name == "app" and fail:
                    need(
                        not previous.get("bootstrap")
                        and not previous.get("probeFailure"),
                        "invalid failure baseline",
                    )
                    ref = previous["images"]["app"]
                elif (
                    name == "app"
                    and not bootstrap
                    and (previous.get("bootstrap") or reuse_app)
                ):
                    ref = previous["images"][name]
                    approved = latest("offline")["images"]["app"]
                    need(
                        ref == approved["ref"]
                        and remote_image(ref) == approved["config"],
                        "application image changed",
                    )
                elif name == "edge" and acme == "production" and old:
                    stage = revision(name, old["revision"])
                    need(
                        stage.get("acme") == "staging",
                        "validate staging before production",
                    )
                    ref = stage["images"][name]
                else:
                    ref = transfer(
                        name, tested=bootstrap or (name == "edge" and not old)
                    )
                values["images"] = {name: ref}
                refs = (
                    read(E / "images.yaml")
                    if (E / "images.yaml").exists()
                    else {"images": {}}
                )
                refs["images"][name] = ref
                save(E / "images.yaml", refs, True)
            save(path / "settings.json", values)
            guard()
            helm(
                "upgrade",
                "--install",
                name,
                K / "charts" / name,
                "-f",
                K / "env/2a.yaml",
                "-f",
                path / "settings.json",
                "--wait",
                "--timeout",
                "60s" if fail else "5m",
                "--history-max",
                "10",
                timeout=350,
            )
        current = history(name)[-1]
        need(current["status"] == "deployed" and not fail, "unexpected rollout state")
        if name in ("app", "edge"):
            pod = "app-b" if name == "app" else "caddy-b"
            kub("rollout", "status", "deployment/" + pod, "--timeout=180s", timeout=200)
            pods = get("pods", "-l", "app=" + pod)["items"]
            need(
                len(pods) == 1
                and pods[0]["spec"]["containers"][0]["image"] == values["images"][name],
                "unexpected deployment image",
            )
            record.update(
                imageID=pods[0]["status"]["containerStatuses"][0]["imageID"],
                ref=values["images"][name],
            )
        if name == "app" and not bootstrap:
            need(schema() == record["schema"], "schema drift after deploy")
            with (P / f"app-{current['revision']}.schema").open("x") as f:
                f.write(record["schema"])
        record.update(
            revision=current["revision"], stage="helm-ready; business checks separate"
        )
        save(path / "rollout.json", record)
        return record
