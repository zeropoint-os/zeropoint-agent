"""Full-graph diff to durable command-DAG compilation."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from zeropoint_agent.command_dag import (
    CommandAction,
    GraphDiff,
    GraphSnapshot,
    NodeDefinition,
    compile_command_plan,
    persist_command_plan,
)
from zeropoint_agent.sqlite_store import SQLiteGraphStore


def definition(
    node_id: str,
    *,
    parents: tuple[str, ...] = (),
    value: str = "value",
) -> NodeDefinition:
    return NodeDefinition(
        id=node_id,
        node_type="TestNode",
        node_class="tests.TestNode",
        config={"value": value},
        parents=parents,
        perms="rwd",
    )


def snapshot(*nodes: NodeDefinition) -> GraphSnapshot:
    return GraphSnapshot(nodes={node.id: node for node in nodes})


class CommandDagCompilerTests(unittest.TestCase):
    def test_additions_follow_desired_topology(self):
        desired = snapshot(
            definition("root"),
            definition("child", parents=("root",)),
        )
        plan = compile_command_plan(GraphSnapshot.empty(), desired)

        self.assertEqual(plan.diff.added, ("child", "root"))
        self.assertEqual(
            plan.commands["root"].action,
            CommandAction.RESOLVE,
        )
        self.assertEqual(plan.dependencies, (("child", "root"),))
        self.assertEqual(plan.topological_order(), ["root", "child"])

    def test_removals_reverse_applied_topology(self):
        applied = snapshot(
            definition("root"),
            definition("child", parents=("root",)),
        )
        plan = compile_command_plan(applied, GraphSnapshot.empty())

        self.assertEqual(plan.diff.removed, ("child", "root"))
        self.assertEqual(
            plan.commands["root"].action,
            CommandAction.REMOVE,
        )
        self.assertEqual(plan.dependencies, (("root", "child"),))
        self.assertEqual(plan.topological_order(), ["child", "root"])

    def test_reparent_reconciles_child_before_removing_old_parent(self):
        applied = snapshot(
            definition("old_parent"),
            definition("child", parents=("old_parent",)),
        )
        desired = snapshot(
            definition("new_parent"),
            definition("child", parents=("new_parent",)),
        )
        plan = compile_command_plan(applied, desired)

        self.assertEqual(plan.diff.added, ("new_parent",))
        self.assertEqual(plan.diff.updated, ("child",))
        self.assertEqual(plan.diff.removed, ("old_parent",))
        self.assertEqual(
            set(plan.dependencies),
            {
                ("child", "new_parent"),
                ("old_parent", "child"),
            },
        )
        self.assertEqual(
            plan.topological_order(),
            ["new_parent", "child", "old_parent"],
        )

    def test_definition_change_is_a_resolve_command(self):
        applied = snapshot(definition("node", value="old"))
        desired = snapshot(definition("node", value="new"))
        plan = compile_command_plan(applied, desired)

        self.assertEqual(plan.diff, GraphDiff(updated=("node",)))
        command = plan.commands["node"]
        self.assertEqual(command.before.config["value"], "old")
        self.assertEqual(command.after.config["value"], "new")

    def test_refreshing_producer_waits_for_removed_output(self):
        applied = snapshot(
            definition("inventory"),
            NodeDefinition(
                id="inventory/device",
                node_type="Device",
                node_class="tests.Device",
                config={},
                parents=("inventory",),
                producer_id="inventory",
            ),
        )
        desired = snapshot(definition("inventory"))
        plan = compile_command_plan(
            applied,
            desired,
            refresh=["inventory"],
        )

        self.assertIn(("inventory", "inventory/device"), plan.dependencies)
        self.assertEqual(
            plan.topological_order(),
            ["inventory/device", "inventory"],
        )


class CommandDagPersistenceTests(unittest.TestCase):
    def test_plan_and_dependencies_are_persisted_atomically(self):
        with tempfile.TemporaryDirectory() as root:
            store = SQLiteGraphStore(str(Path(root) / "state.db"))
            try:
                desired = snapshot(
                    definition("root"),
                    definition("child", parents=("root",)),
                )
                plan = compile_command_plan(GraphSnapshot.empty(), desired)
                persist_command_plan(store, "resolve-1", 1, plan)

                current = store.get_current_resolve()
                self.assertEqual(current["id"], "resolve-1")
                self.assertEqual(current["diff"]["added"], ["child", "root"])
                commands = store.list_resolve_commands("resolve-1")
                self.assertEqual(
                    [command["node_id"] for command in commands],
                    ["child", "root"],
                )
                self.assertEqual(
                    store.list_command_dependencies("resolve-1"),
                    [("child", "root")],
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    persist_command_plan(store, "resolve-2", 1, plan)
            finally:
                store.close()

    def test_invalid_dependency_rolls_back_the_whole_resolve(self):
        with tempfile.TemporaryDirectory() as root:
            store = SQLiteGraphStore(str(Path(root) / "state.db"))
            try:
                desired = snapshot(definition("root"))
                plan = compile_command_plan(GraphSnapshot.empty(), desired)
                applied, wanted, diff, commands, _ = plan.to_store_values()
                with self.assertRaises(sqlite3.IntegrityError):
                    store.create_resolve_plan(
                        "resolve-invalid",
                        1,
                        applied,
                        wanted,
                        diff,
                        commands,
                        [("missing", "root")],
                    )
                self.assertIsNone(store.get_current_resolve())
                self.assertEqual(
                    store.list_resolve_commands("resolve-invalid"),
                    [],
                )
            finally:
                store.close()

    def test_applied_snapshot_round_trips(self):
        with tempfile.TemporaryDirectory() as root:
            store = SQLiteGraphStore(str(Path(root) / "state.db"))
            try:
                value = snapshot(definition("root")).to_dict()
                store.set_applied_graph_snapshot(value)
                self.assertEqual(store.get_applied_graph_snapshot(), value)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
