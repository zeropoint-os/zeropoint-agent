"""Execute one durable desired-versus-applied graph Resolve at a time."""

from __future__ import annotations

import importlib
import logging
import threading
import uuid
from dataclasses import asdict, is_dataclass, replace
from typing import Any

from zeropoint_agent.command_dag import (
    CommandAction,
    GraphSnapshot,
    NodeDefinition,
    compile_command_plan,
    persist_command_plan,
)
from zeropoint_agent.dag import DAG
from zeropoint_agent.graph_store import GraphStore
from zeropoint_agent.inode import NodeResult, NodeStatus, ResolveMode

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
    NodeStatus.PENDING_REBOOT,
}


class ResolveAlreadyActive(RuntimeError):
    pass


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
        mode: ResolveMode,
    ) -> None:
        self.dag = dag
        self.store = store
        self.mode = mode
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None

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
            desired = self._desired_snapshot()
            plan = compile_command_plan(
                applied,
                desired,
                refresh=self._refresh_node_ids(),
            )
            resolve_id = str(uuid.uuid4())
            persist_command_plan(self.store, resolve_id, target_revision, plan)
            self._launch(resolve_id)
            return self.describe(resolve_id)

    def recover(self) -> None:
        resolve_id = self.store.recover_active_resolve()
        if resolve_id is None:
            return
        current = self.store.get_resolve(resolve_id)
        if current is not None and current["status"] not in {
            "paused",
            "cancel_requested",
        }:
            self._launch(resolve_id)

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
        self.store.update_resolve_status(str(current["id"]), "cancel_requested")
        return self.describe(str(current["id"]))

    def pause(self) -> dict[str, Any]:
        current = self._require_active()
        if current["status"] not in {"queued", "running", "waiting"}:
            raise RuntimeError(f"cannot pause resolve in {current['status']}")
        self.store.update_resolve_status(str(current["id"]), "pause_requested")
        return self.describe(str(current["id"]))

    def resume(self) -> dict[str, Any]:
        current = self._require_active()
        if current["status"] not in {"paused", "pause_requested"}:
            raise RuntimeError(f"cannot resume resolve in {current['status']}")
        resolve_id = str(current["id"])
        self.store.update_resolve_status(resolve_id, "queued")
        self._launch(resolve_id)
        return self.describe(resolve_id)

    def _require_active(self) -> dict[str, Any]:
        current = self.store.get_current_resolve()
        if current is None:
            raise KeyError("no active resolve")
        return current

    def _launch(self, resolve_id: str) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run,
            args=(resolve_id,),
            name=f"resolve-{resolve_id[:8]}",
            daemon=True,
        )
        self._thread.start()

    def _run(self, resolve_id: str) -> None:
        try:
            self.store.update_resolve_status(resolve_id, "running")
            while True:
                resolve = self.store.get_resolve(resolve_id)
                if resolve is None:
                    return
                status = str(resolve["status"])
                if status == "cancel_requested":
                    for command in self.store.list_resolve_commands(resolve_id):
                        if command["status"] in {"queued", "blocked"}:
                            self.store.update_command_status(
                                resolve_id,
                                str(command["node_id"]),
                                "cancelled",
                            )
                    self.store.update_resolve_status(resolve_id, "cancelled")
                    return
                if status == "pause_requested":
                    self.store.update_resolve_status(resolve_id, "paused")
                    return
                if status == "paused":
                    return

                commands = self.store.list_resolve_commands(resolve_id)
                failed = next(
                    (command for command in commands
                     if command["status"] == "failed"),
                    None,
                )
                if failed is not None:
                    self.store.update_resolve_status(
                        resolve_id,
                        "failed",
                        failed.get("error") or {
                            "message": f"command failed: {failed['node_id']}"
                        },
                    )
                    return

                dependencies = self.store.list_command_dependencies(resolve_id)
                by_id = {
                    str(command["node_id"]): command for command in commands
                }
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
                        by_id[dependency]["status"]
                        in _SUCCESS_COMMAND_STATUSES
                        for dependency in required.get(command_id, set())
                    )
                )
                if ready:
                    self._execute(resolve_id, by_id[ready[0]])
                    continue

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
                    return

                desired_revision, _ = self.store.get_graph_revisions()
                if desired_revision != int(resolve["target_revision"]):
                    self._refresh(resolve_id)
                    continue

                self.store.set_applied_graph_snapshot(
                    self._desired_snapshot().to_dict()
                )
                self.store.update_resolve_status(resolve_id, "succeeded")
                return
        except Exception as error:
            logger.exception("resolve %s failed", resolve_id)
            try:
                self.store.update_resolve_status(
                    resolve_id,
                    "failed",
                    {"message": str(error)},
                )
            except Exception:
                logger.exception("failed to persist Resolve failure")

    def _execute(self, resolve_id: str, command: dict[str, Any]) -> None:
        node_id = str(command["node_id"])
        self.store.update_command_status(resolve_id, node_id, "running", progress=0)
        payload = command["payload"]
        action = CommandAction(str(payload["action"]))
        try:
            if action == CommandAction.RESOLVE:
                entry = self.dag.get(node_id)
                node = entry.node
                input_value = self._desired_input(entry.parents)
                verify_result = node.verify(self.mode)
                result = (
                    verify_result
                    if verify_result.status == NodeStatus.SUCCESS
                    else node.resolve(input_value, self.mode)
                )
                self._apply_result(node_id, result)
            else:
                before = NodeDefinition.from_dict(payload["before"])
                node = self._instantiate(before)
                input_value = self._applied_input(before)
                remove_with_input = getattr(node, "remove_with_input", None)
                result = (
                    remove_with_input(input_value, self.mode)
                    if callable(remove_with_input)
                    else node.remove(self.mode)
                )
                for unit in result.systemd_units:
                    self.dag._write_systemd_unit(unit)

            result_value = {
                "status": result.status.value,
                "output": _json_value(result.output),
                "error": result.error,
            }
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
            self.store.update_command_status(
                resolve_id,
                node_id,
                "succeeded",
                result=result_value,
                progress=1,
            )
            if action == CommandAction.RESOLVE and result.produced_nodes:
                from zeropoint_agent.graph_transaction import graph_transaction
                with graph_transaction(self.dag):
                    self.dag.reconcile_produced(node_id, result.produced_nodes)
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
        for unit in result.systemd_units:
            self.dag._write_systemd_unit(unit)
        self.dag._persist_status(node_id, entry)

    def _refresh(self, resolve_id: str) -> None:
        resolve = self.store.get_resolve(resolve_id)
        if resolve is None:
            raise KeyError(f"resolve not found: {resolve_id}")
        applied = GraphSnapshot.from_dict(resolve["applied_graph"])
        target_revision, _ = self.store.get_graph_revisions()
        desired = self._desired_snapshot()
        plan = compile_command_plan(
            applied,
            desired,
            refresh=self._refresh_node_ids(),
        )
        _, desired_value, diff, commands, dependencies = plan.to_store_values()
        self.store.refresh_resolve_plan(
            resolve_id,
            target_revision,
            desired_value,
            diff,
            commands,
            dependencies,
        )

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

    def _applied_input(self, definition: NodeDefinition) -> Any:
        applied = GraphSnapshot.from_dict(
            self.store.get_applied_graph_snapshot()
        )
        values = [
            _decode_output(applied.nodes[parent_id])
            for parent_id in definition.parents
            if parent_id in applied.nodes
        ]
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
