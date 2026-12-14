# SPDX-License-Identifier: MIT
"""One capacity question over SSH. Never transmit a build, checkout or environment."""

from __future__ import annotations

import json
import os
import platform
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor

from . import machine
from .child import command_output, read_chunk
from .overflow import valid_capacity, valid_target

METHOD = "buildq.capacity.v1"
LIMIT = 1024
PLATFORM = {"os": "linux", "arch": "x64"}


def parse_peers(entries: list[str]) -> dict[str, str]:
    peers = {}
    for entry in entries:
        name, _, host = entry.partition("=")
        key = "peer-" + name
        if (not valid_target(key) or key in peers or len(peers) >= 4
                or not re.fullmatch(r"(?:[a-z_][a-z0-9_-]{0,31}@)?[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host)):
            raise ValueError("expected up to four distinct --peer name=[user@]hostname entries")
        peers[key] = host
    return peers


def runner_status() -> str:
    """One dedicated runner account. A local process check cannot prove connectivity."""
    listeners = workers = 0
    try:
        for pid in machine.own_pids():
            try:
                name = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
            except OSError:
                continue
            if name == "Runner.Listener":
                listeners += 1
            elif name == "Runner.Worker":
                workers += 1
    except OSError:
        return "unknown"
    if listeners != 1:
        return "unknown"
    return "busy" if workers else "ready"


def read_query(fd: int) -> bytes:
    deadline = time.monotonic() + 2
    line = bytearray()
    try:
        while len(line) < LIMIT:
            chunk = read_chunk(fd, deadline, size=LIMIT - len(line))
            if not chunk:
                break
            line.extend(chunk)
            if b"\n" in chunk:
                return bytes(line) if line.endswith(b"\n") and line.count(b"\n") == 1 else b""
    except (ValueError, OSError):
        pass
    return b""


def answer(line: bytes, request) -> dict:
    """Restricted one-line JSON-RPC profile. Bad inputs never reach the queue."""
    reply = {"jsonrpc": "2.0", "id": None}
    try:
        msg = json.loads(line.decode("utf-8")) if len(line) <= LIMIT else None
    except (ValueError, RecursionError):
        msg = None
    if (not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0"
            or type(msg.get("id")) is not int or msg["id"] != 1):
        return dict(reply, error={"code": -32600, "message": "Invalid request"})
    reply["id"] = 1
    if msg.get("method") != METHOD:
        return dict(reply, error={"code": -32601, "message": "Method not found"})
    params = msg.get("params")
    if (not isinstance(params, dict) or set(params) != {"os", "arch", "cores", "memory_mib"}
            or not all(isinstance(params[k], str) for k in PLATFORM)
            or not valid_capacity(params["cores"], params["memory_mib"])):
        return dict(reply, error={"code": -32602, "message": "Invalid params"})
    status = "unknown"
    if (all(params[k] == v for k, v in PLATFORM.items()) and platform.system() == "Linux"
            and platform.machine() in ("x86_64", "amd64")):
        state = runner_status()
        if state == "unknown":
            return dict(reply, result="unknown")
        result = request({"op": "overflow_capacity", "cores": params["cores"],
                          "memory_mib": params["memory_mib"], "deadline": time.monotonic() + 1},
                         timeout=1.2, connect_timeout=0.3)
        if isinstance(result, dict) and result.get("type") == "overflow_capacity":
            if result.get("status") in ("ready", "busy"):
                status = "busy" if state == "busy" else result["status"]
    return dict(reply, result=status)


def check(host: str, data: bytes, identity: str | None = None, cancel=None) -> str:
    # A static remote command, pinned host keys and no inherited SSH config or forwards.
    argv = ["ssh", "-F", "none", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oUpdateHostKeys=no", "-oConnectTimeout=2"]
    if identity is not None:
        if not identity.strip():
            return "unknown"
        argv.extend(["-i", identity, "-oIdentitiesOnly=yes"])
    argv.extend(["--", host, "buildq overflow --capacity"])
    # Keep SSH in the workflow's process group so timeout also stops the probes.
    buf = command_output(argv, time.monotonic() + 4, LIMIT, data=data, cancel=cancel, own_group=False)
    if not buf:
        return "unknown"
    try:
        # Accept only the exact envelope, never a peer-supplied label or error text.
        if buf.endswith(b"\n") and buf.count(b"\n") == 1:
            reply = json.loads(buf.decode("utf-8"))
            if (isinstance(reply, dict) and type(reply.get("id")) is int
                    and reply.get("result") in ("ready", "busy")
                    and reply == {"jsonrpc": "2.0", "id": 1, "result": reply["result"]}):
                return reply["result"]
    except (ValueError, RecursionError):
        pass
    return "unknown"


def choose(peers: dict[str, str], hosted: str | None, cores: int, memory_mib: int,
           identity: str | None = None) -> tuple[str, bool]:
    """Use declared order, never response order. Uncertainty vetoes a rental."""
    if peers:
        query = {"jsonrpc": "2.0", "id": 1, "method": METHOD,
                 "params": dict(PLATFORM, cores=cores, memory_mib=memory_mib)}
        data = (json.dumps(query) + "\n").encode()
        # Closing the write end wakes every outstanding read, without waiting for
        # the slowest lower-priority host after an earlier one has said ready.
        cancel, signal = socket.socketpair()
        # Exit signal first, even on interrupt, before the pool joins workers.
        with cancel, ThreadPoolExecutor(max_workers=len(peers)) as pool, signal:
            answers = {name: pool.submit(check, host, data, identity, cancel) for name, host in peers.items()}
            unknown = False
            for name, future in answers.items():
                status = future.result()
                if status == "ready":
                    return name, False
                if status != "busy":
                    unknown = True
            if unknown:
                return "local", True
    return hosted or "local", False
