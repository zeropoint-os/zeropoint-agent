"""The singular current graph Resolve lifecycle."""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, HTTPException, Request

from zeropoint_agent.graph_transaction import graph_transaction
from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.interaction import ResolveResponse
from zeropoint_agent.nodes.system.reboot import Reboot, current_boot_id
from zeropoint_agent.resolve_engine import ResolveAlreadyActive

logger = logging.getLogger(__name__)

router = APIRouter(tags=["graph"])
reboot_router = APIRouter(prefix="/api", tags=["system"])


def _engine(request: Request):
    return request.app.state.resolve_engine


@router.post(
    "/resolve",
    status_code=202,
    response_model=ResolveResponse,
    response_model_exclude_none=True,
)
async def start_resolve(request: Request):
    """Compile the full desired/applied graph diff and start its command DAG."""
    try:
        return _engine(request).start()
    except ResolveAlreadyActive as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        logger.exception("failed to start Resolve")
        raise HTTPException(status_code=500, detail=str(error)) from error


@router.get(
    "/resolve",
    response_model=ResolveResponse,
    response_model_exclude_none=True,
)
async def get_resolve(request: Request):
    """Return the active Resolve, or the latest completed Resolve."""
    value = _engine(request).current()
    if value is None:
        raise HTTPException(status_code=404, detail="no Resolve exists")
    return value


@router.post(
    "/resolve/cancel",
    response_model=ResolveResponse,
    response_model_exclude_none=True,
)
async def cancel_resolve(request: Request):
    try:
        return _engine(request).cancel()
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post(
    "/resolve/pause",
    response_model=ResolveResponse,
    response_model_exclude_none=True,
)
async def pause_resolve(request: Request):
    try:
        return _engine(request).pause()
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post(
    "/resolve/resume",
    response_model=ResolveResponse,
    response_model_exclude_none=True,
)
async def resume_resolve(request: Request):
    try:
        return _engine(request).resume()
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@reboot_router.post(
    "/reboot",
    response_model=ResolveResponse,
    response_model_exclude_none=True,
)
async def reboot(request: Request):
    """Express a reboot in desired graph state and apply it.

    The request is folded into the single Resolve: an active ``waiting``
    (or ``queued``/``running``) Resolve is extended with the reboot command,
    which runs while unrelated reboot-blocked commands stay waiting. With no
    active Resolve one is started. A paused or cancelling Resolve is a 409:
    resume or cancel it first.

    A repeated request in the same boot while this boot's reboot is already
    pending keeps the existing request instead of scheduling another.
    """
    dag = request.app.state.dag
    engine = _engine(request)
    if "system" not in dag.nodes:
        raise HTTPException(
            status_code=409,
            detail="system root is not present in the graph",
        )
    try:
        engine.check_extendable()
    except ResolveAlreadyActive as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    request_id = uuid.uuid4().hex
    requested_boot_id = current_boot_id()
    entry = dag.nodes.get("system/reboot")
    already_pending = (
        entry is not None
        and entry.node.request_id
        and requested_boot_id
        and entry.node.requested_boot_id == requested_boot_id
        and entry.status in {NodeStatus.PENDING, NodeStatus.PENDING_REBOOT}
    )
    if not already_pending:
        with graph_transaction(dag):
            if entry is None:
                dag.add(
                    "system/reboot",
                    Reboot(
                        request_id=request_id,
                        requested_boot_id=requested_boot_id,
                    ),
                    parents=["system"],
                    perms="r--",
                )
            else:
                entry.node.request_id = request_id
                entry.node.requested_boot_id = requested_boot_id
                entry.status = NodeStatus.PENDING
                entry.output = None
                entry.error = None
                request.app.state.store.set_config(
                    "system/reboot",
                    {
                        "request_id": request_id,
                        "requested_boot_id": requested_boot_id,
                    },
                )
                request.app.state.store.update_status(
                    "system/reboot",
                    NodeStatus.PENDING.value,
                )
    try:
        return engine.submit()
    except ResolveAlreadyActive as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
