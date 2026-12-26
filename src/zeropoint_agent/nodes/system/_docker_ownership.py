"""Ownership-labelled Docker networks.

Every network the agent creates carries two labels derived from the
creating node's graph identity:

    io.zeropoint.owner=<node kind>       e.g. "DockerNetwork", "Terraform"
    io.zeropoint.owner-id=<node id>      e.g. "system/zeropoint_network"

Both values are deterministic, so a restarted agent (a new node instance
with the same id) recognises networks it created earlier. A network with
the same name but missing or different labels is never adopted or
deleted; callers get a :class:`NetworkConflict` telling the operator
how to resolve it.

All Docker access goes through :func:`_run_docker` (the ``docker`` CLI
under :func:`run_bounded`), which is also the seam tests replace.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Sequence

from zeropoint_agent.nodes._process import BoundedResult, run_bounded

logger = logging.getLogger(__name__)

OWNER_LABEL = "io.zeropoint.owner"
OWNER_ID_LABEL = "io.zeropoint.owner-id"
DOCKER_TIMEOUT = 30.0


class NetworkError(RuntimeError):
    """Docker could not be queried or changed."""


class NetworkConflict(NetworkError):
    """A network with the requested name exists but is not ours to touch."""


@dataclass(frozen=True)
class NetworkOwner:
    kind: str
    owner_id: str

    def __post_init__(self) -> None:
        if not self.kind or not self.owner_id:
            raise NetworkError(
                "docker network owner requires a node kind and a non-empty "
                "node id (is the node placed in the graph?)")

    @property
    def labels(self) -> Dict[str, str]:
        return {OWNER_LABEL: self.kind, OWNER_ID_LABEL: self.owner_id}

    def describe(self) -> str:
        return f"{self.kind} {self.owner_id!r}"


@dataclass
class NetworkState:
    name: str
    id: str = ""
    driver: str = ""
    gateway: str = ""
    labels: Dict[str, str] = field(default_factory=dict)
    containers: Dict[str, Any] = field(default_factory=dict)


def _run_docker(args: Sequence[str]) -> BoundedResult:
    return run_bounded(["docker", *args], timeout=DOCKER_TIMEOUT)


def _failure(action: str, name: str, result: BoundedResult) -> NetworkError:
    detail = (result.stderr or result.stdout or "").strip()
    if result.not_found:
        detail = "docker CLI not found"
    return NetworkError(f"failed to {action} docker network {name}: {detail}")


def _is_missing(result: BoundedResult) -> bool:
    text = f"{result.stdout}\n{result.stderr}".lower()
    return "no such network" in text or "not found" in text


def inspect_network(name: str) -> Optional[NetworkState]:
    """Current state of ``name``, or ``None`` if no such network exists."""
    result = _run_docker(["network", "inspect", name])
    if result.returncode != 0:
        if not result.timed_out and not result.not_found and _is_missing(result):
            return None
        raise _failure("inspect", name, result)
    try:
        data = json.loads(result.stdout or "[]")
    except ValueError as error:
        raise NetworkError(
            f"failed to parse docker network inspect output for {name}: "
            f"{error}") from error
    if not data:
        return None
    info = data[0] if isinstance(data, list) else data
    gateway = ""
    for cfg in (info.get("IPAM") or {}).get("Config") or []:
        if cfg.get("Gateway"):
            gateway = cfg["Gateway"]
            break
    return NetworkState(
        name=info.get("Name") or name,
        id=info.get("Id") or "",
        driver=info.get("Driver") or "",
        gateway=gateway,
        labels=dict(info.get("Labels") or {}),
        containers=dict(info.get("Containers") or {}),
    )


def _owned_by(state: NetworkState, owner: NetworkOwner) -> bool:
    return all(state.labels.get(k) == v for k, v in owner.labels.items())


def _conflict(state: NetworkState, owner: NetworkOwner, action: str) -> NetworkConflict:
    present = {k: state.labels[k] for k in (OWNER_LABEL, OWNER_ID_LABEL)
               if k in state.labels}
    if present:
        whose = (f"is owned by {present.get(OWNER_LABEL, '?')} "
                 f"{present.get(OWNER_ID_LABEL, '?')!r}")
    else:
        whose = "has no zeropoint ownership labels"
    return NetworkConflict(
        f"docker network {state.name!r} {whose}; refusing to {action} it for "
        f"{owner.describe()}. Remove it with `docker network rm {state.name}` "
        f"(after disconnecting its containers) to let the agent create it.")


def _create(name: str, driver: str, owner: NetworkOwner) -> None:
    args = ["network", "create", "--driver", driver]
    for key, value in owner.labels.items():
        args += ["--label", f"{key}={value}"]
    result = _run_docker([*args, name])
    if result.returncode != 0:
        raise _failure("create", name, result)
    logger.info("created docker network %s for %s", name, owner.describe())


def _rm(name: str) -> None:
    result = _run_docker(["network", "rm", name])
    if result.returncode != 0 and not _is_missing(result):
        raise _failure("remove", name, result)


def ensure_network(name: str, driver: str, owner: NetworkOwner) -> NetworkState:
    """Converge ``name`` to an owned network with ``driver``.

    Owned and matching: no-op. Owned but drifted: recreated when no
    containers are attached, otherwise :class:`NetworkError`. Foreign,
    unlabelled or foreign: :class:`NetworkConflict`, untouched.
    """
    state = inspect_network(name)
    if state is not None:
        if not _owned_by(state, owner):
            raise _conflict(state, owner, "adopt")
        if state.driver == driver:
            return state
        if state.containers:
            raise NetworkError(
                f"docker network {name!r} (owned by {owner.describe()}) has "
                f"driver {state.driver!r} but {driver!r} is declared; it "
                f"cannot be recreated while containers are attached: "
                f"{', '.join(sorted(_container_names(state)))}")
        logger.info("recreating docker network %s: driver %s -> %s",
                    name, state.driver, driver)
        _rm(name)

    try:
        _create(name, driver, owner)
    except NetworkError:
        # Lost a race with a concurrent creator: judge what now exists.
        raced = inspect_network(name)
        if raced is None:
            raise
        if not _owned_by(raced, owner):
            raise _conflict(raced, owner, "adopt")
        if raced.driver != driver:
            raise
        return raced
    state = inspect_network(name)
    if state is None:
        raise NetworkError(f"docker network {name!r} missing after create")
    return state


def remove_network(name: str, owner: NetworkOwner) -> bool:
    """Remove ``name`` if it is ours. Returns whether anything was removed.

    Absent is success (idempotent remove). A present network that is not
    owned by ``owner`` raises :class:`NetworkConflict` and is left alone:
    reporting success would claim teardown converged while a resource of
    that name still exists, and deleting it could break whoever owns it.
    """
    state = inspect_network(name)
    if state is None:
        return False
    if not _owned_by(state, owner):
        raise _conflict(state, owner, "remove")
    _rm(name)
    logger.info("removed docker network %s for %s", name, owner.describe())
    return True


def _container_names(state: NetworkState) -> list[str]:
    names = []
    for cid, meta in state.containers.items():
        name = (meta or {}).get("Name") if isinstance(meta, dict) else None
        names.append(name or cid[:12])
    return names
