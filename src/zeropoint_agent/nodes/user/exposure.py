"""Application routes into the agent-managed machine ingress.

An Exposure persists the canonical application slug in `name`. HTTP exposure
renders as `http://<slug>-<machine>.local/` through the single `system/envoy`
listener, while the application continues serving at `/`.

Every Exposure is parented to both its Service and `system/envoy`.

The Exposure owns its ingress effect: `resolve` consumes its Service output
and reconciles exactly one xDS route/cluster keyed by the Exposure's own node
id; `remove` clears that entry so deleting an Exposure revokes access in the
same Resolve. The resolved output carries every fact needed to rebuild the
route, so `republish_xds` can restore it from the persisted applied graph
after an agent restart (the xDS cache is in-memory only).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, ClassVar, Optional

from zeropoint_agent.inode import INode, NodeResult, readonly

logger = logging.getLogger(__name__)

SYSTEM_ENVOY_NODE_ID = "system/envoy"
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})$")


@dataclass
class ExposureResult:
    name: str
    protocol: str = ""
    host_port: int = 0
    hostname: str = ""
    container: str = ""
    container_port: int = 0


@dataclass
class Exposure(INode[Any, ExposureResult]):
    """A LAN-visible application route declaration beneath a Service."""

    default_perms: ClassVar[str] = "r--"
    # The xDS cache is in-memory; re-running every Resolve keeps the route
    # converged with the Service (port/protocol) and the live cache.
    refresh_on_resolve: ClassVar[bool] = True

    name: str = ""
    host_port: int = readonly(default=0)

    def resolve(self, input: Any) -> NodeResult[ExposureResult]:
        service = _service_output(input)
        if service is None:
            self._clear_route()
            return NodeResult.failed(
                f"Exposure {self.name!r} requires a resolved Service parent")
        protocol, port = service
        module_leaf = (
            _owning_module_leaf(self.dag, self.id)
            if self.dag is not None and self.id else ""
        )
        if not module_leaf:
            self._clear_route()
            return NodeResult.failed(
                f"Exposure {self.name!r} has no owning module")
        machine_name = str(getattr(self.dag, "machine_name", ""))
        if not machine_name:
            self._clear_route()
            return NodeResult.failed(
                f"Exposure {self.name!r} requires a machine identity")
        try:
            hostname = canonical_local_hostname(
                self.name or module_leaf, machine_name)
        except ValueError as error:
            self._clear_route()
            return NodeResult.failed(str(error))

        result = ExposureResult(
            name=self.name,
            protocol=protocol,
            host_port=int(self.host_port or 0),
            hostname=hostname,
            container=f"{module_leaf}-main",
            container_port=port,
        )
        cache = _xds_cache_for(self.dag)
        if cache is not None and self.id:
            cache.set(self.id, _endpoint(self.id, result))
            try:
                from zeropoint_agent.envoy_manager import (
                    ensure_container_on_zeropoint_network,
                )
                ensure_container_on_zeropoint_network(result.container)
            except Exception as e:
                logger.debug(
                    "network attach for %s failed: %s", result.container, e)
        return NodeResult.success(result)

    def remove(self, input: Any) -> NodeResult[ExposureResult]:
        self._clear_route()
        return NodeResult.success()

    def republish_xds(self, cache: Any, output: Any, parents: Any = ()) -> bool:
        """Restore this Exposure's route from its persisted applied output."""
        result = _exposure_result(output)
        if result is None or not self.id:
            return False
        cache.set(self.id, _endpoint(self.id, result))
        return True

    def _clear_route(self) -> None:
        cache = _xds_cache_for(self.dag)
        if cache is not None and self.id:
            cache.clear(self.id)


def canonical_local_hostname(slug: str, machine_name: str) -> str:
    """Render a resolvable single-label hostname for one application."""
    normalized_slug = slug.strip().rstrip(".")
    normalized_machine = machine_name.strip().rstrip(".")
    if normalized_machine.lower().endswith(".local"):
        normalized_machine = normalized_machine[:-6].rstrip(".")
    if not normalized_slug or not normalized_machine:
        raise ValueError("exposure slug and machine identity must be non-empty")
    label = f"{normalized_slug}-{normalized_machine}"
    if not _DNS_LABEL_RE.fullmatch(label):
        raise ValueError(
            "machine-qualified exposure hostname must be a DNS label of at "
            "most 63 letters, digits, or hyphens"
        )
    return f"{label}.local"


def _endpoint(exposure_id: str, result: ExposureResult):
    from zeropoint_agent.xds.snapshot import ResolvedEndpoint
    return ResolvedEndpoint(
        id=exposure_id,
        name=result.hostname,
        protocol=result.protocol,
        container=result.container,
        container_port=int(result.container_port),
        host_port=int(result.host_port or 0),
    )


def _exposure_result(output: Any) -> Optional[ExposureResult]:
    if isinstance(output, dict):
        try:
            output = ExposureResult(**output)
        except TypeError:
            return None
    if not isinstance(output, ExposureResult):
        return None
    if not (output.hostname and output.container and output.container_port):
        return None
    return output


def _field(holder: Any, key: str) -> Any:
    if isinstance(holder, dict):
        return holder.get(key)
    return getattr(holder, key, None)


def _service_output(input: Any) -> Optional[tuple[str, int]]:
    """Find the parent Service's (protocol, port) among the parent outputs."""
    candidates = list(input.values()) if isinstance(input, dict) else [input]
    if isinstance(input, dict):
        candidates.insert(0, input)
    for holder in candidates:
        if holder is None:
            continue
        protocol = _field(holder, "protocol")
        port = _field(holder, "port")
        if not protocol or port is None:
            continue
        try:
            return str(protocol), int(port)
        except (TypeError, ValueError):
            continue
    return None


def _xds_cache_for(dag: Any) -> Any:
    return getattr(dag, "xds_cache", None) if dag is not None else None


def _owning_module_leaf(dag: Any, node_id: str) -> str:
    """Walk ancestors to the first Namespace under modules/; return its leaf."""
    from zeropoint_agent.nodes.config.namespace import Namespace
    visited = set()
    queue = [node_id]
    while queue:
        nid = queue.pop()
        if nid in visited:
            continue
        visited.add(nid)
        entry = dag.nodes.get(nid)
        if entry is None:
            continue
        for pid in entry.parents:
            p = dag.nodes.get(pid)
            if p is None:
                continue
            if isinstance(p.node, Namespace) and pid.startswith("modules/"):
                return pid.rsplit("/", 1)[-1]
            queue.append(pid)
    return ""
