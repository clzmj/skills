#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Normalize Claude and Codex pre-tool events into shared guard intents.

This module is a policy adapter, not an enforcement boundary. Unknown or
malformed tool calls become explicit deny intents. Codex `write_stdin` is a
continuation of a previously admitted exec and has no second PreToolUse event;
the host must retain independent containment for that route.
"""

from collections.abc import Mapping
import re

from guard_policy import ToolIntent

_MCP_NAME = re.compile(r"mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+\Z")
_CODEX_EXEC_NAMES = frozenset(
    {"exec_command", "functions.exec_command", "unified_exec"}
)
_DENY_REASON = "Guard denied this operation; native approval cannot override policy."


def _arguments(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(k, str) for k in value):
        raise ValueError("tool_input must be a JSON object")
    return value


def _intent(
    tool_name: object, value: object, permission_mode: object = ""
) -> ToolIntent:
    if not isinstance(tool_name, str) or not tool_name:
        raise ValueError("tool_name must be a nonempty string")
    if not isinstance(permission_mode, str):
        raise ValueError("permission_mode must be a string")
    arguments = _arguments(value)
    return ToolIntent(tool_name, arguments, permission_mode)


def _exec_arguments(arguments: Mapping[str, object]) -> Mapping[str, object]:
    """Normalize the exec API's `cmd` field while retaining all options."""
    if "cmd" not in arguments:
        return arguments
    if "command" in arguments and arguments["command"] != arguments["cmd"]:
        raise ValueError("conflicting command and cmd fields")
    return {**arguments, "command": arguments["cmd"]}


def normalize_claude(event: object) -> ToolIntent:
    """Convert Claude `PreToolUse` JSON into a provider-neutral intent."""
    if not isinstance(event, Mapping):
        raise ValueError("Claude hook event must be a JSON object")
    if event.get("hook_event_name") != "PreToolUse":
        raise ValueError("expected Claude PreToolUse event")
    name = event.get("tool_name")
    arguments = event.get("tool_input")
    mode = event.get("permission_mode", "")
    if (
        isinstance(name, str)
        and name.startswith("mcp__")
        and not _MCP_NAME.fullmatch(name)
    ):
        return ToolIntent(
            "Unknown", {"native_tool_name": name}, mode if isinstance(mode, str) else ""
        )
    return _intent(name, arguments, mode)


def normalize_codex(event: object) -> ToolIntent:
    """Convert Codex `PreToolUse` JSON into a provider-neutral intent.

    Codex `apply_patch` hooks place patch text in `tool_input.command` and use
    the same shape for `Bash`. MCP hooks expose exact server/tool names. The
    hook does not expose a stable code-mode marker, so nested MCP calls are
    normalized identically to direct MCP calls; all arbitrary code execution
    tools remain unknown and therefore denied by shared strict policy.
    """
    if not isinstance(event, Mapping):
        raise ValueError("Codex hook event must be a JSON object")
    if event.get("hook_event_name") != "PreToolUse":
        raise ValueError("expected Codex PreToolUse event")
    name = event.get("tool_name")
    arguments = _arguments(event.get("tool_input"))
    mode = event.get("permission_mode", "")
    if not isinstance(name, str) or not name:
        raise ValueError("tool_name must be a nonempty string")
    if name == "Bash":
        return _intent("Bash", arguments, mode)
    if name == "apply_patch":
        return _intent("apply_patch", arguments, mode)
    if name == "write_stdin":
        # write_stdin never has a PreToolUse hook. If observed through a wrapper,
        # it is a continuation, not a fresh authorization opportunity.
        return _intent("write_stdin", arguments, mode)
    if name.startswith("mcp__") and _MCP_NAME.fullmatch(name):
        return _intent(name, arguments, mode)
    if name.startswith("mcp__"):
        return ToolIntent(
            "Unknown", {"native_tool_name": name}, mode if isinstance(mode, str) else ""
        )
    if name in _CODEX_EXEC_NAMES:
        return _intent("Bash", _exec_arguments(arguments), mode)
    if name == "shell":
        # This API name has separate argv semantics; keep it noncanonical so
        # list-shaped commands can never become a known read-only Bash command.
        return _intent("shell", arguments, mode)
    # Includes functions.exec / code-mode, arbitrary function tools, children,
    # and future names. The policy treats unknown names as deny.
    return _intent(name, arguments, mode)


def malformed_intent(provider: str) -> ToolIntent:
    """A deny-by-default intent for invalid JSON or event structure."""
    if provider not in {"claude", "codex"}:
        raise ValueError("provider must be claude or codex")
    return ToolIntent("Unknown", {"malformed_event": True}, "")


def encode_claude(decision: object, reason: str = "") -> dict[str, object] | None:
    """Encode shared policy for Claude PreToolUse; ALLOW delegates to Claude."""
    value = getattr(decision, "value", decision)
    if value == "allow":
        return None
    # ASK remains available for legacy Claude. The strict shared policy uses
    # PENDING; callers persist it, then pass DENY here until a supported broker
    # has delivered an answer.
    native = "ask" if value == "ask" else "deny"
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": native,
            "permissionDecisionReason": reason or _DENY_REASON,
        }
    }


def encode_codex(decision: object, reason: str = "") -> dict[str, object] | None:
    """Encode Codex PreToolUse; unsupported ASK/PENDING are explicit denial.

    ALLOW emits no output and never supplies `permissionDecision: allow`, which
    would bypass Codex's own approval/sandbox checks.
    """
    value = getattr(decision, "value", decision)
    if value == "allow":
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason or _DENY_REASON,
        }
    }


def encode(
    provider: str, decision: object, reason: str = ""
) -> dict[str, object] | None:
    if provider == "claude":
        return encode_claude(decision, reason)
    if provider == "codex":
        return encode_codex(decision, reason)
    raise ValueError("provider must be claude or codex")
