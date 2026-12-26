"""Rtl8761bBluetooth — a Realtek RTL8761B USB Bluetooth adapter.

Discovery selects this kind for known RTL8761B/BU USB IDs that expose a
Bluetooth HCI interface. Resolving it installs Debian ``firmware-realtek``
(``rtl_bt/rtl8761b*``) when missing and verifies from this boot's kernel log
that ``btrtl`` loaded its firmware for this adapter, returning
PENDING_REBOOT when only a reboot (or re-plug) can load it. Other Realtek
Bluetooth chips stay generic hardware until they get their own kind. See
:mod:`zeropoint_agent.nodes.hw._firmware`.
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
class Rtl8761bBluetooth(INode[None, FirmwareDeviceResult]):
    stable_id: str
    vendor_id: str = ""
    product_id: str = ""
    name: str = ""
    # Overall seconds for package, initramfs and GRUB work in one Resolve,
    # including waiting for apt/dpkg or boot tools held by others (apt
    # daily timers, earlier runs); -1 waits indefinitely.
    operation_timeout: float = DEFAULT_OPERATION_TIMEOUT

    PACKAGES: ClassVar[tuple] = ("firmware-realtek",)
    DRIVER: ClassVar[str] = "btusb"
    # Driver/firmware state lives on the host, not in the graph: re-verify
    # it on every Resolve, including after an implementation upgrade.
    refresh_on_resolve: ClassVar[bool] = True
    # btusb's RTL8761B/BU entries (Realtek reference and retail dongles).
    # Extend this table (or subclass) with IDs verified on hardware; the
    # Edimax adapter seen once on the test target is not listed because its
    # ID was never captured.
    USB_IDS: ClassVar[frozenset] = frozenset({
        ("0bda", "8771"), ("0bda", "877b"), ("2550", "8761"),
        ("2357", "0604"), ("0b05", "190e"),
    })
    host: ClassVar[DriverHost] = DriverHost()

    @classmethod
    def matches(cls, stable_id: str, detected: Dict[str, Any]) -> bool:
        return (
            (detected.get("vendor_id"), detected.get("product_id"))
            in cls.USB_IDS
            and bluetooth_interface(Path(detected.get("sysfs") or "/nonexistent"))
            is not None
        )

    @classmethod
    def from_detected(cls, stable_id: str, detected: Dict[str, Any],
                      name: str) -> "Rtl8761bBluetooth":
        return cls(stable_id=stable_id,
                   vendor_id=detected.get("vendor_id", ""),
                   product_id=detected.get("product_id", ""), name=name)

    def resolve(self, input: None) -> NodeResult[FirmwareDeviceResult]:
        device = usb_device(self.host, self.stable_id)
        interface = bluetooth_interface(device) if device else None
        if interface is None:
            return NodeResult.failed(
                f"RTL8761B Bluetooth not found: {self.stable_id}"
            )
        outcome, status, error = converge(self.host, FirmwareSpec(
            operation_timeout=self.operation_timeout,
            key=f"Rtl8761bBluetooth:{self.stable_id}",
            packages=self.PACKAGES,
            subject=hci_subject(interface),
            firmware_prefixes=("rtl_bt/rtl8761b",),
            expected_driver=self.DRIVER,
        ), interface)
        return node_result(outcome, FirmwareDeviceResult(
            **vars(status), stable_id=self.stable_id, name=self.name,
        ), error)

    def remove(self, input: None) -> NodeResult[FirmwareDeviceResult]:
        return NodeResult.success()
