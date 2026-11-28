#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Close a run's own Rex tab once the task is done.

`decide` runs in the Stop hook and only reads. `main` is the detached closer that
grokbot_callback starts: it waits for the run_finished delivery, lets a resumed
session show itself, then closes.
"""

import json
import math
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import astuple, dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import rex_visible as rex

OPT_IN_ENV = "GROKBOT_AUTOCLOSE"
HOME_WINDOW = "home"
DONE_FILE = "DONE.md"
QUESTION_FILE = "QUESTION.md"
WAIT_SECONDS = 60.0  # Delivery wait and settle together.
# ponytail: a sibling Stop hook that takes longer than this to block, and has written
# nothing yet, is not seen. Raise it, or wait for stop_hook_summary, if that happens.
SETTLE_SECONDS = 8.0
POLL_SECONDS = 0.5


class AutocloseOutcome(StrEnum):
    CLOSED = "autoclose_closed"
    SKIPPED = "autoclose_skipped"


class AutocloseReason(StrEnum):
    NOT_OPTED_IN = "not_opted_in"
    NOT_ROOT = "not_root"
    BACKGROUND = "background"
    NOT_CLEAN_STOP = "not_clean_stop"  # Failed, idle_prompt release, or repeat Stop.
    ALREADY_ATTEMPTED = "already_attempted"
    NO_DONE = "no_done"
    STALE_DONE = "stale_done"
    QUESTION = "question"
    OWN_TAB_UNVERIFIED = "own_tab_unverified"
    DELIVERY_FAILED = "delivery_failed"
    RESUMED = "resumed"  # The session did something while the closer waited.
    START_FAILED = "start_failed"
    REX_UNAVAILABLE = "rex_unavailable"
    CLOSE_FAILED = "close_failed"
    ALREADY_GONE = "already_gone"


class RowType(StrEnum):
    """Claude Code transcript records that can mean the session went on."""

    USER = "user"
    ASSISTANT = "assistant"
    ATTACHMENT = "attachment"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class StopFacts:
    root: bool  # False for a child, and for a root sharing its block with another.
    clean: bool  # A completed Stop that emitted run_finished.
    background: bool
    attempted: bool  # This turn already started a closer.
    turn_started_at: float | None  # UTC epoch seconds of the turn's prompt.


@dataclass(frozen=True, slots=True)
class Decision:
    reason: AutocloseReason | None = None  # None means close.

    @property
    def close(self) -> bool:
        return self.reason is None


@dataclass(frozen=True, slots=True)
class Result:
    outcome: AutocloseOutcome
    reason: AutocloseReason | None = None


@dataclass(frozen=True, slots=True)
class Closer:
    """The detached closer's argv, in field order."""

    key: str  # Delivery key of the run_finished.
    actor: str  # Callback session record.
    turn: str
    session: str
    block: str
    transcript: str
    offset: int  # Transcript size at the Stop.
    stopped_at: float


def skipped(reason: AutocloseReason) -> Result:
    return Result(AutocloseOutcome.SKIPPED, reason)


def run_dir(environ: Mapping[str, str], home: Path) -> Path | None:
    if explicit := environ.get("GROKBOT_RUN_DIR"):
        return Path(explicit) if Path(explicit).is_absolute() else None
    task = environ.get("GROKBOT_TASK_ID", "")
    if task in ("", ".", "..") or "/" in task:
        return None
    return home / ".local/state/egm" / task


def file_blocker(
    environ: Mapping[str, str], home: Path, turn_started_at: float | None
) -> AutocloseReason | None:
    """Why the run directory does not say this turn finished the run."""
    directory = run_dir(environ, home)
    if directory is None:
        return AutocloseReason.NO_DONE
    if os.path.lexists(directory / QUESTION_FILE):
        return AutocloseReason.QUESTION
    try:
        done = (directory / DONE_FILE).lstat()  # A symlink never counts.
    except OSError:
        return AutocloseReason.NO_DONE
    if not stat.S_ISREG(done.st_mode) or not done.st_size:
        return AutocloseReason.NO_DONE
    try:
        launched = float(environ.get("GROKBOT_LAUNCHED_AT", ""))
    except ValueError:
        return AutocloseReason.STALE_DONE
    if (
        turn_started_at is None
        or not math.isfinite(launched)
        or done.st_mtime < max(launched, turn_started_at)
    ):
        return AutocloseReason.STALE_DONE
    return None


def decide(stop: StopFacts, environ: Mapping[str, str], home: Path) -> Decision:
    if environ.get(OPT_IN_ENV) != "1":
        return Decision(AutocloseReason.NOT_OPTED_IN)
    if not stop.root:
        return Decision(AutocloseReason.NOT_ROOT)
    if stop.background:
        return Decision(AutocloseReason.BACKGROUND)
    if stop.attempted:
        return Decision(AutocloseReason.ALREADY_ATTEMPTED)
    if not stop.clean:
        return Decision(AutocloseReason.NOT_CLEAN_STOP)
    if not environ.get("REX_BLOCK"):
        return Decision(AutocloseReason.OWN_TAB_UNVERIFIED)
    return Decision(file_blocker(environ, home, stop.turn_started_at))


def find_window(
    block: str, rex_json: Callable[[list[str]], Any]
) -> tuple[str, list[dict[str, Any]], dict[str, Any]] | None:
    """The block's session id, that session's windows and its window; None when gone.

    Searches every session: rex-run tabs have REX_BLOCK but no REX_SESSION. "Gone"
    needs every session inspected, so a failed inspect raises unless the block turns up.
    """
    failure: RuntimeError | None = None
    for entry in rex_json(["ls", "--json"])["sessions"]:
        try:
            layout = rex_json(["session", "inspect", entry["session_id"], "--json"])
        except RuntimeError as error:
            failure = error
            continue
        for window in layout.get("windows", []):
            if any(b["block_id"] == block for b in rex.blocks({"windows": [window]})):
                return entry["session_id"], layout["windows"], window
    if failure:
        raise failure
    return None


def close_own_tab(
    block: str,
    rex_json: Callable[[list[str]], Any],
    rex_cli: Callable[[], list[str]],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
    blocker: Callable[[], AutocloseReason | None],
) -> Result:
    """Close the window holding `block`, only when that window is nothing but it.

    `blocker` is asked last, right before the close, to keep that gap small.
    """
    unverified = skipped(AutocloseReason.OWN_TAB_UNVERIFIED)
    gone = Result(AutocloseOutcome.CLOSED, AutocloseReason.ALREADY_GONE)
    if not block:
        return unverified
    try:
        cli = rex_cli()
    except (OSError, RuntimeError):
        return skipped(AutocloseReason.REX_UNAVAILABLE)
    try:
        found = find_window(block, rex_json)
        if found is None:
            return gone
        session_id, windows, window = found
        if (
            len(rex.blocks({"windows": [window]})) != 1
            or len(windows) < 2
            or window.get("label") == HOME_WINDOW
        ):
            return unverified
        command = [*cli, "window", "close", "-s", session_id, window["window_id"]]
        if reason := blocker():
            return skipped(reason)
        closed = run(command, capture_output=True, text=True, check=False)
        if not closed.returncode:
            return Result(AutocloseOutcome.CLOSED)
        if find_window(block, rex_json) is None:
            return gone
        return skipped(AutocloseReason.CLOSE_FAILED)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return unverified


def went_on(transcript: str, offset: int, stopped_at: float) -> bool:
    """Whether the conversation moved after the Stop; True when that cannot be told.

    The file always grows after a Stop (hook records, turn summary, titles), and the
    final reply can be flushed late, so only newer conversation records count.
    """
    try:
        with Path(transcript).open("rb") as stream:
            if os.fstat(stream.fileno()).st_size < offset:
                return True
            stream.seek(offset)
            lines = stream.read().splitlines()
    except OSError:
        return True
    for line in lines:
        try:
            row = json.loads(line)
            kind = row.get("type")
            attached = str((row.get("attachment") or {}).get("type", ""))
        except (ValueError, AttributeError):
            continue  # A line still being written, or not a record.
        if not (
            kind in (RowType.USER, RowType.ASSISTANT)
            or (
                kind == RowType.ATTACHMENT
                and any(word in attached for word in ("blocking", "continuation"))
            )
            or (kind == RowType.SYSTEM and row.get("preventedContinuation"))
        ):
            continue
        try:
            written = datetime.fromisoformat(row["timestamp"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return True
        if written > stopped_at:
            return True
    return False


def wait_for(delivered: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + WAIT_SECONDS - SETTLE_SECONDS
    while not delivered():
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)
    return True


def main(argv: list[str]) -> int:
    import grokbot_callback as callback  # Lazy: it imports this module.

    key, actor, turn, session, block, transcript, offset, stopped_at = argv
    job = Closer(
        key, actor, turn, session, block, transcript, int(offset), float(stopped_at)
    )
    marker = callback.rex.STATE / ("grokbot-sent-" + job.key)

    def blocker() -> AutocloseReason | None:
        state = callback.actor_state(job.actor)
        if not (
            state
            and state["turn"] == job.turn
            and state["status"] == callback.Status.COMPLETED
            and state.get("autoclose_turn") == job.turn
            and state.get("resumed_turn") != job.turn
        ) or went_on(job.transcript, job.offset, job.stopped_at):
            return AutocloseReason.RESUMED
        return file_blocker(os.environ, Path.home(), state.get("turn_started_at"))

    if not wait_for(marker.exists):
        result = skipped(AutocloseReason.DELIVERY_FAILED)
    else:
        time.sleep(SETTLE_SECONDS)
        # Asked here for a clear reason, and again by close_own_tab just before closing.
        if reason := blocker():
            result = skipped(reason)
        else:
            result = close_own_tab(
                job.block, rex.rex_json, rex.rex_cli, subprocess.run, blocker
            )
    state = callback.actor_state(job.actor)
    callback.autoclose_receipt(
        result.outcome,
        result.reason,
        task_id=state["task_id"] if state else "",
        agent_session_id=state["id"] if state else "",
        turn_id=job.turn,
        rex_session=job.session,
        rex_block=job.block,
    )
    return 0


def start(key: str, actor: str, turn: str, transcript: str) -> None:
    """Detached, so neither the hook's timeout nor the closing pane stops it."""
    try:
        offset = os.path.getsize(transcript)
    except OSError:
        offset = 0  # went_on() then fails closed on the unreadable file.
    job = Closer(
        key,
        actor,
        turn,
        os.environ.get("REX_SESSION", ""),
        os.environ.get("REX_BLOCK", ""),
        transcript,
        offset,
        time.time(),
    )
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), *map(str, astuple(job))],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
