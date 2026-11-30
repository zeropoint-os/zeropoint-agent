"""Partition removal uses the parent disk and deletes the partition table entry."""

import unittest
from unittest.mock import patch

from zeropoint_agent.inode import NodeStatus, ResolveMode
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw.disk import DiskResult
from zeropoint_agent.nodes.hw.partition import Partition
from zeropoint_agent.hw_probe import Partition as ProbedPartition


class PartitionRemovalTests(unittest.TestCase):
    def test_verify_reports_size_and_free_bytes(self):
        node = Partition(
            number=1,
            size_mb=1024,
            stable_id="disk-stable-part1",
        )
        probed = ProbedPartition(
            id="disk-stable-part1",
            device="/dev/sdz1",
            size=1_073_741_824,
            free=536_870_912,
            number=1,
        )
        with (
            patch.object(_ops, "device_for", return_value="/dev/sdz1"),
            patch.object(node, "_probe", return_value=probed),
        ):
            result = node.verify(ResolveMode.LIVE)

        self.assertEqual(result.status, NodeStatus.SUCCESS)
        self.assertEqual(result.output.size, 1_073_741_824)
        self.assertEqual(result.output.free, 536_870_912)

    def test_remove_with_input_deletes_partition(self):
        node = Partition(
            number=3,
            size_mb=128,
            stable_id="disk-stable-part3",
        )
        parent = DiskResult(
            stable_id="disk-stable",
            device_path="/dev/sdz",
        )
        with (
            patch.object(
                _ops,
                "device_for",
                side_effect=["/dev/sdz3", None],
            ),
            patch.object(
                _ops,
                "delete_partition",
                return_value=_ops.RunResult(
                    returncode=0,
                    stdout="",
                    stderr="",
                ),
            ) as delete,
            patch.object(_ops, "settle"),
        ):
            result = node.remove_with_input(parent, ResolveMode.LIVE)

        self.assertEqual(result.status, NodeStatus.SUCCESS)
        delete.assert_called_once_with("/dev/sdz", 3)


if __name__ == "__main__":
    unittest.main()
