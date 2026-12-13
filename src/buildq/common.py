# SPDX-License-Identifier: MIT
"""Shared constants, paths, logging, JSON helpers, and size/duration parsing."""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import Future

VERSION = "0.3.0"
KIB, MIB, GIB = 1 << 10, 1 << 20, 1 << 30
UID = os.getuid()
FINISHED = ("succeeded", "failed", "cancelled", "lost")
DEVNULL = subprocess.DEVNULL
CI_UNITS = ("actions.runner.*", "gha-*", "*-runner-*", "gitlab-runner*")

_DAEMON_ENTRYPOINT: str | None = None
_CLIENT_ENTRYPOINT: str | None = None


def slowed_by_high(high: int, wait: float, wall: float) -> bool:
    """Crossing MemoryHigh alone is common. Only count sustained stalls."""
    return bool(high) and (wait >= 30.0 or (wall > 0 and wait >= 5.0 and wait / wall >= 0.05))


def set_daemon_entrypoint(path: str) -> None:
    """Record the executable script path when invoked via `bin/buildqd` or an installed copy."""
    global _DAEMON_ENTRYPOINT
    _DAEMON_ENTRYPOINT = os.path.abspath(path)


def set_client_entrypoint(path: str) -> None:
    """Record the executable script path when invoked via `bin/buildq` or an installed copy."""
    global _CLIENT_ENTRYPOINT
    _CLIENT_ENTRYPOINT = os.path.abspath(path)


def daemon_command() -> list[str]:
    """Command prefix to invoke buildqd (used to spawn `--supervise`)."""
    if _DAEMON_ENTRYPOINT:
        return [sys.executable, _DAEMON_ENTRYPOINT]
    return [sys.executable, "-m", "buildq.daemon"]


def client_command() -> list[str]:
    """Command prefix to invoke buildq (used by the daemon for `buildq source`)."""
    if _DAEMON_ENTRYPOINT:
        # Prefer the resolved launcher's own directory so an external symlink doesn't mix installs.
        for base in (os.path.dirname(os.path.realpath(_DAEMON_ENTRYPOINT)), os.path.dirname(_DAEMON_ENTRYPOINT)):
            beside = os.path.join(base, "buildq")
            if os.path.isfile(beside):
                return [sys.executable, beside]
    return [sys.executable, "-m", "buildq.client"]


def package_root() -> str:
    """Absolute parent directory containing the running `buildq` package."""
    return os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def _scheme_scripts_dirs(pkg_root: str) -> tuple[list[str], list[str]]:
    """Return `(matched, fallback)` scripts dirs for sysconfig schemes owning `pkg_root`."""
    import sysconfig
    default_scheme = sysconfig.get_default_scheme()
    user_scheme = sysconfig.get_preferred_scheme("user")
    seen: set[str] = set()
    schemes: list[str] = []
    for name in (default_scheme, user_scheme, *sysconfig.get_scheme_names()):
        if name and name not in seen:
            seen.add(name)
            schemes.append(name)
    matched: list[str] = []
    fallback: list[str] = []
    for scheme in schemes:
        try:
            paths = sysconfig.get_paths(scheme)
        except KeyError:
            continue
        scripts = paths.get("scripts")
        if not scripts:
            continue
        libs = {os.path.realpath(paths[k]) for k in ("purelib", "platlib") if paths.get(k)}
        real_scripts = os.path.realpath(scripts)
        if pkg_root in libs:
            if real_scripts not in matched:
                matched.append(real_scripts)
        elif scheme in (default_scheme, user_scheme):
            if real_scripts not in fallback:
                fallback.append(real_scripts)
    return matched, fallback


def client_bin_dir() -> str:
    """Directory holding the running `buildq` executable (for finding sibling buildq-shim)."""
    candidates: list[str] = []
    if _CLIENT_ENTRYPOINT:
        candidates.extend([os.path.dirname(os.path.realpath(_CLIENT_ENTRYPOINT)), os.path.dirname(_CLIENT_ENTRYPOINT)])
    else:
        if sys.argv and sys.argv[0] and os.path.isfile(sys.argv[0]):
            candidates.extend([os.path.dirname(os.path.realpath(sys.argv[0])), os.path.dirname(os.path.abspath(sys.argv[0]))])
        # Module-mode (`python -m buildq.client`) fallbacks: prefer the sysconfig scheme that owns
        # this package (e.g. user scripts for `pip install --user`, venv bin for a venv), then the
        # checkout's sibling `bin/`, then default/user fallbacks.
        root = package_root()
        matched, fallback = _scheme_scripts_dirs(root)
        candidates.extend(matched)
        candidates.append(os.path.normpath(os.path.join(root, "..", "bin")))
        candidates.extend(fallback)
        candidates.append(os.path.dirname(os.path.abspath(sys.executable)))
    for directory in candidates:
        if os.path.isfile(os.path.join(directory, "buildq-shim")):
            return directory
    return candidates[0] if candidates else os.path.dirname(os.path.realpath(__file__))


def module_pythonpath(existing: str | None = None, *, always: bool = False) -> str | None:
    """PYTHONPATH placing the running package root in the literal first entry for `-m buildq.*`
    child processes. Needed when running via `-m` (no entrypoint script) or when a stripped child
    env could drop user site-packages (`always=True`)."""
    if not always and _DAEMON_ENTRYPOINT is not None:
        return None
    root = package_root()
    if existing:
        raw = existing.split(os.pathsep)
        if raw[0] and os.path.isabs(raw[0]) and os.path.realpath(raw[0]) == root:
            return existing
        kept = [p for p in raw if p and not (os.path.isabs(p) and os.path.realpath(p) == root)]
        return os.pathsep.join([root, *kept])
    return root


def runtime_dir(state_dir: str | None = None) -> str:
    """User-private directory for the daemon socket.

    On systemd hosts, prefers $XDG_RUNTIME_DIR then /run/user/<uid> (matching buildq.socket).
    On non-systemd hosts, always uses the session-independent <state_dir>/run (or /tmp/buildq-<uid>
    if <state_dir>/run/buildq.sock would exceed Linux's 108-byte AF_UNIX limit) so boot-time init
    services and interactive login shells (including elogind/pam_rundir sessions) always agree on
    the same socket path and never lose it on logout. macOS takes the non-systemd path too: its
    $TMPDIR (/var/folders/...) is long and cleaned, and a LaunchAgent and a login shell needn't see
    the same $XDG_RUNTIME_DIR, so neither decides it; the length check (100 bytes) also keeps under
    Darwin's 104-byte sun_path.
    """
    if has_systemd_user():
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        if xdg:
            return xdg
        run_user = f"/run/user/{UID}"
        try:
            st = os.lstat(run_user)
            if stat.S_ISDIR(st.st_mode) and st.st_uid == UID and os.access(run_user, os.W_OK | os.X_OK):
                return run_user
        except OSError:
            pass
    cand = os.path.join(os.path.expanduser(state_dir) if state_dir else default_state_dir(), "run")
    if len(os.path.join(cand, "buildq.sock").encode("utf-8", errors="surrogateescape")) <= 100:
        return cand
    return f"/tmp/buildq-{UID}"  # noqa: S108 (verified private 0700 dir via ensure_private_dir)


def fallback_runtime_dirs(state_dir: str | None = None) -> set[str]:
    """Directories owned and managed by buildq itself when no systemd runtime dir is used."""
    sdir = os.path.expanduser(state_dir) if state_dir else default_state_dir()
    return {os.path.normpath(os.path.join(sdir, "run")), f"/tmp/buildq-{UID}"}  # noqa: S108


def ensure_private_dir(path: str) -> None:
    """Create `path` (0700) if missing and verify it is a real directory owned by UID (no symlinks),
    hardening its mode via an open directory descriptor."""
    if not path:
        return
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except OSError:
        pass
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(path, flags)
    except OSError as e:
        raise PermissionError(f"{path} is not an accessible private directory: {e}") from e
    try:
        st = os.fstat(dfd)
        if not stat.S_ISDIR(st.st_mode):
            raise PermissionError(f"{path} exists and is not a directory")
        if st.st_uid != UID:
            raise PermissionError(f"{path} belongs to uid {st.st_uid}, not {UID}")
        if stat.S_IMODE(st.st_mode) & 0o077:
            # dfd is an O_DIRECTORY fd; 0o700 is owner-only rwx (strictest private directory mode).
            # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
            os.fchmod(dfd, 0o700)
    finally:
        os.close(dfd)


def open_private_log(path: str) -> int:
    """Open `path` for append relative to a verified parent dirfd without following symlinks and
    with O_NONBLOCK (so an existing FIFO never hangs open() before S_ISREG is checked), verifying
    it is a regular file owned by UID and clamping mode via fchmod."""
    abs_path = os.path.abspath(os.path.expanduser(path))
    parent = os.path.dirname(abs_path) or "/"
    base = os.path.basename(abs_path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        pst = os.fstat(dfd)
        if not stat.S_ISDIR(pst.st_mode):
            raise PermissionError(f"{parent} is not a directory")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(base, flags, 0o600, dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"{path} is not a regular file")
        if st.st_uid != UID:
            raise PermissionError(f"{path} belongs to uid {st.st_uid}, not {UID}")
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.fchmod(fd, 0o600)
        os.set_blocking(fd, True)
    except Exception:
        os.close(fd)
        raise
    return fd


def write_private_file_atomic(path: str, text: str, *, enforce_parent_mode: bool = True) -> None:
    """Atomically write a private 0600 regular file inside a verified dirfd without following
    symlinks or using predictable temporary filenames. Only hardens the parent directory mode when
    `enforce_parent_mode` is True (e.g. inside buildq's own state_dir)."""
    abs_path = os.path.abspath(os.path.expanduser(path))
    parent = os.path.dirname(abs_path) or "/"
    base = os.path.basename(abs_path)
    if enforce_parent_mode:
        ensure_private_dir(parent)
    else:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    tmp_name = f".{base}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = -1
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_name, flags, 0o600, dir_fd=dfd)
        os.fchmod(fd, 0o600)
        data = text.encode("utf-8")
        while data:
            data = data[os.write(fd, data):]
        os.close(fd)
        fd = -1
        os.replace(tmp_name, base, src_dir_fd=dfd, dst_dir_fd=dfd)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name, dir_fd=dfd)
        except OSError:
            pass
        raise
    finally:
        os.close(dfd)


def default_socket(state_dir: str | None = None) -> str:
    return os.path.expanduser(os.environ.get("BUILDQ_SOCKET") or os.path.join(runtime_dir(state_dir), "buildq.sock"))


def default_state_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.expanduser(os.environ.get("BUILDQ_STATE_DIR") or os.path.join(base, "buildq"))


def default_config() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.expanduser(os.environ.get("BUILDQ_CONFIG") or os.path.join(base, "buildq", "config.toml"))


def default_pid_file(state: str | None = None) -> str:
    return os.path.join(state or default_state_dir(), "buildqd.pid")


def default_log_file(state: str | None = None) -> str:
    return os.path.join(state or default_state_dir(), "buildqd.log")


def has_systemd_user() -> bool:
    """Fast check for whether this machine runs systemd with systemctl installed."""
    if sys.platform == "darwin":
        return False
    return os.path.isdir("/run/systemd/system") and bool(shutil.which("systemctl"))


_log_lock = threading.Lock()
_log_file: str | None = None
_log_max_bytes: int = 4 << 20
_log_dup_stderr: bool = False


def configure_log_file(path: str | None, max_bytes: int = 4 << 20, *, dup_stderr: bool = False) -> None:
    """Route `log()` to a timestamped rotating file (for non-systemd background daemons)."""
    global _log_file, _log_max_bytes, _log_dup_stderr
    with _log_lock:
        _log_file = os.path.abspath(os.path.expanduser(path)) if path else None
        _log_max_bytes = max(64 << 10, int(max_bytes))
        _log_dup_stderr = bool(dup_stderr and _log_file)
        if _log_dup_stderr and _log_file:
            try:
                fd = open_private_log(_log_file)
                try:
                    os.dup2(fd, 1)
                    os.dup2(fd, 2)
                finally:
                    os.close(fd)
            except OSError:
                pass


def to_journal() -> bool:
    """Whether stdout is the journal: JOURNAL_STREAM holds its device and inode (sd_journal's way of
    telling; a shell in a terminal that systemd started inherits the variable, not the stream)."""
    try:
        device, inode = (int(x) for x in os.environ.get("JOURNAL_STREAM", "").split(":"))
        st = os.fstat(sys.stdout.fileno())
        return (st.st_dev, st.st_ino) == (device, inode)
    except (ValueError, OSError, AttributeError):
        return False


def log(message: str, level: int | None = None) -> None:
    """A line for the journal or log file, written whole even with threads logging; `level` (syslog:
    4 is warning) is marked only when stdout really is the journal."""
    with _log_lock:
        if _log_file:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            payload = "".join(f"{stamp} {line}\n" for line in message.split("\n"))
            try:
                parent = os.path.dirname(_log_file) or "/"
                base = os.path.basename(_log_file)
                os.makedirs(parent, mode=0o700, exist_ok=True)
                dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
                rotated = False
                try:
                    try:
                        st = os.lstat(base, dir_fd=dfd)
                        if stat.S_ISREG(st.st_mode) and st.st_uid == UID and st.st_size > _log_max_bytes:
                            bak = base + ".1"
                            try:
                                bst = os.lstat(bak, dir_fd=dfd)
                                if stat.S_ISLNK(bst.st_mode) or bst.st_uid != UID:
                                    bak = ""
                            except FileNotFoundError:
                                pass
                            if bak:
                                os.replace(base, bak, src_dir_fd=dfd, dst_dir_fd=dfd)
                                rotated = True
                    except OSError:
                        pass
                    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(base, flags, 0o600, dir_fd=dfd)
                finally:
                    os.close(dfd)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_uid != UID:
                        raise PermissionError(f"{_log_file} is not a private regular file")
                    if stat.S_IMODE(st.st_mode) & 0o077:
                        os.fchmod(fd, 0o600)
                    os.set_blocking(fd, True)
                    data = payload.encode(errors="backslashreplace")
                    while data:
                        data = data[os.write(fd, data):]
                    if rotated and _log_dup_stderr:
                        try:
                            os.dup2(fd, 1)
                            os.dup2(fd, 2)
                        except OSError:
                            pass
                finally:
                    os.close(fd)
                return
            except OSError:
                pass
        if level is not None and to_journal():  # journald reads the level of each line by itself
            message = "\n".join(f"<{level}>{line}" for line in message.split("\n"))
        sys.stdout.write(message + "\n")
        sys.stdout.flush()


def write_json(path: str, data) -> None:
    """Write a JSON file atomically: readers see the old contents or the new, never a part."""
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def thread_id(value) -> str | None:
    """Normalize an agent thread identifier (for example T3CODE_THREAD_ID), or return None."""
    return value.strip()[:200] or None if isinstance(value, str) else None


def read_json(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def peer_credentials(sock: socket.socket) -> tuple[int, int, int] | None:
    """(pid, uid, gid) of the process at the other end of a Unix socket, from the kernel, or None:
    SO_PEERCRED on Linux, LOCAL_PEERPID + LOCAL_PEERCRED on macOS."""
    if sys.platform == "darwin":
        from . import _darwin
        return _darwin.peer_cred(sock)
    try:
        pid, uid, gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                            struct.calcsize("3i")))
        return pid, uid, gid
    except (OSError, AttributeError):
        return None


def peer_cred(sock: socket.socket) -> tuple[int, int] | None:
    """(pid, uid) of the process at the other end of a Unix socket, or None."""
    cred = peer_credentials(sock)
    return (cred[0], cred[1]) if cred is not None else None


# --------------------------------------------------------------------------------------------
# Sizes, durations, numbers


def parse_size(value, total: int | None = None) -> int:
    """'16G', '512M', '1.5T', '2048K', a plain number of bytes, or '10%' of `total` -> bytes."""
    if isinstance(value, bool):
        raise ValueError(f"not a size: {value!r}")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"not a size: {value!r}")
        return int(value)
    text = str(value).strip()
    if text.endswith("%"):
        if total is None:
            raise ValueError(f"a percentage needs a total: {value!r}")
        share = float(text[:-1])
        if not 0 <= share <= 100:
            raise ValueError(f"not a percentage: {value!r}")
        return int(share / 100 * total)
    match = re.fullmatch(r"([0-9]*\.?[0-9]+)\s*([kKmMgGtT]?)(?:i?[bB])?", text)
    if not match:
        raise ValueError(f"not a size: {value!r}")
    unit = {"": 1, "k": KIB, "m": MIB, "g": GIB, "t": 1 << 40}[match.group(2).lower()]
    return int(float(match.group(1)) * unit)


def parse_duration(value) -> float:
    """'90', '90s', '10m', '2h', '7d' -> seconds."""
    if isinstance(value, bool):
        raise ValueError(f"not a duration: {value!r}")
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        match = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([smhd]?)\s*", str(value))
        if not match:
            raise ValueError(f"not a duration: {value!r}")
        seconds = float(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"not a duration: {value!r}")
    return seconds


def boolean(value, what: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{what} must be true or false")
    return value


def number(value, what: str, low: float, high: float, integer: bool = False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what} must be a number")
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{what} must be between {low:g} and {high:g}")
    if integer and int(value) != value:
        raise ValueError(f"{what} must be a whole number")
    return int(value) if integer else float(value)


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def fmt_size(n: float | None) -> str:
    n = n or 0
    if abs(n) >= 10 * GIB:
        return f"{n / GIB:.0f}G"
    if abs(n) >= GIB:
        return f"{n / GIB:.1f}G"
    return f"{n / MIB:.0f}M"



def sane_count(value, limit: float = 1e12) -> float | None:
    """A non-negative, finite number no larger than `limit` from a file another process wrote, or
    None. (float() of a huge integer raises OverflowError; NaN fails every comparison.)"""
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if 0 <= value <= limit else None



PENDING = object()  # a query run off the event loop whose answer isn't in yet


class InlineExecutor:
    """Runs each query at once, on the caller's thread (tests)."""

    def submit(self, fn, *args) -> Future:
        future: Future = Future()
        try:
            future.set_result(fn(*args))
        except BaseException as e:  # (as a pool's future would hold it)
            future.set_exception(e)
        return future

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        pass

