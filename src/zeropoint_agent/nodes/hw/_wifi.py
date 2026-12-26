"""Neutral Wi-Fi dependency: the wireless regulatory database.

cfg80211 loads ``regulatory.db`` (``wireless-regdb``) through the firmware
loader when it initialises, and logs ``platform regulatory.0: Direct
firmware load for regulatory.db failed (-2)`` when it is missing; the radio
then stays on the restrictive world domain. Every concrete Wi-Fi kind
declares this dependency itself by using these constants; nothing selects
on vendor here. Bluetooth and wired NIC kinds do not use it.

The database is read at cfg80211 initialisation, so a newly installed one
takes effect at the next boot. (``iw reg reload`` exists, but its effect
cannot be verified from the kernel log, so convergence does not rely on it.)
"""

from __future__ import annotations

from typing import List, Sequence

REGDB_PACKAGE = "wireless-regdb"
# Files that must exist under a firmware directory.
REGDB_FIRMWARE = ("regulatory.db",)


def regdb_failures(lines: Sequence[str], failed_firmware) -> List[str]:
    """``regulatory.db*`` load failures anywhere in this boot's log."""
    return [
        name for name in failed_firmware(lines, "")
        if name.startswith(REGDB_FIRMWARE)
    ]
