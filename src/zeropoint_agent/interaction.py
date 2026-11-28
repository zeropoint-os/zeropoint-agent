"""Canonical durable interaction contract for Jobs and REST polling."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional, TypedDict, Union

from pydantic import BaseModel, ConfigDict, Field

from zeropoint_agent.inode import ResolveMode
from zeropoint_agent.json_types import JsonValue
from zeropoint_agent.promise import PromiseStatus


class UrlQrInteraction(TypedDict):
    id: str
    kind: Literal["url_qr"]
    title: str
    message: str
    url: str
    qr: str
    expires_at: str | None


class DeviceCodeInteraction(TypedDict):
    id: str
    kind: Literal["device_code"]
    title: str
    message: str
    verification_url: str
    user_code: str
    qr: str | None
    expires_at: str | None


class OpenUrlInteraction(TypedDict):
    id: str
    kind: Literal["open_url"]
    title: str
    message: str
    url: str
    expires_at: str | None


Interaction = UrlQrInteraction | DeviceCodeInteraction | OpenUrlInteraction


class UrlQrInteractionModel(BaseModel):
    id: str
    kind: Literal["url_qr"]
    title: str
    message: str
    url: str
    qr: str
    expires_at: Optional[str] = None


class DeviceCodeInteractionModel(BaseModel):
    id: str
    kind: Literal["device_code"]
    title: str
    message: str
    verification_url: str
    user_code: str
    qr: Optional[str] = None
    expires_at: Optional[str] = None


class OpenUrlInteractionModel(BaseModel):
    id: str
    kind: Literal["open_url"]
    title: str
    message: str
    url: str
    expires_at: Optional[str] = None


InteractionModel = Annotated[
    Union[
        UrlQrInteractionModel,
        DeviceCodeInteractionModel,
        OpenUrlInteractionModel,
    ],
    Field(discriminator="kind"),
]


class OperationInternalStatus(str, Enum):
    RUNNING = "running"
    WAITING = "waiting"
    PAUSE_REQUESTED = "pause_requested"
    PAUSED = "paused"
    CANCEL_REQUESTED = "cancel_requested"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


OperationStatus = Union[
    OperationInternalStatus,
    Literal["requires_interaction"],
]
NodeOperationStatus = Literal[
    "pending",
    "ready",
    "waiting",
    "running",
    "success",
    "success_skip",
    "error",
    "blocked",
    "skipped",
    "pending_reboot",
    "cancelled",
    "superseded",
    "requires_interaction",
]
NodeOperationPhase = Literal["verify", "resolve", "remove"]
PromiseResponseStatus = Union[PromiseStatus, Literal["requires_interaction"]]


class PromiseResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    status: PromiseResponseStatus
    internal_status: Optional[PromiseStatus] = None
    producer: Optional[str] = None
    phase: Optional[str] = None
    progress: float
    controls: Dict[str, Optional[str]]
    checkpoint: Optional[JsonValue] = None
    interaction: Optional[InteractionModel] = None


class NodeOperationResponse(BaseModel):
    id: str
    type: Optional[str] = None
    phase: Optional[NodeOperationPhase] = None
    status: NodeOperationStatus
    internal_status: Optional[NodeOperationStatus] = None
    promise_id: Optional[str] = None
    promise: Optional[PromiseResponse] = None
    interaction: Optional[InteractionModel] = None
    verification: Optional[JsonValue] = None
    output: Optional[JsonValue] = None
    error: Optional[str] = None


class OperationControls(BaseModel):
    cancellation: Literal["operation"]
    pause: Literal["scheduler-boundary"]
    progress: Literal["node-counts"]
    checkpoint: Literal["operation-ledger"]


class OperationResponse(BaseModel):
    ok: bool
    accepted: bool
    operation_id: str
    status: OperationStatus
    internal_status: OperationInternalStatus
    interaction_required: bool = False
    mode: ResolveMode
    pattern: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None
    controls: OperationControls
    summary: Dict[NodeOperationStatus, int]
    needs_reboot: bool
    reboot_nodes: List[str]
    nodes: List[NodeOperationResponse]


class ResolveResponse(OperationResponse):
    operation: Literal["resolve"]


class RemoveNodesResponse(OperationResponse):
    operation: Literal["remove"]
    targets: List[str]
    cascaded: List[str]


OperationResponseUnion = Annotated[
    Union[ResolveResponse, RemoveNodesResponse],
    Field(discriminator="operation"),
]


_ALLOWED_FIELDS = {
    "url_qr": {"id", "kind", "title", "message", "url", "qr", "expires_at"},
    "device_code": {
        "id", "kind", "title", "message", "verification_url",
        "user_code", "qr", "expires_at",
    },
    "open_url": {"id", "kind", "title", "message", "url", "expires_at"},
}
_REQUIRED_FIELDS = {
    "url_qr": {"id", "kind", "title", "message", "url", "qr"},
    "device_code": {
        "id", "kind", "title", "message", "verification_url", "user_code",
    },
    "open_url": {"id", "kind", "title", "message", "url"},
}


def _base(
    *,
    interaction_id: str,
    kind: str,
    title: str,
    message: str,
    expires_at: Optional[str],
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": interaction_id,
        "kind": kind,
        "title": title,
        "message": message,
    }
    if expires_at is not None:
        value["expires_at"] = expires_at
    return value


def url_qr(
    *,
    interaction_id: str,
    title: str,
    message: str,
    url: str,
    qr: str,
    expires_at: Optional[str] = None,
) -> UrlQrInteraction:
    return validate_interaction({
        **_base(
            interaction_id=interaction_id,
            kind="url_qr",
            title=title,
            message=message,
            expires_at=expires_at,
        ),
        "url": url,
        "qr": qr,
    })  # type: ignore[return-value]


def device_code(
    *,
    interaction_id: str,
    title: str,
    message: str,
    verification_url: str,
    user_code: str,
    qr: Optional[str] = None,
    expires_at: Optional[str] = None,
) -> DeviceCodeInteraction:
    value = {
        **_base(
            interaction_id=interaction_id,
            kind="device_code",
            title=title,
            message=message,
            expires_at=expires_at,
        ),
        "verification_url": verification_url,
        "user_code": user_code,
    }
    if qr is not None:
        value["qr"] = qr
    return validate_interaction(value)  # type: ignore[return-value]


def open_url(
    *,
    interaction_id: str,
    title: str,
    message: str,
    url: str,
    expires_at: Optional[str] = None,
) -> OpenUrlInteraction:
    return validate_interaction({
        **_base(
            interaction_id=interaction_id,
            kind="open_url",
            title=title,
            message=message,
            expires_at=expires_at,
        ),
        "url": url,
    })  # type: ignore[return-value]


def checkpoint(interaction: Interaction) -> dict[str, Any]:
    """Wrap one validated interaction for durable Job checkpoint storage."""
    return {"interaction": validate_interaction(dict(interaction))}


def interaction_from_checkpoint(value: Any) -> Optional[dict[str, Any]]:
    """Return a validated public interaction or None for ordinary checkpoints."""
    if not isinstance(value, dict) or "interaction" not in value:
        return None
    try:
        return validate_interaction(value["interaction"])
    except (TypeError, ValueError):
        return None


def validate_interaction(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("interaction must be an object")
    kind = value.get("kind")
    if kind not in _ALLOWED_FIELDS:
        raise ValueError(f"unsupported interaction kind: {kind!r}")
    unknown = set(value) - _ALLOWED_FIELDS[kind]
    missing = _REQUIRED_FIELDS[kind] - set(value)
    if unknown:
        raise ValueError(f"unsupported interaction fields: {sorted(unknown)}")
    if missing:
        raise ValueError(f"missing interaction fields: {sorted(missing)}")
    for key in _REQUIRED_FIELDS[kind] - {"kind"}:
        if not isinstance(value.get(key), str) or not value[key]:
            raise ValueError(f"interaction field {key!r} must be a non-empty string")
    for key in set(value) - {"kind"}:
        if value[key] is not None and not isinstance(value[key], str):
            raise ValueError(f"interaction field {key!r} must be a string or null")
    return dict(value)
