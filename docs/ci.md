# CI jobs

Queueing GitHub Actions steps on a self-hosted runner, `ci_first`, and a new step's first run.

## Queueing a workflow step

The shims and the Rust guard let GitHub Actions jobs through, so CI runs beside the queue: counted
as machine load, but never waiting its turn. On a self-hosted runner on the same machine, running
as the same user, a workflow step can queue its heavy command instead:

```yaml
steps:
  - run: |
      b=$(command -v buildq || echo "$HOME/.local/bin/buildq")
      if [ -x "$b" ]; then
        exec env BUILDQ_FALLBACK=run "$b" run --name "ci:$GITHUB_JOB" -- cargo test --locked
      fi
      echo "::warning::no build queue (buildq) on this runner; running unqueued"
      exec cargo test --locked
```

- **`exec`** makes buildq the step's process, so cancelling the job reaches it and cancels the build.
- **`BUILDQ_FALLBACK=run`**, set on the command itself, runs the step unqueued if the daemon is down,
  rather than waiting.
- **`~/.local/bin`:** a runner whose service starts `run.sh` directly doesn't read its `.path` file
  (only `bin/runsvc.sh` does), so its jobs get systemd's bare `PATH`. Look there as above, or give the
  runner's unit `Environment=PATH=…`.
- **GitHub statuses:** a build from an Actions job never posts a `buildq/…` success; the job reports
  its own result.

On a runner without buildq (GitHub-hosted, or another machine), the step warns and runs as before.

## Waiting, cancelling and `ci_first`

While the queue is paused (`buildq pause`), a queued step waits like any other build,
up to the job's timeout. Cancelling the job cancels the build. CI jobs share turns fairly with
everything else (each runner is a caller of its own), unless `ci_first = true`: then a CI job's
build gets a head start (not in a lane that may pass held room), with its room held from builds of its priority or lower from the start (see
[Order](scheduling.md#order)). Turn it on when CI steps wait out their jobs' time limits on a
busy machine. A `ci` lane can give them a priority or caps
of their own (see [config.example.toml](../config.example.toml)).

Going first can't free memory that running builds already use, so a CI step that needs a lot
(a lint that peaks at 16 GB, say) can still wait out a long build. With `make_room_for_ci = "5m"`,
a CI job's build that has been queued that long and is waiting for memory that buildq's builds hold
stops the newest of
the builds that can safely start over (a compile or test run, one submitted `--restartable`, or a script
listed in `restartable_scripts`), of
its priority or lower and not a CI job's. It stops the one whose memory covers what the step lacks,
or, if no one build does, the newest few that do together, and none if stopping all of them wouldn't
make it fit or if running builds expected to finish within three minutes already cover what it
lacks. Each stopped build is queued again with its place and yields to that CI build: it
doesn't start, whatever its lane, until that build has started (or for 30 minutes at most), and then
goes first. cargo keeps the crates it finished, so it repeats only the ones it was compiling. A
build is stopped this way at most twice, and never for a CI step in a lane with `may_pass_held`,
which holds no room. Pausing a build wouldn't help: a paused build keeps its memory.

A CI job's time limit counts the time its step waits in the queue: GitHub cancels a step still
queued, and with it the run. With `ci_first`, a build that has waited three times `starve_seconds`
goes before CI jobs' builds, so in a long queue a CI step could wait behind many of them until its
job was cancelled. `ci_deadline = "20m"` stops that. A CI job's build that has waited that long goes before every
other build, the oldest first; its room binds every lane that doesn't pass held room; and with
`make_room_for_ci` it stops the newest builds that can start over even when they free only part of
what it lacks, if at least half. What they free is held for it, so it starts as soon as the rest
frees. That happens once for each such build: if what was freed went elsewhere, stopping more would
lose work for nothing. So that a stream of CI jobs can't keep a build waiting for ever, a build that
has queued twelve times `starve_seconds` (two hours at 600; not a CI job's, not in a lane that passes
held room, not yielding) goes before it. Set `ci_deadline` below the shortest CI job time limit, less
the step's own run time; it must be at least `starve_seconds` and under twelve times it.

Two settings tune it (#38). `make_room_behind_agents = false` leaves a CI step that waits partly
behind agents' builds that have waited longer than it (and so go first) to wait its turn: stopping
builds for it would mostly let those go first. Those builds aren't stopped for a CI step once they
start either. `make_room_spare_after = "20m"` never stops a build
that has run that long, since starting it over would lose the most work. Compare them on your own
builds with the replay simulator ([Benchmarking](benchmark.md)).

## A new step's first run

A step's first run is planned at its lane's default memory, since its command has no history, and a
run cancelled with its job teaches the history nothing. If a new step keeps timing out in the
queue, run it once by hand through `buildq run` (the command alone teaches the queue nothing) so the
history learns its real size. The history is kept per
repository, lane and command (`<repository>|<lane>|<command words>`, where the repository is the
name of its main checkout's folder, `myapp` for a runner's `_work/myapp/myapp`), so run it
from a checkout whose folder has the same name, with the same `--lane` and the same command. The
command words are the tool and what it runs: cargo's subcommand and packages, a JS tool's script, a
script's name. A script listed in `script_labels` and run straight after its interpreter also gets
the argument right after it, when that is a plain lowercase word (letters, `-` and `_`, at most 24;
no digits): `bash persistent-cargo-target.sh architecture`, for a wrapper whose runs differ by that
label. An option before the script (`bash -e wrap.sh …`) turns it off. A package script listed
there (`verify:push`) keeps the word right after it the same way (`pnpm run verify:push docs`), so a
lane rule can tell its runs apart; not after an option (`verify:push --reporter dot docs`) or a `--`
(`npm run verify:push -- docs`), which keep only the script's name. Listing a script trusts that
argument to be a public label, since it is kept in the history, and each label then starts with no
history of its own: its first run is planned at the lane's default.

## Simulate overflow for a new CI job

Run `buildq overflow --dry-run` once in a local job that already decides which checks
are needed, before GitHub queues a portable Linux check. The command records one
hypothetical decision. All work stays local. It never changes runner labels, sends
data, cancels a job or changes scheduling. No Blacksmith account or token is needed.

- The trial turns on after at least two builds have been waiting for CPU or memory
  for three continuous minutes. This includes CPU or memory reserved for earlier
  builds and a job limit that coincides with a shortage. A job limit alone, disk or
  workspace wait, paused queue or busy machine with no backlog doesn't qualify.
- It prints `would use Blacksmith` at most once every five minutes across the daemon.
  While on, it still requires two such waits at the time of the probe. A brief dip
  below two does not restart the three-minute timer. Other probes print
  `local` or `local (cooldown)`.
- Five minutes with no CPU or memory waits turns the trial off. It stays off for at
  least five minutes. A sampling gap over five seconds clears pressure history
  and turns an active trial off for the same five-minute minimum.
  A daemon restart starts fresh. The command exits 75 if the daemon is unreachable,
  too old, misses the three-second request deadline or gives no usable answer.
  Keep the original local runner in every case.

Each switch and probe goes to the daemon log with the numeric Actions run ID when
available. See the mode in `buildq top` and the last probe on wide screens, or both
under `overflow_trial` in `buildq status --json` once active or probed.
Reading either view never consumes a simulated offer. The queue sees only builds
already submitted here. It cannot count jobs still waiting for a runner at GitHub.
