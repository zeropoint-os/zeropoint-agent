"""DiskInventory — produces the current block-device topology."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Mapping

from zeropoint_agent.hw_probe import Disk as DetectedDisk
from zeropoint_agent.hw_probe import HWProbe
from zeropoint_agent.inode import NodeResult
from zeropoint_agent.nodes.hw.disk import Disk
from zeropoint_agent.nodes.hw.format import Format
from zeropoint_agent.nodes.hw.inventory import (
    HardwareInventory,
    HardwareInventoryResult,
    node_segment,
)
from zeropoint_agent.nodes.hw.mount import Mount
from zeropoint_agent.nodes.hw.partition import Partition


@dataclass
class DiskInventory(HardwareInventory[DetectedDisk]):
    """Enumerates disks and produces their storage subtrees."""

    description: str = "Block devices, partitions, filesystems, and mounts."
    kind: ClassVar[str] = "disk"
    display_name: ClassVar[str] = "disks"
    device_tags: ClassVar[tuple[str, ...]] = ("disk",)

    def probe(self) -> Mapping[str, DetectedDisk]:
        return {disk.id: disk for disk in HWProbe.get_disks()}

    def produce_device(
        self,
        result: NodeResult[HardwareInventoryResult],
        stable_id: str,
        detected: DetectedDisk,
        node_id: str,
    ) -> None:
        result.produce(
            node_id,
            Disk(stable_id=stable_id, name=detected.name),
            parents=[self.id],
            perms="r--",
            tags=["hardware", "disk"],
        )
        for partition in detected.partitions:
            partition_id = (
                f"{node_id}/partition_"
                f"{partition.number or node_segment(partition.id)}"
            )
            result.produce(
                partition_id,
                Partition(
                    number=partition.number,
                    size_mb=max(1, partition.size // (1024 * 1024)),
                    type=partition.parttype or "83",
                    label=partition.label,
                    stable_id=partition.id,
                ),
                parents=[node_id],
                perms="rwd",
                tags=["hardware", "partition"],
            )
            if not partition.filesystem:
                continue
            format_id = f"{partition_id}/format"
            result.produce(
                format_id,
                Format(
                    filesystem=partition.filesystem,
                    label=partition.label,
                ),
                parents=[partition_id],
                perms="rwd",
                tags=["hardware", "filesystem"],
            )
            for mountpoint in partition.mountpoints:
                result.produce(
                    f"{format_id}/mount_{node_segment(mountpoint)}",
                    Mount(
                        mountpoint=mountpoint,
                        options=partition.mount_options.get(
                            mountpoint,
                            "defaults",
                        ),
                    ),
                    parents=[format_id],
                    perms="rwd",
                    tags=["hardware", "mount"],
                )
