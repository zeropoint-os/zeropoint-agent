"""ShellScript runs bounded shell commands and never leaves orphans."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes import _process
from zeropoint_agent.nodes.core.shell_script import ShellScript

from test_bounded_process import TREE, _alive, _pids


class ShellScriptTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)
        (self.dir / "tree.sh").write_text(TREE)
        self.tree = f"sh {self.dir / 'tree.sh'} {self.dir}"
        self.ran = self.dir / "ran"
        patcher = patch.object(_process, "TERM_GRACE", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_tree_dead(self):
        deadline = time.monotonic() + 2
        pids = _pids(self.dir)
        while time.monotonic() < deadline and any(map(_alive, pids)):
            time.sleep(0.02)
        self.assertEqual([pid for pid in pids if _alive(pid)], [])

    def test_exec_timeout_kills_the_tree_and_is_retry_safe(self):
        node = ShellScript(exec_cmd=self.tree, verify_cmd="false", timeout=1)
        result = node.resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("timed out after 1s", result.error)
        self.assertIn("Retrying is safe", result.error)
        self.assertEqual(result.output.exit_code, 124)
        self.assert_tree_dead()

    def test_verify_timeout_kills_the_tree_and_does_not_exec(self):
        node = ShellScript(
            exec_cmd=f"touch {self.ran}", verify_cmd=self.tree, timeout=1,
        )
        result = node.resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("verify command timed out", result.error)
        self.assertIn("exec command not run", result.error)
        self.assertFalse(self.ran.exists())
        self.assert_tree_dead()

    def test_missing_verify_command_is_an_error_and_does_not_exec(self):
        node = ShellScript(
            exec_cmd=f"touch {self.ran}", verify_cmd="no-such-zp-command",
        )
        result = node.resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("was not found", result.error)
        self.assertFalse(self.ran.exists())

    def test_missing_exec_command_is_an_explicit_error(self):
        node = ShellScript(exec_cmd="no-such-zp-command", verify_cmd="false")
        result = node.resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("exec command could not run", result.error)
        self.assertIn("was not found", result.error)
        empty = ShellScript(exec_cmd="", verify_cmd="false").resolve(None)
        self.assertEqual(empty.status, NodeStatus.ERROR)

    def test_repeat_resolve_does_not_exec_once_verified(self):
        count = self.dir / "count"
        node = ShellScript(
            exec_cmd=f"echo x >> {count}", verify_cmd=f"test -s {count}",
        )
        self.assertEqual(node.resolve(None).status, NodeStatus.SUCCESS)
        result = node.resolve(None)
        self.assertEqual(result.status, NodeStatus.SUCCESS)
        self.assertTrue(result.output.verified)
        self.assertEqual(count.read_text(), "x\n")

    def test_infinite_timeout_completes_and_invalid_timeout_fails(self):
        node = ShellScript(
            exec_cmd=f"sleep 0.2; touch {self.ran}",
            verify_cmd=f"test -e {self.ran}", timeout=-1,
            env={"ZP_TEST": "1"},
        )
        self.assertEqual(node.resolve(None).status, NodeStatus.SUCCESS)
        self.assertTrue(self.ran.exists())
        for invalid in (0, -2):
            result = ShellScript(exec_cmd="true", timeout=invalid).resolve(None)
            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertIn("timeout must be positive", result.error)


if __name__ == "__main__":
    unittest.main()
