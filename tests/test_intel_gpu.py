"""Intel GPU discovery and graph-node production."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.hw_probe import GPU, HWProbe
from zeropoint_agent.dag import DAG
from zeropoint_agent.nodes.config.namespace import Namespace
from zeropoint_agent.nodes.hw._firmware import FirmwareStatus
from zeropoint_agent.nodes.hw.intel_gpu import IntelGpu
from zeropoint_agent.nodes.hw.inventory import GpuInventory
from zeropoint_agent.resolve_engine import ResolveEngine
from zeropoint_agent.sqlite_store import SQLiteGraphStore


class IntelGpuTests(unittest.TestCase):
    def setUp(self):
        # Firmware convergence has its own tests (test_driver_firmware);
        # never touch the real host's packages or kernel log here.
        patcher = patch(
            "zeropoint_agent.nodes.hw.intel_gpu.converge",
            return_value=(
                "success",
                FirmwareStatus(driver="i915", firmware_ok=True,
                               packages=["firmware-misc-nonfree"]),
                None,
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sysfs_probe_finds_intel_render_device(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            pci_root = root_path / "pci"
            device = pci_root / "0000:00:02.0"
            device.mkdir(parents=True)
            (device / "vendor").write_text("0x8086\n")
            (device / "device").write_text("0xa7a0\n")
            (device / "class").write_text("0x030000\n")
            driver = root_path / "drivers" / "i915"
            driver.mkdir(parents=True)
            (device / "driver").symlink_to(driver, target_is_directory=True)

            dri_root = root_path / "dri"
            (dri_root / "by-path").mkdir(parents=True)
            (dri_root / "renderD128").touch()
            (dri_root / "by-path" / "pci-0000:00:02.0-render").symlink_to(
                "../renderD128"
            )
            module_root = root_path / "modules"
            (module_root / "i915").mkdir(parents=True)
            (module_root / "i915" / "version").write_text("test-version\n")

            gpus = HWProbe._get_intel_gpus(
                pci_root=pci_root,
                dri_root=dri_root,
                module_root=module_root,
            )

        self.assertEqual(len(gpus), 1)
        gpu = gpus[0]
        self.assertEqual(gpu.id, "intel-0000_00_02_0")
        self.assertEqual(gpu.vendor, "intel")
        self.assertEqual(gpu.pci_address, "0000:00:02.0")
        self.assertEqual(gpu.device_id, "0xa7a0")
        self.assertEqual(gpu.driver, "i915")
        self.assertEqual(gpu.driver_version, "test-version")
        self.assertTrue(gpu.device.endswith("/renderD128"))

    def test_gpu_inventory_produces_typed_intel_node(self):
        gpu = GPU(
            id="intel-0000_00_02_0",
            device="/dev/dri/renderD128",
            name="Intel GPU 0xa7a0",
            memory_total=0,
            vendor="intel",
            pci_address="0000:00:02.0",
            device_id="0xa7a0",
            driver="i915",
        )
        inventory = GpuInventory()
        inventory.id = "hardware/gpus"
        with patch.object(HWProbe, "get_gpus", return_value=[gpu]):
            result = inventory.resolve(None)

        self.assertEqual(len(result.produced_nodes), 1)
        produced = result.produced_nodes[0]
        self.assertEqual(
            produced.node_class,
            "zeropoint_agent.nodes.hw.intel_gpu.IntelGpu",
        )
        self.assertEqual(produced.config["stable_id"], gpu.id)
        self.assertEqual(produced.config["pci_address"], gpu.pci_address)
        self.assertEqual(produced.config["name"], "")

    @patch("zeropoint_agent.nodes.hw.intel_gpu.run_bounded")
    def test_intel_node_reports_current_driver_state(self, run):
        gpu = GPU(
            id="intel-0000_00_02_0",
            device="/dev/dri/renderD128",
            name="Intel GPU 0xa7a0",
            memory_total=0,
            vendor="intel",
            pci_address="0000:00:02.0",
            device_id="0xa7a0",
            driver="i915",
        )
        node = IntelGpu(
            stable_id=gpu.id,
            pci_address=gpu.pci_address,
            device_id=gpu.device_id,
        )
        run.return_value.returncode = 0
        run.return_value.stdout = (
            "00:02.0 VGA compatible controller: Intel Corporation "
            "Raptor Lake-P [Iris Xe Graphics] (rev 04)\n"
        )
        with patch.object(HWProbe, "_get_intel_gpus", return_value=[gpu]):
            result = node.resolve(None)

        self.assertEqual(
            result.output.name,
            "Intel Corporation Raptor Lake-P [Iris Xe Graphics] (rev 04)",
        )
        self.assertEqual(result.output.driver, "i915")
        self.assertEqual(result.output.device, "/dev/dri/renderD128")

    def test_resolve_discovers_and_applies_intel_node(self):
        gpu = GPU(
            id="intel-0000_00_02_0",
            device="/dev/dri/renderD128",
            name="Intel GPU 0xa7a0",
            memory_total=0,
            vendor="intel",
            pci_address="0000:00:02.0",
            device_id="0xa7a0",
            driver="i915",
        )
        with tempfile.TemporaryDirectory() as root:
            store = SQLiteGraphStore(str(Path(root) / "state.db"))
            try:
                dag = DAG(store=store)
                dag.add(
                    "hardware",
                    Namespace(name="hardware"),
                    perms="rwd",
                )
                dag.add(
                    "hardware/gpus",
                    GpuInventory(),
                    parents=["hardware"],
                    perms="r--",
                )
                engine = ResolveEngine(dag, store)
                with (
                    patch.object(HWProbe, "get_gpus", return_value=[]),
                    patch.object(HWProbe, "_get_intel_gpus", return_value=[]),
                ):
                    first = engine.start()
                    for _ in range(100):
                        if first["status"] not in {"queued", "running", "waiting"}:
                            break
                        time.sleep(0.01)
                        first = engine.current()
                self.assertEqual(first["status"], "succeeded")
                self.assertFalse(any(
                    isinstance(entry.node, IntelGpu)
                    for entry in dag.nodes.values()
                ))

                with (
                    patch.object(HWProbe, "get_gpus", return_value=[gpu]),
                    patch.object(HWProbe, "_get_intel_gpus", return_value=[gpu]),
                ):
                    result = engine.start()
                    for _ in range(100):
                        if result["status"] not in {"queued", "running", "waiting"}:
                            break
                        time.sleep(0.01)
                        result = engine.current()

                self.assertEqual(result["status"], "succeeded")
                intel_ids = [
                    node_id for node_id, entry in dag.nodes.items()
                    if isinstance(entry.node, IntelGpu)
                ]
                self.assertEqual(len(intel_ids), 1)
                self.assertEqual(dag.get(intel_ids[0]).output.driver, "i915")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
