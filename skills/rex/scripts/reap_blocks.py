#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Close the Rex blocks of finished rex-run runs, and sessions left empty.

Only a block with a run record is ever touched, and every doubt keeps it.
Meant for a timer; safe to run by hand. --dry-run changes nothing.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import grokbot_callback as callback
import rex_client as rex
import rex_run
from run_records import RunKind, RunRecord, load_records, record_path, save_record

__all__ = ["RunKind", "RunRecord", "save_record"]

IDLE_SECONDS = 30 * 60  # For runs that no ticket or PR can finish.
DONE_IDLE_SECONDS = 10 * 60  # A ticket run's last reply may still be being read.
LINEAR_API = "https://api.linear.app/graphql"
LINEAR_KEY_ENV = "LINEAR_API_KEY"
LINEAR_CLOSED = ("completed", "canceled")  # Workflow state types.
DEFAULT_BRANCHES = frozenset({"", "HEAD", "main", "master"})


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
    QUESTION = "question"
    BUSY = "busy"
    UNSENT = "unsent_text"
    UNREADABLE = "unreadable"
    WORK_OPEN = "work_open"
    LOOKUP_FAILED = "lookup_failed"
    TOO_RECENT = "too_recent"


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


# --- The pane ----------------------------------------------------------------

VT = re.compile(
    r"\x1b\[([0-9;:?]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.|(.)", re.S
)
BUSY_FOOTER = re.compile(
    r"esc to interrupt|to manage|…"  # "…": a cut footer may hide a count.
    r"|\b\d+ +(?:local +|background +)?(?:shell|agent|task|monitor|workflow)"
)
RULE = "─" * 6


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
            codes = [int(c or 0) for c in re.split("[;:]", parameters) if c != "?"]
            while codes:
                code = codes.pop(0)
                if code == 0:
                    faint = grayed = False
                elif code == 2:
                    faint = True
                elif code == 22:
                    faint = False
                elif code == 38:
                    grayed = gray(codes)
                    del codes[: 4 if codes[:1] == [2] else 2]
                elif code == 48:
                    del codes[: 4 if codes[:1] == [2] else 2]
                elif code == 90:
                    grayed = True
                elif 30 <= code <= 39 or 91 <= code <= 97:
                    grayed = False
    return lines


def input_state(screen: str) -> PaneState:
    """Recognise the idle input box positively: two rules, "❯", one footer line."""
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
    if BUSY_FOOTER.search("\n".join(footer)):
        return PaneState.BUSY
    if len(footer) > 1:
        return PaneState.UNREADABLE
    prompt = next(i for i, (c, _) in enumerate(box[0]) if c == "❯")
    typed = [*box[0][prompt + 1 :], *(cell for line in box[1:] for cell in line)]
    if any(not ghost and not c.isspace() for c, ghost in typed):
        return PaneState.UNSENT
    return PaneState.IDLE


def pane_state(process: dict[str, Any], screen: str) -> PaneState:
    foreground = process.get("foreground") or {}
    # last_exit is null while the terminal's program runs.
    if process.get("last_exit") and not foreground and not process.get("child"):
        return PaneState.EXITED
    names = (foreground.get(key) or "" for key in ("invoked_path", "argv0"))
    if "claude" not in (Path(name).name for name in names):
        return PaneState.UNREADABLE
    return input_state(screen)


def read_pane(session: str, block: str) -> PaneState:
    where = ["-s", session, "-b", block]
    process = rex.rex_json(["block", "call", *where, "process"])
    capture = subprocess.run(
        [*rex.rex_cli(), "block", "capture", *where, "--format", "vt", "--trim"],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    return pane_state(process, capture.stdout)


# --- Lookups ------------------------------------------------------------------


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
        if "github.com" in origin:
            command = ["gh", "pr", "list", "--head", branch, "--state", "all"]
            command += ["--json", "state,headRefOid"]
            head_key = "headRefOid"
        elif "gitlab.com" in origin:
            command = ["glab", "mr", "list", "--all", "--source-branch", branch]
            command += ["-F", "json"]
            head_key = "sha"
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
        states = [(ChangeState(row["state"].lower()), row[head_key]) for row in rows]
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
    ):
        return WorkState.UNKNOWN
    if any(state not in FINISHED_CHANGES for state, _ in states):
        return WorkState.NOT_DONE
    done = any(oid == head for _, oid in states)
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
    # The block's own session has its parent, if any, elsewhere: a run can launch a run.
    keys = {row["key"] for row in rows}
    finished = any(row["parent"] not in keys for row in rows) and all(
        row["status"] in (callback.Status.COMPLETED, callback.Status.ENDED)
        and "held" not in row
        for row in rows
    )
    try:
        last = max(datetime.fromisoformat(row["updated_at"]) for row in rows)
        idle = (datetime.now(UTC) - last).total_seconds()
    except (KeyError, ValueError, TypeError):
        idle = None
    return Facts(
        record=record,
        finished=finished,
        question=question_waiting(record),
        pane=read_pane(session, record.block_id),
        work=work,
        idle_seconds=idle,
    )


def log(line: str) -> None:
    path = Path.home() / ".local/state/rex/reaper.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(f"{datetime.now(UTC).isoformat(timespec='seconds')} {line}\n")


def block_ids(session: str) -> list[str]:
    """Every block of a session, those in no window included."""
    return [
        block["block_id"]
        for block in rex.rex_json(["block", "ls", "-s", session, "--json"])["blocks"]
    ]


def command(*arguments: str) -> None:
    subprocess.run(
        [*rex.rex_cli(), *arguments], capture_output=True, text=True, check=True
    )


def reap(record: RunRecord, session: str, dry_run: bool) -> None:
    name = f"{record.block_id} {record.ticket_id or record.task_id}"
    facts = observe(record, session, WorkState.NOT_DONE)
    # Lookups only for a block that could close: they cost network calls.
    if decide(replace(facts, work=WorkState.DONE)).close:
        facts = replace(facts, work=work_state(record))
    verdict = decide(facts)
    if verdict.close and not dry_run:
        # Looked at again, as close to the close as it gets: lookups take a while.
        verdict = decide(observe(record, session, facts.work))
    if not verdict.close:
        print(f"keep {name} {verdict.reason}")
        return
    if dry_run:
        print(f"would close {name} {verdict.reason}")
        return
    command("block", "close", "-s", session, record.block_id)
    log(f"closed {name} {verdict.reason}")
    print(f"closed {name} {verdict.reason}")
    record_path(record.block_id).unlink(missing_ok=True)
    try:
        sessions = rex.rex_json(["ls", "--json"])["sessions"]
        if session in {s["session_id"] for s in sessions} and not block_ids(session):
            command("session", "kill", session)
            log(f"removed empty {session} after {name}")
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        # shortcut: not retried, so it stays empty; track sessions if that happens.
        log(f"could not remove {session} after {name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="print what would close and why"
    )
    args = parser.parse_args(argv)
    records = load_records()
    if not records:
        return 0
    failures = (OSError, RuntimeError, ValueError, KeyError, TypeError)
    failures += (subprocess.SubprocessError, callback.sqlite3.Error)
    try:
        sessions = [s["session_id"] for s in rex.rex_json(["ls", "--json"])["sessions"]]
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
                print(f"keep {record.block_id} error {type(error).__name__}")
        elif complete and not args.dry_run:
            record_path(record.block_id).unlink(missing_ok=True)  # Closed by hand.
    return 0


if __name__ == "__main__":
    sys.exit(main())
