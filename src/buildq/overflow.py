# SPDX-License-Identifier: MIT
"""Observe queue pressure for a CI dry run. No runner selection or network access."""

from __future__ import annotations

from . import common


class OverflowTrial:
    """Times are monotonic. Each probe represents one eligible job, not a status refresh."""

    def __init__(self):
        self.active = False
        self.sampled = None
        self.busy_since = None
        self.empty_since = None
        self.local_until = self.next_offer = 0.0
        self.last = None

    def observe(self, now: float, waiting: int) -> None:
        # The daemon samples once a second. Don't count a stalled ticker as sustained load.
        if self.sampled is not None and now - self.sampled > 5:
            self.busy_since = self.empty_since = None
            if self.active:
                self._switch(now, False, "sample gap")
        self.sampled = now
        if waiting < 2:
            self.busy_since = None
        elif self.busy_since is None:
            self.busy_since = now
        if waiting:
            self.empty_since = None
        elif self.empty_since is None:
            self.empty_since = now

        if self.active:
            # Five minutes at zero also guarantees at least five minutes in this state.
            if self.empty_since is not None and now - self.empty_since >= 300:
                self._switch(now, False, "no CPU or memory waits for 5m")
        elif self.busy_since is not None and now - self.busy_since >= 180 and now >= self.local_until:
            self._switch(now, True, "2+ CPU or memory waits for 3m")

    def _switch(self, now: float, active: bool, reason: str) -> None:
        self.active = active
        if not active:
            self.local_until = now + 300
        common.log(f"overflow dry run {'on' if active else 'off'} ({reason})")

    def probe(self, now: float, waiting: int) -> str:
        # Recheck the live queue even between ticks. A single wait never justifies a rental.
        self.observe(now, waiting)
        if not self.active or self.busy_since is None or now - self.busy_since < 180:
            decision = "local"
        elif now < self.next_offer:
            decision = "local (cooldown)"
        else:
            self.next_offer = now + 300
            decision = "would use Blacksmith"
        self.last = decision
        common.log(f"overflow dry run: {decision} ({waiting} CPU or memory waits); staying local")
        return decision
