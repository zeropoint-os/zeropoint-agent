"""Bounded subprocesses that never leave orphans behind.

``subprocess.run(timeout=...)`` kills only the direct child. Tools such as
``update-initramfs``/``mkinitramfs``, ``update-grub`` or apt fork helpers
that are then re-parented to PID 1 and keep writing after the caller gave
up. :func:`run_bounded` instead starts every command in its own session
(process group) and, on timeout, terminates the whole group: ``SIGTERM``,
a grace period, then ``SIGKILL``, and reaps the child before returning.

Helpers that deliberately start a new session themselves (daemons) leave the
group and are outside any caller's control; boot/package tools do not.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Optional, Sequence

logger = logging.getLogger(__name__)

INFINITE = -1
TERM_GRACE = 10.0
TIMEOUT_EXIT = 124


@dataclass
class BoundedResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    not_found: bool = False


def subprocess_timeout(timeout: Optional[float]) -> Optional[float]:
    """``None``/``-1`` mean no limit; otherwise positive seconds."""
    if timeout is None or timeout == INFINITE:
        return None
    if timeout <= 0:
        raise ValueError(
            f"timeout must be positive seconds or -1 (infinite): {timeout!r}"
        )
    return float(timeout)


def _signal_group(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Zombies still count for killpg(0); they are dead for our purposes.
    for pid in os.listdir("/proc") if os.path.isdir("/proc") else ():
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if int(fields[2]) == pgid and fields[0] != "Z":
            return True
    return False


def terminate_group(process: subprocess.Popen,
                    grace: Optional[float] = None) -> None:
    """TERM the process group, KILL whatever outlives ``grace``, reap."""
    grace = TERM_GRACE if grace is None else grace
    pgid = process.pid
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if process.poll() is not None and not _group_alive(pgid):
            break
        time.sleep(0.05)
    else:
        _signal_group(pgid, signal.SIGKILL)
    # The leader is always reaped; its children belong to init once it dies
    # but stay in the group, so a final KILL reaches every one of them.
    _signal_group(pgid, signal.SIGKILL)
    process.wait()


def run_bounded(command: Sequence[str], timeout: Optional[float] = None,
                env: Optional[dict] = None, *,
                grace: Optional[float] = None,
                input_text: Optional[str] = None) -> BoundedResult:
    """Run ``command``; on timeout kill its whole process tree.

    Returns exit 124 with ``timed_out=True`` after the tree is gone. A
    missing executable is exit 127.
    """
    limit = subprocess_timeout(timeout)
    grace = TERM_GRACE if grace is None else grace
    try:
        process = subprocess.Popen(
            list(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=(subprocess.PIPE if input_text is not None
                   else subprocess.DEVNULL),
            text=True, start_new_session=True,
            env={**os.environ, **(env or {})} if env is not None else None,
        )
    except FileNotFoundError as error:
        return BoundedResult(127, "", str(error), not_found=True)
    try:
        stdout, stderr = process.communicate(input=input_text, timeout=limit)
    except subprocess.TimeoutExpired:
        logger.warning("%s exceeded %ss; terminating its process group",
                       command[0], f"{limit:g}")
        terminate_group(process, grace)
        try:
            stdout, stderr = process.communicate(timeout=grace)
        except (subprocess.TimeoutExpired, ValueError):
            stdout, stderr = "", ""
        return BoundedResult(
            TIMEOUT_EXIT, (stdout or "").strip(),
            ((stderr or "").strip() + "\n" if stderr else "")
            + f"{command[0]} timed out after {limit:g}s (process tree "
              "terminated)",
            timed_out=True,
        )
    except BaseException:
        terminate_group(process, grace)
        raise
    return BoundedResult(
        process.returncode, (stdout or "").strip(), (stderr or "").strip(),
    )
