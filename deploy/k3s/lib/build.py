"""Build only committed application sources or the dedicated Caddy context."""

import hashlib
import json
import subprocess
import tempfile
import uuid
from pathlib import Path

K = Path(__file__).resolve().parents[1]
ROOT = K.parents[1]
DOCKER = ["docker", "--context", "desktop-linux"]


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def build(name, run):
    lock = json.loads((K / "versions.lock").read_text())
    images = lock["images"]
    sha = output("git", "rev-parse", "HEAD")
    if not output(
        *DOCKER,
        "context",
        "inspect",
        "desktop-linux",
        "--format",
        "{{.Endpoints.docker.Host}}",
    ).startswith("unix:///"):
        raise ValueError("local socket required")
    with tempfile.TemporaryDirectory() as tmp:
        ctx = Path(tmp)
        args = {"GOLANG_IMAGE": images["golang"], "ALPINE_IMAGE": images["alpine"]}
        if name == "app":
            sources = [
                "Dockerfile",
                ".dockerignore",
                "deploy/docker-entrypoint.sh",
                "frontend",
                "docs/legal",
                "backend",
            ]
            if output("git", "status", "--porcelain", "--", *sources):
                raise ValueError("commit application inputs first")
            with tempfile.TemporaryFile() as buf:
                subprocess.run(
                    ["git", "archive", sha, *sources], cwd=ROOT, stdout=buf, check=True
                )
                buf.seek(0)
                subprocess.run(["tar", "-xpf", "-", "-C", ctx], stdin=buf, check=True)
            (ctx / "deploy/docker-entrypoint.sh").chmod(0o755)
            recipe = ctx / "Dockerfile"
            recipe.write_text(
                recipe.read_text().replace(
                    "pnpm@9 --activate", "pnpm@" + lock["pnpm"] + " --activate"
                )
            )
            args.update(
                NODE_IMAGE=images["nodejs"],
                POSTGRES_IMAGE=images["pg"],
                COMMIT=sha,
                VERSION=(ctx / "backend/cmd/server/VERSION").read_text().strip()
                + "-2a."
                + uuid.uuid4().hex[:8],
                GOPROXY="https://proxy.golang.org,direct",
                GOSUMDB="sum.golang.org",
            )
        elif name == "edge":
            args.update(lock["build"])
            (ctx / "Dockerfile").write_bytes((K / "edge/Dockerfile").read_bytes())
        else:
            raise ValueError("unknown build")
        tree = hashlib.sha256(json.dumps(args, sort_keys=True).encode())
        for p in sorted(ctx.rglob("*")):
            if p.is_file():
                tree.update(
                    str(p.stat().st_mode & 0o777).encode()
                    + str(p.relative_to(ctx)).encode()
                    + b"\0"
                    + hashlib.sha256(p.read_bytes()).digest()
                )
        digest = tree.hexdigest()
        ref = f"local.invalid/{name}:{sha[:10]}-{digest[:12]}-{run.lower()}-{uuid.uuid4().hex[:8]}"
        cmd = DOCKER + [
            "buildx",
            "build",
            "--builder",
            "desktop-linux",
            "--platform",
            "linux/amd64",
            "--load",
            "-t",
            ref,
        ]
        for k, v in args.items():
            cmd.extend(["--build-arg", k + "=" + v])
        subprocess.run(cmd + [tmp], check=True, stdout=subprocess.DEVNULL)
        arch, config = output(
            *DOCKER, "image", "inspect", ref, "--format", "{{.Architecture}} {{.Id}}"
        ).split()
        if arch != "amd64":
            raise ValueError("image platform")
        return {"ref": ref, "config": config, "commit": sha, "inputs": digest}
