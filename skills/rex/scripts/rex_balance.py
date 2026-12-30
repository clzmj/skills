"""Even out a Rex window's panes, as cmd+shift+R does. Stdlib only.

Rex's own "Balance Splits" (pane.balance) runs inside a connected app, so the
borders are set with session.resize_pane instead.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import rex_client as rex

RESIZE_METHOD = "session.resize_pane"
TOLERANCE = 0.001  # A smaller difference is not worth a redraw.


class Axis(StrEnum):
    """Rex's split directions: side by side, or one above the other."""

    HORIZONTAL = "horizontal"
    VERTICAL = "vertical"


@dataclass(frozen=True, slots=True)
class Border:
    """A split that is off: the panes that name it, and where it belongs."""

    axis: Axis
    before: str
    after: str
    ratio: float  # The share of the left or top side.


@dataclass(frozen=True, slots=True)
class Span:
    """A subtree: how many columns and rows it takes, and its end panes."""

    columns: int
    rows: int
    first: str
    last: str


def uneven_borders(tree: dict[str, Any]) -> list[Border]:
    """The borders of a session.view layout tree that give unequal panes."""
    found: list[Border] = []

    def span(node: dict[str, Any]) -> Span:
        split = node.get("split")
        if not split:
            return Span(1, 1, node["block_id"], node["block_id"])
        axis = Axis(split["direction"])
        before, after = span(split["before"]), span(split["after"])
        side_by_side = axis is Axis.HORIZONTAL
        first = before.columns if side_by_side else before.rows
        second = after.columns if side_by_side else after.rows
        ratio = first / (first + second)
        if abs(ratio - split["ratio"]) > TOLERANCE:
            found.append(Border(axis, before.last, after.first, ratio))
        columns = (before.columns, after.columns)
        rows = (before.rows, after.rows)
        return Span(
            sum(columns) if side_by_side else max(columns),
            max(rows) if side_by_side else sum(rows),
            before.first,
            after.last,
        )

    span(tree)
    return found


def balance_window(
    session: str,
    window_id: str,
    rex_json: Callable[[list[str]], Any] | None = None,
) -> bool:
    """Even out the window's panes; whether any border moved.

    Nothing to do once the window is gone. Raises what rex_json raises.
    """
    call = rex_json or rex.rex_json
    moved = False
    for window in call(["session", "inspect", session, "--json"])["windows"]:
        if window["window_id"] != window_id:
            continue
        for layer in window["layers"]:
            if not layer.get("layout"):
                continue
            for border in uneven_borders(layer["layout"]):
                move = {
                    "direction": border.axis,
                    "before_block_id": border.before,
                    "after_block_id": border.after,
                    "ratio": border.ratio,
                }
                call(["api", "call", "-s", session, RESIZE_METHOD, json.dumps(move)])
                moved = True
    return moved
