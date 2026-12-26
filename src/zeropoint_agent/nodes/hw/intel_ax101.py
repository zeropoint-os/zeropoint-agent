"""IntelAx101BackportsWifi — Intel Wi-Fi 6 AX101 on a Debian backports kernel.

The AX101 (PCI 8086:54f0, subsystem 0244) is unsupported by Debian
bookworm's 6.1 kernel: ``iwlwifi`` logs "No config found for PCI dev
54f0/0244" and the probe fails with -22, so no firmware package can make it
work. Discovery selects this kind for exactly that device, ahead of the
generic :class:`~zeropoint_agent.nodes.hw.intel_wifi.IntelWifi`; every other
Intel Wi-Fi adapter keeps the generic kind.

This node owns the implementation that does support it:

* a Zeropoint-owned ``<codename>-backports`` apt source with only ``main``
  (kernel) and ``non-free-firmware`` (firmware);
* the backports ``linux-image-amd64`` metapackage (tracks the current
  backports kernel ABI) and backports ``firmware-iwlwifi``, both installed
  with ``-t <codename>-backports`` and verified to be backports builds;
* the stable-suite ``wireless-regdb`` (``regulatory.db``), which cfg80211
  loads at boot; installing it this boot earns one reboot, and a persisting
  ``regulatory.db`` load failure after that reboot is an error;
* the boot configuration for that kernel: its ``vmlinuz``/``initrd.img`` in
  ``/boot``, a GRUB entry for it, and GRUB's *default* selection resolving
  to it. The next boot is read from the generated ``grub.cfg`` and
  ``grubenv`` exactly as GRUB resolves it. When it would boot another
  kernel the node converges it: a pending one-shot ``grub-reboot`` entry is
  cleared, ``GRUB_DEFAULT=saved`` gets ``grub-set-default 0``, and any other
  pinned default is overridden by the node-owned
  ``/etc/default/grub.d/99-zeropoint-intel-ax101.cfg`` (``GRUB_DEFAULT=0``,
  Debian's newest-kernel entry) followed by ``update-grub``. If the default
  still is not the intended kernel the node reports an ERROR instead of
  rebooting into the old one.

Intent is recorded before every apt/initramfs/bootloader operation, so an
interrupted Resolve first finishes pending dpkg configuration and then
re-converges idempotently. The node returns PENDING_REBOOT only once the
packages and boot configuration have converged. After that reboot, success
requires the intended (or newer) kernel running, ``iwlwifi`` bound, no
AX101 "No config found"/probe failure in this boot's log and a network
interface on the device. Failure to get there after the reboot is an ERROR,
never another reboot.

Removal stops managing the device; the kernel, firmware and boot
configuration are shared host state and stay in place.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional, Tuple

from zeropoint_agent.inode import INode, NodeResult, friendly_name
from zeropoint_agent.nodes.hw._firmware import (
    DriverHost,
    FirmwareDeviceResult,
    FirmwareError,
    command_failure,
    failed_firmware,
)
from zeropoint_agent.nodes.hw._grub import GrubBoot
from zeropoint_agent.nodes.hw._wifi import (
    REGDB_FIRMWARE,
    REGDB_PACKAGE,
    regdb_failures,
)
from zeropoint_agent.nodes.hw._host_ops import (
    DEFAULT_OPERATION_TIMEOUT,
    HostOperationError,
)

logger = logging.getLogger(__name__)

SOURCE_FILE = "zeropoint-intel-ax101-backports.sources"
GRUB_DEFAULT_FILE = "99-zeropoint-intel-ax101.cfg"


def _release_key(release: str) -> Tuple[int, ...]:
    """Numeric prefix of a kernel release (``6.12.95+deb12-amd64``)."""
    match = re.match(r"(\d+(?:\.\d+)*)", release)
    return tuple(int(part) for part in match.group(1).split(".")) \
        if match else ()


def _boots(boot: Optional[GrubBoot], target: str) -> bool:
    """Whether the next boot runs ``target`` (or a newer same-flavour one)."""
    release = boot.release if boot else ""
    if not release or not target:
        return False
    if release == target:
        return True
    return (release.rsplit("-", 1)[-1] == target.rsplit("-", 1)[-1]
            and _release_key(release) > _release_key(target))


def _describe(boot: Optional[GrubBoot]) -> str:
    if boot is None:
        return "no GRUB configuration"
    entry = boot.entry
    return (f"default {boot.selector!r}"
            + (" (one-shot)" if boot.one_shot else "")
            + (" (saved)" if boot.saved else "")
            + f" boots {entry.title!r} ({entry.release or 'no kernel'})"
            if entry else f"default {boot.selector!r} matches no entry")


def _without_pending(state: dict) -> dict:
    """New package/boot work earns one new reboot."""
    return {k: v for k, v in state.items() if k != "pending_boot"}


@dataclass
class Ax101WifiResult(FirmwareDeviceResult):
    running_kernel: str = ""
    target_kernel: str = ""
    interfaces: List[str] = field(default_factory=list)


@dataclass
@friendly_name("name")
class IntelAx101BackportsWifi(INode[None, Ax101WifiResult]):
    stable_id: str
    vendor: str = ""
    device: str = ""
    subsystem_device: str = ""
    name: str = ""
    # Overall seconds for package, initramfs and GRUB work in one Resolve,
    # including waiting for apt/dpkg or boot tools held by others (apt
    # daily timers, earlier runs); -1 waits indefinitely.
    operation_timeout: float = DEFAULT_OPERATION_TIMEOUT

    VENDOR: ClassVar[str] = "0x8086"
    DEVICE: ClassVar[str] = "0x54f0"
    SUBSYSTEM_DEVICE: ClassVar[str] = "0x0244"
    KERNEL_PACKAGE: ClassVar[str] = "linux-image-amd64"
    FIRMWARE_PACKAGE: ClassVar[str] = "firmware-iwlwifi"
    COMPONENTS: ClassVar[tuple] = ("main", "non-free-firmware")
    DRIVER: ClassVar[str] = "iwlwifi"
    FATAL: ClassVar[tuple] = (
        r"No config found for PCI dev", r"probe of \S+ failed with error",
    )
    refresh_on_resolve: ClassVar[bool] = True
    host: ClassVar[DriverHost] = DriverHost()

    @classmethod
    def matches(cls, stable_id: str, detected: Dict[str, Any]) -> bool:
        return (
            detected.get("vendor") == cls.VENDOR
            and detected.get("device") == cls.DEVICE
            and detected.get("subsystem_device") == cls.SUBSYSTEM_DEVICE
        )

    @classmethod
    def from_detected(cls, stable_id: str, detected: Dict[str, Any],
                      name: str) -> "IntelAx101BackportsWifi":
        return cls(
            stable_id=stable_id, vendor=detected.get("vendor", ""),
            device=detected.get("device", ""),
            subsystem_device=detected.get("subsystem_device", ""), name=name,
        )

    @property
    def packages(self) -> Tuple[str, str]:
        return (self.KERNEL_PACKAGE, self.FIRMWARE_PACKAGE)

    @property
    def key(self) -> str:
        return f"IntelAx101BackportsWifi:{self.stable_id}"

    # -- resolve -------------------------------------------------------------

    def resolve(self, input: None) -> NodeResult[Ax101WifiResult]:
        host = self.host
        device = host.sys_path("bus/pci/devices", self.stable_id)
        result = Ax101WifiResult(
            stable_id=self.stable_id, name=self.name,
            running_kernel=host.kernel_release(),
        )
        if not device.exists():
            return NodeResult.failed(
                f"Intel AX101 not found: {self.stable_id}", result,
            )
        try:
            # One budget for packages, initramfs and GRUB.
            with host.operation(self.operation_timeout):
                error = self._converge_packages(result)
                if error is None:
                    error = self._converge_boot(result)
        except (FirmwareError, HostOperationError, OSError) as failure:
            error = str(failure)
        if error is not None:
            return NodeResult.failed(error, result)
        return self._verify(device, result)

    def remove(self, input: None) -> NodeResult[Ax101WifiResult]:
        # The kernel and firmware are shared host state: removing the node
        # only stops managing them.
        self.host.clear_state(self.key)
        return NodeResult.success()

    # -- packages ------------------------------------------------------------

    def _release(self) -> str:
        distro, codename = self.host.distribution()
        if distro != "debian" or not codename:
            raise FirmwareError(
                f"the AX101 backports kernel is only managed on Debian "
                f"(found {distro or 'unknown'} {codename})"
            )
        return f"{codename}-backports"

    def _backports_converged(self, release: str) -> Dict[str, str]:
        """Packages whose installed version is not the backports candidate."""
        stale = {}
        for package in self.packages:
            candidate = self.host.candidate(package, release)
            installed = self.host.package_field(
                package, "db:Status-Status") == "installed"
            if not installed or not candidate or self.host.package_field(
                    package, "Version") != candidate:
                stale[package] = candidate
        return stale

    def _converge_packages(self, result: Ax101WifiResult) -> Optional[str]:
        host = self.host
        release = self._release()
        host.write_backports_source(
            SOURCE_FILE, self.COMPONENTS,
            "backports kernel and firmware for Intel AX101",
        )
        stale = self._backports_converged(release)
        if any("~bpo" not in candidate for candidate in stale.values()):
            # Fresh source (or stale lists): apt has not seen backports yet.
            update = host.apt_update()
            if not update.ok:
                return (f"apt-get update failed (exit {update.returncode}): "
                        f"{update.stderr}")
            stale = self._backports_converged(release)
        unavailable = [p for p, candidate in stale.items() if not candidate]
        if unavailable:
            return (f"{', '.join(unavailable)} unavailable from {release}")
        not_backports = [
            f"{p} {c}" for p, c in stale.items() if "~bpo" not in c
        ]
        if not_backports:
            return (f"apt candidate is not a {release} build: "
                    f"{', '.join(not_backports)}")
        if stale:
            if not host.can_manage():
                return ("installing the AX101 backports kernel requires the "
                        "agent to run as root")
            # An interrupted earlier install is finished (dpkg --configure
            # -a) by the package seam before apt runs again.
            state = host.read_state(self.key)
            host.write_state(self.key, {
                **_without_pending(state), "phase": "installing",
            })
            logger.info("installing %s from %s for %s",
                        ", ".join(stale), release, self.key)
            install = host.apt_install(list(stale), release=release)
            if not install.ok:
                return (f"installing {', '.join(stale)} from {release} failed "
                        f"(exit {install.returncode}): {install.stderr}")
            still = self._backports_converged(release)
            if still:
                return (f"{', '.join(still)} not at the {release} version "
                        "after apt")
        error = self._converge_regdb()
        if error is not None:
            return error
        result.packages = [*self.packages, REGDB_PACKAGE]
        return None

    def _converge_regdb(self) -> Optional[str]:
        """The stable-suite regulatory database every Wi-Fi kind needs.

        Not a backports package: it is installed without ``-t``.
        """
        host = self.host
        if not host.installed(REGDB_PACKAGE):
            if not host.can_manage():
                return (f"{REGDB_PACKAGE} missing; installing it requires "
                        "the agent to run as root")
            if not host.has_candidate(REGDB_PACKAGE):
                return f"{REGDB_PACKAGE} unavailable from apt"
            # Recorded first: it is loaded at the next boot, which this
            # phase earns (and an interrupted install is finished on retry).
            state = host.read_state(self.key)
            host.write_state(self.key, {
                **_without_pending(state), "phase": "installing",
            })
            logger.info("installing %s for %s", REGDB_PACKAGE, self.key)
            install = host.apt_install([REGDB_PACKAGE])
            if not install.ok:
                return (f"installing {REGDB_PACKAGE} failed "
                        f"(exit {install.returncode}): {install.stderr}")
            if not host.installed(REGDB_PACKAGE):
                return f"{REGDB_PACKAGE} not installed after apt"
        absent = [n for n in REGDB_FIRMWARE if not host.firmware_present(n)]
        if absent:
            return (f"{', '.join(absent)} is absent although {REGDB_PACKAGE} "
                    "is installed; reinstall it")
        return None

    # -- boot configuration -------------------------------------------------

    def _target_kernel(self) -> str:
        depends = self.host.package_field(self.KERNEL_PACKAGE, "Depends")
        match = re.search(r"linux-image-(\d\S*?)(?:\s|,|$)", depends)
        return match.group(1) if match else ""

    def _boot_converged(self, target: str) -> Tuple[bool, bool]:
        boot = Path(self.host.boot_dir)
        initrd = (boot / f"initrd.img-{target}").exists()
        try:
            grub = (boot / "grub/grub.cfg").read_text(encoding="utf-8")
        except OSError:
            grub = ""
        return initrd, f"vmlinuz-{target}" in grub

    def _converge_boot(self, result: Ax101WifiResult) -> Optional[str]:
        host = self.host
        target = self._target_kernel()
        result.target_kernel = target
        if not target:
            return (f"cannot determine the kernel {self.KERNEL_PACKAGE} "
                    "depends on")
        if not (Path(host.boot_dir) / f"vmlinuz-{target}").exists():
            return f"kernel image {host.boot_dir}/vmlinuz-{target} missing"
        initrd, listed = self._boot_converged(target)
        if initrd and listed and _boots(host.next_boot(), target):
            return None
        if not host.can_manage():
            return ("configuring the AX101 kernel's boot requires the agent "
                    "to run as root")
        state = host.read_state(self.key)
        host.write_state(self.key, {
            **_without_pending(state), "phase": "boot_config",
        })
        if not initrd:
            created = host.create_initramfs(target)
            if not created.ok:
                return command_failure(
                    created, f"update-initramfs -c -k {target}")
        if not listed:
            updated = host.update_grub()
            if not updated.ok:
                return command_failure(updated, "update-grub")
        error = self._converge_default(target)
        if error is not None:
            return error
        initrd, listed = self._boot_converged(target)
        boot = host.next_boot()
        if not (initrd and listed and _boots(boot, target)):
            return (f"boot configuration for {target} did not converge "
                    f"(initrd={initrd}, grub entry={listed}, "
                    f"{_describe(boot)})")
        return None

    def _converge_default(self, target: str) -> Optional[str]:
        """Make GRUB's next boot the target kernel without guessing."""
        host = self.host
        boot = host.next_boot()
        if _boots(boot, target):
            return None
        if boot is None:
            return (f"cannot verify that GRUB boots {target}: no "
                    f"{host.boot_dir}/grub/grub.cfg")
        if boot.one_shot:
            logger.info("clearing one-shot GRUB entry %r for %s",
                        boot.selector, self.key)
            cleared = host.grub_clear_next_entry()
            if not cleared.ok:
                return command_failure(
                    cleared, "grub-editenv unset next_entry")
            boot = host.next_boot()
            if _boots(boot, target):
                return None
        if boot.saved:
            logger.info("GRUB_DEFAULT=saved pins %r; saving entry 0 (%s) "
                        "for %s", boot.selector, target, self.key)
            saved = host.grub_set_default("0")
            if not saved.ok:
                return command_failure(saved, "grub-set-default 0")
            return None
        logger.info("GRUB default %r does not boot %s; writing %s for %s",
                    boot.selector, target, GRUB_DEFAULT_FILE, self.key)
        host.write_grub_default(
            GRUB_DEFAULT_FILE, "0",
            "boot the newest kernel, which supports the Intel AX101",
        )
        updated = host.update_grub()
        if not updated.ok:
            return command_failure(updated, "update-grub")
        return None

    # -- live verification --------------------------------------------------

    def _verify(self, device: Path,
                result: Ax101WifiResult) -> NodeResult[Ax101WifiResult]:
        host = self.host
        boot = host.boot_id()
        state = host.read_state(self.key)
        result.driver = host.bound_driver(device)
        try:
            result.interfaces = sorted(
                path.name for path in (device / "net").iterdir()
            )
        except OSError:
            result.interfaces = []
        log = host.kernel_log() or []
        fatal = [
            line for line in log if self.stable_id in line
            and any(re.search(p, line) for p in self.FATAL)
        ]
        running_ok = _release_key(result.running_kernel) >= \
            _release_key(result.target_kernel) > ()
        problems = []
        if not running_ok:
            problems.append(
                f"running kernel {result.running_kernel}, needs "
                f"{result.target_kernel} or newer"
            )
        if result.driver != self.DRIVER:
            problems.append(
                f"{self.DRIVER} not bound (driver: {result.driver or 'none'})"
            )
        problems.extend(f"kernel: {line}" for line in fatal)
        if not result.interfaces:
            problems.append("no network interface")
        regdb = regdb_failures(log, failed_firmware)
        result.firmware_failures = regdb
        problems.extend(f"firmware {name} failed to load" for name in regdb)
        if not problems:
            result.firmware_ok = True
            host.write_state(self.key, {"phase": "converged"})
            return NodeResult.success(result)

        result.firmware_ok = False
        pending = state.get("pending_boot")
        if pending and pending != boot:
            # Already rebooted for this: report, never reboot again.
            host.write_state(self.key, {**state, "phase": "failed"})
            return NodeResult.failed(
                "Intel AX101 still not operational after the reboot "
                "scheduled for it: " + "; ".join(problems), result,
            )
        if pending == boot or state.get("phase") in (
                "installing", "boot_config") or not running_ok or (
                regdb and not fatal):
            # Packages/boot config changed this boot, the kernel that
            # supports the device is installed but not yet running, or the
            # regulatory database (now on disk) is read only at boot.
            host.write_state(self.key, {
                **state, "phase": "pending_reboot", "pending_boot": boot,
            })
            result.pending_reboot = True
            return NodeResult.pending_reboot(result)
        return NodeResult.failed(
            "Intel AX101 not operational on the intended kernel: "
            + "; ".join(problems), result,
        )
