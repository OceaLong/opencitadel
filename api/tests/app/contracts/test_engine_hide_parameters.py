"""Every SQLAlchemy engine the services create hides bound parameters.

Bound values include credentials and ciphertext (integration secrets, signing
keys, the database signing secret); ``hide_parameters=True`` keeps them out
of DB error messages and echo logs.
"""

import ast
from pathlib import Path

API_ROOT = Path(__file__).parents[3]
_FACTORIES = {"create_engine", "create_async_engine", "engine_from_config"}


def _engine_calls():
    paths = [*sorted((API_ROOT / "app").rglob("*.py")), API_ROOT / "alembic" / "env.py"]
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name in _FACTORIES:
                yield path.relative_to(API_ROOT), node


def test_every_engine_hides_bound_parameters():
    calls = list(_engine_calls())
    assert calls, "no engine factory call found; update the scan"
    missing = [
        f"{path}:{node.lineno}"
        for path, node in calls
        if not any(
            keyword.arg == "hide_parameters"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in node.keywords
        )
    ]
    assert missing == []
