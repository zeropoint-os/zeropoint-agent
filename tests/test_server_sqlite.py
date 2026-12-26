"""REST API integration against the SQLite-backed desired/applied graph."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient

from fake_runner import GraphOnlyRunner
from test_reboot import FakeSystemd
from zeropoint_agent.handlers import resolve as resolve_handlers
from zeropoint_agent.handlers import NODE_REGISTRY
from zeropoint_agent.inode import NodeResult
from zeropoint_agent.nodes.system.reboot import Reboot
from zeropoint_agent.server import create_app


_ACTIVE = {
    "queued",
    "running",
    "pause_requested",
    "cancel_requested",
}


class FakeHostRunner(GraphOnlyRunner):
    """GraphOnlyRunner whose Reboot stays pending until marked complete."""

    def __init__(self, needs_reboot=()) -> None:
        self.reboot_completed = False
        # Nodes (like driver nodes) that converge only after a reboot.
        self.needs_reboot = set(needs_reboot)
        self.calls = []

    def resolve(self, node, input):
        self.calls.append(node.id)
        if isinstance(node, Reboot) and node.request_id:
            if not self.reboot_completed:
                return NodeResult.pending_reboot()
        if node.id in self.needs_reboot and not self.reboot_completed:
            return NodeResult.pending_reboot()
        return super().resolve(node, input)


class BootRunner(GraphOnlyRunner):
    """Runs the real Reboot node (fake systemd/boot ID); hardware nodes
    converge only once the boot ID differs from the first boot."""

    def __init__(self, systemd, needs_reboot=()) -> None:
        self.systemd = systemd
        self.first_boot = systemd.boot
        self.needs_reboot = set(needs_reboot)
        self.calls = []

    def resolve(self, node, input):
        self.calls.append(node.id)
        if isinstance(node, Reboot):
            return node.resolve(input)
        if node.id in self.needs_reboot and \
                self.systemd.boot == self.first_boot:
            return NodeResult.pending_reboot()
        return super().resolve(node, input)


class ServerSQLiteTests(unittest.TestCase):
    @contextmanager
    def client(self, *, seed: bool = False, runner=None):
        with tempfile.TemporaryDirectory() as root:
            previous = {
                key: os.environ.get(key)
                for key in (
                    "ZEROPOINT_ROOT_PATH",
                    "ZEROPOINT_MDNS_ADVERTISE",
                    "ZEROPOINT_SEED_ROOTS",
                )
            }
            os.environ["ZEROPOINT_ROOT_PATH"] = root
            os.environ["ZEROPOINT_MDNS_ADVERTISE"] = "0"
            if seed:
                os.environ["ZEROPOINT_SEED_ROOTS"] = "1"
            else:
                os.environ.pop("ZEROPOINT_SEED_ROOTS", None)
            try:
                app = create_app(node_runner=runner or FakeHostRunner())
                with TestClient(app) as client:
                    yield client
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def wait_for_resolve(self, client: TestClient) -> dict:
        for _ in range(200):
            response = client.get("/api/graph/resolve")
            self.assertEqual(response.status_code, 200, response.text)
            value = response.json()
            if value["status"] not in _ACTIVE:
                return value
            time.sleep(0.01)
        self.fail("Resolve did not complete")

    @staticmethod
    def create_namespace(client: TestClient, node_id: str) -> None:
        response = client.post("/api/graph/nodes", json={
            "id": node_id,
            "type": "namespace",
            "config": {"name": node_id.rsplit("/", 1)[-1]},
            "parents": [],
            "perms": "rwd",
        })
        if response.status_code != 200:
            raise AssertionError(response.text)

    def test_managed_filesystem_creation_requires_confirmation(self):
        spec = {
            "id": "data", "type": "ext4", "config": {}, "parents": [],
            "perms": "rwd",
        }
        with self.client() as client:
            missing = client.post("/api/graph/nodes", json=spec)
            self.assertEqual(missing.status_code, 422, missing.text)
            self.assertIn("confirm", missing.text)
            self.assertEqual(
                client.get("/api/graph/nodes/data").status_code, 404,
            )

            created = client.post(
                "/api/graph/nodes", json={**spec, "confirm": True},
            )
            self.assertEqual(created.status_code, 200, created.text)

            retarget = client.put("/api/graph/nodes/data", json={
                "type": "ext4", "parents": ["elsewhere"],
            })
            self.assertEqual(retarget.status_code, 400, retarget.text)
            self.assertIn("confirm", retarget.text)

            label = client.put("/api/graph/nodes/data", json={
                "type": "ext4", "config": {"label": "data"},
            })
            self.assertEqual(label.status_code, 200, label.text)

            plain = client.post("/api/graph/nodes", json={
                "id": "v", "type": "var", "config": {"name": "v"},
                "confirm": True,
            })
            self.assertEqual(plain.status_code, 422, plain.text)
            self.assertIn("confirm", plain.text)

    def test_creation_confirmation_is_a_schema_field_constrained_to_true(self):
        spec = create_app().openapi()
        schemas = spec["components"]["schemas"]
        # Follow the create body the same way the WebUI does.
        body = spec["paths"]["/api/graph/nodes"]["post"]["requestBody"]
        ref = body["content"]["application/json"]["schema"]["$ref"]
        while "$ref" in schemas[ref.rsplit("/", 1)[-1]]:
            ref = schemas[ref.rsplit("/", 1)[-1]]["$ref"]
        mapping = schemas[ref.rsplit("/", 1)[-1]]["discriminator"]["mapping"]
        confirmed = {
            short for short, cls in NODE_REGISTRY.items()
            if getattr(cls, "creation_confirmation", None)
        }
        self.assertEqual(confirmed, {"ext4", "xfs", "btrfs", "fat"})
        for short, ref in mapping.items():
            request = schemas[ref.rsplit("/", 1)[-1]]
            with self.subTest(short):
                if short not in confirmed:
                    self.assertNotIn("confirm", request["properties"])
                    continue
                self.assertEqual(request["properties"]["confirm"], {
                    "const": True,
                    "type": "boolean",
                    "title": "Confirm",
                    "description":
                        NODE_REGISTRY[short].creation_confirmation,
                })
                self.assertIn("confirm", request["required"])

    def test_public_api_is_graph_and_current_resolve_only(self):
        paths = set(create_app().openapi()["paths"])
        self.assertIn("/api/graph/resolve", paths)
        self.assertIn("/api/graph/resolve/cancel", paths)
        self.assertIn("/api/graph/resolve/pause", paths)
        self.assertIn("/api/graph/resolve/resume", paths)
        self.assertIn("/api/reboot", paths)
        for removed in (
            "/api/events",
            "/api/jobs",
            "/api/promises",
            "/api/hw/disks",
            "/api/node-types",
            "/api/modules",
            "/api/expose",
            "/api/links/{node_id}",
            "/api/tailscale",
            "/api/graph/operations/{operation_id}",
        ):
            self.assertNotIn(removed, paths)

    def test_delete_mutates_desired_state_then_resolve_removes_applied_state(self):
        with self.client() as client:
            self.create_namespace(client, "root")
            started = client.post("/api/graph/resolve")
            self.assertEqual(started.status_code, 202, started.text)
            first = self.wait_for_resolve(client)
            self.assertEqual(first["status"], "succeeded")
            self.assertEqual(first["diff"]["added"], ["root"])

            deleted = client.delete("/api/graph/nodes/root")
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertEqual(deleted.json()["deleted"], ["root"])
            self.assertEqual(client.get("/api/graph/nodes/root").status_code, 404)

            started = client.post("/api/graph/resolve")
            self.assertEqual(started.status_code, 202, started.text)
            second = self.wait_for_resolve(client)
            self.assertEqual(second["status"], "succeeded")
            self.assertEqual(second["diff"]["removed"], ["root"])
            self.assertEqual(second["nodes"][0]["action"], "remove")

    def test_generic_graph_update_reparents_a_var_link(self):
        with self.client() as client:
            self.create_namespace(client, "settings")
            for node_id, value in (("settings/source", "source"), ("settings/target", "target")):
                response = client.post("/api/graph/nodes", json={
                    "id": node_id,
                    "type": "var",
                    "config": {"name": node_id.rsplit("/", 1)[-1], "value": value},
                    "parents": ["settings"],
                    "perms": "rwd",
                })
                self.assertEqual(response.status_code, 200, response.text)

            linked = client.put("/api/graph/nodes/settings/source", json={
                "type": "var",
                "config": {"value": None},
                "parents": ["settings", "settings/target"],
            })
            self.assertEqual(linked.status_code, 200, linked.text)
            node = client.get("/api/graph/nodes/settings/source").json()
            self.assertEqual(node["parents"], ["settings"])
            self.assertIn("settings/target", node["links"])

    def test_var_composition_derives_links_and_renders_references(self):
        with self.client() as client:
            self.create_namespace(client, "settings")
            target = client.post("/api/graph/nodes", json={
                "id": "settings/target",
                "type": "var",
                "config": {"name": "target", "value": "world"},
                "parents": ["settings"],
                "perms": "rwd",
            })
            self.assertEqual(target.status_code, 200, target.text)
            source = client.post("/api/graph/nodes", json={
                "id": "settings/source",
                "type": "var",
                "config": {
                    "name": "source",
                    "value": {
                        "kind": "composition",
                        "parts": [
                            {"literal": "Hello "},
                            {"ref": "settings/target"},
                            {"literal": "!"},
                        ],
                    },
                },
                "parents": ["settings"],
                "perms": "rwd",
            })
            self.assertEqual(source.status_code, 200, source.text)
            source_node = client.get(
                "/api/graph/nodes/settings/source"
            ).json()
            self.assertIn("settings/target", source_node["links"])

            started = client.post("/api/graph/resolve")
            self.assertEqual(started.status_code, 202, started.text)
            self.assertEqual(self.wait_for_resolve(client)["status"], "succeeded")
            resolved = client.get(
                "/api/graph/nodes/settings/source"
            ).json()
            self.assertEqual(resolved["output"]["value"], "Hello world!")

    def test_var_composition_update_rejects_reference_cycles(self):
        with self.client() as client:
            self.create_namespace(client, "settings")
            for node_id in ("settings/a", "settings/b"):
                created = client.post("/api/graph/nodes", json={
                    "id": node_id,
                    "type": "var",
                    "config": {
                        "name": node_id.rsplit("/", 1)[-1],
                        "value": node_id,
                    },
                    "parents": ["settings"],
                })
                self.assertEqual(created.status_code, 200, created.text)

            b_links_a = client.put("/api/graph/nodes/settings/b", json={
                "type": "var",
                "config": {
                    "value": {
                        "kind": "composition",
                        "parts": [{"ref": "settings/a"}],
                    },
                },
            })
            self.assertEqual(b_links_a.status_code, 200, b_links_a.text)
            self.assertIn(
                "settings/a",
                client.get("/api/graph/nodes/settings/b").json()["links"],
            )

            indirect_cycle = client.put(
                "/api/graph/nodes/settings/a",
                json={
                    "type": "var",
                    "config": {
                        "value": {
                            "kind": "composition",
                            "parts": [{"ref": "settings/b"}],
                        },
                    },
                },
            )
            self.assertEqual(
                indirect_cycle.status_code,
                400,
                indirect_cycle.text,
            )

            self_cycle = client.put("/api/graph/nodes/settings/a", json={
                "type": "var",
                "config": {
                    "value": {
                        "kind": "composition",
                        "parts": [{"ref": "settings/a"}],
                    },
                },
            })
            self.assertEqual(self_cycle.status_code, 400, self_cycle.text)

    def test_namespace_default_property_is_instance_metadata(self):
        with self.client() as client:
            created = client.post("/api/graph/nodes", json={
                "id": "hardware",
                "type": "namespace",
                "config": {"name": "hardware"},
                "default_property": "children",
                "perms": "rwd",
            })
            self.assertEqual(created.status_code, 200, created.text)
            node = client.get("/api/graph/nodes/hardware").json()
            self.assertEqual(node["type"], "Namespace")
            self.assertEqual(node["default_property"], "children")

            updated = client.put("/api/graph/nodes/hardware", json={
                "type": "namespace",
                "default_property": "links",
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            node = client.get("/api/graph/nodes/hardware").json()
            self.assertEqual(node["default_property"], "links")

    def test_namespace_without_effective_write_rejects_new_children(self):
        with self.client() as client:
            hardware = client.post("/api/graph/nodes", json={
                "id": "hardware",
                "type": "namespace",
                "config": {"name": "hardware"},
                "perms": "rwd",
            })
            self.assertEqual(hardware.status_code, 200, hardware.text)
            existing = client.post("/api/graph/nodes", json={
                "id": "hardware/existing",
                "type": "namespace",
                "config": {"name": "existing"},
                "parents": ["hardware"],
                "perms": "rwd",
            })
            self.assertEqual(existing.status_code, 200, existing.text)

            updated = client.put("/api/graph/nodes/hardware", json={
                "type": "namespace",
                "perms": "r*d",
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            hardware_node = client.get("/api/graph/nodes/hardware").json()
            self.assertEqual(hardware_node["effective_perms"], "r-d")
            existing_node = client.get(
                "/api/graph/nodes/hardware/existing"
            ).json()
            self.assertEqual(existing_node["effective_perms"], "rwd")

            rejected = client.post("/api/graph/nodes", json={
                "id": "hardware/new",
                "type": "namespace",
                "config": {"name": "new"},
                "parents": ["hardware"],
                "perms": "rwd",
            })
            self.assertEqual(rejected.status_code, 403, rejected.text)

    def test_namespace_enforces_creatable_child_type_allowlist(self):
        with self.client() as client:
            modules = client.post("/api/graph/nodes", json={
                "id": "modules",
                "type": "namespace",
                "config": {
                    "name": "modules",
                    "creatable_child_types": ["module"],
                },
                "perms": "rwd",
            })
            self.assertEqual(modules.status_code, 200, modules.text)

            rejected = client.post("/api/graph/nodes", json={
                "id": "modules/not_a_module",
                "type": "var",
                "config": {"name": "not_a_module", "value": "no"},
                "parents": ["modules"],
                "perms": "rwd",
            })
            self.assertEqual(rejected.status_code, 403, rejected.text)

            bypass_rejected = client.post("/api/graph/nodes", json={
                "id": "modules/unparented_var",
                "type": "var",
                "config": {"name": "unparented_var", "value": "no"},
                "parents": [],
                "perms": "rwd",
            })
            self.assertEqual(
                bypass_rejected.status_code,
                403,
                bypass_rejected.text,
            )

            accepted = client.post("/api/graph/nodes", json={
                "id": "modules/example",
                "type": "module",
                "config": {
                    "name": "example",
                    "source": "https://example.invalid/module.git",
                },
                "parents": ["modules"],
                "perms": "rwd",
            })
            self.assertEqual(accepted.status_code, 200, accepted.text)
            updated_module = client.put(
                "/api/graph/nodes/modules/example",
                json={
                    "type": "module",
                    "perms": "rwd",
                },
            )
            self.assertEqual(
                updated_module.status_code,
                200,
                updated_module.text,
            )

    def test_created_namespace_inherits_owner_presentation_and_policy(self):
        with self.client() as client:
            settings = client.post("/api/graph/nodes", json={
                "id": "settings",
                "type": "namespace",
                "config": {
                    "name": "settings",
                    "creatable_child_types": ["namespace", "var"],
                },
                "perms": "rwd",
            })
            self.assertEqual(settings.status_code, 200, settings.text)

            created = client.post("/api/graph/nodes", json={
                "id": "settings/nested",
                "type": "namespace",
                "config": {"name": "nested"},
                "parents": ["settings"],
            })
            self.assertEqual(created.status_code, 200, created.text)
            nested = client.get(
                "/api/graph/nodes/settings/nested"
            ).json()
            self.assertEqual(nested["default_property"], "children")
            self.assertEqual(
                nested["config"]["creatable_child_types"],
                ["namespace", "var"],
            )
            self.assertEqual(nested["perms"], "rwd")

            rejected = client.post("/api/graph/nodes", json={
                "id": "settings/nested/module",
                "type": "module",
                "config": {
                    "name": "module",
                    "source": (
                        "https://example.invalid/module.git@"
                        "0123456789abcdef0123456789abcdef01234567"
                    ),
                },
                "parents": ["settings/nested"],
            })
            self.assertEqual(rejected.status_code, 403, rejected.text)

    def test_public_node_creation_defaults_to_deletable_permissions(self):
        with self.client() as client:
            self.create_namespace(client, "settings")
            created = client.post("/api/graph/nodes", json={
                "id": "settings/user_var",
                "type": "var",
                "config": {"name": "user_var", "value": "hello"},
                "parents": ["settings"],
            })
            self.assertEqual(created.status_code, 200, created.text)
            node = client.get("/api/graph/nodes/settings/user_var").json()
            self.assertEqual(node["perms"], "rwd")
            self.assertEqual(node["effective_perms"], "rwd")
            deleted = client.delete("/api/graph/nodes/settings/user_var")
            self.assertEqual(deleted.status_code, 200, deleted.text)

    def test_seeded_catalog_urls_are_promoted_and_editable(self):
        with self.client(seed=True) as client:
            node = client.get(
                "/api/graph/nodes/settings/zp_catalog_urls"
            ).json()
            self.assertEqual(
                node["config"]["value"],
                ["https://github.com/zeropoint-os/catalog.git"],
            )
            self.assertEqual(node["default_property"], "value")
            self.assertEqual(node["perms"], "rw-")

    def test_resolve_runs_invalidated_unchanged_descendants(self):
        with self.client() as client:
            root = client.post("/api/graph/nodes", json={
                "id": "root",
                "type": "namespace",
                "config": {"name": "root", "description": "before"},
                "perms": "rwd",
            })
            self.assertEqual(root.status_code, 200, root.text)
            child = client.post("/api/graph/nodes", json={
                "id": "root/value",
                "type": "var",
                "config": {"name": "value", "value": "hello"},
                "parents": ["root"],
                "perms": "rwd",
            })
            self.assertEqual(child.status_code, 200, child.text)
            started = client.post("/api/graph/resolve")
            self.assertEqual(started.status_code, 202, started.text)
            self.assertEqual(self.wait_for_resolve(client)["status"], "succeeded")

            updated = client.put("/api/graph/nodes/root", json={
                "type": "namespace",
                "config": {"description": "after"},
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(
                client.get("/api/graph/nodes/root/value").json()["status"],
                "pending",
            )

            started = client.post("/api/graph/resolve")
            self.assertEqual(started.status_code, 202, started.text)
            completed = self.wait_for_resolve(client)
            self.assertEqual(completed["status"], "succeeded")
            commands = {
                node["id"]: node["status"] for node in completed["nodes"]
            }
            self.assertEqual(commands["root"], "succeeded")
            self.assertEqual(commands["root/value"], "succeeded")
            self.assertEqual(
                client.get("/api/graph/nodes/root/value").json()["status"],
                "success",
            )

    def test_friendly_name_uses_declared_property_and_is_optional(self):
        with self.client() as client:
            created = client.post("/api/graph/nodes", json={
                "id": "hardware/disks/verbatim",
                "type": "disk",
                "config": {
                    "stable_id": "usb-Verbatim_STORE_N_GO",
                    "name": "Verbatim STORE N GO",
                },
                "perms": "r--",
            })
            self.assertEqual(created.status_code, 200, created.text)
            disk = client.get(
                "/api/graph/nodes/hardware/disks/verbatim"
            ).json()
            self.assertEqual(disk["friendly_name_property"], "name")
            self.assertEqual(disk["friendly_name"], "Verbatim STORE N GO")

            partition = client.post("/api/graph/nodes", json={
                "id": "hardware/disks/verbatim/partition_1",
                "type": "partition",
                "config": {
                    "number": 1,
                    "size_mb": 1024,
                    "stable_id": "usb-Verbatim_STORE_N_GO-part1",
                },
                "parents": ["hardware/disks/verbatim"],
                "perms": "rwd",
            })
            self.assertEqual(partition.status_code, 200, partition.text)
            part = client.get(
                "/api/graph/nodes/hardware/disks/verbatim/partition_1"
            ).json()
            self.assertEqual(part["friendly_name_property"], "display_name")
            self.assertEqual(part["friendly_name"], "partition 1")

            namespace = client.post("/api/graph/nodes", json={
                "id": "plain",
                "type": "namespace",
                "config": {"name": "plain"},
                "perms": "rwd",
            })
            self.assertEqual(namespace.status_code, 200, namespace.text)
            plain = client.get("/api/graph/nodes/plain").json()
            self.assertIsNone(plain["friendly_name_property"])
            self.assertIsNone(plain["friendly_name"])

    def test_reboot_blocks_resolve_until_recovery_after_reboot(self):
        runner = FakeHostRunner()
        with self.client(seed=True, runner=runner) as client:
            response = client.post("/api/reboot")
            self.assertEqual(response.status_code, 200, response.text)
            waiting = self.wait_for_resolve(client)
            self.assertEqual(waiting["status"], "waiting")
            self.assertTrue(waiting["needs_reboot"])
            reboot = next(
                node for node in waiting["nodes"]
                if node["id"] == "system/reboot"
            )
            self.assertEqual(reboot["status"], "waiting")
            self.assertEqual(reboot["node_status"], "pending_reboot")
            self.assertEqual(
                client.post("/api/graph/resolve").status_code,
                409,
            )

            # The agent restarts after the reboot and resumes the Resolve.
            runner.reboot_completed = True
            client.app.state.resolve_engine.recover()
            completed = self.wait_for_resolve(client)
            self.assertEqual(completed["status"], "succeeded")
            reboot = next(
                node for node in completed["nodes"]
                if node["id"] == "system/reboot"
            )
            self.assertEqual(reboot["status"], "succeeded")


    def test_reboot_extends_an_active_waiting_resolve(self):
        """Physical finding: hardware PENDING_REBOOT parked the Resolve and
        POST /api/reboot returned 409 "resolve already active".

        The real Reboot node runs against a fake systemd and boot ID, so the
        same Resolve only completes once the boot ID has changed.
        """
        systemd = FakeSystemd()
        runner = BootRunner(systemd, needs_reboot={"gpu", "wifi"})
        with patch.object(Reboot, "host", systemd), \
                patch.object(resolve_handlers, "current_boot_id",
                             lambda: systemd.boot), \
                self.client(seed=True, runner=runner) as client:
            # Startup re-observes the seeded live nodes in its own Resolve.
            self.assertEqual(self.wait_for_resolve(client)["status"],
                             "succeeded")
            self.assertIn("system/envoy", runner.calls)
            self.create_namespace(client, "gpu")
            self.create_namespace(client, "wifi")
            started = client.post("/api/graph/resolve")
            self.assertEqual(started.status_code, 202, started.text)
            waiting = self.wait_for_resolve(client)
            self.assertEqual(waiting["status"], "waiting")
            store = client.app.state.store
            engine = client.app.state.resolve_engine
            resolve_id = store.get_current_resolve()["id"]
            resolves = self.resolve_count(store)
            refresh = {
                node_id for node_id, entry
                in client.app.state.dag.nodes.items()
                if entry.node.refresh_on_resolve
            }
            runner.calls.clear()

            response = client.post("/api/reboot")
            self.assertEqual(response.status_code, 200, response.text)
            extended = self.wait_for_resolve(client)
            self.assertEqual(extended["status"], "waiting")
            nodes = {node["id"]: node for node in extended["nodes"]}
            # One reboot command was added and ran despite waiting siblings,
            # which were neither re-run nor marked succeeded.
            self.assertEqual(runner.calls, ["system/reboot"])
            self.assertEqual(nodes["system/reboot"]["status"], "waiting")
            self.assertEqual(nodes["system/reboot"]["node_status"],
                             "pending_reboot")
            for hardware in ("gpu", "wifi"):
                self.assertEqual(nodes[hardware]["status"], "waiting")
            reboot = client.app.state.dag.get("system/reboot").node
            self.assertEqual(reboot.requested_boot_id, "boot-1")
            self.assertEqual(len(systemd.ran("systemd-run")), 1)
            self.assertEqual(store.get_current_resolve()["id"], resolve_id)
            self.assertEqual(self.resolve_count(store), resolves)

            # A repeated request in the same boot keeps the pending request
            # and schedules nothing new.
            runner.calls.clear()
            repeat = client.post("/api/reboot")
            self.assertEqual(repeat.status_code, 200, repeat.text)
            self.assertEqual(self.wait_for_resolve(client)["status"],
                             "waiting")
            self.assertEqual(runner.calls, [])
            self.assertEqual(client.app.state.dag.get(
                "system/reboot").node.request_id, reboot.request_id)
            self.assertEqual(len(systemd.ran("systemd-run")), 1)

            # An agent restart in the *same* boot must not succeed: the boot
            # ID has not changed, so every command stays waiting.
            runner.calls.clear()
            engine.recover()
            same_boot = self.wait_for_resolve(client)
            self.assertEqual(same_boot["status"], "waiting")
            self.assertEqual(
                {n["id"]: n["status"] for n in same_boot["nodes"]
                 if n["id"] in ("system/reboot", "gpu", "wifi")},
                {"system/reboot": "waiting", "gpu": "waiting",
                 "wifi": "waiting"},
            )
            self.assertEqual(len(systemd.ran("systemd-run")), 1)

            # The machine reboots: new boot ID, then the agent recovers the
            # same Resolve, which re-verifies every waiting command.
            systemd.fire(reboot.unit_name())
            self.assertTrue(systemd.reboot_job)
            systemd.booted("boot-2")
            runner.calls.clear()
            engine.recover()
            completed = self.wait_for_resolve(client)
            self.assertEqual(completed["status"], "succeeded", completed)
            # Waiting commands re-verify; live-state nodes that had already
            # succeeded in this Resolve are observed again after the reboot.
            self.assertEqual(
                sorted(c for c in runner.calls if c not in refresh),
                ["gpu", "system/reboot", "wifi"])
            self.assertIn("system/envoy", runner.calls)
            entry = client.app.state.dag.get("system/reboot")
            self.assertEqual(entry.output.requested_boot_id, "boot-1")
            self.assertEqual(entry.output.current_boot_id, "boot-2")
            self.assertEqual(store.get_latest_resolve()["id"], resolve_id)
            self.assertEqual(self.resolve_count(store), resolves)

    @staticmethod
    def resolve_count(store):
        return store._conn.execute(
            "SELECT COUNT(*) FROM resolves").fetchone()[0]

    def test_reboot_conflicts_with_a_paused_resolve(self):
        runner = FakeHostRunner(needs_reboot={"gpu"})
        with self.client(seed=True, runner=runner) as client:
            self.create_namespace(client, "gpu")
            client.post("/api/graph/resolve")
            self.assertEqual(self.wait_for_resolve(client)["status"],
                             "waiting")
            client.post("/api/graph/resolve/pause")
            for _ in range(200):
                if client.get("/api/graph/resolve").json()["status"] == \
                        "paused":
                    break
                time.sleep(0.01)
            response = client.post("/api/reboot")
            self.assertEqual(response.status_code, 409)
            self.assertIn("is paused", response.text)
            # The seeded Reboot node was not given a request.
            self.assertEqual(client.app.state.dag.get(
                "system/reboot").node.request_id, "")

if __name__ == "__main__":
    unittest.main()
