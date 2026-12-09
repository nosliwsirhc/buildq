"""The mem_percentile trial's replay (private data, local only): what each candidate percentile
would have held, and how often real peaks went past it, recomputed from the analytics.

For each finished build, the admission plan is recomputed from the successful peaks of the same
command in the prior 30 days, keeping the daemon's rules (at least 20 measured successful runs,
nearest rank, the margin and 256 MiB on top, the lane's min_mem floor and MemoryMax cap from the
maintainer's workstation config; no percentile after a kill for memory). Builds without that
history keep their recorded plan under every candidate, so they do not move the comparison.

The second table sweeps the builds' real running intervals with each build's full peak held for
its whole run (conservative), and prints the largest amount by which simultaneously running
builds' peaks together exceeded their plans: the room a lower percentile asks the machine's
mem_floor and the plan margin to absorb.

Revert rule for the 80 trial (owner, 2026-12-09, balanced risk): throttling at MemoryHigh and a
rare stopped-and-redone build are acceptable; any kill for memory goes back to 95.
"""
import os, sqlite3, sys, datetime
from collections import defaultdict, deque

GIB = 1 << 30
MARGIN, ADD, MIN_RUNS, KEEP, WINDOW = 1.15, 256 << 20, 20, 100, 30 * 86400
FLOOR = {"heavy": 10 * GIB, "image": 16 * GIB}
CAP = {"heavy": 26 * GIB, "check": 20 * GIB, "dotnet": 16 * GIB,
       "python-tests": 12 * GIB, "web": 12 * GIB}
CANDIDATES = [100, 95, 90, 85, 80, 70, 60, 50]
DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 14

db = sqlite3.connect(f"file:{os.path.expanduser('~/.local/state/buildq/metrics.db')}?mode=ro", uri=True)
now = db.execute("SELECT max(ended) FROM build").fetchone()[0]
rows = db.execute(
    "SELECT key, lane, submitted, ended, state, mem_peak, wall, est_mem, oom "
    "FROM build WHERE ended IS NOT NULL AND submitted IS NOT NULL ORDER BY submitted").fetchall()
db.close()

samples, killed_at = defaultdict(deque), defaultdict(list)
judge_from = now - DAYS * 86400
stats = {p: dict(n=0, held=0.0, breach=0, breach_gb=0.0) for p in CANDIDATES}
events = {p: [] for p in CANDIDATES if p != 100}
judged = covered = 0
for key, lane, sub, ended, state, peak, wall, est, oom in rows:
    if sub >= judge_from and peak and wall:
        judged += 1
        sample = [pk for (t, pk) in samples[key] if t >= sub - WINDOW][-KEEP:]
        killed = any(t >= sub - WINDOW for t in killed_at[key])
        if len(sample) >= MIN_RUNS and not killed:
            covered += 1
        ranked = sorted(sample)
        for p in CANDIDATES:
            if len(sample) >= MIN_RUNS and not killed:
                raw = ranked[-1] if p == 100 else ranked[max(1, -(-p * len(ranked) // 100)) - 1]
                plan = max(int(raw * MARGIN) + ADD, FLOOR.get(lane, 0))
                if lane in CAP:
                    plan = min(plan, CAP[lane])
                s = stats[p]
                s["n"] += 1
                s["held"] += plan * wall / GIB / 3600.0
                if peak > plan:
                    s["breach"] += 1
                    s["breach_gb"] += (peak - plan) / GIB
            else:
                plan = est or peak
            if p in events:
                events[p].append((ended - wall, 1, plan, peak))
                events[p].append((ended, -1, plan, peak))
    if oom:
        killed_at[key].append(ended or sub)
    if state == "succeeded" and peak:
        samples[key].append((sub, peak))

print(f"judged builds (last {DAYS}d, peak and wall known): {judged}; "
      f"with a percentile sample (>={MIN_RUNS} prior successes): {covered}")
base = stats[95]["held"] or 1.0
print(f"{'pct':>4} {'held GB-h':>10} {'vs 95':>7} {'breach':>7} {'breach%':>8} {'breach GB tot':>13}")
for p in CANDIDATES:
    s = stats[p]
    if s["n"]:
        print(f"{p:>4} {s['held']:>10.0f} {100.0 * (s['held'] - base) / base:>6.1f}% "
              f"{s['breach']:>7} {100.0 * s['breach'] / s['n']:>7.1f}% {s['breach_gb']:>13.0f}")
print()
print("worst simultaneous over-plan growth, each peak held for its build's whole run:")
for p in CANDIDATES:
    if p not in events:
        continue
    plan_sum = peak_sum = 0
    best = (0, 0)
    for t, kind, plan, peak in sorted(events[p], key=lambda e: (e[0], -e[1])):
        plan_sum += kind * plan
        peak_sum += kind * peak
        if peak_sum - plan_sum > best[0]:
            best = (peak_sum - plan_sum, t)
    when = datetime.datetime.fromtimestamp(best[1]).strftime("%m-%d %H:%M") if best[1] else "-"
    print(f"  p{p}: {best[0] / GIB:.1f}G at {when}")
