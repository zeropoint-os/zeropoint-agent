"""IntelAx101BackportsWifi: backports kernel/firmware convergence (fake host)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes.hw import inventory as inventory_module
from zeropoint_agent.nodes.hw._firmware import (
    BACKPORTS_SOURCE_FILE,
    DriverHost,
    RunResult,
)
from zeropoint_agent.nodes.hw._grub import next_boot
from zeropoint_agent.nodes.hw.intel_ax101 import (
    GRUB_DEFAULT_FILE,
    SOURCE_FILE,
    IntelAx101BackportsWifi,
    _release_key,
)
from zeropoint_agent.nodes.hw.intel_wifi import IntelWifi
from zeropoint_agent.nodes.hw.inventory import PciInventory

ADDRESS = "0000:00:14.3"
OLD_KERNEL = "6.1.0-28-amd64"
NEW_KERNEL = "6.12.95+deb12-amd64"
BACKPORTS = {
    "linux-image-amd64": "6.12.95-1~bpo12+1",
    "firmware-iwlwifi": "20240709-2~bpo12+1",
}
STABLE = {"linux-image-amd64": "6.1.158-1", "firmware-iwlwifi": "20230210-5",
          "wireless-regdb": "2024.07.04-1~deb12u1"}
REGDB_FAILURE = ("platform regulatory.0: Direct firmware load for "
                 "regulatory.db failed with error -2")
FATAL = (
    f"iwlwifi {ADDRESS}: No config found for PCI dev 54f0/0244, "
    "rev=0x370, rfid=0x10a100",
    f"iwlwifi: probe of {ADDRESS} failed with error -22",
)


class Ax101Host(DriverHost):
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
            boot_dir=str(root / "boot"),
            grub_defaults_dir=str(root / "etc/default/grub.d"),
            package_locks=lambda: [],
            boot_writers=lambda: [],
        )
        (root / "etc").mkdir(parents=True)
        (root / "etc/os-release").write_text(
            "ID=debian\nVERSION_CODENAME=bookworm\n")
        (root / "boot/grub").mkdir(parents=True)
        (root / f"boot/vmlinuz-{OLD_KERNEL}").write_text("k")
        (root / f"boot/initrd.img-{OLD_KERNEL}").write_text("i")
        (root / "etc/default/grub.d").mkdir(parents=True)
        (root / "etc/default/grub").write_text("GRUB_DEFAULT=0\n")
        self.grub_dropins_skip = False
        self.generate_grub()
        self.device = root / "sys/bus/pci/devices" / ADDRESS
        self.device.mkdir(parents=True)
        # package -> (version, dpkg status)
        self.packages = {"linux-image-amd64": (STABLE["linux-image-amd64"],
                                               "installed")}
        # Converged regulatory database unless a test removes it.
        self.install_regdb()
        self.updated = False
        self.backports = dict(BACKPORTS)
        self.kernel_hooks = True
        self.interrupt_install = False
        self.initramfs_mode = "ok"
        self.commands = []
        self.running = OLD_KERNEL
        self.log_lines = []
        self.boot("boot-1", OLD_KERNEL, operational=False)

    def boot(self, boot_id, kernel, *, operational):
        (self.root / "boot_id").write_text(boot_id + "\n")
        self.running = kernel
        link = self.device / "driver"
        if link.is_symlink():
            link.unlink()
        net = self.device / "net"
        if net.exists():
            for child in net.iterdir():
                child.rmdir()
        if operational:
            target = self.root / "sys/bus/pci/drivers/iwlwifi"
            target.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target)
            (net / "wlp0s20f3").mkdir(parents=True)
            self.log_lines = [f"iwlwifi {ADDRESS}: loaded firmware version"]
        else:
            self.log_lines = list(FATAL)

    def kernel_release(self):
        return self.running

    def can_manage(self):
        return True

    def ran(self, *prefix):
        return [c for c in self.commands if c[:len(prefix)] == list(prefix)]

    def installs(self):
        return [c for c in self.commands if c[:1] == ["apt-get"]
                and "install" in c]

    def install_regdb(self):
        self.packages["wireless-regdb"] = (STABLE["wireless-regdb"],
                                           "installed")
        if self.regdb_ships_file:
            path = self.root / "lib/firmware/regulatory.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"db")

    def remove_regdb(self):
        self.packages.pop("wireless-regdb", None)
        (self.root / "lib/firmware/regulatory.db").unlink(missing_ok=True)

    regdb_ships_file = True

    # -- a Debian-shaped grub-mkconfig / grub-editenv ---------------------

    def grub_default(self):
        value = "0"
        files = [self.root / "etc/default/grub"]
        if not self.grub_dropins_skip:
            files += sorted((self.root / "etc/default/grub.d").glob("*.cfg"))
        for path in files:
            for line in path.read_text().splitlines():
                if line.startswith("GRUB_DEFAULT="):
                    value = line.split("=", 1)[1].strip('"')
        return "${saved_entry}" if value == "saved" else value

    def generate_grub(self):
        kernels = sorted(
            (p.name[len("vmlinuz-"):]
             for p in (self.root / "boot").glob("vmlinuz-*")),
            key=_release_key, reverse=True,
        )

        def entry(title, ident, kernel, indent=""):
            return (
                f"{indent}menuentry '{title}' --class debian --class gnu-linux"
                f" $menuentry_id_option '{ident}' {{\n"
                f"{indent}\tload_video\n"
                f"{indent}\tif [ x$grub_platform = xxen ]; then insmod xzio;"
                " fi\n"
                f"{indent}\techo\t'Loading Linux {kernel} ...'\n"
                f"{indent}\tlinux\t/boot/vmlinuz-{kernel} root=UUID=u ro\n"
                f"{indent}\tinitrd\t/boot/initrd.img-{kernel}\n"
                f"{indent}}}\n"
            )

        text = (
            "if [ -s $prefix/grubenv ]; then\n  load_env\nfi\n"
            'if [ "${next_entry}" ] ; then\n'
            '   set default="${next_entry}"\n   set next_entry=\n'
            "   save_env next_entry\nelse\n"
            f'   set default="{self.grub_default()}"\nfi\n'
            "function load_video {\n  insmod all_video\n}\n"
        )
        text += entry("Debian GNU/Linux", "gnulinux-simple-u", kernels[0])
        text += ("submenu 'Advanced options for Debian GNU/Linux' "
                 "$menuentry_id_option 'gnulinux-advanced-u' {\n")
        for kernel in kernels:
            text += entry(f"Debian GNU/Linux, with Linux {kernel}",
                          f"gnulinux-{kernel}-advanced-u", kernel, "\t")
            text += entry(
                f"Debian GNU/Linux, with Linux {kernel} (recovery mode)",
                f"gnulinux-{kernel}-recovery-u", kernel, "\t")
        text += "}\n### BEGIN /etc/grub.d/30_uefi-firmware ###\n"
        (self.root / "boot/grub/grub.cfg").write_text(text)

    def set_env(self, key, value=None):
        env = self.root / "boot/grub/grubenv"
        values = dict(line.split("=", 1) for line in (
            env.read_text().splitlines() if env.exists() else [])
            if "=" in line and not line.startswith("#"))
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
        env.write_text("# GRUB Environment Block\n" + "".join(
            f"{k}={v}\n" for k, v in values.items()))

    def _install_kernel(self):
        (self.root / f"boot/vmlinuz-{NEW_KERNEL}").write_text("k")
        if self.kernel_hooks:
            (self.root / f"boot/initrd.img-{NEW_KERNEL}").write_text("i")
            self.generate_grub()

    def fake_run(self, command, timeout=None, env=None):
        command = list(command)
        self.commands.append(command)
        verb = command[0]
        if verb == "dpkg-query":
            name = command[2][len("-f=${"):-1]
            package = command[-1]
            if package not in self.packages:
                return RunResult(1, "", "no packages found")
            version, status = self.packages[package]
            if name == "Version":
                return RunResult(0, version)
            if name == "db:Status-Status":
                return RunResult(0, status)
            if name == "Status":
                return RunResult(0, f"install ok {status}")
            if name == "Depends":
                ver = version.split("-")[0]
                abi = NEW_KERNEL if "bpo" in version else OLD_KERNEL
                assert ver
                return RunResult(0, f"linux-image-{abi} (= {version})")
            return RunResult(0, "")
        if verb == "apt-cache":
            package = command[-1]
            source = Path(self.apt_sources_dir) / SOURCE_FILE
            if "-t" in command and self.updated and source.exists():
                candidate = self.backports.get(package, STABLE[package])
            else:
                candidate = STABLE[package]
            return RunResult(0, f"{package}:\n  Candidate: {candidate}")
        if verb == "apt-get" and "update" in command:
            self.updated = True
            return RunResult(0)
        if verb == "apt-get" and "install" in command and \
                command[-1] == "wireless-regdb":
            # Stable suite, never -t backports.
            assert "-t" not in command, command
            self.install_regdb()
            return RunResult(0)
        if verb == "apt-get" and "install" in command:
            assert command[command.index("-t") + 1] == "bookworm-backports"
            assert env == {"DEBIAN_FRONTEND": "noninteractive"}
            wanted = command[command.index("--no-install-recommends") + 1:]
            for package in wanted:
                if package == "linux-image-amd64":
                    self._install_kernel()
                if self.interrupt_install:
                    self.packages[package] = (self.backports[package],
                                              "half-configured")
                    self.interrupt_install = False
                    return RunResult(100, "", "dpkg was interrupted")
                self.packages[package] = (self.backports[package], "installed")
            return RunResult(0)
        if verb == "dpkg" and command[1:] == ["--audit"]:
            return RunResult(0, "".join(
                f"{p} {status}\n" for p, (_, status) in self.packages.items()
                if status != "installed"))
        if verb == "dpkg" and command[1:] == ["--configure", "-a"]:
            self.packages = {
                p: (v, "installed") for p, (v, _) in self.packages.items()
            }
            return RunResult(0)
        if verb == "update-initramfs":
            initrd = self.root / f"boot/initrd.img-{command[-1]}"
            assert not Path(f"{initrd}.new").exists(), "stale partial"
            mode, self.initramfs_mode = self.initramfs_mode, "ok"
            timed_out = RunResult(124, "", "update-initramfs timed out after "
                                  "5s (process tree terminated)",
                                  timed_out=True)
            if mode == "timeout_partial":
                Path(f"{initrd}.new").write_text("partial")
                return timed_out
            initrd.write_text("i")
            return timed_out if mode == "timeout_complete" else RunResult(0)
        if verb == "update-grub":
            self.generate_grub()
            return RunResult(0)
        if verb == "grub-set-default":
            assert command[1] == f"--boot-directory={self.boot_dir}"
            self.set_env("saved_entry", command[-1])
            return RunResult(0)
        if verb == "grub-editenv":
            assert command[1:] == [str(self.root / "boot/grub/grubenv"),
                                   "unset", "next_entry"]
            self.set_env("next_entry")
            return RunResult(0)
        if verb == "journalctl":
            return RunResult(0, "\n".join(self.log_lines))
        return RunResult(127, "", f"unexpected command {command}")


class IntelAx101Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.host = Ax101Host(Path(self.tmp.name))
        patcher = patch.object(IntelAx101BackportsWifi, "host", self.host)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.node = IntelAx101BackportsWifi(
            stable_id=ADDRESS, vendor="0x8086", device="0x54f0",
            subsystem_device="0x0244", name="wifi",
        )

    def resolve(self):
        return self.node.resolve(None)

    def test_inventory_selects_ax101_only_for_its_subsystem(self):
        devices = {
            ADDRESS: {"vendor": "0x8086", "device": "0x54f0",
                      "class": "0x028000", "subsystem_vendor": "0x8086",
                      "subsystem_device": "0x0244"},
            "0000:01:00.0": {"vendor": "0x8086", "device": "0x54f0",
                             "class": "0x028000",
                             "subsystem_device": "0x4090"},
            "0000:02:00.0": {"vendor": "0x8086", "device": "0x51f0",
                             "class": "0x028000",
                             "subsystem_device": "0x0244"},
        }
        inventory = PciInventory()
        inventory.id = "hardware/pcis"
        with patch.object(inventory_module, "_pci_devices",
                          return_value=devices):
            produced = inventory.resolve(None).produced_nodes
        kinds = {n.config["stable_id"]: n.node_class.rsplit(".", 1)[-1]
                 for n in produced}
        self.assertEqual(kinds, {
            ADDRESS: "IntelAx101BackportsWifi",
            "0000:01:00.0": "IntelWifi",
            "0000:02:00.0": "IntelWifi",
        })
        ax101 = next(n for n in produced if n.config["stable_id"] == ADDRESS)
        self.assertEqual(ax101.config["subsystem_device"], "0x0244")
        self.assertEqual(self.host.commands, [])

    def test_installs_backports_kernel_then_reboots_then_succeeds(self):
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT)
        self.assertTrue(result.output.pending_reboot)
        self.assertEqual(result.output.target_kernel, NEW_KERNEL)
        source = (Path(self.host.apt_sources_dir) / SOURCE_FILE).read_text()
        self.assertIn("Suites: bookworm-backports", source)
        self.assertIn("Components: main non-free-firmware\n", source)
        # Its own source, independent of the generic firmware backports one.
        self.assertFalse(
            (Path(self.host.apt_sources_dir) / BACKPORTS_SOURCE_FILE).exists())
        [install] = self.host.installs()
        self.assertEqual(install[-2:], ["linux-image-amd64", "firmware-iwlwifi"])
        self.assertIn("bookworm-backports", install)
        self.assertEqual(self.host.packages["firmware-iwlwifi"][0],
                         BACKPORTS["firmware-iwlwifi"])

        # Same boot: no apt/initramfs/grub work, still pending.
        self.host.commands.clear()
        again = self.resolve()
        self.assertEqual(again.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.host.installs(), [])
        self.assertEqual(self.host.ran("apt-get", "update"), [])
        self.assertEqual(self.host.ran("update-grub"), [])

        self.host.boot("boot-2", NEW_KERNEL, operational=True)
        done = self.resolve()
        self.assertEqual(done.status, NodeStatus.SUCCESS, done.error)
        self.assertEqual(done.output.driver, "iwlwifi")
        self.assertEqual(done.output.interfaces, ["wlp0s20f3"])
        self.assertEqual(done.output.running_kernel, NEW_KERNEL)
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertEqual(self.host.installs(), [])

    def test_still_broken_after_reboot_is_error_without_reboot_loop(self):
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.host.boot("boot-2", NEW_KERNEL, operational=False)
        for _ in range(2):
            result = self.resolve()
            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertIn("after the reboot", result.error)
            self.assertIn("No config found", result.error)
        self.assertEqual(len(self.host.installs()), 1)

    def test_old_kernel_booted_after_reboot_is_error(self):
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.host.boot("boot-2", OLD_KERNEL, operational=False)
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn(f"running kernel {OLD_KERNEL}", result.error)

    def test_interrupted_install_is_finished_on_retry(self):
        self.host.interrupt_install = True
        first = self.resolve()
        self.assertEqual(first.status, NodeStatus.ERROR)
        self.assertIn("dpkg was interrupted", first.error)
        retry = self.resolve()
        self.assertEqual(retry.status, NodeStatus.PENDING_REBOOT, retry.error)
        self.assertEqual(len(self.host.ran("dpkg", "--configure", "-a")), 1)
        self.assertTrue(all(status == "installed"
                            for _, status in self.host.packages.values()))

    def test_boot_configuration_converged_when_hooks_did_not(self):
        self.host.kernel_hooks = False
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        self.assertEqual(self.host.ran("update-initramfs"),
                         [["update-initramfs", "-c", "-k", NEW_KERNEL]])
        self.assertEqual(len(self.host.ran("update-grub")), 1)

    def next_release(self):
        return self.host.next_boot().release

    def grub_commands(self):
        return [c for c in self.host.commands if c[0].startswith("grub")
                or c[0] == "update-grub"]

    def test_default_already_newest_kernel_needs_no_grub_changes(self):
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.next_release(), NEW_KERNEL)
        self.assertEqual(self.grub_commands(), [])
        self.assertFalse(
            (self.host.root / "etc/default/grub.d" / GRUB_DEFAULT_FILE)
            .exists())

    def test_pinned_old_default_is_overridden_before_reboot(self):
        (self.host.root / "etc/default/grub").write_text(
            'GRUB_DEFAULT="Advanced options for Debian GNU/Linux>'
            f'Debian GNU/Linux, with Linux {OLD_KERNEL}"\n')
        self.host.generate_grub()
        self.assertEqual(self.next_release(), OLD_KERNEL)
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        self.assertEqual(self.next_release(), NEW_KERNEL)
        dropin = self.host.root / "etc/default/grub.d" / GRUB_DEFAULT_FILE
        self.assertIn("GRUB_DEFAULT=0\n", dropin.read_text())
        self.assertEqual(len(self.host.ran("update-grub")), 1)
        # Same boot: converged, nothing rewritten.
        self.host.commands.clear()
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.grub_commands(), [])

    def test_saved_default_pinning_old_kernel_is_reset(self):
        (self.host.root / "etc/default/grub").write_text("GRUB_DEFAULT=saved\n")
        self.host.generate_grub()
        self.host.set_env(
            "saved_entry",
            f"gnulinux-advanced-u>gnulinux-{OLD_KERNEL}-advanced-u")
        self.assertEqual(self.next_release(), OLD_KERNEL)
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        self.assertEqual(self.host.ran("grub-set-default"), [[
            "grub-set-default", f"--boot-directory={self.host.boot_dir}", "0",
        ]])
        self.assertEqual(self.next_release(), NEW_KERNEL)
        self.assertFalse(
            (self.host.root / "etc/default/grub.d" / GRUB_DEFAULT_FILE)
            .exists())

    def test_one_shot_entry_for_old_kernel_is_cleared(self):
        self.host.set_env(
            "next_entry",
            f"gnulinux-advanced-u>gnulinux-{OLD_KERNEL}-recovery-u")
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)
        self.assertEqual(len(self.host.ran("grub-editenv")), 1)
        self.assertEqual(self.grub_commands(), self.host.ran("grub-editenv"))
        self.assertEqual(self.next_release(), NEW_KERNEL)

    def test_unconvergeable_default_is_error_not_reboot(self):
        (self.host.root / "etc/default/grub").write_text("GRUB_DEFAULT=1>2\n")
        self.host.grub_dropins_skip = True  # e.g. overridden elsewhere
        self.host.generate_grub()
        for _ in range(2):
            result = self.resolve()
            self.assertEqual(result.status, NodeStatus.ERROR)
            self.assertIn("did not converge", result.error)
            self.assertIn(OLD_KERNEL, result.error)
            self.assertFalse(result.output.pending_reboot)
        self.assertNotIn("pending_boot", self.host.read_state(self.node.key))
        self.assertEqual(len(self.host.installs()), 1)

    def test_grub_parser_resolves_paths_like_grub(self):
        grub = self.host.root / "boot/grub"
        self.host._install_kernel()
        cfg, env = str(grub / "grub.cfg"), str(grub / "grubenv")
        self.assertEqual(next_boot(cfg, env).release, NEW_KERNEL)
        for selector, release in (
            ("1>2", OLD_KERNEL),
            ("gnulinux-advanced-u>gnulinux-"f"{OLD_KERNEL}-advanced-u",
             OLD_KERNEL),
            ("Advanced options for Debian GNU/Linux>Debian GNU/Linux, "
             f"with Linux {NEW_KERNEL}", NEW_KERNEL),
            ("7", NEW_KERNEL),  # no such entry: GRUB falls back to 0
        ):
            (self.host.root / "etc/default/grub").write_text(
                f'GRUB_DEFAULT="{selector}"\n')
            self.host.generate_grub()
            self.assertEqual(next_boot(cfg, env).release, release, selector)
        self.assertEqual(next_boot(str(grub / "missing.cfg"), env), None)

    def test_initramfs_timeout_after_completion_continues(self):
        self.host.kernel_hooks = False
        self.host.initramfs_mode = "timeout_complete"
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.PENDING_REBOOT, result.error)

    def test_initramfs_timeout_mid_write_is_retry_safe(self):
        self.host.kernel_hooks = False
        self.host.initramfs_mode = "timeout_partial"
        failed = self.resolve()
        self.assertEqual(failed.status, NodeStatus.ERROR)
        self.assertIn(f"update-initramfs -c -k {NEW_KERNEL} timed out",
                      failed.error)
        self.assertIn("retrying is safe", failed.error)
        self.assertFalse(failed.output.pending_reboot)
        self.assertEqual(self.host.read_state(self.node.key)["phase"],
                         "boot_config")
        retry = self.resolve()
        self.assertEqual(retry.status, NodeStatus.PENDING_REBOOT, retry.error)
        self.assertEqual(len(self.host.installs()), 1)
        self.assertFalse(list((self.host.root / "boot").glob("*.new")))

    # -- wireless regulatory database ----------------------------------

    def regdb_installs(self):
        return [c for c in self.host.installs() if c[-1] == "wireless-regdb"]

    def converged_on_new_kernel(self):
        self.host.updated = True
        self.host.packages.update(
            {p: (v, "installed") for p, v in BACKPORTS.items()})
        self.host._install_kernel()
        self.host.boot("boot-1", NEW_KERNEL, operational=True)

    def test_missing_regdb_after_kernel_reboot_installs_and_reboots_once(self):
        """Physical finding: 6.12 + iwlwifi + wlo1, but wireless-regdb was
        absent and cfg80211 logged the regulatory.db load failure."""
        self.converged_on_new_kernel()
        self.host.remove_regdb()
        self.host.log_lines.append(REGDB_FAILURE)
        self.host.commands.clear()

        pending = self.resolve()
        self.assertEqual(pending.status, NodeStatus.PENDING_REBOOT,
                         pending.error)
        self.assertEqual(len(self.regdb_installs()), 1)
        self.assertNotIn("-t", self.regdb_installs()[0])
        self.assertIn("wireless-regdb", pending.output.packages)
        self.assertEqual(pending.output.firmware_failures, ["regulatory.db"])
        # Same boot: no reinstall, still pending; no kernel/GRUB work.
        self.host.commands.clear()
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.assertEqual(self.host.installs(), [])
        self.assertEqual(self.grub_commands(), [])

        self.host.boot("boot-2", NEW_KERNEL, operational=True)
        done = self.resolve()
        self.assertEqual(done.status, NodeStatus.SUCCESS, done.error)
        self.assertEqual(done.output.firmware_failures, [])
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)

    def test_regdb_failure_persisting_after_its_reboot_is_error(self):
        self.converged_on_new_kernel()
        self.host.remove_regdb()
        self.host.log_lines.append(REGDB_FAILURE)
        self.assertEqual(self.resolve().status, NodeStatus.PENDING_REBOOT)
        self.host.boot("boot-2", NEW_KERNEL, operational=True)
        self.host.log_lines.append(REGDB_FAILURE)
        for _ in range(2):
            failed = self.resolve()
            self.assertEqual(failed.status, NodeStatus.ERROR)
            self.assertIn("after the reboot", failed.error)
            self.assertIn("regulatory.db failed to load", failed.error)
        self.assertEqual(len(self.regdb_installs()), 1)

    def test_regdb_package_without_its_file_is_error_not_reboot(self):
        self.converged_on_new_kernel()
        self.host.remove_regdb()
        self.host.regdb_ships_file = False
        for _ in range(2):
            failed = self.resolve()
            self.assertEqual(failed.status, NodeStatus.ERROR)
            self.assertIn("regulatory.db is absent", failed.error)
            self.assertFalse(failed.output.pending_reboot)

    def test_converged_regdb_needs_no_package_work(self):
        self.converged_on_new_kernel()
        self.host.commands.clear()
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(self.host.installs(), [])
        self.assertIn("wireless-regdb", result.output.packages)

    def test_non_backports_candidate_is_error(self):
        self.host.backports = dict(STABLE)
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("not a bookworm-backports build", result.error)
        self.assertEqual(self.host.installs(), [])

    def test_already_converged_host_succeeds_without_changes(self):
        self.host.updated = True
        self.host.packages = {p: (v, "installed") for p, v in BACKPORTS.items()}
        self.host.install_regdb()
        self.host._install_kernel()
        self.host.boot("boot-1", NEW_KERNEL, operational=True)
        self.host.commands.clear()
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertEqual(self.host.installs(), [])
        self.assertEqual(self.grub_commands(), [])

    def test_remove_keeps_shared_kernel_and_firmware(self):
        self.resolve()
        self.host.commands.clear()
        self.assertEqual(self.node.remove(None).status, NodeStatus.SUCCESS)
        self.assertEqual(self.host.commands, [])
        self.assertIn("linux-image-amd64", self.host.packages)

    def test_generic_intel_wifi_does_not_claim_ax101_first(self):
        detected = {"vendor": "0x8086", "device": "0x54f0",
                    "class": "0x028000", "subsystem_device": "0x0244"}
        kinds = PciInventory.device_kinds
        self.assertLess(kinds.index(IntelAx101BackportsWifi),
                        kinds.index(IntelWifi))
        self.assertFalse(IntelAx101BackportsWifi.matches(ADDRESS, {
            **detected, "device": "0x51f0"}))


if __name__ == "__main__":
    unittest.main()
