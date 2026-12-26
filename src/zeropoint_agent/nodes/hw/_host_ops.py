"""Neutral serialisation and budgeting of host package/boot-artifact work.

Driver nodes install packages and regenerate boot artifacts (initramfs,
``grub.cfg``, ``grubenv``) on hosts where apt's daily timers, an operator or
a previous agent run may already be doing the same, sometimes for a long
time on slow (USB) media. This module lets a node:

* bound one *overall* operation (lock waits + apt/dpkg + initramfs + GRUB)
  by a single timeout, ``-1`` meaning no limit;
* serialise every Zeropoint package/boot-artifact writer through one
  cross-process, cross-thread host lock, and wait for *external* writers
  (apt/dpkg locks, running ``update-initramfs``/``mkinitramfs``/
  ``update-grub``/``grub-mkconfig``) before writing;
* wait for apt/dpkg locks before reading policy or package state, so reads
  never race a mutating dpkg run, and re-read if a writer started meanwhile;
* finish an interrupted dpkg run (``dpkg --configure -a``) before installing;
* get a typed, retry-safe :class:`HostOperationTimeout` naming the operation
  and timeout instead of an uncaught exception or a misleading
  "unsupported".

Nothing here knows about nodes, Resolve or Core.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import math
import os
import struct
import threading
import time
from typing import Callable, Iterator, List, Optional, Sequence

logger = logging.getLogger(__name__)

# Slow (USB) roots: apt daily runs, kernel installs and initramfs builds
# can each take tens of minutes.
DEFAULT_OPERATION_TIMEOUT = 7200.0
INFINITE = -1
# apt reads this as an int; "infinite" becomes a value no run will reach.
_APT_FOREVER = 2 ** 31 - 1
POLL_INTERVAL = 5.0

LOCK_PATHS = (
    "/var/lib/dpkg/lock-frontend",
    "/var/lib/dpkg/lock",
    "/var/lib/apt/lists/lock",
    "/var/cache/apt/archives/lock",
)
_LOCK_BUSY = (
    "Could not get lock",
    "Unable to acquire the dpkg frontend lock",
    "Unable to lock the administration directory",
    "dpkg frontend lock was locked by another process",
)
# Programs that rewrite boot artifacts (``comm`` is truncated to 15 chars,
# so match the command line instead).
BOOT_WRITERS = frozenset({
    "update-initramfs", "mkinitramfs", "update-grub", "grub-mkconfig",
    "grub-editenv", "grub-set-default", "grub-reboot",
})


class HostOperationError(RuntimeError):
    """A package/boot operation failed; the message is actionable."""


class HostOperationTimeout(HostOperationError):
    """A package/boot operation did not finish within its timeout.

    Nothing was half-done by Zeropoint that a retry cannot finish: a retry
    waits for the locks again, finishes interrupted dpkg work and re-runs
    idempotent boot-artifact generation.
    """

    def __init__(self, operation: str, timeout: float, detail: str = ""):
        self.operation = operation
        self.timeout = timeout
        limit = "no limit" if timeout == INFINITE else f"{timeout:g}s"
        super().__init__(
            f"{operation} timed out (operation timeout {limit})"
            + (f": {detail}" if detail else "")
            + "; retrying is safe once apt/dpkg and boot tools are idle"
        )


class InvalidOperationTimeout(HostOperationError, ValueError):
    pass


def validate_timeout(timeout: float) -> float:
    if timeout == INFINITE:
        return INFINITE
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or timeout <= 0):
        raise InvalidOperationTimeout(
            f"operation timeout must be positive seconds or -1 (infinite): "
            f"{timeout!r}"
        )
    return float(timeout)


def lock_holders(paths: Sequence[str] = LOCK_PATHS) -> List[str]:
    """Locks currently held, as ``"<path> (pid N)"``, without taking them.

    Uses ``F_GETLK`` so probing never blocks or delays apt/dpkg. A lock file
    that is missing or unreadable is treated as free.
    """
    held = []
    for path in paths:
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            continue
        try:
            probe = struct.pack("hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
            answer = fcntl.fcntl(fd, fcntl.F_GETLK, probe)
            kind, _, _, _, pid = struct.unpack("hhqqi4x", answer)
            if kind != fcntl.F_UNLCK:
                held.append(f"{path} (pid {pid})")
        except OSError:
            pass
        finally:
            os.close(fd)
    return held


def boot_writer_processes(proc: str = "/proc") -> List[str]:
    """Running boot-artifact writers, as ``"<program> (pid N)"``.

    Includes orphans left by an earlier run: they are still writing.
    """
    found = []
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as handle:
                argv = handle.read().split(b"\0")
            with open(os.path.join(proc, pid, "stat"), encoding="utf-8") as h:
                state = h.read().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            continue
        if state == "Z":
            continue
        # Scripts run as ``/bin/sh /usr/sbin/update-initramfs ...``.
        for arg in argv[:2]:
            name = os.path.basename(arg.decode(errors="replace"))
            if name in BOOT_WRITERS:
                found.append(f"{name} (pid {pid})")
                break
    return found


class HostOperations:
    """Budgets and serialises package/boot-artifact work for one host."""

    def __init__(
        self,
        run: Callable[..., object],
        *,
        timeout: float = DEFAULT_OPERATION_TIMEOUT,
        locks: Callable[[], List[str]] = lock_holders,
        boot_writers: Callable[[], List[str]] = boot_writer_processes,
        lock_path: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        poll_interval: float = POLL_INTERVAL,
    ):
        self.run = run
        self.timeout = validate_timeout(timeout)
        self.locks = locks
        self.boot_writers = boot_writers
        self.lock_path = lock_path
        self.clock = clock
        self.sleep = sleep
        self.poll_interval = poll_interval
        # Budgets and lock ownership are per thread: Resolve runs
        # independent commands concurrently.
        self._local = threading.local()

    # -- budget --------------------------------------------------------------

    @property
    def _deadline(self) -> Optional[float]:
        return getattr(self._local, "deadline", None)

    @property
    def _budget(self) -> Optional[float]:
        return getattr(self._local, "budget", None)

    @contextlib.contextmanager
    def operation(self, timeout: Optional[float] = None) -> Iterator[None]:
        """One overall budget for every step inside the block."""
        budget = validate_timeout(self.timeout if timeout is None else timeout)
        outer = (self._deadline, self._budget)
        self._local.budget = budget
        self._local.deadline = (math.inf if budget == INFINITE
                                else self.clock() + budget)
        try:
            yield
        finally:
            self._local.deadline, self._local.budget = outer

    @contextlib.contextmanager
    def _step(self) -> Iterator[None]:
        if self._deadline is None:
            with self.operation():
                yield
        else:
            yield

    def _remaining(self) -> float:
        return self._deadline - self.clock()

    def subprocess_timeout(self, operation: str) -> Optional[float]:
        """Seconds left for one command (``None``: no limit)."""
        remaining = self._remaining()
        if remaining == math.inf:
            return None
        if remaining <= 0:
            raise HostOperationTimeout(operation, self._budget)
        return remaining

    # -- waiting -------------------------------------------------------------

    def _wait(self, operation: str, probe: Callable[[], List[str]],
              what: str) -> None:
        announced = False
        while True:
            held = probe()
            if not held:
                return
            remaining = self._remaining()
            if remaining <= 0:
                raise HostOperationTimeout(
                    operation, self._budget,
                    f"waiting for {what} held by " + ", ".join(held),
                )
            if not announced:
                logger.info("%s waiting for %s (held: %s)",
                            operation, what, ", ".join(held))
                announced = True
            self.sleep(min(self.poll_interval, remaining))

    def wait_idle(self, operation: str) -> None:
        """Block until no apt/dpkg lock is held, within the budget."""
        self._wait(operation, self.locks, "apt/dpkg")

    def _external_writers(self) -> List[str]:
        return self.locks() + self.boot_writers()

    @contextlib.contextmanager
    def exclusive(self, operation: str) -> Iterator[None]:
        """Sole writer of packages and boot artifacts on this host.

        Takes the Zeropoint host lock (re-entrant per thread; shared by every
        node, thread and agent process) and then waits until no external
        apt/dpkg or boot-artifact writer is running, all within the budget.
        """
        local = self._local
        if getattr(local, "exclusive_depth", 0):
            local.exclusive_depth += 1
            try:
                yield
            finally:
                local.exclusive_depth -= 1
            return
        with self._step():
            fd = self._acquire(operation)
            local.exclusive_depth = 1
            try:
                self._wait(operation, self._external_writers,
                           "apt/dpkg or boot-artifact writers")
                yield
            finally:
                local.exclusive_depth = 0
                if fd is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)

    def _acquire(self, operation: str) -> Optional[int]:
        if not self.lock_path:
            return None
        os.makedirs(os.path.dirname(self.lock_path) or ".", exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            def busy() -> List[str]:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return []
                except BlockingIOError:
                    return [f"{self.lock_path} (another Zeropoint operation)"]
            self._wait(operation, busy, "the Zeropoint host lock")
            return fd
        except BaseException:
            os.close(fd)
            raise

    # -- commands ------------------------------------------------------------

    def read(self, command: Sequence[str], operation: str):
        """Run a read-only query against a quiescent package database."""
        with self._step():
            while True:
                self.wait_idle(operation)
                result = self.execute(command, operation)
                if not self.locks():
                    return result
                # A writer started while we read: the answer may be torn.
                logger.debug("%s raced apt/dpkg; reading again", operation)

    def mutate(self, command: Sequence[str], operation: str,
               env: Optional[dict] = None):
        """Run apt-get/dpkg as the sole writer, after finishing dpkg."""
        with self._step(), self.exclusive(operation):
            self.recover(operation)
            command = list(command)
            if command and command[0] == "apt-get":
                command[1:1] = ["-o", f"DPkg::Lock::Timeout={self._lock_wait()}"]
            result = self.execute(command, operation, env)
            if not getattr(result, "ok", False) and any(
                    marker in (result.stderr or "") for marker in _LOCK_BUSY):
                raise HostOperationTimeout(
                    operation, self._budget, result.stderr)
            return result

    def recover(self, operation: str) -> bool:
        """Finish an interrupted dpkg run. Returns whether one was found."""
        with self._step(), self.exclusive(operation):
            audit = self.execute(["dpkg", "--audit"], operation)
            if not getattr(audit, "ok", False) or not audit.stdout.strip():
                return False
            logger.warning("dpkg has unfinished work; running dpkg "
                           "--configure -a before %s", operation)
            done = self.execute(
                ["dpkg", "--configure", "-a"], f"{operation} (dpkg recovery)",
                {"DEBIAN_FRONTEND": "noninteractive"},
            )
            if not done.ok:
                raise HostOperationError(
                    f"dpkg --configure -a failed before {operation} "
                    f"(exit {done.returncode}): {done.stderr}"
                )
            return True

    def _lock_wait(self) -> int:
        remaining = self._remaining()
        if remaining == math.inf:
            return _APT_FOREVER
        return max(1, int(remaining))

    def execute(self, command: Sequence[str], operation: str,
                env: Optional[dict] = None, *, raise_timeout: bool = True):
        """Run one command bounded by the remaining budget.

        With ``raise_timeout=False`` a timed-out result is returned (its
        process tree already terminated) so the caller can reconcile
        authoritative postconditions.
        """
        timeout = self.subprocess_timeout(operation)
        kwargs = {"timeout": timeout}
        if env is not None:
            kwargs["env"] = env
        result = self.run(list(command), **kwargs)
        timed_out = getattr(result, "timed_out", False) or (
            result.returncode == 124 and "timed out" in (result.stderr or ""))
        if timed_out:
            result.timed_out = True
            if raise_timeout:
                raise HostOperationTimeout(
                    operation, self._budget, result.stderr)
        return result
