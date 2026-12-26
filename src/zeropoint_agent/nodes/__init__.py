"""Node implementations — the vocabulary of the graph language.

Organized by concern:
  core/   — generic nodes (ShellScript)
  system/ — OS-provided infrastructure (network, docker, drivers)
  hw/     — hardware management (disk, partition, format, mount, mountdir)
  config/ — settings and variables (var, namespace, directory)
  user/   — user-installed services (modules, links, exposures)
"""

from zeropoint_agent.nodes.core import ShellScript
from zeropoint_agent.nodes.system import (
    SystemDocker, DockerNetwork, NvidiaGpu, AmdGpu, SystemEnvoy, Reboot,
)
from zeropoint_agent.nodes.hw import (
    DiskInventory,
    GpuInventory,
    HardwareDevice,
    HardwareInventory,
    IntelGpu,
    IntelWifi,
    IntelAx101BackportsWifi,
    IntelBluetooth,
    Rtl8168Nic,
    Rtl8761bBluetooth,
    NetworkInventory,
    PciInventory,
    SystemInventory,
    UsbInventory,
    Disk,
    Partition,
    Ext4Filesystem,
    XfsFilesystem,
    BtrfsFilesystem,
    FatFilesystem,
    DiscoveredFilesystem,
    DiscoveredMount,
    ManagedMount,
    MountDir,
)
from zeropoint_agent.nodes.config import (
    Var, Namespace, NamespacedVar, OutputVar, DirectoryVar, LinkNode,
)
from zeropoint_agent.nodes.user import Module, Terraform, Exposure, Service

__all__ = [
    "ShellScript",
    "SystemDocker", "DockerNetwork", "NvidiaGpu", "AmdGpu", "SystemEnvoy",
    "Reboot",
    "DiskInventory", "GpuInventory", "NetworkInventory",
    "PciInventory", "SystemInventory", "UsbInventory",
    "HardwareDevice", "HardwareInventory", "IntelGpu",
    "IntelWifi", "IntelAx101BackportsWifi", "IntelBluetooth", "Rtl8168Nic",
    "Rtl8761bBluetooth",
    "Disk", "Partition",
    "Ext4Filesystem", "XfsFilesystem", "BtrfsFilesystem", "FatFilesystem",
    "DiscoveredFilesystem", "DiscoveredMount", "ManagedMount", "MountDir",
    "Var", "NamespacedVar", "OutputVar", "DirectoryVar",
    "Namespace", "LinkNode",
    "Module", "Terraform", "Exposure", "Service",
]
