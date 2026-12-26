"""Neutral GRUB inspection: which kernel will the next boot run?

Reads the generated ``grub.cfg`` (the authority GRUB itself executes) and
``grubenv``. Nothing here changes boot configuration; nodes that own a
kernel decide how to converge it.

Resolution mirrors GRUB:
  - a one-shot ``next_entry`` in grubenv (``grub-reboot``) wins when the
    configuration honours it;
  - otherwise the ``set default=`` the generator wrote (``0``, an entry
    path, or ``${saved_entry}`` from grubenv);
  - paths are ``>``-separated indexes, ids or titles through submenus;
  - a default that names no entry falls back to entry 0, as GRUB does.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

_OPEN = re.compile(
    r"""^\s*(menuentry|submenu)\s+(?:'([^']*)'|"([^"]*)"|(\S+))(.*)\{\s*$"""
)
_ID = re.compile(r"""(?:\$menuentry_id_option|--id)\s+['"]?([^'"\s]+)""")
_LINUX = re.compile(r"^\s*linux(?:efi|16)?\s+(\S+)")
_SET_DEFAULT = re.compile(
    r"""^\s*set\s+default=(?:"([^"]*)"|'([^']*)'|(\S*))\s*$"""
)


@dataclass
class GrubEntry:
    title: str
    id: str = ""
    kernel: str = ""
    submenu: bool = False
    children: List["GrubEntry"] = field(default_factory=list)

    @property
    def release(self) -> str:
        """Kernel release of ``linux /boot/vmlinuz-<release>``."""
        name = os.path.basename(self.kernel)
        return name[len("vmlinuz-"):] if name.startswith("vmlinuz-") else ""


@dataclass
class GrubBoot:
    """What the next boot runs, and why."""

    entry: Optional[GrubEntry]
    selector: str
    one_shot: bool = False
    saved: bool = False

    @property
    def release(self) -> str:
        return self.entry.release if self.entry else ""


def parse_menu(text: str) -> List[GrubEntry]:
    entries: List[GrubEntry] = []
    stack: List[Optional[GrubEntry]] = []
    for line in text.splitlines():
        opened = _OPEN.match(line)
        if opened:
            title = opened.group(2) or opened.group(3) or opened.group(4) or ""
            ident = _ID.search(opened.group(5))
            entry = GrubEntry(
                title=title, id=ident.group(1) if ident else "",
                submenu=opened.group(1) == "submenu",
            )
            parent = next((e for e in reversed(stack) if e is not None), None)
            (parent.children if parent and parent.submenu else entries
             ).append(entry)
            stack.append(entry)
            continue
        stripped = line.strip()
        if stripped.endswith("{") and not stripped.startswith("#"):
            stack.append(None)
            continue
        if stripped == "}":
            if stack:
                stack.pop()
            continue
        linux = _LINUX.match(line)
        current = next((e for e in reversed(stack) if e is not None), None)
        if linux and current and not current.submenu and not current.kernel:
            current.kernel = linux.group(1)
    return entries


def configured_default(text: str) -> str:
    """The ``set default=`` used when no one-shot entry is pending.

    Debian's generator writes it twice (the ``next_entry`` branch and the
    ordinary one); the last assignment that is not ``${next_entry}`` is the
    persistent default.
    """
    value = "0"
    for line in text.splitlines():
        match = _SET_DEFAULT.match(line)
        if not match:
            continue
        selected = next(g for g in match.groups() if g is not None)
        if selected != "${next_entry}":
            value = selected
    return value


def read_env(path: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                key, sep, value = line.rstrip("\n").partition("=")
                if sep and not key.startswith("#"):
                    values[key] = value
    except OSError:
        pass
    return values


def select(entries: List[GrubEntry], selector: str) -> Optional[GrubEntry]:
    current = entries
    chosen: Optional[GrubEntry] = None
    for part in selector.split(">"):
        if part.isdigit():
            index = int(part)
            chosen = current[index] if index < len(current) else None
        else:
            chosen = next(
                (e for e in current if part in (e.id, e.title)), None,
            )
        if chosen is None:
            return None
        current = chosen.children
    return chosen if chosen and not chosen.submenu else None


def next_boot(grub_cfg: str, grubenv: str) -> Optional[GrubBoot]:
    """The entry GRUB boots next, or ``None`` without a ``grub.cfg``."""
    try:
        with open(grub_cfg, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return None
    entries = parse_menu(text)
    env = read_env(grubenv)
    one_shot = "${next_entry}" in text and bool(env.get("next_entry"))
    selector = env["next_entry"] if one_shot else configured_default(text)
    saved = not one_shot and selector == "${saved_entry}"
    if saved:
        selector = env.get("saved_entry") or "0"
    entry = select(entries, selector)
    if entry is None:
        entry = select(entries, "0")
    return GrubBoot(entry=entry, selector=selector, one_shot=one_shot,
                    saved=saved)
