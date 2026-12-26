"""daemon-reload after unit-file changes survives timeouts and retries."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from zeropoint_agent.nodes._systemd import (
    CommandResult,
    SystemdTimeout,
    SystemdUnits,
)


class FakeSystemd:
    """``systemctl`` that tracks what systemd has loaded from ``unit_dir``.

    ``reload_timeouts`` daemon-reloads time out; ``reload_completes`` says
    whether systemd still finishes them after the caller gave up.
    """

    def __init__(self, unit_dir):
        self.unit_dir = Path(unit_dir)
        self.loaded = {}
        self.calls = []
        self.enabled = set()
        self.reload_timeouts = 0
        self.reload_completes = False

    def _disk(self):
        return {
            path.name: path.read_text() for path in self.unit_dir.iterdir()
            if not path.name.startswith(".")
        }

    def __call__(self, command, timeout=None):
        command = list(command)
        self.calls.append(command)
        verb, name = command[1], command[-1]
        if verb == "daemon-reload":
            if self.reload_timeouts:
                self.reload_timeouts -= 1
                if self.reload_completes:
                    self.loaded = self._disk()
                raise subprocess.TimeoutExpired(command, timeout)
            self.loaded = self._disk()
        elif verb == "show":
            stale = self._disk().get(name) != self.loaded.get(name)
            return CommandResult(0, "yes\n" if stale else "no\n")
        elif verb == "is-enabled":
            return CommandResult(0 if name in self.enabled else 1)
        elif verb == "enable":
            self.enabled.add(name)
        return CommandResult(0)

    def reloads(self):
        return sum(call[1] == "daemon-reload" for call in self.calls)


class DaemonReloadTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.systemd = FakeSystemd(self._dir.name)
        self.units = SystemdUnits(self._dir.name, self.systemd, timeout=5)

    def test_timed_out_unfinished_reload_is_retried_with_unchanged_file(self):
        self.systemd.reload_timeouts = 1
        with self.assertRaises(SystemdTimeout) as caught:
            self.units.ensure("zp-a.service", "[Unit]\n")
        self.assertEqual(caught.exception.operation, "daemon-reload")
        self.assertTrue(self.units.reload_pending())
        self.assertEqual(self.units.pending_reload(), ["zp-a.service"])
        self.assertNotIn("zp-a.service", self.systemd.loaded)

        # Disk content is already identical; the marker still forces reload.
        self.assertTrue(self.units.ensure("zp-a.service", "[Unit]\n",
                                          enable=False))
        self.assertEqual(self.systemd.reloads(), 2)
        self.assertEqual(self.systemd.loaded["zp-a.service"], "[Unit]\n")
        self.assertFalse(self.units.reload_pending())

    def test_timed_out_but_completed_reload_succeeds(self):
        self.systemd.reload_timeouts = 1
        self.systemd.reload_completes = True
        with self.assertLogs("zeropoint_agent.nodes._systemd", "WARNING") as log:
            self.assertTrue(self.units.ensure("zp-a.service", "[Unit]\n"))
        self.assertIn("NeedDaemonReload=no", log.output[0])
        self.assertIn(
            ["systemctl", "show", "--property=NeedDaemonReload", "--value",
             "zp-a.service"],
            self.systemd.calls,
        )
        self.assertFalse(self.units.reload_pending())
        self.assertIn("zp-a.service", self.systemd.enabled)

    def test_boot_config_reload_timeout_is_never_assumed_complete(self):
        """A non-unit change (fstab) names no unit to verify, so a timed-out
        reload keeps the marker even if it may have finished."""
        self.systemd.reload_timeouts = 1
        self.systemd.reload_completes = True
        with self.assertRaises(SystemdTimeout):
            self.units.request_reload()
        self.assertTrue(self.units.reload_pending())
        self.assertTrue(self.units.reload_if_needed())
        self.assertFalse(self.units.reload_pending())
        self.assertFalse(self.units.reload_if_needed())
        self.assertEqual(self.systemd.reloads(), 2)

    def test_unchanged_file_without_marker_does_not_reload(self):
        self.units.ensure("zp-a.service", "[Unit]\n")
        self.systemd.calls.clear()
        self.assertFalse(self.units.ensure("zp-a.service", "[Unit]\n"))
        self.assertEqual(self.systemd.reloads(), 0)
        self.assertFalse(self.units.reload_if_needed())

    def test_marker_is_written_before_the_unit_and_cleared_after_reload(self):
        seen = []
        real_write = self.units._write_atomic

        def spy(name, content, mode):
            seen.append((name, self.units.reload_pending()))
            real_write(name, content, mode)

        self.units._write_atomic = spy
        self.units.install("zp-a.service", "[Unit]\n")
        self.assertEqual(seen[-1], ("zp-a.service", True))
        self.assertTrue(os.path.exists(self.units.reload_marker))
        self.units.daemon_reload()
        self.assertFalse(os.path.exists(self.units.reload_marker))

    def test_removal_reload_timeout_is_retried(self):
        self.units.ensure("zp-a.service", "[Unit]\n", enable=False)
        self.systemd.reload_timeouts = 1
        with self.assertRaises(SystemdTimeout):
            self.units.remove("zp-a.service")
        self.assertEqual(self.units.pending_reload(), ["zp-a.service"])
        # The file is gone, so remove() finds nothing, yet still reloads.
        self.assertFalse(self.units.remove("zp-a.service"))
        self.assertFalse(self.units.reload_pending())
        self.assertNotIn("zp-a.service", self.systemd.loaded)


if __name__ == "__main__":
    unittest.main()
