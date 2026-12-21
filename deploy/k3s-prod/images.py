"""Build the pinned production application and verify its Linux/amd64 transport."""

import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
LOCK = json.loads((HERE / "chart/release.json").read_text())
REF = LOCK["app"]
DOCKER = ["docker", "--context", "desktop-linux"]
SOURCES = [
    "Dockerfile",
    ".dockerignore",
    "deploy/docker-entrypoint.sh",
    "frontend",
    "docs/legal",
    "backend",
]


def output(*cmd):
    return subprocess.check_output(cmd, cwd=ROOT, text=True).strip()


def check(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def version_from_source():
    version = (ROOT / "backend/cmd/server/VERSION").read_text().strip().removeprefix("v")
    check(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version), "invalid application version")
    return version


def build():
    sha = LOCK["commit"]
    check(output("git", "rev-parse", sha + "^{commit}") == sha, "source commit missing")
    check(
        not output("git", "status", "--porcelain", "--", *SOURCES),
        "uncommitted build inputs",
    )
    check(
        not output("git", "diff", "--name-only", sha, "HEAD", "--", *SOURCES),
        "update source pin",
    )
    check(
        not output(*DOCKER, "images", "-q", REF),
        "ref already exists, use pack or bump release",
    )
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as archive:
        subprocess.run(
            ["git", "archive", sha, *SOURCES], cwd=ROOT, stdout=archive, check=True
        )
        archive.seek(0)
        subprocess.run(["tar", "-xf", "-", "-C", tmp], stdin=archive, check=True)
        ctx = Path(tmp)
        (ctx / "deploy/docker-entrypoint.sh").chmod(0o755)
        recipe = ctx / "Dockerfile"
        check(recipe.read_text().count("pnpm@9 --activate") == 1, "review frontend pin")
        recipe.write_text(
            recipe.read_text().replace(
                "pnpm@9 --activate", f"pnpm@{LOCK['pnpm']} --activate"
            )
        )
        base = LOCK["base"]
        version = (ctx / "backend/cmd/server/VERSION").read_text().strip().removeprefix("v")
        check(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version), "invalid application version")
        args = {
            "NODE_IMAGE": base["nodejs"],
            "GOLANG_IMAGE": base["golang"],
            "ALPINE_IMAGE": base["alpine"],
            "POSTGRES_IMAGE": base["pg"],
            "GOPROXY": "https://proxy.golang.org,direct",
            "GOSUMDB": "sum.golang.org",
            "COMMIT": sha,
            "VERSION": version,
        }
        cmd = DOCKER + [
            "buildx",
            "build",
            "--builder",
            "desktop-linux",
            "--platform",
            "linux/amd64",
            "--load",
            "--tag",
            REF,
            "--provenance=false",
        ]
        for key, value in args.items():
            cmd.extend(["--build-arg", key + "=" + value])
        subprocess.run(cmd + [tmp], check=True)


def inspect(path):
    with tarfile.open(path) as tar:
        records = json.load(tar.extractfile("manifest.json"))
        check(
            len(records) == 1 and records[0]["RepoTags"] == [REF],
            "unexpected archive refs",
        )
        name = records[0]["Config"]
        raw = tar.extractfile(name).read()
        data = json.loads(raw)
        config = hashlib.sha256(raw).hexdigest()
        check(
            Path(name).name == config
            and data["os"] == "linux"
            and data["architecture"] == "amd64",
            "incorrect image config or platform",
        )
        # Docker Desktop reports the OCI manifest ID. CRI reports the config ID.
        index = json.load(tar.extractfile("index.json"))["manifests"]
        check(
            len(index) == 1
            and index[0]["annotations"]["io.containerd.image.name"] == REF,
            "wrong OCI ref",
        )
        manifest_id = index[0]["digest"]

        def blob(digest):
            algo, key = digest.split(":")
            check(algo == "sha256", "unsupported digest")
            payload = tar.extractfile("blobs/sha256/" + key).read()
            check(hashlib.sha256(payload).hexdigest() == key, "corrupt OCI blob")
            return payload

        manifest = json.loads(blob(manifest_id))
        check(manifest["config"]["digest"] == "sha256:" + config, "OCI config mismatch")
        for layer in manifest["layers"]:
            blob(layer["digest"])
        return manifest_id, "sha256:" + config


def pack(dest):
    ident = output(
        *DOCKER,
        "image",
        "inspect",
        "--platform",
        "linux/amd64",
        REF,
        "--format",
        "{{.Id}}",
    )
    result = subprocess.check_output(
        DOCKER
        + [
            "run",
            "--rm",
            "--network=none",
            "--pull=never",
            "--platform",
            "linux/amd64",
            "--user",
            "1000:1000",
            REF,
            "--version",
        ],
        text=True,
        stderr=subprocess.STDOUT,
    )
    check(
        LOCK["commit"] in result and version_from_source() in result,
        "wrong binary",
    )
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = dest / "app.tar"
    check(
        not any(f.name != "app.tar" or f.is_symlink() for f in dest.iterdir()),
        "use a new package directory",
    )
    if not path.exists():
        subprocess.run(
            DOCKER + ["save", "--platform", "linux/amd64", "-o", str(path), REF],
            check=True,
        )
    manifest, config = inspect(path)
    check(ident in (manifest, config), "local Docker ID mismatch")
    (dest / "app.sha256").write_text(digest(path) + "  app.tar\n")
    (dest / "app.id").write_text(config + "\n")
    (dest / "app.manifest").write_text(manifest + "\n")
    print(result.strip(), ident)


def verify(dest):
    path = dest / "app.tar"
    check(
        (dest / "app.sha256").read_text() == digest(path) + "  app.tar\n",
        "transport digest mismatch",
    )
    manifest, config = inspect(path)
    check((dest / "app.id").read_text() == config + "\n", "transport config mismatch")
    check(
        (dest / "app.manifest").read_text() == manifest + "\n",
        "transport manifest mismatch",
    )
    release = {
        "ref": REF,
        "manifest": manifest,
        "config": config,
        "archive": digest(path),
    }
    check(
        json.loads((HERE / "transport.json").read_text()) == release,
        "not the reviewed transport",
    )
    print("Verified", REF, release["archive"])


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "verify":
        verify(Path(sys.argv[2]))
    elif len(sys.argv) == 3 and sys.argv[1] in ("build", "pack"):
        check(
            output(
                *DOCKER,
                "context",
                "inspect",
                "desktop-linux",
                "--format",
                "{{.Endpoints.docker.Host}}",
            ).startswith("unix:///"),
            "local Docker required",
        )
        if sys.argv[1] == "build":
            build()
        pack(Path(sys.argv[2]))
        verify(Path(sys.argv[2]))
    else:
        raise SystemExit("images.py build|pack|verify NEW_DIRECTORY")
