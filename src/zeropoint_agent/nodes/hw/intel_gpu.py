"""IntelGpu — one Intel display device and its i915 firmware.

Discovered from PCI and DRI state. Resolving it reports the device and
converges its firmware: Debian ``firmware-misc-nonfree`` (``i915/`` DMC,
GuC and HuC blobs) is installed when missing, the initramfs is refreshed
(i915 loads early), and this boot's kernel log is checked for firmware i915
failed to load for this PCI address. Debian 20250410+ firmware (backports)
moved the ``i915/`` blobs from ``firmware-misc-nonfree`` into
``firmware-intel-graphics``; when i915 requests blobs no installed package
provides (e.g. a backports kernel next to backports firmware-misc-nonfree),
``firmware-intel-graphics`` is installed from ``<codename>-backports``. Success requires i915 bound to the
device and no "wedged" GPU in this boot's log. Firmware that only a reboot
can load yields PENDING_REBOOT; failures persisting after that reboot are
errors. The node re-verifies on every Resolve.
See :mod:`zeropoint_agent.nodes.hw._firmware`.
"""

from dataclasses import dataclass, field
from typing import ClassVar, List, Optional

from zeropoint_agent.hw_probe import GPU, HWProbe
from zeropoint_agent.inode import INode, NodeResult, friendly_name
from zeropoint_agent.nodes._process import run_bounded
from zeropoint_agent.nodes.hw._firmware import (
    DriverHost,
    FirmwareSpec,
    converge,
    node_result,
)
from zeropoint_agent.nodes.hw._host_ops import DEFAULT_OPERATION_TIMEOUT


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
    packages: List[str] = field(default_factory=list)
    firmware_failures: List[str] = field(default_factory=list)
    firmware_ok: Optional[bool] = None
    pending_reboot: bool = False


@dataclass
@friendly_name("resolved_name")
class IntelGpu(INode[None, IntelGpuResult]):
    stable_id: str
    pci_address: str
    device_id: str
    name: str = ""
    # Overall seconds for package, initramfs and GRUB work in one Resolve,
    # including waiting for apt/dpkg or boot tools held by others (apt
    # daily timers, earlier runs); -1 waits indefinitely.
    operation_timeout: float = DEFAULT_OPERATION_TIMEOUT

    PACKAGES: ClassVar[tuple] = ("firmware-misc-nonfree",)
    # Requested i915/ blobs the installed packages lack come from here.
    BACKPORT_PACKAGES: ClassVar[tuple] = ("firmware-intel-graphics",)
    DRIVER: ClassVar[str] = "i915"
    # i915 gives up on the GPU when GuC/HuC/DMC are missing or broken.
    FATAL: ClassVar[tuple] = (
        r"declaring it wedged", r"GPU wedged", r"Failed to initialize GPU",
    )
    # Driver/firmware state lives on the host, not in the graph: re-verify
    # it on every Resolve, including after an implementation upgrade.
    refresh_on_resolve: ClassVar[bool] = True
    host: ClassVar[DriverHost] = DriverHost()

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
        # Own process group: a timeout kills the whole tree.
        result = run_bounded(["lspci", "-s", self.pci_address], 10)
        if result.returncode == 0:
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

    def resolve(self, input: None) -> NodeResult[IntelGpuResult]:
        gpu = self._current()
        if gpu is None:
            return NodeResult.failed(f"Intel GPU not found: {self.stable_id}")
        result = self._result(gpu)
        address = gpu.pci_address or self.pci_address
        outcome, status, error = converge(self.host, FirmwareSpec(
            operation_timeout=self.operation_timeout,
            key=f"IntelGpu:{self.stable_id}",
            packages=self.PACKAGES,
            subject=address,
            firmware_prefixes=("i915/",),
            backport_packages=self.BACKPORT_PACKAGES,
            initramfs=True,
            expected_driver=self.DRIVER,
            fatal_patterns=self.FATAL,
            unsupported_hint=(
                "i915 could not bring up this GPU; check the kernel log for "
                "i915 errors."
            ),
        ), self.host.sys_path("bus/pci/devices", address))
        result.packages = status.packages
        result.firmware_failures = status.firmware_failures
        result.firmware_ok = status.firmware_ok
        result.pending_reboot = status.pending_reboot
        return node_result(outcome, result, error)

    def remove(self, input: None) -> NodeResult[IntelGpuResult]:
        return NodeResult.success()
