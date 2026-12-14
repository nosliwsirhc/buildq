# SPDX-License-Identifier: MIT
"""A local pressure gate for new CI jobs. The daemon never contacts runners."""

from __future__ import annotations

import re

from . import common


def valid_run(run) -> bool:
    return isinstance(run, str) and len(run) <= 20 and run.isascii() and run.isdecimal()


def valid_capacity(cores, memory_mib) -> bool:
    return (type(cores) is int and 1 <= cores <= 65536
            and type(memory_mib) is int and 1 <= memory_mib <= 2**40)


def valid_target(name) -> bool:
    return isinstance(name, str) and re.fullmatch(r"local|github|blacksmith|peer-[a-z][a-z0-9-]{0,30}", name) is not None


class OverflowTrial:
    """Times are monotonic. Each probe represents one eligible job, not a status refresh."""

    def __init__(self):
        self.active = False
        self.sampled = None
        self.busy_since = None
        self.empty_since = None
        self.local_until = self.next_legacy = self.next_offer = self.next_live = 0.0
        self.last = self.last_live = None

    def _expire(self, now: float) -> None:
        # The daemon samples once a second. Don't count a stalled ticker as sustained load.
        if self.sampled is not None and now - self.sampled > 5:
            self.busy_since = self.empty_since = None
            if self.active:
                self._switch(now, False, "sample gap")

    def observe(self, now: float, waiting: int) -> None:
        self._expire(now)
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

    def decide(self, now: float, waiting: int, run, live: bool, candidate: str | None,
               unknown: bool = False, *, legacy: bool = False) -> str | None:
        """None asks the client to check peers. Only the final decision spends an offer."""
        self._expire(now)
        reason = ""
        choice = "local"
        if not self.active or waiting < 2:
            reason = "no sustained backlog"
        elif now < (self.next_live if live else self.next_legacy if legacy else self.next_offer):
            reason = "cooldown"
        elif candidate is None:
            return None
        elif candidate == "local":
            reason = "unknown capacity" if unknown else "no available destination"
        else:
            choice = candidate
            if live:
                self.next_live = now + 300
            elif legacy:
                self.next_legacy = now + 300
            else:
                self.next_offer = now + 300

        source = f"Actions run {run}" if valid_run(run) else "manual"
        why = f", {reason}" if reason else ""
        if live:
            self.last_live = choice
            decision = choice
        else:
            name = {"github": "GitHub", "blacksmith": "Blacksmith"}.get(choice, choice)
            decision = "local (cooldown)" if reason == "cooldown" else "local"
            if choice != "local":
                decision = f"would use {name}"
            self.last = decision
        mode = "live choice" if live else "dry run"
        common.log(f"overflow {mode} ({source}): {decision} ({waiting} CPU or memory waits{why})"
                   + ("" if live else "; staying local"))
        return choice

    def probe(self, now: float, waiting: int, run=None) -> str:
        # Original local-only interface, including its exact output for existing consumers.
        self.decide(now, waiting, run, False, "blacksmith", legacy=True)
        return self.last
