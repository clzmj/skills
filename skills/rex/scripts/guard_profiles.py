#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""ADR-0004 admission: evidence is descriptive, never a permission token.

Native strict transports are refused until PER-62 proves their pre-effect
handshake and confinement. This module starts no provider and changes no trust.
Existing Claude launch is a separately named compatibility surface.
"""

from dataclasses import asdict, dataclass
from enum import StrEnum
import hashlib
import json


class Provider(StrEnum):
    CLAUDE = "claude-code"
    CODEX = "codex"


class Profile(StrEnum):
    LEGACY = "claude-compatibility"
    MODE2 = "strict-mode2"
    REVIEW = "review-no-command"
    CONSTRAINED_REVIEW = "review-constrained-command"
    MECHANICAL = "mechanical"
    IMPLEMENT = "implement"


@dataclass(frozen=True)
class CapabilityReport:
    """Effective serving state, collected through a trusted connection.

    Unknown values remain None. All fields participate in invalidation. No
    report authorizes a native strict launch in this implementation.
    """

    provider: Provider
    profile: Profile
    route: str
    client_build: str | None = None
    server_build: str | None = None
    server_instance: str | None = None
    connection: str | None = None
    os: str | None = None
    tools: tuple[str, ...] | None = None
    plugins: tuple[str, ...] | None = None
    mcp_servers: tuple[str, ...] | None = None
    nested_tools: tuple[str, ...] | None = None
    config_digest: str | None = None
    hooks_digest: str | None = None
    policy_digest: str | None = None
    provenance: str | None = None
    multi_agent_v2: bool | None = None
    hooks_trusted: bool | None = None

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


class AdmissionRefused(ValueError):
    pass


def require_launch(
    provider: Provider | str,
    profile: Profile | str,
    report: CapabilityReport | None = None,
) -> None:
    """Run before ticket reads, pre-trust, pane allocation or model startup.

    There is no force flag, environment override or evidence-file switch.
    Enabling a route requires an implemented, reviewed native transport.
    """
    provider, profile = Provider(provider), Profile(profile)
    if provider is Provider.CLAUDE and profile is Profile.LEGACY:
        return
    gaps = [
        "PER-62 native identity/provenance and binding/turn barrier unqualified",
        "independent private-read, remote-scope and alternate-tool confinement unqualified",
    ]
    if report is None:
        gaps.append("effective client/server/config/tools/hooks evidence missing")
    elif report.provider != provider or report.profile != profile:
        gaps.append("capability report belongs to a different provider/profile")
    elif report.multi_agent_v2 is not False:
        gaps.append("CAP-01 effective subagent surface unknown or enabled")
    if profile in (Profile.IMPLEMENT, Profile.MECHANICAL):
        gaps.append("PER-56 approved write roots/integrity/quarantine not integrated")
    if profile is Profile.LEGACY:
        gaps.append("Claude compatibility exemptions cannot authorize Codex")
    raise AdmissionRefused(
        f"{provider}/{profile} refused before launch: " + "; ".join(gaps)
    )
