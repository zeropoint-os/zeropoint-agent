#!/usr/bin/env python3
"""Serve the agent with an injected fake node runner, for UI and release tests.

Behaves like ``zeropoint-agent serve`` except that the Resolve engine never
invokes host-touching nodes: graph-only nodes (namespaces, vars, links,
outputs) resolve for real, and every other node reports success without
side effects. Startup recovery or a hardware-monitor Resolve therefore cannot
install Docker, start Envoy, partition disks, or run modules on the test host.

    test-agent.py [--host HOST] [--port PORT]
"""

from __future__ import annotations

import argparse
import os

from zeropoint_agent.inode import NodeResult
from zeropoint_agent.nodes.config.link import LinkNode
from zeropoint_agent.nodes.config.namespace import Namespace
from zeropoint_agent.nodes.config.namespaced import NamespacedVar
from zeropoint_agent.nodes.config.output import OutputVar
from zeropoint_agent.nodes.config.var import Var

GRAPH_ONLY_NODE_TYPES = {Namespace, Var, NamespacedVar, OutputVar, LinkNode}


class GraphOnlyRunner:
    def resolve(self, node, input):
        if type(node) in GRAPH_ONLY_NODE_TYPES:
            return node.resolve(input)
        return NodeResult.success()

    def remove(self, node, input):
        if type(node) in GRAPH_ONLY_NODE_TYPES:
            return node.remove(input)
        return NodeResult.success()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=2370, type=int)
    args = parser.parse_args()

    import uvicorn
    from zeropoint_agent.server import create_app, setup_logging

    logger = setup_logging()
    os.environ["ZEROPOINT_AGENT_PORT"] = str(args.port)
    app = create_app(node_runner=GraphOnlyRunner())
    app.state.api_port = args.port
    logger.info("Zeropoint test agent starting (fake node runner)...")
    uvicorn.run(app, host=args.host, port=args.port, log_config=None)


if __name__ == "__main__":
    main()
