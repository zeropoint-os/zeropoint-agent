"""Zeropoint Agent — graph-based infrastructure language."""

from .inode import INode, NodeStatus, NodeResult
from .dag import DAG

# Node types — re-exported from nodes package
from .nodes import (
    ShellScript,
    SystemDocker, DockerNetwork, NvidiaGpu, AmdGpu, SystemEnvoy, Reboot,
    DiskInventory, GpuInventory, NetworkInventory, PciInventory,
    SystemInventory, UsbInventory,
    HardwareDevice, HardwareInventory, IntelGpu,
    IntelWifi, IntelAx101BackportsWifi, IntelBluetooth, Rtl8168Nic,
    Rtl8761bBluetooth,
    Disk, Partition, ManagedMount, DiscoveredMount, MountDir,
    Ext4Filesystem, XfsFilesystem, BtrfsFilesystem, FatFilesystem,
    DiscoveredFilesystem,
    Var, NamespacedVar, OutputVar, DirectoryVar, Namespace, LinkNode,
    Module, Terraform, Exposure, Service,
)

# Result contracts — re-exported from each node module
from .nodes.core import ShellScriptResult
from .nodes.system import (
    SystemDockerResult, DockerNetworkResult,
    NvidiaGpuResult, AmdGpuResult, SystemEnvoyResult, RebootResult,
)
from .nodes.hw import (
    HardwareDeviceResult,
    HardwareInventoryResult,
    IntelGpuResult,
    FirmwareDeviceResult,
    DiskResult,
    PartitionResult,
    FilesystemResult,
    MountResult,
    MountDirResult,
)
from .nodes.config import VarResult, NamespaceResult, LinkResult
from .nodes.user import TerraformResult, ExposureResult, ServiceResult
from .integrations.tailscale import (
    SystemTailscale,
    SystemTailscaleResult,
    TailnetExposure,
    TailnetExposureResult,
)

__all__ = [
    "INode", "NodeStatus", "NodeResult", "DAG",
    "ShellScript", "ShellScriptResult",
    "SystemDocker", "SystemDockerResult",
    "DockerNetwork", "DockerNetworkResult",
    "NvidiaGpu", "AmdGpu", "SystemEnvoy", "Reboot",
    "DiskInventory", "GpuInventory", "NetworkInventory",
    "PciInventory", "SystemInventory", "UsbInventory",
    "HardwareDevice", "HardwareInventory", "IntelGpu",
    "IntelWifi", "IntelAx101BackportsWifi", "IntelBluetooth", "Rtl8168Nic",
    "Rtl8761bBluetooth",
    "Disk", "Partition", "ManagedMount", "DiscoveredMount", "MountDir",
    "Ext4Filesystem", "XfsFilesystem", "BtrfsFilesystem", "FatFilesystem",
    "DiscoveredFilesystem",
    "Var", "NamespacedVar", "OutputVar", "DirectoryVar", "Namespace", "LinkNode",
    "Module", "Terraform", "Exposure", "Service",
    "NvidiaGpuResult", "AmdGpuResult", "SystemEnvoyResult", "RebootResult",
    "HardwareDeviceResult", "HardwareInventoryResult",
    "IntelGpuResult", "FirmwareDeviceResult",
    "DiskResult", "PartitionResult", "FilesystemResult",
    "MountResult", "MountDirResult",
    "VarResult", "NamespaceResult", "LinkResult",
    "TerraformResult", "ExposureResult", "ServiceResult",
    "SystemTailscale", "SystemTailscaleResult",
    "TailnetExposure", "TailnetExposureResult",
]
