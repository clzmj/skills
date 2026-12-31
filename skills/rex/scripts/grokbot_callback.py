#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Opt-in, durable lifecycle webhooks for Grok Bot."""

import argparse
import fcntl
import hashlib
import http.client
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from agent_types import AgentKind, Event, HookEvent, InputKind
from question_model import (
    ASSUMPTION_PREFIX,
    DIGEST_SCHEMA,
    DIGEST_UNTRUSTED_FIELDS,
    EVENTS_DIR,
    FLAG_ENV,
    CodexQuestionField,
    DigestEnvelope,
    DigestMetadata,
    QuestionTool,
)
from question_guard import scan_assumptions
from question_redact import redact
import rex_autoclose
import rex_client as rex
import run_sandbox
import ticket_guard
from ticket_guard import TicketLabel, TicketStatus

CONFIG = Path.home() / ".config/agent-tooling/grokbot-callback.env"
BOUND_CONFIG = Path.home() / ".config/agent-tooling/rex/bound-callback.json"


class NotificationType(StrEnum):
    PERMISSION_PROMPT = "permission_prompt"
    IDLE_PROMPT = "idle_prompt"
    ELICITATION_DIALOG = "elicitation_dialog"
    TRUST_PROMPT = "trust_prompt"
    INPUT_PROMPT = "input_prompt"


class MemberState(StrEnum):
    WORKING = "working"
    WAITING = "waiting"
    BLOCKED = "blocked"
    IDLE = "idle"
    REPORTED = "reported"
    ACCEPTED = "accepted"
    ENDED = "ended"


class Status(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    ENDED = "ended"
    ERROR = "error"  # Host input only; callbacks report failed.


class Role(StrEnum):
    AGENT = "agent"
    SUBAGENT = "subagent"


class Outcome(StrEnum):
    STARTED = "started"
    DELIVERED = "delivered"
    DELIVERY_FAILED = "delivery_failed"
    CONFIG_INVALID = "config_invalid"
    ENQUEUE_FAILED = "enqueue_failed"
    HOOK_ERROR = "hook_error"
    LOCAL_ONLY = "local_only"
    PENDING = "pending"
    SPOOL_INVALID = "spool_invalid"


class GitMetadata(TypedDict):
    repo: str
    branch: str
    head_sha: str


class Lineage(TypedDict):
    requester_bot: str
    root_session_id: str
    parent_session_id: str
    agent_session_id: str
    depth: int
    agent_kind: AgentKind
    role: Role


class ChildSummary(TypedDict):
    id: str
    depth: int
    status: Status


class PrState(StrEnum):
    """`gh pr list` states that matter; CLOSED is ignored."""

    OPEN = "OPEN"
    MERGED = "MERGED"


@dataclass(frozen=True, slots=True)
class PullRequest:
    url: str
    state: PrState | None


NO_PR = PullRequest("", None)


class TicketInfo(TypedDict):
    """Captured in the hook; the delivery worker has no run environment."""

    ticket_id: str
    ticket_url: str
    review: bool
    no_pr: bool
    blocked: bool  # The run left a QUESTION.md: see left_question.
    done: NotRequired[bool]  # This launch's DONE.md is there. Needed to suggest Done.
    unverified: NotRequired[
        str
    ]  # Why the ids come from the launch environment, not the record.


class Payload(GitMetadata):
    event: Event
    status: Status
    agent: AgentKind
    requester: str
    task_id: str
    turn_id: str
    lineage: Lineage
    children: list[ChildSummary]
    untrusted: list[str]
    prompt_text: str
    agent_session_id: str
    rex_session: str
    rex_block: str
    cwd: str
    last_message: str
    finished_at: str
    kind: NotRequired[InputKind]
    delivery_key: NotRequired[str]
    revision: NotRequired[int]  # run_finished only.
    ticket_id: NotRequired[str]
    ticket_url: NotRequired[str]
    suggested_status: NotRequired[
        TicketStatus
    ]  # Dinesh applies it; the callback never writes to Linear.
    suggested_label: NotRequired[TicketLabel]
    no_ticket: NotRequired[bool]  # Unticketed planning or diagnosis run.
    no_ticket_reason: NotRequired[str]
    status_reason: NotRequired[str]
    pr_url: NotRequired[str]
    # Protected paths the run's commits change; the review accepts or rejects them.
    protected_path_committed: NotRequired[list[str]]
    # Those that could not be put back. rex-run refuses the directory until a person acts.
    protected_restore_failed: NotRequired[list[str]]
    # Uncommitted protected changes that were saved and undone.
    protected_path_reverted: NotRequired[list[str]]
    # Files not put back, the nested checkout that held them being gone.
    protected_restore_skipped: NotRequired[list[str]]
    # Checkouts whose local origin/main changed during the run.
    origin_main_moved: NotRequired[list[str]]


class TestPayload(TypedDict):
    event: Event
    task_id: str
    requester: str
    untrusted: list[str]


class AssumptionEvent(TypedDict):
    task_id: str
    text: str
    batch_id: str | None
    metadata: NotRequired[DigestMetadata]


class Envelope(TypedDict):
    agent: AgentKind
    data: dict[str, Any]
    turn: str
    requester: str
    rex_session: str
    rex_block: str
    finished_at: str
    task_id: NotRequired[str]
    event: NotRequired[Event]
    status: NotRequired[Status]
    lineage: NotRequired[Lineage]
    children: NotRequired[list[ChildSummary]]
    last_message: NotRequired[str]
    metadata: NotRequired[GitMetadata]
    kind: NotRequired[InputKind]
    prompt_text: NotRequired[str]
    request_key: NotRequired[str]
    body: NotRequired[Payload]
    delivery_outcome: NotRequired[Outcome]
    revision: NotRequired[int]  # 1 on a Stop superseding an idle_prompt release.
    ticket: NotRequired[TicketInfo]
    no_ticket_reason: NotRequired[str]  # Present only for unticketed runs.
    status_reason: NotRequired[str]  # Why the run was rejected, or its host error code.
    protected_path_committed: NotRequired[list[str]]
    protected_restore_failed: NotRequired[list[str]]
    protected_path_reverted: NotRequired[list[str]]
    origin_main_moved: NotRequired[list[str]]


class HeldStop(TypedDict):
    turn: str
    last_message: str
    status: Status


class SessionState(TypedDict):
    key: str
    id: str
    agent: AgentKind
    parent: str
    root: str
    depth: int
    task_id: str
    requester: str
    turn: str
    status: Status
    rex_session: str
    rex_block: str
    updated_at: NotRequired[str]
    native_turn: NotRequired[str]
    retired_turns: NotRequired[list[str]]
    blocking: NotRequired[
        list[str]
    ]  # Task ids listed by the previous Stop (crons excluded), for the stale rule.
    finished_turn: NotRequired[str]  # Turn that already emitted run_finished.
    held: NotRequired[
        HeldStop
    ]  # Root Stop held only by background tasks; idle_prompt sends it.
    released: NotRequired[
        str
    ]  # Turn whose run_finished came from idle_prompt; one later Stop may supersede it.
    rejected: NotRequired[
        bool
    ]  # run_rejected_no_ticket sent; blocked retries stay quiet until a prompt passes.
    closer_turn: NotRequired[str]  # Turn that already started a tab closer.
    resumed_turn: NotRequired[str]  # That turn went on working: do not close.
    turn_started_at: NotRequired[float]  # An older DONE.md is not this turn's.


class SessionView(TypedDict):
    id: str
    agent: AgentKind
    task_id: str
    requester: str
    status: Status
    rex_session: str
    rex_block: str
    updated_at: NotRequired[str]
    turn_id: NotRequired[str]
    lineage: NotRequired[Lineage]


class DeliveryRecord(TypedDict, total=False):
    key: str
    event: Event
    task_id: str
    agent_session_id: str
    rex_session: str
    rex_block: str
    agent: AgentKind
    turn_id: str
    http_status: int
    spool: str
    outcome: str
    finished_at: str
    reason: str  # Autoclose receipts only.


class DeliveryFields(TypedDict):
    key: str
    event: Event
    task_id: str
    agent_session_id: str
    rex_session: str
    rex_block: str


class Health(TypedDict):
    pending: list[DeliveryRecord]
    failed: list[DeliveryRecord]
    running: list[SessionView]
    started: list[DeliveryRecord]
    sessions: list[SessionView]


class RetryResult(TypedDict):
    delivered: int
    failed: int


WEBHOOK_EVENTS = (Event.RUN_FINISHED, Event.NEEDS_INPUT, Event.RUN_REJECTED)
TERMINAL_STATUSES = (Status.COMPLETED, Status.FAILED, Status.ENDED)
ROOT_ONLY_FIELDS = (
    "blocking",
    "finished_turn",
    "held",
    "released",
    "rejected",
    "closer_turn",
    "resumed_turn",
    "turn_started_at",
)
# Any of these means the session moved on, so a held Stop is out of date.
HELD_RESET_EVENTS = (
    HookEvent.USER_PROMPT_SUBMIT,
    HookEvent.PRE_TOOL_USE,
    HookEvent.POST_TOOL_USE,
    HookEvent.STOP,
    HookEvent.STOP_FAILURE,
    HookEvent.SESSION_END,
)
NOTIFY_EVENTS = frozenset(
    (
        HookEvent.SESSION_START,
        HookEvent.USER_PROMPT_SUBMIT,
        HookEvent.SUBAGENT_START,
        HookEvent.SUBAGENT_STOP,
        HookEvent.STOP,
        HookEvent.STOP_FAILURE,
        HookEvent.SESSION_END,
        HookEvent.POST_TOOL_USE,
        HookEvent.PRE_TOOL_USE,
    )
)
STATUS_HISTORY_LIMIT = 100
RECEIPT_MAX_BYTES = 1024 * 1024
ORPHAN_TMP_AGE_SECONDS = 24 * 60 * 60
UNTRUSTED_FIELDS = (
    "last_message",
    "prompt_text",
    "cwd",
    "repo",
    "branch",
    "head_sha",
    "task_id",
)
UNTICKETED_UNTRUSTED_FIELD = "no_ticket_reason"  # Only unticketed events carry it.
# What a finished run did to protected files. The paths are the run's own words.
PROTECTED_FIELDS = (
    run_sandbox.Outcome.COMMITTED,
    run_sandbox.Outcome.FAILED,
    run_sandbox.Outcome.REVERTED,
    run_sandbox.Outcome.SKIPPED,
    run_sandbox.Outcome.ORIGIN_MOVED,
)
# Reported, but none of the run's doing need be: these alone do not hold back Done.
INFORMATIONAL_FIELDS = (
    run_sandbox.Outcome.SKIPPED,
    run_sandbox.Outcome.ORIGIN_MOVED,
)


MAX_LISTED_PATHS = 20


def listed_paths(paths: list[str]) -> list[str]:
    """A run's paths for the payload, saying how many were left out."""
    # A check that failed is never one of those left out.
    first = sorted(paths, key=lambda path: run_sandbox.CHECK_FAILED not in path)
    listed = [redact(path[:200]).text for path in first[:MAX_LISTED_PATHS]]
    if (more := len(paths) - MAX_LISTED_PATHS) > 0:
        listed.append(f"+{more} more")
    return listed


def private_fd(path: Path, flags: int) -> int:
    """Create privately regardless of umask; also tighten existing runtime files."""
    descriptor = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


@contextmanager
def receipt_lock(exclusive):
    with os.fdopen(
        private_fd(rex.STATE / "grokbot-receipts.lock", os.O_RDWR | os.O_CREAT), "r+"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


def receipt(outcome, **fields):
    """Only fixed diagnostics and delivery metadata, never exception/config text."""
    rex.state_dir()
    row = DeliveryRecord(
        finished_at=datetime.now().astimezone().isoformat(), outcome=outcome, **fields
    )
    encoded = json.dumps(row) + "\n"
    path = rex.STATE / "grokbot-callback-receipts.jsonl"
    with receipt_lock(exclusive=True):
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if (
            path.exists()
            and path.stat().st_size + len(encoded.encode()) > RECEIPT_MAX_BYTES
        ):
            # Keep one bounded archive, including when upgrading an oversized old log.
            with path.open("rb") as previous:
                size = path.stat().st_size
                if size > RECEIPT_MAX_BYTES:
                    previous.seek(size - RECEIPT_MAX_BYTES)
                    previous.readline()  # Discard a partial oldest record.
                tail = previous.read()
            archive = path.with_suffix(".jsonl.1")
            with os.fdopen(
                private_fd(archive, os.O_WRONLY | os.O_CREAT | os.O_TRUNC), "wb"
            ) as backup:
                backup.write(tail)
                backup.flush()
                os.fsync(backup.fileno())
            flags |= os.O_TRUNC
        with os.fdopen(private_fd(path, flags), "a") as stream:
            stream.write(encoded)


def autoclose_receipt(outcome, reason, **fields):
    """No delivery `key`: health() would read the row as that delivery's latest state."""
    if reason:
        fields["reason"] = reason
    try:
        receipt(outcome, **fields)
    except OSError:
        pass  # A receipt must not undo the callback or the close.


def receipt_lines():
    """Read both log generations under the writer's lock for a consistent snapshot."""
    with receipt_lock(exclusive=False):
        for name in (
            "grokbot-callback-receipts.jsonl.1",
            "grokbot-callback-receipts.jsonl",
        ):
            try:
                with (rex.STATE / name).open() as stream:
                    yield from stream
            except FileNotFoundError:
                continue


def cleanup_orphan_temps():
    """Only stale callback spools; never delete a temporary file held by a writer."""
    cutoff = time.time() - ORPHAN_TMP_AGE_SECONDS
    for path in rex.STATE.glob("grokbot-pending-*.tmp"):
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            with os.fdopen(os.open(path, os.O_RDWR), "r+") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.fstat(stream.fileno()).st_mtime < cutoff:
                    path.unlink(missing_ok=True)
        except OSError:
            continue  # Includes a busy writer or another cleaner winning the race.


def config():
    with CONFIG.open() as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid()
        ):
            raise ValueError("Config must be an owned regular file with mode 600")
        values = {}
        for line in stream:
            key, separator, value = line.rstrip("\r\n").partition("=")
            if separator and key in ("GROKBOT_WEBHOOK_URL", "GROKBOT_WEBHOOK_HEADER"):
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key] = value
    url = urlsplit(values.get("GROKBOT_WEBHOOK_URL", ""))
    header = values.get("GROKBOT_WEBHOOK_HEADER", "")
    name, separator, value = header.partition(":")
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.password
        or not separator
        or not name
        or not value.strip()
        or "\r" in header
        or "\n" in header
    ):
        raise ValueError("Invalid callback configuration")
    return url, name, value.removeprefix(" ")


ACTIVE_TASK_STATUSES = ("running", "pending", "in_progress")


def fallback_id(entry):
    """Content id from stable keys only: elapsed time or output size would make every Stop look new."""
    if isinstance(entry, dict):
        entry = {
            key: entry[key]
            for key in ("command", "description", "type")
            if key in entry
        } or entry
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()[:16]


def blockers(data):
    """Ids of live background work; cron ids carry a "cron:" prefix.

    Dead shells can stay listed `running`. _notify treats a Stop as stale when the previous Stop listed all its task ids.
    """
    found = []
    for task in data.get("background_tasks") or []:
        if not isinstance(task, dict):
            found.append("task:" + fallback_id(task))
            continue
        status = str(
            task.get("status") or "running"
        ).lower()  # A missing status is unknown, so fail safe.
        if task.get("type") == "monitor" or status not in ACTIVE_TASK_STATUSES:
            continue  # Monitors re-wake through UserPromptSubmit.
        found.append(
            str(task.get("id") or task.get("name") or "task:" + fallback_id(task))
        )
    for cron in data.get("session_crons") or []:
        found.append(
            "cron:"
            + str(
                (cron.get("id") if isinstance(cron, dict) else None)
                or fallback_id(cron)
            )
        )
    return found


def waiting(data):
    return bool(blockers(data))


def now():
    return datetime.now().astimezone().isoformat()


@contextmanager
def database():
    rex.state_dir()
    path = rex.STATE / "grokbot-callback.sqlite3"
    os.close(private_fd(path, os.O_RDWR | os.O_CREAT))
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, record TEXT)"
        )
        yield db


def actor_key(agent, session, child=""):
    if agent == AgentKind.CODEX:
        return child or session
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            json.dumps([AgentKind.CLAUDE, session, child], separators=(",", ":")),
        )
    )


def git_metadata(cwd):
    def git(*args):
        try:
            result = subprocess.run(
                ["git", "-C", cwd, *args],
                capture_output=True,
                text=True,
                timeout=1,
                check=False,
            )
            return result.stdout.strip() if result.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    return GitMetadata(
        repo=git("rev-parse", "--show-toplevel"),
        branch=git("branch", "--show-current"),
        head_sha=git("rev-parse", "HEAD"),
    )


@dataclass(frozen=True, slots=True)
class ValidatedQuestion:
    text: str
    raw: Mapping[str, object]


def validate_question_input(value: object) -> tuple[ValidatedQuestion, ...] | None:
    """Salvage valid native items without coercing non-string question fields."""
    if not isinstance(value, dict) or not isinstance(
        value.get(CodexQuestionField.QUESTIONS), list
    ):
        return None
    questions = []
    for item in value[CodexQuestionField.QUESTIONS]:
        if not isinstance(item, dict):
            continue
        text = next(
            (
                item[key]
                for key in (CodexQuestionField.QUESTION, CodexQuestionField.TITLE)
                if isinstance(item.get(key), str)
            ),
            None,
        )
        if text is not None:
            questions.append(ValidatedQuestion(text, item))
    return tuple(questions) or None


def input_request(data, agent=AgentKind.CODEX) -> tuple[InputKind, str] | None:
    name = data.get("hook_event_name")
    notification = data.get("notification_type", "")
    tool = data.get("tool_name")
    if os.environ.get(FLAG_ENV) == "1" and tool in tuple(QuestionTool):
        return None
    if (
        agent == AgentKind.CODEX
        and name == HookEvent.PRE_TOOL_USE
        and tool in (QuestionTool.CODEX_BLOCKING, QuestionTool.CODEX_ASYNC)
    ):
        questions = validate_question_input(data.get("tool_input"))
        prompt = "\n".join(q.text for q in questions or () if q.text.strip())
        return (InputKind.QUESTION, prompt[:1000]) if prompt else None
    if name == HookEvent.PERMISSION_REQUEST:
        kind = InputKind.APPROVAL
    elif (
        name == HookEvent.NOTIFICATION
        and notification == NotificationType.ELICITATION_DIALOG
    ):
        kind = InputKind.QUESTION
    elif (
        name == HookEvent.NOTIFICATION and notification == NotificationType.TRUST_PROMPT
    ):
        kind = InputKind.TRUST
    elif (
        name == HookEvent.NOTIFICATION and notification == NotificationType.INPUT_PROMPT
    ):
        kind = InputKind.OTHER
    else:
        return None
    inputs = data.get("tool_input") or {}
    prompt = (
        data.get("message")
        or data.get("prompt")
        or (inputs.get("description") if isinstance(inputs, dict) else "")
        or inputs
    )
    if not isinstance(prompt, str):
        prompt = json.dumps(prompt, ensure_ascii=False)
    return kind, prompt[:1000]


def resumes_input(data) -> bool:
    """Async tool acceptance is not an answer; wait for later host activity."""
    return data.get("hook_event_name") in (
        HookEvent.PRE_TOOL_USE,
        HookEvent.POST_TOOL_USE,
    ) and not (
        data.get("hook_event_name") == HookEvent.POST_TOOL_USE
        and data.get("tool_name") == QuestionTool.CODEX_ASYNC
    )


def input_blocked(agent, data):
    """Keep adapter lifecycle writes from reopening a terminal callback session."""
    path = rex.STATE / "grokbot-callback.sqlite3"
    if (
        not input_request(data, agent)
        or not data.get("session_id")
        or not path.exists()
    ):
        return False
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            row = db.execute(
                "SELECT record FROM sessions WHERE key=?",
                (actor_key(agent, data["session_id"], data.get("agent_id") or ""),),
            ).fetchone()
        return bool(row and json.loads(row[0]).get("status") in TERMINAL_STATUSES)
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return (
            False  # The transactional notifier still guards delivery; hooks stay open.
        )


def request_identity(data):
    identifier = (
        data.get("request_id")
        or data.get("permission_request_id")
        or data.get("tool_use_id")
        or data.get("tool_call_id")
    )
    identity = (
        ["id", identifier]
        if identifier
        else [
            "content",
            data.get("tool_name") or "",
            data.get("tool_input") or {},
            data.get("message") or data.get("prompt") or "",
        ]
    )
    return hashlib.sha256(
        json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def lineage(item: SessionState, sessions: dict[str, SessionState]) -> Lineage:
    root = sessions.get(item["root"], item)
    parent = sessions.get(item["parent"])
    return Lineage(
        requester_bot=item["requester"],
        root_session_id=root["id"],
        parent_session_id=parent["id"] if parent else "",
        agent_session_id=item["id"],
        depth=item["depth"],
        agent_kind=item["agent"],
        role=Role.SUBAGENT if item["parent"] else Role.AGENT,
    )


def _parse_session_state(record: str) -> SessionState:
    value = json.loads(record)
    string_fields = (
        "key",
        "id",
        "parent",
        "root",
        "task_id",
        "requester",
        "turn",
        "rex_session",
        "rex_block",
    )
    if not isinstance(value, dict) or any(
        not isinstance(value.get(key), str) for key in string_fields
    ):
        raise ValueError("invalid session record")
    if type(value.get("depth")) is not int or value["depth"] < 0:
        raise ValueError("invalid session depth")
    value["agent"] = AgentKind(value["agent"])
    value["status"] = Status(value["status"])
    for key in ("updated_at", "native_turn"):
        if key in value and not isinstance(value[key], str):
            raise ValueError("invalid session field")
    if "retired_turns" in value and (
        not isinstance(value["retired_turns"], list)
        or any(not isinstance(turn, str) for turn in value["retired_turns"])
    ):
        raise ValueError("invalid retired turns")
    return cast(SessionState, value)


def session_state(
    agent: AgentKind, session: str, child: str = ""
) -> SessionState | None:
    """Read one callback session record without creating or modifying its database."""
    return actor_state(actor_key(agent, session, child))


def actor_state(actor: str) -> SessionState | None:
    """Read a registered actor, including a child's opaque callback key."""
    path = rex.STATE / "grokbot-callback.sqlite3"
    if not path.exists():
        return None
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            row = db.execute(
                "SELECT record FROM sessions WHERE key=?",
                (actor,),
            ).fetchone()
        return _parse_session_state(row[0]) if row else None
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return None


def block_sessions(block: str) -> list[SessionState]:
    """Every session recorded on a Rex block, read-only. Raises when unreadable."""
    path = rex.STATE / "grokbot-callback.sqlite3"
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        records = [row[0] for row in db.execute("SELECT record FROM sessions")]
    return [
        _parse_session_state(record)
        for record in records
        if json.loads(record).get("rex_block") == block
    ]


def session_lineage(state: SessionState) -> Lineage:
    """Build lineage from the session plus its root and parent records, read-only."""
    sessions = {state["key"]: state}
    path = rex.STATE / "grokbot-callback.sqlite3"
    if path.exists():
        keys = {key for key in (state["root"], state["parent"]) if key}
        try:
            with closing(
                sqlite3.connect(
                    path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1
                )
            ) as db:
                for key in keys:
                    row = db.execute(
                        "SELECT record FROM sessions WHERE key=?", (key,)
                    ).fetchone()
                    if row:
                        sessions[key] = _parse_session_state(row[0])
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            pass
    return lineage(state, sessions)


def sync_sessions(sessions: dict[str, SessionState], members, current_key=""):
    """Use coordination's refined immediate edges, never infer delegation from cwd."""
    members_by_key = {m["thread"]: m for m in members}
    visited = set()

    def sync(key, ancestors):
        if key in visited or key in ancestors:
            return
        member = members_by_key.get(key)
        if not member or not member.get("parent"):
            return
        sync(member["parent"], ancestors | {key})
        parent = sessions.get(member["parent"])
        if not parent or member["parent"] in ancestors:
            return
        existing = sessions.get(key)
        # A delegated session keeps its original task when its controller switches.
        if existing and existing["task_id"] != parent["task_id"]:
            return
        status = {
            MemberState.WORKING: Status.RUNNING,
            MemberState.WAITING: Status.WAITING,
            MemberState.BLOCKED: Status.WAITING,
            MemberState.REPORTED: Status.COMPLETED,
            MemberState.ACCEPTED: Status.COMPLETED,
            MemberState.IDLE: Status.COMPLETED,
            MemberState.ENDED: Status.ENDED,
        }.get(member.get("state"), Status.RUNNING)
        if key == current_key and existing:
            status = existing["status"]
        if (
            existing
            and existing.get("status") == Status.FAILED
            and member.get("state")
            in (
                MemberState.BLOCKED,
                MemberState.REPORTED,
                MemberState.ACCEPTED,
                MemberState.IDLE,
            )
        ):
            status = Status.FAILED
        child = parent.copy()
        for field in ROOT_ONLY_FIELDS:
            child.pop(field, None)
        if existing:
            child.update(existing)
        child.update(
            key=key,
            id=member.get("native_id") or member.get("native_session") or key,
            agent=AgentKind(member.get("provider", AgentKind.CODEX)),
            parent=member["parent"],
            root=parent["root"],
            depth=parent["depth"] + 1,
            status=status,
            native_turn=existing.get("native_turn", "") if existing else "",
            retired_turns=existing.get("retired_turns", []) if existing else [],
        )
        sessions[key] = child
        if (
            status == Status.RUNNING
            and existing
            and existing.get("status")
            in (Status.COMPLETED, Status.FAILED, Status.ENDED)
        ):
            # Native followup tools can resume a child without UserPromptSubmit.
            sessions[key]["turn"] = uuid.uuid4().hex
            sessions[key]["native_turn"] = ""
        visited.add(key)

    for key in members_by_key:
        sync(key, set())


def left_question(brief: str, review: bool, since: float) -> bool:
    """Whether QUESTION.md is in the run directory, or was left by the brief since then.

    The brief's directory may be shared, so an older one there is another run's. A
    review shares the run directory of the run it reviews: a question there is not its.
    """
    own = rex_autoclose.run_dir(os.environ, Path.home())
    if not review and own and os.path.lexists(own / rex_autoclose.QUESTION_FILE):
        return True
    try:
        question = Path(brief).parent / rex_autoclose.QUESTION_FILE
        return bool(brief) and question.stat().st_mtime >= since
    except OSError:
        return False


def ticket_report(
    agent: AgentKind, *, at_prompt: bool
) -> tuple[TicketInfo | None, str]:
    """This run's ticket, or why a Claude prompt has to be reported as rejected.

    Only a prompt needs an open, fresh record: a run that already started keeps
    its ticket when the record ages or closes underneath it. That is intended
    for runs longer than 24h too: their finish is still reported. If the record
    is gone or unreadable by then, the ids rex-run exported are reported.
    """
    unverified = ""
    brief = os.environ.get(ticket_guard.BRIEF_ENV, "")
    try:
        ticket = ticket_guard.session_ticket(current=at_prompt)
        identifier, url, since = ticket.id, ticket.url, ticket.verified_at.timestamp()
    except ticket_guard.TicketError as error:
        if at_prompt:
            return None, str(
                error
            ) if agent == AgentKind.CLAUDE else ""  # Only Claude runs require tickets.
        identifier, url = (
            os.environ.get(ticket_guard.TICKET_ENV, ""),
            os.environ.get(ticket_guard.TICKET_URL_ENV, ""),
        )
        issue = ticket_guard.issue_id(identifier)
        if not issue or ticket_guard.issue_id(url) != issue:
            return None, ""
        # A QUESTION.md older than this launch was left by an earlier run. Without rex-run's
        # timestamp the brief mtime stands in: only a guess, as the caller may reuse or edit it.
        try:
            since = float(os.environ.get("GROKBOT_LAUNCHED_AT", ""))
        except ValueError:
            since = math.nan
        if not math.isfinite(since):
            try:
                since = Path(brief).stat().st_mtime
            except OSError:
                since = math.inf
        unverified = (
            f"refusal {error.refusal.name}; ticket taken from the launch environment"
        )
    review = os.environ.get(ticket_guard.REVIEW_ENV) == "1"
    info = TicketInfo(
        ticket_id=identifier,
        ticket_url=url,
        review=review,
        no_pr=os.environ.get("GROKBOT_NO_PR") == "1",
        blocked=left_question(brief, review, since),
        # 0.0: any turn of this launch may have written it.
        done=rex_autoclose.file_blocker(os.environ, Path.home(), 0.0) is None,
    )
    if unverified:
        info["unverified"] = unverified
    return info, ""


def find_pr(cwd: str, branch: str, head_sha: str) -> PullRequest | None:
    """The branch's open PR, else the merged PR of this head; None when the lookup failed.

    An older merged PR of a reused branch name has another head and is ignored.
    """
    if not branch:
        return NO_PR
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "all",
                "--json",
                "url,state,headRefOid",
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode:
            return None
        rows = json.loads(result.stdout)
        for state in (PrState.OPEN, PrState.MERGED):
            for row in rows:
                if row["state"] == state and (
                    state == PrState.OPEN or row["headRefOid"] == head_sha
                ):
                    return PullRequest(str(row["url"]), state)
        return NO_PR
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None


def suggest_status(
    status: Status, ticket: TicketInfo, pr: PullRequest | None, error: str
) -> tuple[TicketStatus, str]:
    if status == Status.FAILED:
        return (
            TicketStatus.IN_PROGRESS,
            f"run failed ({error})" if error else "run failed",
        )
    # Linear has no review or blocked status: both stay In Progress with a reason.
    if ticket["blocked"]:
        return TicketStatus.IN_PROGRESS, "run left a QUESTION.md"
    if ticket["review"] or (pr and pr.state == PrState.OPEN):
        return TicketStatus.IN_PROGRESS, "awaiting review"
    if ticket["no_pr"] or (pr and pr.state == PrState.MERGED):
        if ticket.get("done"):
            return TicketStatus.DONE, ""
        return TicketStatus.IN_PROGRESS, "run left no current DONE.md"
    return (
        TicketStatus.IN_PROGRESS,
        "PR lookup failed" if pr is None else "finished without an open PR",
    )


def notify(agent, data, members=()):
    """Fail open: hooks only record local state and launch a detached HTTP worker."""
    try:
        _notify(agent, data, members)
    except Exception:  # noqa: BLE001 - every callback failure must leave the host hook open.
        try:
            receipt(Outcome.ENQUEUE_FAILED)
        except OSError:
            pass


def _notify(agent, data, members):
    agent = AgentKind(agent)
    name = data.get("hook_event_name")
    request = input_request(data, agent)
    idle = (
        name == HookEvent.NOTIFICATION
        and data.get("notification_type") == NotificationType.IDLE_PROMPT
    )
    if name not in NOTIFY_EVENTS and not request and not idle:
        return
    session = data.get("session_id")
    if not session or (
        name in (HookEvent.SUBAGENT_START, HookEvent.SUBAGENT_STOP)
        and not data.get("agent_id")
    ):
        return
    child = data.get("agent_id") or ""
    key = actor_key(agent, session, child)
    # Ordinary sessions never create callback state, including inherited env-less roots.
    if (
        not os.environ.get("GROKBOT_CALLBACK")
        and not (rex.STATE / "grokbot-callback.sqlite3").exists()
    ):
        return
    metadata = None
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        sessions: dict[str, SessionState] = {
            k: json.loads(row)
            for k, row in db.execute("SELECT key,record FROM sessions")
        }
        if request and sessions.get(key, {}).get("status") in TERMINAL_STATUSES:
            return  # Reject before coordination snapshots can overwrite a child's terminal state.
        sync_sessions(sessions, members)
        item = sessions.get(key)
        if idle and (
            not item
            or item["parent"]
            or item.get("held", {}).get("turn") != item["turn"]
            or item.get("finished_turn") == item["turn"]
        ):
            return
        inherited = os.environ.get("GROKBOT_PARENT_SESSION", "")
        parent_key = actor_key(agent, session) if child else ""
        if not child and inherited:
            matches = [
                k
                for k, row in sessions.items()
                if row["id"] == inherited or k == inherited
            ]
            parent_key = matches[0] if len(matches) == 1 else "unknown-parent"
        parent = sessions.get(parent_key)
        if item and item["parent"]:
            parent = sessions.get(item["parent"])
        if not item:
            if parent:
                item = parent.copy()
                for field in ROOT_ONLY_FIELDS:
                    item.pop(field, None)
                item.update(
                    key=key,
                    id=child or session,
                    agent=agent,
                    parent=parent["key"],
                    depth=parent["depth"] + 1,
                    status=Status.RUNNING,
                    native_turn="",
                    retired_turns=[],
                )
            elif (
                child
                or inherited
                or any(m["thread"] == key and m.get("parent") for m in members)
            ):
                return  # A delegated session without a known opted-in ancestor cannot become a root.
            elif os.environ.get("GROKBOT_CALLBACK"):
                cwd = data.get("cwd") or os.getcwd()
                metadata = git_metadata(cwd)
                item = SessionState(
                    key=key,
                    id=session,
                    agent=agent,
                    parent="",
                    root=key,
                    depth=0,
                    task_id=os.environ.get("GROKBOT_TASK_ID")
                    or f"{metadata['repo'] or cwd}:{metadata['branch']}",
                    requester=os.environ["GROKBOT_CALLBACK"],
                    turn=uuid.uuid4().hex,
                    status=Status.IDLE,
                    rex_session=os.environ.get("REX_SESSION", ""),
                    rex_block=os.environ.get("REX_BLOCK", ""),
                )
            else:
                return
        if not item["parent"] and not os.environ.get("GROKBOT_CALLBACK"):
            return
        if request and item["status"] in TERMINAL_STATUSES:
            return
        # Reusing a root CLI for another bot task is explicit at the next prompt.
        if name == HookEvent.USER_PROMPT_SUBMIT and not item["parent"]:
            if not os.environ.get("GROKBOT_CALLBACK"):
                return
            metadata = metadata or git_metadata(data.get("cwd") or os.getcwd())
            item["task_id"] = (
                os.environ.get("GROKBOT_TASK_ID")
                or f"{metadata['repo'] or data.get('cwd') or os.getcwd()}:{metadata['branch']}"
            )
            item["requester"] = os.environ["GROKBOT_CALLBACK"]
            item["turn"] = uuid.uuid4().hex
            item.pop("finished_turn", None)
            item.pop("released", None)
            item.pop("closer_turn", None)
            item["turn_started_at"] = time.time()
        native_turn = data.get("turn_id") or data.get("turn-id")
        retired_turns = item.get("retired_turns")
        if not isinstance(retired_turns, list):
            retired_turns = []
            item["retired_turns"] = retired_turns
        if name == HookEvent.USER_PROMPT_SUBMIT:
            if item["parent"]:
                item["turn"] = uuid.uuid4().hex
            previous = item.get("native_turn")
            if previous and previous != native_turn:
                retired_turns.append(previous)
            item["native_turn"] = native_turn or ""
        elif (
            not item["parent"]
            and native_turn
            and (
                native_turn in retired_turns
                or (item.get("native_turn") and native_turn != item["native_turn"])
            )
        ):
            return  # A delayed old-turn hook cannot change the active task's owner.
        if native_turn:
            item["native_turn"] = native_turn
            item["turn"] = native_turn
        item["updated_at"] = now()
        # Native children share the controller's block; nested CLIs have their own.
        item["rex_session"] = os.environ.get("REX_SESSION") or item["rex_session"]
        item["rex_block"] = os.environ.get("REX_BLOCK") or item["rex_block"]
        failed = (
            name == HookEvent.STOP_FAILURE
            or data.get("status") in (Status.FAILED, Status.ERROR)
            or bool(data.get("error"))
        )
        event: Event | None = None
        held = (
            item.pop("held", None)
            if idle or request or name in HELD_RESET_EVENTS
            else None
        )
        if idle:
            event, item["status"] = (
                Event.RUN_FINISHED,
                held["status"],
            )  # `held` is guarded above.
        elif request:
            event, item["status"] = Event.NEEDS_INPUT, Status.WAITING
        # `released` is Claude-only (Codex sends no idle_prompt), so the CODEX_ASYNC exemption never meets it.
        elif resumes_input(data) and (
            item["status"] == Status.WAITING
            or (item.get("released") == item["turn"] and item["status"] != Status.ENDED)
        ):  # The released turn woke up.
            item["status"] = Status.RUNNING
        elif name == HookEvent.USER_PROMPT_SUBMIT:
            event, item["status"] = (
                (Event.LINEAGE if item["parent"] else Event.HEARTBEAT),
                Status.RUNNING,
            )
        elif name == HookEvent.SUBAGENT_START or (
            name == HookEvent.SESSION_START and item["parent"]
        ):
            event, item["status"] = Event.LINEAGE, Status.RUNNING
        elif name in (HookEvent.STOP, HookEvent.STOP_FAILURE, HookEvent.SUBAGENT_STOP):
            ids = blockers(data)
            tasks = {ident for ident in ids if not ident.startswith("cron:")}
            previous = item.get("blocking")
            # A shell can stay listed `running` after it died. Crons are meant to stay listed, so they never go stale.
            stale = previous is not None and tasks <= set(previous)
            hold = len(tasks) < len(ids) or (
                bool(tasks) and (bool(item["parent"]) or not stale)
            )
            if tasks:
                item["blocking"] = sorted(tasks)
            else:
                item.pop("blocking", None)
            item["status"] = (
                Status.WAITING
                if hold
                else Status.FAILED
                if failed
                else Status.COMPLETED
            )
            if not hold:
                event = Event.LINEAGE if item["parent"] else Event.RUN_FINISHED
            elif not item["parent"] and len(tasks) == len(
                ids
            ):  # Crons are never released by idle_prompt.
                # Untruncated: a release also records ASSUMPTION lines from it.
                item["held"] = HeldStop(
                    turn=item["turn"],
                    last_message=final_message(agent, data, limit=None),
                    status=Status.FAILED if failed else Status.COMPLETED,
                )
        elif name == HookEvent.SESSION_END:
            item["status"] = Status.ENDED
            if item["parent"]:
                event = Event.LINEAGE
        ticket, rejection = None, ""
        at_prompt = name == HookEvent.USER_PROMPT_SUBMIT
        no_ticket = bool(os.environ.get(ticket_guard.NO_TICKET_ENV))
        if (
            not no_ticket
            and not item["parent"]
            and (event in WEBHOOK_EVENTS or at_prompt)
        ):
            ticket, rejection = ticket_report(agent, at_prompt=at_prompt)
            # The guard blocks this prompt, so no Stop will follow: report it now, once per session.
            if rejection and at_prompt:
                event = None if item.get("rejected") else Event.RUN_REJECTED
                item["rejected"], item["status"] = True, Status.FAILED
                item["finished_turn"] = item[
                    "turn"
                ]  # The rejection is this turn's only report.
            elif at_prompt:
                item.pop("rejected", None)  # A later expiry is news again.
        sessions[key] = item
        closing = False
        superseding = False
        if event == Event.RUN_FINISHED and not item["parent"]:
            # One run_finished per user turn, except that one Stop may supersede an idle_prompt release.
            # delivery_key also dedups; this survives a pruned grokbot-sent-* marker.
            if item.get("finished_turn") != item["turn"]:
                item["finished_turn"] = item["turn"]
                if idle:
                    item["released"] = item["turn"]
            elif item.pop("released", None) == item["turn"]:
                superseding = True
            else:
                event = None
        stopped = name in (
            HookEvent.STOP,
            HookEvent.STOP_FAILURE,
            HookEvent.SUBAGENT_STOP,
        )
        # stop_hook_active: a Stop hook already made Claude go on once.
        clean = (
            name == HookEvent.STOP
            and not failed
            and not blockers(data)
            and not data.get("stop_hook_active")
        )
        if item.get("closer_turn") == item["turn"]:
            if (request or name in HELD_RESET_EVENTS) and not clean:
                item["resumed_turn"] = item["turn"]  # A waiting closer must give up.
        if stopped or idle:
            own_root = not item["parent"] and name != HookEvent.SUBAGENT_STOP
            # A CLI nested without GROKBOT_PARENT_SESSION is a root in its parent's
            # block. A finished turn still holds the tab; only an ended session does not.
            shared = any(
                row["key"] != key
                and not row["parent"]
                and row["rex_block"] == item["rex_block"]
                and row["status"] != Status.ENDED
                for row in sessions.values()
            )
            decision = rex_autoclose.decide(
                rex_autoclose.StopFacts(
                    root=own_root and not shared,
                    clean=clean
                    and event == Event.RUN_FINISHED
                    and item["status"] == Status.COMPLETED,
                    background=bool(blockers(data)),
                    attempted=item.get("closer_turn") == item["turn"],
                    turn_started_at=item.get("turn_started_at"),
                ),
                os.environ,
                Path.home(),
            )
            closing = decision.close
            if closing:
                item["closer_turn"] = item["turn"]
                item.pop("resumed_turn", None)
            elif own_root and os.environ.get(rex_autoclose.OPT_IN_ENV) == "1":
                autoclose_receipt(
                    rex_autoclose.AutocloseOutcome.SKIPPED,
                    decision.reason,
                    task_id=item["task_id"],
                    agent_session_id=item["id"],
                    turn_id=item["turn"],
                    rex_session=item["rex_session"],
                    rex_block=item["rex_block"],
                )
        sync_sessions(sessions, members, current_key=key)
        for k, row in sessions.items():
            db.execute(
                "INSERT OR REPLACE INTO sessions VALUES (?,?)", (k, json.dumps(row))
            )
        if name == HookEvent.USER_PROMPT_SUBMIT:
            receipt(
                Outcome.STARTED,
                agent=agent,
                agent_session_id=item["id"],
                task_id=item["task_id"],
                turn_id=item["turn"],
                rex_session=item["rex_session"],
                rex_block=item["rex_block"],
            )
        if event not in WEBHOOK_EVENTS:
            return
        envelope = Envelope(
            agent=agent,
            data=data,
            turn=item["turn"],
            requester=item["requester"],
            task_id=item["task_id"],
            rex_session=item["rex_session"],
            rex_block=item["rex_block"],
            finished_at=now(),
            event=event,
            status=item["status"],
            lineage=lineage(item, sessions),
            last_message=held["last_message"][:2000]
            if idle
            else final_message(agent, data)
            if event == Event.RUN_FINISHED
            else "",
            metadata=metadata or git_metadata(data.get("cwd") or os.getcwd()),
            children=[
                ChildSummary(id=row["id"], depth=row["depth"], status=row["status"])
                for row in sessions.values()
                if row["root"] == item["root"]
                and row["parent"]
                and row["task_id"] == item["task_id"]
            ],
        )
        if request:
            envelope.update(
                kind=request[0],
                prompt_text=request[1],
                request_key=request_identity(data),
            )
        if superseding:
            envelope["revision"] = 1
        if ticket:
            envelope["ticket"] = ticket
        if no_ticket and not item["parent"]:
            envelope["no_ticket_reason"] = redact(
                os.environ.get(ticket_guard.NO_TICKET_REASON_ENV, "")[:200]
            ).text
        if event == Event.RUN_REJECTED:
            envelope["status_reason"] = rejection
        elif event == Event.RUN_FINISHED and isinstance(data.get("error"), str):
            envelope["status_reason"] = redact(data["error"][:100]).text
        spec = os.environ.get(run_sandbox.INTEGRITY_ENV)
        if spec and event == Event.RUN_FINISHED and not item["parent"]:
            if changed := run_sandbox.committed_protected_paths(Path(spec)):
                envelope["protected_path_committed"] = listed_paths(changed)
            # Claude Code is still running, so only report: the tab's script restores.
            pending, failed = run_sandbox.pending_restore(Path(spec))
            if failed:
                envelope["protected_restore_failed"] = listed_paths(failed)
            earlier = run_sandbox.reverted_protected_paths(Path(spec))
            if reverted := sorted({*earlier, *pending}):
                envelope["protected_path_reverted"] = listed_paths(reverted)
            if skipped := run_sandbox.skipped_protected_paths(Path(spec)):
                envelope["protected_restore_skipped"] = listed_paths(skipped)
            if moved := run_sandbox.moved_origin_main(Path(spec)):
                envelope["origin_main_moved"] = listed_paths(moved)
        # Inside the transaction: a failed spool write must roll back finished_turn so a later Stop can retry.
        # Cost: BEGIN IMMEDIATE holds the write lock across the fsync and Popen for every webhook event,
        # and concurrent hooks wait on it up to the 5 s sqlite timeout.
        created = spool(envelope)
    if closing:  # After the commit: the closer reads this session record.
        try:
            rex_autoclose.start(
                delivery_key(envelope),
                key,
                envelope["turn"],
                str(data.get("transcript_path") or ""),
            )
        except (OSError, ValueError):
            autoclose_receipt(
                rex_autoclose.AutocloseOutcome.SKIPPED,
                rex_autoclose.AutocloseReason.START_FAILED,
                task_id=envelope["task_id"],
                agent_session_id=envelope["lineage"]["agent_session_id"],
                turn_id=envelope["turn"],
                rex_session=envelope["rex_session"],
                rex_block=envelope["rex_block"],
            )
    if (
        created is not None
        and event == Event.RUN_FINISHED
        and os.environ.get(FLAG_ENV) == "1"
    ):
        try:
            source_metadata = envelope["metadata"]
            record_assumptions(
                envelope["task_id"],
                held["last_message"]
                if idle
                else final_message(agent, data, limit=None),
                DigestMetadata(
                    requester=envelope["requester"],
                    repo=source_metadata["repo"],
                    branch=source_metadata["branch"],
                ),
                turn=envelope["turn"],
            )
        except Exception:  # noqa: BLE001, S110 - optional L0 reporting must not affect completion delivery.
            pass


def record_assumptions(
    task_id: str, text: str, metadata: DigestMetadata | None = None, *, turn: str
) -> None:
    """Write leaf event files; the ledger ingests them on its next tick or hook."""
    for line in text.splitlines():
        if not line.startswith(ASSUMPTION_PREFIX) or not scan_assumptions(line):
            continue
        directory = rex.STATE / EVENTS_DIR
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        event = AssumptionEvent(task_id=task_id, text=redact(line).text, batch_id=None)
        if metadata is not None:
            event["metadata"] = metadata
        # The stem is the ledger's notice id, keyed on (task, turn, line). Deliberate: a repeated ASSUMPTION line
        # within one message, or across an idle release and its superseding Stop (same turn), yields one notice.
        # A still-pending file is overwritten in place by the same stem.
        path = (
            directory
            / f"{uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([task_id, turn, line]))}.json"
        )
        temporary = (
            directory / f"{uuid.uuid4()}.tmp"
        )  # Unique, so overlapping writers of one line cannot collide.
        try:
            with os.fdopen(
                private_fd(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w"
            ) as stream:
                json.dump(event, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def spool(envelope: Envelope | DigestEnvelope) -> Path | None:
    """Publish a canonical private spool and start its detached delivery worker."""
    rex.state_dir()
    key = delivery_key(envelope)
    path = rex.STATE / ("grokbot-pending-" + key)
    if path.exists() or (rex.STATE / ("grokbot-sent-" + key)).exists():
        return None
    write_spool(path, envelope)
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "deliver", str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return path


def write_spool(path: Path, envelope: Envelope | DigestEnvelope):
    """Publish atomically; tempfile creates the file with mode 0600, even at umask 0."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=rex.STATE,
            prefix="grokbot-pending-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            temporary = Path(stream.name)
            json.dump(envelope, stream)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def final_message(agent, data, limit: int | None = 2000):
    if "last_assistant_message" in data:
        return str(data["last_assistant_message"] or "")[:limit]
    path = data.get("transcript_path")
    if not path:
        return ""
    message = ""
    try:
        with Path(path).open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 100000))
            for line in stream.read().decode("utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if agent == AgentKind.CLAUDE and row.get("type") == "assistant":
                    item = row.get("message") or {}
                    content = item.get("content", []) if isinstance(item, dict) else []
                elif agent == AgentKind.CODEX and row.get("type") == "response_item":
                    item = row.get("payload") or {}
                    if not isinstance(item, dict):
                        continue
                    if (
                        item.get("role") != "assistant"
                        or item.get("phase") != "final_answer"
                    ):
                        continue
                    content = item.get("content", [])
                elif agent == AgentKind.CODEX and row.get("type") == "event_msg":
                    item = row.get("payload") or {}
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "task_complete" and isinstance(
                        item.get("last_agent_message"), str
                    ):
                        message = item["last_agent_message"]
                    continue
                else:
                    continue
                if not isinstance(content, list):
                    continue
                text = "\n".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict)
                    and part.get("type") in ("text", "output_text")
                )
                if text:
                    message = text
    except OSError:
        pass
    return message[:limit]


def payload(envelope) -> Payload:
    data = envelope["data"]
    cwd = data.get("cwd") or os.getcwd()
    metadata = envelope.get("metadata") or git_metadata(cwd)
    failed = (
        data.get("hook_event_name") == HookEvent.STOP_FAILURE
        or data.get("status") in (Status.FAILED, Status.ERROR)
        or bool(data.get("error"))
    )
    ancestry = envelope.get("lineage") or Lineage(
        requester_bot=envelope["requester"],
        root_session_id=data["session_id"],
        parent_session_id="",
        agent_session_id=data["session_id"],
        depth=0,
        agent_kind=AgentKind(envelope["agent"]),
        role=Role.AGENT,
    )
    body = Payload(
        event=Event(envelope.get("event", Event.RUN_FINISHED)),
        status=Status(
            envelope.get("status", Status.FAILED if failed else Status.COMPLETED)
        ),
        agent=AgentKind(envelope["agent"]),
        requester=envelope["requester"],
        task_id=envelope.get("task_id")
        or f"{metadata['repo'] or cwd}:{metadata['branch']}",
        turn_id=envelope["turn"],
        lineage=ancestry,
        children=envelope.get("children", []),
        untrusted=list(UNTRUSTED_FIELDS),
        prompt_text=envelope.get("prompt_text", "")[:1000],
        agent_session_id=ancestry["agent_session_id"],
        rex_session=envelope["rex_session"],
        rex_block=envelope["rex_block"],
        cwd=cwd,
        repo=metadata["repo"],
        branch=metadata["branch"],
        head_sha=metadata["head_sha"],
        last_message=(
            envelope.get("last_message", str(data.get("last_assistant_message") or ""))[
                :2000
            ]
            if envelope.get("event", Event.RUN_FINISHED) == Event.RUN_FINISHED
            else ""
        ),
        finished_at=envelope["finished_at"],
    )
    if body["event"] == Event.RUN_FINISHED:
        body["revision"] = envelope.get("revision", 0)
    if "kind" in envelope:
        body["kind"] = InputKind(envelope["kind"])
    if body["event"] == Event.RUN_REJECTED:
        body["status_reason"] = envelope.get("status_reason", "")
    if ticket := envelope.get("ticket"):
        body["ticket_id"], body["ticket_url"] = (
            ticket["ticket_id"],
            ticket["ticket_url"],
        )
        if body["event"] == Event.NEEDS_INPUT:
            # Routine approvals would flap the ticket; Claude asks its questions through a permission request.
            if (
                body.get("kind") == InputKind.QUESTION
                or data.get("tool_name") == QuestionTool.CLAUDE_ASK
            ):
                body["suggested_label"] = TicketLabel.BLOCKED
        elif body["event"] == Event.RUN_FINISHED:
            pr = find_pr(
                metadata["repo"] or cwd, metadata["branch"], metadata["head_sha"]
            )
            if pr and pr.url:
                body["pr_url"] = pr.url
            body["suggested_status"], reason = suggest_status(
                body["status"], ticket, pr, envelope.get("status_reason", "")
            )
            if reason:
                body["status_reason"] = reason
            if ticket["blocked"] and body["status"] != Status.FAILED:
                body["suggested_label"] = TicketLabel.BLOCKED
        if unverified := ticket.get("unverified"):
            body["status_reason"] = "; ".join(
                filter(None, (body.get("status_reason"), unverified))
            )
    for outcome in PROTECTED_FIELDS:
        if paths := envelope.get(outcome.value):
            body[outcome.value] = paths
            body["untrusted"].append(outcome.value)
            # Also in the fields a receiver already reads; never Done before a review.
            # An ordinary fetch moves origin/main, and an owner removes a worktree.
            if (
                outcome not in INFORMATIONAL_FIELDS
                and body.get("suggested_status") == TicketStatus.DONE
            ):
                body["suggested_status"] = TicketStatus.IN_PROGRESS
            body["status_reason"] = "; ".join(
                filter(None, (body.get("status_reason"), outcome.value))
            )
    if "no_ticket_reason" in envelope:
        body["no_ticket"] = True
        body["no_ticket_reason"] = envelope["no_ticket_reason"]
        body["untrusted"].append(UNTICKETED_UNTRUSTED_FIELD)
    return body


def post(body):
    if body.get("event") not in (*WEBHOOK_EVENTS, Event.TEST):
        return 0
    url, name, value = config()
    # Apply current safety metadata to cached legacy payloads as well as new ones.
    outgoing = body.copy()
    fields = (
        DIGEST_UNTRUSTED_FIELDS
        if body.get("schema") == DIGEST_SCHEMA
        else (
            *UNTRUSTED_FIELDS,
            UNTICKETED_UNTRUSTED_FIELD,
            *(field.value for field in PROTECTED_FIELDS),
        )
    )
    outgoing["untrusted"] = [field for field in fields if field in body]
    encoded = json.dumps(outgoing).encode()
    status = 0
    for _ in range(3):
        connection = None
        try:
            connection_type = (
                http.client.HTTPSConnection
                if url.scheme == "https"
                else http.client.HTTPConnection
            )
            connection = connection_type(url.hostname, url.port, timeout=5)
            connection.putrequest(
                "POST", (url.path or "/") + ("?" + url.query if url.query else "")
            )
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(encoded)))
            connection.putheader(name, value)
            connection.endheaders(encoded)
            status = connection.getresponse().status
            if 200 <= status < 300:
                break
        except (OSError, ValueError, http.client.HTTPException):
            status = 0
        finally:
            if connection:
                connection.close()
    return status


def bound_config():
    """Dedicated native receiver reference; preserve legacy callback config."""
    from native_resolver import private_read

    data = json.loads(private_read(BOUND_CONFIG))
    if set(data) != {
        "schema",
        "project",
        "environment",
        "purpose",
        "url",
        "header",
        "secret_file",
    } or (data["schema"], data["project"], data["environment"], data["purpose"]) != (
        "rex.bound-callback.v1",
        "skills",
        "local",
        "per-62-callback",
    ):
        raise ValueError("Invalid bound callback scope")
    url = urlsplit(data["url"])
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.password
        or (
            url.scheme == "http"
            and url.hostname not in ("127.0.0.1", "localhost", "::1")
        )
    ):
        raise ValueError("Invalid bound callback destination")
    if not isinstance(data["header"], str) or not re.fullmatch(
        r"[A-Za-z0-9-]{1,64}", data["header"]
    ):
        raise ValueError("Invalid bound callback header")
    secret = private_read(Path(data["secret_file"])).strip()
    if not secret or len(secret) > 8192 or b"\r" in secret or b"\n" in secret:
        raise ValueError("Invalid bound callback secret reference")
    return url, data["header"], secret.decode()


def send_bound_callback(key, body):
    """Send a callback and require an explicit durable receiver receipt.

    Legacy ``post`` deliberately keeps its HTTP status contract. The bound API
    is for the native runner, where a 2xx without durable acceptance is not an
    acknowledgement and must leave its outbox item pending.
    """
    key_hex = key.removeprefix("needs_input:") if isinstance(key, str) else ""
    if (
        not isinstance(key, str)
        or (key.startswith("needs_input:") and key_hex == key)
        or len(key_hex) != 64
        or any(char not in "0123456789abcdef" for char in key_hex)
    ):
        raise ValueError("Invalid callback delivery key")
    if body.get("delivery_key") != key:
        raise ValueError("Callback delivery key does not match body")
    native_rejected = (
        body.get("schema") == "rex.run.v1" and body.get("event") == "run_rejected"
    )
    if not native_rejected and body.get("event") not in (*WEBHOOK_EVENTS, Event.TEST):
        return False
    url, name, value = bound_config()
    outgoing = body.copy()
    fields = (
        DIGEST_UNTRUSTED_FIELDS
        if body.get("schema") == DIGEST_SCHEMA
        else (*UNTRUSTED_FIELDS, UNTICKETED_UNTRUSTED_FIELD)
    )
    if body.get("schema") == "rex.run.v1":
        fields = (*fields, "request")
    outgoing["untrusted"] = [field for field in fields if field in body]
    encoded = json.dumps(outgoing).encode()
    for _ in range(3):
        connection = None
        try:
            connection_type = (
                http.client.HTTPSConnection
                if url.scheme == "https"
                else http.client.HTTPConnection
            )
            connection = connection_type(url.hostname, url.port, timeout=5)
            connection.putrequest(
                "POST", (url.path or "/") + ("?" + url.query if url.query else "")
            )
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(encoded)))
            connection.putheader(name, value)
            connection.putheader("Idempotency-Key", key)
            connection.endheaders(encoded)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                continue
            try:
                receipt_value = json.loads(response.read(4096))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if (
                isinstance(receipt_value, dict)
                and receipt_value.get("accepted") is True
                and receipt_value.get("key") == key
            ):
                return True
        except (OSError, ValueError, http.client.HTTPException):
            continue
        finally:
            if connection:
                connection.close()
    return False


def delivery_key(envelope):
    cached = (envelope.get("body") or {}).get("delivery_key")
    if (
        isinstance(cached, str)
        and len(cached) == 64
        and all(c in "0123456789abcdef" for c in cached)
    ):
        return cached  # Retries, including pre-upgrade spools, keep the original key.
    identity = [
        envelope.get("task_id", ""),
        envelope["agent"],
        envelope.get("lineage", {}).get("agent_session_id")
        or envelope["data"]["session_id"],
        envelope["turn"],
        envelope.get("event", Event.RUN_FINISHED),
        envelope.get("kind", ""),
        envelope.get("status", "") if envelope.get("event") == Event.LINEAGE else "",
    ]
    if envelope.get("event") == Event.NEEDS_INPUT:
        identity.append(
            envelope.get("request_key") or request_identity(envelope["data"])
        )
    if "revision" in envelope:  # Appended only when set, so other keys are unchanged.
        identity.append(envelope["revision"])
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def deliver(path):
    rex.state_dir()
    try:
        envelope = json.loads(path.read_text())
    except FileNotFoundError:
        return True  # Another worker already delivered this spool.
    key = delivery_key(envelope)
    if envelope.get("event", Event.RUN_FINISHED) not in WEBHOOK_EVENTS:
        # Retire spools from older runtimes without waking a paid routine.
        receipt(Outcome.LOCAL_ONLY, key=key, event=envelope.get("event"))
        path.unlink(missing_ok=True)
        return None
    # A lock survives crashes without becoming a permanent failed-delivery claim.
    with os.fdopen(
        private_fd(rex.STATE / ("grokbot-lock-" + key), os.O_RDWR | os.O_CREAT), "r+"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sent = rex.STATE / ("grokbot-sent-" + key)
        if sent.exists():
            path.unlink(missing_ok=True)
            return True
        fields = DeliveryFields(
            key=key,
            event=envelope.get("event", Event.RUN_FINISHED),
            task_id=envelope.get("task_id", ""),
            agent_session_id=envelope.get("lineage", {}).get("agent_session_id")
            or envelope.get("data", {}).get("session_id", ""),
            rex_session=envelope.get("rex_session", ""),
            rex_block=envelope.get("rex_block", ""),
        )
        try:
            # Freeze payload on first attempt: retries preserve task metadata and text.
            if "body" not in envelope:
                envelope["body"] = payload(envelope)
                envelope["body"]["delivery_key"] = key
                write_spool(path, envelope)
            status = post(envelope["body"])
        except (OSError, ValueError):
            envelope["delivery_outcome"] = Outcome.CONFIG_INVALID
            write_spool(path, envelope)
            receipt(Outcome.CONFIG_INVALID, **fields)
            return False
        if 200 <= status < 300:
            try:
                os.close(private_fd(sent, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
            except FileExistsError:
                pass  # Another worker already recorded the accepted delivery.
            except Exception:
                path.unlink(missing_ok=True)
                try:
                    receipt(Outcome.DELIVERED, **fields, http_status=status)
                except Exception:  # noqa: BLE001, S110 - preserve the marker error after accepted delivery.
                    pass
                raise
            path.unlink(missing_ok=True)
            try:
                receipt(Outcome.DELIVERED, **fields, http_status=status)
            except Exception:  # noqa: BLE001, S110 - delivery is final; receipt errors must not cause another POST.
                pass
            return True
        envelope["delivery_outcome"] = Outcome.DELIVERY_FAILED
        write_spool(path, envelope)
        try:
            receipt(Outcome.DELIVERY_FAILED, **fields, http_status=status)
        except Exception:  # noqa: BLE001, S110 - the failed spool preserves retry state without a receipt.
            pass
        return False


def session_view(row: SessionState) -> SessionView:
    view = SessionView(
        id=row["id"],
        agent=row["agent"],
        task_id=row["task_id"],
        requester=row["requester"],
        status=row["status"],
        rex_session=row["rex_session"],
        rex_block=row["rex_block"],
    )
    if "updated_at" in row:
        view["updated_at"] = row["updated_at"]
    return view


def health() -> Health:
    """Bound historical output; retain every active session and actionable spool."""
    rex.state_dir()
    cleanup_orphan_temps()
    pending: list[DeliveryRecord] = []
    failed: list[DeliveryRecord] = []
    spools: dict[str, tuple[Path, Envelope]] = {}
    for path in rex.STATE.glob("grokbot-pending-*"):
        if path.suffix == ".tmp":
            continue
        try:
            envelope: Envelope = json.loads(path.read_text())
            if envelope.get("event", Event.RUN_FINISHED) not in WEBHOOK_EVENTS:
                continue
            key = delivery_key(envelope)
            if key not in spools and not (rex.STATE / ("grokbot-sent-" + key)).exists():
                spools[key] = (path, envelope)
        except (OSError, ValueError, KeyError, TypeError):
            pending.append(
                DeliveryRecord(spool=str(path), outcome=Outcome.SPOOL_INVALID)
            )
    # Stream the log; only pending-spool receipts and bounded history stay in memory.
    receipts: dict[str, DeliveryRecord] = {}
    history: OrderedDict[str, DeliveryRecord] = OrderedDict()
    started: deque[DeliveryRecord] = deque(maxlen=STATUS_HISTORY_LIMIT)
    for line in receipt_lines():
        try:
            row: DeliveryRecord = json.loads(line)
            if row.get("outcome") == Outcome.STARTED:
                started.append(row)
            key = row.get("key")
            if not key:
                continue
            if key in spools:
                receipts[key] = row
            else:
                history.pop(key, None)
                if (
                    row.get("outcome")
                    in (Outcome.DELIVERY_FAILED, Outcome.CONFIG_INVALID)
                    and row.get("event", Event.RUN_FINISHED) in WEBHOOK_EVENTS
                    and not (rex.STATE / ("grokbot-sent-" + key)).exists()
                ):
                    history[key] = row
                    if len(history) > STATUS_HISTORY_LIMIT:
                        history.popitem(last=False)
        except (ValueError, AttributeError):
            continue
    for key, (path, envelope) in spools.items():
        row = receipts.get(key, {})
        item = DeliveryRecord(
            key=key,
            spool=str(path),
            event=envelope.get("event", Event.RUN_FINISHED),
            agent_session_id=envelope.get("lineage", {}).get("agent_session_id")
            or envelope.get("data", {}).get("session_id", ""),
            task_id=envelope.get("task_id", ""),
            rex_session=envelope.get("rex_session", ""),
            rex_block=envelope.get("rex_block", ""),
            outcome=row.get(
                "outcome", envelope.get("delivery_outcome", Outcome.PENDING)
            ),
        )
        (
            failed
            if item["outcome"] in (Outcome.DELIVERY_FAILED, Outcome.CONFIG_INVALID)
            else pending
        ).append(item)
    failed.extend(history.values())
    with database() as db:
        sessions: list[SessionState] = [
            json.loads(row[0]) for row in db.execute("SELECT record FROM sessions")
        ]
    active = [
        row for row in sessions if row["status"] in (Status.RUNNING, Status.WAITING)
    ]
    inactive = sorted(
        (
            row
            for row in sessions
            if row["status"] not in (Status.RUNNING, Status.WAITING)
        ),
        key=lambda row: row.get("updated_at", ""),
    )[-STATUS_HISTORY_LIMIT:]
    by_key = {row["key"]: row for row in sessions}
    local_sessions = []
    for session in active + inactive:
        view = session_view(session)
        view.update(turn_id=session["turn"], lineage=lineage(session, by_key))
        local_sessions.append(view)
    return Health(
        pending=pending,
        failed=failed,
        running=[session_view(row) for row in active],
        started=list(started),
        sessions=local_sessions,
    )


def retry():
    rex.state_dir()
    cleanup_orphan_temps()
    results = []
    for path in rex.STATE.glob("grokbot-pending-*"):
        if path.suffix == ".tmp":
            continue
        try:
            results.append(deliver(path))
        except (OSError, ValueError, KeyError, TypeError):
            results.append(False)
    return RetryResult(delivered=results.count(True), failed=results.count(False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("test", "doctor", "deliver", "status", "retry")
    )
    parser.add_argument("path", nargs="?")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "deliver":
            if not args.path:
                parser.error("deliver requires a spool path")
            deliver(Path(args.path))
            return 0
        if args.action in ("status", "retry"):
            result = health() if args.action == "status" else retry()
            print(json.dumps(result, indent=None if args.json else 2))
            return int(args.action == "retry" and bool(result.get("failed")))
        config()
        if args.action == "doctor":
            print("Callback config OK (owned file, mode 600)")
            return 0
        metadata = git_metadata(os.getcwd())
        status = post(
            TestPayload(
                event=Event.TEST,
                task_id=os.environ.get("GROKBOT_TASK_ID")
                or f"{metadata['repo'] or os.getcwd()}:{metadata['branch']}",
                requester=os.environ.get("GROKBOT_CALLBACK", ""),
                untrusted=["task_id"],
            )
        )
        print(f"HTTP {status}" if status else "HTTP request failed")
        return 0 if 200 <= status < 300 else 1
    except (OSError, ValueError):
        receipt(Outcome.CONFIG_INVALID)
        if args.action != "deliver":
            print(
                "Callback config missing or invalid; require an owned file with mode 600",
                file=sys.stderr,
            )
        return 1


if __name__ == "__main__":
    sys.exit(main())
