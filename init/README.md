# Running buildq without systemd

buildq works on any Linux distribution with Python 3.11 or newer (Alpine, Void, Gentoo, Artix,
Devuan, Slackware, WSL2, and Docker/Podman containers), with no systemd and no root required.

## Quick start (zero setup)

Run the installer. It uses plain `/bin/sh` (even on minimal Alpine without `bash`), detects your
distro and init system, checks for Python 3.11+ and `flock`, and offers to install anything missing
via your package manager (`apk`, `apt`, `dnf`, `pacman`, `xbps-install`, `zypper`, `emerge`):

```sh
./install.sh --shims --skill
```

To check compatibility first without changing anything, run `./install.sh --check`.
To install missing prerequisites automatically without prompting, add `--install-deps`.

The installer detects that systemd isn't running, starts `buildqd` in the background for your user,
puts its socket and logs under `~/.local/state/buildq/`, and checks that it responds.
Because the socket lives in your home state directory rather than a per-login folder, background
services and terminal sessions always talk to the same daemon and builds keep running if you log
out.

Manage the daemon anytime with:

```sh
buildq daemon status                    # check if it's running and which mode it's using
buildq daemon restart                   # restart cleanly (running builds keep going)
buildq daemon reload                    # reload config.toml without restarting
buildq daemon stop                      # stop the daemon
buildq daemon logs --tail 50 --follow   # watch the daemon log
```

> **Containers and packaging:** Pass `--no-start` (`./install.sh --no-start`) when building a
> container image or installing on a machine where a boot-time init service starts `buildqd` for
> you.

## How buildq runs builds on your machine

By default (`runner = "auto"`), buildq automatically uses the strongest mode your system supports:

| Priority | Mode | When it's used | What you get | Setup needed |
| --- | --- | --- | --- | --- |
| 1 | **`systemd`** | Standard systemd Linux (Ubuntu, Fedora, Arch, Debian) | Kernel memory/CPU/IO caps, kernel pausing, automatic safety ceiling, socket activation | None |
| 2 | **`cgroup`** | Non-systemd Linux with optional cgroup v2 setup | Same kernel-enforced memory caps, pausing, and dynamic safety ceiling as systemd, without needing systemd | Boot-time init service + helper script (below) |
| 3 | **`direct`** | Any non-systemd Linux, WSL2, or container | Automatic memory & CPU measurement, learned build sizes, live core resizing, low-RAM pausing, memory-cap watchdog, full child-process cleanup | None (works immediately) |

Most people on WSL2, containers, or personal non-systemd machines don't need anything beyond the
default `direct` mode: it works out of the box with zero root access.

## Keeping buildq running after a reboot

On a long-running non-systemd machine, pick the ready-made service file for your init system so
`buildqd` starts automatically at boot (and restarts if it ever exits):

- **OpenRC** (Alpine, Gentoo, Artix, Devuan): copy [`openrc/buildqd`](openrc/buildqd) to
  `/etc/init.d/buildqd` and set `BUILDQ_USER` in `/etc/conf.d/buildqd`.
- **runit** (Void, Artix): [`runit/buildqd/run`](runit/buildqd/run) and
  [`runit/buildqd/log/run`](runit/buildqd/log/run) (works as a system service in `/etc/sv/buildqd`
  or a user service in `~/service/buildqd`).
- **s6** (Artix, Alpine): [`s6/buildqd/run`](s6/buildqd/run) and
  [`s6/buildqd/log/run`](s6/buildqd/log/run).
- **dinit** (Chimera, Artix): [`dinit/buildqd`](dinit/buildqd).
- **SysVinit** (Devuan, Slackware): [`sysvinit/buildqd`](sysvinit/buildqd).
- **Simple cron fallback (no root):** add `@reboot $HOME/.local/bin/buildq daemon start` to
  `crontab -e`.

## macOS

buildq also runs on macOS (Python 3.11+, for example `brew install python@3.13`). `./install.sh`
works the same way and `runner = "auto"` picks the `direct` runner: builds are measured through
macOS's own process APIs, paused with SIGSTOP/SIGCONT, held to their lane's `MemoryMax` by the
daemon's watchdog, and cleaned up by process group, session and `BUILDQ_JOB` tag. `runner =
"systemd"` and `runner = "cgroup"` are Linux-only and refused with a clear message.

To start `buildqd` at login, edit and copy the LaunchAgent
[`launchd/io.buildq.daemon.plist`](launchd/io.buildq.daemon.plist) to `~/Library/LaunchAgents/`
(the file says how). While it is installed, `buildq daemon start|stop|restart` go through
`launchctl`.

Compared with Linux, macOS has no cgroups (so no kernel-enforced memory caps or freezer), no
PSI (memory pressure comes from the kernel's pressure level; CPU pressure reads 0), no
`flock_slots` adoption (which reads `/proc/locks`), and no child
subreaper: a process that clears its environment, leaves the build's session and loses its parent
before buildq sees it can outlive its build.

## Optional: kernel-enforced memory limits without systemd

In `direct` mode, buildq checks each build's memory once a second and stops a runaway build if it
passes `MemoryMax`. On a shared non-systemd build server where you want the Linux kernel itself to
enforce hard memory limits instantaneously (just like systemd does), run the included one-time
cgroup helper at boot:

1. Install the helper script:
   ```sh
   sudo install -Dm755 init/cgroup-setup.sh /usr/local/libexec/buildq-cgroup-setup.sh
   ```
2. Install one of the boot-time init services above (OpenRC, runit, s6, dinit, or SysVinit) and
   enable `BUILDQ_CGROUP_DELEGATE="yes"` in its service config (or set
   `run-in-cgroup = /buildq-<user>/user/daemon` in dinit after running the helper at boot). Because
   `/sys/fs/cgroup` resets on every reboot, the init service runs the helper at startup **and**
   places `buildqd` inside the delegated `user/daemon` cgroup automatically.
3. Start the service and run `buildq daemon status` to confirm it reports the `cgroup` runner.

Running the helper script by hand only creates the cgroup folders; starting `buildqd` manually
from a login shell outside the init service still falls back cleanly to `direct` mode instead of
failing.

<details>
<summary>Technical details: how the cgroup v2 layout works</summary>

`init/cgroup-setup.sh` sets up a two-level cgroup v2 hierarchy following `man 7 cgroups`:

- `/sys/fs/cgroup/buildq-$USER`: root-owned, holding the overall memory ceiling (75% soft /
  85% hard RAM by default) so user builds can never raise their own ceiling.
- `/sys/fs/cgroup/buildq-$USER/user`: owned by `$USER`, with two subdirectories: `daemon/` (where
  `buildqd` runs) and `builds/` (where each build gets its own `buildq-<id>` cgroup and
  `slice_guard` dynamically tightens `builds/memory.max` when system memory runs low).

Running `buildqd` inside `user/daemon` satisfies Linux's cgroup v2 common-ancestor delegation rule so
an unprivileged `buildqd` can move each build into `user/builds/buildq-<id>`. To point buildq at a
custom delegated directory instead, set `cgroup_root = "/sys/fs/cgroup/..."` in
`~/.config/buildq/config.toml` or `BUILDQ_CGROUP_ROOT`.

</details>
