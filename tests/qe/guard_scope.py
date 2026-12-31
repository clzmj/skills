"""Explicit function-by-function scope ledger, independent of mutation factories.

The checked-in ledger is reviewed data, not an automatic exclusion default. New
functions, changed bodies (including list-building), missing owners and missing
mutation links all fail validation until a reviewer accounts for them.
"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills/rex/scripts"
LEDGER = Path(__file__).with_name("guard_scope.json")

# Enumerate all guard modules, the PER-56 OS boundary and the PER-62 runtime
# additions, rather than a hand-picked list of functions that replay executes.
MODULES = (
    "ticket_guard",
    "guard_policy",
    "guard_broker",
    "guard_binding",
    "guard_adapters",
    "guard_profiles",
    "run_sandbox",
    "rex_run",
    "native_answers",
    "native_providers",
    "native_resolver",
    "native_runner",
    "native_websocket",
    "provider_events",
    "runtime_policy",
    "run_controller",
    "callback_receiver",
    "qualify_runtime",
    "run_records",
    "sqlite_retry",
    "grokbot_callback",
    "codex_sessions",
    "reap_blocks",
)


def _normalized(node: object) -> object:
    # Python 3.12 added empty type_params fields to every function/class AST.
    # They are not a source change; keep the ledger stable on supported 3.11+.
    if isinstance(node, ast.AST):
        return [
            type(node).__name__,
            {
                key: _normalized(value)
                for key, value in ast.iter_fields(node)
                if not (key == "type_params" and not value)
            },
        ]
    if isinstance(node, list):
        return [_normalized(value) for value in node]
    if node is None or isinstance(node, (str, int, float, bool)):
        return node
    return repr(node)


def functions() -> dict[str, str]:
    """Include methods and nested functions, with normalized whole-body hashes."""
    discovered = {
        path.stem
        for pattern in ("guard_*.py", "native_*.py")
        for path in SCRIPTS.glob(pattern)
    }
    if discovered - set(MODULES):
        raise AssertionError(
            f"unreviewed guard modules: {sorted(discovered - set(MODULES))}"
        )
    result: dict[str, str] = {}
    for module in MODULES:
        tree = ast.parse((SCRIPTS / (module + ".py")).read_text())

        def visit(node: ast.AST, parents: tuple[str, ...]) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = ".".join((module, *parents, child.name))
                    result[name] = hashlib.sha256(
                        json.dumps(_normalized(child), sort_keys=True).encode()
                    ).hexdigest()
                    visit(child, (*parents, child.name))
                elif isinstance(child, ast.ClassDef):
                    visit(child, (*parents, child.name))
                else:
                    visit(child, parents)

        visit(tree, ())
    return result


def entries() -> dict[str, dict[str, Any]]:
    value = json.loads(LEDGER.read_text())
    if value.get("schema_version") != 1:
        raise AssertionError("unsupported guard scope ledger")
    return {
        name: {"sha256": row["sha256"], **value["scopes"][row["scope"]]}
        for name, row in value["functions"].items()
    }


def validate(names: set[str], records: dict[str, dict[str, Any]] | None = None) -> None:
    records = entries() if records is None else records
    actual = functions()
    if set(records) != set(actual):
        raise AssertionError(
            f"unreviewed guard functions: added={sorted(actual.keys() - records.keys())}, "
            f"removed={sorted(records.keys() - actual.keys())}"
        )
    linked: set[str] = set()
    for name, row in records.items():
        if row.get("sha256") != actual[name]:
            raise AssertionError(
                f"guard function changed; review scope and cuts: {name}"
            )
        if row.get("status") not in {"included", "excluded"}:
            raise AssertionError(f"guard scope has no disposition: {name}")
        if not row.get("reason") or not row.get("tickets") or not row.get("owners"):
            raise AssertionError(f"guard scope lacks exclusion/coverage owner: {name}")
        if any(not (ROOT / path).is_file() for path in row["owners"]):
            raise AssertionError(f"guard scope owner does not exist: {name}")
        checks = set(row.get("checks", ()))
        if row["status"] == "included":
            if not checks or not checks <= names:
                raise AssertionError(f"guard scope lacks enforced mutations: {name}")
            linked.update(checks)
        elif checks:
            raise AssertionError(f"excluded guard claims provider mutations: {name}")
    if names - linked:
        raise AssertionError(
            f"mutations absent from function inventory: {sorted(names - linked)}"
        )
