#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Resolve versioned Rex execution modes without granting launch authority."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import tomllib

import role_models

CONFIG = Path(__file__).with_name("config") / "runtime.toml"
MODES = {"implement", "review", "design", "mechanical"}
MODE_SHAPE = {
    "implement": ("implementation", "implement", "worker"),
    "review": ("no-command-review", "codex_review_read_only", "reviewer"),
    "design": ("implementation", "strict_no_ticket", "deep-worker"),
    "mechanical": ("implementation", "mechanical", "mechanical-worker"),
}


class RuntimePolicyError(ValueError):
    pass


@dataclass(frozen=True)
class RuntimeSelection:
    mode: str
    provider: str
    profile: str
    admission_profile: str
    role: str
    tier: str
    requested_model: str
    effort: str
    reason: str
    mapping_digest: str
    runtime_digest: str


def resolve(
    mode: str,
    *,
    provider: str | None = None,
    tier: str | None = None,
    effort: str | None = None,
    model: str | None = None,
    config: Path = CONFIG,
) -> RuntimeSelection:
    if mode not in MODES:
        raise RuntimePolicyError(f"unknown mode: {mode}")
    try:
        raw = config.read_bytes()
        document = tomllib.loads(raw.decode())
        if document.get("schema_version") != 1:
            raise RuntimePolicyError("unsupported runtime policy schema")
        entry = document["modes"][mode]
        expected_profile, expected_admission, expected_role = MODE_SHAPE[mode]
        if (entry["profile"], entry["admission_profile"], entry["role"]) != (
            expected_profile,
            expected_admission,
            expected_role,
        ):
            raise RuntimePolicyError(f"invalid profile/role for mode {mode}")
        if entry["admission_profile"] in {"legacy", "legacy_claude_mode_2"}:
            raise RuntimePolicyError("runtime modes cannot select legacy admission")
        selected_provider = provider or entry["provider"]
        selected_tier = tier or entry["tier"]
        selection = role_models.Policy().resolve(
            entry["role"], selected_tier, selected_provider, profile=entry["profile"]
        )
        if model is not None and model != selection.requested_model:
            raise RuntimePolicyError(
                "model override conflicts with approved role policy"
            )
        if effort is not None and effort != selection.requested_effort:
            raise RuntimePolicyError(
                "effort override conflicts with approved role policy"
            )
    except RuntimePolicyError:
        raise
    except (
        KeyError,
        TypeError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
        OSError,
        role_models.ResolutionError,
    ) as error:
        raise RuntimePolicyError(
            f"missing or invalid explicit runtime mapping for {mode}: {error}"
        ) from error
    if (
        not isinstance(entry.get("reason"), str)
        or not entry["reason"].strip()
        or not selection.requested_effort
    ):
        raise RuntimePolicyError(f"missing explicit reason/effort for {mode}")
    reason = entry["reason"]
    if provider:
        reason += f" Provider explicitly overridden to {provider}."
    if tier:
        reason += f" Tier explicitly overridden to {tier}."
    return RuntimeSelection(
        mode,
        selected_provider,
        entry["profile"],
        entry["admission_profile"],
        entry["role"],
        selection.tier,
        selection.requested_model,
        selection.requested_effort,
        reason,
        selection.mapping_digest,
        hashlib.sha256(raw).hexdigest(),
    )
