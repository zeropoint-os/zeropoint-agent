"""Resolve engine contract: direct node execution, blocking, and recovery."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.command_dag import (
    GraphSnapshot,
    compile_command_plan,
    persist_command_plan,
)
from zeropoint_agent.dag import DAG
from zeropoint_agent.graph_transaction import graph_transaction
from zeropoint_agent.inode import INode, NodeResult
from zeropoint_agent.nodes.config.directory import DirectoryVar
from zeropoint_agent.nodes.config.namespace import Namespace, NamespaceResult
from zeropoint_agent.nodes.config.var import Var
from zeropoint_agent.resolve_engine import ResolveEngine
from zeropoint_agent.sqlite_store import SQLiteGraphStore


class RecordingRunner:
    """Runs real pure nodes while recording calls; can force reboot waits."""

    def __init__(self, pending_reboot=(), failing=()):
        self.calls = []
        self.pending_reboot = set(pending_reboot)
        self.failing = set(failing)

    def resolve(self, node, input):
        self.calls.append(("resolve", node.id, input))
        if node.id in self.pending_reboot:
            return NodeResult.pending_reboot()
        if node.id in self.failing:
            return NodeResult.failed(f"{node.id} is broken")
        return node.resolve(input)

    def remove(self, node, input):
        self.calls.append(("remove", node.id, input))
        return node.remove(input)

    def ids(self, action="resolve"):
        return [node_id for kind, node_id, _ in self.calls if kind == action]


class ResolveEngineTests(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._root.name) / "state.db")
        self.store = SQLiteGraphStore(self.db_path)
        self.dag = DAG(store=self.store)
        self.dag.add("root", Namespace(name="root"), perms="rwd")
        self.dag.add(
            "root/child",
            Var(name="child", value="value"),
            parents=["root"],
            perms="rwd",
        )
        self.dag.add("other", Var(name="other", value="x"), perms="rwd")

    def tearDown(self):
        self.store.close()
        self._root.cleanup()

    def run_engine(self, engine, operation):
        description = operation()
        if engine._thread is not None:
            engine._thread.join(timeout=10)
        return engine.current() or description

    def commands(self, description):
        return {node["id"]: node for node in description["nodes"]}

    def test_engine_invokes_resolve_directly_with_parent_output(self):
        runner = RecordingRunner()
        engine = ResolveEngine(self.dag, self.store, runner)
        result = self.run_engine(engine, engine.start)

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(runner.ids(), ["other", "root", "root/child"])
        child_input = next(
            input for kind, node_id, input in runner.calls
            if node_id == "root/child"
        )
        self.assertEqual(child_input, NamespaceResult(name="root", path="root"))
        self.assertFalse(hasattr(INode, "verify"))

    def test_remove_receives_applied_parent_output(self):
        runner = RecordingRunner()
        engine = ResolveEngine(self.dag, self.store, runner)
        self.run_engine(engine, engine.start)

        self.dag.remove("root/child")
        result = self.run_engine(engine, engine.start)

        self.assertEqual(result["status"], "succeeded")
        removed = [
            (node_id, input) for kind, node_id, input in runner.calls
            if kind == "remove"
        ]
        self.assertEqual(
            removed,
            [("root/child", NamespaceResult(name="root", path="root"))],
        )

    def test_reboot_blocked_command_blocks_dependents_until_recovery(self):
        runner = RecordingRunner(pending_reboot={"root"})
        engine = ResolveEngine(self.dag, self.store, runner)
        waiting = self.run_engine(engine, engine.start)

        self.assertEqual(waiting["status"], "waiting")
        self.assertTrue(waiting["needs_reboot"])
        commands = self.commands(waiting)
        self.assertEqual(commands["root"]["status"], "waiting")
        self.assertEqual(commands["root/child"]["status"], "queued")
        self.assertEqual(commands["other"]["status"], "succeeded")
        self.assertNotIn("root/child", runner.ids())

        # Simulate an agent restart after the reboot.
        self.store.close()
        self.store = SQLiteGraphStore(self.db_path)
        dag = DAG(store=self.store)
        restarted = RecordingRunner()
        engine = ResolveEngine(dag, self.store, restarted)
        result = self.run_engine(engine, engine.recover)

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(restarted.ids(), ["root", "root/child"])
        self.assertIn(
            "root/child",
            self.store.get_applied_graph_snapshot()["nodes"],
        )

    def resolve_count(self):
        return self.store._conn.execute(
            "SELECT COUNT(*) FROM resolves").fetchone()[0]

    def test_mutation_while_waiting_extends_the_same_resolve(self):
        runner = RecordingRunner(pending_reboot={"root"})
        engine = ResolveEngine(self.dag, self.store, runner)
        waiting = self.run_engine(engine, engine.start)
        self.assertEqual(waiting["status"], "waiting")
        resolve_id = self.store.get_current_resolve()["id"]
        runner.calls.clear()

        # Previously only a 409: new independent desired state while parked.
        self.dag.add("late", Var(name="late", value="y"), perms="rwd")
        extended = self.run_engine(engine, engine.submit)

        self.assertEqual(extended["status"], "waiting")
        self.assertEqual(self.store.get_current_resolve()["id"], resolve_id)
        self.assertEqual(self.resolve_count(), 1)
        commands = self.commands(extended)
        self.assertEqual(commands["late"]["status"], "succeeded")
        # The reboot-blocked command is neither re-run nor marked done, and
        # its dependent stays blocked.
        self.assertEqual(runner.ids(), ["late"])
        self.assertEqual(commands["root"]["status"], "waiting")
        self.assertEqual(commands["root"]["node_status"], "pending_reboot")
        self.assertEqual(commands["root/child"]["status"], "queued")
        self.assertEqual(extended["target_revision"],
                         self.store.get_graph_revisions()[0])

        # Submitting again with nothing new re-parks without running anything.
        runner.calls.clear()
        again = self.run_engine(engine, engine.submit)
        self.assertEqual(again["status"], "waiting")
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.resolve_count(), 1)

        # After the reboot the same Resolve recovers and completes.
        restarted = RecordingRunner()
        engine = ResolveEngine(self.dag, self.store, restarted)
        done = self.run_engine(engine, engine.recover)
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(restarted.ids(), ["root", "root/child"])
        self.assertEqual(self.resolve_count(), 1)
        self.assertIn("late", self.store.get_applied_graph_snapshot()["nodes"])

    def test_mutation_during_execution_is_planned_before_parking(self):
        dag = self.dag

        class MutatingRunner(RecordingRunner):
            def resolve(self, node, input):
                if node.id == "other" and "late" not in dag.nodes:
                    dag.add("late", Var(name="late", value="y"), perms="rwd")
                return super().resolve(node, input)

        runner = MutatingRunner(pending_reboot={"root"})
        engine = ResolveEngine(self.dag, self.store, runner)
        waiting = self.run_engine(engine, engine.start)

        self.assertEqual(waiting["status"], "waiting")
        commands = self.commands(waiting)
        self.assertEqual(commands["late"]["status"], "succeeded")
        self.assertEqual(commands["root"]["status"], "waiting")
        self.assertEqual(runner.ids().count("root"), 1)
        self.assertEqual(waiting["target_revision"],
                         self.store.get_graph_revisions()[0])

    # -- complete plan reconciliation on refresh --------------------------

    def waiting_engine(self, runner=None):
        runner = runner or RecordingRunner(pending_reboot={"root"})
        engine = ResolveEngine(self.dag, self.store, runner)
        waiting = self.run_engine(engine, engine.start)
        self.assertEqual(waiting["status"], "waiting")
        return engine, runner

    def test_added_then_deleted_while_waiting_is_compensated(self):
        """An Exposure-like node added and executed in a waiting Resolve,
        then deleted, must be removed, not left as an untracked effect."""
        engine, runner = self.waiting_engine()
        self.dag.add("late", Var(name="late", value="y"), perms="rwd")
        added = self.run_engine(engine, engine.submit)
        self.assertEqual(self.commands(added)["late"]["status"], "succeeded")
        runner.calls.clear()

        self.dag.remove("late")
        removed = self.run_engine(engine, engine.submit)
        self.assertEqual(removed["status"], "waiting")
        commands = self.commands(removed)
        self.assertEqual(commands["late"]["action"], "remove")
        self.assertEqual(commands["late"]["status"], "succeeded")
        self.assertEqual(runner.ids("remove"), ["late"])
        self.assertEqual(runner.ids(), [])
        self.assertEqual(commands["root"]["status"], "waiting")
        self.assertEqual(self.resolve_count(), 1)

        restarted = RecordingRunner()
        engine = ResolveEngine(self.dag, self.store, restarted)
        done = self.run_engine(engine, engine.recover)
        self.assertEqual(done["status"], "succeeded")
        self.assertNotIn("late", restarted.ids() + restarted.ids("remove"))
        self.assertNotIn("late",
                         self.store.get_applied_graph_snapshot()["nodes"])

    def test_queued_command_deleted_before_running_disappears(self):
        engine, runner = self.waiting_engine()
        # Blocked behind the reboot-waiting root: queued, never run.
        self.dag.add("root/late", Var(name="late", value="y"),
                     parents=["root"], perms="rwd")
        extended = self.run_engine(engine, engine.submit)
        self.assertEqual(self.commands(extended)["root/late"]["status"],
                         "queued")
        runner.calls.clear()

        self.dag.remove("root/late")
        pruned = self.run_engine(engine, engine.submit)
        self.assertNotIn("root/late", self.commands(pruned))
        self.assertNotIn(
            "root/late",
            {c for c, _ in self.store.list_command_dependencies(
                self.store.get_current_resolve()["id"])},
        )
        self.assertEqual(runner.calls, [])

        restarted = RecordingRunner()
        engine = ResolveEngine(self.dag, self.store, restarted)
        done = self.run_engine(engine, engine.recover)
        self.assertEqual(done["status"], "succeeded")
        self.assertNotIn("root/late", restarted.ids() + restarted.ids("remove"))

    def test_succeeded_addition_changed_reruns_with_new_definition(self):
        engine, runner = self.waiting_engine()
        self.dag.add("late", Var(name="late", value="y"), perms="rwd")
        self.run_engine(engine, engine.submit)
        runner.calls.clear()
        with graph_transaction(self.dag):
            self.dag.get("late").node.value = "z"
            self.store.set_config("late", {"name": "late", "value": "z"})
        changed = self.run_engine(engine, engine.submit)
        self.assertEqual(runner.ids(), ["late"])
        self.assertEqual(self.commands(changed)["late"]["status"], "succeeded")
        self.assertEqual(self.commands(changed)["root"]["status"], "waiting")

    def test_dependency_change_unblocks_a_queued_command(self):
        engine, runner = self.waiting_engine()
        self.dag.add("root/late", Var(name="late", value="y"),
                     parents=["root"], perms="rwd")
        self.run_engine(engine, engine.submit)
        runner.calls.clear()
        # Re-declared without the reboot-blocked parent: no longer blocked.
        self.dag.remove("root/late")
        self.dag.add("late", Var(name="late", value="y"), perms="rwd")
        rewired = self.run_engine(engine, engine.submit)
        commands = self.commands(rewired)
        self.assertNotIn("root/late", commands)
        self.assertEqual(commands["late"]["status"], "succeeded")
        self.assertEqual(runner.ids(), ["late"])
        resolve_id = self.store.get_current_resolve()["id"]
        self.assertEqual(
            [d for d in self.store.list_command_dependencies(resolve_id)
             if "late" in d], [],
        )

    def test_refresh_is_crash_safe_and_recovers_reconciled_plan(self):
        engine, runner = self.waiting_engine()
        self.dag.add("late", Var(name="late", value="y"), perms="rwd")
        self.run_engine(engine, engine.submit)
        self.dag.remove("late")
        # The refresh commits, then the agent dies before executing.
        engine._launch = lambda resolve_id: None
        engine.submit()
        self.store.close()

        self.store = SQLiteGraphStore(self.db_path)
        self.dag = DAG(store=self.store)
        restarted = RecordingRunner()
        engine = ResolveEngine(self.dag, self.store, restarted)
        done = self.run_engine(engine, engine.recover)
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(restarted.ids("remove"), ["late"])
        self.assertNotIn("late",
                         self.store.get_applied_graph_snapshot()["nodes"])

    def test_refresh_never_rewrites_a_running_command(self):
        engine, runner = self.waiting_engine()
        self.dag.add("late", Var(name="late", value="y"), perms="rwd")
        engine._launch = lambda resolve_id: None
        engine.submit()
        resolve_id = str(self.store.get_current_resolve()["id"])
        before = int(self.store.get_resolve(resolve_id)["target_revision"])
        self.store.update_command_status(resolve_id, "late", "running")

        self.dag.remove("late")
        engine._refresh(resolve_id)
        resolve = self.store.get_resolve(resolve_id)
        self.assertEqual(int(resolve["target_revision"]), before)
        late = self.commands(engine.describe(resolve_id))["late"]
        self.assertEqual((late["action"], late["status"]),
                         ("resolve", "running"))

        # The running resolve finishes; the next refresh compensates it.
        self.store.update_command_status(resolve_id, "late", "succeeded")
        engine._refresh(resolve_id)
        late = self.commands(engine.describe(resolve_id))["late"]
        self.assertEqual((late["action"], late["status"]),
                         ("remove", "queued"))
        self.assertEqual(int(self.store.get_resolve(resolve_id)[
            "target_revision"]), self.store.get_graph_revisions()[0])

    def test_paused_resolve_is_not_extended(self):
        from zeropoint_agent.resolve_engine import ResolveNotExtendable
        runner = RecordingRunner(pending_reboot={"root"})
        engine = ResolveEngine(self.dag, self.store, runner)
        self.run_engine(engine, engine.start)
        paused = self.run_engine(engine, engine.pause)
        self.assertEqual(paused["status"], "paused")
        self.dag.add("late", Var(name="late", value="y"), perms="rwd")
        with self.assertRaises(ResolveNotExtendable):
            engine.submit()
        self.assertNotIn("late", self.commands(engine.current()))

    def test_refresh_keeps_progress_unless_command_intent_changes(self):
        runner = RecordingRunner(pending_reboot={"root", "other"})
        engine = ResolveEngine(self.dag, self.store, runner)
        self.run_engine(engine, engine.start)
        runner.calls.clear()
        # Changing a waiting node's desired config is new intent: it reruns.
        with graph_transaction(self.dag):
            self.dag.get("other").node.value = "changed"
            self.store.set_config("other", {"name": "other",
                                            "value": "changed"})
        result = self.run_engine(engine, engine.submit)
        self.assertEqual(runner.ids(), ["other"])
        self.assertEqual(self.commands(result)["root"]["status"], "waiting")

    def test_failed_resolve_stays_failed_and_next_resolve_reconciles(self):
        """Physical finding: a sibling ERROR failed the Resolve while the
        NIC waited for a reboot; after the reboot the record stayed stale."""
        runner = RecordingRunner(pending_reboot={"root"}, failing={"other"})
        engine = ResolveEngine(self.dag, self.store, runner)
        failed = self.run_engine(engine, engine.start)

        self.assertEqual(failed["status"], "failed")
        self.assertIn("other is broken", failed["error"]["message"])
        self.assertTrue(failed["needs_reboot"])
        commands = self.commands(failed)
        # "other" fails first; the independent "root" still runs and waits,
        # and only its own dependent stays queued.
        self.assertEqual(commands["other"]["status"], "failed")
        self.assertEqual(commands["root"]["status"], "waiting")
        self.assertEqual(commands["root/child"]["status"], "queued")
        self.assertEqual(self.dag.get("root").status.value, "pending_reboot")
        failed_id = self.store.get_latest_resolve()["id"]

        # Reboot + agent restart: a failed Resolve is never resumed.
        runner.pending_reboot.clear()
        runner.calls.clear()
        engine.recover()
        self.assertEqual(runner.calls, [])
        self.assertEqual(engine.describe(failed_id)["status"], "failed")

        # After fixing the error, a new Resolve re-runs every unsettled node.
        runner.failing.clear()
        done = self.run_engine(engine, engine.start)
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(sorted(runner.ids()), ["other", "root", "root/child"])
        for node_id in ("other", "root", "root/child"):
            self.assertEqual(self.dag.get(node_id).status.value, "success")
        # History stays truthful.
        self.assertEqual(engine.describe(failed_id)["status"], "failed")

    def test_resume_rechecks_reboot_blocked_commands(self):
        runner = RecordingRunner(pending_reboot={"root"})
        engine = ResolveEngine(self.dag, self.store, runner)
        self.run_engine(engine, engine.start)

        runner.pending_reboot.clear()
        result = self.run_engine(engine, engine.resume)

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(runner.ids().count("root"), 2)

    def test_cancel_waiting_resolve_cancels_incomplete_commands(self):
        runner = RecordingRunner(pending_reboot={"root"})
        engine = ResolveEngine(self.dag, self.store, runner)
        self.run_engine(engine, engine.start)

        result = self.run_engine(engine, engine.cancel)

        self.assertEqual(result["status"], "cancelled")
        commands = self.commands(result)
        self.assertEqual(commands["root"]["status"], "cancelled")
        self.assertEqual(commands["root/child"]["status"], "cancelled")
        self.assertIsNone(self.store.get_current_resolve())

    def test_interrupted_command_is_rerun_on_recovery(self):
        plan = compile_command_plan(
            GraphSnapshot.from_dict(self.store.get_applied_graph_snapshot()),
            GraphSnapshot.from_store(self.store),
        )
        revision, _ = self.store.get_graph_revisions()
        persist_command_plan(self.store, "crashed", revision, plan)
        self.store.update_resolve_status("crashed", "running")
        self.store.update_command_status("crashed", "root", "running")

        runner = RecordingRunner()
        engine = ResolveEngine(self.dag, self.store, runner)
        result = self.run_engine(engine, engine.recover)

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(runner.ids(), ["other", "root", "root/child"])
        self.assertEqual(self.commands(result)["root"]["status"], "succeeded")

    def _crash_producer_then_recover(self, crash_patch):
        """Crash while ``root`` produces ``root/made``; restart and recover."""
        runner = ProducingRunner()
        engine = ResolveEngine(self.dag, self.store, runner)
        engine._launch = lambda resolve_id: None
        engine.start()
        resolve_id = str(self.store.get_current_resolve()["id"])
        with crash_patch(engine), self.assertRaises(_Crash):
            engine._run(resolve_id)

        self.store.close()
        self.store = SQLiteGraphStore(self.db_path)
        dag = DAG(store=self.store)
        restarted = ProducingRunner()
        engine = ResolveEngine(dag, self.store, restarted)
        result = self.run_engine(engine, engine.recover)

        self.assertEqual(result["status"], "succeeded")
        self.assertIn("root/made", dag.nodes)
        self.assertEqual(
            self.commands(result)["root/made"]["status"], "succeeded",
        )
        self.assertIn("root/made", restarted.ids())
        self.assertIn(
            "root/made",
            self.store.get_applied_graph_snapshot()["nodes"],
        )
        return restarted

    def test_crash_before_produced_children_persist_reruns_producer(self):
        def crash_in_reconcile(engine):
            return patch.object(
                engine.dag, "reconcile_produced", side_effect=_Crash(),
            )

        restarted = self._crash_producer_then_recover(crash_in_reconcile)
        self.assertIn("root", restarted.ids())

    def test_crash_after_children_persist_before_success_recovers(self):
        def crash_on_success(engine):
            original = engine.store.update_command_status

            def update(resolve_id, node_id, status, **kwargs):
                if node_id == "root" and status == "succeeded":
                    self.assertIsNotNone(self.store.get_node("root/made"))
                    raise _Crash()
                return original(resolve_id, node_id, status, **kwargs)

            return patch.object(engine.store, "update_command_status", update)

        self._crash_producer_then_recover(crash_on_success)


class DirectoryVarMigrationTests(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.base = Path(self._root.name)
        self.store = SQLiteGraphStore(str(self.base / "state.db"))
        self.dag = DAG(store=self.store)
        self.a, self.b, self.c = (str(self.base / n) for n in "abc")
        Path(self.a).mkdir()
        (Path(self.a) / "data.txt").write_text("live")
        self.dag.add("dir", DirectoryVar(name="dir", value=self.a), perms="rwd")
        self.engine = ResolveEngine(self.dag, self.store, RecordingRunner())
        self.resolve()

    def tearDown(self):
        self.store.close()
        self._root.cleanup()

    def resolve(self):
        self.engine.start()
        self.engine._thread.join(timeout=10)
        return self.engine.current()

    def edit_value(self, value):
        """Apply a value edit the way the mutation handler does."""
        entry = self.dag.get("dir")
        old = self.dag._node_config(entry.node)
        with graph_transaction(self.dag):
            entry.node.on_config_changed(old, {**old, "value": value})
            entry.node.value = value
            self.store.set_config("dir", self.dag._node_config(entry.node))

    def stored_previous(self):
        return self.store.get_node("dir").config.get("previous_value")

    def test_consecutive_edits_move_from_earliest_unresolved_source(self):
        self.edit_value(self.b)
        self.edit_value(self.c)
        self.assertEqual(self.stored_previous(), self.a)

        result = self.resolve()

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual((Path(self.c) / "data.txt").read_text(), "live")
        self.assertFalse(Path(self.a).exists())
        self.assertIsNone(self.stored_previous())

    def test_failed_move_keeps_source_for_retry_after_another_edit(self):
        Path(self.b).mkdir()  # destination conflict: the move must fail
        self.edit_value(self.b)
        failed = self.resolve()

        self.assertEqual(failed["status"], "failed")
        self.assertEqual(self.stored_previous(), self.a)
        self.assertTrue((Path(self.a) / "data.txt").exists())

        self.edit_value(self.c)
        result = self.resolve()

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual((Path(self.c) / "data.txt").read_text(), "live")
        self.assertIsNone(self.stored_previous())

    def test_edit_back_to_unresolved_source_cancels_move(self):
        self.edit_value(self.b)
        self.edit_value(self.a)

        self.assertIsNone(self.stored_previous())
        self.assertEqual(self.resolve()["status"], "succeeded")
        self.assertTrue((Path(self.a) / "data.txt").exists())


class _Crash(BaseException):
    """Simulates process death: not caught by the engine's error handling."""


class ProducingRunner(RecordingRunner):
    def resolve(self, node, input):
        result = super().resolve(node, input)
        if node.id == "root":
            result.produce(
                "root/made", Var(name="made", value="v"), parents=["root"],
            )
        return result


if __name__ == "__main__":
    unittest.main()
