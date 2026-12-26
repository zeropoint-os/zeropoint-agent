"""Read-only observations produced by the disk inventory.

Discovery only observes. It never produces a managed filesystem kind or a
``ManagedMount``, and these nodes never change the system: ``resolve`` reads
current state and ``remove`` (forgetting the observation) is a no-op.

``DiscoveredFilesystem`` is generic over filesystem types. It reports the
observed type and native identifier, read with ``blkid -p`` (no mount), in
the shared ``FilesystemResult``. It grants no ownership: a Zeropoint-shaped
identifier on the media is reported like any other, and ``fingerprint``
stays empty. A ``ManagedMount`` may consume it without adopting the
filesystem.

``DiscoveredMount`` reports a mount the inventory observed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Optional

from zeropoint_agent.inode import INode, NodeResult
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw.filesystem import (
    FilesystemError,
    FilesystemResult,
    probe,
)
from zeropoint_agent.nodes.hw.mount import MountResult
from zeropoint_agent.nodes.hw.partition import PartitionResult


@dataclass
class DiscoveredFilesystem(INode[PartitionResult, FilesystemResult]):
    """Read-only view of an existing filesystem on a partition."""

    default_perms: ClassVar[str] = "r--"

    filesystem: str = ""
    label: Optional[str] = None

    def resolve(self, input: PartitionResult) -> NodeResult[FilesystemResult]:
        result = FilesystemResult(
            filesystem=self.filesystem,
            stable_id=input.stable_id,
            device_path=input.device_path,
            label=self.label,
        )
        device = input.device_path or _ops.device_for(input.stable_id)
        if not device:
            return NodeResult.failed(
                f"partition not found: {input.stable_id}", result,
            )
        result.device_path = device
        try:
            current = probe(device)
        except FilesystemError as error:
            return NodeResult.failed(str(error), result)
        if current.type != self.filesystem:
            # The inventory refreshes before its children, so this only
            # happens if the device changed mid-Resolve.
            return NodeResult.failed(
                f"{device} now holds {current.type!r}, not the discovered "
                f"{self.filesystem!r}; the disk inventory will refresh it",
                result,
            )
        # Containers (RAID members, LUKS) have identifiers but nothing a
        # mount can use.
        result.uuid = current.uuid if current.is_filesystem else None
        result.label = current.label
        return NodeResult.success(result)

    def remove(self, input: PartitionResult) -> NodeResult[FilesystemResult]:
        # Discovered, not owned: forgetting it never changes the device.
        return NodeResult.success()


@dataclass
class DiscoveredMount(INode[FilesystemResult, MountResult]):
    """Read-only view of an observed mount; never mounts or edits fstab."""

    default_perms: ClassVar[str] = "r--"

    mountpoint: str = ""
    options: str = "defaults"

    def resolve(self, input: FilesystemResult) -> NodeResult[MountResult]:
        result = MountResult(
            mountpoint=self.mountpoint,
            stable_id=input.stable_id,
            device_path=input.device_path,
            options=self.options,
            uuid=input.uuid,
            filesystem=input.filesystem,
        )
        if not _ops.is_mounted(self.mountpoint):
            return NodeResult.failed(
                f"{self.mountpoint} is no longer mounted; the disk inventory "
                "will refresh it",
                result,
            )
        return NodeResult.success(result)

    def remove(self, input: FilesystemResult) -> NodeResult[MountResult]:
        # Discovered, not owned: forgetting it never unmounts.
        return NodeResult.success()
