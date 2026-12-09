# SPDX-License-Identifier: MIT
"""macOS (Darwin) process and machine inspection through libproc, sysctl and the Mach host API.

Imported only when `sys.platform == "darwin"`. It gives `machine` what Linux reads from /proc:
per-process identity (start time, state, parents, groups), argv and environment, memory and CPU,
and machine-wide CPU ticks, memory, swap and the kernel's memory-pressure level. Pure ctypes over
libSystem; nothing outside the Python standard library.

Process start times are microseconds since the epoch (`pbi_start_tvsec * 10**6 + usec`): unique
enough to tell a reused pid from the process buildq saw, which is all buildq compares them for.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import struct
import threading

_libc = ctypes.CDLL(ctypes.util.find_library("c") or "/usr/lib/libSystem.B.dylib", use_errno=True)

CTL_KERN = 1
KERN_ARGMAX = 8
KERN_PROCARGS2 = 49

PROC_ALL_PIDS = 1
PROC_UID_ONLY = 4
PROC_PIDVNODEPATHINFO = 9
PROC_PIDPATHINFO_MAXSIZE = 4096
RUSAGE_INFO_V2 = 2

# p_stat values (sys/proc.h)
SIDL, SRUN, SSLEEP, SSTOP, SZOMB = 1, 2, 3, 4, 5
_STATE_LETTER = {SIDL: "R", SRUN: "R", SSLEEP: "S", SSTOP: "T", SZOMB: "Z"}

HOST_CPU_LOAD_INFO = 3
HOST_VM_INFO64 = 4
CPU_STATE_USER, CPU_STATE_SYSTEM, CPU_STATE_IDLE, CPU_STATE_NICE = range(4)

# struct xucred (sys/ucred.h): u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]
SOL_LOCAL = 0
LOCAL_PEERCRED = 0x001
LOCAL_PEERPID = 0x002
XUCRED_VERSION = 0
_XUCRED = struct.Struct("=IIh2x16I")  # 76 bytes on arm64 and x86_64


class RusageInfoV2(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64), ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64), ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64), ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64), ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64), ("ri_proc_exit_abstime", ctypes.c_uint64),
        ("ri_child_user_time", ctypes.c_uint64), ("ri_child_system_time", ctypes.c_uint64),
        ("ri_child_pkg_idle_wkups", ctypes.c_uint64), ("ri_child_interrupt_wkups", ctypes.c_uint64),
        ("ri_child_pageins", ctypes.c_uint64), ("ri_child_elapsed_abstime", ctypes.c_uint64),
        ("ri_diskio_bytesread", ctypes.c_uint64), ("ri_diskio_byteswritten", ctypes.c_uint64),
    ]


class VmStatistics64(ctypes.Structure):
    _fields_ = [
        ("free_count", ctypes.c_uint32), ("active_count", ctypes.c_uint32),
        ("inactive_count", ctypes.c_uint32), ("wire_count", ctypes.c_uint32),
        ("zero_fill_count", ctypes.c_uint64), ("reactivations", ctypes.c_uint64),
        ("pageins", ctypes.c_uint64), ("pageouts", ctypes.c_uint64), ("faults", ctypes.c_uint64),
        ("cow_faults", ctypes.c_uint64), ("lookups", ctypes.c_uint64), ("hits", ctypes.c_uint64),
        ("purges", ctypes.c_uint64),
        ("purgeable_count", ctypes.c_uint32), ("speculative_count", ctypes.c_uint32),
        ("decompressions", ctypes.c_uint64), ("compressions", ctypes.c_uint64),
        ("swapins", ctypes.c_uint64), ("swapouts", ctypes.c_uint64),
        ("compressor_page_count", ctypes.c_uint32), ("throttled_count", ctypes.c_uint32),
        ("external_page_count", ctypes.c_uint32), ("internal_page_count", ctypes.c_uint32),
        ("total_uncompressed_pages_in_compressor", ctypes.c_uint64),
    ]


class XswUsage(ctypes.Structure):
    _fields_ = [("xsu_total", ctypes.c_uint64), ("xsu_avail", ctypes.c_uint64), ("xsu_used", ctypes.c_uint64),
                ("xsu_pagesize", ctypes.c_uint32), ("xsu_encrypted", ctypes.c_uint32)]


class MachTimebaseInfo(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


_libc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
_libc.proc_pidinfo.restype = ctypes.c_int
_libc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
_libc.proc_listpids.restype = ctypes.c_int
_libc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
_libc.proc_pidpath.restype = ctypes.c_int
_libc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
_libc.proc_pid_rusage.restype = ctypes.c_int
_libc.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
_libc.sysctl.restype = ctypes.c_int
_libc.sysctlbyname.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                               ctypes.c_void_p, ctypes.c_size_t]
_libc.sysctlbyname.restype = ctypes.c_int
_libc.mach_host_self.argtypes = []
_libc.mach_host_self.restype = ctypes.c_uint32
_libc.host_statistics.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
_libc.host_statistics.restype = ctypes.c_int
_libc.host_statistics64.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
_libc.host_statistics64.restype = ctypes.c_int
_libc.mach_timebase_info.argtypes = [ctypes.POINTER(MachTimebaseInfo)]
_libc.mach_timebase_info.restype = ctypes.c_int

_HOST = _libc.mach_host_self()  # one send right for the process's life (each call adds a reference)
_tb = MachTimebaseInfo()
_TIMEBASE = (_tb.numer, _tb.denom) if _libc.mach_timebase_info(ctypes.byref(_tb)) == 0 and _tb.denom else (1, 1)


def _abs_to_ns(value: int) -> int:
    """Mach absolute-time units (rusage CPU times on Apple silicon) to nanoseconds."""
    return value * _TIMEBASE[0] // _TIMEBASE[1]


# --------------------------------------------------------------------------------------------
# sysctl


def sysctl_raw(name: str) -> bytes | None:
    size = ctypes.c_size_t(0)
    key = name.encode()
    if _libc.sysctlbyname(key, None, ctypes.byref(size), None, 0) != 0 or not size.value:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if _libc.sysctlbyname(key, buf, ctypes.byref(size), None, 0) != 0:
        return None
    return buf.raw[: size.value]


def sysctl_int(name: str) -> int | None:
    raw = sysctl_raw(name)
    if raw is None:
        return None
    if len(raw) == 8:
        return struct.unpack("=q", raw)[0]
    if len(raw) == 4:
        return struct.unpack("=i", raw)[0]
    return None


def sysctl_str(name: str) -> str | None:
    raw = sysctl_raw(name)
    return raw.split(b"\0", 1)[0].decode(errors="replace") if raw else None


# --------------------------------------------------------------------------------------------
# Machine-wide


def cpu_times() -> tuple[int, int]:
    """(all ticks, idle ticks) summed over every CPU since boot (HOST_CPU_LOAD_INFO)."""
    ticks = (ctypes.c_uint32 * 4)()
    count = ctypes.c_uint32(4)
    if _libc.host_statistics(_HOST, HOST_CPU_LOAD_INFO, ticks, ctypes.byref(count)) != 0:
        raise OSError("host_statistics(HOST_CPU_LOAD_INFO) failed")
    return sum(ticks), ticks[CPU_STATE_IDLE]


def page_size() -> int:
    return sysctl_int("hw.pagesize") or os.sysconf("SC_PAGE_SIZE")


_PAGE = page_size()


def vm_statistics() -> VmStatistics64 | None:
    vm = VmStatistics64()
    count = ctypes.c_uint32(ctypes.sizeof(VmStatistics64) // 4)
    if _libc.host_statistics64(_HOST, HOST_VM_INFO64, ctypes.byref(vm), ctypes.byref(count)) != 0:
        return None
    return vm


def mem_total() -> int:
    return sysctl_int("hw.memsize") or 0


def mem_available(total: int | None = None) -> int:
    """What a new build could still use without pushing others into compression or swap: all of
    memory less what applications hold (anonymous pages, excluding purgeable ones the kernel may
    drop), wired memory and the compressor's pages. File cache and free pages count as available,
    as Activity Monitor's "Memory Used" leaves them out. Every term is a Python int, so a counter
    that jumps between reads can't wrap: the result is clamped to [0, total]."""
    total = mem_total() if total is None else total
    vm = vm_statistics()
    if vm is None or not total:
        return 0
    app = max(0, int(vm.internal_page_count) - int(vm.purgeable_count))
    used = (app + int(vm.wire_count) + int(vm.compressor_page_count)) * _PAGE
    return max(0, min(total, total - used))


def swap_usage() -> tuple[int, int]:
    """(swap total, swap used) in bytes, from vm.swapusage; (0, 0) when it can't be read."""
    raw = sysctl_raw("vm.swapusage")
    if not raw or len(raw) < ctypes.sizeof(XswUsage):
        return 0, 0
    xsw = XswUsage.from_buffer_copy(raw[: ctypes.sizeof(XswUsage)])
    return int(xsw.xsu_total), int(xsw.xsu_used)


# kern.memorystatus_vm_pressure_level: 1 normal, 2 warning, 4 critical. buildq's scheduler thinks in
# Linux PSI percentages (`mem_psi_block` defaults to 10), so a warning reads as well over that and
# critical as severe; normal (or no answer) is 0.
_PRESSURE_PSI = {1: (0.0, 0.0), 2: (20.0, 40.0), 3: (40.0, 60.0), 4: (60.0, 90.0)}


def memory_pressure() -> tuple[float, float]:
    """(full, some) memory pressure as PSI-like percentages from the kernel's pressure level."""
    level = sysctl_int("kern.memorystatus_vm_pressure_level")
    return _PRESSURE_PSI.get(level or 1, (0.0, 0.0))


def boot_id() -> str | None:
    """kern.bootsessionuuid: changes at every boot, like Linux's boot_id."""
    return sysctl_str("kern.bootsessionuuid") or None


def pid_max() -> int:
    return sysctl_int("kern.maxproc") or 99998


# --------------------------------------------------------------------------------------------
# Processes


def list_pids(uid: int | None = None) -> list[int]:
    """Pids of every process (or those whose effective uid is `uid`)."""
    kind, arg = (PROC_ALL_PIDS, 0) if uid is None else (PROC_UID_ONLY, uid)
    for _ in range(4):
        need = _libc.proc_listpids(kind, arg, None, 0)
        if need <= 0:
            return []
        n = need // 4 + 64
        buf = (ctypes.c_int * n)()
        got = _libc.proc_listpids(kind, arg, buf, ctypes.sizeof(buf))
        if got <= 0:
            return []
        if got < ctypes.sizeof(buf):
            return [p for p in buf[: got // 4] if p > 0]
    return [p for p in buf if p > 0]


# struct kinfo_proc (sys/sysctl.h), 648 bytes on arm64 and x86_64: the fields buildq reads. Unlike
# proc_pidinfo, sysctl(KERN_PROC) answers for every process, other users' and zombies included.
KERN_PROC, KERN_PROC_PID, KERN_PROC_UID = 14, 1, 5
_KINFO_SIZE = 648
_KP_START = struct.Struct("=qi")  # kp_proc.p_un.__p_starttime: struct timeval at offset 0
_KP_STAT, _KP_COMM, _KP_COMM_LEN = 36, 243, 17  # kp_proc.p_stat (char), kp_proc.p_comm[MAXCOMLEN+1]
_KP_PPID_PGID = struct.Struct("=ii")  # kp_eproc.e_ppid, e_pgid
_KP_PPID_AT, _KP_UID_AT = 560, 420  # kp_eproc.e_ppid; kp_eproc.e_ucred.cr_uid (effective uid)


def _parse_kinfo(raw: bytes, at: int = 0) -> tuple[int, int, str, int, int, int, str]:
    sec, usec = _KP_START.unpack_from(raw, at)
    pid = struct.unpack_from("=i", raw, at + 40)[0]
    ppid, pgid = _KP_PPID_PGID.unpack_from(raw, at + _KP_PPID_AT)
    uid = struct.unpack_from("=I", raw, at + _KP_UID_AT)[0]
    comm = raw[at + _KP_COMM: at + _KP_COMM + _KP_COMM_LEN].split(b"\0", 1)[0].decode(errors="replace")
    state = _STATE_LETTER.get(raw[at + _KP_STAT], "S")
    return pid, sec * 1_000_000 + usec, state, ppid, pgid, uid, comm


def _kinfo_sysctl(mib3: int, arg: int) -> bytes | None:
    mib = (ctypes.c_int * 4)(CTL_KERN, KERN_PROC, mib3, arg)
    for _ in range(4):
        size = ctypes.c_size_t(0)
        if _libc.sysctl(mib, 4, None, ctypes.byref(size), None, 0) != 0:
            return None
        size.value += 32 * _KINFO_SIZE  # room for processes started in between
        buf = ctypes.create_string_buffer(size.value)
        if _libc.sysctl(mib, 4, buf, ctypes.byref(size), None, 0) == 0:
            return buf.raw[: size.value]
        if ctypes.get_errno() != 12:  # ENOMEM: it grew again; ask once more
            return None
    return None


def kinfo(pid: int):
    """(start, state letter, ppid, pgid, euid, comm) of a process, or None if no process has the pid."""
    try:
        pid = int(pid)
        if pid < 0:
            return None
        raw = _kinfo_sysctl(KERN_PROC_PID, pid)
    except (OverflowError, ValueError, TypeError, ctypes.ArgumentError):
        return None
    if not raw or len(raw) < _KINFO_SIZE:
        return None
    got = _parse_kinfo(raw)
    return got[1:] if got[0] == pid else None


def all_kinfo(uid: int) -> dict[int, tuple]:
    """kinfo() of every process whose effective uid is `uid`, in one sysctl."""
    raw = _kinfo_sysctl(KERN_PROC_UID, uid) or b""
    out = {}
    for at in range(0, len(raw) - _KINFO_SIZE + 1, _KINFO_SIZE):
        got = _parse_kinfo(raw, at)
        if got[0] > 0:
            out[got[0]] = got[1:]
    return out


def rusage(pid: int) -> RusageInfoV2 | None:
    ru = RusageInfoV2()
    try:
        if _libc.proc_pid_rusage(int(pid), RUSAGE_INFO_V2, ctypes.byref(ru)) != 0:
            return None
    except (OverflowError, ValueError, TypeError, ctypes.ArgumentError):
        return None
    return ru


def getsid(pid: int) -> int:
    try:
        return os.getsid(pid)
    except OSError:
        return -1


def proc_stat(pid: int):
    """(start, state letter, ppid) of a process, or None if it's gone."""
    info = kinfo(pid)
    return info[:3] if info is not None else None


def cpu_ticks(pid: int, clk_tck: int) -> tuple[int, int, int, int]:
    """(utime, stime, cutime, cstime) in `clk_tck` ticks: the process's own CPU and that of the
    children it has reaped (proc_pid_rusage); zeros when it can't be read."""
    ru = rusage(pid)
    if ru is None:
        return 0, 0, 0, 0

    def ticks(v: int) -> int:
        return _abs_to_ns(int(v)) * clk_tck // 1_000_000_000

    return (ticks(ru.ri_user_time), ticks(ru.ri_system_time),
            ticks(ru.ri_child_user_time), ticks(ru.ri_child_system_time))


def proc_stat_full(pid: int, clk_tck: int, info=None, with_times: bool = True):
    """Linux /proc/<pid>/stat's (start, state, ppid, pgrp, sid, utime, stime, cutime, cstime)."""
    info = kinfo(pid) if info is None else info
    if info is None:
        return None
    times = cpu_ticks(pid, clk_tck) if with_times else (0, 0, 0, 0)
    return (info[0], info[1], info[2], info[3], getsid(pid), *times)


def proc_memory(pid: int) -> tuple[int, int] | None:
    """(physical footprint, 0) of a process: the kernel's own figure for the memory the process is
    charged with (anonymous and compressed pages, not shared file cache), as Activity Monitor
    shows. Falls back to resident size. Swap per process isn't reported; footprint includes it."""
    ru = rusage(pid)
    if ru is not None:
        return int(ru.ri_phys_footprint or ru.ri_resident_size), 0
    return None


def proc_io(pid: int) -> tuple[int, int] | None:
    ru = rusage(pid)
    return (int(ru.ri_diskio_bytesread), int(ru.ri_diskio_byteswritten)) if ru is not None else None


_ARGMAX: int | None = None
_args_buf = threading.local()


def _procargs(pid: int) -> bytes | None:
    global _ARGMAX
    if _ARGMAX is None:
        _ARGMAX = max(4096, sysctl_int("kern.argmax") or 1 << 20)
    buf = getattr(_args_buf, "buf", None)
    if buf is None:  # one buffer per thread, reused: a scan reads every process's arguments
        buf = _args_buf.buf = ctypes.create_string_buffer(_ARGMAX)
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, int(pid))
    size = ctypes.c_size_t(_ARGMAX)
    try:
        if _libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
    except (OverflowError, ValueError, TypeError, ctypes.ArgumentError):
        return None
    return ctypes.string_at(buf, size.value)


def proc_args_env(pid: int) -> tuple[list[bytes], list[bytes]] | None:
    """(argv, environment entries) of a process this user may read, from KERN_PROCARGS2."""
    raw = _procargs(pid)
    if raw is None or len(raw) < 4:
        return None
    argc = struct.unpack_from("=i", raw)[0]
    pos = raw.find(b"\0", 4)  # the exec path
    if pos < 0:
        return None
    while pos < len(raw) and raw[pos] == 0:
        pos += 1
    parts = raw[pos:].split(b"\0")
    argv = parts[:argc]
    env = []
    for part in parts[argc:]:
        if not part:
            break
        env.append(part)
    return argv, env


def proc_cmdline(pid: int) -> list[str]:
    got = proc_args_env(pid)
    return [a.decode(errors="replace") for a in got[0]] if got else []


def proc_environ(pid: int) -> list[bytes] | None:
    got = proc_args_env(pid)
    return got[1] if got else None


def proc_path(pid: int) -> str | None:
    buf = ctypes.create_string_buffer(PROC_PIDPATHINFO_MAXSIZE)
    try:
        n = _libc.proc_pidpath(int(pid), buf, PROC_PIDPATHINFO_MAXSIZE)
    except (OverflowError, ValueError, TypeError, ctypes.ArgumentError):
        return None
    return buf.raw[:n].decode(errors="replace") if n > 0 else None


def proc_comm(pid: int) -> str | None:
    info = kinfo(pid)
    return info[5] if info is not None else None


# struct proc_vnodepathinfo { struct vnode_info_path pvi_cdir, pvi_rdir; }, each a 152-byte
# vnode_info followed by char vip_path[MAXPATHLEN].
_VIP_INFO, _MAXPATHLEN = 152, 1024
_VNODEPATHINFO_SIZE = 2 * (_VIP_INFO + _MAXPATHLEN)


def proc_cwd(pid: int) -> str | None:
    buf = ctypes.create_string_buffer(_VNODEPATHINFO_SIZE)
    try:
        n = _libc.proc_pidinfo(int(pid), PROC_PIDVNODEPATHINFO, 0, buf, _VNODEPATHINFO_SIZE)
    except (OverflowError, ValueError, TypeError, ctypes.ArgumentError):
        return None
    if n != _VNODEPATHINFO_SIZE:
        return None
    path = buf.raw[_VIP_INFO: _VIP_INFO + _MAXPATHLEN].split(b"\0", 1)[0]
    return path.decode(errors="surrogateescape") or None


def children_of(pid: int, uid: int) -> list[int]:
    return [p for p, info in all_kinfo(uid).items() if info[2] == pid]


# --------------------------------------------------------------------------------------------
# Sockets


def peer_cred(sock) -> tuple[int, int, int] | None:
    """(pid, uid, gid) of the process at the other end of a local socket: LOCAL_PEERPID and
    LOCAL_PEERCRED (an xucred whose first group is the peer's effective gid)."""
    try:
        pid = struct.unpack("=i", sock.getsockopt(SOL_LOCAL, LOCAL_PEERPID, 4))[0]
        raw = sock.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, _XUCRED.size)
    except OSError:
        return None
    if len(raw) < 12:
        return None
    raw = raw.ljust(_XUCRED.size, b"\0")
    version, uid, ngroups, *groups = _XUCRED.unpack(raw[: _XUCRED.size])
    if version != XUCRED_VERSION:
        return None
    gid = groups[0] if ngroups > 0 else -1
    return pid, uid, gid
