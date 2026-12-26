"""Shared utilities for API handlers."""

from dataclasses import asdict
from typing import Dict, Any, List, Optional

from pydantic import BaseModel

from zeropoint_agent import (
    ShellScript,
    SystemDocker, DockerNetwork, NvidiaGpu, AmdGpu, SystemEnvoy, Reboot,
    DiskInventory, GpuInventory, NetworkInventory, PciInventory,
    SystemInventory, UsbInventory,
    HardwareDevice, IntelGpu,
    IntelWifi, IntelAx101BackportsWifi, IntelBluetooth, Rtl8168Nic,
    Rtl8761bBluetooth,
    Disk, Partition, ManagedMount, DiscoveredMount, MountDir,
    Ext4Filesystem, XfsFilesystem, BtrfsFilesystem, FatFilesystem,
    DiscoveredFilesystem,
    Var, NamespacedVar, OutputVar, DirectoryVar, Namespace, LinkNode,
    Module, Terraform, Exposure, Service,
)


NODE_REGISTRY = {
    "shell": ShellScript,
    "docker": SystemDocker,
    "docker_network": DockerNetwork,
    "nvidia": NvidiaGpu,
    "amd": AmdGpu,
    "envoy": SystemEnvoy,
    "reboot": Reboot,
    "disk_inventory": DiskInventory,
    "gpu_inventory": GpuInventory,
    "network_inventory": NetworkInventory,
    "pci_inventory": PciInventory,
    "system_inventory": SystemInventory,
    "usb_inventory": UsbInventory,
    "hardware_device": HardwareDevice,
    "intel_gpu": IntelGpu,
    "intel_wifi": IntelWifi,
    "intel_ax101_backports_wifi": IntelAx101BackportsWifi,
    "intel_bluetooth": IntelBluetooth,
    "rtl8168_nic": Rtl8168Nic,
    "rtl8761b_bluetooth": Rtl8761bBluetooth,
    "disk": Disk,
    "partition": Partition,
    "ext4": Ext4Filesystem,
    "xfs": XfsFilesystem,
    "btrfs": BtrfsFilesystem,
    "fat": FatFilesystem,
    "discovered_filesystem": DiscoveredFilesystem,
    "managed_mount": ManagedMount,
    "discovered_mount": DiscoveredMount,
    "mountdir": MountDir,
    "var": Var,
    "namespaced": NamespacedVar,
    "output": OutputVar,
    "dir": DirectoryVar,
    "namespace": Namespace,
    "link": LinkNode,
    "module": Module,
    "terraform": Terraform,
    "exposure": Exposure,
    "service": Service,
}


class NodeSpec(BaseModel):
    """Specification for a node to add to the graph."""
    id: str
    type: str
    config: Dict[str, Any]
    parents: List[str] = []
    perms: str = "***"
    tags: List[str] = []


class ResolveRequest(BaseModel):
    """Request to resolve the graph."""
    mode: Optional[str] = None


def node_relationships(dag) -> Dict[str, Dict[str, List[str]]]:
    relationships = {
        node_id: {
            "parents": [],
            "inputs": [],
            "outputs": [],
            "children": [],
            "links": [],
        }
        for node_id in dag.nodes
    }
    for node_id, entry in dag.nodes.items():
        owner = node_id.rpartition("/")[0] or None
        if owner in dag.nodes:
            relationships[node_id]["parents"].append(owner)
            tags = entry.tags
            bucket = (
                "inputs" if "input" in tags
                else "outputs" if "output" in tags
                else "children"
            )
            relationships[owner][bucket].append(node_id)
        for parent_id in entry.parents:
            if parent_id == owner or parent_id not in relationships:
                continue
            relationships[node_id]["links"].append(parent_id)
            relationships[parent_id]["links"].append(node_id)
    for value in relationships.values():
        for key in value:
            value[key] = sorted(set(value[key]))
    return relationships


def _friendly_name(entry) -> Optional[str]:
    property_name = entry.node.friendly_name_property
    if not property_name:
        return None
    value = getattr(entry.node, property_name, None)
    if value is None and entry.output is not None:
        if isinstance(entry.output, dict):
            value = entry.output.get(property_name)
        else:
            value = getattr(entry.output, property_name, None)
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return None
    rendered = str(value).strip()
    return rendered or None


def node_to_dict(nid: str, entry, dag=None, relationships=None) -> dict:
    """Convert a node entry to a JSON-friendly dict.

    If `dag` is provided, include `effective_perms` (resolved across
    instance, namespace chain, and type default).
    """
    result = {
        "id": nid,
        "type": type(entry.node).__name__,
        "status": entry.status.value,
        "config": {k: v for k, v in entry.node.__dict__.items()
                   if not k.startswith("_")},
        "parents": entry.parents,
        "error": entry.error,
        "path": entry.path,
        "perms": entry.perms,
        "tags": sorted(entry.tags),
        "producer_id": entry.producer_id,
        "default_property": (
            entry.default_property
            if entry.default_property is not None
            else entry.node.default_property
        ),
        "friendly_name_property": entry.node.friendly_name_property,
        "friendly_name": _friendly_name(entry),
    }
    if dag is not None:
        relation_values = (relationships or node_relationships(dag))[nid]
        result.update(relation_values)
        try:
            result["effective_perms"] = dag.effective_perms(nid)
        except Exception:
            result["effective_perms"] = entry.perms
    if entry.output is not None:
        if hasattr(entry.output, "__dataclass_fields__"):
            result["output"] = asdict(entry.output)
        elif isinstance(entry.output, dict):
            # Rehydrated from store as a dict.
            result["output"] = entry.output
    return result
