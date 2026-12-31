"""SystemEnvoy — the agent-managed Envoy container, verified live.

Not user-creatable from the picker. The agent bootstraps a single
`system/envoy` node on startup. Resolving it converges the container
(idempotently, recovering from interrupted or timed-out Docker operations)
and succeeds only when Docker reports it running and Envoy's admin API
reports ``LIVE``, i.e. Envoy has received its initial xDS configuration.
Anything else is a truthful failure; a later Resolve retries safely.
All fields are readonly.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, ClassVar, Optional

from zeropoint_agent.inode import INode, NodeResult, readonly

logger = logging.getLogger(__name__)


@dataclass
class SystemEnvoyResult:
    state: str = "unknown"
    image: str = ""
    container_id: str = ""
    runtime_generation: str = ""
    envoy_state: Optional[str] = None
    xds_port: int = 0
    http_port: int = 80
    https_port: int = 443


@dataclass
class SystemEnvoy(INode[Any, SystemEnvoyResult]):
    """The agent-managed Envoy container, verified running and LIVE."""

    default_perms: ClassVar[str] = "r--"
    # A SUCCESS is an observation of a live process; it does not survive an
    # agent restart or host reboot. Every Resolve re-checks reality.
    refresh_on_resolve: ClassVar[bool] = True

    xds_port: int = readonly(default=18000)
    http_port: int = readonly(default=80)
    https_port: int = readonly(default=443)
    # One budget in seconds for converging Envoy: image pull, container
    # create/start and waiting for LIVE. -1 waits indefinitely.
    timeout: float = readonly(default=3600.0)

    def _result(self, info: dict) -> SystemEnvoyResult:
        return SystemEnvoyResult(
            state=info.get("state", "unknown"),
            image=info.get("image", ""),
            container_id=info.get("id", ""),
            runtime_generation=info.get("runtime_generation", ""),
            envoy_state=info.get("envoy_state"),
            xds_port=self.xds_port,
            http_port=self.http_port,
            https_port=self.https_port,
        )

    def resolve(self, input: Any) -> NodeResult[SystemEnvoyResult]:
        from zeropoint_agent.envoy_manager import (
            LIVE, EnvoyError, ensure_envoy,
        )
        try:
            info = ensure_envoy(
                xds_port=self.xds_port,
                http_port=self.http_port,
                https_port=self.https_port,
                timeout=self.timeout,
            )
        except EnvoyError as error:
            # Report what was observed within the budget; probing Docker
            # again here would outlive the operation timeout.
            return NodeResult.failed(str(error), self._result(error.info))
        except Exception as error:
            logger.exception("ensure_envoy failed")
            return NodeResult.failed(
                f"ensuring envoy failed: {error}", self._result({}),
            )
        result = self._result(info)
        # Never report success for anything but a verified, live runtime.
        if (
            result.state != "running"
            or not result.runtime_generation
            or result.envoy_state != LIVE
        ):
            return NodeResult.failed(
                f"envoy is not live (container {result.state}, "
                f"admin state {result.envoy_state or 'unknown'})",
                result,
            )
        return NodeResult.success(result)

    def remove(self, input: Any) -> NodeResult[SystemEnvoyResult]:
        return NodeResult.success()
