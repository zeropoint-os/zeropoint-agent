"""Ownership labelling for agent-created Docker networks."""

from __future__ import annotations

import json

import pytest

from zeropoint_agent.inode import NodeStatus
from zeropoint_agent.nodes._process import BoundedResult
from zeropoint_agent.nodes.system import _docker_ownership as ownership
from zeropoint_agent.nodes.system.dockernetwork import DockerNetwork
from zeropoint_agent.nodes.user import module as module_mod
from zeropoint_agent.nodes.user.module import Terraform

OWNER = ownership.OWNER_LABEL
OWNER_ID = ownership.OWNER_ID_LABEL


class FakeDocker:
    """Just enough of `docker network inspect|create|rm`."""

    def __init__(self):
        self.networks: dict[str, dict] = {}
        self.calls: list[list[str]] = []

    def add(self, name, driver="bridge", labels=None, containers=None):
        self.networks[name] = {
            "Name": name, "Id": f"id-{name}-{len(self.calls)}",
            "Driver": driver, "Labels": dict(labels or {}),
            "Containers": dict(containers or {}),
            "IPAM": {"Config": [{"Subnet": "172.30.0.0/16",
                                 "Gateway": "172.30.0.1"}]},
        }

    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        verb, name = args[1], args[-1]
        if verb == "inspect":
            if name not in self.networks:
                return BoundedResult(1, "[]", f"Error: No such network: {name}")
            return BoundedResult(0, json.dumps([self.networks[name]]), "")
        if verb == "create":
            if name in self.networks:
                return BoundedResult(1, "", f"network with name {name} already exists")
            driver = args[args.index("--driver") + 1]
            labels = dict(args[i + 1].split("=", 1)
                          for i, a in enumerate(args) if a == "--label")
            self.add(name, driver=driver, labels=labels)
            return BoundedResult(0, self.networks[name]["Id"], "")
        if verb == "rm":
            if name not in self.networks:
                return BoundedResult(1, "", f"Error: No such network: {name}")
            if self.networks[name]["Containers"]:
                return BoundedResult(1, "", "has active endpoints")
            del self.networks[name]
            return BoundedResult(0, name, "")
        raise AssertionError(f"unexpected docker call {args}")

    def mutations(self):
        return [c for c in self.calls if c[1] in ("create", "rm")]


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(ownership, "_run_docker", fake)
    return fake


def _node(name="zeropoint-network", driver="bridge", node_id="system/zeropoint_network"):
    node = DockerNetwork(name=name, driver=driver)
    node.id = node_id
    return node


OURS = {OWNER: "DockerNetwork", OWNER_ID: "system/zeropoint_network"}


def test_creates_network_with_deterministic_owner_labels(docker):
    result = _node().resolve(None)

    assert result.status is NodeStatus.SUCCESS, result.error
    assert docker.networks["zeropoint-network"]["Labels"] == OURS
    assert result.output.gateway == "172.30.0.1"


def test_restart_sees_owned_network_as_converged(docker):
    assert _node().resolve(None).status is NodeStatus.SUCCESS
    docker.calls.clear()

    result = _node().resolve(None)  # fresh instance, same identity

    assert result.status is NodeStatus.SUCCESS, result.error
    assert docker.mutations() == []


@pytest.mark.parametrize("labels", [
    {},  # unlabelled: not created by the agent
    {OWNER: "DockerNetwork", OWNER_ID: "system/other"},
    {OWNER: "Terraform", OWNER_ID: "system/zeropoint_network"},
])
def test_foreign_or_unlabelled_network_is_a_conflict_and_untouched(docker, labels):
    docker.add("zeropoint-network", labels=labels)

    result = _node().resolve(None)

    assert result.status is NodeStatus.ERROR
    assert "refusing to adopt" in result.error
    assert "docker network rm zeropoint-network" in result.error
    if not labels:
        assert "has no zeropoint ownership labels" in result.error
    assert docker.mutations() == []
    assert docker.networks["zeropoint-network"]["Labels"] == labels


def test_owned_drift_is_recreated_when_no_containers(docker):
    docker.add("zeropoint-network", driver="macvlan", labels=OURS)

    result = _node().resolve(None)

    assert result.status is NodeStatus.SUCCESS, result.error
    net = docker.networks["zeropoint-network"]
    assert net["Driver"] == "bridge" and net["Labels"] == OURS


def test_owned_drift_with_attached_containers_errors(docker):
    docker.add("zeropoint-network", driver="macvlan", labels=OURS,
               containers={"abc123": {"Name": "envoy"}})

    result = _node().resolve(None)

    assert result.status is NodeStatus.ERROR
    assert "containers are attached: envoy" in result.error
    assert docker.mutations() == []


def test_remove_owned_network(docker):
    docker.add("zeropoint-network", labels=OURS)

    assert _node().remove(None).status is NodeStatus.SUCCESS
    assert "zeropoint-network" not in docker.networks


def test_remove_absent_network_succeeds(docker):
    assert _node().remove(None).status is NodeStatus.SUCCESS
    assert docker.mutations() == []


@pytest.mark.parametrize("labels", [{}, {OWNER: "Terraform", OWNER_ID: "x"}])
def test_remove_never_deletes_foreign_network(docker, labels):
    docker.add("zeropoint-network", labels=labels)

    result = _node().remove(None)

    assert result.status is NodeStatus.ERROR
    assert "refusing to remove" in result.error
    assert "zeropoint-network" in docker.networks
    assert docker.mutations() == []


def test_unplaced_node_without_identity_fails(docker):
    result = _node(node_id="").resolve(None)

    assert result.status is NodeStatus.ERROR
    assert "node id" in result.error
    assert docker.calls == []


def _terraform(node_id="modules/app/terraform"):
    node = Terraform(source="https://example.invalid/m.git@" + "a" * 40)
    node.id = node_id
    return node


def test_module_network_is_labelled_with_terraform_identity(docker):
    module_mod._ensure_network("zeropoint-module-app",
                               _terraform()._network_owner())

    assert docker.networks["zeropoint-module-app"]["Labels"] == {
        OWNER: "Terraform", OWNER_ID: "modules/app/terraform"}


def test_module_unlabelled_network_conflicts_and_survives_remove(docker):
    docker.add("zeropoint-module-app", labels={})
    owner = _terraform()._network_owner()

    with pytest.raises(ownership.NetworkConflict, match="has no zeropoint ownership labels"):
        module_mod._ensure_network("zeropoint-module-app", owner)
    with pytest.raises(ownership.NetworkConflict, match="refusing to remove"):
        module_mod._remove_network("zeropoint-module-app", owner)
    assert "zeropoint-module-app" in docker.networks


def test_module_network_of_another_module_is_not_removed(docker):
    module_mod._ensure_network("zeropoint-module-app",
                               _terraform("modules/other/terraform")._network_owner())

    with pytest.raises(ownership.NetworkConflict):
        module_mod._remove_network("zeropoint-module-app",
                                   _terraform()._network_owner())
    assert "zeropoint-module-app" in docker.networks


def test_module_owned_network_is_removed(docker):
    owner = _terraform()._network_owner()
    module_mod._ensure_network("zeropoint-module-app", owner)

    module_mod._remove_network("zeropoint-module-app", owner)

    assert "zeropoint-module-app" not in docker.networks
