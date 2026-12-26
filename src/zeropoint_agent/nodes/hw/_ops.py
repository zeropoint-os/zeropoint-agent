"""Audited operating-system operations for hardware graph nodes."""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from typing import List, Optional

from zeropoint_agent.nodes._process import run_bounded

logger = logging.getLogger(__name__)

BY_ID_DIR = "/dev/disk/by-id"


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run(
    cmd: List[str],
    *,
    input_text: Optional[str] = None,
    timeout: int = 120,
) -> RunResult:
    logger.info("hw op: %s", " ".join(cmd))
    # Own process group: a timeout kills the whole tree (mkfs, sfdisk...)
    # before TimeoutExpired reaches the caller.
    proc = run_bounded(cmd, timeout, input_text=input_text)
    if proc.not_found:
        raise FileNotFoundError(proc.stderr)
    if proc.timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout, proc.stdout, proc.stderr)
    return RunResult(
        returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr,
    )


def by_id_path(stable_id: str) -> str:
    return f"{BY_ID_DIR}/{stable_id}"


def device_for(stable_id: str) -> Optional[str]:
    if not stable_id:
        return None
    if stable_id.startswith("/dev/") and os.path.exists(stable_id):
        return os.path.realpath(stable_id)
    path = by_id_path(stable_id)
    if os.path.exists(path):
        return os.path.realpath(path)
    fallback = f"/dev/{stable_id}"
    return os.path.realpath(fallback) if os.path.exists(fallback) else None


def is_mounted(mountpoint: str) -> bool:
    if not mountpoint:
        return False
    target = os.path.realpath(mountpoint)
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as mounts:
            return any(
                len(parts := line.split()) >= 2
                and os.path.realpath(parts[1]) == target
                for line in mounts
            )
    except OSError:
        return False


def create_partition(
    disk_device: str,
    size_mb: int,
    part_type: str,
    label: Optional[str] = None,
) -> RunResult:
    del label
    size_spec = f"{size_mb}M" if size_mb and size_mb > 0 else ""
    return run(
        ["sfdisk", "--append", disk_device],
        input_text=f",{size_spec},{part_type}\n",
    )


def delete_partition(disk_device: str, number: int) -> RunResult:
    return run(
        ["sfdisk", "--delete", disk_device, str(number)],
        timeout=120,
    )


def settle() -> None:
    for command in (["partprobe"], ["udevadm", "settle"]):
        try:
            run(command, timeout=30)
        except (FileNotFoundError, subprocess.TimeoutExpired) as error:
            logger.warning("settle step %s skipped: %s", command[0], error)


def mount(device: str, mountpoint: str, options: str = "defaults") -> RunResult:
    os.makedirs(mountpoint, exist_ok=True)
    command = ["mount"]
    if options:
        command += ["-o", options]
    return run([*command, device, mountpoint], timeout=60)


def umount(mountpoint: str) -> RunResult:
    return run(["umount", mountpoint], timeout=60)
