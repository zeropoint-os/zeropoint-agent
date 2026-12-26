"""DockerNetwork — ensures a named Docker bridge network exists.

Has SystemDocker as a parent (so it only runs after the daemon is
reachable). Resolve creates the network if missing; remove deletes it.
The network is labelled with this node's identity (see
_docker_ownership); a same-named network owned by anything else,
or unlabelled, is a conflict and is never adopted or deleted.

Anything that needs a particular bridge — Envoy needing
`zeropoint-network`, modules' containers attaching to it for cross-
container DNS — depends transitively on the corresponding
DockerNetwork node. There's no more lazy "create if missing"
scattered around the codebase; this node IS the invariant.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, ClassVar

from zeropoint_agent.inode import INode, NodeResult, readonly
from zeropoint_agent.nodes.system._docker_ownership import (
    NetworkError,
    NetworkOwner,
    ensure_network,
    remove_network,
)

logger = logging.getLogger(__name__)


@dataclass
class DockerNetworkResult:
    name: str = ""
    id: str = ""
    gateway: str = ""
    driver: str = "bridge"


@dataclass
class DockerNetwork(INode[Any, DockerNetworkResult]):
    """Ensures a Docker bridge network with the given name exists."""

    default_perms: ClassVar[str] = "r--"

    name: str = readonly(default="")
    driver: str = readonly(default="bridge")

    def _owner(self) -> NetworkOwner:
        return NetworkOwner(kind=type(self).__name__, owner_id=self.id)

    def resolve(self, input: Any) -> NodeResult[DockerNetworkResult]:
        if not self.name:
            return NodeResult.failed("DockerNetwork.name is required")
        try:
            state = ensure_network(self.name, self.driver, self._owner())
        except NetworkError as e:
            return NodeResult.failed(str(e))
        return NodeResult.success(DockerNetworkResult(
            name=self.name, id=state.id, gateway=state.gateway,
            driver=state.driver or self.driver,
        ))

    def remove(self, input: Any) -> NodeResult[DockerNetworkResult]:
        if not self.name:
            return NodeResult.success()
        try:
            remove_network(self.name, self._owner())
        except NetworkError as e:
            return NodeResult.failed(str(e))
        return NodeResult.success()
