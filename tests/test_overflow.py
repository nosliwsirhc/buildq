"""CI overflow is advisory only. Use a synthetic clock, never the installed daemon."""

import os
import sys
import unittest
from unittest import mock

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import DaemonCase, GIB
from buildq import client, common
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
