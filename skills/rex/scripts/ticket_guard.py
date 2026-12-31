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
file tools to the review output directory, and refuses Bash and Monitor commands
that name a Docker or Podman Compose project other than the run's own. MCP tools
are not covered.

In other ticketed runs PreToolUse limits the file tools to the directories in
GROKBOT_WRITE_ROOTS, set by rex-run. Bash is limited by run_sandbox's settings.

Unticketed runs (GROKBOT_NO_TICKET, set by rex-run --no-ticket) need no record.
PreToolUse denies the file tools, asks before a shell command unless read_only
recognises a Bash command (in bypassPermissions mode no Bash command gets a
decision), and allows only Linear reads and issue creation among MCP tools. It
also denies new worktrees and remote triggers. Setting the marker by hand grants
no edit rights, but it does skip the ticket check.

The installed hook command runs this only for enforced sessions, after a shell
pre-check on ENFORCING_ENV, so a broken runtime cannot block other sessions.
"""

import json
import math
import os
import re
import shlex
import stat
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import IntEnum, StrEnum
from itertools import takewhile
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
WRITE_ROOTS_ENV = "GROKBOT_WRITE_ROOTS"  # JSON list of resolved directories.
RUN_DIR_ENV = "GROKBOT_RUN_DIR"  # For DONE.md and QUESTION.md.
BRIEF_ENV = "GROKBOT_BRIEF"
# JSON list of what rex-run found at launch that the file tools may not write: the hooks
# and config of the git directories, and what instruction links point at.
GUARDED_ENV = "GROKBOT_GUARDED_PATHS"
# Under $HOME: hooks, settings, the installed runtime and launcher, and ticket records.
GUARD_STATE_DIRS = (
    ".claude",
    ".claude.json",
    ".codex",
    ".agents",
    ".local/bin",
    ".local/share/agent-tooling",
    ".local/state/agent-tickets",
    ".local/state/agent-runtime",
)
DEFAULT_MAX_AGE_HOURS = 24.0
CLOCK_SKEW = timedelta(minutes=5)
# A review naming another Compose project could `down -v` the reviewed run's volumes.
# A guard against accidents, not a sandbox.
COMPOSE_ENV = "COMPOSE_PROJECT_NAME"
SHELL_PUNCTUATION = "();<>|&`\n"
COMMAND_BREAKS = frozenset(";|&()`\n")  # Redirections stay inside their command.
# Words that may stand before a command, with its assignments and flags.
COMMAND_PREFIXES = frozenset(
    "! { builtin command do elif else exec if nohup then time until while".split()
)
# Commands whose later words still count: they run another after arguments of their
# own, or every argument names a variable (`export A B=1`).
WRAPPERS = frozenset(
    "env nice sudo timeout xargs declare export function local readonly typeset "
    "unset".split()
)
# `export -n` stops a variable reaching child processes, like `unset`.
UNEXPORT_FLAG = re.compile(r"-[a-zA-Z]*n[a-zA-Z]*")
# Without a value these can shadow the variable as unset in a function (or `+x` it).
# Commands are read one at a time, so a top-level bare `declare` is refused too.
DECLARATIONS = frozenset(("declare", "typeset", "local", "readonly"))
PRINT_FLAG = re.compile(r"-[a-zA-Z]*[pfF][a-zA-Z]*")
# Quoted or escaped text (`literal`), or a redirection: its descriptor, operator and
# `target`. `<(` and `>(` run a command, so they are left alone.
_LITERAL = r"""'[^']*'|"(?:\\.|[^"\\])*"|\\."""
REDIRECT = re.compile(
    rf"(?P<literal>{_LITERAL})"
    r"|(?:(?<![^\s;|&()<>])\d+)?(?:&>>?|<<<|<<-?|>>|>\||>&|<&|<>|>|<)(?!\()"
    rf"""[ \t]*(?P<target>(?:{_LITERAL}|[^\s;|&()<>`'"\\])*)""",
    re.DOTALL,
)
SHELL_NAMES = frozenset({"bash", "sh", "zsh"})
SHELL_COMMAND_FLAG = re.compile(r"-[a-zA-Z]*c[a-zA-Z]*")  # -c, -lc, -ceu
ENV_SPLIT_FLAG = re.compile(
    r"-[a-zA-Z]*S|--split-string"
)  # The script is the next word.
ENV_SPLIT_VALUE = re.compile(r"-[a-zA-Z]*?S(.+)|--split-string=(.+)", re.DOTALL)
BACKTICK_BODY = re.compile(r"`([^`]*)`")  # Runs in a shell even inside double quotes.
ENV_CLEARS = re.compile(r"-|-[0v]*i[0v]*|--ignore-environment")
SUDO_KEEPS_ENV = re.compile(
    r"-[A-Za-z]*E[A-Za-z]*|--preserve-env"
)  # -E, or all of them
PROJECT_FLAGS = ("-p", "--project-name")
CONTAINER_ENGINES = frozenset(("docker", "podman"))
COMPOSE_COMMANDS = frozenset(("docker-compose", "podman-compose"))
# An unparseable command is refused only if its text holds one; "compose" covers COMPOSE_.
CONTAINER_TOKEN = re.compile("docker|podman|compose", re.IGNORECASE)
# Compose options before the subcommand whose value is the next word.
COMPOSE_VALUE_FLAGS = frozenset(
    "-f --file --profile --env-file --project-directory --ansi --parallel --progress".split()
)
# `exec` and `run` options whose value is the next word; the service follows them.
CONTAINER_VALUE_FLAGS = frozenset(
    "-e --env -u --user -w --workdir --index --name --entrypoint -l --label -v --volume".split()
)
CONTAINER_COMMANDS = ("exec", "run")
PUBLISH_FLAGS = ("-p", "--publish")  # Of `run`; to `exec`, -p is the project.
VERIFIER = "dinesh"
LINEAR_HOST = "linear.app"
LINEAR_WORKSPACE = "clzmj"
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")


# A Linear team key, then the issue number. Any team in the workspace may drive a
# run; the verified record is what says the ticket is real.
ISSUE_ID = re.compile(r"[A-Z][A-Z0-9]{1,9}-[1-9][0-9]*")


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
    MULTI_EDIT = "MultiEdit"  # Only in older Claude Code releases.
    NOTEBOOK_EDIT = "NotebookEdit"


class ShellTool(StrEnum):
    """Tools that run commands, which can write files."""

    BASH = "Bash"
    MONITOR = "Monitor"
    POWERSHELL = "PowerShell"


class PermissionMode(StrEnum):
    """Hook input permission_mode values this guard treats differently."""

    BYPASS_PERMISSIONS = "bypassPermissions"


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
    UNSUPPORTED_PROFILE = 15
    QUARANTINED = 16
    PROTECTED_UNACCEPTED = 17
    NO_SANDBOX = 18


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
        context = f"Linear ticket for this run: {ticket.url}"
        if environment.get(WRITE_ROOTS_ENV) and not is_review(environment):
            context += _write_limits(
                write_roots(environment), environment.get(RUN_DIR_ENV, "")
            )
        return _specific(event, additionalContext=context)
    return None


def _listed(paths: list[Path]) -> str:
    return ", ".join(map(str, paths))


# What a run may not change in a checkout: run_sandbox denies Bash, and root_refusal the
# file tools, so keep the one list. It is the agent instruction files, and what Claude
# Code's sandbox protects in the worktree. On Linux that also puts a device file at each
# missing one of the latter while a command runs, which makes git add -A and a rebase
# fail.
# The instruction files and the agent configuration directories, with all under them,
# are protected at any depth and in any case. The rest are paths from the top.
INSTRUCTION_FILES = ("CLAUDE.md", "AGENTS.md", "CLAUDE.local.md", "AGENTS.override.md")
INSTRUCTION_NAMES = frozenset(name.casefold() for name in INSTRUCTION_FILES)
CONFIG_DIRS = (".claude", ".codex", ".agents")
ANY_DEPTH = INSTRUCTION_FILES + CONFIG_DIRS
ANY_DEPTH_NAMES = frozenset(name.casefold() for name in ANY_DEPTH)
# Installed packages bring their own instruction files; these are not searched for them.
UNSEARCHED_DIRS = frozenset((".git", ".venv", "node_modules"))
PROTECTED = ANY_DEPTH + tuple(
    """
    .bash_profile .bashrc .gitconfig .gitmodules .idea .mcp.json .profile .ripgreprc
    .vscode .zprofile .zshrc
    """.split()
)


def is_protected(name: str) -> bool:
    """Whether a path from the top of a checkout is one a run may not change.

    Casefold it first, except for ANY_DEPTH, which is found in any case. What the
    instruction files import is protected too: see run_sandbox.find_imports.
    """
    if ANY_DEPTH_NAMES.intersection(name.casefold().split("/")):
        return True
    return any(name == path or name.startswith(f"{path}/") for path in PROTECTED)


def _changes_protected(target: str, root: Path) -> bool:
    """Whether writing target changes a protected path of the checkout at root.

    Case is ignored. The name may be a link, so it is tried below each parent that is
    the root by any name; or it may lead to one, so it is tried with links followed.
    """
    normal = Path(os.path.normpath(target))
    top = _folded(root)
    paths = [_folded(os.path.realpath(path)) for path in (normal, target)]
    paths += [
        top / _folded(normal.relative_to(parent))
        for parent in normal.parents
        if _folded(os.path.realpath(parent)) == top
    ]
    for path in paths:
        if path.is_relative_to(top):
            name = path.relative_to(top).as_posix()
            if is_protected(name):
                return True
    # What a protected link points at, which Bash is denied too.
    return any(
        paths[1].is_relative_to(_folded(os.path.realpath(root / name)))
        for name in PROTECTED
    )


PROTECTED_LIMITS = (
    " The editor and shell settings in the worktree and added directories (.mcp.json, "
    ".vscode, .gitmodules, .zshrc and similar) are protected, and so are, at any depth, "
    "every .claude, .codex and .agents directory, CLAUDE.md, CLAUDE.local.md, AGENTS.md "
    "and AGENTS.override.md, and every file that the instructions name with @path, in "
    "code or not. Bash, Edit "
    "and Write cannot write them, so a merge, rebase or "
    "checkout that changes one fails or stops half way: undo it with git merge --abort or "
    "git rebase --abort, and say in DONE.md that a person has to do it. After Claude Code "
    "exits they are put back on disk as in the branch HEAD, and new ones are removed. A "
    "commit that changes one is kept, but reported for the review to accept or reject, "
    "so make one only if the ticket asks for it."
)
MACOS_LIMITS = (
    " gh pr, gh api, gh run list|view|watch, glab mr, glab api and glab ci "
    "list|status|trace need the same; pass long text from a file, with gh --body-file "
    "or glab --description-file. Give mktemp a template under $TMPDIR."
)
LINUX_LIMITS = (
    " Those that do not exist show up as device files while a command runs. git "
    "ignores them, but a formatter or linter run on the whole tree can fail on them: "
    "pass it the files from git ls-files."
)


def _write_limits(roots: list[Path], run_dir: str) -> str:
    # A run launched before rex-run exported its run directory has none.
    own = f"Write DONE.md and QUESTION.md in {run_dir}. " if run_dir else ""
    return (
        f"\nThis run may write only under: {_listed(roots)}. The last one is your "
        "scratch directory; $TMPDIR is in it, so use no other temporary directory. "
        f"{own}Delete QUESTION.md once it is answered. Bash is sandboxed to the same "
        "directories, and caches and tool installs go to the scratch directory. "
        "git push, git fetch and docker compose need to leave the sandbox: run each "
        "alone from the worktree, without cd, git -C, redirection or command "
        "substitution. Instead of git pull, use git fetch and then merge or rebase."
        + PROTECTED_LIMITS
        + (MACOS_LIMITS if sys.platform == "darwin" else LINUX_LIMITS)
    )


def _folded(path: str | Path) -> Path:
    return Path(str(path).casefold())


def overlaps(first: str | Path, second: str | Path) -> bool:
    """Either path equals or contains the other, ignoring case. Pass resolved paths."""
    one, other = _folded(first), _folded(second)
    return one.is_relative_to(other) or other.is_relative_to(one)


def unsafe_write_root(directory: Path) -> bool:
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


def is_review(environment: Mapping[str, str]) -> bool:
    return bool(
        environment.get(REVIEW_OUTPUT_ENV) or environment.get(REVIEW_ENV) == "1"
    )


def _written_path(data: Mapping) -> str:
    """The path a FileTool call writes."""
    notebook = data["tool_name"] == FileTool.NOTEBOOK_EDIT
    return data["tool_input"]["notebook_path" if notebook else "file_path"]


def _is_inside(target: str, directory: Path) -> bool:
    """Whether writing target changes a file under directory, which must be resolved.

    ".." can be applied before or after following a symlink; both results must be inside.
    """
    return os.path.isabs(target) and all(
        Path(os.path.realpath(path)).is_relative_to(directory)
        for path in (target, os.path.normpath(target))
    )


def write_roots(environment: Mapping[str, str]) -> list[Path]:
    """The directories a ticketed run may write under. Raises if they are unusable."""
    roots = json.loads(environment[WRITE_ROOTS_ENV])
    if not isinstance(roots, list) or not roots or not all(map(os.path.isabs, roots)):
        raise ValueError(WRITE_ROOTS_ENV)
    return [Path(root) for root in roots]


def root_refusal(data: Mapping, environment: Mapping[str, str]) -> str | None:
    """Why a ticketed run may not write this file, or None. Raises on malformed input."""
    # shortcut: a run started before rex-run exported the roots has none, and is not
    # limited. Fail closed here once every machine has reinstalled for over 24 hours.
    if WRITE_ROOTS_ENV not in environment:
        return None
    target, roots = _written_path(data), write_roots(environment)
    # A planted hook or config would run outside the sandbox at the next git push.
    if ".git" in _folded(os.path.realpath(target)).parts:
        return f"Blocked: {target} is git data; change it with git commands."
    # A separate git directory need not be called .git.
    written = [
        _folded(os.path.realpath(path)) for path in (target, os.path.normpath(target))
    ]
    for entry in json.loads(environment.get(GUARDED_ENV) or "[]"):
        guarded = _folded(os.path.realpath(entry))
        if any(path.is_relative_to(guarded) for path in written):
            return f"Blocked: {target} is git hooks, git config or agent instructions."
    # Question escalation reads it for what the run was asked to do.
    brief = environment.get(BRIEF_ENV)
    if brief and _folded(os.path.realpath(target)) == _folded(os.path.realpath(brief)):
        return f"Blocked: {target} is this run's brief."
    # Claude Code would load it, or run what it names, outside the sandbox.
    if any(_changes_protected(target, root) for root in roots):
        return (
            f"Blocked: {target} is protected: a ticketed run may not change Claude Code, "
            "editor or shell settings, or agent instruction files."
        )
    if any(_is_inside(target, root) for root in roots):
        return None
    return (
        f"Blocked: {target} is outside the directories this run may write to "
        f"(absolute paths only): {_listed(roots)}."
    )


def _without_redirects(command: str) -> str:
    """The command text without redirections.

    Done before splitting into words, which loses the quotes and spacing that tell
    `>log` from `">"` and `2>x` from `2 >x`. A target that runs a command stays.
    """

    def strip(match: re.Match) -> str:
        if match["literal"]:
            return match[0]
        target = match["target"]
        return f" {target} " if "$(" in target or "`" in target else " "

    return REDIRECT.sub(strip, command)


def shell_commands(command: str) -> list[list[str]]:
    """The words of each command in a line or script. Raises if quotes don't close."""
    lexer = shlex.shlex(
        _without_redirects(command.replace("\\\n", " ")),
        posix=True,
        punctuation_chars=SHELL_PUNCTUATION,
    )
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    commands: list[list[str]] = [[]]
    for word in lexer:
        if set(word) <= COMMAND_BREAKS:
            commands.append([])
        else:
            commands[-1].append(word)
    return [words for words in commands if words]


def _compose_projects(words: list[str]) -> list[str]:
    """The projects named by the flags of a `docker compose` call's words."""
    named = []
    subcommand = None
    rest = iter(words)
    for word in rest:
        flag, joined, value = word.partition("=")
        if subcommand == "run" and flag in PUBLISH_FLAGS:
            if not joined:
                next(rest, None)
        elif flag in PROJECT_FLAGS:
            named.append(value if joined else next(rest, ""))
        elif word.startswith("-p") and subcommand != "run":
            named.append(word[2:])
        elif word.startswith("-"):
            takes = (
                CONTAINER_VALUE_FLAGS
                if subcommand in CONTAINER_COMMANDS
                else COMPOSE_VALUE_FLAGS
            )
            if word in takes:
                next(rest, None)
        elif subcommand is None:
            subcommand = word
        elif subcommand in CONTAINER_COMMANDS:
            break  # The service: what follows is the container's own command.
    return named


def _quoted_commands(words: list[str], names: list[str]) -> Iterator[str]:
    """The scripts one command hands to a shell: `sh -c`, `eval`, `env -S`, "$(…)"."""
    for index, (word, name) in enumerate(zip(words, names)):
        rest = words[index + 1 :]
        if name in SHELL_NAMES:
            flags = (i for i, w in enumerate(rest) if SHELL_COMMAND_FLAG.fullmatch(w))
            if (flag := next(flags, None)) is not None:
                yield from [w for w in rest[flag + 1 :] if not w.startswith("-")][:1]
        elif name == "eval":
            yield " ".join(rest)
        elif "env" in names[:index] and ENV_SPLIT_FLAG.fullmatch(word):
            yield from rest[:1]
        elif "env" in names[:index] and (split := ENV_SPLIT_VALUE.fullmatch(word)):
            yield split[1] or split[2]
        elif "$(" in word:
            yield word
        elif "`" in word:
            yield from BACKTICK_BODY.findall(word)


def _sudo_keeps(word: str) -> bool:
    """Whether a sudo option keeps the caller's COMPOSE_PROJECT_NAME."""
    if SUDO_KEEPS_ENV.fullmatch(word):
        return True
    name, _, names = word.partition("=")
    return name == "--preserve-env" and COMPOSE_ENV in names.split(",")


def _drops_environment(words: list[str], names: list[str]) -> bool:
    """Whether `env -i`, or sudo without -E, starts its command without our variables."""
    stop = next(
        (
            index
            for index, name in enumerate(names)
            if name in SHELL_NAMES
            or name in CONTAINER_ENGINES
            or name in COMPOSE_COMMANDS
        ),
        len(words),
    )
    before = names[:stop]
    if "env" in before:
        if any(map(ENV_CLEARS.fullmatch, words[before.index("env") + 1 : stop])):
            return True
    if "sudo" in before:
        return not any(map(_sudo_keeps, words[before.index("sudo") + 1 : stop]))
    return False


def _segments(command: str, dropped: bool = False) -> Iterator[tuple[list[str], bool]]:
    """Each command's words, quoted scripts included, and whether it lost the env.

    Raises ValueError for a command that cannot be split into words.
    """
    for words in shell_commands(command):
        names = [Path(word).name for word in words]
        yield words, dropped
        inner = dropped or _drops_environment(words, names)
        for script in _quoted_commands(words, names):
            if script != command:
                yield from _segments(script, inner)


def _compose_start(words: list[str]) -> int | None:
    names = [Path(word).name for word in words]
    for index, name in enumerate(names):
        if name in COMPOSE_COMMANDS or (
            name == "compose" and CONTAINER_ENGINES & set(names[:index])
        ):
            return index
    return None


def _declares(words: list[str]) -> bool:
    """Whether a declaration builtin does more than print.

    Only its own options count: in `command -p typeset`, -p belongs to `command`.
    """
    for index, word in enumerate(words):
        if Path(word).name in DECLARATIONS:
            options = takewhile(lambda w: w.startswith(("-", "+")), words[index + 1 :])
            if not any(map(PRINT_FLAG.fullmatch, options)):
                return True
    return False


def _overrides(words: list[str], allowed: set[str], composed: bool) -> bool:
    """Whether a command sets or unsets the project variable.

    In a Compose command the words count wherever they stand; otherwise only up to
    the command itself, whose arguments are only text (`rg COMPOSE_PROJECT_NAME env`).
    """
    wrapped = False
    walked = []
    for word in words:
        walked.append(word)
        name, assigned, value = word.partition("=")
        base = Path(word).name
        if assigned and name.removesuffix("+") == COMPOSE_ENV:
            if name != COMPOSE_ENV or value not in allowed:
                return True
        wrapped = wrapped or base in WRAPPERS
        if not (composed or wrapped or assigned or word.startswith("-")):
            if base not in COMMAND_PREFIXES:
                break
    names = {Path(word).name for word in walked}
    unsets = (
        bool(names & {"env", "unset"})
        or ("export" in names and any(map(UNEXPORT_FLAG.fullmatch, walked)))
        or _declares(walked)
    )
    return unsets and any(
        word == COMPOSE_ENV or (word.startswith("-") and word.endswith(COMPOSE_ENV))
        for word in walked
    )


def leaves_compose_project(command: str, own: str) -> bool:
    """Whether a command names a Compose project other than the run's own.

    Raises ValueError for a command that cannot be split into words.
    """
    allowed = {own, f"${COMPOSE_ENV}", f"${{{COMPOSE_ENV}}}"}
    named_own = {f"{COMPOSE_ENV}={value}" for value in allowed}
    for words, dropped in _segments(command):
        start = _compose_start(words)
        if _overrides(words, allowed, start is not None):
            return True
        if start is None:
            continue
        projects = _compose_projects(words[start + 1 :])
        if any(project not in allowed for project in projects):
            return True
        names = [Path(word).name for word in words]
        if (dropped or _drops_environment(words, names)) and not projects:
            if named_own.isdisjoint(words):
                return True  # Compose would fall back to the directory's name.
    return False


def review_refusal(data: Mapping, environment: Mapping[str, str]) -> str | None:
    """Why a review run may not make this tool call, or None. Raises on malformed input."""
    output = environment.get(REVIEW_OUTPUT_ENV, "")
    if not output and environment.get(REVIEW_ENV) != "1":
        return None
    tool = data["tool_name"]
    # Monitor runs the same command text as Bash, so it is parsed the same way.
    if tool in (ShellTool.BASH, ShellTool.MONITOR):
        command = data["tool_input"].get("command", "")
        try:
            leaves = leaves_compose_project(command, environment.get(COMPOSE_ENV, ""))
        except ValueError:
            if not CONTAINER_TOKEN.search(command.replace("\\\n", "")):
                return None
            return "Blocked: a review run refuses a container command it cannot parse."
        if leaves:
            return "Blocked: a review run keeps its own Compose project."
        return None
    if tool not in tuple(FileTool):
        return None
    if not output:
        return "Blocked: this review run may not write files."
    target = _written_path(data)
    # DIR is not resolved: rex-run exports it resolved, so swapping it for a symlink gains nothing.
    allowed = Path(os.path.normpath(output))
    if unsafe_write_root(allowed):
        return f"Blocked: {REVIEW_OUTPUT_ENV} may not be $HOME, / or hold guard state."
    if _is_inside(target, allowed):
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


def valid_tool_name(value: object) -> bool:
    """Shared native/live guard validator for tool-name shape.

    Non-MCP names are left to the host permission layer unless their syntax is
    malformed. MCP names must have generic server/method syntax here; each
    policy separately applies its exact server and method allowlist.
    """
    if (
        not isinstance(value, str)
        or not value
        or any(char.isspace() or ord(char) < 32 for char in value)
    ):
        return False
    if value.startswith("mcp__"):
        return re.fullmatch(r"mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+", value) is not None
    return re.fullmatch(r"[A-Za-z][A-Za-z0-9_.:-]*", value) is not None


class Utility(StrEnum):
    """Commands that only read, given the flag limits in _utility_reads.

    The shell may alias a name (cat is bat, ls is eza), so limit each for both.
    """

    CAT = "cat"
    LS = "ls"
    HEAD = "head"
    TAIL = "tail"
    WC = "wc"
    PWD = "pwd"
    HOSTNAME = "hostname"
    UNAME = "uname"
    ECHO = "echo"
    PRINTF = "printf"
    DATE = "date"
    WHICH = "which"
    STAT = "stat"
    FILE = "file"
    RG = "rg"
    GREP = "grep"
    TRUE = "true"
    FALSE = "false"


class Program(StrEnum):
    """Commands of which only some subcommands read."""

    GIT = "git"
    GH = "gh"
    GLAB = "glab"


class GitRead(StrEnum):
    STATUS = "status"
    LOG = "log"
    DIFF = "diff"
    SHOW = "show"
    REV_PARSE = "rev-parse"
    LS_FILES = "ls-files"
    DESCRIBE = "describe"
    TAG = "tag"
    BRANCH = "branch"
    REMOTE = "remote"


@dataclass(frozen=True, slots=True)
class BadFlags:
    """Flags that write a file, run a program or print a token.

    `long` also matches abbreviations, which git accepts. `short` letters also
    match inside a cluster such as -cw.
    """

    long: tuple[str, ...] = ()
    short: str = ""

    def found_in(self, words: list[str]) -> bool:
        for word in words:
            if word.startswith("--"):
                name = word.partition("=")[0]
                if len(name) > 2 and any(flag.startswith(name) for flag in self.long):
                    return True
            elif word.startswith("-") and set(word[1:]) & set(self.short):
                return True
        return False


UTILITY_BAD_FLAGS = {
    # grep may be ugrep, which has flags that run programs or write a file.
    Utility.GREP: BadFlags(
        ("--filter", "--pager", "--view", "--save-config", "--config")
    ),
    Utility.RG: BadFlags(
        ("--pre", "--pre-glob", "--hostname-bin", "--search-zip"), "z"
    ),
    Utility.FILE: BadFlags(
        ("--compile", "--uncompress", "--uncompress-noreport"), "CzZ"
    ),
    Utility.DATE: BadFlags(("--set",), "sf"),
}
GIT_BAD_FLAGS = BadFlags(
    ("--output", "--ext-diff", "--textconv", "--show-signature"),
)
FORGE_BAD_FLAGS = BadFlags(("--web", "--output"), "w")
TOKEN_FLAGS = BadFlags(("--show-token",), "t")
# git branch and git tag: with only these they list; a name needs --list.
LIST_FLAGS = frozenset(("-l", "--list"))
BRANCH_FLAGS = LIST_FLAGS | frozenset(
    "-a --all -r --remotes -v -vv --verbose --show-current --no-color".split()
)
TAG_FLAGS = LIST_FLAGS | frozenset(("-n", "--no-column"))
LIST_VALUE_FLAGS = ("--sort=", "--format=", "--contains=", "--merged=", "--points-at=")
REMOTE_FLAGS = frozenset(("-n", "--push", "--all"))
FORGE_READS = {
    Program.GH: frozenset(
        tuple(command.split())
        for command in (
            "auth status",
            "pr view",
            "pr list",
            "pr diff",
            "pr checks",
            "pr status",
            "issue view",
            "issue list",
            "issue status",
            "repo view",
            "run view",
            "run list",
        )
    ),
    Program.GLAB: frozenset(
        tuple(command.split())
        for command in (
            "auth status",
            "mr view",
            "mr list",
            "mr diff",
            "issue view",
            "issue list",
            "repo view",
        )
    ),
}
AUTH_STATUS = ("auth", "status")
# Unquoted, each of these redirects, substitutes, groups, expands or comments.
UNSAFE_UNQUOTED = frozenset("\\$`<>(){}*?[#")
# Still live inside double quotes.
UNSAFE_DOUBLE_QUOTED = frozenset("\\$`")
DISCARD_STDERR = "2>/dev/null"
PLAIN_CONVERSION = re.compile("%[s%]")
CAT_FLAGS = re.compile("-[benstuv]+")
BAT_SUBCOMMAND = "cache"
# git starts gpg or ssh-keygen to fill these in.
SIGNATURE_PLACEHOLDER = re.compile("%[-+ ]?G")
SIGNATURE_FIELD = "signature"
WORD_BREAKS = " \t|&;"


def simple_commands(command: str) -> list[list[str]] | None:
    """The words of each command joined by | && || ;, or None if not plainly so.

    An unquoted 2>/dev/null is dropped. Any newline or control character, even
    quoted, gives None.
    """
    if not command.replace("\t", " ").isprintable():
        return None
    segments, current, quote, index = [], "", "", 0
    while index < len(command):
        char = command[index]
        if quote:
            if char == quote:
                quote = ""
            elif quote == '"' and char in UNSAFE_DOUBLE_QUOTED:
                return None
        elif char in "'\"":
            quote = char
        elif (
            command.startswith(DISCARD_STDERR, index)
            and (not index or command[index - 1] in WORD_BREAKS)
            and command[index + len(DISCARD_STDERR) :][:1] in ("", *WORD_BREAKS)
        ):
            index += len(DISCARD_STDERR)
            continue
        elif char in "|&;":
            operator = command[index : index + 2]
            if operator not in ("&&", "||"):
                # A lone & backgrounds; |& and ;; are other operators.
                if char == "&" or operator in ("|&", ";;", ";&", ";|"):
                    return None
                operator = char
            segments.append(current)
            current = ""
            index += len(operator)
            continue
        elif char in UNSAFE_UNQUOTED:
            return None
        current += char
        index += 1
    try:
        words = [shlex.split(segment) for segment in (*segments, current)]
    except ValueError:
        return None
    return words if all(words) else None


def _utility_reads(utility: Utility, words: list[str]) -> bool:
    if UTILITY_BAD_FLAGS.get(utility, BadFlags()).found_in(words):
        return False
    match utility:
        case Utility.CAT:
            # bat pages through any program and has a cache subcommand.
            return all(
                CAT_FLAGS.fullmatch(word)
                if word.startswith("-")
                else word != BAT_SUBCOMMAND
                for word in words
            )
        case Utility.PRINTF:
            # -v, %n and zsh's numeric formats assign variables, PATH included.
            # A backslash escape could spell a "%".
            return not words or (
                not words[0].startswith("-")
                and "\\" not in words[0]
                and "%" not in PLAIN_CONVERSION.sub("", words[0])
            )
        case Utility.DATE:
            # A bare operand sets the clock.
            return all(word.startswith(("-", "+")) for word in words)
        case Utility.HOSTNAME:
            return all(word in ("-f", "-s") for word in words)
    return True


def _lists_only(words: list[str], flags: frozenset[str]) -> bool:
    listing = not LIST_FLAGS.isdisjoint(words)
    return all(
        word in flags or word.startswith(LIST_VALUE_FLAGS)
        if word.startswith("-")
        else listing
        for word in words
    )


def _remote_reads(words: list[str]) -> bool:
    if words[:1] in (["-v"], ["--verbose"]):
        words = words[1:]
    match words:
        case []:
            return True
        case ["get-url" | "show", *rest]:
            # A URL or transport in place of a remote name would be contacted.
            return all(
                word in REMOTE_FLAGS
                if word.startswith("-")
                else not set(":/") & set(word)
                for word in rest
            )
    return False


def _verifies(words: list[str]) -> bool:
    """A for-each-ref format or sort key that checks signatures."""
    return any(
        word.startswith(("--format=", "--sort=")) and SIGNATURE_FIELD in word
        for word in words
    )


def _git_reads(words: list[str]) -> bool:
    while words[:1] == ["--no-pager"] or (words[:1] == ["-C"] and len(words) > 1):
        words = words[1 if words[0] == "--no-pager" else 2 :]
    if not words or words[0] not in tuple(GitRead):
        return False
    subcommand, rest = GitRead(words[0]), words[1:]
    match subcommand:
        case GitRead.BRANCH:
            return _lists_only(rest, BRANCH_FLAGS) and not _verifies(rest)
        case GitRead.TAG:
            return _lists_only(rest, TAG_FLAGS) and not _verifies(rest)
        case GitRead.REMOTE:
            return _remote_reads(rest)
    return not (
        GIT_BAD_FLAGS.found_in(rest) or any(map(SIGNATURE_PLACEHOLDER.search, rest))
    )


def _simple_read(words: list[str]) -> bool:
    name, rest = words[0], words[1:]
    if name in tuple(Utility):
        return _utility_reads(Utility(name), rest)
    if name not in tuple(Program):
        return False
    program = Program(name)
    if program == Program.GIT:
        return _git_reads(rest)
    action = tuple(rest[:2])
    return (
        action in FORGE_READS[program]
        and not FORGE_BAD_FLAGS.found_in(rest)
        and not (action == AUTH_STATUS and TOKEN_FLAGS.found_in(rest))
    )


def read_only(command: str) -> bool:
    """Whether every simple command is a known read. Unknown means False."""
    commands = simple_commands(command)
    return commands is not None and all(map(_simple_read, commands))


def _read_only_call(tool: str, tool_input: object) -> bool:
    if tool != ShellTool.BASH or not safe_shell_options(tool_input):
        return False
    command = tool_input.get("command")
    return (
        isinstance(command, str)
        and not tool_input.get("dangerouslyDisableSandbox")
        and read_only(command)
    )


def safe_shell_options(tool_input: object) -> bool:
    """Only accept the exact option set whose read-only behavior we inspect.

    Shell choice, cwd, environment/PATH, argv and future options can alter the
    executable or its behavior. Claude Bash also supplies description, timeout
    and run_in_background metadata. These fields do not change which command
    the guard classifies, so they are ignored by both this live guard and the
    provider adapter. All other fields fail closed.
    """
    if not isinstance(tool_input, Mapping):
        return False
    allowed = {
        "command",
        "dangerouslyDisableSandbox",
        "description",
        "timeout",
        "run_in_background",
    }
    if set(tool_input) - allowed:
        return False
    return tool_input.get("dangerouslyDisableSandbox", False) is False


def unticketed_decision(data: Mapping) -> tuple[Decision, str] | None:
    """PreToolUse (decision, reason) for an unticketed run, or None to stay out."""
    tool = data["tool_name"]
    if not valid_tool_name(tool):
        return Decision.DENY, "Blocked: malformed tool name."
    if tool in tuple(FileTool):
        return Decision.DENY, "Blocked: an unticketed run may not edit files."
    if tool in tuple(ShellTool):
        if not safe_shell_options(data.get("tool_input")):
            return (
                Decision.ASK,
                "Unticketed run: unknown shell options require approval.",
            )
        if _read_only_call(tool, data.get("tool_input")):
            return None
        # A hook's "ask" prompts even in bypass mode. PER-54 lifts it for Bash only.
        if (
            tool == ShellTool.BASH
            and data.get("permission_mode") == PermissionMode.BYPASS_PERMISSIONS
        ):
            return None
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
            elif is_review(os.environ):
                if reason := review_refusal(data, os.environ):
                    decision = Decision.DENY, reason
            elif data["tool_name"] in tuple(FileTool):
                if reason := root_refusal(data, os.environ):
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
