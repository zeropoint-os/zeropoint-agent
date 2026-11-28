"""LinkNode — a graph-native shortcut to another node."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from zeropoint_agent.inode import INode, NodeResult, ResolveMode


@dataclass
class LinkResult:
    """Resolved shortcut target."""

    target_id: str


@dataclass
class LinkNode(INode[Any, LinkResult]):
    """References an existing graph node without changing its hierarchy.

    The LinkNode's own parents determine where the shortcut is displayed.
    ``target_id`` identifies the authoritative node the shortcut opens.
    """

    target_id: str

    def resolve(self, input: Any, mode: ResolveMode) -> NodeResult[LinkResult]:
        del input, mode
        return NodeResult.success(LinkResult(target_id=self.target_id))

    def verify(self, mode: ResolveMode) -> NodeResult[LinkResult]:
        del mode
        return NodeResult.success(LinkResult(target_id=self.target_id))

    def remove(self, mode: ResolveMode) -> NodeResult[LinkResult]:
        del mode
        return NodeResult.success()
