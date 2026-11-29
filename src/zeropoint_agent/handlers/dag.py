"""DAG inspection + per-node mutations."""

import logging
import re
from dataclasses import asdict

from fastapi import APIRouter, Request, HTTPException

from zeropoint_agent.handlers import NODE_REGISTRY, node_relationships, node_to_dict
from zeropoint_agent.handlers.graph_models import (
    CreateNodeResponse,
    GraphNodeResource,
    GraphResponse,
    NodeCreateBase,
    NodeCreateRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["graph"])

# Each path segment of a node id must be a valid identifier. Slashes
# are the path separator and are stripped before checking. Keeping the
# alphabet narrow (A-Z, a-z, 0-9, _) avoids URL-encoding surprises and
# keeps the graph addressable from the CLI without quoting.
_NODE_ID_SEGMENT = re.compile(r"^[A-Za-z0-9_]+$")


def _validate_node_id(node_id: str) -> None:
    """Raise HTTPException 400 if any path segment of node_id is not a valid identifier."""
    if not node_id:
        raise HTTPException(status_code=400, detail="node id must not be empty")
    for seg in node_id.split("/"):
        if not _NODE_ID_SEGMENT.match(seg):
            raise HTTPException(
                status_code=400,
                detail=(f"invalid node id {node_id!r}: segment {seg!r} must "
                        f"match [A-Za-z0-9_]+"),
            )


def _config_values(
    spec: NodeCreateBase,
    *,
    exclude_unset: bool = False,
) -> dict:
    if hasattr(spec.config, "model_dump"):
        return spec.config.model_dump(exclude_unset=exclude_unset)
    return dict(spec.config)


def _create_node(
    spec: NodeCreateBase,
    config: dict | None = None,
):
    """Instantiate an INode from a typed node-creation request."""
    if spec.type not in NODE_REGISTRY:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown node type: {spec.type}. "
                   f"Available: {list(NODE_REGISTRY.keys())}"
        )
    cls = NODE_REGISTRY[spec.type]
    config = config if config is not None else _config_values(spec)
    try:
        return cls(**config)
    except TypeError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid config for {spec.type}: {e}"
        )


def _composition_parents(spec: NodeCreateBase, dag) -> list[str]:
    from zeropoint_agent.nodes.config.directory import DirectoryVar
    from zeropoint_agent.nodes.config.namespaced import NamespacedVar
    from zeropoint_agent.nodes.config.output import OutputVar
    from zeropoint_agent.nodes.config.var import Var
    from zeropoint_agent.value_composition import composition_references

    config = _config_values(spec)
    references = composition_references(
        config.get("value") if isinstance(config, dict) else None
    )
    var_types = (Var, NamespacedVar, OutputVar, DirectoryVar)
    for reference in references:
        if reference == spec.id or reference.startswith(f"{spec.id}/"):
            raise HTTPException(
                status_code=400,
                detail=f"Var reference would create a cycle: {reference}",
            )
        try:
            entry = dag.get(reference)
        except KeyError as error:
            raise HTTPException(
                status_code=400,
                detail=f"Var reference not found: {reference}",
            ) from error
        if not isinstance(entry.node, var_types):
            raise HTTPException(
                status_code=400,
                detail=f"composition reference is not a Var: {reference}",
            )
    return references


@router.post("/nodes", response_model=CreateNodeResponse)
async def add_node(spec: NodeCreateRequest, request: Request):
    """Add a single node to the existing graph.

    Returns 409 if a node with the given id already exists.
    Returns 403 if a Namespace parent isn't writable.

    Wrapped in graph_transaction so a failure halfway through (e.g.
    type-check rejection after the perms check passes) doesn't leave
    a partial node lingering in the store.
    """
    from zeropoint_agent.dag import NodeExists
    from zeropoint_agent.graph_transaction import graph_transaction
    spec = spec.root
    try:
        _validate_node_id(spec.id)
        dag = request.app.state.dag
        parents = list(spec.parents)
        for reference in _composition_parents(spec, dag):
            if reference not in parents:
                parents.append(reference)
        # Check the canonical owner namespace and every explicit Namespace
        # parent before mutating. Ownership comes from the node id, so callers
        # cannot bypass namespace creation policy by omitting the owner edge.
        from zeropoint_agent.nodes.config.namespace import Namespace
        owner_id = spec.id.rpartition("/")[0]
        owner_namespace = None
        if owner_id:
            owner_entry = dag.nodes.get(owner_id)
            if owner_entry is not None and isinstance(
                owner_entry.node,
                Namespace,
            ):
                owner_namespace = owner_entry.node
        namespace_ids = list(parents)
        if owner_id and owner_id not in namespace_ids:
            namespace_ids.append(owner_id)
        for pid in namespace_ids:
            try:
                parent_entry = dag.get(pid)
            except KeyError:
                continue
            if isinstance(parent_entry.node, Namespace):
                eff = dag.effective_perms(pid)
                if "w" not in eff:
                    raise HTTPException(
                        status_code=403,
                        detail=(f"parent namespace {pid!r} is not writable "
                                f"(cannot add children; effective perms: {eff})")
                    )
                allowed_types = parent_entry.node.creatable_child_types
                if (
                    allowed_types is not None
                    and spec.type not in allowed_types
                ):
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            f"parent namespace {pid!r} does not allow "
                            f"creating type {spec.type!r}"
                        ),
                    )
        with graph_transaction(dag):
            config = _config_values(spec, exclude_unset=True)
            if (
                spec.type == "namespace"
                and "creatable_child_types" not in config
                and owner_namespace is not None
            ):
                allowed_types = owner_namespace.creatable_child_types
                config["creatable_child_types"] = (
                    list(allowed_types)
                    if allowed_types is not None
                    else None
                )
            node = _create_node(spec, config)
            default_property = spec.default_property
            if (
                spec.type == "namespace"
                and "default_property" not in spec.model_fields_set
            ):
                default_property = "children"
            dag.add(spec.id, node, parents=parents,
                    perms=getattr(spec, "perms", "rwd") or "rwd",
                    tags=getattr(spec, "tags", None) or None,
                    default_property=default_property)
        return {"ok": True, "node_id": spec.id}
    except HTTPException:
        raise
    except NodeExists as e:
        raise HTTPException(status_code=409, detail=str(e))
    except (TypeError, KeyError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/nodes/{node_id:path}", response_model=GraphNodeResource)
async def get_node(node_id: str, request: Request):
    """Return a single node by id."""
    from urllib.parse import unquote
    node_id = unquote(node_id)
    dag = request.app.state.dag
    try:
        entry = dag.get(node_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"node not found: {node_id}")
    return node_to_dict(node_id, entry, dag)


@router.get("", response_model=GraphResponse)
async def get_dag(request: Request):
    """Get the current graph structure with all nodes and edges."""
    dag = request.app.state.dag
    nodes = []
    edges = []
    with request.app.state.store.transaction():
        revision, applied_revision = request.app.state.store.get_graph_revisions()
        relationships = node_relationships(dag)
        for nid, entry in dag.nodes.items():
            nodes.append(node_to_dict(nid, entry, dag, relationships))
            for parent_id in entry.parents:
                edges.append({"source": parent_id, "target": nid})

    return {
        "ok": True,
        "revision": revision,
        "applied_revision": applied_revision,
        "dirty": revision != applied_revision,
        "nodes": nodes,
        "edges": edges,
    }
