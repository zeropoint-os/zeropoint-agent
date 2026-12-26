"""IntelBluetooth — an Intel USB Bluetooth controller and its firmware.

Discovery selects this kind for USB devices from Intel (vendor 8087) that
expose a Bluetooth HCI interface. Resolving it installs Debian
``firmware-iwlwifi`` (which ships Intel's ``intel/ibt-*`` Bluetooth
firmware) when missing and verifies from this boot's kernel log that
``btintel`` loaded it for this adapter, returning PENDING_REBOOT when only a
reboot can load it. When the adapter requests ``intel/ibt-*`` firmware that
the stable package does not ship, the node installs ``firmware-iwlwifi`` from
``<codename>-backports`` (non-free-firmware only, explicitly via ``-t``);
if backports lacks it too, the node reports the exact missing file. See :mod:`zeropoint_agent.nodes.hw._firmware`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Dict

from zeropoint_agent.inode import INode, NodeResult, friendly_name
from zeropoint_agent.nodes.hw._firmware import (
    DriverHost,
    FirmwareDeviceResult,
    FirmwareSpec,
    bluetooth_interface,
    converge,
    hci_subject,
    node_result,
    usb_device,
)
from zeropoint_agent.nodes.hw._host_ops import DEFAULT_OPERATION_TIMEOUT


@dataclass
@friendly_name("name")
class IntelBluetooth(INode[None, FirmwareDeviceResult]):
    stable_id: str
    vendor_id: str = ""
    product_id: str = ""
    name: str = ""
    # Overall seconds for package, initramfs and GRUB work in one Resolve,
    # including waiting for apt/dpkg or boot tools held by others (apt
    # daily timers, earlier runs); -1 waits indefinitely.
    operation_timeout: float = DEFAULT_OPERATION_TIMEOUT

    PACKAGES: ClassVar[tuple] = ("firmware-iwlwifi",)
    # Newer Intel BT parts (e.g. 8087:0026 requesting intel/ibt-0040-1050.sfi)
    # need firmware only in bookworm-backports firmware-iwlwifi
    # (20240709-2~bpo12+1); the stable 20230210 package lacks it.
    BACKPORT_PACKAGES: ClassVar[tuple] = ("firmware-iwlwifi",)
    DRIVER: ClassVar[str] = "btusb"
    # Driver/firmware state lives on the host, not in the graph: re-verify
    # it on every Resolve, including after an implementation upgrade.
    refresh_on_resolve: ClassVar[bool] = True
    host: ClassVar[DriverHost] = DriverHost()

    @classmethod
    def matches(cls, stable_id: str, detected: Dict[str, Any]) -> bool:
        return (
            detected.get("vendor_id") == "8087"
            and bluetooth_interface(Path(detected.get("sysfs") or "/nonexistent"))
            is not None
        )

    @classmethod
    def from_detected(cls, stable_id: str, detected: Dict[str, Any],
                      name: str) -> "IntelBluetooth":
        return cls(stable_id=stable_id,
                   vendor_id=detected.get("vendor_id", ""),
                   product_id=detected.get("product_id", ""), name=name)

    def resolve(self, input: None) -> NodeResult[FirmwareDeviceResult]:
        device = usb_device(self.host, self.stable_id)
        interface = bluetooth_interface(device) if device else None
        if interface is None:
            return NodeResult.failed(
                f"Intel Bluetooth not found: {self.stable_id}"
            )
        outcome, status, error = converge(self.host, FirmwareSpec(
            operation_timeout=self.operation_timeout,
            key=f"IntelBluetooth:{self.stable_id}",
            packages=self.PACKAGES,
            subject=hci_subject(interface),
            firmware_prefixes=("intel/ibt-",),
            expected_driver=self.DRIVER,
            backport_packages=self.BACKPORT_PACKAGES,
        ), interface)
        return node_result(outcome, FirmwareDeviceResult(
            **vars(status), stable_id=self.stable_id, name=self.name,
        ), error)

    def remove(self, input: None) -> NodeResult[FirmwareDeviceResult]:
        return NodeResult.success()
