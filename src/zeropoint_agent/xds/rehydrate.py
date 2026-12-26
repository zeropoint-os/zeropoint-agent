"""Restore xDS state from the persisted graph after an agent restart.

The xDS cache lives in memory, so after a restart it starts empty while the
persisted graph still says routes are in force. This neutral reconciler asks
every node implementing ``republish_xds(cache, output, parents)`` to put its
own slice back from what it last applied. It knows nothing about specific
node kinds; ownership of each slice stays with its node.

What was live before the restart is reconstructed per node:

- a node no longer in the graph is never republished (deletion revokes);
- a node whose latest resolve succeeded republishes that output;
- a node that is pending (edited or invalidated, not yet re-resolved)
  republishes the output recorded in the applied graph snapshot;
- a node whose latest resolve failed cleared its slice, so it is skipped.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any, Mapping

from zeropoint_agent.inode import NodeStatus

logger = logging.getLogger(__name__)

_APPLIED = frozenset({NodeStatus.SUCCESS, NodeStatus.SUCCESS_SKIP})
_APPLIED_VALUES = frozenset(status.value for status in _APPLIED)


def _decode_output(definition: Mapping[str, Any]) -> Any:
    output = definition.get("output")
    if not isinstance(output, Mapping):
        return None
    output_type = str(definition.get("output_type") or "")
    module_name, _, qualname = output_type.rpartition(".")
    if module_name:
        try:
            cls: Any = importlib.import_module(module_name)
            for part in qualname.split("."):
                cls = getattr(cls, part)
            return cls(**output)
        except Exception:
            pass
    return dict(output)


def republish_applied(
    dag: Any,
    cache: Any,
    applied_graph: Mapping[str, Any] | None = None,
) -> list[str]:
    """Republish xDS slices owned by graph nodes; return republished ids.

    Parents are republished before children so dependent slices (e.g. a
    private route referencing an endpoint) find their target.
    """
    applied_nodes = (applied_graph or {}).get("nodes") or {}
    republished: list[str] = []
    ordered = sorted(dag.nodes, key=lambda value: (value.count("/"), value))
    for node_id in ordered:
        entry = dag.nodes[node_id]
        hook = getattr(entry.node, "republish_xds", None)
        if not callable(hook):
            continue
        if entry.status in _APPLIED:
            output, parents = entry.output, list(entry.parents)
        elif entry.status == NodeStatus.PENDING and node_id in applied_nodes:
            definition = applied_nodes[node_id]
            if str(definition.get("status") or "") not in _APPLIED_VALUES:
                continue
            output = _decode_output(definition)
            parents = list(definition.get("parents") or ())
        else:
            continue
        try:
            if hook(cache, output, parents):
                republished.append(node_id)
        except Exception as error:
            logger.warning("xDS rehydration of %s failed: %s", node_id, error)
    return republished
