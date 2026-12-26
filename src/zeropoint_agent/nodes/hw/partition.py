"""Partition — a partition table entry on a parent disk.

Invariant, verified against the on-disk table (``sfdisk --json``) on every
Resolve; a partition that merely exists never succeeds by itself:
  - ``number``: the entry backing ``stable_id`` has this number;
  - ``type``: ``""`` declares no type (discovered entries whose type was not
    probed): it is not verified or edited, and such a partition is never
    created. Otherwise the declared type: a GPT type GUID, an MBR hex code, or an
    sfdisk alias (``L``/``linux``, ``S``/``swap``, ``U``/``uefi``,
    ``R``/``raid``, ``V``/``lvm``). On GPT the MBR codes 83/82/ef/fd/8e name
    the matching GPT type;
  - ``label``: the GPT partition name. ``None`` or ``""`` declares no name and
    leaves the existing name untouched (names are never cleared). MBR tables
    have no names, so declaring one there is an error;
  - ``size_mb``: the size in whole MiB (the actual size rounded down). ``0``
    means "the remaining space at creation" and is not verified afterwards.

A missing partition is created (``sfdisk --append``) and then verified like
an existing one. Convergence is limited to safe, idempotent edits, each
followed by a re-read of the table:
  - type and name: ``sfdisk --part-type`` / ``sfdisk --part-label``, metadata
    only;
  - growth: only for the last partition in the table with enough free space
    directly after it (``sfdisk -N``, start unchanged). The filesystem inside
    is not grown.
Shrinking or renumbering is never done: Resolve fails naming the field and
the declared and actual values. The running system's root or boot partition
is never edited. When the table on disk holds the declared size but the
kernel still uses the old one (the partition is in use), the next boot
re-reads the table: Resolve returns PENDING_REBOOT and converges after it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from zeropoint_agent.hw_probe import HWProbe
from zeropoint_agent.inode import INode, NodeResult, friendly_name
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw._graph import field as output_field, own_output
from zeropoint_agent.nodes.hw.disk import DiskResult

MIB = 1024 * 1024
SYS_BLOCK = "/sys/class/block"

_GUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_HEX = re.compile(r"^(?:0x)?([0-9a-f]{1,2})$")
_GPT_LINUX = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
_GPT_SWAP = "0657FD6D-A4AB-43C4-84E5-0933C84B4F4F"
_GPT_ESP = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
_GPT_RAID = "A19D880F-05FC-4D3B-A006-743F0F84911E"
_GPT_LVM = "E6D6D379-F507-44C2-A23C-238F2A3DF928"
_GPT_ALIASES = {
    "83": _GPT_LINUX, "l": _GPT_LINUX, "linux": _GPT_LINUX,
    "82": _GPT_SWAP, "s": _GPT_SWAP, "swap": _GPT_SWAP,
    "ef": _GPT_ESP, "u": _GPT_ESP, "uefi": _GPT_ESP,
    "fd": _GPT_RAID, "r": _GPT_RAID, "raid": _GPT_RAID,
    "8e": _GPT_LVM, "v": _GPT_LVM, "lvm": _GPT_LVM,
}
_DOS_ALIASES = {
    "l": "83", "linux": "83", "s": "82", "swap": "82", "u": "ef",
    "uefi": "ef", "r": "fd", "raid": "fd", "v": "8e", "lvm": "8e",
}


class PartitionError(RuntimeError):
    pass


def canonical_type(value: Optional[str], table: str) -> Optional[str]:
    """Comparable form of a partition type for a ``table`` label, or None."""
    text = (value or "").strip().lower()
    if table == "gpt":
        if _GUID.match(text):
            return text.upper()
        hex_code = _HEX.match(text)
        return _GPT_ALIASES.get(hex_code.group(1) if hex_code else text)
    if table == "dos":
        text = _DOS_ALIASES.get(text, text)
        hex_code = _HEX.match(text)
        return format(int(hex_code.group(1), 16), "x") if hex_code else None
    return None


def read_table(disk: str) -> Dict[str, Any]:
    """The partition table on ``disk`` as ``sfdisk --json`` reports it."""
    operation = _ops.run(["sfdisk", "--json", disk], timeout=30)
    if not operation.ok:
        raise PartitionError(
            f"reading the partition table of {disk} failed "
            f"(exit {operation.returncode}): {operation.stderr}"
        )
    try:
        return json.loads(operation.stdout)["partitiontable"]
    except (ValueError, KeyError, TypeError) as error:
        raise PartitionError(
            f"unreadable partition table of {disk}: {error}"
        ) from error


def _entry_number(entry: Dict[str, Any]) -> Optional[int]:
    match = re.search(r"(\d+)$", str(entry.get("node", "")))
    return int(match.group(1)) if match else None


def _table_entry(table: Dict[str, Any], device: str) -> Optional[Dict[str, Any]]:
    target = os.path.realpath(device)
    for entry in table.get("partitions", []):
        if os.path.realpath(str(entry.get("node", ""))) == target:
            return entry
    return None


def _sysfs_bytes(device: str) -> Optional[int]:
    """Size the kernel currently uses for ``device`` (bytes), if known."""
    path = os.path.join(SYS_BLOCK, os.path.basename(device), "size")
    try:
        with open(path, encoding="utf-8") as handle:
            return int(handle.read().strip()) * 512
    except (OSError, ValueError):
        return None


@dataclass
class PartitionResult:
    number: int
    size_mb: int
    size: int = 0
    free: Optional[int] = None
    stable_id: str = ""
    device_path: str = ""
    type: str = "83"
    label: Optional[str] = None
    partuuid: Optional[str] = None
    is_root: bool = False
    is_boot: bool = False
    holders: List[str] = field(default_factory=list)


@dataclass
@friendly_name("display_name")
class Partition(INode[DiskResult, PartitionResult]):
    number: int
    size_mb: int
    type: str = "83"
    # GPT partition name; None or "" leaves the existing name untouched.
    label: Optional[str] = None
    stable_id: Optional[str] = None

    @property
    def display_name(self) -> str:
        return self.label or f"partition {self.number}"

    def _stable_id(self) -> str:
        return (
            self.stable_id
            or str(output_field(own_output(self), "stable_id") or "")
        )

    def _probe(self):
        stable_id = self._stable_id()
        for disk in HWProbe.get_disks():
            for partition in disk.partitions:
                if partition.id == stable_id:
                    return partition
        return None

    def resolve(self, input: DiskResult) -> NodeResult[PartitionResult]:
        stable_id = self.stable_id or f"{input.stable_id}-part{self.number}"
        result = PartitionResult(
            number=self.number,
            size_mb=self.size_mb,
            size=self.size_mb * MIB,
            stable_id=stable_id,
            type=self.type,
            label=self.label,
        )
        disk_device = input.device_path or _ops.device_for(input.stable_id)
        try:
            device = _ops.device_for(stable_id)
            if not device:
                if not disk_device:
                    return NodeResult.failed(
                        f"parent disk not found: {input.stable_id}", result,
                    )
                if not self.type:
                    return NodeResult.failed(
                        f"partition {self.number} is absent and declares no "
                        "type; refusing to create it", result,
                    )
                operation = _ops.create_partition(
                    disk_device, self.size_mb, self.type, self.label,
                )
                if not operation.ok:
                    return NodeResult.failed(
                        f"sfdisk failed (exit {operation.returncode}): "
                        f"{operation.stderr}",
                        result,
                    )
                _ops.settle()
                device = _ops.device_for(stable_id)
                if not device:
                    # The kernel has not re-read the partition table; the
                    # next resolve after reboot observes and verifies it.
                    return NodeResult.pending_reboot(result)
            result.device_path = device
            probed = self._probe()
            if probed is not None:
                result.size = probed.size
                result.free = probed.free
                result.partuuid = probed.partuuid
                result.is_root = probed.is_root
                result.is_boot = probed.is_boot
                result.holders = list(probed.holders)
            if not disk_device:
                return NodeResult.failed(
                    f"parent disk not found: {input.stable_id}; cannot verify "
                    f"partition {self.number} against its partition table",
                    result,
                )
            return self._converge(disk_device, device, result)
        except PartitionError as error:
            return NodeResult.failed(str(error), result)
        except subprocess.TimeoutExpired as error:
            return NodeResult.failed(
                f"{error.cmd[0]} timed out after {error.timeout}s", result,
            )
        except OSError as error:
            return NodeResult.failed(str(error), result)

    def _converge(
        self, disk: str, device: str, result: PartitionResult,
    ) -> NodeResult[PartitionResult]:
        table = read_table(disk)
        entry = self._entry(table, disk, device)
        kind = str(table.get("label") or "")
        sector = int(table.get("sectorsize") or 512)

        want_type = canonical_type(self.type, kind) if self.type else ""
        if want_type is None:
            raise PartitionError(
                f"type: cannot interpret declared {self.type!r} for the "
                f"{kind or 'unknown'} partition table of {disk}"
            )
        if self.label and kind != "gpt":
            raise PartitionError(
                f"label: declared {self.label!r}, but {disk} has a "
                f"{kind or 'unknown'} partition table, which has no partition "
                "names"
            )
        differs = []
        if want_type and canonical_type(entry.get("type"), kind) != want_type:
            differs.append("type")
        if self.label and entry.get("name", "") != self.label:
            differs.append("label")
        grow_to = None
        if self.size_mb > 0:
            actual_mib = int(entry["size"]) * sector // MIB
            if actual_mib > self.size_mb:
                raise PartitionError(
                    f"size_mb: declared {self.size_mb} MiB, but {device} is "
                    f"{actual_mib} MiB; shrinking a partition is destructive "
                    "and never done"
                )
            if actual_mib < self.size_mb:
                grow_to = self.size_mb * MIB // sector
                self._check_growth(table, entry, grow_to, disk, actual_mib)
                differs.append("size_mb")
        if differs and (result.is_root or result.is_boot):
            role = "root" if result.is_root else "boot"
            raise PartitionError(
                f"{device} is the running system's {role} partition; its "
                f"{', '.join(differs)} differ from the declaration "
                f"({self._describe(entry, kind, sector)}) and it is never "
                "edited"
            )

        number = str(self.number)
        if "type" in differs:
            self._edit(
                ["sfdisk", "--no-reread", "--part-type", disk, number,
                 want_type],
                "type", entry.get("type"), self.type,
            )
        if "label" in differs:
            self._edit(
                ["sfdisk", "--no-reread", "--part-label", disk, number,
                 self.label],
                "label", entry.get("name", ""), self.label,
            )
        if grow_to is not None:
            self._edit(
                ["sfdisk", "--no-reread", "-N", number, disk],
                "size_mb", int(entry["size"]) * sector // MIB, self.size_mb,
                input_text=f",{grow_to}\n",
            )
        if differs:
            _ops.settle()
            table = read_table(disk)
            entry = self._entry(table, disk, device)
            if (
                (want_type
                 and canonical_type(entry.get("type"), kind) != want_type)
                or (self.label and entry.get("name", "") != self.label)
                or (grow_to is not None and int(entry["size"]) != grow_to)
            ):
                raise PartitionError(
                    f"edited {', '.join(differs)} of {device}, but the "
                    f"partition table reads back "
                    f"{self._describe(entry, kind, sector)}"
                )

        if self.size_mb > 0:
            kernel = _sysfs_bytes(device)
            if kernel is not None and kernel != int(entry["size"]) * sector:
                # The table on disk is right; the kernel re-reads it at boot.
                return NodeResult.pending_reboot(result)
        return NodeResult.success(result)

    def _entry(self, table, disk: str, device: str) -> Dict[str, Any]:
        entry = _table_entry(table, device)
        if entry is None:
            raise PartitionError(
                f"{device} is not in the partition table of {disk}"
            )
        number = _entry_number(entry)
        if number != self.number:
            raise PartitionError(
                f"number: declared {self.number}, but {device} is partition "
                f"{number} of {disk}; partitions are never renumbered"
            )
        return entry

    def _check_growth(self, table, entry, sectors: int, disk: str,
                      actual_mib: int) -> None:
        start = int(entry["start"])
        prefix = (
            f"size_mb: declared {self.size_mb} MiB, actual {actual_mib} MiB; "
        )
        following = [
            other for other in table.get("partitions", [])
            if int(other["start"]) > start
        ]
        if following:
            raise PartitionError(
                prefix + "growing is only supported for the last partition, "
                f"and {following[0].get('node')} follows it on {disk}"
            )
        if str(table.get("label")) == "dos" and self.number > 4:
            raise PartitionError(
                prefix + "growing a logical MBR partition is not supported"
            )
        last_lba = table.get("lastlba")
        if last_lba is None:
            disk_bytes = _sysfs_bytes(disk)
            if disk_bytes is None:
                raise PartitionError(
                    prefix + f"cannot determine the size of {disk} to prove "
                    "free space for growth"
                )
            last_lba = disk_bytes // int(table.get("sectorsize") or 512) - 1
        if start + sectors - 1 > int(last_lba):
            available = (
                (int(last_lba) - start + 1)
                * int(table.get("sectorsize") or 512) // MIB
            )
            raise PartitionError(
                prefix + f"only {available} MiB fit before the end of {disk}"
            )

    def _edit(self, command: List[str], name: str, actual, desired,
              input_text: Optional[str] = None) -> None:
        operation = _ops.run(command, input_text=input_text, timeout=120)
        if not operation.ok:
            raise PartitionError(
                f"changing {name} of partition {self.number} from {actual!r} "
                f"to {desired!r} failed (exit {operation.returncode}): "
                f"{operation.stderr}"
            )

    @staticmethod
    def _describe(entry, kind: str, sector: int) -> str:
        return (
            f"type {entry.get('type')!r}, label {entry.get('name', '')!r}, "
            f"size {int(entry['size']) * sector // MIB} MiB "
            f"on a {kind or 'unknown'} table"
        )

    def remove(self, input: DiskResult) -> NodeResult[PartitionResult]:
        stable_id = self.stable_id or f"{input.stable_id}-part{self.number}"
        if not _ops.device_for(stable_id):
            return NodeResult.success()
        disk_device = input.device_path or _ops.device_for(input.stable_id)
        if not disk_device:
            return NodeResult.failed(f"parent disk not found: {input.stable_id}")
        operation = _ops.delete_partition(disk_device, self.number)
        if not operation.ok:
            return NodeResult.failed(
                f"sfdisk delete failed (exit {operation.returncode}): "
                f"{operation.stderr}"
            )
        _ops.settle()
        if _ops.device_for(stable_id):
            return NodeResult.pending_reboot()
        return NodeResult.success()
