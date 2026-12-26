"""Node-facing systemd helpers.

Nodes that need host integration through systemd own their unit names,
contents, and lifecycle; they converge it from inside ``resolve``/``remove``
using :class:`SystemdUnits`. The Resolve engine knows nothing about systemd.

Every operation is idempotent: installing identical content, enabling an
enabled unit, or removing an absent unit changes nothing and runs no
``systemctl`` command beyond the checks it needs. Unit files are written
atomically (temp file, fsync, rename) so a crash never leaves a partial unit.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, Iterable, List, Optional, Sequence

from zeropoint_agent.nodes._process import run_bounded

logger = logging.getLogger(__name__)

MARKER_DIR = "/etc/zeropoint"
UNIT_DIR = "/etc/systemd/system"
RELOAD_MARKER = ".zeropoint-daemon-reload-pending"

_UNIT_NAME = re.compile(
    r"^[A-Za-z0-9:_.\\@-]+\.(service|timer|path|mount|target|socket)$"
)


@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


# ``runner(command, timeout=seconds_or_None)``; raises
# ``subprocess.TimeoutExpired`` when the timeout passes.
Runner = Callable[..., CommandResult]

# Seconds a ``systemctl`` operation may take; ``-1`` waits indefinitely.
DEFAULT_TIMEOUT = 60.0
ESCAPE_TIMEOUT = 10.0
INFINITE = -1


def _run(command: Sequence[str], timeout: Optional[float] = None) -> CommandResult:
    # Own process group: a timeout kills systemctl and anything it forked.
    process = run_bounded(command, timeout)
    if process.timed_out:
        raise subprocess.TimeoutExpired(list(command), timeout)
    if process.not_found:
        raise FileNotFoundError(process.stderr)
    return CommandResult(process.returncode, process.stdout, process.stderr)


def subprocess_timeout(timeout: float) -> Optional[float]:
    """``timeout`` seconds as ``subprocess`` takes it; ``-1`` is no limit."""
    if timeout == INFINITE:
        return None
    if timeout <= 0:
        raise ValueError(
            f"timeout must be positive seconds or -1 (infinite): {timeout!r}"
        )
    return float(timeout)


class SystemdError(RuntimeError):
    pass


class SystemdTimeout(SystemdError):
    """A ``systemctl`` operation outlived its timeout.

    The outcome is ambiguous: systemd may still complete (or have completed)
    the job. Callers re-read authoritative state before deciding.
    """

    def __init__(self, operation: str, unit: Optional[str], timeout: float):
        self.operation = operation
        self.unit = unit
        self.timeout = timeout
        target = f" {unit}" if unit else ""
        super().__init__(
            f"systemctl {operation}{target} timed out after {timeout:g}s; "
            "it may still complete"
        )


_ESCAPE_KEEP = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:_."
)


def escape_path(path: str) -> str:
    """``systemd-escape --path``: the unit-name form of an absolute path.

    Mirrors systemd's ``unit_name_path_escape``: the path is simplified,
    outer slashes are dropped, ``/`` becomes ``-``, a leading ``.`` and every
    byte outside ``[A-Za-z0-9:_.]`` become ``\\xNN``.
    """
    parts = [part for part in path.split("/") if part and part != "."]
    if ".." in parts:
        raise ValueError(f"path must not contain '..': {path!r}")
    simplified = "/".join(parts)
    if not simplified:
        return "-"
    out = []
    for index, byte in enumerate(simplified.encode("utf-8")):
        char = chr(byte)
        if char == "/":
            out.append("-")
        elif char in _ESCAPE_KEEP and not (index == 0 and char == "."):
            out.append(char)
        else:
            out.append(f"\\x{byte:02x}")
    return "".join(out)


def systemd_escape_path(path: str) -> str:
    """Escape with the host's ``systemd-escape``, or :func:`escape_path`."""
    # Own process group: a timeout kills the whole tree.
    process = run_bounded(["systemd-escape", "--path", path], ESCAPE_TIMEOUT)
    if process.not_found:
        return escape_path(path)
    if process.timed_out:
        raise SystemdTimeout("systemd-escape --path", path, ESCAPE_TIMEOUT)
    if process.returncode != 0:
        raise SystemdError(
            f"systemd-escape --path {path!r} failed: {process.stderr.strip()}"
        )
    return process.stdout.strip()


Escaper = Callable[[str], str]


def exec_start_shell(script: str) -> str:
    """Render ``/bin/sh -c <script>`` as a systemd ``ExecStart=`` value.

    Escapes the characters systemd itself interprets inside a quoted
    argument (backslash, double quote, ``$`` variables, ``%`` specifiers).
    The script must be a single line; separate statements with ``;``.
    """
    if "\n" in script:
        raise ValueError("ExecStart shell script must be a single line")
    escaped = (
        script.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "$$")
        .replace("%", "%%")
    )
    return f'/bin/sh -c "{escaped}"'


class SystemdUnits:
    """Idempotent unit-file and ``systemctl`` operations behind a seam.

    ``unit_dir``, ``runner`` and ``escaper`` are injectable so tests use a
    temporary directory, a fake ``systemctl`` and a fake ``systemd-escape``.

    Every ``systemctl`` call is bounded by ``timeout`` seconds (``-1``: no
    limit). A timeout raises :class:`SystemdTimeout`, except that enable and
    disable first re-read ``is-enabled``: when the change happened anyway
    they log the timeout and report success, since that state is
    authoritative. ``daemon-reload`` likewise re-reads ``NeedDaemonReload``
    and is tracked by a durable marker (see :meth:`install`). Other
    operations leave verification to the node, which knows what converged
    means (e.g. a live mount).
    """

    def __init__(
        self,
        unit_dir: str = UNIT_DIR,
        runner: Runner | None = None,
        escaper: Escaper | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        subprocess_timeout(timeout)
        self.unit_dir = unit_dir
        self.runner = runner or _run
        self.escaper = escaper or systemd_escape_path
        self.timeout = timeout

    def with_timeout(self, timeout: float) -> "SystemdUnits":
        """The same units, directory and seams with another timeout."""
        return SystemdUnits(self.unit_dir, self.runner, self.escaper, timeout)

    def mount_unit_name(self, where: str) -> str:
        """The unit name systemd requires for a mount at ``where``."""
        return f"{self.escaper(where)}.mount"

    def path(self, name: str) -> str:
        if not _UNIT_NAME.match(name):
            raise ValueError(f"invalid systemd unit name: {name!r}")
        return os.path.join(self.unit_dir, name)

    def is_installed(self, name: str) -> bool:
        return os.path.exists(self.path(name))

    def read(self, name: str) -> Optional[str]:
        """The installed unit file content, or ``None`` when absent."""
        try:
            with open(self.path(name), "r", encoding="utf-8") as file:
                return file.read()
        except FileNotFoundError:
            return None

    def install(self, name: str, content: str) -> bool:
        """Atomically write the unit file; return True if it changed.

        A changed file first records a durable reload-needed marker, so a
        crash or a timed-out ``daemon-reload`` after the write is still
        reloaded by :meth:`reload_if_needed` on retry, although the file on
        disk is then already identical.
        """
        path = self.path(name)
        try:
            with open(path, "r", encoding="utf-8") as existing:
                if existing.read() == content:
                    return False
        except FileNotFoundError:
            pass
        self._mark_reload_needed([name])
        self._write_atomic(name, content, 0o644)
        return True

    @property
    def reload_marker(self) -> str:
        """Unit names whose on-disk change systemd may not have loaded yet.

        Lives beside the units; systemd ignores it (no unit suffix).
        """
        return os.path.join(self.unit_dir, RELOAD_MARKER)

    def pending_reload(self) -> List[str]:
        """Units changed on disk since the last successful daemon-reload."""
        try:
            with open(self.reload_marker, "r", encoding="utf-8") as file:
                return [line for line in file.read().splitlines() if line]
        except FileNotFoundError:
            return []

    def reload_pending(self) -> bool:
        return os.path.exists(self.reload_marker)

    def request_reload(self) -> None:
        """Reload after a non-unit change systemd generates units from
        (e.g. ``/etc/fstab``).

        The marker is recorded first and names no unit, so a timed-out
        reload is never assumed complete: the marker stays and the next
        :meth:`reload_if_needed` reloads again.
        """
        self._mark_reload_needed(())
        self.daemon_reload()

    def reload_if_needed(self) -> bool:
        """``daemon-reload`` when a unit change is not yet known loaded."""
        if not self.reload_pending():
            return False
        self.daemon_reload()
        return True

    def daemon_reload(self) -> None:
        """Reload systemd; clear the reload marker only once it is done.

        On timeout, ``NeedDaemonReload`` of every unit in the marker is the
        authoritative postcondition: when all report ``no`` the reload
        completed after we gave up; otherwise :class:`SystemdTimeout` is
        raised and the marker kept, so a retry reloads again.
        """
        try:
            self._systemctl("daemon-reload")
        except SystemdTimeout as timeout:
            units = self.pending_reload()
            if not units or not self._reloaded(units):
                raise
            logger.warning(
                "%s; it completed: NeedDaemonReload=no for %s",
                timeout, ", ".join(units),
            )
        self._clear_reload_needed()

    def _reloaded(self, units: Sequence[str]) -> bool:
        for name in units:
            try:
                result = self._call(
                    ["systemctl", "show", "--property=NeedDaemonReload",
                     "--value", name],
                    "show", name,
                )
            except SystemdError:
                return False
            if result.returncode != 0 or result.stdout.strip() != "no":
                return False
        return True

    def _mark_reload_needed(self, names: Iterable[str]) -> None:
        pending = self.pending_reload()
        added = [name for name in names if name not in pending]
        if not added and self.reload_pending():
            return
        self._write_atomic(
            RELOAD_MARKER, "".join(f"{n}\n" for n in pending + added), 0o600,
        )

    def _clear_reload_needed(self) -> None:
        try:
            os.unlink(self.reload_marker)
        except FileNotFoundError:
            return
        self._sync_dir()

    def _write_atomic(self, name: str, content: str, mode: int) -> None:
        os.makedirs(self.unit_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=self.unit_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, os.path.join(self.unit_dir, name))
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        self._sync_dir()

    def is_enabled(self, name: str) -> bool:
        return self._call(
            ["systemctl", "is-enabled", "--quiet", name], "is-enabled", name,
        ).returncode == 0

    def enable(self, name: str) -> bool:
        if self.is_enabled(name):
            return False
        self._settle("enable", name, want_enabled=True)
        return True

    def disable(self, name: str) -> bool:
        if not self.is_enabled(name):
            return False
        self._settle("disable", name, want_enabled=False)
        return True

    def _settle(self, verb: str, name: str, *, want_enabled: bool) -> None:
        try:
            self._systemctl(verb, name)
        except SystemdTimeout as timeout:
            # Ambiguous: the job may have finished after we gave up (e.g. a
            # slow disk). The enablement state is authoritative.
            if self.is_enabled(name) != want_enabled:
                raise
            logger.warning(
                "%s; it completed: %s is %s", timeout, name,
                "enabled" if want_enabled else "disabled",
            )

    def start(self, name: str) -> None:
        self._systemctl("start", name)

    def stop(self, name: str) -> None:
        self._systemctl("stop", name)

    def restart(self, name: str) -> None:
        self._systemctl("restart", name)

    def reload(self, name: str) -> None:
        self._systemctl("reload", name)

    def ensure(self, name: str, content: str, *, enable: bool = True) -> bool:
        """Install (and optionally enable) a unit; True if anything changed."""
        changed = self.install(name, content)
        changed = self.reload_if_needed() or changed
        if enable:
            changed = self.enable(name) or changed
        return changed

    def remove(self, name: str) -> bool:
        """Disable and delete a unit; no-op (False) when it is absent."""
        return bool(self._remove_all([name]))

    def cleanup(self, prefix: str, keep: Iterable[str] = ()) -> List[str]:
        """Remove every installed unit starting with ``prefix`` not in ``keep``."""
        kept = set(keep)
        try:
            names = sorted(os.listdir(self.unit_dir))
        except FileNotFoundError:
            return []
        return self._remove_all(
            name for name in names
            if name.startswith(prefix) and name not in kept
            and _UNIT_NAME.match(name)
        )

    def _remove_all(self, names: Iterable[str]) -> List[str]:
        removed = []
        for name in names:
            path = self.path(name)
            if not os.path.exists(path):
                continue
            self.disable(name)
            self._mark_reload_needed([name])
            os.unlink(path)
            removed.append(name)
        if removed:
            self._sync_dir()
        self.reload_if_needed()
        return removed

    def _call(
        self, command: List[str], operation: str, unit: Optional[str],
    ) -> CommandResult:
        try:
            return self.runner(
                command, timeout=subprocess_timeout(self.timeout),
            )
        except subprocess.TimeoutExpired:
            raise SystemdTimeout(operation, unit, self.timeout) from None

    def _systemctl(self, *args: str) -> None:
        unit = args[-1] if len(args) > 1 else None
        result = self._call(["systemctl", *args], args[0], unit)
        if result.returncode != 0:
            raise SystemdError(
                f"systemctl {' '.join(args)} failed "
                f"(exit {result.returncode}): {result.stderr}"
            )

    def _sync_dir(self) -> None:
        try:
            fd = os.open(self.unit_dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
