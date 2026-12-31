#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Encode explicit requester answers; read-only candidates never grant elevation."""

from collections.abc import Mapping
from typing import Any


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or len(value.encode()) > 16_384:
        raise ValueError("native answer must be bounded explicit text")
    return value


def prepare_reply(
    provider: str, request: Mapping[str, Any], response: Mapping[str, Any]
) -> dict[str, Any]:
    if response.get("accepted") is True:
        raise ValueError("transport acceptance is not an answer")
    if provider == "codex":
        method = request.get("method")
        if method != "item/tool/requestUserInput":
            if (
                isinstance(method, str)
                and method.endswith("requestApproval")
                and response.get("decision") in ("decline", "cancel")
            ):
                return {"decision": response["decision"]}
            raise ValueError("read-only native profile cannot grant permissions")
        params = request.get("params")
        questions = params.get("questions") if isinstance(params, Mapping) else None
        if (
            not isinstance(questions, list)
            or not questions
            or any(
                not isinstance(q, Mapping) or not isinstance(q.get("id"), str)
                for q in questions
            )
        ):
            raise ValueError("native question identities are unavailable")
        keys = [q["id"] for q in questions]
        answers = response.get("answers")
        if (
            len(set(keys)) != len(keys)
            or not isinstance(answers, Mapping)
            or set(answers) != set(keys)
        ):
            raise ValueError("answer must cover exactly the native question IDs")
        result = {}
        for key in keys:
            item = answers[key]
            values = item.get("answers") if isinstance(item, Mapping) else None
            if not isinstance(values, list) or not values:
                raise ValueError("native answer list is required")
            result[key] = {"answers": [_text(value) for value in values]}
        return {"answers": result}
    if provider == "claude":
        native = request.get("request")
        if not isinstance(native, Mapping) or native.get("subtype") != "can_use_tool":
            raise ValueError("unknown Claude control request")
        if native.get("tool_name") != "AskUserQuestion":
            if response.get("behavior") == "deny":
                return {
                    "behavior": "deny",
                    "message": _text(
                        response.get("message", "Denied by read-only profile")
                    ),
                }
            raise ValueError("read-only native profile cannot approve this tool")
        original = native.get("input")
        questions = original.get("questions") if isinstance(original, Mapping) else None
        if (
            not isinstance(questions, list)
            or not questions
            or any(
                not isinstance(q, Mapping) or not isinstance(q.get("question"), str)
                for q in questions
            )
        ):
            raise ValueError("native Claude question text keys are unavailable")
        keys = [q["question"] for q in questions]
        answers = response.get("answers")
        if (
            len(set(keys)) != len(keys)
            or not isinstance(answers, Mapping)
            or set(answers) != set(keys)
        ):
            raise ValueError("answer must cover exactly the native Claude questions")
        updated = dict(original)
        updated["answers"] = {key: _text(answers[key]) for key in keys}
        return {"behavior": "allow", "updatedInput": updated}
    raise ValueError("unsupported native answer provider")
