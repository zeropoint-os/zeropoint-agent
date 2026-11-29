"""Mutation endpoints — update and delete nodes."""

import dataclasses
import logging
from typing import Dict, Any, FrozenSet
from urllib.parse import unquote

from fastapi import APIRouter, Request, HTTPException

from zeropoint_agent.handlers import NODE_REGISTRY
from zeropoint_agent.handlers.graph_models import (
    NodeUpdateRequest,
    UpdateNodeResponse,
)
from zeropoint_agent.inode import NodeStatus, ResolveMode
from zeropoint_agent.interaction import DeleteNodesResponse
from zeropoint_agent.graph_transaction import graph_transaction
from zeropoint_agent.query import query_dag, _get_all_descendants, delete_closure

logger = logging.getLogger(__name__)

router = APIRouter(tags=["graph"])


def _require_bit(dag, node_id: str, bit: str, action_label: str) -> None:
    """Raise HTTP 403 if the node's effective perms lack the bit."""
    eff = dag.effective_perms(node_id)
    if bit not in eff:
        raise HTTPException(
            status_code=403,
            detail=(f"node {node_id!r} is not {action_label} "
                    f"(effective perms: {eff})")
        )


def _node_config_dict(node) -> Dict[str, Any]:
    """Snapshot of a node's serializable config (matches what's persisted).

    Same filter as DAG.add() and PUT use when writing to the store —
    public instance attributes only. Used to give `on_config_changed`
    a clean before/after picture without leaking internal state.
    """
    return {k: v for k, v in node.__dict__.items() if not k.startswith("_")}


def _readonly_fields(cls: type) -> FrozenSet[str]:
    """Names of dataclass fields marked readonly via `readonly()` helper."""
    if not dataclasses.is_dataclass(cls):
        return frozenset()
    return frozenset(
        f.name for f in dataclasses.fields(cls)
        if f.metadata.get("readonly")
    )


def _resolve_mode(request: Request) -> ResolveMode:
    """Pull the agent's configured default resolve mode, defaulting to LIVE."""
    state = request.app.state
    if not hasattr(state, "default_mode"):
        return ResolveMode.LIVE
    return {
        "live": ResolveMode.LIVE,
        "dry_run": ResolveMode.DRY_RUN,
        "mock": ResolveMode.MOCK,
    }.get(state.default_mode, ResolveMode.LIVE)


def _is_var_node(node: Any) -> bool:
    from zeropoint_agent.nodes.config.directory import DirectoryVar
    from zeropoint_agent.nodes.config.namespaced import NamespacedVar
    from zeropoint_agent.nodes.config.output import OutputVar
    from zeropoint_agent.nodes.config.var import Var

    return isinstance(node, (Var, NamespacedVar, OutputVar, DirectoryVar))


def _composition_parents_for_update(
    dag,
    node_id: str,
    value: Any,
    base_parents: list[str],
) -> list[str]:
    from zeropoint_agent.value_composition import composition_references

    references = composition_references(value)
    descendants = set(_get_all_descendants(dag, node_id))
    for reference in references:
        if reference == node_id or reference in descendants:
            raise HTTPException(
                status_code=400,
                detail=f"Var reference would create a cycle: {reference}",
            )
        try:
            target = dag.get(reference)
        except KeyError as error:
            raise HTTPException(
                status_code=400,
                detail=f"Var reference not found: {reference}",
            ) from error
        if not _is_var_node(target.node):
            raise HTTPException(
                status_code=400,
                detail=f"composition reference is not a Var: {reference}",
            )

    parents = [
        parent_id for parent_id in base_parents
        if not _is_var_node(dag.get(parent_id).node)
    ]
    for reference in references:
        if reference not in parents:
            parents.append(reference)
    return parents


@router.put("/nodes/{node_id:path}", response_model=UpdateNodeResponse)
async def update_node(
    node_id: str,
    body: NodeUpdateRequest,
    request: Request,
):
    """Update a node's desired state and/or permissions.

    Body shape: `{config?: {...}, perms?: "rwd"}` — both optional but
    at least one required. Requires `w` in the node's effective
    permissions.

    Sequence (transactional, all-or-nothing):
      1. Validate body shape, perms format, field names.
      2. Begin an immediate SQLite transaction.
      3. Call the node's `on_config_changed(old, new)` hook — this
         is where side effects like DirectoryVar's directory move
         happen. If the hook raises, we roll back and return the
         error.
      4. Apply the config + perms changes in memory.
      5. Persist to the store; invalidate descendants.
      6. On any exception in 3-5, SQLite rolls back and the in-memory
         DAG reloads from the committed state.
    """
    from zeropoint_agent.dag import _valid_perms
    body = body.root
    node_id = unquote(node_id)
    dag = request.app.state.dag
    try:
        entry = dag.get(node_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Node not found: {node_id}")
    expected_type = next(
        short_name
        for short_name, node_class in NODE_REGISTRY.items()
        if type(entry.node) is node_class
    )
    if body.type != expected_type:
        raise HTTPException(
            status_code=409,
            detail=(
                f"node {node_id!r} has type {expected_type!r}, "
                f"not {body.type!r}"
            ),
        )

    _require_bit(dag, node_id, "w", "writable")

    default_property_supplied = "default_property" in body.model_fields_set
    config = (
        body.config.model_dump(exclude_unset=True)
        if hasattr(body.config, "model_dump")
        else body.config
    )
    perms = body.perms
    parents = body.parents
    default_property = body.default_property
    if (
        config is None
        and perms is None
        and parents is None
        and not default_property_supplied
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "PUT body must include at least one of: "
                "config, perms, parents, default_property"
            ),
        )

    # ---- validation -----------------------------------------------------
    if config is not None:
        if not isinstance(config, dict):
            raise HTTPException(status_code=400, detail="config must be an object")
        readonly_fields = _readonly_fields(type(entry.node))
        for key in config:
            if not hasattr(entry.node, key):
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown config field '{key}' for "
                           f"{type(entry.node).__name__}",
                )
            if key in readonly_fields:
                raise HTTPException(
                    status_code=400,
                    detail=f"Field '{key}' is read-only on "
                           f"{type(entry.node).__name__}",
                )

    if perms is not None:
        if not isinstance(perms, str) or not _valid_perms(perms):
            raise HTTPException(
                status_code=400,
                detail=f"perms must be a 3-char string from r/w/d/-/*; "
                       f"got {perms!r}",
            )

    if (
        config is not None
        and "value" in config
        and _is_var_node(entry.node)
    ):
        from zeropoint_agent.value_composition import is_composition

        if is_composition(config["value"]):
            parents = _composition_parents_for_update(
                dag,
                node_id,
                config["value"],
                list(parents) if parents is not None else list(entry.parents),
            )
        elif config["value"] is not None and parents is None:
            parents = [
                parent_id for parent_id in entry.parents
                if not _is_var_node(dag.get(parent_id).node)
            ]

    if parents is not None:
        if node_id in parents:
            raise HTTPException(
                status_code=400,
                detail="a node cannot be its own parent",
            )
        descendants = set(_get_all_descendants(dag, node_id))
        for parent_id in parents:
            if parent_id not in dag.nodes:
                raise HTTPException(
                    status_code=400,
                    detail=f"Parent node not found: {parent_id}",
                )
            if parent_id in descendants:
                raise HTTPException(
                    status_code=400,
                    detail=f"parent {parent_id!r} would create a cycle",
                )
            parent_output = dag.get(parent_id).output_type
            input_type = entry.input_type
            if input_type in (type(None), object):
                continue
            try:
                from typing import Any as TypingAny
                if input_type is TypingAny:
                    continue
                if not issubclass(parent_output, input_type):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Type mismatch: {parent_id}.O "
                            f"({parent_output.__name__}) does not match "
                            f"{node_id}.I ({input_type.__name__})"
                        ),
                    )
            except TypeError:
                pass

    # ---- transactional apply -------------------------------------------
    invalidated = 0
    mode = _resolve_mode(request)
    try:
        with graph_transaction(dag):
            if config is not None:
                old_config = _node_config_dict(entry.node)
                # Hook may raise — that aborts the whole transaction.
                merged_config = {**old_config, **config}
                try:
                    entry.node.on_config_changed(old_config, merged_config, mode)
                except Exception as e:
                    raise HTTPException(status_code=400, detail=str(e)) from e

                for key, value in config.items():
                    setattr(entry.node, key, value)

                entry.status = NodeStatus.PENDING
                entry.output = None
                entry.error = None
                for desc_id in _get_all_descendants(dag, node_id):
                    desc = dag.get(desc_id)
                    desc.status = NodeStatus.PENDING
                    desc.output = None
                    desc.error = None

                if dag._store:
                    new_config = _node_config_dict(entry.node)
                    dag._store.set_config(node_id, new_config)
                    dag._store.update_status(node_id, "pending")
                    dag._store.invalidate_descendants(node_id)
                invalidated = len(_get_all_descendants(dag, node_id))

            if perms is not None:
                entry.perms = perms
                if dag._store:
                    dag._store.set_perms(node_id, perms)

            if parents is not None and parents != entry.parents:
                old_parents = list(entry.parents)
                entry.parents = list(parents)
                entry.path = dag._compute_path(entry.node, entry.parents)
                entry.status = NodeStatus.PENDING
                entry.output = None
                entry.error = None
                if dag._store:
                    for parent_id in old_parents:
                        if parent_id not in parents:
                            dag._store.remove_edge(parent_id, node_id)
                    for parent_id in parents:
                        if parent_id not in old_parents:
                            dag._store.add_edge(parent_id, node_id)
                    dag._store.update_status(node_id, "pending")
                    dag._store.invalidate_descendants(node_id)
                invalidated = max(
                    invalidated,
                    len(_get_all_descendants(dag, node_id)),
                )

            if default_property_supplied:
                entry.default_property = default_property
                if dag._store:
                    dag._store.set_default_property(
                        node_id,
                        default_property,
                    )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("update_node failed for %s", node_id)
        raise HTTPException(status_code=500, detail=str(e)) from e

    return {
        "ok": True,
        "node_id": node_id,
        "invalidated": invalidated,
    }


@router.delete(
    "/nodes/{node_id:path}",
    response_model=DeleteNodesResponse,
    response_model_exclude_none=True,
)
async def delete_nodes(node_id: str, request: Request):
    """Delete desired graph nodes; the next Resolve performs live teardown.

    Node ids are namespace paths, so deleting `modules/echo` takes the
    whole `modules/echo/**` subtree — the directory model. Anything left
    parentless by that removal comes too.

    Requires `d` in the effective permissions of every *explicitly
    matched* node. Cascaded nodes are not permission-checked: `d`
    governs whether a node can be deleted **on its own**, and the
    cascade only reaches nodes contained by, or reachable solely
    through, something the caller is allowed to delete. Checking them
    would make modules permanently undeletable, since their system vars
    are deliberately read-only (`zp_module_id` is `r--`).

    Desired graph mutation is atomic. Applied resources remain represented by
    the applied snapshot until the next Resolve compiles remove commands.
    """
    pattern = unquote(node_id)
    dag = request.app.state.dag
    matched_ids = query_dag(dag, pattern)

    if not matched_ids:
        raise HTTPException(status_code=404, detail=f"No nodes match: {pattern}")

    # Atomic check: all-or-nothing on permission, on what was named.
    forbidden = []
    for nid in matched_ids:
        try:
            eff = dag.effective_perms(nid)
            if "d" not in eff:
                forbidden.append((nid, eff))
        except KeyError:
            pass
    if forbidden:
        details = "; ".join(f"{nid} ({eff})" for nid, eff in forbidden)
        raise HTTPException(
            status_code=403,
            detail=f"the following nodes are not deletable: {details}",
        )

    # Deleting a namespace takes what it contains, plus anything the
    # removal leaves parentless — otherwise the graph keeps orphans that
    # block a later re-install of the same ids.
    cascaded = delete_closure(dag, set(matched_ids))
    doomed = matched_ids + cascaded

    targets = list(dict.fromkeys(doomed))
    target_set = set(targets)
    with graph_transaction(dag):
        for node_id in reversed(dag._order.copy()):
            if node_id in target_set:
                dag.remove(node_id)
    return {
        "ok": True,
        "deleted": targets,
        "cascaded": cascaded,
    }
