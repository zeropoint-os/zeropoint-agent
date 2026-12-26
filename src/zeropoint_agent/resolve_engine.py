"""Execute one durable desired-versus-applied graph Resolve at a time.

The engine is the only runtime that invokes node operations. It compiles the
full applied/desired diff into a persisted command DAG, then executes ready
commands in dependency order by calling each node's idempotent
``resolve(input)`` or ``remove(input)``.

Command lifecycle:
  queued -> running -> succeeded | failed | waiting | cancelled

``waiting`` means the node reported PENDING_REBOOT: the command is incomplete,
its dependents stay blocked, and the Resolve parks in ``waiting``. Recovery
(agent restart, typically after the reboot) or an explicit resume re-queues
interrupted (``running``) and ``waiting`` commands so their idempotent
operation runs again.

There is one persisted Resolve. :meth:`ResolveEngine.submit` folds new
desired state into an active ``queued``/``running``/``waiting`` Resolve by
refreshing its plan; commands keep their progress unless their intent
changed, so independent new commands (a reboot) run while unrelated commands
stay ``waiting``. The worker also refreshes before parking or completing.
"""

from __future__ import annotations

import importlib
import logging
import threading
import uuid
from dataclasses import asdict, is_dataclass, replace
from typing import Any, Protocol

from zeropoint_agent.command_dag import (
    CommandAction,
    GraphSnapshot,
    NodeDefinition,
    compile_command_plan,
    effective_applied,
    persist_command_plan,
)
from zeropoint_agent.dag import DAG
from zeropoint_agent.graph_store import GraphStore
from zeropoint_agent.inode import INode, NodeResult, NodeStatus

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = {
    "queued",
    "running",
    "waiting",
    "pause_requested",
    "paused",
    "cancel_requested",
}
_SUCCESS_COMMAND_STATUSES = {"succeeded", "skipped"}
_SUCCESS_NODE_STATUSES = {
    NodeStatus.SUCCESS,
    NodeStatus.SUCCESS_SKIP,
    NodeStatus.SKIPPED,
}


class ResolveAlreadyActive(RuntimeError):
    pass


class ResolveNotExtendable(ResolveAlreadyActive):
    """The active Resolve is paused or cancelling; new desired state must not
    be folded into it until it is resumed or finished."""


# Active states whose plan can absorb new desired state and keep executing.
_EXTENDABLE_STATUSES = {"queued", "running", "waiting"}


class NodeRunner(Protocol):
    """Invokes node operations for the engine.

    Production uses :class:`DirectNodeRunner`. Tests inject fakes here
    instead of branching inside nodes.
    """

    def resolve(self, node: INode, input: Any) -> NodeResult: ...

    def remove(self, node: INode, input: Any) -> NodeResult: ...


class DirectNodeRunner:
    def resolve(self, node: INode, input: Any) -> NodeResult:
        return node.resolve(input)

    def remove(self, node: INode, input: Any) -> NodeResult:
        return node.remove(input)


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _class_path(value: Any) -> str | None:
    if value is None:
        return None
    cls = type(value)
    return f"{cls.__module__}.{cls.__qualname__}"


def _load_class(path: str) -> type:
    module_name, _, qualname = path.rpartition(".")
    if not module_name:
        raise ValueError(f"invalid class path: {path}")
    value: Any = importlib.import_module(module_name)
    for part in qualname.split("."):
        value = getattr(value, part)
    if not isinstance(value, type):
        raise TypeError(f"class path does not resolve to a type: {path}")
    return value


def _decode_output(definition: NodeDefinition) -> Any:
    if definition.output is None:
        return None
    if not definition.output_type:
        return dict(definition.output)
    try:
        output_type = _load_class(definition.output_type)
        return output_type(**definition.output)
    except (ImportError, AttributeError, TypeError, ValueError):
        return dict(definition.output)


class ResolveEngine:
    """Compile and execute the single current Resolve on a worker thread."""

    def __init__(
        self,
        dag: DAG,
        store: GraphStore,
        runner: NodeRunner | None = None,
    ) -> None:
        self.dag = dag
        self.store = store
        self.runner: NodeRunner = runner or DirectNodeRunner()
        # Guards every scheduling decision (what runs next, parking, terminal
        # status) against concurrent start/submit, so a plan extension can
        # never be lost between the worker deciding to park and exiting.
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._exiting = False

    def _compile(self, applied: GraphSnapshot):
        return compile_command_plan(
            applied,
            self._desired_snapshot(),
            refresh=self._refresh_node_ids(),
        )

    def start(self) -> dict[str, Any]:
        with self._lock:
            current = self.store.get_current_resolve()
            if current is not None:
                raise ResolveAlreadyActive(
                    f"resolve already active: {current['id']}"
                )
            applied = GraphSnapshot.from_dict(
                self.store.get_applied_graph_snapshot()
            )
            target_revision, _ = self.store.get_graph_revisions()
            plan = self._compile(applied)
            resolve_id = str(uuid.uuid4())
            persist_command_plan(self.store, resolve_id, target_revision, plan)
            self._launch(resolve_id)
            return self.describe(resolve_id)

    def check_extendable(self) -> None:
        """Raise unless desired-state changes can join the current work.

        ``queued``/``running``/``waiting`` Resolves are extended in place;
        ``paused``, ``pause_requested`` and ``cancel_requested`` are not,
        because folding new work into them would silently resume or race a
        user's explicit pause/cancel.
        """
        current = self.store.get_current_resolve()
        if current is not None and current["status"] not in _EXTENDABLE_STATUSES:
            raise ResolveNotExtendable(
                f"resolve {current['id']} is {current['status']}; resume or "
                "cancel it before submitting new work"
            )

    def submit(self) -> dict[str, Any]:
        """Apply the current desired graph: extend the active Resolve, or
        start one.

        There is only ever one persisted Resolve. An active ``waiting`` (or
        ``queued``/``running``) Resolve gets its command DAG refreshed to the
        new desired revision and keeps executing: new independent commands
        run while unrelated reboot-blocked commands stay ``waiting``.
        """
        with self._lock:
            current = self.store.get_current_resolve()
            if current is None:
                return self.start()
            self.check_extendable()
            resolve_id = str(current["id"])
            desired_revision, _ = self.store.get_graph_revisions()
            if desired_revision != int(current["target_revision"]):
                self._refresh(resolve_id)
            if current["status"] == "waiting":
                self.store.update_resolve_status(resolve_id, "running")
            self._launch(resolve_id)
            return self.describe(resolve_id)

    def recover(self) -> None:
        """Resume the persisted active Resolve after a crash or reboot."""
        refresh = [
            node_id for node_id, entry in self.dag.nodes.items()
            if entry.node.refresh_on_resolve
        ]
        resolve_id = self.store.recover_active_resolve(refresh)
        if resolve_id is None:
            return
        current = self.store.get_resolve(resolve_id)
        if current is not None and current["status"] != "paused":
            self._launch(resolve_id)

    def reconcile_on_startup(self) -> None:
        """Re-observe live state after an agent restart or host reboot.

        Persisted results of ``refresh_on_resolve`` nodes describe the world
        before the restart. Resume the active Resolve with those nodes
        re-queued, or start one that refreshes them.
        """
        with self._lock:
            self.recover()
            if self.store.get_current_resolve() is not None:
                return
            if any(entry.node.refresh_on_resolve
                   for entry in self.dag.nodes.values()):
                self.start()

    def current(self) -> dict[str, Any] | None:
        current = self.store.get_current_resolve()
        if current is None:
            current = self.store.get_latest_resolve()
        if current is None:
            return None
        return self.describe(str(current["id"]))

    def describe(self, resolve_id: str) -> dict[str, Any]:
        resolve = self.store.get_resolve(resolve_id)
        if resolve is None:
            raise KeyError(f"resolve not found: {resolve_id}")
        commands = self.store.list_resolve_commands(resolve_id)
        summary: dict[str, int] = {}
        nodes = []
        needs_reboot = False
        for command in commands:
            status = str(command["status"])
            summary[status] = summary.get(status, 0) + 1
            result = command.get("result") or {}
            node_status = result.get("status")
            needs_reboot = needs_reboot or node_status == "pending_reboot"
            nodes.append({
                "id": command["node_id"],
                "action": command["action"],
                "status": status,
                "node_status": node_status,
                "progress": command["progress"],
                "result": result or None,
                "error": command.get("error"),
            })
        status = str(resolve["status"])
        desired_revision, applied_revision = self.store.get_graph_revisions()
        return {
            "ok": status == "succeeded",
            "accepted": status not in {"failed", "cancelled"},
            "status": status,
            "target_revision": int(resolve["target_revision"]),
            "desired_revision": desired_revision,
            "applied_revision": applied_revision,
            "created_at": resolve["created_at"],
            "started_at": resolve.get("started_at"),
            "updated_at": resolve["updated_at"],
            "completed_at": resolve.get("completed_at"),
            "diff": resolve["diff"],
            "summary": summary,
            "needs_reboot": needs_reboot,
            "nodes": nodes,
            "error": resolve.get("error"),
        }

    def cancel(self) -> dict[str, Any]:
        current = self._require_active()
        resolve_id = str(current["id"])
        self.store.update_resolve_status(resolve_id, "cancel_requested")
        self._launch(resolve_id)
        return self.describe(resolve_id)

    def pause(self) -> dict[str, Any]:
        current = self._require_active()
        if current["status"] not in {"queued", "running", "waiting"}:
            raise RuntimeError(f"cannot pause resolve in {current['status']}")
        resolve_id = str(current["id"])
        self.store.update_resolve_status(resolve_id, "pause_requested")
        self._launch(resolve_id)
        return self.describe(resolve_id)

    def resume(self) -> dict[str, Any]:
        """Continue a paused Resolve or re-check reboot-blocked commands."""
        current = self._require_active()
        if current["status"] not in {"paused", "pause_requested", "waiting"}:
            raise RuntimeError(f"cannot resume resolve in {current['status']}")
        resolve_id = str(current["id"])
        for command in self.store.list_resolve_commands(resolve_id):
            if command["status"] == "waiting":
                self.store.update_command_status(
                    resolve_id,
                    str(command["node_id"]),
                    "queued",
                )
        self.store.update_resolve_status(resolve_id, "queued")
        self._launch(resolve_id)
        return self.describe(resolve_id)

    def _require_active(self) -> dict[str, Any]:
        current = self.store.get_current_resolve()
        if current is None:
            raise KeyError("no active resolve")
        return current

    def _launch(self, resolve_id: str) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if not self._exiting:
                    return  # the live worker re-reads state every iteration
                # It already decided to stop (under this lock) and is only
                # returning: reap it and start a fresh worker.
                self._thread.join()
            self._exiting = False
            self._thread = threading.Thread(
            target=self._run,
            args=(resolve_id,),
                name=f"resolve-{resolve_id[:8]}",
                daemon=True,
            )
            self._thread.start()

    def _run(self, resolve_id: str) -> None:
        try:
            with self._lock:
                initial = self.store.get_resolve(resolve_id)
                if initial is None:
                    self._exiting = True
                    return
                if initial["status"] in {"queued", "waiting"}:
                    self.store.update_resolve_status(resolve_id, "running")
            while True:
                with self._lock:
                    command = self._next(resolve_id)
                    if command is None:
                        self._exiting = True
                        return
                self._execute(resolve_id, command)
        except Exception as error:
            logger.exception("resolve %s failed", resolve_id)
            with self._lock:
                self._exiting = True
                try:
                    self.store.update_resolve_status(
                        resolve_id,
                        "failed",
                        {"message": str(error)},
                    )
                except Exception:
                    logger.exception("failed to persist Resolve failure")

    def _next(self, resolve_id: str) -> dict[str, Any] | None:
        """Decide (under the engine lock) the next command, or stop.

        Returns the command to execute, or ``None`` after persisting why the
        worker stops (parked, paused, cancelled or terminal).
        """
        while True:
            resolve = self.store.get_resolve(resolve_id)
            if resolve is None:
                return None
            status = str(resolve["status"])
            if status == "cancel_requested":
                for command in self.store.list_resolve_commands(resolve_id):
                    if command["status"] in {"queued", "blocked", "waiting"}:
                        self.store.update_command_status(
                            resolve_id,
                            str(command["node_id"]),
                            "cancelled",
                        )
                self.store.update_resolve_status(resolve_id, "cancelled")
                return None
            if status == "pause_requested":
                self.store.update_resolve_status(resolve_id, "paused")
                return None
            if status in {"paused", "waiting"}:
                return None
            if status != "running":
                self.store.update_resolve_status(resolve_id, "running")

            commands = self.store.list_resolve_commands(resolve_id)
            dependencies = self.store.list_command_dependencies(resolve_id)
            by_id = {str(command["node_id"]): command for command in commands}
            required = {
                command_id: {
                    dependency
                    for candidate, dependency in dependencies
                    if candidate == command_id
                }
                for command_id in by_id
            }
            ready = sorted(
                command_id
                for command_id, command in by_id.items()
                if command["status"] == "queued"
                and all(
                    by_id[dependency]["status"] in _SUCCESS_COMMAND_STATUSES
                    for dependency in required.get(command_id, set())
                )
            )
            if ready:
                # A failure blocks only its dependents: independent commands
                # still run, so unrelated work (e.g. a driver that needs a
                # reboot) is not held back by a sibling.
                return by_id[ready[0]]

            failed = next(
                (command for command in commands
                 if command["status"] == "failed"),
                None,
            )
            if failed is not None:
                # Terminal: recovery never resumes a failed Resolve, and it
                # never becomes successful. Its waiting commands stay recorded
                # (``needs_reboot``); the next Resolve re-runs every unsettled
                # node and reconciles them.
                self.store.update_resolve_status(
                    resolve_id,
                    "failed",
                    failed.get("error") or {
                        "message": f"command failed: {failed['node_id']}"
                    },
                )
                return None

            desired_revision, _ = self.store.get_graph_revisions()
            if desired_revision != int(resolve["target_revision"]):
                # Desired state changed (e.g. a reboot request) while this
                # plan was executing or about to park: extend the plan before
                # parking or completing, so new work is never starved.
                self._refresh(resolve_id)
                continue

            if any(command["status"] == "waiting" for command in commands):
                # Reboot-blocked commands stay incomplete and keep their
                # dependents queued until recovery or resume re-runs them.
                self.store.update_resolve_status(resolve_id, "waiting")
                return None

            unfinished = [
                command for command in commands
                if command["status"] not in {
                    "succeeded",
                    "skipped",
                    "cancelled",
                }
            ]
            if unfinished:
                blocked = ", ".join(
                    str(command["node_id"]) for command in unfinished
                )
                self.store.update_resolve_status(
                    resolve_id,
                    "failed",
                    {"message": f"command DAG is blocked: {blocked}"},
                )
                return None

            self.store.set_applied_graph_snapshot(
                self._desired_snapshot().to_dict()
            )
            self.store.update_resolve_status(resolve_id, "succeeded")
            return None

    def _execute(self, resolve_id: str, command: dict[str, Any]) -> None:
        node_id = str(command["node_id"])
        self.store.update_command_status(resolve_id, node_id, "running", progress=0)
        payload = command["payload"]
        action = CommandAction(str(payload["action"]))
        try:
            if action == CommandAction.RESOLVE:
                entry = self.dag.get(node_id)
                input_value = self._desired_input(entry.parents)
                result = self.runner.resolve(entry.node, input_value)
                self._apply_result(node_id, result)
            else:
                before = NodeDefinition.from_dict(payload["before"])
                node = self._instantiate(before)
                input_value = self._applied_input(before, resolve_id)
                result = self.runner.remove(node, input_value)

            result_value = {
                "status": result.status.value,
                "output": _json_value(result.output),
                "error": result.error,
            }
            if result.status == NodeStatus.PENDING_REBOOT:
                self.store.update_command_status(
                    resolve_id,
                    node_id,
                    "waiting",
                    result=result_value,
                )
                return
            if result.status not in _SUCCESS_NODE_STATUSES:
                self.store.update_command_status(
                    resolve_id,
                    node_id,
                    "failed",
                    result=result_value,
                    error={"message": result.error or result.status.value},
                    progress=1,
                )
                return
            produced = action == CommandAction.RESOLVE and result.produced_nodes
            if produced:
                # Persist the produced subgraph before the command completes.
                # A crash before this commit leaves the command ``running``,
                # so recovery re-runs the idempotent producer; a crash after
                # it is caught by the desired-revision check, which refreshes
                # the plan with the persisted children.
                from zeropoint_agent.graph_transaction import graph_transaction
                with graph_transaction(self.dag):
                    self.dag.reconcile_produced(node_id, result.produced_nodes)
            if action == CommandAction.RESOLVE:
                entry = self.dag.get(node_id)
                if entry.node.on_result_applied(result):
                    # Node-owned config (e.g. a finished migration marker) is
                    # persisted before the command completes, so a crash here
                    # re-runs the idempotent resolve with the old marker.
                    self.store.set_runtime_config(
                        node_id,
                        self.dag._node_config(entry.node),
                    )
            self.store.update_command_status(
                resolve_id,
                node_id,
                "succeeded",
                result=result_value,
                progress=1,
            )
            if produced:
                self._refresh(resolve_id)
        except Exception as error:
            logger.exception("command %s/%s failed", resolve_id, node_id)
            self.store.update_command_status(
                resolve_id,
                node_id,
                "failed",
                error={"message": str(error)},
                progress=1,
            )

    def _apply_result(self, node_id: str, result: NodeResult) -> None:
        entry = self.dag.get(node_id)
        entry.status = result.status
        entry.output = result.output
        entry.error = result.error
        self.dag._persist_status(node_id, entry)

    def _refresh(self, resolve_id: str) -> None:
        resolve = self.store.get_resolve(resolve_id)
        if resolve is None:
            raise KeyError(f"resolve not found: {resolve_id}")
        # Compile against what this Resolve has already done, so deleted or
        # changed nodes it executed are compensated, never forgotten.
        applied = effective_applied(
            GraphSnapshot.from_dict(resolve["applied_graph"]),
            self.store.list_resolve_commands(resolve_id),
        )
        target_revision, _ = self.store.get_graph_revisions()
        plan = self._compile(applied)
        _, desired_value, diff, commands, dependencies = plan.to_store_values()
        if not self.store.refresh_resolve_plan(
            resolve_id,
            target_revision,
            desired_value,
            diff,
            commands,
            dependencies,
        ):
            logger.info("plan refresh of %s deferred until its running "
                        "command finishes", resolve_id)

    def _desired_snapshot(self) -> GraphSnapshot:
        snapshot = GraphSnapshot.from_store(self.store)
        nodes = dict(snapshot.nodes)
        for node_id, definition in nodes.items():
            entry = self.dag.nodes.get(node_id)
            if entry is None:
                continue
            nodes[node_id] = replace(
                definition,
                status=entry.status.value,
                output=_json_value(entry.output),
                output_type=_class_path(entry.output),
                error=entry.error,
            )
        return GraphSnapshot(nodes=nodes)

    def _refresh_node_ids(self) -> list[str]:
        settled = {
            NodeStatus.SUCCESS,
            NodeStatus.SUCCESS_SKIP,
            NodeStatus.SKIPPED,
        }
        return [
            node_id
            for node_id, entry in self.dag.nodes.items()
            if entry.node.refresh_on_resolve or entry.status not in settled
        ]

    def _desired_input(self, parents: list[str]) -> Any:
        values = [self.dag.get(parent_id).output for parent_id in parents]
        if not values:
            return None
        if len(values) == 1:
            return values[0]
        return dict(zip(parents, values))

    def _applied_input(self, definition: NodeDefinition,
                       resolve_id: str | None = None) -> Any:
        applied = GraphSnapshot.from_dict(
            self.store.get_applied_graph_snapshot()
        )
        if resolve_id is not None:
            # Parents this Resolve already (re)applied count with their new
            # outputs (compensating removal of a node added in this Resolve).
            applied = effective_applied(
                applied, self.store.list_resolve_commands(resolve_id),
            )
        values = []
        for parent_id in definition.parents:
            if parent_id not in applied.nodes:
                continue
            parent = applied.nodes[parent_id]
            entry = self.dag.nodes.get(parent_id)
            if parent.output_type is None and entry is not None \
                    and entry.output is not None:
                values.append(entry.output)
            else:
                values.append(_decode_output(parent))
        if not values:
            return None
        if len(values) == 1:
            return values[0]
        return dict(zip(definition.parents, values))

    def _instantiate(self, definition: NodeDefinition):
        node_type = _load_class(definition.node_class)
        node = node_type(**definition.config)
        node.id = definition.id
        node.dag = self.dag
        return node
