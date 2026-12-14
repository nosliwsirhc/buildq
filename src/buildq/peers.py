# SPDX-License-Identifier: MIT
"""One capacity question over SSH. Never transmit a build, checkout or environment."""

from __future__ import annotations

import json
import os
import platform
import re
import select
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from .overflow import valid_target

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
            or any(type(params[k]) is not int or params[k] < 1 for k in ("cores", "memory_mib"))):
        return dict(reply, error={"code": -32602, "message": "Invalid params"})
    status = "unknown"
    if (all(params[k] == v for k, v in PLATFORM.items()) and platform.system() == "Linux"
            and platform.machine() in ("x86_64", "amd64")):
        result = request({"op": "overflow_capacity", "cores": params["cores"],
                          "memory_mib": params["memory_mib"], "deadline": time.monotonic() + 1},
                         timeout=1.2, connect_timeout=0.3)
        if isinstance(result, dict) and result.get("type") == "overflow_capacity":
            if result.get("status") in ("ready", "busy"):
                status = result["status"]
    return dict(reply, result=status)


def check(host: str, data: bytes) -> str:
    # A static remote command, pinned host keys and no inherited SSH config or forwards.
    argv = ["ssh", "-F", "none", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oConnectTimeout=2", "--", host, "buildq overflow --capacity"]
    deadline = time.monotonic() + 4
    try:
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                proc.stdin.write(data)
                proc.stdin.close()
                buf = bytearray()
                while len(buf) <= LIMIT:
                    left = deadline - time.monotonic()
                    if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
                        return "unknown"
                    chunk = os.read(proc.stdout.fileno(), LIMIT + 1 - len(buf))
                    if not chunk:
                        break
                    buf.extend(chunk)
                if len(buf) > LIMIT or proc.wait(timeout=max(0, deadline - time.monotonic())):
                    return "unknown"
            finally:
                if proc.poll() is None:
                    proc.kill()
        # Accept only the exact envelope, never a peer-supplied label or error text.
        if buf.endswith(b"\n") and buf.count(b"\n") == 1:
            reply = json.loads(buf.decode("utf-8"))
            if (isinstance(reply, dict) and type(reply.get("id")) is int
                    and reply.get("result") in ("ready", "busy")
                    and reply == {"jsonrpc": "2.0", "id": 1, "result": reply["result"]}):
                return reply["result"]
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        pass
    return "unknown"


def choose(peers: dict[str, str], hosted: str | None, cores: int, memory_mib: int) -> tuple[str, bool]:
    """Use declared order, never response order. Uncertainty vetoes a rental."""
    if peers:
        query = {"jsonrpc": "2.0", "id": 1, "method": METHOD,
                 "params": dict(PLATFORM, cores=cores, memory_mib=memory_mib)}
        data = (json.dumps(query) + "\n").encode()
        with ThreadPoolExecutor(max_workers=len(peers)) as pool:
            answers = {name: pool.submit(check, host, data) for name, host in peers.items()}
        for name, future in answers.items():
            if future.result() == "ready":
                return name, False
        if any(f.result() != "busy" for f in answers.values()):
            return "local", True
    return hosted or "local", False
