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
import re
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
# Docker clients (and compose) rename a container to ``<id>_<name>`` while
# recreating it; an interrupted recreate leaves that temporary behind.
_TEMPORARY_NAME = re.compile(rf"^/?[0-9a-f]{{6,64}}_{re.escape(CONTAINER_NAME)}$")

# Envoy's admin /server_info state once it has its initial xDS configuration.
LIVE = "LIVE"
DEFAULT_STARTUP_TIMEOUT = 60.0
POLL_INTERVAL = 0.5


def _ensure_image(client, image: str) -> None:
    try:
        client.images.get(image)
        return
    except Exception:
        pass
    logger.info("pulling envoy image %s", image)
    try:
        client.images.pull(image)
    except Exception as e:
        raise EnvoyError(f"envoy image {image} unavailable: {e}") from e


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


def _clean_temporaries(client) -> None:
    """Remove owned containers that are not the canonical one."""
    candidates = {}
    for filters in (
        {"label": f"{OWNER_LABEL}={OWNER_VALUE}"},
        {"name": CONTAINER_NAME},
    ):
        for container in client.containers.list(all=True, filters=filters):
            candidates[container.id] = container
    for container in candidates.values():
        name = (container.name or "").lstrip("/")
        if name == CONTAINER_NAME:
            continue
        if (
            _labels(container).get(OWNER_LABEL) == OWNER_VALUE
            or _TEMPORARY_NAME.match(name)
        ):
            _remove(container, "stale temporary envoy container")


def _find(client):
    import docker.errors  # type: ignore
    try:
        return client.containers.get(CONTAINER_NAME)
    except docker.errors.NotFound:
        return None


def _create(client, image, bootstrap, spec, http_port, https_port):
    """Create the canonical container; a timed-out create is re-read."""
    try:
        return client.containers.create(
            image=image,
            name=CONTAINER_NAME,
            command=["-c", "/etc/envoy/bootstrap.yaml", "--service-node",
                     "zeropoint-node", "--service-cluster", "zeropoint-cluster"],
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
    except Exception as e:
        # The daemon may have created it after the client gave up waiting
        # (slow disk), or a concurrent attempt won the name. Either way the
        # authoritative state is what the daemon now holds.
        existing = _find(client)
        if existing is not None and _labels(existing).get(SPEC_LABEL) == spec:
            logger.warning(
                "envoy create reported %s, but the container exists; "
                "continuing with it", e,
            )
            return existing
        raise EnvoyError(f"creating envoy container failed: {e}") from e


def _start(container) -> None:
    try:
        container.start()
    except Exception as e:
        container.reload()
        if container.status != "running":
            raise EnvoyError(f"starting envoy container failed: {e}") from e
        logger.warning("envoy start reported %s, but it is running", e)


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


def admin_state(container) -> Optional[str]:
    """Envoy's own initialization state from its admin ``/server_info``."""
    import urllib.request

    for url in _admin_urls(container):
        try:
            with urllib.request.urlopen(f"{url}/server_info", timeout=2) as r:
                return str(json.load(r).get("state") or "") or None
        except Exception:
            continue
    return None


def _wait_live(container, timeout: float) -> dict:
    """Wait until the container runs and Envoy reports LIVE.

    ``timeout < 0`` waits indefinitely. Returns the final observation; the
    caller decides whether it is converged.
    """
    deadline = None if timeout < 0 else time.monotonic() + timeout
    while True:
        info = _container_info(container)
        info["envoy_state"] = (
            admin_state(container) if info["state"] == "running" else None
        )
        if info["state"] == "running" and info["envoy_state"] == LIVE:
            return info
        if info["state"] in {"exited", "dead"}:
            return info
        if deadline is not None and time.monotonic() >= deadline:
            return info
        time.sleep(POLL_INTERVAL)


def ensure_envoy(
    xds_port: int = 18000,
    http_port: int = 80,
    https_port: int = 443,
    image: str = DEFAULT_IMAGE,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
) -> dict:
    """Converge the zeropoint-envoy container and verify Envoy is LIVE.

    Idempotent and safe to retry after a crash or timeout: leftover
    temporaries are removed, a canonical container from another spec or one
    that never ran (``created``) or died is replaced, an existing matching
    container is started, and the result is verified against Docker and
    Envoy's admin state. Raises :class:`EnvoyError` unless the container is
    running and Envoy reports ``LIVE`` within ``startup_timeout`` seconds
    (``-1``: wait indefinitely).
    """
    client = _docker_client()
    if client is None:
        raise EnvoyError("docker is unavailable")

    gateway = _network_gateway(client) or "host.docker.internal"
    bootstrap = write_bootstrap(gateway, xds_port)
    spec = desired_spec(
        image, bootstrap.read_text(), xds_port, http_port, https_port,
    )
    _ensure_image(client, image)
    _clean_temporaries(client)

    container = _find(client)
    if container is not None:
        if _labels(container).get(SPEC_LABEL) != spec:
            _remove(container, "configuration changed")
            container = None
        elif container.status in {"created", "dead", "removing"}:
            # ``created``: a create (or run) was interrupted before start;
            # nothing ran in it, so replacing it is safe and exact.
            _remove(container, "never started or dead")
            container = None
    if container is None:
        container = _create(
            client, image, bootstrap, spec, http_port, https_port,
        )
        logger.info("created envoy container (id=%s)", container.short_id)
    if container.status == "paused":
        container.unpause()
    container.reload()
    if container.status != "running":
        _start(container)

    info = _wait_live(container, startup_timeout)
    if info["state"] != "running" or not info["runtime_generation"]:
        raise EnvoyError(
            f"envoy container is {info['state']}, not running", info,
        )
    if info.get("envoy_state") != LIVE:
        raise EnvoyError(
            "envoy is running but not initialized "
            f"(admin state {info.get('envoy_state') or 'unreachable'} after "
            f"{startup_timeout:g}s); it has not received its xDS "
            "configuration", info,
        )
    return info


def envoy_status() -> Optional[dict]:
    """Return current state of the envoy container (or None)."""
    client = _docker_client()
    if client is None:
        return None
    try:
        container = _find(client)
    except Exception as e:
        return {"state": "error", "error": str(e)}
    if container is None:
        return {"state": "not_running"}
    info = _container_info(container)
    info["envoy_state"] = (
        admin_state(container) if info["state"] == "running" else None
    )
    return info


def stop_envoy() -> None:
    client = _docker_client()
    if client is None:
        return
    try:
        c = client.containers.get(CONTAINER_NAME)
        c.stop(timeout=5)
        logger.info("stopped envoy container")
    except Exception as e:
        logger.debug("stop envoy: %s", e)
