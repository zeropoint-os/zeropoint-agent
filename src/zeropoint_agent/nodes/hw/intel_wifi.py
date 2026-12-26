"""IntelWifi — an Intel Wi-Fi adapter (``iwlwifi``) and its firmware.

Discovery selects this kind for PCI network controllers from Intel
(vendor 0x8086, class 0x0280). Resolving it converges the adapter's firmware:
it installs Debian ``firmware-iwlwifi`` when missing and verifies from this
boot's kernel log that ``iwlwifi`` loaded firmware for this PCI address.
``iwlwifi`` requests several firmware API versions newest-first, so failed
attempts are expected once a version reports "loaded firmware version".
Success requires ``iwlwifi`` bound to the adapter: a kernel whose driver has
no configuration for the adapter ("No config found", probe failed) is an
ERROR naming that evidence, never a green node. When firmware installed after
boot is still unloaded, the node returns PENDING_REBOOT and verifies again
after the reboot. The node re-verifies on every Resolve. See
:mod:`zeropoint_agent.nodes.hw._firmware`.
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
from zeropoint_agent.nodes.hw._wifi import REGDB_FIRMWARE, REGDB_PACKAGE


@dataclass
@friendly_name("name")
class IntelWifi(INode[None, FirmwareDeviceResult]):
    stable_id: str
    vendor: str = ""
    device: str = ""
    name: str = ""
    # Overall seconds for package, initramfs and GRUB work in one Resolve,
    # including waiting for apt/dpkg or boot tools held by others (apt
    # daily timers, earlier runs); -1 waits indefinitely.
    operation_timeout: float = DEFAULT_OPERATION_TIMEOUT

    # Wi-Fi also needs the regulatory database cfg80211 loads at boot.
    PACKAGES: ClassVar[tuple] = ("firmware-iwlwifi", REGDB_PACKAGE)
    DRIVER: ClassVar[str] = "iwlwifi"
    # iwlwifi rejects adapters this kernel has no configuration for.
    FATAL: ClassVar[tuple] = (
        r"No config found for PCI dev", r"probe of \S+ failed with error",
    )
    # Driver/firmware state lives on the host, not in the graph: re-verify
    # it on every Resolve, including after an implementation upgrade.
    refresh_on_resolve: ClassVar[bool] = True
    host: ClassVar[DriverHost] = DriverHost()

    @classmethod
    def matches(cls, stable_id: str, detected: Dict[str, Any]) -> bool:
        return (
            detected.get("vendor") == "0x8086"
            and str(detected.get("class") or "").startswith("0x0280")
        )

    @classmethod
    def from_detected(cls, stable_id: str, detected: Dict[str, Any],
                      name: str) -> "IntelWifi":
        return cls(stable_id=stable_id, vendor=detected.get("vendor", ""),
                   device=detected.get("device", ""), name=name)

    def resolve(self, input: None) -> NodeResult[FirmwareDeviceResult]:
        device = self.host.sys_path("bus/pci/devices", self.stable_id)
        if not device.exists():
            return NodeResult.failed(f"Intel Wi-Fi not found: {self.stable_id}")
        outcome, status, error = converge(self.host, FirmwareSpec(
            operation_timeout=self.operation_timeout,
            key=f"IntelWifi:{self.stable_id}",
            packages=self.PACKAGES,
            required_firmware=REGDB_FIRMWARE,
            subject=self.stable_id,
            firmware_prefixes=("iwlwifi-",),
            loaded_pattern=r"loaded firmware version",
            expected_driver=self.DRIVER,
            fatal_patterns=self.FATAL,
            unsupported_hint=(
                "When iwlwifi reports \"No config found\", this kernel's "
                "driver does not support the adapter and no firmware package "
                "can fix it; it needs a newer kernel (for example Debian "
                "bookworm-backports linux-image-amd64). Zeropoint does not "
                "change the kernel automatically."
            ),
        ), device)
        return node_result(outcome, FirmwareDeviceResult(
            **vars(status), stable_id=self.stable_id, name=self.name,
        ), error)

    def remove(self, input: None) -> NodeResult[FirmwareDeviceResult]:
        # Firmware packages are shared host state; removing the node only
        # stops managing them.
        return NodeResult.success()
