#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Close a run's own Rex block once the task is done.

`decide` runs in the Stop hook and only reads. `main` is the detached closer that
grokbot_callback starts: it waits for the run_finished delivery and for every Stop
hook to finish, checks the session did not go on, then closes.
"""

import json
import math
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import rex_client as rex
import run_sandbox
from ticket_guard import RUN_DIR_ENV
import rex_layout
from idle_shell import HOME_WINDOW, session_emptied

OPT_IN_ENV = "GROKBOT_AUTOCLOSE"
DONE_FILE = "DONE.md"
QUESTION_FILE = "QUESTION.md"
# The Stop details travel here, not in argv: argv keeps the five fields that an
# already installed closer unpacks, so a reinstall cannot crash either side.
STOP_ENV = "GROKBOT_AUTOCLOSE_STOP"
WAIT_SECONDS = 60.0  # Delivery, stop summary and settle together.
SETTLE_SECONDS = 2.0  # For records written just after the stop summary.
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
    STOPPED_BY_HOOK = "stopped_by_hook"  # A Stop hook said continue: false.
    NO_STOP_SUMMARY = "no_stop_summary"  # Stop hooks were never seen to finish.
    VERSION_MISMATCH = "version_mismatch"  # Started by a hook of another version.
    START_FAILED = "start_failed"
    REX_UNAVAILABLE = "rex_unavailable"
    CLOSE_FAILED = "close_failed"
    ALREADY_GONE = "already_gone"
    NOT_REBALANCED = "not_rebalanced"  # Closed; the lock or a resize failed.


class RowType(StrEnum):
    """Claude Code transcript records that can mean the session went on."""

    USER = "user"
    ASSISTANT = "assistant"
    ATTACHMENT = "attachment"
    SYSTEM = "system"


class AttachmentType(StrEnum):
    BLOCKING_ERROR = "hook_blocking_error"  # Claude goes on.
    STOPPED_CONTINUATION = "hook_stopped_continuation"  # continue: false.


STOP_SUMMARY = "stop_hook_summary"  # Subtype written after every Stop hook finished.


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
class StopMark:
    """Where the transcript stood at the Stop."""

    transcript: str
    offset: int
    stopped_at: float


def skipped(reason: AutocloseReason) -> Result:
    return Result(AutocloseOutcome.SKIPPED, reason)


def default_run_dir(home: Path, task: str) -> Path:
    return home / ".local/state/egm" / task


def run_dir(environ: Mapping[str, str], home: Path) -> Path | None:
    if explicit := environ.get(RUN_DIR_ENV):
        return Path(explicit) if Path(explicit).is_absolute() else None
    task = environ.get("GROKBOT_TASK_ID", "")
    if task in ("", ".", "..") or "/" in task:
        return None
    return default_run_dir(home, task)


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
) -> tuple[str, dict[str, Any]] | None:
    """The block's session id and its window; None when gone.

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
                return entry["session_id"], window
    if failure:
        raise failure
    return None


def remove_if_empty(
    session: str,
    closed_in: str,
    cli: list[str],
    rex_json: Callable[[list[str]], Any],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
) -> None:
    """Best effort, after the run's block closed: kill a session left with nothing."""
    try:
        if session_emptied(session, closed_in, rex_json):
            run([*cli, "session", "kill", session], capture_output=True, check=False)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return  # An empty session is left behind; the block is closed.


def close_own_tab(
    block: str,
    rex_json: Callable[[list[str]], Any],
    rex_cli: Callable[[], list[str]],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
    blocker: Callable[[], AutocloseReason | None],
) -> Result:
    """Close `block` alone: panes beside it stay, and an emptied session goes too.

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
        session_id, window = found
        if window.get("label") == HOME_WINDOW:
            return unverified
        command = [*cli, "block", "close", "-s", session_id, block]
        if reason := blocker():
            return skipped(reason)
        closed = run(command, capture_output=True, text=True, check=False)
        if not closed.returncode:
            reason = None
            try:
                rex_layout.balance_group_window(
                    session_id, window["window_id"], rex_json
                )
            except (
                OSError,
                RuntimeError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ):
                reason = AutocloseReason.NOT_REBALANCED
            remove_if_empty(session_id, window["window_id"], cli, rex_json, run)
            return Result(AutocloseOutcome.CLOSED, reason)
        if find_window(block, rex_json) is None:
            return gone
        return skipped(AutocloseReason.CLOSE_FAILED)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return unverified


def rows_after(mark: StopMark) -> list[dict[str, Any]] | None:
    """Records added since the Stop; None when that cannot be told."""
    try:
        with Path(mark.transcript).open("rb") as stream:
            if os.fstat(stream.fileno()).st_size < mark.offset:
                return None
            stream.seek(mark.offset)
            lines = stream.read().splitlines()
    except OSError:
        return None
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # A line still being written.
        if isinstance(row, dict):
            rows.append(row)
    return rows


def newer(row: dict[str, Any], mark: StopMark, unknown: bool) -> bool:
    try:
        written = datetime.fromisoformat(row["timestamp"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return unknown
    return written > mark.stopped_at


def summarized(mark: StopMark) -> bool:
    return any(
        row.get("type") == RowType.SYSTEM
        and row.get("subtype") == STOP_SUMMARY
        and newer(row, mark, unknown=False)
        for row in rows_after(mark) or []
    )


def transcript_blocker(mark: StopMark) -> AutocloseReason | None:
    """What the transcript says happened after the Stop; unreadable counts as resumed.

    The file always grows after a Stop (hook records, turn summary, titles), and the
    final reply can be flushed late, so only newer records of these kinds count.
    """
    rows = rows_after(mark)
    if rows is None:
        return AutocloseReason.RESUMED
    found = None
    for row in rows:
        kind = row.get("type")
        attachment = row.get("attachment")
        attached = attachment.get("type") if isinstance(attachment, dict) else None
        if kind in (RowType.USER, RowType.ASSISTANT) or (
            kind == RowType.ATTACHMENT and attached == AttachmentType.BLOCKING_ERROR
        ):
            reason = AutocloseReason.RESUMED
        elif (
            kind == RowType.ATTACHMENT
            and attached == AttachmentType.STOPPED_CONTINUATION
        ) or (kind == RowType.SYSTEM and row.get("preventedContinuation")):
            reason = AutocloseReason.STOPPED_BY_HOOK
        else:
            continue
        if not newer(row, mark, unknown=True):
            continue
        if reason == AutocloseReason.RESUMED:
            return reason
        found = reason
    return found


def wait_for(done: Callable[[], bool], deadline: float) -> bool:
    while not done():
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)
    return True


def stop_mark() -> StopMark | None:
    try:
        return StopMark(**json.loads(os.environ[STOP_ENV]))
    except (KeyError, ValueError, TypeError):
        return None


def main(argv: list[str]) -> int:
    """argv: delivery key, callback actor key, turn id, Rex session, Rex block."""
    import grokbot_callback as callback  # Lazy: it imports this module.

    key, actor, turn, session, block = argv[:5]
    mark = stop_mark() if len(argv) == 5 else None
    marker = callback.rex.STATE / ("grokbot-sent-" + key)

    def blocker(mark: StopMark) -> AutocloseReason | None:
        state = callback.actor_state(actor)
        if not (
            state
            and state["turn"] == turn
            and state["status"] == callback.Status.COMPLETED
            and state.get("closer_turn") == turn
            and state.get("resumed_turn") != turn
        ):
            return AutocloseReason.RESUMED
        return transcript_blocker(mark) or file_blocker(
            os.environ, Path.home(), state.get("turn_started_at")
        )

    deadline = time.monotonic() + WAIT_SECONDS - SETTLE_SECONDS
    if mark is None:
        result = skipped(AutocloseReason.VERSION_MISMATCH)
    elif not wait_for(marker.exists, deadline):
        result = skipped(AutocloseReason.DELIVERY_FAILED)
    elif not wait_for(lambda: summarized(mark), deadline):
        result = skipped(AutocloseReason.NO_STOP_SUMMARY)
    else:
        time.sleep(SETTLE_SECONDS)
        # Asked here for a clear reason, and again by close_own_tab just before closing.
        if reason := blocker(mark):
            result = skipped(reason)
        else:
            # Asked while the tab's script is sure to run.
            group = run_sandbox.tab_group(os.environ.get(run_sandbox.TAB_PID_ENV))
            result = close_own_tab(
                block, rex.rex_json, rex.rex_cli, subprocess.run, lambda: blocker(mark)
            )
            # The close may kill the script before it restores the protected files.
            spec = os.environ.get(run_sandbox.INTEGRITY_ENV)
            if spec and result.outcome == AutocloseOutcome.CLOSED:
                run_sandbox.restore_after_exit(Path(spec), group)
    state = callback.actor_state(actor)
    callback.autoclose_receipt(
        result.outcome,
        result.reason,
        task_id=state["task_id"] if state else "",
        agent_session_id=state["id"] if state else "",
        turn_id=turn,
        rex_session=session,
        rex_block=block,
    )
    return 0


def start(key: str, actor: str, turn: str, transcript: str) -> None:
    """Detached, so neither the hook's timeout nor the closing pane stops it."""
    try:
        offset = os.path.getsize(transcript)
    except OSError:
        offset = 0  # The closer reads the whole file; only records newer than the Stop count.
    mark = StopMark(transcript, offset, time.time())
    subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            key,
            actor,
            turn,
            os.environ.get("REX_SESSION", ""),
            os.environ.get("REX_BLOCK", ""),
        ],
        env={**os.environ, STOP_ENV: json.dumps(asdict(mark))},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
