#!/usr/bin/env python3
"""Replay builds against buildqd's own scheduler, on a simulated machine and clock (#34).

The daemon is the real one, loaded from a file (`--buildqd`), so main's and a branch's can be run on
the same input. What it would read from the machine and from systemd comes from the simulation
instead: a clock that moves a second at a time, the machine's free memory and busy cores, and each
build's memory and CPU (through the module's cgroup_stats). Builds follow a recorded shape: their
memory over the run, and how many cores they kept busy. See docs/benchmark.md for the model and its
simplifications.

    sim.py run SCENARIO [--policy buildq|none|slots:N] [--config FILE] [--buildqd FILE] [--json] [--jobs FILE]
    sim.py compare SCENARIO... [--base FILE] [--head FILE] [--base-config FILE] [--config FILE]
    sim.py baselines [SCENARIO...] [--policies none,slots:2,slots:4,slots:6,buildq] [--config FILE] [--json]
    sim.py export --db metrics.db [--since T] [--until T] [--lead-in D] [--anonymize] > trace.jsonl
    sim.py scenarios

A SCENARIO is a built-in name (bench/scenarios.py) or a trace file (.jsonl, one build per line).
Stdlib only; Python 3.11+.
"""
from __future__ import annotations

import argparse
import ast
import glob
import hashlib
import re
import importlib.machinery
import importlib.util
import json
import math
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time as real_time
import uuid as real_uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import scenarios as builtin  # noqa: E402

GIB = 1 << 30
MIB = 1 << 20
AVERAGE = 1 - math.exp(-1 / 10)  # one second's weight in a ten-second moving average
EPOCH = 1_800_000_000.0  # the simulated clock starts here: a fixed instant, so runs repeat exactly
CI_ENV = {"GITHUB_ACTIONS": "true"}
DEFAULT_TIMEOUT = 50 * 60  # a CI job's time limit, unless the trace gives one
DEFAULT_CONFIG = os.path.join(HERE, "bench.toml")
DEFAULT_BUILDQD = os.path.join(ROOT, "bin", "buildqd")


class _BuildqdPackage:
    """Facade over an isolated copy of the `buildq` package so sim.py can load two versions side by
    side and patch both legacy single-file `bin/buildqd` and the split `src/buildq/` package."""

    SUBMODULES = ("common", "tools", "commands", "config", "machine", "history", "metrics",
                  "runners", "ticket", "supervisor", "github", "scheduler", "daemon")
    LOOKUP_ORDER = ("daemon", *(sub for sub in SUBMODULES if sub not in ("daemon", "tools")), "tools")

    def __init__(self, pkg_dir: str, name: str):
        # Load the isolated package into a temporary sys.modules namespace, then restore sys.modules
        # so completed simulations never retain references to their patched modules.
        prefix = name + "."
        saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k == name or k.startswith(prefix)}
        try:
            spec = importlib.util.spec_from_file_location(
                name, os.path.join(pkg_dir, "__init__.py"), submodule_search_locations=[pkg_dir])
            pkg = importlib.util.module_from_spec(spec)
            sys.modules[name] = pkg
            spec.loader.exec_module(pkg)
            mods = {sub: importlib.import_module(f"{name}.{sub}")
                    for sub in self.SUBMODULES
                    if os.path.isfile(os.path.join(pkg_dir, f"{sub}.py"))}
            object.__setattr__(self, "_mods", mods)
        finally:
            for k in [k for k in sys.modules if k == name or k.startswith(prefix)]:
                sys.modules.pop(k, None)
            sys.modules.update(saved)

    def __getattr__(self, attr: str):
        for sub in self.LOOKUP_ORDER:
            mod = self._mods.get(sub)
            if mod is not None and hasattr(mod, attr):
                return getattr(mod, attr)
        raise AttributeError(attr)

    def __setattr__(self, attr: str, value) -> None:
        raise AttributeError(f"use patch({attr!r}, ...) to modify synthetic buildq package attributes")

    def patch(self, attr: str, value) -> None:
        if attr in ("time", "uuid"):
            for mod in self._mods.values():
                if hasattr(mod, attr):
                    setattr(mod, attr, value)
            return
        for mod in self._mods.values():
            if attr in mod.__dict__:
                setattr(mod, attr, value)


def _shebang_isolation_flags(tokens: list[str]) -> list[str]:
    """Forward safe Python path-isolation flags (`-s`, `-S`, `-E`, `-I`) present on a shebang."""
    flags: list[str] = []
    for tok in tokens:
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            for ch in tok[1:]:
                if ch in ("s", "S", "E", "I") and f"-{ch}" not in flags:
                    flags.append(f"-{ch}")
    return flags


def _wrapper_interpreter(source: str) -> tuple[str, list[str]] | None:
    """Absolute Python executable and safe isolation flags named by a script's shebang
    (including pip's `/bin/sh` multiline `'''exec'` wrapper)."""
    lines = source.splitlines()
    if not lines or not lines[0].startswith("#!"):
        return None
    try:
        tokens = shlex.split(lines[0][2:])
    except ValueError:
        return None
    if not tokens:
        return None
    first = tokens[0]
    if os.path.basename(first) == "sh" and len(lines) >= 2 and lines[1].startswith("'''exec'"):
        try:
            args = shlex.split(lines[1][len("'''exec'"):])
        except ValueError:
            return None
        cand = args[0] if args else ""
        if os.path.isabs(cand) and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand, _shebang_isolation_flags(args[1:])
        return None
    if os.path.basename(first) == "env":
        return None
    if os.path.isabs(first) and os.path.isfile(first) and os.access(first, os.X_OK):
        return first, _shebang_isolation_flags(tokens[1:])
    return None


def _launcher_pkg_dir(real_path: str) -> str | None:
    """If `real_path` is a buildq package launcher or console script (not a legacy single-file
    daemon), return its `buildq` package directory; else None."""
    try:
        with open(real_path, encoding="utf-8") as f:
            source = f.read()
        tree = ast.parse(source, filename=real_path)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    imports_buildq = any(
        (isinstance(node, ast.ImportFrom) and node.module in ("buildq", "buildq.daemon"))
        or (isinstance(node, ast.Import) and any(a.name in ("buildq", "buildq.daemon") for a in node.names))
        for node in ast.walk(tree)
    )
    if not imports_buildq:
        return None
    libdir = None
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "LIBDIR" for t in node.targets)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            libdir = node.value.value

    def is_pkg(path: str) -> bool:
        return os.path.isfile(os.path.join(path, "__init__.py")) and os.path.isfile(os.path.join(path, "daemon.py"))

    candidates = []
    if libdir:
        candidates.append(os.path.join(os.path.realpath(libdir), "buildq"))
    candidates.append(os.path.normpath(os.path.join(os.path.dirname(real_path), "..", "src", "buildq")))
    for pkg_dir in candidates:
        if is_pkg(pkg_dir):
            return pkg_dir
    # Pip/uv console script: ask the wrapper's own interpreter where its `buildq` package lives,
    # stripped of PYTHONPATH and CWD so the simulator's checkout never shadows the target venv.
    wrapper = _wrapper_interpreter(source)
    if wrapper:
        interp, flags = wrapper
        probe_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        probe_env["PYTHONSAFEPATH"] = "1"
        try:
            probe = subprocess.run(
                [interp, *flags, "-c",
                 "import importlib.util, os, sys; "
                 "sys.path = [p for p in sys.path if p]; "
                 "s = importlib.util.find_spec('buildq'); "
                 "print(os.path.dirname(os.path.realpath(s.origin)) if s and s.origin else '')"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, env=probe_env)
            found = probe.stdout.strip()
            if probe.returncode == 0 and found and is_pkg(found):
                return found
        except (OSError, subprocess.SubprocessError):
            pass
    # Fallback: unique site-packages / dist-packages relative to the script's prefix.
    prefix = os.path.normpath(os.path.join(os.path.dirname(real_path), ".."))
    found_dirs: list[str] = []
    seen_real: set[str] = set()
    for pkg_dir in sorted(glob.glob(os.path.join(glob.escape(prefix), "lib*", "python*", "*-packages", "buildq"))):
        real_dir = os.path.realpath(pkg_dir)
        if real_dir not in seen_real and is_pkg(real_dir):
            seen_real.add(real_dir)
            found_dirs.append(real_dir)
    if len(found_dirs) == 1:
        return found_dirs[0]
    if len(found_dirs) > 1:
        raise RuntimeError(f"ambiguous buildq packages under {prefix}: {', '.join(found_dirs)}")
    raise FileNotFoundError(f"buildq package not found for launcher {real_path}")


def load_buildqd(path: str, name: str):
    """buildqd as a module (legacy single-file) or isolated package (`src/buildq`), so two versions
    can be loaded side by side."""
    abs_path = os.path.abspath(path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"buildqd not found: {path}")
    real_path = os.path.realpath(abs_path)
    pkg_dir = _launcher_pkg_dir(real_path)
    if pkg_dir is not None:
        return _BuildqdPackage(pkg_dir, name)
    loader = importlib.machinery.SourceFileLoader(name, real_path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Clock:
    """Stands in for the time module inside the loaded daemon: every reading is the simulated now."""

    def __init__(self):
        self.now = EPOCH

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now - EPOCH + 1_000_000.0

    def sleep(self, seconds: float) -> None:
        pass

    def strftime(self, fmt: str, when=None) -> str:
        return real_time.strftime(fmt, real_time.gmtime(self.now) if when is None else when)

    def __getattr__(self, name):
        return getattr(real_time, name)


class Ids:
    """Stands in for the uuid module: ticket ids are numbered, so two runs name builds alike."""

    def __init__(self):
        self.n = 0

    def uuid4(self):
        self.n += 1
        return real_uuid.UUID(int=(self.n << 96) | self.n)

    def __getattr__(self, name):
        return getattr(real_uuid, name)


class Machine:
    """What the daemon reads about the machine, set by the simulation each second."""

    def __init__(self, ncpu: int, mem_total: int):
        self.ncpu, self.mem_total = ncpu, mem_total
        self.mem_available = mem_total
        self.busy = self.busy_now = 0.0
        self.swap_used = 0
        self.psi_cpu = self.psi_mem = self.psi_mem_some = 0.0

    def sample(self, now):
        pass

    def summary(self):
        return {}


class Job:
    """One attempt of a build, as the simulation runs it."""

    def __init__(self, ticket, spec: dict, started: float):
        self.ticket, self.spec, self.started = ticket, spec, started
        self.progress = 0.0  # recorded seconds of work done
        self.cpu_usec = 0
        self.mem = 0
        self.used_cores = 0.0
        self.frozen = False
        self.alive = True
        self.discarded = False  # stopped or cancelled: gone without a last word
        self.last_mem = 0  # what it held in its last second, for the daemon's last look

    # Tools that hold to the cores buildq grants them: a jobserver's tokens, CARGO_BUILD_JOBS,
    # DOTNET_PROCESSOR_COUNT, make's -j. Others (vitest, node, a test runner) start a worker per core
    # the machine has, whatever they were granted, and run as they were recorded.
    honors_grant = True  # set at launch (Simulation.honors_grant)

    def wanted_cores(self) -> float:
        if self.frozen:
            return 0.0
        avg = max(float(self.spec.get("avg_cores") or 1.0), 0.1)
        return min(float(max(self.ticket.granted, 1)), avg) if self.honors_grant else avg

    def memory_at(self, progress: float) -> int:
        wall = max(float(self.spec["wall"]), 1.0)
        profile = self.spec.get("profile")
        share = min(max(progress / wall, 0.0), 1.0)
        if profile:
            # The daemon keeps the most memory in each ten seconds, so a short run's profile has
            # tenths with no sample in them (0): those hold what the last sample did.
            i = min(len(profile) - 1, int(share * len(profile)))
            while i > 0 and not profile[i]:
                i -= 1
            value = profile[i] or next((v for v in profile if v), 0)
            return int(value) * MIB
        peak = int(self.spec["peak_mem"])
        return int(peak * min(1.0, share / 0.2)) if share < 0.2 else peak  # up to its peak in the first fifth


class Runner:
    """Stands in for buildqd's systemd runner: launching starts a simulated job."""

    name = "systemd"  # so lane caps count as enforced, as they are in production
    can_freeze = True

    def __init__(self, sim: "Simulation"):
        self.sim = sim

    def prepare(self, ticket, slice_name):
        ticket.unit = f"buildq-{ticket.id}.service"
        ticket.cg = f"/sim/{ticket.id}"

    def launch(self, ticket, lane, slice_name):
        self.sim.launch(ticket)
        return None, True

    def unit_state(self, ticket):
        return "active" if self.alive(ticket) else "gone"

    def result(self, ticket):
        return ""

    def cleanup(self, ticket):
        return None

    def alive(self, ticket):
        job = self.sim.jobs.get(ticket.id)
        return bool(job and job.alive)

    def stop(self, ticket, force=False):
        self.sim.kill(ticket, cancelled=bool(ticket.cancel_requested))
        return None

    def freeze(self, ticket, frozen):
        job = self.sim.jobs.get(ticket.id)
        if job is not None:
            job.frozen = frozen
        return None

    @staticmethod
    def check_lane(lane):
        return None


class Simulation:
    def __init__(self, scenario: dict, config_path: str, buildqd_path: str, state_dir: str, name: str = "buildqd_sim"):
        self.scenario = scenario
        self.state_dir = state_dir
        self.clock = Clock()
        self.mod = load_buildqd(buildqd_path, name)
        self.patch_module()
        machine = scenario["machine"]
        self.background_mem = machine.get("background_mem", 0)
        self.background_cpu = machine.get("background_cpu", 0.0)
        # Other work over time, as recorded (a step a minute): [[seconds from the start, bytes, cores], …]
        self.background = sorted(machine.get("background") or [], key=lambda b: b[0])
        self.background_next = 0
        self.machine = Machine(int(machine["ncpu"]), int(machine["mem_total"]))
        self.jobs: dict[str, Job] = {}  # live attempts by ticket id
        self.specs: dict[str, dict] = {}  # ticket id -> its trace entry
        self.records: dict[str, dict] = {}  # ticket id -> what happened to it
        self.repo_of: dict[str, str] = {}
        self.cold_of: dict[str, bool] = {}
        self.workspaces: dict[str, str] = {}
        self.events = {"machine_oom": 0, "own_cap_oom": 0, "stopped_seconds": 0.0, "cancelled_seconds": 0.0,
                       "idle_core_seconds": 0.0, "ci_timed_out": 0, "min_available": None, "below_floor_s": 0}
        self.log_lines: list[str] = []
        self.submitting: tuple[dict, dict] | None = None
        config = os.path.join(state_dir, "config.toml")
        shutil.copyfile(config_path, config)
        # The daemon falls back to its defaults when its configuration doesn't load; here that would
        # compare something else, so it is an error (ValueError).
        self.mod.load_config_file(config, self.machine.mem_total, self.machine.ncpu)
        self.daemon = self.mod.Daemon(config, os.path.join(state_dir, "state"), machine=self.machine,
                                      runner=Runner(self), queries=self.mod.InlineExecutor())
        self.daemon.source_command = None

    # ---- the module's view of the world

    def patch_module(self):
        mod, sim = self.mod, self
        set_attr = mod.patch if isinstance(mod, _BuildqdPackage) else lambda k, v: setattr(mod, k, v)
        set_attr("time", self.clock)
        set_attr("uuid", Ids())
        set_attr("log", lambda message, level=None: sim.log_lines.append(f"{sim.clock.now - EPOCH:8.0f} {message}"))
        set_attr("cgroup_stats", self.stats)
        set_attr("cgroup_swap", lambda path: 0)
        set_attr("cgroup_memory_waits", lambda path: None)
        set_attr("cgroup_freeze_set", lambda path: self.frozen(path))
        set_attr("cgroup_frozen", lambda path: self.frozen(path))
        set_attr("parent_freeze_set", lambda path: False)
        set_attr("repo_name", lambda cwd: sim.repo_of.get(os.path.abspath(cwd), os.path.basename(cwd)))
        if hasattr(mod, "workspace_of"):
            original_workspace = mod.workspace_of

            def workspace_of(cwd, env, *args, **kwargs):
                # A recorded workspace is the lock, including for tools that ignore Cargo's env.
                if os.path.abspath(cwd) in sim.workspaces:
                    return sim.workspaces[os.path.abspath(cwd)]
                return original_workspace(cwd, env, *args, **kwargs)

            set_attr("workspace_of", workspace_of)
        cold_fn = lambda argv, cwd, env: sim.cold_of.get(os.path.abspath(cwd), False)
        if hasattr(mod, "cargo_cold"):
            set_attr("cargo_cold", cold_fn)
        if hasattr(mod, "is_cold"):
            set_attr("is_cold", cold_fn)
        set_attr("disk_space", lambda path: (1 << 50, 1 << 50))  # (free, size): plenty; there is no disk here
        load = mod.load_config_file

        def load_config_file(path, mem_total, ncpu):
            cfg = load(path, mem_total, ncpu)
            # Nothing reaches the host: no analytics writer, no on_finish command, no GitHub status.
            cfg.metrics, cfg.on_finish, cfg.github_status = False, "", False
            return cfg
        set_attr("load_config_file", load_config_file)
        mod.Daemon.run_hooks = lambda daemon, t, now: None  # nor a ticket's own --notify

    def job_at(self, path: str | None) -> Job | None:
        if not path or not path.startswith("/sim/"):
            return None
        return self.jobs.get(path.rsplit("/", 1)[1])

    def stats(self, path: str):
        job = self.job_at(path)
        if job is None or job.discarded:
            return None
        return job.cpu_usec, job.last_mem, 0  # (a build that just ended still shows its last second)

    def frozen(self, path: str):
        job = self.job_at(path)
        return None if job is None else job.frozen

    # ---- builds

    def workdir(self, spec: dict, n: int) -> str:
        repo = spec.get("repo", "project")
        path = os.path.join(self.state_dir, "work", f"{repo}-{n}")
        os.makedirs(os.path.join(path, ".git"), exist_ok=True)
        self.repo_of[os.path.abspath(path)] = repo
        self.cold_of[os.path.abspath(path)] = bool(spec.get("cold"))
        return path

    def env_of(self, spec: dict) -> dict:
        env = dict(CI_ENV, RUNNER_NAME=spec.get("caller", "runner")) if spec.get("ci") else {}
        if spec.get("workspace"):
            name = hashlib.sha256(str(spec["workspace"]).encode()).hexdigest()[:12]
            target = os.path.join(self.state_dir, "targets", name)
            os.makedirs(target, exist_ok=True)
            env["CARGO_TARGET_DIR"] = target
        return env

    def submit(self, spec: dict, n: int):
        lane = spec.get("lane") if spec.get("lane") in self.daemon.cfg.lanes else None  # else the lane rules
        msg = {"argv": list(spec["argv"]), "cwd": self.workdir(spec, n), "lane": lane,
               "env": self.env_of(spec), "caller": spec.get("caller", f"agent-{n}"),
               "name": spec.get("name", " ".join(spec["argv"])[:60])}
        if spec.get("workspace"):
            self.workspaces[os.path.abspath(msg["cwd"])] = "target:" + msg["env"]["CARGO_TARGET_DIR"]
        if "slots" in spec:
            msg["slots"] = spec["slots"]  # explicit alternatives, never infer them from a numbered path
        if spec.get("restartable"):
            msg["restartable"] = True
        record = {"name": msg["name"], "lane": None, "ci": bool(spec.get("ci")), "submitted": self.clock.now - EPOCH,
                  "first_start": None, "ended": None, "attempts": 0, "outcome": None, "peak": 0, "planned": 0}
        self.submitting = (spec, record)  # (the daemon may start it before submit returns)
        aging = spec.get("submitted_at") is not None
        if aging:
            # A warm-up build is as old as it really was, from the daemon's first pass over it (the
            # one in submit), as the daemon's own retry of a build is (`vacated`).
            schedule = self.daemon.schedule
            def aged(now, *args, **kwargs):
                newest = next(reversed(self.daemon.tickets.values()))  # the one being submitted
                newest.submitted = EPOCH + float(spec["submitted_at"])
                return schedule(now, *args, **kwargs)
            self.daemon.schedule = aged
        try:
            t, error = self.daemon.submit(msg, self.clock.now)
        finally:
            if aging:
                self.daemon.schedule = schedule  # (the bound method: as it was)
                if getattr(type(self.daemon), "schedule", None) is getattr(schedule, "__func__", None):
                    del self.daemon.schedule
            self.submitting = None
        if error:
            raise RuntimeError(f"submitting {spec.get('name') or spec['argv']}: {error}")
        self.specs.setdefault(t.id, spec)
        self.records.setdefault(t.id, record)["lane"] = t.lane
        return t

    def launch(self, ticket):
        if ticket.id not in self.specs and self.submitting is not None:
            self.specs[ticket.id], self.records[ticket.id] = self.submitting
        rec = self.records[ticket.id]
        rec["attempts"] += 1
        if rec["first_start"] is None:
            rec["first_start"] = self.clock.now - EPOCH
        rec["planned"] = max(rec["planned"], int(ticket.est_mem))
        job = Job(ticket, self.specs[ticket.id], self.clock.now)
        job.honors_grant = self.honors_grant(ticket)
        self.jobs[ticket.id] = job

    # Frozen historical fallback for pre-registry `base` daemons lacking `buildq.tools`.
    # Newer daemons supply `honors_grant_tool()` / `HONORS_GRANT_TOOLS` directly.
    GRANT_TOOLS = frozenset({"cargo", "make", "gmake", "ninja", "dotnet", "cmake", "go"})

    def honors_grant(self, ticket) -> bool:
        """Tools registered with honors_grant=True hold to their grant (checked per invocation when
        honors_grant_for is available, e.g. `zig build` vs `zig test`, or unwrapping `uv run`); a
        script (a shell or an interpreter running one) does under a jobserver, through the cargo or
        make it runs; anything else (vitest, eslint, vite, storybook, node, a JS package script)
        runs at its own pace."""
        tool, args = self.mod._tool_and_args(list(ticket.argv))  # (wrappers such as env and nice taken off)
        check_for = getattr(self.mod, "honors_grant_for", None)
        if check_for is not None:
            if check_for(tool, args):
                return True
        else:
            check = getattr(self.mod, "honors_grant_tool", None)
            if check is not None:
                if check(tool):
                    return True
            elif tool in getattr(self.mod, "HONORS_GRANT_TOOLS", self.GRANT_TOOLS):
                return True
        if tool in self.mod.SHELLS or tool in self.mod.INTERPRETERS - {"node", "deno", "bun"} \
                or re.fullmatch(r"python3(\.\d+)?", tool):
            return bool(ticket.jobserver)
        return False

    def end(self, job: Job, result: dict | None, discarded: str | None = None):
        job.alive = False
        job.mem = 0
        if discarded:  # its run so far is lost: stopped (it starts over) or cancelled
            job.discarded = True
            self.events[f"{discarded}_seconds"] += self.clock.now - job.started
        if result is not None:
            with open(os.path.join(job.ticket.dir, "result.json"), "w") as f:
                json.dump(result, f)

    def kill(self, ticket, cancelled: bool):
        job = self.jobs.get(ticket.id)
        if job is not None and job.alive:
            self.end(job, None, discarded="cancelled" if cancelled else "stopped")

    def seed_history(self):
        """Give each command of the scenario a history of three earlier runs of its size, as on a
        machine that has built it before: with when they peaked and what they used after (from the
        profile), so "past the peak" (release_after_peak) has the runs it reads."""
        seen = set()
        for n, spec in enumerate(self.scenario["jobs"]):
            if not spec.get("history", self.scenario.get("seed_history")):
                continue
            cwd = self.workdir(spec, 10_000 + n)
            lane = spec.get("lane") if spec.get("lane") in self.daemon.cfg.lanes else None
            lane = lane or self.daemon.cfg.lane_for(list(spec["argv"]))
            key = self.mod.command_key(list(spec["argv"]), cwd, lane, self.daemon.cfg.script_labels)
            if key in seen:
                continue
            seen.add(key)
            for record in history_runs(spec, key, lane, self.clock.now, self.daemon.cfg.lanes[lane].cores):
                self.daemon.history.add(record)

    # ---- the clock

    def follow_background(self):
        """Other work's memory and cores at this second: the last recorded step at or before it."""
        now = self.clock.now - EPOCH
        while self.background_next < len(self.background) and self.background[self.background_next][0] <= now:
            _, mem, cores = self.background[self.background_next]
            self.background_mem, self.background_cpu = int(mem), float(cores)
            self.background_next += 1

    def step(self):
        """One simulated second of the machine. Builds use cores and memory; then the kernel's limits
        (a build over its lane's MemoryMax, then the machine out of memory: the largest goes), the
        supervisor's time limit, and last, the builds whose work is done end."""
        self.follow_background()
        live = [j for j in self.jobs.values() if j.alive]
        cap = max(self.machine.ncpu - self.background_cpu, 1.0)
        demand = sum(j.wanted_cores() for j in live)
        share = min(1.0, cap / demand) if demand > 0 else 1.0
        for job in live:
            job.used_cores = job.wanted_cores() * share
            job.cpu_usec += int(job.used_cores * 1e6)
            avg = max(float(job.spec.get("avg_cores") or 1.0), 0.1)
            job.progress += min(job.used_cores / avg, 1.0)  # the recorded run's work, at its recorded pace at most
            job.mem = job.last_mem = job.memory_at(min(job.progress, float(job.spec["wall"])))
        ran = list(live)  # every build that used cores this second: the ones killed or ended in it too
        for job in live:
            lane = self.daemon.cfg.lanes.get(job.ticket.lane)
            mem_cap = getattr(lane, "mem_cap", None) if lane else None
            if mem_cap and job.mem > mem_cap:  # over its own MemoryMax: the kernel kills it
                self.events["own_cap_oom"] += 1
                self.end(job, {"exit": 137, "oom_kills": 1, "hit_own_cap": True})
        live = [j for j in live if j.alive]
        used = self.background_mem + sum(j.mem for j in live)
        while used > self.machine.mem_total and live:  # the machine is out: the kernel kills the largest
            victim = max(live, key=lambda j: (j.mem, j.ticket.id))
            self.events["machine_oom"] += 1
            used -= victim.mem
            self.end(victim, {"exit": 137, "oom_kills": 1, "hit_own_cap": False})
            live.remove(victim)
        for job in live:
            limit = float(job.ticket.timeout or 0)
            if limit and self.clock.now - job.started >= limit:  # the supervisor's time limit
                self.end(job, {"exit": 124, "timed_out": True})
            elif job.progress >= float(job.spec["wall"]) and not job.spec.get("unfinished"):
                self.end(job, {"exit": int(job.spec.get("exit", 0))})  # (an unfinished one runs until it is cancelled)
        live = [j for j in live if j.alive]
        used = self.background_mem + sum(j.mem for j in live)  # what ended this second gave its memory back
        self.machine.mem_available = max(0, self.machine.mem_total - used)
        if self.machine.mem_available < self.daemon.cfg.mem_floor:
            self.events["below_floor_s"] += 1  # what admission keeps free for everything else is gone
        low = self.events["min_available"]
        self.events["min_available"] = self.machine.mem_available if low is None else min(low, self.machine.mem_available)
        busy = self.background_cpu + sum(j.used_cores for j in ran)
        pressure = 100.0 * max(0.0, demand - cap) / demand if demand > cap else 0.0
        # The daemon's busy cores and CPU pressure are ten-second averages (Machine.TAU, PSI avg10).
        self.machine.busy += (busy - self.machine.busy) * AVERAGE
        self.machine.busy_now = busy
        self.machine.psi_cpu += (pressure - self.machine.psi_cpu) * AVERAGE
        queued = any(t.state == "queued" for t in self.daemon.tickets.values())
        if queued:
            self.events["idle_core_seconds"] += max(0.0, self.machine.ncpu * self.daemon.cfg.cpu_target - busy)

    def refresh_memory(self):
        """Free memory as it is now: after kills since this second's step (cancels), not at its start."""
        used = self.background_mem + sum(j.mem for j in self.jobs.values() if j.alive)
        self.machine.mem_available = max(0, self.machine.mem_total - used)

    def ci_timeouts(self, now: float):
        """A CI job that runs past its time limit is cancelled by GitHub, and its build with it."""
        for tid, spec in self.specs.items():
            t = self.daemon.tickets.get(tid)
            if t is None or not spec.get("ci") or t.state in self.mod.FINISHED or t.cancel_requested:
                continue
            job = self.jobs.get(tid)
            if job is not None and not job.alive and not job.discarded:
                continue  # it finished this second; the daemon hasn't read its result yet
            if now - t.submitted >= float(spec.get("timeout_s", DEFAULT_TIMEOUT)):
                self.events["ci_timed_out"] += 1
                self.records[tid]["timed_out_queued"] = t.state == "queued"
                self.daemon.cancel(t, now)

    def trace_cancels(self, now: float):
        """A build the trace says was cancelled is cancelled the same time after its submission (#40)."""
        for tid, spec in self.specs.items():
            if spec.get("cancel_at") is None:
                continue
            t = self.daemon.tickets.get(tid)
            if t is None or t.state in self.mod.FINISHED or t.cancel_requested:
                continue
            job = self.jobs.get(tid)
            if job is not None and not job.alive and not job.discarded:
                continue  # it finished this second
            if now - t.submitted >= float(spec["cancel_at"]):
                self.records[tid]["cancelled_by_trace"] = True
                self.daemon.cancel(t, now)

    def run(self, horizon: float | None = None) -> dict:
        d = self.daemon
        self.seed_history()
        arrivals = sorted(enumerate(self.scenario["jobs"]), key=lambda p: (float(p[1]["t"]), p[0]))
        last = float(arrivals[-1][1]["t"]) if arrivals else 0.0
        horizon = horizon if horizon is not None else last + 6 * 3600
        i, s = 0, 0
        while True:
            self.clock.now = EPOCH + s
            now = self.clock.now
            self.step()
            while i < len(arrivals) and float(arrivals[i][1]["t"]) <= s:
                n, spec = arrivals[i]
                self.submit(spec, n)
                i += 1
            self.ci_timeouts(now)
            self.trace_cancels(now)
            self.refresh_memory()  # a build cancelled this second gave its memory back at once
            d.check(now)
            d.shed_memory(now)
            d.schedule(now)
            make_room = getattr(d, "make_room_for_ci", None)
            if make_room is not None:
                make_room(now)
            if s % 5 == 0:
                d.rebalance(now)
            if i >= len(arrivals) and all(t.state in self.mod.FINISHED for t in d.tickets.values()):
                break
            if s >= horizon:
                break
            s += 1
        for t in d.tickets.values():
            rec = self.records.get(t.id)
            if rec is None:
                continue
            rec["ended"] = (t.ended - EPOCH) if t.ended else None
            rec["outcome"] = t.state
            queued_now = max(0.0, now - (t.queued_at or t.submitted)) if t.state == "queued" else 0.0
            rec["waited"] = round(float(t.wait_total) + queued_now, 1)  # over all its attempts, as the database counts it
            rec["recorded_wait"] = self.specs.get(t.id, {}).get("recorded_wait")  # what it really waited (a trace)
            rec["warmup"] = bool(self.specs.get(t.id, {}).get("warmup"))  # in the machine before the window
            rec["requeues"] = t.requeues
            rec["ci_stops"] = getattr(t, "ci_stops", 0)
            rec["failed_stop"] = bool(t.shed_error)  # stopped for memory, and failed: it couldn't start over
            rec["released"] = bool(getattr(t, "released", False))  # its hold let go past its peak
            rec["peak"] = max(int(t.mem_peak or 0), int(getattr(t, "attempts_peak", 0) or 0))
            d.close_jobserver(t)
        d.queries.shutdown()
        return summarize(self, s)


class _BaselineTicket:
    """Minimal ticket stand-in for BaselineSimulation (no daemon, no core grant)."""

    def __init__(self, tid: str, submitted: float, lane: str, workspace: str | None, ncpu: int):
        self.id = tid
        self.submitted = submitted
        self.lane = lane
        self.workspace = workspace
        self.granted = max(1, ncpu)
        self.state = "queued"


class _BaselineMod:
    FINISHED = frozenset({"succeeded", "failed", "cancelled"})


def parse_policy(spec: str) -> tuple[str, int | None, str]:
    """Parse a simulation policy: 'buildq', 'none' (no queue), or 'slots:N' (fixed FIFO slots).

    Returns (canonical_name, max_slots_or_None, display_label).
    """
    raw = spec.strip().lower()
    if raw == "buildq":
        return "buildq", None, "buildq"
    if raw in ("none", "no-queue", "no_queue"):
        return "none", None, "no queue"
    if raw.startswith("slots:"):
        count_str = raw.split(":", 1)[1]
        if count_str.isdigit() and int(count_str) >= 1:
            n = int(count_str)
            return f"slots:{n}", n, "1 slot" if n == 1 else f"{n} slots"
    raise ValueError(f"unknown policy {spec!r}: expected 'buildq', 'none', or 'slots:N' (N >= 1)")


class BaselineSimulation:
    """Replay the same builds on the same machine physics without buildq: either with no queue
    ('none': everything starts at once) or a fixed number of FIFO slots ('slots:N', as in pueue,
    task-spooler, or a flock slot script).

    Builds share the exact same CPU contention, memory profiles, kernel OOM killer, workspace lock
    serialization, CI timeouts, and memory-floor accounting as Simulation, but have no learned
    memory admission, no dynamic core caps/jobserver, no CI priority, and no memory shedding.
    """

    mod = _BaselineMod

    def __init__(self, scenario: dict, policy: str, cfg):
        canonical, max_slots, label = parse_policy(policy)
        if canonical == "buildq":
            raise ValueError("BaselineSimulation only runs baseline policies ('none' or 'slots:N')")
        self.scenario = scenario
        self.policy = canonical
        self.policy_label = label
        self.max_slots = max_slots
        self.cfg = cfg
        self.mem_floor = int(cfg.mem_floor)
        self.cpu_target = float(cfg.cpu_target)
        self.clock = Clock()
        self.ids = Ids()
        machine = scenario["machine"]
        self.background_mem = machine.get("background_mem", 0)
        self.background_cpu = machine.get("background_cpu", 0.0)
        self.background = sorted(machine.get("background") or [], key=lambda b: b[0])
        self.background_next = 0
        self.machine = Machine(int(machine["ncpu"]), int(machine["mem_total"]))
        self.jobs: dict[str, Job] = {}
        self.tickets: dict[str, _BaselineTicket] = {}
        self.queue: list[_BaselineTicket] = []
        self.specs: dict[str, dict] = {}
        self.records: dict[str, dict] = {}
        self.events = {"machine_oom": 0, "own_cap_oom": 0, "stopped_seconds": 0.0, "cancelled_seconds": 0.0,
                       "idle_core_seconds": 0.0, "ci_timed_out": 0, "min_available": None, "below_floor_s": 0}
        self.log_lines: list[str] = []

    def follow_background(self):
        now = self.clock.now - EPOCH
        while self.background_next < len(self.background) and self.background[self.background_next][0] <= now:
            _, mem, cores = self.background[self.background_next]
            self.background_mem, self.background_cpu = int(mem), float(cores)
            self.background_next += 1

    def _finish(self, job: Job, outcome: str):
        job.alive = False
        job.mem = 0
        t = job.ticket
        t.state = outcome
        rec = self.records[t.id]
        rec["ended"] = self.clock.now - EPOCH
        rec["outcome"] = outcome

    def _cancel(self, ticket: _BaselineTicket):
        if ticket.state == "queued":
            self.queue = [q for q in self.queue if q.id != ticket.id]
        else:
            job = self.jobs.get(ticket.id)
            if job is not None and job.alive:
                job.alive = False
                job.mem = 0
                job.discarded = True
                self.events["cancelled_seconds"] += self.clock.now - job.started
        ticket.state = "cancelled"
        rec = self.records[ticket.id]
        rec["ended"] = self.clock.now - EPOCH
        rec["outcome"] = "cancelled"

    def submit(self, spec: dict):
        tid = str(self.ids.uuid4())
        lane = spec.get("lane") if spec.get("lane") in self.cfg.lanes else self.cfg.lane_for(list(spec["argv"]))
        submitted = EPOCH + float(spec["submitted_at"]) if spec.get("submitted_at") is not None else self.clock.now
        ticket = _BaselineTicket(tid, submitted, lane, spec.get("workspace"), self.machine.ncpu)
        self.tickets[tid] = ticket
        self.specs[tid] = spec
        self.records[tid] = {
            "name": spec.get("name", " ".join(spec["argv"])[:60]), "lane": lane, "ci": bool(spec.get("ci")),
            "submitted": self.clock.now - EPOCH, "first_start": None, "ended": None, "attempts": 0,
            "outcome": None, "peak": 0, "planned": 0, "requeues": 0, "ci_stops": 0,
            "failed_stop": False, "released": False,
        }
        self.queue.append(ticket)
        return ticket

    def step(self):
        self.follow_background()
        live = [j for j in self.jobs.values() if j.alive]
        cap = max(self.machine.ncpu - self.background_cpu, 1.0)
        demand = sum(j.wanted_cores() for j in live)
        share = min(1.0, cap / demand) if demand > 0 else 1.0
        for job in live:
            job.used_cores = job.wanted_cores() * share
            job.cpu_usec += int(job.used_cores * 1e6)
            avg = max(float(job.spec.get("avg_cores") or 1.0), 0.1)
            job.progress += min(job.used_cores / avg, 1.0)
            job.mem = job.last_mem = job.memory_at(min(job.progress, float(job.spec["wall"])))
            rec = self.records[job.ticket.id]
            rec["peak"] = max(rec["peak"], job.mem)
        ran = list(live)
        used = self.background_mem + sum(j.mem for j in live)
        while used > self.machine.mem_total and live:  # kernel OOM killer: largest live build dies (exit 137)
            victim = max(live, key=lambda j: (j.mem, j.ticket.id))
            self.events["machine_oom"] += 1
            used -= victim.mem
            self._finish(victim, "failed")
            live.remove(victim)
        for job in live:
            if job.progress >= float(job.spec["wall"]) and not job.spec.get("unfinished"):
                self._finish(job, "succeeded" if int(job.spec.get("exit", 0)) == 0 else "failed")
        live = [j for j in live if j.alive]
        used = self.background_mem + sum(j.mem for j in live)
        self.machine.mem_available = max(0, self.machine.mem_total - used)
        if self.machine.mem_available < self.mem_floor:
            self.events["below_floor_s"] += 1
        low = self.events["min_available"]
        self.events["min_available"] = self.machine.mem_available if low is None else min(low, self.machine.mem_available)
        busy = self.background_cpu + sum(j.used_cores for j in ran)
        self.machine.busy += (busy - self.machine.busy) * AVERAGE
        self.machine.busy_now = busy
        if self.queue:
            self.events["idle_core_seconds"] += max(0.0, self.machine.ncpu * self.cpu_target - busy)

    def refresh_memory(self):
        used = self.background_mem + sum(j.mem for j in self.jobs.values() if j.alive)
        self.machine.mem_available = max(0, self.machine.mem_total - used)

    def ci_timeouts(self, now: float):
        for tid, spec in self.specs.items():
            t = self.tickets[tid]
            if not spec.get("ci") or t.state in self.mod.FINISHED:
                continue
            if now - t.submitted >= float(spec.get("timeout_s", DEFAULT_TIMEOUT)):
                self.events["ci_timed_out"] += 1
                self.records[tid]["timed_out_queued"] = t.state == "queued"
                self._cancel(t)

    def trace_cancels(self, now: float):
        for tid, spec in self.specs.items():
            if spec.get("cancel_at") is None:
                continue
            t = self.tickets[tid]
            if t.state in self.mod.FINISHED:
                continue
            if now - t.submitted >= float(spec["cancel_at"]):
                self.records[tid]["cancelled_by_trace"] = True
                self._cancel(t)

    def schedule(self, now: float):
        busy_ws = {j.ticket.workspace for j in self.jobs.values() if j.alive and j.ticket.workspace}
        running = sum(1 for j in self.jobs.values() if j.alive)
        remaining: list[_BaselineTicket] = []
        for t in self.queue:
            if (self.max_slots is None or running < self.max_slots) and (not t.workspace or t.workspace not in busy_ws):
                t.state = "running"
                rec = self.records[t.id]
                rec["first_start"] = now - EPOCH
                rec["attempts"] = 1
                rec["waited"] = round(max(0.0, now - t.submitted), 1)
                job = Job(t, self.specs[t.id], now)
                job.honors_grant = False  # no buildq core cap or jobserver
                self.jobs[t.id] = job
                running += 1
                if t.workspace:
                    busy_ws.add(t.workspace)
            else:
                remaining.append(t)
        self.queue = remaining

    def run(self, horizon: float | None = None) -> dict:
        arrivals = sorted(enumerate(self.scenario["jobs"]), key=lambda p: (float(p[1]["t"]), p[0]))
        last = float(arrivals[-1][1]["t"]) if arrivals else 0.0
        horizon = horizon if horizon is not None else last + 6 * 3600
        i, s = 0, 0
        while True:
            self.clock.now = EPOCH + s
            now = self.clock.now
            self.step()
            while i < len(arrivals) and float(arrivals[i][1]["t"]) <= s:
                _, spec = arrivals[i]
                self.submit(spec)
                i += 1
            self.ci_timeouts(now)
            self.trace_cancels(now)
            self.refresh_memory()
            self.schedule(now)
            if i >= len(arrivals) and not self.queue and not any(j.alive for j in self.jobs.values()):
                break
            if s >= horizon:
                break
            s += 1
        for tid, t in self.tickets.items():
            rec = self.records[tid]
            if rec["outcome"] is None:
                rec["outcome"] = t.state
            if "waited" not in rec:
                end_t = (EPOCH + rec["ended"]) if rec["ended"] is not None else now
                rec["waited"] = round(max(0.0, end_t - t.submitted), 1)
            rec["recorded_wait"] = self.specs[tid].get("recorded_wait")
            rec["warmup"] = bool(self.specs[tid].get("warmup"))
        summary = summarize(self, s)
        summary["policy"] = self.policy
        return summary


def history_runs(spec: dict, key: str, lane: str, now: float, lane_cores: int) -> list[dict]:
    """Three earlier runs of a build, as the daemon records them (see Daemon.finalize): granted its
    lane's cores (or as many as it kept busy, if more), its peak measured with those."""
    wall = float(spec["wall"])
    avg = float(spec.get("avg_cores") or 1.0)
    cores = max(1, math.ceil(avg), int(lane_cores))
    peak = int(spec.get("history_peak", spec["peak_mem"]))
    profile = spec.get("profile")
    record = {"key": key, "lane": lane, "wall": wall, "exit": 0, "peak_mem": peak, "peak_cores": avg,
              "avg_cores": avg, "granted": cores, "mem_cores": cores, "elastic": False, "cold": False, "oom": False,
              "mem_high": 0}
    if profile and "history_peak" not in spec:
        top = max(range(len(profile)), key=lambda i: profile[i])
        peak_at = wall * (top + 1) / len(profile)
        later = [v for v in profile[top + 1:] if v]
        record.update(peak_at=round(peak_at, 1), tail=(max(later) if later else 0) * MIB,
                      peak_cpu=round(avg * peak_at, 1))
    return [dict(record, t=round(now) - 3600 * (3 - i)) for i in range(3)]


# ---- the summary

def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def waits(records: list[dict], end: float) -> list[float]:
    """Time from submission to first start; a build that never started counts until it ended."""
    out = []
    for r in records:
        start = r["first_start"] if r["first_start"] is not None else (r["ended"] if r["ended"] is not None else end)
        out.append(max(0.0, start - r["submitted"]))
    return out


def turnaround_stats(records: list[dict], end: float) -> dict:
    """From submission to the end, whatever happened between: a build stopped and queued again
    waits twice, which the wait (to first start) doesn't count."""
    t = [max(0.0, (r["ended"] if r["ended"] is not None else end) - r["submitted"]) for r in records]
    r = lambda v: None if v is None else round(v, 1)  # noqa: E731
    return {"builds": len(records), "p50": r(percentile(t, 0.5)), "p95": r(percentile(t, 0.95)), "max": r(max(t, default=None))}


def wait_stats(records: list[dict], end: float) -> dict:
    w = waits(records, end)
    r = lambda v: None if v is None else round(v, 1)  # noqa: E731
    return {"builds": len(records), "p50": r(percentile(w, 0.5)), "p95": r(percentile(w, 0.95)), "max": r(max(w, default=None))}


def ranks(values: list[float]) -> list[float]:
    """Each value's rank (1 = the smallest), ties sharing the mean of theirs."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    out = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return out


def rank_correlation(a: list[float], b: list[float]) -> float | None:
    """Spearman's: 1 when the replay puts the builds in the order of their real waits, 0 when it
    says nothing about it. None for fewer than three, or when either side is all the same."""
    if len(a) < 3:
        return None
    ra, rb = ranks(a), ranks(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    va, vb = sum((x - ma) ** 2 for x in ra), sum((y - mb) ** 2 for y in rb)
    return round(cov / math.sqrt(va * vb), 2) if va and vb else None


def against_recorded(records: list[dict]) -> dict:
    """A trace's replay beside what really happened to the same builds: their waits (over all their
    attempts) in total, at the median and the 90th percentile, how far off the replay is per build
    on average, and whether it puts them in the same order. Built-in scenarios have no record, and
    the builds already in the machine as the window began (warmup) aren't compared: what they had
    waited before it was the night before's doing."""
    out = {}
    for group, pick in (("ci", lambda r: r["ci"]), ("agent", lambda r: not r["ci"])):
        pairs = [(float(r["recorded_wait"]), float(r["waited"])) for r in records
                 if pick(r) and not r.get("warmup") and r.get("recorded_wait") is not None
                 and r.get("waited") is not None]
        if not pairs:
            continue
        real, replay = [p[0] for p in pairs], [p[1] for p in pairs]
        r = lambda v: None if v is None else round(v, 1)  # noqa: E731
        out[group] = {"builds": len(pairs),
                      "total_min": [r(sum(real) / 60), r(sum(replay) / 60)],
                      "p50": [r(percentile(real, 0.5)), r(percentile(replay, 0.5))],
                      "p90": [r(percentile(real, 0.9)), r(percentile(replay, 0.9))],
                      "mean_error_s": r(sum(abs(x - y) for x, y in pairs) / len(pairs)),
                      "rank_correlation": rank_correlation(real, replay)}
    return out


def summarize(sim: Simulation, seconds: int) -> dict:
    records = list(sim.records.values())
    end = float(seconds)
    lanes = sorted({r["lane"] for r in records})
    finished = [r for r in records if r["outcome"] == "succeeded"]
    under = [r for r in finished if r["peak"] > r["planned"] > 0]
    ratios = [r["planned"] / r["peak"] for r in finished if r["peak"] > 0 and r["planned"] > 0]
    ends = [r["ended"] for r in records if r["ended"] is not None]
    first = min((r["submitted"] for r in records), default=0.0)
    complete = all(r["outcome"] in sim.mod.FINISHED for r in records)
    outcomes: dict[str, int] = {}
    for r in records:
        outcomes[r["outcome"] or "unfinished"] = outcomes.get(r["outcome"] or "unfinished", 0) + 1
    return {
        "scenario": sim.scenario.get("name", "trace"),
        "builds": len(records),
        "complete": complete,  # False: the horizon came first, and makespan is the time simulated
        "makespan_s": round((max(ends) if ends and complete else end) - first, 1),
        "outcomes": dict(sorted(outcomes.items())),
        "turnaround": {"ci": turnaround_stats([r for r in records if r["ci"]], end),
                       "agent": turnaround_stats([r for r in records if not r["ci"]], end)},
        "wait": {"all": wait_stats(records, end),
                 "ci": wait_stats([r for r in records if r["ci"]], end),
                 "agent": wait_stats([r for r in records if not r["ci"]], end),
                 **{f"lane:{lane}": wait_stats([r for r in records if r["lane"] == lane], end) for lane in lanes}},
        "ci_timed_out": sim.events["ci_timed_out"],
        "ci_timed_out_in_queue": sum(1 for r in records if r.get("timed_out_queued")),
        "cancelled_as_in_trace": sum(1 for r in records if r.get("cancelled_by_trace")),
        "stops_for_memory": sum(max(0, (r.get("requeues") or 0) - (r.get("ci_stops") or 0)) + int(r.get("failed_stop", False))
                                for r in records),
        "stops_for_ci": sum(r.get("ci_stops") or 0 for r in records),
        "stopped_run_s": round(sim.events["stopped_seconds"], 1),
        "cancelled_run_s": round(sim.events["cancelled_seconds"], 1),
        "oom_kills": {"own_cap": sim.events["own_cap_oom"], "machine": sim.events["machine_oom"]},
        "idle_core_s_while_waiting": round(sim.events["idle_core_seconds"], 1),
        "least_free_gib": round((sim.events["min_available"] or 0) / GIB, 1),
        "below_floor_s": sim.events["below_floor_s"],
        "released_after_peak": sum(1 for r in records if r.get("released")),
        "planned_over_peak": {"median": None if not ratios else round(percentile(ratios, 0.5), 2),
                              "under_planned": len(under)},
        "against_recorded": against_recorded(records),  # (recorded, replayed) pairs; empty for a built-in scenario
    }


def table(summary: dict) -> str:
    rows = [("builds", summary["builds"]),
            ("makespan", fmt_s(summary["makespan_s"]) + ("" if summary["complete"] else " (cut off: not all finished)"))]
    for group, w in summary["wait"].items():
        if w["builds"]:
            rows.append((f"wait {group} p50 / p95 / max ({w['builds']})",
                         f"{fmt_s(w['p50'])} / {fmt_s(w['p95'])} / {fmt_s(w['max'])}"))
    for group, w in summary["turnaround"].items():
        if w["builds"]:
            rows.append((f"turnaround {group} p50 / p95 / max",
                         f"{fmt_s(w['p50'])} / {fmt_s(w['p95'])} / {fmt_s(w['max'])}"))
    rows += [("CI timed out (in the queue)", f"{summary['ci_timed_out']} ({summary['ci_timed_out_in_queue']})"),
             ("stops for memory / for CI", f"{summary['stops_for_memory']} / {summary['stops_for_ci']}"),
             ("running time lost to stops / cancels", f"{fmt_s(summary['stopped_run_s'])} / "
                                                      f"{fmt_s(summary['cancelled_run_s'])}"),
             ("OOM kills (own cap / machine)", f"{summary['oom_kills']['own_cap']} / {summary['oom_kills']['machine']}"),
             ("idle core-seconds while waiting", f"{summary['idle_core_s_while_waiting']:.0f}"),
             ("least memory free, time below the floor", f"{summary['least_free_gib']}G, "
                                                          f"{fmt_s(summary['below_floor_s'])}"),
             ("holds let go past the peak", summary["released_after_peak"]),
             ("planned / peak (median), under-planned", f"{summary['planned_over_peak']['median']}, "
                                                        f"{summary['planned_over_peak']['under_planned']}"),
             ("outcomes", ", ".join(f"{k} {v}" for k, v in summary["outcomes"].items()))]
    for group, a in summary.get("against_recorded", {}).items():
        rows.append((f"{group} wait, recorded / replayed ({a['builds']})",
                     f"total {fmt_s(a['total_min'][0] * 60)} / {fmt_s(a['total_min'][1] * 60)}, "
                     f"p50 {fmt_s(a['p50'][0])} / {fmt_s(a['p50'][1])}, p90 {fmt_s(a['p90'][0])} / {fmt_s(a['p90'][1])}"))
        rows.append((f"{group} wait, off per build / rank correlation",
                     f"{fmt_s(a['mean_error_s'])} / {'-' if a['rank_correlation'] is None else a['rank_correlation']}"))
    width = max(len(k) for k, _ in rows)
    return "\n".join(f"{k:<{width}}  {v}" for k, v in rows)


def fmt_s(seconds) -> str:
    if seconds is None:
        return "-"
    seconds = float(seconds)
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.1f}m"
    return f"{seconds / 3600:.1f}h"


# ---- running

def load_scenario(name: str, seed_history: bool = False, background: bool = True) -> dict:
    """A built-in scenario, or a trace file. A trace starts with no history (every build planned at its
    lane's default) unless seed_history gives each command three earlier runs of its own size; and
    replays the other work its machine recorded each minute, or with background=False, the built-in
    scenarios' fixed amount (to see what the recorded minutes change)."""
    if name in builtin.SCENARIOS:
        return builtin.SCENARIOS[name]()
    jobs, machine = [], dict(builtin.WORKSTATION)
    with open(name) as f:
        for line in f:
            if not line.strip():
                continue
            entry = json.loads(line)
            if "background" in entry or "machine" in entry:  # the machine the trace ran on (export's first line)
                machine.update(entry.get("machine") or {})
                if entry.get("background") and background:
                    machine["background"] = entry["background"]
                continue
            jobs.append(entry)
    first = min((float(j["t"]) for j in jobs), default=0.0)
    for j in jobs:
        j["t"] = float(j["t"]) - first
        if j.get("submitted_at") is not None:
            j["submitted_at"] = float(j["submitted_at"]) - first
    if machine.get("background"):
        machine["background"] = [[float(t) - first, mem, cores] for t, mem, cores in machine["background"]]
    return {"name": os.path.basename(name), "machine": machine, "jobs": jobs, "seed_history": seed_history}


def simulate(scenario: dict, config: str, buildqd: str, name: str = "buildqd_sim", keep: str | None = None) -> tuple[dict, Simulation]:
    base = os.environ.get("TMPDIR") or tempfile.gettempdir()
    state = tempfile.mkdtemp(prefix="buildq-sim-", dir=base)
    try:
        sim = Simulation(scenario, config, buildqd, state, name=name)
        summary = sim.run()
        return summary, sim
    finally:
        if keep:
            shutil.copytree(state, keep, dirs_exist_ok=True)
        shutil.rmtree(state, ignore_errors=True)


def simulate_baseline(scenario: dict, policy: str, config: str = DEFAULT_CONFIG,
                      buildqd: str = DEFAULT_BUILDQD, name: str = "buildqd_basecfg") -> tuple[dict, BaselineSimulation]:
    """Run a baseline policy ('none' or 'slots:N') on a scenario using the config's mem_floor/cpu_target."""
    mod = load_buildqd(buildqd, name)
    machine = scenario["machine"]
    cfg = mod.load_config_file(config, int(machine["mem_total"]), int(machine["ncpu"]))
    sim = BaselineSimulation(scenario, policy, cfg)
    return sim.run(), sim


def cmd_run(args) -> int:
    scenario = load_scenario(args.scenario, args.seed_history, background=not args.no_background)
    canonical, _, label = parse_policy(args.policy)
    if canonical == "buildq":
        summary, sim = simulate(scenario, args.config, args.buildqd)
    else:
        summary, sim = simulate_baseline(scenario, canonical, args.config, args.buildqd)
    if args.jobs:
        with open(args.jobs, "w") as f:
            for rec in sim.records.values():
                f.write(json.dumps(rec, sort_keys=True) + "\n")
    if args.log:
        with open(args.log, "w") as f:
            f.write("\n".join(sim.log_lines) + "\n")
    header = summary["scenario"] if canonical == "buildq" else f"{summary['scenario']} ({label})"
    print(json.dumps(summary, indent=1, sort_keys=True) if args.json else f"{header}\n{table(summary)}")
    return 0


COMPARED = [  # (label, how to read it from a summary, lower is better)
    ("makespan", lambda s: s["makespan_s"], fmt_s),
    ("CI wait p50", lambda s: s["wait"]["ci"]["p50"], fmt_s),
    ("CI wait p95", lambda s: s["wait"]["ci"]["p95"], fmt_s),
    ("CI wait max", lambda s: s["wait"]["ci"]["max"], fmt_s),
    ("agent wait p50", lambda s: s["wait"]["agent"]["p50"], fmt_s),
    ("agent wait p95", lambda s: s["wait"]["agent"]["p95"], fmt_s),
    ("agent turnaround p50", lambda s: s["turnaround"]["agent"]["p50"], fmt_s),
    ("agent turnaround p95", lambda s: s["turnaround"]["agent"]["p95"], fmt_s),
    ("CI timed out", lambda s: s["ci_timed_out"], str),
    ("stops (memory + CI)", lambda s: s["stops_for_memory"] + s["stops_for_ci"], str),
    ("running time lost to stops", lambda s: s["stopped_run_s"], fmt_s),
    ("running time lost to cancels", lambda s: s["cancelled_run_s"], fmt_s),
    ("OOM kills", lambda s: s["oom_kills"]["own_cap"] + s["oom_kills"]["machine"], str),
    ("time below the memory floor", lambda s: s["below_floor_s"], fmt_s),
    ("idle core-seconds while waiting", lambda s: s["idle_core_s_while_waiting"], lambda v: f"{v:.0f}"),
]


def compare_markdown(name: str, base: dict, head: dict) -> str:
    lines = [f"#### {name}", "", "| | base | head | change |", "|---|---:|---:|---:|"]
    cut = [side for side, s in (("base", base), ("head", head)) if not s.get("complete", True)]
    for label, get, fmt in COMPARED:
        b, h = get(base), get(head)
        if b is None and h is None:
            continue
        if cut and label == "makespan":
            change = "cut off"  # one side never finished: its makespan is only the time simulated
        elif b is None or h is None:
            change = ""
        elif b == h:
            change = "same"
        elif b:
            change = f"{(h - b) / b * 100:+.0f}%"
        else:
            change = f"+{fmt(h)}"
        lines.append(f"| {label} | {fmt(b) if b is not None else '-'} | {fmt(h) if h is not None else '-'} | {change} |")
    if cut:
        lines += ["", f"The {' and '.join(cut)} run{'s were' if len(cut) > 1 else ' was'} cut off at the horizon with "
                      "builds unfinished: its waits and makespan stop there."]
    return "\n".join(lines)


def cmd_compare(args) -> int:
    names = args.scenario or sorted(builtin.SCENARIOS)
    out = ["### buildq replay: head against base", ""]
    for name in names:
        try:
            base, _ = simulate(load_scenario(name, args.seed_history), args.base_config or args.config, args.base,
                               name="buildqd_base")
        except ValueError as e:  # an older daemon that doesn't know a setting the configuration uses
            out += [f"#### {name}", "", f"The base daemon can't run this configuration ({e}); head only:", "",
                    "```", table(simulate(load_scenario(name, args.seed_history), args.config, args.head,
                                          name="buildqd_head")[0]),
                    "```", ""]
            continue
        head, _ = simulate(load_scenario(name, args.seed_history), args.config, args.head, name="buildqd_head")
        out += [compare_markdown(name, base, head), ""]
    text = "\n".join(out)
    print(text)
    if args.summary_file:
        with open(args.summary_file, "a") as f:
            f.write(text + "\n")
    return 0


DEFAULT_BASELINE_POLICIES = ("none", "slots:2", "slots:4", "slots:6", "buildq")


def _fmt_succeeded(s: dict) -> str:
    ok = s["outcomes"].get("succeeded", 0)
    return f"{ok}/{s['builds']}"


def _fmt_ci_wait(s: dict) -> str:
    w = s["wait"]["ci"]
    if not w["builds"]:
        return "-"
    return f"{fmt_s(w['p50'])} / {fmt_s(w['max'])}"


def _fmt_makespan(s: dict) -> str:
    return fmt_s(s["makespan_s"]) + ("" if s.get("complete", True) else " (cut off)")


def baselines_markdown(name: str, about: str, results: list[tuple[str, dict]]) -> str:
    """Side-by-side markdown table comparing baseline policies and buildq on one scenario."""
    has_ci = any(s["wait"]["ci"]["builds"] > 0 for _, s in results)
    builds = results[0][1]["builds"] if results else 0
    heading = f"#### {name} ({builds} builds — {about})" if about else f"#### {name} ({builds} builds)"
    headers = [label for label, _ in results]
    lines = [heading, "", "| | " + " | ".join(headers) + " |",
             "|---|" + "|".join("---:" for _ in headers) + "|"]
    rows: list[tuple[str, object]] = [
        ("succeeded", _fmt_succeeded),
        ("OOM kills", lambda s: str(s["oom_kills"]["own_cap"] + s["oom_kills"]["machine"])),
    ]
    if has_ci:
        rows.append(("CI timed out", lambda s: str(s["ci_timed_out"])))
    rows.append(("makespan", _fmt_makespan))
    if has_ci:
        rows.append(("CI wait p50 / max", _fmt_ci_wait))
    rows += [
        ("agent turnaround p50", lambda s: fmt_s(s["turnaround"]["agent"]["p50"])),
        ("least free RAM", lambda s: f"{s['least_free_gib']}G"),
        ("time below RAM floor", lambda s: fmt_s(s["below_floor_s"])),
        ("idle core-s (waiting)", lambda s: f"{s['idle_core_s_while_waiting']:.0f}"),
    ]
    for row_label, fmt in rows:
        cells = [fmt(s) for _, s in results]
        lines.append(f"| {row_label} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _baseline_totals(policy_order: list[tuple[str, str]], per_scenario: dict[str, dict[str, dict]]) -> dict[str, dict]:
    totals: dict[str, dict] = {}
    for canonical, label in policy_order:
        items = [sc_map[canonical] for sc_map in per_scenario.values()]
        builds = sum(s["builds"] for s in items)
        succeeded = sum(s["outcomes"].get("succeeded", 0) for s in items)
        oom = sum(s["oom_kills"]["own_cap"] + s["oom_kills"]["machine"] for s in items)
        ci_to = sum(s["ci_timed_out"] for s in items)
        below = sum(s["below_floor_s"] for s in items)
        least = min((s["least_free_gib"] for s in items), default=0.0)
        idle = round(sum(s["idle_core_s_while_waiting"] for s in items), 1)
        totals[canonical] = {
            "label": label, "builds": builds, "succeeded": succeeded,
            "success_pct": round(100.0 * succeeded / builds, 1) if builds else 100.0,
            "oom_kills": oom, "ci_timed_out": ci_to, "below_floor_s": below,
            "least_free_gib": least, "idle_core_s_while_waiting": idle,
        }
    return totals


def baselines_totals_markdown(policy_order: list[tuple[str, str]], totals: dict[str, dict], n_scenarios: int) -> str:
    total_builds = next(iter(totals.values()))["builds"] if totals else 0
    lines = [f"#### Totals across {n_scenarios} scenarios ({total_builds} builds)", "",
             "| Policy | Succeeded | OOM kills | CI timed out | Time below RAM floor | Least free RAM |",
             "|---|---:|---:|---:|---:|---:|"]
    for canonical, _ in policy_order:
        t = totals[canonical]
        pct = f"{t['success_pct']:.0f}%"
        lines.append(f"| {t['label']} | {t['succeeded']}/{t['builds']} ({pct}) | {t['oom_kills']} | "
                     f"{t['ci_timed_out']} | {fmt_s(t['below_floor_s'])} | {t['least_free_gib']}G |")
    return "\n".join(lines)


def cmd_baselines(args) -> int:
    names = args.scenario or sorted(builtin.SCENARIOS)
    raw_policies = [p.strip() for p in args.policies.split(",") if p.strip()]
    policy_order: list[tuple[str, str]] = []
    for p in raw_policies:
        canonical, _, label = parse_policy(p)
        policy_order.append((canonical, label))
    mod = load_buildqd(args.buildqd, "buildqd_baselines_cfg")
    per_scenario: dict[str, dict[str, dict]] = {}
    blocks = ["### buildq vs. baselines (no queue and fixed slots)", ""]
    scenario_tables: list[str] = []
    for idx, name in enumerate(names):
        sc = load_scenario(name, args.seed_history, background=not args.no_background)
        cfg = mod.load_config_file(args.config, int(sc["machine"]["mem_total"]), int(sc["machine"]["ncpu"]))
        sc_results: list[tuple[str, dict]] = []
        sc_map: dict[str, dict] = {}
        for canonical, label in policy_order:
            if canonical == "buildq":
                summary, _ = simulate(sc, args.config, args.buildqd, name=f"buildqd_bl_{idx}")
            else:
                summary = BaselineSimulation(sc, canonical, cfg).run()
            sc_results.append((label, summary))
            sc_map[canonical] = summary
        per_scenario[sc["name"]] = sc_map
        scenario_tables.append(baselines_markdown(sc["name"], sc.get("about", ""), sc_results))
    totals = _baseline_totals(policy_order, per_scenario)
    if args.json:
        payload = {"policies": [c for c, _ in policy_order], "scenarios": per_scenario, "totals": totals}
        print(json.dumps(payload, indent=1, sort_keys=True))
        return 0
    if len(names) > 1:
        blocks += [baselines_totals_markdown(policy_order, totals, len(names)), ""]
    for block in scenario_tables:
        blocks += [block, ""]
    text = "\n".join(blocks).rstrip()
    print(text)
    if args.summary_file:
        with open(args.summary_file, "a") as f:
            f.write(text + "\n")
    return 0


def cmd_check(args) -> int:
    """Each scenario twice, the second time in a process of its own with another hash seed: the
    summaries must match byte for byte (CI's crash and determinism check)."""
    bad = 0
    for name in args.scenario or sorted(builtin.SCENARIOS):
        a, _ = simulate(load_scenario(name, args.seed_history), args.config, args.buildqd, name="buildqd_a")
        command = [sys.executable, os.path.abspath(__file__), "run", name, "--json", "--config", args.config,
                   "--buildqd", args.buildqd] + (["--seed-history"] if args.seed_history else [])
        seed = "0" if os.environ.get("PYTHONHASHSEED") != "0" else "1"
        out = subprocess.run(command, env=dict(os.environ, PYTHONHASHSEED=seed), capture_output=True, text=True)
        if out.returncode:
            print(f"{name}: the second run failed:\n{out.stderr}", file=sys.stderr)
            bad += 1
            continue
        same = json.dumps(a, indent=1, sort_keys=True) == out.stdout.strip()
        print(f"{name}: {'same both times' if same else 'DIFFERENT between runs'}")
        bad += not same
    return 1 if bad else 0


def cmd_scenarios(args) -> int:
    for name in sorted(builtin.SCENARIOS):
        s = builtin.SCENARIOS[name]()
        print(f"{name:<20} {len(s['jobs']):>3} builds  {s.get('about', '')}")
    return 0


# ---- export from a metrics.db

def hashed(prefix: str, word: str) -> str:
    return prefix + hashlib.sha256(word.encode()).hexdigest()[:6]


# Words an anonymized trace keeps, besides the tool and options: subcommands that are the same
# everywhere, which the lane rules and restart_safe read. Anything else (a script, a package, a
# test filter) is hashed.
PUBLIC_WORDS = frozenset("""build test check clippy run bench doc fmt nextest install ci exec x lint eslint
    vitest tsc typecheck unittest pytest discover buildx compose image make ninja all b c d r t
    assemble compile ast-check build-exe build-lib build-obj test-obj cc c++ mypy pyright basedpyright
    vet generate publish pack restore clean build-for-testing test-without-building archive analyze
    docbuild installhdrs installsrc""".split())
# Tools an anonymized trace names (a command's first word); any other first word is hashed.
# (The daemon's shells and interpreters are among them: honors_grant and the lane rules read the tool.)
PUBLIC_TOOLS = frozenset("""cargo rustc pnpm npm npx pnpx yarn bun bunx node deno vite vitest tsc vue-tsc
    eslint playwright storybook python python3 pytest py.test mypy pyright basedpyright uv dotnet msbuild
    make gmake ninja cmake ctest zig gcc g++ clang clang++ cc c++ docker podman buildah bash sh zsh dash
    ksh fish ruby perl git go gradle gradlew mvn java xcodebuild xcrun swift swiftc""".split())
PUBLIC_TOOL = re.compile(r"python[23](\.\d+)?|(?:gcc|g\+\+|clang|clang\+\+|cc|c\+\+)-\d+")  # versioned tools
PUBLIC_LANES = frozenset("default heavy check web dotnet image python-tests ci apple tests archive simulator".split())


PLAIN_OPTION = re.compile(r"--?[A-Za-z0-9][A-Za-z0-9_-]*")  # an option's name and nothing else


# What an anonymized trace keeps of a command is what the replay needs, and no more: the tool if it
# is a public one, the subcommands it starts with (the lane rules and restart_safe read them), short
# options and the long ones below (common build and test flags), counts and cargo's built-in
# profiles. Every other word is hashed: any other option's name (keeping its dashes, so it still reads
# as an option), any option's value and any word after the first option, numbers and common words
# too, since a value can be a password or a package called "test" whatever it looks like, and a value
# can look like an option (pnpm --filter --internal-client). (The Parallel Workloads Archive's format
# keeps even less: a number per application.)
PUBLIC_OPTIONS = frozenset("""--release --profile --lib --bins --tests --benches --examples --all-targets
    --workspace --all-features --no-default-features --features --package --no-run --no-fail-fast --locked
    --offline --frozen --jobs --load-average --test-threads --filter --recursive --noEmit --watch --run
    --coverage --fix --no-build --no-restore --configuration --project --solution --verbose --quiet
    --manifest-path --target-dir --target --shard --doc --build --workflow --preset --config --clean-first
    --test-dir --max-workers --no-daemon --daemon --no-sync --no-dev --build-and-test --dashboard
    --test-model --test-action --script --script-new-process --add-notes --track --group --submit
    --extra-submit --submit-index --http-header --http1.0 --tomorrow-tag --overwrite --test-command
    -race -tags -exec -toolexec -vettool -fuzz -fuzztime -fuzzminimizetime -coverprofile -cpuprofile
    -memprofile -blockprofile -mutexprofile -trace -outputdir -sdk -scheme -configuration -filelist -parallel-testing-enabled""".split())
COUNT_OPTIONS = frozenset({"-j", "--jobs", "-l", "--load-average", "--test-threads"})
KNOWN_VALUES = {"--profile": frozenset({"dev", "release", "test", "bench"}),
                "--target": frozenset({"all", "test", "check", "ALL_BUILD"}),
                "-parallel-testing-enabled": frozenset({"YES", "NO"}),
                "-sdk": frozenset("macosx iphoneos iphonesimulator appletvos appletvsimulator watchos "
                                  "watchsimulator xros xrsimulator".split()),
                "--configuration": frozenset({"Debug", "Release"}),
                "-c": frozenset({"Debug", "Release"})}
TOOLCHAINS = frozenset({"+stable", "+beta", "+nightly"})  # cargo +nightly test
GRADLE_ANON_UNSAFE = re.compile(
    r"(publish|upload|deploy|install|uninstall|push|format|apply|fix|clean|connected|instrumented|"
    r"firebase|bundletool|run|serve|start|stop|migrate|seed|drop|destroy|delete|remove|sign|promote|distribute)",
    re.I,
)
GRADLE_ANON_SAFE = re.compile(
    r"^(?:build|assemble|bundle|compile|classes|testClasses|jar|war|test|check|verify|lint|"
    r"ktlintCheck|detekt|spotlessCheck|checkstyle|pmd|spotbugs|jacocoTestReport)(?:[A-Z0-9].*)?$"
)
UV_RUN_SAFE_ANON_FLAGS = frozenset({"--frozen", "--locked", "--no-sync", "--no-dev", "--offline", "-q", "--quiet",
                                    "-v", "--verbose", "-m", "--module"})


def option_value(name: str, value: str) -> str:
    """An option's value as an anonymized trace keeps it: hashed unless it is a count of a count
    option or one of the option's known values."""
    if (name in COUNT_OPTIONS and value.isdigit()) or value in KNOWN_VALUES.get(name, ()):
        return value
    return hashed("w", value) if value else ""


def option_name(name: str) -> str:
    """An option's name as an anonymized trace keeps it: a short one (-p) or a public long one as it
    is; any other hashed behind its dashes (--o3f2a1b), so it still reads as an option."""
    if (len(name) == 2 and PLAIN_OPTION.fullmatch(name)) or name in PUBLIC_OPTIONS:
        return name
    return ("--" if name.startswith("--") else "-") + hashed("o", name)


def anonymous_option(word: str) -> str:
    """An option as an anonymized trace keeps it: its name as option_name keeps it, and its value
    (after "=", or run on to a short option) as option_value keeps it."""
    if word in ("-", "--"):
        return word
    name, eq, value = word.partition("=")
    if eq:
        return option_name(name) + "=" + option_value(name, value) if PLAIN_OPTION.fullmatch(name) else hashed("w", word)
    if word.startswith("--") or len(word) == 2 or word in PUBLIC_OPTIONS:
        return option_name(word) if PLAIN_OPTION.fullmatch(word) else hashed("w", word)
    if PLAIN_OPTION.fullmatch(word[:2]):
        return word[:2] + option_value(word[:2], word[2:])  # -j8; -C/a/b, -xvf: the rest hashed
    return hashed("w", word)


def _anon_gradle_task(word: str) -> str:
    """Anonymize a project-qualified Gradle task (`:secret:testDebugUnitTest` -> `test`) while
    preserving restart_safe without exposing module or variant names."""
    leaf = word.rsplit(":", 1)[-1]
    if not leaf or not GRADLE_ANON_SAFE.fullmatch(leaf) or GRADLE_ANON_UNSAFE.search(leaf):
        return hashed("w", word)
    if leaf.startswith("test"):
        return "test"
    if leaf.startswith(("check", "lint", "ktlint", "detekt", "spotless", "pmd", "spotbugs")):
        return "check"
    if leaf.startswith("assemble"):
        return "assemble"
    return "build"


def anonymous_argv(argv: list[str]) -> list[str]:
    """A command as an anonymized trace keeps it (see above): `cargo test -p test` becomes
    `cargo test -p w9f86d0`; `python3 -m unittest discover -s tests` keeps all but `tests`."""
    if not argv:
        return []
    head = argv[0]
    if head == "uv" and len(argv) >= 3 and argv[1] == "run":
        out = ["uv", "run"]
        i = 2
        is_module = False
        while i < len(argv) and argv[i].startswith("-"):
            w = argv[i]
            if w == "--":
                out.append(w)
                i += 1
                break
            if w in UV_RUN_SAFE_ANON_FLAGS:
                if w in ("-m", "--module"):
                    is_module = True
                out.append(w)
                i += 1
            else:
                break
        rest = argv[i:]
        if rest:
            if is_module:
                out.append(rest[0] if rest[0] in PUBLIC_WORDS else hashed("w", rest[0]))
                for before, word in zip(rest, rest[1:]):
                    out.append(anonymous_option(word) if word.startswith("-") else hashed("w", word))
            elif not rest[0].startswith("-"):
                out.extend(anonymous_argv(rest))
            else:
                for before, word in zip([argv[i - 1], *rest], rest):
                    out.append(anonymous_option(word) if word.startswith("-") else hashed("w", word))
        return out
    python = bool(re.fullmatch(r"python[0-9.]*", os.path.basename(head)))
    gradle = os.path.basename(head) in ("gradle", "gradlew")
    out = [head if head in PUBLIC_TOOLS or PUBLIC_TOOL.fullmatch(head) else hashed("w", head)]
    leading = True  # still among the subcommands it starts with
    for before, word in zip(argv, argv[1:]):
        if leading and (word in TOOLCHAINS or (python and word == "-m")):
            out.append(word)
        elif word.startswith("-"):
            leading = False
            out.append(anonymous_option(word))
        elif leading and word in PUBLIC_WORDS:
            out.append(word)
        elif leading and gradle:
            out.append(_anon_gradle_task(word))
        else:
            leading = False
            keep = (before in COUNT_OPTIONS and word.isdigit()) or word in KNOWN_VALUES.get(before, ())
            out.append(word if keep else hashed("w", word))
    return out


def export_rows(db: sqlite3.Connection, since: float | None, until: float | None, anonymize: bool,
                lead_in: float = 0.0) -> list[dict]:
    return export_builds(db, since, until, anonymize, lead_in)[0]


def export_builds(db: sqlite3.Connection, since: float | None, until: float | None,
                  anonymize: bool, lead_in: float = 0.0) -> tuple[list[dict], float | None, float | None]:
    """The trace's builds, and when (in the database's time) its first came in and its last ended.
    From `since`, these are the builds submitted then or later, and the ones still queued or running
    as it began (marked warmup). The builds that held those up before the window aren't in it, so a
    warm-up build enters the replay as it really started if it was running then, else as the window
    begins; either way with its real submission time (submitted_at), so its age and its cancel are
    as they were. A lead-in (seconds) starts the trace that much earlier, the usual way to warm a
    replay up: the builds submitted in it replay as they came in, marked warmup too, and the queue
    the window begins with is the replay's own."""
    begins = since - lead_in if since is not None else None  # where the trace starts
    db.row_factory = sqlite3.Row
    cols = {r[1] for r in db.execute("PRAGMA table_info(build)")}
    query = "SELECT * FROM build WHERE (wall > 0 OR state = 'cancelled') AND submitted IS NOT NULL"
    params: list = []
    if begins is not None:
        query += " AND (submitted >= ? OR ended > ?)"
        params += [begins, begins]
    if until is not None:
        query += " AND submitted < ?"
        params.append(until)
    rows = [dict(r) for r in db.execute(query + " ORDER BY submitted, id", params)]
    if not rows:
        return [], None, None
    def enters(r: dict) -> float:
        """When a build comes into the replay (see above)."""
        submitted = float(r["submitted"])
        if begins is None or submitted >= begins:
            return submitted
        attempt = r.get("attempt_wall") if "attempt_wall" in cols else None
        # A last attempt that never ran (0) stays 0; an older database without the column has every
        # attempt's time, so the build starts earlier than it did.
        ran = float(attempt) if attempt is not None else float(r.get("wall") or 0)
        start = float(r["ended"]) - ran if r.get("ended") is not None and ran > 0 else None
        return max(submitted, start) if start is not None and start <= begins else begins

    out: list[tuple[float, dict]] = []
    def shape(r: dict) -> dict | None:
        """What one whole run of a row's command looked like (wall, cores, peak, profile), or None if
        its last attempt never ran. wall counts every attempt; the profile and avg_cores describe the
        last. Newer databases keep the last attempt's own wall time; without it, a requeued build's
        profile can't be placed in time, so it is left out (memory then rises to the peak in the
        first fifth)."""
        requeued = int(r.get("requeues") or 0)
        attempt = r.get("attempt_wall") if "attempt_wall" in cols else None
        wall = float(attempt) if attempt is not None else float(r.get("wall") or 0)
        if wall <= 0:
            return None
        profile = None
        if "profile" in cols and r.get("profile") and (attempt is not None or not requeued):
            try:
                profile = [int(x) for x in json.loads(r["profile"])]
            except (ValueError, TypeError):
                profile = None
        avg = r.get("avg_cores") or ((r.get("cpu_seconds") or 0) / wall if wall else 1.0) or 1.0
        return {"wall": wall, "avg": float(avg), "peak": int(r.get("mem_peak") or 0), "profile": profile}

    # A whole run of each command that succeeded: what a cancelled build of it would have done (#40).
    whole = {r.get("key"): shape(r) for r in rows if r.get("state") == "succeeded" and shape(r)}
    starts = begins if begins is not None else float(rows[0]["submitted"])  # the trace's start
    for key in {r.get("key") for r in rows if r.get("state") == "cancelled"} - set(whole):
        before = db.execute("SELECT * FROM build WHERE key = ? AND state = 'succeeded' AND wall > 0 AND ended <= ? "
                            "ORDER BY ended DESC LIMIT 1", (key, starts)).fetchone()  # (from before the trace)
        if before is not None and shape(dict(before)):
            whole[key] = shape(dict(before))
    for r in rows:
        repo, lane, words = (str(r.get("key") or "").split("|", 2) + ["", ""])[:3]
        argv = words.split() or ["build"]
        requeued = int(r.get("requeues") or 0)
        cancelled = r.get("state") == "cancelled"
        run = whole.get(r.get("key")) if cancelled else shape(r)  # a cancelled one: how a whole run of it went
        run = run or shape(r)
        if run is None:
            continue  # it never ran, and no other run of its command says how it would have: nothing to replay
        wall, avg, profile = run["wall"], run["avg"], run["profile"]
        caller = str(r.get("caller") or "")
        state = str(r.get("state") or "")
        # A build that was cancelled or lost has no exit code: it didn't succeed, so it replays as a failure.
        exit_code = int(r["exit"]) if r.get("exit") is not None else (0 if state == "succeeded" else 1)
        if cancelled and run is whole.get(r.get("key")):
            exit_code = 0  # it would have run as that whole run did; its cancel ends it (cancel_at)
        unfinished = cancelled and run is not whole.get(r.get("key"))  # only as far as it got: never ends by itself
        entry = {"t": enters(r), "repo": repo or "project", "lane": lane or None,
                 "argv": argv, "ci": bool(r.get("from_ci")), "caller": caller, "wall": round(wall, 1),
                 "avg_cores": round(float(avg), 2), "peak_mem": int(run["peak"]), "exit": exit_code,
                 "state": state or None}
        if cancelled and r.get("ended"):
            entry["cancel_at"] = round(max(0.0, float(r["ended"]) - float(r["submitted"])), 1)
        if unfinished:
            entry["unfinished"] = True
        if requeued:
            entry["requeued"] = requeued
        if profile:
            entry["profile"] = profile
        if r.get("workspace"):  # what it wrote to: builds that shared one take turns
            entry["workspace"] = str(r["workspace"])  # (older databases don't say; repo may be its source, not it)
        if r.get("name"):
            entry["name"] = r["name"]
        if r.get("waited") is not None:
            entry["recorded_wait"] = round(float(r["waited"]), 1)  # what it really waited (all its attempts)
        if r.get("from_ci") and state in ("succeeded", "failed") and r.get("ended") is not None:
            took = float(r["ended"]) - float(r["submitted"])
            if took + 60 > DEFAULT_TIMEOUT:  # it ran to its end past the default: its job's limit was longer
                entry["timeout_s"] = round(took + 60)
        if since is not None and float(r["submitted"]) < since:
            entry["warmup"] = True  # in the machine before the window: there for the others, not compared
            if float(r["submitted"]) < begins:
                entry["submitted_at"] = float(r["submitted"])  # (its age, and when its cancel_at counts from)
        if anonymize:
            entry["repo"] = hashed("r", entry["repo"])
            entry["caller"] = hashed("c", caller)
            entry["argv"] = anonymous_argv(argv)
            if entry["lane"] and entry["lane"] not in PUBLIC_LANES:
                entry["lane"] = hashed("l", entry["lane"])
            if "workspace" in entry:
                entry["workspace"] = hashed("s", entry["workspace"])
            entry.pop("name", None)
        out.append((entry["t"], entry))
    if not out:
        return [], None, None
    first = min(at for at, _ in out)
    for at, entry in out:
        entry["t"] = round(at - first, 1)
        if "submitted_at" in entry:
            entry["submitted_at"] = round(entry["submitted_at"] - first, 1)
    ends = [float(r["ended"]) for r in rows if r.get("ended") is not None]
    return [entry for _, entry in out], float(first), max(ends, default=None)


def parse_when(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return real_time.mktime(real_time.strptime(value, "%Y-%m-%dT%H:%M"))


def export_machine(db: sqlite3.Connection, since: float | None, until: float | None, zero: float,
                   notes: list[str] | None = None) -> dict | None:
    """The machine a trace ran on, from the analytics' minute rows: its cores and memory, and other
    work's (everything but buildq's builds: CI runners, containers, sessions) memory and cores each
    minute, as [seconds from the trace's start, bytes, cores]. None without minute rows.

    Other work's memory is the memory in use, on average over the minute, less the builds' own over
    the same minute: their average where the database has it (builds_mem_avg), otherwise the mean of
    the readings as the minute began and as it ended (builds_mem is one reading, taken as a minute
    ends: the one as it began is the row before's). A minute that can't say what the builds used
    (rows from before the builds' columns, the first after a restart) is left out, and the one before
    it holds; so is a gap in the rows. Each of these, and a window the rows don't reach, adds a line
    to notes."""
    notes = notes if notes is not None else []
    cols = {r[1] for r in db.execute("PRAGMA table_info(minute)")}
    if not {"t", "mem_total", "mem_available", "builds_mem", "cpu_busy", "builds_cores"} <= cols:
        notes.append("the analytics' minute rows don't say what the builds used: the replay has the built-in background")
        return None
    average = "builds_mem_avg" if "builds_mem_avg" in cols else "NULL"
    query = (f"SELECT t, cores, mem_total, mem_available, builds_mem, {average}, cpu_busy, builds_cores "  # noqa: S608 (hardcoded column name)
             "FROM minute WHERE 1=1")
    params: list = []
    if since is not None:
        query += " AND t >= ?"
        params.append(since - 120)  # the minute holding `since` and the row before it (its reading starts it)
    if until is not None:
        query += " AND t < ?"
        params.append(until)
    rows = db.execute(query + " ORDER BY t", params).fetchall()
    background, before, unknown, gaps, machine = [], None, 0, 0, None
    for t, cores, total, available, end_mem, avg_mem, busy, builds_cores in rows:
        t = float(t)
        previous, before = before, (t, end_mem)
        if since is not None and t < since - 60:
            continue  # (only the reading it ended with is wanted, for the next minute)
        if total is not None and cores is not None:
            machine = {"ncpu": int(cores), "mem_total": int(total)}
        if avg_mem is not None:
            builds = float(avg_mem)
        elif end_mem is not None and previous is not None and previous[0] == t - 60 and previous[1] is not None:
            builds = (float(previous[1]) + float(end_mem)) / 2
        else:
            builds = None
        if None in (total, available, busy, builds_cores) or builds is None:
            unknown += 1
            continue
        if background and t - zero - background[-1][0] > 300:
            gaps += 1
        mem = max(0, int(total) - int(available) - int(builds))
        cpu = max(0.0, float(busy) - float(builds_cores))
        background.append([round(t - zero, 1), mem, round(cpu, 2)])
    if not background or machine is None:
        notes.append("no minute rows say what other work used in this window (they are kept 14 days): "
                     "the replay has the built-in background")
        return None
    if unknown:
        notes.append(f"{unknown} minute(s) don't say what the builds used (from before the database had "
                     "the columns, or just after a restart): the minute before each holds")
    if gaps:
        notes.append(f"{gaps} gap(s) of more than five minutes in the minute rows (the daemon was down?): "
                     "the minute before each holds")
    if background[0][0] > 120:
        notes.append(f"the minute rows begin {fmt_s(background[0][0])} after the first build: until then "
                     "the replay has the built-in background")
    return {"machine": machine, "background": background}


def cmd_export(args) -> int:
    if args.lead_in and args.since is None:
        print("sim.py export: --lead-in starts the trace before --since; give --since too", file=sys.stderr)
        return 2
    db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        since, until = parse_when(args.since), parse_when(args.until)
        lead_in = load_buildqd(DEFAULT_BUILDQD, "buildqd_durations").parse_duration(args.lead_in) if args.lead_in else 0.0
        rows, first, last_end = export_builds(db, since, until, args.anonymize, lead_in)
        notes: list[str] = []
        machine = None
        if rows:
            # Other work from the first build's minute to an hour after the last ended: a replay
            # that runs longer than the night did still has what came next.
            machine = export_machine(db, first, last_end + 3600 if last_end is not None else None, first, notes)
        for note in notes:
            print(f"sim.py export: {note}", file=sys.stderr)
        if machine:
            print(json.dumps(machine, sort_keys=True))
        for entry in rows:
            print(json.dumps(entry, sort_keys=True))
    finally:
        db.close()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="sim.py", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="replay one scenario or trace and print its summary")
    r.add_argument("scenario")
    r.add_argument("--policy", default="buildq", help="scheduler policy: buildq (default), none, or slots:N")
    r.add_argument("--config", default=DEFAULT_CONFIG)
    r.add_argument("--buildqd", default=DEFAULT_BUILDQD)
    r.add_argument("--json", action="store_true")
    r.add_argument("--jobs", help="write what happened to each build here (JSONL)")
    r.add_argument("--log", help="write the daemon's log here")
    r.add_argument("--seed-history", action="store_true", help="a trace's commands start with a history of their size")
    r.add_argument("--no-background", action="store_true",
                   help="replay a trace with the built-in fixed background, not the minutes it recorded")
    c = sub.add_parser("compare", help="replay scenarios with two daemons (or two configs) and compare")
    c.add_argument("scenario", nargs="*")
    c.add_argument("--base", default=DEFAULT_BUILDQD)
    c.add_argument("--head", default=DEFAULT_BUILDQD)
    c.add_argument("--config", default=DEFAULT_CONFIG, help="the head's configuration (and the base's, by default)")
    c.add_argument("--base-config")
    c.add_argument("--summary-file", help="also append the table here ($GITHUB_STEP_SUMMARY)")
    c.add_argument("--seed-history", action="store_true")
    b = sub.add_parser("baselines", help="compare buildq against no queue and fixed-slot baselines")
    b.add_argument("scenario", nargs="*")
    b.add_argument("--policies", default=",".join(DEFAULT_BASELINE_POLICIES),
                   help="comma-separated policies (default: none,slots:2,slots:4,slots:6,buildq)")
    b.add_argument("--config", default=DEFAULT_CONFIG)
    b.add_argument("--buildqd", default=DEFAULT_BUILDQD)
    b.add_argument("--json", action="store_true")
    b.add_argument("--summary-file", help="also append the markdown tables here")
    b.add_argument("--seed-history", action="store_true")
    b.add_argument("--no-background", action="store_true")
    k = sub.add_parser("check", help="replay each scenario twice; fail if the summaries differ")
    k.add_argument("scenario", nargs="*")
    k.add_argument("--config", default=DEFAULT_CONFIG)
    k.add_argument("--buildqd", default=DEFAULT_BUILDQD)
    k.add_argument("--seed-history", action="store_true")
    e = sub.add_parser("export", help="write a trace from a buildq metrics.db (never commit a real one)")
    e.add_argument("--db", required=True)
    e.add_argument("--since", help="epoch seconds, or YYYY-MM-DDTHH:MM local time")
    e.add_argument("--until")
    e.add_argument("--anonymize", action="store_true",
                   help="hash names (repositories, callers, workspaces) and every word of a command the replay doesn't need")
    e.add_argument("--lead-in", help="start the trace this long before --since (1h, 30m), its builds marked "
                                     "warmup: the replay builds the queue the window begins with")
    sub.add_parser("scenarios", help="list the built-in scenarios")
    args = p.parse_args(argv)
    return {"run": cmd_run, "compare": cmd_compare, "baselines": cmd_baselines, "check": cmd_check,
            "export": cmd_export, "scenarios": cmd_scenarios}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
