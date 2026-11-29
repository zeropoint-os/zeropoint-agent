"""Partition removal uses the parent disk and deletes the partition table entry."""

import unittest
from unittest.mock import patch

from zeropoint_agent.inode import NodeStatus, ResolveMode
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw.disk import DiskResult
from zeropoint_agent.nodes.hw.partition import Partition


class PartitionRemovalTests(unittest.TestCase):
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
