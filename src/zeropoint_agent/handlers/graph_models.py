"""OpenAPI models derived from the closed graph node registry."""

from __future__ import annotations

import dataclasses
import types
import typing
from typing import Annotated, Any, Dict, List, Literal, Optional, TypeVar, Union
from typing_extensions import TypeAliasType

from pydantic import BaseModel, ConfigDict, Field, RootModel, create_model

from zeropoint_agent.handlers import NODE_REGISTRY
from zeropoint_agent.inode import INode, NodeStatus
from zeropoint_agent.json_types import JsonValue


class GraphNodeBase(BaseModel):
    """Fields shared by every graph-node REST resource."""

    model_config = ConfigDict(extra="forbid")

    id: str
    type: str
    status: NodeStatus
    config: Any
    parents: List[str]
    inputs: List[str]
    outputs: List[str]
    children: List[str]
    links: List[str]
    default_property: Optional[str] = None
    friendly_name_property: Optional[str] = None
    friendly_name: Optional[str] = None
    error: Optional[str]
    path: Optional[str]
    perms: str
    effective_perms: str
    tags: List[str]
    producer_id: Optional[str]
    output: Any = None


class NodeCreateBase(BaseModel):
    """Fields shared by every typed node-creation request."""

    model_config = ConfigDict(extra="forbid")

    id: str
    type: str
    config: Any
    parents: List[str] = []
    perms: str = "rwd"
    tags: List[str] = []
    default_property: Optional[str] = None


class CreateNodeResponse(BaseModel):
    ok: Literal[True]
    node_id: str


class NodeUpdateBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    config: Any = None
    perms: Optional[str] = None
    parents: Optional[List[str]] = None
    default_property: Optional[str] = None


class UpdateNodeResponse(BaseModel):
    ok: Literal[True]
    node_id: str
    invalidated: int


class GraphEdge(BaseModel):
    source: str
    target: str


class GraphResponse(BaseModel):
    ok: Literal[True]
    revision: int
    applied_revision: int
    dirty: bool
    nodes: List[Any]
    edges: List[GraphEdge]


class GraphQueryResponse(BaseModel):
    ok: Literal[True]
    pattern: str
    count: int
    summary: Dict[NodeStatus, int]
    nodes: List[Any]


class GraphHealthNode(BaseModel):
    id: str
    type: str
    status: NodeStatus
    error: Optional[str]


class GraphHealthResponse(BaseModel):
    healthy: bool
    needs_reboot: bool
    total: int
    success: int
    errors: int
    summary: Dict[NodeStatus, int]
    nodes: List[GraphHealthNode]


def _substitute_typevars(annotation: Any, bindings: Dict[TypeVar, Any]) -> Any:
    if annotation is Any:
        return JsonValue
    if isinstance(annotation, TypeVar):
        return bindings.get(annotation, JsonValue)
    origin = typing.get_origin(annotation)
    if origin is None:
        return annotation
    args = tuple(
        _substitute_typevars(arg, bindings)
        for arg in typing.get_args(annotation)
    )
    try:
        if origin in (typing.Union, types.UnionType):
            return Union[args]
        if len(args) == 1:
            return origin[args[0]]
        return origin[args]
    except (TypeError, AttributeError):
        return annotation


def _type_bindings_and_output(node_class: type) -> tuple[Dict[TypeVar, Any], Any]:
    def walk(
        current: type,
        bindings: Dict[TypeVar, Any],
    ) -> Optional[tuple[Dict[TypeVar, Any], Any]]:
        for base in getattr(current, "__orig_bases__", ()):
            origin = typing.get_origin(base) or base
            resolved_args = tuple(
                _substitute_typevars(arg, bindings)
                for arg in typing.get_args(base)
            )
            parameters = getattr(origin, "__parameters__", ())
            next_bindings = {
                **bindings,
                **dict(zip(parameters, resolved_args)),
            }
            if origin is INode:
                return next_bindings, resolved_args[1]
            if isinstance(origin, type):
                resolved = walk(origin, next_bindings)
                if resolved is not None:
                    return resolved
        return None

    resolved = walk(node_class, {})
    if resolved is None:
        return {}, Any
    bindings, output = resolved
    return bindings, _substitute_typevars(output, bindings)


def _config_model(
    node_class: type,
    *,
    for_create: bool,
) -> type[BaseModel]:
    suffix = "CreateConfig" if for_create else "Config"
    if not dataclasses.is_dataclass(node_class):
        return create_model(
            f"{node_class.__name__}{suffix}",
            __module__=__name__,
        )

    bindings, _ = _type_bindings_and_output(node_class)
    try:
        hints = typing.get_type_hints(node_class)
    except Exception:
        hints = {}

    fields: Dict[str, tuple[Any, Any]] = {}
    for field in dataclasses.fields(node_class):
        annotation = _substitute_typevars(
            hints.get(field.name, field.type),
            bindings,
        )
        schema_extra = (
            {"readOnly": True}
            if field.metadata.get("readonly") and not for_create
            else None
        )
        if field.default is not dataclasses.MISSING:
            default = Field(
                default=field.default,
                json_schema_extra=schema_extra,
            )
        elif field.default_factory is not dataclasses.MISSING:
            default = Field(
                default_factory=field.default_factory,
                json_schema_extra=schema_extra,
            )
        else:
            default = Field(
                default=...,
                json_schema_extra=schema_extra,
            )
        fields[field.name] = (annotation, default)

    model = create_model(
        f"{node_class.__name__}{suffix}",
        __module__=__name__,
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )
    globals()[model.__name__] = model
    return model


def _update_config_model(node_class: type) -> type[BaseModel]:
    if not dataclasses.is_dataclass(node_class):
        return create_model(
            f"{node_class.__name__}UpdateConfig",
            __module__=__name__,
        )
    bindings, _ = _type_bindings_and_output(node_class)
    try:
        hints = typing.get_type_hints(node_class)
    except Exception:
        hints = {}
    fields: Dict[str, tuple[Any, Any]] = {}
    for field in dataclasses.fields(node_class):
        if field.metadata.get("readonly"):
            continue
        annotation = _substitute_typevars(
            hints.get(field.name, field.type),
            bindings,
        )
        fields[field.name] = (Optional[annotation], None)
    model = create_model(
        f"{node_class.__name__}UpdateConfig",
        __module__=__name__,
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )
    globals()[model.__name__] = model
    return model


def _build_node_models() -> tuple[Any, Any, Any]:
    resource_models: List[type[BaseModel]] = []
    create_models: List[type[BaseModel]] = []
    update_models: List[type[BaseModel]] = []

    for short_name, node_class in NODE_REGISTRY.items():
        resource_config_model = _config_model(
            node_class,
            for_create=False,
        )
        create_config_model = _config_model(
            node_class,
            for_create=True,
        )
        update_config_model = _update_config_model(node_class)
        _, output_type = _type_bindings_and_output(node_class)

        resource_fields: Dict[str, tuple[Any, Any]] = {
            "type": (Literal[node_class.__name__], ...),
            "config": (resource_config_model, ...),
            "output": (Optional[output_type], None),
        }
        resource_model = create_model(
            f"{node_class.__name__}Resource",
            __module__=__name__,
            __base__=GraphNodeBase,
            **resource_fields,
        )
        globals()[resource_model.__name__] = resource_model
        resource_models.append(resource_model)

        confirmation = getattr(node_class, "creation_confirmation", None)
        confirm_fields: Dict[str, tuple[Any, Any]] = {}
        if confirmation:
            confirm_fields["confirm"] = (
                Literal[True],
                Field(..., description=confirmation),
            )
        create_model_type = create_model(
            f"{node_class.__name__}CreateRequest",
            __module__=__name__,
            __base__=NodeCreateBase,
            type=(Literal[short_name], ...),
            config=(create_config_model, ...),
            **confirm_fields,
        )
        globals()[create_model_type.__name__] = create_model_type
        create_models.append(create_model_type)

        update_model_type = create_model(
            f"{node_class.__name__}UpdateRequest",
            __module__=__name__,
            __base__=NodeUpdateBase,
            type=(Literal[short_name], ...),
            config=(Optional[update_config_model], None),
            **(
                {"confirm": (
                    Optional[bool],
                    Field(None, description=(
                        "Required as true to change parents: " + confirmation
                    )),
                )}
                if confirmation else {}
            ),
        )
        globals()[update_model_type.__name__] = update_model_type
        update_models.append(update_model_type)

    graph_node_resource = TypeAliasType(
        "GraphNodeResource",
        Annotated[Union[tuple(resource_models)], Field(discriminator="type")],
    )
    node_create_union = TypeAliasType(
        "_NodeCreateUnion",
        Annotated[Union[tuple(create_models)], Field(discriminator="type")],
    )
    node_update_union = TypeAliasType(
        "_NodeUpdateUnion",
        Annotated[Union[tuple(update_models)], Field(discriminator="type")],
    )
    return graph_node_resource, node_create_union, node_update_union


GraphNodeResource, _NodeCreateUnion, _NodeUpdateUnion = _build_node_models()


class NodeCreateRequest(RootModel[_NodeCreateUnion]):
    pass


class NodeUpdateRequest(RootModel[_NodeUpdateUnion]):
    pass

GraphResponse.model_fields["nodes"].annotation = List[GraphNodeResource]
GraphQueryResponse.model_fields["nodes"].annotation = List[GraphNodeResource]
GraphResponse.model_rebuild(force=True)
GraphQueryResponse.model_rebuild(force=True)
