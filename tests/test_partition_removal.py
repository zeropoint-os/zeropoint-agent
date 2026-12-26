"""Partition removal uses the parent disk and deletes the partition table entry."""

import unittest
from unittest.mock import patch

from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw import partition as partition_module
from zeropoint_agent.nodes.hw.disk import DiskResult
from zeropoint_agent.nodes.hw.partition import Partition
from zeropoint_agent.hw_probe import Partition as ProbedPartition


class PartitionRemovalTests(unittest.TestCase):
    def test_resolve_reports_existing_size_and_free_bytes(self):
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
        table = {
            "label": "gpt",
            "sectorsize": 512,
            "partitions": [{
                "node": "/dev/sdz1", "start": 2048, "size": 2_097_152,
                "type": "0FC63DAF-8483-4772-8E79-3D69D8477DE4",
            }],
        }
        with (
            patch.object(_ops, "device_for", return_value="/dev/sdz1"),
            patch.object(node, "_probe", return_value=probed),
            patch.object(partition_module, "read_table", return_value=table),
            patch.object(partition_module, "_sysfs_bytes", return_value=None),
        ):
            result = node.resolve(
                DiskResult(stable_id="disk-stable", device_path="/dev/sdz"),
            )

        self.assertEqual(result.status, NodeStatus.SUCCESS)
        self.assertEqual(result.output.size, 1_073_741_824)
        self.assertEqual(result.output.free, 536_870_912)

    def test_remove_uses_parent_disk_to_delete_partition(self):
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
            result = node.remove(parent)

        self.assertEqual(result.status, NodeStatus.SUCCESS)
        delete.assert_called_once_with("/dev/sdz", 3)


if __name__ == "__main__":
    unittest.main()
