# SPDX-License-Identifier: MIT
"""buildq CLI client: submit, run, wait, status, logs, cancel, report, and query."""

from __future__ import annotations

import argparse
import collections
import fcntl
import glob
import hashlib
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid

from . import common, machine
from .common import FINISHED, VERSION

socket_path = common.default_socket
state_dir = common.default_state_dir
fmt_size = common.fmt_size


def _cmd_top(args) -> int:
    from . import top
    return top.cmd_top(args)


def _cmd_update(args) -> int:
    from . import update
    return update.cmd_update(args)


def note(text: str) -> None:
    print(f"buildq: {text}", file=sys.stderr, flush=True)




def fmt_age(seconds) -> str:
    seconds = max(0, int(seconds or 0))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d{(seconds % 86400) // 3600:02d}h"


def parse_duration(text: str) -> float:
    import re
    match = re.fullmatch(r"\s*([0-9]*\.?[0-9]+)\s*([smhd]?)\s*", str(text))
    if not match:
        raise argparse.ArgumentTypeError(f"not a duration: {text!r} (try 90s, 10m or 2h)")
    return float(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]


def short_path(path) -> str:
    if not path:
        return ""
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


# --------------------------------------------------------------------------------------------
# Talking to the daemon


class Lost(Exception):
    """The connection to the daemon failed or went quiet."""


class Channel:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buffer = b""

    def send(self, message: dict) -> None:
        try:
            self.sock.settimeout(10)
            self.sock.sendall((json.dumps(message) + "\n").encode())
        except OSError as e:
            raise Lost(str(e)) from e

    def poll(self, timeout: float) -> dict | None:
        """The next message, or None if none arrives within `timeout` seconds."""
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                ready, _, _ = select.select([self.sock], [], [], remaining)
                if not ready:
                    return None
                self.sock.settimeout(5)
                chunk = self.sock.recv(65536)
            except OSError as e:
                raise Lost(str(e)) from e
            if not chunk:
                raise Lost("the daemon closed the connection")
            self.buffer += chunk
        line, _, self.buffer = self.buffer.partition(b"\n")
        try:
            return json.loads(line)
        except ValueError as e:
            raise Lost(f"a message from the daemon isn't JSON: {line[:200]!r}") from e

    def recv(self, timeout: float) -> dict:
        message = self.poll(timeout)
        if message is None:
            raise Lost(f"no answer from the daemon in {timeout:.0f}s")
        return message

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def connect(timeout: float, socket_timeout: float = 5) -> Channel | None:
    """Connect, retrying while the daemon restarts: up to `timeout` seconds while the socket
    refuses connections, and 2 seconds (or `timeout`, if less) while it doesn't exist (a daemon
    that isn't installed)."""
    start = time.monotonic()
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(socket_timeout)
        try:
            sock.connect(socket_path())
            cred = common.peer_cred(sock)
            if cred is None:
                raise OSError("can't read the socket's peer credentials")
            uid = cred[1]
            if uid != os.getuid():
                sock.close()
                note(f"refusing {socket_path()}: it belongs to uid {uid}, not to this user")
                return None
            return Channel(sock)
        except OSError as e:
            sock.close()
            limit = min(2.0, timeout) if isinstance(e, FileNotFoundError) else timeout
            if time.monotonic() - start >= limit:
                return None
            time.sleep(0.25)


def request(message: dict, timeout: float = 15, connect_timeout: float = 3) -> dict | None:
    channel = connect(connect_timeout, min(5.0, timeout))
    if channel is None:
        return None
    try:
        channel.send(message)
        return channel.recv(timeout)
    except Lost:
        return None
    finally:
        channel.close()


def command_for(verb: str, rest: str = "") -> str:
    """How to type `buildq VERB REST` here. A wrapper in front of buildq that takes --VERB (such as
    `wrapper --submit <command>`, `wrapper --wait <ticket>`) sets BUILDQ_AS to its name, so the
    hints name what its users type."""
    wrapper = os.environ.get("BUILDQ_AS", "").strip()
    if wrapper:
        return f"{wrapper} --{verb}{' ' + rest if rest else ''}"
    if verb in ("submit", "run") and rest:
        rest = "-- " + rest
    return f"buildq {verb}{' ' + rest if rest else ''}"


LONG_RUN = 8 * 60  # past this, a tool call that runs the command may well be cut off


def daemon_hint() -> str:
    if common.has_systemd_user():
        return "systemctl --user status buildq; journalctl --user -u buildq"
    return "buildq daemon status; buildq daemon logs"


def unreachable() -> int:
    note(f"the queue daemon isn't answering at {socket_path()} ({daemon_hint()})")
    return 75


# --------------------------------------------------------------------------------------------
# Describing tickets


def state_text(row: dict) -> str:
    state = row["state"]
    if state == "queued":
        ahead = row.get("ahead")
        place = f", {ahead} ahead" if ahead else ""
        return f"queued for {fmt_age(row['waited'])}{place}"
    if state == "starting":
        return "starting"
    if state == "running":
        return f"running for {fmt_age(row['elapsed'])}, after {fmt_age(row['waited'])} in the queue"
    after = f" after {fmt_age(row['elapsed'])}" if row.get("elapsed") is not None else ""
    if state == "succeeded":
        return f"succeeded{after}"
    if state == "failed":
        bits = [f"exit {row['exit']}"] if row.get("exit") is not None else []
        if row.get("oom"):
            bits.append("killed for memory")
        if row.get("timed_out"):
            bits.append("timed out")
        detail = f" ({', '.join(bits)})" if bits else ""
        return f"failed{detail}{after}"
    if state == "cancelled":
        return f"cancelled{after}"
    return f"lost{after}"


def title(row: dict) -> str:
    return row.get("name") or row["label"]


def summary_line(row: dict) -> str:
    text = f"{row['short']} {state_text(row)}"
    if row.get("measured") and row["state"] in FINISHED:
        text += f"; peak {fmt_size(row['mem_peak'])}, {row['peak_cores']:.1f} cores"
    if row.get("error"):
        text += f"; {row['error']}"
    return text


def print_ticket(row: dict) -> None:
    print(f"ticket {row['id']}  ({row['lane']} lane{', priority ' + str(row['priority']) if row.get('priority') else ''})")
    print(f"  state     {state_text(row)}")
    if row["state"] == "queued" and row.get("reason"):
        print(f"  waiting   {row['reason']}")
    if row.get("error"):
        print(f"  error     {row['error']}")
    if row.get("name"):
        print(f"  name      {row['name']}")
    print(f"  command   {row['label']}")
    print(f"  in        {short_path(row['cwd'])}")
    src = row.get("source")
    if src:
        if row.get("source_changed"):  # (found as it started or as it ended)
            checked = ("; it changed after it was recorded, so the result isn't of this source"
                       if row["state"] in FINISHED else
                       "; it changed after it was recorded, so the result won't count as this source's")
        elif row.get("source_verified"):
            checked = "; the same when the build started and ended"
        elif row.get("source_verified") is False:  # finished, but a check of it failed
            checked = "; it couldn't be checked, so no later run reuses it"
        else:
            checked = ""
        print(f"  source    commit {src['commit'][:10]}{' + uncommitted changes' if src.get('dirty') else ''}"
              f" (fingerprint {src['fingerprint'][:12]}){checked}")
    if row.get("caller"):
        print(f"  from      {row['caller']}")
    if row.get("agent") and row["state"] == "queued":  # the agent session that dropped it off (#71)
        print("  agent     " + ("the session that dropped it off is running" if row["agent"] == "alive" else
                              "the session that dropped it off has ended: unless that session comes back or "
                              "someone waits on the ticket, it's cancelled while still queued"))
    if row.get("frozen"):
        print("  paused    to give the machine its memory back; it goes on once there is room")
    if row.get("requeues"):
        n, for_ci = row["requeues"], row.get("ci_stops") or 0
        why = ("stopped to free memory" if not for_ci else "stopped to make room for CI jobs' builds" if for_ci == n
               else f"{n - for_ci} to free memory, {for_ci} to make room for CI jobs' builds")
        print(f"  requeued  {n} time{'s' if n != 1 else ''} ({why}), then started over")
    if row["state"] in ("starting", "running") and row.get("measured"):
        print(f"  using     {row['cores_now']:.1f} cores, {fmt_size(row['mem_now'])} now; "
              f"peak {fmt_size(row['mem_peak'])}, {row['peak_cores']:.1f} cores")
    elif row["state"] in FINISHED and row.get("measured"):
        print(f"  used      peak {fmt_size(row['mem_peak'])}, {row['peak_cores']:.1f} cores at most, "
              f"{row['avg_cores']:.1f} on average")
    some, full = row.get("mem_wait_some") or 0, row.get("mem_wait_full") or 0
    if some >= 1 or row.get("mem_high"):
        over = "; it went over its MemoryHigh, where the kernel slows it" if row.get("mem_high") else ""
        print(f"  memory    waited on memory {some:.0f}s ({full:.0f}s with all of it waiting){over}")
    if row.get("granted"):
        live = " (resized live through its jobserver)" if row.get("elastic") else ""
        print(f"  cores     {row['granted']} given{live}; it can use up to {row['want']}")
    print(f"  expected  {row['est_cores']:g} cores, {fmt_size(row['est_mem'])} ({row['est_src']})")
    if row.get("log"):
        print(f"  log       {short_path(row['log'])}")


def print_overview(s: dict) -> None:
    m, b, c = s["machine"], s.get("budget") or {}, s["config"]
    print(f"buildqd {s['version']} ({s['runner']} runner): {m['cores']} cores, {m['busy']:.1f} busy "
          f"(target {b.get('cpu_cap', 0):.1f}); memory {fmt_size(m['mem_available'])} available of "
          f"{fmt_size(m['mem_total'])} (floor {fmt_size(c['mem_floor'])}); pressure cpu "
          f"{m['psi_cpu_some_avg10']:.0f}%, memory {m['psi_mem_full_avg10']:.0f}%")
    if b:
        print(f"room for new builds: {max(b['free_cores'], 0):.1f} cores, {fmt_size(max(b['free_mem'], 0))} "
              f"(after {fmt_size(b['growth_reserved'])} held for running builds to grow into)")
    if s.get("paused"):
        p = s["paused"]
        print(f"PAUSED for {fmt_age(s['now'] - (p.get('since') or s['now']))}"
              f"{': ' + p['reason'] if p.get('reason') else ''}. Nothing new starts until `buildq resume`.")
    gh = s.get("github_status") or {}
    if gh.get("pending") or gh.get("expired") or gh.get("failed"):
        parts = [f"{gh.get('pending', 0)} pending" + (f" ({gh['missing']} awaiting push)" if gh.get("missing") else "")]
        if gh.get("delivered"):
            parts.append(f"{gh['delivered']} delivered")
        if gh.get("expired"):
            parts.append(f"{gh['expired']} expired" + (f" ({gh['revivable']} revivable)" if gh.get("revivable") else ""))
        if gh.get("failed"):
            parts.append(f"{gh['failed']} failed")
        print(f"GitHub statuses: {', '.join(parts)}" + (f"; last error: {gh['last_error']}" if gh.get("last_error") else ""))
    print()
    running, queued, recent = s["running"], s["queued"], s.get("recent") or []
    print(f"running {len(running)} of at most {c['max_jobs']}")
    for r in running:
        if r.get("outside"):
            use = f"~{r['est_cores']:g} cores ~{fmt_size(r['est_mem'])}"
            tag = f"  [outside the queue: holds {os.path.basename(r['outside'])}]"
        else:
            cores = f"{r['cores_now']:.1f}/{r['granted'] or r['est_cores']:g} cores" if r["measured"] else f"~{r['est_cores']:g} cores"
            memory = f"{fmt_size(r['mem_now'])}/{fmt_size(r['est_mem'])}" if r["measured"] else f"~{fmt_size(r['est_mem'])}"
            use, tag = f"{cores} {memory}", "  [paused: memory is short]" if r.get("frozen") else ""
        print(f"  {r['short']:<9} {r['lane']:<6} {fmt_age(r['elapsed']):>6}  {use:<22} {title(r)}{tag}")
    print(f"queued {len(queued)}")
    for r in queued:
        print(f"  {r['short']:<9} {r['lane']:<6} {fmt_age(r['waited']):>6}  "
              f"{'needs ' + fmt_size(r['est_mem']):<22} {title(r)}")
        print(f"  {'':<9} {'':<6} {'':>6}  waiting: {r['reason'] or 'deciding'}")
    if recent:
        print("finished recently")
        for r in recent[:5]:
            print(f"  {r['short']:<9} {r['lane']:<6} {fmt_age(s['now'] - (r['ended'] or s['now'])):>6}  "
                  f"{state_text(r):<22} {title(r)}")


def print_list(rows: list[dict], now: float) -> None:
    if not rows:
        print("no tickets")
        return
    print(f"{'TICKET':<9} {'LANE':<6} {'SUBMITTED':>9}  {'STATE':<40} COMMAND")
    for r in rows:
        print(f"{r['short']:<9} {r['lane']:<6} {fmt_age(now - r['submitted']) + ' ago':>9}  "
              f"{state_text(r)[:40]:<40} {title(r)}")


# --------------------------------------------------------------------------------------------
# Following a ticket to its end


def local_ticket_dir(ref: str) -> str | None:
    """The ticket's directory, found on disk without the daemon."""
    matches = glob.glob(os.path.join(state_dir(), "tickets", glob.escape(ref) + "*"))
    return matches[0] if len(matches) == 1 else None


def files_final(directory: str | None, *, connected: bool = False) -> dict | None:
    """The ticket's final state from its files, for when the daemon can't be asked."""
    if not directory:
        return None
    path = os.path.join(directory, "ticket.json")
    record = common.read_json(path) or {}
    result = common.read_json(os.path.join(directory, "result.json"))
    if not isinstance(record, dict):
        return None
    if not isinstance(result, dict):
        result = None
    if not connected and result is not None and record.get("state") not in FINISHED:
        # A stop or a complete retry may have raced the two reads. Never pair
        # the previous attempt's result with the next one's ticket.
        current = common.read_json(path) or {}
        if not isinstance(current, dict) or current.get("requeues") != record.get("requeues"):
            return None
        record = current
    state = record.get("state")
    if state in FINISHED:
        exit_code = record.get("exit")
    elif connected or record.get("requeue_pending") or state == "queued":
        # The supervisor reports one attempt. Only the daemon knows whether
        # another attempt is coming, or cleanup is still holding the workspace.
        return None
    elif result and isinstance(result.get("exit"), int):
        exit_code = result["exit"]
        if record.get("cancel_requested") and not exit_code:
            exit_code = 125
        state = "cancelled" if record.get("cancel_requested") else "succeeded" if exit_code == 0 else "failed"
    else:
        return None
    tid = record.get("id") or os.path.basename(directory)
    return {"id": tid, "short": tid[:8], "state": state, "exit": exit_code, "elapsed": None,
            "oom": record.get("oom"), "error": record.get("error"), "measured": False,
            "timed_out": (result or {}).get("timed_out")}


def reraise(signum: int) -> int:
    """End this process by the signal that interrupted it, so a calling shell sees an interrupted
    command (and a script stops) rather than an ordinary exit status."""
    if signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        sys.stdout.flush()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    return 128 + signum


class Follower:
    """Follows one ticket until it finishes: queue updates, its output, signals."""

    def __init__(self, row: dict, channel: Channel | None, stream: bool, cancel_on_signal: bool,
                 quiet: bool = False):
        self.row = row
        self.channel = channel
        self.stream = stream
        self.cancel_on_signal = cancel_on_signal
        self.quiet = quiet
        self.offset = 0
        self.offsets = {1: 0, 2: 0}
        self.split = False  # stream stdout.log and stderr.log to stdout and stderr
        self.last_file_check = time.monotonic()
        self.signals: list[int] = []
        self.last_category = None
        self.hinted = False  # said once that a long wait is better dropped off
        self.stall_attempt = None
        self.owner = None  # the submission that made the build, when this client made it
        self.last_note = 0.0
        self.daemon_lost_at = None

    def on_signal(self, signum, _frame) -> None:
        self.signals.append(signum)

    def copy_file(self, path: str, offset: int, out) -> int:
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    offset += len(chunk)
                    out.write(chunk)
            out.flush()
        except FileNotFoundError:
            pass
        return offset

    def copy_output(self) -> None:
        path = self.row.get("log")
        if not self.stream or not path:
            return
        try:
            if self.split and self.row.get("dir"):
                d = self.row["dir"]
                self.offsets[1] = self.copy_file(os.path.join(d, "stdout.log"), self.offsets[1], sys.stdout.buffer)
                self.offsets[2] = self.copy_file(os.path.join(d, "stderr.log"), self.offsets[2], sys.stderr.buffer)
            else:
                self.offset = self.copy_file(path, self.offset, sys.stdout.buffer)
        except BrokenPipeError:
            # The reader went away (`| head`): stop like a build killed by SIGPIPE would.
            self.stream = False
            try:
                sys.stdout = open(os.devnull, "w")
            except OSError:
                pass
            self.signals.append(signal.SIGPIPE)

    def warn_stall(self) -> None:
        attempt = self.row.get("requeues", 0)
        if (not self.quiet and self.row["state"] == "running" and self.row.get("memory_stall")
                and attempt != self.stall_attempt):
            self.stall_attempt = attempt
            wait = common.sane_count(self.row.get("mem_wait_some")) or 0
            note(f"workers have waited on memory for {wait:.0f}s after crossing "
                 "the soft limit. The build continues. If this recurs, split the work into smaller jobs.")

    def handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "wait" and not self.quiet:
            now = time.monotonic()
            if message.get("category") != self.last_category or now - self.last_note >= 55:
                ahead = message.get("ahead") or 0
                place = f"{ahead} ahead, " if ahead else ""
                note(f"waiting ({place}{fmt_age(message.get('waited'))} so far): {message.get('reason')}")
                self.last_category, self.last_note = message.get("category"), now
                if self.cancel_on_signal and not self.hinted and (message.get("waited") or 0) >= 120:
                    self.hinted = True
                    note("if what runs this has a time limit (a tool call), waiting counts against it, and "
                         "a cut-off cancels the build; drop a long wait off instead: "
                         f"`{command_for('submit', '<command>')}` prints a ticket to wait on.")
        elif kind == "ticket":
            previous, was_frozen = self.row["state"], self.row.get("frozen")
            for_ci = (message.get("ci_stops") or 0) > (self.row.get("ci_stops") or 0)
            self.row = message
            self.warn_stall()
            if not self.quiet and message.get("frozen") != was_frozen and message["state"] == "running":
                note("paused: the machine is short of memory; it goes on where it was once there is room."
                     if message.get("frozen") else "going on: there is memory again.")
            if not self.quiet and previous in ("starting", "running") and message["state"] == "queued":
                note("stopped to make room for a CI job's build, and queued again: it starts from the beginning "
                     "once that build has started, and goes first then. Keep waiting." if for_ci and message.get("yields_to")
                     else "stopped to make room for a CI job's build, and queued again at the front: it starts from "
                     "the beginning once there is room. Keep waiting." if for_ci
                     else "stopped to free memory, and queued again at the front: it starts from the beginning "
                     "once there is room. Keep waiting.")
            if previous == "queued" and message["state"] in ("starting", "running") and not self.quiet \
                    and (message.get("waited") or 0) >= 2:
                note(f"starting after {fmt_age(message['waited'])} in the queue.")

    def reconnect(self) -> None:
        self.channel = connect(2)
        if self.channel is None:
            return
        try:
            self.channel.send({"op": "watch", "ticket": self.row["id"], "submission": self.owner})
        except Lost:
            self.channel.close()
            self.channel = None

    def run(self, timeout: float | None = None) -> int:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, self.on_signal)
        deadline = time.monotonic() + timeout if timeout is not None else None
        cancel_sent = None
        directory = self.row.get("dir")
        self.warn_stall()
        while self.row["state"] not in FINISHED:
            if self.signals:
                if not self.cancel_on_signal:
                    return reraise(self.signals[0])
                if cancel_sent is None:
                    cancel_sent = time.monotonic()
                    # Ctrl-C means it; a SIGTERM or SIGHUP (a harness timing the call out) leaves its
                    # place in the queue for the retry.
                    reply = request({"op": "cancel", "ticket": self.row["id"], "submission": self.owner,
                                     "vacate": self.signals[0] in (signal.SIGTERM, signal.SIGHUP)})
                    if reply is None:
                        note(f"couldn't reach the daemon to cancel {self.row['short']}; it may still run")
                        return reraise(self.signals[0])
                    if reply.get("kept"):
                        note(f"{self.row['short']} carries on: other submissions of the same build wait for it")
                        return reraise(self.signals[0])
                    if not self.quiet:
                        note(f"cancelling {self.row['short']}")
                elif len(self.signals) > 1 or time.monotonic() - cancel_sent > 60:
                    return reraise(self.signals[0])
            message = None
            if self.channel is not None:
                try:
                    message = self.channel.poll(0.2)
                except Lost:
                    self.channel.close()
                    self.channel = None
            if self.channel is None:
                if self.daemon_lost_at is None:
                    self.daemon_lost_at = time.monotonic()
                elif time.monotonic() - self.daemon_lost_at >= 5:
                    self.daemon_lost_at = time.monotonic()
                    self.reconnect()
                final = files_final(directory, connected=self.channel is not None)
                if final is not None:
                    self.row = {**self.row, **final}
                    break
                time.sleep(0.2)
            elif message is not None:
                if message.get("type") == "error":
                    note(message.get("error", "the daemon refused"))
                    return 2
                self.handle(message)
            elif time.monotonic() - self.last_file_check >= 5:
                # A final message can be lost (a full disk on the daemon's side, say); the ticket's
                # own files say when it is over.
                self.last_file_check = time.monotonic()
                final = files_final(directory, connected=self.channel is not None)
                if final is not None:
                    self.row = {**self.row, **final}
                    break
            self.copy_output()
            if deadline is not None and time.monotonic() > deadline and self.row["state"] not in FINISHED:
                note(f"{self.row['short']} is still {self.row['state']}; "
                     f"`{command_for('wait', self.row['short'] + ' --timeout 9m')}` to keep waiting")
                return 124
        self.copy_output()
        if self.channel is not None:
            self.channel.close()
        if self.signals:
            return reraise(self.signals[0])
        if not self.quiet:
            note(summary_line(self.row))
        exit_code = self.row.get("exit")
        return exit_code if isinstance(exit_code, int) else 125


# --------------------------------------------------------------------------------------------
# Commands


def rlimits() -> dict:
    import resource
    out = {}
    for name in ("NOFILE", "STACK", "CORE"):
        try:
            out[name] = resource.getrlimit(getattr(resource, f"RLIMIT_{name}"))[0]
        except (ValueError, OSError, AttributeError):
            pass
    return out


def current_umask() -> int:
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


GITHUB_REMOTE = re.compile(r"(?:git@github\.com:|https://(?:[^@/]+@)?github\.com/|ssh://git@github\.com/)"
                           r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


SOURCE_BYTES = 64 << 20  # tracked changes plus untracked contents hashed at most; past it, no record
SOURCE_FILES = 20000  # untracked or ignored files looked at, at most


def _find_prctl():
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl
    except (ImportError, OSError, AttributeError):  # a Python without ctypes, a libc without prctl
        return None


PRCTL = _find_prctl()  # looked up once, here, not in each child


def die_with(parent: int):
    """For a child about to exec: be killed if `parent` dies (PR_SET_PDEATHSIG), so a git started for
    a fingerprint never outlives a helper killed for taking too long; and if it died already, between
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


class GitReader:
    """Runs git under one deadline: output is read as it comes (select, then os.read), and a git
    that overruns, or that the reader stops, is killed with its whole process group."""

    BASE = ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]

    def __init__(self, limit: float):
        self.deadline = time.monotonic() + limit
        self.env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}

    def left(self) -> float:
        return self.deadline - time.monotonic()

    def stream(self, where: str, args: list[str], on_chunk) -> bool:
        """Feed git's output to on_chunk as it arrives; False on an error, at the deadline, or when
        on_chunk returns False."""
        if self.left() <= 0:
            return False
        try:
            proc = subprocess.Popen([*self.BASE, "-C", where, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=self.env, start_new_session=True,
                                    preexec_fn=die_with(os.getpid()))
        except (OSError, subprocess.SubprocessError):
            return False
        fd, ok = proc.stdout.fileno(), True
        try:
            while True:
                left = self.left()
                if left <= 0 or not select.select([fd], [], [], left)[0]:
                    ok = False
                    break
                chunk = os.read(fd, 1 << 16)
                if not chunk:
                    break
                if on_chunk(chunk) is False:
                    ok = False
                    break
        except OSError:
            ok = False
        finally:
            proc.stdout.close()
            if not ok:
                self.kill(proc)
            try:
                proc.wait(max(0.1, self.left()))
            except subprocess.TimeoutExpired:
                self.kill(proc)
                proc.wait()
                ok = False
        return ok and proc.returncode == 0

    @staticmethod
    def kill(proc) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    def output(self, where: str, args: list[str], limit: int = 1 << 20) -> bytes | None:
        parts, size = [], [0]

        def take(chunk):
            size[0] += len(chunk)
            parts.append(chunk)
            return size[0] <= limit
        return b"".join(parts) if self.stream(where, args, take) else None

    def names(self, where: str, args: list[str], cap: int = SOURCE_FILES) -> list[bytes] | None:
        """NUL-separated names from `git ls-files -z ...`, giving up past `cap` of them."""
        names, rest = [], [b""]

        def take(chunk):
            items = (rest[0] + chunk).split(b"\0")
            rest[0] = items.pop()
            names.extend(i for i in items if i)
            return len(names) <= cap
        if not self.stream(where, ["ls-files", "-z", *args], take):
            return None
        if rest[0]:
            names.append(rest[0])
        return names if len(names) <= cap else None


def source_of(cwd: str, limit: float = 5.0) -> dict | None:
    """The source a build is of, as far as git can see it: the commit checked out, and a fingerprint
    of that commit plus everything on top of it: the diff of tracked files, the contents, modes and
    link targets of untracked files, and the names, sizes, modes and times of ignored `.env*` files
    (other ignored files are build output and caches, which a build rewrites). It writes nothing
    into the repository and runs no content filter.

    None (so nothing is matched against it) outside a git worktree; in a repository at / or the home
    directory; where an attributes file sets a content filter (LFS, git-crypt, nbstripout, which
    `git diff` would run); with files marked skip-worktree or assume-unchanged (whose changes git
    doesn't show); with a submodule, or a repository or worktree inside that isn't ignored;
    past SOURCE_BYTES or SOURCE_FILES; or past `limit` seconds. BUILDQ_SOURCE=off skips it."""
    if os.environ.get("BUILDQ_SOURCE", "").lower() in ("0", "off", "no", "false"):
        return None
    git = GitReader(limit)
    top = git.output(cwd, ["rev-parse", "--show-toplevel"])
    if not top:
        return None
    top = top.decode(errors="surrogateescape").strip()
    if top in ("/", os.path.expanduser("~")):  # a dotfiles repository isn't a project's source
        return None
    head = git.output(top, ["rev-parse", "--verify", "-q", "HEAD"])
    if not head:
        return None
    commit = head.decode().strip()
    root = top.encode(errors="surrogateescape")
    untracked = git.names(top, ["--others", "--exclude-standard"])
    ignored = git.names(top, ["--others", "--ignored", "--exclude-standard", "--directory"])
    if untracked is None or ignored is None:
        return None
    # Every tracked file, as it streams ("H 100644 sha 0<TAB>path"), keeping only the directories they
    # are in. No record with a file git hides the changes of (a lowercase tag is assume-unchanged, S
    # is skip-worktree), with a submodule (mode 160000: git would run a status, and its filters,
    # inside it), or with a tracked .gitattributes missing from the tree (git then reads the index's).
    folders, attributes, rest, refused = {b""}, [], [b""], [False]

    def take_tags(chunk):
        records = (rest[0] + chunk).split(b"\0")
        rest[0] = records.pop()
        for record in records:
            head, _, path = record.partition(b"\t")
            if re.match(rb"([a-z]|S) ", head) or head[2:8] == b"160000":
                refused[0] = True
                return False
            folders.add(os.path.dirname(path))
            if os.path.basename(path) == b".gitattributes":
                attributes.append(path)
        return True
    if not git.stream(top, ["ls-files", "-z", "-v", "-s"], take_tags) or refused[0]:
        return None
    if any(not os.path.lexists(os.path.join(root, a)) for a in attributes):
        return None
    if filters_in_use(git, top, root, folders):
        return None
    digest = hashlib.sha256(commit.encode() + b"\0")
    budget, changed = [SOURCE_BYTES], [False]

    def take_diff(chunk):
        budget[0] -= len(chunk)
        if budget[0] < 0:
            return False  # too big
        changed[0] = True
        digest.update(chunk)
        return True
    if not git.stream(top, ["diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv", "--no-color"], take_diff):
        return None
    loose = False  # untracked files of this tree's own (nested repositories aren't)
    for name in untracked:
        if git.left() <= 0:
            return None
        path = os.path.join(root, name)
        if name.endswith(b"/"):
            # A repository or worktree inside this one, which git lists as one entry: a check run
            # here may read it (eslint ., vitest), and its changes wouldn't be in this record.
            # (Checking each one's status costs seconds; ignore it in .git/info/exclude instead.)
            return None
        loose = True
        try:
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                content = os.readlink(path)
            elif stat.S_ISREG(st.st_mode):
                h = hashlib.sha256()
                with open(path, "rb") as f:
                    while block := f.read(1 << 20):
                        budget[0] -= len(block)
                        if budget[0] < 0 or git.left() <= 0:
                            return None
                        h.update(block)
                content = h.digest()
            else:
                content = b""  # a pipe or a device: its mode is all there is to know
            digest.update(b"u\0" + name + b"\0" + oct(st.st_mode).encode() + b"\0" + content + b"\0")
        except OSError:
            digest.update(b"u\0" + name + b"\0gone\0")
    untracked_changes = loose
    for name in ignored:  # .env files, by name, size, mode and time; ignored directories are build output
        if name.endswith(b"/") or not os.path.basename(name).startswith(b".env"):
            continue
        try:
            st = os.lstat(os.path.join(root, name))
            digest.update(b"i\0" + name + b"\0" + f"{st.st_size}:{st.st_mode:o}:{st.st_mtime_ns}".encode() + b"\0")
        except OSError:
            digest.update(b"i\0" + name + b"\0gone\0")
    remote = None
    url = git.output(top, ["remote", "get-url", "origin"])
    if url:
        match = GITHUB_REMOTE.match(url.decode(errors="replace").strip())
        remote = match.group(1) if match else None
    return {"repo": top, "commit": commit, "dirty": bool(changed[0] or untracked_changes),
            "fingerprint": digest.hexdigest()[:32], "remote": remote}


def filters_in_use(git: GitReader, top: str, root: bytes, folders: set[bytes]) -> bool:
    """Whether an attributes file git reads for the tracked files sets a content filter (filter=...),
    which `git diff` would run on every changed file (and LFS's writes into .git): a .gitattributes in
    any directory holding tracked files or above it, tracked or not, ignored or not;
    .git/info/attributes; the global one; the system one. Not knowing counts as yes, and so does an
    attributes file that isn't a plain file (a pipe would block)."""
    if os.environ.get("GIT_ATTR_SOURCE") or git.output(top, ["config", "--get", "attr.tree"]):
        return True  # attributes read from a tree: more than the files here
    info = git.output(top, ["rev-parse", "--git-path", "info/attributes"])
    if info is None:
        return True
    dirs = set()
    for folder in folders:  # and every directory above each
        while True:
            dirs.add(folder)
            if not folder:
                break
            folder = os.path.dirname(folder)
    in_tree = {os.path.join(root, d, b".gitattributes") for d in dirs}
    paths = sorted(in_tree) + [os.path.join(root, info.strip())]
    configured = git.output(top, ["config", "--path", "--get", "core.attributesFile"])  # ~ expanded
    home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    if configured is None:  # not set: the default global file
        paths.append(os.path.join(home, "git", "attributes"))
    elif configured.strip():  # (set empty, there is none)
        paths.append(os.path.join(root, configured.strip()))  # relative to the top
    if os.environ.get("GIT_ATTR_NOSYSTEM", "").lower() not in ("1", "true", "yes", "on"):
        paths.append("/etc/gitattributes")
    for path in paths:
        if git.left() <= 0:
            return True
        try:  # in the tree, a symlink isn't followed (git doesn't, and reads the index's copy instead)
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | (os.O_NOFOLLOW if path in in_tree else 0))
        except FileNotFoundError:
            continue
        except OSError:
            return True
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return True
            if re.search(rb"(^|\s)filter=", os.read(fd, 1 << 20), re.M):
                return True
        except OSError:
            return True
        finally:
            os.close(fd)
    return False


def caller() -> str | None:
    """Who is submitting, for fair shares: BUILDQ_CALLER if set, else the agent session (Claude
    Code's session, a Codex, T3 or Antigravity thread), else the unit this client runs in (a CI
    runner's service, a terminal's scope). Agents that share a terminal or tmux server and set none
    of these can set BUILDQ_CALLER apart."""
    for name in ("BUILDQ_CALLER", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "T3CODE_THREAD_ID",
                 "ANTIGRAVITY_CONVERSATION_ID"):
        named = os.environ.get(name, "").strip()
        if named:
            return named[:200]
    try:
        with open("/proc/self/cgroup") as f:
            for line in f:
                if line.startswith("0::"):
                    leaf = line[3:].strip().rsplit("/", 1)[-1]
                    # Skip flat root and shared non-systemd login service cgroups (e.g. OpenRC's
                    # openrc.sshd puts every SSH login in one shared cgroup).
                    if leaf and not leaf.startswith("openrc.") and leaf not in ("init.scope", "sshd.service", "ssh.service"):
                        return leaf
    except OSError:
        pass
    # Non-systemd / flat-cgroup fallback: distinguish terminals, multiplexers, and shells for fair shares.
    for env_key, prefix in (("TMUX_PANE", "tmux:"), ("STY", "screen:"), ("TERM_SESSION_ID", "term:"),
                            ("KITTY_WINDOW_ID", "kitty:"), ("WEZTERM_PANE", "wezterm:")):
        val = os.environ.get(env_key, "").strip()
        if val:
            return f"{prefix}{val}"[:200]
    try:
        return f"sid-{os.getsid(0)}"
    except OSError:
        return None


def submit_message(args, command: list[str], watch: bool, submission: str) -> dict:
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = os.environ.get("PWD") or "/"
    # The submission id lets the daemon recognise this build if it has to be sent again.
    return {"op": "submit", "submission": submission, "argv": command, "cwd": cwd, "env": dict(os.environ),
            "lane": args.lane, "attach": watch, "rlimits": rlimits(), "umask": current_umask(),
            "cores": args.cores, "mem": args.mem, "priority": args.priority, "timeout": args.timeout,
            "name": args.name, "notify": args.notify, "watch": watch, "caller": caller(),
            "source": source_of(cwd), "again": bool(args.again), "reuse": True if args.reuse else None,
            "restartable": bool(args.restartable), "slots": args.slots}


def again_hint() -> str:
    wrapper = os.environ.get("BUILDQ_AS", "").strip()
    return f"{wrapper} --again <command>" if wrapper else "buildq run --again -- <command>"


def reuse_hint() -> str:
    wrapper = os.environ.get("BUILDQ_AS", "").strip()
    return f"{wrapper} --reuse <command>" if wrapper else "buildq run --reuse -- <command>"


def explain_outcome(reply: dict) -> None:
    """Say how the daemon answered a submission that matched an earlier build of the same source."""
    if reply.get("joined"):
        note(f"the same command on the same source is already {reply['state']} as ticket {reply['short']}: "
             f"this is that build (`{again_hint()}` starts a separate one).")
    elif reply.get("reused"):
        ago = fmt_age(time.time() - (reply.get("ended") or time.time()))
        note(f"this exact source passed this command {ago} ago (ticket {reply['short']}); that result answers "
             f"this one, and nothing runs. `{again_hint()}` runs it anyway.")
    elif reply.get("passed_before"):
        before = reply["passed_before"]
        ago = fmt_age(time.time() - (before.get("ended") or time.time()))
        note(f"this exact source passed this command {ago} ago (ticket {before.get('short')}); it runs again "
             f"because it isn't a plain build or test. `{reuse_hint()}` would take that result instead.")


def the_command(args) -> list[str] | None:
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        note(f"no command given. Usage: buildq {args.cmd} [OPTIONS] [--] COMMAND [ARGS...]")
        return None
    return command


def run_now(command: list[str]) -> int:
    """Become the command. Returns only if it can't be run."""
    try:
        os.execvp(command[0], command)
    except OSError as e:
        note(f"can't run {command[0]}: {e}")
        return 127


def fallback(command: list[str], lane: str | None, why: str) -> int | None:
    """What to do when the daemon can't be reached. None means: wait for it and try again."""
    choice = os.environ.get("BUILDQ_FALLBACK", "").strip()
    if not choice:
        return None
    if choice == "fail":
        note(f"{why}; not running the command (BUILDQ_FALLBACK=fail).")
        return 75
    os.environ["BUILDQ_LANE"] = lane or ""
    os.environ["BUILDQ_FALLBACK_ACTIVE"] = "1"  # a nested buildq run inside it runs directly
    argv = command if choice == "run" else shlex.split(choice) + command
    note(f"{why}; running the command " + ("now, unqueued." if choice == "run" else f"through `{choice}` instead."))
    return run_now(argv)


def inside_a_build() -> bool:
    """Whether this process is inside a build that already holds a turn."""
    if os.environ.get("BUILDQ_FALLBACK_ACTIVE"):
        return True
    job = os.environ.get("BUILDQ_JOB", "")
    if not job or "/" in job or job.startswith("."):
        return False
    try:
        with open("/proc/self/cgroup") as f:
            if re.search(
                rf"(?:/[^/\n]+\.slice/buildq-{re.escape(job)}(?:-r\d+)?\.service"
                rf"|/builds/buildq-{re.escape(job)}(?:-r\d+)?)(?:/|$)",
                f.read(), re.M,
            ):
                return True
    except OSError:
        pass
    try:  # the direct runner has no cgroup: verify live ticket AND supervisor process ancestry
        tdir = os.path.join(state_dir(), "tickets", job)
        with open(os.path.join(tdir, "ticket.json")) as f:
            record = json.load(f)
        if record.get("runner") != "direct" or record.get("state") not in ("starting", "running"):
            return False
        sup = common.read_json(os.path.join(tdir, "supervisor.json")) or {}
        sup_pid = sup.get("pid") or record.get("pid")
        sup_start = sup.get("start") if sup.get("pid") else record.get("pid_start")
        return bool(sup_pid) and machine.is_descendant_of(os.getpid(), int(sup_pid), sup_start)
    except (OSError, ValueError, TypeError):
        return False


def cmd_submit(args) -> int:
    command = the_command(args)
    if command is None:
        return 2
    if inside_a_build():
        note("this is inside a build already, which holds a turn: run the command directly. "
             "(A build it waited for could wait for this one's workspace for ever.)")
        return 2
    channel = connect(10)
    if channel is None:
        note("nothing was queued.")
        return unreachable()
    try:
        channel.send(submit_message(args, command, watch=False, submission=str(uuid.uuid4())))
        reply = channel.recv(30)
    except Lost as e:
        note(f"lost the daemon while submitting ({e}): it may have queued the build. Check "
             f"`{command_for('status')}` before submitting again")
        return 75
    finally:
        channel.close()
    if reply.get("type") != "ticket":
        note(reply.get("error", "the daemon refused the build"))
        return 2
    print(reply["id"])
    detail = f": {reply['reason']}" if reply["state"] == "queued" and reply.get("reason") else ""
    note(f"ticket {reply['id']} [{reply['lane']}] {state_text(reply)}{detail}")
    explain_outcome(reply)
    if reply["state"] in FINISHED:
        return 0
    waiting_for = reply.get("waiting_for")
    if waiting_for == "too-big":
        note(f"it can't fit on this machine as it is: cancel it (`{command_for('cancel', reply['short'])}`) "
             "and run a smaller job.")
    elif waiting_for == "disk":
        note("it won't start until disk space is freed where it runs.")
    else:
        expected = f" (it usually takes {fmt_age(reply['expected'])})" if reply.get("expected") else ""
        note(f"wait for it with `{command_for('wait', reply['short'] + ' --timeout 9m')}`{expected}; "
             "exit 124 with \"still queued\" or \"still running\" means wait again (a build that ran out of "
             "its own time limit also ends 124, but says \"timed out\").")
    return 0


def shim_classifier():
    """buildq-shim's own rules for what is heavy, loaded from beside this program."""
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    loader = SourceFileLoader("buildq_shim", os.path.join(common.client_bin_dir(), "buildq-shim"))
    module = module_from_spec(spec_from_loader("buildq_shim", loader))
    sys.dont_write_bytecode, before = True, sys.dont_write_bytecode  # no __pycache__ in the bin folder
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    return module


def runs_directly(args, command: list[str]) -> bool:
    """A cargo command that never compiles (`cargo fmt`, `cargo metadata`, `cargo --version`), by the
    shim's own rule, runs at once rather than wait behind builds (#72). Not when `buildq run` was
    given any option of its own (a lane, a time limit, a name, a finish hook, --again, ...): then
    it queues as asked, and the daemon checks the option. If the shim can't be read, or is an older
    one without the rule, everything queues as before."""
    given = (args.lane, args.cores, args.mem, args.timeout, args.name, args.notify, args.slots)
    if any(x is not None for x in given) or args.priority or args.again or args.reuse or args.restartable:
        return False
    try:
        return shim_classifier().never_builds(command[0], command[1:]) is True
    except Exception:
        return False


def cmd_run(args) -> int:
    command = the_command(args)
    if command is None:
        return 2
    if inside_a_build():
        return run_now(command)  # already inside a build's turn
    if runs_directly(args, command):
        note("this command compiles nothing, so it runs now instead of queueing.")
        return run_now(command)
    # Interrupts are caught from here on, so one that comes while the build is being submitted
    # still cancels it once its ticket is known.
    pending: list[int] = []
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda signum, _frame: pending.append(signum))
    submission = str(uuid.uuid4())
    sent = False  # once the daemon may have the build, it must not also run some other way
    waiting_since, last_note = None, 0.0
    while True:
        if pending:
            return reraise(pending[0])
        channel = connect(10)
        if channel is not None:
            try:
                sent = True
                channel.send(submit_message(args, command, watch=True, submission=submission))
                reply = channel.recv(30)
                break
            except Lost as e:
                channel.close()
                why = f"lost the queue daemon while submitting ({e}); sending it again"
        else:
            why = f"the queue daemon isn't answering at {socket_path()}"
        if not sent:
            code = fallback(command, args.lane, why)
            if code is not None:
                return code
        now = time.monotonic()
        waiting_since = waiting_since or now
        if now - last_note >= 60:
            note(f"{why}; waiting for it ({fmt_age(now - waiting_since)} so far; {daemon_hint()})")
            last_note = now
        for _ in range(25):
            if pending:
                break
            time.sleep(0.2)
    if reply.get("type") != "ticket":
        channel.close()
        note(reply.get("error", "the daemon refused the build"))
        return 2
    explain_outcome(reply)
    if reply.get("reused"):
        channel.close()
        offsets = reply.get("attempt_offsets") or {}
        for name, out in (("stdout.log", sys.stdout.buffer), ("stderr.log", sys.stderr.buffer)):
            try:
                with open(os.path.join(reply["dir"], name), "rb") as f:
                    f.seek(int(offsets.get(name) or 0))  # the attempt that passed, not one stopped for memory
                    while chunk := f.read(1 << 20):
                        out.write(chunk)
                out.flush()
            except OSError:
                pass
        note(summary_line(reply))
        return reply["exit"] if isinstance(reply.get("exit"), int) else 0
    shared = reply.get("joined") or (reply.get("joiners") or 0) > 0
    note(f"ticket {reply['id']} [{reply['lane']}]; Ctrl-C "
         f"{'stops following it (others wait for it too)' if shared else 'cancels it'}, "
         f"`{command_for('status', reply['short'])}` shows it from anywhere.")
    if (reply.get("expected") or 0) >= LONG_RUN:
        note(f"this command usually takes {fmt_age(reply['expected'])}. If what runs it has a shorter time "
             "limit (a tool call), it is cut off and the build cancelled; drop a long build off instead: "
             f"`{command_for('submit', '<command>')}` prints a ticket, then "
             f"`{command_for('wait', '<ticket> --timeout 9m')}`.")
    # Ctrl-C tells the daemon this submission has gone; it stops the build only if nobody else waits.
    follower = Follower(reply, channel, stream=True, cancel_on_signal=True)
    follower.owner = submission
    follower.split = True  # the build's stdout to stdout, its stderr to stderr
    follower.signals = pending  # an interrupt that already came cancels it straight away
    return follower.run()


def open_watch(ref: str) -> tuple[Channel | None, dict | None, int | None]:
    channel = connect(10)
    if channel is None:
        directory = local_ticket_dir(ref)
        final = files_final(directory)
        if final is None:
            return None, None, unreachable()
        return None, {**final, "dir": directory, "log": os.path.join(directory, "output.log"),
                      "label": "", "lane": "", "name": None}, None
    try:
        channel.send({"op": "watch", "ticket": ref})
        reply = channel.recv(15)
    except Lost as e:
        channel.close()
        note(f"lost the daemon ({e})")
        return None, None, 75
    if reply.get("type") != "ticket":
        channel.close()
        note(reply.get("error", "unknown ticket"))
        return None, None, 1
    return channel, reply, None


def cmd_wait(args) -> int:
    channel, row, failed = open_watch(args.ticket)
    if failed is not None:
        return failed
    follower = Follower(row, channel, stream=False, cancel_on_signal=False, quiet=args.quiet)
    code = follower.run(args.timeout)
    final = follower.row
    if not args.quiet and final.get("state") in ("failed", "lost") and final.get("log"):
        show_tail(final["log"], 20, final["short"])
    return code


def show_tail(path: str, lines: int, short: str) -> None:
    """The end of a failed build's output, so the error is here without asking for the log."""
    try:
        with open(path, "rb") as f:
            f.seek(tail_offset(path, lines))
            data = f.read()
    except OSError:
        return
    if not data.strip():
        return
    note(f"the last {lines} lines of its output (`{command_for('logs', short)}` has all of it):")
    sys.stderr.buffer.write(data if data.endswith(b"\n") else data + b"\n")
    sys.stderr.flush()


def cmd_logs(args) -> int:
    if args.follow:
        channel, row, failed = open_watch(args.ticket)
        if failed is not None:
            return failed
        follower = Follower(row, channel, stream=True, cancel_on_signal=False, quiet=True)
        if args.tail is not None:
            follower.offset = tail_offset(row["log"], args.tail)
        code = follower.run()
        return 0 if code < 124 or code > 125 else code
    reply = request({"op": "status", "tickets": [args.ticket]})
    if reply is None:
        directory = local_ticket_dir(args.ticket)
        path = os.path.join(directory, "output.log") if directory else None
    elif reply.get("errors"):
        note(reply["errors"][0])
        return 1
    else:
        path = reply["tickets"][0]["log"]
    if not path or not os.path.exists(path):
        note("no output yet" if path else "no such ticket")
        return 0 if path else 1
    start = tail_offset(path, args.tail) if args.tail is not None else 0
    with open(path, "rb") as f:
        f.seek(start)
        while chunk := f.read(1 << 20):
            sys.stdout.buffer.write(chunk)
    return 0


def tail_offset(path: str, lines: int) -> int:
    """The offset where the last `lines` lines of the file begin."""
    try:
        size = os.path.getsize(path)
        if lines <= 0:
            return size
        with open(path, "rb") as f:
            block, offset, seen, target = 1 << 16, size, 0, None
            while offset > 0:
                prev = offset
                offset = max(0, offset - block)
                f.seek(offset)
                chunk = f.read(prev - offset)
                if not chunk:
                    break
                if target is None:
                    target = lines + (1 if chunk.endswith(b"\n") else 0)
                n = chunk.count(b"\n")
                if seen + n >= target:
                    need = target - seen
                    cut = len(chunk)
                    for _ in range(need):
                        cut = chunk.rfind(b"\n", 0, cut)
                    return offset + cut + 1
                seen += n
                block = min(block * 2, 1 << 20)
            return 0
    except OSError:
        return 0


def cmd_cancel(args) -> int:
    status = 0
    for ref in args.tickets:
        reply = request({"op": "cancel", "ticket": ref, "all": bool(args.all)})
        if reply is None:
            return unreachable()
        if reply.get("type") != "ticket":
            note(reply.get("error", f"couldn't cancel {ref}"))
            status = 1
            continue
        verb = "cancelled" if reply["state"] in FINISHED else "stopping"
        print(f"{verb} {reply['id']}: {title(reply)}")
    return status


def cmd_priority(args) -> int:
    has_flag = args.set_priority is not None or args.front or args.before is not None or args.after is not None
    if args.priority is not None and has_flag:
        note("pass either a priority number or one of --set, --front, --before, --after")
        return 2
    if args.priority is None and not has_flag:
        note("specify a priority number or one of --set, --front, --before, --after")
        return 2
    msg: dict = {"op": "priority", "ticket": args.ticket}
    value = args.set_priority if args.set_priority is not None else args.priority
    if value is not None:
        msg["priority"] = value
    elif args.front:
        msg["front"] = True
    elif args.before is not None:
        msg["before"] = args.before
    else:
        msg["after"] = args.after
    reply = request(msg)
    if reply is None:
        return unreachable()
    if reply.get("type") != "ticket":
        note(reply.get("error", f"couldn't reprioritize {args.ticket}"))
        return 1
    if args.json:
        print(json.dumps(reply, indent=2))
        return 0
    pos = reply.get("ahead")
    place = f", #{pos + 1} in queue" if isinstance(pos, int) else ""
    print(f"priority {reply['priority']}{place} for {reply['id']}: {title(reply)}")
    if reply.get("note"):
        note(reply["note"])
    return 0


def cmd_status(args) -> int:
    if getattr(args, "retry_statuses", False):
        reply = request({"op": "retry_statuses"})
        if reply is None or reply.get("type") != "statuses":
            return unreachable()
        if args.json:
            print(json.dumps({k: v for k, v in reply.items() if k != "type"}, indent=2))
        else:
            print(f"GitHub statuses: retried {reply.get('nudged', 0)} pending, "
                  f"revived {reply.get('revived', 0)} expired ({reply.get('pending', 0)} queued)")
        return 0
    if args.tickets:
        reply = request({"op": "status", "tickets": args.tickets})
        if reply is None:
            return unreachable()
        for error in reply.get("errors") or []:
            note(error)
        if args.json:
            print(json.dumps(reply["tickets"], indent=2))
        else:
            for i, row in enumerate(reply["tickets"]):
                if i:
                    print()
                print_ticket(row)
        return 1 if reply.get("errors") else 0
    reply = request({"op": "status"})
    if reply is None or reply.get("type") != "status":
        return unreachable()
    reply.pop("type", None)
    if args.json:
        print(json.dumps(reply, indent=2))
    else:
        print_overview(reply)
    return 0


def cmd_list(args) -> int:
    reply = request({"op": "list", "all": args.all})
    if reply is None:
        return unreachable()
    if args.json:
        print(json.dumps(reply["tickets"], indent=2))
    else:
        print_list(reply["tickets"], time.time())
    return 0


def cmd_overflow(args) -> int:
    from . import peers
    from .overflow import valid_run

    if args.capacity:
        print(json.dumps(peers.answer(sys.stdin.buffer.readline(peers.LIMIT + 1), request)))
        return 0

    def unavailable():
        if args.live:
            print("local")
        note("overflow unavailable; staying local")
        return 75

    run = os.environ.get("GITHUB_RUN_ID")
    if args.live and (os.environ.get("GITHUB_ACTIONS") != "true" or not valid_run(run)
                      or os.environ.get("GITHUB_RUN_ATTEMPT") != "1"):
        print("local")
        return 0
    try:
        machines = peers.parse_peers(args.peer)
    except ValueError as exc:
        note(str(exc))
        return unavailable()

    # The old, entirely local probe keeps its original wire format and output.
    legacy = args.dry_run and not machines and not args.hosted
    op = "overflow_trial" if legacy else "overflow_choice"
    msg = {"op": op, "run": run, "live": args.live}
    if not machines:
        msg["candidate"] = args.hosted or "local"

    def ask():
        # A stalled daemon must not spend an offer on a request that already timed out.
        return request(dict(msg, deadline=time.monotonic() + 3), timeout=3.5, connect_timeout=1)

    reply = ask()
    if not isinstance(reply, dict) or reply.get("type") != op:
        return unavailable()
    if not legacy and machines:
        if reply.get("choice", "") is None:
            msg["candidate"], msg["unknown"] = peers.choose(machines, args.hosted, args.cores, args.memory_mib)
            reply = ask()
        elif reply.get("choice") != "local":
            return unavailable()
    if not isinstance(reply, dict) or reply.get("type") != op or not isinstance(reply.get("decision"), str):
        return unavailable()
    if args.live:
        if reply["decision"] != reply.get("choice") or reply["choice"] not in ("local", msg.get("candidate")):
            return unavailable()
    print(reply["decision"])
    return 0


def cmd_pause(args) -> int:
    reply = request({"op": "pause", "reason": " ".join(args.reason) or None})
    if reply is None:
        return unreachable()
    print("paused: running builds carry on, nothing new starts until `buildq resume`")
    return 0


def cmd_resume(_args) -> int:
    reply = request({"op": "resume"})
    if reply is None:
        return unreachable()
    print("resumed: queued builds start as there is room")
    return 0


def median(values: list[float]) -> float | None:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def cmd_report(args) -> int:
    """What the queue's record of finished builds says, per command (or lane, or caller): how often
    it ran and failed, how long it took and waited, its peak memory, how often it went over its
    MemoryHigh, how long it waited on memory, and how often it was killed or stopped for memory.
    With --capacity, how busy the machine and the queue were instead (capacity_report)."""
    if args.capacity:
        return capacity_report(args)
    since = time.time() - args.since
    groups: dict[str, list[dict]] = collections.defaultdict(list)
    base = os.path.join(state_dir(), "outcomes.jsonl")
    for path in (base + ".1", base):
        try:
            with open(path) as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                r = json.loads(line)
                if not isinstance(r, dict) or float(r.get("t") or 0) < since:
                    continue
            except (ValueError, TypeError):
                continue
            key = str(r.get("key") or "?")
            if args.by == "command":
                repo, _, rest = key.partition("|")
                name = f"{rest.partition('|')[2] or key}  ({repo})" if repo else key
            else:
                name = r.get(args.by)
            groups[str(name or "(unknown)")].append(r)

    def num(runs, field):
        out = []
        for r in runs:
            try:
                if r.get(field) is not None and not isinstance(r.get(field), bool):
                    out.append(float(r[field]))
            except (TypeError, ValueError):
                pass
        return out

    def slowed_by_high(r: dict) -> bool:
        return common.slowed_by_high(r.get("mem_high_all", r.get("mem_high")), float(r.get("mem_wait_some") or 0),
                                     float(r.get("wall") or 0))

    rows = []
    for name, runs in groups.items():
        walls = num(runs, "wall")
        rows.append({
            "name": name, "runs": len(runs), "failed": sum(1 for r in runs if r.get("state") != "succeeded"),
            "killed_for_memory": sum(1 for r in runs if r.get("oom") or r.get("stopped_for_memory")),
            "requeues": int(sum(num(runs, "requeues"))), "ci_stops": int(sum(num(runs, "ci_stops"))),
            "over_memory_high": sum(1 for r in runs if slowed_by_high(r)),
            "median_seconds": median(walls), "total_seconds": sum(walls),
            "median_wait_seconds": median(num(runs, "waited")), "peak_memory": max(num(runs, "peak_mem"), default=0),
            "memory_wait_seconds": sum(num(runs, "mem_wait_some")),
            "core_hours": sum(num(runs, "cpu_seconds")) / 3600,
        })
    rows.sort(key=lambda r: r["total_seconds"], reverse=True)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print(f"no finished builds recorded in the last {fmt_age(args.since)}")
        return 0
    print(f"the last {fmt_age(args.since)}, by {args.by}, most time first")
    print(f"{'RUNS':>5} {'FAILED':>6} {'MEDIAN':>7} {'WAITED':>7} {'PEAK':>6} {'HIGH':>5} {'MEMWAIT':>8} "
          f"{'KILLED':>6} {'AGAIN':>5}  {args.by.upper()}")
    for r in rows[: args.top]:
        waited = fmt_age(r["median_wait_seconds"]) if r["median_wait_seconds"] is not None else "-"
        print(f"{r['runs']:>5} {r['failed']:>6} {fmt_age(r['median_seconds']):>7} {waited:>7} "
              f"{fmt_size(r['peak_memory']):>6} {r['over_memory_high']:>5} {fmt_age(r['memory_wait_seconds']):>8} "
              f"{r['killed_for_memory']:>6} {r['requeues']:>5}  {r['name']}")
    print("FAILED: didn't succeed (failed, cancelled, timed out or lost). HIGH: slowed materially by MemoryHigh "
          "(>=30s or >=5% of wall waiting on memory). MEMWAIT: time spent waiting on memory in all. KILLED: killed "
          "for memory, or stopped to free it. AGAIN: times stopped and started over, for memory or "
          "(make_room_for_ci) to make room for a CI job's build.")
    return 0


def metrics_db():
    """The analytics file the daemon keeps (metrics.db), read-only, or None if there is none yet."""
    import sqlite3
    import urllib.parse
    path = os.path.join(state_dir(), "metrics.db")
    if not os.path.exists(path):
        print(f"buildq: no analytics yet: the daemon writes {short_path(path)} once a minute "
              "(with metrics = true, the default)", file=sys.stderr)
        return None
    return sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True, timeout=10)


def cmd_query(args) -> int:
    """Run one read-only SQL query on the analytics file; with no query, show its tables."""
    import sqlite3
    db = metrics_db()
    if db is None:
        return 1
    sql = " ".join(args.sql).strip()
    try:
        db.execute("PRAGMA query_only = ON")  # nothing written, an ATTACHed file included
        if not sql:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
                columns = [f"{row[1]} {row[2]}".strip() for row in db.execute(f"PRAGMA table_info({table})")]
                print(f"{table}: {', '.join(columns)}")
            print("Tables and columns are described in docs/design.md, under Analytics.")
            return 0
        cursor = db.execute(sql)
        rows = cursor.fetchmany(args.limit + 1) if args.limit else cursor.fetchall()
        names = [d[0] for d in cursor.description or []]
    except sqlite3.Error as e:
        print(f"buildq: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()  # before printing: a reader left open would keep the daemon's log of writes growing
    more = bool(args.limit) and len(rows) > args.limit
    rows = rows[: args.limit] if args.limit else rows
    if args.json:
        print(json.dumps([dict(zip(names, row)) for row in rows], indent=2))
    else:
        print("\t".join(names))
        for row in rows:
            print("\t".join("" if v is None else (f"{v:.3f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v))
                            for v in row))
    if more:
        print(f"(first {args.limit} rows; --limit 0 shows all)", file=sys.stderr)
    return 0


def capacity_report(args) -> int:
    """How busy the machine and the queue were, by day (or hour), from the analytics file: what
    builds waited for, what was idle or held while they waited on memory, and who used the
    machine. Days are local days."""
    import sqlite3
    db = metrics_db()
    if db is None:
        return 1
    since = time.time() - args.since
    table = "minute" if args.since <= 14 * 86400 else "hour"
    group = 3600 if args.hourly else 86400
    offset = time.localtime().tm_gmtoff  # local days (an hour off around a change of clocks)

    def weighted(column, weight="sampled"):
        return f"SUM({column} * {weight}) / NULLIF(SUM(CASE WHEN {column} IS NOT NULL THEN {weight} END), 0)"

    try:
        rows = db.execute(f"""
            SELECT ((t + ?) / {group}) * {group} - ? AS period,
                   SUM(wait_memory * sampled) / 60, SUM(wait_cpu * sampled) / 60,
                   SUM((wait_held + wait_turn + wait_workspace + wait_other) * sampled) / 60,
                   {weighted("idle_cores_mem_wait", "mem_wait_seconds")},
                   {weighted("free_mem_mem_wait", "mem_wait_seconds")},
                   {weighted("growth_mem_wait", "mem_wait_seconds")},
                   {weighted("cpu_busy")}, {weighted("builds_cores")}, {weighted("ci_cores")},
                   {weighted("containers_cores")}, {weighted("apps_cores")},
                   MIN(mem_available_min), MAX(cores)
            FROM {table} WHERE t >= ? GROUP BY period ORDER BY period""", (offset, offset, since)).fetchall()  # noqa: S608
        builds = db.execute("SELECT waited_by, est_mem, mem_peak, past_peak_released, past_peak_attempts, past_peak_over, "
                            "past_peak_most_over, past_peak_freed, past_peak_unknown FROM build WHERE ended >= ?",
                            (since,)).fetchall()
    except sqlite3.Error as e:
        print(f"buildq: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    waited: dict[str, float] = collections.defaultdict(float)
    ratios, released = [], 0
    would, over, worst, freed, unknown = 0, 0, 0, 0.0, 0
    for waited_by, est_mem, mem_peak, was_released, attempts, overs, most_over, gb_hours, unsure in builds:
        try:
            for reason, seconds in (json.loads(waited_by or "{}") or {}).items():
                waited[reason] += float(seconds)
        except (ValueError, TypeError, AttributeError):
            pass
        if est_mem and mem_peak is not None:
            ratios.append(mem_peak / est_mem)
        released += was_released or 0
        would += attempts or 0
        over += overs or 0
        worst = max(worst, most_over or 0)
        freed += gb_hours or 0.0
        unknown += unsure or 0
    names = ("period", "waited_memory_minutes", "waited_cpu_minutes", "waited_other_minutes",
             "idle_cores_while_waiting_on_memory", "free_memory_while_waiting_on_memory",
             "held_for_growth_while_waiting_on_memory", "busy_cores", "build_cores", "ci_cores",
             "container_cores", "app_cores", "lowest_free_memory", "cores")
    past_peak = {"past_peak": would, "went_over_what_was_kept": over, "most_over": worst,
                 "held_gb_hours_freed": round(freed, 1), "past_peak_unknown": unknown, "released": released}
    if args.json:
        print(json.dumps({"periods": [dict(zip(names, row)) for row in rows], "builds": len(builds),
                          "waited_seconds_by_reason": waited, "median_peak_of_plan": median(ratios),
                          **past_peak}, indent=2))
        return 0
    if not rows:
        print(f"no analytics for the last {fmt_age(args.since)} yet")
        return 0

    def mins(value):
        return fmt_age(value * 60) if value else "-"

    def cores(value):
        return f"{value:.1f}" if value is not None else "-"

    def size(value):
        return fmt_size(value) if value is not None else "-"

    print(f"the last {fmt_age(args.since)}, by {'hour' if args.hourly else 'day'}")
    print(f"{'PERIOD':<11} {'MEMWAIT':>7} {'CPUWAIT':>7} {'OTHER':>6}  {'IDLE':>5} {'FREE':>6} {'HELD':>6}  "
          f"{'BUSY':>5} {'BUILDS':>6} {'CI':>5} {'CONT':>5} {'APPS':>5}  {'LOWEST':>6}")
    for row in rows:
        stamp = time.strftime("%m-%d %H:%M" if args.hourly else "%a %m-%d", time.localtime(row[0]))
        print(f"{stamp:<11} {mins(row[1]):>7} {mins(row[2]):>7} {mins(row[3]):>6}  {cores(row[4]):>5} "
              f"{size(row[5]):>6} {size(row[6]):>6}  {cores(row[7]):>5} {cores(row[8]):>6} {cores(row[9]):>5} "
              f"{cores(row[10]):>5} {cores(row[11]):>5}  {size(row[12]):>6}")
    print("MEMWAIT, CPUWAIT, OTHER: build-time spent waiting for memory, for cores, for anything else (a turn, "
          "held room, a busy workspace). While builds waited on memory: IDLE, cores under the CPU target; FREE, "
          "memory above the floor; HELD, what running builds might still grow into. BUSY: cores in use, of which "
          "BUILDS, CI runners, containers (CONT) and the user's apps (APPS). LOWEST: the least memory free.")
    if builds:
        reasons = ", ".join(f"{reason} {fmt_age(seconds)}" for reason, seconds in
                            sorted(waited.items(), key=lambda kv: -kv[1]) if seconds >= 1) or "nothing"
        ratio = median(ratios)
        print(f"{len(builds)} builds finished; they waited for: {reasons}.")
        if ratio is not None:
            print(f"Their memory peaked at a median {ratio:.0%} of what was planned for them.")
        if would or unknown:
            print(f"Past the peak: {would} attempts were past their peak{f' ({released} let go)' if released else ''}; "
                  f"{over} of them later used more than would have been kept"
                  f"{f' (by up to {fmt_size(worst)})' if over else ''}; about {freed:.0f} GB-hours of held "
                  "room would have been freed"
                  f"{f'; {unknown} more were picked up after a daemon restart and can say nothing' if unknown else ''}.")
    return 0



def interval_arg(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a number") from None
    if not math.isfinite(value) or value < 0.5:
        raise argparse.ArgumentTypeError("at least 0.5 seconds")
    return value



def skill_file() -> str | None:
    """The agents' page: the installed skill (with this machine's notes), or the one beside this program."""
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    bin_dir = common.client_bin_dir()
    pkg_dir = os.path.dirname(os.path.realpath(__file__))
    for path in (os.path.join(data, "buildq", "skill", "buildq", "SKILL.md"),
                 os.path.join(bin_dir, "..", "skills", "buildq", "SKILL.md"),
                 os.path.join(bin_dir, "..", "share", "buildq", "skill", "buildq", "SKILL.md"),
                 os.path.join(sys.prefix, "share", "buildq", "skill", "buildq", "SKILL.md"),
                 os.path.join(pkg_dir, "..", "..", "skills", "buildq", "SKILL.md")):
        if os.path.isfile(path):
            return path
    return None


def cmd_help(args) -> int:
    if args.topic != "agents":
        note("the help topic is `agents`; `buildq --help` has the rest")
        return 2
    path = skill_file()
    if path is None:
        note("the agents' page isn't installed; it is skills/buildq/SKILL.md in the buildq repository")
        return 1
    with open(path) as f:
        sys.stdout.write(f.read())
    return 0


def cmd_source(args) -> int:
    """For the daemon: the source record of a directory, as JSON (null if there is none)."""
    print(json.dumps(source_of(args.directory)))
    return 0


def _buildqd_command() -> list[str]:
    """Command prefix to start the sibling buildqd executable (or `python -m buildq.daemon`)."""
    bin_dir = common.client_bin_dir()
    sibling = os.path.join(bin_dir, "buildqd")
    if os.path.isfile(sibling):
        return [sys.executable, sibling]
    return [sys.executable, "-m", "buildq.daemon"]


def _use_systemd_unit() -> bool:
    """Whether `buildq daemon` should delegate to the user's systemd `buildq.service` unit."""
    if any(os.environ.get(k) for k in ("BUILDQ_SOCKET", "BUILDQ_STATE_DIR", "BUILDQ_CONFIG", "BUILDQ_RUNNER")):
        return False
    if not common.has_systemd_user():
        return False
    try:
        return subprocess.run(
            ["systemctl", "--user", "cat", "buildq.service"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# Linux /proc/<pid>/comm truncates process names to 15 characters (TASK_COMM_LEN - 1), so
# OpenRC's `supervise-daemon` appears as `supervise-daemo`.
_SUPERVISOR_COMMS = frozenset(name[:15] for name in ("runsv", "s6-supervise", "supervise-daemon", "dinit", "supervisord"))


def _socket_peer_daemon(sock_path: str) -> tuple[int, int] | None:
    """Ask the kernel (`SO_PEERCRED`, or macOS's LOCAL_PEERPID/LOCAL_PEERCRED) for `(pid, start)`
    of the same-UID buildqd on `sock_path`."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(1.0)
    try:
        sock.connect(sock_path)
        cred = common.peer_cred(sock)
    except OSError:
        return None
    finally:
        sock.close()
    if cred is None:
        return None
    pid, uid = cred
    if uid != os.getuid() or not machine.pid_is_buildqd(pid):
        return None
    ident = machine.proc_identity(pid)
    if ident is None:
        return None
    return (pid, ident[0])


def _read_daemon_pid(pid_file: str, expected_socket: str | None = None) -> tuple[int, int, str | None] | None:
    """Read `(pid, start_ticks, started_by)` from `pid_file` (structured JSON written by buildqd),
    requiring matching boot ID, matching socket path, and verified buildqd identity."""
    try:
        with open(pid_file) as f:
            raw = f.read().strip()
    except OSError:
        return None
    if not raw or not raw.startswith("{"):
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(rec, dict):
        return None
    rec_boot = rec.get("boot_id")
    cur_boot = machine.boot_id()
    if not rec_boot or not cur_boot or rec_boot != cur_boot:
        return None
    rec_sock = rec.get("socket")
    if expected_socket:
        if not isinstance(rec_sock, str) or not rec_sock:
            return None
        if os.path.normpath(os.path.abspath(rec_sock)) != os.path.normpath(os.path.abspath(expected_socket)):
            return None
    pid = rec.get("pid") if isinstance(rec.get("pid"), int) and not isinstance(rec.get("pid"), bool) else None
    start = rec.get("start") if isinstance(rec.get("start"), int) and not isinstance(rec.get("start"), bool) else None
    started_by = rec.get("started_by") if isinstance(rec.get("started_by"), str) else None
    if pid is None or start is None or not machine.pid_is_buildqd(pid, start):
        return None
    return (pid, start, started_by)


def _live_daemon_target(sock: str, pid_file: str) -> tuple[int, int, str | None] | None:
    """Identify the running buildqd via kernel SO_PEERCRED first, enriching with pid_file metadata."""
    rec = _read_daemon_pid(pid_file, expected_socket=sock)
    peer = _socket_peer_daemon(sock)
    if peer is not None:
        started_by = rec[2] if (rec is not None and rec[0] == peer[0] and rec[1] == peer[1]) else None
        return (peer[0], peer[1], started_by)
    return rec


def _remove_pid_file_if_matches(sdir: str, pid_file: str, pid: int, start: int) -> None:
    """Unlink `pid_file` under a non-blocking `buildqd.lock` only if it still describes the same
    `(pid, start)`, so a concurrent replacement daemon's PID record is never deleted."""
    lock_path = os.path.join(sdir, "buildqd.lock")
    lfd = -1
    try:
        lfd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if lfd >= 0:
            os.close(lfd)
        return  # another daemon holds the lock; leave its PID file alone
    try:
        abs_pid = os.path.abspath(pid_file)
        parent = os.path.dirname(abs_pid) or "/"
        base = os.path.basename(abs_pid)
        dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        try:
            fd = os.open(base, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dfd)
            try:
                raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
            finally:
                os.close(fd)
            if raw.startswith("{"):
                rec = json.loads(raw)
                if not (isinstance(rec, dict) and rec.get("pid") == pid and rec.get("start") == start):
                    return
            elif int(raw) != pid:
                return
            os.unlink(base, dir_fd=dfd)
        finally:
            os.close(dfd)
    except (OSError, ValueError):
        pass
    finally:
        os.close(lfd)


def _is_init_supervised(pid: int, started_by: str | None = None) -> str | None:
    """Return the supervisor process name if `pid` runs under runit/s6/OpenRC/dinit, else None.
    Daemons launched by `buildq daemon start` carry `started_by == 'cli'` so an orphaned CLI
    daemon reparented to PID 1 (`dinit`) is never mistaken for a system dinit service."""
    if started_by == "cli":
        return None
    ppid, pcomm = machine.proc_ppid_comm(pid)
    if ppid and ppid >= 1 and pcomm and pcomm[:15] in _SUPERVISOR_COMMS:
        return pcomm
    return None


def _daemon_start_local(sdir: str, sock: str, cfg: str, pid_file: str, log_file: str) -> int:
    reply = request({"op": "ping"}, timeout=2.0)
    if reply and reply.get("type") == "pong":
        print(f"buildqd {reply.get('version')} ({reply.get('runner')} runner) is already running at {sock}")
        return 0
    common.ensure_private_dir(sdir)
    cmd = [*_buildqd_command(), "--socket", sock, "--state-dir", sdir, "--config", cfg,
           "--pid-file", pid_file, "--log-file", log_file]
    env = dict(os.environ)
    env["BUILDQ_DAEMON_STARTED_BY"] = "cli"
    if len(cmd) >= 3 and cmd[1:3] == ["-m", "buildq.daemon"]:
        pypath = common.module_pythonpath(env.get("PYTHONPATH"), always=True)
        if pypath:
            env["PYTHONPATH"] = pypath
            env["PYTHONSAFEPATH"] = "1"
    log_fd = common.open_private_log(log_file)
    try:
        with open(os.devnull, "rb") as devnull:
            proc = subprocess.Popen(cmd, stdin=devnull, stdout=log_fd, stderr=log_fd,
                                    start_new_session=True, env=env)
    finally:
        os.close(log_fd)
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        reply = request({"op": "ping"}, timeout=1.0)
        if reply and reply.get("type") == "pong":
            target = _live_daemon_target(sock, pid_file)
            pid = target[0] if target else proc.pid
            print(f"buildqd {reply.get('version')} ({reply.get('runner')} runner, pid {pid}) started at {sock}")
            return 0
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    note(f"buildqd didn't answer at {sock} (see {log_file})")
    try:
        with open(log_file, errors="replace") as f:
            tail = f.read().splitlines()[-15:]
        for line in tail:
            print(line, file=sys.stderr)
    except OSError:
        pass
    return 1


def _daemon_stop_local(sdir: str, sock: str, pid_file: str) -> int:
    target = _live_daemon_target(sock, pid_file)
    if target is None:
        reply = request({"op": "ping"}, timeout=1.0)
        if reply and reply.get("type") == "pong":
            note(f"buildqd is answering at {sock}, but its pid couldn't be verified")
            return 1
        print("buildqd is not running")
        return 0
    pid, start, _ = target
    if not machine.pidfd_signal(pid, start, signal.SIGTERM):
        if not machine.pid_is_buildqd(pid, start):
            _remove_pid_file_if_matches(sdir, pid_file, pid, start)
            print(f"buildqd (pid {pid}) stopped")
            return 0
        note(f"can't stop buildqd (pid {pid})")
        return 1
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if not machine.pid_is_buildqd(pid, start):
            _remove_pid_file_if_matches(sdir, pid_file, pid, start)
            print(f"buildqd (pid {pid}) stopped")
            return 0
        time.sleep(0.1)
    note(f"buildqd (pid {pid}) didn't stop within 10s")
    return 1


LAUNCH_AGENT_LABEL = "io.buildq.daemon"


def _launch_agent() -> tuple[str, str] | None:
    """macOS: (launchd service target, plist path) of buildq's user LaunchAgent when one is installed
    (~/Library/LaunchAgents/io.buildq.daemon.plist, from init/launchd/), unless BUILDQ_* settings
    point this client at another daemon."""
    if sys.platform != "darwin":
        return None
    if any(os.environ.get(k) for k in ("BUILDQ_SOCKET", "BUILDQ_STATE_DIR", "BUILDQ_CONFIG", "BUILDQ_RUNNER")):
        return None
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{LAUNCH_AGENT_LABEL}.plist")
    if not os.path.isfile(plist) or not shutil.which("launchctl"):
        return None
    return f"gui/{os.getuid()}/{LAUNCH_AGENT_LABEL}", plist


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["launchctl", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(["launchctl", *args], 1, "", str(e))


_LAUNCHCTL_PID_RE = re.compile(r"^\s*pid\s*=\s*(\d+)\s*$", re.MULTILINE)


def _launchctl_pid(output: str) -> int | None:
    match = _LAUNCHCTL_PID_RE.search(output)
    return int(match.group(1)) if match else None


def _daemon_via_launchd(action: str, target: str, plist: str, sdir: str, sock: str, pid_file: str) -> int | None:
    """start/stop/restart through launchd, which owns a LaunchAgent's daemon (a daemon started beside
    it would race it for the socket). None: fall through to local handling."""
    if action not in ("start", "stop", "restart"):
        return None
    domain = target.rsplit("/", 1)[0]
    info = _launchctl("print", target)
    loaded = info.returncode == 0
    launchd_pid = _launchctl_pid(info.stdout) if loaded else None
    before = _live_daemon_target(sock, pid_file)
    owned_by_launchd = loaded and before is not None and launchd_pid == before[0]
    if action == "stop":
        if not loaded:
            return None
        out = _launchctl("bootout", target)
        if out.returncode != 0:
            note(f"launchctl bootout {target} failed: {(out.stderr or out.stdout).strip()}")
            return 1
        if before is not None and not owned_by_launchd:
            return None
        deadline = time.monotonic() + 15.0
        while before is not None and machine.pid_is_buildqd(before[0], before[1]) and time.monotonic() < deadline:
            time.sleep(0.1)
        if before is not None and machine.pid_is_buildqd(before[0], before[1]):
            note(f"buildqd (pid {before[0]}) didn't stop within 15s")
            return 1
        print(f"buildqd stopped (LaunchAgent {LAUNCH_AGENT_LABEL} unloaded; `buildq daemon start` loads it again)")
        return 0
    if before is not None and not owned_by_launchd:
        rc = _daemon_stop_local(sdir, sock, pid_file)
        if rc != 0:
            return rc
        before = _live_daemon_target(sock, pid_file)
        if before is not None:
            note(f"buildqd (pid {before[0]}) is still running outside launchd; stop it first")
            return 1
    if not loaded:
        out = _launchctl("bootstrap", domain, plist)
        if out.returncode != 0:
            note(f"launchctl bootstrap {domain} {plist} failed: {(out.stderr or out.stdout).strip()}")
            return 1
    elif action == "restart":
        out = _launchctl("kickstart", "-k", target)
        if out.returncode != 0:
            note(f"launchctl kickstart -k {target} failed: {(out.stderr or out.stdout).strip()}")
            return 1
    elif before is None:
        _launchctl("kickstart", target)  # loaded but not running (it stopped cleanly): run it now
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        reply = request({"op": "ping"}, timeout=1.0)
        now = _live_daemon_target(sock, pid_file) if reply and reply.get("type") == "pong" else None
        if now is not None and (action != "restart" or before is None or now[:2] != before[:2]):
            print(f"buildqd {reply.get('version')} ({reply.get('runner')} runner, pid {now[0]}) "
                  f"{'restarted' if action == 'restart' else 'running'} under launchd ({LAUNCH_AGENT_LABEL}) at {sock}")
            return 0
        time.sleep(0.15)
    note(f"buildqd didn't answer at {sock} after launchctl {action} (see {common.default_log_file(sdir)})")
    return 1


def cmd_daemon(args) -> int:
    action = args.action
    if _use_systemd_unit():
        if action == "logs":
            cmd = ["journalctl", "--user", "-u", "buildq"]
            if args.tail is not None:
                cmd += ["-n", str(args.tail)]
            if args.follow:
                cmd.append("-f")
            return subprocess.call(cmd)
        if action == "status":
            return subprocess.call(["systemctl", "--user", "status", "buildq.service", "--no-pager"])
        return subprocess.call(["systemctl", "--user", action, "buildq.service"])

    sdir = state_dir()
    sock = socket_path()
    cfg = common.default_config()
    pid_file = common.default_pid_file(sdir)
    log_file = common.default_log_file(sdir)

    agent = _launch_agent()
    if agent is not None:
        handled = _daemon_via_launchd(action, agent[0], agent[1], sdir, sock, pid_file)
        if handled is not None:
            return handled

    if action == "start":
        return _daemon_start_local(sdir, sock, cfg, pid_file, log_file)
    if action == "stop":
        return _daemon_stop_local(sdir, sock, pid_file)
    if action == "restart":
        target = _live_daemon_target(sock, pid_file)
        if target is not None:
            pid, start, started_by = target
            sup_name = _is_init_supervised(pid, started_by)
            if sup_name:
                # Under runit/s6/OpenRC/dinit, signal the supervised daemon and wait for the
                # service supervisor to respawn it rather than launching a competing copy.
                if not machine.pidfd_signal(pid, start, signal.SIGTERM):
                    note(f"can't signal supervised buildqd (pid {pid} under {sup_name})")
                    return 1
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if not machine.pid_is_buildqd(pid, start):
                        reply = request({"op": "ping"}, timeout=1.0)
                        new_target = _socket_peer_daemon(sock)
                        if reply and reply.get("type") == "pong" and (new_target is None or new_target[0] != pid):
                            who = f", pid {new_target[0]}" if new_target else ""
                            print(f"buildqd {reply.get('version')} ({reply.get('runner')} runner{who}) "
                                  f"restarted by {sup_name} at {sock}")
                            return 0
                    time.sleep(0.15)
                note(f"buildqd (pid {pid}) under {sup_name} didn't respawn within 15s")
                return 1
            code = _daemon_stop_local(sdir, sock, pid_file)
            if code != 0:
                return code
        return _daemon_start_local(sdir, sock, cfg, pid_file, log_file)
    if action == "reload":
        target = _live_daemon_target(sock, pid_file)
        if target is None:
            note(f"buildqd isn't running (no live daemon at {sock} or {pid_file})")
            return 1
        pid, start, _ = target
        if not machine.pidfd_signal(pid, start, signal.SIGHUP):
            note(f"can't reload buildqd (pid {pid})")
            return 1
        print(f"reloaded buildqd (pid {pid})")
        return 0
    if action == "status":
        reply = request({"op": "ping"}, timeout=2.0)
        target = _live_daemon_target(sock, pid_file)
        if reply and reply.get("type") == "pong":
            who = f", pid {target[0]}" if target else ""
            print(f"buildqd {reply.get('version')} ({reply.get('runner')} runner{who}) is running at {sock}")
            if os.path.isfile(log_file):
                print(f"  log     {log_file}")
            return 0
        print(f"buildqd is stopped (socket {sock})")
        if os.path.isfile(log_file):
            print(f"  log     {log_file}")
        return 3
    if action == "logs":
        if not os.path.isfile(log_file):
            note(f"no daemon log yet at {log_file}")
            return 1
        f = open(log_file, errors="replace")
        try:
            st = os.fstat(f.fileno())
            cur_id = (st.st_dev, st.st_ino)
            lines = f.readlines()
            if args.tail is None:
                show = lines
            elif args.tail <= 0:
                show = []
            else:
                show = lines[-args.tail:]
            sys.stdout.writelines(show)
            sys.stdout.flush()
            if not args.follow:
                return 0
            while True:
                chunk = f.read()
                if chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                    continue
                try:
                    nst = os.lstat(log_file)
                    if stat.S_ISREG(nst.st_mode) and ((nst.st_dev, nst.st_ino) != cur_id or nst.st_size < f.tell()):
                        # Open and verify replacement non-blocking (FIFO-safe) BEFORE closing current stream.
                        nfd = os.open(log_file, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
                        try:
                            nf_st = os.fstat(nfd)
                            if stat.S_ISREG(nf_st.st_mode):
                                os.set_blocking(nfd, True)
                                nf = os.fdopen(nfd, "r", errors="replace")
                                nfd = -1
                                f.close()
                                f = nf
                                cur_id = (nf_st.st_dev, nf_st.st_ino)
                                continue
                        finally:
                            if nfd >= 0:
                                os.close(nfd)
                except OSError:
                    pass
                time.sleep(0.2)
        except KeyboardInterrupt:
            return 0
        finally:
            f.close()
    return 2


def cmd_ping(_args) -> int:
    reply = request({"op": "ping"})
    if reply is None or reply.get("type") != "pong":
        return unreachable()
    print(f"buildqd {reply.get('version')} ({reply.get('runner')} runner) is answering at {socket_path()}")
    return 0


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="buildq", description="Drop off builds, get tickets, check on them.")
    parser.add_argument("--version", action="version", version=f"buildq {VERSION}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def build_options(p):
        p.add_argument("--lane", help="the kind of build, from the daemon's configuration")
        p.add_argument("--cores", type=float, help="use this many cores, in place of the learned size")
        p.add_argument("--mem", help="expect at least this peak memory (for example 6G); raises, never lowers")
        p.add_argument("--priority", type=int, default=0, help="higher runs first (default 0)")
        p.add_argument("--timeout", type=parse_duration, help="stop the build after this long (for example 45m)")
        p.add_argument("--name", help="a name to show in place of the command")
        p.add_argument("--notify", metavar="COMMAND", help="a shell command to run when the build finishes")
        again = p.add_mutually_exclusive_group()
        again.add_argument("--again", action="store_true",
                           help="run it even if the same command on the same source ran or is running")
        again.add_argument("--reuse", action="store_true",
                           help="take an earlier pass on the same source as the result, for any command")
        p.add_argument("--restartable", action="store_true",
                       help="safe to stop and start over from the beginning if the machine runs short of memory")
        p.add_argument("--slots", type=int, metavar="N",
                       help="it may run in any of N copies of its workspace (the workspace, then the same "
                            "path with -2 ... -N added); it starts in a free one, and BUILDQ_SLOT tells it which")
        p.add_argument("command", nargs=argparse.REMAINDER, help="the command and its arguments")

    build_options(sub.add_parser("submit", help="queue a build; prints its ticket"))
    build_options(sub.add_parser("run", help="queue a build, stream its output, exit with its exit code"))
    status = sub.add_parser("status", help="a ticket in detail, or the queue and the machine")
    status.add_argument("tickets", nargs="*")
    status.add_argument("--json", action="store_true")
    status.add_argument("--retry-statuses", action="store_true",
                        help="retry pending and recently expired GitHub commit statuses now")
    listing = sub.add_parser("list", help="every ticket")
    listing.add_argument("--all", action="store_true", help="include builds that finished more than a day ago")
    listing.add_argument("--json", action="store_true")
    wait = sub.add_parser("wait", help="block until a build finishes; exits with its exit code")
    wait.add_argument("ticket")
    wait.add_argument("--timeout", type=parse_duration, help="give up after this long (exit 124)")
    wait.add_argument("--quiet", action="store_true", help="print nothing; just exit with the code")
    logs = sub.add_parser("logs", help="a build's output")
    logs.add_argument("ticket")
    logs.add_argument("--follow", "-f", action="store_true", help="keep printing until the build finishes")
    logs.add_argument("--tail", "-n", type=int, help="start with the last N lines")
    cancel = sub.add_parser("cancel", help="take builds out of the queue, or stop them")
    cancel.add_argument("tickets", nargs="+")
    cancel.add_argument("--all", action="store_true",
                        help="stop a build even though other submissions of the same build wait for it")
    prio = sub.add_parser("priority", help="change the priority or queue position of a queued build")
    prio.add_argument("ticket")
    prio_mode = prio.add_mutually_exclusive_group()
    prio_mode.add_argument("--set", dest="set_priority", type=int, metavar="N",
                           help="set ticket priority (-1000..1000); higher runs first")
    prio_mode.add_argument("--front", action="store_true",
                           help="move ahead of other queued builds in its priority tier")
    prio_mode.add_argument("--before", metavar="TICKET", help="move immediately before another queued build")
    prio_mode.add_argument("--after", metavar="TICKET", help="move immediately after another queued build")
    prio.add_argument("priority", nargs="?", type=int, help="new priority (-1000..1000); higher runs first")
    prio.add_argument("--json", action="store_true")
    overflow = sub.add_parser("overflow", help="choose a runner for one portable GitHub Actions job",
                              allow_abbrev=False)
    mode = overflow.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="simulate placement only (default target Blacksmith)")
    mode.add_argument("--live", action="store_true", help="print a routing key for a trusted Actions workflow")
    mode.add_argument("--capacity", action="store_true", help="answer one SSH capacity query on standard input")
    overflow.add_argument("--hosted", choices=("github", "blacksmith"), help="allow this hosted fallback")
    overflow.add_argument("--peer", action="append", default=[], metavar="NAME=HOST",
                          help="ask an owned Linux x64 runner over SSH (up to four, in order)")
    overflow.add_argument("--cores", type=int, default=2, help="cores needed on a peer (default 2)")
    overflow.add_argument("--memory-mib", type=int, default=4096, help="memory needed on a peer (default 4096 MiB)")
    pause = sub.add_parser("pause", help="start nothing new until `buildq resume`; running builds carry on")
    pause.add_argument("reason", nargs="*", help="why, for everyone who sees the queue waiting")
    sub.add_parser("resume", help="start queued builds again")
    report = sub.add_parser("report", help="time, memory and kills per command, from the history")
    report.add_argument("--since", type=parse_duration, default=7 * 86400, help="how far back (default 7d)")
    report.add_argument("--by", choices=("command", "lane", "caller"), default="command")
    report.add_argument("--top", type=int, default=25, help="show this many (default 25)")
    report.add_argument("--json", action="store_true")
    report.add_argument("--capacity", action="store_true",
                        help="what builds waited for and what sat idle meanwhile, by day, from the analytics")
    report.add_argument("--hourly", action="store_true", help="with --capacity: by hour instead of by day")
    top = sub.add_parser("top", help="a live view of the machine and each build (q quits)")
    top.add_argument("--interval", type=interval_arg, default=2.0, help="seconds between refreshes (default 2, at least 0.5)")
    top.add_argument("--once", action="store_true", help="print one snapshot and exit (also when not a terminal)")
    query = sub.add_parser("query", help="a read-only SQL query on the analytics (no query: list its tables)")
    query.add_argument("sql", nargs="*", help="one SQL statement; quote it")
    query.add_argument("--json", action="store_true")
    query.add_argument("--limit", type=int, default=200, help="show at most this many rows (0: all; default 200)")
    helper = sub.add_parser("help", help="`buildq help agents`: how a coding agent uses the queue")
    helper.add_argument("topic", nargs="?", default="agents")
    daemon_p = sub.add_parser("daemon", help="start, stop, restart, reload, check, or view logs of buildqd")
    daemon_p.add_argument("action", choices=("start", "stop", "restart", "reload", "status", "logs"))
    daemon_p.add_argument("--tail", "-n", type=int, help="with logs: show the last N lines")
    daemon_p.add_argument("--follow", "-f", action="store_true", help="with logs: follow new log lines")
    sub.add_parser("ping", help="check that the daemon answers")
    upd = sub.add_parser("update", help="check for and install buildq updates, or manage the auto-update timer")
    upd.add_argument("--check", action="store_true", help="check whether an update is available without installing")
    upd.add_argument("--force", action="store_true", help="reinstall even if already at the latest commit")
    upd.add_argument("--when-idle", action="store_true", help="skip updating if any builds are currently running")
    upd.add_argument("--auto", action="store_true", help="non-interactive mode for scheduled timers (skips cleanly if offline or dirty)")
    upd.add_argument("--source", choices=("auto", "git", "github"), default="auto",
                     help="update source: recorded git checkout if present, else GitHub archive (default: auto)")
    upd.add_argument("--repo", help="GitHub repository in owner/name form (default: recorded or nosliwsirhc/buildq)")
    upd.add_argument("--branch", help="branch to track (default: recorded or main)")
    upd.add_argument("--json", action="store_true", help="print result as JSON")
    timer_grp = upd.add_mutually_exclusive_group()
    timer_grp.add_argument("--enable", action="store_true", help="enable the systemd user auto-update timer")
    timer_grp.add_argument("--disable", action="store_true", help="disable the systemd user auto-update timer")
    timer_grp.add_argument("--status", action="store_true", help="show installed commit, update source, and timer status")
    upd.add_argument("--interval", help="with --enable: timer interval (e.g. 1h, 6h, 1d)")
    source = sub.add_parser("source", help=argparse.SUPPRESS)
    source.add_argument("directory")
    args = parser.parse_args(argv)
    if args.cmd == "overflow" and not (1 <= args.cores <= 65536 and 1 <= args.memory_mib <= 2**40):
        overflow.error("invalid capacity requirements")
    handlers = {"submit": cmd_submit, "run": cmd_run, "status": cmd_status, "list": cmd_list, "wait": cmd_wait,
                "logs": cmd_logs, "cancel": cmd_cancel, "priority": cmd_priority, "pause": cmd_pause, "resume": cmd_resume,
                "overflow": cmd_overflow, "report": cmd_report, "help": cmd_help, "daemon": cmd_daemon, "ping": cmd_ping,
                "update": _cmd_update, "source": cmd_source, "query": cmd_query, "top": _cmd_top}
    return handlers[args.cmd](args)


def main(argv=None) -> int:
    try:
        return _main(argv)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
