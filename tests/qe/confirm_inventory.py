"""Executable single-rule cuts found by the PER-63 confirm review."""

from __future__ import annotations

import ast
from contextlib import contextmanager
import inspect
import textwrap
from collections.abc import Generator
from typing import Any
from unittest.mock import patch

import ticket_guard
import guard_policy


@contextmanager
def _drop_parent_relative_paths() -> Generator[None, None, None]:
    """Remove only the parent-relative candidates in _changes_protected."""
    function = ticket_guard._changes_protected
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    matches = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AugAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "paths"
    ]
    if len(matches) != 1 or not isinstance(matches[0].value, ast.ListComp):
        raise AssertionError("protected parent-relative path source changed")
    matches[0].value = ast.List(elts=[], ctx=ast.Load())
    namespace = dict(function.__globals__)
    exec(
        compile(ast.fix_missing_locations(tree), "<protected-parent-cut>", "exec"),
        namespace,
    )
    with patch.object(ticket_guard, "_changes_protected", namespace[function.__name__]):
        yield


def append_confirm_checks(add: Any, expression: Any, checks: Any) -> None:
    """Register each confirm-review cut with an independent provider-row witness."""
    del checks
    expression(
        "shell.policy.command-type",
        guard_policy,
        guard_policy.evaluate,
        "isinstance(command, str)",
        True,
        "confirm-shell-command-type",
    )
    expression(
        "shell.policy.legacy-none-only",
        guard_policy,
        guard_policy.evaluate,
        "result is None",
        True,
        "shell-legacy-file-write-deny",
    )
    expression(
        "compose.projects.publish-flag-recognition",
        ticket_guard,
        ticket_guard._compose_projects,
        "flag in PUBLISH_FLAGS",
        True,
        "confirm-publish-project-denied",
    )
    expression(
        "compose.projects.container-value-taking",
        ticket_guard,
        ticket_guard._compose_projects,
        "word in takes",
        True,
        "confirm-container-takes-denied",
    )
    expression(
        "compose.overrides.composed-context",
        ticket_guard,
        ticket_guard._overrides,
        "composed or wrapped or assigned or word.startswith('-')",
        "wrapped or assigned or word.startswith('-')",
        "confirm-compose-override-denied",
    )
    expression(
        "compose.segments.inherited-environment-drop",
        ticket_guard,
        ticket_guard._segments,
        "dropped or _drops_environment(words, names)",
        "_drops_environment(words, names)",
        "confirm-nested-env-denied",
    )
    add(
        "write.protected.nested-symlink-parent",
        "_changes_protected parent-relative logical path candidates",
        "confirm-nested-claude-link-denied",
        _drop_parent_relative_paths,
    )
