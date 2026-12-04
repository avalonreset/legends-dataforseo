"""Shared strict JSON loader: UTF-8 BOM support, depth cap, and finite numbers only."""

from __future__ import annotations

import json
import math
import re
from typing import Any

MAX_JSON_DEPTH = 128

# Linear-time tokenizer (Python 3.11+ possessive quantifiers): matches JSON string literals
# (with optional closing quote so unterminated strings with repeated \" stay strictly O(N))
# as a single token so brackets inside strings never affect structural nesting depth.
_JSON_STRUCT_RE = re.compile(r'"(?:[^"\\]++|\\[\s\S])*+"?|[{\[\]}]')


def _reject_nonfinite(constant: str) -> Any:
    raise ValueError(f"nonfinite JSON constant: {constant}")


def _parse_finite_float(raw_number: str) -> float:
    number = float(raw_number)
    if not math.isfinite(number):
        raise ValueError("nonfinite JSON number")
    return number


def _no_duplicate_pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _check_json_depth(text: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    depth = 0
    for match in _JSON_STRUCT_RE.finditer(text):
        token = match.group(0)
        if token == "{" or token == "[":
            depth += 1
            if depth > max_depth:
                raise RecursionError(f"JSON nesting depth exceeds maximum ({max_depth})")
        elif token == "}" or token == "]":
            depth -= 1
            if depth < 0:
                depth = 0


def strict_json_loads(
    raw: bytes | bytearray | memoryview | str,
    *,
    max_depth: int = MAX_JSON_DEPTH,
    reject_duplicate_keys: bool = False,
) -> Any:
    """Decode UTF-8 (with optional BOM) JSON with bounded nesting and finite numbers only."""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        text = bytes(raw).decode("utf-8-sig")
    elif isinstance(raw, str):
        text = raw[1:] if raw.startswith("\ufeff") else raw
    else:
        raise TypeError("JSON input must be bytes or str")
    _check_json_depth(text, max_depth=max_depth)
    kwargs: dict[str, Any] = {
        "parse_constant": _reject_nonfinite,
        "parse_float": _parse_finite_float,
    }
    if reject_duplicate_keys:
        kwargs["object_pairs_hook"] = _no_duplicate_pairs
    return json.loads(text, **kwargs)
