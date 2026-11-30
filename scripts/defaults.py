#!/usr/bin/env python3
"""Seed the canonical default graph using the same core runtime as the agent."""

import os
import platform
from pathlib import Path

from zeropoint_agent.dag import DAG
from zeropoint_agent.catalog import DEFAULT_CATALOG_URL
from zeropoint_agent.graph_transaction import graph_transaction
from zeropoint_agent.hw_probe import HWProbe
from zeropoint_agent.nodes.config.namespace import Namespace
from zeropoint_agent.nodes.config.var import Var
from zeropoint_agent.nodes.hw.disks import DiskInventory
from zeropoint_agent.nodes.hw.inventory import (
    GpuInventory,
    NetworkInventory,
    PciInventory,
    SystemInventory,
    UsbInventory,
)
from zeropoint_agent.nodes.system.docker import SystemDocker
from zeropoint_agent.nodes.system.dockernetwork import DockerNetwork
from zeropoint_agent.nodes.system.envoy import SystemEnvoy
from zeropoint_agent.nodes.user.module_definition import Module
from zeropoint_agent.sqlite_store import SQLiteGraphStore


def architecture() -> str:
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)


def gpu_vendor() -> str:
    names = " ".join(gpu.name.lower() for gpu in HWProbe.get_gpus())
    if "nvidia" in names:
        return "nvidia"
    if "amd" in names or "radeon" in names:
        return "amd"
    if "intel" in names:
        return "intel"
    return ""


def main() -> None:
    root = Path(os.environ.get("ZEROPOINT_ROOT_PATH", "."))
    db_path = root / "data" / "state.db"
    for path in (
        db_path,
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
    ):
        path.unlink(missing_ok=True)
    store = SQLiteGraphStore(str(db_path))
    try:
        dag = DAG(store=store)
        xds_port = int(os.environ.get("ZEROPOINT_XDS_PORT", "18000"))
        specs = [
            (
                "settings",
                Namespace(
                    name="settings",
                    description="Global configuration and detected system values.",
                    creatable_child_types=["namespace", "var"],
                ),
                [],
                "rw*",
                [],
            ),
            (
                "modules",
                Namespace(
                    name="modules",
                    description="Installed application modules.",
                    creatable_child_types=["module"],
                ),
                [],
                "rw*",
                [],
            ),
            ("system", Namespace(name="system", description="Agent-managed system services and infrastructure."), [], "rw-", []),
            ("hardware", Namespace(name="hardware", description="Detected hardware and storage devices."), [], "r*d", []),
            ("hardware/disks", DiskInventory(), ["hardware"], "r--", ["system"]),
            ("hardware/gpus", GpuInventory(), ["hardware"], "r--", ["system"]),
            ("hardware/networks", NetworkInventory(), ["hardware"], "r--", ["system"]),
            ("hardware/pcis", PciInventory(), ["hardware"], "r--", ["system"]),
            ("hardware/system", SystemInventory(), ["hardware"], "r--", ["system"]),
            ("hardware/usbs", UsbInventory(), ["hardware"], "r--", ["system"]),
            ("system/docker", SystemDocker(), ["system"], "r--", ["system"]),
            ("system/zeropoint_network", DockerNetwork(name="zeropoint-network", driver="bridge"), ["system", "system/docker"], "r--", ["system"]),
            ("system/envoy", SystemEnvoy(xds_port=xds_port), ["system", "system/docker", "system/zeropoint_network"], "r--", ["system"]),
            ("settings/zp_arch", Var(name="zp_arch", value=architecture()), ["settings"], "r--", []),
            ("settings/zp_gpu_vendor", Var(name="zp_gpu_vendor", value=gpu_vendor()), ["settings"], "r--", []),
            (
                "settings/zp_catalog_urls",
                Var(
                    name="zp_catalog_urls",
                    value=[DEFAULT_CATALOG_URL],
                ),
                ["settings"],
                "rw-",
                [],
            ),
        ]
        specs.append((
            "modules/echo",
            Module(
                name="echo",
                source="https://github.com/zeropoint-os/echo.git@4c8b39644e2745de0c4530b5fd35a7c6d19b1ce9",
            ),
            ["modules"],
            "rwd",
            [],
        ))
        with graph_transaction(dag):
            for node_id, node, parents, perms, tags in specs:
                if node_id not in dag.nodes:
                    dag.add(
                        node_id,
                        node,
                        parents=parents,
                        perms=perms,
                        tags=tags,
                        default_property=(
                            "value"
                            if node_id == "settings/zp_catalog_urls"
                            else "children"
                            if node_id in {
                                "hardware",
                                "modules",
                                "settings",
                                "system",
                            }
                            else None
                        ),
                    )
    finally:
        store.close()


if __name__ == "__main__":
    main()
