"""Compile a full desired/applied graph diff into a durable command DAG."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Set, Tuple

from zeropoint_agent.graph_store import GraphStore, StoredNode


@dataclass(frozen=True)
class NodeDefinition:
    id: str
    node_type: str
    node_class: str
    config: Dict[str, Any]
    parents: Tuple[str, ...] = ()
    perms: str = "***"
    tags: Tuple[str, ...] = ()
    producer_id: str | None = None
    default_property: str | None = None
    status: str = field(default="pending", compare=False)
    output: Dict[str, Any] | None = field(default=None, compare=False)
    output_type: str | None = field(default=None, compare=False)
    error: str | None = field(default=None, compare=False)

    @classmethod
    def from_stored(
        cls,
        node: StoredNode,
        parents: Iterable[str],
    ) -> "NodeDefinition":
        return cls(
            id=node.id,
            node_type=node.node_type,
            node_class=node.node_class,
            config=dict(node.config),
            parents=tuple(parents),
            perms=node.perms,
            tags=tuple(sorted(node.tags)),
            producer_id=node.producer_id,
            default_property=node.default_property,
            status=node.status,
            output=dict(node.output) if node.output is not None else None,
            output_type=node.output_type,
            error=node.error,
        )

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "NodeDefinition":
        return cls(
            id=str(value["id"]),
            node_type=str(value["node_type"]),
            node_class=str(value["node_class"]),
            config=dict(value.get("config") or {}),
            parents=tuple(value.get("parents") or ()),
            perms=str(value.get("perms") or "***"),
            tags=tuple(value.get("tags") or ()),
            producer_id=(
                str(value["producer_id"])
                if value.get("producer_id") is not None
                else None
            ),
            default_property=(
                str(value["default_property"])
                if value.get("default_property") is not None
                else None
            ),
            status=str(value.get("status") or "pending"),
            output=(
                dict(value["output"])
                if isinstance(value.get("output"), Mapping)
                else None
            ),
            output_type=(
                str(value["output_type"])
                if value.get("output_type") is not None
                else None
            ),
            error=(
                str(value["error"])
                if value.get("error") is not None
                else None
            ),
        )

    def to_dict(self) -> Dict[str, Any]:
        value = asdict(self)
        value["parents"] = list(self.parents)
        value["tags"] = list(self.tags)
        return value


@dataclass(frozen=True)
class GraphSnapshot:
    nodes: Dict[str, NodeDefinition] = field(default_factory=dict)

    @classmethod
    def empty(cls) -> "GraphSnapshot":
        return cls()

    @classmethod
    def from_store(cls, store: GraphStore) -> "GraphSnapshot":
        nodes = {
            node.id: NodeDefinition.from_stored(
                node,
                store.get_parents(node.id),
            )
            for node in store.get_all_nodes()
        }
        return cls(nodes=dict(sorted(nodes.items())))

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "GraphSnapshot":
        raw_nodes = value.get("nodes") or {}
        return cls(nodes={
            str(node_id): NodeDefinition.from_dict(definition)
            for node_id, definition in raw_nodes.items()
        })

    def to_dict(self) -> Dict[str, Any]:
        return {
            "nodes": {
                node_id: definition.to_dict()
                for node_id, definition in sorted(self.nodes.items())
            }
        }


@dataclass(frozen=True)
class GraphDiff:
    added: Tuple[str, ...] = ()
    updated: Tuple[str, ...] = ()
    removed: Tuple[str, ...] = ()
    unchanged: Tuple[str, ...] = ()

    @classmethod
    def between(
        cls,
        applied: GraphSnapshot,
        desired: GraphSnapshot,
    ) -> "GraphDiff":
        applied_ids = set(applied.nodes)
        desired_ids = set(desired.nodes)
        shared = applied_ids & desired_ids
        return cls(
            added=tuple(sorted(desired_ids - applied_ids)),
            updated=tuple(sorted(
                node_id for node_id in shared
                if applied.nodes[node_id] != desired.nodes[node_id]
            )),
            removed=tuple(sorted(applied_ids - desired_ids)),
            unchanged=tuple(sorted(
                node_id for node_id in shared
                if applied.nodes[node_id] == desired.nodes[node_id]
            )),
        )

    def to_dict(self) -> Dict[str, List[str]]:
        return {
            "added": list(self.added),
            "updated": list(self.updated),
            "removed": list(self.removed),
            "unchanged": list(self.unchanged),
        }


class CommandAction(str, Enum):
    RESOLVE = "resolve"
    REMOVE = "remove"


@dataclass(frozen=True)
class Command:
    node_id: str
    action: CommandAction
    before: NodeDefinition | None
    after: NodeDefinition | None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "action": self.action.value,
            "before": self.before.to_dict() if self.before else None,
            "after": self.after.to_dict() if self.after else None,
            "intent": self.intent(),
        }

    def intent(self) -> str:
        """Fingerprint of what this command must achieve.

        Runtime observations (status, output, error) are excluded: a plan
        refresh keeps a command's progress (e.g. ``waiting`` for a reboot)
        unless what it must achieve changed. A resolve must reach ``after``
        (its baseline does not change the goal); a remove tears down
        ``before``.
        """
        runtime = {"status", "output", "output_type", "error"}

        def stable(definition: NodeDefinition | None):
            if definition is None:
                return None
            return {k: v for k, v in definition.to_dict().items()
                    if k not in runtime}

        if self.action == CommandAction.RESOLVE:
            goal = [self.action.value, stable(self.after)]
        else:
            goal = [self.action.value, stable(self.before)]
        value = json.dumps(
            goal,
            sort_keys=True, default=str,
        )
        return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class CommandPlan:
    applied: GraphSnapshot
    desired: GraphSnapshot
    diff: GraphDiff
    commands: Dict[str, Command]
    dependencies: Tuple[Tuple[str, str], ...]

    def topological_order(self) -> List[str]:
        dependencies = {
            command_id: set() for command_id in self.commands
        }
        children = {
            command_id: set() for command_id in self.commands
        }
        for command_id, depends_on in self.dependencies:
            dependencies[command_id].add(depends_on)
            children[depends_on].add(command_id)

        ready = sorted(
            command_id for command_id, required in dependencies.items()
            if not required
        )
        order: List[str] = []
        while ready:
            command_id = ready.pop(0)
            order.append(command_id)
            for child_id in sorted(children[command_id]):
                dependencies[child_id].discard(command_id)
                if not dependencies[child_id] and child_id not in order:
                    ready.append(child_id)
            ready.sort()

        if len(order) != len(self.commands):
            unresolved = sorted(set(self.commands) - set(order))
            raise ValueError(f"command dependency cycle: {unresolved}")
        return order

    def to_store_values(self) -> tuple[
        Dict[str, Any],
        Dict[str, Any],
        Dict[str, Any],
        List[Dict[str, Any]],
        List[Tuple[str, str]],
    ]:
        return (
            self.applied.to_dict(),
            self.desired.to_dict(),
            self.diff.to_dict(),
            [
                self.commands[node_id].to_dict()
                for node_id in sorted(self.commands)
            ],
            list(self.dependencies),
        )


# Command states whose node's effects may already exist on the host.
_EFFECTFUL = {"succeeded", "skipped", "waiting", "running", "failed"}


def effective_applied(
    applied: GraphSnapshot,
    commands: Iterable[Mapping[str, Any]],
) -> GraphSnapshot:
    """What the host reflects after part of an active Resolve has run.

    The Resolve's starting applied graph, plus every resolve command that has
    (possibly) taken effect, minus every completed removal. Refreshing an
    active plan against this baseline (not the starting one) means a node
    added and executed earlier in the same Resolve gets a compensating
    removal when it is deleted, instead of being forgotten with its effects.
    """
    nodes = dict(applied.nodes)
    for command in commands:
        payload = command.get("payload") or {}
        status = str(command.get("status"))
        node_id = str(command.get("node_id"))
        if payload.get("action") == CommandAction.RESOLVE.value:
            if status in _EFFECTFUL and payload.get("after"):
                after = NodeDefinition.from_dict(payload["after"])
                result = command.get("result") or {}
                output = result.get("output")
                nodes[node_id] = replace(
                    after,
                    status=str(result.get("status") or after.status),
                    output=dict(output) if isinstance(output, Mapping)
                    else after.output,
                )
        elif payload.get("action") == CommandAction.REMOVE.value:
            if status in {"succeeded", "skipped"}:
                nodes.pop(node_id, None)
    return GraphSnapshot(nodes=dict(sorted(nodes.items())))


def persist_command_plan(
    store: GraphStore,
    resolve_id: str,
    target_revision: int,
    plan: CommandPlan,
) -> None:
    applied, desired, diff, commands, dependencies = plan.to_store_values()
    store.create_resolve_plan(
        resolve_id,
        target_revision,
        applied,
        desired,
        diff,
        commands,
        dependencies,
    )


def compile_command_plan(
    applied: GraphSnapshot,
    desired: GraphSnapshot,
    refresh: Iterable[str] = (),
) -> CommandPlan:
    diff = GraphDiff.between(applied, desired)
    commands: Dict[str, Command] = {}
    refresh_ids = set(refresh) & set(desired.nodes)

    resolve_ids = set(diff.added) | set(diff.updated) | refresh_ids
    for node_id in sorted(resolve_ids):
        commands[node_id] = Command(
            node_id=node_id,
            action=CommandAction.RESOLVE,
            before=applied.nodes.get(node_id),
            after=desired.nodes[node_id],
        )
    for node_id in diff.removed:
        commands[node_id] = Command(
            node_id=node_id,
            action=CommandAction.REMOVE,
            before=applied.nodes[node_id],
            after=None,
        )

    dependencies: Set[Tuple[str, str]] = set()

    # Desired dependencies: changed children wait for changed parents.
    for node_id, command in commands.items():
        if command.action != CommandAction.RESOLVE or command.after is None:
            continue
        for parent_id in command.after.parents:
            parent = commands.get(parent_id)
            if parent is not None and parent.action == CommandAction.RESOLVE:
                dependencies.add((node_id, parent_id))

    # Applied dependencies reverse for removal: parents wait for children.
    applied_children: Dict[str, Set[str]] = {}
    for definition in applied.nodes.values():
        for parent_id in definition.parents:
            applied_children.setdefault(parent_id, set()).add(definition.id)
    for node_id, command in commands.items():
        if command.action != CommandAction.REMOVE:
            continue
        for child_id in applied_children.get(node_id, set()):
            child = commands.get(child_id)
            if child is not None and child.action == CommandAction.REMOVE:
                dependencies.add((node_id, child_id))

    # A surviving child must be reconciled away from an old parent before that
    # parent can be removed.
    for parent_id, parent_command in commands.items():
        if parent_command.action != CommandAction.REMOVE:
            continue
        for child_id in applied_children.get(parent_id, set()):
            child = commands.get(child_id)
            if child is not None and child.action == CommandAction.RESOLVE:
                dependencies.add((parent_id, child_id))

    # Dynamic producers refresh only after their removed output nodes have
    # completed teardown. Otherwise a hardware probe can recreate deleted
    # desired nodes before their remove commands run.
    for node_id in diff.removed:
        producer_id = applied.nodes[node_id].producer_id
        producer = commands.get(producer_id) if producer_id else None
        if producer is not None and producer.action == CommandAction.RESOLVE:
            dependencies.add((producer_id, node_id))

    plan = CommandPlan(
        applied=applied,
        desired=desired,
        diff=diff,
        commands=commands,
        dependencies=tuple(sorted(dependencies)),
    )
    plan.topological_order()
    return plan
