# Using buildq

The commands, what each option does, and how buildq treats the same build submitted twice. [How buildq decides](scheduling.md) covers when a build starts.

## Commands

```sh
buildq submit [OPTIONS] [--] COMMAND [ARGS...]   # queue a build; prints its ticket
buildq run    [OPTIONS] [--] COMMAND [ARGS...]   # queue it, stream its output, exit with its code
buildq status [TICKET...] [--json]               # a ticket in detail, or the queue and the machine
buildq overflow --dry-run                        # simulate one CI job placement and stay local
buildq overflow --live --hosted github           # opt into a routing key for a trusted Actions job
buildq list   [--all] [--json]                   # every ticket: queued, running, recently finished
buildq wait   TICKET [--timeout DURATION]        # block until it finishes; exit with its code
buildq logs   TICKET [--follow] [--tail N]       # its output
buildq cancel [--all] TICKET...                  # take it out of the queue, or stop it (--all: a shared one)
buildq priority TICKET [N | --front | --before OTHER | --after OTHER] [--json]  # reorder a queued build
buildq pause [REASON] / buildq resume            # start nothing new (running builds carry on), or go on
buildq report [--since 7d] [--by command|lane|caller] [--json]   # what the history says
buildq report --capacity [--hourly] [--since 7d]  # what builds waited for, and what sat idle meanwhile
buildq top [--interval 2] [--once]                # a live view of the machine and each build, like btop
buildq query ["SQL"] [--json]                     # a read-only query on the analytics (none: list the tables)
buildq help agents                               # the page for coding agents
buildq daemon start|stop|restart|reload|status|logs  # manage the daemon (systemd, launchd, or standalone)
buildq ping                                      # check that the daemon answers
```

Any unique prefix of four or more characters identifies a ticket.

While following a build, `run` and `wait` warn once per attempt if workers stall on memory
after crossing the soft limit. The warning uses the same threshold as `report` (30 seconds,
or at least 5 seconds and 5% of run time). The build continues. A stopped attempt that is
queued again keeps its ticket and its callers until the queue reports the final outcome.

| Option (submit, run) | Effect |
| -------------------- | ------ |
| `--lane NAME` | the kind of build; otherwise the [lane rules](scheduling.md#lanes) decide |
| `--cores N` | use exactly N cores, in place of the learned size |
| `--mem SIZE` | expect at least this peak memory; it can raise the learned estimate, never lower it |
| `--priority N` | higher goes first (added to the lane's priority) |
| `--timeout DURATION` | stop the build after this long; it then fails with exit 124 |
| `--name TEXT` | a name to show in place of the command |
| `--notify COMMAND` | a shell command to run when it finishes |
| `--again` | run it even if the same command on the same source is queued, running, or passed within `reuse_window` |
| `--reuse` | take an earlier pass of the same command on the same source as its result, even for a command that isn't a check |
| `--restartable` | it is safe to stop and start over from the beginning (it only builds and tests): stopped to free memory, or to make room for a CI job's build, it is queued again instead of failed. A machine can name such scripts once in `restartable_scripts` (by file name: every script of that name counts, wherever it is) |
| `--slots N` | it may run in any of N (up to 8) copies of its workspace: the workspace, then the same path with `-2` ... `-N` added. It starts in a free one, and `BUILDQ_SLOT` tells it which; it must then write to that copy. Only in a lane that runs one build per workspace (`exclusive`, the default): elsewhere it is refused. For a job that is often queued behind itself in one build folder, such as a quick check, at the cost of the disk the extra copies take |

A build runs with the environment, working directory, umask and resource limits (open files,
stack, core size) of the command that submitted it, and no stdin or terminal. `buildq run` streams its
stdout to stdout and its stderr to stderr, so `buildq run -- cargo build --message-format=json | jq`
works; `buildq logs` shows both together.

## Exit codes

`run` and `wait` exit with the build's exit code (128 + N if signal N ended it, 124
if it timed out), and 125 if it ended without one (cancelled before it ran, or lost). The client
itself exits 2 for a refused request, 75 when the daemon can't be reached (`submit`, or
`BUILDQ_FALLBACK=fail`), and 124 when `wait --timeout` runs out while the build goes on.

[The overflow trial](ci.md#simulate-overflow-for-a-new-ci-job) exits 75 if the daemon is
unreachable, too old, late for the three-second deadline or gives no usable answer.
See [runner choices](ci.md#choose-a-runner-for-a-portable-linux-check) for named peers, SSH capacity checks and opt-in live routing.

## The same source, the same build

When a build is submitted in a git worktree, the client
records the commit and a fingerprint of everything on top of it that git can see: the diff of
tracked files, the contents, modes and link targets of untracked files, and the `.env*` files git
ignores. It takes tens of milliseconds on a large repository, runs no content filter and writes
nothing into it (`BUILDQ_SOURCE=off` skips it). There is no record (so nothing matches) in a
repository with a content filter in its attributes (LFS, git-crypt, nbstripout), a tracked
`.gitattributes` deleted from the tree, files marked skip-worktree or assume-unchanged, a
submodule, a repository or worktree inside it that
git doesn't ignore (list it in `.git/info/exclude`, for example `.worktrees/`), more than 64 MiB of
changes or 20,000 untracked or ignored files, a git slower than five seconds, or at `/` or the home
directory. `buildq status TICKET` shows the record
("commit 4f1c2a0 + uncommitted changes"). The daemon fingerprints the tree again as the build
starts and as it ends; a build whose tree changed meanwhile says so, and matches nothing later.

A submission of the same command on the same source, from the same directory, in the same lane,
environment (less variables that only differ between sessions, such as terminal and agent-session
ids, with secrets counted as a hash) and settings (timeout, cores, memory, umask, limits,
workspace copies and restart permission), whose arguments name no path outside the tree:

- joins the build if one is queued or running: it gets that ticket and follows it. A shared build
  stops only when nobody waits for it any more: a dropped-off submission waits until the build ends,
  a `run` while it follows; an interrupted `run` (the one that made it or one that joined) just
  stops following while others wait, and `buildq cancel` asks for `--all` before stopping a build
  others wait for. A resent submission gets the same answer it got the first time. A
  joiner's `--notify` runs when it ends;
- reuses a verified pass within `reuse_window` (2 hours) only if it is the latest matching result.
  The start time determines which run is newer, even when runs finish out of order.
  A newer run that fails, times out, is cancelled or is lost supersedes an earlier pass.
  Requests cancelled in the queue or rejected before launch leave that pass intact.
  Automatic reuse covers cargo
  check, clippy, test or `nextest run`, dotnet test, `go vet`, `zig test` or `zig ast-check`, `gcc`/`g++`/
  `clang`/`clang++`/`cc`/`c++` with `-fsyntax-only`, `pytest`, `mypy`, `pyright`/`basedpyright`,
  `python -m unittest`/`pytest`/`mypy`/`pyright`, `uv run --no-sync <check>` (explicit `--no-sync`
  is required so reuse never skips `.venv` syncing), `tsc --noEmit`, eslint, `vitest run`, with none
  of the mutating, dry-run, info, response-file (`@file`), or watch flags (`--fix`, vitest's `-u`/
  `-ut`, `--update-snapshots`, `--no-run`, `--collect-only`, etc.), run directly or behind a
  wrapper buildq can read for certain (`env` with exact options, `timeout DURATION`, `nice`/`time`
  with no options: behind `ionice -c3` or `nice -n 5`, say, it isn't). Gradle and CTest are not
  auto-reused without `--reuse` (Gradle writes build/test reports by default; CTest runs prebuilt
  binaries). The command is run, not read by a
  shell, so `X=1 cargo test` names a program called `X=1`: write `env X=1 cargo test`. `npx BIN`
  and `pnpm exec BIN` (with no pnpm options) are read as BIN. A check that moves to another folder
  or reads its paths from one (`env -C`, `make -C`, `sudo -D`, `vitest --root`, `pytest --rootdir`,
  `gradle -p`/`--project-dir`, `ctest --test-dir`, `clang -working-directory`, `uv --project`/
  `UV_WORKING_DIR`/`UV_PROJECT`/`UV_ENV_FILE`) or names a path
  outside the tree whose source was recorded, anywhere in a word (`--manifest-path
  ../other/Cargo.toml`, `RUSTC_WRAPPER=/x/w.sh`, `RUSTFLAGS=-L/x`, `CFLAGS=-isystem/x`, or C/C++
  include env vars like `CPATH`, `PYTEST_ADDOPTS` flags, and Go's `GOFLAGS` / external `GOWORK`)
  is never answered from an earlier pass; nor is one with a word buildq can't read for certain
  (quotes, escapes, brackets, `$` or a URL in it, as a `--config` TOML value has): that costs a run,
  never a wrong answer. An output folder (`--target-dir`, `CARGO_TARGET_DIR`, eslint's
  `--cache-location`) doesn't count, nor do variables that say where tools are (`PATH`,
  `RUSTUP_HOME`, `RUSTC_WRAPPER=…/sccache`, or `CC`/`CXX` pointing to a standard system compiler
  folder including `/usr/lib/llvm-*/bin`) when a wrapper sets them (`env PATH=… cargo test`), or
  cargo's own `-p`/`-F` values run on (`-pCore`). Source that no
  word names isn't seen (a path dependency outside the tree, a `[patch]` in a config file, a
  symlinked folder): `--again` runs such a build regardless. `run` prints that run's output
  and exits 0, and nothing runs. A build that makes files (cargo build, a bundle, docs) or a
  script runs again, with a note that it passed before: its output may have changed or gone since,
  and a script might do anything. `--reuse` takes the earlier pass for those too;
- never matches a failure, a cancelled or stopped build, or a build without a source record.

When a command uses multiple interchangeable workspaces, explicit `--reuse` accepts
the result from a different pool size. For example, a retry with two copies can follow
a job already running with three. Otherwise the counts must match. A single-workspace
request always stays separate from a multi-copy request.

`--again` runs it regardless.

## `run` and `submit`: who the build belongs to

A build started by `buildq run` belongs
to that command: interrupting it (Ctrl-C, SIGTERM, SIGHUP) cancels the build, and `run` then ends
by the same signal, so a calling script stops as it would have. If `run` is killed outright
(SIGKILL, as editors and tool timeouts do), the build is cancelled once nobody has followed it for
`unwatched_seconds` (30 s), so abandoned builds don't hold turns. A harness that timed the tool call
out usually runs it again. So a build still queued when its `run` was killed, or stopped with SIGTERM
or SIGHUP (Ctrl-C is a cancel meant as one), leaves its place: the same command from the same
caller, in the same directory and lane, submitted within ten minutes of the cancel, goes in as if it
had waited as long, rather than at the back. A build that was already running leaves none, and a
daemon restart forgets the places. A build dropped off with `buildq
submit` belongs to its ticket: agents wait on it in rounds (`buildq wait --timeout 9m`), so going
unwatched between them means nothing, and it waits for its turn whoever is watching.

One kind is cleaned up: a build dropped off from a Claude Code, Codex or Antigravity session that has since
ended (#71). The daemon notes which agent processes the `buildq submit` ran under. While the build
is queued, it is cancelled once, for `abandoned_seconds` (10 min) on end, none of those processes
has been running and nobody has waited on the ticket.
- **A session that comes back keeps its build.** A later agent process of the same T3 thread (a
  restart, a handoff to another account) counts as the session, and so does any `buildq wait`.
- **The ticket says why.** `buildq status <ticket>` shows whether the session still runs, and a
  cancelled ticket says that its session had ended and to submit it again if it's still wanted.
- **What it leaves alone:** a build that is running, one that another submission still waits for,
  and one dropped off from anywhere else (a terminal, a script, CI). Cancel those with
  `buildq cancel <ticket>`.
- **Its limits:** an agent program that serves several sessions in one process (Codex under T3)
  counts as running until that process ends. A daemon restart starts the 10 minutes again, and so
  does a build's being stopped and queued again.

## Commands that never compile

`buildq run` (and so a wrapper around it) runs a cargo command that never compiles at once instead
of queueing it behind builds, with a one-line note (#72): `cargo fmt`, cargo's own light commands
(`cargo metadata`, `cargo tree`, `cargo update`, ...) and `cargo --version` or `--help`. The rule
reads the shim's own lists. It is narrow on purpose:
- only cargo, and only when `buildq run` is given no option of its own (`--lane`, `--timeout`,
  `--name`, `--notify`, `--restartable`, ...): with one, the command queues as asked;
- `cargo clean` still queues, because it deletes a target folder that a build may be using;
- names an alias may take queue too: other programs' subcommands (`cargo audit`, `cargo deny`,
  ...) and `cargo rm`, which is itself an alias. Cargo doesn't let an alias redefine its own
  commands, so those can't be turned into a build;
- a command with `--config` queues, since that can define anything;
- anything else queues as before, `cargo build --help` and `make help` included.

For `cargo fmt`, an alias set through `CARGO_ALIAS_FMT` or `--config` is seen and queues. One
written in a cargo config file isn't (the shim doesn't read those either); where the rustc guard is
installed, it refuses that compile.

## Being told when a build finishes

Nothing can push a message into a program that isn't listening, but there are three ways to get
the news without polling:

- `buildq wait TICKET` returns the moment the build ends, with its exit code. An agent harness
  that runs commands in the background and reports when they exit (Claude Code does) turns that
  into a notification.
- `--notify COMMAND` runs a command when the build ends, with `BUILDQ_TICKET`, `BUILDQ_STATE`,
  `BUILDQ_EXIT`, `BUILDQ_LOG` and more set: a desktop notification, a chat message, anything.
- `on_finish` in the configuration does the same for every build.
- When `buildq wait` sees a build fail, it ends with the last 20 lines of the build's output, so the
  error is there without asking for the log.

## Environment variables

| Variable | Effect |
| -------- | ------ |
| `BUILDQ_SOCKET` | the daemon's socket (default `$XDG_RUNTIME_DIR/buildq.sock` or `/run/user/$UID/buildq.sock` on systemd hosts, and `~/.local/state/buildq/run/buildq.sock` on non-systemd hosts, falling back to `/tmp/buildq-<uid>/buildq.sock` only if that path exceeds 100 bytes, so background services and terminal sessions always share the same daemon) |
| `BUILDQ_RUNNER` | override `runner` from `config.toml` (`auto`, `systemd`, `cgroup`, or `direct`) |
| `BUILDQ_CGROUP_ROOT` | override `cgroup_root` from `config.toml` (optional custom cgroup v2 folder for the `cgroup` runner) |
| `BUILDQ_FALLBACK` | what `buildq run` does when the daemon can't be reached. Unset: wait for it. `fail`: exit 75. `run`: run the command unqueued. Anything else: a command prefix to run it through instead. |
| `BUILDQ_AS` | the name of a wrapper in front of buildq. buildq's hints then name the wrapper's commands, so its users are told what they type (`wrapper --submit <command>`, not `buildq submit -- <command>`). The wrapper must take `--submit COMMAND...`, `--wait TICKET [--timeout D]`, `--status [TICKET]`, `--logs TICKET` and `--cancel TICKET` and pass them to buildq's commands of the same names; that is all the hints use. |
| `BUILDQ_SOURCE` | `off` stops the client recording the source a build is of (no joining or reuse then) |
| `BUILDQ_CALLER` | who is submitting, for fair shares; by default the agent session (`CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`, `T3CODE_THREAD_ID`, `ANTIGRAVITY_CONVERSATION_ID`), else the cgroup the client runs in (a CI runner's service, a terminal's scope), falling back on flat cgroups to terminal multiplexer/session identity (`TMUX_PANE`, `STY`, `TERM_SESSION_ID`, or process session id) |
| `BUILDQ_JOB`, `BUILDQ_TICKET` | set inside every build to its ticket. A `buildq run` inside a build runs its command directly, because the build already holds a turn. buildq checks that the build really is running. |
| `BUILDQ_CORES` | set inside every build: the cores it was given |
| `BUILDQ_SLOT` | set inside a build submitted with `--slots N` (N above 1): which copy of its workspace it was given, 1 to N. Copy 1 is the workspace itself, copy k the same path with `-k` added (a `CARGO_TARGET_DIR` of `~/.cache/x` gives `~/.cache/x-2` for copy 2). The build must write to that copy; buildq doesn't change the build's own settings. |

## Apple builds on a Mac

Install with Python 3.11 or later and `./install.sh --shims`. For login startup, follow
[the LaunchAgent instructions](../init/launchd/io.buildq.daemon.plist). The
[Apple Silicon example](../init/launchd/apple.toml) uses the existing lane rules on a
12-core Mac with 32 GiB. Adjust it to your machine before installing it as
`~/.config/buildq/config.toml`. Check with `buildqd --check-config`.

Put `~/.local/share/buildq/shims` first on the agent's PATH. The wrappers recognize
`xcodebuild`, Swift package builds and tests, and `swiftc` file compiles, including
through `xcrun`. Queries, interactive commands, simulator management and exports run
directly. GitHub Actions bypasses the wrappers. Use explicit commands there, for
absolute tool paths, or when the shell does not load your PATH. For example:

```sh
"$HOME/.local/bin/buildq" run -- xcodebuild -scheme Example -destination 'platform=macOS' build
"$HOME/.local/bin/buildq" run -- swift test --parallel
```

On a remote Mac, put `buildq run` **inside** the SSH command so that the Mac schedules
the work. A client that sets `T3CODE_THREAD_ID` on that host can associate the ticket
with its thread. An ordinary SSH connection does not forward the variable by default.
For unattended workflows, check `buildq ping` first and set `BUILDQ_FALLBACK=fail` to
exit if the queue is unavailable before submission. The default is to wait for it.

The queue sets `-jobs` for Xcode and `-j` for Swift when it starts a build. With
`test_threads = true`, the grant also limits parallel test workers. Explicit counts win.
Xcode schedules individual build tasks and manages its own services. A build started
by clicking Run in Xcode contributes to machine load but has no ticket. The direct
runner can measure the build tree. A Simulator device runs outside it: when a process of
the build names the device's ID on its command line (`simctl boot <id>`, `xcodebuild
-destination id=<id>`), `buildq status` shows what the device uses once it and the build
have both been up for two minutes, and that counts toward the memory held for the build.
A device that was already on counts only for `xcodebuild test-without-building`.
It never changes the build's peak or its later plans. The clones that parallel tests run in
count with the device they were made from. Devices chosen by name and Xcode's own services
only show up in overall usage.

Keep `-derivedDataPath` or Swift's `--scratch-path` stable per checkout. Exclusive lanes
in the same workspace group take turns writing a shared output directory. For tests
that read the same immutable test products on separate devices, the sample's explicit
`--lane simulator` permits concurrent readers with distinct result paths. Apple
commands never automatically reuse a previous success or restart after interruption.
Keep publishing and uploading in the release workflow.
