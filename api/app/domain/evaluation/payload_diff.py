"""Locate where two JSON request bodies first diverge (diagnostics only, never matching)."""

import json


def _normalized(value):
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _token(key) -> str:
    return str(key).replace("~", "~0").replace("/", "~1")


def _same_scalar(left, right) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, int | float) and isinstance(right, int | float):
        return left == right
    return type(left) is type(right) and left == right


def _walk(left, right, path: str) -> str | None:
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys()):
            if key not in left or key not in right:
                return f"{path}/{_token(key)}"
            found = _walk(left[key], right[key], f"{path}/{_token(key)}")
            if found is not None:
                return found
        return None
    if isinstance(left, list) and isinstance(right, list):
        for index in range(max(len(left), len(right))):
            if index >= len(left) or index >= len(right):
                return f"{path}/{index}"
            found = _walk(left[index], right[index], f"{path}/{index}")
            if found is not None:
                return found
        return None
    if isinstance(left, dict | list) or isinstance(right, dict | list):
        return path
    return None if _same_scalar(left, right) else path


def first_divergent_field(expected: dict, actual: dict) -> str | None:
    """JSON Pointer of the first differing member in sorted-key order; None when equal."""
    return _walk(_normalized(expected), _normalized(actual), "")
