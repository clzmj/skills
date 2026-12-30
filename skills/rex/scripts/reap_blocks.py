#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Close the Rex blocks of finished rex-run runs, and sessions that empties.

Without a run record only an idle default zsh shell in the home folder, a long
exited pane, a window with no block or a session with no window and no block is
closed. Every doubt keeps. Meant for a timer; safe to
run by hand. --dry-run changes nothing.
"""

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import grokbot_callback as callback
import rex_autoclose
import rex_balance
import rex_client as rex
import rex_run
from run_records import RunKind, RunRecord, load_records, record_path, save_record

__all__ = ["RunKind", "RunRecord", "save_record"]

IDLE_SECONDS = 30 * 60  # For runs that no ticket or PR can finish.
DONE_IDLE_SECONDS = 10 * 60  # A ticket run's last reply may still be being read.
ORPHAN_IDLE_SECONDS = 60 * 60  # No input or output on an unrecorded shell.
EXITED_IDLE_SECONDS = 30 * 60  # Since the reaper first saw the pane exited.
TERMINAL_FLAVOR_PREFIX = "com.superlogical.terminal."
SHELL_FLAVOR = TERMINAL_FLAVOR_PREFIX + "shell"
# Where Rex starts reading: the screen as it is now, none of the scrollback.
LIVE_SCREEN = {"tag": "active", "x": 0, "y": 0}
SHELL_LABEL = "shell"  # Rex's default: a renamed block is somebody's.
ZSH_NAMES = frozenset({"zsh", "-zsh"})  # Process names of a zsh.
LOGIN_ZSH = ("login", "/bin/zsh")  # A process name and the executable behind it.
MAC_LOGIN = ("login", "/usr/bin/login")  # What a Mac tab starts, to run the shell.
MAC_SHELL = ("zsh", "-zsh")  # The name and argv0 of that login shell.
# A whole line that is only a prompt: anything typed after it, a continuation
# prompt or an unknown theme does not match, and keeps the shell.
BARE_PROMPT = re.compile(r"[▲❯]|(?:(?:[\w.-]+@[\w.-]+ ~ |[\w.-]+)?%)")
LINEAR_API = "https://api.linear.app/graphql"
LINEAR_KEY_ENV = "LINEAR_API_KEY"
LINEAR_CLOSED = ("completed", "canceled")  # Workflow state types.
SIGHTINGS_FILE = "reaper-sightings.json"
DEFAULT_BRANCHES = frozenset({"", "HEAD", "main", "master"})


class ScreenFormat(StrEnum):
    TEXT = "text"
    VT = "vt"  # With colors: tells a suggestion from typed text.


class PaneState(StrEnum):
    IDLE = "idle"  # An empty Claude Code input box and nothing running.
    EXITED = "exited"
    BUSY = "busy"
    UNSENT = "unsent_text"
    UNREADABLE = "unreadable"  # A dialog, a permission prompt, anything unknown.


class WorkState(StrEnum):
    DONE = "done"
    NOT_DONE = "not_done"
    UNKNOWN = "unknown"  # A lookup failed.


class ChangeState(StrEnum):
    """PR and MR states of gh and glab, lowercased."""

    OPEN = "open"
    OPENED = "opened"  # glab's word for open.
    LOCKED = "locked"  # An MR being merged.
    MERGED = "merged"
    CLOSED = "closed"


FINISHED_CHANGES = (ChangeState.MERGED, ChangeState.CLOSED)


class Reason(StrEnum):
    WORK_DONE = "work_done"  # Ticket closed, or PR/MR merged or closed.
    IDLE = "idle"  # Review or unticketed run, long idle.
    NOT_FINISHED = "not_finished"
    FOCUSED = "focused"
    HOME_WINDOW = "home_window"
    CALLER_WINDOW = "caller_window"
    QUESTION = "question"
    BUSY = "busy"
    UNSENT = "unsent_text"
    UNREADABLE = "unreadable"
    WORK_OPEN = "work_open"
    LOOKUP_FAILED = "lookup_failed"
    TOO_RECENT = "too_recent"
    ORPHAN = "orphan_shell"
    EMPTY_WINDOW = "empty_window"
    EMPTY_SESSION = "empty_session"
    EXITED = "exited_pane"
    NOT_DEFAULT_SHELL = "not_default_shell"
    FOREGROUND_JOB = "foreground_job"
    NOT_HOME = "not_home"
    BACKGROUND_JOBS = "background_jobs"


@dataclass(frozen=True, slots=True)
class Facts:
    record: RunRecord
    finished: bool  # Every session on the block completed or ended.
    question: bool  # A QUESTION.md waits for an answer.
    pane: PaneState
    work: WorkState
    idle_seconds: float | None


@dataclass(frozen=True, slots=True)
class Verdict:
    close: bool
    reason: Reason


@dataclass(frozen=True, slots=True)
class Block:
    """A row of `rex block ls`."""

    block_id: str
    window_id: str | None  # None when it is in no window.
    flavor: str
    label: str
    host_id: str  # The machine and account it runs as; empty when Rex does not say.


@dataclass(frozen=True, slots=True)
class Window:
    """A row of `rex window ls`."""

    window_id: str
    blank: bool  # No layer holds a block.


@dataclass(frozen=True, slots=True)
class Shown:
    """A window in the reply of `rex session inspect`."""

    label: str
    focused_block: str | None  # None when Rex does not say.


@dataclass(frozen=True, slots=True)
class View:
    """The reply of `rex session inspect`."""

    active_window: str | None  # None when Rex does not say.
    windows: dict[str, Shown]


@dataclass(frozen=True, slots=True)
class Client:
    """A row of `rex client ls`."""

    sessions: frozenset[str]  # Those attached to; Rex leaves the field out if none.


@dataclass(frozen=True, slots=True)
class Running:
    """One process of a terminal; what Rex cannot read stays empty."""

    pid: int
    name: str
    path: str
    invoked_path: str
    argv0: str
    cwd: str

    @classmethod
    def parse(cls, found: dict[str, Any] | None) -> "Running | None":
        if not found:
            return None
        text = ("name", "path", "invoked_path", "argv0", "cwd")
        return cls(found.get("pid", 0), *(found.get(key) or "" for key in text))


@dataclass(frozen=True, slots=True)
class Process:
    """A terminal's reply to its `process` method."""

    ended: bool  # Its program exited: last_exit is null while one runs.
    child: Running | None
    foreground: Running | None
    home: str
    ancestors: tuple[int, ...]  # From foreground's parent up to child; else empty.

    @classmethod
    def parse(cls, reply: dict[str, Any]) -> "Process":
        return cls(
            bool(reply.get("last_exit")),
            Running.parse(reply.get("child")),
            Running.parse(reply.get("foreground")),
            reply.get("home") or "",
            tuple(found.get("pid", 0) for found in reply.get("ancestors") or ()),
        )

    @property
    def exited(self) -> bool:
        return self.ended and not (self.child or self.foreground)


def decide(facts: Facts) -> Verdict:
    def keep(reason: Reason) -> Verdict:
        return Verdict(False, reason)

    if facts.question:
        return keep(Reason.QUESTION)
    if not facts.finished:
        return keep(Reason.NOT_FINISHED)
    match facts.pane:
        case PaneState.BUSY:
            return keep(Reason.BUSY)
        case PaneState.UNSENT:
            return keep(Reason.UNSENT)
        case PaneState.UNREADABLE:
            return keep(Reason.UNREADABLE)
    ticket = facts.record.kind == RunKind.TICKET
    quiet = DONE_IDLE_SECONDS if ticket else IDLE_SECONDS
    recent = facts.idle_seconds is None or facts.idle_seconds < quiet
    if not ticket:
        return keep(Reason.TOO_RECENT) if recent else Verdict(True, Reason.IDLE)
    match facts.work:
        case WorkState.DONE:
            return (
                keep(Reason.TOO_RECENT) if recent else Verdict(True, Reason.WORK_DONE)
            )
        case WorkState.UNKNOWN:
            return keep(Reason.LOOKUP_FAILED)
    return keep(Reason.WORK_OPEN)


def shell_process(process: Process) -> Reason:
    """ORPHAN when the terminal's default zsh itself holds it, at home."""
    child, foreground = process.child, process.foreground
    if process.ended or not child or not foreground:
        return Reason.UNREADABLE
    if (child.name, child.path) == MAC_LOGIN:  # The zsh is login's child.
        if len(process.ancestors) > 1:
            return Reason.FOREGROUND_JOB
        shell = (foreground.name, foreground.argv0)
        if process.ancestors != (child.pid,) or shell != MAC_SHELL:
            return Reason.NOT_DEFAULT_SHELL
    # Some report a zsh under the name of login: its executable tells.
    elif child.name not in ZSH_NAMES and (child.name, child.path) != LOGIN_ZSH:
        return Reason.NOT_DEFAULT_SHELL
    elif foreground.pid != child.pid:
        return Reason.FOREGROUND_JOB
    if not process.home or foreground.cwd != process.home:
        return Reason.NOT_HOME
    return Reason.ORPHAN


def decide_shell(jobs: bool | None, text: str, idle_seconds: float | None) -> Verdict:
    """For an idle default shell; jobs is None when the processes could not be read."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if jobs is None:
        return Verdict(False, Reason.UNREADABLE)
    if jobs:
        return Verdict(False, Reason.BACKGROUND_JOBS)
    if not lines or not BARE_PROMPT.fullmatch(lines[-1]):
        return Verdict(False, Reason.UNSENT)
    if idle_seconds is None or idle_seconds < ORPHAN_IDLE_SECONDS:
        return Verdict(False, Reason.TOO_RECENT)
    return Verdict(True, Reason.ORPHAN)


# --- The pane ----------------------------------------------------------------

VT = re.compile(
    r"\x1b\[([0-9;:?]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.|(.)", re.S
)
BUSY_FOOTER = re.compile(
    r"esc to interrupt|to manage|…"  # "…": a cut footer may hide a count.
    r"|\b\d+ +(?:local +|background +)?(?:shell|agent|task|monitor|workflow)"
    r"|· *\d+ +[^\W\d]"  # A count of anything else: labels change.
)
RULE = "─" * 6
MODE_LINE = ("⏵⏵", "⏸")  # How Claude Code's permission mode line starts.


def gray(codes: list[int]) -> bool:
    """Whether a 38;... foreground is the mid gray of Claude Code's suggestions."""
    match codes:
        case [5, index, *_]:
            return index == 8 or 236 <= index <= 250
        case [2, red, green, blue, *_]:
            return red == green == blue and 60 <= red <= 180
    return False


def screen_lines(screen: str) -> list[list[tuple[str, bool]]]:
    """A VT capture as lines of (character, is faint or gray)."""
    lines: list[list[tuple[str, bool]]] = [[]]
    faint = grayed = False
    for found in VT.finditer(screen):
        parameters, command, character = found.groups()
        if character == "\n":
            lines.append([])
        elif character and character != "\r":
            lines[-1].append((character, faint or grayed))
        elif command == "C":
            lines[-1] += [(" ", False)] * int(parameters or 1)
        elif command == "m":
            codes = [c for c in parameters.split(";") if c != "?"]
            while codes:
                # A colon joins a code to its own arguments, as in "4:2".
                head, *joined = codes.pop(0).split(":")
                code = int(head or 0)
                if joined:
                    if code == 38:
                        grayed = gray([int(c) for c in joined if c])
                elif code == 0:
                    faint = grayed = False
                elif code == 2:
                    faint = True
                elif code == 22:
                    faint = False
                elif code in (38, 48, 58):  # Foreground, background, underline.
                    size = 4 if codes[:1] == ["2"] else 2
                    if code == 38:
                        grayed = gray([int(c or 0) for c in codes[:size]])
                    del codes[:size]
                elif code == 90:
                    grayed = True
                elif 30 <= code <= 39 or 91 <= code <= 97:
                    grayed = False
    return lines


def input_state(screen: str) -> PaneState:
    """Recognise the idle input box positively: two rules, "❯", the footer."""
    lines = screen_lines(screen)
    text = ["".join(c for c, _ in line).strip() for line in lines]
    rules = [
        i for i, line in enumerate(text) if line.startswith(RULE) and line[-1] == "─"
    ]
    if len(rules) < 2:
        return PaneState.UNREADABLE
    top, bottom = rules[-2:]
    box = lines[top + 1 : bottom]
    footer = [line for line in text[bottom + 1 :] if line]
    if not box or not text[top + 1].startswith("❯") or not footer:
        return PaneState.UNREADABLE
    # A custom status line sits above the mode line. It is free text (and may be
    # cut short with "…"), so only the mode line is searched for running work.
    if len(footer) == 2 and footer[1].startswith(MODE_LINE):
        footer = footer[1:]
    if BUSY_FOOTER.search("\n".join(footer)):
        return PaneState.BUSY
    if len(footer) > 1:
        return PaneState.UNREADABLE
    prompt = next(i for i, (c, _) in enumerate(box[0]) if c == "❯")
    typed = [*box[0][prompt + 1 :], *(cell for line in box[1:] for cell in line)]
    if any(not ghost and not c.isspace() for c, ghost in typed):
        return PaneState.UNSENT
    return PaneState.IDLE


def pane_state(process: Process, screen: str) -> PaneState:
    if process.exited:
        return PaneState.EXITED
    front = process.foreground
    names = (front.invoked_path, front.argv0) if front else ()
    if "claude" not in (Path(name).name for name in names):
        return PaneState.UNREADABLE
    return input_state(screen)


def capture(session: str, block: str) -> str:
    """The screen and scrollback."""
    where = ["-s", session, "-b", block]
    return subprocess.run(
        [*rex.rex_cli(), "block", "capture", *where, "--trim"],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    ).stdout


def live_screen(session: str, block: str, form: ScreenFormat) -> str:
    """All a prompt or footer needs: scrollback can be tens of megabytes."""
    request = {"format": form, "trim": True, "area": {"from": LIVE_SCREEN}}
    call = ["block", "call", "-s", session, "-b", block, "format", json.dumps(request)]
    return rex.rex_json(call)["content"]


def read_process(session: str, block: str) -> Process:
    call = ["block", "call", "-s", session, "-b", block, "process"]
    return Process.parse(rex.rex_json(call))


def read_pane(session: str, block: str) -> PaneState:
    process = read_process(session, block)
    return pane_state(process, live_screen(session, block, ScreenFormat.VT))


@dataclass(frozen=True, slots=True)
class Terminal:
    jobs: bool  # Anything but the shell itself uses it.
    idle_seconds: float  # Since it was read or written.


def terminal(pid: int, starter: int | None = None) -> Terminal | None:
    """What the process table and the device tell of the process's terminal.

    `starter` is what runs the shell there, login on a Mac: not one of its jobs.
    """
    table = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,tty="],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    rows = [line.split() for line in table.stdout.splitlines()]
    rows = [(int(row[0]), int(row[1]), row[2]) for row in rows if len(row) == 3]
    tty = next((tty for found, _, tty in rows if found == pid), "?")
    if tty.startswith("?"):
        return None
    # Children are its jobs, stopped ones too; the terminal catches disowned ones.
    jobs = any(
        parent == pid or (other == tty and found not in (pid, starter))
        for found, parent, other in rows
    )
    status = (Path("/dev") / tty).stat()  # Read and written: typed and printed.
    return Terminal(jobs, time.time() - max(status.st_atime, status.st_mtime))


def list_blocks(session: str) -> list[Block]:
    """Every block of a session, those in no window included."""
    listed = rex.rex_json(["block", "ls", "-s", session, "--json"])
    return [
        Block(
            row["block_id"],
            row.get("window_id"),
            row.get("flavor", ""),
            row.get("label", ""),
            row.get("host_id", ""),
        )
        for row in listed["blocks"]
    ]


def find_block(blocks: list[Block], block: str) -> Block | None:
    return next((found for found in blocks if found.block_id == block), None)


def local_block(session: str, block: str) -> Block | None:
    """The block if it is on this host: ps and /dev see no other."""
    found = find_block(list_blocks(session), block)
    if not found or not found.host_id:
        return None
    here = rex.rex_json(["api", "call", "server.status"]).get("host_id")
    return found if found.host_id == here else None


def terminal_of(session: str, block: str, process: Process) -> Terminal | None:
    """The block's terminal, when it is on this host and can be seen."""
    child = process.child
    if not child or not child.pid or not local_block(session, block):
        return None
    return terminal(child.pid)


def terminal_idle(session: str, block: str) -> float | None:
    """Seconds since the block's terminal was read or written, when it can be told."""
    found = terminal_of(session, block, read_process(session, block))
    return found.idle_seconds if found else None


def observe_unrecorded(session: str, block: str, sightings: "Sightings") -> Verdict:
    if record_path(block).exists():  # A run registered since the blocks were listed.
        return Verdict(False, Reason.NOT_FINISHED)
    listed = find_block(list_blocks(session), block)
    terminal_block = listed and listed.flavor.startswith(TERMINAL_FLAVOR_PREFIX)
    if terminal_block and read_process(session, block).exited:
        # Keyed by the screen too: a program run and ended again waits anew.
        screen = live_screen(session, block, ScreenFormat.TEXT)
        age = sightings.age(f"{block} {hashlib.sha256(screen.encode()).hexdigest()}")
        if age is None or age < EXITED_IDLE_SECONDS:
            return Verdict(False, Reason.TOO_RECENT)
        return Verdict(True, Reason.EXITED)
    return observe_shell(session, block)


def observe_shell(session: str, block: str) -> Verdict:
    found = local_block(session, block)
    # A custom label or flavor is not a default shell.
    if not (found and found.flavor == SHELL_FLAVOR and found.label == SHELL_LABEL):
        return Verdict(False, Reason.NOT_DEFAULT_SHELL)
    process = read_process(session, block)
    if (reason := shell_process(process)) != Reason.ORPHAN:
        return Verdict(False, reason)
    assert process.child and process.foreground  # An ORPHAN shell_process has both.
    # The shell is in the foreground; the terminal's child may be what runs it.
    found = terminal(process.foreground.pid, process.child.pid)
    if not found:
        return Verdict(False, Reason.UNREADABLE)
    text = live_screen(session, block, ScreenFormat.TEXT)
    return decide_shell(found.jobs, text, found.idle_seconds)


# --- Lookups ------------------------------------------------------------------

# Host characters only: ssh config can hand the host to a shell ("Match exec %h").
SSH_ORIGIN = re.compile(
    r"(?:ssh://(?:[^@/]+@)?|[^@/:]+@)([A-Za-z0-9_][\w.-]*)(?=[:/]|$)"
)


def origin_host(origin: str) -> str:
    """The origin URL, or for SSH the real host behind a ~/.ssh/config alias."""
    if not (found := SSH_ORIGIN.match(origin)):
        return origin
    # -G prints the resolved configuration and does not connect.
    result = subprocess.run(
        ["ssh", "-G", found[1]],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    settings = dict(line.partition(" ")[::2] for line in result.stdout.splitlines())
    return settings["hostname"]


def linear_state(ticket: str) -> WorkState | None:
    """None when this host has no Linear key."""
    key = os.environ.get(LINEAR_KEY_ENV)
    if not key:
        return None
    query = "query($id: String!) { issue(id: $id) { state { type } } }"
    request = urllib.request.Request(
        LINEAR_API,
        data=json.dumps({"query": query, "variables": {"id": ticket}}).encode(),
        headers={"Content-Type": "application/json", "Authorization": key},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            kind = json.load(response)["data"]["issue"]["state"]["type"]
    except (OSError, ValueError, KeyError, TypeError):
        return WorkState.UNKNOWN
    return WorkState.DONE if kind in LINEAR_CLOSED else WorkState.NOT_DONE


def finished_at(row: dict[str, Any], keys: tuple[str, ...]) -> float:
    """When the PR/MR was merged or closed. Raises when it cannot be told."""
    stamp = next((row[key] for key in keys if row.get(key)), "")
    return datetime.fromisoformat(stamp).timestamp()


def pr_state(record: RunRecord) -> WorkState | None:
    """The PR/MR of the launch branch at its current head; None when there is none to ask."""
    worktree = Path(record.worktree)
    if record.branch in DEFAULT_BRANCHES or not worktree.is_dir():
        return None
    try:
        branch, head, origin = (
            rex_run.git(worktree, *arguments).decode().strip()
            for arguments in (
                ("rev-parse", "--abbrev-ref", "HEAD"),
                ("rev-parse", "HEAD"),
                ("remote", "get-url", "origin"),
            )
        )
        if branch != record.branch:
            return None
        host = origin_host(origin)
        if "github.com" in host:
            command = ["gh", "pr", "list", "--head", branch, "--state", "all"]
            command += ["--json", "state,headRefOid,closedAt"]
            head_key, time_keys = "headRefOid", ("closedAt",)
        elif "gitlab.com" in host:
            command = ["glab", "mr", "list", "--all", "--source-branch", branch]
            command += ["-F", "json"]
            head_key, time_keys = "sha", ("merged_at", "closed_at")
        else:
            return None
        result = subprocess.run(
            command,
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            stdin=subprocess.DEVNULL,
        )
        rows = json.loads(result.stdout)
        states = [(ChangeState(row["state"].lower()), row) for row in rows]
        if any(state not in FINISHED_CHANGES for state, _ in states):
            return WorkState.NOT_DONE
        # One finished before the launch is an earlier run's work.
        done = any(
            row[head_key] == head and finished_at(row, time_keys) >= record.launched_at
            for _, row in states
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
    ):
        return WorkState.UNKNOWN
    return WorkState.DONE if done else WorkState.NOT_DONE


def work_state(record: RunRecord) -> WorkState:
    """Either source can say done; a failed one keeps the block."""
    if record.kind != RunKind.TICKET:
        return WorkState.NOT_DONE
    found = (linear_state(record.ticket_id), pr_state(record))
    if WorkState.UNKNOWN in found:
        return WorkState.UNKNOWN
    return WorkState.DONE if WorkState.DONE in found else WorkState.NOT_DONE


# --- The run ------------------------------------------------------------------


def question_waiting(record: RunRecord) -> bool:
    for directory in (
        Path(record.brief).parent,
        Path.home() / ".local/state/egm" / record.task_id,
    ):
        try:
            if (directory / "QUESTION.md").stat().st_mtime >= record.launched_at:
                return True
        except FileNotFoundError:
            continue
    return False


def observe(record: RunRecord, session: str, work: WorkState) -> Facts:
    rows = callback.block_sessions(record.block_id)
    pane = read_pane(session, record.block_id)
    # The block's own session has its parent, if any, elsewhere: a run can launch a run.
    keys = {row["key"] for row in rows}
    roots = [row for row in rows if row["parent"] not in keys]
    # An exited pane runs nothing, so a child row left unfinished there is stale.
    # On a live pane it may still be working: it keeps the block.
    finished = bool(roots) and all(
        row["status"] in (callback.Status.COMPLETED, callback.Status.ENDED)
        and "held" not in row
        for row in (roots if pane == PaneState.EXITED else rows)
    )
    try:
        last = max(datetime.fromisoformat(row["updated_at"]) for row in rows)
        idle = (datetime.now(UTC) - last).total_seconds()
    except (KeyError, ValueError, TypeError):
        idle = None
    # Typing and scrolling fire no hook: the terminal must be quiet too.
    if (
        idle is not None
        and (quiet := terminal_idle(session, record.block_id)) is not None
    ):
        idle = min(idle, quiet)
    return Facts(
        record=record,
        finished=finished,
        question=question_waiting(record),
        pane=pane,
        work=work,
        idle_seconds=idle,
    )


def describe(error: Exception) -> str:
    """The error on one short line; a failed command is told by what it printed."""
    detail = getattr(error, "stderr", None) or str(error)
    return f"{type(error).__name__}: {' '.join(str(detail).split())[:200]}"


def log(line: str) -> None:
    path = Path.home() / ".local/state/rex/reaper.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(f"{datetime.now(UTC).isoformat(timespec='seconds')} {line}\n")


def list_sessions() -> list[str]:
    return [row["session_id"] for row in rex.rex_json(["ls", "--json"])["sessions"]]


def block_ids(session: str) -> list[str]:
    return [block.block_id for block in list_blocks(session)]


def command(*arguments: str) -> None:
    subprocess.run(
        [*rex.rex_cli(), *arguments], capture_output=True, text=True, check=True
    )


def save_scrollback(session: str, block: str) -> None:
    """Kept for after the close. Owner-only: a terminal may show private output."""
    folder = Path.home() / ".local/state/rex/reaped"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    text = capture(session, block)
    path = folder / f"{block.removeprefix('block:')}.txt"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        os.fchmod(descriptor, 0o600)
        stream.write(text)


def remove_emptied(session: str, name: str, closed_in: str | None) -> None:
    """Only ever called right after our own close.

    Another window may have just been opened: those wait for two runs.
    """
    try:
        if session not in list_sessions():
            return
        others = [w for w in list_windows(session) if w.window_id != closed_in]
        if not others and not block_ids(session):
            command("session", "kill", session)
            log(f"removed empty {session} after {name}")
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        # shortcut: not retried, so it stays empty; track sessions if that happens.
        log(f"could not remove {session} after {name}: {describe(error)}")


def window_of(session: str, block: str) -> str | None:
    found = find_block(list_blocks(session), block)
    return found.window_id if found else None


def list_windows(session: str) -> list[Window]:
    listed = rex.rex_json(["window", "ls", "-s", session, "--json"])
    return [Window(row["window_id"], blank(row["layers"])) for row in listed["windows"]]


def blank(layers: list[dict[str, Any]]) -> bool:
    """A layer that does not list its blocks is not known to hold none."""
    return all(layer.get("blocks") == [] for layer in layers)


def session_view(session: str) -> View:
    view = rex.rex_json(["session", "inspect", session, "--json"])
    shown = {
        row["window_id"]: Shown(row.get("label", ""), row.get("focused_block_id"))
        for row in view["windows"]
    }
    return View(view.get("active_window_id"), shown)


def list_clients() -> list[Client]:
    rows = rex.rex_json(["client", "ls", "--json"])["clients"]
    return [Client(frozenset(row.get("session_ids", ()))) for row in rows]


def focused(session: str, view: View, window: str, block: str) -> bool:
    """Whether the block has the focus in a session a client is attached to.

    Rex does not say which of those a client displays. An active window or focused
    block it leaves out counts as the focus.
    """
    if not any(session in client.sessions for client in list_clients()):
        return False
    if view.active_window not in (window, None):
        return False
    shown = view.windows.get(window)
    return not shown or shown.focused_block in (block, None)


def protection(session: str, window: str | None, block: str | None) -> Reason | None:
    """Why this window, or a pane in it, stays whatever its verdict."""
    if window is None:
        return None
    view = session_view(session)
    shown = view.windows.get(window)
    if shown and shown.label == rex_autoclose.HOME_WINDOW:
        return Reason.HOME_WINDOW
    if (own := os.environ.get("REX_BLOCK")) and window_of(session, own) == window:
        return Reason.CALLER_WINDOW
    if block and focused(session, view, window, block):
        return Reason.FOCUSED
    return None


def rebalance(session: str, window: str) -> None:
    """The panes left behind share the room evenly. The close already happened."""
    try:
        rex_balance.balance_window(session, window)
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as error:
        log(f"could not rebalance {window}: {describe(error)}")


def settle(
    name: str,
    look: Callable[[], Verdict],
    recheck: Callable[[], Verdict],
    close: tuple[str, ...],
    session: str,
    dry_run: bool,
    block: str | None = None,
    empty_window: str | None = None,
) -> bool:
    """Look, then act on the verdict; whether the close happened."""

    def protected() -> tuple[str | None, Reason | None]:
        window = window_of(session, block) if block else None
        return window, protection(session, window or empty_window, block)

    # Protection comes first: a protected pane is never read or saved.
    window, kept = protected()
    verdict = Verdict(False, kept) if kept else look()
    if verdict.close and not dry_run:
        # Looking takes a while: protection again before anything is saved, and
        # everything again after that, as close to the close as it gets.
        window, kept = protected()
        if not kept:
            if block:
                save_scrollback(session, block)
            verdict = recheck()
            window, kept = protected()
        if kept:
            verdict = Verdict(False, kept)
    if not verdict.close:
        print(f"keep {name} {verdict.reason}")
        return False
    if dry_run:
        print(f"would close {name} {verdict.reason}")
        return False
    # Logged first: a close can take effect and still report failure.
    log(f"closing {name} {verdict.reason}")
    try:
        command(*close)
    except (OSError, subprocess.SubprocessError) as error:
        log(f"could not close {name}: {describe(error)}")
        if window:
            rebalance(session, window)  # It may have closed all the same.
        raise
    log(f"closed {name} {verdict.reason}")
    print(f"closed {name} {verdict.reason}")
    if window:
        rebalance(session, window)
    if block:
        remove_emptied(session, name, window)
    return True


def reap(record: RunRecord, session: str, dry_run: bool) -> None:
    name = f"{record.block_id} {record.ticket_id or record.task_id}"
    work = WorkState.NOT_DONE

    def look() -> Verdict:
        nonlocal work
        facts = observe(record, session, work)
        # Lookups cost network calls: only when the work or the time alone could
        # keep the block, so a dry run says which of the two does.
        if decide(replace(facts, work=WorkState.DONE, idle_seconds=math.inf)).close:
            work = work_state(record)
        return decide(replace(facts, work=work))

    if settle(
        name,
        look,
        lambda: decide(observe(record, session, work)),
        ("block", "close", "-s", session, record.block_id),
        session,
        dry_run,
        record.block_id,
    ):
        record_path(record.block_id).unlink(missing_ok=True)


def reap_unrecorded(
    block: str, session: str, dry_run: bool, sightings: "Sightings"
) -> None:
    name = f"{block} orphan"

    def look() -> Verdict:
        return observe_unrecorded(session, block, sightings)

    close = ("block", "close", "-s", session, block)
    settle(name, look, look, close, session, dry_run, block)


def empty_windows(session: str) -> list[str]:
    """Windows that neither their layers nor the block list put anything in."""
    windows = list_windows(session)
    used = {block.window_id for block in list_blocks(session)}
    return [w.window_id for w in windows if w.blank and w.window_id not in used]


@dataclass(slots=True)
class Sightings:
    """When each window, session or exited pane was first found in that state.

    Only a real run saves them, and only what it saw again stays: an absence in
    between starts over.
    """

    before: dict[str, float]
    now: dict[str, float] = field(default_factory=dict)

    def age(self, key: str) -> float | None:
        """Seconds since an earlier run first saw it; None when none did."""
        self.now.setdefault(key, self.before.get(key, time.time()))
        return time.time() - self.before[key] if key in self.before else None

    def twice(self, key: str, present: bool, reason: Reason) -> Verdict:
        """Closed only when found by two runs: things may just be moving."""
        if not present:
            self.now.pop(key, None)  # Found in use: the next absence starts over.
            return Verdict(False, reason)
        if self.age(key) is None:
            return Verdict(False, Reason.TOO_RECENT)
        return Verdict(True, reason)

    @classmethod
    def load(cls) -> "Sightings":
        """Nothing seen when that cannot be read."""
        try:
            stored = json.loads((rex.STATE / SIGHTINGS_FILE).read_text())
            return cls({key: float(at) for key, at in stored.items()})
        except (OSError, ValueError, TypeError, AttributeError):
            return cls({})

    def save(self) -> None:
        rex.atomic_json(rex.state_dir() / SIGHTINGS_FILE, self.now)


def reap_window(window: str, session: str, dry_run: bool, seen: Sightings) -> None:
    def look() -> Verdict:
        present = window in empty_windows(session)
        return seen.twice(window, present, Reason.EMPTY_WINDOW)

    # No session removal here: a later run finds it with no window.
    settle(
        window,
        look,
        look,
        ("window", "close", "-s", session, window),
        session,
        dry_run,
        empty_window=window,
    )


def windowless(session: str) -> bool:
    """No window and no block at all, so nothing can be running in it."""
    return not list_windows(session) and not block_ids(session)


def reap_session(session: str, dry_run: bool, seen: Sightings) -> None:
    def look() -> Verdict:
        return seen.twice(session, windowless(session), Reason.EMPTY_SESSION)

    settle(session, look, look, ("session", "kill", session), session, dry_run)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="print what would close and why"
    )
    args = parser.parse_args(argv)
    records = load_records()
    failures = (OSError, RuntimeError, ValueError, KeyError, TypeError)
    failures += (subprocess.SubprocessError, callback.sqlite3.Error)
    try:
        sessions = list_sessions()
    except failures as error:
        print(f"reap-blocks: Rex is unavailable: {error}", file=sys.stderr)
        return 1
    where: dict[str, str] = {}
    complete = True
    for session in sessions:
        try:
            where.update(dict.fromkeys(block_ids(session), session))
        except failures:
            complete = False
    for record in records:
        if session := where.get(record.block_id):
            try:
                reap(record, session, args.dry_run)
            except failures as error:
                print(f"keep {record.block_id} error {describe(error)}")
        elif complete and not args.dry_run:
            record_path(record.block_id).unlink(missing_ok=True)  # Closed by hand.
    seen = Sightings.load()
    with contextlib.suppress(*failures):
        sessions = list_sessions()  # Without the ones just removed.
    for session in sessions:
        try:
            if windowless(session):
                reap_session(session, args.dry_run, seen)
                continue
            unrecorded = [b for b in block_ids(session) if not record_path(b).exists()]
            windows = empty_windows(session)
        except failures as error:
            print(f"keep {session} error {describe(error)}")
            continue
        targets: list[tuple[Callable[..., None], str]]
        targets = [(reap_unrecorded, block) for block in unrecorded]
        targets += [(reap_window, window) for window in windows]
        for act, target in targets:
            try:
                act(target, session, args.dry_run, seen)
            except failures as error:
                print(f"keep {target} error {describe(error)}")
    if not args.dry_run:
        seen.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
