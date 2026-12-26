"""BtrfsFilesystem — a Btrfs filesystem this node created and owns.

Invariant: the partition holds Btrfs whose filesystem UUID carries this node's
fingerprint (``mkfs.btrfs -U``). Checks read ``blkid -p`` metadata and never mount.

``resolve`` establishes the invariant. Creating the node is confirmed
destructive intent (the API requires ``confirm: true``), so Resolve never
asks again:
  - Btrfs carrying this node's fingerprint: no-op success;
  - Btrfs carrying this node's fingerprint but not the declared label
    (changed declaration or external drift): relabel in place with
    ``btrfs filesystem label`` and re-probe; a label change never reformats.
  - empty partition: create it;
  - anything else (prior contents before the first convergence, or drift or
    tampering after it): clear the partition and create it.
Replacement only waits on system safety (``replacement_gate``): the running
system's root or boot partition is refused outright; fstab/crypttab entries
for the replaced media are disabled; a device the kernel holds is cleared by
a guarded early-boot unit and Resolve returns PENDING_REBOOT, converging
after the reboot. Withdrawing the node first cancels that unit and restores
the disabled entries. Once the fingerprint is present, retries never
reformat.

``remove`` defers the wipe to boot, when nothing holds the filesystem: if the
owned filesystem is present, the node installs and enables its boot-time
wipe unit and returns PENDING_REBOOT. After the reboot the Resolve re-runs
``remove``, which proves the filesystem is gone, deletes the unit and
succeeds. Removal never schedules a wipe of media without this node's
fingerprint, and the unit re-checks type and identifier before ``wipefs``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import ClassVar, List, Optional

from zeropoint_agent.inode import INode, NodeResult
from zeropoint_agent.nodes._systemd import SystemdError, SystemdUnits
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw._graph import field, own_output
from zeropoint_agent.nodes.hw.filesystem import (
    FilesystemError,
    FilesystemResult,
    ManagedFilesystem,
    Probe,
    boot_device,
    boot_wipe_unit,
    check_label,
    fingerprint,
    probe,
    relabel,
    replacement_gate,
    restore_boot_references,
    wipe_script,
    zeropoint_uuid,
    zeropoint_uuid_owner,
)
from zeropoint_agent.nodes.hw.partition import PartitionResult

logger = logging.getLogger(__name__)


@dataclass
class BtrfsFilesystem(ManagedFilesystem, INode[PartitionResult, FilesystemResult]):
    """Btrfs whose filesystem UUID carries this node's fingerprint."""

    BLKID_TYPE: ClassVar[str] = "btrfs"
    UNIT_PREFIX: ClassVar[str] = "zeropoint-btrfs-wipe-"
    REPLACE_PREFIX: ClassVar[str] = "zeropoint-btrfs-replace-"
    creation_confirmation: ClassVar[str] = (
        "Erases everything on the parent partition and formats it as "
        "Btrfs. Resolve replaces any existing contents without asking again."
    )
    # Node-owned systemd integration; tests replace it with a sandbox.
    systemd: ClassVar[SystemdUnits] = SystemdUnits()

    # Labels hold at most LABEL_MAX bytes. LABEL_ONLINE: the label tool
    # relabels a mounted filesystem online.
    LABEL_MAX: ClassVar[int] = 255
    LABEL_ONLINE: ClassVar[bool] = True

    # Declared label, converged in place. None or "" declares no label:
    # the existing label is left untouched, never cleared.
    label: Optional[str] = None

    def native_id(self, fp: int) -> str:
        """Native identifier carrying ``fp``, as ``blkid`` reports it."""
        return zeropoint_uuid(fp)

    def owner(self, native_id: Optional[str]) -> Optional[int]:
        """Fingerprint encoded in ``native_id``, or None if not Zeropoint's."""
        return zeropoint_uuid_owner(native_id)

    def create_command(self, device: str, fp: int) -> List[str]:
        command = ["mkfs.btrfs", "-q", "-U", self.native_id(fp)]
        if self.label:
            command += ["-L", self.label]
        return [*command, device]

    def label_command(self, device: str, label: str) -> List[str]:
        """Native in-place relabel command; never reformats."""
        return ["btrfs", "filesystem", "label", device, label]

    def _fingerprint(self) -> int:
        if not self.id:
            raise FilesystemError("BtrfsFilesystem node has no identity")
        return fingerprint(self.id)

    def _established(self, current: Probe, fp: int) -> bool:
        """The invariant holds: this kind, carrying this node's fingerprint."""
        return (
            current.type == self.BLKID_TYPE
            and self.owner(current.uuid) == fp
        )

    def _previously_established(self, fp: int) -> bool:
        return field(own_output(self), "fingerprint") == f"{fp:08x}"

    def wipe_unit_name(self) -> str:
        return f"{self.UNIT_PREFIX}{self._fingerprint():08x}.service"

    def replace_unit_name(self) -> str:
        return f"{self.REPLACE_PREFIX}{self._fingerprint():08x}.service"

    def resolve(self, input: PartitionResult) -> NodeResult[FilesystemResult]:
        result = FilesystemResult(
            filesystem=self.BLKID_TYPE,
            stable_id=input.stable_id,
            device_path=input.device_path,
            label=self.label,
        )
        try:
            fp = self._fingerprint()
            result.fingerprint = f"{fp:08x}"
            check_label(self.label, self.LABEL_MAX, "Btrfs")
            device = input.device_path or _ops.device_for(input.stable_id)
            if not device:
                return NodeResult.failed(
                    f"partition not found: {input.stable_id}", result,
                )
            result.device_path = device
            # The filesystem is desired: cancel any wipe scheduled by an
            # earlier, interrupted removal.
            self.systemd.remove(self.wipe_unit_name())

            current = probe(device)
            if not self._established(current, fp):
                if current.type is not None:
                    # The confirmed declaration authorizes replacing prior
                    # contents; only system-safety preconditions apply.
                    gate = replacement_gate(
                        owner=f"{fp:08x}", device=device, input=input,
                        current=current, systemd=self.systemd,
                        unit=self.replace_unit_name(),
                        description=(
                            f"Zeropoint: clear {device} for Btrfs "
                            f"filesystem of {self.id}"
                        ),
                    )
                    if gate.error:
                        return NodeResult.failed(gate.error, result)
                    if not gate.ready:
                        return NodeResult.pending_reboot(result)
                    if self._previously_established(fp):
                        logger.warning(
                            "%s: drift on %s (found %r %r); re-establishing "
                            "Btrfs", self.id, device, current.type,
                            current.uuid,
                        )
                    wipe = _ops.run(["wipefs", "-a", device], timeout=120)
                    if not wipe.ok:
                        return NodeResult.failed(
                            f"clearing {device} failed "
                            f"(exit {wipe.returncode}): {wipe.stderr}",
                            result,
                        )
                operation = _ops.run(
                    self.create_command(device, fp), timeout=600,
                )
                if not operation.ok:
                    return NodeResult.failed(
                        f"creating Btrfs on {device} failed "
                        f"(exit {operation.returncode}): {operation.stderr}",
                        result,
                    )
                current = probe(device)
                if not self._established(current, fp):
                    return NodeResult.failed(
                        f"created Btrfs on {device}, but it reads back as "
                        f"{current.type!r} {current.uuid!r}, not fingerprint "
                        f"{fp:08x}",
                        result,
                    )
            if self.label and current.label != self.label:
                current = relabel(
                    device, current, self.label,
                    self.label_command(device, self.label),
                    online=self.LABEL_ONLINE, kind="Btrfs",
                )
            # Established: any replacement scheduled for boot is done.
            self.systemd.remove(self.replace_unit_name())
        except (FilesystemError, SystemdError, OSError) as error:
            return NodeResult.failed(str(error), result)
        result.uuid = current.uuid
        result.label = current.label
        return NodeResult.success(result)

    def remove(self, input: PartitionResult) -> NodeResult[FilesystemResult]:
        try:
            # A boot-config reload that timed out earlier is completed first.
            self.systemd.reload_if_needed()
            unit = self.wipe_unit_name()
            fp = self._fingerprint()
            device = input.device_path or _ops.device_for(input.stable_id)
            current = probe(device) if device else Probe()
            if (
                current.type != self.BLKID_TYPE
                or self.owner(current.uuid) != fp
            ):
                # Absent, already wiped, or never established: nothing to
                # remove. Withdraw a replacement still waiting for boot and
                # re-enable the boot entries it disabled for that media.
                self.systemd.remove(unit)
                self.systemd.remove(self.replace_unit_name())
                restored = restore_boot_references(f"{fp:08x}", current)
                if restored:
                    self.systemd.request_reload()
                return NodeResult.success()
            self.systemd.ensure(unit, boot_wipe_unit(
                f"Zeropoint: wipe Btrfs filesystem of {self.id}",
                wipe_script(
                    boot_device(input, device), self.BLKID_TYPE, current.uuid,
                ),
            ))
        except (FilesystemError, SystemdError, OSError) as error:
            return NodeResult.failed(str(error))
        return NodeResult.pending_reboot()
