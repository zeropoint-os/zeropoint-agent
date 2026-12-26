"""Node runner fakes for tests that start the full agent app."""

from __future__ import annotations

from zeropoint_agent.inode import NodeResult
from zeropoint_agent.nodes.config.link import LinkNode
from zeropoint_agent.nodes.config.namespace import Namespace
from zeropoint_agent.nodes.config.namespaced import NamespacedVar
from zeropoint_agent.nodes.config.output import OutputVar
from zeropoint_agent.nodes.config.var import Var

GRAPH_ONLY_NODE_TYPES = {Namespace, Var, NamespacedVar, OutputVar, LinkNode}


class GraphOnlyRunner:
    """Run graph-only nodes for real; report host-touching nodes converged.

    Host-touching nodes (disks, Docker, Envoy, modules, ...) are never
    invoked, so a Resolve triggered at startup or by the hardware monitor
    cannot change the machine running the tests.
    """

    def resolve(self, node, input):
        if type(node) in GRAPH_ONLY_NODE_TYPES:
            return node.resolve(input)
        return NodeResult.success()

    def remove(self, node, input):
        if type(node) in GRAPH_ONLY_NODE_TYPES:
            return node.remove(input)
        return NodeResult.success()
