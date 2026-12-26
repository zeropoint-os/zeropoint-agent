import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes._process import BoundedResult
from zeropoint_agent.nodes.config import directory
from zeropoint_agent.nodes.config.directory import DirectoryVar


class _Crash(BaseException):
    """Simulates process death: escapes DirectoryVar's error handling."""


class _CrashInjector:
    """Crash before or after the k-th side-effecting migration step."""

    def __init__(self, crash_at, after):
        self.crash_at = crash_at
        self.after = after
        self.step = 0
        self.crashed = False
        self._patches = []

    def _wrap(self, original):
        def wrapper(*args, **kwargs):
            step = self.step
            self.step += 1
            if step == self.crash_at and not self.after:
                self.crashed = True
                raise _Crash()
            result = original(*args, **kwargs)
            if step == self.crash_at and self.after:
                self.crashed = True
                raise _Crash()
            return result
        return wrapper

    def __enter__(self):
        targets = [
            (directory, "_write_marker"),
            (directory, "_clear_marker"),
            (directory, "_copy_tree"),
            (directory.os, "rename"),
            (directory.shutil, "rmtree"),
        ]
        for owner, name in targets:
            p = patch.object(owner, name, self._wrap(getattr(owner, name)))
            p.start()
            self._patches.append(p)
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


class DirectoryVarMoveTests(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.base = Path(self._root.name)
        self.reset()

    def tearDown(self):
        self._root.cleanup()

    def reset(self):
        for child in self.base.iterdir():
            shutil.rmtree(child)
        self.a, self.b, self.c = (self.base / n for n in "abc")
        (self.a / "sub").mkdir(parents=True)
        (self.a / "data.txt").write_text("live")
        (self.a / "sub" / "more.txt").write_text("more")
        self.node = DirectoryVar(name="dir", value=str(self.a))
        self.node.id = "modules/m/dir"

    def edit(self, value):
        old = {"name": self.node.name, "value": self.node.value}
        self.node.on_config_changed(old, {**old, "value": str(value)})
        self.node.value = str(value)

    def resolve(self):
        result = self.node.resolve(None)
        if result.status == NodeStatus.SUCCESS:
            self.node.on_result_applied(result)
        return result

    def assert_migrated(self, src, dst):
        self.assertEqual((dst / "data.txt").read_text(), "live")
        self.assertEqual((dst / "sub" / "more.txt").read_text(), "more")
        self.assertFalse(src.exists())
        self.assertFalse(directory._marker_path(dst).exists())
        self.assertFalse(directory._incoming(dst).exists())
        self.assertEqual(
            sorted(p.name for p in self.base.iterdir()), [dst.name])
        self.assertIsNone(self.node.previous_value)

    def _crash_every_boundary(self, cross_fs):
        crash_at, total = 0, None
        while True:
            for after in (False, True):
                with self.subTest(cross_fs=cross_fs, step=crash_at,
                                  after=after):
                    self.reset()
                    self.edit(self.b)
                    with patch.object(directory, "_same_filesystem",
                                      return_value=not cross_fs):
                        with _CrashInjector(crash_at, after) as injector:
                            try:
                                self.resolve()
                            except _Crash:
                                pass
                        if not injector.crashed:
                            total = injector.step
                            break
                        self.assertEqual(self.node.previous_value,
                                         str(self.a))
                        result = self.resolve()
                    self.assertEqual(result.status, NodeStatus.SUCCESS,
                                     result.error)
                    self.assert_migrated(self.a, self.b)
            if total is not None:
                return total
            crash_at += 1

    def test_same_fs_crash_at_every_boundary_converges(self):
        self.assertGreaterEqual(self._crash_every_boundary(False), 3)

    def test_cross_fs_crash_at_every_boundary_converges(self):
        self.assertGreaterEqual(self._crash_every_boundary(True), 7)

    def test_crash_midway_through_source_deletion_converges(self):
        self.edit(self.b)
        real_rmtree = shutil.rmtree

        def partial_rmtree(path, *args, **kwargs):
            (Path(path) / "data.txt").unlink()
            raise _Crash()

        with patch.object(directory, "_same_filesystem", return_value=False):
            with patch.object(directory.shutil, "rmtree", partial_rmtree):
                with self.assertRaises(_Crash):
                    self.resolve()
            state = json.loads(directory._marker_path(self.b).read_text())
            self.assertEqual(state["phase"], "renamed")
            self.assertEqual(state["source"], str(self.a))
            self.assertEqual(state["node"], "modules/m/dir")
            with patch.object(directory.shutil, "rmtree", real_rmtree):
                self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assert_migrated(self.a, self.b)

    def test_foreign_destination_without_marker_is_untouched(self):
        self.b.mkdir()
        (self.b / "theirs.txt").write_text("foreign")
        self.edit(self.b)
        for cross_fs in (False, True):
            with patch.object(directory, "_same_filesystem",
                              return_value=not cross_fs):
                result = self.resolve()
            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertIn("not a migration owned by this node", result.error)
            self.assertEqual(sorted(p.name for p in self.b.iterdir()),
                             ["theirs.txt"])
            self.assertTrue((self.a / "data.txt").exists())
            self.assertFalse(directory._marker_path(self.b).exists())

    def test_destination_appearing_after_marker_is_not_overwritten(self):
        self.edit(self.b)
        with patch.object(directory, "_same_filesystem", return_value=False):
            with _CrashInjector(1, after=True):  # after the copy
                with self.assertRaises(_Crash):
                    self.resolve()
            self.b.mkdir()
            result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("appeared", result.error)
        self.assertEqual(list(self.b.iterdir()), [])
        self.assertTrue((self.a / "data.txt").exists())

    def test_marker_owned_by_another_node_is_refused(self):
        self.edit(self.b)
        other = DirectoryVar(name="other", value=str(self.c))
        other.id = "modules/other/dir"
        self.c.mkdir()
        other.on_config_changed({"value": str(self.c)},
                                {"value": str(self.b)})
        other.value = str(self.b)
        with patch.object(directory, "_same_filesystem", return_value=False):
            with _CrashInjector(1, after=True):
                with self.assertRaises(_Crash):
                    other.resolve(None)
            result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("modules/other/dir", result.error)
        self.assertTrue((self.a / "data.txt").exists())

    def test_copy_failure_reports_error_and_retry_resumes(self):
        self.edit(self.b)
        with patch.object(directory, "_same_filesystem", return_value=False):
            with patch.object(directory, "run_bounded", return_value=(
                    BoundedResult(23, "", "disk full"))):
                result = self.resolve()
            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertIn("rsync exited 23: disk full", result.error)
            self.assertTrue((self.a / "data.txt").exists())
            self.assertEqual(
                json.loads(directory._marker_path(self.b).read_text())["phase"],
                "copying")
            self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assert_migrated(self.a, self.b)

    def test_consecutive_edits_move_from_earliest_source(self):
        self.edit(self.b)
        self.edit(self.c)
        self.assertEqual(self.node.previous_value, str(self.a))
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assert_migrated(self.a, self.c)

    def test_edit_back_before_resolve_is_noop(self):
        self.edit(self.b)
        self.edit(self.a)
        self.assertIsNone(self.node.previous_value)
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertEqual((self.a / "data.txt").read_text(), "live")
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), ["a"])

    def test_move_and_move_back(self):
        for cross_fs in (False, True):
            with patch.object(directory, "_same_filesystem",
                              return_value=not cross_fs):
                self.edit(self.b)
                self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
                self.assert_migrated(self.a, self.b)
                self.edit(self.a)
                self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
                self.assert_migrated(self.b, self.a)

    def test_edit_away_is_rejected_once_data_was_renamed(self):
        self.edit(self.b)
        with patch.object(directory, "_same_filesystem", return_value=False):
            with patch.object(directory.shutil, "rmtree",
                              side_effect=_Crash()):
                with self.assertRaises(_Crash):
                    self.resolve()
        with self.assertRaisesRegex(ValueError, "phase renamed"):
            self.edit(self.c)
        with self.assertRaisesRegex(ValueError, "phase renamed"):
            self.edit(self.a)
        self.assertEqual(self.node.value, str(self.b))
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assert_migrated(self.a, self.b)

    def test_retarget_during_copy_then_stale_staging_is_discarded(self):
        self.edit(self.b)
        with patch.object(directory, "_same_filesystem", return_value=False):
            with _CrashInjector(1, after=True):  # after the copy
                with self.assertRaises(_Crash):
                    self.resolve()
            self.edit(self.c)
            self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
            self.assertEqual((self.c / "data.txt").read_text(), "live")
            self.assertFalse(self.a.exists())
            # The stale staging for b is reclaimed by the next move there.
            self.edit(self.b)
            self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assert_migrated(self.c, self.b)


if __name__ == "__main__":
    unittest.main()
