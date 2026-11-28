"""JSON-compatible value types shared by API-facing contracts."""

from __future__ import annotations

from typing import Dict, List, Union

from typing_extensions import TypeAliasType


JsonValue = TypeAliasType(
    "JsonValue",
    Union[
        Dict[str, "JsonValue"],
        List["JsonValue"],
        str,
        int,
        float,
        bool,
        None,
    ],
)
