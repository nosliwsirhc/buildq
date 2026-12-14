"""CI placement for new jobs. Use a synthetic clock, never the installed daemon."""

import io
import json
import os
import select
import socket
import subprocess
import time
from contextlib import redirect_stdout
import sys
import unittest
from unittest import mock

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import DaemonCase, GIB
from buildq import client, common, peers
from buildq.overflow import OverflowTrial


class OverflowTests(unittest.TestCase):
    def setUp(self):
        self.trial = OverflowTrial()

    def sample(self, start, stop, waiting):
        for second in range(start, stop):
            self.trial.observe(second, waiting)

    def test_sustained_pressure_only_and_one_offer_per_five_minutes(self):
        with mock.patch.object(common, "log") as log:
            self.sample(0, 179, 2)
            self.assertEqual(self.trial.probe(179, 2), "local")
            self.trial.observe(180, 2)
            self.assertEqual(self.trial.probe(180, 2), "would use Blacksmith")
            self.assertEqual(self.trial.probe(180, 2), "local (cooldown)")
            self.sample(181, 479, 4)
            self.assertEqual(self.trial.probe(479, 4), "local (cooldown)")
            self.assertEqual(self.trial.probe(480, 4), "would use Blacksmith")
            self.assertEqual(sum("dry run on" in c.args[0] for c in log.call_args_list), 1)

    def test_a_dip_blocks_an_offer_without_disarming_the_trial(self):
        self.sample(0, 200, 2)
        self.assertEqual(self.trial.probe(200, 1), "local")
        self.assertTrue(self.trial.active)
        self.assertEqual(self.trial.probe(201, 2), "would use Blacksmith")

    def test_only_a_numeric_actions_run_id_reaches_the_log(self):
        with mock.patch.object(common, "log") as log:
            self.trial.probe(0, 0, "12345")
            self.assertIn("Actions run 12345", log.call_args.args[0])
            self.trial.probe(1, 0, "12345\ninvalid")
            self.assertIn("manual", log.call_args.args[0])
            self.assertNotIn("invalid", log.call_args.args[0])

    def test_clear_at_zero_hold_local_then_rearm(self):
        self.sample(0, 200, 2)
        self.sample(200, 600, 1)
        self.sample(600, 900, 0)
        self.assertTrue(self.trial.active)
        self.trial.observe(900, 0)
        self.assertFalse(self.trial.active)
        self.sample(901, 1199, 2)
        self.assertEqual(self.trial.probe(1199, 2), "local")
        self.trial.observe(1200, 2)
        self.assertEqual(self.trial.probe(1200, 2), "would use Blacksmith")

    def test_stale_observation_cannot_recommend_overflow(self):
        self.sample(0, 181, 2)
        for second in range(181, 187):
            self.assertEqual(self.trial.probe(second, 0), "local")
        self.assertEqual(self.trial.sampled, 180)
        self.assertEqual(self.trial.probe(187, 2), "local")
        self.assertFalse(self.trial.active)

    def test_old_or_missing_daemon(self):
        for reply in (None, {"type": "error", "error": "unexpected op"}, {"type": "overflow_trial"}):
            with mock.patch.object(client, "request", return_value=reply), mock.patch.object(client, "note"):
                self.assertEqual(client.main(["overflow", "--dry-run"]), 75)


class CapacityTests(DaemonCase):
    def check_resize(self, *, transfer=False, scale=True, mem_cores=2):
        # A two-core build needs 2 GiB. At eight cores it can reserve 6 GiB
        # more, leaving only 2 GiB of the 8 GiB available at the last sample.
        d, m = self.daemon, self.machine
        d.cfg.scale_mem_with_cores = "always" if scale else "never"
        grows = scale and mem_cores < 8
        if transfer:
            donor = self.submit()
            donor.elastic, donor.cores_now = True, float(donor.granted)
        m.busy = m.busy_now = m.ncpu - 2
        t = self.submit(("cargo", "test"), env={"GITHUB_ACTIONS": "true", "RUNNER_NAME": "ci"} if transfer else {})
        self.assertEqual(t.granted, 2)
        t.elastic, t.cores_now, t.want = True, 2.0, 8
        t.mem_cores, t.mem_base, t.est_mem = mem_cores, 2 * GIB, 2 * GIB
        m.busy = m.busy_now = m.ncpu if transfer else m.ncpu - 6
        m.mem_available = d.cfg.mem_floor + sum(job.est_mem for job in d.active()) + 8 * GIB
        d.schedule(self.now + 120)
        d.overflow.observe(100, 0)
        self.assertEqual(d.peer_capacity(100, 1, 4096), "ready")
        self.assertEqual(d.peer_capacity(100, 1, 16384), "busy")

        d.rebalance(self.now + 120)
        if transfer:
            self.assertEqual(donor.granted, 2)
        self.assertEqual(t.granted, 8)
        self.assertEqual(t.est_mem, (8 if grows else 2) * GIB)
        self.assertEqual(d.peer_capacity(100, 1, 4096), "unknown" if grows else "ready")
        self.assertEqual(d.peer_capacity(100, 1, 16384), "busy")
        self.assertEqual(d.peer_capacity(100, 1, 1024), "unknown" if grows else "ready")
        d.rebalance(self.now + 120)  # A no-op pass cannot refresh a stale budget.
        self.assertEqual(d.peer_capacity(100, 1, 4096), "unknown" if grows else "ready")
        d.schedule(self.now + 121)
        self.assertEqual(d.budget["free_mem"], (2 if grows else 8) * GIB)
        self.assertEqual(d.peer_capacity(101, 1, 4096), "busy" if grows else "ready")
        self.assertEqual(d.peer_capacity(101, 1, 1024), "ready")

    def test_peer_waits_for_fresh_budget_after_idle_core_growth(self):
        self.check_resize()

    def test_peer_waits_for_fresh_budget_after_transfer_to_ci(self):
        self.check_resize(transfer=True)

    def test_peer_stays_eligible_when_more_cores_cost_no_memory(self):
        self.check_resize(scale=False)

    def test_peer_stays_eligible_when_a_transfer_costs_no_memory(self):
        self.check_resize(transfer=True, scale=False)

    def test_peer_stays_eligible_when_estimate_already_covers_eight_cores(self):
        self.check_resize(mem_cores=8)

    def test_expired_probe_cannot_consume_an_offer(self):
        conn = mock.Mock()
        for deadline in (0, None, True, float("inf"), float("nan")):
            self.daemon.handle_message({"op": "overflow_trial", "deadline": deadline}, conn, self.now)
            self.assertEqual(conn.send.call_args.args[0]["type"], "error")
            self.assertIsNone(self.daemon.overflow.last)

    def test_max_jobs_counts_only_with_a_resource_shortage(self):
        self.daemon.cfg.max_jobs = 1
        self.submit(cores=1)
        t = self.submit(cores=1)
        self.assertEqual(t.reason_cat, "max-jobs")
        self.assertEqual(self.daemon.capacity_waits(), 0)
        self.machine.busy = self.machine.ncpu
        self.daemon.schedule(self.now + 1)
        self.assertEqual(self.daemon.capacity_waits(), 1)
        self.machine.busy = 0
        self.machine.mem_available = 15 * GIB
        self.daemon.schedule(self.now + 2)
        self.assertEqual((t.reason_cat, t.short_by), ("max-jobs", 0))
        self.assertEqual(self.daemon.capacity_waits(), 1)
        self.machine.mem_available = 100 * GIB
        self.daemon.schedule(self.now + 3)
        self.assertEqual(self.daemon.capacity_waits(), 0)

    def test_only_queued_cpu_and_memory_waits_count(self):
        running, t = self.submit(), self.submit()
        running.reason_cat = "memory"
        t.state = "queued"
        for reason in ("cpu", "cpu-pressure", "memory", "memory-pressure"):
            t.reason_cat = reason
            self.assertEqual(self.daemon.capacity_waits(), 1, reason)
        for reason in ("disk", "workspace", "held", "paused", "max-jobs", "restart", ""):
            t.reason_cat = reason
            self.assertEqual(self.daemon.capacity_waits(), 0, reason)
        t.reason_cat = "held"
        for t.held_for in ("memory", "cores"):
            self.assertEqual(self.daemon.capacity_waits(), 1)
        self.daemon.paused = {"reason": "maintenance"}
        self.assertEqual(self.daemon.capacity_waits(), 0)


class ChoiceTests(DaemonCase):
    actions = {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"}
    options = ["--peer", "lab=ci@lab.example", "--hosted", "github"]

    def setUp(self):
        super().setUp()
        now = time.monotonic()
        for i in range(181):
            self.daemon.overflow.observe(now - 180 + i, 2)
        self.waiting = 2
        self.daemon.capacity_waits = lambda: self.waiting

    def request(self, msg, **kwargs):
        conn = mock.Mock()
        self.daemon.handle_message(msg, conn, self.now)
        return conn.send.call_args.args[0]

    def invoke(self, *args, env=None, code=0, request=None):
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.actions if env is None else env, clear=True), redirect_stdout(output), \
                mock.patch.object(client, "request", side_effect=request or self.request), mock.patch.object(client, "note"):
            self.assertEqual(client.main(["overflow", *args]), code)
        return output.getvalue().strip()

    def test_independent_dry_and_live_limits_and_status(self):
        with mock.patch.object(peers, "check", return_value="ready") as check:
            self.assertEqual(self.invoke("--dry-run", *self.options), "would use peer-lab")
            self.assertEqual(self.invoke("--live", *self.options), "peer-lab")
            self.assertEqual(self.invoke("--live", *self.options), "local")
            self.assertEqual(check.call_count, 2)
            host, payload, identity, _ = check.call_args.args
            self.assertIsNone(identity)
            self.assertEqual(host, "ci@lab.example")
            self.assertEqual(json.loads(payload), {"jsonrpc": "2.0", "id": 1, "method": "buildq.capacity.v1",
                             "params": {"os": "linux", "arch": "x64", "cores": 2, "memory_mib": 4096}})
        trial = self.daemon.overview(self.now)["overflow_trial"]
        self.assertEqual((trial["last"], trial["last_live"]), ("would use peer-lab", "local"))

    def test_live_never_inherits_the_legacy_rental_default(self):
        self.assertEqual(self.invoke("--dry-run"), "would use Blacksmith")
        self.assertEqual(self.invoke("--live"), "local")
        self.assertEqual(self.invoke("--live", "--hosted", "blacksmith"), "blacksmith")

    def test_trusted_workflow_must_opt_in_and_retries_stay_local(self):
        with mock.patch.object(peers, "check") as check:
            for env in ({}, dict(self.actions, GITHUB_RUN_ATTEMPT="2"), dict(self.actions, GITHUB_RUN_ID="x")):
                self.assertEqual(self.invoke("--live", *self.options, env=env), "local")
            self.waiting = 1
            self.assertEqual(self.invoke("--live", *self.options), "local")
            check.assert_not_called()

    def test_recheck_after_ssh_and_concurrent_probe(self):
        def clears(*_):
            self.waiting = 0
            return "busy"

        with mock.patch.object(peers, "check", side_effect=clears):
            self.assertEqual(self.invoke("--live", *self.options), "local")
        self.waiting = 2
        trial = self.daemon.overflow
        now = time.monotonic()
        self.assertIsNone(trial.decide(now, 2, "1", True, None))
        self.assertIsNone(trial.decide(now, 2, "2", True, None))
        self.assertEqual(trial.decide(now, 2, "2", True, "github"), "github")
        self.assertEqual(trial.decide(now, 2, "1", True, "github"), "local")

    def test_unknown_cannot_rent_and_busy_may_rent(self):
        with mock.patch.object(peers, "check", return_value="unknown"):
            self.assertEqual(self.invoke("--live", *self.options), "local")
        with mock.patch.object(peers, "check", return_value="busy"):
            self.assertEqual(self.invoke("--live", "--peer", "lab=lab"), "local")
            self.assertEqual(self.invoke("--live", *self.options), "github")

    def test_unavailable_or_unrequested_target_fails_closed(self):
        for reply in (None, {"type": "error"}, {"type": "overflow_choice"},
                      {"type": "overflow_choice", "choice": "github", "decision": "github"}):
            self.assertEqual(self.invoke("--live", "--hosted", "blacksmith", code=75,
                                         request=lambda *a, **kw: reply), "local")

    def test_trial_has_a_separate_allowance(self):
        self.assertEqual(self.invoke("--dry-run", "--hosted", "github"), "would use GitHub")
        self.assertEqual(self.invoke("--dry-run"), "would use Blacksmith")

    def test_peer_capacity_only_from_fresh_matching_budget(self):
        self.waiting = 0
        self.daemon.schedule(self.now)
        now = time.monotonic()
        capacity = self.daemon.peer_capacity
        self.assertEqual(capacity(now, 2, 4096), "ready")
        self.assertEqual(capacity(now, 100, 4096), "busy")
        self.assertEqual(capacity(now, 2, 128 * 1024), "busy")
        self.machine.psi_mem = self.daemon.cfg.mem_psi_block + 1
        self.assertEqual(capacity(now, 2, 4096), "ready")  # high PSI without scarcity
        self.machine.mem_available = 16 * GIB
        self.daemon.schedule(self.now)
        self.assertEqual(capacity(now, 2, 4096), "busy")
        self.machine.psi_mem = 0
        self.waiting = 1
        self.assertEqual(capacity(now, 2, 4096), "busy")
        self.waiting = 0
        self.daemon.budget["held_mem"] = 4 * GIB
        self.assertEqual(capacity(now, 2, 4096), "busy")
        self.assertEqual(capacity(now + 6, 2, 4096), "unknown")
        self.daemon.paused = {}
        self.assertEqual(capacity(now, 2, 4096), "unknown")

    def test_responder_discloses_only_readiness(self):
        self.waiting = 0
        self.daemon.schedule(self.now)
        query = {"jsonrpc": "2.0", "id": 1, "method": peers.METHOD,
                 "params": dict(peers.PLATFORM, cores=2, memory_mib=4096)}
        line = (json.dumps(query) + "\n").encode()
        with mock.patch.object(peers.platform, "system", return_value="Darwin"):
            self.assertEqual(peers.answer(line, None)["result"], "unknown")
        for state in ("ready", "busy", "unknown"):
            rx, tx = socket.socketpair()
            self.addCleanup(rx.close)
            self.addCleanup(tx.close)
            tx.sendall(line)
            with mock.patch.object(peers.platform, "machine", return_value="x86_64"), \
                    mock.patch.object(peers.platform, "system", return_value="Linux"), \
                    mock.patch.object(peers, "runner_status", return_value=state), \
                    mock.patch.object(sys, "stdin", rx):
                self.assertEqual(json.loads(self.invoke("--capacity")), {"jsonrpc": "2.0", "id": 1, "result": state})
        query["params"]["arch"] = "other"
        self.assertEqual(peers.answer(json.dumps(query).encode(), None)["result"], "unknown")
        query["params"]["cores"] = 65537
        self.assertEqual(peers.answer(json.dumps(query).encode(), None)["error"]["code"], -32602)
        query["params"]["cores"] = True
        for bad in (json.dumps(query).encode(), b"invalid", b"x" * 2048):
            self.assertIn("error", peers.answer(bad, None))


class PeerTests(unittest.TestCase):
    def test_listener_and_worker(self):
        for names, state in (([], "unknown"), (["Runner.Listener"], "ready"),
                             (["Runner.Listener", "Runner.Worker"], "busy"),
                             (["Runner.Listener", "Runner.Listener"], "unknown")):
            with mock.patch.object(peers.machine, "own_pids", return_value=range(len(names))), \
                    mock.patch.object(os, "readlink", side_effect=names):
                self.assertEqual(peers.runner_status(), state)

    def test_owned_order_and_unknown(self):
        machines = peers.parse_peers(["a=one", "b=two"])
        for first, second, expected in (("ready", "ready", "peer-a"), ("unknown", "ready", "peer-b"),
                                        ("unknown", "busy", "local"), ("busy", "busy", "github")):
            with mock.patch.object(peers, "check", side_effect=lambda host, data, identity, cancel: first if host == "one" else second):
                self.assertEqual(peers.choose(machines, "github", 1, 1024)[0], expected)

    def test_cancel_remaining_checks_after_first_ready(self):
        cancelled = []

        def check(host, data, identity, cancel):
            if host == "one":
                return "ready"
            cancelled.append(bool(select.select([cancel], [], [], 2)[0]))
            return "unknown"

        with mock.patch.object(peers, "check", side_effect=check):
            result = peers.choose({"peer-a": "one", "peer-b": "two"}, "github", 1, 1024)
        self.assertEqual(result, ("peer-a", False))
        self.assertEqual(cancelled, [True])

    def test_cancelled_or_empty_identity_never_starts_ssh(self):
        rx, tx = socket.socketpair()
        with rx, tx, mock.patch.object(subprocess, "Popen") as start:
            self.assertEqual(peers.check("lab", b"query", "  "), "unknown")
            tx.shutdown(socket.SHUT_WR)
            self.assertEqual(peers.check("lab", b"query", cancel=rx), "unknown")
            start.assert_not_called()

    def test_partial_line_deadline(self):
        rx, tx = socket.socketpair()
        with rx, tx, mock.patch.object(time, "monotonic", side_effect=[0, 1, 3]):
            tx.sendall(b'{"jsonrpc":')
            self.assertEqual(peers.read_query(rx.fileno()), b"")

    def test_invalid_options_even_outside_actions(self):
        for args in (["--live", "--peer", "A=one"], ["--capacity", "--hosted", "github"],
                     ["--live", "--peer", "a=host", "--identity", ""],
                     ["--dry-run", "--peer", "a=host", "--identity", os.devnull],
                     ["--dry-run", "--cores", "1"], ["--live", "--peer", "a=host", "--cores", "65537"]):
            with mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit) as exc:
                client.main(["overflow", *args])
            self.assertEqual(exc.exception.code, 2)

    def test_reject_ambiguous_or_unsafe_peers(self):
        for entries in (["a=-host"], ["a=host foo"], ["a=host;cmd"], ["A=b"], ["a=b", "a=c"],
                        ["a=b", "b=c", "c=d", "d=e", "e=f"]):
            with self.assertRaises(ValueError):
                peers.parse_peers(entries)

    def test_ssh_envelope_and_size_limits_without_network(self):
        popen = subprocess.Popen
        good = b'{"jsonrpc":"2.0","id":1,"result":"busy"}\n'
        for data, expected in ((good, "busy"), (good + good, "unknown"), (b"x" * 2048, "unknown"),
                               (good.replace(b"1", b"true"), "unknown"), (b"invalid\n", "unknown"),
                               (good.replace(b"busy", b"github"), "unknown")):
            def fake(argv, **kw):
                self.assertEqual(argv[-3:], ["--", "lab", "buildq overflow --capacity"])
                self.assertFalse(kw["start_new_session"])
                self.assertIsNone(kw["preexec_fn"])
                self.assertIn("-oStrictHostKeyChecking=yes", argv)
                self.assertIn("-oIdentitiesOnly=yes", argv)
                self.assertIn("-oUpdateHostKeys=no", argv)
                self.assertEqual(argv[argv.index("-i") + 1], "/keys/peer")
                return popen([sys.executable, "-c", "import sys;sys.stdin.read();sys.stdout.buffer.write("
                              + repr(data) + ")"], **kw)
            with mock.patch.object(subprocess, "Popen", side_effect=fake):
                self.assertEqual(peers.check("lab", b"query\n", "/keys/peer"), expected)
