"""Managed filesystem kinds converge their declared label in place."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes._systemd import CommandResult, SystemdUnits
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw import filesystem as filesystem_module
from zeropoint_agent.nodes.hw.btrfs import BtrfsFilesystem
from zeropoint_agent.nodes.hw.ext4 import Ext4Filesystem
from zeropoint_agent.nodes.hw.fat import FatFilesystem
from zeropoint_agent.nodes.hw.filesystem import probe
from zeropoint_agent.nodes.hw.partition import PartitionResult
from zeropoint_agent.nodes.hw.xfs import XfsFilesystem

TOOLS = {
    Ext4Filesystem: ("mkfs.ext4", "e2label"),
    XfsFilesystem: ("mkfs.xfs", "xfs_admin"),
    BtrfsFilesystem: ("mkfs.btrfs", "btrfs"),
    FatFilesystem: ("mkfs.vfat", "fatlabel"),
}
AVAILABLE = [
    kind for kind, tools in TOOLS.items()
    if all(shutil.which(tool) for tool in tools)
]
HAVE_BLKID = bool(shutil.which("blkid") and shutil.which("wipefs"))


def systemctl(command, timeout=None):
    return CommandResult(1 if command[1] == "is-enabled" else 0)


@unittest.skipUnless(HAVE_BLKID and AVAILABLE, "blkid or mkfs tools missing")
class FilesystemLabelTests(unittest.TestCase):
    """Real mkfs/label tools/blkid against sparse images; nothing mounts."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.commands = []
        self.fake = {}
        real_run = _ops.run

        def recording_run(cmd, **kwargs):
            self.commands.append(list(cmd))
            if cmd[0] in self.fake:
                return self.fake[cmd[0]]
            return real_run(cmd, **kwargs)

        units = SystemdUnits(str(self.root / "units"), systemctl)
        patchers = [patch.object(_ops, "run", recording_run)]
        patchers += [patch.object(kind, "systemd", units) for kind in TOOLS]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def established(self, kind, label="first"):
        path = self.root / f"{kind.BLKID_TYPE}.img"
        subprocess.run(["truncate", "-s", "320M", str(path)], check=True)
        part = PartitionResult(number=1, size_mb=320, device_path=str(path))
        node = kind(label=label)
        node.id = f"disks/{kind.BLKID_TYPE}/fs"
        result = node.resolve(part)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        return node, part

    def changes(self):
        return [
            c for c in self.commands
            if c[0].startswith("mk") or c[0] in {
                "wipefs", "e2label", "xfs_admin", "btrfs", "fatlabel",
                "mount", "umount",
            }
        ]

    def each_kind(self):
        for kind in AVAILABLE:
            with self.subTest(kind=kind.__name__):
                self.commands.clear()
                self.fake.clear()
                yield kind

    def test_fresh_filesystem_is_created_with_its_label(self):
        for kind in self.each_kind():
            node, part = self.established(kind, "first")
            self.assertEqual(probe(part.device_path).label, "first")
            changes = self.changes()
            self.assertEqual(len(changes), 1)
            self.assertIn("first", changes[0])
            self.assertTrue(changes[0][0].startswith("mkfs"))

    def test_changed_label_converges_in_place_then_is_a_no_op(self):
        for kind in self.each_kind():
            node, part = self.established(kind, "first")
            uuid = probe(part.device_path).uuid
            node.label = "second"
            self.commands.clear()

            result = node.resolve(part)

            self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
            self.assertEqual(result.output.label, "second")
            current = probe(part.device_path)
            self.assertEqual((current.label, current.uuid), ("second", uuid))
            self.assertEqual(
                self.changes(), [node.label_command(part.device_path, "second")],
            )

            self.commands.clear()
            again = node.resolve(part)
            self.assertEqual(again.status, NodeStatus.SUCCESS, again.error)
            self.assertEqual(self.changes(), [])

    def test_external_label_drift_is_reconverged(self):
        for kind in self.each_kind():
            node, part = self.established(kind, "first")
            subprocess.run(
                node.label_command(part.device_path, "tampered"),
                check=True, capture_output=True,
            )
            self.commands.clear()

            result = node.resolve(part)

            self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
            self.assertEqual(probe(part.device_path).label, "first")
            self.assertEqual(
                self.changes(), [node.label_command(part.device_path, "first")],
            )

    def test_undeclared_label_leaves_the_existing_label_untouched(self):
        for kind in self.each_kind():
            node, part = self.established(kind, "first")
            for undeclared in (None, ""):
                node.label = undeclared
                self.commands.clear()
                result = node.resolve(part)
                self.assertEqual(result.status, NodeStatus.SUCCESS)
                self.assertEqual(result.output.label, "first")
                self.assertEqual(self.changes(), [])

    def test_label_tool_failure_is_an_error_without_reformatting(self):
        for kind in self.each_kind():
            node, part = self.established(kind, "first")
            node.label = "second"
            tool = node.label_command(part.device_path, "second")[0]
            self.fake[tool] = _ops.RunResult(1, "", "boom")
            self.commands.clear()

            result = node.resolve(part)

            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertIn("boom", result.error)
            self.assertIn("'second'", result.error)
            self.assertEqual(probe(part.device_path).label, "first")
            self.assertFalse([c for c in self.changes() if c[0] != tool])

    def test_label_that_does_not_read_back_is_an_error(self):
        for kind in self.each_kind():
            node, part = self.established(kind, "first")
            node.label = "second"
            tool = node.label_command(part.device_path, "second")[0]
            self.fake[tool] = _ops.RunResult(0, "", "")

            result = node.resolve(part)

            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertIn("reads back label 'first'", result.error)

    def test_held_device_relabels_only_where_the_tool_works_online(self):
        for kind in self.each_kind():
            node, part = self.established(kind, "first")
            node.label = "second"
            self.commands.clear()
            with patch.object(
                filesystem_module, "device_in_use", return_value=True,
            ):
                result = node.resolve(part)
            if kind.LABEL_ONLINE:
                self.assertEqual(
                    result.status, NodeStatus.SUCCESS, result.error,
                )
                self.assertEqual(probe(part.device_path).label, "second")
            else:
                self.assertEqual(result.status, NodeStatus.ERROR)
                self.assertIn("in use", result.error)
                self.assertEqual(self.changes(), [])
                self.assertEqual(probe(part.device_path).label, "first")

    def test_overlong_label_is_rejected_before_anything_runs(self):
        for kind in self.each_kind():
            path = self.root / "untouched.img"
            subprocess.run(["truncate", "-s", "1M", str(path)], check=True)
            node = kind(label="x" * (kind.LABEL_MAX + 1))
            node.id = "disks/x/fs"

            result = node.resolve(
                PartitionResult(number=1, size_mb=1, device_path=str(path)),
            )

            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertIn(f"at most {kind.LABEL_MAX} bytes", result.error)
            self.assertEqual(self.commands, [])
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
