"""DiskInventory — produces the current block-device topology."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Mapping, Set

from zeropoint_agent.hw_probe import Disk as DetectedDisk
from zeropoint_agent.hw_probe import HWProbe
from zeropoint_agent.inode import NodeResult
from zeropoint_agent.nodes.hw.discovered import (
    DiscoveredFilesystem,
    DiscoveredMount,
)
from zeropoint_agent.nodes.hw.disk import Disk
from zeropoint_agent.nodes.hw.inventory import (
    HardwareInventory,
    HardwareInventoryResult,
    node_segment,
)
from zeropoint_agent.nodes.hw.filesystem import ManagedFilesystem
from zeropoint_agent.nodes.hw.partition import Partition


@dataclass
class DiskInventory(HardwareInventory[DetectedDisk]):
    """Enumerates disks and produces their storage subtrees."""

    description: str = "Block devices, partitions, filesystems, and mounts."
    kind: ClassVar[str] = "disk"
    display_name: ClassVar[str] = "disks"
    device_tags: ClassVar[tuple[str, ...]] = ("disk",)

    def _managed_partitions(self) -> Set[str]:
        """Partition nodes a declared managed filesystem already represents."""
        dag = getattr(self, "dag", None)
        if dag is None:
            return set()
        return {
            parent_id
            for entry in dag.nodes.values()
            if isinstance(entry.node, ManagedFilesystem)
            for parent_id in entry.parents
        }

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
        managed = self._managed_partitions()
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
                    # Observed table entry exactly: the GPT name (never
                    # the filesystem label) and the probed type; an
                    # unknown type is undeclared, never a guessed "83".
                    type=partition.parttype or "",
                    label=partition.partlabel,
                    stable_id=partition.id,
                ),
                parents=[node_id],
                perms="rwd",
                tags=["hardware", "partition"],
            )
            if not partition.filesystem or partition_id in managed:
                # A declared managed filesystem represents this partition;
                # discovery never duplicates or replaces it.
                continue
            # Undeclared media is only observed, whatever identifier it
            # carries: discovery never produces a managed filesystem or
            # mount. The id keeps its historical ``/format`` segment so
            # existing graphs update the node in place.
            format_id = f"{partition_id}/format"
            result.produce(
                format_id,
                DiscoveredFilesystem(
                    filesystem=partition.filesystem,
                    label=partition.label,
                ),
                parents=[partition_id],
                perms="r--",
                tags=["hardware", "filesystem"],
            )
            for mountpoint in partition.mountpoints:
                result.produce(
                    f"{format_id}/mount_{node_segment(mountpoint)}",
                    DiscoveredMount(
                        mountpoint=mountpoint,
                        options=partition.mount_options.get(
                            mountpoint,
                            "defaults",
                        ),
                    ),
                    parents=[format_id],
                    perms="r--",
                    tags=["hardware", "mount"],
                )
