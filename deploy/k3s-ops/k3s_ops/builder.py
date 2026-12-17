"""Local Docker Desktop builds and offline Docker/OCI archive verification."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

from ._process import check_args, executable
from .config import (
    OpsLayout, _json, _unique, atomic_write_0600, clean_subprocess_env, ensure_releases_dir,
    utc_now, verify_controlled_dir, verify_controlled_file,
)
from .errors import BuildError, LauncherError
from .ledger import DIGEST, LOCAL_REPO, load_ledger, upsert_release, valid_ref, valid_tag

SOURCES = ("Dockerfile", ".dockerignore", "deploy/docker-entrypoint.sh", "frontend", "docs/legal", "backend")
RELEASE_PIN_PATH = Path("deploy/k3s-prod/chart/release.json")
PLATFORM = "linux/amd64"
_ROOT = Path(__file__).resolve().parents[3]


def resolve_docker_binary(override: Path | None = None) -> str:
    explicit = override or os.environ.get("SUB2API_DOCKER_BIN")
    candidates = [Path(explicit)] if explicit else [
        Path("/Applications/Docker.app/Contents/Resources/bin/docker"),
        Path("/usr/local/bin/docker"), Path("/opt/homebrew/bin/docker"),
    ]
    for path in candidates:
        try:
            return executable(path)
        except LauncherError:
            continue
    raise BuildError("DOCKER_MISSING", "未找到可信的 Docker Desktop 客户端。")


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check(ok):
    if not ok:
        raise BuildError("ARCHIVE_INVALID", "镜像归档、平台、标签或摘要校验失败。")


def _inspect(tar, expected_ref):
    files = {}
    for member in tar:
        name = member.name
        _check(name not in files and (member.isfile() or member.isdir())
               and not name.startswith("/") and ".." not in Path(name).parts
               and str(Path(name)) == name)
        files[name] = member

    def read(name):
        info = files[name]
        _check(info.isfile() and info.size <= 16 * 1024 * 1024)
        with tar.extractfile(info) as stream:
            return stream.read()

    def blob(descriptor, *, layer=False):
        digest = descriptor["digest"]
        _check(DIGEST.fullmatch(digest))
        key = digest[7:]
        name = "blobs/sha256/" + key
        info = files[name]
        _check(info.isfile() and descriptor.get("size", info.size) == info.size)
        if layer:
            with tar.extractfile(info) as stream:
                _check(hashlib.file_digest(stream, "sha256").hexdigest() == key)
            return name
        raw = read(name)
        _check(hashlib.sha256(raw).hexdigest() == key)
        return _json(raw.decode())

    records = json.loads(read("manifest.json"), object_pairs_hook=_unique)
    _check(isinstance(records, list) and len(records) == 1)
    record = records[0]
    tags = record["RepoTags"]
    _check(isinstance(tags, list) and len(tags) == 1 and valid_ref(tags[0]))
    ref = tags[0]
    _check(expected_ref is None or ref == expected_ref)
    descriptors = _json(read("index.json").decode())["manifests"]
    _check(isinstance(descriptors, list) and len(descriptors) == 1)
    descriptor = descriptors[0]
    _check(descriptor["annotations"]["io.containerd.image.name"] == ref)
    manifest = blob(descriptor)
    config = blob(manifest["config"])
    config_id = manifest["config"]["digest"]
    _check(record["Config"] == "blobs/sha256/" + config_id[7:]
           and config["os"] == "linux" and config["architecture"] == "amd64")
    layers = manifest["layers"]
    _check(isinstance(layers, list) and layers)
    names = [blob(layer, layer=True) for layer in layers]
    _check(record.get("Layers", names) == names)
    return {"ref": ref, "manifest_id": descriptor["digest"], "config_id": config_id}


def inspect_oci_archive(tar_path: Path, expected_ref: str | None = None) -> dict:
    try:
        with tarfile.open(tar_path) as tar:
            result = _inspect(tar, expected_ref)
        return {**result, "archive_sha256": sha256_file(tar_path), "size_bytes": tar_path.stat().st_size}
    except (tarfile.TarError, OSError, EOFError, ValueError, KeyError, TypeError, AttributeError,
            RecursionError, OverflowError):
        raise BuildError("ARCHIVE_INVALID", "镜像归档损坏或缺少必要字段。") from None


def _sidecars(info):
    return {
        "app.sha256": info["archive_sha256"] + "  app.tar\n",
        "app.id": info["config_id"] + "\n",
        "app.manifest": info["manifest_id"] + "\n",
    }


def verify_release_dir(release_dir: Path, expected_ref: str | None = None) -> dict:
    verify_controlled_dir(release_dir)
    for name in ("app.tar", "app.sha256", "app.id", "app.manifest", "manifest.json"):
        verify_controlled_file(release_dir / name)
    info = inspect_oci_archive(release_dir / "app.tar", expected_ref)
    try:
        for name, value in _sidecars(info).items():
            _check((release_dir / name).read_bytes() == value.encode())
        meta = _json((release_dir / "manifest.json").read_text())
        for key, value in info.items():
            if key != "size_bytes" or key in meta:
                _check(meta.get(key) == value)
    except (ValueError, OSError, RecursionError):
        raise BuildError("ARCHIVE_INVALID", "本地归档清单无效。") from None
    return info


class ImageBuilder:
    def __init__(self, repo_root: Path = _ROOT, *, docker_resolver=resolve_docker_binary, runner=None):
        self.root, self.resolve, self.run = repo_root, docker_resolver, runner or subprocess.run
        self.env = {"PATH": "/usr/bin:/bin"}

    def _command(self, argv, *, output=None, combined=False, timeout=60):
        check_args(argv)
        try:
            result = self.run(argv, cwd=self.root, env=self.env, check=False, timeout=timeout,
                              stdin=subprocess.DEVNULL, stdout=output or subprocess.PIPE,
                              stderr=subprocess.STDOUT if combined else subprocess.PIPE,
                              text=output is None)
            if not result.returncode:
                return result.stdout or ""
        except (OSError, subprocess.SubprocessError, UnicodeError):
            pass
        raise BuildError("BUILD_COMMAND_FAILED", "本地构建命令失败或超时，请检查 Git 与 Docker Desktop。")

    def _git(self, *args, **kwargs):
        return self._command(["git", *args], **kwargs)

    def check_git_status(self, *, allow_dirty: bool = False) -> dict:
        commit = self._git("rev-parse", "HEAD").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise BuildError("GIT_INVALID", "无法确认 Git 提交。")
        dirty = bool(self._git("status", "--porcelain").strip())
        sources_dirty = bool(self._git("status", "--porcelain", "--", *SOURCES).strip())
        dirty |= sources_dirty
        if dirty and allow_dirty is not True:
            raise BuildError("DIRTY_WORKTREE", "Git 工作区存在未提交改动；请先提交或显式传入允许未干净构建参数。")
        return {"commit": commit, "dirty": dirty, "sources_dirty": sources_dirty}

    @staticmethod
    def resolve_tag(commit_sha: str, *, tag: str | None = None, dirty: bool = False,
                    existing_tags=()) -> str:
        if tag is None:
            revision = 1
            suffix = "-dirty" if dirty else ""
            while (tag := f"{commit_sha[:12]}-r{revision}{suffix}") in existing_tags:
                revision += 1
        if not valid_tag(tag):
            raise BuildError("TAG_INVALID", "生产镜像标签无效。")
        return tag

    def _stage(self, ctx, state):
        if state["sources_dirty"]:
            # Exclude ignored credentials and caches, even in an opted-in dirty build.
            paths = self._git("ls-files", "-z", "--cached", "--others", "--exclude-standard",
                              "--", *SOURCES)
            for name in filter(None, paths.split("\0")):
                src, dest = self.root / name, ctx / name
                if (".." in Path(name).parts or not dest.is_relative_to(ctx)
                        or not src.resolve().is_relative_to(self.root.resolve())):
                    raise BuildError("SOURCE_INVALID", "构建文件越过源码目录。")
                if not os.path.lexists(src):
                    continue  # Deleted tracked file.
                if not src.is_file():
                    raise BuildError("SOURCE_INVALID", "构建输入必须为普通文件。")
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
        else:
            with tempfile.TemporaryFile() as stream:
                self._git("archive", "HEAD", "--", *SOURCES, output=stream, timeout=180)
                if self._git("rev-parse", "HEAD").strip() != state["commit"]:
                    raise BuildError("SOURCE_CHANGED", "准备构建时 Git 提交已变化。")
                stream.seek(0)
                with tarfile.open(fileobj=stream) as archive:
                    archive.extractall(ctx, filter="data")
        (ctx / "deploy/docker-entrypoint.sh").chmod(0o755)

    def _build_args(self, ctx, commit, tag):
        pin = _json((self.root / RELEASE_PIN_PATH).read_text())
        base, pnpm = pin["base"], pin["pnpm"]
        version = (ctx / "backend/cmd/server/VERSION").read_text().strip()
        recipe = ctx / "Dockerfile"
        text = recipe.read_text()
        if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", pnpm)
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
                or text.count("pnpm@9 --activate") != 1):
            raise BuildError("PIN_INVALID", "请核对应用版本、pnpm 锁定版本和 Dockerfile。")
        recipe.write_text(text.replace("pnpm@9 --activate", f"pnpm@{pnpm} --activate"))
        images = {"NODE_IMAGE": base["nodejs"], "GOLANG_IMAGE": base["golang"],
                  "ALPINE_IMAGE": base["alpine"], "POSTGRES_IMAGE": base["pg"]}
        if not all(re.fullmatch(r"[a-z0-9_-]+@sha256:[0-9a-f]{64}", value) for value in images.values()):
            raise BuildError("PIN_INVALID", "基础镜像缺少锁定摘要。")
        return {**images, "GOPROXY": "https://proxy.golang.org,direct", "GOSUMDB": "sum.golang.org",
                "COMMIT": commit, "VERSION": f"{version}-prod.{tag}"}

    def build(self, layout: OpsLayout, *, tag: str | None = None, allow_dirty: bool = False,
              dry_run: bool = False) -> dict:
        if dry_run:
            return {"dry_run": True, "platform": PLATFORM, "registry": "none",
                    "ref": f"{LOCAL_REPO}:" + self.resolve_tag("0" * 40, tag=tag),
                    "steps": ["git", "buildx", "version", "save", "verify", "ledger"]}
        binary = str(self.resolve())
        safe = {"HOME": str(layout.home_dir), "PATH": f"{Path(binary).parent}:/usr/bin:/bin"}
        self.env = {k: v for k, v in clean_subprocess_env(safe).items() if k in safe}

        def docker(*args, **kwargs):
            return self._command([binary, "--context", "desktop-linux", *args], **kwargs).strip()

        host = docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}")
        if not host.startswith("unix:///"):
            raise BuildError("DOCKER_CONTEXT", "仅允许本地 Docker Desktop 套接字。")
        state = self.check_git_status(allow_dirty=allow_dirty)
        commit = state["commit"]
        existing = {entry["tag"] for entry in load_ledger(layout)}
        ensure_releases_dir(layout)
        existing.update(path.name for path in layout.releases_dir.iterdir())
        while True:
            resolved = self.resolve_tag(commit, tag=tag, dirty=state["dirty"], existing_tags=existing)
            ref = f"{LOCAL_REPO}:{resolved}"
            if resolved not in existing and not docker("images", "-q", ref):
                break
            if tag is not None:
                raise BuildError("IMAGE_EXISTS", "镜像或发布记录已存在，请使用新标签。")
            existing.add(resolved)

        dest = layout.releases_dir / resolved
        dest.mkdir(mode=0o700)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ctx = Path(tmp)
                self._stage(ctx, state)
                args = self._build_args(ctx, commit, resolved)
                flags = [item for k, v in args.items() for item in ("--build-arg", f"{k}={v}")]
                docker("buildx", "build", "--builder", "desktop-linux", "--platform", PLATFORM,
                       "--load", "--tag", ref, "--provenance=false", *flags, tmp, timeout=3600)
            output = docker("run", "--rm", "--network=none", "--pull=never", "--platform", PLATFORM,
                            "--user", "1000:1000", ref, "--version", combined=True)
            version = args["VERSION"]
            # The generated version itself includes the short SHA. Require
            # independent evidence for the binary's embedded commit.
            version_pattern = rf"(?<![\w.+-]){re.escape(version)}(?![\w.+-])"
            commit_pattern = rf"\b(?:{commit}|{commit[:12]})\b"
            if not re.search(version_pattern, output) or not re.search(
                    commit_pattern, re.sub(version_pattern, "", output)):
                raise BuildError("VERSION_MISMATCH", "离线运行结果与提交或版本不一致。")
            path = dest / "app.tar"
            docker("save", "--platform", PLATFORM, "-o", str(path), ref, timeout=600)
            path.chmod(0o600, follow_symlinks=False)
            verify_controlled_file(path)
            info = inspect_oci_archive(path, ref)
            ident = docker("image", "inspect", "--platform", PLATFORM, ref, "--format", "{{.Id}}")
            if ident not in (info["manifest_id"], info["config_id"]):
                raise BuildError("IMAGE_ID_MISMATCH", "本地镜像 ID 与导出归档不一致。")
            entry = {**info, "tag": resolved, "commit": commit, "app_version": version,
                     "dirty": state["dirty"], "archive_path": f"{resolved}/app.tar",
                     "built_at": utc_now(), "source": "built", "distributed_nodes": {},
                     "deployed_verified": False, "verified_at": None, "previous_verified_ref": None}
            for name, value in _sidecars(info).items():
                atomic_write_0600(dest / name, value.encode())
            atomic_write_0600(dest / "manifest.json", json.dumps(entry, indent=2).encode())
            return upsert_release(layout, entry)
        except BaseException as error:
            shutil.rmtree(dest)
            if isinstance(error, (OSError, tarfile.TarError, ValueError, TypeError, KeyError)):
                raise BuildError("BUILD_INVALID", "构建上下文、版本配置或导出文件无效。") from None
            raise
