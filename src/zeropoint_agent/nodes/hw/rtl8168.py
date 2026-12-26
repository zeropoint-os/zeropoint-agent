"""Rtl8168Nic — a Realtek RTL8168/8111 Ethernet controller and its firmware.

Discovery selects this kind for PCI devices 10ec:8168 and 10ec:8161
(``r8169`` driver). Resolving it installs Debian ``firmware-realtek`` when
missing, refreshes the initramfs (the driver loads early), and verifies from
this boot's kernel log that ``r8169`` loaded its ``rtl_nic/`` firmware for
this PCI address, returning PENDING_REBOOT when only a reboot can load it.
See :mod:`zeropoint_agent.nodes.hw._firmware`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Dict

from zeropoint_agent.inode import INode, NodeResult, friendly_name
from zeropoint_agent.nodes.hw._firmware import (
    DriverHost,
    FirmwareDeviceResult,
    FirmwareSpec,
    converge,
    node_result,
)
from zeropoint_agent.nodes.hw._host_ops import DEFAULT_OPERATION_TIMEOUT


@dataclass
@friendly_name("name")
class Rtl8168Nic(INode[None, FirmwareDeviceResult]):
    stable_id: str
    vendor: str = ""
    device: str = ""
    name: str = ""
    # Overall seconds for package, initramfs and GRUB work in one Resolve,
    # including waiting for apt/dpkg or boot tools held by others (apt
    # daily timers, earlier runs); -1 waits indefinitely.
    operation_timeout: float = DEFAULT_OPERATION_TIMEOUT

    PACKAGES: ClassVar[tuple] = ("firmware-realtek",)
    DRIVER: ClassVar[str] = "r8169"
    # Driver/firmware state lives on the host, not in the graph: re-verify
    # it on every Resolve, including after an implementation upgrade.
    refresh_on_resolve: ClassVar[bool] = True
    DEVICE_IDS: ClassVar[frozenset] = frozenset({"0x8168", "0x8161"})
    host: ClassVar[DriverHost] = DriverHost()

    @classmethod
    def matches(cls, stable_id: str, detected: Dict[str, Any]) -> bool:
        return (
            detected.get("vendor") == "0x10ec"
            and detected.get("device") in cls.DEVICE_IDS
        )

    @classmethod
    def from_detected(cls, stable_id: str, detected: Dict[str, Any],
                      name: str) -> "Rtl8168Nic":
        return cls(stable_id=stable_id, vendor=detected.get("vendor", ""),
                   device=detected.get("device", ""), name=name)

    def resolve(self, input: None) -> NodeResult[FirmwareDeviceResult]:
        device = self.host.sys_path("bus/pci/devices", self.stable_id)
        if not device.exists():
            return NodeResult.failed(
                f"RTL8168 controller not found: {self.stable_id}"
            )
        outcome, status, error = converge(self.host, FirmwareSpec(
            operation_timeout=self.operation_timeout,
            key=f"Rtl8168Nic:{self.stable_id}",
            packages=self.PACKAGES,
            subject=self.stable_id,
            firmware_prefixes=("rtl_nic/",),
            initramfs=True,
            expected_driver=self.DRIVER,
        ), device)
        return node_result(outcome, FirmwareDeviceResult(
            **vars(status), stable_id=self.stable_id, name=self.name,
        ), error)

    def remove(self, input: None) -> NodeResult[FirmwareDeviceResult]:
        return NodeResult.success()
