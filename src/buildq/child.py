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


def stream_command(argv, deadline, on_chunk, *, env=None, data=None) -> bool:
    """Children get no stdin except an optional single small protocol message."""
    if time.monotonic() >= deadline:
        return False
    # preexec_fn can deadlock after fork in threaded clients. Keep SSH in the
    # caller's group so a workflow timeout also terminates outstanding checks.
    separate = threading.active_count() == 1
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                start_new_session=separate, preexec_fn=die_with(os.getpid()) if separate else None)
    except (OSError, subprocess.SubprocessError):
        return False
    try:
        if data is not None:
            with proc.stdin:
                proc.stdin.write(data)
        fd = proc.stdout.fileno()
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                return False
            chunk = os.read(fd, 1 << 16)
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
                if separate:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass
            proc.wait()


def command_output(argv, deadline, limit, *, env=None, data=None) -> bytes | None:
    buf = bytearray()

    def take(chunk):
        if len(buf) + len(chunk) > limit:
            return False
        buf.extend(chunk)
        return True

    return bytes(buf) if stream_command(argv, deadline, take, env=env, data=data) else None
