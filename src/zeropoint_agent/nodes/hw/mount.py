"""ManagedMount — a declared mount, realized as a node-owned systemd unit.

Mounts follow the same split as filesystems. ``ManagedMount`` is an explicit
desired-state node for one mountpoint; its parent may be a managed filesystem
kind or a read-only ``DiscoveredFilesystem``. Declaring it manages the mount
only: it never formats, adopts, or writes to the filesystem.

The node owns exactly one systemd ``.mount`` unit, named by systemd's path
escaping of ``mountpoint`` (as systemd requires) and identifying the
filesystem by its stable native identifier. The unit's first line is a
marker carrying this node's identity and fingerprint; that marker is how the
node recognizes its own unit.

``resolve`` atomically installs the exact unit (replacing any other unit for
that mountpoint, since declaring the node is intent to manage it), enables it,
starts it when unmounted, remounts or restarts only when the live mount
drifts, and then verifies the live state with ``findmnt``. ``remove`` stops
and deletes the unit only while it still carries this node's marker; a unit
someone else has since put in its place is left alone.

Observed mounts are ``DiscoveredMount`` nodes
(:mod:`zeropoint_agent.nodes.hw.discovered`), which never change the system.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
from dataclasses import dataclass
from typing import ClassVar, List, Optional

from zeropoint_agent.inode import INode, NodeResult
from zeropoint_agent.nodes._systemd import (
    SystemdError,
    SystemdTimeout,
    SystemdUnits,
    subprocess_timeout,
)
from zeropoint_agent.nodes.hw import _ops
from zeropoint_agent.nodes.hw.filesystem import FilesystemResult

logger = logging.getLogger(__name__)

MARKER_PREFIX = "# zeropoint-managed-mount:"

# fstab/mount(8) options that never appear among a live mount's options.
_NON_KERNEL_OPTIONS = frozenset({
    "defaults", "auto", "noauto", "nofail", "user", "users", "nouser",
    "owner", "group", "_netdev",
})


@dataclass
class MountResult:
    mountpoint: str
    stable_id: str = ""
    device_path: str = ""
    options: str = "defaults"
    uuid: Optional[str] = None
    filesystem: str = ""
    unit: str = ""


@dataclass
class LiveMount:
    """The authoritative live mount at a target, as ``findmnt`` reports it."""

    target: str
    source: str = ""
    fstype: str = ""
    options: str = ""
    uuid: str = ""

    @property
    def option_set(self) -> set:
        return {option for option in self.options.split(",") if option}


def findmnt(target: str) -> Optional[LiveMount]:
    """The visible (top-most) mount at exactly ``target``, or ``None``."""
    result = _ops.run(
        ["findmnt", "--json", "--mountpoint", target,
         "--output", "TARGET,SOURCE,FSTYPE,OPTIONS,UUID"],
        timeout=30,
    )
    if result.returncode == 1 and not result.stdout:
        return None
    if not result.ok:
        raise RuntimeError(
            f"findmnt {target} failed (exit {result.returncode}): "
            f"{result.stderr}"
        )
    filesystems = json.loads(result.stdout or "{}").get("filesystems") or []
    if not filesystems:
        return None
    top = filesystems[-1]
    return LiveMount(
        target=top.get("target") or "",
        source=top.get("source") or "",
        fstype=top.get("fstype") or "",
        options=top.get("options") or "",
        uuid=top.get("uuid") or "",
    )


def required_options(options: str) -> List[str]:
    """Declared options that must be visible on the live mount."""
    declared = [option.strip() for option in options.split(",")]
    required = [
        option for option in declared
        if option and option not in _NON_KERNEL_OPTIONS
        and not option.startswith(("x-", "comment="))
    ]
    if "ro" not in required and "rw" not in required:
        required.append("rw")
    return required


@dataclass
class ManagedMount(INode[FilesystemResult, MountResult]):
    mountpoint: str
    options: str = "defaults"
    # Seconds each systemctl operation may take (mounting a slow USB disk can
    # be slow); -1 waits indefinitely.
    timeout: float = 90.0

    # Node-owned systemd integration and the live-state probe; tests replace
    # both with sandboxes.
    systemd: ClassVar[SystemdUnits] = SystemdUnits()
    observe: ClassVar = staticmethod(findmnt)

    # -- identity and unit ------------------------------------------------

    def unit_name(self) -> str:
        return self.systemd.mount_unit_name(self.mountpoint)

    def _units(self) -> SystemdUnits:
        return self.systemd.with_timeout(self.timeout)

    def marker(self) -> str:
        identity = self.id or ""
        digest = hashlib.sha256(
            f"zeropoint/mount/{identity}".encode()
        ).hexdigest()[:8]
        return f"{MARKER_PREFIX} node={identity} fingerprint={digest}"

    def unit_content(self, input: FilesystemResult) -> str:
        return (
            f"{self.marker()}\n"
            "[Unit]\n"
            f"Description=Zeropoint mount {self.mountpoint}\n"
            "\n"
            "[Mount]\n"
            f"What=/dev/disk/by-uuid/{input.uuid}\n"
            f"Where={self.mountpoint}\n"
            f"Type={input.filesystem}\n"
            f"Options={self.options or 'defaults'}\n"
            "\n"
            "[Install]\n"
            "WantedBy=local-fs.target\n"
        )

    def owns(self, content: Optional[str]) -> bool:
        return bool(content) and content.splitlines()[0] == self.marker()

    def _invalid(self, input: Optional[FilesystemResult]) -> Optional[str]:
        if not self.id:
            return "ManagedMount node has no identity"
        target = self.mountpoint
        if (
            not target.startswith("/")
            or posixpath.normpath(target) != target
            or target == "/"
        ):
            return f"mountpoint must be a normalized absolute path: {target!r}"
        for value in (target, self.options, self.id):
            if "\n" in value or "\r" in value:
                return "mount configuration must be a single line"
        if " " in self.options:
            return f"mount options must not contain spaces: {self.options!r}"
        try:
            subprocess_timeout(self.timeout)
        except (TypeError, ValueError) as error:
            return str(error)
        if input is not None:
            if not input.uuid:
                return (
                    "parent filesystem has no stable native identifier; "
                    "it cannot be mounted by identity"
                )
            if not input.filesystem:
                return "parent filesystem type is unknown"
        return None

    # -- convergence ------------------------------------------------------

    def _drift(
        self, live: Optional[LiveMount], input: FilesystemResult,
    ) -> Optional[str]:
        if live is None:
            return f"{self.mountpoint} is not mounted"
        if live.target != self.mountpoint:
            return f"live mount target {live.target} != {self.mountpoint}"
        if live.uuid.lower() != (input.uuid or "").lower():
            return (
                f"{self.mountpoint} mounts filesystem {live.uuid or '?'} "
                f"({live.source}), expected {input.uuid}"
            )
        if live.fstype != input.filesystem:
            return (
                f"{self.mountpoint} is mounted as {live.fstype}, "
                f"expected {input.filesystem}"
            )
        missing = [
            option for option in required_options(self.options)
            if option not in live.option_set
        ]
        if missing:
            return (
                f"{self.mountpoint} lacks mount options {','.join(missing)} "
                f"(live: {live.options})"
            )
        return None

    def _result(self, input: FilesystemResult, unit: str) -> MountResult:
        return MountResult(
            mountpoint=self.mountpoint,
            stable_id=input.stable_id,
            device_path=input.device_path,
            options=self.options,
            uuid=input.uuid,
            filesystem=input.filesystem,
            unit=unit,
        )

    def _converged(self, input: FilesystemResult, units: SystemdUnits,
                   unit: str) -> Optional[str]:
        """Why the authoritative state is not converged, or None."""
        if units.read(unit) != self.unit_content(input):
            return f"unit {unit} is not installed as declared"
        if unit in units.pending_reload():
            return f"unit {unit} is not yet loaded (daemon-reload pending)"
        if not units.is_enabled(unit):
            return f"unit {unit} is not enabled"
        return self._drift(self.observe(self.mountpoint), input)

    def resolve(self, input: FilesystemResult) -> NodeResult[MountResult]:
        invalid = self._invalid(input)
        if invalid:
            return NodeResult.failed(invalid)
        unit = self.unit_name()
        result = self._result(input, unit)
        units = self._units()
        try:
            previous = units.read(unit)
            if previous is not None and not self.owns(previous):
                logger.warning(
                    "replacing unit %s for %s: it is not managed by %s",
                    unit, self.mountpoint, self.id,
                )
            units.install(unit, self.unit_content(input))
            # Also reloads after an earlier write whose reload timed out.
            units.reload_if_needed()
            units.enable(unit)

            live = self.observe(self.mountpoint)
            if live is None:
                units.start(unit)
            elif (
                live.uuid.lower() != (input.uuid or "").lower()
                or live.fstype != input.filesystem
            ):
                units.restart(unit)
            elif self._drift(live, input):
                # Same filesystem, wrong options: remount in place.
                units.reload(unit)
            else:
                return NodeResult.success(result)
            drift = self._drift(self.observe(self.mountpoint), input)
        except SystemdTimeout as timeout:
            return self._after_timeout(timeout, input, units, unit, result)
        except (SystemdError, OSError, RuntimeError, ValueError) as error:
            return NodeResult.failed(str(error), result)
        if drift:
            return NodeResult.failed(
                f"mount did not converge: {drift}", result,
            )
        return NodeResult.success(result)

    def _after_timeout(
        self,
        timeout: SystemdTimeout,
        input: FilesystemResult,
        units: SystemdUnits,
        unit: str,
        result: MountResult,
    ) -> NodeResult[MountResult]:
        """An operation timed out: decide from authoritative state.

        Nothing is repeated here; mounting is not destructive, and the next
        Resolve re-runs the idempotent convergence if needed.
        """
        try:
            pending = self._converged(input, units, unit)
        except (SystemdError, OSError, RuntimeError, ValueError) as error:
            pending = f"state unreadable: {error}"
        if pending is None:
            logger.warning(
                "%s: %s, but the mount is converged", self.id, timeout,
            )
            return NodeResult.success(result)
        return NodeResult.failed(
            f"timeout: {timeout}; not converged ({pending}); a retry "
            "resumes safely",
            result,
        )

    def remove(self, input: FilesystemResult) -> NodeResult[MountResult]:
        invalid = self._invalid(None)
        if invalid:
            return NodeResult.failed(invalid)
        unit = self.unit_name()
        units = self._units()
        try:
            content = units.read(unit)
            if content is not None and not self.owns(content):
                # Someone replaced our unit; that mount is not ours to undo.
                logger.info(
                    "leaving %s: it is no longer managed by %s",
                    unit, self.id,
                )
                return NodeResult.success()
            if content is not None:
                units.stop(unit)
                units.remove(unit)
            # Without our unit, unmount only our filesystem (a crash may have
            # left it mounted); never another mount at this target.
            if self._ours_mounted(input):
                operation = _ops.umount(self.mountpoint)
                if not operation.ok:
                    return NodeResult.failed(
                        f"umount failed (exit {operation.returncode}): "
                        f"{operation.stderr}"
                    )
        except SystemdTimeout as timeout:
            try:
                content = units.read(unit)
                done = (
                    (content is None or not self.owns(content))
                    and not self._ours_mounted(input)
                )
            except (SystemdError, OSError, RuntimeError, ValueError):
                done = False
            if done:
                logger.warning("%s: %s, but the mount is removed",
                               self.id, timeout)
                return NodeResult.success()
            return NodeResult.failed(
                f"timeout: {timeout}; removal not complete; a retry "
                "resumes safely"
            )
        except (SystemdError, OSError, RuntimeError, ValueError) as error:
            return NodeResult.failed(str(error))
        return NodeResult.success()

    def _ours_mounted(self, input: FilesystemResult) -> bool:
        live = self.observe(self.mountpoint)
        return bool(
            live is not None and input.uuid
            and live.uuid.lower() == input.uuid.lower()
        )
