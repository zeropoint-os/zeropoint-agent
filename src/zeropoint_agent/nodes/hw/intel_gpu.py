"""IntelGpu — one Intel display device discovered from PCI and DRI state."""

from dataclasses import dataclass
from typing import Optional

from zeropoint_agent.hw_probe import GPU, HWProbe
from zeropoint_agent.inode import INode, NodeResult, ResolveMode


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
class IntelGpu(INode[None, IntelGpuResult]):
    stable_id: str
    pci_address: str
    device_id: str

    def _current(self) -> Optional[GPU]:
        return next(
            (
                gpu for gpu in HWProbe._get_intel_gpus()
                if gpu.id == self.stable_id
            ),
            None,
        )

    @staticmethod
    def _result(gpu: GPU) -> IntelGpuResult:
        return IntelGpuResult(
            stable_id=gpu.id,
            name=gpu.name,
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
