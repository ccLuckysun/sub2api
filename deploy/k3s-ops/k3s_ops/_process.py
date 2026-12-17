"""Shared local process checks and bounded startup/shutdown for desktop and SSH."""

import os
from pathlib import Path
import signal
import stat
import subprocess
import time

from .config import LOOPBACK, clean_subprocess_env, verify_controlled_dir
from .errors import ConfigIsolationError, LauncherError, OpsError, redact_sensitive
from .tunnel import _probe, _query


def check_args(args: list[str]) -> None:
    if any(redact_sensitive(arg) != arg or "\x00" in arg or "\n" in arg for arg in args):
        raise ConfigIsolationError("UNSAFE_ARG", "子进程参数含敏感值或非法字符。")


def executable(path: Path) -> str:
    try:
        info = path.lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_uid in (os.getuid(), 0)
                and not info.st_mode & 0o022 and os.access(path, os.X_OK)):
            return str(path.absolute())
    except OSError:
        pass
    raise LauncherError("BINARY_INVALID", "未找到可信的可执行文件，请检查安装路径、链接和权限。")


def subdir(parent: Path, name: str) -> Path:
    path = parent / name
    path.mkdir(mode=0o700, exist_ok=True)
    verify_controlled_dir(path)
    return path


def client_env(values: dict[str, str]) -> dict[str, str]:
    # The foundation drops inherited KUBECONFIG, including overrides. Only
    # restore the validated value and pass the explicit client allowlist.
    env = clean_subprocess_env(values)
    env["KUBECONFIG"] = values["KUBECONFIG"]
    return {key: env[key] for key in values}


def listening(port: int) -> list[str]:
    return _query("/usr/sbin/lsof", "-nP", "+c", "0", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpcn")


def listener_pid(port: int, names: set[str]) -> int | None:
    fields = listening(port)
    pids = [int(f[1:]) for f in fields if f.startswith("p")]
    commands = [f[1:] for f in fields if f.startswith("c")]
    addresses = [f[1:] for f in fields if f.startswith("n")]
    if (len(pids) == len(commands) == 1 and commands[0] in names
            and addresses == [f"{LOOPBACK}:{port}"] and matches(pids[0], names)):
        return pids[0]
    return None


def matches(pid: int, names: set[str], marker: str = "") -> bool:
    if pid <= 1:
        return False
    # On macOS a non-final comm column truncates the path at 16 bytes.
    rows = _query("/bin/ps", "-ww", "-p", str(pid), "-o", "uid=,stat=,ucomm=,args=")
    if len(rows) != 1:
        return False
    fields = rows[0].split(None, 3)
    return (len(fields) == 4 and fields[0] == str(os.getuid()) and not fields[1].startswith("Z")
            and Path(fields[2]).name in names and marker in fields[3])


class Background:
    def __init__(self, *, port_prober=_probe, spawner=None, killer=None,
                 clock=time.monotonic, sleeper=time.sleep):
        self.probe, self.spawn, self.kill = port_prober, spawner or subprocess.Popen, killer or os.kill
        self.clock, self.sleep = clock, sleeper
        self.child = None

    def wait_for(self, predicate, timeout: float) -> bool:
        deadline = self.clock() + timeout
        while not predicate():
            if self.clock() >= deadline:
                return False
            self.sleep(0.1)
        return True

    def start_child(self, argv, env, ready, record, timeout: float, failure: OpsError) -> int:
        check_args(argv)
        try:
            proc = self.spawn(argv, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise failure from None
        self.child = proc
        try:
            if (not self.wait_for(lambda: proc.poll() is not None or ready(proc.pid), timeout)
                    or proc.poll() is not None):
                raise failure
            record(proc.pid)
            return proc.pid
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            raise

    def stop_pids(self, targets: set[int], checker, timeout: float, failure: OpsError) -> None:
        def alive(pid):
            if self.child is not None and self.child.pid == pid and self.child.poll() is not None:
                return False
            return pid > 1 and checker(pid)

        for sig, delay in ((signal.SIGTERM, timeout), (signal.SIGKILL, 2.0)):
            for pid in targets:
                if alive(pid):
                    try:
                        self.kill(pid, sig)
                    except ProcessLookupError:
                        pass
                    except OSError:
                        raise failure from None
            if self.wait_for(lambda: not any(map(alive, targets)), delay):
                return
        raise failure
