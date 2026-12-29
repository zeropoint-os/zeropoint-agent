"""Neutral, node-facing utilities for driver firmware convergence.

Each concrete hardware kind (``IntelGpu``, ``IntelWifi``, ``IntelBluetooth``,
``Rtl8168Nic``, ``Rtl8761bBluetooth``, ...) owns its own packages, driver,
log subject and convergence; this module only provides the host seam and a
shared convergence procedure parameterized by the calling node. Nothing here
recognizes vendors or device types, and the Resolve engine knows nothing of
packages or reboots.

Convergence (:func:`converge`) for one device:

1. Install the node's firmware packages if missing (enabling the Debian
   ``non-free-firmware`` component through a Zeropoint-owned apt source when
   no candidate exists), then refresh the initramfs when the driver loads
   from it.
2. Read this boot's kernel log for the device: firmware the driver failed
   to load, whether it reports firmware loaded, and the node's own fatal
   patterns (a wedged GPU, a probe the driver rejected).
3. Firmware the driver requested that no installed package provides: if the
   node explicitly allows it, install that package from
   ``<codename>-backports`` (``non-free-firmware`` only, through a separate
   Zeropoint-owned source; nothing else is taken from backports). Otherwise,
   or if backports lacks it too, the device is unsupported: ERROR.
4. Converged only when there is no outstanding firmware failure, no fatal
   log line, and the node's expected driver is bound to the device. The
   absence of parsed errors alone never counts as convergence.
5. Not converged but a reboot can help (failures the installed files now
   satisfy, or packages installed this boot): record the boot and return
   PENDING_REBOOT (once per boot; repeats are no-ops). After that reboot the
   node verifies again; anything still unconverged is an ERROR rather than
   another reboot. Not converged with nothing a reboot could change: ERROR
   naming the evidence.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from zeropoint_agent.nodes.hw._grub import GrubBoot, next_boot
from zeropoint_agent.nodes._process import run_bounded
from zeropoint_agent.nodes.hw._host_ops import (
    DEFAULT_OPERATION_TIMEOUT,
    HostOperationError,
    HostOperations,
    boot_writer_processes,
    lock_holders,
)

logger = logging.getLogger(__name__)

FIRMWARE_COMPONENT = "non-free-firmware"
SOURCE_FILE = "zeropoint-non-free-firmware.sources"
BACKPORTS_SOURCE_FILE = "zeropoint-backports-firmware.sources"
DEBIAN_KEYRING = "/usr/share/keyrings/debian-archive-keyring.gpg"

_TIMESTAMP = re.compile(r"^\[\s*\d+\.\d+\]\s*")
# How drivers report firmware they could not load (request_firmware, i915
# DMC/GuC/HuC, r8169, btintel, btrtl).
_FAILED = tuple(re.compile(pattern) for pattern in (
    r"Direct firmware load for ([\w./+-]+) failed",
    r"firmware file ([\w./+-]+) not found",
    r"Failed to load (?:[\w-]+ )*?firmware(?: file)? ([\w./+-]+\.\w+)",
    r"Unable to load firmware ([\w./+-]+)",
    r"firmware ([\w./+-]+\.\w+): fetch failed",
))


@dataclass
class RunResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    # The command outlived its timeout; its whole process tree was killed.
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _run(command: Sequence[str], timeout: Optional[float] = None,
         env: Optional[dict] = None) -> RunResult:
    """Run in its own process group; a timeout kills the whole tree."""
    result = run_bounded(command, timeout, env)
    return RunResult(result.returncode, result.stdout, result.stderr,
                     timed_out=result.timed_out)


def command_failure(result: RunResult, operation: str) -> str:
    """Actionable message for a failed (or unconverged timed-out) command."""
    if result.timed_out:
        return (f"{operation} timed out and its result is not in place "
                f"({result.stderr}); its process tree was terminated, the "
                "intent is recorded and retrying is safe")
    return f"{operation} failed (exit {result.returncode}): {result.stderr}"


class DriverHost:
    """Every host interaction firmware convergence needs, behind one seam.

    Tests subclass or replace attributes to use temporary directories and
    fake ``apt``/``journalctl``.
    """

    def __init__(
        self,
        *,
        run: Callable[..., RunResult] = _run,
        sys_root: str = "/sys",
        firmware_dirs: Sequence[str] = ("/lib/firmware", "/usr/lib/firmware"),
        apt_sources_dir: str = "/etc/apt/sources.list.d",
        os_release: str = "/etc/os-release",
        boot_id_path: str = "/proc/sys/kernel/random/boot_id",
        state_dir: Optional[str] = None,
        boot_dir: str = "/boot",
        grub_defaults_dir: str = "/etc/default/grub.d",
        package_locks: Callable[[], List[str]] = lock_holders,
        boot_writers: Callable[[], List[str]] = boot_writer_processes,
        host_lock_path: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
    ):
        self.run = run
        self.sys_root = sys_root
        self.firmware_dirs = tuple(firmware_dirs)
        self.apt_sources_dir = apt_sources_dir
        self.os_release = os_release
        self.boot_id_path = boot_id_path
        self.boot_dir = boot_dir
        self.grub_defaults_dir = grub_defaults_dir
        self.state_dir = state_dir or str(
            Path(os.environ.get("ZEROPOINT_ROOT_PATH", "/var/lib/zeropoint"))
            / "drivers"
        )
        self.wall_clock = wall_clock
        # One lock for every node/thread/process writing packages or boot
        # artifacts on this host.
        self.host_ops = HostOperations(
            lambda *args, **kwargs: self.run(*args, **kwargs),
            locks=package_locks, boot_writers=boot_writers,
            lock_path=host_lock_path or os.path.join(
                os.path.dirname(self.state_dir.rstrip("/")),
                "host-operations.lock"),
            clock=clock, sleep=sleep,
        )

    # -- devices -------------------------------------------------------------

    def sys_path(self, *parts: str) -> Path:
        return Path(self.sys_root, *parts)

    def bound_driver(self, device: Path) -> str:
        try:
            return (device / "driver").resolve(strict=True).name
        except OSError:
            return ""

    def boot_id(self) -> str:
        try:
            return Path(self.boot_id_path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    # -- kernel log ----------------------------------------------------------

    def kernel_log(self) -> Optional[List[str]]:
        """This boot's kernel messages, or ``None`` when unreadable."""
        for command in (
            ["journalctl", "-k", "-b", "0", "-o", "cat", "--no-pager"],
            ["dmesg"],
        ):
            result = self.run(command, timeout=60)
            if result.ok:
                return [
                    _TIMESTAMP.sub("", line)
                    for line in result.stdout.splitlines()
                ]
        return None

    def kernel_release(self) -> str:
        return os.uname().release

    # -- firmware files ------------------------------------------------------

    def firmware_present(self, name: str) -> bool:
        return any(
            os.path.exists(os.path.join(directory, name + suffix))
            for directory in self.firmware_dirs
            for suffix in ("", ".zst", ".xz")
        )

    # -- packages ------------------------------------------------------------

    def can_manage(self) -> bool:
        """Package and initramfs changes need root."""
        return os.geteuid() == 0

    def package_field(self, package: str, name: str) -> str:
        """An installed package's dpkg field (``Version``, ``Depends``)."""
        result = self.host_ops.read(
            ["dpkg-query", "-W", f"-f=${{{name}}}", package],
            f"dpkg-query {package}",
        )
        return result.stdout.strip() if result.ok else ""

    def candidate(self, package: str, release: Optional[str] = None) -> str:
        """apt's install candidate, with ``release`` as the target release."""
        target = ["-t", release] if release else []
        result = self.host_ops.read(
            ["apt-cache", *target, "policy", package],
            f"apt-cache policy {package}",
        )
        match = re.search(r"Candidate:\s*(\S+)", result.stdout)
        if not result.ok or not match or match.group(1) == "(none)":
            return ""
        return match.group(1)

    def operation(self, timeout: float = DEFAULT_OPERATION_TIMEOUT):
        """One budget (seconds, ``-1``: none) for host work inside.

        Covers package and boot-artifact commands and waiting for apt/dpkg
        or boot tools held by others.
        """
        return self.host_ops.operation(timeout)

    # -- boot artifacts ------------------------------------------------------

    def _partials(self) -> List[Path]:
        boot = Path(self.boot_dir)
        return sorted(boot.glob("initrd.img-*.new")) + [
            p for p in (boot / "grub/grub.cfg.new", boot / "grub/grubenv.new")
            if p.exists()
        ]

    def _fresh(self, path: Path, since: float) -> bool:
        try:
            # 1s slack for coarse filesystem timestamps.
            return path.stat().st_mtime >= since - 1
        except OSError:
            return False

    def _boot_run(self, command: Sequence[str], operation: str,
                  converged: Callable[[float], bool]) -> RunResult:
        """Run a boot-artifact writer as the host's only writer.

        Leftover ``.new`` files from an interrupted writer are removed first
        (safe: the host lock is held and no external writer is running).
        If the command times out, its process tree is killed and the
        authoritative postcondition decides: converged is success.
        """
        with self.host_ops.exclusive(operation):
            for partial in self._partials():
                logger.warning("removing partial boot artifact %s left by an "
                               "interrupted writer", partial)
                partial.unlink(missing_ok=True)
            started = self.wall_clock()
            result = self.host_ops.execute(
                command, operation, raise_timeout=False,
            )
            if result.timed_out and converged(started):
                logger.warning("%s timed out but its result is complete; "
                               "continuing", operation)
                return RunResult(0, result.stdout, result.stderr,
                                 timed_out=True)
            return result

    def _initrds_current(self, since: float,
                         releases: Optional[Sequence[str]] = None) -> bool:
        boot = Path(self.boot_dir)
        if releases is None:
            releases = [p.name[len("initrd.img-"):]
                        for p in boot.glob("initrd.img-*")
                        if not p.name.endswith((".new", ".bak"))
                        and (boot / f"vmlinuz-{p.name[11:]}").exists()]
        return bool(releases) and not self._partials() and all(
            self._fresh(boot / f"initrd.img-{r}", since) for r in releases)

    def update_grub(self) -> RunResult:
        cfg = Path(self.boot_dir, "grub", "grub.cfg")
        return self._boot_run(
            ["update-grub"], "update-grub",
            lambda since: not self._partials() and self._fresh(cfg, since),
        )

    def next_boot(self) -> Optional[GrubBoot]:
        """The GRUB entry the next boot will run (``None`` without GRUB)."""
        grub = os.path.join(self.boot_dir, "grub")
        return next_boot(os.path.join(grub, "grub.cfg"),
                         os.path.join(grub, "grubenv"))

    def _grubenv_written(self, since: float) -> bool:
        return self._fresh(Path(self.boot_dir, "grub", "grubenv"), since)

    def grub_set_default(self, entry: str) -> RunResult:
        """Persist ``saved_entry`` (honoured when ``GRUB_DEFAULT=saved``)."""
        return self._boot_run(
            ["grub-set-default", f"--boot-directory={self.boot_dir}", entry],
            "grub-set-default", self._grubenv_written,
        )

    def grub_clear_next_entry(self) -> RunResult:
        """Drop a pending one-shot ``grub-reboot`` selection."""
        return self._boot_run(
            ["grub-editenv",
             os.path.join(self.boot_dir, "grub", "grubenv"),
             "unset", "next_entry"],
            "grub-editenv unset next_entry", self._grubenv_written,
        )

    def write_grub_default(self, filename: str, value: str,
                           purpose: str) -> str:
        """Write a Zeropoint-owned ``/etc/default/grub.d`` drop-in.

        Drop-ins are sourced after ``/etc/default/grub``; ``update-grub``
        must run for the change to reach ``grub.cfg``. Idempotent.
        """
        path = os.path.join(self.grub_defaults_dir, filename)
        _write_atomic(path, f"# Managed by Zeropoint: {purpose}.\n"
                            f"GRUB_DEFAULT={value}\n")
        return path

    def create_initramfs(self, release: str) -> RunResult:
        return self._boot_run(
            ["update-initramfs", "-c", "-k", release],
            f"update-initramfs -c -k {release}",
            lambda since: self._initrds_current(since, [release]),
        )

    def installed(self, package: str) -> bool:
        result = self.host_ops.read(
            ["dpkg-query", "-W", "-f=${Status}", package],
            f"dpkg-query {package}",
        )
        return result.ok and result.stdout.endswith("install ok installed")

    def has_candidate(self, package: str) -> bool:
        result = self.host_ops.read(
            ["apt-cache", "policy", package], f"apt-cache policy {package}",
        )
        match = re.search(r"Candidate:\s*(\S+)", result.stdout)
        return bool(result.ok and match and match.group(1) != "(none)")

    def distribution(self) -> Tuple[str, str]:
        values = {}
        try:
            for line in Path(self.os_release).read_text().splitlines():
                key, sep, value = line.partition("=")
                if sep:
                    values[key.strip()] = value.strip().strip('"')
        except OSError:
            pass
        return values.get("ID", ""), values.get("VERSION_CODENAME", "")

    def enable_firmware_component(self) -> str:
        """Write the Zeropoint-owned Debian ``non-free-firmware`` source.

        Returns the source path. Idempotent: identical content is not
        rewritten. Only Debian is supported; other distributions package
        firmware differently.
        """
        distro, codename = self.distribution()
        if distro != "debian" or not codename:
            raise FirmwareError(
                f"firmware packages are only managed on Debian "
                f"(found {distro or 'unknown'} {codename}); install the "
                "firmware through the OS image"
            )
        content = (
            "# Managed by Zeropoint: firmware for detected hardware.\n"
            "Types: deb\n"
            "URIs: http://deb.debian.org/debian\n"
            f"Suites: {codename} {codename}-updates\n"
            f"Components: {FIRMWARE_COMPONENT}\n"
            f"Signed-By: {DEBIAN_KEYRING}\n"
            "\n"
            "Types: deb\n"
            "URIs: http://security.debian.org/debian-security\n"
            f"Suites: {codename}-security\n"
            f"Components: {FIRMWARE_COMPONENT}\n"
            f"Signed-By: {DEBIAN_KEYRING}\n"
        )
        path = os.path.join(self.apt_sources_dir, SOURCE_FILE)
        _write_atomic(path, content)
        return path

    def enable_backports_firmware(self) -> str:
        """Write the Zeropoint-owned ``<codename>-backports`` firmware source.

        Only the ``non-free-firmware`` component is enabled. Backports is
        NotAutomatic, so apt installs from it only when a node asks for a
        package with ``-t <codename>-backports``.
        """
        return self.write_backports_source(
            BACKPORTS_SOURCE_FILE, (FIRMWARE_COMPONENT,),
            "newer firmware for detected hardware",
        )

    def write_backports_source(self, filename: str, components: Sequence[str],
                               purpose: str) -> str:
        """Write a Zeropoint-owned ``<codename>-backports`` deb822 source.

        Each owner names its own file and only the components it needs, so
        no two sources enable the same suite/component pair. Idempotent.
        """
        distro, codename = self.distribution()
        if distro != "debian" or not codename:
            raise FirmwareError(
                f"backports sources are only managed on Debian (found "
                f"{distro or 'unknown'} {codename})"
            )
        content = (
            f"# Managed by Zeropoint: {purpose}.\n"
            "Types: deb\n"
            "URIs: http://deb.debian.org/debian\n"
            f"Suites: {codename}-backports\n"
            f"Components: {' '.join(components)}\n"
            f"Signed-By: {DEBIAN_KEYRING}\n"
        )
        path = os.path.join(self.apt_sources_dir, filename)
        _write_atomic(path, content)
        return path

    def apt_update(self) -> RunResult:
        return self.host_ops.mutate(["apt-get", "update"], "apt-get update")

    def apt_install(self, packages: Sequence[str],
                    release: Optional[str] = None) -> RunResult:
        target = ["-t", release] if release else []
        return self.host_ops.mutate(
            ["apt-get", "install", "-y", *target, "--no-install-recommends",
             *packages],
            f"apt-get install {' '.join(packages)}",
            env={"DEBIAN_FRONTEND": "noninteractive"},
        )

    def update_initramfs(self) -> RunResult:
        if not shutil.which("update-initramfs") and self.run is _run:
            return RunResult(0, "", "update-initramfs not installed")
        return self._boot_run(
            ["update-initramfs", "-u", "-k", "all"],
            "update-initramfs -u -k all", self._initrds_current,
        )

    # -- reboot bookkeeping --------------------------------------------------

    def _state_path(self, key: str) -> str:
        digest = hashlib.sha256(key.encode()).hexdigest()[:16]
        return os.path.join(self.state_dir, f"{digest}.json")

    def read_state(self, key: str) -> dict:
        try:
            with open(self._state_path(key), encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return {}

    def write_state(self, key: str, state: dict) -> None:
        _write_atomic(self._state_path(key), json.dumps(state, sort_keys=True))

    def clear_state(self, key: str) -> None:
        try:
            os.unlink(self._state_path(key))
        except FileNotFoundError:
            pass


class FirmwareError(RuntimeError):
    pass


def _write_atomic(path: str, content: str) -> None:
    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read() == content:
                return
    except FileNotFoundError:
        pass
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".zeropoint-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise


def failed_firmware(lines: Sequence[str], subject: str) -> List[str]:
    """Firmware files the kernel failed to load for ``subject`` this boot."""
    failed = []
    for line in lines:
        if subject not in line:
            continue
        for pattern in _FAILED:
            match = pattern.search(line)
            if match:
                name = match.group(1).rstrip(".:,")
                if name not in failed:
                    failed.append(name)
                break
    return failed


@dataclass
class FirmwareStatus:
    """Shared output fields of a firmware-owning hardware node."""

    driver: str = ""
    packages: List[str] = field(default_factory=list)
    firmware_failures: List[str] = field(default_factory=list)
    firmware_ok: Optional[bool] = None
    pending_reboot: bool = False


@dataclass
class FirmwareDeviceResult(FirmwareStatus):
    """Output contract of firmware-owning device kinds."""

    stable_id: str = ""
    name: str = ""


@dataclass
class FirmwareSpec:
    """What one concrete node needs converged (supplied by the node)."""

    key: str
    packages: Tuple[str, ...]
    # Text identifying this device's kernel log lines (PCI address, hciN:).
    subject: str
    # Only failures for these firmware paths belong to this node.
    firmware_prefixes: Tuple[str, ...] = ()
    initramfs: bool = False
    loaded_pattern: Optional[str] = None
    # Driver that must be bound to the device for convergence.
    expected_driver: str = ""
    # Kernel log lines (for ``subject``) meaning the device did not come up.
    fatal_patterns: Tuple[str, ...] = ()
    # Packages the node allows from ``<codename>-backports`` when the stable
    # package lacks firmware the driver requested.
    backport_packages: Tuple[str, ...] = ()
    # Appended to errors when the device fails without a firmware cause.
    unsupported_hint: str = ""
    # Overall budget for package and boot-artifact work (including waiting
    # for apt/dpkg or boot tools held by others); -1 waits indefinitely.
    operation_timeout: float = DEFAULT_OPERATION_TIMEOUT
    # Host-wide firmware files the node depends on (Wi-Fi: regulatory.db).
    # They must exist; their load failures count whatever the log subject;
    # one installed this boot is loaded only at the next boot.
    required_firmware: Tuple[str, ...] = ()


def read_attribute(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def usb_device(host: DriverHost, stable_id: str) -> Optional[Path]:
    """The sysfs directory of the USB device with inventory id ``stable_id``.

    Mirrors the USB inventory identity: ``vendor:product:serial-or-port``.
    """
    for path in sorted(host.sys_path("bus/usb/devices").glob("*")):
        vendor = read_attribute(path / "idVendor")
        product = read_attribute(path / "idProduct")
        if not vendor or not product:
            continue
        serial = read_attribute(path / "serial")
        if f"{vendor}:{product}:{serial or path.name}" == stable_id:
            return path
    return None


def bluetooth_interface(device: Path) -> Optional[Path]:
    """The USB interface implementing Bluetooth HCI (class e0/01/01)."""
    for interface in sorted(device.glob("*:*")):
        if (
            read_attribute(interface / "bInterfaceClass") == "e0"
            and read_attribute(interface / "bInterfaceSubClass") == "01"
            and read_attribute(interface / "bInterfaceProtocol") == "01"
        ):
            return interface
    return None


def hci_subject(interface: Optional[Path]) -> str:
    """Kernel log subject of the HCI adapter on ``interface``."""
    if interface is not None:
        adapters = sorted((interface / "bluetooth").glob("hci*"))
        if adapters:
            return f"Bluetooth: {adapters[0].name}:"
    # Not registered yet: attribute by firmware path prefix alone.
    return "Bluetooth:"


def node_result(outcome: str, output, error: Optional[str]):
    """Map a :func:`converge` outcome to the node's ``NodeResult``."""
    from zeropoint_agent.inode import NodeResult

    if outcome == "success":
        return NodeResult.success(output)
    if outcome == "pending_reboot":
        return NodeResult.pending_reboot(output)
    return NodeResult.failed(error or "firmware did not converge", output)


def converge(host: DriverHost, spec: FirmwareSpec, device: Path) -> Tuple[
    str, FirmwareStatus, Optional[str],
]:
    """Converge firmware for one device.

    Returns ``(outcome, status, error)`` with outcome ``"success"``,
    ``"pending_reboot"`` or ``"failed"``. The caller maps it to its
    ``NodeResult`` so the node stays the owner of its contract.
    """
    status = FirmwareStatus(driver=host.bound_driver(device))
    try:
        with host.operation(spec.operation_timeout):
            return _converge(host, spec, status)
    except HostOperationError as error:
        # Typed and retry-safe: never reported as "unsupported".
        return "failed", status, str(error)


def _converge(host: DriverHost, spec: FirmwareSpec, status: FirmwareStatus
              ) -> Tuple[str, FirmwareStatus, Optional[str]]:
    missing = [p for p in spec.packages if not host.installed(p)]
    installed_now = False
    required_absent = [
        name for name in spec.required_firmware
        if not host.firmware_present(name)
    ]
    if missing:
        if not host.can_manage():
            return "failed", status, (
                f"firmware package(s) {', '.join(missing)} missing; "
                "installing them requires the agent to run as root"
            )
        if not all(host.has_candidate(p) for p in missing):
            try:
                host.enable_firmware_component()
            except (FirmwareError, OSError) as error:
                return "failed", status, str(error)
            update = host.apt_update()
            if not update.ok:
                return "failed", status, (
                    f"apt-get update failed (exit {update.returncode}): "
                    f"{update.stderr}"
                )
            unavailable = [p for p in missing if not host.has_candidate(p)]
            if unavailable:
                return "failed", status, (
                    f"firmware package(s) {', '.join(unavailable)} "
                    f"unavailable from apt even with {FIRMWARE_COMPONENT} "
                    "enabled"
                )
        logger.info("installing firmware package(s) %s for %s",
                    ", ".join(missing), spec.key)
        install = host.apt_install(missing)
        if not install.ok:
            return "failed", status, (
                f"installing {', '.join(missing)} failed "
                f"(exit {install.returncode}): {install.stderr}"
            )
        installed_now = True
        _new_reboot_epoch(host, spec)
    status.packages = [
        p for p in spec.packages if p not in missing or host.installed(p)
    ]
    if len(status.packages) != len(spec.packages):
        return "failed", status, (
            f"firmware package(s) not installed after apt: "
            f"{', '.join(sorted(set(spec.packages) - set(status.packages)))}"
        )

    still_absent = [
        name for name in spec.required_firmware
        if not host.firmware_present(name)
    ]
    if still_absent:
        return "failed", status, (
            f"required firmware {', '.join(still_absent)} is absent although "
            f"{', '.join(spec.packages)} is installed; reinstall the package "
            "that provides it"
        )
    # Present now but missing when this Resolve started: the kernel reads it
    # only when the subsystem initialises, i.e. at the next boot.
    fresh_required = required_absent if installed_now else []

    state = host.read_state(spec.key)
    boot = host.boot_id()
    if spec.initramfs and (installed_now or state.get("initramfs") is False):
        # Record intent first so an interrupted refresh is redone.
        host.write_state(spec.key, {**state, "initramfs": False})
        refresh = host.update_initramfs()
        if not refresh.ok:
            return "failed", status, command_failure(
                refresh, "update-initramfs")
        state = {**state, "initramfs": True}
        host.write_state(spec.key, state)

    lines = host.kernel_log()
    if lines is None:
        # Firmware load state is unknowable; the driver binding is not.
        status.firmware_ok = None
        if spec.expected_driver and status.driver != spec.expected_driver:
            return "failed", status, (
                f"driver {spec.expected_driver} is not bound to the device "
                f"(bound: {status.driver or 'none'}) and the kernel log is "
                "unreadable"
            )
        return "success", status, None
    failures = [
        name for name in failed_firmware(lines, spec.subject)
        if not spec.firmware_prefixes
        or name.startswith(spec.firmware_prefixes)
    ]
    if spec.loaded_pattern and any(
        spec.subject in line and re.search(spec.loaded_pattern, line)
        for line in lines
    ):
        # The driver tries several firmware versions; one loaded.
        failures = []
    required_failures = [
        name for name in failed_firmware(lines, "")
        if name.startswith(spec.required_firmware) and name not in failures
    ] if spec.required_firmware else []
    device_failures = failures
    failures = failures + required_failures
    status.firmware_failures = failures

    unprovided = [name for name in failures if not host.firmware_present(name)]
    if unprovided and spec.backport_packages:
        error, backported = _install_backports(host, spec, state, unprovided)
        if error is not None:
            return "failed", status, error
        state = host.read_state(spec.key)
        installed_now = installed_now or backported
        unprovided = [
            name for name in failures if not host.firmware_present(name)
        ]
    if spec.initramfs and state.get("initramfs") is False:
        # Backported files must reach the initramfs; intent is recorded
        # before the refresh so an interrupted one is redone on retry.
        refresh = host.update_initramfs()
        if not refresh.ok:
            return "failed", status, command_failure(
                refresh, "update-initramfs")
        state = {**host.read_state(spec.key), "initramfs": True}
        host.write_state(spec.key, state)
    if unprovided:
        status.firmware_ok = False
        sources = ", ".join(spec.packages)
        if spec.backport_packages:
            sources += f" (including {host.distribution()[1]}-backports)"
        return "failed", status, (
            f"firmware {', '.join(unprovided)} failed to load and is not "
            f"provided by {sources}; this device is not supported by those "
            "packages"
        )

    fatal = [
        line.strip() for line in lines
        if spec.subject in line
        and any(re.search(pattern, line) for pattern in spec.fatal_patterns)
    ]
    unbound = bool(
        spec.expected_driver and status.driver != spec.expected_driver
    )
    if not failures and not fatal and not unbound and not fresh_required:
        status.firmware_ok = True
        host.clear_state(spec.key)
        return "success", status, None

    status.firmware_ok = False if failures or fatal else None
    reasons = []
    if failures:
        reasons.append(f"firmware {', '.join(failures)} failed to load")
    if fatal:
        reasons.append("kernel reported: " + " | ".join(fatal[:3]))
    if fresh_required:
        reasons.append(
            f"{', '.join(fresh_required)} installed this boot; the kernel "
            "loads it at the next boot"
        )
    if unbound:
        reasons.append(
            f"driver {spec.expected_driver} is not bound to the device "
            f"(bound: {status.driver or 'none'})"
        )
    evidence = "; ".join(reasons)
    hint = f" {spec.unsupported_hint}" if spec.unsupported_hint else ""
    kernel = host.kernel_release()

    pending_boot = state.get("pending_boot_id")
    if pending_boot and pending_boot != boot:
        return "failed", status, (
            f"still not converged after the reboot scheduled for it: "
            f"{evidence} (kernel {kernel}).{hint}"
        )
    # A reboot can help when firmware now on disk failed to load, or when
    # packages were installed this boot and nothing else explains the
    # device being down. A fatal line with no firmware cause (a driver that
    # does not support the device) cannot be fixed by rebooting.
    # Host-wide files (regulatory.db) never justify a reboot for a device
    # the driver rejects.
    if device_failures or pending_boot == boot or (
            (installed_now or required_failures) and not fatal):
        if pending_boot != boot:
            host.write_state(
                spec.key,
                {**host.read_state(spec.key), "pending_boot_id": boot},
            )
        status.pending_reboot = True
        return "pending_reboot", status, None
    return "failed", status, f"{evidence} (kernel {kernel}).{hint}"


def _install_backports(host: DriverHost, spec: FirmwareSpec, state: dict,
                       unprovided: List[str]) -> Tuple[Optional[str], bool]:
    """Install the node's allowed backports packages once per missing set.

    Returns ``(error, installed_now)``; the caller re-checks the requested
    files. A set already attempted is not retried, so a backports package
    that lacks the file yields a stable error instead of apt on every
    Resolve.
    """
    attempted = sorted(unprovided)
    if state.get("backports_attempted") == attempted:
        return None, False
    if not host.can_manage():
        return (
            f"firmware {', '.join(unprovided)} needs "
            f"{', '.join(spec.backport_packages)} from backports; installing "
            "it requires the agent to run as root"
        ), False
    try:
        host.enable_backports_firmware()
    except (FirmwareError, OSError) as error:
        return str(error), False
    update = host.apt_update()
    if not update.ok:
        return (
            f"apt-get update failed (exit {update.returncode}): "
            f"{update.stderr}"
        ), False
    release = f"{host.distribution()[1]}-backports"
    logger.info("installing %s from %s for %s (needs %s)",
                ", ".join(spec.backport_packages), release, spec.key,
                ", ".join(unprovided))
    install = host.apt_install(spec.backport_packages, release=release)
    if not install.ok:
        return (
            f"installing {', '.join(spec.backport_packages)} from {release} "
            f"failed (exit {install.returncode}): {install.stderr}"
        ), False
    host.write_state(spec.key, {
        **host.read_state(spec.key), "backports_attempted": attempted,
        **({"initramfs": False} if spec.initramfs else {}),
    })
    _new_reboot_epoch(host, spec)
    return None, True


def _new_reboot_epoch(host: DriverHost, spec: FirmwareSpec) -> None:
    """Forget the reboot scheduled for earlier convergence work.

    Newly installed firmware is loaded only by a reboot after it; a reboot
    recorded for an earlier cycle must not turn it into a post-reboot
    failure. The caller records the current boot when it asks for one.
    """
    state = host.read_state(spec.key)
    if "pending_boot_id" in state:
        del state["pending_boot_id"]
        host.write_state(spec.key, state)
