"""Reusable mixed literal/reference value compositions."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

from zeropoint_agent.nodes.config.var import VarResult

COMPOSITION_KIND = "composition"


def is_composition(value: Any) -> bool:
    if not isinstance(value, dict) or value.get("kind") != COMPOSITION_KIND:
        return False
    parts = value.get("parts")
    if not isinstance(parts, list):
        return False
    return all(
        isinstance(part, dict)
        and (
            set(part) == {"literal"}
            and isinstance(part["literal"], str)
            or set(part) == {"ref"}
            and isinstance(part["ref"], str)
            and bool(part["ref"])
        )
        for part in parts
    )


def composition_references(value: Any) -> List[str]:
    if not is_composition(value):
        return []
    return list(dict.fromkeys(
        part["ref"]
        for part in value["parts"]
        if "ref" in part
    ))


def render_composition(value: Any, input_value: Any) -> str:
    if not is_composition(value):
        raise ValueError("invalid value composition")
    references = composition_references(value)
    resolved = _reference_values(references, input_value)
    rendered: List[str] = []
    for part in value["parts"]:
        if "literal" in part:
            rendered.append(part["literal"])
            continue
        reference = part["ref"]
        if reference not in resolved:
            raise ValueError(f"unresolved Var reference: {reference}")
        rendered.append(str(resolved[reference]))
    return "".join(rendered)


def _reference_values(
    references: Iterable[str],
    input_value: Any,
) -> Dict[str, Any]:
    reference_ids = list(references)
    if isinstance(input_value, dict):
        return {
            reference: value.value
            for reference in reference_ids
            if isinstance((value := input_value.get(reference)), VarResult)
        }
    if len(reference_ids) == 1 and isinstance(input_value, VarResult):
        return {reference_ids[0]: input_value.value}
    return {}
