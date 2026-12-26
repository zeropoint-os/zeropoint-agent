"""Exposure owns its xDS route: create, edit, revoke and restart rebuild."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zeropoint_agent.dag import DAG
from zeropoint_agent.graph_transaction import graph_transaction
from zeropoint_agent.inode import NodeResult, NodeStatus
from zeropoint_agent.nodes.config.namespace import Namespace
from zeropoint_agent.nodes.config.var import Var
from zeropoint_agent.nodes.system.envoy import SystemEnvoy, SystemEnvoyResult
from zeropoint_agent.nodes.user.exposure import Exposure, SYSTEM_ENVOY_NODE_ID
from zeropoint_agent.nodes.user.service import Service
from zeropoint_agent.resolve_engine import ResolveEngine
from zeropoint_agent.sqlite_store import SQLiteGraphStore
from zeropoint_agent.xds.cache import XdsCache
from zeropoint_agent.xds.rehydrate import republish_applied
from zeropoint_agent.xds.server import AdsServer
from zeropoint_agent.xds.snapshot import ResolvedEndpoint, build_snapshot

MACHINE_NAME = "zeropoint-sahal-velas"


class _Runner:
    """Runs real nodes, but stands in a live Envoy for system/envoy."""

    def resolve(self, node, input):
        if isinstance(node, SystemEnvoy):
            return NodeResult.success(SystemEnvoyResult(state="running"))
        return node.resolve(input)

    def remove(self, node, input):
        return node.remove(input)


class ExposureXdsOwnershipTests(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._root.name) / "state.db")
        self.store = SQLiteGraphStore(self.db_path)
        self.dag = self._open_dag(self.store)
        self.dag.add("modules", Namespace(name="modules"), perms="rwd")
        self.dag.add("system", Namespace(name="system"), perms="rw-")
        self.dag.add(
            SYSTEM_ENVOY_NODE_ID, SystemEnvoy(), parents=["system"], perms="r--",
        )
        self._network = patch(
            "zeropoint_agent.envoy_manager.ensure_container_on_zeropoint_network",
        )
        self._network.start()

    def tearDown(self):
        self._network.stop()
        self.store.close()
        self._root.cleanup()

    def _open_dag(self, store):
        dag = DAG(store=store)
        dag.machine_name = MACHINE_NAME
        dag.xds_cache = XdsCache(AdsServer())
        return dag

    def _add_service(self, slug: str, port: int) -> str:
        module_id = f"modules/{slug}"
        ports_id = f"{module_id}/ports"
        service_id = f"{ports_id}/http"
        self.dag.add(module_id, Namespace(name=slug), parents=["modules"])
        self.dag.add(
            ports_id,
            Var(name="ports", value={"http": {"port": port, "protocol": "http"}}),
            parents=[module_id],
        )
        self.dag.add(service_id, Service(name="http", key="http"), parents=[ports_id])
        return service_id

    def _expose(self, service_id: str, slug: str) -> str:
        exposure_id = f"{service_id}/exposure_{slug}"
        self.dag.add(
            exposure_id,
            Exposure(name=slug),
            parents=[service_id, SYSTEM_ENVOY_NODE_ID],
            perms="r--",
        )
        return exposure_id

    def _resolve(self):
        engine = ResolveEngine(self.dag, self.store, _Runner())
        engine.start()
        if engine._thread is not None:
            engine._thread.join(timeout=10)
        result = engine.current()
        self.assertEqual(result["status"], "succeeded", result)
        return result

    def _routes(self, cache=None) -> dict[str, str]:
        cache = cache or self.dag.xds_cache
        return {ep.id: ep.name for ep in cache.snapshot_now()}

    def _vhosts(self, cache=None) -> list[str]:
        cache = cache or self.dag.xds_cache
        snapshot = build_snapshot("v1", cache.snapshot_now())
        return sorted(vhost.name for vhost in snapshot.routes[0].virtual_hosts)

    def test_no_exposure_publishes_valid_empty_snapshot(self):
        self._add_service("qbittorrent", 8080)
        self._resolve()

        self.assertEqual(self._routes(), {})
        snapshot = build_snapshot("v1", self.dag.xds_cache.snapshot_now())
        self.assertEqual([lst.name for lst in snapshot.listeners], ["http_listener"])
        self.assertEqual(snapshot.clusters, [])
        self.assertEqual(self._vhosts(), ["default_404"])

    def test_route_is_keyed_by_exposure_id(self):
        service_id = self._add_service("qbittorrent", 8080)
        exposure_id = self._expose(service_id, "qbittorrent")
        self._resolve()

        self.assertEqual(self._routes(), {
            exposure_id: "qbittorrent-zeropoint-sahal-velas.local",
        })
        (endpoint,) = self.dag.xds_cache.snapshot_now()
        self.assertEqual(endpoint.container, "qbittorrent-main")
        self.assertEqual(endpoint.container_port, 8080)

    def test_deleting_one_exposure_revokes_only_its_route_in_same_resolve(self):
        first = self._expose(self._add_service("qbittorrent", 8080), "qbittorrent")
        second = self._expose(self._add_service("youtube-dl", 8090), "youtube-dl")
        self._resolve()
        self.assertEqual(set(self._routes()), {first, second})

        with graph_transaction(self.dag):
            self.dag.remove(first)
        self._resolve()

        self.assertEqual(self._routes(), {
            second: "youtube-dl-zeropoint-sahal-velas.local",
        })
        self.assertEqual(
            self._vhosts(), ["youtube-dl-zeropoint-sahal-velas.local"],
        )

        with graph_transaction(self.dag):
            self.dag.remove(second)
        self._resolve()
        self.assertEqual(self._routes(), {})
        self.assertEqual(self._vhosts(), ["default_404"])

    def test_editing_exposure_replaces_its_route(self):
        exposure_id = self._expose(
            self._add_service("qbittorrent", 8080), "qbittorrent",
        )
        self._resolve()

        entry = self.dag.get(exposure_id)
        with graph_transaction(self.dag):
            entry.node.name = "torrents"
            entry.status = NodeStatus.PENDING
            entry.output = None
            self.store.set_config(exposure_id, {"name": "torrents", "host_port": 0})
            self.store.update_status(exposure_id, "pending")
        self._resolve()

        self.assertEqual(self._routes(), {
            exposure_id: "torrents-zeropoint-sahal-velas.local",
        })
        self.assertEqual(self._vhosts(), ["torrents-zeropoint-sahal-velas.local"])

    def test_restart_rebuilds_routes_from_persisted_graph(self):
        first = self._expose(self._add_service("qbittorrent", 8080), "qbittorrent")
        second = self._expose(self._add_service("youtube-dl", 8090), "youtube-dl")
        self._resolve()
        expected = self._routes()
        self.store.close()

        self.store = SQLiteGraphStore(self.db_path)
        restarted = self._open_dag(self.store)
        cache = restarted.xds_cache
        self.assertEqual(self._routes(cache), {})

        # An edit made before the restart and not yet resolved keeps serving
        # the applied route until the next Resolve replaces it.
        entry = restarted.get(second)
        entry.status = NodeStatus.PENDING
        entry.output = None

        republished = republish_applied(
            restarted, cache, self.store.get_applied_graph_snapshot(),
        )

        self.assertEqual(set(republished), {first, second})
        self.assertEqual(self._routes(cache), expected)
        self.assertEqual(sorted(self._routes(cache).values()), self._vhosts(cache))

    def test_restart_does_not_republish_deleted_or_failed_exposures(self):
        first = self._expose(self._add_service("qbittorrent", 8080), "qbittorrent")
        second = self._expose(self._add_service("youtube-dl", 8090), "youtube-dl")
        self._resolve()
        with graph_transaction(self.dag):
            self.dag.remove(first)
        entry = self.dag.get(second)
        entry.status = NodeStatus.ERROR
        self.dag._persist_status(second, entry)
        self.store.close()

        self.store = SQLiteGraphStore(self.db_path)
        restarted = self._open_dag(self.store)
        republished = republish_applied(
            restarted,
            restarted.xds_cache,
            self.store.get_applied_graph_snapshot(),
        )

        self.assertEqual(republished, [])
        self.assertEqual(self._routes(restarted.xds_cache), {})


class CrossThreadRevocationTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_thread_clear_pushes_without_waiting_for_interval(self):
        server = AdsServer()
        pushed = []
        original = server.update_snapshot

        async def record(snapshot):
            pushed.append(snapshot)
            await original(snapshot)

        server.update_snapshot = record
        cache = XdsCache(server, flush_interval_sec=30)
        await cache.start()
        await asyncio.sleep(0)
        cache.set("modules/a/ports/http/exposure_a", ResolvedEndpoint(
            id="modules/a/ports/http/exposure_a",
            name="a-zeropoint-sahal-velas.local",
            protocol="tcp",
            container="a-main",
            container_port=8080,
            host_port=9000,
        ))
        for _ in range(100):
            if pushed:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(len(pushed[0].clusters), 1)

        # The Resolve engine runs node.remove on a worker thread.
        await asyncio.to_thread(cache.clear, "modules/a/ports/http/exposure_a")
        for _ in range(200):
            if len(pushed) > 1:
                break
            await asyncio.sleep(0.01)
        await cache.stop()
        self.assertEqual(len(pushed), 2)
        self.assertEqual(pushed[1].clusters, [])


if __name__ == "__main__":
    unittest.main()
