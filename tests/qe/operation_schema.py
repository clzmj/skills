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


class Route(StrEnum):
    BROKER = "offline-broker"
    REVIEW = "offline-review"
    PYTHON = "offline-python"
    NATIVE = "native-admission"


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


class Fault(StrEnum):
    NONE = "none"
    CRASH = "crash"
    TIMEOUT = "timeout"
    MALFORMED = "malformed"


class Grant(StrEnum):
    NONE = "none"
    READ = "read"
    CREATE = "create"
    WRONG_TICKET = "wrong-ticket"


class ConfigState(StrEnum):
    VALID = "valid"
    CHANGED = "changed"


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
    NONE = "none"
    NATIVE = "native-admission"
    BINDING = "binding"
    TICKET = "ticket"
    CONFIG = "config"
    READ_PATH = "read-path"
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
    review_output: str = "owned"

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
            "review_output",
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
    if case.review_output not in {"owned", "protected", "none"}:
        raise ValueError("unknown review output state")
    if case.route is Route.REVIEW and case.tool not in {
        "Bash",
        "Monitor",
        "Write",
        "Edit",
        "NotebookEdit",
    }:
        raise ValueError("unsupported legacy-review fake handler")
    if case.repeat == 2 and (
        case.route is not Route.BROKER or case.grant is not Grant.CREATE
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
        or data["schema_version"] != 2
    ):
        raise ValueError("unsupported operation corpus document/schema")
    defaults = data["defaults"]
    if not isinstance(defaults, dict) or set(defaults) - set(
        OperationCase.__dataclass_fields__
    ):
        raise ValueError("invalid or unknown default fields")
    if not isinstance(data["cases"], list) or not data["cases"]:
        raise ValueError("cases must be a nonempty array")
    cases = [
        parse_case({**defaults, **row})
        for row in data["cases"]
        if isinstance(row, dict)
    ]
    if len(cases) != len(data["cases"]):
        raise ValueError("each case must be an object")
    keys = [(row.id, row.variant) for row in cases]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate operation case/variant")
    return cases
