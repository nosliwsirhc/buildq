# SPDX-License-Identifier: MIT
"""Unit and end-to-end tests for non-systemd Linux support: CgroupRunner, upgraded DirectRunner
(/proc measurement, subreaper cleanup, SIGSTOP/SIGCONT pausing, MemoryMax watchdog), runtime_dir
fallback, rotating log files, `buildq daemon` CLI, and flat-cgroup caller/memory-watch fallbacks."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
SRC = os.path.join(ROOT, "src")
for p in (TESTS_DIR, SRC):
    if p not in sys.path:
        sys.path.insert(0, p)

from buildq import client, common, config, daemon, machine, metrics, runners, scheduler, supervisor, ticket, top  # noqa: E402
from buildq.common import GIB, MIB  # noqa: E402
from helpers import BUILDQ, BUILDQD, DaemonCase, FakeMachine, FakeRunner, clean_env  # noqa: E402


def read_text(path: str) -> str:
    with open(path) as f:
        return f.read()


class RuntimeDirAndLogs(unittest.TestCase):
    def test_runtime_dir_systemd_vs_non_systemd_elogind_consistency(self):
        state = "/var/tmp/bq-st"
        # On systemd hosts: XDG_RUNTIME_DIR wins (matching buildq.socket).
        with mock.patch.object(common, "has_systemd_user", return_value=True), \
                mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/custom/run", "BUILDQ_STATE_DIR": state}, clear=False):
            self.assertEqual(common.runtime_dir(), "/custom/run")
        # On non-systemd hosts: ALWAYS session-independent <state_dir>/run even when elogind /
        # pam_rundir sets XDG_RUNTIME_DIR in interactive login shells!
        with mock.patch.object(common, "has_systemd_user", return_value=False), \
                mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/1000", "BUILDQ_STATE_DIR": state}, clear=False):
            self.assertEqual(common.runtime_dir(), os.path.join(state, "run"))
        # Without XDG_RUNTIME_DIR or /run/user on systemd: falls back to <state_dir>/run.
        env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
        env["BUILDQ_STATE_DIR"] = state
        with mock.patch.object(common, "has_systemd_user", return_value=True), \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(common.os, "lstat", side_effect=FileNotFoundError):
            self.assertEqual(common.runtime_dir(), os.path.join(state, "run"))

    def test_runtime_dir_falls_back_to_tmp_when_state_path_too_long_for_af_unix(self):
        long_state = "/" + ("a" * 95)
        env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
        env["BUILDQ_STATE_DIR"] = long_state
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(common.os, "lstat", side_effect=FileNotFoundError):
            self.assertEqual(common.runtime_dir(), f"/tmp/buildq-{common.UID}")

    def test_ensure_private_dir_refuses_symlinks_and_fixes_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, "real")
            os.makedirs(real, mode=0o755)
            os.chmod(real, 0o755)
            common.ensure_private_dir(real)
            self.assertEqual(stat.S_IMODE(os.lstat(real).st_mode), 0o700)

            link = os.path.join(tmp, "link")
            os.symlink(real, link)
            with self.assertRaises(PermissionError):
                common.ensure_private_dir(link)

    def test_log_file_writes_timestamps_and_rotates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "buildqd.log")
            # Run in a fresh subprocess so helpers.py's silent common.log stub isn't involved.
            code = (
                "import sys; sys.path.insert(0, sys.argv[1])\n"
                "from buildq import common\n"
                "common.configure_log_file(sys.argv[2], max_bytes=64 << 10)\n"
                "common.log('first line')\n"
                "common.log('x' * (65 << 10))\n"
                "common.log('after rotate')\n"
            )
            res = subprocess.run([sys.executable, "-c", code, SRC, path], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(os.path.isfile(path + ".1"))
            with open(path + ".1") as f:
                first_line = f.readline()
            self.assertRegex(first_line, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4} first line\n$")
            with open(path) as f:
                self.assertIn("after rotate", f.read())


class ConfigAndProperties(unittest.TestCase):
    def make(self, text: str) -> config.Config:
        return config.Config(config.tomllib.loads(text), 64 * GIB, 16)

    def test_cgroup_runner_and_root_validation(self):
        cfg = self.make('runner = "cgroup"\ncgroup_root = "/sys/fs/cgroup/buildq-alice"\n')
        self.assertEqual(cfg.runner, "cgroup")
        self.assertEqual(cfg.cgroup_root, "/sys/fs/cgroup/buildq-alice")
        for bad in (
            'cgroup_root = "relative/path"',
            'cgroup_root = "/tmp/cgroup"',
            'cgroup_root = "/sys/fs/cgroup/../etc"',
        ):
            with self.assertRaises(ValueError, msg=bad):
                self.make(bad)

    def test_translate_cgroup_properties_maps_all_supported_keys(self):
        cfg = self.make("""
            default_lane = "heavy"
            [lanes.heavy]
            cores = 4
            mem = "4G"
            [lanes.heavy.properties]
            MemoryHigh = "50%"
            MemoryMax = "40G"
            MemorySwapMax = "infinity"
            CPUWeight = 200
            IOWeight = 150
            TasksMax = 2048
            CPUQuota = "250%"
            Nice = 5
            UnknownSystemdProp = "ignored"
        """)
        files, hints = runners.translate_cgroup_properties(cfg.lanes["heavy"], 64 * GIB)
        self.assertEqual(files["memory.high"], str(32 * GIB))
        self.assertEqual(files["memory.max"], str(40 * GIB))
        self.assertEqual(files["memory.swap.max"], "max")
        self.assertEqual(files["cpu.weight"], "200")
        self.assertEqual(files["io.weight"], "default 150")
        self.assertEqual(files["pids.max"], "2048")
        self.assertEqual(files["cpu.max"], "250000 100000")
        self.assertEqual(hints, {"nice": 5})

    def test_translate_cgroup_properties_rejects_bad_values(self):
        for prop in (
            'CPUWeight = 0',
            'IOWeight = 20000',
            'CPUQuota = "200"',
            'TasksMax = "150%"',
            'Nice = 99',
        ):
            cfg = self.make(f'default_lane = "a"\n[lanes.a]\nproperties = {{ {prop} }}\n')
            with self.assertRaises(ValueError, msg=prop):
                runners.translate_cgroup_properties(cfg.lanes["a"], 64 * GIB)

    def test_lane_nice_maps_low_cpu_weight_idle_and_explicit_nice(self):
        low = self.make('default_lane = "a"\n[lanes.a]\nproperties = { CPUWeight = 10 }\n').lanes["a"]
        idle = self.make('default_lane = "a"\n[lanes.a]\nproperties = { CPUWeight = "idle" }\n').lanes["a"]
        normal = self.make('default_lane = "a"\n[lanes.a]\nproperties = { CPUWeight = 100 }\n').lanes["a"]
        explicit = self.make('default_lane = "a"\n[lanes.a]\nproperties = { Nice = 7 }\n').lanes["a"]
        self.assertGreater(runners.lane_nice(low), 10)
        self.assertEqual(runners.lane_nice(idle), 19)
        self.assertEqual(runners.translate_cgroup_properties(idle, 64 * GIB)[0]["cpu.weight"], "1")
        self.assertIsNone(runners.lane_nice(normal))
        self.assertEqual(runners.lane_nice(explicit), 7)

    def test_default_config_and_example_toml_work_on_small_memory_machines(self):
        small = config.Config({}, 2 * GIB, 2)
        self.assertEqual(small.lanes["default"].mem, 512 * MIB)
        self.assertEqual(small.lanes["default"].cores, 2)
        big = config.Config({}, 64 * GIB, 16)
        self.assertEqual(big.lanes["default"].mem, 4 * GIB)
        example_raw = config.tomllib.loads(read_text(os.path.join(ROOT, "config.example.toml")))
        example_small = config.Config(example_raw, 2 * GIB, 2)
        self.assertEqual(example_small.lanes["default"].mem, 512 * MIB)


class CgroupRunnerUnit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "buildq-user")
        self.builds = os.path.join(self.root, "builds")
        os.makedirs(self.builds)
        with open(os.path.join(self.builds, "memory.max"), "w") as f:
            f.write(f"{16 * GIB}\n")

    def tearDown(self):
        self.tmp.cleanup()

    def _make_runner(self) -> runners.CgroupRunner:
        r = runners.CgroupRunner.__new__(runners.CgroupRunner)
        r.root = self.root
        r.builds_dir = self.builds
        r.mem_total = 64 * GIB
        r.state_dir = os.path.join(self.tmp.name, "state")
        os.makedirs(r.state_dir, mode=0o700, exist_ok=True)
        r.initial_memory_max = r._load_or_init_baseline()
        r._ready = True
        return r

    def test_prepare_freeze_kill_result_and_cleanup(self):
        r = self._make_runner()
        t = types.SimpleNamespace(id="11111111-1111-1111-1111-111111111111", requeues=0, unit=None, cg=None,
                                 pid=None, pid_start=None)
        r.prepare(t, "buildq.slice")
        self.assertEqual(t.unit, f"buildq-{t.id}")
        self.assertEqual(t.cg, os.path.join(self.builds, t.unit))
        os.makedirs(t.cg)

        # Freeze / freeze_state
        with open(os.path.join(t.cg, "cgroup.freeze"), "w") as f:
            f.write("0\n")
        with open(os.path.join(t.cg, "cgroup.events"), "w") as f:
            f.write("populated 1\nfrozen 0\n")
        r.freeze(t, True)
        self.assertEqual(read_text(os.path.join(t.cg, "cgroup.freeze")).strip(), "1")
        with open(os.path.join(t.cg, "cgroup.events"), "w") as f:
            f.write("populated 1\nfrozen 1\n")
        self.assertEqual(r.freeze_state(t), (True, True, False))

        # Force stop uses cgroup.kill
        with open(os.path.join(t.cg, "cgroup.kill"), "w") as f:
            f.write("0\n")
        r.stop(t, force=True)
        self.assertEqual(read_text(os.path.join(t.cg, "cgroup.kill")).strip(), "1")

        # OOM verdict distinguishes own-cap oom-kill vs parent slice-oom-kill
        with open(os.path.join(t.cg, "memory.events.local"), "w") as f:
            f.write("oom 1\noom_kill 1\n")
        with open(os.path.join(t.cg, "memory.events"), "w") as f:
            f.write("oom 1\noom_kill 1\n")
        self.assertEqual(r.result(t), "oom-kill")

        with open(os.path.join(t.cg, "memory.events.local"), "w") as f:
            f.write("oom 0\noom_kill 0\n")
        self.assertEqual(r.result(t), "slice-oom-kill")

        # Cleanup removes empty build dir
        for name in os.listdir(t.cg):
            os.remove(os.path.join(t.cg, name))
        r.cleanup(t)
        self.assertFalse(os.path.exists(t.cg))

    def test_guard_slice_updates_and_restores_cgroup_builds_memory_max(self):
        r = self._make_runner()
        with open(os.path.join(self.builds, "memory.current"), "w") as f:
            f.write(f"{4 * GIB}\n")
        cfg_path = os.path.join(self.tmp.name, "config.toml")
        with open(cfg_path, "w") as f:
            f.write('mem_floor = "4G"\nslice_guard = true\n')
        m = FakeMachine(mem_total=64 * GIB, mem_available=10 * GIB)
        d = daemon.Daemon(cfg_path, os.path.join(self.tmp.name, "state"), machine=m, runner=r)
        d.guard_slice()
        # held (4G) + (avail 10G - floor/2 2G) = 12G (< initial 16G)
        self.assertEqual(read_text(os.path.join(self.builds, "memory.max")).strip(), str(12 * GIB))
        # Simulate SIGKILL crash before stopping=True (even with 4 KiB kernel page rounding on live
        # memory.max): a restarted CgroupRunner must recover the original 16G baseline, NOT 12G!
        with open(os.path.join(self.builds, "memory.max"), "w") as f:
            f.write(f"{12 * GIB + 4096}\n")
        r2 = self._make_runner()
        self.assertEqual(r2.initial_memory_max, str(16 * GIB))
        # Simulate crash after two failed kernel writes with different targets (8G then 6G) while
        # live memory.max stays at 12G+4096: prev_written MUST keep 12G+4096 (never displaced by
        # unconfirmed intents) so restart still recovers the original 16G baseline!
        self.assertTrue(r2.note_slice_guard_intent(str(8 * GIB)))
        self.assertTrue(r2.note_slice_guard_intent(str(6 * GIB)))
        r3 = self._make_runner()
        self.assertEqual(r3.initial_memory_max, str(16 * GIB))
        d.guard_slice(stopping=True)
        self.assertEqual(read_text(os.path.join(self.builds, "memory.max")).strip(), str(16 * GIB))

    def test_cgroup_launch_fails_closed_when_control_file_missing(self):
        r = self._make_runner()
        lane = config.Config(
            config.tomllib.loads('default_lane = "a"\n[lanes.a]\nproperties = { MemoryMax = "4G" }\n'),
            64 * GIB, 16
        ).lanes["a"]
        t = types.SimpleNamespace(id="22222222-2222-2222-2222-222222222222", requeues=0, unit=None, cg=None,
                                  dir=self.tmp.name, pid=None, pid_start=None, nice=None)
        # builds/<unit> is a plain temp dir with no kernel memory.max file -> launch MUST fail closed
        # and remove the unused cgroup directory rather than starting an uncapped build.
        with self.assertRaises(OSError):
            r.launch(t, lane, "buildq.slice")
        self.assertFalse(os.path.exists(t.cg))

    def test_discover_explicit_root_never_falls_through_and_validate_is_readonly(self):
        with mock.patch.object(runners.machine, "is_cgroup_v2", return_value=True), \
                mock.patch.object(runners.CgroupRunner, "_probe_root", side_effect=lambda p, **kw: p == "/sys/fs/cgroup/buildq-other"):
            # Explicit bad root MUST return None, never fall through to buildq-other.
            self.assertIsNone(runners.CgroupRunner.discover("/sys/fs/cgroup/nonexistent"))
        # validate_root(..., check_migration=False) never writes and succeeds from outside subtree.
        root = "/sys/fs/cgroup/buildq-alice/user"
        with mock.patch.object(runners.machine, "is_cgroup_v2", return_value=True), \
                mock.patch.object(runners.os.path, "realpath", side_effect=lambda p: p), \
                mock.patch.object(runners.os.path, "isdir", return_value=True), \
                mock.patch.object(runners.os, "access", return_value=True), \
                mock.patch.object(runners.machine, "cgroup_controllers", return_value={"cpu", "memory"}), \
                mock.patch.object(runners.machine, "cgroup_subtree_controllers", return_value={"cpu", "memory"}), \
                mock.patch.object(runners.machine, "proc_cgroup", return_value="/sys/fs/cgroup"), \
                mock.patch.object(runners.os, "geteuid", return_value=1000):
            self.assertTrue(runners.CgroupRunner.validate_root(root, check_migration=False))
            with mock.patch.object(runners.os, "access", side_effect=lambda p, m: not p.startswith("/sys/fs/cgroup/cgroup.procs")):
                self.assertFalse(runners.CgroupRunner.validate_root(root, check_migration=True))

    def test_prune_stale_preserves_active_cgroups_and_removes_idle_ones(self):
        r = self._make_runner()
        active_cg = os.path.join(self.builds, "buildq-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        stale_cg = os.path.join(self.builds, "buildq-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        os.makedirs(active_cg)
        os.makedirs(stale_cg)
        r.prune_stale({active_cg})
        self.assertTrue(os.path.isdir(active_cg))
        self.assertFalse(os.path.exists(stale_cg))

    def test_probe_root_enforces_cgroup_v2_common_ancestor_rule(self):
        root = "/sys/fs/cgroup/buildq-alice"
        writable_ancestors = {
            f"{root}/cgroup.procs",
            f"{root}/builds/cgroup.procs",
        }

        def fake_access(path: str, mode: int) -> bool:
            if path.endswith("/cgroup.procs"):
                return path in writable_ancestors or ".buildq-probe-" in path
            return True

        with mock.patch.object(runners.machine, "is_cgroup_v2", return_value=True), \
                mock.patch.object(runners.machine, "cgroup_pids", return_value=[]), \
                mock.patch.object(runners.machine, "cgroup_controllers", return_value={"cpu", "memory"}), \
                mock.patch.object(runners.machine, "cgroup_subtree_controllers", return_value={"cpu", "memory"}), \
                mock.patch.object(runners.os.path, "realpath", side_effect=lambda p: p), \
                mock.patch.object(runners.os.path, "isdir", return_value=True), \
                mock.patch.object(runners.os.path, "isfile", return_value=True), \
                mock.patch.object(runners.os, "makedirs"), \
                mock.patch.object(runners.os, "rmdir"), \
                mock.patch.object(runners.os, "geteuid", return_value=1000), \
                mock.patch.object(runners.os, "access", side_effect=fake_access):
            # Outside delegated subtree (common ancestor = /sys/fs/cgroup, not writable) -> False
            with mock.patch.object(runners.machine, "proc_cgroup", return_value="/sys/fs/cgroup"):
                self.assertFalse(runners.CgroupRunner._probe_root(root))
            with mock.patch.object(runners.machine, "proc_cgroup", return_value="/sys/fs/cgroup/openrc.buildqd"):
                self.assertFalse(runners.CgroupRunner._probe_root(root))
            # Inside delegated subtree (<root>/daemon, common ancestor = <root>, writable) -> True
            with mock.patch.object(runners.machine, "proc_cgroup", return_value=f"{root}/daemon"):
                self.assertTrue(runners.CgroupRunner._probe_root(root))


class FallbacksUnit(unittest.TestCase):
    def test_caller_falls_back_on_flat_cgroup(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("BUILDQ_CALLER", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID",
                            "T3CODE_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
                            "TMUX_PANE", "STY", "TERM_SESSION_ID", "KITTY_WINDOW_ID", "WEZTERM_PANE")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("builtins.open", mock.mock_open(read_data="0::/\n")):
            c = client.caller()
            self.assertIsNotNone(c)
            self.assertTrue(c.startswith("sid-"), c)
        with mock.patch.dict(os.environ, {**env, "TMUX_PANE": "%7"}, clear=True), \
                mock.patch("builtins.open", mock.mock_open(read_data="0::/\n")):
            self.assertEqual(client.caller(), "tmux:%7")
        # OpenRC shared login service cgroup (openrc.sshd) falls back so SSH sessions stay distinct.
        with mock.patch.dict(os.environ, {**env, "TMUX_PANE": "%9"}, clear=True), \
                mock.patch("builtins.open", mock.mock_open(read_data="0::/openrc.sshd\n")):
            self.assertEqual(client.caller(), "tmux:%9")

    def test_biggest_processes_returns_sorted_entries(self):
        top_procs, complete = machine.biggest_processes(count=3, at_least=1)
        self.assertTrue(complete)
        self.assertGreaterEqual(len(top_procs), 1)
        self.assertTrue(top_procs[0][2].startswith("pid "))
        self.assertGreater(top_procs[0][0] + top_procs[0][1], 0)

    def test_pid_is_buildqd_rejects_unrelated_and_spoofed_cmdline(self):
        self.assertFalse(machine.pid_is_buildqd(os.getpid()))
        self.assertFalse(machine.pid_is_buildqd(1))
        self.assertFalse(machine.pid_is_buildqd(-1))
        self.assertFalse(machine._cmdline_is_buildqd(["grep", "buildqd"]))
        self.assertFalse(machine._cmdline_is_buildqd(["python3", "-c", "print('buildq.daemon')"]))
        self.assertFalse(machine._cmdline_is_buildqd(["python3", "/usr/bin/buildqd", "--supervise", "/tmp/x"]))
        self.assertTrue(machine._cmdline_is_buildqd(["python3", "-B", "/home/u/.local/bin/buildqd", "--state-dir", "/x"]))
        self.assertTrue(machine._cmdline_is_buildqd(["python3", "-m", "buildq.daemon"]))

    def test_default_socket_uses_explicit_state_dir(self):
        env = {k: v for k, v in os.environ.items() if k not in ("XDG_RUNTIME_DIR", "BUILDQ_SOCKET", "BUILDQ_STATE_DIR")}
        with mock.patch.object(common, "has_systemd_user", return_value=False), \
                mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(common.default_socket("/var/tmp/bq-explicit"), "/var/tmp/bq-explicit/run/buildq.sock")

    def test_cap_killed_persists_across_ticket_reload(self):
        t = ticket.Ticket("33333333-3333-3333-3333-333333333333", ["true"], "/", "default", "true", 1.0, None)
        t.cap_killed = True
        t2 = ticket.Ticket.from_record(t.record(), "/tmp/fake")
        self.assertTrue(t2.cap_killed)

    def test_inside_a_build_matches_custom_slice_and_cgroup_builds_and_rejects_spoof(self):
        job = "12345678-1234-1234-1234-123456789abc"
        env = {"BUILDQ_JOB": job, "BUILDQ_STATE_DIR": "/nonexistent-state"}
        with mock.patch.dict(os.environ, env, clear=True):
            # Custom systemd slice
            with mock.patch("builtins.open", mock.mock_open(read_data=f"0::/user.slice/custom.slice/buildq-{job}.service\n")):
                self.assertTrue(client.inside_a_build())
            # CgroupRunner builds dir
            with mock.patch("builtins.open", mock.mock_open(read_data=f"0::/buildq-alice/user/builds/buildq-{job}\n")):
                self.assertTrue(client.inside_a_build())
            # Unrelated daemon cgroup with hex-like username must NOT match
            with mock.patch("builtins.open", mock.mock_open(read_data=f"0::/buildq-{job}/daemon\n")):
                self.assertFalse(client.inside_a_build())

    def test_metrics_fallback_weighted_in_its_own_minute(self):
        m = metrics.Metrics("/tmp/unused.db")
        emitted = []
        m.put = emitted.append
        base = {"cpu_busy": 1.0, "cpu_target": 4.0, "mem_available": 1000, "mem_floor": 100, "growth": 0}
        m.observe(60.0, base, None, builds_fallback=(1000, 1.0))
        m.observe(65.0, base, None, builds_fallback=(2000, 3.0))
        # Crossing into minute 120 must emit minute 60 using minute 60's fallback, NOT minute 120's!
        m.observe(120.0, base, None, builds_fallback=(999999, 99.0))
        self.assertEqual(len(emitted), 1)
        fb_mem, fb_cpu = emitted[0]["_builds_fallback"]
        self.assertLess(fb_mem, 3000)
        self.assertLess(fb_cpu, 4.0)

    def test_supervisor_downgrades_gnu_make_4_3_fifo_inside_confinement(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_make = os.path.join(tmp, "make")
            with open(fake_make, "w") as f:
                f.write("#!/bin/sh\necho 'GNU Make 4.3'\n")
            os.chmod(fake_make, 0o755)
            r_fd, w_fd = os.pipe()
            try:
                env = {"PATH": tmp, "BUILDQ_CORES": "99", "MAKEFLAGS": "-j8 --jobserver-auth=fifo:/tmp/js"}
                env["CARGO_MAKEFLAGS"] = env["MAKEFLAGS"]
                out_fd = supervisor._downgrade_old_make_fifo(["make", "all"], tmp, env, w_fd,
                                                              granted=3, directory=tmp, jobserver="/tmp/js")
                self.assertIsNone(out_fd)
                # Uses ticket grant (3), not caller-overridable BUILDQ_CORES (99), and marks make_fixed.json.
                self.assertEqual(env["MAKEFLAGS"], "-j3")
                self.assertNotIn("CARGO_MAKEFLAGS", env)
                self.assertEqual(env["CARGO_BUILD_JOBS"], "3")
                self.assertTrue(os.path.isfile(os.path.join(tmp, "make_fixed.json")))
                # Verify _effective_wrapper_cwd handles -CDIR, non-chaining repeated -C, and -u/--unset before -C.
                self.assertEqual(supervisor._effective_wrapper_cwd(["env", "-Ca", "-Cb", "make"], 3, "/base"), "/base/b")
                self.assertEqual(supervisor._effective_wrapper_cwd(["env", "-C", "a", "env", "-Cb", "make"], 5, "/base"), "/base/a/b")
                self.assertEqual(supervisor._effective_wrapper_cwd(["env", "-u", "FOO", "-C", "sub", "make"], 5, "/base"), "/base/sub")
                self.assertEqual(supervisor._effective_wrapper_cwd(["env", "--unset", "env", "-C", "sub", "make"], 5, "/base"), "/base/sub")
                self.assertEqual(supervisor._effective_wrapper_cwd(["nice", "-n", "5", "env", "-u", "X", "-C", "sub", "make"], 8, "/base"), "/base/sub")
            finally:
                os.close(r_fd)
                try:
                    os.close(w_fd)
                except OSError:
                    pass

    def test_rustc_guard_rejects_malformed_systemd_retry_suffix(self):
        # Verify matches_build_cgroup inside bin/buildq-rustc-guard rejects `...-rbad-r2.service`.
        guard_text = read_text(os.path.join(ROOT, "bin", "buildq-rustc-guard"))
        start = guard_text.index("uuid_pat=")
        end = guard_text.index('matches_build_cgroup "$cgroup"')
        script = (
            guard_text[start:end]
            + "uuid=12345678-1234-1234-1234-123456789abc\n"
            + 'matches_build_cgroup "0::/user.slice/buildq.slice/buildq-${uuid}-r2.service" buildq.slice || exit 11\n'
            + 'matches_build_cgroup "0::/user.slice/buildq.slice/buildq-${uuid}-rbad-r2.service" buildq.slice && exit 12\n'
            + 'matches_build_cgroup "0::/user.slice/buildq.slice/buildq-${uuid}-r.service" buildq.slice && exit 13\n'
            + 'matches_build_cgroup "0::/buildq-alice/user/builds/buildq-${uuid}-rbad-r2" buildq.slice && exit 14\n'
            + 'matches_build_cgroup "0::/buildq-alice/user/builds/buildq-${uuid}-r2" buildq.slice || exit 15\n'
            + "exit 0\n"
        )
        res = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=5)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_is_init_supervised_handles_openrc_15char_comm_and_dinit_pid1(self):
        # OpenRC's `supervise-daemon` is truncated to 15 chars (`supervise-daemo`) in /proc/<pid>/comm.
        with mock.patch.object(client.machine, "proc_ppid_comm", return_value=(42, "supervise-daemo")):
            self.assertEqual(client._is_init_supervised(100, "external"), "supervise-daemo")
        # dinit as PID 1 (ppid == 1) is recognized as supervised unless started by CLI.
        with mock.patch.object(client.machine, "proc_ppid_comm", return_value=(1, "dinit")):
            self.assertEqual(client._is_init_supervised(100, "external"), "dinit")
            self.assertIsNone(client._is_init_supervised(100, "cli"))
        # Plain init/systemd PID 1 is not mistaken for a non-systemd service supervisor.
        with mock.patch.object(client.machine, "proc_ppid_comm", return_value=(1, "init")):
            self.assertIsNone(client._is_init_supervised(100, "external"))

    def test_direct_runner_thaw_waits_for_stopped_descendant_even_without_tracked_set(self):
        # Even after a daemon restart (empty _frozen_procs), freeze_state must NOT declare thaw
        # complete while any live descendant in the build's tree is still in stopped state.
        t = types.SimpleNamespace(id="44444444-4444-4444-4444-444444444444", pid=100, pid_start=1234, _frozen_procs={})
        with mock.patch.object(runners.machine, "proc_tree_info", return_value={
            "sup_alive": True, "pids": [100, 101], "descendants": [101], "descendant_idents": {101: 5678},
            "pgids": [101], "own_stopped": False, "all_stopped": False, "any_descendant_stopped": True,
        }):
            self.assertEqual(runners.DirectRunner().freeze_state(t), (True, False, False))

    def test_read_daemon_pid_checks_socket_and_mandatory_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            pf = os.path.join(tmp, "buildqd.pid")
            cur_boot = machine.boot_id() or "boot-1"
            with open(pf, "w") as f:
                json.dump({"pid": 1234, "start": 5678, "boot_id": cur_boot, "socket": "/tmp/a.sock"}, f)
            with mock.patch.object(client.machine, "pid_is_buildqd", return_value=True):
                self.assertIsNone(client._read_daemon_pid(pf, expected_socket="/tmp/b.sock"))
                self.assertEqual(client._read_daemon_pid(pf, expected_socket="/tmp/a.sock"), (1234, 5678, None))
            # Missing start field in JSON record must be rejected.
            with open(pf, "w") as f:
                json.dump({"pid": 1234, "boot_id": cur_boot, "socket": "/tmp/a.sock"}, f)
            with mock.patch.object(client.machine, "pid_is_buildqd", return_value=True):
                self.assertIsNone(client._read_daemon_pid(pf, expected_socket="/tmp/a.sock"))


class DirectRunnerEndToEnd(unittest.TestCase):
    """End-to-end tests of the upgraded DirectRunner + `buildq daemon` CLI without systemd."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sock = os.path.join(self.tmp.name, "q.sock")
        self.state = os.path.join(self.tmp.name, "state")
        self.cfg = os.path.join(self.tmp.name, "config.toml")
        with open(self.cfg, "w") as f:
            f.write("""
max_jobs = 2
mem_floor = "64M"
disk_floor = "0"
cpu_psi_block = 1000
mem_psi_block = 1000
runner = "direct"
default_lane = "small"
[lanes.small]
cores = 2
mem = "32M"
exclusive = false
[lanes.tiny]
cores = 1
mem = "32M"
exclusive = false
properties = { MemoryMax = "48M" }
""")
        self.env = dict(clean_env(), PYTHONDONTWRITEBYTECODE="1",
                        BUILDQ_SOCKET=self.sock, BUILDQ_STATE_DIR=self.state,
                        BUILDQ_CONFIG=self.cfg, BUILDQ_RUNNER="direct")

    def tearDown(self):
        self.q("daemon", "stop")
        self.tmp.cleanup()

    def q(self, *args, timeout=60):
        return subprocess.run([sys.executable, BUILDQ, *args], env=self.env,
                              capture_output=True, text=True, timeout=timeout)

    def test_daemon_cli_full_lifecycle_and_build_survives_restart(self):
        # Stopped initially -> status returns 3
        self.assertEqual(self.q("daemon", "status").returncode, 3)

        # Start
        started = self.q("daemon", "start")
        self.assertEqual(started.returncode, 0, started.stderr + started.stdout)
        self.assertIn("direct runner", started.stdout)
        self.assertTrue(os.path.isfile(os.path.join(self.state, "buildqd.pid")))
        self.assertTrue(os.path.isfile(os.path.join(self.state, "buildqd.log")))

        # Status + reload
        st = self.q("daemon", "status")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertIn("is running", st.stdout)
        self.assertEqual(self.q("daemon", "reload").returncode, 0)

        # Submit a 4s build, restart the daemon mid-build, verify build finishes cleanly!
        sub = self.q("submit", "--", sys.executable, "-c", "import time; time.sleep(3); print('survived')")
        self.assertEqual(sub.returncode, 0, sub.stderr)
        tid = sub.stdout.strip()
        time.sleep(0.5)
        restarted = self.q("daemon", "restart")
        self.assertEqual(restarted.returncode, 0, restarted.stderr + restarted.stdout)
        waited = self.q("wait", tid, "--timeout", "30s")
        self.assertEqual(waited.returncode, 0, waited.stderr)
        self.assertIn("survived", self.q("logs", tid).stdout)

        # Logs
        logs = self.q("daemon", "logs", "--tail", "20")
        self.assertEqual(logs.returncode, 0, logs.stderr)
        self.assertIn("direct runner", logs.stdout)

        # Stop
        stopped = self.q("daemon", "stop")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(self.q("daemon", "status").returncode, 3)

    def test_direct_runner_measures_memory_cpu_learns_history_and_shows_in_top(self):
        self.assertEqual(self.q("daemon", "start").returncode, 0)
        # Allocate ~40 MiB and burn CPU for ~2.5s so /proc measurement & top both see it.
        code = (
            "import time\n"
            "buf = bytearray(40 * 1024 * 1024)\n"
            "for i in range(0, len(buf), 4096): buf[i] = 1\n"
            "end = time.monotonic() + 2.5\n"
            "x = 0\n"
            "while time.monotonic() < end: x += 1\n"
            "print(len(buf), x > 0)\n"
        )
        sub = self.q("submit", "--", sys.executable, "-c", code)
        self.assertEqual(sub.returncode, 0, sub.stderr)
        tid = sub.stdout.strip()
        time.sleep(1.5)
        top_out = self.q("top", "--once")
        self.assertEqual(top_out.returncode, 0, top_out.stderr)
        self.assertIn(tid[:8], top_out.stdout)

        self.assertEqual(self.q("wait", tid, "--timeout", "30s").returncode, 0)
        row = json.loads(self.q("status", tid, "--json").stdout)[0]
        self.assertTrue(row["measured"], row)
        self.assertGreaterEqual(row["mem_peak"], 25 * MIB, row)
        self.assertGreater(row["avg_cores"], 0.1, row)

        # History learned from the measured direct run!
        hist_path = os.path.join(self.state, "history.jsonl")
        self.assertTrue(os.path.isfile(hist_path))
        with open(hist_path) as f:
            entries = [json.loads(line) for line in f if line.strip()]
        self.assertTrue(any(e["peak_mem"] >= 25 * MIB for e in entries), entries)

    def test_direct_runner_memory_max_watchdog_kills_oversized_build(self):
        self.assertEqual(self.q("daemon", "start").returncode, 0)
        # Lane `tiny` has MemoryMax = 48M; allocate 100 MiB and hold for 8s.
        code = (
            "import time\n"
            "buf = bytearray(100 * 1024 * 1024)\n"
            "for i in range(0, len(buf), 4096): buf[i] = 1\n"
            "time.sleep(8)\n"
        )
        res = self.q("run", "--lane", "tiny", "--", sys.executable, "-c", code)
        self.assertNotEqual(res.returncode, 0)
        rows = json.loads(self.q("list", "--all", "--json").stdout)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["oom"], rows[0])
        self.assertIn("MemoryMax", rows[0].get("error") or "", rows[0])

    def test_direct_runner_sigstop_freeze_and_sigcont_thaw(self):
        self.assertEqual(self.q("daemon", "start").returncode, 0)
        flag = os.path.join(self.tmp.name, "tick.txt")
        code = (
            "import sys, time\n"
            "p = sys.argv[1]\n"
            "for i in range(30):\n"
            "    with open(p, 'w') as f: f.write(str(i))\n"
            "    time.sleep(0.1)\n"
        )
        sub = self.q("submit", "--", sys.executable, "-c", code, flag)
        self.assertEqual(sub.returncode, 0, sub.stderr)
        tid = sub.stdout.strip()
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(flag):
            time.sleep(0.05)
        rec = common.read_json(os.path.join(self.state, "tickets", tid, "ticket.json"))
        t = types.SimpleNamespace(id=tid, pid=rec["pid"], pid_start=rec["pid_start"])
        # Stop the daemon before manually freezing `t` so the daemon's 1 s `shed_memory` tick
        # (which sees abundant free RAM) doesn't race to auto-thaw the build mid-assertion.
        self.assertEqual(self.q("daemon", "stop").returncode, 0)
        runner = runners.DirectRunner()
        runner.freeze(t, True)
        deadline = time.time() + 5
        own = took = False
        while time.time() < deadline:
            own, took, _ = runner.freeze_state(t)
            if own and took:
                break
            time.sleep(0.05)
        self.assertTrue(own)
        self.assertTrue(took)
        snap1 = read_text(flag)
        time.sleep(0.4)
        snap2 = read_text(flag)
        self.assertEqual(snap1, snap2, "process kept writing while SIGSTOP-paused")
        runner.freeze(t, False)
        self.assertEqual(self.q("daemon", "start").returncode, 0)
        self.assertEqual(self.q("wait", tid, "--timeout", "30s").returncode, 0)

    def test_direct_runner_subreaper_tracks_and_cleans_orphaned_env_cleared_grandchild(self):
        self.assertEqual(self.q("daemon", "start").returncode, 0)
        pid_out = os.path.join(self.tmp.name, "orphan.pid")
        # Child spawns a detached, env-cleared grandchild (no BUILDQ_JOB!) and sleeps; cancel must kill it.
        code = (
            "import os, subprocess, sys, time\n"
            "p = subprocess.Popen(['/bin/sleep', '60'], env={}, start_new_session=True)\n"
            "with open(sys.argv[1], 'w') as f: f.write(str(p.pid))\n"
            "time.sleep(60)\n"
        )
        sub = self.q("submit", "--", sys.executable, "-c", code, pid_out)
        self.assertEqual(sub.returncode, 0, sub.stderr)
        tid = sub.stdout.strip()
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(pid_out):
            time.sleep(0.05)
        orphan_pid = int(read_text(pid_out).strip())
        self.assertIsNotNone(machine.proc_stat(orphan_pid))
        # Force-stop via DirectRunner directly to verify tree capture before killing supervisor.
        rec = common.read_json(os.path.join(self.state, "tickets", tid, "ticket.json"))
        t = types.SimpleNamespace(id=tid, pid=rec["pid"], pid_start=rec["pid_start"])
        runners.DirectRunner().stop(t, force=True)
        deadline = time.time() + 5
        while time.time() < deadline and machine.proc_stat(orphan_pid) is not None:
            time.sleep(0.05)
        self.assertIsNone(machine.proc_stat(orphan_pid), "env-cleared detached grandchild leaked")

    def test_direct_runner_normal_exit_fast_and_kills_adopted_detached_grandchild(self):
        # Regression for BOTH: (a) 10s zombie stall when background child exits on SIGTERM, and
        # (b) adopted detached env-cleared grandchild surviving normal exit of the main command.
        self.assertEqual(self.q("daemon", "start").returncode, 0)
        pid_out = os.path.join(self.tmp.name, "detached.pid")
        code = (
            "import subprocess, sys\n"
            "p1 = subprocess.Popen(['/bin/sleep', '60'])\n"
            "p2 = subprocess.Popen(['/bin/sleep', '60'], env={}, start_new_session=True)\n"
            "with open(sys.argv[1], 'w') as f: f.write(f'{p1.pid} {p2.pid}')\n"
        )
        t0 = time.monotonic()
        res = self.q("run", "--", sys.executable, "-c", code, pid_out)
        elapsed = time.monotonic() - t0
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 6.0, f"subreaper zombie wait stalled for {elapsed:.1f}s")
        p1, p2 = (int(x) for x in read_text(pid_out).split())
        self.assertIsNone(machine.proc_stat(p1), "background process-group child leaked")
        if sys.platform != "linux":
            # Only Linux's PR_SET_CHILD_SUBREAPER adopts a grandchild that cleared its environment,
            # left the session and lost its parent; on macOS it belongs to launchd. Don't leave it.
            ident = machine.proc_identity(p2)
            if ident is not None:
                machine.pidfd_signal(p2, ident[0], signal.SIGKILL)
            return
        self.assertIsNone(machine.proc_stat(p2), "adopted env-cleared detached grandchild leaked")

    def test_daemon_single_instance_flock_and_logs_tail_zero(self):
        self.assertEqual(self.q("daemon", "start").returncode, 0)
        # Launching a second buildqd against the same state_dir MUST fail immediately on flock.
        dup = subprocess.run(
            [sys.executable, BUILDQD, "--socket", os.path.join(self.tmp.name, "other.sock"),
             "--state-dir", self.state, "--config", self.cfg],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(dup.returncode, 0)
        self.assertIn("buildqd.lock", dup.stderr)
        # `--tail 0` must print zero lines, not the entire log.
        zero = self.q("daemon", "logs", "--tail", "0")
        self.assertEqual(zero.returncode, 0, zero.stderr)
        self.assertEqual(zero.stdout, "")


class InstallScriptTests(unittest.TestCase):
    INSTALL_SH = os.path.join(ROOT, "install.sh")

    def _stub_bin(self, tmpdir: str, stubs: dict[str, str], copy_host: tuple[str, ...] = ()) -> str:
        bindir = os.path.join(tmpdir, "bin")
        os.makedirs(bindir, exist_ok=True)
        for name in copy_host:
            real = shutil.which(name)
            if real:
                os.symlink(real, os.path.join(bindir, name))
        for name, body in stubs.items():
            p = os.path.join(bindir, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)
        return bindir

    def test_help_and_check_succeed_under_posix_sh(self):
        res_h = subprocess.run(["/bin/sh", self.INSTALL_SH, "--help"], capture_output=True, text=True, timeout=10)
        self.assertEqual(res_h.returncode, 0, res_h.stderr)
        self.assertIn("--check", res_h.stdout)
        self.assertIn("--install-deps", res_h.stdout)

        res_c = subprocess.run(["/bin/sh", self.INSTALL_SH, "--check"], capture_output=True, text=True, timeout=10)
        self.assertEqual(res_c.returncode, 0, res_c.stdout + res_c.stderr)
        self.assertIn("detected ", res_c.stdout)
        self.assertIn("all requirements met", res_c.stdout)

    def test_rejects_non_linux_os_with_friendly_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = self._stub_bin(tmp, {"uname": "#!/bin/sh\necho FreeBSD\n"})
            res = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--check"],
                env={"PATH": f"{bindir}:{os.environ.get('PATH', '')}", "HOME": tmp},
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("only runs on Linux", res.stdout)
            self.assertIn("FreeBSD", res.stdout)

    def test_accepts_macos_with_the_direct_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = self._stub_bin(tmp, {"uname": "#!/bin/sh\necho Darwin\n"})
            res = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--check"],
                env={"PATH": f"{bindir}:{os.environ.get('PATH', '')}", "HOME": tmp},
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotIn("only runs on Linux", res.stdout)
            self.assertIn("detected macOS", res.stdout)
            self.assertIn("direct runner", res.stdout)

    @unittest.skipUnless(sys.platform == "linux", "simulates a Linux distro's package manager and util-linux flock")
    def test_detects_missing_deps_and_prints_pkg_manager_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Isolated PATH with no python3, no flock, plus fake apk + sudo + basic POSIX tools.
            bindir = self._stub_bin(
                tmp,
                {
                    "apk": "#!/bin/sh\nexit 0\n",
                    "sudo": "#!/bin/sh\necho SHOULD_NOT_RUN_NONINTERACTIVE\nexit 99\n",
                },
                copy_host=("uname", "grep", "id", "install", "mktemp", "awk", "sed", "find"),
            )
            res = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--check"],
                env={"PATH": bindir, "HOME": tmp},
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("missing required prerequisites", res.stdout)
            self.assertIn("Python 3.11+", res.stdout)
            self.assertIn("flock", res.stdout)
            self.assertIn("apk add python3 util-linux-misc", res.stdout)
            self.assertNotIn("SHOULD_NOT_RUN_NONINTERACTIVE", res.stdout)

    @unittest.skipUnless(sys.platform == "linux", "simulates a Linux distro's package manager and util-linux flock")
    def test_install_deps_runs_detected_pkg_manager_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "installed.log")
            real_py = sys.executable
            real_flock = shutil.which("flock")
            self.assertIsNotNone(real_flock)
            bindir = self._stub_bin(
                tmp,
                {
                    "sudo": (
                        f"#!/bin/sh\n"
                        f"printf '%s\\n' \"$*\" >> '{log}'\n"
                        f"ln -sfn '{real_py}' '{tmp}/bin/python3'\n"
                        f"ln -sfn '{real_flock}' '{tmp}/bin/flock'\n"
                        f"exit 0\n"
                    ),
                    "apt-get": "#!/bin/sh\nexit 0\n",
                },
                copy_host=("uname", "grep", "id", "install", "mktemp", "awk", "sed", "find",
                           "dirname", "basename", "wc", "cp", "rm", "mv", "ln", "mkdir", "cat", "tail", "readlink", "realpath"),
            )
            prefix = os.path.join(tmp, "prefix")
            res = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--install-deps", "--no-start"],
                env={
                    "PATH": bindir,
                    "HOME": tmp,
                    "PREFIX": prefix,
                    "XDG_CONFIG_HOME": os.path.join(tmp, "cfg"),
                    "XDG_DATA_HOME": os.path.join(tmp, "data"),
                    "XDG_STATE_HOME": os.path.join(tmp, "state"),
                },
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("prerequisites installed", res.stdout)
            self.assertTrue(os.path.isfile(log))
            logged = read_text(log)
            self.assertIn("apt-get update", logged)
            self.assertIn("apt-get install -y python3 util-linux", logged)
            self.assertTrue(os.path.isfile(os.path.join(prefix, "bin", "buildq")))

    def test_auto_discovers_python311_when_python3_is_too_old(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_py = sys.executable
            bindir = self._stub_bin(
                tmp,
                {
                    "python3": "#!/bin/sh\nif [ \"$1\" = -c ]; then echo 3.10.12; exit 0; fi\nexit 1\n",
                    "python3.11": f"#!/bin/sh\nexec '{real_py}' \"$@\"\n",
                },
                copy_host=("uname", "grep", "id", "flock", "install", "mktemp", "awk", "sed", "find",
                           "dirname", "basename", "wc"),
            )
            res = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--check"],
                env={"PATH": bindir, "HOME": tmp},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("all requirements met", res.stdout)

    def test_rejects_unknown_and_conflicting_options(self):
        res1 = subprocess.run(["/bin/sh", self.INSTALL_SH, "--bogus"], capture_output=True, text=True, timeout=10)
        self.assertEqual(res1.returncode, 2)
        res2 = subprocess.run(["/bin/sh", self.INSTALL_SH, "--uninstall", "--shims"], capture_output=True, text=True, timeout=10)
        self.assertEqual(res2.returncode, 2)
        res3 = subprocess.run(["/bin/sh", self.INSTALL_SH, "--check", "--install-deps"], capture_output=True, text=True, timeout=10)
        self.assertEqual(res3.returncode, 2)
        res4 = subprocess.run(["/bin/sh", self.INSTALL_SH, "--check", "--shims"], capture_output=True, text=True, timeout=10)
        self.assertEqual(res4.returncode, 2)

    def test_broken_config_aborts_before_publishing_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = os.path.join(tmp, "prefix")
            cfg_dir = os.path.join(tmp, "cfg", "buildq")
            os.makedirs(cfg_dir)
            with open(os.path.join(cfg_dir, "config.toml"), "w") as f:
                f.write("not_valid_toml = [[\n")
            bindir = self._stub_bin(
                tmp,
                {"python3": f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n"},
                copy_host=("uname", "grep", "id", "flock", "install", "mktemp", "awk", "sed", "find",
                           "dirname", "basename", "wc", "cp", "rm", "mv", "ln", "mkdir", "cat", "tail", "readlink", "realpath", "sleep", "date"),
            )
            res = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--no-start"],
                env={
                    "PATH": bindir,
                    "HOME": tmp,
                    "PREFIX": prefix,
                    "XDG_CONFIG_HOME": os.path.join(tmp, "cfg"),
                    "XDG_DATA_HOME": os.path.join(tmp, "data"),
                    "XDG_STATE_HOME": os.path.join(tmp, "state"),
                },
                capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("doesn't load", res.stdout)
            self.assertFalse(os.path.exists(os.path.join(prefix, "lib", "buildq", "current")))
            self.assertFalse(os.path.exists(os.path.join(prefix, "bin", "buildq")))

    def test_relative_rustc_guard_and_uninstall_checks_running_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = os.path.join(tmp, "prefix")
            work_parent = os.path.join(tmp, "projects")
            work = os.path.join(work_parent, "myrepo")
            os.makedirs(work)
            bindir = self._stub_bin(
                tmp,
                {"python3": f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n"},
                copy_host=("uname", "grep", "id", "flock", "install", "mktemp", "awk", "sed", "find",
                           "dirname", "basename", "wc", "cp", "rm", "mv", "ln", "mkdir", "cat", "tail", "readlink", "realpath", "sleep", "date"),
            )
            env = {
                "PATH": bindir,
                "HOME": tmp,
                "PREFIX": prefix,
                "XDG_CONFIG_HOME": os.path.join(tmp, "cfg"),
                "XDG_DATA_HOME": os.path.join(tmp, "data"),
                "XDG_STATE_HOME": os.path.join(tmp, "state"),
            }
            # Install using a relative `--rustc-guard=myrepo` path from `work_parent`.
            inst = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--no-start", "--rustc-guard=myrepo"],
                cwd=work_parent, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
            guard_list = read_text(os.path.join(tmp, "cfg", "buildq", "guard-configs")).strip()
            self.assertTrue(os.path.isabs(guard_list), guard_list)
            guard_cfg = os.path.join(work, ".cargo", "config.toml")
            self.assertIn("buildq-rustc-guard", read_text(guard_cfg))

            # Uninstall from a DIFFERENT directory (`tmp`) must clean up the guard config quickly
            # (within the ~2-3 s bounded respawn check, never stalling 40+ s on socket retries).
            t0 = time.monotonic()
            uninst = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--uninstall"],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=15,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(uninst.returncode, 0, uninst.stdout + uninst.stderr)
            self.assertLess(elapsed, 8.0, f"clean uninstall took too long ({elapsed:.1f}s)")
            self.assertNotIn("buildq-rustc-guard", read_text(guard_cfg))

            # If an init supervisor respawns buildqd 0.3 s after `daemon stop` (even when `stop`
            # saw "not running" between launches), `--uninstall` MUST catch buildqd.lock and refuse.
            import fcntl
            os.makedirs(os.path.join(prefix, "bin"), exist_ok=True)
            fake_bq = os.path.join(prefix, "bin", "buildq")
            with open(fake_bq, "w") as f:
                f.write("#!/bin/sh\n[ \"$1\" = daemon ] && [ \"$2\" = stop ] && { echo 'buildqd is not running'; exit 0; }\nexit 3\n")
            os.chmod(fake_bq, 0o755)
            state_bq = os.path.join(tmp, "state", "buildq")
            os.makedirs(state_bq, exist_ok=True)
            lock_path = os.path.join(state_bq, "buildqd.lock")
            respawner = subprocess.Popen(
                [sys.executable, "-c",
                 "import fcntl, sys, time; time.sleep(0.3); "
                 "f = open(sys.argv[1], 'w'); fcntl.flock(f.fileno(), fcntl.LOCK_EX); time.sleep(5)",
                 lock_path],
            )
            try:
                refused = subprocess.run(
                    ["/bin/sh", self.INSTALL_SH, "--uninstall"],
                    cwd=tmp, env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("buildqd.lock", refused.stdout)
                self.assertTrue(os.path.exists(fake_bq))
            finally:
                respawner.kill()
                respawner.wait()

            # If buildqd is already starting/unresponsive (socket dead, buildqd.lock held),
            # `--uninstall` MUST immediately refuse to delete binaries.
            lock_f = open(lock_path, "w")
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                refused_lock = subprocess.run(
                    ["/bin/sh", self.INSTALL_SH, "--uninstall"],
                    cwd=tmp, env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(refused_lock.returncode, 0)
                self.assertIn("buildqd.lock", refused_lock.stdout)
                self.assertTrue(os.path.exists(fake_bq))
            finally:
                lock_f.close()

    def test_systemd_unit_quotes_prefix_with_spaces_and_ampersand_without_doubling_dollar(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = self._stub_bin(
                tmp,
                {
                    "python3": f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n",
                    "systemctl": "#!/bin/sh\nexit 0\n",
                },
                copy_host=("uname", "grep", "id", "flock", "install", "mktemp", "awk", "sed", "find",
                           "dirname", "basename", "wc", "cp", "rm", "mv", "ln", "mkdir", "cat", "tail", "readlink", "realpath", "sleep", "date"),
            )
            # 1) Spaces and & are safely quoted without sed expansion.
            prefix1 = os.path.join(os.path.realpath(tmp), "my tools & builds")  # (macOS: /var is /private/var)
            res1 = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--no-start"],
                env={
                    "PATH": bindir,
                    "HOME": tmp,
                    "PREFIX": prefix1,
                    "XDG_CONFIG_HOME": os.path.join(tmp, "cfg1"),
                    "XDG_DATA_HOME": os.path.join(tmp, "data1"),
                    "XDG_STATE_HOME": os.path.join(tmp, "state1"),
                },
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)
            unit1 = read_text(os.path.join(tmp, "cfg1", "systemd", "user", "buildq.service"))
            self.assertIn(f'ExecStart="{prefix1}/bin/buildqd"', unit1)

            # 2) Literal `$` in executable path is NOT doubled (systemd does not expand $ in argv[0]).
            prefix2 = os.path.join(os.path.realpath(tmp), "build$q")
            res2 = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--no-start"],
                env={
                    "PATH": bindir,
                    "HOME": tmp,
                    "PREFIX": prefix2,
                    "XDG_CONFIG_HOME": os.path.join(tmp, "cfg2"),
                    "XDG_DATA_HOME": os.path.join(tmp, "data2"),
                    "XDG_STATE_HOME": os.path.join(tmp, "state2"),
                },
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
            unit2 = read_text(os.path.join(tmp, "cfg2", "systemd", "user", "buildq.service"))
            self.assertIn(f"ExecStart={prefix2}/bin/buildqd", unit2)
            self.assertNotIn("$$", unit2)

    def test_python_pkg_selection_for_ubuntu_2204_and_rhel9_without_python3(self):
        # Verify python_pkg_for picks versioned Python 3.11+ even when no python3 exists yet.
        script = (
            f"eval \"$(sed -n '/^python_pkg_for()/,/^}}/p' '{self.INSTALL_SH}')\"\n"
            "PATH=/nonexistent\n"
            "distro_id=ubuntu distro_version=22.04 distro_codename=jammy\n"
            "p1=$(python_pkg_for apt-get)\n"
            "[ \"$p1\" = python3.11 ] || { echo \"ubuntu22=$p1\" >&2; exit 11; }\n"
            "distro_id=rhel distro_version=9.4 distro_codename=''\n"
            "p2=$(python_pkg_for dnf)\n"
            "[ \"$p2\" = python3.11 ] || { echo \"rhel9=$p2\" >&2; exit 12; }\n"
            "distro_id=opensuse-leap distro_version=15.6 distro_codename=''\n"
            "p3=$(python_pkg_for zypper)\n"
            "[ \"$p3\" = python311 ] || { echo \"leap15=$p3\" >&2; exit 13; }\n"
            "distro_id=fedora distro_version=42 distro_codename=''\n"
            "p4=$(python_pkg_for dnf)\n"
            "[ \"$p4\" = python3 ] || { echo \"fedora=$p4\" >&2; exit 14; }\n"
            "distro_id=ubuntu distro_version=24.04 distro_codename=noble\n"
            "p5=$(python_pkg_for apt-get)\n"
            "[ \"$p5\" = python3 ] || { echo \"ubuntu24=$p5\" >&2; exit 15; }\n"
            "exit 0\n"
        )
        res = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=5)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_strict_posix_shells_when_available(self):
        # Exercise --help and --check under dash or busybox sh whenever installed on the host/CI.
        for shell_cmd in (["dash"], ["busybox", "sh"]):
            if not shutil.which(shell_cmd[0]):
                continue
            res = subprocess.run([*shell_cmd, "-n", self.INSTALL_SH], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"{shell_cmd} -n failed: {res.stderr}")
            chk = subprocess.run([*shell_cmd, self.INSTALL_SH, "--check"], capture_output=True, text=True, timeout=10)
            self.assertEqual(chk.returncode, 0, f"{shell_cmd} --check failed: {chk.stdout}{chk.stderr}")

    def test_full_install_shims_skill_rustc_guard_and_uninstall_under_posix_sh(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = os.path.join(tmp, "prefix")
            work = os.path.join(tmp, "work")
            claude = os.path.join(tmp, ".claude")
            os.makedirs(work)
            os.makedirs(claude)
            # Isolated PATH without systemctl so it exercises the non-systemd branch safely.
            bindir = self._stub_bin(
                tmp,
                {
                    "python3": f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n",
                    "bun": "#!/bin/sh\nexit 0\n",
                },
                copy_host=("uname", "grep", "id", "flock", "install", "mktemp", "awk", "sed", "find",
                           "dirname", "basename", "wc", "cp", "rm", "mv", "ln", "mkdir", "cat", "tail", "readlink", "realpath", "sleep", "date"),
            )
            env = {
                "PATH": bindir,
                "HOME": tmp,
                "PREFIX": prefix,
                "XDG_CONFIG_HOME": os.path.join(tmp, "cfg"),
                "XDG_DATA_HOME": os.path.join(tmp, "data"),
                "XDG_STATE_HOME": os.path.join(tmp, "state"),
                "CLAUDE_CONFIG_DIR": claude,
            }
            inst = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--no-start", "--shims", "--skill", f"--rustc-guard={work}"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
            self.assertTrue(os.path.isfile(os.path.join(prefix, "bin", "buildq")))
            self.assertTrue(os.path.islink(os.path.join(prefix, "bin", "buildqd")))
            self.assertTrue(os.path.islink(os.path.join(tmp, "data", "buildq", "shims", "cargo")))
            self.assertTrue(os.path.islink(os.path.join(tmp, "data", "buildq", "shims", "bun")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "data", "buildq", "shims", "bunx")))
            self.assertTrue(os.path.islink(os.path.join(claude, "skills", "buildq")))
            guard_cfg = os.path.join(work, ".cargo", "config.toml")
            self.assertTrue(os.path.isfile(guard_cfg))
            self.assertIn("buildq-rustc-guard", read_text(guard_cfg))

            uninst = subprocess.run(
                ["/bin/sh", self.INSTALL_SH, "--uninstall"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(uninst.returncode, 0, uninst.stdout + uninst.stderr)
            self.assertFalse(os.path.exists(os.path.join(prefix, "bin", "buildq")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "data", "buildq", "shims")))
            self.assertFalse(os.path.exists(os.path.join(claude, "skills", "buildq")))
            self.assertNotIn("buildq-rustc-guard", read_text(guard_cfg))

    @unittest.skipUnless(sys.platform == "linux", "simulates a Linux distro's package manager and util-linux flock")
    def test_interactive_prompt_decline_and_accept_via_pty(self):
        import pty
        import select
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "sudo.log")
            real_py = sys.executable
            real_flock = shutil.which("flock")
            bindir = self._stub_bin(
                tmp,
                {
                    "sudo": (
                        f"#!/bin/sh\n"
                        f"printf '%s\\n' \"$*\" >> '{log}'\n"
                        f"ln -sfn '{real_py}' '{tmp}/bin/python3'\n"
                        f"ln -sfn '{real_flock}' '{tmp}/bin/flock'\n"
                        f"exit 0\n"
                    ),
                    "apk": "#!/bin/sh\nexit 0\n",
                },
                copy_host=("uname", "grep", "id", "install", "mktemp", "awk", "sed", "find",
                           "dirname", "basename", "wc", "cp", "rm", "mv", "ln", "mkdir", "cat", "tail", "readlink", "realpath"),
            )

            def run_with_tty_reply(reply: bytes, prefix: str) -> tuple[int, str]:
                master, slave = pty.openpty()
                try:
                    p = subprocess.Popen(
                        ["/bin/sh", self.INSTALL_SH, "--no-start"],
                        stdin=slave, stdout=slave, stderr=slave,
                        env={
                            "PATH": bindir,
                            "HOME": tmp,
                            "PREFIX": prefix,
                            "XDG_CONFIG_HOME": os.path.join(tmp, "cfg"),
                            "XDG_DATA_HOME": os.path.join(tmp, "data"),
                            "XDG_STATE_HOME": os.path.join(tmp, "state"),
                        },
                        close_fds=True,
                    )
                    os.close(slave)
                    slave = -1
                    buf = bytearray()
                    sent = False
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        r, _, _ = select.select([master], [], [], 0.2)
                        if r:
                            try:
                                chunk = os.read(master, 4096)
                            except OSError:
                                break
                            if not chunk:
                                break
                            buf.extend(chunk)
                            if not sent and b"[y/N]" in buf:
                                os.write(master, reply)
                                sent = True
                        elif p.poll() is not None:
                            break
                    rc = p.wait(timeout=10)
                    return rc, buf.decode("utf-8", errors="replace")
                finally:
                    os.close(master)
                    if slave >= 0:
                        os.close(slave)

            # 1) Pressing 'n' declines without invoking sudo.
            rc_no, out_no = run_with_tty_reply(b"n\n", os.path.join(tmp, "p-no"))
            self.assertNotEqual(rc_no, 0)
            self.assertIn("[y/N]", out_no)
            self.assertIn("skipped installing dependencies", out_no)
            self.assertFalse(os.path.exists(log))

            # 2) Pressing 'y' runs `sudo apk add python3 util-linux-misc` and completes install.
            rc_yes, out_yes = run_with_tty_reply(b"y\n", os.path.join(tmp, "p-yes"))
            self.assertEqual(rc_yes, 0, out_yes)
            self.assertIn("prerequisites installed", out_yes)
            self.assertIn("apk add python3 util-linux-misc", read_text(log))
            self.assertTrue(os.path.isfile(os.path.join(tmp, "p-yes", "bin", "buildq")))


if __name__ == "__main__":
    unittest.main()
