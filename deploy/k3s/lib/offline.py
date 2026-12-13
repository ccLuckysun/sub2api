import math
import re
import sys
import tempfile
import unittest
from pathlib import Path

import build
import release
import yaml
from core import (
    BASE,
    CHARTS,
    LOCK,
    NS,
    PHASE,
    ROOT,
    Blocked,
    E,
    K,
    P,
    cmd,
    digest,
    need,
    read,
    source_digest,
)

FULL = "load-profile.json"
SHORT = "load-profile-short.json"


def profile(path):
    need(path is not None, "explicit --profile required")
    path = Path(path)
    checksum = path.with_suffix(".sha256")
    need(
        path in (E / FULL, E / SHORT)
        and not path.is_symlink()
        and not checksum.is_symlink()
        and digest(path) == checksum.read_text().strip(),
        "load profile digest",
    )
    short = path.name == SHORT
    ref = read(K / "env" / ("reference-short.json" if short else "reference.json"))
    p = read(path)
    need(
        set(p) == set(ref)
        and p["mode"] in ("reference", "target")
        and isinstance(p["source"], str)
        and p["source"].strip(),
        "load profile fields",
    )
    need(
        all(
            type(p[k]) in (int, float)
            and math.isfinite(p[k])
            and p[k] > 0
            and (k in ["http_rps", "burst_factor"] or type(p[k]) is int)
            for k in p
            if k not in ["mode", "source"]
        ),
        "invalid load amount",
    )
    need(
        (
            p == ref
            if short or p["mode"] == "reference"
            else p["source"].strip() != ref["source"]
            and p["warmup_minutes"] >= 10
            and p["steady_minutes"] >= 60
            and p["burst_minutes"] >= 5
        )
        and p["sample_seconds"] == 5
        and p["burst_factor"] >= 1.5,
        "invalid load basis",
    )
    return p


def docker(image, *args, entry=None, opts=()):
    return cmd(
        *build.DOCKER,
        "run",
        "--pull",
        "never",
        "--network",
        "none",
        "--rm",
        *opts,
        *(["--entrypoint", entry] if entry else []),
        image,
        *args,
        timeout=120,
    )


def render(chart, *extra):
    return (
        cmd(
            "helm",
            "template",
            chart,
            K / "charts" / chart,
            "-n",
            NS,
            "-f",
            K / "env/2a.yaml",
            *extra,
        )
        + "\n"
    )


def inspect_docs(docs):
    limits = {}
    for obj in docs:
        meta = obj["metadata"]
        need(
            obj["kind"] != "Secret" and meta["labels"].items() >= PHASE.items(),
            "Secret or missing label",
        )
        spec = obj.get("spec", {})
        if obj["kind"] == "Service":
            need(spec["type"] == "ClusterIP", "public service")
        if obj["kind"] not in ("StatefulSet", "Deployment"):
            continue
        pod = spec["template"]["spec"]
        name = meta["name"]
        need(
            spec["replicas"] == 1
            and pod["nodeSelector"] == {"sub2api.io/site": "us2"}
            and not pod.get("hostNetwork")
            and pod["automountServiceAccountToken"] == (name == "kube-state-metrics"),
            "placement/token drift",
        )
        for container in pod["containers"]:
            need(
                container["image"] in LOCK["images"].values()
                or (
                    container["imagePullPolicy"] == "Never"
                    and container["image"]
                    in ("local.invalid/app:offline", "local.invalid/edge:offline")
                ),
                "image drift",
            )
            need(
                all(
                    "hostPort" not in port
                    or (name == "caddy-b" and port["hostPort"] == 443)
                    for port in container["ports"]
                ),
                "hostPort",
            )
            limits[name] = int(
                container["resources"]["limits"]["memory"].removesuffix("Mi")
            )
            for item in container.get("env", []):
                if re.search("TOKEN|PASSWORD|SECRET|ENCRYPTION_KEY", item["name"]):
                    need(
                        "secretKeyRef" in item.get("valueFrom", {}), "plaintext secret"
                    )
    need(sum(limits.values()) == 2866 and len(limits) == 10, "resource mismatch")
    vols = list(yaml.safe_load_all((K / "storage/2a.yaml").read_text()))
    need(len(vols) == 14, "storage count")
    for pv, pvc in zip(vols[::2], vols[1::2]):
        a, b = pv["spec"], pvc["spec"]
        name = pvc["metadata"]["name"]
        need(
            a["claimRef"] == {"namespace": NS, "name": name}
            and a["storageClassName"] == b["storageClassName"] == ""
            and a["persistentVolumeReclaimPolicy"] == "Retain"
            and pv["metadata"]["name"] == b["volumeName"] == "p2a-us2-" + name
            and a["local"]["path"] == "/srv/sub2api-2a/" + name,
            "unsafe PV binding",
        )
    return limits


def tools(folder, configs):
    result = {}
    for f in ("install.sh", "k3s"):
        need(
            digest(BASE / "cache" / f) == LOCK["downloads"][f]["sha256"],
            "installer drift",
        )
    need(
        digest(
            ROOT
            / "backend/resources/model-pricing/model_prices_and_context_window.json"
        )
        == LOCK["pricing"],
        "pricing drift",
    )
    need(
        cmd("helm", "version", "--short").startswith("v" + LOCK["helm"] + ".")
        and ("v" + LOCK["kubectl"] + ".") in cmd("kubectl", "version", "--client"),
        "client drift",
    )
    for script in [
        K / "bootstrap/host.sh",
        K / "backup/backup.sh",
        K / "monitoring/metrics.sh",
    ]:
        cmd("bash", "-n", script)
    cmd(sys.executable, K.parent / "monitoring/grafana/lint-dashboards.py")
    for name in ("prom-config", "prom-rules", "alert-config", "caddy-config"):
        path = folder / name
        path.mkdir()
        for key, value in configs[name].items():
            (path / key).write_text(value)
    pro = LOCK["images"]["prometheus"]
    import shutil

    shutil.copytree(folder / "prom-rules", folder / "prom-config/rules")
    shutil.copytree(
        K.parent / "monitoring/prometheus/rules/tests",
        folder / "prom-config/rules/tests",
    )
    shutil.copyfile(
        K / "tests/offsite.yml", folder / "prom-config/rules/tests/offsite.yml"
    )
    mount = ["-v", str(folder / "prom-config") + ":/etc/prometheus:ro"]
    # Mount only generated configs into isolated validators. User 0 can read private evidence.
    mount.extend(["--user", "0:0"])
    docker(
        pro,
        "check",
        "config",
        "/etc/prometheus/prometheus.yml",
        entry="/bin/promtool",
        opts=mount,
    )
    docker(
        pro,
        "check",
        "rules",
        *["/etc/prometheus/rules/" + key for key in configs["prom-rules"]],
        entry="/bin/promtool",
        opts=mount,
    )
    docker(
        pro,
        "test",
        "rules",
        "/etc/prometheus/rules/tests/v2_test.yml",
        "/etc/prometheus/rules/tests/offsite.yml",
        entry="/bin/promtool",
        opts=mount,
    )
    docker(
        LOCK["images"]["alertmanager"],
        "check-config",
        "/a/alertmanager.yml",
        entry="/bin/amtool",
        opts=["--user", "0:0", "-v", str(folder / "alert-config") + ":/a:ro"],
    )
    for name in ("app", "edge"):
        img = image_input(name)
        ref = img["ref"]
        need(
            img["commit"] == cmd("git", "rev-parse", "HEAD")
            and img["config"]
            == cmd(*build.DOCKER, "image", "inspect", ref, "--format", "{{.Id}}"),
            "rebuild required",
        )
        with tempfile.TemporaryDirectory(dir=P) as t:
            path, meta = release.bundle(img, Path(t))
            release.verify_package(path, meta)
            with path.open("ab") as f:
                f.write(b"invalid")
            try:
                release.verify_package(path, meta)
            except Blocked:
                pass
            else:
                raise Blocked("modified bundle accepted")
            result[name] = meta
        opts = ["--platform", "linux/amd64", "--user", "0:0"]
        if name == "edge":
            routes(folder, ref)
            need(
                "dns.providers.cloudflare" in docker(ref, "list-modules", opts=opts),
                "Caddy plugin missing",
            )
            docker(
                ref,
                "validate",
                "--config",
                "/etc/caddy/Caddyfile",
                opts=opts
                + [
                    "-e",
                    "CF_API_TOKEN=" + "A" * 40,
                    "-e",
                    "PROBE_TOKEN=" + "0" * 64,
                    "-v",
                    str(folder / "caddy-config") + ":/etc/caddy:ro",
                ],
            )
        else:
            need(
                LOCK["pricing"]
                in docker(
                    ref,
                    "-ec",
                    "test -r /app/docker-entrypoint.sh; test -x /app/docker-entrypoint.sh; /app/sub2api -version; sha256sum /app/resources/model-pricing/*.json",
                    entry="sh",
                    opts=["--platform", "linux/amd64", "--user", "1000:1000"],
                ),
                "application image pricing",
            )
    return result


def image_input(name):
    # A post-release configuration check may target the exact accepted image.
    # Keep the initial bootstrap input and all original package evidence intact.
    if name == "app" and (E / "app-retest.json").exists():
        from core import latest

        img = read(E / "app-retest.json")
        stage = latest("release")["stages"][-1]
        need(
            img["ref"] == stage["ref"] and img["commit"] == stage["commit"],
            "unaccepted app image",
        )
        return img
    return read(E / (name + "-rebuild.json"))


def run(folder):
    p = profile(E / FULL)
    profiles = {FULL: digest(E / FULL)}
    if (E / SHORT).exists() or (E / SHORT).with_suffix(".sha256").exists():
        profile(E / SHORT)
        profiles[SHORT] = digest(E / SHORT)
    docs = []
    for chart in CHARTS:
        cmd("helm", "lint", K / "charts" / chart, "-f", K / "env/2a.yaml", "--strict")
        raw = render(chart)
        (folder / (chart + ".yaml")).write_text(raw)
        docs.extend(yaml.safe_load_all(raw))
        (E / (chart + ".yaml")).write_text(raw)
    configs = {
        d["metadata"]["name"]: d["data"] for d in docs if d["kind"] == "ConfigMap"
    }
    data_checks(folder, configs, docs)
    result = {
        "inputs": source_digest(),
        "profile": p["mode"],
        "profiles": profiles,
        "limits": inspect_docs(docs),
        "charts": CHARTS,
    }
    suite = unittest.defaultTestLoader.discover(str(K / "tests"))
    with (folder / "tests.txt").open("x") as log:
        runner = unittest.TextTestRunner(stream=log, verbosity=2)
        tests = runner.run(suite)
    need(
        tests.testsRun >= 10
        and tests.wasSuccessful()
        and not tests.skipped
        and not tests.expectedFailures,
        "offline regression failed",
    )
    import local_test

    result.update(
        tests=tests.testsRun,
        images=tools(folder, configs),
        integration=local_test.run(folder),
    )
    return result


def routes(folder, ref):
    cfg = (folder / "caddy-config/Caddyfile").read_text()
    cfg = "http://:18080 {\n" + cfg[cfg.index("    @probe") :].replace(
        "app-b:8080", "127.0.0.1:18081"
    )
    cfg += "\nhttp://:18081 {\n @leaked header X-Probe-Token *\n respond @leaked 409\n respond 200\n}\n"
    root = folder / "routing"
    root.mkdir()
    (root / "Caddyfile").write_text(cfg)
    (root / "probe.sh").write_bytes((K / "tests/routes.sh").read_bytes())
    log = docker(
        ref,
        "/test/probe.sh",
        entry="sh",
        opts=[
            "--platform",
            "linux/amd64",
            "--user",
            "0:0",
            "-e",
            "PROBE_TOKEN=" + "a" * 64,
            "-v",
            str(root) + ":/test:ro",
        ],
    )
    (folder / "routing.txt").write_text(log + "\n")


def data_checks(folder, configs, docs):
    root = folder / "db-check"
    root.mkdir()
    (root / "01-role.sql").write_text(configs["pg-init"]["01-role.sql"])
    for n in ("pg", "redis"):
        image = LOCK["images"][n]
        c = next(
            o["spec"]["template"]["spec"]["containers"][0]
            for o in docs
            if o["kind"] == "StatefulSet" and o["metadata"]["name"] == n
        )
        options = [
            "--user",
            "70:70" if n == "pg" else "999:1000",
            "-v",
            str(K / "tests" / f"{n}.sh") + ":/test.sh:ro",
        ]
        if n == "pg":
            root.chmod(0o755)
            (root / "01-role.sql").chmod(0o644)
            options += [
                "-v",
                str(root) + ":/docker-entrypoint-initdb.d:ro",
                "--tmpfs",
                "/var/lib/postgresql:uid=70,gid=70,mode=0700",
            ]
            args = []
        else:
            options += ["--tmpfs", "/data:uid=999,gid=1000,mode=0700"]
            args = [c["command"][-1]]
        out = docker(image, "/test.sh", *args, entry="sh", opts=options)
        (folder / (n + "-check.txt")).write_text(out + "\n")
        if n == "redis":
            need(
                all(v in out for v in ["noeviction", "268435456", "yes"]),
                "Redis runtime drift",
            )
        else:
            need("/var/lib/postgresql/18/" in out and "100" in out, "PG runtime drift")
