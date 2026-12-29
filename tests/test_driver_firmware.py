"""Driver/firmware ownership by concrete hardware kinds (injected host)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.hw_probe import GPU, HWProbe
from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes.hw import inventory as inventory_module
from zeropoint_agent.dag import DAG
from zeropoint_agent.nodes._process import BoundedResult
from zeropoint_agent.nodes.hw._firmware import (
    BACKPORTS_SOURCE_FILE,
    SOURCE_FILE,
    DriverHost,
    RunResult,
)
from zeropoint_agent.nodes.hw.intel_bluetooth import IntelBluetooth
from zeropoint_agent.nodes.hw.intel_gpu import IntelGpu
from zeropoint_agent.nodes.hw.intel_wifi import IntelWifi
from zeropoint_agent.nodes.hw.inventory import (
    HardwareDevice,
    PciInventory,
    UsbInventory,
)
from zeropoint_agent.nodes.hw.rtl8168 import Rtl8168Nic
from zeropoint_agent.nodes.hw.rtl8761b import Rtl8761bBluetooth
from zeropoint_agent.resolve_engine import ResolveEngine
from zeropoint_agent.sqlite_store import SQLiteGraphStore

KINDS = (IntelGpu, IntelWifi, IntelBluetooth, Rtl8168Nic, Rtl8761bBluetooth)

# Firmware each Debian package provides, as far as these tests need.
PACKAGE_FILES = {
    "firmware-misc-nonfree": [
        "i915/adlp_dmc.bin", "i915/adlp_guc_70.bin", "i915/tgl_huc.bin",
        # Shipped by bookworm 20230210 (physical finding).
        "i915/adlp_dmc_ver2_16.bin", "i915/tgl_guc_70.bin",
    ],
    "firmware-iwlwifi": [
        "iwlwifi-so-a0-gf-a0-72.ucode", "intel/ibt-0040-0041.sfi",
    ],
    # main (not non-free-firmware): cfg80211's regulatory database.
    "wireless-regdb": ["regulatory.db", "regulatory.db.p7s"],
    "firmware-realtek": [
        "rtl_nic/rtl8168h-2.fw", "rtl_bt/rtl8761b_fw.bin",
        "rtl_bt/rtl8761b_config.bin",
    ],
}

# bookworm-backports firmware-iwlwifi 20240709-2~bpo12+1 adds newer Intel BT;
# 20250410-2~bpo12+1 moved the i915 blobs into firmware-intel-graphics.
BACKPORT_FILES = {
    "firmware-iwlwifi": PACKAGE_FILES["firmware-iwlwifi"] + [
        "intel/ibt-0040-1050.sfi", "intel/ibt-0040-1050.ddc",
    ],
    "firmware-intel-graphics": [
        "i915/adlp_dmc.bin", "i915/adlp_dmc_ver2_16.bin",
        "i915/adlp_guc_70.bin", "i915/tgl_guc_70.bin", "i915/tgl_huc.bin",
    ],
}

NO_LSPCI = BoundedResult(127, "", "lspci: not found", not_found=True)
GPU_ADDRESS = "0000:00:02.0"
WIFI_ADDRESS = "0000:00:14.3"
NIC_ADDRESS = "0000:02:00.0"


class FakeHost(DriverHost):
    """Sysfs, firmware, apt and kernel log in a temporary sandbox."""

    def __init__(self, root: Path):
        self.root = root
        super().__init__(
            run=self.fake_run,
            sys_root=str(root / "sys"),
            firmware_dirs=(str(root / "lib/firmware"),),
            apt_sources_dir=str(root / "etc/apt/sources.list.d"),
            os_release=str(root / "etc/os-release"),
            boot_id_path=str(root / "boot_id"),
            state_dir=str(root / "state"),
            package_locks=self.held_locks,
            boot_writers=self.running_boot_writers,
            boot_dir=str(root / "boot"),
            clock=lambda: self.now,
            sleep=self.advance,
        )
        (root / "etc").mkdir(parents=True)
        (root / "etc/os-release").write_text(
            'ID=debian\nVERSION_CODENAME=bookworm\n'
        )
        # Simulated time and apt/dpkg held by someone else (apt daily).
        self.now = 0.0
        self.lock_until = 0.0
        self.unconfigured = []
        # External update-initramfs (e.g. an orphan) running until then.
        self.writer_until = 0.0
        # "ok", "timeout_complete" (wrote everything, then timed out) or
        # "timeout_partial" (killed mid-write: only the .new file exists).
        self.initramfs_mode = "ok"
        (root / "boot").mkdir()
        for kernel in ("6.1.0-59-amd64", "6.1.0-28-amd64"):
            (root / f"boot/vmlinuz-{kernel}").write_text("k")
            (root / f"boot/initrd.img-{kernel}").write_text("old")
            os.utime(root / f"boot/initrd.img-{kernel}", (1, 1))
        self.installed_packages = set()
        # Without non-free-firmware in the sources apt has no candidates.
        self.base_candidates = {"wireless-regdb"}
        self.logs = {}
        self.commands = []
        self.timeouts = []
        self.root_user = True
        self.fail_next = {}
        self.journal = True
        self.backport_files = dict(BACKPORT_FILES)
        self.reboot("boot-1")

    # -- simulated machine ----------------------------------------------

    def reboot(self, boot_id, log=()):
        (self.root / "boot_id").write_text(boot_id + "\n")
        self.logs[boot_id] = list(log)

    def install_regdb(self):
        self.installed_packages.add("wireless-regdb")
        for name in PACKAGE_FILES["wireless-regdb"]:
            path = Path(self.firmware_dirs[0]) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"db")

    def log(self, *lines):
        self.logs[self.boot_id()].extend(lines)

    def bind(self, path, bus, driver):
        link = path / "driver"
        if link.is_symlink():
            link.unlink()
        if driver:
            target = self.root / "sys/bus" / bus / "drivers" / driver
            target.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target)

    def pci(self, address, vendor, device, klass, driver):
        path = self.root / "sys/bus/pci/devices" / address
        path.mkdir(parents=True)
        for name, value in (
            ("vendor", vendor), ("device", device), ("class", klass),
        ):
            (path / name).write_text(value + "\n")
        self.bind(path, "pci", driver)
        return path

    def usb(self, port, vendor, product, *, bluetooth=True, hci=None,
            driver="btusb"):
        path = self.root / "sys/bus/usb/devices" / port
        path.mkdir(parents=True)
        (path / "idVendor").write_text(vendor + "\n")
        (path / "idProduct").write_text(product + "\n")
        interface = path / f"{port}:1.0"
        interface.mkdir()
        for name, value in (
            ("bInterfaceClass", "e0" if bluetooth else "09"),
            ("bInterfaceSubClass", "01"), ("bInterfaceProtocol", "01"),
        ):
            (interface / name).write_text(value + "\n")
        if hci:
            (interface / "bluetooth" / hci).mkdir(parents=True)
        if bluetooth:
            self.bind(interface, "usb", driver)
        return path

    def kernel_release(self):
        return "6.1.0-28-amd64"

    def can_manage(self):
        return self.root_user

    def kernel_log(self):
        if not self.journal:
            return None
        return super().kernel_log()

    # -- fake commands ----------------------------------------------------

    def source_enabled(self):
        return (Path(self.apt_sources_dir) / SOURCE_FILE).exists()

    def held_locks(self):
        if self.now < self.lock_until:
            return ["/var/lib/dpkg/lock-frontend (pid 4242)"]
        return []

    def running_boot_writers(self):
        if self.now < self.writer_until:
            return ["update-initramfs (pid 777)"]
        return []

    def advance(self, seconds):
        self.now += seconds

    def fake_run(self, command, timeout=None, env=None):
        command = list(command)
        self.commands.append(command)
        self.timeouts.append(timeout)
        verb = command[0]
        if verb in self.fail_next:
            return self.fail_next.pop(verb)
        if verb in ("apt-get", "apt-cache", "dpkg-query", "dpkg"):
            # Nothing may touch the package database while it is held.
            assert not self.held_locks(), command
        if verb == "dpkg" and command[1:] == ["--audit"]:
            return RunResult(0, "".join(
                f"{p} half-configured\n" for p in self.unconfigured))
        if verb == "dpkg" and command[1:] == ["--configure", "-a"]:
            self.installed_packages.update(self.unconfigured)
            self.unconfigured = []
            return RunResult(0)
        if verb == "dpkg-query":
            package = command[-1]
            if package in self.installed_packages:
                return RunResult(0, "install ok installed")
            return RunResult(1, "", f"no packages found matching {package}")
        if verb == "apt-cache":
            package = command[-1]
            available = (
                package in self.base_candidates
                or (self.updated and package in PACKAGE_FILES)
            )
            return RunResult(0, f"{package}:\n  Installed: (none)\n"
                             f"  Candidate: {'1.0' if available else '(none)'}")
        if verb == "apt-get" and "update" in command:
            self.updated = self.source_enabled()
            return RunResult(0)
        if verb == "apt-get" and "install" in command:
            assert env == {"DEBIAN_FRONTEND": "noninteractive"}
            files = PACKAGE_FILES
            if "-t" in command:
                release = command[command.index("-t") + 1]
                source = Path(self.apt_sources_dir) / BACKPORTS_SOURCE_FILE
                if release != "bookworm-backports" or not source.exists():
                    return RunResult(100, "", f"release {release} not found")
                files = self.backport_files
            for package in command[command.index("--no-install-recommends") + 1:]:
                self.installed_packages.add(package)
                for name in files[package]:
                    path = Path(self.firmware_dirs[0]) / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"fw")
            return RunResult(0)
        if verb == "update-initramfs":
            assert not self.running_boot_writers(), "parallel initramfs writer"
            boot = self.root / "boot"
            assert not list(boot.glob("*.new")), "stale partial not cleaned"
            initrds = sorted(boot.glob("initrd.img-*"))
            if self.initramfs_mode == "timeout_partial":
                Path(f"{initrds[0]}.new").write_text("partial")
                return RunResult(124, "", "update-initramfs timed out after "
                                 "5s (process tree terminated)",
                                 timed_out=True)
            for initrd in initrds:
                initrd.write_text("new")
            if self.initramfs_mode == "timeout_complete":
                return RunResult(124, "", "update-initramfs timed out after "
                                 "5s (process tree terminated)",
                                 timed_out=True)
            return RunResult(0)
        if verb == "journalctl":
            return RunResult(0, "\n".join(self.logs[self.boot_id()]))
        return RunResult(127, "", f"unexpected command {command}")

    updated = False

    def ran(self, verb, *words):
        return [
            c for c in self.commands
            if c[0] == verb and all(word in c for word in words)
        ]


class FirmwareTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.host = FakeHost(Path(self._dir.name))
        for kind in KINDS:
            patcher = patch.object(kind, "host", self.host)
            patcher.start()
            self.addCleanup(patcher.stop)


class IntelGpuFirmwareTests(FirmwareTestCase):
    """Physical finding: i915 DMC/GuC missing, GPU wedged."""

    def setUp(self):
        super().setUp()
        self.host.pci(GPU_ADDRESS, "0x8086", "0x46a6", "0x030000", "i915")
        self.gpu = GPU(
            id="intel-0000_00_02_0", device="/dev/dri/renderD128",
            name="Intel GPU", memory_total=0, vendor="intel",
            pci_address=GPU_ADDRESS, device_id="0x46a6", driver="i915",
        )
        self.node = IntelGpu(
            stable_id=self.gpu.id, pci_address=GPU_ADDRESS, device_id="0x46a6",
            name="Intel GPU",
        )
        patcher = patch.object(
            HWProbe, "_get_intel_gpus", return_value=[self.gpu],
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.missing_firmware_boot()

    def missing_firmware_boot(self):
        self.host.log(
            f"i915 {GPU_ADDRESS}: [drm] Failed to load DMC firmware "
            "i915/adlp_dmc.bin. Disabling runtime power management.",
            f"i915 {GPU_ADDRESS}: [drm] *ERROR* GuC firmware "
            "i915/adlp_guc_70.bin: fetch failed with error -2",
            f"i915 {GPU_ADDRESS}: [drm] *ERROR* GPU HANG: ecode 12:1:85dffffb",
            f"i915 {GPU_ADDRESS}: [drm] Resetting chip; GPU wedged",
        )

    def resolve(self):
        with patch("zeropoint_agent.nodes.hw.intel_gpu.run_bounded",
                   return_value=NO_LSPCI):
            return self.node.resolve(None)

    def test_installs_firmware_then_waits_for_reboot_then_verifies(self):
        pending = self.resolve()

        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(pending.output.firmware_failures,
                         ["i915/adlp_dmc.bin", "i915/adlp_guc_70.bin"])
        self.assertEqual(pending.output.packages, ["firmware-misc-nonfree"])
        self.assertTrue(pending.output.pending_reboot)
        source = Path(self.host.apt_sources_dir, SOURCE_FILE).read_text()
        self.assertIn("Suites: bookworm bookworm-updates", source)
        self.assertIn("Components: non-free-firmware", source)
        self.assertIn("Suites: bookworm-security", source)
        self.assertEqual(len(self.host.ran("apt-get", "update")), 1)
        self.assertEqual(
            self.host.ran("apt-get", "install"),
            [["apt-get", "-o", "DPkg::Lock::Timeout=7200", "install", "-y",
              "--no-install-recommends", "firmware-misc-nonfree"]],
        )
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)

        # Same boot: idempotent, nothing is installed or rebuilt again.
        self.host.commands.clear()
        again = self.resolve()
        self.assertEqual(again.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.host.ran("apt-get"), [])
        self.assertEqual(self.host.ran("update-initramfs"), [])

        self.host.reboot("boot-2", [
            f"i915 {GPU_ADDRESS}: [drm] Finished loading DMC firmware "
            "i915/adlp_dmc.bin (v2.20)",
            f"i915 {GPU_ADDRESS}: [drm] GuC firmware i915/adlp_guc_70.bin "
            "version 70.5.1",
        ])
        done = self.resolve()
        self.assertEqual(done.status, NodeStatus.SUCCESS, done.error)
        self.assertTrue(done.output.firmware_ok)
        self.assertEqual(done.output.firmware_failures, [])
        self.assertFalse(done.output.pending_reboot)
        self.assertEqual(done.output.driver, "i915")
        self.assertEqual(list(Path(self.host.state_dir).iterdir()), [])

    # -- serialisation with apt/dpkg held by others ------------------------

    def package_commands(self):
        return [c for c in self.host.commands
                if c[0] in ("apt-get", "apt-cache", "dpkg-query", "dpkg")]

    def test_waits_for_apt_daily_longer_than_the_old_300s_lock_wait(self):
        """Physical finding: apt.systemd.daily held dpkg for >30 min."""
        self.host.lock_until = 900.0
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        # No package command ran while the database was held (asserted by
        # the fake) and the install inherits only the remaining budget.
        self.assertGreaterEqual(self.host.now, 900.0)
        [install] = self.host.ran("apt-get", "install")
        self.assertIn("DPkg::Lock::Timeout=6300", install)

    def test_finite_operation_timeout_is_typed_and_retry_safe(self):
        self.node.operation_timeout = 600
        self.host.lock_until = 10_000.0
        failed = self.resolve()
        self.assertEqual(failed.status, NodeStatus.ERROR)
        self.assertIn("timed out (operation timeout 600s)", failed.error)
        self.assertIn("lock-frontend (pid 4242)", failed.error)
        self.assertIn("retrying is safe", failed.error)
        self.assertNotIn("not supported", failed.error)
        self.assertEqual(self.package_commands(), [])
        self.assertEqual(self.host.now, 600.0)

        # The lock is released: the retry installs normally.
        self.host.now = 10_000.0
        retry = self.resolve()
        self.assertEqual(retry.status, NodeStatus.PENDING_REBOOT, retry.error)
        self.assertEqual(len(self.host.ran("apt-get", "install")), 1)

    def test_infinite_operation_timeout_waits_without_limits(self):
        self.node.operation_timeout = -1
        self.host.lock_until = 100_000.0
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        [install] = self.host.ran("apt-get", "install")
        self.assertIn("DPkg::Lock::Timeout=2147483647", install)
        operation_timeouts = {
            t for c, t in zip(self.host.commands, self.host.timeouts)
            if c[0] in ("apt-get", "apt-cache", "dpkg-query", "dpkg")
        }
        self.assertEqual(operation_timeouts, {None})

    def test_subprocess_and_apt_lock_timeouts_are_typed_errors(self):
        self.host.fail_next["apt-get"] = RunResult(
            124, "", "apt-get timed out after 5s")
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("apt-get update timed out", result.error)

        self.host.fail_next["apt-get"] = RunResult(
            100, "", "E: Could not get lock /var/lib/dpkg/lock-frontend. "
            "It is held by process 4242 (unattended-upgr)")
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("timed out", result.error)
        self.assertIn("Could not get lock", result.error)

    def test_invalid_operation_timeout_is_an_error(self):
        self.node.operation_timeout = 0
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("-1 (infinite)", result.error)
        self.assertEqual(self.package_commands(), [])

    def test_half_configured_dpkg_is_finished_before_installing(self):
        self.host.unconfigured = ["libinterrupted"]
        self.host.lock_until = 50.0
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        mutations = [c for c in self.host.commands
                     if c[0] == "apt-get" or c[:2] == ["dpkg", "--configure"]]
        self.assertEqual(mutations[0], ["dpkg", "--configure", "-a"])
        self.assertEqual(
            len(self.host.ran("dpkg", "--configure")), 1)
        self.assertIn("libinterrupted", self.host.installed_packages)

    def test_failure_persisting_after_the_reboot_is_an_error_not_a_loop(self):
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.host.reboot("boot-2")
        self.missing_firmware_boot()

        result = self.resolve()

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("still not converged after the reboot", result.error)
        self.assertIn("i915/adlp_dmc.bin", result.error)

    def test_firmware_the_package_does_not_provide_is_unsupported(self):
        self.host.logs["boot-1"] = [
            f"i915 {GPU_ADDRESS}: Direct firmware load for "
            "i915/future_dmc.bin failed with error -2",
        ]
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("not provided by firmware-misc-nonfree "
                      "(including bookworm-backports)", result.error)
        self.assertTrue(self.host.ran(
            "apt-get", "install", "-t", "firmware-intel-graphics"))
        # The attempt is recorded: no apt on every Resolve.
        self.host.commands.clear()
        self.assertEqual(self.resolve().status, NodeStatus.ERROR)
        self.assertEqual(self.host.ran("apt-get"), [])

    # -- backports kernel: firmware-intel-graphics split -------------------

    def backports_split_boot(self):
        """Physical finding: backports firmware-misc-nonfree 20250410 is
        installed but no longer ships i915/; the 6.12 kernel wedges."""
        self.host.installed_packages.add("firmware-misc-nonfree")
        self.host.logs["boot-1"] = list(self.PHYSICAL_LOG)

    def test_backports_split_installs_firmware_intel_graphics(self):
        self.backports_split_boot()

        pending = self.resolve()

        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT,
                         pending.error)
        self.assertEqual(pending.output.firmware_failures, [
            "i915/adlp_dmc_ver2_16.bin", "i915/tgl_guc_70.bin",
        ])
        source = Path(self.host.apt_sources_dir, BACKPORTS_SOURCE_FILE)
        self.assertEqual(source.read_text().splitlines()[3:5], [
            "Suites: bookworm-backports", "Components: non-free-firmware",
        ])
        self.assertEqual(self.host.ran("apt-get", "install"), [[
            "apt-get", "-o", "DPkg::Lock::Timeout=7200", "install", "-y",
            "-t", "bookworm-backports", "--no-install-recommends",
            "firmware-intel-graphics",
        ]])
        for name in pending.output.firmware_failures:
            self.assertTrue(self.host.firmware_present(name), name)
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)

        # Same boot: idempotent.
        self.host.commands.clear()
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.host.ran("apt-get"), [])
        self.assertEqual(self.host.ran("update-initramfs"), [])

        self.host.reboot("boot-2", [
            f"i915 {GPU_ADDRESS}: [drm] Finished loading DMC firmware "
            "i915/adlp_dmc_ver2_16.bin (v2.16)",
            f"i915 {GPU_ADDRESS}: [drm] GT0: GuC firmware i915/tgl_guc_70.bin "
            "version 70.36.0",
        ])
        done = self.resolve()
        self.assertEqual(done.status, NodeStatus.SUCCESS, done.error)
        self.assertTrue(done.output.firmware_ok)
        self.assertEqual(list(Path(self.host.state_dir).iterdir()), [])

        # Converged: later Resolves do no package or boot work.
        self.host.commands.clear()
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertEqual(
            [c[0] for c in self.host.commands], ["dpkg-query", "journalctl"],
        )

    def test_new_backports_install_replaces_an_earlier_reboot_epoch(self):
        """Physical finding: a pending_boot_id left by an earlier cycle made
        the fresh firmware-intel-graphics install an immediate post-reboot
        ERROR instead of a new PENDING_REBOOT."""
        self.backports_split_boot()
        self.host.write_state(self.node_key(), {
            "initramfs": True, "pending_boot_id": "boot-0",
        })

        pending = self.resolve()

        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT,
                         pending.error)
        self.assertEqual(len(self.host.ran("apt-get", "install")), 1)
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)
        self.assertEqual(
            self.host.read_state(self.node_key())["pending_boot_id"], "boot-1")

        self.host.reboot("boot-2", [
            f"i915 {GPU_ADDRESS}: [drm] Finished loading DMC firmware "
            "i915/adlp_dmc_ver2_16.bin (v2.16)",
        ])
        done = self.resolve()
        self.assertEqual(done.status, NodeStatus.SUCCESS, done.error)

    def test_new_stable_install_replaces_an_earlier_reboot_epoch(self):
        self.host.write_state(self.node_key(), {"pending_boot_id": "boot-0"})
        pending = self.resolve()
        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT,
                         pending.error)
        self.assertEqual(
            self.host.read_state(self.node_key())["pending_boot_id"], "boot-1")

    def node_key(self):
        return f"IntelGpu:{self.node.stable_id}"

    def test_backports_split_still_wedged_after_reboot_is_an_error(self):
        self.backports_split_boot()
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.host.reboot("boot-2", self.PHYSICAL_LOG[-1:])
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("still not converged after the reboot", result.error)
        self.assertEqual(len(self.host.ran("apt-get", "install")), 1)

    def test_interrupted_initramfs_after_backports_install_is_redone(self):
        self.backports_split_boot()
        self.host.fail_next["update-initramfs"] = RunResult(
            1, "", "update-initramfs: interrupted")
        self.assertEqual(self.resolve().status, NodeStatus.ERROR)

        self.host.commands.clear()
        retry = self.resolve()
        self.assertEqual(retry.status, NodeStatus.PENDING_REBOOT, retry.error)
        self.assertEqual(self.host.ran("apt-get"), [])
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)

    def test_converged_host_runs_no_package_commands(self):
        self.host.installed_packages.add("firmware-misc-nonfree")
        self.host.logs["boot-1"] = [
            f"i915 {GPU_ADDRESS}: [drm] Finished loading DMC firmware "
            "i915/adlp_dmc.bin (v2.20)",
        ]
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.SUCCESS)
        self.assertEqual(
            [c[0] for c in self.host.commands], ["dpkg-query", "journalctl"],
        )

    def test_interrupted_initramfs_refresh_is_redone_on_retry(self):
        self.host.fail_next["update-initramfs"] = RunResult(1, "", "no space")
        failed = self.resolve()
        self.assertEqual(failed.status, NodeStatus.ERROR)
        self.assertIn("update-initramfs failed", failed.error)

        self.host.commands.clear()
        retried = self.resolve()
        self.assertEqual(retried.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.host.ran("apt-get"), [])
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)

    # -- bounded boot-artifact operations -----------------------------------

    def test_initramfs_timeout_with_complete_result_continues(self):
        self.host.initramfs_mode = "timeout_complete"
        with self.assertLogs("zeropoint_agent.nodes.hw._firmware",
                             "WARNING") as logs:
            result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        self.assertIn("timed out but its result is complete",
                      "\n".join(logs.output))
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)

    def test_initramfs_timeout_partial_is_retry_safe_and_cleaned(self):
        self.host.initramfs_mode = "timeout_partial"
        failed = self.resolve()
        self.assertEqual(failed.status, NodeStatus.ERROR)
        self.assertIn("update-initramfs timed out and its result is not in "
                      "place", failed.error)
        self.assertIn("retrying is safe", failed.error)
        # Intent stays recorded; a partial .new file is on disk.
        self.assertIs(self.host.read_state(f"IntelGpu:{self.node.stable_id}")["initramfs"], False)
        self.assertTrue(list((self.host.root / "boot").glob("*.new")))

        self.host.initramfs_mode = "ok"
        self.host.commands.clear()
        retried = self.resolve()
        self.assertEqual(retried.status, NodeStatus.PENDING_REBOOT,
                         retried.error)
        # The fake asserts the stale .new was removed before re-running.
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)
        self.assertEqual(self.host.ran("apt-get"), [])
        self.assertFalse(list((self.host.root / "boot").glob("*.new")))

    def test_waits_for_external_initramfs_writer(self):
        self.host.writer_until = 1200.0
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        self.assertGreaterEqual(self.host.now, 1200.0)

    def test_external_writer_outlasting_the_budget_is_a_typed_error(self):
        self.node.operation_timeout = 60
        self.host.writer_until = 10_000.0
        blocked = self.resolve()
        self.assertEqual(blocked.status, NodeStatus.ERROR)
        self.assertIn("update-initramfs (pid 777)", blocked.error)
        self.assertIn("operation timeout 60s", blocked.error)
        self.assertEqual(self.host.ran("apt-get"), [])
        self.assertEqual(self.host.ran("update-initramfs"), [])

    def test_boot_operations_get_no_timeout_when_infinite(self):
        self.node.operation_timeout = -1
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        [index] = [i for i, c in enumerate(self.host.commands)
                   if c[0] == "update-initramfs"]
        self.assertIsNone(self.host.timeouts[index])

    def test_unprivileged_non_debian_and_unreadable_log(self):
        self.host.root_user = False
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("requires the agent to run as root", result.error)

        self.host.root_user = True
        Path(self.host.os_release).write_text("ID=ubuntu\nVERSION_CODENAME=noble\n")
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("only managed on Debian", result.error)
        self.assertEqual(self.host.ran("apt-get"), [])

        Path(self.host.os_release).write_text(
            "ID=debian\nVERSION_CODENAME=bookworm\n")
        self.host.journal = False
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.SUCCESS)
        self.assertIsNone(result.output.firmware_ok)
        self.assertEqual(result.output.packages, ["firmware-misc-nonfree"])


    PHYSICAL_LOG = (
        f"i915 {GPU_ADDRESS}: Direct firmware load for "
        "i915/adlp_dmc_ver2_16.bin failed with error -2",
        f"i915 {GPU_ADDRESS}: [drm] Failed to load DMC firmware "
        "i915/adlp_dmc_ver2_16.bin. Disabling runtime power management.",
        f"i915 {GPU_ADDRESS}: Direct firmware load for i915/tgl_guc_70.bin "
        "failed with error -2",
        f"i915 {GPU_ADDRESS}: [drm] *ERROR* GT0: GuC firmware "
        "i915/tgl_guc_70.bin: fetch failed with error -2",
        f"i915 {GPU_ADDRESS}: [drm] *ERROR* GT0: Failed to initialize GPU, "
        "declaring it wedged!",
    )

    def test_stale_success_node_is_refreshed_and_converged(self):
        """Physical finding: a SUCCESS IntelGpu from an older implementation
        (packages=[]) was never rechecked while i915 was wedged."""
        store = SQLiteGraphStore(str(self.host.root / "state.db"))
        self.addCleanup(store.close)
        dag = DAG(store=store)
        dag.add("gpu", self.node, perms="rwd")
        engine = ResolveEngine(dag, store)

        def run(operation):
            with patch("zeropoint_agent.nodes.hw.intel_gpu.run_bounded",
                       return_value=NO_LSPCI):
                operation()
                engine._thread.join(timeout=10)
            return engine.current()

        # A converged first boot leaves a settled SUCCESS node.
        self.host.installed_packages.add("firmware-misc-nonfree")
        self.host.logs["boot-1"] = []
        self.assertEqual(run(engine.start)["status"], "succeeded")

        # Firmware disappears and i915 wedges: the settled node is rechecked.
        self.host.installed_packages.clear()
        self.host.reboot("boot-2", self.PHYSICAL_LOG)
        self.host.commands.clear()
        waiting = run(engine.start)
        self.assertEqual(waiting["status"], "waiting")
        entry = dag.get("gpu")
        self.assertEqual(entry.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(entry.output.firmware_failures, [
            "i915/adlp_dmc_ver2_16.bin", "i915/tgl_guc_70.bin",
        ])
        self.assertEqual(entry.output.packages, ["firmware-misc-nonfree"])
        self.assertTrue(
            self.host.ran("apt-get", "install", "firmware-misc-nonfree"))
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)

        self.host.reboot("boot-3", [
            f"i915 {GPU_ADDRESS}: [drm] Finished loading DMC firmware "
            "i915/adlp_dmc_ver2_16.bin (v2.16)",
            f"i915 {GPU_ADDRESS}: [drm] GT0: GuC firmware i915/tgl_guc_70.bin "
            "version 70.5.1",
        ])
        engine.recover()
        engine._thread.join(timeout=10)
        self.assertEqual(engine.current()["status"], "succeeded")
        self.assertEqual(dag.get("gpu").status, NodeStatus.SUCCESS)
        self.assertTrue(dag.get("gpu").output.firmware_ok)

    def test_still_wedged_after_the_reboot_is_an_error(self):
        self.host.logs["boot-1"] = list(self.PHYSICAL_LOG)
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.host.reboot("boot-2", [
            f"i915 {GPU_ADDRESS}: [drm] Finished loading DMC firmware "
            "i915/adlp_dmc_ver2_16.bin (v2.16)",
            f"i915 {GPU_ADDRESS}: [drm] *ERROR* GT0: Failed to initialize "
            "GPU, declaring it wedged!",
        ])
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("declaring it wedged", result.error)
        self.assertFalse(result.output.firmware_ok)

    def test_wedged_gpu_without_a_firmware_cause_is_not_green(self):
        self.host.installed_packages.add("firmware-misc-nonfree")
        self.host.logs["boot-1"] = [
            f"i915 {GPU_ADDRESS}: [drm] *ERROR* GT0: Failed to initialize "
            "GPU, declaring it wedged!",
        ]
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("declaring it wedged", result.error)
        self.assertEqual(self.host.ran("apt-get"), [])

    def test_driver_not_bound_is_not_green(self):
        self.host.installed_packages.add("firmware-misc-nonfree")
        self.host.logs["boot-1"] = []
        self.host.bind(
            self.host.sys_path("bus/pci/devices", GPU_ADDRESS), "pci", None,
        )
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("driver i915 is not bound", result.error)

    def test_driver_kinds_refresh_on_every_resolve(self):
        for kind in KINDS:
            self.assertTrue(kind.refresh_on_resolve, kind.__name__)


class PackageManagerTests(unittest.TestCase):
    def test_read_that_raced_a_writer_is_repeated(self):
        from zeropoint_agent.nodes.hw._host_ops import HostOperations as PackageManager
        held = iter([[], ["/var/lib/dpkg/lock (pid 7)"], [], []])
        calls = []

        def run(command, timeout=None):
            calls.append(command)
            return RunResult(0, f"answer {len(calls)}")

        manager = PackageManager(run, locks=lambda: next(held),
                                 clock=lambda: 0.0, sleep=lambda _: None)
        result = manager.read(["dpkg-query", "-W", "x"], "dpkg-query x")
        self.assertEqual(result.stdout, "answer 2")
        self.assertEqual(len(calls), 2)


class NetworkFirmwareTests(FirmwareTestCase):
    def test_ax101_unsupported_by_this_kernel_is_an_actionable_error(self):
        """Physical finding: 8086:54f0 subsystem 0244 (AX101) on bookworm 6.1
        — firmware installed, iwlwifi has no config, nothing bound."""
        self.host.pci(WIFI_ADDRESS, "0x8086", "0x54f0", "0x028000", None)
        self.host.installed_packages.add("firmware-iwlwifi")
        self.host.install_regdb()
        self.host.log(
            f"iwlwifi {WIFI_ADDRESS}: enabling device (0000 -> 0002)",
            f"iwlwifi {WIFI_ADDRESS}: No config found for PCI dev 54f0/244, "
            "rev=0x370, rfid=0x10a100",
            f"iwlwifi: probe of {WIFI_ADDRESS} failed with error -22",
        )
        node = IntelWifi(stable_id=WIFI_ADDRESS)
        for _ in range(2):
            result = node.resolve(None)
            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertFalse(result.output.firmware_ok)
            self.assertEqual(result.output.driver, "")
            self.assertIn("No config found for PCI dev 54f0/244", result.error)
            self.assertIn("driver iwlwifi is not bound", result.error)
            self.assertIn("kernel 6.1.0-28-amd64", result.error)
            self.assertIn("newer kernel", result.error)
        self.assertEqual(self.host.ran("apt-get"), [])

    def test_ax101_with_missing_package_installs_but_does_not_promise_reboot(
            self):
        self.host.pci(WIFI_ADDRESS, "0x8086", "0x54f0", "0x028000", None)
        self.host.log(
            f"iwlwifi {WIFI_ADDRESS}: No config found for PCI dev 54f0/244, "
            "rev=0x370, rfid=0x10a100",
        )
        result = IntelWifi(stable_id=WIFI_ADDRESS).resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertTrue(self.host.ran("apt-get", "install", "firmware-iwlwifi"))

    def test_iwlwifi_version_fallback_is_not_a_failure(self):
        self.host.pci(WIFI_ADDRESS, "0x8086", "0x51f0", "0x028000", "iwlwifi")
        self.host.installed_packages.add("firmware-iwlwifi")
        self.host.install_regdb()
        self.host.log(
            f"iwlwifi {WIFI_ADDRESS}: Direct firmware load for "
            "iwlwifi-so-a0-gf-a0-73.ucode failed with error -2",
            f"iwlwifi {WIFI_ADDRESS}: loaded firmware version 72.daa05125.0 "
            "so-a0-gf-a0-72.ucode op_mode iwlmvm",
        )
        node = IntelWifi(stable_id=WIFI_ADDRESS)
        result = node.resolve(None)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertTrue(result.output.firmware_ok)
        self.assertEqual(result.output.driver, "iwlwifi")

    def test_iwlwifi_without_firmware_installs_and_waits(self):
        self.host.pci(WIFI_ADDRESS, "0x8086", "0x51f0", "0x028000", "iwlwifi")
        self.host.log(
            f"iwlwifi {WIFI_ADDRESS}: Direct firmware load for "
            "iwlwifi-so-a0-gf-a0-72.ucode failed with error -2",
            f"iwlwifi {WIFI_ADDRESS}: no suitable firmware found!",
        )
        result = IntelWifi(stable_id=WIFI_ADDRESS).resolve(None)
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.host.ran("update-initramfs"), [])

    # -- wireless regulatory database (Wi-Fi kinds only) --------------

    REGDB_FAILURE = ("platform regulatory.0: Direct firmware load for "
                     "regulatory.db failed with error -2")

    def working_wifi(self, *extra_log):
        self.host.pci(WIFI_ADDRESS, "0x8086", "0x51f0", "0x028000", "iwlwifi")
        self.host.installed_packages.add("firmware-iwlwifi")
        for name in PACKAGE_FILES["firmware-iwlwifi"]:
            path = Path(self.host.firmware_dirs[0]) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fw")
        self.host.log(
            f"iwlwifi {WIFI_ADDRESS}: loaded firmware version 72.daa05125.0",
            *extra_log,
        )
        return IntelWifi(stable_id=WIFI_ADDRESS)

    def test_wifi_installs_missing_regdb_then_reboots_then_succeeds(self):
        node = self.working_wifi(self.REGDB_FAILURE)
        pending = node.resolve(None)
        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT,
                         pending.error)
        self.assertEqual(self.host.ran("apt-get", "install"), [[
            "apt-get", "-o", "DPkg::Lock::Timeout=7200", "install", "-y",
            "--no-install-recommends", "wireless-regdb",
        ]])
        # main suite: no non-free-firmware source was needed for it.
        self.assertFalse(Path(self.host.apt_sources_dir, SOURCE_FILE).exists())
        self.assertEqual(pending.output.firmware_failures, ["regulatory.db"])
        self.host.commands.clear()
        self.assertEqual(node.resolve(None).status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.host.ran("apt-get"), [])

        self.host.reboot("boot-2", [
            f"iwlwifi {WIFI_ADDRESS}: loaded firmware version 72.daa05125.0",
            "cfg80211: Loading compiled-in X.509 certificates for regulatory "
            "database",
        ])
        done = node.resolve(None)
        self.assertEqual(done.status, NodeStatus.SUCCESS, done.error)
        self.assertEqual(done.output.packages,
                         ["firmware-iwlwifi", "wireless-regdb"])

    def test_regdb_installed_without_a_logged_failure_still_waits(self):
        node = self.working_wifi()
        pending = node.resolve(None)
        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT,
                         pending.error)
        self.host.reboot("boot-2", [
            f"iwlwifi {WIFI_ADDRESS}: loaded firmware version 72.daa05125.0",
        ])
        self.assertEqual(node.resolve(None).status, NodeStatus.SUCCESS)

    def test_regdb_failure_after_its_reboot_is_an_error(self):
        node = self.working_wifi(self.REGDB_FAILURE)
        self.assertEqual(node.resolve(None).status, NodeStatus.PENDING_REBOOT)
        self.host.reboot("boot-2", [self.REGDB_FAILURE])
        for _ in range(2):
            failed = node.resolve(None)
            self.assertEqual(failed.status, NodeStatus.ERROR)
            self.assertIn("after the reboot", failed.error)
            self.assertIn("regulatory.db", failed.error)
        self.assertEqual(len(self.host.ran("apt-get", "install")), 1)

    def test_regdb_package_installed_but_file_missing_is_an_error(self):
        node = self.working_wifi()
        self.host.installed_packages.add("wireless-regdb")
        for _ in range(2):
            failed = node.resolve(None)
            self.assertEqual(failed.status, NodeStatus.ERROR)
            self.assertIn("regulatory.db is absent", failed.error)
            self.assertFalse(failed.output.pending_reboot)
        self.assertEqual(self.host.ran("apt-get"), [])

    def test_converged_regdb_needs_no_package_work(self):
        self.host.install_regdb()
        node = self.working_wifi()
        self.host.commands.clear()
        self.assertEqual(node.resolve(None).status, NodeStatus.SUCCESS)
        self.assertEqual(self.host.ran("apt-get"), [])

    def test_regdb_failure_is_not_owned_by_bluetooth_or_nic_kinds(self):
        self.host.pci(NIC_ADDRESS, "0x10ec", "0x8168", "0x020000", "r8169")
        self.host.installed_packages.add("firmware-realtek")
        self.host.log(self.REGDB_FAILURE)
        result = Rtl8168Nic(stable_id=NIC_ADDRESS).resolve(None)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertNotIn("wireless-regdb", self.host.installed_packages)
        for kind in (IntelBluetooth, Rtl8761bBluetooth, Rtl8168Nic):
            self.assertNotIn("wireless-regdb", kind.PACKAGES)

    def test_rtl8168_installs_realtek_firmware_and_refreshes_initramfs(self):
        self.host.pci(NIC_ADDRESS, "0x10ec", "0x8168", "0x020000", "r8169")
        self.host.log(
            f"r8169 {NIC_ADDRESS}: Unable to load firmware "
            "rtl_nic/rtl8168h-2.fw (-2)",
        )
        result = Rtl8168Nic(stable_id=NIC_ADDRESS).resolve(None)
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(result.output.firmware_failures,
                         ["rtl_nic/rtl8168h-2.fw"])
        self.assertTrue(self.host.ran("apt-get", "install", "firmware-realtek"))
        self.assertEqual(len(self.host.ran("update-initramfs")), 1)

    def test_missing_device_is_reported(self):
        result = Rtl8168Nic(stable_id=NIC_ADDRESS).resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("not found", result.error)
        self.assertEqual(self.host.commands, [])


class BluetoothFirmwareTests(FirmwareTestCase):
    def test_two_adapters_are_attributed_by_hci_and_firmware_path(self):
        # The target has both: Intel BT (fine) and an RTL8761B dongle.
        self.host.usb("1-10", "8087", "0033", hci="hci0")
        self.host.usb("1-4", "0bda", "8771", hci="hci1")
        self.host.installed_packages.add("firmware-iwlwifi")
        self.host.log(
            "Bluetooth: hci0: Found device firmware: intel/ibt-0040-0041.sfi",
            "Bluetooth: hci1: RTL: examining hci_ver=0a hci_rev=000b "
            "lmp_ver=0a lmp_subver=8761",
            "Bluetooth: hci1: RTL: firmware file rtl_bt/rtl8761b_fw.bin "
            "not found",
        )

        intel = IntelBluetooth(stable_id="8087:0033:1-10").resolve(None)
        realtek = Rtl8761bBluetooth(stable_id="0bda:8771:1-4").resolve(None)

        self.assertEqual(intel.status, NodeStatus.SUCCESS, intel.error)
        self.assertEqual(intel.output.firmware_failures, [])
        self.assertEqual(realtek.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(realtek.output.firmware_failures,
                         ["rtl_bt/rtl8761b_fw.bin"])
        self.assertEqual(self.host.ran("apt-get", "install"), [[
            "apt-get", "-o", "DPkg::Lock::Timeout=7200", "install", "-y",
            "--no-install-recommends", "firmware-realtek",
        ]])

        self.host.reboot("boot-2", [
            "Bluetooth: hci1: RTL: fw version 0xdfc6d922",
        ])
        realtek = Rtl8761bBluetooth(stable_id="0bda:8771:1-4").resolve(None)
        self.assertEqual(realtek.status, NodeStatus.SUCCESS, realtek.error)

    def test_intel_0026_takes_ibt_0040_1050_from_bookworm_backports(self):
        """Physical finding: 8087:0026 requests intel/ibt-0040-1050.sfi,
        which bookworm firmware-iwlwifi 20230210-5 does not ship."""
        self.host.usb("1-10", "8087", "0026", hci="hci0")
        self.host.installed_packages.add("firmware-iwlwifi")
        for name in PACKAGE_FILES["firmware-iwlwifi"]:
            path = Path(self.host.firmware_dirs[0]) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fw")
        self.host.log(
            "Bluetooth: hci0: Failed to load Intel firmware file "
            "intel/ibt-0040-1050.sfi (-2)",
        )
        node = IntelBluetooth(stable_id="8087:0026:1-10")

        pending = node.resolve(None)

        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT,
                         pending.error)
        source = Path(self.host.apt_sources_dir, BACKPORTS_SOURCE_FILE)
        self.assertEqual(source.read_text().splitlines()[3:5], [
            "Suites: bookworm-backports", "Components: non-free-firmware",
        ])
        self.assertEqual(self.host.ran("apt-get", "install"), [[
            "apt-get", "-o", "DPkg::Lock::Timeout=7200", "install", "-y",
            "-t", "bookworm-backports", "--no-install-recommends",
            "firmware-iwlwifi",
        ]])
        self.host.commands.clear()
        self.assertEqual(node.resolve(None).status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.host.ran("apt-get"), [])

        self.host.reboot("boot-2", [
            "Bluetooth: hci0: Found device firmware: intel/ibt-0040-1050.sfi",
        ])
        done = node.resolve(None)
        self.assertEqual(done.status, NodeStatus.SUCCESS, done.error)
        self.assertEqual(done.output.driver, "btusb")

    def test_firmware_missing_from_backports_too_is_a_precise_error(self):
        self.host.backport_files = dict(PACKAGE_FILES)
        self.host.usb("1-10", "8087", "0026", hci="hci0")
        self.host.installed_packages.add("firmware-iwlwifi")
        self.host.log(
            "Bluetooth: hci0: Failed to load Intel firmware file "
            "intel/ibt-0040-1050.sfi (-2)",
        )
        node = IntelBluetooth(stable_id="8087:0026:1-10")
        result = node.resolve(None)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("intel/ibt-0040-1050.sfi", result.error)
        self.assertIn("including bookworm-backports", result.error)
        self.host.commands.clear()
        self.assertEqual(node.resolve(None).status, NodeStatus.ERROR)
        self.assertEqual(self.host.ran("apt-get"), [])

    def test_intel_bluetooth_missing_firmware(self):
        self.host.usb("1-10", "8087", "0033", hci="hci0")
        self.host.log(
            "Bluetooth: hci0: Failed to load Intel firmware file "
            "intel/ibt-0040-0041.sfi (-2)",
        )
        result = IntelBluetooth(stable_id="8087:0033:1-10").resolve(None)
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT)
        self.assertTrue(self.host.ran("apt-get", "install", "firmware-iwlwifi"))


class DiscoverySelectionTests(FirmwareTestCase):
    """Discovery selects concrete kinds; anything else stays generic."""

    def produced(self, inventory, devices):
        inventory.id = f"hardware/{inventory.display_name}"
        probe = "_pci_devices" if isinstance(inventory, PciInventory) \
            else "_usb_devices"
        with patch.object(inventory_module, probe, return_value=devices):
            result = inventory.resolve(None)
        return {
            node.config.get("stable_id"): node.node_class.rsplit(".", 1)[-1]
            for node in result.produced_nodes
        }

    def test_pci_inventory_selects_wifi_and_nic_kinds(self):
        devices = {
            WIFI_ADDRESS: {"vendor": "0x8086", "device": "0x51f0",
                           "class": "0x028000"},
            NIC_ADDRESS: {"vendor": "0x10ec", "device": "0x8168",
                          "class": "0x020000"},
            "0000:03:00.0": {"vendor": "0x10ec", "device": "0x8125",
                             "class": "0x020000"},
            GPU_ADDRESS: {"vendor": "0x8086", "device": "0x46a6",
                          "class": "0x030000"},
        }
        produced = self.produced(PciInventory(), devices)
        self.assertEqual(produced[WIFI_ADDRESS], "IntelWifi")
        self.assertEqual(produced[NIC_ADDRESS], "Rtl8168Nic")
        self.assertEqual(produced["0000:03:00.0"], HardwareDevice.__name__)
        self.assertEqual(produced[GPU_ADDRESS], HardwareDevice.__name__)

    def test_usb_inventory_selects_bluetooth_kinds(self):
        intel = self.host.usb("1-10", "8087", "0033")
        hub = self.host.usb("1-0", "8087", "0024", bluetooth=False)
        realtek = self.host.usb("1-4", "0bda", "8771")
        other_rtl = self.host.usb("1-5", "0bda", "b00a")
        devices = {
            f"{v}:{p}:{path.name}": {
                "vendor_id": v, "product_id": p, "sysfs": str(path),
            }
            for v, p, path in (
                ("8087", "0033", intel), ("8087", "0024", hub),
                ("0bda", "8771", realtek), ("0bda", "b00a", other_rtl),
            )
        }
        produced = self.produced(UsbInventory(), devices)
        self.assertEqual(produced["8087:0033:1-10"], "IntelBluetooth")
        self.assertEqual(produced["8087:0024:1-0"], HardwareDevice.__name__)
        self.assertEqual(produced["0bda:8771:1-4"], "Rtl8761bBluetooth")
        self.assertEqual(produced["0bda:b00a:1-5"], HardwareDevice.__name__)
        # Discovery only selects; it never touches packages.
        self.assertEqual(self.host.commands, [])


if __name__ == "__main__":
    unittest.main()
