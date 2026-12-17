"""Mac-only preparation for US2. No deployment, remote access or external Python packages."""

import argparse
import getpass
import json
import os
import pwd
import re
import runpy
import secrets
import stat
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path
from uuid import UUID

PASSWORDS = ("POSTGRES_PASSWORD", "DATABASE_PASSWORD", "REDIS_PASSWORD")
KEY = "mac/recovery.agekey"
RECIPIENT = "host/recipient"
CLUSTER = "host/cluster.uid"


class Stop(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Stop(reason)


def check_path(path, directory=False, parent=False):
    info = path.lstat()
    mode = stat.S_IMODE(info.st_mode)
    kind = (
        stat.S_ISDIR(info.st_mode)
        if directory
        else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    )
    require(
        kind and info.st_uid == os.getuid() and path.resolve() == path,
        f"{path.name} 的类型、路径或所有者不符。",
    )
    wanted = 0o700 if directory else 0o600
    require(
        (mode & 0o022) == 0 if parent else mode == wanted,
        f"{path.name} 权限不符，请先核对，脚本不会修改已有权限。",
    )


def registered_uid(share):
    record = share / "sub2api-2a/private/target.json"
    check_path(record.parent.parent, directory=True, parent=True)
    check_path(record.parent, directory=True)
    check_path(record)
    # Only the kube-system UID is shared. Never reuse the test namespace UID.
    uid = json.loads(record.read_bytes()).get("clusterUID")
    require(
        isinstance(uid, str) and str(UUID(uid)) == uid and UUID(uid).int != 0,
        "登记文件中没有有效的集群 UID。",
    )
    return uid.encode("ascii")


def age_tools():
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin"):
        folder = Path(prefix)
        if all(os.access(folder / name, os.X_OK) for name in ("age", "age-keygen")):
            return folder
    raise Stop("未找到 Homebrew 的 age 和 age-keygen。")


def local(tool, *args, data=b""):
    result = subprocess.run(
        [str(tool), *args],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin"},
        timeout=15,
        check=False,
    )
    require(
        result.returncode == 0, "age 操作失败，请确认已安装支持 -pq=false 的 age 1.4。"
    )
    return result.stdout


def save(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    check_path(path)


def create(root, uid, tools):
    for name in ("database", "host", "mac"):
        (root / name).mkdir(mode=0o700)
    for name in PASSWORDS:
        save(root / "database" / name, secrets.token_hex(32).encode("ascii"))
    save(root / CLUSTER, uid)
    # host.py accepts the classic age1 recipient. age 1.4 defaults to hybrid keys.
    save(root / KEY, local(tools / "age-keygen", "-pq=false"))
    save(root / RECIPIENT, local(tools / "age-keygen", "-y", root / KEY).strip())


def verify(root, uid, tools):
    check_path(root, directory=True)
    for name in ("database", "host", "mac"):
        check_path(root / name, directory=True)
    for name in (KEY, RECIPIENT, CLUSTER):
        check_path(root / name)
    require((root / CLUSTER).read_bytes() == uid, "集群 UID 与原登记不一致。")
    values = set()
    for name in PASSWORDS:
        path = root / "database" / name
        check_path(path)
        value = path.read_bytes()
        require(re.fullmatch(rb"[0-9a-f]{64}", value), "密码文件格式错误。")
        values.add(value)
    require(len(values) == len(PASSWORDS), "三项密码必须互不相同。")
    recipient = (root / RECIPIENT).read_bytes()
    require(re.fullmatch(rb"age1[a-z0-9]{58}", recipient), "公钥格式与部署包不兼容。")
    # Reject plugin identities before passing any existing file to age.
    keys = [
        line
        for line in (root / KEY).read_bytes().splitlines()
        if line and not line.startswith(b"#")
    ]
    require(
        len(keys) == 1 and re.fullmatch(rb"AGE-SECRET-KEY-1[A-Z0-9]{58}", keys[0]),
        "恢复私钥格式错误。",
    )
    require(
        local(tools / "age-keygen", "-y", root / KEY).strip() == recipient,
        "公私钥不匹配。",
    )
    probe = secrets.token_bytes(32)
    encrypted = local(tools / "age", "-R", root / RECIPIENT, data=probe)
    require(
        local(tools / "age", "-d", "-i", root / KEY, data=encrypted) == probe,
        "本地加解密自检失败。",
    )


def production_dir(home):
    share = home / ".local/share"
    base = share / "sub2api-prod"
    root = base / "private"
    for directory in (home, home / ".local", share):
        check_path(directory, directory=True, parent=True)
    repo = Path(__file__).resolve().parents[1]
    require(
        repo not in root.parents
        and not any((d / ".git").exists() for d in (root, *root.parents)),
        "目标位于仓库内，已停止。",
    )
    return root


def prepare(home, tools, check_only):
    root = production_dir(home)
    base = root.parent
    share = base.parent
    uid = registered_uid(share)
    if not check_only:
        base.mkdir(mode=0o700, exist_ok=True)
    check_path(base, directory=True, parent=True)
    if os.path.lexists(root):
        verify(root, uid, tools)
        print("核验通过。已有配置保持不变。")
        return
    require(not check_only, "尚未准备配置。请先不带 --check 运行。")
    # Prepare privately on the destination filesystem, then publish all six files together.
    with tempfile.TemporaryDirectory(dir=base, prefix=".prepare-") as tmp:
        staging = Path(tmp) / "private"
        staging.mkdir(mode=0o700)
        create(staging, uid, tools)
        verify(staging, uid, tools)
        require(not os.path.lexists(root), "目标已存在，请运行 --check。")
        staging.rename(root)
    print("本机配置准备完成。三项密码、集群 UID、age 密钥对与加解密自检均通过。")


def gmail(home, check_only):
    """Prepare personal Gmail alerts offline, separate from any other channel."""
    root = production_dir(home)
    check_path(root.parent, directory=True, parent=True)
    check_path(root, directory=True)
    folder = root / "gmail"
    config = folder / "alertmanager.yml"
    names = ("smtp.from", "smtp.to", "smtp.auth")
    exists = os.path.lexists(folder)
    if exists:
        check_path(folder, directory=True)
        for name in names:
            check_path(folder / name)
        sender, recipient, code = [(folder / name).read_text() for name in names]
    else:
        require(not check_only, "尚未准备 Gmail 配置，请先运行 --gmail。")
        require(sys.stdin.isatty() and sys.stderr.isatty(), "请在 Mac 终端交互录入。")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            sender = getpass.getpass("发件 Gmail 主地址（不回显）：").strip().lower()
            recipient = (
                getpass.getpass("收件邮箱（回车使用发件邮箱，不回显）：").strip()
                or sender
            )
            code = getpass.getpass(
                "发件账号的 16 位 Google 应用专用密码（非登录密码，不回显）："
            )
            code = re.sub(r"[ \u00a0\u202f]", "", code)
    module = Path(__file__).resolve().parent / "k3s-prod/gmail.py"
    mail = runpy.run_path(str(module))
    try:
        mail["check_password"](code)
        expected = mail["production_config"](sender, recipient)
    except ValueError as exc:
        raise Stop(
            "请核对 Gmail 主地址、单个生产收件地址及 16 位应用专用密码。"
        ) from exc
    if exists:
        check_path(config)
        require(config.read_bytes() == expected, "Gmail 告警配置不一致，未覆盖。")
    else:
        with tempfile.TemporaryDirectory(dir=root, prefix=".mail-") as tmp:
            staged = Path(tmp) / "gmail"
            staged.mkdir(mode=0o700)
            for name, value in zip(names, (sender, recipient, code)):
                save(staged / name, value.encode("ascii"))
            save(staged / config.name, expected)
            require(not os.path.lexists(folder), "目标已存在，请使用 --gmail --check。")
            staged.rename(folder)
    print("Gmail 配置本地格式和权限核验通过。未登录、发信或验证送达。")


def main():
    parser = argparse.ArgumentParser(description="仅在 Mac 本机准备 US2 空库所需配置")
    parser.add_argument(
        "--gmail", action="store_true", help="本地准备个人 Gmail SMTP 配置"
    )
    parser.add_argument(
        "--check", action="store_true", help="仅检查，绝不创建或替换文件"
    )
    args = parser.parse_args()
    require(sys.platform == "darwin", "仅支持 macOS。")
    require(os.getuid() == os.geteuid() != 0, "请以当前普通用户运行，不要使用 sudo。")
    os.umask(0o077)
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if args.gmail:
        gmail(home, args.check)
    else:
        prepare(home, age_tools(), args.check)


if __name__ == "__main__":
    try:
        main()
    except Stop as exc:
        sys.exit("已停止：" + str(exc))
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        sys.exit("已取消或无法隐藏输入，已停止。")
    except FileNotFoundError:
        sys.exit("缺少登记文件、工具或配置，已停止。请勿删除已有文件。")
    except (
        OSError,
        ValueError,
        AttributeError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        sys.exit("本地文件或工具校验失败，已停止。请勿删除已有文件或发送其内容。")
