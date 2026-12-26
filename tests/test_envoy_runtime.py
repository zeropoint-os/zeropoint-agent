"""Envoy runtime: truthful SystemEnvoy and idempotent container convergence."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import docker.errors

from zeropoint_agent import envoy_manager
from zeropoint_agent.envoy_manager import (
    CONTAINER_NAME,
    OWNER_LABEL,
    SPEC_LABEL,
    _container_info,
)
from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes.system.envoy import SystemEnvoy


class FakeContainer:
    def __init__(self, daemon, name, status="created", labels=None):
        self.daemon = daemon
        daemon.counter += 1
        self.id = f"{daemon.counter:064x}"
        self.short_id = self.id[:12]
        self.name = name
        self.status = status
        self.labels = dict(labels or {})
        self.image = SimpleNamespace(tags=["envoy:test"])
        self.pid = 0

    @property
    def attrs(self):
        return {
            "Config": {"Labels": self.labels},
            "State": {
                "Pid": self.pid,
                "StartedAt": "2026-12-24T00:00:00Z" if self.pid else "",
            },
            "NetworkSettings": {"Networks": {}},
        }

    def reload(self):
        pass

    def start(self):
        self.daemon.calls.append(("start", self.name))
        if self.daemon.start_error:
            error, self.daemon.start_error = self.daemon.start_error, None
            if self.daemon.start_completes:
                self._run()
            raise error
        self._run()

    def _run(self):
        self.status = self.daemon.status_after_start
        self.pid = 4242 if self.status == "running" else 0

    def unpause(self):
        self.status = "running"

    def stop(self, timeout=None):
        self.daemon.calls.append(("stop", self.name))
        self.status = "exited"
        self.pid = 0

    def remove(self, force=False):
        self.daemon.calls.append(("remove", self.name))
        self.daemon.containers.pop(self.id, None)


class FakeContainers:
    def __init__(self, daemon):
        self.daemon = daemon

    def get(self, name):
        for container in self.daemon.containers.values():
            if container.name == name:
                return container
        raise docker.errors.NotFound(f"No such container: {name}")

    def list(self, all=False, filters=None):
        filters = filters or {}
        result = []
        for container in self.daemon.containers.values():
            if "label" in filters:
                key, _, value = filters["label"].partition("=")
                if container.labels.get(key) != value:
                    continue
            if "name" in filters and filters["name"] not in container.name:
                continue
            result.append(container)
        return result

    def create(self, **kwargs):
        self.daemon.calls.append(("create", kwargs["name"]))
        container = self.daemon.add(kwargs["name"], labels=kwargs["labels"])
        if self.daemon.create_error:
            error, self.daemon.create_error = self.daemon.create_error, None
            raise error
        return container


class FakeDocker:
    def __init__(self):
        self.counter = 0
        self.containers = {}
        self.calls = []
        self.create_error = None
        self.start_error = None
        self.start_completes = False
        self.status_after_start = "running"
        self.containers_api = FakeContainers(self)
        self.images = SimpleNamespace(get=lambda image: None, pull=None)

    def add(self, name, status="created", labels=None):
        container = FakeContainer(self, name, status, labels)
        self.containers[container.id] = container
        return container


class Client:
    """docker.DockerClient facade over FakeDocker."""

    def __init__(self, daemon):
        self.containers = daemon.containers_api
        self.images = daemon.images


class FakeEnvoyHost:
    """Fake Docker daemon and Envoy admin state behind envoy_manager."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.daemon = FakeDocker()
        self.admin = "LIVE"
        patches = [
            patch.dict(os.environ, {"ZEROPOINT_ROOT_PATH": self._dir.name}),
            patch.object(envoy_manager, "_docker_client",
                         lambda: Client(self.daemon)),
            patch.object(envoy_manager, "_network_gateway",
                         lambda client: "172.30.0.1"),
            patch.object(envoy_manager, "admin_state",
                         lambda container: self.admin),
            patch.object(envoy_manager, "POLL_INTERVAL", 0.001),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def spec(self):
        bootstrap = envoy_manager.write_bootstrap("172.30.0.1", 18000)
        return envoy_manager.desired_spec(
            envoy_manager.DEFAULT_IMAGE, bootstrap.read_text(), 18000, 80, 443,
        )

    def owned(self, name, status, spec=None):
        return self.daemon.add(name, status, {
            OWNER_LABEL: "envoy", SPEC_LABEL: spec or self.spec(),
        })

    def resolve(self, timeout=0.05):
        return SystemEnvoy(startup_timeout=timeout).resolve(None)

    def canonical(self):
        return [c for c in self.daemon.containers.values()
                if c.name == CONTAINER_NAME]


class EnvoyConvergenceTests(FakeEnvoyHost, unittest.TestCase):

    def test_recovers_created_leftover_and_stale_temporary(self):
        # Physical finding: image present, a slow create/start left the
        # canonical container in Created plus a recreate temporary.
        stale = self.owned(CONTAINER_NAME, "created")
        temporary = self.owned(f"{'a' * 12}_{CONTAINER_NAME}", "exited")

        result = self.resolve()

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertNotIn(stale.id, self.daemon.containers)
        self.assertNotIn(temporary.id, self.daemon.containers)
        [container] = self.canonical()
        self.assertEqual(container.status, "running")
        self.assertEqual(result.output.envoy_state, "LIVE")
        self.assertEqual(result.output.container_id, container.id)

    def test_repeat_resolve_of_live_envoy_changes_nothing(self):
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.daemon.calls.clear()
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertEqual(self.daemon.calls, [])

    def test_timed_out_create_that_completed_is_adopted(self):
        self.daemon.create_error = TimeoutError("Read timed out")

        result = self.resolve()

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(len(self.canonical()), 1)

    def test_timed_out_start_is_verified_not_trusted(self):
        self.daemon.start_error = TimeoutError("Read timed out")
        self.daemon.start_completes = True
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)

        self.daemon.containers.clear()
        self.daemon.start_error = TimeoutError("Read timed out")
        self.daemon.start_completes = False
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("starting envoy container failed", result.error)
        # The retry converges the same container without duplicates.
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertEqual(len(self.canonical()), 1)

    def test_running_but_not_initialized_is_never_green(self):
        # Physical finding: container up, xDS sent nothing, Envoy stuck in
        # PRE_INITIALIZING with port 80 closed.
        self.admin = "PRE_INITIALIZING"

        result = self.resolve()

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("not initialized", result.error)
        self.assertIn("PRE_INITIALIZING", result.error)
        self.assertEqual(result.output.state, "running")
        self.assertEqual(result.output.envoy_state, "PRE_INITIALIZING")

        self.admin = None
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("unreachable", result.error)

    def test_container_that_will_not_run_is_reported(self):
        self.daemon.status_after_start = "exited"
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("exited", result.error)
        self.assertEqual(result.output.state, "exited")

    def test_changed_configuration_recreates(self):
        old = self.owned(CONTAINER_NAME, "running", spec="old-spec")
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertNotIn(old.id, self.daemon.containers)
        self.assertEqual(len(self.canonical()), 1)

    def test_unrelated_containers_are_left_alone(self):
        other = self.daemon.add("zeropoint-envoy-notes", "exited")
        renamed = self.daemon.add(f"{'b' * 12}_{CONTAINER_NAME}", "exited")
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertIn(other.id, self.daemon.containers)
        self.assertIn(renamed.id, self.daemon.containers)

    def test_foreign_container_with_the_name_is_never_replaced(self):
        foreign = self.daemon.add(CONTAINER_NAME, "running", {"app": "mine"})

        result = self.resolve()

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("not owned by the agent", result.error)
        self.assertIn(foreign.id, self.daemon.containers)
        self.assertEqual(self.daemon.calls, [])

    def test_stopped_container_is_started_in_place(self):
        # Host reboot after an explicit stop: `unless-stopped` keeps it down.
        stopped = self.owned(CONTAINER_NAME, "exited")

        result = self.resolve()

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(self.daemon.calls, [("start", CONTAINER_NAME)])
        self.assertEqual(result.output.container_id, stopped.id)
        self.assertTrue(result.output.runtime_generation)

    def test_dead_or_missing_container_is_recreated(self):
        dead = self.owned(CONTAINER_NAME, "dead")
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertNotIn(dead.id, self.daemon.containers)

        self.daemon.containers.clear()
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        [container] = self.canonical()
        self.assertEqual(container.status, "running")

    def test_slow_initialization_waits_for_live(self):
        states = iter(["PRE_INITIALIZING", None, "INITIALIZING"])
        with patch.object(envoy_manager, "admin_state",
                          lambda container: next(states, "LIVE")):
            result = self.resolve(timeout=5)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(result.output.envoy_state, "LIVE")

    def test_docker_unavailable_fails(self):
        with patch.object(envoy_manager, "_docker_client", lambda: None):
            result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("docker is unavailable", result.error)


class EnvoyRuntimeContractTests(unittest.TestCase):
    def test_container_info_uses_full_id_and_process_generation(self):
        container = SimpleNamespace(
            id="full-envoy-container-id",
            status="running",
            image=SimpleNamespace(tags=["envoy:test"]),
            attrs={
                "State": {
                    "Pid": 4242,
                    "StartedAt": "2026-11-25T01:02:03Z",
                },
            },
            reload=lambda: None,
        )
        info = _container_info(container)
        self.assertEqual(info["id"], "full-envoy-container-id")
        self.assertEqual(
            info["runtime_generation"],
            "4242@2026-11-25T01:02:03Z",
        )

    def test_system_envoy_emits_runtime_generation(self):
        node = SystemEnvoy()
        with patch(
            "zeropoint_agent.envoy_manager.ensure_envoy",
            return_value={
                "state": "running",
                "image": "envoy:test",
                "id": "full-envoy-id",
                "runtime_generation": "123@started",
                "envoy_state": "LIVE",
            },
        ):
            result = node.resolve(None)
        self.assertEqual(result.status, NodeStatus.SUCCESS)
        self.assertEqual(result.output.container_id, "full-envoy-id")
        self.assertEqual(result.output.runtime_generation, "123@started")

    def test_incomplete_runtime_is_never_success(self):
        for info in (
            {"state": "not_running"},
            {"state": "error"},
            {"state": "running", "envoy_state": "LIVE"},
            {"state": "running", "runtime_generation": "1@t"},
        ):
            with self.subTest(info=info), patch(
                "zeropoint_agent.envoy_manager.ensure_envoy",
                return_value=info,
            ):
                result = SystemEnvoy().resolve(None)
            self.assertEqual(result.status, NodeStatus.ERROR)


if __name__ == "__main__":
    unittest.main()


class EnvoyAgentRestartTests(FakeEnvoyHost, unittest.TestCase):
    """Physical finding: after a host reboot Envoy stayed down while the
    agent rehydrated ``system/envoy`` as SUCCESS."""

    @contextmanager
    def agent(self, root):
        from fastapi.testclient import TestClient

        from fake_runner import GraphOnlyRunner
        from zeropoint_agent.server import create_app

        class EnvoyRunner(GraphOnlyRunner):
            def resolve(self, node, input):
                if isinstance(node, SystemEnvoy):
                    node.startup_timeout = 0.05
                    return node.resolve(input)
                return super().resolve(node, input)

        env = {
            "ZEROPOINT_ROOT_PATH": root, "ZEROPOINT_MDNS_ADVERTISE": "0",
            "ZEROPOINT_SEED_ROOTS": "1", "ZEROPOINT_XDS_PORT": "0",
        }
        with patch.dict(os.environ, env), \
                TestClient(create_app(node_runner=EnvoyRunner())) as client:
            yield client

    def startup_envoy(self, client):
        for _ in range(500):
            resolve = client.get("/api/graph/resolve").json()
            if resolve.get("status") not in {"queued", "running"}:
                break
            time.sleep(0.01)
        return client.get("/api/graph/nodes/system/envoy").json()

    def test_restart_reconciles_persisted_success_with_reality(self):
        root = self._dir.name
        with self.agent(root) as client:
            first = self.startup_envoy(client)
        self.assertEqual(first["status"], "success", first)
        [container] = self.canonical()
        # Agent shutdown leaves Envoy serving; it is never stopped.
        self.assertNotIn(("stop", CONTAINER_NAME), self.daemon.calls)
        self.assertEqual(container.status, "running")

        # Host reboot with the container left stopped.
        container.stop()
        self.daemon.calls.clear()
        with self.agent(root) as client:
            second = self.startup_envoy(client)
        self.assertEqual(second["status"], "success", second)
        self.assertEqual(container.status, "running")
        self.assertEqual(self.daemon.calls, [("start", CONTAINER_NAME)])

        # Envoy cannot initialize: the restarted agent reports it truthfully.
        container.stop()
        self.admin = "PRE_INITIALIZING"
        with self.agent(root) as client:
            third = self.startup_envoy(client)
        self.assertEqual(third["status"], "error", third)

        # Repeated startup of a live Envoy changes nothing.
        self.admin = "LIVE"
        with self.agent(root) as client:
            self.startup_envoy(client)
        self.daemon.calls.clear()
        with self.agent(root) as client:
            fourth = self.startup_envoy(client)
        self.assertEqual(fourth["status"], "success", fourth)
        self.assertEqual(self.daemon.calls, [])
