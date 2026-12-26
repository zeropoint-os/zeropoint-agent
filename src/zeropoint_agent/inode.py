"""INode — the fundamental unit of the graph-based language.

A node is a typed I → O expression. The output type O is the contract.
Edges are type-checked bindings: parent.O must match child.I.

dag.add() is the compiler — validates types at construction time.
The Resolve engine is the runtime — it executes a durable command DAG that
invokes each node's idempotent resolve(input) or remove(input).

Node execution returns NodeResult[O]. The durable Resolve command DAG owns
ordering, persistence, pause/cancel boundaries, and recovery.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, MISSING
from enum import Enum
from typing import Any, ClassVar, Dict, Generic, TypeVar, Optional, List

I = TypeVar("I")  # Input type (parent's output contract)
O = TypeVar("O")  # Output type (this node's contract)
NodeType = TypeVar("NodeType", bound=type)


# ---------------------------------------------------------------------------
# Field markers for node dataclasses.
# ---------------------------------------------------------------------------

def readonly(default: Any = MISSING, *,
             default_factory: Any = MISSING,
             **kwargs: Any) -> Any:
    """Mark a dataclass field as read-only via the public API.

    Behaves like ``dataclasses.field(...)`` but stamps
    ``metadata['readonly'] = True``. Internal code can still assign;
    the schema endpoint exposes the field as readonly and the PUT
    handler refuses writes.

    For required-readonly fields, pass no default — dataclass will
    raise at construction time if the value isn't provided, which is
    the right behavior (e.g. ``Terraform.source = readonly()``).
    """
    md = dict(kwargs.pop("metadata", {}))
    md["readonly"] = True
    if default_factory is not MISSING:
        return field(default_factory=default_factory, metadata=md, **kwargs)
    if default is MISSING:
        return field(metadata=md, **kwargs)
    return field(default=default, metadata=md, **kwargs)


def default_property(name: str):
    """Mark one existing resource property for promoted client presentation."""
    def decorate(node_type: NodeType) -> NodeType:
        node_type.default_property = name
        return node_type
    return decorate


def friendly_name(name: str):
    """Mark one existing resource property as the node's display name."""
    def decorate(node_type: NodeType) -> NodeType:
        node_type.friendly_name_property = name
        return node_type
    return decorate


class NodeStatus(Enum):
    """Status of a node in the graph."""
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    SUCCESS_SKIP = "success_skip"   # succeeded, children can skip
    ERROR = "error"
    BLOCKED = "blocked"
    SKIPPED = "skipped"
    PENDING_REBOOT = "pending_reboot"


@dataclass(frozen=True)
class ProducedNode:
    """Serializable specification for a child node produced by resolution."""

    id: str
    node_class: str
    config: Dict[str, Any]
    parents: List[str] = field(default_factory=list)
    perms: str = "***"
    tags: List[str] = field(default_factory=list)
    default_property: Optional[str] = None

    @classmethod
    def from_node(
        cls,
        node_id: str,
        node: "INode[Any, Any]",
        *,
        parents: Optional[List[str]] = None,
        perms: str = "***",
        tags: Optional[List[str]] = None,
        default_property: Optional[str] = None,
    ) -> "ProducedNode":
        return cls(
            id=node_id,
            node_class=f"{type(node).__module__}.{type(node).__qualname__}",
            config={
                key: value
                for key, value in node.__dict__.items()
                if not key.startswith("_")
            },
            parents=list(parents or []),
            perms=perms,
            tags=list(tags or []),
            default_property=default_property,
        )


class NodeResult(Generic[O]):
    """
    Result of a node operation (resolve, remove).

    Bundles output, status, produced child nodes, and errors into one object.
    Chainable builders for clean node implementations.
    """

    def __init__(self):
        self.output: Optional[O] = None
        self.status: NodeStatus = NodeStatus.PENDING
        self.produced_nodes: List[ProducedNode] = []
        self.error: Optional[str] = None

    # --- Chainable builders ---

    @staticmethod
    def success(output: O = None) -> "NodeResult[O]":
        r = NodeResult()
        r.output = output
        r.status = NodeStatus.SUCCESS
        return r

    @staticmethod
    def success_skip(output: O = None) -> "NodeResult[O]":
        """Succeeded, but children can skip — the goal is already met."""
        r = NodeResult()
        r.output = output
        r.status = NodeStatus.SUCCESS_SKIP
        return r

    @staticmethod
    def skipped(reason: str = "") -> "NodeResult[O]":
        """Node is not relevant — children will be skipped too."""
        r = NodeResult()
        r.status = NodeStatus.SKIPPED
        r.error = reason or None
        return r

    @staticmethod
    def pending_reboot(output: O = None) -> "NodeResult[O]":
        """Work is incomplete until the machine reboots.

        The Resolve keeps the command incomplete, blocks its dependents,
        and re-runs this node's idempotent operation after recovery.
        """
        r = NodeResult()
        r.output = output
        r.status = NodeStatus.PENDING_REBOOT
        return r

    @staticmethod
    def failed(error: str, output: O = None) -> "NodeResult[O]":
        r = NodeResult()
        r.output = output
        r.status = NodeStatus.ERROR
        r.error = error
        return r

    def produce(
        self,
        node_id: str,
        node: "INode[Any, Any]",
        *,
        parents: Optional[List[str]] = None,
        perms: str = "***",
        tags: Optional[List[str]] = None,
        default_property: Optional[str] = None,
    ) -> "NodeResult[O]":
        self.produced_nodes.append(ProducedNode.from_node(
            node_id,
            node,
            parents=parents,
            perms=perms,
            tags=tags,
            default_property=(
                node.default_property
                if default_property is None
                else default_property
            ),
        ))
        return self

    def __repr__(self) -> str:
        produced = (
            f", {len(self.produced_nodes)} produced nodes"
            if self.produced_nodes else ""
        )
        err = f", error={self.error!r}" if self.error else ""
        return f"NodeResult({self.status.value}{produced}{err})"


class INode(ABC, Generic[I, O]):
    """
    A typed transform in the graph: I → O.

    A node has exactly two idempotent operations, both invoked by the
    Resolve engine with the parent outputs as input:

      resolve(input) — inspect authoritative state and converge it to the
                       node's desired definition. Already-converged state
                       must return SUCCESS without repeating side effects.
      remove(input)  — tear down what this node represents, given the
                       applied parent outputs. Already-absent state must
                       return SUCCESS.

    Both return NodeResult[O]:
      - output: the O value (contract filled with runtime data)
      - status: SUCCESS, PENDING_REBOOT, ERROR, ...
      - produced_nodes: child definitions owned by this node
      - error: message if something went wrong

    PENDING_REBOOT keeps the command incomplete and its dependents blocked;
    the Resolve re-invokes the same operation after the machine restarts.
    Nodes have no dry-run or mock behavior.

    Class-level attribute `default_perms` declares the type's default
    permissions string (3 chars from {r,w,d,*,-}). See
    zeropoint-agent/permissions-model in the mind-map for full semantics.
    Subclasses override this to express fundamental class-level rules
    (e.g., Terraform = "r-d" because it has no editable fields).
    """

    # Type-level default permissions. Three characters in r/w/d/*/- alphabet:
    #   letter  — capability granted at this level
    #   '*'     — wildcard; no opinion, defer to other layers
    #   '-'     — veto; hard lock, no descendant can override
    # Default: fully neutral. Class authors override to bake in invariants.
    #
    # ClassVar so dataclass-based subclasses don't accidentally promote
    # this to an init field.
    default_perms: ClassVar[str] = "***"
    default_property: ClassVar[Optional[str]] = None
    friendly_name_property: ClassVar[Optional[str]] = None
    refresh_on_resolve: ClassVar[bool] = False
    # Warning for node types whose declaration authorizes destructive
    # convergence (e.g. formatting a partition). The API then requires
    # ``confirm: true`` when the node is created or re-targeted; Resolve
    # never asks again.
    creation_confirmation: ClassVar[Optional[str]] = None

    # Identity. Set by dag.add() (and rehydrate) so a node knows where
    # it lives in the graph without needing the DAG to pass it in.
    # Stays empty until placed; freely-instantiated nodes (tests,
    # constructors) read "". ClassVar-style: declared on every dataclass
    # subclass via the property below, so the value is per-instance.
    @property
    def id(self) -> str:
        return getattr(self, "_id", "") or ""

    @id.setter
    def id(self, value: str) -> None:
        object.__setattr__(self, "_id", value)

    # Back-ref to the owning DAG, set by dag.add()/rehydrate. Same idea
    # as id: lets a node manipulate its own subtree (e.g. an OutputVar
    # ensuring its Service children exist) without external glue code.
    @property
    def dag(self):
        return getattr(self, "_dag", None)

    @dag.setter
    def dag(self, value) -> None:
        object.__setattr__(self, "_dag", value)

    @abstractmethod
    def resolve(self, input: I) -> NodeResult[O]:
        """
        Converge authoritative state to this node's definition and report it.

        `input` is the desired output of the parent node(s). Must be
        idempotent: it is re-run on refresh, after crashes, and after reboots.
        """
        ...

    @abstractmethod
    def remove(self, input: I) -> NodeResult[O]:
        """
        Tear down what this node represents.

        `input` is the applied output of the parent node(s) at the time the
        node was last resolved. Must be idempotent: absent state is SUCCESS.
        """
        ...

    def on_config_changed(self, old_config: dict, new_config: dict) -> None:
        """
        Hook called by the mutation handler **before** a config change is
        persisted. Default: no-op.

        Subclasses override to react to their own config changing (record
        migration intent, validate, etc.). If it raises, the change is
        rejected and the user sees the error. Side effects belong in
        resolve(); the hook should only adjust the node's own definition.

        Args:
            old_config: the node's current (about-to-be-replaced) config
                as a {field_name: value} dict.
            new_config: the desired config.
        """
        return None

    def on_result_applied(self, result: NodeResult[O]) -> bool:
        """Finalize node-owned config after a resolve result is applied.

        Called by the Resolve engine after a successful ``resolve`` result
        is durably applied and before its command completes. Return True
        when the node changed its own config (for example, clearing a
        completed migration marker); the engine persists it without
        advancing the desired revision. Default: no change.
        """
        return False
