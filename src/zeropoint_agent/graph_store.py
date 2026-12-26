"""Persistence contract for the ZeroPoint graph runtime.

The runtime has one production implementation, SQLiteGraphStore.  Keeping the
contract separate from that implementation prevents the DAG and handlers from
coupling to SQL details and gives tests a small surface to fake.  It is not a
runtime-selectable backend system.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence


@dataclass
class StoredNode:
    """A node and its latest observed state as persisted by a GraphStore."""

    id: str
    node_type: str
    node_class: str
    config: Dict[str, Any]
    status: str = "pending"
    output: Optional[Dict[str, Any]] = None
    output_type: Optional[str] = None
    error: Optional[str] = None
    perms: str = "***"
    tags: List[str] = field(default_factory=list)
    producer_id: Optional[str] = None
    default_property: Optional[str] = None


class GraphStore(ABC):
    """Storage boundary used by the DAG and mutation handlers.

    Implementations must make :meth:`transaction` atomic and durable.  Methods
    called inside a transaction participate in that transaction; methods called
    outside one commit their own complete mutation before returning.
    """

    db_path: str

    @abstractmethod
    def transaction(self) -> AbstractContextManager["GraphStore"]:
        """Open an atomic write transaction."""

    @abstractmethod
    def add_node(self, node: StoredNode) -> None:
        pass

    @abstractmethod
    def replace_node_definition(self, node: StoredNode, parents: List[str]) -> None:
        """Replace a generated node definition while preserving its identity."""

    @abstractmethod
    def has_node(self, node_id: str) -> bool:
        pass

    @abstractmethod
    def add_edge(self, parent_id: str, child_id: str) -> None:
        pass

    @abstractmethod
    def remove_edge(self, parent_id: str, child_id: str) -> None:
        pass

    @abstractmethod
    def get_node(self, node_id: str) -> Optional[StoredNode]:
        pass

    @abstractmethod
    def get_all_nodes(self) -> List[StoredNode]:
        pass

    @abstractmethod
    def get_parents(self, node_id: str) -> List[str]:
        pass

    @abstractmethod
    def get_children(self, node_id: str) -> List[str]:
        pass

    @abstractmethod
    def get_roots(self) -> List[str]:
        pass

    @abstractmethod
    def update_status(
        self,
        node_id: str,
        status: str,
        output: Optional[Dict[str, Any]] = None,
        output_type: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        pass

    @abstractmethod
    def invalidate_descendants(self, node_id: str) -> int:
        pass

    @abstractmethod
    def set_config(self, node_id: str, config: Dict[str, Any]) -> None:
        pass

    @abstractmethod
    def set_runtime_config(self, node_id: str, config: Dict[str, Any]) -> None:
        """Persist operational metadata without changing desired revision."""

    @abstractmethod
    def set_perms(self, node_id: str, perms: str) -> None:
        pass

    @abstractmethod
    def set_tags(self, node_id: str, tags: List[str]) -> None:
        pass

    @abstractmethod
    def set_default_property(
        self,
        node_id: str,
        default_property: Optional[str],
    ) -> None:
        pass

    @abstractmethod
    def remove_node(self, node_id: str) -> bool:
        pass

    @abstractmethod
    def clear(self) -> None:
        pass

    @abstractmethod
    def get_applied_graph_snapshot(self) -> Dict[str, Any]:
        pass

    @abstractmethod
    def set_applied_graph_snapshot(self, snapshot: Dict[str, Any]) -> None:
        pass

    @abstractmethod
    def get_graph_revisions(self) -> tuple[int, int]:
        """Return the desired and applied graph revisions."""

    @abstractmethod
    def create_resolve_plan(
        self,
        resolve_id: str,
        target_revision: int,
        applied_graph: Dict[str, Any],
        desired_graph: Dict[str, Any],
        diff: Dict[str, Any],
        commands: List[Dict[str, Any]],
        dependencies: List[tuple[str, str]],
    ) -> None:
        pass

    @abstractmethod
    def get_current_resolve(self) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def list_resolve_commands(self, resolve_id: str) -> List[Dict[str, Any]]:
        pass

    @abstractmethod
    def list_command_dependencies(
        self,
        resolve_id: str,
    ) -> List[tuple[str, str]]:
        pass

    @abstractmethod
    def get_resolve(self, resolve_id: str) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def get_latest_resolve(self) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def refresh_resolve_plan(
        self,
        resolve_id: str,
        target_revision: int,
        desired_graph: Dict[str, Any],
        diff: Dict[str, Any],
        commands: List[Dict[str, Any]],
        dependencies: List[tuple[str, str]],
    ) -> bool:
        """Reconcile the active plan to exactly ``commands``.

        Returns ``False`` when a ``running`` command would change; that row
        is left alone and the target revision is not advanced, so the plan
        is refreshed again once the command finishes.
        """

    @abstractmethod
    def update_resolve_status(
        self,
        resolve_id: str,
        status: str,
        error: Optional[Dict[str, Any]] = None,
    ) -> None:
        pass

    @abstractmethod
    def update_command_status(
        self,
        resolve_id: str,
        node_id: str,
        status: str,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[Dict[str, Any]] = None,
        progress: Optional[float] = None,
    ) -> None:
        pass

    @abstractmethod
    def recover_active_resolve(
        self, refresh: Sequence[str] = (),
    ) -> Optional[str]:
        """Re-queue the active Resolve's incomplete commands.

        Completed ``resolve`` commands of the ``refresh`` nodes are re-queued
        too: their results observed live state a restart may have changed.
        """
        pass

    @abstractmethod
    def backup_to(self, destination: str) -> None:
        """Create a consistent online backup of the store."""

    @abstractmethod
    def close(self) -> None:
        pass
