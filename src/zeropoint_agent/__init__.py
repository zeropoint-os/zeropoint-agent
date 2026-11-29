"""Zeropoint Agent — graph-based infrastructure language."""

from .inode import INode, ResolveMode, NodeStatus, NodeResult, SystemdUnit
from .dag import DAG

# Node types — re-exported from nodes package
from .nodes import (
    ShellScript,
    SystemDocker, DockerNetwork, NvidiaGpu, AmdGpu, SystemEnvoy, Reboot,
    DiskInventory, GpuInventory, NetworkInventory, PciInventory,
    SystemInventory, UsbInventory,
    HardwareDevice, HardwareInventory, IntelGpu,
    Disk, Partition, Format, Mount, MountDir,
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
    DiskResult,
    PartitionResult,
    FormatResult,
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
    "INode", "ResolveMode", "NodeStatus", "NodeResult", "SystemdUnit", "DAG",
    "ShellScript", "ShellScriptResult",
    "SystemDocker", "SystemDockerResult",
    "DockerNetwork", "DockerNetworkResult",
    "NvidiaGpu", "AmdGpu", "SystemEnvoy", "Reboot",
    "DiskInventory", "GpuInventory", "NetworkInventory",
    "PciInventory", "SystemInventory", "UsbInventory",
    "HardwareDevice", "HardwareInventory", "IntelGpu",
    "Disk", "Partition", "Format", "Mount", "MountDir",
    "Var", "NamespacedVar", "OutputVar", "DirectoryVar", "Namespace", "LinkNode",
    "Module", "Terraform", "Exposure", "Service",
    "NvidiaGpuResult", "AmdGpuResult", "SystemEnvoyResult", "RebootResult",
    "HardwareDeviceResult", "HardwareInventoryResult",
    "IntelGpuResult",
    "DiskResult", "PartitionResult", "FormatResult",
    "MountResult", "MountDirResult",
    "VarResult", "NamespaceResult", "LinkResult",
    "TerraformResult", "ExposureResult", "ServiceResult",
    "SystemTailscale", "SystemTailscaleResult",
    "TailnetExposure", "TailnetExposureResult",
]
