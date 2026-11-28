"""Stable API metadata contracts shared by non-graph handlers."""

from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel
from typing_extensions import TypeAliasType

from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.json_types import JsonValue


class AgentGraphSummary(BaseModel):
    nodes: int
    statuses: Dict[NodeStatus, int]


ApiErrorCode = TypeAliasType(
    "ApiErrorCode",
    Literal[
        "invalid_request",
        "forbidden",
        "not_found",
        "conflict",
        "validation_error",
        "internal_error",
    ],
)


class ApiError(BaseModel):
    code: ApiErrorCode
    message: str
    details: Optional[JsonValue] = None


class AgentHealthResponse(BaseModel):
    status: Literal["ok"]
    timestamp: datetime
    graph: AgentGraphSummary


class NodeFieldSchema(BaseModel):
    name: str
    type: str
    required: bool
    nullable: Optional[bool] = None
    default: Optional[JsonValue] = None
    description: Optional[str] = None
    readonly: Optional[bool] = None


class NodeTypeSchema(BaseModel):
    type: str
    kind: Literal["node", "operation"]
    endpoint: str
    fields: List[NodeFieldSchema]
    class_name: Optional[str] = None
    module: Optional[str] = None
    default_perms: Optional[str] = None
    doc: Optional[str] = None


class NodeTypesResponse(BaseModel):
    ok: Literal[True]
    types: Dict[str, NodeTypeSchema]


class AgentEndpoint(BaseModel):
    scheme: Literal["http"]
    port: int


class AgentPlatform(BaseModel):
    hostname: str
    os: str
    architecture: str
    kernel: str


class AgentCapabilities(BaseModel):
    graph: bool
    resolve: bool
    pause_resume: bool
    hardware_inventory: bool
    docker: bool
    terraform: bool


class AgentMetaResponse(BaseModel):
    agent_id: str
    name: str
    agent_version: str
    api_version: str
    schema_version: int
    security_mode: Literal["trusted_lan"]
    endpoint: AgentEndpoint
    platform: AgentPlatform
    capabilities: AgentCapabilities
