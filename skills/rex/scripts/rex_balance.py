"""Even out a Rex window's panes, as cmd+shift+R does. Stdlib only."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import rex_client as rex

RESIZE_METHOD = "session.resize_pane"
TOLERANCE = 0.005  # A smaller change is not worth redrawing every client for.


class Direction(StrEnum):
    HORIZONTAL = "horizontal"  # Before is left of after.
    VERTICAL = "vertical"  # Before is above after.


@dataclass(frozen=True, slots=True)
class Resize:
    direction: Direction
    before: str  # A block on each side picks the border.
    after: str
    ratio: float


def _span(node: dict[str, Any], direction: Direction) -> int:
    """How many panes a subtree lines up along `direction`."""
    if not (split := node.get("split")):
        return 1
    sides = [_span(split[side], direction) for side in ("before", "after")]
    return sum(sides) if split["direction"] == direction else max(sides)


def _first_block(node: dict[str, Any]) -> str:
    while split := node.get("split"):
        node = split["before"]
    return node["block_id"]


def equalize(layout: dict[str, Any] | None) -> list[Resize]:
    """The border moves that give a layout tree even columns and rows."""
    if not layout or not (split := layout.get("split")):
        return []
    direction = Direction(split["direction"])
    before, after = split["before"], split["after"]
    first = _span(before, direction)
    ratio = first / (first + _span(after, direction))
    moves = []
    if abs(split["ratio"] - ratio) > TOLERANCE:
        moves = [Resize(direction, _first_block(before), _first_block(after), ratio)]
    return moves + equalize(before) + equalize(after)


def balance(
    session: str,
    window: str,
    rex_json: Callable[[list[str]], Any] = rex.rex_json,
) -> None:
    """Even out the window's tiled panes; nothing to do once the window is gone.

    Raises what rex_json raises.
    """
    for found in rex_json(["session", "inspect", session, "--json"])["windows"]:
        if found["window_id"] != window or not found["layers"]:
            continue
        # The first layer is the tiled one; floating panes keep their size.
        for move in equalize(found["layers"][0].get("layout")):
            arguments = {
                "direction": move.direction,
                "before_block_id": move.before,
                "after_block_id": move.after,
                "ratio": move.ratio,
            }
            call = ["api", "call", "-s", session, RESIZE_METHOD, json.dumps(arguments)]
            rex_json(call)
