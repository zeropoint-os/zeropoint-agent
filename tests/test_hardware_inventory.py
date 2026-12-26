"""Shared hardware inventory contract and specialized storage topology."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from zeropoint_agent.hw_probe import Disk as DetectedDisk
from zeropoint_agent.hw_probe import HWProbe
from zeropoint_agent.hw_probe import Partition as DetectedPartition
from zeropoint_agent.nodes.hw.disks import DiskInventory
from zeropoint_agent.nodes.hw.inventory import (
    GpuInventory,
    HardwareInventory,
    NetworkInventory,
    PciInventory,
    SystemInventory,
    UsbInventory,
)


class HardwareInventoryTests(unittest.TestCase):
    def test_all_inventory_roots_share_the_base_contract(self):
        for inventory_type in (
            DiskInventory,
            GpuInventory,
            NetworkInventory,
            PciInventory,
            SystemInventory,
            UsbInventory,
        ):
            self.assertTrue(issubclass(inventory_type, HardwareInventory))
            self.assertTrue(inventory_type.refresh_on_resolve)

    def test_disk_inventory_produces_specialized_storage_subtree(self):
        disk = DetectedDisk(
            id="disk-stable",
            device="/dev/sda",
            size=1024 * 1024 * 1024,
            partitions=[
                DetectedPartition(
                    id="disk-stable-part1",
                    device="/dev/sda1",
                    size=512 * 1024 * 1024,
                    number=1,
                    filesystem="ext4",
                    mountpoints=["/mnt/data"],
                )
            ],
        )
        inventory = DiskInventory()
        inventory.id = "hardware/disks"
        with patch.object(HWProbe, "get_disks", return_value=[disk]):
            result = inventory.resolve(None)

        classes = {
            spec.node_class for spec in result.produced_nodes
        }
        self.assertIn("zeropoint_agent.nodes.hw.disk.Disk", classes)
        self.assertIn("zeropoint_agent.nodes.hw.partition.Partition", classes)
        self.assertIn(
            "zeropoint_agent.nodes.hw.discovered.DiscoveredFilesystem", classes,
        )
        self.assertNotIn("zeropoint_agent.nodes.hw.format.Format", classes)
        self.assertIn("zeropoint_agent.nodes.hw.discovered.DiscoveredMount", classes)
        self.assertEqual(
            result.output.devices["disk-stable"],
            next(
                spec.id for spec in result.produced_nodes
                if spec.node_class == "zeropoint_agent.nodes.hw.disk.Disk"
            ),
        )


    def test_discovered_partition_declares_exactly_what_was_observed(self):
        """The GPT name, never the filesystem label; no guessed type."""
        disk = DetectedDisk(
            id="disk-stable", device="/dev/sda", size=1024 ** 3,
            partitions=[
                DetectedPartition(
                    id="disk-stable-part1", device="/dev/sda1",
                    size=512 * 1024 * 1024, number=1, filesystem="vfat",
                    label="FSLABEL", partlabel="EFI system partition",
                    parttype="c12a7328-f81f-11d2-ba4b-00a0c93ec93b",
                ),
                DetectedPartition(
                    id="disk-stable-part2", device="/dev/sda2",
                    size=256 * 1024 * 1024, number=2, label="data",
                ),
            ],
        )
        inventory = DiskInventory()
        inventory.id = "hardware/disks"
        with patch.object(HWProbe, "get_disks", return_value=[disk]):
            produced = inventory.resolve(None).produced_nodes
        partitions = {
            spec.config["number"]: spec.config for spec in produced
            if spec.node_class.endswith(".partition.Partition")
        }
        self.assertEqual(partitions[1]["label"], "EFI system partition")
        self.assertEqual(partitions[1]["type"],
                         "c12a7328-f81f-11d2-ba4b-00a0c93ec93b")
        self.assertIsNone(partitions[2]["label"])
        self.assertEqual(partitions[2]["type"], "")


if __name__ == "__main__":
    unittest.main()
