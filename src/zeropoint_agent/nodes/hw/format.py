"""Format — verifies or creates a filesystem on a parent partition."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Dict, Optional

from zeropoint_agent.inode import INode, NodeResult, ResolveMode, SystemdUnit
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw._graph import field, own_output
from zeropoint_agent.nodes.hw.partition import PartitionResult


@dataclass
class FormatResult:
    filesystem: str = "ext4"
    stable_id: str = ""
    device_path: str = ""
    label: Optional[str] = None
    uuid: Optional[str] = None


@dataclass
class Format(INode[PartitionResult, FormatResult]):
    filesystem: str = "ext4"
    label: Optional[str] = None

    def _device(self) -> str:
        output = own_output(self)
        device = field(output, "device_path")
        if device:
            return str(device)
        stable_id = field(output, "stable_id")
        return _ops.device_for(str(stable_id)) or "" if stable_id else ""

    def resolve(
        self,
        input: PartitionResult,
        mode: ResolveMode,
    ) -> NodeResult[FormatResult]:
        result = FormatResult(
            filesystem=self.filesystem,
            stable_id=input.stable_id,
            device_path=input.device_path,
            label=self.label,
        )
        if mode == ResolveMode.MOCK:
            result.uuid = "mock-uuid-1234"
            return NodeResult.success(result)
        device = input.device_path or _ops.device_for(input.stable_id)
        if not device:
            return NodeResult.failed(
                f"partition not found: {input.stable_id}",
                result,
            )
        result.device_path = device
        existing = _ops.fs_type(device)
        if existing == self.filesystem:
            result.uuid = _ops.fs_uuid(device)
            return NodeResult.success(result)
        if existing:
            return NodeResult.failed(
                f"refusing to reformat: {device} already holds {existing!r}",
                result,
            )
        operation = _ops.make_filesystem(device, self.filesystem, self.label)
        if not operation.ok:
            return NodeResult.failed(
                f"mkfs.{self.filesystem} failed "
                f"(exit {operation.returncode}): {operation.stderr}",
                result,
            )
        result.uuid = _ops.fs_uuid(device)
        return NodeResult.success(result)

    def verify(self, mode: ResolveMode) -> NodeResult[FormatResult]:
        if mode == ResolveMode.MOCK:
            return NodeResult()
        device = self._device()
        if device and _ops.fs_type(device) == self.filesystem:
            return NodeResult.success(FormatResult(
                filesystem=self.filesystem,
                device_path=device,
                label=self.label,
                uuid=_ops.fs_uuid(device),
                stable_id=str(field(own_output(self), "stable_id") or ""),
            ))
        return NodeResult()

    def remove(self, mode: ResolveMode) -> NodeResult[FormatResult]:
        if mode == ResolveMode.MOCK:
            return NodeResult.success()
        device = self._device()
        if not device or not _ops.fs_type(device):
            return NodeResult.success()
        return NodeResult.pending_reboot().add_unit(SystemdUnit(
            name="zeropoint-wipe-fs-" + (self.id or self.filesystem).replace("/", "-"),
            description=f"Wipe filesystem on {device}",
            exec_start=f"wipefs -a {device}",
        ))
