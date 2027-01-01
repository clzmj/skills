"""Survey-level cuts for the Compose and file-write refusal entry points."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, ContextManager, Generator
from unittest.mock import patch

import ticket_guard


@contextmanager
def _disable_root_refusal() -> Generator[None, None, None]:
    with patch.object(ticket_guard, "root_refusal", lambda data, environment: None):
        yield


@contextmanager
def _disable_review_refusal() -> Generator[None, None, None]:
    with patch.object(ticket_guard, "review_refusal", lambda data, environment: None):
        yield


def append_turn7_checks(
    add: Callable[
        [str, str, str | tuple[str, ...], Callable[..., ContextManager[Any]]], None
    ],
    expression: Callable[..., None],
    checks: list[Any],
) -> None:
    """Register entry-point mutations with independent provider replay witnesses.

    Detailed leaf predicates remain in the PER-56 and confirm inventories. These
    two checks ensure the survey also traverses the real production entry points.
    """
    del expression, checks
    add(
        "write.root-refusal.entry-point",
        "ticket_guard.root_refusal enforces the ticketed write path",
        "turn7-git-state-denied",
        _disable_root_refusal,
    )
    add(
        "review.review-refusal.entry-point",
        "ticket_guard.review_refusal enforces Compose and review-output rules",
        "turn7-project-short-denied",
        _disable_review_refusal,
    )
