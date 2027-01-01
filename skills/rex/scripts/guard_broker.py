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
import hashlib
import json
import os
from pathlib import PurePosixPath
import stat

from guard_adapters import normalize_claude, normalize_codex
from guard_binding import (
    ApprovalConsumed,
    BindingRegistry,
    BoundRun,
    NativeIdentity,
    RunSpec,
)
from guard_policy import (
    DecisionKind,
    GuardDecision,
    PolicyContext,
    Profile,
    RemoteGrant,
    ToolIntent,
    evaluate,
    matching_remote_grants,
)
import ticket_guard
from question_redact import redact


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
        object.__setattr__(self, "profile", Profile.parse(self.profile))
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
    if path.is_absolute():
        raise BrokerDenied("read requires a relative path")
    if any(part in ("", ".", "..") for part in raw):
        raise BrokerDenied("read requires canonical relative components")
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
            # Waiting observations may reconcile pending IDs, but neither this
            # lookup nor a pending question can authorize an effect.
            bound = self.registry.resolve(identity, turn_id, allow_waiting=True)
            spec = bound.spec
            if (spec.run_id, spec.generation) != (
                self.scope.run_id,
                self.scope.generation,
            ):
                raise BrokerDenied("resolved authority does not own this broker")
            if PolicyContext(spec.mode).profile != self.scope.profile:
                raise BrokerDenied(
                    "profile conflicts with the immutable run specification"
                )

            def ticket_current(current: RunSpec) -> bool:
                if current != spec:
                    raise BrokerDenied("authority changed during renewal")
                self.ticket_check(current)
                return True

            def config_current(current: RunSpec) -> bool:
                self.config_check(current)
                return True

            # Calls renew authority, including an expired pending observation.
            # Expired active work remains refused; only waiting can recover.
            self.registry.renew(
                identity, validate_ticket=ticket_current, validate_config=config_current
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
                normalized = intent.payload()
                payload = {
                    "kind": "authorization",
                    "case_id": decision.case_id,
                    "intent": normalized,
                    "arguments_digest": intent.arguments_digest,
                }
                # Scan native content, never protocol digests/identifiers.
                if redact(
                    json.dumps(normalized["arguments"], sort_keys=True)
                ).secret_present:
                    raise BrokerDenied(
                        "private authorization requires a native/manual route"
                    )
                self.registry.enqueue_question(
                    identity,
                    turn_id,
                    request_id,
                    payload,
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

            if intent.tool_name.startswith("mcp__") and self.remote_gateway:
                # Read scopes are reusable. Creates persist consumption BEFORE
                # the gateway; a timeout cannot authorize a duplicate create.
                # Request IDs are deliberately not grant IDs.
                grants = matching_remote_grants(intent, context)
                if not grants:
                    raise BrokerDenied("no exact payload-bound approval")
                if grants[0].operation == "create_issue":
                    for grant in grants:
                        key = json.dumps(
                            [
                                grant.ticket_id,
                                grant.server,
                                grant.method,
                                grant.operation,
                                grant.arguments_digest,
                            ],
                            separators=(",", ":"),
                        )
                        payload_digest = hashlib.sha256(key.encode()).hexdigest()
                        approval_id = (
                            ("controller:" + grant.approval_id)
                            if grant.approval_id
                            else ("payload:" + payload_digest)
                        )
                        try:
                            self.registry.consume_approval(
                                identity,
                                turn_id,
                                approval_id,
                                payload_digest,
                                payload_digest,
                            )
                        except ApprovalConsumed:
                            continue
                        break
                    else:
                        raise BrokerDenied("no unconsumed approval for this create")
            return self.registry.guarded_effect(identity, turn_id, perform)
        except BrokerDenied:
            raise
        except Exception as error:
            # Do not copy exception contents: native/path/parser errors could
            # carry private bytes. Diagnostics identify the class only.
            raise BrokerDenied(f"guard unavailable: {type(error).__name__}") from None
