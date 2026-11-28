"""Glob-based graph query and health endpoints."""

import logging
from urllib.parse import unquote

from fastapi import APIRouter, Request

from zeropoint_agent.query import query_dag, _get_all_descendants
from zeropoint_agent.handlers import node_relationships, node_to_dict
from zeropoint_agent.handlers.graph_models import (
    GraphHealthResponse,
    GraphQueryResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["graph"])


@router.get("/query/{pattern:path}", response_model=GraphQueryResponse)
async def query_graph(pattern: str, request: Request,
                      status: str = None, type: str = None):
    """Query the graph with a glob-style path pattern.

    Examples:
        /api/graph/query/**                  → all nodes
        /api/graph/query/disk-sda            → single node
        /api/graph/query/disk-*              → all disks
        /api/graph/query/disk-sda/*          → direct children
        /api/graph/query/disk-sda/**         → entire subtree
        /api/graph/query/**/ollama           → find anywhere
        /api/graph/query/**?status=error     → all errors
        /api/graph/query/**?type=Terraform  → all modules
    """
    pattern = unquote(pattern)
    dag = request.app.state.dag
    matched_ids = query_dag(dag, pattern, status=status, node_type=type)
    relationships = node_relationships(dag)
    nodes = [
        node_to_dict(nid, dag.get(nid), dag, relationships)
        for nid in matched_ids
    ]

    summary = {}
    for n in nodes:
        s = n["status"]
        summary[s] = summary.get(s, 0) + 1

    return {"ok": True, "pattern": pattern, "count": len(nodes),
            "summary": summary, "nodes": nodes}


@router.get("/health/{pattern:path}", response_model=GraphHealthResponse)
async def graph_health(pattern: str, request: Request):
    """Health check via glob pattern.

    Examples:
        /api/graph/health/**              → whole graph health
        /api/graph/health/disk-sda/**     → disk subtree health
        /api/graph/health/ollama          → single node health
    """
    pattern = unquote(pattern)
    dag = request.app.state.dag
    matched_ids = query_dag(dag, pattern)

    nodes = []
    for nid in matched_ids:
        entry = dag.get(nid)
        nodes.append({
            "id": nid,
            "type": type(entry.node).__name__,
            "status": entry.status.value,
            "error": entry.error,
        })

    total = len(nodes)
    success = sum(1 for n in nodes if n["status"] == "success")
    healthy = total > 0 and success == total
    needs_reboot = any(n["status"] == "pending_reboot" for n in nodes)
    errors = [n for n in nodes if n["status"] == "error"]

    return {
        "healthy": healthy,
        "needs_reboot": needs_reboot,
        "total": total,
        "success": success,
        "errors": len(errors),
        "summary": {s: sum(1 for n in nodes if n["status"] == s)
                    for s in set(n["status"] for n in nodes)} if nodes else {},
        "nodes": nodes,
    }


@router.get("/health", response_model=GraphHealthResponse)
async def graph_health_all(request: Request):
    """Health of the entire graph."""
    return await graph_health("**", request)
