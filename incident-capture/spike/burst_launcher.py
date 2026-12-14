"""Owns vmagent and kills it when its controller dies, hangs or lets go of it.

usage: burst_launcher.py <controller pid> <deadline> <command...>
Deadlines are absolute time.monotonic() seconds, which all processes on a host share. stdin is
the heartbeat pipe: each line is a new deadline, or "stop" for a graceful stop. End of file means
the controller is gone. The first line on stdout is the pid of the command. Runs alone, with one
thread: vmagent's parent-death signal is bound to that thread, so killing this process kills it.
"""
import ctypes
import os
import select
import signal
import subprocess
import sys
import time

PR_SET_PDEATHSIG = 1
POLL_S = 0.1
STOP_TIMEOUT_S = 3
GO_LIMIT = "GOMAXPROCS"                # set by burst.py; the only other variable vmagent gets
_libc = ctypes.CDLL(None)


def _die_with(parent_pid: int):
    def hook() -> None:
        if _libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent_pid:
            os._exit(1)                # no death signal, or the parent died before it was set
    return hook


def _stop(child: subprocess.Popen) -> None:
    child.terminate()
    try:
        child.wait(STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        pass                           # the caller kills it


def watch(child: subprocess.Popen, controller: int, deadline: float) -> None:
    """Returns, or raises, when the child has to go."""
    pending = b""
    while child.poll() is None:
        left = deadline - time.monotonic()
        if left <= 0 or os.getppid() != controller:
            return
        if not select.select([0], [], [], min(left, POLL_S))[0]:
            continue
        data = os.read(0, 4096)
        if not data:
            return
        *lines, pending = (pending + data).split(b"\n")
        for line in lines:
            if line == b"stop":
                return _stop(child)
            deadline = float(line)


def main(argv: list[str]) -> None:
    controller, deadline, command = int(argv[0]), float(argv[1]), argv[2:]
    environ = {k: v for k, v in os.environ.items() if k.startswith("remoteWrite_") or k == GO_LIMIT}   # Python may add LC_CTYPE
    child = subprocess.Popen(command, env=environ, stdin=subprocess.DEVNULL, stdout=sys.stderr,
                             preexec_fn=_die_with(os.getpid()))
    try:
        print(child.pid, flush=True)
        watch(child, controller, deadline)
    finally:
        child.kill()
        child.wait()


if __name__ == "__main__":
    main(sys.argv[1:])
