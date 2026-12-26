"""DirectoryVar — a Var whose value is a filesystem path the agent owns.

A DirectoryVar is a regular Var[str] in every observable way: it
produces a `VarResult[str](name, value)`, can hold a literal path or
be linked to another Var[str], and downstream consumers can't
tell the difference from a vanilla Var.

What's special is what happens **when its `value` is edited**. The
agent treats `value` as the canonical location of a directory it owns:
when the node next resolves, the directory at the old path is moved to the
new path before the value is emitted. Consumers resolve after this node, so
they always see a value that points to a real directory with the live data.

Used for:
  - `modules/<id>/zp_module_dir` — the terraform working dir (state +
    cloned source)
  - `modules/<id>/zp_storage_dir` — the module's isolated data root

Move semantics:
  - Same filesystem  → atomic rename(2).
  - Cross filesystem → rsync to <new>.incoming on the destination FS,
    flush, atomic rename to <new>, then rmtree(<old>).

Crash safety: every move is journaled in a node-owned marker file next to
the destination, `<parent>/.<name>.zeropoint-migration` (JSON: version,
node, source, destination, method, phase). It is written atomically
(temp file + fsync + rename + directory fsync) *before* each phase
transition and removed once the move has finished, so it never stays in
user data. Phases:

  copying        (cross-fs only) staging into <new>.incoming; <old> is
                 authoritative. Retry resumes the copy idempotently.
  renaming       the staged tree (or <old>, same-fs) is being renamed to
                 <new>. Retry finishes the rename, or recognises it done.
  renamed        (cross-fs only) <new> is ours and complete; retry deletes
                 <old> if it is still there.
  source_deleted the move is complete; retry only clears the marker.

A destination that exists without this node's marker is foreign and is
never overwritten or merged into.

`on_config_changed` records the earliest unresolved old path in
`previous_value` when the desired path changes. The move itself happens in
`resolve`, idempotently: once the old directory no longer exists there is
nothing left to move. `previous_value` is cleared durably only after a
successful result is applied (`on_result_applied`).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from zeropoint_agent.inode import NodeResult, NodeStatus, readonly
from zeropoint_agent.nodes._process import run_bounded
from zeropoint_agent.nodes.config.var import Var

logger = logging.getLogger(__name__)

MARKER_VERSION = 1
COPYING = "copying"
RENAMING = "renaming"
RENAMED = "renamed"
SOURCE_DELETED = "source_deleted"
_PHASES = (COPYING, RENAMING, RENAMED, SOURCE_DELETED)

# Copying arbitrarily large user data has no meaningful deadline; the
# bounded runner still kills rsync's whole process group if we are
# interrupted.
COPY_TIMEOUT: Optional[float] = None


def _same_filesystem(a: Path, b: Path) -> bool:
    """True if both paths live on the same filesystem device.

    Either path may not exist yet; for non-existent paths we walk up to
    the first existing ancestor.
    """
    def device_of(p: Path) -> int:
        cur = p
        while True:
            try:
                return os.stat(cur).st_dev
            except FileNotFoundError:
                if cur.parent == cur:
                    raise
                cur = cur.parent
    return device_of(a) == device_of(b)


def _is_descendant(child: Path, parent: Path) -> bool:
    """True if `child` is `parent` or any descendant of `parent`."""
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, FileNotFoundError):
        return False


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _incoming(new: Path) -> Path:
    return Path(f"{new}.incoming")


def _marker_path(new: Path) -> Path:
    return new.parent / f".{new.name}.zeropoint-migration"


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_marker(new: Path) -> Optional[dict]:
    path = _marker_path(new)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        state = json.loads(text)
    except ValueError as error:
        raise ValueError(
            f"migration marker {path} is unreadable ({error}); "
            "inspect it and remove it manually") from error
    if not isinstance(state, dict) or state.get("phase") not in _PHASES:
        raise ValueError(
            f"migration marker {path} has unknown contents {state!r}; "
            "inspect it and remove it manually")
    return state


def _write_marker(new: Path, state: dict) -> None:
    """Durably replace the marker: temp + fsync, rename, fsync parent."""
    path = _marker_path(new)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _clear_marker(new: Path) -> None:
    path = _marker_path(new)
    path.unlink(missing_ok=True)
    path.with_name(path.name + ".tmp").unlink(missing_ok=True)
    _fsync_dir(path.parent)


def _advance(new: Path, state: dict, phase: str) -> str:
    state["phase"] = phase
    _write_marker(new, state)
    return phase


def _copy_tree(old: Path, tmp: Path) -> None:
    """Mirror `old`'s contents into `tmp` (resumable, idempotent)."""
    # Trailing slashes matter: rsync 'a/' -> 'b/' copies CONTENTS into b.
    result = run_bounded(
        ["rsync", "-a", "--partial", "--delete", f"{old}/", f"{tmp}/"],
        timeout=COPY_TIMEOUT,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        reason = ("rsync is not installed" if result.not_found
                  else f"rsync exited {result.returncode}")
        raise RuntimeError(
            f"copying {old} -> {tmp} failed: {reason}"
            + (f": {detail}" if detail else ""))


def pending_migration(destination: str, owner: str) -> Optional[dict]:
    """This node's unfinished migration into `destination`, if any."""
    try:
        state = _read_marker(Path(destination))
    except ValueError:
        return None
    if state is None or state.get("node") != owner:
        return None
    return state


def _safe_move(old: Path, new: Path, owner: str = "") -> None:
    """Move a directory tree from `old` to `new`, crash-safely.

    Resumes this node's journaled move into `new` if one is pending;
    otherwise starts a new one. Raises ValueError on anything it must
    not touch (foreign destination, another owner's marker, ...).
    """
    state = _read_marker(new)
    if state is not None:
        marker = _marker_path(new)
        if state.get("node") != owner or state.get("destination") != str(new):
            raise ValueError(
                f"{new} has migration marker {marker} owned by node "
                f"{state.get('node')!r} ({state.get('source')} -> "
                f"{state.get('destination')}, phase {state.get('phase')}); "
                "refusing to touch it")
        if state.get("source") != str(old):
            if state["phase"] != COPYING:
                raise ValueError(
                    f"an earlier migration {state.get('source')} -> {new} by "
                    f"this node stopped in phase {state['phase']} "
                    f"(marker {marker}); refusing to start {old} -> {new}")
            # Only a staging copy exists; the earlier source is intact.
            logger.info("DirectoryVar move: discarding stale staging for "
                        "%s -> %s", state.get("source"), new)
            if _exists(_incoming(new)):
                shutil.rmtree(_incoming(new))
            _clear_marker(new)
            state = None
    if state is None:
        state = _start_move(old, new, owner)
        if state is None:
            return
    _continue_move(old, new, state)


def _start_move(old: Path, new: Path, owner: str) -> Optional[dict]:
    if not old.exists():
        # Nothing on disk to move. The DirectoryVar's value can still be
        # updated; the directory will be created lazily by whichever
        # downstream consumer needs it (terraform, docker bind mount).
        logger.info("DirectoryVar move: %s does not exist; nothing to move", old)
        return None

    if _exists(new):
        raise ValueError(
            f"destination already exists: {new} (not a migration owned by "
            "this node); refusing to overwrite or merge into it")

    tmp = _incoming(new)
    if _exists(tmp):
        raise ValueError(
            f"staging path {tmp} exists without a migration marker; "
            "refusing to reuse it")

    if _is_descendant(new, old):
        raise ValueError(
            f"destination {new} is inside source {old}; refusing self-loop")

    new.parent.mkdir(parents=True, exist_ok=True)
    method = "rename" if _same_filesystem(old, new.parent) else "copy"
    state = {
        "version": MARKER_VERSION,
        "node": owner,
        "source": str(old),
        "destination": str(new),
        "method": method,
        "phase": RENAMING if method == "rename" else COPYING,
    }
    _write_marker(new, state)
    return state


def _continue_move(old: Path, new: Path, state: dict) -> None:
    phase = state["phase"]
    method = state.get("method")
    tmp = _incoming(new)

    if phase == COPYING:
        if _exists(new):
            raise ValueError(
                f"{new} appeared while staging into {tmp}; refusing to "
                "overwrite it")
        if not old.exists():
            raise ValueError(
                f"source {old} disappeared during the copy; staged data is "
                f"kept at {tmp}")
        logger.info("DirectoryVar move (cross-fs rsync): %s -> %s (via %s)",
                    old, new, tmp)
        tmp.mkdir(parents=True, exist_ok=True)
        _copy_tree(old, tmp)
        os.sync()
        phase = _advance(new, state, RENAMING)

    if phase == RENAMING:
        src = tmp if method == "copy" else old
        src_there, new_there = _exists(src), _exists(new)
        if src_there and not new_there:
            logger.info("DirectoryVar move (rename): %s -> %s", src, new)
            os.rename(src, new)
            _fsync_dir(new.parent)
            _fsync_dir(src.parent)
        elif src_there and new_there:
            raise ValueError(
                f"both {src} and {new} exist during the rename step; "
                f"{new} is not ours, refusing to overwrite it")
        elif not new_there:
            raise ValueError(
                f"neither {src} nor {new} exists during the rename step; "
                "the migrated data is missing")
        phase = _advance(
            new, state, RENAMED if method == "copy" else SOURCE_DELETED)

    if phase == RENAMED:
        if _exists(old):
            logger.info("DirectoryVar move: removing old directory %s", old)
            shutil.rmtree(old)
            _fsync_dir(old.parent)
        phase = _advance(new, state, SOURCE_DELETED)

    if phase == SOURCE_DELETED:
        _clear_marker(new)


@dataclass
class DirectoryVar(Var[str]):
    """A Var whose value is a directory path the agent owns.

    Editing `value` moves the directory on the next resolve. See module
    docstring for full move semantics.
    """

    previous_value: Optional[str] = readonly(default=None)

    def _owner(self) -> str:
        return self.id or self.name

    def on_config_changed(self, old_config: dict, new_config: dict) -> None:
        # We only react to a change in `value`. `name` doesn't have
        # on-disk consequences.
        old_value = old_config.get("value")
        new_value = new_config.get("value")
        if old_value == new_value:
            return
        if isinstance(old_value, str) and old_value:
            pending = pending_migration(old_value, self._owner())
            if pending is not None and pending.get("phase") != COPYING:
                raise ValueError(
                    f"DirectoryVar {self.name}: the move "
                    f"{pending.get('source')} -> {old_value} has already "
                    f"reached phase {pending.get('phase')}; resolve it "
                    "before changing the path")
        # Keep the earliest unresolved source: after A -> B -> C without a
        # Resolve in between, the data still lives at A.
        if not self.previous_value:
            self.previous_value = str(old_value) if old_value else None
        if self.previous_value == new_value:
            self.previous_value = None

    def on_result_applied(self, result) -> bool:
        if (
            self.previous_value is not None
            and result.status == NodeStatus.SUCCESS
            and result.output is not None
            and result.output.value == self.value
        ):
            self.previous_value = None
            return True
        return False

    def resolve(self, input):
        if (
            isinstance(self.previous_value, str)
            and isinstance(self.value, str)
            and self.previous_value
            and self.value
            and self.previous_value != self.value
        ):
            try:
                _safe_move(Path(self.previous_value), Path(self.value),
                           self._owner())
            except Exception as error:
                return NodeResult.failed(
                    f"DirectoryVar {self.name}: failed to move "
                    f"{self.previous_value} -> {self.value}: {error}"
                )
        return super().resolve(input)
