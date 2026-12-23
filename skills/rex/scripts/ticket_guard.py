#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Block bot and Rex Claude Code runs that have no valid Linear ticket record.

Dinesh verifies the issue in Linear and writes
~/.local/state/agent-tickets/<GROKBOT_TASK_ID>.json. This only reads that file:
no network and no token. It is a guardrail, not a sandbox: a process running as
the same user can write the record.

In review runs (GROKBOT_REVIEW, GROKBOT_REVIEW_OUTPUT) PreToolUse also limits the
file tools to the review output directory. Bash and MCP tools are not covered.

Unticketed runs (GROKBOT_NO_TICKET, set by rex-run --no-ticket) need no record.
PreToolUse denies the file tools, asks before a shell command, and allows only
Linear reads and issue creation among MCP tools. It also denies new worktrees and
remote triggers. Setting the marker by hand grants no edit rights, but it does
skip the ticket check.

The installed hook command runs this only for enforced sessions, after a shell
pre-check on ENFORCING_ENV, so a broken runtime cannot block other sessions.
"""

import json
import math
import os
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import IntEnum, StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from agent_types import HookEvent

TICKET_ENV = "GROKBOT_TICKET"
TICKET_URL_ENV = "GROKBOT_TICKET_URL"
NO_TICKET_ENV = "GROKBOT_NO_TICKET"
NO_TICKET_REASON_ENV = "GROKBOT_NO_TICKET_REASON"
ENFORCING_ENV = ("GROKBOT_CALLBACK", "GROKBOT_TASK_ID", "REX_BLOCK", NO_TICKET_ENV)
MAX_AGE_ENV = "GROKBOT_TICKET_MAX_AGE_HOURS"
REVIEW_ENV = "GROKBOT_REVIEW"
REVIEW_OUTPUT_ENV = "GROKBOT_REVIEW_OUTPUT"
# Under $HOME: hooks, settings, the installed runtime and launcher, and ticket records.
GUARD_STATE_DIRS = (
    ".claude",
    ".agents",
    ".local/bin",
    ".local/share/agent-tooling",
    ".local/state/agent-tickets",
)
DEFAULT_MAX_AGE_HOURS = 24.0
CLOCK_SKEW = timedelta(minutes=5)
VERIFIER = "dinesh"
LINEAR_HOST = "linear.app"
LINEAR_WORKSPACE = "clzmj"
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")


class TeamKey(StrEnum):
    """Linear teams whose issues may drive a run."""

    ISABEL = "ISA"
    MULTIPLICA = "MUL"
    ACTUAL_ENGINEERING = "AE"
    PERSONAL = "PER"


ISSUE_ID = re.compile(rf"(?:{'|'.join(TeamKey)})-[1-9][0-9]*")


class TicketStatus(StrEnum):
    """Linear workflow status names, the same in every team."""

    BACKLOG = "Backlog"
    TODO = "Todo"
    IN_PROGRESS = "In Progress"
    DONE = "Done"
    CANCELED = "Canceled"
    DUPLICATE = "Duplicate"


class TicketLabel(StrEnum):
    """Linear has no blocked status, so blocked is a label."""

    BLOCKED = "Blocked"


CLOSED = (TicketStatus.DONE, TicketStatus.CANCELED, TicketStatus.DUPLICATE)


class FileTool(StrEnum):
    """Claude Code tools that write files."""

    WRITE = "Write"
    EDIT = "Edit"
    MULTI_EDIT = "MultiEdit"
    NOTEBOOK_EDIT = "NotebookEdit"


class ShellTool(StrEnum):
    """Tools that run commands, which can write files."""

    BASH = "Bash"
    MONITOR = "Monitor"
    POWERSHELL = "PowerShell"


# Built-in tools that change the repository or start work outside this session.
UNTICKETED_DENIED_TOOLS = ("EnterWorktree", "RemoteTrigger")
LINEAR_TOOL = re.compile(r"mcp__(?:claude_ai_Linear|linear|linear-server)__(\w+)")
# Exact names: the claude.ai connector's, then the linear.app server's.
LINEAR_READ_TOOLS = frozenset(
    """
    AggregateInitiatives AggregateProjects CheckTriageResponsibility
    DescribeEntityTypes ExtractImages GetCurrentUser GetProjectUpdateDraft
    GetRiskAssessment ListAutomationRepositories ListAutomations ListCycles
    ListDocumentTemplates ListDocuments ListEligibleTeamsForSkillSharing
    ListInboxNotifications ListInitiativeLabels ListInitiativeUpdates
    ListInitiativeViews ListInitiativesInView ListIssueLabels ListIssueTemplates
    ListIssueViews ListIssues ListProjectLabels ListProjectTemplates
    ListProjectUpdates ListProjectViews ListProjects ListReleaseNotes
    ListReleasePipelines ListReleases ListReviewCriteria ListTeamMembers
    ListTeamResources ListTeams ListUserSkills ListUsers ListWorkspaceResources
    QueryInitiativeActivity QueryIssueActivity QueryProjectActivity ReadFile
    ReadSkillGuide RetrieveEntities SearchDocumentation SearchEntities
    SuggestDocumentProperties SuggestIconProperties SuggestInitiativeProperties
    SuggestIssueProperties SuggestProjectProperties SuggestReleaseProperties
    ViewImage
    extract_images get_attachment get_document get_issue get_issue_status
    get_milestone get_project get_team get_user list_comments list_cycles
    list_documents list_issue_labels list_issue_statuses list_issues
    list_milestones list_project_labels list_projects list_teams list_users
    search_documentation
    """.split()
)
LINEAR_CREATE_ISSUE_TOOLS = ("CreateIssue", "create_issue")
LINEAR_SAVE_ISSUE = "save_issue"  # Creates without an issue id, updates with one.
ISSUE_ID_KEYS = ("id", "issueId", "issue_id", "identifier")


class Decision(StrEnum):
    """PreToolUse permission decisions this guard makes; it never allows."""

    DENY = "deny"
    ASK = "ask"


class Refusal(IntEnum):
    """rex-run exit codes; 2 stays argparse's usage error."""

    BAD_TASK_ID = 3
    NO_RECORD = 4
    BAD_RECORD = 5
    WRONG_TASK = 6
    CLOSED_STATUS = 7
    STALE = 8
    NO_TICKET_ENV = 9
    TICKET_MISMATCH = 10
    BAD_TICKET = 11
    BAD_MODEL = 12
    BAD_PATH = 13
    REX_FAILED = 14


class TicketError(Exception):
    def __init__(self, refusal: Refusal, message: str):
        super().__init__(message)
        self.refusal = refusal


@dataclass(frozen=True, slots=True)
class Ticket:
    task_id: str
    id: str
    url: str
    status: TicketStatus
    verified_at: datetime


def issue_id(value: str) -> str | None:
    """The identifier from "PER-7" or a linear.app/clzmj issue URL."""
    value = value.strip()
    if ISSUE_ID.fullmatch(value):
        return value
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme != "https" or url.hostname != LINEAR_HOST:
        return None
    match url.path.split("/")[1:]:
        case [workspace, "issue", identifier, *_] if workspace == LINEAR_WORKSPACE:
            return identifier if ISSUE_ID.fullmatch(identifier) else None
    return None


def record_path(task_id: str) -> Path:
    return Path.home() / ".local/state/agent-tickets" / f"{task_id}.json"


def max_age(environment: Mapping[str, str]) -> timedelta:
    try:
        hours = float(environment.get(MAX_AGE_ENV, DEFAULT_MAX_AGE_HOURS))
    except ValueError:
        hours = DEFAULT_MAX_AGE_HOURS
    return timedelta(
        hours=min(hours, DEFAULT_MAX_AGE_HOURS)
        if math.isfinite(hours) and hours > 0
        else 0
    )


def read_private(path: Path) -> str:
    """Text of a regular, non-symlink, owner-only file of this user, else PermissionError."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor) as stream:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError(path)
        return stream.read()


def load(
    task_id: str, environment: Mapping[str, str] = os.environ, *, current: bool = True
) -> Ticket:
    """The verified ticket for a task, or TicketError. `current` also requires it open and fresh."""
    if not TASK_ID.fullmatch(task_id):
        raise TicketError(
            Refusal.BAD_TASK_ID, "GROKBOT_TASK_ID is not a usable task id"
        )
    path = record_path(task_id)
    try:
        record = json.loads(read_private(path))
    except FileNotFoundError:
        raise TicketError(
            Refusal.NO_RECORD,
            f"no ticket record at {path}; Dinesh must verify the ticket first",
        ) from None
    except (OSError, ValueError, RecursionError):
        raise TicketError(
            Refusal.BAD_RECORD,
            f"invalid ticket record {path}: must be your own owner-only file such as 0600 (no symlink) holding JSON",
        ) from None
    try:
        if record["task_id"] != task_id:
            raise TicketError(
                Refusal.WRONG_TASK, f"ticket record {path} is for another task id"
            )
        status = TicketStatus(record["status"])
        verified_at = datetime.fromisoformat(record["verified_at"])
        identifier, url = record["ticket_id"], record["ticket_url"]
        if (
            verified_at.tzinfo is None
            or record["verified_by"] != VERIFIER
            or not ISSUE_ID.fullmatch(identifier)
            or not url.startswith("https://")
            or issue_id(url) != identifier
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise TicketError(
            Refusal.BAD_RECORD,
            f"invalid ticket record {path}: missing or malformed fields",
        ) from None
    if current and status in CLOSED:
        raise TicketError(Refusal.CLOSED_STATUS, f"ticket status is {status.value}")
    age = datetime.now(UTC) - verified_at
    limit = max_age(environment)
    if current and (age >= limit or age < -CLOCK_SKEW):
        raise TicketError(
            Refusal.STALE,
            f"ticket verification is older than {limit} or in the future; ask Dinesh to verify again",
        )
    return Ticket(task_id, identifier, url, status, verified_at)


def enforced(environment: Mapping[str, str] = os.environ) -> bool:
    """Bot runs and Rex panes; plain terminals outside Rex are left alone."""
    return any(environment.get(name) for name in ENFORCING_ENV)


def session_ticket(
    environment: Mapping[str, str] = os.environ, *, current: bool = True
) -> Ticket:
    """The record must be valid and this session must have been launched with it."""
    task_id = environment.get("GROKBOT_TASK_ID", "")
    if not task_id:
        raise TicketError(Refusal.NO_TICKET_ENV, "GROKBOT_TASK_ID is not set")
    ticket = load(task_id, environment, current=current)
    launched = issue_id(environment.get(TICKET_ENV, ""))
    if not launched:
        raise TicketError(Refusal.NO_TICKET_ENV, f"{TICKET_ENV} is not set")
    if launched != ticket.id:
        raise TicketError(
            Refusal.TICKET_MISMATCH, "GROKBOT_TICKET does not match the ticket record"
        )
    return ticket


def _specific(event: HookEvent, **fields: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event.value, **fields}}


def hook(event: object, environment: Mapping[str, str] = os.environ) -> dict | None:
    """Hook output, or None to stay out of the way (never grants permission)."""
    if event not in (
        HookEvent.SESSION_START,
        HookEvent.USER_PROMPT_SUBMIT,
        HookEvent.PRE_TOOL_USE,
    ):
        return None
    event = HookEvent(event)
    if environment.get(NO_TICKET_ENV):
        if event == HookEvent.SESSION_START:
            return _specific(
                event,
                additionalContext="Unticketed planning or diagnosis run: do not edit "
                "files. Create Linear issues only when Carlos asks.",
            )
        return None
    try:
        ticket = session_ticket(environment)
    except TicketError as error:
        reason = f"Blocked: this run has no valid Linear ticket ({error}). Start it with rex-run."
        if event == HookEvent.USER_PROMPT_SUBMIT:
            return {"decision": "block", "reason": reason}
        if event == HookEvent.PRE_TOOL_USE:
            return _specific(
                event, permissionDecision=Decision.DENY, permissionDecisionReason=reason
            )
        return _specific(event, additionalContext=reason)
    if event == HookEvent.SESSION_START:
        return _specific(
            event, additionalContext=f"Linear ticket for this run: {ticket.url}"
        )
    return None


def _folded(path: str | Path) -> Path:
    return Path(str(path).casefold())


def overlaps(first: str | Path, second: str | Path) -> bool:
    """Either path equals or contains the other, ignoring case. Pass resolved paths."""
    one, other = _folded(first), _folded(second)
    return one.is_relative_to(other) or other.is_relative_to(one)


def unsafe_review_output(directory: Path) -> bool:
    """$HOME, / or any parent of them, or anything overlapping guard state.

    Case is ignored, as on APFS ~/.CLAUDE is ~/.claude. On a case-sensitive volume
    this only refuses more.
    """
    output = os.path.realpath(directory)
    home = Path(os.path.realpath(Path.home()))
    if _folded(home).is_relative_to(_folded(output)):
        return True
    # A guard directory may itself be a symlink (dotfile managers): check both ends.
    return any(
        overlaps(output, guard)
        for name in GUARD_STATE_DIRS
        for guard in (home / name, os.path.realpath(home / name))
    )


def review_refusal(data: Mapping, environment: Mapping[str, str]) -> str | None:
    """Why a review run may not make this tool call, or None. Raises on malformed input."""
    output = environment.get(REVIEW_OUTPUT_ENV, "")
    if not output and environment.get(REVIEW_ENV) != "1":
        return None
    tool = data["tool_name"]
    if tool not in tuple(FileTool):
        return None
    if not output:
        return "Blocked: this review run may not write files."
    key = "notebook_path" if tool == FileTool.NOTEBOOK_EDIT else "file_path"
    target = data["tool_input"][key]
    # DIR is not resolved: rex-run exports it resolved, so swapping it for a symlink gains nothing.
    allowed = Path(os.path.normpath(output))
    if unsafe_review_output(allowed):
        return f"Blocked: {REVIEW_OUTPUT_ENV} may not be $HOME, / or hold guard state."
    # ".." can be applied before or after following a symlink; both results must be inside.
    if os.path.isabs(target) and all(
        Path(os.path.realpath(path)).is_relative_to(allowed)
        for path in (target, os.path.normpath(target))
    ):
        return None
    return f"Blocked: this review run may only write under {allowed}."


def creates_issue(tool_input: object) -> bool:
    """A save_issue call that can only make a new issue."""
    return (
        isinstance(tool_input, dict)
        and bool(tool_input.get("team"))
        and bool(tool_input.get("title"))
        and not any(key in tool_input for key in ISSUE_ID_KEYS)
    )


def unticketed_decision(data: Mapping) -> tuple[Decision, str] | None:
    """PreToolUse (decision, reason) for an unticketed run, or None to stay out."""
    tool = data["tool_name"]
    if tool in tuple(FileTool):
        return Decision.DENY, "Blocked: an unticketed run may not edit files."
    if tool in tuple(ShellTool):
        return (
            Decision.ASK,
            "Unticketed run: approve only commands that change nothing.",
        )
    if tool in UNTICKETED_DENIED_TOOLS or data.get("tool_input", {}).get("isolation"):
        return Decision.DENY, f"Blocked: an unticketed run may not use {tool} this way."
    if not tool.startswith("mcp__"):
        return None
    if match := LINEAR_TOOL.fullmatch(tool):
        name = match[1]
        if (
            name in LINEAR_READ_TOOLS
            or name in LINEAR_CREATE_ISSUE_TOOLS
            or (name == LINEAR_SAVE_ISSUE and creates_issue(data.get("tool_input")))
        ):
            return None
    return (
        Decision.DENY,
        "Blocked: an unticketed run may only read Linear and create Linear issues.",
    )


def main() -> int:
    if not enforced():
        return 0
    try:
        data = json.load(sys.stdin)
        event = data.get("hook_event_name")
        output = hook(event)
        if not output and event == HookEvent.PRE_TOOL_USE:
            decision = None
            if os.environ.get(NO_TICKET_ENV):
                decision = unticketed_decision(data)
            elif reason := review_refusal(data, os.environ):
                decision = Decision.DENY, reason
            if decision:
                output = _specific(
                    HookEvent.PRE_TOOL_USE,
                    permissionDecision=decision[0],
                    permissionDecisionReason=decision[1],
                )
        if output:
            print(json.dumps(output))
        return 0
    except Exception as error:  # noqa: BLE001 - exit 2 blocks; any other failure code would let the run through.
        print(f"Ticket guard failed closed: {type(error).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
