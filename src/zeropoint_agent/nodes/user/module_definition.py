"""Module — a producer of a Terraform module subgraph."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict

from zeropoint_agent.inode import (
    NodeResult,
    NodeStatus,
    ResolveMode,
    default_property,
    friendly_name,
)
from zeropoint_agent.module_installer import build_module_child_plan
from zeropoint_agent.nodes.config.namespace import (
    Namespace,
    NamespaceResult,
    _inherited_path,
)
from zeropoint_agent.nodes.config.var import Var

logger = logging.getLogger(__name__)


@friendly_name("name")
@default_property("children")
@dataclass
class Module(Namespace):
    """A pinned module source whose resolve produces its complete child graph."""

    source: str = ""
    overrides: Dict[str, str] = field(default_factory=dict)

    def _namespace_result(self, input_value: Any) -> NamespaceResult:
        inherited = _inherited_path(input_value)
        path = f"{inherited}/{self.name}" if inherited else self.name
        return NamespaceResult(name=self.name, path=path)

    def _global_vars(self) -> Dict[str, str]:
        if self.dag is None:
            return {}
        result: Dict[str, str] = {}
        for node_id, entry in self.dag.nodes.items():
            if node_id.startswith(f"{self.id}/"):
                continue
            if isinstance(entry.node, Var):
                result[entry.node.name] = node_id
        return result

    def resolve(self, input: Any, mode: ResolveMode) -> NodeResult[NamespaceResult]:
        parent_namespace = self.id.rpartition("/")[0] or "modules"
        plan = build_module_child_plan(
            self.name,
            self.source,
            overrides=self.overrides,
            parent_namespace=parent_namespace,
            global_by_name=self._global_vars(),
        )
        result = NodeResult.success(self._namespace_result(input))
        result.produced_nodes.extend(plan.specs)
        return result

    def verify(self, mode: ResolveMode) -> NodeResult[NamespaceResult]:
        if self.dag is not None and self.id:
            entry = self.dag.get(self.id)
            terraform_id = f"{self.id}/terraform"
            terraform = self.dag.nodes.get(terraform_id)
            if (
                isinstance(entry.output, NamespaceResult)
                and terraform is not None
                and terraform.producer_id == self.id
            ):
                return NodeResult.success(entry.output)
        result = NodeResult()
        result.status = NodeStatus.PENDING
        return result
