"""Where rex-run puts a run: a grid of panes per --group, or --beside a block.

A group's windows fill with columns first, then rows under them, left to right.
Windows are balanced after every split, and group windows after closes: equal
columns, equal panes in each (rex_balance). Stdlib only.
"""

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Generator
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import rex_balance
import rex_client as rex

RexJson = Callable[[list[str]], Any]
GRID_ENV = "REX_GRID"
CONFIG = Path(".config/agent-tooling/rex-layout.toml")
CONFIG_GRID_KEY = "grid"
GROUP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
WINDOW_PREFIX = "window:"
ATTEMPTS = 3
# Every launch: the focus stays put and a finished terminal stays readable.
PANE_FLAGS = ("--focus=false", "--keep-open", "--json")
SPLIT_PERCENT = 50  # Only until balance_window moves the borders.
# Records of --beside windows outside any group. --group cannot start with "~".
BESIDE_PREFIX = "~beside-"
FULL_HEIGHT = 0.999


class Direction(StrEnum):
    RIGHT = "right"
    BELOW = "below"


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
    carry: tuple[str, ...] = ()  # Then moved under the anchor, top to bottom.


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
    if len(columns) < grid.columns:
        # A pane alone in its column is full height: splitting it right is a column.
        for column in reversed(columns):
            if len(column) == 1:
                return Split(column[0], Direction.RIGHT)
        # Rex splits panes, not columns: split the last column's top pane right,
        # then move the rest back under it, so the new pane is a column of its own.
        top, *rest = columns[-1]
        return Split(top, Direction.RIGHT, tuple(rest))
    short = min(columns, key=len)  # The leftmost of the shortest.
    return Split(short[-1], Direction.BELOW) if len(short) < grid.rows else None


def beside_split(anchor: str, width: float, height: float, grid: Grid) -> Split:
    """Right of a full-height pane wide enough to halve, else below.

    A split right inside a column with rows would leave uneven panes.
    """
    narrow = width * grid.columns < 1.9  # 2 columns, less rounding.
    below = narrow or height < FULL_HEIGHT
    return Split(anchor, Direction.BELOW if below else Direction.RIGHT)


def _try_balance(session: str, window_id: str) -> bool:
    """A pane or window that just went, or a Rex error, only warns."""
    try:
        return rex_balance.balance_window(session, window_id)
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as error:
        print(f"rex-run: not balanced: {type(error).__name__}", file=sys.stderr)
        return False


def same_block(block: str, asked: str) -> bool:
    return block.removeprefix(rex.BLOCK_PREFIX) == asked.removeprefix(rex.BLOCK_PREFIX)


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
    """The --group a block is or was part of."""
    for path in sorted(groups_dir().glob("*.json")):
        if not path.stem.startswith(BESIDE_PREFIX) and any(
            same_block(member, block) for member in load_group(path.stem).members
        ):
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
    """After a close: balance the window if it is tracked. Raises on failure."""
    if not (name := group_windows().get(window_id)):
        return False
    with group_lock(name):
        moved = rex_balance.balance_window(session, window_id, rex_json)
    retire_beside(rex_json)  # The closed pane may have been its last run.
    return moved


def retire_beside(rex_json: RexJson | None = None) -> None:
    """Forget a --beside window outside any group once its runs' panes are gone.

    Otherwise every launch and reaper tick would undo sizes set by hand.
    """
    for path in sorted((rex.STATE / "groups").glob(f"{BESIDE_PREFIX}*.json")):
        # Looked at under the lock: a launch may be adding a pane right now.
        with group_lock(path.stem):
            group = load_group(path.stem)
            live = survey(rex_json)
            if not any(
                member in live[window.window_id].panes
                for window in group.windows
                if window.window_id in live
                for member in group.members
            ):
                path.unlink(missing_ok=True)


def rebalance(target: str | None = None) -> list[str]:
    """Balance one window, one group's windows, or all groups'. Returns those moved.

    Groups or windows that are gone are skipped. Raises only if Rex cannot be asked.
    """
    retire_beside()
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


def _session_ids(call: RexJson) -> list[str]:
    return [row["session_id"] for row in call(["ls", "--json"])["sessions"]]


def survey(rex_json: RexJson | None = None) -> dict[str, LiveWindow]:
    """Every window of every session: a tab can move to another session."""
    call = rex_json or rex.rex_json
    found = {}
    for session in _session_ids(call):
        try:
            view = call(["session", "inspect", session, "--json"])
        except RuntimeError:
            if session in _session_ids(call):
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
            for block, (width, height) in window.panes.items():
                if same_block(block, request.beside):
                    return window_id, beside_split(block, width, height, request.grid)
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
            if split.direction is Direction.RIGHT and (len(column) == 1 or split.carry):
                window.columns.insert(index + 1, [block])
            else:
                column.insert(column.index(split.anchor) + 1, block)
            return


def adopt(group: Group, window_id: str, split: Split, block: str) -> None:
    """record, first tracking the anchor's window if the group did not."""
    if all(window.window_id != window_id for window in group.windows):
        used = {window.number for window in group.windows}
        number = next(n for n in range(1, len(used) + 2) if n not in used)
        group.windows.append(Window(number, window_id, [[split.anchor]]))
    # A --group anchor joins the group. A loose record's members are only the runs
    # rex-run added, since it is kept while one of them is open.
    if not group.name.startswith(BESIDE_PREFIX) and split.anchor not in group.members:
        group.members.append(split.anchor)
    record(group, window_id, split, block)


def carry(session: str, split: Split) -> None:
    """Best effort: the run has its pane whether or not the column is rebuilt."""
    above = split.anchor
    try:
        for block in split.carry:
            subprocess.run(
                [*rex.rex_cli(), "move", "-s", session, block, Direction.BELOW, above],
                capture_output=True,
                check=True,
                timeout=10,
            )
            above = block
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"rex-run: pane not moved: {type(error).__name__}", file=sys.stderr)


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
    # --beside means the target's group; rex-run has refused a different --group.
    owner = group_of(request.beside) if request.beside else None
    name = owner or request.group
    loose = None  # The record for a --beside window outside any group.
    if name is None and request.beside:
        bare = request.beside.removeprefix(rex.BLOCK_PREFIX)
        loose = BESIDE_PREFIX + re.sub(r"[^A-Za-z0-9-]", "", bare)[:64]
    with group_lock(name or loose):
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
            carry(placed.session_id, split)
            if loose:
                group = load_group(loose)
                prune(group, live)
            if group:
                adopt(group, window_id, split, placed.block_id)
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
