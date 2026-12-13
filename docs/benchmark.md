# Benchmarking: replaying builds

Unit tests show that buildq's scheduling does what its code says. They don't show whether a change
makes builds wait less, and a busy machine can't show that either, because its load never repeats.
The replay simulator answers that question. It runs the real daemon (`bin/buildqd`) against a
simulated machine, clock and set of builds. The same input always gives the same result, so two
versions of the daemon, or two configurations, can be compared on identical work.

This is the first part of [#34](https://github.com/nosliwsirhc/buildq/issues/34). The second part,
a spare machine running real builds, is planned there.

## Running it

```sh
python3 bench/sim.py scenarios                  # the built-in scenarios
python3 bench/sim.py run ci-behind-agents       # one scenario's summary (--json for all of it)
python3 bench/sim.py run burst --policy none    # replay with a baseline policy (none, slots:N, or buildq)
python3 bench/sim.py baselines                  # buildq vs. no queue and fixed slots (2, 4, 6) across all scenarios
python3 bench/charts.py                         # regenerate dark/light SVG charts in docs/images/ from sim.py baselines --json
python3 bench/charts.py --input results.json    # render SVG charts from a saved `baselines --json` file
python3 bench/sim.py check                      # each scenario twice, the second in a fresh process: they must match
python3 bench/sim.py compare                    # this checkout's daemon against itself, every scenario
```

`run` also takes `--policy buildq|none|slots:N`, `--jobs FILE` (what happened to each build, JSONL),
and `--log FILE` (the daemon's own log, in simulated seconds). `charts.py` runs `sim.py baselines --json`
(or reads `--input`) and writes `benchmark-overview-{dark,light}.svg` and
`benchmark-scenarios-{dark,light}.svg` into `docs/images/` (override with `--out-dir`).

### Comparing buildq against no queue and fixed slots

`sim.py baselines` runs every scenario under the same machine physics with no queue (`none`: every
build starts as soon as it arrives, waiting only if another live build holds the same target
workspace), fixed FIFO slots (`slots:2`, `slots:4`, `slots:6`: like `pueue`, `task-spooler`, or a
`flock` slot script), and the real `buildqd` daemon:

```sh
python3 bench/sim.py baselines
python3 bench/sim.py baselines burst mixed-day --policies none,slots:4,buildq
python3 bench/sim.py baselines ~/morning.jsonl --seed-history --json
```

Across all five built-in scenarios (132 builds on the modeled 32-core, 125 GB workstation):

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/benchmark-overview-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="images/benchmark-overview-light.svg">
  <img alt="Benchmark overview comparing build outcomes across 132 builds and lowest free RAM against the 16 GB safety floor for no queue, 2, 4, and 6 fixed slots, and buildq" src="images/benchmark-overview-light.svg">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/benchmark-scenarios-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="images/benchmark-scenarios-light.svg">
  <img alt="Benchmark scenarios comparing median CI wait time across mixed-day, ci-behind-agents, and ci-behind-overdue, plus outgrows-estimate memory-spike completion time" src="images/benchmark-scenarios-light.svg">
</picture>

| Policy | Succeeded | OOM kills | CI timed out | Time below 16 GB floor | Least free RAM |
|---|---:|---:|---:|---:|---:|
| no queue | 114/132 (86%) | 18 | 0 | 73.3m | 0.2G |
| 2 slots | 98/132 (74%) | 0 | 34 | 0s | 58.9G |
| 4 slots | 124/132 (94%) | 0 | 8 | 0s | 23.3G |
| 6 slots | 127/132 (96%) | 1 | 4 | 35.8m | 0.1G |
| buildq | 132/132 (100%) | 0 | 0 | 0s | 23.4G |

The baseline simulator uses the same per-second CPU sharing, memory profiles, workspace locks,
CI timeouts, and machine-wide OOM killer as `Simulation`, without buildq's learned memory admission,
dynamic core grants, CI priority, or memory shedding. Baseline builds run at their recorded
`avg_cores` (rather than spawning an unbounded worker per host core), which is conservative in the
baselines' favor. `bench/bench.toml` pairs `ci_first = true` and `make_room_for_ci = "5m"` with
`make_room_behind_agents = false` and `ci_deadline = "10m"`.

**Two versions of the daemon** on the same scenarios:

```sh
git worktree add ../buildq-main main
python3 bench/sim.py compare --base ../buildq-main/bin/buildqd --head bin/buildqd
```

**Two configurations** on one daemon. Copy `bench/bench.toml`, change a setting, and pass the
original as the base:

```sh
sed 's/^make_room_for_ci = "5m"/make_room_for_ci = "0"/' bench/bench.toml > off.toml
python3 bench/sim.py compare ci-behind-agents --base-config off.toml
```

which prints (base: no stops for CI; head: stops after 5 minutes):

| | base | head | change |
|---|---:|---:|---:|
| makespan | 1.6h | 1.5h | -3% |
| CI wait p50 | 23.9m | 4.9m | -80% |
| CI wait max | 24.6m | 5.0m | -80% |
| agent wait p50 | 30.3m | 10.7m | -65% |
| agent turnaround p50 | 66.4m | 66.9m | +1% |
| CI timed out | 0 | 0 | same |
| stops (memory + CI) | 0 | 2 | +2 |
| running time lost to stops | 0s | 22.0m | +22.0m |
| idle core-seconds while waiting | 6778 | 3711 | -45% |

Temporary state goes under `$TMPDIR` and is deleted after each run.

## In CI

The `replay` workflow (`.github/workflows/sim.yml`) runs `check` on pushes to main and on pull
requests. On a pull request it also runs `compare` with the base branch's daemon against the pull
request's, and writes the table to the job summary; on main it writes each scenario's results. A result that is slower or faster never fails the job: only a
crash, or a run that doesn't repeat exactly, does. A configuration that doesn't load is an error
here, not the daemon's defaults (which would compare something else): if the base daemon can't load
the bench configuration (it predates a setting the configuration uses), that scenario shows the
head's results only.

## Scenarios

The built-in scenarios (`bench/scenarios.py`) are synthetic and generated from fixed seeds. Their
sizes are modelled on one busy workstation's measured builds, but carry no names from it. The
machine has 32 cores and 125 GB, with 26 GB and 3 cores taken by other work.

| Scenario | What it is |
|---|---|
| `burst` | ten cargo builds submitted within ten seconds |
| `ci-behind-agents` | seven long agent test builds fill the machine; a release's CI steps arrive behind them, two of them big (16 and 12.6 GB) |
| `outgrows-estimate` | two builds whose history says 3 GB grow to 24 GB by mid-run, while a stream of 12 GB builds keeps the machine full. The daemon's re-planning of a build past its estimate keeps the memory floor; a daemon without it spends minutes below the floor here |
| `ci-behind-overdue` | long agent builds fill the machine, two more wait past overdue, then a release arrives: its CI steps wait partly behind those two (#38) |
| `mixed-day` | two hours of agents' builds (cargo, checks, front-end, Python tests), a release every 30 minutes, a pull request's CI check every ten |

Every command in them starts with a history of three earlier runs of its size, as on a machine that
has built it before (`seed_history`): granted its lane's cores, with when each run peaked and what it
used after, taken from its profile, so "past the peak" (`release_after_peak`) has the runs it reads.

A trace file works as a scenario too: one build per line, in JSON. Its first line may instead
describe the machine it ran on: `{"machine": {"ncpu": …, "mem_total": …}, "background": [[t, bytes,
cores], …]}`, with other work's memory and cores at each time `t` (seconds from the first build,
as a step that holds until the next).

| Field | Meaning |
|---|---|
| `t` | when it is submitted, in seconds from the first build |
| `argv`, `repo` | the command, and the repository it runs in (its history key) |
| `lane` | optional; without it, the lane rules decide |
| `ci`, `caller` | a CI job's build, and who submitted it (a runner, a session) |
| `wall`, `avg_cores` | how long it ran, and how many cores it kept busy on average |
| `peak_mem`, `profile` | its peak memory in bytes, and the most memory in each tenth of its run in MiB |
| `workspace` | optional shared output identity, for any tool. Builds in the same exclusive group take turns. A trace records the copy actually used. |
| `slots` | optional, for the buildq policy. Give jobs the same base `workspace` and set this to 2 or 3 to compare how many can run together when they may choose a free copy. A numbered folder alone stays fixed. |
| `cancel_at`, `unfinished` | optional: cancel it this many seconds after its submission, as it was (#40); and, with `unfinished`, it never ends by itself before that (only part of its run is known) |
| `exit`, `restartable`, `timeout_s`, `cold` | optional: its exit code, `--restartable`, a CI job's time limit (default 50 minutes; `export` writes a longer one for a CI build that really ran to its end past that), and whether cargo builds from scratch |
| `history`, `history_peak` | optional: give its command a history of three earlier runs, of `history_peak` bytes |
| `warmup`, `submitted_at` | written by `export`: it was already queued or running when the window began, and when it was really submitted (seconds from the first build, before its `t`). It replays like any other build, as old as it was, but isn't set beside what really happened |
| `state`, `requeued`, `recorded_wait` | written by `export`: how the build ended, how often it was stopped and queued again, and how long it waited over all its attempts. The replay decides all three for itself; the summary sets its waits beside `recorded_wait` |

## A trace from your own machine

```sh
python3 bench/sim.py export --db ~/.local/state/buildq/metrics.db \
    --since 2026-11-14T06:00 --until 2026-11-14T08:00 --lead-in 1h --anonymize > ~/morning.jsonl
python3 bench/sim.py run ~/morning.jsonl
```

A trace replays with no history unless `--seed-history` is given (`run`, `compare`, `check`): then
each of its commands starts with three earlier runs of its own size. Without it, every build is
planned at its lane's default memory, as on a machine that has never run them.

`export` reads finished builds from the analytics database (`metrics = true`) and writes them as a
trace: the ones submitted from `--since` to `--until`, and the ones still queued or running as
`--since` began (marked `warmup`). A window of a busy night can begin with a dozen builds in
flight, some submitted an hour or more before; without them, its replay would start on an empty
machine. The builds that held those up before the window aren't in the trace, so a warm-up build
enters the replay as it really started if it was running when the window began, or as the window
begins if it was still queued. Either way it keeps its real submission time (`submitted_at`), so it
is as old as it was when the scheduler orders the queue, and is cancelled when it was. That brings
the replay's start closer to the machine it had, not all the way: a warm-up build's own wait before
the window isn't replayed.

`--lead-in 1h` (with `--since`) is the usual way to warm a replay up instead: the trace starts an hour before
`--since`, every build of that hour replays as it came in (marked `warmup` too, so not compared),
and the queue the window begins with is the one the replay built. Only builds in flight as the
lead-in begins are placed as above, and an hour later their effect has mostly worked through.

The trace's first line is the machine (its cores and memory) and other work's memory and cores (CI
runners, containers, sessions: everything but buildq's builds), a step a minute from the analytics'
minute rows, from the first build's minute to an hour after the last one ended. Other work's memory
is the memory in use, averaged over the minute, less the builds' own over the same minute: their
average, where the database records it (`builds_mem_avg`, since #46), or else the mean of the
readings as the minute began and as it ended. These are one-minute averages, so a spike inside a
minute is smoothed away; and they replay at the times they were recorded, even when the replay moves
a build that caused some of them (a CI job's own containers, say). A minute that can't say what the
builds used (rows older than those columns, or the first after the daemon started) is left out and
the minute before holds, as it does across a gap in the rows. Minute rows are kept 14 days and
builds 180, so an older window has no rows and replays with the built-in fixed background. Older
databases from before `direct` process-tree tracking may not separate build memory from other work,
so replaying a trace exported from one can count it twice (`export` notes missing minute or build
columns on stderr). `run --no-background` replays a trace with the fixed background anyway, to see
what the recorded minutes change.

Each build's memory profile, cores and run time are what the machine measured, for its last attempt. A build that was stopped and queued again (`requeued`) has its last attempt's run time where
the database keeps it (`attempt_wall`, since #39). In an older database it has every attempt's run time
and no profile, so its memory rises to its peak in the first fifth; a build whose last attempt never
ran (stopped, then cancelled while queued again) is left out. Each build's workspace comes along
where the database keeps it (`workspace`, since #39), so builds that shared a target folder take
turns in the replay as they did; from an older database they don't. A build that was
cancelled replays as a whole run of its command did (the latest one in the trace that succeeded,
or failing that, the latest from before the trace starts), cancelled the same time after its
submission as it was (`cancel_at`), whether it was still queued or running then; with no such run,
it runs as far as it got and then holds there until
its cancel (`unfinished`), or is left out if it never ran. Runs are matched by their history key, the
command's words, so two builds of one crate with different feature flags count as the same command. A build that was lost has no exit code, and replays as a failure; its `state` says what
it was.

**Never commit a real trace.** It holds your repositories' names, the commands your sessions ran
and who ran them. `--anonymize` hashes repository names, workspaces, callers and lanes other than
the usual ones (`heavy`, `check`, `web` …), and drops build names. Of each command it keeps what
the replay needs and no more: a known tool (`cargo`, `pnpm`, `python3`, `make`, `gradle`/`gradlew`,
`cmake`, `ctest`, `zig`, `gcc`/`clang`, `pytest`, `mypy`, `pyright`, `uv` …), the public
subcommands the command starts with (`cargo test`, `pnpm exec vitest run`,
`python3 -m unittest discover`), short options and common public long ones (`--release`,
`--all-features`, `--filter` …), counts (`-j 8`, `--jobs=8`) and cargo's built-in profiles
(`--profile test`). Every other word is hashed: any other option's name (behind its dashes, so it
still reads as an option), an option's value, whether after `=`, run on to a short option (`-C…`) or
a word of its own, and any word after the first option, numbers and common words included, since a
value can be a password, a package called `test`, or look like an option
(`pnpm --filter --internal-client`). (The Parallel
Workloads Archive's [Standard Workload
Format](https://www.cs.huji.ac.il/labs/parallel/workload/swf.html) keeps even less: a number per
application.) A lane the bench configuration doesn't have falls to
the lane rules in the replay. That hides them from a casual reader, but a hash of a
common word can be guessed. Keep traces on your machine; the scenarios in the repository are
synthetic.

## The model

The daemon is the real one. What it would read from the machine and from systemd comes from the
simulation, and that part is simplified:

- **Time** moves one second at a time. Each second the simulation does what the daemon's own tick
  does for scheduling: check, shed memory, schedule, make room for CI, and rebalance cores every
  five seconds. Left out: the memory watch, the slice guard, dropping unwatched builds, flock slots,
  source checks, wait messages, pruning, GitHub statuses, hooks and the analytics.
- **The machine's readings:** busy cores and CPU pressure are ten-second averages, as the daemon's
  are; free memory is read each second.
- **Cores:** a build of a tool that holds to its grant (`cargo`, `make`, `ninja`, `dotnet`, `go`,
  `cmake --build`, `ctest`, `gradle`/`gradlew`, `zig build`, `uv`, or anything with a jobserver,
  unless the invocation sets its own `-j`/`--parallel`/`--max-workers` override) keeps busy the
  cores it is granted, up to its recorded average; any other tool (`vitest`, `node`, `pytest`)
  keeps busy its recorded average whatever it was granted, as it starts a worker per core. From
  its first second. When builds want more cores than the machine has, everyone slows down evenly.
- **Run time:** a build has the recorded run's work to do. With fewer cores than it used, it takes
  longer in proportion; it never goes faster than it was recorded.
- **Memory** follows the recorded profile over the run. A tenth with no sample in it (a short run
  is sampled every ten seconds) holds what the last sample did. Without a profile, memory rises to
  its peak over the first fifth. Page cache, swap and memory pressure aren't modelled: memory PSI stays at 0, so
  admission never waits on memory pressure, and a build at its `MemoryHigh` isn't slowed. CPU
  pressure is the share of the cores asked for that the machine couldn't give. A build that ends or
  is stopped gives its memory back at once.
- **Running out:** a build over its lane's `MemoryMax` is killed, and fails. If all the builds
  together pass the machine's memory, the largest is killed, as the kernel would. These limits apply
  in a build's last second too. The daemon sees that second's busy cores; the memory of a build
  that ended is free by the time it looks.
- **Time limits:** a build past its lane's `timeout` is stopped and fails (exit 124), as the
  supervisor would stop it.
- **A stopped build starts over from the beginning** with all of its work to do again. A real cargo
  build keeps the crates it finished, so the simulation overstates what a stop costs.
- **CI jobs** are cancelled at their time limit, as GitHub cancels them, whether queued or running.
  The limit counts from when the build was submitted to buildq, not from when the job started.
- **Other work** (sessions, idle CI runners, containers) holds a fixed amount of memory and cores in
  the built-in scenarios. An exported trace replays what the machine recorded, as one-minute
  averages at the times they were recorded (see "A trace from your own machine").
  There is no disk: every path has plenty of room, whatever `disk_floor` says.
- **Jobservers** aren't modelled beyond the cores granted.

## Reading the summary

| Line | Meaning |
|---|---|
| makespan | from the first submission to the last build's end; if the run was cut off at its horizon (six hours past the last arrival) before every build finished, the time simulated, marked "cut off" (`complete: false` in the JSON) |
| wait p50 / p95 / max | from submission to first start; a build that never started counts until it ended. By lane, and for CI against agents |
| CI timed out (in the queue) | CI jobs cancelled at their time limit, and how many of those never started |
| cancelled as in the trace | builds cancelled at their `cancel_at` (a JSON field; with `--json`) |
| stops for memory / for CI | builds stopped by `shed_memory` (queued again, or failed when they couldn't start over) and by `make_room_for_ci` |
| running time lost to stops / cancels | how long the builds stopped or cancelled had been running |
| OOM kills | over a build's own cap, or the machine out of memory |
| idle core-seconds while waiting | cores under the CPU target left unused while some build waited |
| least memory free, time below the floor | the lowest free memory seen, and the seconds spent with less than `mem_floor` free (what admission keeps free for everything else) |
| holds let go past the peak | builds whose held memory `release_after_peak` let go |
| planned / peak | what builds were planned at against what they used: the median ratio, and how many used more than planned |
| ci / agent wait, recorded / replayed | an exported trace only: the same builds' waits (over all their attempts) as they really were and as replayed, in total, at the median and at the 90th percentile; not counting the `warmup` builds (the other lines do) |
| off per build / rank correlation | how far the replay's wait is from the real one per build, on average, and whether it puts the builds in the same order (Spearman's: 1 the same, 0 unrelated). The way to see how well a replay matches a night, rather than one build's longest wait |
