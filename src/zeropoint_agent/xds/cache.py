"""xDS cache — stateful sink for per-Exposure route slices.

Each `Exposure.resolve()` writes its slice into this cache via
`set(exposure_id, ResolvedEndpoint)`; `Exposure.remove()` calls
`clear(exposure_id)`. Entries are keyed by the owning node id so ownership
is unambiguous and an edited Exposure replaces its previous route. The cache supports
begin/commit semantics so a resolve cycle can atomically rebuild
the cache without flashing an empty snapshot mid-cycle:

  cache.begin()           # start staging; live state unchanged
  cache.set(id, ep)       # write into staging
  cache.commit()          # atomic swap staging -> live; flush

After commit the flush task ships a fresh Snapshot to connected
Envoys and reconciles mDNS in lockstep. Owners that didn't write
during the cycle are simply absent from staging and therefore dropped
on commit.

Writes may come from the Resolve worker thread; they wake the flush loop
thread-safely so revocations are republished without waiting a full
interval. The cache is in-memory only; see `xds.rehydrate` for restoring
routes from the persisted applied graph at startup.

Outside a begin/commit pair, set/clear write directly to live state
(useful for tests and ad-hoc updates).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Dict, Optional, TYPE_CHECKING

from zeropoint_agent.xds.snapshot import TailnetRoute, ResolvedEndpoint, build_snapshot

if TYPE_CHECKING:
    from zeropoint_agent.xds.server import AdsServer

logger = logging.getLogger(__name__)


class XdsCache:
    """In-memory cache of {id: ResolvedEndpoint} feeding the ADS server.

    `id` is a stable key chosen by the writer (the owning Exposure
    node's graph id). The cache has two states:

      - **live**:    what's currently pushed to Envoy
      - **staging**: a new set being built during a resolve cycle

    begin() creates an empty staging set; commit() atomically swaps
    staging -> live and triggers a push.
    """

    def __init__(self, ads: "AdsServer", flush_interval_sec: float = 0.5):
        self._ads = ads
        self._live: Dict[str, ResolvedEndpoint] = {}
        self._tailnet_routes: Dict[str, TailnetRoute] = {}
        self._staging: Optional[Dict[str, ResolvedEndpoint]] = None
        self._dirty = False
        self._cond = asyncio.Condition()
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._flush_interval = flush_interval_sec
        self._last_http_names: set[str] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # --- resolve-cycle scope ---------------------------------------------

    def begin(self) -> None:
        """Start a resolve cycle. set/clear now write to staging."""
        self._staging = {}

    def commit(self) -> None:
        """Atomic swap: staging becomes live, schedule a flush."""
        if self._staging is None:
            return
        if self._staging != self._live:
            self._live = self._staging
            self._mark_dirty()
        self._staging = None

    def abort(self) -> None:
        """Discard staging without affecting live state."""
        self._staging = None

    # --- writes ----------------------------------------------------------

    def _target(self) -> Dict[str, ResolvedEndpoint]:
        return self._staging if self._staging is not None else self._live

    def set(self, id: str, ep: ResolvedEndpoint) -> None:
        """Upsert a slice. Writes to staging if a cycle is active."""
        t = self._target()
        prev = t.get(id)
        if prev == ep:
            return
        t[id] = ep
        if self._staging is None:
            self._mark_dirty()

    def clear(self, id: str) -> None:
        """Drop a slice. No-op if not present."""
        t = self._target()
        if id in t:
            del t[id]
            if self._staging is None:
                self._mark_dirty()

    def set_tailnet_route(self, id: str, route: TailnetRoute) -> None:
        """Upsert one private tailnet ingress route."""
        if self._tailnet_routes.get(id) == route:
            return
        self._tailnet_routes[id] = route
        self._mark_dirty()

    def clear_tailnet_route(self, id: str) -> None:
        """Remove one private tailnet ingress route."""
        if id not in self._tailnet_routes:
            return
        del self._tailnet_routes[id]
        self._mark_dirty()

    def snapshot_now(self) -> list[ResolvedEndpoint]:
        """Current live entries (read-only view, for debugging/tests)."""
        return list(self._live.values())

    def tailnet_routes_now(self) -> list[TailnetRoute]:
        return list(self._tailnet_routes.values())

    # --- flush loop ------------------------------------------------------

    def _mark_dirty(self) -> None:
        self._dirty = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            loop.create_task(self._notify())
            return
        owner = self._loop
        if owner is not None and not owner.is_closed():
            try:
                owner.call_soon_threadsafe(
                    lambda: owner.create_task(self._notify()))
            except RuntimeError:
                pass

    async def _notify(self) -> None:
        async with self._cond:
            self._cond.notify_all()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._loop = asyncio.get_running_loop()
        # Push the live state once at startup, even when it is empty.
        self._dirty = True
        self._task = asyncio.create_task(self._flush_loop())
        logger.info("xDS cache flush loop started (interval=%.1fs)",
                    self._flush_interval)

    async def stop(self) -> None:
        self._stopping = True
        async with self._cond:
            self._cond.notify_all()
        if self._task is not None:
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _flush_loop(self) -> None:
        while not self._stopping:
            async with self._cond:
                try:
                    await asyncio.wait_for(
                        self._cond.wait(), timeout=self._flush_interval)
                except asyncio.TimeoutError:
                    pass
            if self._stopping:
                break
            if not self._dirty:
                continue
            self._dirty = False
            await self._flush_once()

    async def _flush_once(self) -> None:
        entries = list(self._live.values())
        endpoint_ids = {ep.id for ep in entries if ep.protocol == "http"}
        tailnet_routes = []
        for route in list(self._tailnet_routes.values()):
            if route.endpoint_id in endpoint_ids:
                tailnet_routes.append(route)
            else:
                # Its Exposure is gone or failed: never ship a dangling route.
                logger.info("withholding tailnet route %s: endpoint %s absent",
                            route.id, route.endpoint_id)
        version = self._ads.next_version()
        snapshot = build_snapshot(version, entries, tailnet_routes)
        try:
            await self._ads.update_snapshot(snapshot)
        except Exception as e:
            logger.warning("xDS push failed: %s", e)
            return

        http_names = {ep.name for ep in entries if ep.protocol == "http"}
        if http_names != self._last_http_names:
            try:
                from zeropoint_agent.mdns import get_registry
                registry = get_registry()
                reconciled = await asyncio.to_thread(
                    registry.reconcile,
                    [(name, 80) for name in http_names],
                )
                if reconciled:
                    self._last_http_names = http_names
                else:
                    self._dirty = True
            except Exception as e:
                logger.warning("mDNS reconcile failed (continuing): %s", e)
                self._dirty = True
