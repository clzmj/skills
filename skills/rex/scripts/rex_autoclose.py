#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Close a run's own Rex tab once the task is done.

`decide` runs in the Stop hook and only reads. `main` is the detached closer that
grokbot_callback starts: it waits for the run_finished delivery, then closes.
"""

import math
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import rex_visible as rex

OPT_IN_ENV = "GROKBOT_AUTOCLOSE"
HOME_WINDOW = "home"
DONE_FILE = "DONE.md"
QUESTION_FILE = "QUESTION.md"
WAIT_SECONDS = 60.0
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
    CLOSE_FAILED = "close_failed"
    ALREADY_GONE = "already_gone"


@dataclass(frozen=True, slots=True)
class StopFacts:
    root: bool
    clean: bool  # A completed Stop that emitted run_finished.
    background: bool
    attempted: bool  # This turn already started a closer.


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


def skipped(reason: AutocloseReason) -> Result:
    return Result(AutocloseOutcome.SKIPPED, reason)


def run_dir(environ: Mapping[str, str], home: Path) -> Path | None:
    if explicit := environ.get("GROKBOT_RUN_DIR"):
        return Path(explicit) if Path(explicit).is_absolute() else None
    task = environ.get("GROKBOT_TASK_ID", "")
    if task in ("", ".", "..") or "/" in task:
        return None
    return home / ".local/state/egm" / task


def file_blocker(environ: Mapping[str, str], home: Path) -> AutocloseReason | None:
    """Why the run directory does not say this run is done."""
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
    if not math.isfinite(launched) or done.st_mtime < launched:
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
    return Decision(file_blocker(environ, home))


def find_window(
    session: str, block: str, rex_json: Callable[[list[str]], Any]
) -> tuple[str, list[dict[str, Any]], dict[str, Any]] | None:
    """The block's session id, that session's windows and its window; None when gone.

    rex-run tabs have REX_BLOCK but no REX_SESSION, so every session is searched then.
    """
    for entry in rex_json(["ls", "--json"])["sessions"]:
        if session and entry["session_id"] != session:
            continue
        layout = rex_json(["session", "inspect", entry["session_id"], "--json"])
        for window in layout.get("windows", []):
            if any(b["block_id"] == block for b in rex.blocks({"windows": [window]})):
                return entry["session_id"], layout["windows"], window
    return None


def close_own_tab(
    session: str,
    block: str,
    rex_json: Callable[[list[str]], Any],
    rex_cli: Callable[[], list[str]],
    run: Callable[..., "subprocess.CompletedProcess[str]"],
) -> Result:
    """Close the window holding `block`, only when that window is nothing but it."""
    unverified = skipped(AutocloseReason.OWN_TAB_UNVERIFIED)
    gone = Result(AutocloseOutcome.CLOSED, AutocloseReason.ALREADY_GONE)
    if not block:
        return unverified
    try:
        found = find_window(session, block, rex_json)
        if found is None:
            return gone
        session_id, windows, window = found
        if (
            len(rex.blocks({"windows": [window]})) != 1
            or len(windows) < 2
            or window.get("label") == HOME_WINDOW
        ):
            return unverified
        closed = run(
            [*rex_cli(), "window", "close", "-s", session_id, window["window_id"]],
            capture_output=True,
            text=True,
            check=False,
        )
        if not closed.returncode:
            return Result(AutocloseOutcome.CLOSED)
        if find_window(session, block, rex_json) is None:
            return gone
        return skipped(AutocloseReason.CLOSE_FAILED)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return unverified


def wait_for(delivered: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + WAIT_SECONDS
    while not delivered():
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)
    return True


def main(argv: list[str]) -> int:
    """argv: delivery key, callback actor key, turn id, Rex session, Rex block."""
    import grokbot_callback as callback  # Lazy: it imports this module.

    key, actor, turn, session, block = argv
    marker = callback.rex.STATE / ("grokbot-sent-" + key)

    def still_stopped() -> bool:
        state = callback.actor_state(actor)
        return bool(
            state
            and state["turn"] == turn
            and state["status"] == callback.Status.COMPLETED
            and state.get("autoclose_turn") == turn
            and state.get("resumed_turn") != turn
        )

    if not wait_for(marker.exists):
        result = skipped(AutocloseReason.DELIVERY_FAILED)
    elif not still_stopped():
        result = skipped(AutocloseReason.RESUMED)
    elif reason := file_blocker(os.environ, Path.home()):
        result = skipped(reason)
    else:
        result = close_own_tab(
            session, block, rex.rex_json, rex.rex_cli, subprocess.run
        )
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


def start(key: str, actor: str, turn: str) -> None:
    """Detached, so neither the hook's timeout nor the closing pane stops it."""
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
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
