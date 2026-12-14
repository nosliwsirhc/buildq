"""CI overflow is advisory only. Use a synthetic clock, never the installed daemon."""

import os
import sys
import unittest
from unittest import mock

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import DaemonCase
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
            self.assertEqual(self.trial.probe(180, 2), "would use Blacksmith")
            self.assertEqual(self.trial.probe(180, 2), "local (cooldown)")
            self.sample(181, 479, 4)
            self.assertEqual(self.trial.probe(479, 4), "local (cooldown)")
            self.assertEqual(self.trial.probe(480, 4), "would use Blacksmith")
            self.assertEqual(sum("dry run on" in c.args[0] for c in log.call_args_list), 1)

    def test_a_dip_requires_fresh_pressure_even_while_active(self):
        self.sample(0, 200, 2)
        self.assertEqual(self.trial.probe(200, 1), "local")
        self.sample(201, 380, 2)
        self.assertTrue(self.trial.active)
        self.assertEqual(self.trial.probe(380, 2), "local")
        self.assertEqual(self.trial.probe(381, 2), "would use Blacksmith")

    def test_clear_at_zero_hold_local_then_rearm(self):
        self.sample(0, 200, 2)
        self.sample(200, 600, 1)
        self.sample(600, 900, 0)
        self.assertTrue(self.trial.active)
        self.trial.observe(900, 0)
        self.assertFalse(self.trial.active)
        self.sample(901, 1199, 2)
        self.assertEqual(self.trial.probe(1199, 2), "local")
        self.assertEqual(self.trial.probe(1200, 2), "would use Blacksmith")

    def test_stale_observation_cannot_recommend_overflow(self):
        self.sample(0, 181, 2)
        self.assertEqual(self.trial.probe(200, 2), "local")
        self.assertFalse(self.trial.active)

    def test_old_or_missing_daemon(self):
        for reply in (None, {"type": "error", "error": "unexpected op"}):
            with mock.patch.object(client, "request", return_value=reply), mock.patch.object(client, "note"):
                self.assertEqual(client.main(["overflow", "--dry-run"]), 75)


class CapacityTests(DaemonCase):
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
        t.reason_cat = "memory"
        self.daemon.paused = {"reason": "maintenance"}
        self.assertEqual(self.daemon.capacity_waits(), 0)
