"""Hardware inventory base and concrete non-storage inventories."""

from __future__ import annotations

import hashlib
import os
import platform
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Dict, Generic, Mapping, TypeVar

from zeropoint_agent.hw_probe import HWProbe
from zeropoint_agent.inode import (
    INode,
    NodeResult,
    default_property,
    friendly_name,
)
from zeropoint_agent.json_types import JsonValue
from zeropoint_agent.nodes.hw.intel_bluetooth import IntelBluetooth
from zeropoint_agent.nodes.hw.intel_ax101 import IntelAx101BackportsWifi
from zeropoint_agent.nodes.hw.intel_wifi import IntelWifi
from zeropoint_agent.nodes.hw.rtl8168 import Rtl8168Nic
from zeropoint_agent.nodes.hw.rtl8761b import Rtl8761bBluetooth

Detected = TypeVar("Detected")


def node_segment(value: str) -> str:
    readable = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_")
    digest = hashlib.sha256(value.encode()).hexdigest()[:10]
    return f"{readable[:64]}_{digest}" if readable else digest


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _network_devices() -> Dict[str, Dict[str, Any]]:
    devices: Dict[str, Dict[str, Any]] = {}
    for path in sorted(Path("/sys/class/net").glob("*")):
        name = path.name
        address = _read(path / "address")
        stable_id = address if address and address != "00:00:00:00:00:00" else name
        devices[stable_id] = {
            "name": name,
            "address": address,
            "operstate": _read(path / "operstate"),
            "mtu": _read(path / "mtu"),
        }
    return devices


def _usb_devices() -> Dict[str, Dict[str, Any]]:
    devices: Dict[str, Dict[str, Any]] = {}
    for path in sorted(Path("/sys/bus/usb/devices").glob("*")):
        vendor = _read(path / "idVendor")
        product = _read(path / "idProduct")
        if not vendor or not product:
            continue
        serial = _read(path / "serial")
        stable_id = f"{vendor}:{product}:{serial or path.name}"
        devices[stable_id] = {
            "vendor_id": vendor,
            "product_id": product,
            "serial": serial,
            "manufacturer": _read(path / "manufacturer"),
            "product": _read(path / "product"),
            "sysfs": str(path),
        }
    return devices


def _pci_devices() -> Dict[str, Dict[str, Any]]:
    devices: Dict[str, Dict[str, Any]] = {}
    for path in sorted(Path("/sys/bus/pci/devices").glob("*")):
        driver = ""
        try:
            driver = (path / "driver").resolve().name
        except OSError:
            pass
        devices[path.name] = {
            "vendor": _read(path / "vendor"),
            "device": _read(path / "device"),
            "class": _read(path / "class"),
            "subsystem_vendor": _read(path / "subsystem_vendor"),
            "subsystem_device": _read(path / "subsystem_device"),
            "driver": driver,
            "sysfs": str(path),
        }
    return devices


def _gpu_devices() -> Dict[str, Dict[str, Any]]:
    return {
        gpu.id: {
            "device": gpu.device,
            "name": gpu.name,
            "memory_total": gpu.memory_total,
            "memory_free": gpu.memory_free,
            "driver_version": gpu.driver_version,
            "compute_capability": gpu.compute_capability,
            "vendor": gpu.vendor,
            "pci_address": gpu.pci_address,
            "device_id": gpu.device_id,
            "driver": gpu.driver,
        }
        for gpu in HWProbe.get_gpus()
    }


def _system_devices() -> Dict[str, Dict[str, Any]]:
    memory = 0
    try:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError):
        pass
    return {
        "machine": {
            "architecture": platform.machine(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count() or 0,
            "memory_total": memory,
            "kernel": platform.release(),
        }
    }


_DEVICE_PROBES = {
    "gpu": _gpu_devices,
    "network": _network_devices,
    "usb": _usb_devices,
    "pci": _pci_devices,
    "system": _system_devices,
}


@dataclass
class HardwareDeviceResult:
    kind: str
    stable_id: str
    attributes: Dict[str, JsonValue] = field(default_factory=dict)


@dataclass
@friendly_name("name")
class HardwareDevice(INode[None, HardwareDeviceResult]):
    kind: str
    stable_id: str
    name: str = ""
    attributes: Dict[str, JsonValue] = field(default_factory=dict)

    def resolve(self, input) -> NodeResult[HardwareDeviceResult]:
        current = _DEVICE_PROBES[self.kind]().get(self.stable_id)
        if current is None:
            return NodeResult.failed(
                f"{self.kind} hardware not found: {self.stable_id}"
            )
        return NodeResult.success(HardwareDeviceResult(
            self.kind,
            self.stable_id,
            current,
        ))

    def remove(self, input) -> NodeResult[HardwareDeviceResult]:
        return NodeResult.success()


@dataclass
class HardwareInventoryResult:
    kind: str
    devices: Dict[str, str] = field(default_factory=dict)


@friendly_name("display_name")
@default_property("children")
class HardwareInventory(INode[None, HardwareInventoryResult], ABC, Generic[Detected]):
    refresh_on_resolve: ClassVar[bool] = True
    kind: ClassVar[str]
    display_name: ClassVar[str]
    device_tags: ClassVar[tuple[str, ...]] = ()

    @abstractmethod
    def probe(self) -> Mapping[str, Detected]:
        """Return detected devices keyed by stable identity."""

    @abstractmethod
    def produce_device(
        self,
        result: NodeResult[HardwareInventoryResult],
        stable_id: str,
        detected: Detected,
        node_id: str,
    ) -> None:
        """Add one detected device and any owned subtree to the result."""

    def resolve(self, input) -> NodeResult[HardwareInventoryResult]:
        detected = self.probe()
        result = NodeResult.success(HardwareInventoryResult(kind=self.kind))
        for stable_id, value in detected.items():
            node_id = f"{self.id}/{node_segment(stable_id)}"
            result.output.devices[stable_id] = node_id
            self.produce_device(result, stable_id, value, node_id)
        return result

    def remove(self, input) -> NodeResult[HardwareInventoryResult]:
        return NodeResult.success()


class FlatHardwareInventory(HardwareInventory[Dict[str, Any]], ABC):
    # Concrete device kinds this inventory can select, in order. Each kind
    # decides ``matches(stable_id, detected)`` and builds itself with
    # ``from_detected``; unmatched devices stay read-only HardwareDevices.
    device_kinds: ClassVar[tuple] = ()

    def produce_device(
        self,
        result: NodeResult[HardwareInventoryResult],
        stable_id: str,
        detected: Dict[str, Any],
        node_id: str,
    ) -> None:
        name = self.device_name(detected)
        kind = next(
            (kind for kind in self.device_kinds
             if kind.matches(stable_id, detected)),
            None,
        )
        node = (
            kind.from_detected(stable_id, detected, name)
            if kind is not None
            else HardwareDevice(
                kind=self.kind,
                stable_id=stable_id,
                name=name,
                attributes=detected,
            )
        )
        result.produce(
            node_id,
            node,
            parents=[self.id],
            perms="r--",
            tags=["hardware", *self.device_tags],
        )

    def device_name(self, detected: Dict[str, Any]) -> str:
        name = str(detected.get("name") or "").strip()
        if name:
            return name
        if self.kind == "usb":
            return " ".join(
                str(detected.get(field) or "").strip()
                for field in ("manufacturer", "product")
                if str(detected.get(field) or "").strip()
            )
        return ""


@dataclass
class GpuInventory(FlatHardwareInventory):
    description: str = "Graphics and compute devices available to workloads."
    kind: ClassVar[str] = "gpu"
    display_name: ClassVar[str] = "gpus"
    device_tags: ClassVar[tuple[str, ...]] = ("gpu",)

    def probe(self) -> Mapping[str, Dict[str, Any]]:
        return _gpu_devices()

    def produce_device(
        self,
        result: NodeResult[HardwareInventoryResult],
        stable_id: str,
        detected: Dict[str, Any],
        node_id: str,
    ) -> None:
        if detected.get("vendor") == "intel":
            from zeropoint_agent.nodes.hw.intel_gpu import IntelGpu
            node = IntelGpu(
                stable_id=stable_id,
                pci_address=str(detected.get("pci_address") or ""),
                device_id=str(detected.get("device_id") or ""),
            )
            result.produce(
                node_id,
                node,
                parents=[self.id],
                perms="r--",
                tags=["hardware", "gpu", "intel"],
            )
            return
        super().produce_device(result, stable_id, detected, node_id)


@dataclass
class NetworkInventory(FlatHardwareInventory):
    description: str = "Network interfaces and their current hardware state."
    kind: ClassVar[str] = "network"
    display_name: ClassVar[str] = "networks"
    device_tags: ClassVar[tuple[str, ...]] = ("network",)

    def probe(self) -> Mapping[str, Dict[str, Any]]:
        return _network_devices()


@dataclass
class UsbInventory(FlatHardwareInventory):
    description: str = "Devices attached over USB."
    kind: ClassVar[str] = "usb"
    display_name: ClassVar[str] = "usbs"
    device_tags: ClassVar[tuple[str, ...]] = ("usb",)
    device_kinds: ClassVar[tuple] = (IntelBluetooth, Rtl8761bBluetooth)

    def probe(self) -> Mapping[str, Dict[str, Any]]:
        return _usb_devices()


@dataclass
class PciInventory(FlatHardwareInventory):
    description: str = "Devices attached to the PCI bus."
    kind: ClassVar[str] = "pci"
    display_name: ClassVar[str] = "pcis"
    device_tags: ClassVar[tuple[str, ...]] = ("pci",)
    # Most specific first: the AX101 implementation precedes generic IntelWifi.
    device_kinds: ClassVar[tuple] = (
        IntelAx101BackportsWifi, IntelWifi, Rtl8168Nic,
    )

    def probe(self) -> Mapping[str, Dict[str, Any]]:
        return _pci_devices()


@dataclass
class SystemInventory(FlatHardwareInventory):
    description: str = "Processor, memory, kernel, and machine information."
    kind: ClassVar[str] = "system"
    display_name: ClassVar[str] = "system"
    device_tags: ClassVar[tuple[str, ...]] = ("system",)

    def probe(self) -> Mapping[str, Dict[str, Any]]:
        return _system_devices()
