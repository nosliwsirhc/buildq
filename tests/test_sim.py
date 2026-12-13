"""The replay simulator (bench/sim.py): it drives the real daemon, deterministically."""
import json
import os
import io
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (os.path.join(ROOT, "src"), os.path.join(ROOT, "bench")):
    if path not in sys.path:
        sys.path.insert(0, path)

import sim  # noqa: E402
from buildq import commands as bq_commands, metrics as bq_metrics, tools as bq_tools  # noqa: E402
scenarios = sim.builtin
GIB = sim.GIB
CONFIG = sim.DEFAULT_CONFIG
BUILDQD = sim.DEFAULT_BUILDQD


def agents(n, peak, wall, start=0, step=10, **extra):
    """n agent cargo test builds, each in its own target folder, with a history of their size."""
    return [scenarios.build(start + i * step, ("cargo", "test", "-p", f"c{i}"), peak, wall, 6, shape=scenarios.TESTS,
                            repo="app", caller=f"session-{i}", workspace=f"wt{i}", history=True, **extra)
            for i in range(n)]


def ci_step(t, peak, wall, name="lint", shape=scenarios.EARLY, **extra):
    return scenarios.build(t, ("pnpm", "eslint"), peak, wall, 4, shape=shape, lane="heavy", ci=True,
                           repo="app", caller="runner-1", name=name, history=True, **extra)


def scenario(jobs, **machine):
    return {"name": "test", "machine": dict(scenarios.WORKSTATION, **machine), "jobs": jobs, "seed_history": True}


class SimCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = unittest.mock.patch.dict(os.environ, {"TMPDIR": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    def config(self, **changes):
        """bench.toml with some top-level settings changed."""
        with open(CONFIG) as f:
            text = f.read()
        for key, value in changes.items():
            line = next((l for l in text.splitlines() if l.startswith(f"{key} =")), None)
            text = text.replace(line, f"{key} = {value}") if line else f"{key} = {value}\n{text}"  # (before any table)
        path = os.path.join(self.tmp.name, f"config-{len(os.listdir(self.tmp.name))}.toml")
        with open(path, "w") as f:
            f.write(text)
        return path

    def run_sim(self, jobs, config=CONFIG, **machine):
        summary, _ = sim.simulate(scenario(jobs, **machine), config, BUILDQD, name=f"buildqd_t{id(jobs)}")
        return summary


class Replay(SimCase):
    def test_the_same_input_gives_the_same_summary(self):
        jobs = agents(6, 12, 300) + [ci_step(120, 14, 60)]
        a = self.run_sim(jobs)
        b = self.run_sim(jobs)
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        self.assertEqual(a["outcomes"], {"succeeded": 7})

    def test_a_burst_keeps_the_memory_floor(self):
        summary = self.run_sim(agents(12, 12, 200, step=1))
        self.assertEqual(summary["oom_kills"], {"own_cap": 0, "machine": 0})
        self.assertGreaterEqual(summary["least_free_gib"], 16)  # mem_floor
        self.assertGreater(summary["wait"]["agent"]["max"], 0)  # not all of them fit at once

    def test_ci_first_lowers_a_ci_build_s_wait(self):
        # Without ci_first the queued agent builds, expected to finish sooner, would go first.
        jobs = agents(9, 10, 300, step=5) + [ci_step(60, 14, 900)]
        off = self.run_sim(jobs, self.config(ci_first="false", make_room_for_ci='"0"', ci_deadline='"0"'))
        on = self.run_sim(jobs, self.config(make_room_for_ci='"0"'))
        self.assertLess(on["wait"]["ci"]["p50"], off["wait"]["ci"]["p50"])

    def test_make_room_for_ci_stops_builds_only_when_on(self):
        jobs = agents(6, 12, 1800, step=5) + [ci_step(60, 16, 60)]
        off = self.run_sim(jobs, self.config(make_room_for_ci='"0"'))
        on = self.run_sim(jobs)
        self.assertEqual(off["stops_for_ci"], 0)
        self.assertGreater(on["stops_for_ci"], 0)
        self.assertLess(on["wait"]["ci"]["max"], off["wait"]["ci"]["max"])
        self.assertGreater(on["stopped_run_s"], 0)

    def test_a_ci_job_past_its_time_limit_is_cancelled(self):
        jobs = agents(6, 12, 3000, step=5) + [ci_step(60, 16, 60, timeout_s=600)]
        summary = self.run_sim(jobs, self.config(make_room_for_ci='"0"'))
        self.assertEqual((summary["ci_timed_out"], summary["ci_timed_out_in_queue"]), (1, 1))
        self.assertEqual(summary["outcomes"].get("cancelled"), 1)

    def test_a_configuration_that_doesnt_load_is_an_error_not_the_defaults(self):
        bad = self.config(max_jobs='"eight"')
        with self.assertRaises(ValueError):
            self.run_sim(agents(1, 1, 10), bad)

    def test_a_lane_time_limit_ends_a_build(self):
        jobs = [scenarios.build(0, ("pnpm", "vitest"), 1, 120, 1, lane="web", repo="app", history=True)]
        with open(CONFIG) as f:
            text = f.read().replace('timeout = "45m"', 'timeout = "60s"')
        path = os.path.join(self.tmp.name, "short.toml")
        with open(path, "w") as f:
            f.write(text)
        summary = self.run_sim(jobs, path)
        self.assertEqual(summary["outcomes"], {"failed": 1})

    def test_builds_sharing_a_workspace_take_turns(self):
        jobs = [scenarios.build(i, ("cargo", "build"), 2, 100, 2, repo="app", caller=f"s{i}",
                                workspace="/shared/target", history=True) for i in range(2)]
        _, s = sim.simulate(scenario(jobs), CONFIG, BUILDQD, name="buildqd_ws")
        first, second = sorted(s.records.values(), key=lambda r: r["submitted"])
        self.assertGreaterEqual(second["first_start"], first["ended"])

    def test_recorded_non_cargo_locks_and_explicit_workspace_copies(self):
        for copies in (1, 2, 3):
            jobs = [scenarios.build(i, ("dotnet", "build"), 2, 100, 2, repo="app", caller=f"s{i}",
                                    workspace="same", history=True) for i in range(3)]
            for job in jobs:
                job["slots"] = copies
            _, s = sim.simulate(scenario(jobs), CONFIG, BUILDQD, name=f"sim_copies_{copies}")
            records = list(s.records.values())
            first_end = min(r["ended"] for r in records)
            self.assertEqual(sum(r["first_start"] < first_end for r in records), copies)

    def test_a_tenth_with_no_sample_isnt_zero_memory(self):
        job = sim.Job.__new__(sim.Job)
        job.spec = {"wall": 47, "profile": [1024, 0, 1024, 0, 1024, 0, 1024, 0, 1024, 0]}
        self.assertEqual({job.memory_at(p) for p in range(47)}, {1024 * sim.MIB})

    def test_memory_limits_apply_in_a_build_s_last_second(self):
        jobs = [scenarios.build(0, ("pnpm", "vitest"), 20, 1, 1, shape=(1.0,) * 10, lane="web", repo="app")]
        summary = self.run_sim(jobs)
        self.assertEqual((summary["oom_kills"]["own_cap"], summary["outcomes"]), (1, {"failed": 1}))

    def test_the_daemon_sees_a_build_s_last_second(self):
        jobs = [scenarios.build(0, ("cargo", "build"), 3, 1, 1, shape=(1.0,) * 10, repo="app")]  # one second
        _, s = sim.simulate(scenario(jobs), CONFIG, BUILDQD, name="buildqd_last")
        (t,) = s.daemon.tickets.values()
        self.assertEqual(t.mem_peak, 3 * GIB)

    def test_a_run_cut_off_by_its_horizon_says_so(self):
        state = os.path.join(self.tmp.name, "cut")
        os.makedirs(state)
        s = sim.Simulation(scenario(agents(1, 2, 600)), CONFIG, BUILDQD, state, name="buildqd_cut")
        summary = s.run(horizon=60)
        self.assertFalse(summary["complete"])
        self.assertEqual(summary["makespan_s"], 60)

    def test_re_planning_a_build_that_outgrows_its_estimate_keeps_the_floor(self):
        results = {}
        for outgrown in (True, False):
            state = tempfile.mkdtemp(dir=self.tmp.name)
            s = sim.Simulation(scenarios.outgrows_estimate(), CONFIG, BUILDQD, state, name=f"buildqd_og{outgrown}")
            if not outgrown:
                s.mod.Daemon.outgrown = lambda daemon, t, now=None: None  # a daemon without it
            results[outgrown] = s.run()
        self.assertEqual(results[True]["below_floor_s"], 0)
        self.assertGreater(results[False]["below_floor_s"], 0)  # so a change that loses it shows

    def test_past_the_peak_lets_holds_go(self):
        on = self.run_sim(scenarios.ci_behind_agents()["jobs"])
        off = self.run_sim(scenarios.ci_behind_agents()["jobs"], self.config(release_after_peak="false"))
        self.assertGreater(on["released_after_peak"], 0)
        self.assertEqual(off["released_after_peak"], 0)

    def test_memory_running_short_stops_a_build_and_queues_it_again(self):
        # Their history says 3 GB; they use 22 GB each, on a machine with room for two of them.
        jobs = [scenarios.build(i * 5, ("cargo", "build", "-p", f"c{i}"), 22, 600, 4, shape=(0.2, 0.6, 1, 1, 1, 1, 1, 1, 1, 1),
                                repo="app", caller=f"s{i}", workspace=f"w{i}", history=True, history_peak=3 * GIB)
                for i in range(4)]
        summary = self.run_sim(jobs, mem_total=80 * GIB, background_mem=0)
        self.assertGreater(summary["stops_for_memory"], 0)
        self.assertEqual(summary["oom_kills"]["machine"], 0)
        self.assertEqual(summary["outcomes"], {"succeeded": 4})
        off = self.run_sim(jobs, self.config(shed_memory="false"), mem_total=80 * GIB, background_mem=0)
        self.assertGreater(off["oom_kills"]["machine"], 0)  # nothing gives memory back: the kernel kills

    def test_compare_shows_the_head_alone_when_the_base_cant_load_the_configuration(self):
        trace = os.path.join(self.tmp.name, "one.jsonl")
        with open(trace, "w") as f:
            f.write(json.dumps(scenarios.build(0, ("cargo", "build"), 2, 30, 2, repo="app")) + "\n")
        with open(CONFIG) as f:
            text = f.read()
        bad = os.path.join(self.tmp.name, "unknown.toml")
        with open(bad, "w") as f:
            f.write("not_a_setting = 1\n" + text)
        args = sim.argparse.Namespace(scenario=[trace], base=BUILDQD, head=BUILDQD, config=CONFIG, base_config=bad,
                                      summary_file=None, seed_history=False)
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            sim.cmd_compare(args)
        self.assertIn("can't run this configuration", out.getvalue())

    def test_a_lane_the_configuration_doesnt_have_falls_to_the_lane_rules(self):
        jobs = [scenarios.build(0, ("cargo", "check"), 1, 30, 1, lane="l123abc", repo="app")]
        _, s = sim.simulate(scenario(jobs), CONFIG, BUILDQD, name="buildqd_lane")
        (t,) = s.daemon.tickets.values()
        self.assertEqual((t.lane, t.state), ("check", "succeeded"))

    def test_a_script_stopped_for_memory_fails_and_counts_as_a_stop(self):
        jobs = [scenarios.build(i * 5, ("bash", f"build{i}.sh"), 22, 600, 4, shape=(0.2, 0.6, 1, 1, 1, 1, 1, 1, 1, 1),
                                repo="app", caller=f"s{i}", workspace=f"w{i}", history=True, history_peak=3 * GIB)
                for i in range(4)]
        summary = self.run_sim(jobs, mem_total=80 * GIB, background_mem=0)
        self.assertGreater(summary["stops_for_memory"], 0)  # it couldn't start over, so it failed: still a stop
        self.assertGreater(summary["outcomes"].get("failed", 0), 0)

    def test_hooks_never_run(self):
        mark = os.path.join(self.tmp.name, "hook-ran")
        summary = self.run_sim(agents(1, 1, 10), self.config(on_finish=json.dumps(f"touch {mark}")))
        self.assertEqual(summary["outcomes"], {"succeeded": 1})
        self.assertFalse(os.path.exists(mark))

    def test_a_ci_build_that_ends_as_its_limit_comes_isnt_timed_out(self):
        jobs = [scenarios.build(0, ("pnpm", "eslint"), 1, 60, 1, lane="heavy", ci=True, repo="app", caller="runner-1",
                                timeout_s=60, history=True)]
        summary = self.run_sim(jobs)
        self.assertEqual((summary["ci_timed_out"], summary["outcomes"]), (0, {"succeeded": 1}))

    def test_a_build_that_ends_gives_its_memory_back_that_second(self):
        flat = (1.0,) * 10
        jobs = [scenarios.build(0, ("cargo", "build", "-p", "brief"), 25, 1, 1, shape=flat, repo="app", caller="a",
                                workspace="wa", history=True, history_peak=10 * GIB),
                scenarios.build(0, ("cargo", "build", "-p", "long"), 20, 300, 1, shape=flat, repo="app", caller="b",
                                workspace="wb", history=True, history_peak=10 * GIB)]
        # 45 GB in use in the brief build's one second, of 47: had it still counted after it ended, the long
        # build would be stopped for memory (under a quarter of the floor free).
        summary = self.run_sim(jobs, mem_total=47 * GIB, background_mem=0)
        self.assertEqual((summary["stops_for_memory"], summary["outcomes"]), (0, {"succeeded": 2}))

    def test_a_build_s_last_second_counts_toward_busy_cores(self):
        state = os.path.join(self.tmp.name, "busy")
        os.makedirs(state)
        spec = scenarios.build(0, ("cargo", "build"), 1, 1, 8, repo="app", history=True)
        s = sim.Simulation(scenario([spec], background_cpu=0.0), CONFIG, BUILDQD, state, name="buildqd_busy")
        s.submit(spec, 0)
        s.clock.now += 1
        s.step()  # its one second of work: it ends in it
        self.assertEqual(s.machine.busy_now, 8.0)
        self.assertGreater(s.machine.busy, 0.0)

    def test_a_cut_off_run_is_flagged_in_a_comparison(self):
        done = {"complete": True, "makespan_s": 600.0,
                "turnaround": {"agent": {"p50": 60.0, "p95": 60.0, "max": 60.0}},
                "wait": {"ci": {"p50": None, "p95": None, "max": None},
                "agent": {"p50": 0.0, "p95": 0.0, "max": 0.0}}, "ci_timed_out": 0, "stops_for_memory": 0,
                "stops_for_ci": 0, "stopped_run_s": 0.0, "cancelled_run_s": 0.0,
                "oom_kills": {"own_cap": 0, "machine": 0}, "below_floor_s": 0, "idle_core_s_while_waiting": 0.0}
        cut = dict(done, complete=False, makespan_s=21600.0)
        text = sim.compare_markdown("x", done, cut)
        self.assertIn("| makespan | 10.0m | 6.0h | cut off |", text)
        self.assertIn("The head run was cut off", text)

    def test_the_built_in_scenarios_load(self):
        for name, make in scenarios.SCENARIOS.items():
            s = make()
            self.assertTrue(s["jobs"], name)
            self.assertEqual(s, make(), name)  # generated from a fixed seed


class Export(SimCase):
    def metrics(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE build (" + ", ".join(f"{n} {t}" for n, t in bq_metrics.BUILD_COLUMNS) + ")")
        rows = [("a", 1000, 900, "secretrepo|heavy|cargo test -p private-crate", "ci:x", "ci:secretrepo:tests",
                 "heavy", "runner-9", 1, 600.0, 12 * GIB, json.dumps([100, 200, 300]), 6.5, 0, "succeeded",
                 "/home/someone/secret/target", 0, 600.0),
                ("b", 2000, 960, "secretrepo|web|pnpm vitest", None, None, "web", "session-x", 0, 120.0, GIB,
                 None, 2.0, 1, "failed", None, 0, 120.0),
                ("c", 3000, 1000, "secretrepo|heavy|python3 private_script.py", None, None, "heavy", "s", 0, 1000.0,
                 GIB, json.dumps([1] * 10), 1.0, None, "cancelled", None, 2, None),
                ("d", 3100, 1010, "secretrepo|clientlane|deploy-acmeclient.sh acmeprod", None, None, "clientlane", "s",
                 0, 10.0, GIB, None, 1.0, 0, "succeeded", None, 0, 10.0),
                ("e", 3200, 1020, "secretrepo|heavy|make acme-firmware flash -j8", None, None, "heavy", "s", 0, 10.0,
                 GIB, None, 1.0, 0, "succeeded", None, 0, 10.0)]
        db.executemany("INSERT INTO build (id, ended, submitted, key, label, name, lane, caller, from_ci, wall, "
                       "mem_peak, profile, avg_cores, exit, state, repo, requeues, attempt_wall) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        db.execute("UPDATE build SET workspace = 'tree:/home/someone/secretrepo' WHERE id = 'a'")
        db.execute("INSERT INTO build (id, ended, submitted, key, lane, wall, mem_peak, state, requeues, attempt_wall) "
                   "VALUES ('z', 4000, 1100, 'secretrepo|heavy|cargo build', 'heavy', 90.0, 1, 'cancelled', 1, 0)")
        return db

    def test_a_metrics_db_becomes_a_trace(self):
        out = sim.export_rows(self.metrics(), None, None, anonymize=False)
        self.assertEqual([e["t"] for e in out], [0.0, 60.0, 100.0, 110.0, 120.0])
        self.assertEqual(out[0]["argv"], ["cargo", "test", "-p", "private-crate"])
        self.assertEqual((out[0]["ci"], out[0]["lane"], out[0]["profile"]), (True, "heavy", [100, 200, 300]))
        self.assertEqual((out[1]["ci"], out[1]["exit"], out[1]["peak_mem"]), (False, 1, GIB))
        self.assertEqual(out[0]["workspace"], "tree:/home/someone/secretrepo")  # what it wrote to, not its source repo
        self.assertNotIn("workspace", out[1])  # no workspace recorded: none made up
        self.assertEqual(len(out), 5)  # 'z' never ran its last attempt: left out
        # cancelled, with no exit code: a failure; stopped twice, with no attempt_wall: no profile to place
        self.assertEqual((out[2]["exit"], out[2]["state"], out[2]["requeued"]), (1, "cancelled", 2))
        self.assertNotIn("profile", out[2])

    def test_a_window_starts_with_the_builds_already_in_the_machine(self):
        # 'a' (900-1000) was running at 990: it enters as it started. 'b' (960, ran 1880-2000) was
        # queued: it enters as the window begins. Both keep their real submission.
        out = sim.export_rows(self.metrics(), 990, None, anonymize=False)
        self.assertEqual([e["t"] for e in out], [0.0, 90.0, 100.0, 110.0, 120.0])
        self.assertEqual([e.get("warmup", False) for e in out], [True, True, False, False, False])
        self.assertEqual([e.get("submitted_at") for e in out[:3]], [0.0, 60.0, None])
        self.assertEqual(len(sim.export_rows(self.metrics(), 1000, None, anonymize=False)), 4)  # 'a' had ended

    def test_a_window_replays_the_wait_its_builds_had_behind_one_already_running(self):
        # A (10000-11000) held workspace w; B, submitted at 10100, waited for it and ran 11000-12000;
        # C came in at 11500 and waited 500s for B. From 11500, A is gone, but B enters as it really
        # started, so C waits as long. D was cancelled while queued; the only whole run of its command
        # (A) ended before the window, and is what it replays as.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE build (" + ", ".join(f"{n} {t}" for n, t in bq_metrics.BUILD_COLUMNS) + ")")
        rows = [("a", 10000, 11000, 1000.0, "succeeded", "app|heavy|cargo test -p a", "w", 0.0),
                ("b", 10100, 12000, 1000.0, "succeeded", "app|heavy|cargo test -p b", "w", 900.0),
                ("c", 11500, 12100, 100.0, "succeeded", "app|heavy|cargo test -p c", "w", 500.0),
                ("d", 11400, 11600, 0.0, "cancelled", "app|heavy|cargo test -p a", None, 200.0),
                ("e", 19000, 22000, 3000.0, "succeeded", "app|heavy|cargo test -p a", None, 0.0)]  # after --until
        db.executemany("INSERT INTO build (id, submitted, ended, wall, attempt_wall, state, key, lane, workspace, "
                       "waited, mem_peak, avg_cores, exit) VALUES (?,?,?,?,?,?,?,'heavy',?,?,?,1.0,0)",
                       [(i, s, e, w, w, st, k, ws, wt, GIB) for i, s, e, w, st, k, ws, wt in rows])
        out = sim.export_rows(db, 11500, 13000, anonymize=False)
        self.assertEqual([(e["t"], e.get("submitted_at"), e.get("warmup", False)) for e in out],
                         [(0.0, -900.0, True), (500.0, 400.0, True), (500.0, None, False)])  # b, d, c
        d = out[1]
        self.assertEqual((d["wall"], d["cancel_at"]), (1000.0, 200.0))  # A's run (not e's, after), cancelled 200s in
        path = os.path.join(self.tmp.name, "window.jsonl")
        with open(path, "w") as f:
            for entry in out:
                f.write(json.dumps(entry) + "\n")
        summary, _ = sim.simulate(sim.load_scenario(path), CONFIG, BUILDQD, name="buildqd_window")
        agent = summary["against_recorded"]["agent"]
        self.assertEqual(agent["builds"], 1)  # c alone: b and d are warm-up
        self.assertAlmostEqual(agent["p50"][1], 500.0, delta=15)  # it waited for b, as it did
        self.assertEqual(summary["cancelled_as_in_trace"], 1)
        # With a lead-in, A replays too and B waits for it in the replay: C still waits 500s.
        out = sim.export_rows(db, 11500, 13000, anonymize=False, lead_in=1000)
        self.assertEqual([(e["t"], e.get("submitted_at"), e.get("warmup", False)) for e in out],
                         [(0.0, 0.0, True), (500.0, 100.0, True), (1400.0, None, True), (1500.0, None, False)])
        with open(path, "w") as f:
            for entry in out:
                f.write(json.dumps(entry) + "\n")
        summary, _ = sim.simulate(sim.load_scenario(path), CONFIG, BUILDQD, name="buildqd_lead_in")
        self.assertAlmostEqual(summary["against_recorded"]["agent"]["p50"][1], 500.0, delta=15)

    def test_a_last_attempt_that_never_ran_is_placed_as_queued(self):
        # Requeued, then cancelled while queued again (attempt_wall 0): it was queued when the window
        # began, whatever its earlier attempts took, so it enters then and holds w as its whole run
        # does; the build submitted at 5000 waits for it, as it did.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE build (" + ", ".join(f"{n} {t}" for n, t in bq_metrics.BUILD_COLUMNS) + ")")
        db.executemany("INSERT INTO build (id, submitted, ended, wall, attempt_wall, state, key, lane, workspace, "
                       "waited, requeues, mem_peak, avg_cores, exit) VALUES (?,?,?,?,?,?,?,'heavy','w',?,?,?,1.0,?)",
                       [("run", 0, 1000, 1000.0, 1000.0, "succeeded", "app|heavy|cargo test", 0.0, 0, GIB, 0),
                        ("x", 1000, 6000, 3000.0, 0.0, "cancelled", "app|heavy|cargo test", 2000.0, 1, GIB, None),
                        ("m", 5000, 7100, 100.0, 100.0, "succeeded", "app|heavy|cargo check", 1000.0, 0, GIB, 0)])
        out = sim.export_rows(db, 5000, None, anonymize=False)
        self.assertEqual([(e["t"], e.get("submitted_at")) for e in out], [(0.0, -4000.0), (0.0, None)])
        path = os.path.join(self.tmp.name, "attempt.jsonl")
        with open(path, "w") as f:
            for entry in out:
                f.write(json.dumps(entry) + "\n")
        summary, _ = sim.simulate(sim.load_scenario(path), CONFIG, BUILDQD, name="buildqd_attempt")
        self.assertAlmostEqual(summary["against_recorded"]["agent"]["p50"][1], 1000.0, delta=15)

    def test_a_warm_up_build_is_as_old_as_it_was_from_the_daemon_s_first_pass(self):
        state = os.path.join(self.tmp.name, "aged")
        os.makedirs(state)
        s = sim.Simulation(scenario([]), CONFIG, BUILDQD, state, name="buildqd_aged")
        seen = []
        schedule = s.daemon.schedule
        s.daemon.schedule = lambda now, *a, **k: (seen.append(next(reversed(s.daemon.tickets.values())).submitted),
                                                  schedule(now, *a, **k))[1]
        s.submit(dict(scenarios.build(0, ("cargo", "test"), 1, 60, 1, repo="app"), submitted_at=-2000.0), 0)
        self.assertEqual(seen, [sim.EPOCH - 2000])  # the pass in submit saw its real age
        self.assertEqual(s.daemon.schedule.__name__, "<lambda>")  # (what was there before is back)

    def test_a_ci_build_that_ran_past_the_default_limit_keeps_its_longer_one(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE build (" + ", ".join(f"{n} {t}" for n, t in bq_metrics.BUILD_COLUMNS) + ")")
        db.executemany("INSERT INTO build (id, submitted, ended, wall, state, key, lane, from_ci, mem_peak, exit) "
                       "VALUES (?,?,?,?,?,'app|heavy|cargo test','heavy',1,?,0)",
                       [("long", 0, 4000, 1000.0, "succeeded", GIB), ("short", 100, 700, 600.0, "succeeded", GIB)])
        out = sim.export_rows(db, None, None, anonymize=False)
        self.assertEqual([e.get("timeout_s") for e in out], [4060, None])
        args = sim.argparse.Namespace(db=":memory:", since=None, until=None, anonymize=False, lead_in="1h")
        err = io.StringIO()
        with unittest.mock.patch("sys.stderr", err):
            self.assertEqual(sim.cmd_export(args), 2)  # a lead-in needs a window to lead into
        self.assertIn("--since", err.getvalue())

    def test_anonymizing_keeps_everything_the_replay_reads(self):
        # Kept in step with the daemon, so the lists can't drift apart: the flags command_words keeps
        # in a history key, the tools honors_grant and the lane rules read, the subcommands
        # restart_safe reads (cargo's short forms too).
        for flag in ("--release", "--workspace", "--all-targets", "--no-run", "--lib", "--doc", "--profile",
                     "--filter", "-p", "-F"):
            self.assertEqual(sim.anonymous_argv(["cargo", "test", flag])[2], flag)
        tools = (bq_commands.SHELLS | bq_commands.INTERPRETERS | bq_tools.HONORS_GRANT_TOOLS
                 | {"python3.13", "python2", "py.test", "gcc", "g++", "clang", "clang++", "cc", "c++",
                    "gcc-16", "clang++-22", "cc-14", "c++-14", "mypy", "pyright", "basedpyright"})
        self.assertTrue(sim.Simulation.GRANT_TOOLS <= bq_tools.HONORS_GRANT_TOOLS)
        for tool in sorted(tools):
            self.assertEqual(sim.anonymous_argv([tool])[0], tool)
        for argv in (["cargo", "c"], ["cargo", "b"], ["cargo", "t"], ["ninja", "all"], ["cargo", "test", "--doc"],
                     ["cmake", "--build", "out"], ["cmake", "--build", "out", "--target", "test"],
                     ["cmake", "--build", "out", "--target", "install"], ["cmake", "--build", "--preset", "ci"],
                     ["zig", "build", "test", "--release"], ["zig", "build", "test", "-j"],
                     ["zig", "cc", "-c", "foo.c"], ["zig", "test-obj", "foo.zig"],
                     ["gradlew", "test"], ["gradle", "assembleRelease"], ["gradlew", "testDebugUnitTest"],
                     ["gradlew", ":secretmod:testDebugUnitTest"], ["gradlew", ":secretmod:publishRelease"],
                     ["ctest"], ["ctest", "-T"], ["ctest", "--build-and-test"],
                     ["uv", "run", "-m", "unittest"], ["uv", "run", "python3", "-m", "pytest"],
                     ["uv", "run", "--frozen", "pytest", "tests/secret.py"], ["uv", "run", "--no-sync", "pytest"],
                     ["dotnet", "test", "--project", "Secret.Tests.csproj", "-c", "Release", "--no-build"],
                     ["dotnet", "publish", "Secret.csproj"],
                     ["go", "build", "./cmd/secret"], ["go", "test", "-race", "-tags", "secrettag", "./..."],
                     ["go", "test", "-fuzz", "FuzzSecret", "./..."], ["go", "build", "-o", "secretbin", "./..."],
                     ["go", "vet", "./..."], ["go", "generate", "./..."]):
            anon = sim.anonymous_argv(argv)
            self.assertNotIn("secretmod", json.dumps(anon))
            self.assertNotIn("secret.py", json.dumps(anon))
            self.assertNotIn("Secret", json.dumps(anon))
            self.assertNotIn("secrettag", json.dumps(anon))
            self.assertNotIn("secretbin", json.dumps(anon))
            self.assertEqual(bq_commands.restart_safe(anon), bq_commands.restart_safe(argv), (argv, anon))
        self.assertEqual(sim.anonymous_argv(["cmake", "--workflow", "--preset", "ci"])[:3],
                         ["cmake", "--workflow", "--preset"])
        # Key -> export -> anonymize -> replay preserves both restart_safe and honors_grant.
        for raw in (["zig", "build", "test", "-Doptimize=ReleaseSafe"],
                    ["zig", "build", "-j8", "test"],
                    ["cmake", "--build", "out", "--target", "ALL_BUILD"],
                    ["ctest", "-j8"],
                    ["ctest", "-T", "Submit"],
                    ["ctest", "--add-notes", "n.txt"],
                    ["gradle", "assembleRelease"],
                    ["gradle", "--max-workers=8", "test"],
                    ["dotnet", "test", "--project", "src/Secret.Tests/Secret.Tests.csproj",
                     "--configuration", "Release", "--no-build", "-v", "n"],
                    ["dotnet", "build", "--no-restore", "-c", "Debug", "Secret.sln"],
                    ["dotnet", "publish", "Secret.csproj", "-c", "Release"],
                    ["go", "build", "./cmd/secret"],
                    ["go", "test", "-race", "-tags", "b,a", "-p", "4", "./cmd/secret"],
                    ["go", "vet", "./..."],
                    ["go", "generate", "./..."],
                    ["xcodebuild", "-scheme", "test", "-destination", "platform=iOS Simulator,id=secret", "build"],
                    ["xcrun", "--sdk", "macosx", "xcodebuild", "archive", "-scheme", "Secret Name"],
                    ["xcodebuild", "test-without-building", "-testProductsPath", "secret.xctestproducts"],
                    ["xcodebuild", "test-without-building", "-parallel-testing-enabled", "NO"],
                    ["swift", "test", "-c", "release"],
                    ["swiftc", "Secret.swift"],
                    ["go", "run", "./cmd/secret"]):
            key_words = bq_commands.command_words(raw)
            exported = " ".join(key_words).split()  # as metrics.db stores and sim.export_builds splits it
            self.assertEqual(bq_commands.command_words(exported), key_words, raw)
            anon = sim.anonymous_argv(exported)
            self.assertNotIn("Secret", json.dumps(anon))
            self.assertNotIn("secret", json.dumps(anon))
            self.assertEqual(bq_commands.restart_safe(anon), bq_commands.restart_safe(raw), (raw, exported, anon))
            self.assertEqual(bq_tools.honors_grant_for(anon[0], anon[1:]),
                             bq_tools.honors_grant_for(raw[0], raw[1:]), (raw, exported, anon))
        key = lambda argv: bq_commands.command_words(sim.anonymous_argv(argv))  # noqa: E731
        walk = ["xcodebuild", "test-without-building", "-parallel-testing-enabled"]
        self.assertNotEqual(key(walk + ["YES"]), key(walk + ["NO"]))
        self.assertNotEqual(key(["cargo", "test", "--doc"]), key(["cargo", "test"]))  # two histories, as in the database
        self.assertNotEqual(key(["dotnet", "test", "--project", "App.Tests", "-c", "Debug"]),
                            key(["dotnet", "test", "--project", "App.Tests", "-c", "Release"]))
        self.assertNotEqual(key(["dotnet", "test", "--project", "App.Tests", "--no-build"]),
                            key(["dotnet", "test", "--project", "App.Tests"]))
        self.assertNotEqual(key(["go", "test", "-race", "./..."]), key(["go", "test", "./..."]))
        self.assertNotEqual(key(["go", "test", "-tags", "integration", "./..."]), key(["go", "test", "./..."]))

    def test_an_option_like_value_doesn_t_survive_from_the_database_to_the_trace(self):
        # pnpm --filter=--internal-client test, as its history key keeps it (#46 round 4)
        db = self.metrics()
        db.execute("INSERT INTO build (id, ended, submitted, key, lane, wall, mem_peak, state, exit, requeues) "
                   "VALUES ('f', 1500, 1400, 'secretrepo|web|pnpm --filter --internal-client test', 'web', "
                   "60.0, 1, 'succeeded', 0, 0)")
        out = sim.export_rows(db, None, None, anonymize=True)
        self.assertNotIn("internal-client", json.dumps(out))
        f = next(e for e in out if e["t"] == 500.0)
        self.assertEqual(f["argv"][:2], ["pnpm", "--filter"])

    def test_a_cancelled_build_never_takes_a_run_from_after_the_trace(self):
        db = self.metrics()  # 'c' (submitted 1000, cancelled) has no other run of its command
        db.execute("INSERT INTO build (id, ended, submitted, key, lane, wall, attempt_wall, mem_peak, state, exit) "
                   "VALUES ('late', 9000, 5000, 'secretrepo|heavy|python3 private_script.py', 'heavy', 4000.0, "
                   "4000.0, 1, 'succeeded', 0)")
        c = next(e for e in sim.export_rows(db, None, 1050, anonymize=False) if e["t"] == 100.0)
        self.assertNotEqual(c["wall"], 4000.0)  # not the run after --until

    def test_anonymized_traces_name_nothing(self):
        out = sim.export_rows(self.metrics(), None, None, anonymize=True)
        text = json.dumps(out)
        for word in ("secretrepo", "private-crate", "private_script", "runner-9", "session-x", "ci:", "someone",
                     "acme", "clientlane"):
            self.assertNotIn(word, text)
        self.assertEqual(out[4]["argv"][0], "make")  # a public tool
        self.assertEqual(out[4]["argv"][3], "-j8")  # and options stay
        self.assertEqual(out[0]["argv"][:3], ["cargo", "test", "-p"])  # the tool, its subcommand and options stay

    def test_a_build_cancelled_while_queued_replays_as_its_command_runs_until_its_cancel(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE build (" + ", ".join(f"{n} {t}" for n, t in bq_metrics.BUILD_COLUMNS) + ")")
        db.execute("INSERT INTO build (id, ended, submitted, key, lane, wall, attempt_wall, mem_peak, avg_cores, state, "
                   "exit) VALUES ('ok', 1400, 1000, 'app|heavy|cargo test', 'heavy', 400.0, 400.0, ?, 4.0, "
                   "'succeeded', 0)", (8 * GIB,))
        db.execute("INSERT INTO build (id, ended, submitted, key, lane, wall, mem_peak, state) "
                   "VALUES ('gone', 1300, 1100, 'app|heavy|cargo test', 'heavy', 0, 0, 'cancelled')")
        out = sim.export_rows(db, None, None, anonymize=False)
        gone = out[1]
        self.assertEqual((gone["wall"], gone["peak_mem"], gone["cancel_at"], gone["exit"]), (400.0, 8 * GIB, 200.0, 0))
        self.assertNotIn("unfinished", gone)  # a whole run of its command says how it would have gone
        self.assertNotIn("cancel_at", out[0])

    def test_a_cancelled_build_known_only_in_part_never_ends_by_itself(self):
        job = dict(scenarios.build(0, ("cargo", "test"), 2, 120, 2, repo="app"), cancel_at=300, unfinished=True)
        summary, _ = sim.simulate(scenario([job]), CONFIG, BUILDQD, name="buildqd_unfinished")
        self.assertEqual((summary["outcomes"], summary["cancelled_as_in_trace"]), ({"cancelled": 1}, 1))
        self.assertAlmostEqual(summary["makespan_s"], 300, delta=5)

    def test_a_build_cancelled_while_still_queued(self):
        jobs = agents(6, 12, 900, step=1)  # the machine full for 15 minutes
        jobs.append(dict(scenarios.build(10, ("cargo", "test", "-p", "late"), 12, 300, 2, repo="app", caller="z",
                                         workspace="wz", history=True), cancel_at=120))
        _, s = sim.simulate(scenario(jobs), CONFIG, BUILDQD, name="buildqd_qcancel")
        late = next(r for r in s.records.values() if "late" in r["name"])
        self.assertEqual((late["outcome"], late["first_start"], late.get("cancelled_by_trace")), ("cancelled", None, True))

    def test_tools_that_ignore_their_grant_run_at_their_own_pace(self):
        spec = scenarios.build(0, ("pnpm", "vitest"), 1, 60, 4, lane="web", repo="app", history=True)
        state = os.path.join(self.tmp.name, "pace")
        os.makedirs(state)
        s = sim.Simulation(scenario([spec], background_cpu=0.0), CONFIG, BUILDQD, state, name="buildqd_pace")
        s.submit(spec, 0)
        (t,) = s.daemon.tickets.values()
        t.granted = 1  # as on a full machine: the web lane starts it on one core
        s.clock.now += 1
        s.step()
        self.assertEqual(s.machine.busy_now, 4.0)  # vitest starts a worker per core all the same

    def test_a_jobserver_doesnt_make_a_tool_hold_to_its_grant(self):
        state = os.path.join(self.tmp.name, "grant")
        os.makedirs(state)
        specs = [scenarios.build(0, ("pnpm", "vitest"), 1, 60, 8, lane="heavy", repo="app"),  # gets a jobserver
                 scenarios.build(0, ("cmake", "--build", "."), 1, 60, 8, repo="app"),
                 scenarios.build(0, ("env", "X=1", "dotnet", "build"), 1, 60, 8, repo="app")]
        s = sim.Simulation(scenario(specs), CONFIG, BUILDQD, state, name="buildqd_grant")
        honors = []
        for n, spec in enumerate(specs):
            t = s.submit(spec, n)
            honors.append((t.jobserver is not None, s.honors_grant(t)))
        self.assertEqual(honors[0], (True, False))  # vitest ignores the jobserver it was handed
        self.assertEqual([h for _, h in honors[1:]], [True, True])  # CMAKE_BUILD_PARALLEL_LEVEL, DOTNET_PROCESSOR_COUNT

    def test_a_cancel_frees_its_memory_in_the_same_second(self):
        # Room for two of these 25G builds (29G planned, 69G above the floor); the CI build waits until
        # the first is cancelled.
        jobs = [dict(scenarios.build(0, ("cargo", "test", "-p", "a"), 25, 900, 2, shape=(1.0,) * 10, repo="app",
                                     caller="a", workspace="wa", history=True), cancel_at=200),
                scenarios.build(1, ("cargo", "test", "-p", "b"), 25, 900, 2, shape=(1.0,) * 10, repo="app", caller="b",
                                workspace="wb", history=True),
                ci_step(5, 25, 60, shape=(1.0,) * 10)]
        summary, s = sim.simulate(scenario(jobs, background_mem=40 * GIB), CONFIG, BUILDQD, name="buildqd_refresh")
        ci = next(r for r in s.records.values() if r["ci"])
        self.assertEqual(ci["first_start"], 200.0)  # in the second of the cancel, not the one after
        self.assertEqual(summary["stops_for_ci"], 0)

    def test_turnaround_counts_a_stopped_build_s_second_wait(self):
        records = [{"ci": False, "submitted": 0.0, "first_start": 0.0, "ended": 900.0},
                   {"ci": False, "submitted": 0.0, "first_start": 10.0, "ended": 100.0}]
        self.assertEqual(sim.turnaround_stats(records, 1000)["max"], 900.0)  # started at once, ended late
        self.assertEqual(sim.wait_stats(records, 1000)["max"], 10.0)

    def test_a_replayed_build_is_cancelled_when_the_trace_says(self):
        job = dict(scenarios.build(0, ("cargo", "test"), 2, 600, 2, repo="app"), cancel_at=120)
        summary, s = sim.simulate(scenario([job]), CONFIG, BUILDQD, name="buildqd_cancel")
        self.assertEqual((summary["outcomes"], summary["cancelled_as_in_trace"]), ({"cancelled": 1}, 1))
        self.assertAlmostEqual(summary["makespan_s"], 120, delta=5)

    def minutes(self, rows, average=False):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE minute (t INTEGER, cores INTEGER, mem_total INTEGER, mem_available INTEGER, "
                   "builds_mem INTEGER, cpu_busy REAL, builds_cores REAL"
                   + (", builds_mem_avg INTEGER)" if average else ")"))
        width = 8 if average else 7
        db.executemany(f"INSERT INTO minute VALUES ({','.join('?' * width)})", rows)
        return db

    def test_other_work_s_memory_comes_from_the_minute_rows(self):
        # builds_mem_avg: the builds' own average over the minute, set against the machine's
        db = self.minutes([(960, 32, 125 * GIB, 100 * GIB, 0, 6.0, 4.0, 5 * GIB),       # others: 20G, 2 cores
                           (1020, 32, 125 * GIB, 60 * GIB, 0, 20.0, 8.0, 15 * GIB)],    # others: 50G, 12 cores
                          average=True)
        out = sim.export_machine(db, 1000, None, 1000)
        self.assertEqual(out["machine"], {"ncpu": 32, "mem_total": 125 * GIB})
        self.assertEqual(out["background"], [[-40.0, 20 * GIB, 2.0], [20.0, 50 * GIB, 12.0]])
        path = os.path.join(self.tmp.name, "with-machine.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps(out) + "\n")
            f.write(json.dumps(scenarios.build(0, ("cargo", "build"), 1, 600, 1, repo="app")) + "\n")
        loaded = sim.load_scenario(path)
        self.assertEqual(loaded["machine"]["background"], out["background"])
        self.assertNotIn("background", sim.load_scenario(path, background=False)["machine"])  # --no-background
        state = os.path.join(self.tmp.name, "bg")
        os.makedirs(state)
        s = sim.Simulation(loaded, CONFIG, BUILDQD, state, name="buildqd_bg")
        s.clock.now = sim.EPOCH + 10
        s.step()
        self.assertEqual((s.background_mem, s.background_cpu), (20 * GIB, 2.0))
        s.clock.now = sim.EPOCH + 20
        s.step()
        self.assertEqual(s.machine.mem_available, 125 * GIB - 50 * GIB)  # it follows the recorded minute

    def test_without_the_builds_average_their_readings_either_side_of_the_minute_are_taken(self):
        # builds_mem is one reading as a minute ends. A 30G build that ended mid-minute 1020 left
        # 15G in that minute's average memory; the readings either side (30G, 0) average 15G too.
        db = self.minutes([(900, 32, 125 * GIB, 75 * GIB, 30 * GIB, 6.0, 4.0),    # before the window: its reading only
                           (960, 32, 125 * GIB, 75 * GIB, 30 * GIB, 6.0, 4.0),    # others: 20G
                           (1020, 32, 125 * GIB, 90 * GIB, 0, 6.0, 4.0)])         # others: still 20G
        out = sim.export_machine(db, 1000, None, 1000)
        self.assertEqual([b[:2] for b in out["background"]], [[-40.0, 20 * GIB], [20.0, 20 * GIB]])

    def test_minutes_that_can_t_say_what_the_builds_used_are_left_out_and_noted(self):
        db = self.minutes([(960, 32, 125 * GIB, 100 * GIB, None, 6.0, 4.0),     # before the builds' columns
                           (1020, 32, 125 * GIB, 100 * GIB, 5 * GIB, 6.0, 4.0),  # no reading before it
                           (1080, 32, 125 * GIB, 100 * GIB, 5 * GIB, 6.0, None),  # first after a restart
                           (1140, 32, 125 * GIB, 100 * GIB, 5 * GIB, 6.0, 4.0),
                           (1800, 32, 125 * GIB, 90 * GIB, 5 * GIB, 6.0, 4.0),   # after a gap: no reading before
                           (1860, 32, 125 * GIB, 90 * GIB, 5 * GIB, 6.0, 4.0)])
        notes: list[str] = []
        out = sim.export_machine(db, 960, None, 960, notes)
        self.assertEqual([b[:2] for b in out["background"]], [[180.0, 20 * GIB], [900.0, 30 * GIB]])
        text = " ".join(notes)
        self.assertIn("4 minute(s)", text)
        self.assertIn("gap", text)
        self.assertIn("begin 3.0m after the first build", text)
        notes.clear()
        self.assertIsNone(sim.export_machine(db, 99_000, None, 99_000, notes))  # no rows that far on
        self.assertIn("built-in background", notes[0])

    def test_export_writes_the_machine_from_the_first_build_to_after_the_last_ended(self):
        db = self.metrics()  # the builds before --until (1015) came in from 900, and ended by 3100
        db.execute("CREATE TABLE minute (t INTEGER, cores INTEGER, mem_total INTEGER, mem_available INTEGER, "
                   "builds_mem INTEGER, cpu_busy REAL, builds_cores REAL, builds_mem_avg INTEGER)")
        db.executemany("INSERT INTO minute VALUES (?,?,?,?,?,?,?,?)",
                       [(t, 32, 125 * GIB, 100 * GIB, 0, 6.0, 4.0, 0) for t in range(600, 8000, 60)])
        db.execute("UPDATE minute SET mem_available = ? WHERE t = 3000", (80 * GIB,))  # after --until's end
        path = os.path.join(self.tmp.name, "metrics.db")
        db.commit()  # (a backup waits for the source's open write to end)
        disk = sqlite3.connect(path)
        db.backup(disk)
        disk.close()
        args = sim.argparse.Namespace(db=path, since="900", until="1015", anonymize=True, lead_in=None)
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch("sys.stdout", out), unittest.mock.patch("sys.stderr", err):
            sim.cmd_export(args)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        machine, jobs = lines[0], lines[1:]
        self.assertEqual(jobs[0]["t"], 0.0)  # the machine's steps and the builds share their zero
        steps = {b[0]: b[1] for b in machine["background"]}
        self.assertEqual(min(steps), -60.0)  # the minute the first build came in (900 is in 840's)
        self.assertEqual(steps[3000 - 900], 45 * GIB)  # past --until: builds still running then had it
        self.assertLess(max(steps), 3200 + 3600 - 900)  # an hour past the last end, no more
        self.assertEqual(err.getvalue(), "")

    def test_anonymizing_hashes_option_values(self):
        argv = ["cargo", "--manifest-path=/home/someone/client/Cargo.toml", "--token=hunter2", "-C/home/someone/fw",
                "--password=123456789", "-p123456789", "--token=test", "--token", "424242",
                "--profile=test", "--jobs=8", "-j8", "-j", "8", "-p", "--release", "test", "--", "-"]
        words = sim.anonymous_argv(argv)
        for secret in ("someone", "client", "hunter2", "fw", "123456789", "424242", "--token=test"):
            self.assertNotIn(secret, json.dumps(words))
        self.assertEqual(words[1].split("=")[0], "--manifest-path")
        self.assertTrue(words[3].startswith("-C") and words[3] != argv[3])
        self.assertTrue(words[4].startswith("--o") and words[5].startswith("-p") and words[5] != argv[5])
        self.assertNotIn("password", json.dumps(words))  # (a private option's name is hashed too)
        self.assertEqual(words[0], "cargo")
        self.assertEqual(words[9:16], ["--profile=test", "--jobs=8", "-j8", "-j", "8", "-p", "--release"])
        self.assertNotEqual(words[16], "test")  # after an option, a common word may be its value
        self.assertEqual(words[17:], ["--", "-"])
        hashed = lambda argv: [w != a for w, a in zip(sim.anonymous_argv(argv), argv)]  # noqa: E731
        # Only the subcommands a command starts with keep their names; any word after an option doesn't.
        self.assertEqual(hashed(["cargo", "test", "-p", "test"]), [False, False, False, True])
        self.assertEqual(hashed(["pnpm", "--filter", "build", "test"]), [False, False, True, True])
        self.assertEqual(hashed(["cargo", "test", "--token", "test"]), [False, False, True, True])  # (--token: not a public option)
        self.assertEqual(hashed(["git", "commit", "-m", "test"]), [False, True, False, True])  # (commit: not a public word)
        self.assertEqual(hashed(["python3", "-m", "unittest", "discover", "-s", "tests"]), [False] * 5 + [True])
        self.assertEqual(hashed(["cargo", "+nightly", "check"]), [False, False, False])
        self.assertEqual(hashed(["pnpm", "exec", "vitest", "run", "--shard", "1"]), [False] * 5 + [True])
        self.assertEqual(hashed(["cargo", "build", "--profile", "release"]), [False] * 4)  # (as command keys write it)
        # A long option's name is kept only if it is a common public one: any other is hashed behind
        # its dashes, a private tool's (through a -c script) or a value that looks like one.
        self.assertEqual(hashed(["bash", "-c", "acme-deploy", "--acme-prod-eu"]), [False, False, True, True])
        self.assertTrue(sim.anonymous_argv(["bash", "-c", "x", "--acme-prod-eu"])[3].startswith("--o"))
        self.assertEqual(hashed(["cargo", "test", "--release", "--all-features", "-p"]), [False] * 5)
        self.assertEqual(sim.rank_correlation([1, 1, 2, 3], [5, 5, 6, 7]), 1.0)  # ties share their ranks

    def test_a_replay_is_set_beside_what_really_happened(self):
        jobs = [dict(scenarios.build(i * 5, ("cargo", "test", f"-p{i}"), 4, 300, 2, repo="app"),
                     recorded_wait=float(i * 100)) for i in range(4)]
        jobs.append(dict(scenarios.build(0, ("cargo", "test", "-pw"), 4, 300, 2, repo="app"),
                         recorded_wait=5000.0, warmup=True))  # in the machine before the window: not compared
        summary, _ = sim.simulate(scenario(jobs), CONFIG, BUILDQD, name="buildqd_recorded")
        agent = summary["against_recorded"]["agent"]
        self.assertEqual(agent["builds"], 4)
        self.assertEqual(agent["total_min"][0], 10.0)  # 0 + 100 + 200 + 300 seconds
        self.assertIn("agent wait, recorded / replayed (4)", sim.table(summary))
        self.assertEqual(sim.rank_correlation([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)
        self.assertEqual(sim.rank_correlation([1, 2, 3, 4], [40, 30, 20, 10]), -1.0)
        self.assertIsNone(sim.rank_correlation([1, 2, 3], [5, 5, 5]))
        self.assertEqual(sim.ranks([3.0, 1.0, 3.0]), [2.5, 1.0, 2.5])

    def test_an_exported_trace_replays(self):
        path = os.path.join(self.tmp.name, "trace.jsonl")
        with open(path, "w") as f:
            for entry in sim.export_rows(self.metrics(), None, None, anonymize=True):
                f.write(json.dumps(entry) + "\n")
        summary, _ = sim.simulate(sim.load_scenario(path), CONFIG, BUILDQD, name="buildqd_trace")
        self.assertEqual(summary["builds"], 5)
        self.assertEqual(summary["outcomes"], {"cancelled": 1, "failed": 1, "succeeded": 3})  # cancelled as it was



class LoadBuildqd(SimCase):
    """sim.load_buildqd() handles checkout launchers, stamped LIBDIR, wheels, and legacy single-file scripts."""

    def test_missing_file_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            sim.load_buildqd(os.path.join(ROOT, "bin", "does-not-exist"), "buildqd_missing")

    def test_legacy_script_inside_bin_is_not_mistaken_for_package_launcher(self):
        repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(os.path.join(repo, "bin"))
        os.makedirs(os.path.join(repo, "src", "buildq"))
        for fname in ("__init__.py", "daemon.py"):
            with open(os.path.join(repo, "src", "buildq", fname), "w") as f:
                f.write("raise RuntimeError('should not load src/buildq for legacy monolith')\n")
        legacy = os.path.join(repo, "bin", "buildqd-legacy")
        with open(legacy, "w") as f:
            f.write("MARKER = 'legacy-single-file'\n")
        mod = sim.load_buildqd(legacy, "buildqd_legacy_test")
        self.assertEqual(mod.MARKER, "legacy-single-file")

    def test_stamped_libdir_and_wheel_console_script_load_isolated_packages(self):
        # 1. Stamped LIBDIR launcher pointing at a copied release tree.
        installed = os.path.join(self.tmp.name, "installed")
        rel = os.path.join(installed, "lib", "buildq", "v-1")
        os.makedirs(os.path.join(installed, "bin"))
        os.makedirs(rel)
        import shutil
        shutil.copytree(os.path.join(ROOT, "src", "buildq"), os.path.join(rel, "buildq"))
        cur = os.path.join(installed, "lib", "buildq", "current")
        os.symlink(rel, cur)
        with open(os.path.join(ROOT, "bin", "buildq")) as f:
            launcher_src = f.read().replace("LIBDIR = None", f"LIBDIR = {cur!r}", 1)
        launcher = os.path.join(installed, "bin", "buildq")
        with open(launcher, "w") as f:
            f.write(launcher_src)
        daemon_link = os.path.join(installed, "bin", "buildqd")
        os.symlink("buildq", daemon_link)

        sentinel = object()
        sys.modules["buildqd_iso_test"] = sentinel
        try:
            pkg = sim.load_buildqd(daemon_link, "buildqd_iso_test")
            self.assertIs(sys.modules.get("buildqd_iso_test"), sentinel)
            self.assertFalse(any(k.startswith("buildqd_iso_test.") for k in sys.modules))
            self.assertTrue(hasattr(pkg, "Daemon"))
            with self.assertRaises(AttributeError):
                pkg.Daemon = None
        finally:
            sys.modules.pop("buildqd_iso_test", None)

        # 2. Wheel-style console scripts: both absolute shebang (venv site-packages) and pip's
        # `#!/bin/sh` multiline `'''exec'` wrapper (editable `.pth` install), verified while
        # PYTHONPATH and CWD point at competing `buildq` trees.
        pyver = f"python{sys.version_info.major}.{sys.version_info.minor}"

        def make_venv(name, marker, *, editable=False, sh_wrapper=False):
            venv = os.path.join(self.tmp.name, name)
            os.makedirs(os.path.join(venv, "bin"))
            site_dir = os.path.join(venv, "lib", pyver, "site-packages")
            os.makedirs(site_dir)
            with open(os.path.join(venv, "pyvenv.cfg"), "w") as f:
                f.write("include-system-site-packages = false\n")
            vpy = os.path.join(venv, "bin", "python")
            os.symlink(sys.executable, vpy)
            if editable:
                pkg_parent = os.path.join(venv, "editable_src")
                pkg_dir = os.path.join(pkg_parent, "buildq")
                shutil.copytree(os.path.join(ROOT, "src", "buildq"), pkg_dir)
                with open(os.path.join(site_dir, "buildq_editable.pth"), "w") as f:
                    f.write(pkg_parent + "\n")
            else:
                pkg_dir = os.path.join(site_dir, "buildq")
                shutil.copytree(os.path.join(ROOT, "src", "buildq"), pkg_dir)
            with open(os.path.join(pkg_dir, "daemon.py"), "a") as f:
                f.write(f"\nSIM_MARKER = {marker!r}\n")
            console = os.path.join(venv, "bin", "buildqd")
            if sh_wrapper:
                header = f"#!/bin/sh\n'''exec' '{vpy}' \"$0\" \"$@\"\n' '''\n"
            else:
                header = f"#!{vpy}\n"
            with open(console, "w") as f:
                f.write(f"{header}from buildq.daemon import main\nif __name__ == '__main__':\n    main()\n")
            return console, os.path.realpath(pkg_dir)

        console_abs, pkg_abs = make_venv("venv-abs", "from-venv-abs")
        console_sh, pkg_sh = make_venv("venv-sh [1]", "from-venv-sh", editable=True, sh_wrapper=True)
        competing = os.path.join(self.tmp.name, "competing")
        shutil.copytree(os.path.join(ROOT, "src", "buildq"), os.path.join(competing, "buildq"))
        with open(os.path.join(competing, "buildq", "daemon.py"), "a") as f:
            f.write("\nSIM_MARKER = 'from-competing'\n")
        old_cwd = os.getcwd()
        try:
            os.chdir(os.path.join(ROOT, "src"))
            with unittest.mock.patch.dict(os.environ, {"PYTHONPATH": competing}):
                p_abs = sim.load_buildqd(console_abs, "buildqd_wheel_abs")
                p_sh = sim.load_buildqd(console_sh, "buildqd_wheel_sh")
        finally:
            os.chdir(old_cwd)
        self.assertEqual(p_abs.SIM_MARKER, "from-venv-abs")
        self.assertEqual(os.path.dirname(os.path.realpath(p_abs._mods["daemon"].__file__)), pkg_abs)
        self.assertEqual(p_sh.SIM_MARKER, "from-venv-sh")
        self.assertEqual(os.path.dirname(os.path.realpath(p_sh._mods["daemon"].__file__)), pkg_sh)
        self.assertNotIn("buildqd_wheel_abs", sys.modules)
        self.assertNotIn("buildqd_wheel_sh", sys.modules)

        # 3. Prefix fallback rejects ambiguous multi-version site-packages and escapes glob chars.
        ambig = os.path.join(self.tmp.name, "ambig [2]")
        os.makedirs(os.path.join(ambig, "bin"))
        for ver in ("python3.11", "python3.12"):
            shutil.copytree(os.path.join(ROOT, "src", "buildq"),
                            os.path.join(ambig, "lib", ver, "site-packages", "buildq"))
        ambig_console = os.path.join(ambig, "bin", "buildqd")
        with open(ambig_console, "w") as f:
            f.write("#!/usr/bin/env python3\nfrom buildq.daemon import main\n")
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            sim.load_buildqd(ambig_console, "buildqd_ambig")

    def test_package_without_tools_module_loads_and_honors_head_only_grant_tools(self):
        # Simulate comparing pre-tools-registry `base` (no tools.py) alongside `head` (with tools.py).
        import shutil
        base_repo = os.path.join(self.tmp.name, "base-repo")
        os.makedirs(os.path.join(base_repo, "bin"))
        pkg_dir = os.path.join(base_repo, "src", "buildq")
        shutil.copytree(os.path.join(ROOT, "src", "buildq"), pkg_dir)
        os.remove(os.path.join(pkg_dir, "tools.py"))
        # Minimal stand-ins so commands/scheduler don't need tools.py (like af1fb2a).
        with open(os.path.join(pkg_dir, "commands.py"), "w") as f:
            f.write("SHELLS = {'bash'}\nINTERPRETERS = {'python3'}\n"
                    "def _tool_and_args(argv): return (argv[0] if argv else ''), argv[1:]\n"
                    "def cargo_cold(argv, cwd, env): return False\n")
        for mod_name in ("config", "machine", "history", "metrics", "runners", "ticket", "supervisor", "github", "scheduler", "daemon"):
            with open(os.path.join(pkg_dir, f"{mod_name}.py"), "w") as f:
                f.write("pass\n")
        shutil.copy(os.path.join(ROOT, "bin", "buildq"), os.path.join(base_repo, "bin", "buildq"))
        os.symlink("buildq", os.path.join(base_repo, "bin", "buildqd"))
        base_pkg = sim.load_buildqd(os.path.join(base_repo, "bin", "buildqd"), "buildqd_no_tools")
        self.assertNotIn("tools", base_pkg._mods)
        self.assertFalse(hasattr(base_pkg, "HONORS_GRANT_TOOLS"))

        # Verify Simulation.honors_grant consults head's honors_grant_tool (supporting new tools)
        # while falling back to historical GRANT_TOOLS when base lacks tools.py.
        state = os.path.join(self.tmp.name, "hg")
        os.makedirs(state)
        s = sim.Simulation(scenario([]), CONFIG, BUILDQD, state, name="buildqd_hg")
        t = type("T", (), {"argv": ["zig", "build"], "jobserver": None})()
        self.assertTrue(s.honors_grant(t))  # head's tools.py honors `zig build`
        # Invocation-aware grant detection: non-build zig, uv run <non-global-env tool>, and explicit worker overrides do NOT honor grants.
        self.assertFalse(s.honors_grant(type("T", (), {"argv": ["zig", "test", "a.zig"], "jobserver": None})()))
        self.assertFalse(s.honors_grant(type("T", (), {"argv": ["zig", "build", "-j4"], "jobserver": None})()))
        self.assertFalse(s.honors_grant(type("T", (), {"argv": ["uv", "run", "pytest", "-n", "8"], "jobserver": None})()))
        self.assertFalse(s.honors_grant(type("T", (), {"argv": ["uv", "run", "zig", "build", "test"], "jobserver": None})()))
        self.assertTrue(s.honors_grant(type("T", (), {"argv": ["uv", "run", "cargo", "test"], "jobserver": None})()))
        self.assertTrue(s.honors_grant(type("T", (), {"argv": ["uv", "build"], "jobserver": None})()))
        self.assertFalse(s.honors_grant(type("T", (), {"argv": ["cmake", "--build", "out", "-j", "8"], "jobserver": None})()))
        self.assertFalse(s.honors_grant(type("T", (), {"argv": ["ctest", "-j8"], "jobserver": None})()))
        self.assertFalse(s.honors_grant(type("T", (), {"argv": ["gradle", "--max-workers=8", "test"], "jobserver": None})()))
        t_other = type("T", (), {"argv": ["custom-cc", "build"], "jobserver": None})()
        self.assertFalse(s.honors_grant(t_other))
        s.mod.patch("honors_grant_for", lambda name, _args=None: name == "custom-cc")
        self.assertTrue(s.honors_grant(t_other))
        s.mod = base_pkg
        self.assertFalse(s.honors_grant(t))  # pre-registry base uses frozen GRANT_TOOLS
        self.assertTrue(s.honors_grant(type("T", (), {"argv": ["cargo", "build"], "jobserver": None})()))


class Baselines(SimCase):
    """BaselineSimulation ('none' and 'slots:N') and `sim.py baselines` compare buildq apples-to-apples."""

    def test_parse_policy(self):
        self.assertEqual(sim.parse_policy("buildq"), ("buildq", None, "buildq"))
        self.assertEqual(sim.parse_policy("none"), ("none", None, "no queue"))
        self.assertEqual(sim.parse_policy("no-queue"), ("none", None, "no queue"))
        self.assertEqual(sim.parse_policy("slots:1"), ("slots:1", 1, "1 slot"))
        self.assertEqual(sim.parse_policy("slots:4"), ("slots:4", 4, "4 slots"))
        for bad in ("", "slots:0", "slots:-2", "slots:abc", "fifo"):
            with self.assertRaises(ValueError):
                sim.parse_policy(bad)

    def test_no_queue_oom_kills_when_builds_exceed_machine_memory(self):
        # 6x 20G builds on an 80G machine (0 background) -> no queue OOMs; 2 slots & buildq succeed.
        jobs = [scenarios.build(i, ("cargo", "build", "-p", f"c{i}"), 20, 120, 4, shape=(1.0,) * 10,
                                repo="app", caller=f"s{i}", workspace=f"w{i}", history=True)
                for i in range(6)]
        sc = scenario(jobs, mem_total=80 * GIB, background_mem=0)
        noq, _ = sim.simulate_baseline(sc, "none", CONFIG, BUILDQD, name="bq_bl_noq")
        slots2, _ = sim.simulate_baseline(sc, "slots:2", CONFIG, BUILDQD, name="bq_bl_s2")
        bq, _ = sim.simulate(sc, CONFIG, BUILDQD, name="bq_bl_bq")
        self.assertGreater(noq["oom_kills"]["machine"], 0)
        self.assertLess(noq["outcomes"].get("succeeded", 0), 6)
        self.assertEqual((slots2["oom_kills"]["machine"], slots2["outcomes"]), (0, {"succeeded": 6}))
        self.assertEqual((bq["oom_kills"]["machine"], bq["outcomes"]), (0, {"succeeded": 6}))

    def test_fixed_slots_respect_concurrency_and_workspace_locks(self):
        # 3 builds sharing one workspace serialize even under 'none'; 3 distinct builds under slots:2 run 2 then 1.
        shared = [scenarios.build(i, ("cargo", "build"), 2, 60, 2, repo="app", caller=f"s{i}",
                                  workspace="shared-ws") for i in range(3)]
        _, s_shared = sim.simulate_baseline(scenario(shared), "none", CONFIG, BUILDQD, name="bq_bl_ws")
        starts = sorted(r["first_start"] for r in s_shared.records.values())
        self.assertEqual(starts, [0.0, 60.0, 120.0])

        distinct = [scenarios.build(0, ("cargo", "build", "-p", f"c{i}"), 2, 60, 2, repo="app",
                                    caller=f"s{i}", workspace=f"w{i}") for i in range(3)]
        _, s_slots = sim.simulate_baseline(scenario(distinct), "slots:2", CONFIG, BUILDQD, name="bq_bl_cap")
        starts = sorted(r["first_start"] for r in s_slots.records.values())
        self.assertEqual(starts, [0.0, 0.0, 60.0])

    def test_baseline_is_deterministic_and_cmd_baselines_renders_markdown_and_json(self):
        sc = scenarios.burst()
        a, _ = sim.simulate_baseline(sc, "slots:4", CONFIG, BUILDQD, name="bq_bl_det1")
        b, _ = sim.simulate_baseline(sc, "slots:4", CONFIG, BUILDQD, name="bq_bl_det2")
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))

        out_md = io.StringIO()
        args_md = sim.argparse.Namespace(
            scenario=["burst", "ci-behind-agents"], policies="none,slots:4,buildq",
            config=CONFIG, buildqd=BUILDQD, json=False, summary_file=None,
            seed_history=False, no_background=False,
        )
        with unittest.mock.patch("sys.stdout", out_md):
            self.assertEqual(sim.cmd_baselines(args_md), 0)
        text = out_md.getvalue()
        self.assertIn("Totals across 2 scenarios (22 builds)", text)
        self.assertIn("| no queue |", text)
        self.assertIn("| 4 slots |", text)
        self.assertIn("| buildq |", text)

        out_json = io.StringIO()
        args_json = sim.argparse.Namespace(
            scenario=["burst"], policies="none,buildq",
            config=CONFIG, buildqd=BUILDQD, json=True, summary_file=None,
            seed_history=False, no_background=False,
        )
        with unittest.mock.patch("sys.stdout", out_json):
            self.assertEqual(sim.cmd_baselines(args_json), 0)
        payload = json.loads(out_json.getvalue())
        self.assertEqual(payload["policies"], ["none", "buildq"])
        self.assertEqual(payload["totals"]["buildq"]["succeeded"], 10)

    def test_charts_renders_valid_svg_for_dark_and_light(self):
        import xml.etree.ElementTree as ET
        import charts  # bench/ is on sys.path via tests/test_sim.py

        # Minimal synthetic baselines payload matching `sim.py baselines --json`
        def sc_entry(ok, builds, oom, ci_to, ci_p50, makespan):
            return {
                "builds": builds,
                "outcomes": {"succeeded": ok},
                "oom_kills": {"own_cap": 0, "machine": oom},
                "ci_timed_out": ci_to,
                "wait": {"ci": {"p50": ci_p50}},
                "makespan_s": makespan,
            }

        data = {
            "policies": ["none", "slots:2", "slots:4", "slots:6", "buildq"],
            "totals": {
                "none": {"builds": 132, "succeeded": 114, "oom_kills": 18, "ci_timed_out": 0, "least_free_gib": 0.2, "below_floor_s": 4397},
                "slots:2": {"builds": 132, "succeeded": 98, "oom_kills": 0, "ci_timed_out": 34, "least_free_gib": 58.9, "below_floor_s": 0},
                "slots:4": {"builds": 132, "succeeded": 124, "oom_kills": 0, "ci_timed_out": 8, "least_free_gib": 23.3, "below_floor_s": 0},
                "slots:6": {"builds": 132, "succeeded": 127, "oom_kills": 1, "ci_timed_out": 4, "least_free_gib": 0.1, "below_floor_s": 2146},
                "buildq": {"builds": 132, "succeeded": 132, "oom_kills": 0, "ci_timed_out": 0, "least_free_gib": 23.4, "below_floor_s": 0},
            },
            "scenarios": {
                "mixed-day": {p: sc_entry(75, 75, 0, 0, 7 if p == "buildq" else 990, 12000) for p in ("none", "slots:2", "slots:4", "slots:6", "buildq")},
                "ci-behind-agents": {p: sc_entry(12, 12, 0, 0, 294 if p == "buildq" else 2052, 5400) for p in ("none", "slots:2", "slots:4", "slots:6", "buildq")},
                "ci-behind-overdue": {p: sc_entry(13, 13, 0, 0, 678 if p == "buildq" else 3000, 8280) for p in ("none", "slots:2", "slots:4", "slots:6", "buildq")},
                "outgrows-estimate": {p: sc_entry(22, 22, 0, 0, 0, 3720 if p == "buildq" else 4230) for p in ("none", "slots:2", "slots:4", "slots:6", "buildq")},
                "burst": {p: sc_entry(10, 10, 0, 0, 0, 2400) for p in ("none", "slots:2", "slots:4", "slots:6", "buildq")},
            },
        }
        for mode in ("dark", "light"):
            ov = charts.render_overview(data, mode)
            sc = charts.render_scenarios(data, mode)
            self.assertEqual(ET.fromstring(ov).tag, "{http://www.w3.org/2000/svg}svg")
            self.assertEqual(ET.fromstring(sc).tag, "{http://www.w3.org/2000/svg}svg")
            self.assertIn("132/132", ov)
            self.assertIn("7s (141x vs 4 slots)", sc)


if __name__ == "__main__":
    unittest.main()
