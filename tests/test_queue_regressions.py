"""Cross-check the scheduler, ticket files, client and historical estimates."""
import os
from pathlib import Path
import sys
from unittest import mock

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import DaemonCase, GIB, SOURCE  # noqa: E402
from buildq import client, commands, common, history, machine, runners, tools  # noqa: E402


class Verdicts(DaemonCase):
    def test_failure_supersedes_previous_pass_even_after_restart(self):
        args = ("cargo", "test")
        cwd = self.workdir()
        first = self.submit(args, cwd=cwd, source=SOURCE)
        self.finish(first)
        self.settle()
        self.now += 40
        self.assertIs(self.submit(args, cwd=cwd, source=SOURCE), first)
        second = self.submit(args, cwd=cwd, source=SOURCE, again=True)
        self.finish(second, 1)
        self.settle()
        self.now += 40
        self.daemon.load_tickets(self.now)
        retry = self.submit(args, cwd=cwd, source=SOURCE)
        self.assertEqual(retry.state, "running")
        self.finish(retry)
        self.settle()
        self.now += 40
        self.assertIs(self.submit(args, cwd=cwd, source=SOURCE), retry)

    def test_overlapping_runs_use_launch_order_for_reuse(self):
        for newer_exit in (1, 0):
            with self.subTest(newer_exit=newer_exit):
                opts = dict(argv=("cargo", "test"), cwd=self.workdir(), slots=2, source=SOURCE)
                older = self.submit(**opts)
                self.now += 1
                newer = self.submit(again=True, **opts)
                self.assertEqual(self.states(older, newer), ["running", "running"])
                self.assertLess(older.started, newer.started)
                self.finish(newer, newer_exit, after=5)
                self.finish(older, 1 - newer_exit, after=10)
                self.settle()
                self.now += 20
                self.assertLess(newer.ended, older.ended)
                result = self.submit(**opts)
                if newer_exit:
                    self.assertEqual(result.state, "running")
                    self.finish(result)
                    self.settle()
                    self.now += 40
                else:
                    self.assertIs(result, newer)

    def test_a_rerun_that_never_started_does_not_discard_a_pass(self):
        opts = dict(cwd=self.workdir(), source=SOURCE, reuse=True)
        first = self.submit(**opts)
        self.finish(first)
        self.settle()
        self.now += 40
        with mock.patch.object(tools, "rewrite_argv_for", side_effect=ValueError("invalid")):
            failed = self.submit(again=True, **opts)
        self.assertIsNone(failed.ran_in)
        self.assertFalse(self.daemon.source_checks)
        self.daemon.paused = {"reason": "test"}
        skipped = self.submit(again=True, **opts)
        self.daemon.cancel(skipped, self.now + 1)
        self.daemon.paused = None
        self.now += 2
        self.assertIs(self.submit(**opts), first)

    def test_a_rejected_service_does_not_discard_a_pass(self):
        opts = dict(cwd=self.workdir(), source=SOURCE, reuse=True)
        first = self.submit(**opts)
        self.finish(first)
        self.settle()
        self.now += 40
        rejected = self.submit(again=True, **opts)
        self.runner.running.discard(rejected.id)
        rejected.state = "starting"
        rejected.launcher = mock.Mock()
        rejected.launcher.poll.return_value = 1
        self.daemon.check_starting(rejected, self.now + 1)
        self.assertEqual(rejected.state, "failed")
        self.assertIsNone(rejected.ran_in)
        self.now += 2
        self.assertIs(self.submit(**opts), first)

    def test_requests_must_agree_on_copies_and_restart_permission(self):
        for options in ({"slots": 2}, {"restartable": True}):
            for left, right in ((options, {}), ({}, options)):
                cwd = self.workdir()
                first = self.submit(cwd=cwd, source=SOURCE, **left)
                other = self.submit(cwd=cwd, source=SOURCE, **right)
                self.assertNotEqual(first.id, other.id)
                self.assertIs(self.submit(cwd=cwd, source=SOURCE, **left), first)
                self.settle()

    def test_explicit_reuse_can_follow_a_pool_that_changed_size(self):
        for before, after in ((2, 3), (3, 2)):
            opts = dict(cwd=self.workdir(), source=SOURCE, restartable=True, reuse=True)
            first = self.submit(slots=before, **opts)
            self.assertIs(self.submit(slots=after, **opts), first)
            self.assertEqual(first.slots, before)  # an existing job keeps its original options
            self.finish(first)
            self.settle()
            self.now += 40
            self.assertIs(self.submit(slots=after, **opts), first)
            self.assertIsNot(self.submit(slots=1, **opts), first)
            self.settle()

    def test_ordinary_requests_still_require_the_same_copy_count(self):
        opts = dict(cwd=self.workdir(), source=SOURCE)
        first = self.submit(slots=3, **opts)
        self.assertIsNot(self.submit(slots=2, **opts), first)
        self.settle()

    def test_a_different_pool_size_can_supersede_a_pass_only_on_failure(self):
        opts = dict(argv=("cargo", "test"), cwd=self.workdir(), source=SOURCE)
        first = self.submit(slots=2, **opts)
        self.finish(first)
        self.settle()
        self.now += 40
        other = self.submit(slots=3, **opts)
        self.assertIsNot(other, first)
        self.finish(other)
        self.settle()
        self.now += 40
        self.assertIs(self.submit(slots=2, **opts), first)
        self.finish(self.submit(slots=3, again=True, **opts), 1)
        self.settle()
        self.now += 40
        self.assertEqual(self.submit(slots=2, **opts).state, "running")

    def test_an_interrupted_attempt_does_not_end_the_follow(self):
        d = self.daemon
        t = self.submit()
        with mock.patch.object(d, "stop") as stop:
            stop.side_effect = lambda *a, **kw: self.assertTrue(
                common.read_json(os.path.join(t.dir, "ticket.json"))["requeue_pending"])
            d.shed(t, self.now + 10)
        common.write_json(os.path.join(t.dir, "result.json"), {"exit": 137})
        for connected in (True, False):
            self.assertIsNone(client.files_final(t.dir, connected=connected))
        self.runner.running.discard(t.id)
        d.check(self.now + 11)
        self.assertEqual(t.state, "queued")
        d.schedule(self.now + 12)
        self.finish(t, after=18)
        self.assertEqual(client.files_final(t.dir, connected=True)["state"], "succeeded")

    def test_only_disconnected_clients_need_the_attempt_fallback(self):
        t = self.submit()
        common.write_json(os.path.join(t.dir, "result.json"), {"exit": 137})
        self.assertIsNone(client.files_final(t.dir, connected=True))
        self.assertEqual(client.files_final(t.dir)["exit"], 137)
        self.finish(t, 1)
        self.assertEqual(client.files_final(t.dir, connected=True)["exit"], 1)

    def test_a_broken_rewrite_does_not_block_the_next_build(self):
        with mock.patch.object(tools, "rewrite_argv_for", side_effect=ValueError("bad tool option")):
            failed = self.submit()
        self.assertEqual(failed.state, "failed")
        self.assertIn("bad tool option", failed.error)
        self.assertEqual(self.submit().state, "running")


class Outputs(DaemonCase):
    @mock.patch.object(tools, "_cargo_config_target", return_value=None)
    def test_plain_manifest_and_explicit_target_share_a_lock(self, _config):
        cwd = self.workdir()
        Path(cwd, "Cargo.toml").touch()
        Path(cwd, "Cargo.lock").touch()
        plain = self.submit(cwd=cwd)
        explicit = self.submit(("cargo", "build", "--manifest-path", "Cargo.toml"), cwd=cwd)
        alias = self.submit(("cargo", "test", "--target-dir", "./target"), cwd=cwd)
        other = self.submit(("cargo", "build", "--target-dir=other"), cwd=cwd)
        self.assertEqual(self.states(plain, explicit, alias, other), ["running", "queued", "queued", "running"])
        self.assertEqual((explicit.reason_cat, alias.reason_cat), ("workspace", "workspace"))

    @mock.patch.object(tools, "_cargo_config_target", return_value=None)
    def test_workspace_members_share_output_before_the_first_lockfile(self, _config):
        root = Path(self.workdir())
        outside = Path(self.workdir())
        relative = os.path.relpath(outside, root)
        (root / "Cargo.toml").write_text(f'[workspace]\nmembers=["member", "{relative}"]\nexclude=["excluded"]\n')
        for name in ("member", "excluded", "child"):
            (root / name).mkdir()
            (root / name / "Cargo.toml").write_text(f'[package]\nname="{name}"\n')
        (root / "child/Cargo.toml").write_text("[workspace]\n")
        (root / "target/debug").mkdir(parents=True)
        base = self.submit(cwd=str(root))
        member = self.submit(cwd=str(root / "member"))
        self.assertEqual(base.workspace, "target:" + str(root.resolve() / "target"))
        self.assertEqual(member.workspace, base.workspace)
        self.assertEqual(member.reason_cat, "workspace")
        self.assertFalse(member.cold)
        explicit = self.submit(("cargo", "build", "--target-dir", "local"), cwd=str(root / "member"))
        self.assertEqual(explicit.workspace, "target:" + str(root.resolve() / "member/local"))
        pointer = os.path.relpath(root, outside)
        (outside / "Cargo.toml").write_text(f'[package]\nworkspace="{pointer}"\n')
        for package in (root / "member", outside):
            with self.subTest(stale_lock=package):
                (package / "Cargo.lock").touch()
                self.assertEqual(commands.workspace_of(str(package), {}, ["cargo", "build"]), base.workspace)
                self.assertFalse(commands.is_cold(["cargo", "build"], str(package), {}))
        (root / "Cargo.lock").touch()
        for name in ("excluded", "child"):
            direct = ["cargo", "build", "--manifest-path", name + "/Cargo.toml"]
            wrapped = ["uv", "run", "--no-sync", "--", *direct]
            expected = str(root.resolve() / name / "target")
            with self.subTest(name=name), mock.patch.dict(os.environ, {"HOME": self.tmp.name}):
                self.assertEqual(commands.workspace_of(str(root), {}, direct), "target:" + expected)
                self.assertEqual(commands.workspace_of(str(root), {}, wrapped), "target:" + expected)
                self.assertIn(expected, commands.write_dirs_of(str(root), {}, wrapped))
                self.assertTrue(commands.is_cold(wrapped, str(root), {}))
                (root / name / "target/debug").mkdir(parents=True)
                self.assertFalse(commands.is_cold(wrapped, str(root), {}))

        with self.subTest(manifest="TOML 1.1 inline table"):
            # Cargo accepts this trailing comma, older tomllib versions don't.
            (root / "Cargo.toml").write_text(
                '[workspace]\nmembers=["member"]\n[workspace.dependencies]\nserde = { version = "1", }\n')
            self.assertEqual(commands.workspace_of(str(root / "member"), {}, ["cargo", "build"]), base.workspace)

    def test_uv_uses_only_the_arguments_of_a_known_cargo_executable(self):
        cwd = self.workdir()
        env = {"CARGO_TARGET_DIR": "outer"}
        inner = ["cargo", "build", "--target-dir", "inner"]
        for prefix, folder in ((["uv", "run", "--no-sync"], "inner"),
                               (["uv", "run", "-m"], "outer"),
                               (["uv", "run", "--unknown"], "outer")):
            with self.subTest(prefix=prefix):
                self.assertEqual(commands.workspace_of(cwd, env, prefix + inner),
                                 "target:" + str(Path(cwd).resolve() / folder))

        for redirect in ("UV_WORKING_DIR=sub", "UV_PROJECT=sub", "UV_ENV_FILE=build.env"):
            with self.subTest(redirect=redirect):
                wrapped = ["env", redirect, "uv", "run", "--no-sync", *inner]
                self.assertEqual(commands.workspace_of(cwd, env, wrapped),
                                 "target:" + str(Path(cwd).resolve() / "outer"))
                self.assertFalse(commands.is_cold(wrapped, cwd, env))

    def test_defaults_and_config_resolve_relative_paths_before_planning(self):
        target = Path(self.tmp.name, "shared")
        (target / "debug").mkdir(parents=True)
        root = Path(self.workdir())
        (root / ".cargo").mkdir()
        (root / ".cargo/config.toml").write_text('[build]\ntarget-dir = "../../shared"\n')
        (root / "src").mkdir()
        first = self.submit(cwd=str(root / "src"))
        second = self.submit(env={"CARGO_BUILD_TARGET_DIR": str(target)})
        self.daemon.cfg.env["CARGO_TARGET_DIR"] = str(target)
        third = self.submit()
        for t in (first, second, third):
            self.assertFalse(t.cold)
            self.assertEqual(t.workspace, "target:" + str(target.resolve()))
        self.assertEqual(self.states(first, second, third), ["running", "queued", "queued"])
        argv = ("cargo", "build", "--config", 'build.target-dir="private"')
        self.assertEqual(self.submit(argv).workspace, first.workspace)
        del self.daemon.cfg.env["CARGO_TARGET_DIR"]
        override = self.submit(argv, env={"CARGO_BUILD_TARGET_DIR": str(target)})
        self.assertEqual(override.workspace, "target:" + os.path.realpath(os.path.join(override.cwd, "private")))
        self.assertEqual(override.state, "running")

    def test_explicit_config_file_uses_its_parent_directory_like_cargo(self):
        cwd = self.workdir()
        Path(cwd, "extra.toml").write_text('[build]\ntarget-dir="out"\n')
        t = self.submit(("cargo", "build", "--config", "extra.toml"), cwd=cwd)
        self.assertEqual(t.workspace, "target:" + os.path.realpath(os.path.join(cwd, "..", "out")))

        Path(cwd, "sub").mkdir()
        cmd = ["cargo", "build", "--config"]
        self.assertEqual(commands.workspace_of(cwd, {}, cmd + ["./extra.toml"]), t.workspace)
        self.assertEqual(commands.workspace_of(cwd, {}, cmd + ["sub/../extra.toml"]),
                         "target:" + os.path.realpath(os.path.join(cwd, "sub", "out")))

    def test_global_cargo_config_does_not_lock_unrelated_scripts(self):
        home, cwd = self.workdir(), self.workdir()
        Path(home, "config.toml").write_text('[build]\ntarget-dir="shared"\n')
        # Ignore any real Cargo config above the temporary home.
        config = os.path.join(home, "config.toml")
        self.enterContext(mock.patch.object(os.path, "isfile", side_effect=lambda path: path == config))
        env = {"CARGO_HOME": home, "HOME": self.tmp.name}
        Path(self.tmp.name, "Cargo.toml").touch()
        first = commands.workspace_of(cwd, env, ["cargo", "build"])
        self.assertEqual(first, "target:" + str(Path(home).resolve().parent / "shared"))
        self.assertTrue(commands.workspace_of(cwd, env, ["make"]).startswith("tree:"))
        Path(cwd, "Cargo.toml").touch()
        self.assertEqual(commands.workspace_of(cwd, env, ["make"]), first)

    def test_non_cargo_commands_ignore_an_unrelated_inherited_lock(self):
        cwd = self.workdir()
        env = {"CARGO_TARGET_DIR": self.workdir()}
        for argv in (["go", "test"], ["ruff", "check"], ["uv", "run", "pytest"], ["python3", "-m", "pytest"],
                     ["python3", "-m", "unittest"], ["uv", "run", "ruff", "check"], ["clang-18", "a.c"],
                     ["basedpyright"], ["buildah", "build"], ["docker", "build"], ["tsc", "--noEmit"],
                     ["npx", "--yes", "jest", "--watch=false"], ["pnpx", "eslint", "."],
                     ["bunx", "vitest", "run"], ["pnpm", "exec", "tsc", "--noEmit"]):
            with self.subTest(argv=argv), mock.patch.dict(os.environ, {"HOME": self.tmp.name}):
                self.assertTrue(commands.workspace_of(cwd, env, argv).startswith("tree:"))
                self.assertNotIn(os.path.realpath(env["CARGO_TARGET_DIR"]), commands.write_dirs_of(cwd, env, argv))
                with mock.patch.object(commands, "existing_parent", wraps=commands.existing_parent) as parent:
                    self.assertEqual(commands.disk_paths_of(cwd, env, argv), [cwd])
                    parent.assert_called_once_with(cwd)
        self.assertTrue(commands.workspace_of(cwd, env, ["bash", "build.sh"]).startswith("target:"))
        self.assertTrue(commands.workspace_of(cwd, env, ["pnpm", "run", "test"]).startswith("target:"))

    def test_disk_floor_applies_to_explicit_output_and_selected_copy(self):
        target = os.path.realpath(self.workdir())
        copy = target + "-2"
        os.mkdir(copy)
        self.daemon.cfg.disk_floor = 2 * GIB
        self.submit(env={"CARGO_TARGET_DIR": target})
        with mock.patch.object(machine, "fs_device", side_effect=lambda path: int(path == copy)), \
             mock.patch.object(machine, "disk_space", side_effect=lambda path: (GIB if path == copy else 50 * GIB, 100 * GIB)):
            slotted = self.submit(("bash", "check.sh"), env={"CARGO_TARGET_DIR": target}, slots=2)
            self.assertEqual((slotted.slot, slotted.reason_cat), (2, "disk"))
            real_stat = os.stat

            def stat(path, **kwargs):
                actual = real_stat(path, **kwargs)
                if path == copy:
                    return mock.Mock(st_dev=99999, st_mode=actual.st_mode)
                return actual
            with mock.patch.object(os, "stat", side_effect=stat):
                explicit = self.submit(("cargo", "build", "--target-dir", copy))
            self.assertEqual(explicit.reason_cat, "disk")


class Planning(DaemonCase):
    def test_kill_survives_a_higher_peak_many_successes_and_compaction(self):
        cfg = self.daemon.cfg
        cfg.mem_percentile = 80
        path = os.path.join(self.tmp.name, "runs.jsonl")
        h = history.History(path)
        now = int(self.now // 86400) * 86400 + 300
        for i in range(h.KEEP + 12):
            h.add(dict(t=now + i, key="k", peak_cores=4, peak_mem=(20 if not i else 19 if i == 1 else 4) * GIB,
                       oom=i == 1, exit=137 if i == 1 else 0))
        h.compact()
        for records in (h, history.History(path)):
            args = ("k", cfg.lanes["heavy"], cfg, 32, True, False)
            protected = records.estimate(*args, now + 300)
            self.assertEqual(protected.mem, 26 * GIB)
            self.assertIn("kill", protected.source)
            self.assertLess(records.estimate(*args, now + cfg.history_days * 86400 + 2).mem, 10 * GIB)

    def test_waits_keep_short_intervals_and_the_last_interval_before_cancel(self):
        cwd = self.workdir()
        self.submit(cwd=cwd)
        queued = self.submit(cwd=cwd)
        for i in range(1, 21):
            self.daemon.schedule(self.now + i * 0.025)
        self.daemon.cancel(queued, self.now + 2)
        self.assertAlmostEqual(queued.wait_total, 2)
        self.assertAlmostEqual(sum(queued.waited_by.values()), 2)
        self.assertEqual(queued.wait_seconds(), {"workspace": 2.0})

    def test_grant_average_includes_the_first_interval_and_skips_a_gap(self):
        t = self.submit()
        t.measured, t.mem_peak = True, GIB
        self.daemon.check(self.now + 1.2)
        self.finish(t, after=2.5, cpu_s=17.5)
        self.assertEqual(self.daemon.history.by_key[t.key][-1]["granted"], 8)
        t.grant_area = 10
        self.assertEqual(t.average_grant(2.5), 4)
        t.observed_gap = True
        self.assertEqual(t.average_grant(2.5), 8)

    def test_recovered_prelaunch_wait_is_counted_once_and_preserves_restart(self):
        d = self.daemon
        d.paused = {"reason": "test"}
        t = self.submit()
        d.paused = None
        d.schedule(self.now + 20)
        self.runner.running.discard(t.id)
        t.state = "starting"
        d.save(t)
        d.close_jobserver(t)
        d.load_tickets(self.now + 22)
        with mock.patch.object(machine, "reset_failed_unit", return_value=True):
            d.check(self.now + 33)
        t = d.tickets[t.id]
        self.assertEqual(t.state, "queued")
        self.assertFalse(t.observed_gap)
        self.assertIsNotNone(t.env)
        d.schedule(self.now + 34)
        self.assertEqual(t.wait_total, 21)
        d.shed(t, self.now + 40)
        self.assertFalse(t.shed_error)

    def test_a_frozen_job_cannot_donate_cores(self):
        t = self.submit()
        t.frozen = True
        self.machine.busy = self.machine.busy_now = 35
        self.daemon.schedule(self.now + 90)
        self.assertEqual(self.daemon.budget["shrinkable_cores"], 0)
        self.daemon.rebalance(self.now + 90)
        self.assertEqual(t.granted, 8)
        t.frozen = False
        self.daemon.schedule(self.now + 95)
        self.assertEqual(self.daemon.budget["shrinkable_cores"], 6)

    def test_memory_warning_is_once_per_attempt_and_respects_quiet(self):
        t = self.submit()
        t.take_waits(2, 0, 1000)
        self.daemon.check(self.now + 40)
        self.assertFalse(t.stall_warned)
        follower = client.Follower(t.row(self.now + 40), None, False, False)
        t.take_waits(31, 0, 1000)
        self.daemon.check(self.now + 41)
        with mock.patch.object(client, "note") as note:
            row = {"type": "ticket", **t.row(self.now + 41)}
            follower.handle(row)
            follower.handle(row)
            client.Follower(row, None, False, False, quiet=True).handle(row)
            note.assert_called_once()

    def test_direct_runner_uses_only_the_current_ticks_process_snapshot(self):
        t = self.submit()
        runner = runners.DirectRunner()
        now = self.now + 1
        sample = dict(cpu_usec=0, mem=10, swap=0, own_stopped=False, all_stopped=False, any_descendant_stopped=False)
        t.measure(now, proc_sample=sample)
        with mock.patch.object(self.daemon, "runner_of", return_value=runner), \
             mock.patch.object(machine, "proc_tree_info", return_value=sample) as scan:
            self.daemon.reconcile_freezes([t], now)
            scan.assert_not_called()
            self.daemon.reconcile_freezes([t], now + 1)
            scan.assert_called_once()
        self.assertEqual(runner.freeze_state(t, sample={**sample, "any_descendant_stopped": True}), (True, False, False))

    def test_a_promised_ci_turn_holds_its_workspace_too(self):
        d = self.daemon
        d.cfg.ci_first, d.cfg.ci_deadline = True, 30
        self.machine.mem_available = 20 * GIB
        t = self.submit(env={"GITHUB_ACTIONS": "true", "RUNNER_NAME": "ci"})
        busy = {("all", t.workspace): t}
        self.assertIsNone(d.workspace_holder(busy, "all", t.workspace, 1000, self.now))
        self.assertIs(d.workspace_holder(busy, "all", t.workspace, 1000, self.now + 31), t)
        d.room_made[t.id] = self.now
        self.assertIs(d.workspace_holder(busy, "all", t.workspace, 1000, self.now + 1), t)
        d.cfg.ci_first = False
        self.assertFalse(d.full_hold(t, self.now + 1))
        self.assertTrue(d.priority_tier(t, self.now + 1)[1])

    def test_job_limit_reports_a_second_shortage_without_stopping_more_work(self):
        self.daemon.cfg.max_jobs = 1
        self.machine.mem_available = 40 * GIB
        self.submit()
        t = self.submit()
        self.assertEqual(t.reason_cat, "max-jobs")
        self.assertIn("memory", t.reason)
        self.assertEqual(t.short_by, 0)
        self.assertFalse(self.runner.forced)
