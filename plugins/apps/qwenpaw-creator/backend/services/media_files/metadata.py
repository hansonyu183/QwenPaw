# -*- coding: utf-8 -*-
"""Normalize optional media output metadata."""

import json
from collections.abc import Mapping
from typing import Any


def json_mapping(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    try:
        encoded = json.dumps(
            dict(value),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return json.loads(encoded)
    except (TypeError, ValueError):
        return {}
