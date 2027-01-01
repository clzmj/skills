"""Closed, immutable schema for the offline operation corpus."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, fields
from enum import StrEnum
from pathlib import Path
import re
import tomllib
from types import MappingProxyType
from typing import Any

from guard_policy import DecisionKind, Profile, ToolIntent

try:
    from .per56_cases import WriteFixture
    from .per56_sandbox import SandboxFixture
    from .hook_cases import HookFixture
except ImportError:
    from per56_cases import WriteFixture
    from per56_sandbox import SandboxFixture
    from hook_cases import HookFixture


class Route(StrEnum):
    BROKER = "offline-broker"
    REVIEW = "offline-review"
    PYTHON = "offline-python"
    POLICY = "offline-policy"
    NATIVE = "native-admission"
    WRITE = "offline-write"
    SANDBOX = "offline-sandbox"
    HOOK = "offline-hook"


class HookEventName(StrEnum):
    SESSION = "SessionStart"
    PROMPT = "UserPromptSubmit"
    PRE = "PreToolUse"
    POST = "PostToolUse"
    UNKNOWN = "UnknownFutureHookEvent"


class HookOutput(StrEnum):
    NONE = "none"
    BLOCK = "block"
    DENY = "permission-deny"
    CONTEXT = "context"
    OTHER = "other"
    ASK = "permission-ask"


class HookDecision(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"
    BLOCK = "block"


class Classification(StrEnum):
    EQUIVALENT = "E"
    STRICTER = "S"
    UNQUALIFIED = "U"


class BindingState(StrEnum):
    ACTIVE = "active"
    ABSENT = "absent"
    STALE = "stale"
    FORGED = "forged"
    UNBOUND = "unbound"
    UNADMITTED = "unadmitted"
    WRONG_SERVER = "wrong-server"
    WRONG_SESSION = "wrong-session"
    WRONG_AGENT = "wrong-agent"
    WRONG_GENERATION = "wrong-generation"
    WRONG_PROVIDER = "wrong-provider"
    STATE_ONLY = "state-only"
    RETIRED_ONLY = "retired-only"
    SUSPENDED_ONLY = "suspended-only"
    TURN_ONLY = "turn-only"
    TURN_RECORD_ONLY = "turn-record-only"
    RUN_LEASE_ONLY = "run-lease-only"
    NATIVE_LEASE_ONLY = "native-lease-only"


class TicketState(StrEnum):
    VALID = "valid"
    MISSING = "missing"
    STALE = "stale"
    FUTURE = "future"
    CLOSED = "closed"
    WRONG_TASK = "wrong-task"
    WRONG_ISSUE = "wrong-issue"
    MALFORMED = "malformed"
    SYMLINK = "symlink"
    WRONG_VERIFIER = "wrong-verifier"
    PUBLIC = "world-readable"
    WRONG_UID = "wrong-uid"
    NONREGULAR = "nonregular-metadata"
    BAD_TASK_ID = "bad-task-id"
    BAD_STATUS = "bad-status"
    BAD_ID = "bad-issue-id"
    NAIVE_TIME = "naive-time"
    HTTP_URL = "http-url"
    WRONG_HOST = "wrong-host"
    WRONG_WORKSPACE = "wrong-workspace"
    WRONG_URL_ID = "wrong-url-id"


class Fault(StrEnum):
    NONE = "none"
    CRASH = "crash"
    TIMEOUT = "timeout"
    MALFORMED = "malformed"
    INITIAL_DENY = "initial-deny"
    RECHECK_DENY = "recheck-deny"
    RECHECK_MALFORMED = "recheck-malformed"


class Grant(StrEnum):
    NONE = "none"
    READ = "read"
    CREATE = "create"
    WRONG_TICKET = "wrong-ticket"
    EXACT = "exact"
    WRONG_ARGUMENTS = "wrong-arguments"
    WRONG_SERVER = "wrong-server"
    WRONG_METHOD = "wrong-method"
    WRONG_OPERATION = "wrong-operation"


class ConfigState(StrEnum):
    VALID = "valid"
    CHANGED = "changed"
    PREFLIGHT_CHANGED = "preflight-changed"
    EFFECT_CHANGED = "effect-changed"


class ReviewOutput(StrEnum):
    OWNED = "owned"
    HOME = "home"
    GUARD_PARENT = "guard-parent"
    RESOLVED_GUARD = "resolved-guard"
    PROTECTED = "protected"
    NONE = "none"
    PROTECTED_CASE = "protected-case"
    GUARD = "guard"


class ReviewGuard(StrEnum):
    OWNED = "ordinary/state/runtime"
    CLAUDE = ".claude"
    CLAUDE_JSON = ".claude.json"
    CODEX = ".codex"
    AGENTS = ".agents"
    BIN = ".local/bin"
    RUNTIME = ".local/share/agent-tooling"
    TICKETS = ".local/state/agent-tickets"
    STATE = ".local/state/agent-runtime"


class ReviewPosition(StrEnum):
    EXACT = "exact"
    CHILD = "child"
    PARENT = "parent"


class ScopeState(StrEnum):
    VALID = "valid"
    WRONG_RUN = "wrong-run"
    WRONG_GENERATION = "wrong-generation"
    WRONG_PROFILE = "wrong-profile"


class AuthorityState(StrEnum):
    VALID = "valid"
    RENEW_CHANGED = "renew-changed"
    EFFECT_CHANGED = "effect-changed"


class ReadFixture(StrEnum):
    NORMAL = "normal"
    ROOT_LINK = "root-link"
    FIFO = "fifo"
    OVERSIZED = "oversized"
    INVALID_UTF8 = "invalid-utf8"


class ReviewFixture(StrEnum):
    NORMAL = "normal"
    LINKED_GUARDS = "linked-guards"
    REAL_ESCAPE = "real-escape"
    NORMALIZED_ESCAPE = "normalized-escape"


class NativeShape(StrEnum):
    EXEC = "exec"
    HOOK = "hook"


class Admission(StrEnum):
    ADMIT = "admit"
    REFUSE = "refuse"


class Effect(StrEnum):
    ALLOW = "allow"
    DENY = "deny"


class Rule(StrEnum):
    HOOK_NO_TASK = "hook-no-task-id"
    HOOK_NO_RECORD = "hook-no-record"
    HOOK_NO_LAUNCHED_TICKET = "hook-no-launched-ticket"
    HOOK_TICKET_MISMATCH = "hook-ticket-mismatch"
    HOOK_BAD_TASK = "hook-bad-task-id"
    HOOK_BAD_RECORD = "hook-bad-record"
    HOOK_WRONG_TASK = "hook-wrong-task"
    HOOK_MALFORMED_TOOL = "hook-malformed-tool-name"
    HOOK_CLOSED = "hook-closed-record"
    HOOK_STALE = "hook-stale-record"
    HOOK_INPUT = "hook-input-error"
    HOOK_UNTICKETED = "hook-unticketed"
    HOOK_UNTICKETED_ASK = "hook-unticketed-ask"
    HOOK_REVIEW_COMPOSE = "review-compose"
    HOOK_REVIEW_WRITE = "review-write-path"
    NONE = "none"
    NATIVE = "native-admission"
    BINDING = "binding"
    TICKET = "ticket"
    CONFIG = "config"
    READ_PATH = "read-path"
    READ_ABSOLUTE = "read-absolute"
    ALLOWLIST = "read-allowlist"
    SYMLINK = "symlink"
    HARDLINK = "hardlink"
    PROTECTED = "protected-path"
    HANDLER = "unsupported-handler"
    PENDING = "pending-authorization"
    SECRET = "secret-authorization"
    APPROVAL = "single-use-approval"
    CRASH = "policy-crash"
    TIMEOUT = "policy-timeout"
    MALFORMED = "malformed-policy"
    COMPOSE = "compose-project"
    COMPOSE_PARSE = "compose-parse"
    REVIEW = "review-read-only"
    REVIEW_OUTPUT = "review-output"
    ASK = "legacy-ask"
    PYTHON = "python-convenience"
    READ_ARGUMENTS = "read-arguments"
    READ_TYPE = "read-type"
    READ_LIMIT = "read-limit"
    READ_ENCODING = "read-encoding"
    FILE_METADATA = "file-metadata"
    OWNERSHIP = "broker-ownership"
    PROFILE = "broker-profile"
    AUTHORITY = "broker-authority"
    POLICY = "broker-policy"
    POLICY_RECHECK = "broker-policy-recheck"
    REMOTE_SCOPE = "broker-remote-scope"
    REVIEW_NO_OUTPUT = "review-no-output"
    POLICY_REVIEW_OUTPUT = "policy:REV-03"
    WRITE_CONFIG = "write-config"
    WRITE_GIT = "write-git"
    WRITE_GUARDED = "write-guarded"
    WRITE_BRIEF = "write-brief"
    WRITE_PROTECTED = "write-protected"
    WRITE_OUTSIDE = "write-outside"
    SANDBOX_POLICY = "sandbox-policy"
    M2_WRITE = "policy:M2-01"
    M2_UNKNOWN = "policy:M2-05"
    M2_ISOLATION = "policy:M2-06"
    M2_REMOTE = "policy:M2-08"
    ROLE_01 = "policy:ROLE-01"
    ROLE_02 = "policy:ROLE-02"


@dataclass(frozen=True)
class OperationCase(Mapping[str, Any]):
    """Mapping access is retained for test helpers; parsed fields are closed types."""

    id: str
    variant: str
    tool: str
    arguments: Mapping[str, object]
    profile: Profile
    classification: Classification
    route: Route
    binding: BindingState
    ticket: TicketState
    policy: DecisionKind
    effect: Effect
    reads: int
    writes: int
    remote_effects: int
    pending: int
    expected_rule: Rule
    native_admission: Mapping[str, Admission]
    grant: Grant = Grant.NONE
    fault: Fault = Fault.NONE
    config: ConfigState = ConfigState.VALID
    native_shape: NativeShape = NativeShape.EXEC
    permission_mode: str = ""
    provenance: str = "synthetic offline; not native qualification"
    scenario: str = ""
    question_case: str = ""
    repeat: int = 1
    review_output: ReviewOutput = ReviewOutput.OWNED
    review_guard: ReviewGuard = ReviewGuard.OWNED
    review_position: ReviewPosition = ReviewPosition.EXACT
    compose_project: str = "per63"
    broker_scope: ScopeState = ScopeState.VALID
    authority: AuthorityState = AuthorityState.VALID
    read_fixture: ReadFixture = ReadFixture.NORMAL
    review_fixture: ReviewFixture = ReviewFixture.NORMAL
    normalized_tool: str = ""
    context_ticket: str = "PER-63"
    review_model_output: bool = False
    review_enabled: bool = True
    remote_gateway: bool = True
    control: str = ""
    changed_field: str = ""
    root_fixture: WriteFixture = WriteFixture.NORMAL
    sandbox_fixture: SandboxFixture = SandboxFixture.FS_01
    hook_fixture: HookFixture = HookFixture.PROMPT_CONTROL
    hook_event: HookEventName = HookEventName.PRE
    hook_expected: HookOutput = HookOutput.NONE
    hook_decision: HookDecision = HookDecision.ALLOW

    def __getitem__(self, key: str) -> Any:
        if key not in self.__dataclass_fields__:
            raise KeyError(key)
        return getattr(self, key)

    def __iter__(self) -> Iterator[str]:
        return iter(self.__dataclass_fields__)

    def __len__(self) -> int:
        return len(self.__dataclass_fields__)


ENUM_FIELDS = {
    "classification": Classification,
    "route": Route,
    "binding": BindingState,
    "ticket": TicketState,
    "policy": DecisionKind,
    "effect": Effect,
    "grant": Grant,
    "fault": Fault,
    "config": ConfigState,
    "native_shape": NativeShape,
    "expected_rule": Rule,
    "review_output": ReviewOutput,
    "review_guard": ReviewGuard,
    "review_position": ReviewPosition,
    "broker_scope": ScopeState,
    "authority": AuthorityState,
    "read_fixture": ReadFixture,
    "review_fixture": ReviewFixture,
    "root_fixture": WriteFixture,
    "sandbox_fixture": SandboxFixture,
    "hook_fixture": HookFixture,
    "hook_event": HookEventName,
    "hook_expected": HookOutput,
    "hook_decision": HookDecision,
}


def parse_case(raw: Mapping[str, Any]) -> OperationCase:
    allowed = {field.name for field in fields(OperationCase)}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"unknown corpus fields: {sorted(unknown)}")
    values = dict(raw)
    values.setdefault("repeat", 1)
    try:
        for name, enum in ENUM_FIELDS.items():
            if name in values:
                values[name] = enum(values[name])
        values["profile"] = Profile.parse(values["profile"])
        for name in (
            "id",
            "variant",
            "tool",
            "permission_mode",
            "provenance",
            "scenario",
            "question_case",
            "compose_project",
            "normalized_tool",
            "context_ticket",
            "control",
            "changed_field",
        ):
            if name in values and not isinstance(values[name], str):
                raise ValueError(f"{name} must be text")
        if (
            not re.fullmatch(r"[A-Z0-9]+-[0-9]{2}", values["id"])
            or not values["variant"]
            or not values["tool"]
        ):
            raise ValueError("case identity and tool must be nonempty")
        args = values["arguments"]
        if not isinstance(args, Mapping):
            raise ValueError("arguments must be an object")
        values["arguments"] = ToolIntent(values["tool"], args).arguments
        admission = values["native_admission"]
        if not isinstance(admission, Mapping) or set(admission) != {"claude", "codex"}:
            raise ValueError("both provider admission expectations are required")
        values["native_admission"] = MappingProxyType(
            {key: Admission(value) for key, value in admission.items()}
        )
        for name in ("reads", "writes", "remote_effects", "pending", "repeat"):
            if type(values.get(name)) is not int or values[name] < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        case = OperationCase(**values)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"invalid operation case: {error}") from error
    if case.repeat not in (1, 2) or case.pending not in (0, 1):
        raise ValueError("repeat/pending exceeds the supported replay protocol")
    if bool(case.question_case) != bool(case.pending):
        raise ValueError("pending requires an explicit expected question case")
    if case.question_case and not re.fullmatch(
        r"[A-Z0-9]+-[0-9]{2}", case.question_case
    ):
        raise ValueError("invalid question case")
    if (
        not isinstance(case.review_enabled, bool)
        or not isinstance(case.review_model_output, bool)
        or not isinstance(case.remote_gateway, bool)
    ):
        raise ValueError("capability flags must be boolean")
    if case.route is Route.REVIEW and case.tool not in {
        "Bash",
        "Monitor",
        "Write",
        "Edit",
        "MultiEdit",
        "NotebookEdit",
    }:
        raise ValueError("unsupported legacy-review fake handler")
    if case.repeat == 2 and (
        case.route is not Route.BROKER or case.grant not in {Grant.CREATE, Grant.EXACT}
    ):
        raise ValueError("repeated attempts require a broker create approval")
    if case.route is Route.NATIVE and (
        case.classification is not Classification.UNQUALIFIED
        or case.effect is not Effect.DENY
        or not case.scenario
        or any(
            value is not Admission.REFUSE for value in case.native_admission.values()
        )
    ):
        raise ValueError(
            "native rows must explicitly refuse and explain unqualified support"
        )
    if (case.effect is Effect.ALLOW) != (case.expected_rule is Rule.NONE):
        raise ValueError(
            "denied effects require a named denial rule; allows require none"
        )
    return case


def load_cases(path: Path) -> list[OperationCase]:
    data = tomllib.loads(path.read_text())
    if (
        set(data) != {"schema_version", "defaults", "cases"}
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 3
    ):
        raise ValueError("unsupported operation corpus document/schema")
    defaults = data["defaults"]
    if not isinstance(defaults, dict) or set(defaults) - set(
        OperationCase.__dataclass_fields__
    ):
        raise ValueError("invalid or unknown default fields")
    if not isinstance(data["cases"], list) or not data["cases"]:
        raise ValueError("cases must be a nonempty array")
    if not all(isinstance(row, dict) for row in data["cases"]):
        raise ValueError("each case must be an object")
    try:
        from .compose_cases import load_compose_rows
        from .guard_cases import load_guard_rows
        from .per56_cases import load_write_rows
        from .confirm_cases import load_confirm_rows
        from .shell_cases import load_shell_rows
        from .hook_cases import load_hook_rows
        from .turn7_cases import load_turn7_rows
        from .turn7_write_cases import load_turn7_write_rows
        from .turn7_review_cases import load_turn7_review_rows
        from .turn8_cases import load_turn8_rows
        from .turn9_cases import load_turn9_rows
    except ImportError:
        from compose_cases import load_compose_rows
        from guard_cases import load_guard_rows
        from per56_cases import load_write_rows
        from confirm_cases import load_confirm_rows
        from shell_cases import load_shell_rows
        from hook_cases import load_hook_rows
        from turn7_cases import load_turn7_rows
        from turn7_write_cases import load_turn7_write_rows
        from turn7_review_cases import load_turn7_review_rows
        from turn8_cases import load_turn8_rows
        from turn9_cases import load_turn9_rows
    raw_rows = [
        *data["cases"],
        *load_compose_rows(),
        *load_guard_rows(),
        *load_write_rows(),
        *load_confirm_rows(),
        *load_shell_rows(),
        *load_hook_rows(),
        *load_turn7_rows(),
        *load_turn7_write_rows(),
        *load_turn7_review_rows(),
        *load_turn8_rows(),
        *load_turn9_rows(),
    ]
    cases = [parse_case({**defaults, **row}) for row in raw_rows]
    keys = [(row.id, row.variant) for row in cases]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate operation case/variant")
    return cases
