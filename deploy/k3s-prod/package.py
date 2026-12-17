"""Assemble a local, credential-free delivery from the reviewed file list only."""

import io
import sys
import tarfile
from pathlib import Path

import check
import images


def package(source, output):
    check.verify_files()
    text = check.template()
    check.validate(check.read_docs(text))
    images.verify(source)
    files = [
        (check.HERE, row.split("  ", 1)[1])
        for row in (check.HERE / "SHA256SUMS").read_text().splitlines()
    ]
    files.append((check.HERE, "SHA256SUMS"))
    files += [(source, n) for n in ("app.tar", "app.manifest", "app.id", "app.sha256")]
    with (
        output.open("xb") as stream,
        tarfile.open(mode="w:gz", fileobj=stream, compresslevel=1) as archive,
    ):
        for base, name in files:
            path = base / name
            images.check(
                path.is_file() and not path.is_symlink(), "expected regular file"
            )
            info = archive.gettarinfo(str(path), arcname="sub2api-prod/" + name)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            with path.open("rb") as file:
                archive.addfile(info, file)
        raw = text.encode()
        info = tarfile.TarInfo("sub2api-prod/rendered.yaml")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
    print(images.digest(output), output.name)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("package.py TRANSPORT_DIR NEW_TAR_GZ")
    package(Path(sys.argv[1]), Path(sys.argv[2]))
