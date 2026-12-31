"""Mutation inventory for PER-56 file write-root enforcement."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, ContextManager, Generator
from unittest.mock import patch

import ticket_guard

try:
    from .per56_cases import ANY_DEPTH_SOURCE, PROTECTED_SOURCE
except ImportError:
    from per56_cases import ANY_DEPTH_SOURCE, PROTECTED_SOURCE


def append_write_checks(
    add: Callable[
        [str, str, str | tuple[str, ...], Callable[..., ContextManager[Any]]], None
    ],
    expression: Callable[[str, Any, Any, str, str | bool, str | tuple[str, ...]], None],
    checks: list[Any],
) -> None:
    """Append the write-root guard's independent, executable mutation cuts.

    `add` and `expression` are the helpers from guard_inventory.inventory(); they are
    passed in to keep the shared inventory as the single owner of check records.
    """
    del checks  # The shared add helper records directly in its owning list.

    @contextmanager
    def config_disabled() -> Generator[None, None, None]:
        def roots(environment: Any) -> list[Path]:
            # The malformed-config witness still has a valid guarded-path fixture.
            guards = environment.get(ticket_guard.GUARDED_ENV, "[]")
            guard = Path(__import__("json").loads(guards)[0])
            return [guard.parent]

        with patch.object(ticket_guard, "write_roots", roots):
            yield

    add(
        "write.roots.configuration",
        "write_roots rejects malformed JSON configuration",
        "write-config-malformed-json",
        config_disabled,
    )

    expression(
        "write.roots.list-type",
        ticket_guard,
        ticket_guard.write_roots,
        "not isinstance(roots, list)",
        False,
        "write-config-roots-not-list",
    )
    expression(
        "write.roots.nonempty",
        ticket_guard,
        ticket_guard.write_roots,
        "not roots",
        False,
        "write-config-roots-empty",
    )
    expression(
        "write.roots.absolute",
        ticket_guard,
        ticket_guard.write_roots,
        "not all(map(os.path.isabs, roots))",
        False,
        "write-config-root-relative",
    )

    expression(
        "write.git-directory",
        ticket_guard,
        ticket_guard.root_refusal,
        '".git" in _folded(os.path.realpath(target)).parts',
        False,
        "write-git-directory",
    )

    expression(
        "write.guarded-paths",
        ticket_guard,
        ticket_guard.root_refusal,
        'json.loads(environment.get(GUARDED_ENV) or "[]")',
        "[]",
        "write-guarded-external-git",
    )

    expression(
        "write.brief-path",
        ticket_guard,
        ticket_guard.root_refusal,
        "brief and _folded(os.path.realpath(target)) == _folded(os.path.realpath(brief))",
        False,
        "write-brief",
    )

    @contextmanager
    def protected_disabled() -> Generator[None, None, None]:
        with patch.object(ticket_guard, "is_protected", lambda name: False):
            yield

    add(
        "write.protected-names",
        "is_protected rejects top-level and any-depth protected paths",
        "write-protected-nested-agents.md",
        protected_disabled,
    )

    expression(
        "write.allowed-roots",
        ticket_guard,
        ticket_guard.root_refusal,
        "any(_is_inside(target, root) for root in roots)",
        True,
        ("write-outside-root", "write-symlink-outside", "write-parent-alias"),
    )
    expression(
        "write.protected-link-target",
        ticket_guard,
        ticket_guard._changes_protected,
        "any(paths[1].is_relative_to(_folded(os.path.realpath(root / name))) for name in PROTECTED)",
        False,
        "write-protected-link-target",
    )
    for name in PROTECTED_SOURCE:
        witness = "write-protected-" + name.strip(".").replace("/", "-").lower()
        add(
            "write.protected." + name,
            "is_protected exact path and instruction invariant",
            witness,
            lambda name=name: _unprotect_name(name),
        )
    for name in ANY_DEPTH_SOURCE:
        witness = "write-protected-nested-" + name.strip(".").lower()
        add(
            "write.any-depth." + name,
            "is_protected nested instruction/config name",
            witness,
            lambda name=name: _unprotect_depth(name),
        )

    add(
        "write.legacy-missing-roots",
        "root_refusal retains pre-install compatibility when roots are absent",
        "write-legacy-no-roots-compatibility",
        lambda: _legacy_shortcut_disabled(),
    )


@contextmanager
def _legacy_shortcut_disabled() -> Generator[None, None, None]:
    """Disable the absent-roots compatibility shortcut for its allow witness."""
    original = ticket_guard.root_refusal

    def enforced(data: Any, environment: Any) -> str | None:
        if ticket_guard.WRITE_ROOTS_ENV not in environment:
            environment = {**environment, ticket_guard.WRITE_ROOTS_ENV: "[]"}
        return original(data, environment)

    with patch.object(ticket_guard, "root_refusal", enforced):
        yield


@contextmanager
def _unprotect_name(name: str) -> Generator[None, None, None]:
    with (
        patch.object(
            ticket_guard,
            "PROTECTED",
            tuple(item for item in ticket_guard.PROTECTED if item != name),
        ),
        patch.object(
            ticket_guard,
            "ANY_DEPTH_NAMES",
            ticket_guard.ANY_DEPTH_NAMES - {name.casefold()},
        ),
    ):
        yield


@contextmanager
def _unprotect_depth(name: str) -> Generator[None, None, None]:
    with patch.object(
        ticket_guard,
        "ANY_DEPTH_NAMES",
        ticket_guard.ANY_DEPTH_NAMES - {name.casefold()},
    ):
        yield


def source_snapshots() -> dict[str, tuple[str, ...]]:
    """Public inventory anchors for finite source lists; not runtime aliases."""
    return {"protected": tuple(PROTECTED_SOURCE), "any_depth": tuple(ANY_DEPTH_SOURCE)}
