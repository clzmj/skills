"""Where rex-run puts a run: a grid of panes per --group, or --beside a block.

A group's windows fill with columns first, then rows under them, left to right.
Windows are balanced after every split, and group windows after closes: equal
columns, equal panes in each. Rex's "Balance Splits" (pane.balance) runs inside a
connected app, so the borders are set with session.resize_pane instead.
Stdlib only.
"""

import contextlib
import fcntl
import json
import os
import re
import sys
import tomllib
from collections.abc import Callable, Generator
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import rex_client as rex

RexJson = Callable[[list[str]], Any]
GRID_ENV = "REX_GRID"
CONFIG = Path(".config/agent-tooling/rex-layout.toml")
CONFIG_GRID_KEY = "grid"
GROUP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
BLOCK_PREFIX = "block:"
WINDOW_PREFIX = "window:"
ATTEMPTS = 3
# Every launch: the focus stays put and a finished terminal stays readable.
PANE_FLAGS = ("--focus=false", "--keep-open", "--json")
SPLIT_PERCENT = 50  # Only until even_out moves the borders.


class Direction(StrEnum):
    RIGHT = "right"
    BELOW = "below"


class Axis(StrEnum):
    """Rex's split directions: side by side, or one above the other."""

    HORIZONTAL = "horizontal"
    VERTICAL = "vertical"


@dataclass(frozen=True, slots=True)
class Grid:
    columns: int
    rows: int

    @classmethod
    def parse(cls, text: str) -> "Grid":
        found = re.fullmatch(r"([1-9]\d?)x([1-9]\d?)", str(text).strip().lower())
        if not found:
            raise ValueError(f"grid must be CxR, such as 6x3: {text!r}")
        return cls(int(found[1]), int(found[2]))


DEFAULT_GRID = Grid(6, 3)


@dataclass(frozen=True, slots=True)
class Split:
    anchor: str
    direction: Direction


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


@dataclass(slots=True)
class Window:
    number: int
    window_id: str
    columns: list[list[str]]  # Block ids, left to right, then top to bottom.


@dataclass(slots=True)
class Group:
    name: str
    windows: list[Window] = field(default_factory=list)
    members: list[str] = field(default_factory=list)  # Closed blocks too.


@dataclass(frozen=True, slots=True)
class LiveWindow:
    session_id: str
    panes: dict[str, tuple[float, float]]  # block id -> width and height, 0..1.


@dataclass(frozen=True, slots=True)
class Request:
    session: str  # Empty: the main session, looked up only for a new window.
    label: str
    cwd: str
    command: list[str]
    group: str | None
    beside: str | None
    grid: Grid


@dataclass(frozen=True, slots=True)
class Placed:
    session_id: str
    window_id: str
    block_id: str


def resolve_grid(flag: str | None) -> Grid:
    """--grid, then REX_GRID, then the config file, then 6x3."""
    if flag is not None:
        return Grid.parse(flag)
    if value := os.environ.get(GRID_ENV):
        return Grid.parse(value)
    try:
        with (Path.home() / CONFIG).open("rb") as stream:
            value = tomllib.load(stream).get(CONFIG_GRID_KEY)
    except FileNotFoundError:
        return DEFAULT_GRID
    return DEFAULT_GRID if value is None else Grid.parse(value)


def grid_split(columns: list[list[str]], grid: Grid) -> Split | None:
    """The next pane of a window: a new column, else a row. None when full."""
    # Splitting right is a full-height column only while no column has rows.
    if len(columns) < grid.columns and all(len(column) == 1 for column in columns):
        return Split(columns[-1][0], Direction.RIGHT)
    short = min(columns, key=len)  # The leftmost of the shortest.
    if len(short) >= grid.rows:
        return None
    return Split(short[-1], Direction.BELOW)


def beside_split(anchor: str, width: float, grid: Grid) -> Split:
    """Right, unless the halves would be narrower than a grid column."""
    narrow = width * grid.columns < 1.9  # 2 columns, less rounding.
    return Split(anchor, Direction.BELOW if narrow else Direction.RIGHT)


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
        if abs(ratio - split["ratio"]) > 0.001:
            found.append(Border(axis, before.last, after.first, ratio))
        return Span(
            before.columns + after.columns
            if side_by_side
            else max(before.columns, after.columns),
            max(before.rows, after.rows) if side_by_side else before.rows + after.rows,
            before.first,
            after.last,
        )

    span(tree)
    return found


def balance_window(
    session: str, window_id: str, rex_json: RexJson | None = None
) -> bool:
    """Make the columns equal, and the panes of each column. Whether any moved.

    Focus does not move, and a balanced window gets no call at all.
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
                    "direction": border.axis.value,
                    "before_block_id": border.before,
                    "after_block_id": border.after,
                    "ratio": border.ratio,
                }
                call(
                    ["api", "call", "-s", session, "session.resize_pane"]
                    + [json.dumps(move)]
                )
                moved = True
    return moved


def _try_balance(session: str, window_id: str, rex_json: RexJson | None = None) -> bool:
    """A pane or window that just went, or a Rex error, only warns."""
    try:
        return balance_window(session, window_id, rex_json)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"rex-run: not balanced: {type(error).__name__}", file=sys.stderr)
        return False


def same_block(block: str, asked: str) -> bool:
    return block.removeprefix(BLOCK_PREFIX) == asked.removeprefix(BLOCK_PREFIX)


def groups_dir() -> Path:
    path = rex.state_dir() / "groups"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def load_group(name: str) -> Group:
    """An unreadable record is an empty group: the run must still start."""
    path = groups_dir() / f"{name}.json"
    try:
        data = json.loads(path.read_text())
        return Group(
            name,
            [
                Window(
                    int(window["number"]),
                    str(window["window_id"]),
                    [[str(block) for block in column] for column in window["columns"]],
                )
                for window in data["windows"]
            ],
            [str(block) for block in data["members"]],
        )
    except FileNotFoundError:
        return Group(name)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"rex-run: group record reset: {type(error).__name__}", file=sys.stderr)
        return Group(name)


def group_of(block: str) -> str | None:
    for path in sorted(groups_dir().glob("*.json")):
        if any(same_block(member, block) for member in load_group(path.stem).members):
            return path.stem
    return None


@contextlib.contextmanager
def group_lock(name: str | None) -> Generator[None]:
    """One launch at a time in a group, from looking at its panes to saving them."""
    if name is None:
        yield
        return
    descriptor = os.open(groups_dir() / f"{name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def group_windows(name: str | None = None) -> dict[str, str]:
    """window id -> group, for one group or all of them. No Rex calls."""
    names = (
        [name]
        if name
        else [path.stem for path in sorted((rex.STATE / "groups").glob("*.json"))]
    )
    return {w.window_id: each for each in names for w in load_group(each).windows}


def balance_group_window(
    session: str, window_id: str, rex_json: RexJson | None = None
) -> bool:
    """After a close: balance the window if it is a group's."""
    if not (name := group_windows().get(window_id)):
        return False
    with group_lock(name):
        return _try_balance(session, window_id, rex_json)


def rebalance(target: str | None = None) -> list[str]:
    """Balance one window, one group's windows, or all groups'. Returns those moved.

    Groups or windows that are gone are skipped. Raises only if Rex cannot be asked.
    """
    if target and target.startswith(WINDOW_PREFIX):
        wanted: dict[str, str | None] = {target: group_windows().get(target)}
    else:
        wanted = dict(group_windows(target))
    if not wanted:
        return []
    live = survey()
    moved = []
    for window_id, name in wanted.items():
        if window_id in live:
            with group_lock(name):
                if _try_balance(live[window_id].session_id, window_id):
                    moved.append(window_id)
    return moved


def _panes(window: dict[str, Any]) -> dict[str, tuple[float, float]]:
    sizes: dict[str, tuple[float, float]] = {}

    def walk(node: object) -> None:
        if isinstance(node, list):
            for child in node:
                walk(child)
        elif isinstance(node, dict):
            if "block_id" in node and "rect" in node:
                sizes[node["block_id"]] = (node["rect"][2], node["rect"][3])
            for child in node.values():
                walk(child)

    layers = window.get("layers") or []
    walk([layer.get("layout") for layer in layers])
    return {
        block["block_id"]: sizes.get(block["block_id"], (1.0, 1.0))
        for layer in layers
        for block in layer.get("blocks") or []
    }


def _session_ids() -> list[str]:
    return [row["session_id"] for row in rex.rex_json(["ls", "--json"])["sessions"]]


def survey() -> dict[str, LiveWindow]:
    """Every window of every session: a tab can move to another session."""
    found = {}
    for session in _session_ids():
        try:
            view = rex.rex_json(["session", "inspect", session, "--json"])
        except RuntimeError:
            if session in _session_ids():
                raise
            continue  # It ended just now.
        for window in view.get("windows") or []:
            found[window["window_id"]] = LiveWindow(session, _panes(window))
    return found


def prune(group: Group, live: dict[str, LiveWindow]) -> None:
    for window in group.windows:
        panes = live[window.window_id].panes if window.window_id in live else {}
        window.columns = [
            kept
            for column in window.columns
            if (kept := [block for block in column if block in panes])
        ]
    group.windows = [window for window in group.windows if window.columns]


def choose(
    group: Group | None, live: dict[str, LiveWindow], request: Request
) -> tuple[str, Split] | None:
    """The window and split for the run; None for a new window."""
    if request.beside:
        for window_id, window in live.items():
            for block, (width, _) in window.panes.items():
                if same_block(block, request.beside):
                    return window_id, beside_split(block, width, request.grid)
        print(f"rex-run: no live block {request.beside}", file=sys.stderr)
    if group:
        for window in sorted(group.windows, key=lambda each: each.number):
            panes = live[window.window_id].panes
            # Panes the record does not know about take up room too.
            if len(panes) < request.grid.columns * request.grid.rows:
                if split := grid_split(window.columns, request.grid):
                    return window.window_id, split
    return None


def record(group: Group, window_id: str, split: Split, block: str) -> None:
    group.members.append(block)
    for window in group.windows:
        if window.window_id != window_id:
            continue
        for index, column in enumerate(window.columns):
            if split.anchor not in column:
                continue
            if split.direction is Direction.RIGHT and len(column) == 1:
                window.columns.insert(index + 1, [block])
            else:
                column.insert(column.index(split.anchor) + 1, block)
            return


def new_window(session: str, title: str, cwd: str, command: list[str]) -> Placed:
    """A window whose first pane is the run, so it holds no default shell."""
    session = session or rex.main_session()
    created = rex.rex_json(
        ["window", "new", "-s", session, title, "-c", cwd]
        + [*PANE_FLAGS, "--", *command]
    )
    return Placed(session, created["window_id"], created["block_ids"][0])


def _new_window(group: Group | None, request: Request) -> Placed:
    title, number = request.label, 1
    if group:
        used = {window.number for window in group.windows}
        number = next(n for n in range(1, len(used) + 2) if n not in used)
        title = group.name if number == 1 else f"{group.name} ({number})"
    placed = new_window(request.session, title, request.cwd, request.command)
    if group:
        group.windows.append(Window(number, placed.window_id, [[placed.block_id]]))
        group.members.append(placed.block_id)
    return placed


def _split(session: str, window_id: str, split: Split, request: Request) -> Placed:
    created = rex.rex_json(
        ["split", "-s", session, "-b", split.anchor, "--split", split.direction.value]
        + ["--ratio", str(SPLIT_PERCENT), "--label", request.label, "-c", request.cwd]
        + [*PANE_FLAGS, "--", *request.command]
    )
    return Placed(session, window_id, created["block_ids"][0])


def place(request: Request) -> Placed:
    split_made = False
    name = request.group
    if name is None and request.beside:
        name = group_of(request.beside)
    with group_lock(name):
        group = load_group(name) if name else None
        for attempt in range(1, ATTEMPTS + 1):
            live = survey()
            if group:
                prune(group, live)
            chosen = choose(group, live, request)
            if chosen is None:
                placed = _new_window(group, request)
                break
            window_id, split = chosen
            try:
                placed = _split(live[window_id].session_id, window_id, split, request)
            except RuntimeError:
                # Only a pane that closed under us is worth another try.
                if attempt == ATTEMPTS or any(
                    split.anchor in window.panes for window in survey().values()
                ):
                    raise
                continue
            split_made = True
            if group:
                record(group, window_id, split, placed.block_id)
            break
        if split_made:
            _try_balance(placed.session_id, placed.window_id)
        if group:
            try:
                rex.atomic_json(groups_dir() / f"{group.name}.json", asdict(group))
            except OSError as error:  # The pane is open; the launch succeeded.
                print(
                    f"rex-run: group not saved: {type(error).__name__}", file=sys.stderr
                )
    return placed
