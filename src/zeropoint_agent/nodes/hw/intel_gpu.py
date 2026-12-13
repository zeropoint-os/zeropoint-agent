"""IntelGpu — one Intel display device discovered from PCI and DRI state."""

import subprocess
from dataclasses import dataclass
from typing import Optional

from zeropoint_agent.hw_probe import GPU, HWProbe
from zeropoint_agent.inode import INode, NodeResult, ResolveMode, friendly_name


@dataclass
class IntelGpuResult:
    stable_id: str
    name: str
    device: str
    pci_address: str
    device_id: str
    driver: Optional[str] = None
    driver_version: Optional[str] = None
    memory_total: int = 0


@dataclass
@friendly_name("resolved_name")
class IntelGpu(INode[None, IntelGpuResult]):
    stable_id: str
    pci_address: str
    device_id: str
    name: str = ""

    def _current(self) -> Optional[GPU]:
        return next(
            (
                gpu for gpu in HWProbe._get_intel_gpus()
                if gpu.id == self.stable_id
            ),
            None,
        )

    @property
    def resolved_name(self) -> str:
        try:
            result = subprocess.run(
                ["lspci", "-s", self.pci_address],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0:
            _, separator, description = result.stdout.strip().partition(": ")
            if separator and description:
                return description
        return self.name or f"Intel GPU {self.device_id or self.pci_address}"

    def _result(self, gpu: GPU) -> IntelGpuResult:
        return IntelGpuResult(
            stable_id=gpu.id,
            name=self.resolved_name,
            device=gpu.device,
            pci_address=gpu.pci_address or "",
            device_id=gpu.device_id or "",
            driver=gpu.driver,
            driver_version=gpu.driver_version,
            memory_total=gpu.memory_total,
        )

    def resolve(self, input: None, mode: ResolveMode) -> NodeResult[IntelGpuResult]:
        if mode == ResolveMode.MOCK:
            return NodeResult.success(IntelGpuResult(
                stable_id=self.stable_id,
                name=f"Intel GPU {self.device_id}",
                device="/dev/dri/renderD128",
                pci_address=self.pci_address,
                device_id=self.device_id,
                driver="i915",
                driver_version="mock",
            ))
        gpu = self._current()
        if gpu is None:
            return NodeResult.failed(f"Intel GPU not found: {self.stable_id}")
        return NodeResult.success(self._result(gpu))

    def verify(self, mode: ResolveMode) -> NodeResult[IntelGpuResult]:
        if mode == ResolveMode.MOCK:
            return self.resolve(None, mode)
        gpu = self._current()
        if gpu is None:
            return NodeResult()
        return NodeResult.success(self._result(gpu))

    def remove(self, mode: ResolveMode) -> NodeResult[IntelGpuResult]:
        return NodeResult.success()
