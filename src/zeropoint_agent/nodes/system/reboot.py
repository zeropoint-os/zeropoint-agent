"""Reboot — reboots the host for one explicit request, verified by boot ID.

An explicit reboot request (``POST /api/reboot``) is the user's
authorization to reboot now. The API records the request ID and the boot ID
the request was made in; the node succeeds only once the kernel boot ID
differs from it.

Scheduling bypasses logind and its inhibitors on purpose. ``systemctl
reboot`` asks logind, which honours *delay* inhibitors (unattended-upgrades
holds one) and on the physical target never produced a reboot job. Instead
the node's own transient unit enqueues the manager job directly::

    systemctl start --no-block --job-mode=replace-irreversibly reboot.target

That is an ordinary, clean shutdown transaction: services still stop in
order (unattended-upgrades' own stop logic still protects a running dpkg),
but no inhibitor can hold or cancel it. The unit starts two seconds later so
the Resolve can persist PENDING_REBOOT first, keeps ``RemainAfterExit`` so
its outcome stays inspectable for this boot, and is named after the request
so repeated same-boot resolves reuse it instead of creating more units.

Same-boot re-entry reads authoritative systemd state and never guesses:
  - reboot job queued, or the unit's timer/service still pending: pending;
  - unit failed, or it ran but no reboot job exists: ERROR with details;
  - nothing scheduled yet: schedule, then confirm the timer or job exists
    before returning PENDING_REBOOT.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Dict, Optional, Sequence

from zeropoint_agent.inode import INode, NodeResult
from zeropoint_agent.nodes._process import run_bounded
from zeropoint_agent.nodes._systemd import CommandResult

BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
UNIT_PREFIX = "zeropoint-reboot-"
REBOOT_COMMAND = (
    "/usr/bin/systemctl", "start", "--no-block",
    "--job-mode=replace-irreversibly", "reboot.target",
)
COMMAND_TIMEOUT = 30


def current_boot_id() -> str:
    try:
        return Path(BOOT_ID_PATH).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


class RebootHost:
    """systemd and boot-ID access, replaceable in tests."""

    def boot_id(self) -> str:
        return current_boot_id()

    def run(self, command: Sequence[str]) -> CommandResult:
        # Own process group: a timeout kills the whole tree.
        process = run_bounded(command, COMMAND_TIMEOUT)
        return CommandResult(
            process.returncode, process.stdout, process.stderr,
        )


@dataclass
class RebootResult:
    request_id: str
    requested_boot_id: str
    current_boot_id: str
    scheduled: bool = False
    unit: str = ""


@dataclass
class Reboot(INode[None, RebootResult]):
    request_id: str = ""
    requested_boot_id: str = ""

    host: ClassVar[RebootHost] = RebootHost()

    def unit_name(self) -> str:
        return f"{UNIT_PREFIX}{self.request_id[:12]}"

    def _show(self, unit: str, *properties: str) -> Dict[str, str]:
        result = self.host.run([
            "systemctl", "show", unit,
            *(f"--property={name}" for name in properties),
        ])
        values = {}
        for line in result.stdout.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key] = value
        return values

    def _reboot_job_queued(self) -> bool:
        job = self._show("reboot.target", "Job").get("Job", "")
        return job not in {"", "0"}

    def _state(self) -> str:
        """``pending``, ``ran``, ``failed:<detail>`` or ``absent``."""
        unit = self.unit_name()
        service = self._show(
            f"{unit}.service",
            "LoadState", "ActiveState", "Result", "ExecMainStatus",
        )
        timer = self._show(f"{unit}.timer", "LoadState", "ActiveState")
        if service.get("ActiveState") == "failed" or service.get(
            "Result", "success",
        ) not in {"", "success"}:
            return (
                f"failed:{unit}.service {service.get('Result', 'failed')} "
                f"(exit {service.get('ExecMainStatus', '?')})"
            )
        if service.get("ActiveState") == "active":
            return "ran"
        if (
            service.get("ActiveState") == "activating"
            or timer.get("ActiveState") == "active"
        ):
            return "pending"
        return "absent"

    def resolve(self, input) -> NodeResult[RebootResult]:
        current = self.host.boot_id()
        result = RebootResult(
            request_id=self.request_id,
            requested_boot_id=self.requested_boot_id,
            current_boot_id=current,
            unit=self.unit_name() if self.request_id else "",
        )
        if not self.request_id:
            return NodeResult.success(result)
        if not self.requested_boot_id or not current:
            return NodeResult.failed(
                "cannot verify the reboot: the requesting or current boot ID "
                "is unknown", result,
            )
        if current != self.requested_boot_id:
            result.scheduled = True
            return NodeResult.success(result)

        if self._reboot_job_queued():
            result.scheduled = True
            return NodeResult.pending_reboot(result)
        state = self._state()
        if state.startswith("failed:"):
            return NodeResult.failed(
                f"reboot scheduling failed: {state[len('failed:'):]}; see "
                f"journalctl -u {self.unit_name()}.service", result,
            )
        if state == "ran":
            return NodeResult.failed(
                f"{self.unit_name()}.service enqueued the reboot, but no "
                "reboot job is active and the boot has not changed; "
                "something cancelled it. Request the reboot again.", result,
            )
        if state == "pending":
            result.scheduled = True
            return NodeResult.pending_reboot(result)

        scheduled = self.host.run([
            "systemd-run",
            f"--unit={self.unit_name()}",
            "--description=Zeropoint requested reboot",
            "--on-active=2s",
            "--timer-property=AccuracySec=100ms",
            "--property=RemainAfterExit=yes",
            *REBOOT_COMMAND,
        ])
        confirmed: Optional[str] = None
        if self._reboot_job_queued():
            confirmed = "job"
        else:
            state = self._state()
            if state in {"pending", "ran"}:
                confirmed = state
            elif state.startswith("failed:"):
                return NodeResult.failed(
                    f"reboot scheduling failed: {state[len('failed:'):]}",
                    result,
                )
        if confirmed is None:
            detail = scheduled.stderr or scheduled.stdout or (
                f"exit {scheduled.returncode}"
            )
            return NodeResult.failed(
                f"failed to schedule reboot: {detail}", result,
            )
        result.scheduled = True
        return NodeResult.pending_reboot(result)

    def remove(self, input) -> NodeResult[RebootResult]:
        return NodeResult.success()
