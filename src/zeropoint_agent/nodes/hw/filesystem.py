"""Shared contract and neutral utilities for filesystem nodes.

Each filesystem kind is its own concrete node type (``Ext4Filesystem``,
``XfsFilesystem``, ``BtrfsFilesystem``, ``FatFilesystem``, ...) and owns its
whole lifecycle: creation flags, how it encodes the node's fingerprint in the
native on-media identifier, convergence, deferred removal and its systemd
wipe unit. Adding a kind means adding a node type; nothing here contains node
behavior or switches on filesystem names.

This module holds only what every kind and ``DiscoveredFilesystem`` share
neutrally: the :class:`ManagedFilesystem` marker, the
:class:`FilesystemResult` contract consumed by mounts, the
identity :func:`fingerprint`, the Zeropoint UUID encoding, a ``blkid -p``
:func:`probe` (no cache, no mount), in-place label helpers
(:func:`check_label`, :func:`relabel`) that run a kind's own tool, boot-time
wipe helpers, and the system-safety :func:`replacement_gate` for confirmed
replacement.

Labels: a declared label (non-empty ``label``) is part of every managed
kind's invariant and converges in place with the kind's own native label
tool, never by reformatting or mounting. ``None`` or ``""`` declares no label: the
existing label is left untouched (labels are never cleared).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from zeropoint_agent.nodes._systemd import SystemdUnits, exec_start_shell
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw.partition import PartitionResult

logger = logging.getLogger(__name__)

ZEROPOINT_UUID_SUFFIX = "5a50-4650-8000-5a5046505a50"
_ZEROPOINT_UUID = re.compile(rf"^([0-9a-f]{{8}})-{ZEROPOINT_UUID_SUFFIX}$")


@dataclass
class FilesystemResult:
    filesystem: str = ""
    stable_id: str = ""
    device_path: str = ""
    label: Optional[str] = None
    # Native on-media filesystem identifier (UUID or FAT volume ID); stable
    # across reboots and usable by a mount as ``UUID=`` in fstab.
    uuid: Optional[str] = None
    # Owning node's fingerprint (hex); empty for discovered filesystems.
    fingerprint: str = ""


class ManagedFilesystem:
    """Marker for filesystem kinds that are explicit desired-state nodes.

    A managed filesystem exists only because someone declared it in the
    graph; hardware discovery never produces, converts to, or adopts one.
    Ownership needs both that declaration and a matching on-media
    fingerprint: a Zeropoint-shaped identifier alone grants nothing, and
    undeclared media is observed read-only (``DiscoveredFilesystem``).

    The marker carries no behavior; each kind owns its whole lifecycle. The
    disk inventory uses it to skip discovery on partitions a managed node
    already represents, so new kinds need no change elsewhere.
    """


class FilesystemError(RuntimeError):
    pass


def fingerprint(identity: str) -> int:
    """Canonical deterministic 32-bit fingerprint for a node identity."""
    digest = hashlib.sha256(f"zeropoint/filesystem/{identity}".encode())
    return int.from_bytes(digest.digest()[:4], "big")


def zeropoint_uuid(fp: int) -> str:
    """UUID carrying ``fp``; the fixed suffix marks it as Zeropoint-issued."""
    return f"{fp:08x}-{ZEROPOINT_UUID_SUFFIX}"


def zeropoint_uuid_owner(native_id: Optional[str]) -> Optional[int]:
    match = _ZEROPOINT_UUID.match((native_id or "").lower())
    return int(match.group(1), 16) if match else None


@dataclass(frozen=True)
class Probe:
    """Filesystem metadata read directly from a block device."""

    type: Optional[str] = None
    uuid: Optional[str] = None
    label: Optional[str] = None
    # blkid USAGE: "filesystem", "other" (swap), "raid", "crypto", ...
    usage: Optional[str] = None

    @property
    def is_filesystem(self) -> bool:
        return self.usage in {None, "filesystem", "other"}


def probe(device: str, run: Optional[Callable] = None) -> Probe:
    """Low-level probe of ``device`` (``blkid -p``): no cache, no mount."""
    result = (run or _ops.run)(["blkid", "-p", "-o", "export", device])
    if result.returncode == 2:
        return Probe()
    if not result.ok:
        raise FilesystemError(
            f"blkid -p {device} failed (exit {result.returncode}): "
            f"{result.stderr}"
        )
    values: Dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return Probe(
        type=values.get("TYPE") or values.get("PTTYPE"),
        uuid=values.get("UUID"),
        label=values.get("LABEL"),
        usage=values.get("USAGE"),
    )


def check_label(label: Optional[str], max_bytes: int, kind: str) -> None:
    """Reject a declared label ``kind`` cannot store unchanged.

    Native tools silently truncate overlong labels, which would never
    converge; a declared label is validated before anything runs.
    """
    if label and len(label.encode()) > max_bytes:
        raise FilesystemError(
            f"{kind} label {label!r} is {len(label.encode())} bytes; "
            f"{kind} labels hold at most {max_bytes} bytes"
        )


def relabel(
    device: str,
    current: Probe,
    label: str,
    command: List[str],
    *,
    online: bool,
    kind: str,
) -> Probe:
    """Set the label of the established filesystem on ``device`` in place.

    Runs the kind's native ``command`` (never mkfs, wipefs or mount), then
    re-probes and returns the verified metadata. ``online`` says whether the
    kind's tool relabels a filesystem the kernel holds; otherwise a held
    device is a retry-safe error: nothing changed, Resolve again once it is
    released. Raises :class:`FilesystemError` on failure or mismatch.
    """
    if not online and device_in_use(device):
        raise FilesystemError(
            f"{kind} on {device} is labelled {current.label!r}, declared "
            f"{label!r}; {kind} cannot be relabelled while the device is in "
            "use (mounted or held). Release it and Resolve again; the "
            "filesystem is never reformatted for a label change."
        )
    logger.info(
        "%s: relabelling %s from %r to %r", device, kind, current.label, label,
    )
    try:
        result = _ops.run(command, timeout=60)
    except subprocess.TimeoutExpired as error:
        raise FilesystemError(
            f"relabelling {kind} on {device} timed out after "
            f"{error.timeout}s"
        ) from error
    if not result.ok:
        raise FilesystemError(
            f"relabelling {kind} on {device} to {label!r} failed "
            f"(exit {result.returncode}): {result.stderr}"
        )
    updated = probe(device)
    if updated.label != label:
        raise FilesystemError(
            f"relabelled {kind} on {device}, but it reads back label "
            f"{updated.label!r}, not {label!r}"
        )
    return updated


FSTAB = "/etc/fstab"
CRYPTTAB = "/etc/crypttab"
BOOT_CONFIG_FILES = (FSTAB, CRYPTTAB)
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
REPLACE_TAG = "zeropoint-replace"
_DISABLED = re.compile(
    rf"^# {REPLACE_TAG} (?P<owner>\S+) (?P<type>\S+) (?P<uuid>\S+): "
    r"(?P<line>.*)$"
)
_SCHEDULED = re.compile(rf"^# {REPLACE_TAG} boot_id=(\S+)$", re.MULTILINE)


def current_boot_id() -> str:
    with open(BOOT_ID_PATH, encoding="utf-8") as handle:
        return handle.read().strip()


def _keys(device: str, current: Probe) -> set:
    keys = {device, os.path.realpath(device)}
    if current.uuid:
        keys |= {f"UUID={current.uuid}", f"/dev/disk/by-uuid/{current.uuid}"}
    if current.label:
        keys |= {f"LABEL={current.label}",
                 f"/dev/disk/by-label/{current.label}"}
    return keys


def _read_lines(path: str) -> Optional[list]:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().splitlines()
    except FileNotFoundError:
        return None


def _matches(line: str, keys: set) -> bool:
    fields = line.split("#", 1)[0].split()
    return bool(keys.intersection(field.strip('"') for field in fields))


def boot_config_references(
    device: str,
    current: Probe,
    paths=None,
) -> List[Tuple[str, int, str]]:
    """``(path, index, line)`` of boot configuration naming ``device``.

    Covers fstab/crypttab entries naming the device or its contents, and
    fstab entries for a crypttab mapping opened on it. Replacing media still
    referenced at boot would leave the machine waiting for a device that no
    longer exists.
    """
    paths = BOOT_CONFIG_FILES if paths is None else paths
    files = {path: _read_lines(path) for path in paths}
    keys = _keys(device, current)
    for path, lines in files.items():
        if lines is None or "crypttab" not in os.path.basename(path):
            continue
        for line in lines:
            fields = line.split("#", 1)[0].split()
            if fields and _matches(line, keys):
                mapper = f"/dev/mapper/{fields[0]}"
                keys.add(mapper)
                if os.path.exists(mapper):
                    keys |= _keys(mapper, probe(mapper))
    return [
        (path, index, line)
        for path, lines in files.items() if lines is not None
        for index, line in enumerate(lines)
        if _matches(line, keys)
    ]


def _rewrite(path: str, lines: list) -> None:
    """Atomically replace ``path`` with ``lines``, keeping its mode."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, temp = tempfile.mkstemp(prefix=".zeropoint-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(f"{line}\n" for line in lines))
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copymode(path, temp)
        os.replace(temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def disable_boot_references(
    device: str,
    current: Probe,
    owner: str,
    paths=None,
) -> List[str]:
    """Comment out boot entries for media a confirmed node replaces.

    Each entry keeps its original text behind a marker naming ``owner`` and
    the replaced media, so withdrawing the node before the replacement
    happens can restore it (:func:`restore_boot_references`).
    """
    marker = f"# {REPLACE_TAG} {owner} {current.type or '-'} " \
             f"{current.uuid or '-'}: "
    by_path: Dict[str, list] = {}
    for path, index, _ in boot_config_references(device, current, paths):
        by_path.setdefault(path, []).append(index)
    disabled = []
    for path, indexes in by_path.items():
        lines = _read_lines(path) or []
        for index in indexes:
            disabled.append(f"{path}: {lines[index].strip()}")
            lines[index] = marker + lines[index]
        _rewrite(path, lines)
    return disabled


def restore_boot_references(owner: str, current: Probe, paths=None) -> List[str]:
    """Re-enable entries ``owner`` disabled, if their media is unchanged."""
    restored = []
    for path in BOOT_CONFIG_FILES if paths is None else paths:
        lines = _read_lines(path)
        if not lines:
            continue
        changed = False
        for index, line in enumerate(lines):
            match = _DISABLED.match(line)
            if (
                match and match["owner"] == owner
                and match["type"] == (current.type or "-")
                and match["uuid"] == (current.uuid or "-")
            ):
                lines[index] = match["line"]
                restored.append(f"{path}: {match['line'].strip()}")
                changed = True
        if changed:
            _rewrite(path, lines)
    return restored


def device_in_use(device: str) -> bool:
    """True if the kernel holds ``device`` (mounted, swap, md/dm, ...).

    Opening a block device with O_EXCL fails with EBUSY while anything
    holds it; regular files (images) are never reported busy.
    """
    try:
        if not os.path.exists(device) or not _is_block(device):
            return False
        fd = os.open(device, os.O_RDONLY | os.O_EXCL)
    except OSError as error:
        if error.errno == 16:  # EBUSY
            return True
        raise
    os.close(fd)
    return False


def _is_block(path: str) -> bool:
    import stat
    return stat.S_ISBLK(os.stat(path).st_mode)


@dataclass
class ReplacementGate:
    """Whether confirmed replacement of existing media can proceed now.

    ``ready``: clear the partition now. ``error``: never replaceable here
    (or still held after the scheduled reboot). Otherwise the replacement is
    scheduled for the next boot and the node returns PENDING_REBOOT.
    """

    ready: bool = False
    error: Optional[str] = None


def replacement_gate(
    *,
    owner: str,
    device: str,
    input: PartitionResult,
    current: Probe,
    systemd: SystemdUnits,
    unit: str,
    description: str,
) -> ReplacementGate:
    """System-safety gate for replacing existing media a node was confirmed
    to replace. Idempotent and crash-safe; every step converges on retry.

    - The running system's root or boot partition is never replaced: no
      reboot frees it, so this is the one hard refusal.
    - fstab/crypttab entries for the media are disabled (the confirmation
      covers them) so no boot waits for a device that will not exist.
    - A device the kernel holds is cleared at the next boot instead, by the
      node's own guarded early-boot unit (``unit``), and the caller returns
      PENDING_REBOOT. After the reboot the node re-runs Resolve and
      converges; if the device is somehow still held, Resolve reports it.
    """
    # A boot-config reload that timed out earlier is completed first.
    systemd.reload_if_needed()
    if input.is_root or input.is_boot:
        role = "root" if input.is_root else "boot"
        return ReplacementGate(error=(
            f"{device} is the running system's {role} partition; it is "
            "never replaced"
        ))
    disabled = disable_boot_references(device, current, owner)
    if disabled:
        logger.warning(
            "%s: disabled boot configuration for replaced media: %s",
            device, "; ".join(disabled),
        )
        systemd.request_reload()
    if not device_in_use(device):
        systemd.remove(unit)
        return ReplacementGate(ready=True)
    boot_id = current_boot_id()
    scheduled = _SCHEDULED.search(systemd.read(unit) or "")
    if scheduled and scheduled.group(1) != boot_id:
        return ReplacementGate(error=(
            f"{device} is still in use after the reboot scheduled to replace "
            "it; something outside boot configuration holds it (an md/LVM/"
            "dm stack or a manual mount). Release it and Resolve again."
        ))
    systemd.ensure(unit, f"# {REPLACE_TAG} boot_id={boot_id}\n" + boot_wipe_unit(
        description,
        wipe_script(
            boot_device(input, device), current.type or "", current.uuid or "",
        ),
    ))
    return ReplacementGate()


def wipe_script(device: str, filesystem: str, native_id: str) -> str:
    """Boot-time wipe guarded by the owned type and native identifier."""
    return (
        f"dev={shlex.quote(device)}; "
        f'[ "$(blkid -p -s TYPE -o value "$dev")" = '
        f"{shlex.quote(filesystem)} ] || exit 0; "
        f'[ "$(blkid -p -s UUID -o value "$dev")" = '
        f"{shlex.quote(native_id)} ] || exit 0; "
        f'exec wipefs -a "$dev"'
    )


def boot_wipe_unit(description: str, script: str) -> str:
    """Oneshot unit running ``script`` early at boot, before local mounts."""
    description = description.replace("%", "%%")
    return (
        "[Unit]\n"
        f"Description={description}\n"
        "DefaultDependencies=no\n"
        "Wants=systemd-udev-settle.service\n"
        "After=systemd-udev-settle.service\n"
        "Before=local-fs-pre.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_start_shell(script)}\n"
        "\n"
        "[Install]\n"
        "WantedBy=local-fs-pre.target\n"
    )


def boot_device(input: PartitionResult, device: str) -> str:
    """Prefer the persistent by-id path; /dev/sdX may change at boot."""
    stable_id = input.stable_id or ""
    if stable_id and not stable_id.startswith("/"):
        path = _ops.by_id_path(stable_id)
        if os.path.exists(path):
            return path
    return device
