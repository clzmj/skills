#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///


"""Controller-only confined read/remote mediator; no shell or registration API.

This is the fallback boundary for offline qualification, not a native hook.
PER-62 must prove models have access ONLY to a qualified mediated surface before
using it in a live run. A caller with arbitrary Python execution can bypass a
library; native modes therefore remain refused. Scope comes from trusted state,
never the native event. No command, stdin, patch, child or container is executed.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
from pathlib import PurePosixPath
import stat

from guard_adapters import normalize_claude, normalize_codex
from guard_binding import BindingRegistry, BoundRun, NativeIdentity, RunSpec
from guard_policy import (
    DecisionKind,
    GuardDecision,
    PolicyContext,
    Profile,
    RemoteGrant,
    ToolIntent,
    evaluate,
)
import ticket_guard


class BrokerDenied(RuntimeError):
    pass


@dataclass(frozen=True)
class Scope:
    """Trusted controller scope, kept outside model-accessible config."""

    run_id: str
    generation: int
    profile: Profile
    read_files: tuple[str, ...]
    remote_grants: tuple[RemoteGrant, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "profile", Profile(self.profile))
        object.__setattr__(self, "read_files", tuple(self.read_files))
        object.__setattr__(self, "remote_grants", tuple(self.remote_grants))


def validate_ticket(spec: RunSpec) -> None:
    # An empty mapping deliberately excludes ambient GROKBOT_* variables.
    ticket = ticket_guard.load(spec.task_id, {})
    if ticket.id != spec.ticket_id:
        raise BrokerDenied("ticket no longer matches the admitted run")


def unqualified_config(spec: RunSpec) -> None:
    raise BrokerDenied("effective serving configuration has no qualified observer")


_PROTECTED = frozenset(
    {
        ".git",
        ".codex",
        ".claude",
        ".agents",
        ".aws",
        ".ssh",
        ".gnupg",
        ".env",
        ".local",
        ".config",
        "credentials",
        "secrets",
    }
)


def _parts(name: str) -> tuple[str, ...]:
    path = PurePosixPath(name)
    # Compare raw components as PurePath drops '.' and duplicate separators.
    raw = name.split("/")
    if path.is_absolute() or any(part in ("", ".", "..") for part in raw):
        raise BrokerDenied("read requires an exact approved relative file")
    if any(
        part.casefold() in _PROTECTED or part.casefold().startswith(".env.")
        for part in raw
    ):
        raise BrokerDenied("provider/Git/private state is protected")
    return tuple(raw)


def read_approved(root: str, name: str, approved: tuple[str, ...]) -> str:
    """Read an exact controller-selected regular file without following links.

    Descriptor-relative traversal with O_NOFOLLOW closes symlink/parent swaps.
    No directory discovery, shell, network or recursive glob is available.
    This is an explicit file allowlist, not a secret classifier for file content.
    """
    parts = _parts(name)
    if name not in approved:
        raise BrokerDenied("file is outside the controller read allowlist")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            os.close(directory)
            directory = child
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(descriptor, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise BrokerDenied("file must be regular and not hard-linked")
            data = source.read(1_048_577)
            if len(data) > 1_048_576:
                raise BrokerDenied("file exceeds broker read limit")
            return data.decode("utf-8")
    finally:
        os.close(directory)


class GuardBroker:
    """The trusted controller holds this object; models receive no Python handle.

    Native hooks are never invoked or trusted here. Policy/runtime failures
    deny before invoking fixed effect handlers. The only handlers are bounded
    file reads and a separately scoped trusted remote gateway.
    """

    def __init__(
        self,
        registry: BindingRegistry,
        scope: Scope,
        *,
        ticket_check: Callable[[RunSpec], None] = validate_ticket,
        config_check: Callable[[RunSpec], None] = unqualified_config,
        remote_gateway: Callable[[str, Mapping[str, object]], object] | None = None,
        policy: Callable[[ToolIntent, PolicyContext], GuardDecision] = evaluate,
    ):
        self.registry, self.scope = registry, scope
        self.config_check = config_check
        self.ticket_check, self.remote_gateway, self.policy = (
            ticket_check,
            remote_gateway,
            policy,
        )

    def call(
        self, identity: NativeIdentity, turn_id: str, request_id: str, event: object
    ) -> object:
        try:
            bound = self.registry.resolve(identity, turn_id)
            spec = bound.spec
            if (spec.run_id, spec.generation) != (
                self.scope.run_id,
                self.scope.generation,
            ):
                raise BrokerDenied("resolved authority does not own this broker")
            self.ticket_check(spec)
            self.config_check(spec)
            if PolicyContext(spec.mode).profile != self.scope.profile:
                raise BrokerDenied(
                    "profile conflicts with the immutable run specification"
                )
            normalizer = (
                normalize_codex if identity.provider == "codex" else normalize_claude
            )
            intent = normalizer(event)
            context = PolicyContext(
                self.scope.profile, spec.ticket_id, self.scope.remote_grants
            )
            decision = self.policy(intent, context)
            if not isinstance(decision, GuardDecision):
                raise BrokerDenied("malformed policy response")
            if decision.kind is DecisionKind.PENDING:
                self.registry.enqueue_question(
                    identity,
                    turn_id,
                    request_id,
                    {"kind": "authorization", "case_id": decision.case_id},
                )
                raise BrokerDenied("authorization pending; dependent work denied")
            if decision.kind is not DecisionKind.ALLOW:
                raise BrokerDenied(decision.reason)

            def perform(current: BoundRun) -> object:
                if current.spec != spec:
                    raise BrokerDenied("authority changed before the effect")
                self.ticket_check(current.spec)
                self.config_check(current.spec)
                checked = self.policy(intent, context)
                if (
                    not isinstance(checked, GuardDecision)
                    or checked.kind is not DecisionKind.ALLOW
                ):
                    raise BrokerDenied("policy changed before the effect")
                if intent.tool_name == "Read":
                    if set(intent.arguments) != {"file_path"}:
                        raise BrokerDenied("read requires only file_path")
                    name = intent.arguments["file_path"]
                    if not isinstance(name, str):
                        raise BrokerDenied("read file_path must be a string")
                    return read_approved(
                        current.spec.worktree, name, self.scope.read_files
                    )
                if intent.tool_name.startswith("mcp__") and self.remote_gateway:
                    # Exact grants pin method/arguments; the fixed gateway also
                    # owns remote-side scope. No generic network/MCP proxy.
                    return self.remote_gateway(intent.tool_name, intent.arguments)
                raise BrokerDenied("operation has no qualified broker handler")

            return self.registry.guarded_effect(identity, turn_id, perform)
        except BrokerDenied:
            raise
        except Exception as error:
            # Do not copy exception contents: native/path/parser errors could
            # carry private bytes. Diagnostics identify the class only.
            raise BrokerDenied(f"guard unavailable: {type(error).__name__}") from None
