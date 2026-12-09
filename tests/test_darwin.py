"""macOS (Darwin) backend: peer credentials, machine figures, process inspection, and the direct
runner's pause, resume and cancel on real processes. Skipped everywhere but macOS."""

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest

from helpers import BASE_CONFIG, FakeMachine  # noqa: F401  (puts src/ on sys.path)

from buildq import common, config, daemon, machine, runners

DARWIN = sys.platform == "darwin"
if DARWIN:
    from buildq import _darwin


def wait_for(predicate, timeout=5.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


@unittest.skipUnless(DARWIN, "macOS backend")
class PeerCredentials(unittest.TestCase):
    def test_a_socketpair_names_this_process(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            self.assertEqual(common.peer_credentials(a), (os.getpid(), os.getuid(), os.getegid()))
            self.assertEqual(common.peer_cred(b), (os.getpid(), os.getuid()))

    def test_a_listening_socket_names_the_client_process(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:  # (short: sun_path is 104 bytes on macOS)
            path = os.path.join(tmp, "s.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(1)
            client = subprocess.Popen([sys.executable, "-c", "import socket, sys, time; s = socket.socket(socket.AF_UNIX); "
                                       "s.connect(sys.argv[1]); time.sleep(5)", path])
            try:
                server.settimeout(10)
                conn, _ = server.accept()
                with conn:
                    self.assertEqual(common.peer_credentials(conn), (client.pid, os.getuid(), os.getegid()))
            finally:
                client.kill()
                client.wait()
                server.close()

    def test_a_socket_that_isnt_local_has_none(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            self.assertIsNone(common.peer_credentials(s))


@unittest.skipUnless(DARWIN, "macOS backend")
class MachineFigures(unittest.TestCase):
    def test_the_summary_is_sane(self):
        m = machine.Machine()
        time.sleep(0.2)
        m.sample(time.monotonic())
        s = m.summary()
        self.assertGreater(s["cores"], 0)
        self.assertEqual(s["cores"], _darwin.sysctl_int("hw.logicalcpu") or s["cores"])
        self.assertEqual(s["mem_total"], _darwin.sysctl_int("hw.memsize"))
        self.assertGreater(s["mem_available"], 0)
        self.assertLessEqual(s["mem_available"], s["mem_total"])
        self.assertGreaterEqual(s["swap_used"], 0)
        self.assertGreaterEqual(s["busy_now"], 0)
        self.assertLessEqual(s["busy_now"], s["cores"] + 0.01)
        for key in ("psi_cpu_some_avg10", "psi_mem_full_avg10", "psi_mem_some_avg10"):
            self.assertTrue(0 <= s[key] <= 100, key)
        self.assertEqual(s["psi_cpu_some_avg10"], 0.0)  # (no CPU pressure figure on macOS)

    def test_cpu_ticks_only_grow(self):
        total0, idle0 = machine.cpu_times()
        time.sleep(0.05)
        total1, idle1 = machine.cpu_times()
        self.assertGreaterEqual(total1, total0)
        self.assertGreaterEqual(idle1, idle0)
        self.assertLessEqual(idle1, total1)

    def test_boot_id_is_stable(self):
        self.assertTrue(machine.boot_id())
        self.assertEqual(machine.boot_id(), machine.boot_id())

    def test_cpu_seconds_of_this_process_match_getrusage(self):
        import resource
        t0 = time.process_time()
        while time.process_time() - t0 < 0.3:
            pass
        s = machine.proc_stat_full(os.getpid())
        ru = resource.getrusage(resource.RUSAGE_SELF)
        measured = (s[5] + s[6]) / machine.CLK_TCK
        self.assertAlmostEqual(measured, ru.ru_utime + ru.ru_stime, delta=0.1)


@unittest.skipUnless(DARWIN, "macOS backend")
class Processes(unittest.TestCase):
    def test_identity_state_and_parents(self):
        me = machine.proc_stat(os.getpid())
        self.assertEqual(me[2], os.getppid())
        self.assertEqual(machine.proc_identity(os.getpid()), me[:2])
        self.assertIsNotNone(machine.proc_stat(1))  # (other users' processes are listed too)
        self.assertIsNone(machine.proc_stat(2 ** 40))
        self.assertTrue(machine.proc_gone(2 ** 30, 1))
        self.assertFalse(machine.proc_gone(os.getpid(), me[0]))
        self.assertTrue(machine.proc_gone(os.getpid(), me[0] + 1))  # another process, by its start

    def test_stopped_and_zombie_states(self):
        p = subprocess.Popen(["/bin/sleep", "30"])
        try:
            start = machine.proc_stat(p.pid)[0]
            os.kill(p.pid, signal.SIGSTOP)
            self.assertTrue(wait_for(lambda: machine.proc_stat(p.pid)[1] == "T"))
            os.kill(p.pid, signal.SIGCONT)
            self.assertTrue(wait_for(lambda: machine.proc_stat(p.pid)[1] != "T"))
            p.kill()
            self.assertTrue(wait_for(lambda: (machine.proc_stat(p.pid) or (0, "Z"))[1] == "Z"))
            self.assertTrue(machine.proc_gone(p.pid, start))
        finally:
            p.kill()
            p.wait()
        self.assertIsNone(machine.proc_stat(p.pid))

    def test_argv_environment_cwd_and_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            env = dict(os.environ, BUILDQ_JOB="darwin-test-job")
            # (not /bin/sleep: macOS hides an Apple platform binary's environment from other processes)
            p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env, cwd=tmp)
            try:
                self.assertTrue(wait_for(lambda: machine.proc_cmdline(p.pid)[1:] == ["-c", "import time; time.sleep(30)"]))
                self.assertEqual(machine.proc_cwd(p.pid), tmp)
                self.assertIn(p.pid, machine.tagged_processes("darwin-test-job"))
                self.assertEqual(machine.proc_children(os.getpid()), [p.pid])
                self.assertEqual(machine.proc_ppid_comm(p.pid), (os.getpid(), _darwin.proc_comm(os.getpid())))
                mem = machine.proc_memory(p.pid)
                self.assertGreater(mem[0], 0)
            finally:
                p.kill()
                p.wait()

    def test_signals_are_pinned_to_the_start_time(self):
        p = subprocess.Popen(["/bin/sleep", "30"])
        try:
            start = machine.proc_stat(p.pid)[0]
            self.assertFalse(machine.pidfd_signal(p.pid, start + 1, signal.SIGKILL))  # not that process
            self.assertIsNone(p.poll())
            self.assertTrue(machine.pidfd_signal(p.pid, start, signal.SIGKILL))
            self.assertEqual(p.wait(5), -signal.SIGKILL)
        finally:
            p.kill()
            p.wait()

    def test_a_framework_python_daemon_is_recognised(self):
        self.assertTrue(machine._cmdline_is_buildqd(
            ["/opt/homebrew/Frameworks/Python.framework/Versions/3.13/Resources/Python.app/Contents/MacOS/Python",
             "/Users/u/.local/bin/buildqd", "--socket", "/tmp/x.sock"]))
        self.assertFalse(machine._cmdline_is_buildqd(["/usr/bin/Python", "/usr/local/bin/other"]))


@unittest.skipUnless(DARWIN, "macOS backend")
class Runners(unittest.TestCase):
    def test_auto_is_direct_and_linux_runners_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write(BASE_CONFIG)
            d = daemon.Daemon(cfg_path, os.path.join(tmp, "state"), machine=FakeMachine(),
                              queries=common.InlineExecutor())
            try:
                cfg = config.Config({}, 64 << 30, 8)
                self.assertIs(d.runner_for_config(cfg), d.runners["direct"])
                for name in ("systemd", "cgroup"):
                    cfg.runner = name
                    with self.assertRaisesRegex(daemon.RunnerUnavailableError, "needs Linux"):
                        d.runner_for_config(cfg)
            finally:
                d.stop_memory_watch()

    def test_jobserver_counts_its_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            js = runners.Jobserver(os.path.join(tmp, "fifo"), create=True)
            try:
                js.resize(5)
                self.assertEqual(js.free(), 5)
                js.resize(2)
                self.assertEqual(js.free(), 2)
            finally:
                js.close()

    def test_the_socket_path_fits_sun_path(self):
        for state in ("~/.local/state/buildq", "/Users/" + "x" * 90 + "/state"):
            path = os.path.join(common.runtime_dir(state), "buildq.sock")
            self.assertLessEqual(len(path.encode()), 103, path)
            self.assertFalse(path.startswith(os.environ.get("TMPDIR") or "/nonexistent"))


@unittest.skipUnless(DARWIN, "macOS backend")
class DirectRunnerProcessTree(unittest.TestCase):
    """A stand-in build: a session-leading parent (as the supervisor is) with a child and its child,
    and a child that left the session, all counting so that a pause shows."""

    SCRIPT = r"""
import os, subprocess, sys, time
env = dict(os.environ)
kids = [subprocess.Popen([sys.executable, "-c", sys.argv[2], sys.argv[1] + ".c1", "nest", sys.argv[2]], env=env)]
kids.append(subprocess.Popen([sys.executable, "-c", sys.argv[2], sys.argv[1] + ".c2", "", sys.argv[2]], env=env,
                             start_new_session=True))  # left the session
time.sleep(120)
"""
    COUNTER = r"""
import subprocess, sys, time
if sys.argv[2] == "nest":  # a grandchild counting as well
    subprocess.Popen([sys.executable, "-c", sys.argv[3], sys.argv[1] + ".g", "", sys.argv[3]])
n = 0
while True:
    n += 1
    with open(sys.argv[1], "w") as f:
        f.write(str(n))
    time.sleep(0.02)
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.job = f"darwin-tree-{os.getpid()}-{time.monotonic_ns()}"
        base = os.path.join(self.tmp.name, "n")
        env = dict(os.environ, BUILDQ_JOB=self.job)
        self.leader = subprocess.Popen([sys.executable, "-c", self.SCRIPT, base, self.COUNTER], env=env,
                                       start_new_session=True)
        self.addCleanup(self.cleanup)
        self.counters = [base + ".c1", base + ".c1.g", base + ".c2"]
        self.assertTrue(wait_for(lambda: all(os.path.exists(c) for c in self.counters), timeout=15))
        start = machine.proc_stat(self.leader.pid)[0]
        self.ticket = types.SimpleNamespace(id=self.job, pid=self.leader.pid, pid_start=start)

    def cleanup(self):
        for pid in machine.tagged_processes(self.job):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if self.leader.poll() is None:
            self.leader.kill()
        self.leader.wait()

    def reads(self):
        out = []
        for c in self.counters:
            with open(c) as f:
                out.append(f.read())
        return out

    def test_pause_resume_and_cancel(self):
        runner = runners.DirectRunner()
        info = machine.proc_tree_info(self.ticket.pid, self.ticket.pid_start, self.job)
        self.assertTrue(info["sup_alive"])
        self.assertEqual(len(info["descendants"]), 3)  # two children (one in a session of its own), a grandchild

        runner.freeze(self.ticket, True)
        self.assertTrue(wait_for(lambda: runner.freeze_state(self.ticket)[:2] == (True, True)))
        before = self.reads()
        time.sleep(0.3)
        self.assertEqual(self.reads(), before, "a paused build kept running")

        runner.freeze(self.ticket, False)
        self.assertTrue(wait_for(lambda: runner.freeze_state(self.ticket)[0] is False))
        self.assertTrue(wait_for(lambda: all(a != b for a, b in zip(self.reads(), before)), timeout=5),
                        "a resumed build didn't carry on")

        tree = info["descendants"]
        runner.stop(self.ticket, force=True)
        self.leader.wait(10)
        self.assertTrue(wait_for(lambda: all(machine.proc_stat(p) is None or machine.proc_stat(p)[1] == "Z"
                                             for p in tree), timeout=10), "a cancelled build left processes")
        self.assertEqual(machine.tagged_processes(self.job), [])

    def test_the_tree_is_measured(self):
        snap = machine.proc_trees_snapshot({self.job: (self.ticket.pid, self.ticket.pid_start)})[self.job]
        self.assertTrue(snap["mem_ok"])
        self.assertGreater(snap["mem"], 0)
        self.assertEqual(len(snap["descendants"]), 3)
        self.assertFalse(snap["own_stopped"])
        time.sleep(0.5)
        later = machine.proc_trees_snapshot({self.job: (self.ticket.pid, self.ticket.pid_start)})[self.job]
        self.assertGreaterEqual(later["cpu_usec"], snap["cpu_usec"])


if __name__ == "__main__":
    unittest.main()
