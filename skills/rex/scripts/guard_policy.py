#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Provider-neutral, fail-closed policy for normalized guarded tool calls.

This module decides policy only. A trusted adapter must construct PolicyContext
from an admitted binding; native arguments and environment variables are not
sources of authority. Decisions never grant host permissions.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
import math
from types import MappingProxyType
from typing import Mapping

import ticket_guard


class Effect(StrEnum):
    READ = "read"
    FILE_WRITE = "file_write"
    SHELL = "shell"
    REMOTE = "remote"
    CHILD = "child"
    UNKNOWN = "unknown"


class Provider(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"

    @classmethod
    def parse(cls, value: str | Provider) -> Provider:
        if value == "claude-code":
            value = cls.CLAUDE
        try:
            return cls(value)
        except ValueError:
            raise ValueError(f"unsupported provider: {value}") from None


class DecisionKind(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    PENDING = "pending"
    ASK = "ask"


class Profile(StrEnum):
    LEGACY_CLAUDE_MODE_2 = "legacy_claude_mode_2"
    LEGACY = "legacy_claude_mode_2"
    STRICT_NO_TICKET = "strict_no_ticket"
    MODE2 = "strict_no_ticket"
    CODEX_REVIEW_READ_ONLY = "codex_review_read_only"
    REVIEW = "codex_review_read_only"
    CODEX_REVIEW_CONSTRAINED = "codex_review_constrained"
    CONSTRAINED_REVIEW = "codex_review_constrained"
    MECHANICAL = "mechanical"
    IMPLEMENT = "implement"

    @classmethod
    def parse(cls, value: str | Profile) -> Profile:
        aliases = {
            "claude-compatibility": cls.LEGACY,
            "strict-mode2": cls.MODE2,
            "review-no-command": cls.REVIEW,
            "review-constrained-command": cls.CONSTRAINED_REVIEW,
            "legacy_claude_mode_2": cls.LEGACY,
            "strict_no_ticket": cls.MODE2,
            "codex_review_read_only": cls.REVIEW,
            "codex_review_constrained": cls.CONSTRAINED_REVIEW,
        }
        if isinstance(value, cls):
            return value
        if value in aliases:
            return aliases[value]
        try:
            return cls(value)
        except ValueError:
            raise ValueError(f"unsupported guard profile: {value}") from None


@dataclass(frozen=True, slots=True)
class ToolIntent:
    """Normalized tool call; raw native objects must be validated by an adapter."""

    tool_name: str
    arguments: Mapping[str, object]
    permission_mode: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "arguments", _freeze(self.arguments))

    @property
    def arguments_digest(self) -> str:
        payload = json.dumps(
            _thaw(self.arguments), sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def payload(self) -> dict[str, object]:
        """JSON-safe normalized call for an exact, reviewable pending request."""
        return {
            "tool_name": self.tool_name,
            "arguments": _thaw(self.arguments),
            "permission_mode": self.permission_mode,
        }


@dataclass(frozen=True, slots=True)
class RemoteGrant:
    """Trusted remote boundary authorization, scoped to one ticket and method."""

    ticket_id: str
    server: str
    method: str
    operation: str
    arguments_digest: str
    approval_id: str = ""


@dataclass(frozen=True, slots=True)
class PolicyContext:
    """Authority and capability facts supplied by the trusted controller."""

    profile: Profile | str
    ticket_id: str = ""
    remote_grants: tuple[RemoteGrant, ...] = ()
    review_output_available_to_model: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "profile", Profile.parse(self.profile))
        object.__setattr__(self, "remote_grants", tuple(self.remote_grants))


@dataclass(frozen=True, slots=True)
class GuardDecision:
    kind: DecisionKind
    reason: str
    case_id: str = ""


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("tool argument keys must be strings")
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ValueError("tool arguments must contain only finite JSON values")


def _thaw(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _deny(reason: str, case_id: str = "") -> GuardDecision:
    return GuardDecision(DecisionKind.DENY, reason, case_id)


def _allow(reason: str, case_id: str = "") -> GuardDecision:
    return GuardDecision(DecisionKind.ALLOW, reason, case_id)


def _linear_method(tool_name: str) -> tuple[str, str] | None:
    match = ticket_guard.LINEAR_TOOL.fullmatch(tool_name)
    return (match.group(0).split("__")[1], match.group(1)) if match else None


def _remote_operation(method: str, arguments: Mapping[str, object]) -> str:
    if method in ticket_guard.LINEAR_READ_TOOLS:
        return "read"
    if method in ticket_guard.LINEAR_CREATE_ISSUE_TOOLS:
        return "create_issue"
    if method == ticket_guard.LINEAR_SAVE_ISSUE:
        return (
            "create_issue"
            if ticket_guard.creates_issue(_thaw(arguments))
            else "update_issue"
        )
    return "unknown"


def _remote_allowed(intent: ToolIntent, context: PolicyContext) -> bool:
    return matching_remote_grant(intent, context) is not None


def matching_remote_grant(
    intent: ToolIntent, context: PolicyContext
) -> RemoteGrant | None:
    """Return the first semantic match; consumption is an execution concern."""
    return next(iter(matching_remote_grants(intent, context)), None)


def matching_remote_grants(
    intent: ToolIntent, context: PolicyContext
) -> tuple[RemoteGrant, ...]:
    """Exact semantic matches in controller order, without ledger side effects.

    Reads use the scope directly. Creates atomically claim the first unused
    match in the broker, skipping only typed consumed-approval failures.
    """
    parsed = _linear_method(intent.tool_name)
    if parsed is None or not context.ticket_id:
        return ()
    server, method = parsed
    operation = _remote_operation(method, intent.arguments)
    if operation not in {"read", "create_issue"}:
        return ()
    digest = intent.arguments_digest
    return tuple(
        grant
        for grant in context.remote_grants
        if (
            grant.ticket_id == context.ticket_id
            and grant.server == server
            and grant.method == method
            and grant.operation == operation
            and grant.arguments_digest == digest
        )
    )


def evaluate(intent: ToolIntent, context: PolicyContext) -> GuardDecision:
    """Evaluate a strict profile or preserve the explicit legacy Claude policy."""
    if not ticket_guard.valid_tool_name(intent.tool_name):
        return _deny("Malformed tool name", "M2-05")
    if context.profile == Profile.LEGACY_CLAUDE_MODE_2:
        raw = {"tool_name": intent.tool_name, "tool_input": dict(intent.arguments)}
        if intent.permission_mode:
            raw["permission_mode"] = intent.permission_mode
        try:
            result = ticket_guard.unticketed_decision(raw)
        except (KeyError, TypeError, AttributeError):
            return _deny("Malformed tool intent", "M2-08")
        if result is None:
            return _allow(
                "Legacy Claude Mode 2 policy allows native permission handling", "M2-02"
            )
        decision, reason = result
        if decision == ticket_guard.Decision.ASK:
            return GuardDecision(DecisionKind.ASK, reason, "M2-03")
        return _deny(reason, "M2-01")

    profile = context.profile
    if profile == Profile.CODEX_REVIEW_READ_ONLY and intent.tool_name not in {
        "Read",
        "Grep",
        "Glob",
    }:
        return _deny("No-command reviewer permits only Read, Grep, and Glob", "ROLE-01")
    if intent.arguments.get("isolation"):
        return _deny("This profile does not permit isolation changes", "M2-06")

    if intent.tool_name in tuple(ticket_guard.FileTool):
        return _deny("This profile does not permit model file writes", "M2-01")

    if intent.tool_name in tuple(ticket_guard.ShellTool):
        if profile == Profile.CODEX_REVIEW_READ_ONLY:
            return _deny("No-command reviewer does not permit shell", "ROLE-01")
        command = intent.arguments.get("command")
        if (
            not ticket_guard.safe_shell_options(intent.arguments)
            or intent.permission_mode == ticket_guard.PermissionMode.BYPASS_PERMISSIONS
        ):
            return GuardDecision(
                DecisionKind.PENDING,
                "Strict profiles cannot grant escalation or bypass",
                "M2-04",
            )
        if (
            intent.tool_name == ticket_guard.ShellTool.BASH
            and isinstance(command, str)
            and ticket_guard.read_only(command)
        ):
            if profile == Profile.CODEX_REVIEW_CONSTRAINED:
                return _allow("Recognized read-only shell command", "ROLE-02")
            return _allow("Recognized read-only shell command", "M2-02")
        return GuardDecision(
            DecisionKind.PENDING, "Command requires explicit authorization", "M2-03"
        )

    if intent.tool_name in ticket_guard.UNTICKETED_DENIED_TOOLS:
        return _deny(
            "This profile does not permit child or remote-trigger tools", "M2-05"
        )
    if intent.tool_name.startswith("mcp__"):
        if _remote_allowed(intent, context):
            return _allow(
                "Trusted ticket-scoped remote grant matched exact method", "M2-07"
            )
        return _deny(
            "No trusted ticket-scoped grant for this exact remote operation", "M2-08"
        )

    if profile == Profile.CODEX_REVIEW_READ_ONLY:
        if intent.tool_name in {"Read", "Grep", "Glob"}:
            if context.review_output_available_to_model:
                return _deny(
                    "Read-only review may not write model-controlled output", "REV-03"
                )
            return _allow("No-command reviewer read tool", "ROLE-01")
        return _deny("No-command reviewer permits only Read, Grep, and Glob", "ROLE-01")

    if intent.tool_name in {"Read", "Grep", "Glob"} and profile in (
        Profile.STRICT_NO_TICKET,
        Profile.CODEX_REVIEW_CONSTRAINED,
    ):
        return _allow(
            "Approved read tool",
            "M2-02" if profile == Profile.STRICT_NO_TICKET else "ROLE-02",
        )

    if profile == Profile.CODEX_REVIEW_CONSTRAINED:
        return _deny("Unknown review tool is unsupported", "ROLE-02")

    return _deny("Unknown tools are denied in strict profiles", "M2-05")
