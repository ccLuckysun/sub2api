"""Offline Mac setup for the US2 production Caddy DNS-01 token only."""

import argparse
import getpass
import os
import pwd
import re
import runpy
import sys
import tempfile
import warnings
from pathlib import Path

helpers = runpy.run_path(str(Path(__file__).resolve().with_name("prepare-us2-mac.py")))
Stop = helpers["Stop"]
require = helpers["require"]
check_path = helpers["check_path"]


def check_format(value):
    require(
        re.fullmatch(rb"[A-Za-z0-9_-]{32,256}", value) is not None,
        "请只录入 Cloudflare API Token，勿附带引号、变量名或命令。",
    )


def prepare(home, check_only):
    root = helpers["production_dir"](home)
    check_path(root.parent, directory=True, parent=True)
    check_path(root, directory=True)
    directory = root / "caddy"
    target = directory / "cloudflare.token"
    if os.path.lexists(directory):
        check_path(directory, directory=True)
    if os.path.lexists(target):
        check_path(target)
        check_format(target.read_bytes())
        print("本机已有生产 Caddy Token，格式和权限通过，未覆盖。")
        return
    require(not check_only, "尚未录入生产 Caddy Token。")
    require(sys.stdin.isatty() and sys.stderr.isatty(), "请在 Mac 终端交互运行。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        value = getpass.getpass(
            "请粘贴仅限主域所在区域的生产 Caddy API Token（输入不显示），然后回车。"
        ).encode("ascii")
    check_format(value)
    directory.mkdir(mode=0o700, exist_ok=True)
    check_path(directory, directory=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        staged = Path(tmp) / "token"
        helpers["save"](staged, value)
        # Atomic publication without replacing another writer's target.
        os.link(staged, target)
    check_path(target)
    require(target.read_bytes() == value, "本地录入校验失败。")
    print("生产 Caddy Token 已在本机私有目录保存，格式和权限通过。")


def main():
    parser = argparse.ArgumentParser(description="在 Mac 本机准备 US2 生产 Caddy Token")
    parser.add_argument("--check", action="store_true", help="只检查本机已有文件")
    args = parser.parse_args()
    require(
        sys.platform == "darwin" and os.getuid() == os.geteuid() != 0,
        "请在 Mac 使用当前普通用户运行，勿使用 sudo。",
    )
    os.umask(0o077)
    prepare(Path(pwd.getpwuid(os.getuid()).pw_dir), args.check)
    print("未联网、未上传或验证云端权限，未改动 DNS。")


if __name__ == "__main__":
    try:
        main()
    except Stop as exc:
        sys.exit(str(exc))
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        sys.exit("已取消或无法隐藏输入。")
    except (OSError, ValueError, RuntimeError):
        sys.exit("无法安全录入，请核对目录、权限和输入。")
