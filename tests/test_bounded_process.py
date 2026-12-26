"""Bounded subprocesses and host-operation serialisation (real processes)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from unittest.mock import patch

from zeropoint_agent.nodes import _process, _systemd
from zeropoint_agent.nodes._process import run_bounded
from zeropoint_agent.nodes.hw._firmware import DriverHost, RunResult
from zeropoint_agent.nodes.hw._host_ops import HostOperationTimeout

# Parent -> child -> grandchild; the grandchild ignores SIGTERM like a
# stubborn mkinitramfs helper. Each records its pid.
TREE = r"""
echo $$ > "$1/parent"
sh -c '
  echo $$ > "$1/child"
  sh -c "trap \"\" TERM; echo \$\$ > \"$1/grandchild\"; while :; do sleep 0.05; done" &
  wait
' sh "$1" &
wait
"""


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            state = handle.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def _pids(directory: Path, names=("parent", "child", "grandchild")):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if all((directory / name).exists() and (directory / name).read_text()
               for name in names):
            return [int((directory / name).read_text()) for name in names]
        time.sleep(0.02)
    raise AssertionError("process tree did not start")


class BoundedProcessTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)
        patcher = patch.object(_process, "TERM_GRACE", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_timeout_kills_and_reaps_the_whole_tree(self):
        started = time.monotonic()
        result = run_bounded(["sh", "-c", TREE, "sh", str(self.dir)],
                             timeout=0.5, grace=0.3)
        elapsed = time.monotonic() - started
        self.assertTrue(result.timed_out)
        self.assertEqual(result.returncode, 124)
        self.assertIn("process tree terminated", result.stderr)
        self.assertLess(elapsed, 5)
        pids = _pids(self.dir)
        time.sleep(0.1)
        for pid in pids:
            self.assertFalse(_alive(pid), f"pid {pid} survived the timeout")

    def test_infinite_timeout_runs_to_completion(self):
        result = run_bounded(["sh", "-c", "sleep 0.3; echo done"], timeout=-1)
        self.assertFalse(result.timed_out)
        self.assertEqual((result.returncode, result.stdout), (0, "done"))
        with self.assertRaises(ValueError):
            run_bounded(["true"], timeout=0)

    def test_missing_executable(self):
        result = run_bounded(["/nonexistent/zeropoint-tool"], timeout=1)
        self.assertTrue(result.not_found)
        self.assertEqual(result.returncode, 127)

    def test_systemd_runner_kills_tree_and_raises_timeout(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            _systemd._run(["sh", "-c", TREE, "sh", str(self.dir)],
                          timeout=0.5)
        pids = _pids(self.dir)
        time.sleep(0.1)
        self.assertFalse(any(_alive(pid) for pid in pids))

    def test_driver_host_runner_reports_typed_timeout(self):
        host = DriverHost(state_dir=str(self.dir / "state"),
                          boot_dir=str(self.dir / "boot"),
                          package_locks=lambda: [], boot_writers=lambda: [])
        with host.operation(0.5):
            result = host.host_ops.execute(
                ["sh", "-c", TREE, "sh", str(self.dir)], "test tree",
                raise_timeout=False)
            self.assertTrue(result.timed_out)
        with host.operation(0.5), self.assertRaises(HostOperationTimeout) as \
                caught:
            host.host_ops.execute(["sleep", "5"], "sleep")
        self.assertIn("sleep timed out (operation timeout 0.5s)",
                      str(caught.exception))
        time.sleep(0.1)
        self.assertFalse(any(_alive(pid) for pid in _pids(self.dir)))


class SeamRunnerTests(unittest.TestCase):
    """Every timed subprocess in the node seams kills its whole tree."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)
        patcher = patch.object(_process, "TERM_GRACE", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_tree_gone(self):
        pids = _pids(self.dir)
        time.sleep(0.1)
        for pid in pids:
            self.assertFalse(_alive(pid), f"pid {pid} survived the timeout")

    def test_hw_ops_run_kills_tree_then_raises_timeout(self):
        from zeropoint_agent.nodes.hw import _ops
        with self.assertRaises(subprocess.TimeoutExpired):
            _ops.run(["sh", "-c", TREE, "sh", str(self.dir)], timeout=0.5)
        self.assert_tree_gone()
        echoed = _ops.run(["cat"], input_text="label: gpt\n", timeout=5)
        self.assertEqual(echoed.stdout, "label: gpt")
        with self.assertRaises(FileNotFoundError):
            _ops.run(["zeropoint-no-such-tool"], timeout=5)

    def test_systemd_escape_kills_tree_and_raises_systemd_timeout(self):
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        tool = bin_dir / "systemd-escape"
        tool.write_text("#!/bin/sh\n" + TREE.replace('"$1', f'"{self.dir}'))
        tool.chmod(0o755)
        path = f"{bin_dir}:{_systemd.os.environ.get('PATH', '')}"
        with patch.dict(_systemd.os.environ, {"PATH": path}), \
                patch.object(_systemd, "ESCAPE_TIMEOUT", 0.5):
            with self.assertRaises(_systemd.SystemdTimeout):
                _systemd.systemd_escape_path("/mnt/data")
        self.assert_tree_gone()

    def test_systemd_escape_falls_back_without_the_tool(self):
        with patch.dict(_systemd.os.environ, {"PATH": str(self.dir)}):
            self.assertEqual(_systemd.systemd_escape_path("/mnt/my data"),
                             "mnt-my\\x20data")

    def test_intel_gpu_lspci_runs_bounded(self):
        from zeropoint_agent.nodes.hw import intel_gpu
        self.assertIs(intel_gpu.run_bounded, run_bounded)
        self.assertFalse(hasattr(intel_gpu, "subprocess"))


class InitramfsSerialisationTests(unittest.TestCase):
    """Two driver kinds (separate hosts) never write boot artifacts at once."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        (self.root / "boot").mkdir()
        (self.root / "boot/vmlinuz-6.1").write_text("k")
        (self.root / "boot/initrd.img-6.1").write_text("i")
        self.lock = str(self.root / "host-operations.lock")
        self.active = 0
        self.peak = 0
        self.guard = threading.Lock()

    def fake_run(self, command, timeout=None, env=None):
        with self.guard:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.2)
        (self.root / "boot/initrd.img-6.1").write_text("new")
        with self.guard:
            self.active -= 1
        return RunResult(0)

    def host(self):
        host = DriverHost(
            run=self.fake_run, state_dir=str(self.root / "state"),
            boot_dir=str(self.root / "boot"), host_lock_path=self.lock,
            package_locks=lambda: [], boot_writers=lambda: [],
        )
        host.host_ops.poll_interval = 0.01
        return host

    def test_no_parallel_initramfs_writers_across_nodes_and_threads(self):
        hosts = [self.host(), self.host()]
        results = []

        def refresh(host):
            with host.operation(30):
                results.append(host.update_initramfs())

        threads = [threading.Thread(target=refresh, args=(host,))
                   for host in hosts * 2]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual([r.ok for r in results], [True] * 4)
        self.assertEqual(self.peak, 1)

    def test_waits_for_another_agent_process_holding_the_lock(self):
        holder = subprocess.Popen([
            sys.executable, "-c",
            "import fcntl, sys, time\n"
            f"f = open({self.lock!r}, 'w')\n"
            "fcntl.flock(f, fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "time.sleep(0.6)\n",
        ], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        host = self.host()
        with host.operation(0.2), self.assertRaises(HostOperationTimeout) as \
                caught:
            host.update_initramfs()
        self.assertIn("Zeropoint host lock", str(caught.exception))
        self.assertEqual(self.peak, 0)

        started = time.monotonic()
        with host.operation(30):
            self.assertTrue(host.update_initramfs().ok)
        self.assertGreater(time.monotonic() - started, 0.1)
        self.assertEqual(self.peak, 1)


if __name__ == "__main__":
    unittest.main()
