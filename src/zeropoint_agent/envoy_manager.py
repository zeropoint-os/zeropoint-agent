"""Envoy container lifecycle — runs `envoyproxy/envoy` and points it at our xDS.

Mirrors internal/envoy/manager.go from the Go agent. The agent owns a
single Envoy container named `zeropoint-envoy`, connected to the
`zeropoint-network` bridge so it can resolve `<module>-main` DNS for
upstream clusters. The bootstrap config is regenerated on every start
so a moving xDS gateway IP doesn't stick.

The container is verified, not assumed: ``ensure_envoy`` succeeds only when
Docker reports it running and Envoy's admin API reports ``LIVE`` (initial
xDS configuration received).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CONTAINER_NAME = "zeropoint-envoy"
NETWORK_NAME = "zeropoint-network"
DEFAULT_IMAGE = "envoyproxy/envoy:v1.31-latest"
ADMIN_PORT = 9901

BOOTSTRAP_TEMPLATE = """node:
  id: zeropoint-node
  cluster: zeropoint-cluster

dynamic_resources:
  ads_config:
    api_type: GRPC
    transport_api_version: V3
    grpc_services:
      - envoy_grpc:
          cluster_name: xds_cluster
  cds_config:
    resource_api_version: V3
    ads: {{}}
  lds_config:
    resource_api_version: V3
    ads: {{}}

static_resources:
  clusters:
    - name: xds_cluster
      type: STATIC
      connect_timeout: 1s
      typed_extension_protocol_options:
        envoy.extensions.upstreams.http.v3.HttpProtocolOptions:
          "@type": type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions
          explicit_http_config:
            http2_protocol_options: {{}}
      load_assignment:
        cluster_name: xds_cluster
        endpoints:
          - lb_endpoints:
              - endpoint:
                  address:
                    socket_address:
                      address: {xds_host}
                      port_value: {xds_port}

admin:
  address:
    socket_address:
      address: 0.0.0.0
      port_value: {admin_port}
"""


def _storage_root() -> Path:
    return Path(os.environ.get("ZEROPOINT_ROOT_PATH", ".")).expanduser().resolve()


def write_bootstrap(xds_host: str, xds_port: int) -> Path:
    """Generate (or overwrite) the bootstrap.yaml. Returns the absolute path."""
    envoy_dir = _storage_root() / "envoy"
    envoy_dir.mkdir(parents=True, exist_ok=True)
    path = envoy_dir / "bootstrap.yaml"
    path.write_text(BOOTSTRAP_TEMPLATE.format(
        xds_host=xds_host, xds_port=xds_port, admin_port=ADMIN_PORT,
    ))
    return path


def ensure_container_on_zeropoint_network(container_name: str) -> bool:
    """Idempotently connect `container_name` to zeropoint-network.

    Envoy lives on zeropoint-network and resolves upstream cluster
    addresses via docker's per-network DNS. Module containers default
    to their own per-module network, so to be reachable from Envoy
    they must also be attached here.

    Returns True if attached (or already attached), False if the
    container or network isn't reachable.
    """
    client = _docker_client()
    if client is None:
        return False
    try:
        nets = client.networks.list(names=[NETWORK_NAME])
        if not nets:
            logger.warning(
                "zeropoint-network missing — resolve system/zeropoint_network first")
            return False
        net = nets[0]
        try:
            net.connect(container_name)
            logger.info("connected %s to %s", container_name, NETWORK_NAME)
            return True
        except Exception as e:
            msg = str(e).lower()
            if ("already exists in network" in msg
                    or "already connected" in msg
                    or "endpoint with name" in msg and "already exists" in msg):
                return True
            logger.warning("attach %s to %s failed: %s",
                           container_name, NETWORK_NAME, e)
            return False
    except Exception as e:
        logger.warning("ensure_container_on_zeropoint_network(%s) failed: %s",
                       container_name, e)
        return False


def _docker_client():
    """Return a docker client, or None if docker isn't available."""
    try:
        import docker  # type: ignore
        return docker.from_env()
    except Exception as e:
        logger.warning("docker client unavailable: %s", e)
        return None


def _network_gateway(client) -> Optional[str]:
    """Look up zeropoint-network's gateway IP. Network creation is now
    the responsibility of the system/zeropoint_network DockerNetwork
    node, which is upstream of this whole flow."""
    try:
        nets = client.networks.list(names=[NETWORK_NAME])
        if not nets:
            return None
        info = nets[0].attrs or {}
        ipam = (info.get("IPAM") or {}).get("Config") or []
        for cfg in ipam:
            gw = cfg.get("Gateway")
            if gw:
                return gw
    except Exception as e:
        logger.warning("failed to ensure network: %s", e)
    return None


class EnvoyError(RuntimeError):
    """Envoy could not be brought to a running, initialized state."""

    def __init__(self, message: str, info: Optional[dict] = None):
        super().__init__(message)
        self.info = info or {}


# Labels identify containers this module owns and the exact desired spec, so
# a container from an older spec, or a leftover from an interrupted create,
# is recognized and replaced rather than trusted.
OWNER_LABEL = "zeropoint.owner"
OWNER_VALUE = "envoy"
SPEC_LABEL = "zeropoint.spec"
# Docker clients rename a container to ``<id>_<name>`` while recreating it;
# the temporary keeps its labels, so owned leftovers are found by label.

# Envoy's admin /server_info state once it has its initial xDS configuration.
LIVE = "LIVE"
# Budget for converging Envoy (image pull, create, start, LIVE). Slow roots
# (USB) have taken ~10 minutes to pull and over a minute to create.
DEFAULT_TIMEOUT = 3600.0
POLL_INTERVAL = 0.5
ADMIN_PROBE_TIMEOUT = 2.0

# Clock seams (tests simulate slow daemons without real waiting).
_monotonic = time.monotonic
_sleep = time.sleep


class EnvoyTimeout(EnvoyError):
    """The operation budget expired; state is retry-safe and reported."""

    def __init__(self, phase: str, timeout: float, info: Optional[dict] = None,
                 detail: str = ""):
        message = (
            f"envoy {phase} did not complete within the {timeout:g}s "
            "operation timeout"
        )
        if detail:
            message += f" ({detail})"
        message += "; Docker keeps working on it and a retry resumes safely"
        super().__init__(message, info)
        self.phase = phase
        self.timeout = timeout


class Deadline:
    """One budget for every step of a convergence; ``timeout < 0`` is
    unlimited."""

    def __init__(self, timeout: float):
        self.timeout = float(timeout)
        self.end = None if self.timeout < 0 else _monotonic() + self.timeout

    def remaining(self) -> Optional[float]:
        if self.end is None:
            return None
        return max(0.0, self.end - _monotonic())

    def expired(self) -> bool:
        return self.end is not None and _monotonic() >= self.end

    def cap(self, seconds: float) -> float:
        """``seconds``, shortened to what is left of the budget."""
        remaining = self.remaining()
        return seconds if remaining is None else min(seconds, remaining)

    def pause(self) -> None:
        """Wait one poll interval, never past the deadline."""
        _sleep(self.cap(POLL_INTERVAL))

    def bound(self, client, phase: str, info: Optional[dict] = None) -> None:
        """Admit the next Docker request only within the budget.

        Raises :class:`EnvoyTimeout` once the budget is spent, so nothing new
        is sent to the daemon; otherwise caps docker-py's request timeout at
        exactly the remaining budget (``None``: no limit) instead of its
        hidden 60s default.
        """
        remaining = self.remaining()
        if remaining is not None and remaining <= 0:
            raise EnvoyTimeout(phase, self.timeout, info)
        api = getattr(client, "api", None)
        if api is not None and hasattr(api, "timeout"):
            api.timeout = remaining


def _ambiguous(error: BaseException) -> bool:
    """Did the request time out or race, leaving the daemon's outcome
    unknown? Such errors are reconciled from Docker state and retried."""
    if isinstance(error, (TimeoutError, socket.timeout)):
        return True
    try:
        import requests  # type: ignore
        if isinstance(error, (requests.exceptions.Timeout,
                              requests.exceptions.ConnectionError)):
            return True
    except ImportError:  # pragma: no cover
        pass
    return getattr(error, "status_code", None) == 409


def _ensure_image(client, image: str, deadline: Deadline) -> None:
    deadline.bound(client, "image lookup", {"state": "absent", "image": image})
    try:
        client.images.get(image)
        return
    except Exception:
        pass
    logger.info("pulling envoy image %s", image)
    # docker-py pulls without any HTTP timeout; wait on it within the budget.
    outcome: dict = {}

    def pull() -> None:
        try:
            client.images.pull(image)
        except BaseException as error:  # reported below
            outcome["error"] = error

    worker = threading.Thread(target=pull, name="envoy-image-pull",
                              daemon=True)
    worker.start()
    worker.join(deadline.remaining())  # None: wait as long as it takes
    if worker.is_alive():
        # The daemon keeps pulling; a retry finds the image or waits again.
        raise EnvoyTimeout("image pull", deadline.timeout,
                           {"state": "pulling", "image": image})
    if "error" in outcome:
        error = outcome["error"]
        raise EnvoyError(f"envoy image {image} unavailable: {error}") from error


def _container_info(container, image: str = "") -> dict:
    container.reload()
    state = container.attrs.get("State") or {}
    pid = int(state.get("Pid") or 0)
    started_at = str(state.get("StartedAt") or "")
    generation = f"{pid}@{started_at}" if pid > 0 and started_at else ""
    return {
        "state": container.status,
        "image": (
            container.image.tags[0]
            if container.image and container.image.tags
            else image
        ),
        "id": container.id,
        "runtime_generation": generation,
    }


def desired_spec(
    image: str, bootstrap: str, xds_port: int, http_port: int, https_port: int,
) -> str:
    """Stable digest of everything that requires recreating the container."""
    material = json.dumps({
        "image": image, "bootstrap": bootstrap, "xds_port": xds_port,
        "http_port": http_port, "https_port": https_port,
        "admin_port": ADMIN_PORT, "network": NETWORK_NAME,
    }, sort_keys=True)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def _labels(container) -> dict:
    return ((container.attrs or {}).get("Config") or {}).get("Labels") or {}


def _remove(container, why: str) -> None:
    logger.info("removing envoy container %s (%s): %s",
                getattr(container, "name", "?"), container.status, why)
    try:
        container.remove(force=True)
    except Exception as e:
        if "no such container" not in str(e).lower():
            raise EnvoyError(f"removing stale envoy container failed: {e}") from e


def _owned(container) -> bool:
    return _labels(container).get(OWNER_LABEL) == OWNER_VALUE


def _clean_temporaries(client) -> None:
    """Remove owned containers that are not the canonical one."""
    filters = {"label": f"{OWNER_LABEL}={OWNER_VALUE}"}
    for container in client.containers.list(all=True, filters=filters):
        name = (container.name or "").lstrip("/")
        if name != CONTAINER_NAME and _owned(container):
            _remove(container, "stale temporary envoy container")


def _find(client, deadline: Optional[Deadline] = None,
          phase: str = "container inspect"):
    import docker.errors  # type: ignore
    if deadline is not None:
        deadline.bound(client, phase)
    try:
        return client.containers.get(CONTAINER_NAME)
    except docker.errors.NotFound:
        return None


def _foreign(container) -> EnvoyError:
    return EnvoyError(
        f"a container named {CONTAINER_NAME!r} exists but is not "
        f"owned by the agent (no {OWNER_LABEL}={OWNER_VALUE} label); "
        "refusing to replace it. Remove it with `docker rm -f "
        f"{CONTAINER_NAME}` to let the agent create its own.",
        _container_info(container),
    )


def _create(client, deadline, image, bootstrap, spec, http_port, https_port):
    """Create the canonical container within the budget.

    A create whose response is lost (slow disk: the daemon keeps working
    after the HTTP request times out) or that races another attempt is
    reconciled from Docker: the deterministic name makes a duplicate
    impossible, so the owned container is polled for and the create retried
    until it appears or the budget expires.
    """
    attempt = 0
    observed = "absent"
    while True:
        attempt += 1
        deadline.bound(client, "container create", {"state": observed})
        try:
            return client.containers.create(
                image=image,
                name=CONTAINER_NAME,
                command=["-c", "/etc/envoy/bootstrap.yaml", "--service-node",
                         "zeropoint-node", "--service-cluster",
                         "zeropoint-cluster"],
                detach=True,
                volumes={str(bootstrap): {
                    "bind": "/etc/envoy/bootstrap.yaml", "mode": "ro",
                }},
                ports={f"{http_port}/tcp": http_port,
                       f"{https_port}/tcp": https_port,
                       f"{ADMIN_PORT}/tcp": ADMIN_PORT},
                restart_policy={"Name": "unless-stopped"},
                network=NETWORK_NAME,
                labels={OWNER_LABEL: OWNER_VALUE, SPEC_LABEL: spec},
            )
        except Exception as error:
            ambiguous = _ambiguous(error)
            failure = error
        try:
            existing = _find(client, deadline, "container create")
        except EnvoyError:
            raise
        except Exception as error:
            if not _ambiguous(error):
                raise EnvoyError(
                    f"inspecting envoy container failed: {error}") from error
            existing = None
        if existing is not None:
            observed = existing.status
            if not _owned(existing):
                raise _foreign(existing)
            if _labels(existing).get(SPEC_LABEL) == spec:
                logger.warning(
                    "envoy create (attempt %d) reported %s, but the owned "
                    "container exists; continuing with it", attempt, failure,
                )
                return existing
        if not ambiguous:
            raise EnvoyError(
                f"creating envoy container failed: {failure}") from failure
        if deadline.expired():
            raise EnvoyTimeout(
                "container create", deadline.timeout,
                {"state": "absent" if existing is None else existing.status},
                detail=f"last error: {failure}",
            )
        logger.warning(
            "envoy create (attempt %d) is ambiguous (%s); polling Docker",
            attempt, failure,
        )
        deadline.pause()


def _reload(container, deadline: Deadline, phase: str) -> bool:
    """Refresh container state; False if the daemon did not answer."""
    deadline.bound(getattr(container, "client", None), phase,
                   {"state": getattr(container, "status", "unknown"),
                    "id": getattr(container, "id", "")})
    try:
        container.reload()
        return True
    except Exception as error:
        if not _ambiguous(error):
            raise
        return False


def _start(container, deadline: Deadline) -> None:
    """Start the container within the budget; a lost or timed-out start is
    verified against Docker and retried (starting a running container is a
    no-op)."""
    attempt = 0
    while True:
        attempt += 1
        deadline.bound(getattr(container, "client", None), "container start",
                       {"state": container.status, "id": container.id})
        try:
            container.start()
            return
        except Exception as error:
            failure = error
        answered = _reload(container, deadline, "container start")
        if answered and container.status == "running":
            logger.warning("envoy start reported %s, but it is running",
                           failure)
            return
        if not _ambiguous(failure):
            raise EnvoyError(
                f"starting envoy container failed: {failure}") from failure
        if deadline.expired():
            raise EnvoyTimeout(
                "container start", deadline.timeout,
                _safe_info(container), detail=f"last error: {failure}",
            )
        logger.warning(
            "envoy start (attempt %d) is ambiguous (%s); polling Docker",
            attempt, failure,
        )
        deadline.pause()


def _safe_info(container) -> dict:
    try:
        return _container_info(container)
    except Exception:
        return {"state": getattr(container, "status", "unknown"),
                "id": getattr(container, "id", "")}


def _admin_urls(container) -> list[str]:
    urls = [f"http://127.0.0.1:{ADMIN_PORT}"]
    networks = (
        ((container.attrs or {}).get("NetworkSettings") or {}).get("Networks")
        or {}
    )
    for network in networks.values():
        address = (network or {}).get("IPAddress")
        if address:
            urls.append(f"http://{address}:{ADMIN_PORT}")
    return urls


def admin_state(container, timeout: float = ADMIN_PROBE_TIMEOUT
                ) -> Optional[str]:
    """Envoy's own initialization state from its admin ``/server_info``."""
    import urllib.request

    if timeout <= 0:
        return None
    for url in _admin_urls(container):
        try:
            with urllib.request.urlopen(f"{url}/server_info",
                                        timeout=timeout) as r:
                return str(json.load(r).get("state") or "") or None
        except Exception:
            continue
    return None


def _wait_live(container, deadline: Deadline) -> dict:
    """Wait until the container runs and Envoy reports LIVE, or the budget
    expires. Returns the final observation; the caller decides whether it is
    converged."""
    info = {"state": getattr(container, "status", "unknown")}
    while not deadline.expired():
        deadline.bound(getattr(container, "client", None), "initialization",
                       info)
        try:
            info = _container_info(container)
        except Exception as error:
            if not _ambiguous(error):
                raise
        else:
            info["envoy_state"] = (
                admin_state(container, deadline.cap(ADMIN_PROBE_TIMEOUT))
                if info["state"] == "running" else None
            )
            if info["state"] == "running" and info["envoy_state"] == LIVE:
                return info
            if info["state"] in {"exited", "dead"}:
                return info
        deadline.pause()
    return info


def ensure_envoy(
    xds_port: int = 18000,
    http_port: int = 80,
    https_port: int = 443,
    image: str = DEFAULT_IMAGE,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """Converge the zeropoint-envoy container and verify Envoy is LIVE.

    Every step (image pull, create, start, LIVE verification) shares one
    ``timeout``-second budget (``-1``: unlimited); Docker requests are bound
    by what remains rather than docker-py's default. Idempotent and safe to
    retry after a crash or timeout: owned leftovers are removed, a canonical
    container from another spec or a dead one is replaced, an existing
    matching container is started, and lost create/start responses are
    reconciled from Docker. Raises :class:`EnvoyTimeout` when the budget
    expires and :class:`EnvoyError` for anything else that is not a running,
    LIVE Envoy.
    """
    deadline = Deadline(timeout)
    client = _docker_client()
    if client is None:
        raise EnvoyError("docker is unavailable")

    deadline.bound(client, "network lookup")
    gateway = _network_gateway(client) or "host.docker.internal"
    bootstrap = write_bootstrap(gateway, xds_port)
    spec = desired_spec(
        image, bootstrap.read_text(), xds_port, http_port, https_port,
    )
    _ensure_image(client, image, deadline)
    deadline.bound(client, "cleanup")
    _clean_temporaries(client)

    container = _find(client, deadline)
    if container is not None:
        if not _owned(container):
            raise _foreign(container)
        observed = {"state": container.status, "id": container.id}
        if _labels(container).get(SPEC_LABEL) != spec:
            deadline.bound(client, "container replace", observed)
            _remove(container, "configuration changed")
            container = None
        elif container.status in {"dead", "removing"}:
            deadline.bound(client, "container replace", observed)
            _remove(container, "dead")
            container = None
    if container is None:
        container = _create(
            client, deadline, image, bootstrap, spec, http_port, https_port,
        )
        logger.info("created envoy container (id=%s)", container.short_id)
    if container.status == "paused":
        deadline.bound(client, "container unpause",
                       {"state": container.status, "id": container.id})
        container.unpause()
    _reload(container, deadline, "container inspect")
    if container.status != "running":
        # ``created`` (an earlier create completed late) starts in place.
        _start(container, deadline)

    info = _wait_live(container, deadline)
    if info["state"] != "running" or not info.get("runtime_generation"):
        if info["state"] not in {"exited", "dead"} and deadline.expired():
            raise EnvoyTimeout("start", deadline.timeout, info)
        raise EnvoyError(
            f"envoy container is {info['state']}, not running", info,
        )
    if info.get("envoy_state") != LIVE:
        raise EnvoyTimeout(
            "initialization", deadline.timeout, info,
            detail=(
                "running but not initialized: admin state "
                f"{info.get('envoy_state') or 'unreachable'}; it has not "
                "received its xDS configuration"
            ),
        )
    return info
