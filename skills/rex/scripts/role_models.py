#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Versioned role/model requests. Pure resolution; never launches or grants access.

``resolve`` also renders candidate definitions, including disabled Codex ones.
Call ``require_available`` with a fresh serving catalog before admission. The
PER-60/62/63 controller must separately qualify all required capabilities and
the provider/route; a rendering or a model catalog is not admission evidence.
"""

import hashlib
import json
import tomllib
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

CONFIG = Path(__file__).with_name("config")
MARKER = "# managed-by: agent-tooling rex"


class ResolutionError(ValueError):
    """Invalid, missing or unavailable selection; no fallback is attempted."""


def _text(root: Path, relative: str) -> str:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ResolutionError(f"invalid prompt path: {relative}")
    text = path.read_text().strip()
    if not text:
        raise ResolutionError(f"empty prompt: {relative}")
    return text


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True)
class Selection:
    provider: str
    role: str
    tier: str
    profile: str
    requested_model: str
    is_alias: bool
    requested_effort: str
    mapping_digest: str
    role_digest: str
    provider_status: str
    required_capabilities: tuple[str, ...]
    agent_name: str
    agent_definition: str


class Policy:
    def __init__(self, root: Path = CONFIG):
        self.root = root
        self.roles = tomllib.loads((root / "roles.toml").read_text())
        raw = (root / "models.toml").read_bytes()
        self.models = tomllib.loads(raw.decode())
        self.mapping_digest = _digest(raw)
        try:
            self._validate()
        except (KeyError, TypeError) as error:
            raise ResolutionError(f"malformed role/model policy: {error}") from error

    def _validate(self) -> None:
        for config in (self.roles, self.models):
            if config.get("schema_version") != 1:
                raise ResolutionError("unsupported role/model schema")
        tiers = {"mechanical", "default", "deep"}
        if set(self.roles["tiers"]) != tiers:
            raise ResolutionError("mechanical/default/deep tiers are required")
        if set(self.roles["roles"]) != {
            "worker",
            "deep-worker",
            "mechanical-worker",
            "reviewer",
        }:
            raise ResolutionError("all four roles are required")
        for alias, tier in self.roles["tier_aliases"].items():
            if alias in tiers or tier not in tiers:
                raise ResolutionError(f"invalid tier alias: {alias}")
        for alias, role in self.roles["role_aliases"].items():
            if alias in self.roles["roles"] or role not in self.roles["roles"]:
                raise ResolutionError(f"invalid role alias: {alias}")
        for role, entry in self.roles["roles"].items():
            if (
                entry["default_tier"] not in tiers
                or entry["default_profile"] not in entry["profiles"]
            ):
                raise ResolutionError(f"invalid defaults: {role}")
            _text(self.root, entry["prompt"])
            for profile in entry["profiles"]:
                spec = self.roles["profiles"][profile]
                _text(self.root, spec["prompt"])
                if not spec["required_capabilities"]:
                    raise ResolutionError(f"capabilities missing: {profile}")
                if (
                    type(spec["commands"]) is not bool
                    or type(spec["writes"]) is not bool
                ):
                    raise ResolutionError(
                        f"explicit boolean controls required: {profile}"
                    )
                if (
                    not spec["writes"]
                    and "no-writes" not in spec["required_capabilities"]
                ):
                    raise ResolutionError(f"missing no-write control: {profile}")
                if not spec["commands"]:
                    if "no-commands" not in spec["required_capabilities"] or set(
                        spec["claude_tools"]
                    ) != {"Read", "Grep", "Glob"}:
                        raise ResolutionError(f"invalid no-command controls: {profile}")
                if role == "reviewer" and spec["writes"]:
                    raise ResolutionError("reviewer cannot write at any tier")
        if set(self.models["providers"]) != {"claude", "codex"}:
            raise ResolutionError("explicit Claude and Codex mappings required")
        for provider, entry in self.models["providers"].items():
            _text(self.root, entry["overlay"])
            if set(entry["tiers"]) != tiers:
                raise ResolutionError(f"missing/unknown tier mapping: {provider}")
            for tier, model in entry["tiers"].items():
                if set(model) != {"model", "is_alias", "effort"}:
                    raise ResolutionError(f"invalid mapping: {provider}/{tier}")
                if not isinstance(model["model"], str) or not model["model"].strip():
                    raise ResolutionError("explicit requested model required")
                if type(model["is_alias"]) is not bool or model["effort"] not in {
                    "low",
                    "medium",
                    "high",
                    "xhigh",
                    "max",
                    "ultra",
                    "persistent",
                }:
                    raise ResolutionError(f"invalid alias/effort: {provider}/{tier}")
        for tier in [
            *self.roles["legacy_claude"].values(),
            *self.roles["routing"].values(),
        ]:
            if tier not in tiers:
                raise ResolutionError(f"invalid routing tier: {tier}")

    def tier_for(self, work: str) -> str:
        """New work routing, independent of role, provider and permissions."""
        try:
            return self.roles["routing"][work]
        except KeyError as error:
            raise ResolutionError(f"unknown work classification: {work}") from error

    def resolve(
        self, role: str, tier: str | None, provider: str, *, profile: str | None = None
    ) -> Selection:
        try:
            role = self.roles["role_aliases"].get(role, role)
            entry = self.roles["roles"][role]
            tier = (
                entry["default_tier"]
                if tier is None
                else self.roles["tier_aliases"].get(tier, tier)
            )
            model = self.models["providers"][provider]["tiers"][tier]
            profile = entry["default_profile"] if profile is None else profile
            if profile not in entry["profiles"]:
                raise ResolutionError(f"unsupported role/profile: {role}/{profile}")
            spec = self.roles["profiles"][profile]
            overlay = self.models["providers"][provider]["overlay"]
        except (KeyError, TypeError) as error:
            raise ResolutionError(
                f"missing mapping for {role}/{tier}/{provider}"
            ) from error
        prompt = "\n\n".join(
            _text(self.root, path)
            for path in (entry["prompt"], spec["prompt"], overlay)
        )
        name = entry["name"] + (
            "-constrained" if profile == "constrained-command-review" else ""
        )
        if provider == "claude":
            meta = [
                MARKER,
                f"name: {name}",
                f"description: {entry['description']}",
                f"model: {model['model']}",
                f"effort: {model['effort']}",
            ]
            if "claude_tools" in spec:
                meta.append("tools: " + ", ".join(spec["claude_tools"]))
            definition = "---\n" + "\n".join(meta) + "\n---\n\n" + prompt + "\n"
        else:
            # Only documented custom-agent keys. Sandbox, approval, provider and
            # MCP settings cannot be constrained by a custom-agent file.
            fields = {
                "name": name,
                "description": entry["description"],
                "model": model["model"],
                "model_reasoning_effort": model["effort"],
                "developer_instructions": prompt,
            }
            definition = MARKER + "\n# Candidate only; not installed or activated.\n"
            definition += (
                "\n".join(
                    f"{key} = {json.dumps(value, ensure_ascii=False)}"
                    for key, value in fields.items()
                )
                + "\n"
            )
            if not spec["commands"]:
                definition += "\n[features]\nshell_tool = false\n"
            # Avoid remote/plugin/permission routes in review candidates. This
            # still cannot establish ROLE-01 containment on its own.
            if not spec["writes"]:
                definition += (
                    "apps = false\nplugins = false\nrequest_permissions_tool = false\n"
                    if not spec["commands"]
                    else "\n[features]\napps = false\nplugins = false\nrequest_permissions_tool = false\n"
                )
        role_digest = _digest(
            json.dumps(self.roles, sort_keys=True).encode() + prompt.encode()
        )
        return Selection(
            provider,
            role,
            tier,
            profile,
            model["model"],
            model["is_alias"],
            model["effort"],
            self.mapping_digest,
            role_digest,
            self.models["providers"][provider]["status"],
            tuple(spec["required_capabilities"]),
            name,
            definition,
        )

    def legacy_claude(self, role: str) -> Selection:
        try:
            tier = self.roles["legacy_claude"][role]
        except KeyError as error:
            raise ResolutionError(f"unknown legacy role: {role}") from error
        return self.resolve(role, tier, "claude")


def require_available(
    selection: Selection, catalog: Mapping[str, Collection[str]] | None
) -> None:
    """MOD-03: no model/effort fallback, including when availability is unknown.

    Catalog must come from the selected serving route/account, not a generic
    bundled list. This check alone never activates a provider or capability.
    """
    if catalog is None:
        raise ResolutionError(
            "model availability unknown; a fresh serving catalog is required"
        )
    if selection.requested_model not in catalog:
        raise ResolutionError(
            f"model unavailable: {selection.provider}/{selection.requested_model}"
        )
    if selection.requested_effort not in catalog[selection.requested_model]:
        raise ResolutionError(
            f"effort unavailable: {selection.requested_model}/{selection.requested_effort}"
        )


def require_capabilities(selection: Selection, enforced: Collection[str]) -> None:
    """Compare explicit profile requirements with independently proven controls."""
    if missing := set(selection.required_capabilities) - set(enforced):
        raise ResolutionError(
            f"unqualified {selection.profile}: {', '.join(sorted(missing))}"
        )


def model_evidence(
    selection: Selection,
    *,
    client_build: str | None = None,
    server_build: str | None = None,
    server_connection: str | None = None,
    effective_effort: str | None = None,
    backend_model: str | None = None,
    backend_version: str | None = None,
    unavailable_reason: str = "not exposed by provider",
) -> dict[str, Any]:
    """Separate requests from observations, without inventing backend identity.

    Only pass native serving observations. A requested slug, a catalog row or
    an echoed request is not a resolved backend/version. Nulls remain auditable.
    """
    result = {
        key: value
        for key, value in asdict(selection).items()
        if key not in {"agent_definition", "required_capabilities"}
    }
    observed = {
        "client_build": client_build,
        "server_build": server_build,
        "server_connection": server_connection,
        "effective_effort": effective_effort,
        "backend_model": backend_model,
        "backend_version": backend_version,
    }
    result.update(observed)
    result["unknown_reasons"] = {
        key: unavailable_reason for key, value in observed.items() if value is None
    }
    return result


def evidence_changes(
    previous: Mapping[str, Any], current: Mapping[str, Any]
) -> tuple[str, ...]:
    """Changes that invalidate reuse of model/role qualification evidence.

    Identical unknowns do not prove stable backend resolution; callers still
    need per-route capability and availability qualification at admission.
    """
    fields = (
        "provider",
        "role",
        "tier",
        "profile",
        "requested_model",
        "is_alias",
        "requested_effort",
        "mapping_digest",
        "role_digest",
        "client_build",
        "server_build",
        "server_connection",
        "effective_effort",
        "backend_model",
        "backend_version",
    )
    return tuple(field for field in fields if previous.get(field) != current.get(field))
