"""Partition — verifies or creates a partition on a parent disk."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

from zeropoint_agent.hw_probe import HWProbe
from zeropoint_agent.inode import (
    INode,
    NodeResult,
    ResolveMode,
    SystemdUnit,
    friendly_name,
)
from zeropoint_agent.nodes._systemd import AGENT_BIN
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw._graph import field as output_field, own_output
from zeropoint_agent.nodes.hw.disk import DiskResult


@dataclass
class PartitionResult:
    number: int
    size_mb: int
    size: int = 0
    free: Optional[int] = None
    stable_id: str = ""
    device_path: str = ""
    type: str = "83"
    label: Optional[str] = None
    partuuid: Optional[str] = None
    is_root: bool = False
    is_boot: bool = False
    holders: List[str] = field(default_factory=list)


@dataclass
@friendly_name("display_name")
class Partition(INode[DiskResult, PartitionResult]):
    number: int
    size_mb: int
    type: str = "83"
    label: Optional[str] = None
    stable_id: Optional[str] = None

    @property
    def display_name(self) -> str:
        return self.label or f"partition {self.number}"

    def _stable_id(self) -> str:
        return (
            self.stable_id
            or str(output_field(own_output(self), "stable_id") or "")
        )

    def _probe(self):
        stable_id = self._stable_id()
        for disk in HWProbe.get_disks():
            for partition in disk.partitions:
                if partition.id == stable_id:
                    return partition
        return None

    def resolve(
        self,
        input: DiskResult,
        mode: ResolveMode,
    ) -> NodeResult[PartitionResult]:
        stable_id = self.stable_id or f"{input.stable_id}-part{self.number}"
        result = PartitionResult(
            number=self.number,
            size_mb=self.size_mb,
            size=self.size_mb * 1024 * 1024,
            stable_id=stable_id,
            type=self.type,
            label=self.label,
        )
        if mode == ResolveMode.MOCK:
            result.device_path = f"/dev/disk/by-id/{stable_id}"
            return NodeResult.success(result)

        existing = _ops.device_for(stable_id)
        if existing:
            result.device_path = existing
            probed = self._probe()
            if probed is not None:
                result.size = probed.size
                result.free = probed.free
                result.partuuid = probed.partuuid
                result.is_root = probed.is_root
                result.is_boot = probed.is_boot
                result.holders = list(probed.holders)
            return NodeResult.success(result)
        disk_device = input.device_path or _ops.device_for(input.stable_id)
        if not disk_device:
            return NodeResult.failed(
                f"parent disk not found: {input.stable_id}",
                result,
            )
        operation = _ops.create_partition(
            disk_device,
            self.size_mb,
            self.type,
            self.label,
        )
        if not operation.ok:
            return NodeResult.failed(
                f"sfdisk failed (exit {operation.returncode}): "
                f"{operation.stderr}",
                result,
            )
        _ops.settle()
        device = _ops.device_for(stable_id)
        if device:
            result.device_path = device
            return NodeResult.success(result)
        return NodeResult.pending_reboot(result).add_unit(SystemdUnit(
            name="zeropoint-verify-" + (self.id or stable_id).replace("/", "-"),
            description=f"Verify partition {self.number}",
            exec_start=f"{AGENT_BIN} verify-node {self.id or stable_id}",
        ))

    def verify(self, mode: ResolveMode) -> NodeResult[PartitionResult]:
        if mode == ResolveMode.MOCK:
            return NodeResult()
        stable_id = self._stable_id()
        device = _ops.device_for(stable_id)
        if device:
            probed = self._probe()
            return NodeResult.success(PartitionResult(
                number=self.number,
                size_mb=self.size_mb,
                size=probed.size if probed else self.size_mb * 1024 * 1024,
                free=probed.free if probed else None,
                stable_id=stable_id,
                device_path=device,
                type=self.type,
                label=self.label,
                partuuid=probed.partuuid if probed else None,
                is_root=probed.is_root if probed else False,
                is_boot=probed.is_boot if probed else False,
                holders=list(probed.holders) if probed else [],
            ))
        return NodeResult()

    def remove(self, mode: ResolveMode) -> NodeResult[PartitionResult]:
        if mode == ResolveMode.MOCK:
            return NodeResult.success()
        device = _ops.device_for(self._stable_id())
        if not device:
            return NodeResult.success()
        return NodeResult.pending_reboot().add_unit(SystemdUnit(
            name="zeropoint-wipe-" + (self.id or self._stable_id()).replace("/", "-"),
            description=f"Wipe partition {self.number}",
            exec_start=f"wipefs -a {device}",
        ))

    def remove_with_input(
        self,
        input: DiskResult,
        mode: ResolveMode,
    ) -> NodeResult[PartitionResult]:
        if mode == ResolveMode.MOCK:
            return NodeResult.success()
        stable_id = self.stable_id or f"{input.stable_id}-part{self.number}"
        if not _ops.device_for(stable_id):
            return NodeResult.success()
        disk_device = input.device_path or _ops.device_for(input.stable_id)
        if not disk_device:
            return NodeResult.failed(f"parent disk not found: {input.stable_id}")
        operation = _ops.delete_partition(disk_device, self.number)
        if not operation.ok:
            return NodeResult.failed(
                f"sfdisk delete failed (exit {operation.returncode}): "
                f"{operation.stderr}"
            )
        _ops.settle()
        if _ops.device_for(stable_id):
            return NodeResult.pending_reboot()
        return NodeResult.success()
