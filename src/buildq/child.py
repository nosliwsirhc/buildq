# SPDX-License-Identifier: MIT
"""Read subprocess output under a deadline, with an optional byte limit."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import threading
import time


def _find_prctl():
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl
    except (ImportError, OSError, AttributeError):  # a Python without ctypes, a libc without prctl
        return None


PRCTL = _find_prctl()  # looked up once, here, not in each child


def die_with(parent: int):
    """For a child about to exec: be killed if `parent` dies (PR_SET_PDEATHSIG), so a child started for
    a query never outlives a helper killed for taking too long; and if it died already, between
    the fork and here, go at once."""
    def setup() -> None:
        if PRCTL is not None:
            try:
                PRCTL(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
            except Exception:
                pass
        if os.getppid() != parent:
            os._exit(1)
    return setup


def read_chunk(fd, deadline, cancel=None, size=1 << 16) -> bytes | None:
    """None means deadline or cancellation, empty bytes means EOF."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    ready = select.select([fd] if cancel is None else [fd, cancel], [], [], left)[0]
    if not ready or cancel in ready:
        return None
    return os.read(fd, size)


def stream_command(argv, deadline, on_chunk, *, env=None, data=None, cancel=None, own_group=True) -> bool:
    """Children get no stdin except an optional single small protocol message."""
    if time.monotonic() >= deadline:
        return False
    # Keep group ownership independent of thread count. Only the pre-exec
    # hook needs a single-threaded caller to avoid deadlocks after fork.
    setup = die_with(os.getpid()) if own_group and threading.active_count() == 1 else None
    try:
        if cancel is not None and select.select([cancel], [], [], 0)[0]:
            return False
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                start_new_session=own_group, preexec_fn=setup)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    try:
        if data is not None:
            with proc.stdin:
                proc.stdin.write(data)
        fd = proc.stdout.fileno()
        while True:
            chunk = read_chunk(fd, deadline, cancel)
            if chunk is None:
                return False
            if not chunk:
                return proc.wait(timeout=max(0, deadline - time.monotonic())) == 0
            if on_chunk(chunk) is False:
                return False
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    finally:
        proc.stdout.close()
        if proc.returncode is None:
            try:
                if own_group:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass
            proc.wait()


def command_output(argv, deadline, limit, *, env=None, data=None, cancel=None, own_group=True) -> bytes | None:
    buf = bytearray()

    def take(chunk):
        if len(buf) + len(chunk) > limit:
            return False
        buf.extend(chunk)
        return True

    ok = stream_command(argv, deadline, take, env=env, data=data, cancel=cancel, own_group=own_group)
    return bytes(buf) if ok else None
