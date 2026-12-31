#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Versioned event parsing, never registration or event-origin authentication.

Usage fixture fields are synthetic contracts until a native route attaches
recorded serving-version evidence. Generic API limits and token counts cannot
establish subscription allowance. Requested models never fill backend fields.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
import json
from typing import Any

import claude_questions
import codex_questions
import question_model as m


class Kind(StrEnum):
    QUESTION = "question"
    APPROVAL = "approval"
    STOP = "stop"
    RESULT = "result"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class UsageEvidence:
    value: bool | None
    reason: str
    evidence: str | None = None


@dataclass(frozen=True)
class Event:
    kind: Kind
    turn_id: str | None
    request_id: str | None = None
    event_id: str | None = None
    requested_backend: str | None = None
    effective_backend: str | None = None
    usage: UsageEvidence = UsageEvidence(None, "no structured usage evidence")
    result: str | None = None
    completed: bool = False
    success: bool | None = None
    payload: Mapping[str, Any] | None = None
    phase: str | None = None


def _str(obj: object, *keys: str) -> str | None:
    if isinstance(obj, Mapping):
        for key in keys:
            value = obj.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def usage_evidence(obj: object) -> UsageEvidence:
    """Parse the v1 contract; the trusted adapter must qualify its provenance."""
    if isinstance(obj, Mapping):
        limits = obj.get("rateLimits")
        if isinstance(limits, Mapping) and limits.get("limitId") == "codex":
            reached = limits.get("rateLimitReachedType")
            known = (
                "rate_limit_reached",
                "workspace_owner_credits_depleted",
                "workspace_member_credits_depleted",
                "workspace_owner_usage_limit_reached",
                "workspace_member_usage_limit_reached",
            )
            if reached in known:
                return UsageEvidence(
                    True,
                    "native Codex account pool explicitly limited",
                    f"account/rateLimits/read:{reached}",
                )
            primary = limits.get("primary")
            secondary = limits.get("secondary")

            def remaining(window):
                return (
                    isinstance(window, Mapping)
                    and type(window.get("usedPercent")) in (int, float)
                    and 0 <= window["usedPercent"] < 100
                    and type(window.get("windowDurationMins")) in (int, float)
                    and window["windowDurationMins"] > 0
                )

            if (
                "rateLimitReachedType" in limits
                and reached is None
                and remaining(primary)
                and (secondary is None or remaining(secondary))
            ):
                return UsageEvidence(
                    False,
                    "native Codex account pool has measured allowance; model route remains unqualified",
                    "account/rateLimits/read:codex",
                )
        error, usage = obj.get("error"), obj.get("usage")
        if obj.get("codexErrorInfo") == "usageLimitExceeded" or (
            isinstance(error, Mapping)
            and error.get("codexErrorInfo") == "usageLimitExceeded"
        ):
            return UsageEvidence(
                True,
                "native Codex turn explicitly exceeded usage allowance",
                "codexErrorInfo:usageLimitExceeded",
            )
        if isinstance(error, Mapping) and "usage_limit_reached" in (
            error.get("code"),
            error.get("type"),
        ):
            return UsageEvidence(
                True, "structured subscription limit", "usage_limit_reached"
            )
        if isinstance(usage, Mapping):
            # Exhaustion wins contradictory availability observations.
            keys = ("subscription_limit_reached", "usage_limit_reached")
            if any(usage.get(key) is True for key in keys):
                return UsageEvidence(
                    True, "structured subscription limit", "usage_limit_reached"
                )
            if usage.get("subscription_available") is True or any(
                usage.get(key) is False for key in keys
            ):
                return UsageEvidence(
                    False,
                    "explicit subscription availability",
                    "subscription_available",
                )
    return UsageEvidence(
        None, "no qualified subscription availability or limit evidence"
    )


def _base(raw: Mapping[str, Any], kind: Kind, **changes: Any) -> Event:
    return replace(
        Event(
            kind,
            _str(raw, "turn_id", "turnId"),
            request_id=_str(raw, "request_id", "requestId", "tool_use_id"),
            event_id=_str(raw, "event_id"),
            requested_backend=_str(raw, "requested_backend", "requestedModel"),
            effective_backend=_str(raw, "effective_backend"),
            usage=usage_evidence(raw),
            payload=dict(raw),
        ),
        **changes,
    )


def _content(item: Mapping[str, Any]) -> str | None:
    content = item.get("content")
    if isinstance(content, list):
        parts = [
            part["text"]
            for part in content
            if isinstance(part, Mapping)
            and part.get("type") in ("text", "output_text")
            and isinstance(part.get("text"), str)
        ]
        return "\n".join(parts) or None
    return _str(item, "text", "content")


def _question(raw: Mapping[str, Any], provider: str) -> Event | None:
    tool = raw.get("tool_name")
    expected = (
        ("AskUserQuestion",)
        if provider == "claude"
        else ("request_user_input", "request_user_input_async")
    )
    if tool not in expected:
        return None
    adapter = claude_questions if provider == "claude" else codex_questions
    try:
        hook = m.parse_hook_input(
            dict(raw), m.AgentKind.CLAUDE if provider == "claude" else m.AgentKind.CODEX
        )
    except (TypeError, ValueError):
        return _base(raw, Kind.UNKNOWN)
    response = raw.get("tool_response", raw.get("response"))
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            response = None
    if hook.event is m.HookEvent.POST_TOOL_USE:
        observed = adapter.observe(hook, response)
        if observed is m.LifecycleKind.NATIVE_ANSWER:
            return _base(
                raw,
                Kind.QUESTION,
                phase="answer",
                payload=response if isinstance(response, Mapping) else {},
            )
        # Async accepted:true never consumes an answer or creates a fresh ask.
        return _base(raw, Kind.QUESTION, phase="ack")
    ask = adapter.detect(hook)
    if ask is None or not adapter.normalize(ask):
        return _base(raw, Kind.UNKNOWN)
    return _base(raw, Kind.QUESTION, phase="request", payload=dict(hook.tool_input))


def parse_event(
    raw: object, provider: str | None = None, *, route: str = "daemon"
) -> Event:
    """Parse known native shapes. Unknown/truncated forms cannot prove completion.

    Identity fields remain lookup keys. The control transport must authenticate
    provenance and supply any missing native turn correlation before reduction.
    A final message is output, not proof that the user task was accepted.
    """
    if not isinstance(raw, Mapping):
        return Event(Kind.UNKNOWN, None)
    if provider not in ("claude", "codex") or route not in ("exec", "daemon"):
        return _base(raw, Kind.UNKNOWN)
    if raw.get("truncated") is True or raw.get("incomplete") is True:
        return _base(raw, Kind.UNKNOWN)
    question = _question(raw, provider)
    if question is not None:
        return question
    typ = _str(raw, "hook_event_name", "type")
    if typ == "PermissionRequest":
        return _base(raw, Kind.APPROVAL, phase="request")
    if typ in ("Stop", "SessionEnd", "turn.aborted", "turn.cancelled"):
        return _base(raw, Kind.STOP)
    envelope = raw
    if provider == "codex" and typ in ("event_msg", "response_item"):
        if not isinstance(raw.get("payload"), Mapping):
            return _base(raw, Kind.UNKNOWN)
        envelope = raw["payload"]
        if typ == "event_msg":
            typ = _str(envelope, "type")
    if provider == "codex":
        if (route == "daemon" and typ == "task_complete") or (
            route == "exec" and typ == "turn.completed"
        ):
            return _base(
                raw,
                Kind.RESULT,
                completed=True,
                success=True,
                result=_str(envelope, "last_agent_message", "result", "text"),
            )
        if route == "exec" and typ == "turn.failed":
            return _base(raw, Kind.RESULT, completed=True, success=False)
        if (
            typ == "response_item"
            and envelope.get("role") == "assistant"
            and envelope.get("phase") == "final_answer"
        ):
            return _base(raw, Kind.RESULT, result=_content(envelope))
        if route == "exec" and typ == "item.completed":
            item = raw.get("item")
            if isinstance(item, Mapping) and item.get("type") == "agent_message":
                return _base(raw, Kind.RESULT, result=_str(item, "text"))
    if provider == "claude" and typ == "result":
        subtype = _str(raw, "subtype") or ""
        failed = raw.get("is_error") is True or subtype.startswith("error")
        if failed or (subtype == "success" and raw.get("is_error") is False):
            return _base(
                raw,
                Kind.RESULT,
                completed=True,
                success=not failed,
                result=_str(raw, "result"),
            )
    return _base(raw, Kind.UNKNOWN)


def callback_filter(event: Event) -> bool:
    """Suppress only usage-only notices, after state/output is durably retained."""
    return not (
        event.usage.value is True
        and not event.result
        and not event.completed
        and event.kind is Kind.UNKNOWN
    )
