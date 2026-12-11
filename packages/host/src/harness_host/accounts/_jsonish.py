"""Narrowing helpers for JSON-shaped values: `json.loads` and `tomllib` give untyped values."""

import math
from typing import cast


def obj(value: object) -> dict[str, object] | None:
    """The value as a JSON object, or None."""
    if isinstance(value, dict):
        return cast(dict[str, object], value)
    return None


def arr(value: object) -> list[object] | None:
    """The value as a JSON array, or None."""
    if isinstance(value, list):
        return cast(list[object], value)
    return None


def num(value: object) -> float | None:
    """A finite number (never a bool), or None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def text(value: object) -> str | None:
    """The value as a string, or None."""
    return value if isinstance(value, str) else None
