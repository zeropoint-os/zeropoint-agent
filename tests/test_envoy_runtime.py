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
import requests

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
        daemon = self.daemon
        name = kwargs["name"]
        daemon.calls.append(("create", name))
        daemon.request_timeouts.append(daemon.api.timeout)
        if name in daemon.in_flight or any(
                c.name == name for c in daemon.containers.values()):
            # Docker reserves the name for the whole create.
            raise docker.errors.APIError(
                f"Conflict. The container name {name!r} is already in use",
                response=SimpleNamespace(status_code=409, reason="Conflict",
                                         url="http+docker://containers"),
            )
        plan = daemon.create_plan.pop(0) if daemon.create_plan else "ok"
        timeout = daemon.api.timeout
        if plan == "lost":
            # The connection drops before the daemon creates anything.
            daemon.advance(1)
            raise requests.exceptions.ConnectionError(
                "Connection aborted (lost)")
        delay = daemon.create_delay
        if timeout is not None and delay > timeout:
            # The client gives up; the daemon finishes the create later.
            daemon.in_flight.add(name)

            def complete():
                daemon.in_flight.discard(name)
                daemon.add(name, labels=kwargs["labels"])

            daemon.schedule(delay, complete)
            daemon.advance(timeout)
            raise requests.exceptions.ReadTimeout(
                f"UnixHTTPConnectionPool: Read timed out. "
                f"(read timeout={timeout})")
        daemon.advance(delay)
        container = daemon.add(name, labels=kwargs["labels"])
        if daemon.create_error:
            error, daemon.create_error = daemon.create_error, None
            raise error
        return container


class FakeImages:
    def __init__(self, daemon):
        self.daemon = daemon
        self.present = True
        self.pull_delay = 0.0
        self.pull_gate = None

    def get(self, image):
        if not self.present:
            raise docker.errors.ImageNotFound(f"No such image: {image}")
        return SimpleNamespace(tags=[image])

    def pull(self, image):
        self.daemon.calls.append(("pull", image))
        if self.pull_gate is not None:
            self.pull_gate.wait(10)
        self.daemon.advance(self.pull_delay)
        self.present = True


class FakeDocker:
    """Docker daemon on a simulated clock; requests honour the client's
    HTTP timeout like docker-py (default 60s)."""

    def __init__(self):
        self.counter = 0
        self.containers = {}
        self.calls = []
        self.create_error = None
        self.create_delay = 0.0
        self.create_plan = []
        self.in_flight = set()
        self.request_timeouts = []
        self.start_error = None
        self.start_completes = False
        self.status_after_start = "running"
        self.now = 1000.0
        self.events = []
        self.api = SimpleNamespace(timeout=60)
        self.containers_api = FakeContainers(self)
        self.images = FakeImages(self)

    def add(self, name, status="created", labels=None):
        container = FakeContainer(self, name, status, labels)
        self.containers[container.id] = container
        return container

    def schedule(self, delay, action):
        self.events.append((self.now + delay, action))

    def advance(self, seconds):
        target = self.now + seconds
        while True:
            due = sorted((e for e in self.events if e[0] <= target),
                         key=lambda e: e[0])
            if not due:
                break
            event = due[0]
            self.events.remove(event)
            self.now = max(self.now, event[0])
            event[1]()
        self.now = target


class Client:
    """docker.DockerClient facade over FakeDocker."""

    def __init__(self, daemon):
        self.api = daemon.api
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
                         lambda container, timeout=None: self.admin),
            patch.object(envoy_manager, "POLL_INTERVAL", 0.001),
            patch.object(envoy_manager, "_monotonic", lambda: self.daemon.now),
            patch.object(envoy_manager, "_sleep", self.daemon.advance),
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
        return SystemEnvoy(timeout=timeout).resolve(None)

    def canonical(self):
        return [c for c in self.daemon.containers.values()
                if c.name == CONTAINER_NAME]


class EnvoyConvergenceTests(FakeEnvoyHost, unittest.TestCase):

    def test_recovers_created_leftover_and_stale_temporary(self):
        # Physical finding: image present, a slow create/start left the
        # canonical container in Created plus a recreate temporary. The
        # matching Created container is started in place (re-creating it
        # would repeat the slow create); the temporary is removed.
        leftover = self.owned(CONTAINER_NAME, "created")
        temporary = self.owned(f"{'a' * 12}_{CONTAINER_NAME}", "exited")

        result = self.resolve()

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertNotIn(temporary.id, self.daemon.containers)
        [container] = self.canonical()
        self.assertIs(container, leftover)
        self.assertNotIn(("create", CONTAINER_NAME), self.daemon.calls)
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
        # Completed despite the timeout: verified running, not retried.
        self.daemon.start_error = TimeoutError("Read timed out")
        self.daemon.start_completes = True
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertEqual(self.daemon.calls.count(("start", CONTAINER_NAME)), 1)

        # Not completed: Docker still reports it stopped, so the start is
        # retried within the same budget and Resolve.
        self.daemon.containers.clear()
        self.daemon.calls.clear()
        self.daemon.start_error = TimeoutError("Read timed out")
        self.daemon.start_completes = False
        self.assertEqual(self.resolve().status, NodeStatus.SUCCESS)
        self.assertEqual(self.daemon.calls.count(("start", CONTAINER_NAME)), 2)
        self.assertEqual(len(self.canonical()), 1)

        # A definite failure (not a timeout) is reported, not retried.
        self.daemon.containers.clear()
        self.daemon.calls.clear()
        self.daemon.start_error = docker.errors.APIError(
            "port is already allocated",
            response=SimpleNamespace(status_code=500, reason="Server Error",
                                     url="http+docker://start"),
        )
        result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("starting envoy container failed", result.error)
        self.assertEqual(self.daemon.calls.count(("start", CONTAINER_NAME)), 1)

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
                          lambda container, timeout=None: next(states, "LIVE")):
            result = self.resolve(timeout=5)
        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(result.output.envoy_state, "LIVE")

    def test_docker_unavailable_fails(self):
        with patch.object(envoy_manager, "_docker_client", lambda: None):
            result = self.resolve()
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("docker is unavailable", result.error)


class EnvoySlowRootTests(FakeEnvoyHost, unittest.TestCase):
    """Physical finding: on a USB root the image pull took ~10 minutes and
    container create outlasted docker-py's 60s request timeout; the first
    Resolve failed with no container and needed a manual retry."""

    def test_slow_pull_and_create_succeed_in_the_first_resolve(self):
        self.daemon.images.present = False
        self.daemon.images.pull_delay = 600
        self.daemon.create_delay = 90

        result = self.resolve(timeout=3600)

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(self.daemon.calls.count(("create", CONTAINER_NAME)),
                         1)
        # The request ran under the remaining budget, not docker-py's 60s.
        [request_timeout] = self.daemon.request_timeouts
        self.assertGreater(request_timeout, 2900)
        self.assertEqual(len(self.canonical()), 1)

    def test_create_timing_out_after_the_daemon_created_it(self):
        # The budget-bound request still times out (e.g. the budget is
        # nearly spent); the daemon finishes later and the retry joins it.
        self.daemon.create_delay = 200
        self.daemon.api.timeout = 60
        with patch.object(envoy_manager.Deadline, "bound",
                          lambda deadline, client, *args: None):
            result = self.resolve(timeout=600)

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        [container] = self.canonical()
        self.assertEqual(container.status, "running")
        creates = self.daemon.calls.count(("create", CONTAINER_NAME))
        self.assertGreaterEqual(creates, 2)  # retries met the reserved name

    def test_create_lost_before_the_daemon_created_it_is_retried(self):
        self.daemon.create_plan = ["lost"]

        result = self.resolve(timeout=600)

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(self.daemon.calls.count(("create", CONTAINER_NAME)),
                         2)
        self.assertEqual(len(self.canonical()), 1)

    def test_budget_expiry_is_a_truthful_retry_safe_timeout(self):
        self.daemon.create_plan = ["lost"] * 1000

        result = self.resolve(timeout=120)

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("container create did not complete within the 120s",
                      result.error)
        self.assertIn("retry resumes safely", result.error)
        self.assertEqual(self.daemon.containers, {})
        # The next Resolve, with a healthy daemon, converges.
        self.daemon.create_plan = []
        self.assertEqual(self.resolve(timeout=120).status, NodeStatus.SUCCESS)
        self.assertEqual(len(self.canonical()), 1)

    def test_create_completing_after_the_budget_is_started_not_duplicated(
            self):
        self.daemon.create_delay = 300
        first = self.resolve(timeout=120)
        self.assertEqual(first.status, NodeStatus.ERROR)
        self.assertIn("timeout", first.error)
        self.assertEqual(self.canonical(), [])

        self.daemon.advance(300)  # the daemon finishes the create
        [late] = self.canonical()
        self.daemon.calls.clear()
        second = self.resolve(timeout=120)

        self.assertEqual(second.status, NodeStatus.SUCCESS, second.error)
        self.assertEqual(self.canonical(), [late])
        self.assertNotIn(("create", CONTAINER_NAME), self.daemon.calls)

    def test_requests_never_outlive_a_budget_shorter_than_a_request(self):
        # A budget smaller than any old per-request floor is honored exactly:
        # every request gets at most what remains, nothing is sent after the
        # deadline, and the result is a truthful timeout.
        self.daemon.create_delay = 10
        start = self.daemon.now

        result = self.resolve(timeout=3)

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("did not complete within the 3s", result.error)
        self.assertLessEqual(self.daemon.now - start, 3)
        self.assertTrue(self.daemon.request_timeouts)
        for timeout in self.daemon.request_timeouts:
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 3)
        # The late create completes; the next Resolve adopts it.
        self.daemon.advance(10)
        self.assertEqual(self.resolve(timeout=60).status, NodeStatus.SUCCESS)
        self.assertEqual(len(self.canonical()), 1)

    def test_spent_budget_sends_nothing_more_to_docker(self):
        deadline = envoy_manager.Deadline(5)
        api = SimpleNamespace(timeout=60)
        client = SimpleNamespace(api=api)
        deadline.bound(client, "container create")
        self.assertEqual(api.timeout, 5)
        self.daemon.advance(2)
        deadline.bound(client, "container create")
        self.assertEqual(api.timeout, 3)
        self.assertEqual(deadline.cap(envoy_manager.POLL_INTERVAL),
                         envoy_manager.POLL_INTERVAL)
        self.daemon.advance(3)
        self.assertEqual(deadline.cap(2.0), 0)
        with self.assertRaises(envoy_manager.EnvoyTimeout) as raised:
            deadline.bound(client, "container start", {"state": "created"})
        self.assertEqual(raised.exception.phase, "container start")
        self.assertEqual(raised.exception.info, {"state": "created"})
        self.assertEqual(api.timeout, 3)  # no new request was admitted

    def test_admin_probe_and_polling_stay_inside_the_budget(self):
        probes = []

        def slow_admin(container, timeout=None):
            probes.append(timeout)
            self.daemon.advance(timeout)
            return "PRE_INITIALIZING"

        start = self.daemon.now
        with patch.object(envoy_manager, "admin_state", slow_admin), \
                patch.object(envoy_manager, "POLL_INTERVAL", 0.5):
            result = self.resolve(timeout=3)

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("initialization did not complete", result.error)
        self.assertLessEqual(self.daemon.now - start, 3)
        self.assertTrue(all(0 < p <= 2.0 for p in probes), probes)

    def test_unlimited_timeout_never_bounds_docker_requests(self):
        self.daemon.create_delay = 5000

        result = self.resolve(timeout=-1)

        self.assertEqual(result.status, NodeStatus.SUCCESS, result.error)
        self.assertEqual(self.daemon.request_timeouts, [None])

    def test_image_pull_outlasting_the_budget_times_out_then_resumes(self):
        import threading

        self.daemon.images.present = False
        gate = threading.Event()
        self.daemon.images.pull_gate = gate
        result = self.resolve(timeout=0.2)
        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("image pull did not complete", result.error)
        self.assertEqual(self.daemon.containers, {})

        gate.set()  # the daemon finishes the pull in the background
        for _ in range(100):
            if self.daemon.images.present:
                break
            time.sleep(0.01)
        self.daemon.images.pull_gate = None
        self.daemon.calls.clear()
        self.assertEqual(self.resolve(timeout=60).status, NodeStatus.SUCCESS)
        self.assertNotIn(("pull", envoy_manager.DEFAULT_IMAGE),
                         self.daemon.calls)

    def test_foreign_container_taking_the_name_during_create_is_a_conflict(
            self):
        def foreign_wins():
            self.daemon.add(CONTAINER_NAME, "running", {"app": "mine"})

        self.daemon.create_plan = ["lost"]
        self.daemon.schedule(1, foreign_wins)

        result = self.resolve(timeout=600)

        self.assertEqual(result.status, NodeStatus.ERROR)
        self.assertIn("not owned by the agent", result.error)
        [foreign] = self.canonical()
        self.assertEqual(foreign.labels, {"app": "mine"})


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
                    node.timeout = 0.05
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
