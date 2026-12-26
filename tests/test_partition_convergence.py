"""Partition verifies every declared property against the on-disk table."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.hw_probe import Partition as ProbedPartition
from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw import partition as partition_module
from zeropoint_agent.nodes.hw.disk import DiskResult
from zeropoint_agent.nodes.hw.partition import Partition, read_table

LINUX = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
SWAP = "0657FD6D-A4AB-43C4-84E5-0933C84B4F4F"


@unittest.skipUnless(shutil.which("sfdisk"), "sfdisk not installed")
class PartitionConvergenceTests(unittest.TestCase):
    """Real sfdisk against a sparse disk image; the kernel view is faked."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.disk = str(Path(self._dir.name) / "disk.img")
        subprocess.run(["truncate", "-s", "100M", self.disk], check=True)
        self.commands = []
        self.present = {"disk": self.disk, "disk-part1": self.disk + "1"}
        self.probed = None
        self.kernel_bytes = None
        real_run = _ops.run

        def recording_run(cmd, **kwargs):
            self.commands.append(list(cmd))
            return real_run(cmd, **kwargs)

        patchers = [
            patch.object(_ops, "run", recording_run),
            patch.object(_ops, "settle"),
            patch.object(_ops, "device_for", self.present.get),
            patch.object(Partition, "_probe", lambda node: self.probed),
            patch.object(
                partition_module, "_sysfs_bytes",
                lambda device: self.kernel_bytes,
            ),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def table(self, script):
        subprocess.run(
            ["sfdisk", "-q", self.disk], input=script, text=True,
            check=True, capture_output=True,
        )

    def entry(self, number=1):
        return read_table(self.disk)["partitions"][number - 1]

    def edits(self):
        return [c for c in self.commands if c[:2] != ["sfdisk", "--json"]]

    def resolve(self, **declared):
        node = Partition(**{
            "number": 1, "size_mb": 20, "type": LINUX.lower(),
            "stable_id": "disk-part1", **declared,
        })
        self.commands.clear()
        return node.resolve(DiskResult(stable_id="disk", device_path=self.disk))

    def test_matching_partition_is_a_verified_no_op(self):
        self.table("label: gpt\n,20M,L\n")
        subprocess.run(
            ["sfdisk", "-q", "--part-label", self.disk, "1", "data"],
            check=True, capture_output=True,
        )
        for declared in ({"label": "data"}, {"type": "L"}, {"type": "83"}):
            with self.subTest(**declared):
                result = self.resolve(**declared)
                self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
                self.assertEqual(self.edits(), [])
                self.assertTrue(self.commands)

    def test_undeclared_type_is_never_verified_edited_or_created(self):
        """Discovered partitions whose type was not probed declare ``""``."""
        self.table("label: gpt\n,20M,U\n")
        result = self.resolve(type="")
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(self.edits(), [])
        self.assertEqual(self.entry()["type"].upper(),
                         "C12A7328-F81F-11D2-BA4B-00A0C93EC93B")

        del self.present["disk-part1"]
        missing = self.resolve(type="")
        self.assertEqual(missing.status, NodeStatus.ERROR)
        self.assertIn("declares no type", missing.error)
        self.assertEqual(self.edits(), [])

    def test_type_and_name_drift_converge_in_place_then_retry_is_a_no_op(self):
        self.table("label: gpt\n,20M,L\n")

        result = self.resolve(type="82", label="scratch")

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(
            [c[:3] for c in self.edits()],
            [["sfdisk", "--no-reread", "--part-type"],
             ["sfdisk", "--no-reread", "--part-label"]],
        )
        entry = self.entry()
        self.assertEqual((entry["type"], entry["name"]), (SWAP, "scratch"))
        self.assertEqual(entry["size"] * 512, 20 * 1024 * 1024)

        again = self.resolve(type="82", label="scratch")
        self.assertEqual(again.status, NodeStatus.SUCCESS, again.error)
        self.assertEqual(self.edits(), [])

    def test_last_partition_grows_into_following_free_space(self):
        self.table("label: gpt\n,20M,L\n")

        result = self.resolve(size_mb=40)

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(len(self.edits()), 1)
        self.assertIn("-N", self.edits()[0])
        self.assertEqual(self.entry()["start"], 2048)
        self.assertEqual(self.entry()["size"] * 512, 40 * 1024 * 1024)
        self.assertEqual(self.resolve(size_mb=40).status, NodeStatus.SUCCESS)
        self.assertEqual(self.edits(), [])

    def test_growth_the_kernel_has_not_seen_waits_for_reboot(self):
        self.table("label: gpt\n,20M,L\n")
        self.kernel_bytes = 20 * 1024 * 1024

        first = self.resolve(size_mb=40)
        retry = self.resolve(size_mb=40)

        self.assertEqual(first.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(retry.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.edits(), [])
        self.kernel_bytes = 40 * 1024 * 1024
        self.assertEqual(self.resolve(size_mb=40).status, NodeStatus.SUCCESS)

    def test_unsafe_growth_is_a_precise_error(self):
        cases = (
            ("label: gpt\n,20M,L\n,20M,L\n", 40, "the last partition"),
            ("label: gpt\n,20M,L\n", 200, "only 98 MiB fit"),
        )
        for script, size_mb, message in cases:
            with self.subTest(message=message):
                self.table(script)
                result = self.resolve(size_mb=size_mb)
                self.assertEqual(result.status, NodeStatus.ERROR)
                self.assertIn(
                    f"size_mb: declared {size_mb} MiB, actual 20 MiB",
                    result.error,
                )
                self.assertIn(message, result.error)
                self.assertEqual(self.edits(), [])

    def test_shrink_is_refused_naming_declared_and_actual(self):
        self.table("label: gpt\n,20M,L\n")

        result = self.resolve(size_mb=10)

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("size_mb: declared 10 MiB", result.error)
        self.assertIn("is 20 MiB", result.error)
        self.assertIn("shrinking", result.error)
        self.assertEqual(self.edits(), [])
        self.assertEqual(self.entry()["size"] * 512, 20 * 1024 * 1024)

    def test_mbr_types_converge_and_names_are_refused(self):
        self.table("label: dos\n,20M,83\n")

        self.assertEqual(
            self.resolve(type="0x83").status, NodeStatus.SUCCESS,
        )
        self.assertEqual(self.edits(), [])
        changed = self.resolve(type="c")
        self.assertEqual(changed.status, NodeStatus.SUCCESS, changed.error)
        self.assertEqual(self.entry()["type"], "c")

        named = self.resolve(type="c", label="data")
        self.assertEqual(named.status, NodeStatus.ERROR)
        self.assertIn("label: declared 'data'", named.error)
        self.assertIn("dos", named.error)

    def test_running_system_partition_is_never_edited(self):
        self.table("label: gpt\n,20M,L\n")
        self.probed = ProbedPartition(
            id="disk-part1", device=self.disk + "1", size=20 * 1024 * 1024,
            number=1, is_root=True,
        )

        result = self.resolve(type="82")

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("root partition", result.error)
        self.assertIn("type", result.error)
        self.assertEqual(self.edits(), [])

    def test_edit_failures_and_read_back_mismatch_are_errors(self):
        self.table("label: gpt\n,20M,L\n")
        real_run = _ops.run
        for returncode, message in ((1, "boom"), (0, "reads back")):
            with self.subTest(returncode=returncode):
                def run(cmd, **kwargs):
                    if "--part-label" in cmd:
                        return _ops.RunResult(returncode, "", "boom")
                    return real_run(cmd, **kwargs)

                with patch.object(_ops, "run", run):
                    result = self.resolve(label="data")
                self.assertEqual(result.status, NodeStatus.ERROR)
                self.assertIn(message, result.error)
                self.assertNotIn("name", self.entry())

    def test_renumbered_entry_is_an_error(self):
        self.table("label: gpt\n,20M,L\n")

        result = self.resolve(number=2)

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("number: declared 2", result.error)

    def test_created_partition_is_then_converged(self):
        self.table("label: gpt\n")
        self.present.pop("disk-part1")
        real_create = _ops.create_partition

        def create(*args):
            self.present["disk-part1"] = self.disk + "1"
            return real_create(*args)

        with patch.object(_ops, "create_partition", create):
            result = self.resolve(label="data")

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        entry = self.entry()
        self.assertEqual((entry["type"], entry["name"]), (LINUX, "data"))
        self.assertEqual(entry["size"] * 512, 20 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
