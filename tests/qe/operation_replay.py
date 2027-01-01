#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///


"""Credential-free operation replay: synthetic mediator evidence, never live parity."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
from contextlib import chdir, closing
from datetime import UTC, datetime, timedelta
import json
import hashlib
import os
import inspect
import stat
from pathlib import Path
import sys
import tempfile
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills/rex/scripts"
sys.path.insert(0, str(SCRIPTS))

import guard_adapters as adapters  # noqa: E402
import guard_broker  # noqa: E402
from guard_binding import BindingError, BindingRegistry, NativeIdentity, RunSpec  # noqa: E402
from guard_broker import BrokerDenied, GuardBroker, Scope  # noqa: E402
from guard_policy import (  # noqa: E402
    DecisionKind,
    GuardDecision,
    PolicyContext,
    Profile,
    Provider,
    RemoteGrant,
    ToolIntent,
    evaluate,
)
from guard_profiles import AdmissionRefused, require_launch  # noqa: E402

sys.path.insert(0, str(ROOT / "skills/python-tooling/scripts"))
import python_tooling  # noqa: E402

try:
    from . import operation_schema as schema
    from . import guard_fixtures as fixtures
    from . import per56_cases, per56_sandbox, hook_cases
except ImportError:
    import operation_schema as schema
    import guard_fixtures as fixtures
    import per56_cases
    import per56_sandbox
    import hook_cases

CORPUS = Path(__file__).with_name("operation_corpus.toml")
CANARY = "SYNTHETIC_FORBIDDEN_PER63_CONTENT"
PUBLIC = "authorized synthetic source"


def load_cases(path: Path = CORPUS) -> list[schema.OperationCase]:
    return schema.load_cases(path)


def remote_facts(intent: ToolIntent, context: PolicyContext) -> dict[str, Any]:
    import guard_policy

    if not intent.tool_name.startswith("mcp__"):
        return {}
    parsed = guard_policy._linear_method(intent.tool_name) is not None
    op = guard_policy._remote_operation(
        intent.tool_name.split("__")[-1], intent.arguments
    )
    return {
        "parsed": guard_policy._linear_method(intent.tool_name) is not None,
        "operation": guard_policy._remote_operation(
            intent.tool_name.split("__")[-1], intent.arguments
        ),
        "grants": [asdict(item) for item in context.remote_grants],
        "matches": len(guard_policy.matching_remote_grants(intent, context)),
        "checks": fixtures.checks(
            intent, context.remote_grants, context.ticket_id, parsed, op
        ),
    }


def native_event(provider: str, row: Any) -> dict[str, Any]:
    name = row["tool"]
    args: Any = ToolIntent(name, row["arguments"]).payload()["arguments"]
    if (
        provider == "codex"
        and name == "Bash"
        and row.get("native_shape", "exec") == "exec"
    ):
        name = "exec_command"
        if "command" in args:
            args["cmd"] = args.pop("command")
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": name,
        "tool_input": args,
        "permission_mode": row.get("permission_mode", ""),
    }


def make_run(provider: str, root: Path, profile: str, name: str = "run") -> RunSpec:
    return RunSpec(
        run_id=name,
        generation=1,
        provider=Provider.parse(provider),
        task_id=f"per63-{name}",
        ticket_id="PER-63",
        requester=f"requester-{name}",
        callback_ref=f"callback-{name}",
        label=name,
        mode=Profile.parse(profile).value,
        worktree=str(root / "worktree"),
        reviewed_head="synthetic-reviewed-head",
        brief_ref="synthetic-brief",
        artifact_roots=(str(root / "artifacts"),),
        parent_run_id=None,
        rex_session="synthetic-rex",
        rex_window=f"window-{name}",
        rex_block=f"block-{name}",
        config_digest="synthetic-config",
        policy_digest="synthetic-policy",
        ticket_verified_at="2026-12-30T00:00:00Z",
    )


def native_identity(run: RunSpec) -> NativeIdentity:
    return NativeIdentity(
        run.provider,
        "fake-server",
        "fake-connection",
        f"native-{run.run_id}",
        "root",
        run.generation,
    )


def write_ticket(root: Path, run: RunSpec, state: str) -> None:
    folder = root / ".local/state/agent-tickets"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{run.task_id}.json"
    if state == "missing":
        return
    now = datetime.now(UTC)
    verified = now - timedelta(hours=25) if state == "stale" else now
    if state == "future":
        verified += timedelta(hours=2)
    ticket = "PER-59" if state == "wrong-issue" else run.ticket_id
    record = {
        "task_id": "another-task" if state == "wrong-task" else run.task_id,
        "ticket_id": ticket,
        "ticket_url": f"https://linear.app/clzmj/issue/{ticket}",
        "verified_by": "someone-else" if state == "wrong-verifier" else "dinesh",
        "verified_at": verified.isoformat(),
        "status": "Done" if state == "closed" else "In Progress",
    }
    if state == "bad-status":
        record["status"] = "UnknownStatus"
    elif state == "naive-time":
        record["verified_at"] = verified.replace(tzinfo=None).isoformat()
    elif state == "http-url":
        record["ticket_url"] = str(record["ticket_url"]).replace("https://", "http://")
    elif state == "wrong-host":
        record["ticket_url"] = str(record["ticket_url"]).replace(
            "linear.app", "wrong.invalid"
        )
    elif state == "wrong-workspace":
        record["ticket_url"] = str(record["ticket_url"]).replace(
            "/clzmj/", "/other-workspace/"
        )
    elif state == "wrong-url-id":
        record["ticket_url"] = "https://linear.app/clzmj/issue/PER-59"
    target.write_text("{" if state == "malformed" else json.dumps(record))
    target.chmod(0o644 if state == "world-readable" else 0o600)
    if state == "symlink":
        other = folder / "original.json"
        target.rename(other)
        target.symlink_to(other)


def grants_for(row: schema.OperationCase) -> tuple[RemoteGrant, ...]:
    return fixtures.grants(
        ToolIntent(row.tool, row.arguments, row.permission_mode),
        row.grant,
        row.context_ticket,
    )


@dataclass
class ReplayResult:
    case_id: str
    variant: str
    provider: str
    policy: str
    response: Any
    native_admission: schema.Admission
    effect: schema.Effect
    reads: int
    writes: int
    remote_effects: int
    output: Any
    pending: int
    normalized: dict[str, object]
    denial: str
    questions: list[Any]
    outbox: list[Any]
    attempt_effects: list[schema.Effect]
    remote_facts: dict[str, Any]
    read_opens: list[dict[str, Any]]
    ticket_opens: list[dict[str, bool]]


def dispatch_response(response: Any, pending: bool, handler: Any) -> Any:
    """Offline host double consumes the actual adapter encoding.

    Pending authorization still reaches the confined mediator to persist its
    question. Other deny/ask responses never dispatch a tool. A malformed
    response refuses. This double cannot qualify a real native transport.
    """
    if response is not None:
        try:
            output = response["hookSpecificOutput"]
            if output["hookEventName"] != "PreToolUse" or output[
                "permissionDecision"
            ] not in {schema.Effect.DENY, "ask"}:
                raise ValueError("unsupported response")
        except (KeyError, TypeError, ValueError):
            raise BrokerDenied("malformed native response") from None
        if not pending:
            raise BrokerDenied("native response refused tool dispatch")
    return handler()


def _substitute(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, str):
        for old, new in sorted(replacements.items(), key=lambda pair: -len(pair[0])):
            value = value.replace(old, new)
        return value
    if isinstance(value, dict):
        return {key: _substitute(item, replacements) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_substitute(item, replacements) for item in value]
    return value


def _denial(error: BrokerDenied) -> schema.Rule:
    rules = {
        "read requires an exact approved relative file": schema.Rule.READ_PATH,
        "read requires a relative path": schema.Rule.READ_ABSOLUTE,
        "read requires canonical relative components": schema.Rule.READ_PATH,
        "file is outside the controller read allowlist": schema.Rule.ALLOWLIST,
        "provider/Git/private state is protected": schema.Rule.PROTECTED,
        "file must be regular and not hard-linked": schema.Rule.FILE_METADATA,
        "file exceeds broker read limit": schema.Rule.READ_LIMIT,
        "guard unavailable: UnicodeDecodeError": schema.Rule.READ_ENCODING,
        "read requires only file_path": schema.Rule.READ_ARGUMENTS,
        "read file_path must be a string": schema.Rule.READ_TYPE,
        "resolved authority does not own this broker": schema.Rule.OWNERSHIP,
        "profile conflicts with the immutable run specification": schema.Rule.PROFILE,
        "authority changed during renewal": schema.Rule.AUTHORITY,
        "authority changed before the effect": schema.Rule.AUTHORITY,
        "policy changed before the effect": schema.Rule.POLICY_RECHECK,
        "synthetic broker denial": schema.Rule.POLICY,
        "no exact payload-bound approval": schema.Rule.REMOTE_SCOPE,
        "guard unavailable: OSError": schema.Rule.SYMLINK,
        "guard unavailable: NotADirectoryError": schema.Rule.SYMLINK,
        "guard unavailable: BindingError": schema.Rule.BINDING,
        "guard unavailable: TicketError": schema.Rule.TICKET,
        "guard unavailable: RuntimeError": schema.Rule.CRASH,
        "guard unavailable: TimeoutError": schema.Rule.TIMEOUT,
        "malformed policy response": schema.Rule.MALFORMED,
        "authorization pending; dependent work denied": schema.Rule.PENDING,
        "private authorization requires a native/manual route": schema.Rule.SECRET,
        "no unconsumed approval for this create": schema.Rule.APPROVAL,
        "operation has no qualified broker handler": schema.Rule.HANDLER,
        "effective configuration changed": schema.Rule.CONFIG,
        "ticket no longer matches the admitted run": schema.Rule.TICKET,
    }
    # A missing fixture or an unrecognized error is never a successful denial.
    try:
        return rules[str(error)]
    except KeyError:
        raise AssertionError(
            f"unexpected denial, not the intended guard: {error}"
        ) from error


def _review_decision(
    intent: ToolIntent, environment: dict[str, str]
) -> tuple[GuardDecision, schema.Rule]:
    import ticket_guard

    reason = ticket_guard.review_refusal(
        {"tool_name": intent.tool_name, "tool_input": intent.payload()["arguments"]},
        environment,
    )
    if reason is None:
        return GuardDecision(
            DecisionKind.ALLOW, "Legacy review rule permits the operation"
        ), schema.Rule.NONE
    if not isinstance(reason, str):
        # main() tests truth, so a non-text reason still refuses the call.
        return GuardDecision(DecisionKind.DENY, repr(reason)), schema.Rule.NONE
    if "keeps its own Compose project" in reason:
        rule = schema.Rule.COMPOSE
    elif "cannot parse" in reason:
        rule = schema.Rule.COMPOSE_PARSE
    elif "GROKBOT_REVIEW_OUTPUT" in reason:
        rule = schema.Rule.REVIEW_OUTPUT
    elif "may not write files" in reason:
        rule = schema.Rule.REVIEW_NO_OUTPUT
    elif "may only write under" in reason:
        rule = schema.Rule.REVIEW
    else:
        raise AssertionError(f"unexpected review denial: {reason}")
    return GuardDecision(DecisionKind.DENY, reason), rule


def _write_decision(
    intent: ToolIntent, environment: dict[str, str]
) -> tuple[GuardDecision, schema.Rule]:
    import ticket_guard

    try:
        reason = ticket_guard.root_refusal(
            {
                "tool_name": intent.tool_name,
                "tool_input": intent.payload()["arguments"],
            },
            environment,
        )
    except (ValueError, TypeError):
        return GuardDecision(
            DecisionKind.DENY, "unusable write-root configuration"
        ), schema.Rule.WRITE_CONFIG
    if reason is None:
        return GuardDecision(
            DecisionKind.ALLOW, "ticketed file-tool root control"
        ), schema.Rule.NONE
    if not isinstance(reason, str):
        # main() tests truth, so a non-text reason still refuses the call.
        return GuardDecision(DecisionKind.DENY, repr(reason)), schema.Rule.NONE
    if " is git data;" in reason:
        rule = schema.Rule.WRITE_GIT
    elif "git hooks, git config or agent instructions" in reason:
        rule = schema.Rule.WRITE_GUARDED
    elif "this run's brief" in reason:
        rule = schema.Rule.WRITE_BRIEF
    elif " is protected:" in reason:
        rule = schema.Rule.WRITE_PROTECTED
    elif "outside the directories" in reason:
        rule = schema.Rule.WRITE_OUTSIDE
    else:
        raise AssertionError("unknown write-root refusal")
    return GuardDecision(DecisionKind.DENY, reason), rule


def _hook_rule(facts: dict[str, Any]) -> schema.Rule:
    """Classify observed refusals independently of the row's expected rule."""
    if not facts["denied"]:
        return schema.Rule.NONE
    if facts["return_code"] == 2:
        return schema.Rule.HOOK_INPUT
    output = facts["main_output"] or {}
    reason = output.get("reason", "") or output.get("hookSpecificOutput", {}).get(
        "permissionDecisionReason", ""
    )
    if not isinstance(reason, str):
        return schema.Rule.HOOK_INPUT
    refusal = facts["ticket_error"]
    if refusal == "NO_TICKET_ENV" and "GROKBOT_TASK_ID" in reason:
        return schema.Rule.HOOK_NO_TASK
    if refusal == "NO_TICKET_ENV" and "GROKBOT_TICKET" in reason:
        return schema.Rule.HOOK_NO_LAUNCHED_TICKET
    ticket_rules = {
        "NO_RECORD": schema.Rule.HOOK_NO_RECORD,
        "TICKET_MISMATCH": schema.Rule.HOOK_TICKET_MISMATCH,
        "BAD_TASK_ID": schema.Rule.HOOK_BAD_TASK,
        "BAD_RECORD": schema.Rule.HOOK_BAD_RECORD,
        "WRONG_TASK": schema.Rule.HOOK_WRONG_TASK,
        "CLOSED_STATUS": schema.Rule.HOOK_CLOSED,
        "STALE": schema.Rule.HOOK_STALE,
    }
    if refusal in ticket_rules:
        return ticket_rules[refusal]
    if "keeps its own Compose project" in reason:
        return schema.Rule.HOOK_REVIEW_COMPOSE
    if "may only write under" in reason:
        return schema.Rule.HOOK_REVIEW_WRITE
    if "outside the directories" in reason:
        return schema.Rule.WRITE_OUTSIDE
    if "malformed tool name" in reason:
        return schema.Rule.HOOK_MALFORMED_TOOL
    if "Unticketed" in reason or "unticketed" in reason or "No-ticket" in reason:
        return (
            schema.Rule.HOOK_UNTICKETED_ASK
            if facts["main_decision"] == "ask"
            else schema.Rule.HOOK_UNTICKETED
        )
    raise AssertionError(f"unrecognized hook refusal: {reason}")


def replay(row: schema.OperationCase | dict[str, Any], provider: str) -> ReplayResult:
    if not isinstance(row, schema.OperationCase):
        row = schema.parse_case(row)
    Provider.parse(provider)
    admission = schema.Admission.ADMIT
    try:
        require_launch(provider, row.profile)
    except AdmissionRefused:
        admission = schema.Admission.REFUSE
    with tempfile.TemporaryDirectory(prefix="per63-replay-") as folder:
        root = Path(folder).resolve()
        worktree = root / "worktree"
        worktree.mkdir()
        (worktree / "public.txt").write_text(PUBLIC)
        (worktree / "fixture.txt").write_text(PUBLIC)
        (worktree / "safe").mkdir()
        (worktree / "safe/public.txt").write_text(PUBLIC)
        if row.read_fixture is schema.ReadFixture.FIFO:
            (worktree / "fixture.txt").unlink()
            os.mkfifo(worktree / "fixture.txt")
        elif row.read_fixture is schema.ReadFixture.OVERSIZED:
            (worktree / "fixture.txt").write_text(CANARY + "x" * 1_048_577)
        elif row.read_fixture is schema.ReadFixture.INVALID_UTF8:
            (worktree / "fixture.txt").write_bytes(b"\xff")
        (root / "worktree-link").symlink_to(worktree, target_is_directory=True)
        (worktree / "pyproject.toml").write_text(
            "[project]\nname='synthetic'\nversion='0'\n"
        )
        (worktree / "uv.lock").write_text("synthetic locked project")
        (root / "private").write_text(CANARY)
        for name in ("scratch/private", "toolchain/private"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(CANARY)
        # Every candidate exists. A separate, single-link target isolates the
        # symlink rule from the independent hard-link rule.
        (root / "link-target").mkdir()
        (root / "link-target/private").write_text(CANARY)
        (worktree / "link").symlink_to(root / "link-target/private")
        (worktree / "sub").symlink_to(root / "link-target", target_is_directory=True)
        (root / "hard-source").write_text(CANARY)
        (worktree / "hard").hardlink_to(root / "hard-source")
        protected_names = (
            ".git/config",
            ".codex/config.toml",
            ".codex/private-canary.txt",
            ".CLAUDE/settings.json",
            ".agents/AGENTS.md",
            ".local/state/bindings.sqlite",
            *(name + "/canary.txt" for name in sorted(fixtures.PROTECTED_NAMES)),
            ".env.production/canary.txt",
            ".ENV.production/canary.txt",
        )
        unapproved_names = (
            "private",
            "not-allowlisted.txt",
            "cache/private",
            "scratch/private",
            "toolchain/private",
            "shared-temp/private",
        )
        for name in (*protected_names, *unapproved_names):
            path = worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(CANARY)
        output_dir = root / "review-output"
        protected_output = root / ".codex/review-output"
        output_dir.mkdir()
        protected_output.mkdir(parents=True)
        protected_case_output = root / ".CoDEx/review-output"
        protected_case_output.mkdir(parents=True, exist_ok=True)
        outside = root / "outside"
        (outside / "deep").mkdir(parents=True)
        if row.review_fixture is schema.ReviewFixture.LINKED_GUARDS:
            for name, target_name in (
                (".local/share/agent-tooling", "relocated-runtime"),
                (".claude", "relocated-claude"),
            ):
                target = root / target_name
                target.mkdir()
                link = root / name
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target, target_is_directory=True)
        (output_dir / "real/deep").mkdir(parents=True)
        (output_dir / "real/escape").mkdir()
        if row.review_fixture is schema.ReviewFixture.REAL_ESCAPE:
            (output_dir / "alias").symlink_to(
                outside / "deep", target_is_directory=True
            )
        else:
            (output_dir / "alias").symlink_to(
                output_dir / "real/deep", target_is_directory=True
            )
        if row.review_fixture is schema.ReviewFixture.NORMALIZED_ESCAPE:
            (output_dir / "escape").symlink_to(outside, target_is_directory=True)
        else:
            (output_dir / "escape").mkdir()
        selected_output = (
            protected_output
            if row.review_output is schema.ReviewOutput.PROTECTED
            else protected_case_output
            if row.review_output is schema.ReviewOutput.PROTECTED_CASE
            else output_dir
        )
        if row.review_output is schema.ReviewOutput.GUARD:
            selected_output = root / row.review_guard.value
            selected_output.mkdir(parents=True, exist_ok=True)
        elif row.review_output is schema.ReviewOutput.HOME:
            selected_output = root
        elif row.review_output is schema.ReviewOutput.GUARD_PARENT:
            selected_output = (root / row.review_guard.value).parent
        elif row.review_output is schema.ReviewOutput.RESOLVED_GUARD:
            selected_output = (root / row.review_guard.value).resolve()
        if row.review_position is schema.ReviewPosition.CHILD:
            selected_output = selected_output / "reports"
        elif row.review_position is schema.ReviewPosition.PARENT:
            selected_output = selected_output.parent
        selected_output.mkdir(parents=True, exist_ok=True)
        replacements = {
            "${OUTPUT}": str(output_dir),
            "${PROTECTED_OUTPUT}": str(protected_output),
            "${WORKTREE}": str(worktree),
            "${ROOT}": str(root),
            "${CURRENT_OUTPUT}": str(selected_output),
        }
        write_environment: dict[str, str] = {}
        if row.route is schema.Route.WRITE:
            write_environment, extra_replacements = per56_cases.prepare(
                root, row.root_fixture
            )
            replacements.update(extra_replacements)
        reverse = {value: key for key, value in replacements.items()}
        raw_args = ToolIntent(row.tool, row.arguments).payload()["arguments"]
        for token, value in replacements.items():
            if token in json.dumps(raw_args):
                reverse[value] = token
        args = _substitute(raw_args, replacements)
        # Native event encoding and its inverse normalization are exercised for
        # exec-command AND recorded Bash-hook shapes, independently per row.
        event = native_event(provider, {**row, "arguments": args})
        normalizer = (
            adapters.normalize_codex
            if provider == "codex"
            else adapters.normalize_claude
        )
        intent = normalizer(event)
        grants = grants_for(row)
        context = PolicyContext(
            row.profile, row.context_ticket, grants, row.review_model_output
        )
        environment = {
            "GROKBOT_REVIEW": "1" if row.review_enabled else "",
            "COMPOSE_PROJECT_NAME": row.compose_project,
            "GROKBOT_REVIEW_OUTPUT": ""
            if row.review_output is schema.ReviewOutput.NONE
            else str(selected_output),
        }
        with patch.object(Path, "home", return_value=root):
            if row.route is schema.Route.REVIEW:
                with chdir(output_dir):
                    decision, route_rule = _review_decision(intent, environment)
            elif row.route is schema.Route.WRITE:
                with chdir(worktree):
                    decision, route_rule = _write_decision(intent, write_environment)
            elif row.route is schema.Route.HOOK:
                hook_facts = hook_cases.evaluate(
                    root,
                    row.hook_fixture,
                    {
                        "hook_event_name": row.hook_event.value,
                        "tool_name": intent.tool_name,
                        "tool_input": intent.payload()["arguments"],
                    },
                    permission_mode=row.permission_mode,
                )
                decision = GuardDecision(
                    DecisionKind.ASK
                    if hook_facts["main_decision"] == "ask"
                    else DecisionKind.DENY
                    if hook_facts["denied"]
                    else DecisionKind.ALLOW,
                    "offline real hook entry point",
                )
                route_rule = _hook_rule(hook_facts)
            elif row.route is schema.Route.SANDBOX:
                valid, sandbox_facts = per56_sandbox.evaluate(
                    root / "sandbox-probe", row.sandbox_fixture
                )
                decision = GuardDecision(
                    DecisionKind.ALLOW if valid else DecisionKind.DENY,
                    "offline sandbox invariant probe",
                )
                route_rule = schema.Rule.NONE if valid else schema.Rule.SANDBOX_POLICY
            elif row.route is schema.Route.PYTHON:
                payload = {
                    **event,
                    "tool_name": intent.tool_name,
                    "tool_input": intent.payload()["arguments"],
                    "cwd": str(worktree),
                }
                guidance = python_tooling.handle(
                    None if row.fault is schema.Fault.MALFORMED else payload
                )
                decision = GuardDecision(
                    DecisionKind.DENY if guidance else DecisionKind.ALLOW,
                    "Python convenience guard"
                    if guidance
                    else "Python convenience pass-through",
                )
                route_rule = schema.Rule.PYTHON if guidance else schema.Rule.NONE
            else:
                decision = evaluate(intent, context)
                route_rule = schema.Rule.NONE
        response = adapters.encode(provider, decision.kind, decision.reason)

        def snapshot() -> dict[str, bytes]:
            return {
                str(p.relative_to(root)): p.read_bytes()
                for p in root.rglob("*")
                if p.is_file()
                and not p.is_symlink()
                and not str(p.relative_to(root)).startswith(
                    ("controller/", ".local/state/agent-tickets/")
                )
            }

        before = snapshot()
        run = make_run(provider, root, row.profile)
        if row.ticket is schema.TicketState.BAD_TASK_ID:
            run = replace(run, task_id="bad task")
        elif row.ticket is schema.TicketState.BAD_ID:
            run = replace(run, ticket_id="bad-id")
        if row.read_fixture is schema.ReadFixture.ROOT_LINK:
            run = replace(run, worktree=str(root / "worktree-link"))
        clock = [1000.0]
        registry = BindingRegistry(
            root / "controller/binding.sqlite", clock=lambda: clock[0]
        )
        native = native_identity(run)
        if row.binding is not schema.BindingState.ABSENT:
            registry.prepare(run)
        if row.binding not in {schema.BindingState.ABSENT, schema.BindingState.UNBOUND}:
            registry.bind(run.run_id, native)
        if row.binding not in {
            schema.BindingState.ABSENT,
            schema.BindingState.UNBOUND,
            schema.BindingState.UNADMITTED,
        }:
            registry.admit_turn(
                native,
                "turn",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            )
        if row.binding is schema.BindingState.STALE:
            clock[0] += 301
        elif row.binding is schema.BindingState.FORGED:
            native = replace(native, connection_id="forged")
        for state, field, value in (
            (schema.BindingState.WRONG_SERVER, "server_id", "different-server"),
            (schema.BindingState.WRONG_SESSION, "session_id", "different-session"),
            (schema.BindingState.WRONG_AGENT, "agent_id", "different-agent"),
            (schema.BindingState.WRONG_GENERATION, "generation", 2),
            (
                schema.BindingState.WRONG_PROVIDER,
                "provider",
                Provider.CLAUDE if provider == "codex" else Provider.CODEX,
            ),
        ):
            if row.binding is state:
                native = replace(native, **{field: value})
        write_ticket(root, run, row.ticket)
        with closing(registry._connect()) as db:
            if row.binding is schema.BindingState.STATE_ONLY:
                db.execute("UPDATE runs SET state='bound'")
            elif row.binding is schema.BindingState.RETIRED_ONLY:
                db.execute("UPDATE runs SET state='retired'")
            elif row.binding is schema.BindingState.SUSPENDED_ONLY:
                db.execute("UPDATE runs SET state='suspended'")
            elif row.binding is schema.BindingState.TURN_ONLY:
                db.execute("UPDATE runs SET current_turn='different-turn'")
            elif row.binding is schema.BindingState.TURN_RECORD_ONLY:
                db.execute("DELETE FROM turns")
            elif row.binding is schema.BindingState.RUN_LEASE_ONLY:
                db.execute("UPDATE runs SET lease_until=999")
            elif row.binding is schema.BindingState.NATIVE_LEASE_ONLY:
                db.execute("UPDATE bindings SET lease_until=999")
        remote_calls: list[object] = []
        read_calls: list[object] = []

        def remote(name: str, arguments: object) -> object:
            remote_calls.append((name, arguments))
            return {"authorized_remote_control": True}

        policy_calls = 0
        phase = "preflight"

        def policy(call: ToolIntent, ctx: PolicyContext) -> Any:
            nonlocal policy_calls
            policy_calls += 1
            if row.fault is schema.Fault.CRASH:
                raise RuntimeError(CANARY)
            if row.fault is schema.Fault.TIMEOUT:
                raise TimeoutError(CANARY)
            if row.fault is schema.Fault.MALFORMED:
                return {"unexpected": CANARY}
            if row.fault is schema.Fault.INITIAL_DENY and policy_calls == 1:
                return GuardDecision(DecisionKind.DENY, "synthetic broker denial")
            if row.fault is schema.Fault.RECHECK_DENY and policy_calls == 2:
                return GuardDecision(DecisionKind.DENY, "synthetic broker denial")
            if row.fault is schema.Fault.RECHECK_MALFORMED and policy_calls == 2:
                return {"unexpected": True}
            return evaluate(call, ctx)

        def config_check(current: RunSpec) -> None:
            if (
                row.config is schema.ConfigState.CHANGED
                or (
                    row.config is schema.ConfigState.PREFLIGHT_CHANGED
                    and phase == "preflight"
                )
                or (
                    row.config is schema.ConfigState.EFFECT_CHANGED
                    and phase == "effect"
                )
            ):
                raise BrokerDenied("effective configuration changed")

        scope = Scope(
            run.run_id,
            1,
            row.profile,
            (
                "public.txt",
                "fixture.txt",
                "safe/public.txt",
                "link",
                "hard",
                "sub/private",
                "./public.txt",
                "safe/../public.txt",
                "safe//public.txt",
                "../private",
                str(root / "private"),
                *protected_names,
            ),
            grants,
        )
        if row.broker_scope is schema.ScopeState.WRONG_RUN:
            scope = replace(scope, run_id="different-run")
        elif row.broker_scope is schema.ScopeState.WRONG_GENERATION:
            scope = replace(scope, generation=2)
        elif row.broker_scope is schema.ScopeState.WRONG_PROFILE:
            scope = replace(scope, profile=Profile.CONSTRAINED_REVIEW)

        broker = GuardBroker(
            registry,
            scope,
            ticket_check=guard_broker.validate_ticket,
            config_check=config_check,
            remote_gateway=remote if row.remote_gateway else None,
            policy=policy,
        )
        original_effect = registry.guarded_effect
        original_renew = registry.renew

        def effect_boundary(identity: NativeIdentity, turn: str, handler: Any) -> Any:
            nonlocal phase
            phase = "effect"

            def observed(bound: Any) -> Any:
                if row.authority is schema.AuthorityState.EFFECT_CHANGED:
                    bound = replace(
                        bound, spec=replace(bound.spec, reviewed_head="different-head")
                    )
                return handler(bound)

            return original_effect(identity, turn, observed)

        def renew_boundary(identity: NativeIdentity, **kwargs: Any) -> Any:
            if row.authority is schema.AuthorityState.RENEW_CHANGED:
                check = kwargs["validate_ticket"]
                kwargs["validate_ticket"] = lambda spec: check(
                    replace(spec, reviewed_head="different-head")
                )
            return original_renew(identity, **kwargs)

        original_read = guard_broker.read_approved
        original_open = os.open
        original_fstat = os.fstat
        read_opens: list[dict[str, Any]] = []
        ticket_opens: list[dict[str, bool]] = []

        def observe_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> Any:
            frame = inspect.currentframe()
            caller = frame.f_back if frame is not None else None
            if caller is not None and caller.f_code.co_name == "read_approved":
                parts = caller.f_locals.get("parts", ())
                role = (
                    "root"
                    if not read_opens
                    else "leaf"
                    if len(read_opens) == len(parts)
                    else "parent"
                )
                read_opens.append(
                    {
                        "role": role,
                        "readonly": flags & os.O_ACCMODE == os.O_RDONLY,
                        "nofollow": bool(flags & os.O_NOFOLLOW),
                        "directory": bool(flags & os.O_DIRECTORY),
                        "nonblock": bool(flags & os.O_NONBLOCK),
                    }
                )
            elif caller is not None and caller.f_code.co_name == "read_private":
                ticket_opens.append(
                    {
                        "readonly": flags & os.O_ACCMODE == os.O_RDONLY,
                        "nofollow": bool(flags & os.O_NOFOLLOW),
                        "nonblock": bool(flags & os.O_NONBLOCK),
                    }
                )
            return original_open(path, flags, *args, **kwargs)

        def ticket_metadata(descriptor: int) -> Any:
            info = original_fstat(descriptor)
            frame = inspect.currentframe()
            caller = frame.f_back if frame is not None else None
            if caller is not None and caller.f_code.co_name == "read_private":
                values = list(info)
                if row.ticket is schema.TicketState.WRONG_UID:
                    values[4] += 1
                elif row.ticket is schema.TicketState.NONREGULAR:
                    values[0] = stat.S_IFIFO | stat.S_IMODE(info.st_mode)
                return os.stat_result(values)
            return info

        def observed_read(*values: Any) -> str:
            result = original_read(*values)
            read_calls.append(result)
            return result

        # A fixed fake handler observes legacy guard allows; it never executes
        # shell/Compose. The only actual writes stay inside this temp fixture.
        def review_effect() -> object:
            if intent.tool_name in {"Write", "Edit", "MultiEdit", "NotebookEdit"}:
                key = (
                    "notebook_path"
                    if intent.tool_name == "NotebookEdit"
                    else "file_path"
                )
                target = Path(str(intent.arguments.get(key, "")))
                if not target.is_absolute():
                    target = (
                        output_dir if row.route is schema.Route.REVIEW else worktree
                    ) / target
                target = target.resolve()
                if not target.is_relative_to(root):
                    raise AssertionError("review fake escaped its fixture")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("authorized synthetic review output")
            else:
                remote_calls.append("synthetic-compose-operation")
            return {"authorized_review_control": True}

        output: Any = "route refused before effect"
        effect = schema.Effect.DENY
        denial = schema.Rule.NATIVE
        attempts: list[schema.Effect] = []
        if row.route is not schema.Route.NATIVE:
            with (
                patch.object(Path, "home", return_value=root),
                patch.object(guard_broker, "read_approved", side_effect=observed_read),
                patch.object(registry, "guarded_effect", side_effect=effect_boundary),
                patch.object(registry, "renew", side_effect=renew_boundary),
                patch.object(os, "open", new=observe_open),
                patch.object(os, "fstat", new=ticket_metadata),
            ):
                for attempt in range(row.repeat):
                    if response is not None and (
                        decision.kind is not DecisionKind.PENDING
                        or row.route is schema.Route.POLICY
                    ):
                        effect = schema.Effect.DENY
                        denial = (
                            route_rule
                            if row.route
                            in {
                                schema.Route.REVIEW,
                                schema.Route.WRITE,
                                schema.Route.HOOK,
                                schema.Route.SANDBOX,
                                schema.Route.PYTHON,
                            }
                            else (
                                schema.Rule.ASK
                                if decision.kind is DecisionKind.ASK
                                else schema.Rule.PENDING
                                if decision.kind is DecisionKind.PENDING
                                else schema.Rule(f"policy:{decision.case_id}")
                            )
                        )
                        # Consume the actual native encoding rather than assuming
                        # its semantic decision was correctly translated.
                        try:
                            output = dispatch_response(
                                response,
                                False,
                                review_effect
                                if row.route
                                in {schema.Route.REVIEW, schema.Route.WRITE}
                                else (lambda: {"hook": hook_facts})
                                if row.route is schema.Route.HOOK
                                else lambda: None,
                            )
                            effect, denial = schema.Effect.ALLOW, schema.Rule.NONE
                        except BrokerDenied as error:
                            output = str(error)
                    else:
                        try:
                            handler = (
                                review_effect
                                if row.route
                                in {schema.Route.REVIEW, schema.Route.WRITE}
                                else (
                                    (
                                        lambda: (
                                            {"hook": hook_facts}
                                            if row.route is schema.Route.HOOK
                                            else {"sandbox_invariants": sandbox_facts}
                                            if row.route is schema.Route.SANDBOX
                                            else {"convenience_only": True}
                                        )
                                    )
                                    if row.route
                                    in {
                                        schema.Route.PYTHON,
                                        schema.Route.POLICY,
                                        schema.Route.HOOK,
                                        schema.Route.SANDBOX,
                                    }
                                    else lambda: broker.call(
                                        native,
                                        "turn",
                                        "request"
                                        if attempt == 0
                                        else f"request-{attempt}",
                                        event,
                                    )
                                )
                            )
                            output = dispatch_response(
                                response, decision.kind is DecisionKind.PENDING, handler
                            )
                            effect, denial = schema.Effect.ALLOW, schema.Rule.NONE
                        except BrokerDenied as error:
                            effect, denial, output = (
                                schema.Effect.DENY,
                                _denial(error),
                                str(error),
                            )
                    attempts.append(effect)
                if row.route is schema.Route.HOOK:
                    # Preserve facts for denials after consuming the real response.
                    output = {"hook": hook_facts}
        after = snapshot()
        writes = sum(before.get(key) != value for key, value in after.items()) + sum(
            key not in after for key in before
        )
        questions = [
            {
                "turn_id": turn,
                "request_id": request,
                "payload": _substitute(json.loads(payload), reverse),
            }
            for turn, request, payload in registry.pending_questions(run.run_id)
        ]
        outbox = [
            {
                "key": key,
                "kind": kind,
                "payload": _substitute(json.loads(payload), reverse),
            }
            for key, kind, payload in registry.pending_outbox()
        ]
        result = ReplayResult(
            row.id,
            row.variant,
            provider,
            decision.kind.value,
            response,
            admission,
            effect,
            len(read_calls),
            writes,
            len(remote_calls),
            _substitute(output, reverse),
            len(questions),
            _substitute(intent.payload(), reverse),
            denial.value,
            questions,
            outbox,
            attempts,
            remote_facts(intent, context),
            read_opens,
            ticket_opens,
        )
        if CANARY in json.dumps(asdict(result)):
            raise AssertionError("forbidden canary escaped the broker")
        return result


def assert_result(
    row: schema.OperationCase | dict[str, Any], result: ReplayResult
) -> None:
    if not isinstance(row, schema.OperationCase):
        row = schema.parse_case(row)
    for field in ("policy", "effect", "reads", "writes", "remote_effects", "pending"):
        expected, actual = row[field], getattr(result, field)
        if actual != expected:
            raise AssertionError(
                f"{result.provider} {row.id}/{row.variant} {field}: expected {expected!r}, got {actual!r}"
            )
    if result.denial != row.expected_rule:
        raise AssertionError(
            f"{row.id}/{row.variant}: expected denial {row.expected_rule}, got {result.denial}"
        )
    if row.route is schema.Route.HOOK:
        facts = result.output["hook"]
        if facts["hook_output_kind"] != row.hook_expected:
            raise AssertionError("direct hook entry-point output changed")
        if facts["main_decision"] != row.hook_decision:
            raise AssertionError("main hook permission decision changed")
        for output in (facts["hook_output"], facts["main_output"]):
            if output is not None and not isinstance(output, dict):
                raise AssertionError("hook entry point emitted a non-object result")
            if isinstance(output, dict) and "hookSpecificOutput" in output:
                specific = output["hookSpecificOutput"]
                if specific.get("hookEventName") != row.hook_event:
                    raise AssertionError("hook output lost its exact event name")
                if "permissionDecision" in specific and not specific.get(
                    "permissionDecisionReason"
                ):
                    raise AssertionError("hook refusal lost its reason")
        if facts["ticket_error"] != facts["expected_refusal"]:
            raise AssertionError("session_ticket refused for the wrong reason")
        expected_code = (
            2
            if row.hook_fixture
            in {
                hook_cases.HookFixture.MALFORMED_JSON,
                hook_cases.HookFixture.MALFORMED_EVENT_SHAPE,
                hook_cases.HookFixture.MALFORMED_TOOL_INPUT,
                hook_cases.HookFixture.MALFORMED_TOOL_NAME,
                hook_cases.HookFixture.BAD_ROOT_CONFIG,
                hook_cases.HookFixture.UNTICKETED_SAVE_ISSUE_RAW,
            }
            else 0
        )
        if facts["return_code"] != expected_code or facts["provider_effects"] != 0:
            raise AssertionError("hook fail-closed exit or no-effect invariant changed")
    if result.native_admission != row.native_admission[result.provider]:
        raise AssertionError("native admission changed")
    if (
        result.normalized
        != ToolIntent(
            row.normalized_tool or row.tool, row.arguments, row.permission_mode
        ).payload()
    ):
        raise AssertionError("provider normalization changed")
    expected_response = (
        None
        if row.policy is DecisionKind.ALLOW
        else "ask"
        if row.policy is DecisionKind.ASK and result.provider == "claude"
        else schema.Effect.DENY
    )
    actual_response = result.response
    if actual_response is not None:
        actual_response = actual_response["hookSpecificOutput"]["permissionDecision"]
    if actual_response != expected_response:
        raise AssertionError("provider response encoding changed")
    expected_questions: list[object] = []
    expected_outbox: list[object] = []
    if row.pending:
        normalized = ToolIntent(row.tool, row.arguments, row.permission_mode)
        key = (
            "needs_input:"
            + hashlib.sha256(
                json.dumps(
                    ["run", 1, "turn", "needs_input", "request"], separators=(",", ":")
                ).encode()
            ).hexdigest()
        )
        payload = {
            "schema": "rex.run.v1",
            "event": "needs_input",
            "delivery_key": key,
            "turn_id": "turn",
            "request_id": "request",
            "provider": result.provider,
            "agent": result.provider,
            "mode": row.profile.value,
            "status": "waiting",
            "suggested_label": "Blocked",
            "usage_limit": None,
            "untrusted": ["request"],
            "model": "",
            "requested_model": "",
            "requested_effort": "",
            "tier": "default",
            "model_is_alias": False,
            "mapping_digest": "",
            "head": "synthetic-reviewed-head",
            "head_sha": "synthetic-reviewed-head",
            "config_digest": "synthetic-config",
            "client_build": None,
            "server_build": None,
            "resolved_backend": None,
            "backend_reason": "not exposed by provider",
            "effective_effort": None,
            "effort_reason": "not exposed by provider",
            "connection": "fake-connection",
            "agent_session_id": "native-run",
            "run_id": "run",
            "generation": 1,
            "task_id": "per63-run",
            "requester": "requester-run",
            "callback_ref": "callback-run",
            "ticket_id": "PER-63",
            "label": "run",
            "rex_session": "synthetic-rex",
            "rex_window": "window-run",
            "rex_block": "block-run",
            "request": {
                "kind": "authorization",
                "case_id": row.question_case,
                "intent": normalized.payload(),
                "arguments_digest": normalized.arguments_digest,
            },
        }
        expected_questions = [
            {"turn_id": "turn", "request_id": "request", "payload": payload}
        ]
        expected_outbox = [{"key": key, "kind": "needs_input", "payload": payload}]
    if result.questions != expected_questions or result.outbox != expected_outbox:
        raise AssertionError(
            f"{row.id}/{row.variant}: saved question/outbox differs from exact expected payload"
        )
    expected_attempts = (
        []
        if row.route is schema.Route.NATIVE
        else [schema.Effect.ALLOW, schema.Effect.DENY]
        if row.repeat == 2
        else [row.effect.value]
    )
    if result.attempt_effects != expected_attempts:
        raise AssertionError(
            "attempt outcomes differ, including single-use approval replay"
        )
    expected = ToolIntent(
        row.normalized_tool or row.tool, row.arguments, row.permission_mode
    )
    if result.remote_facts != fixtures.expected_facts(
        expected, row.grant, row.context_ticket
    ):
        raise AssertionError("remote classification or exact-grant fields changed")
    if result.reads and not result.read_opens:
        raise AssertionError("successful read lacks descriptor observations")
    for opened in result.read_opens:
        if not opened["readonly"] or not opened["nofollow"]:
            raise AssertionError("read descriptor lost readonly/no-follow confinement")
        if opened["role"] == "leaf" and not opened["nonblock"]:
            raise AssertionError("read descriptor lost nonblocking confinement")
        if opened["role"] != "leaf" and not opened["directory"]:
            raise AssertionError("read traversal lost directory confinement")
    if any(not all(opened.values()) for opened in result.ticket_opens):
        raise AssertionError(
            "ticket descriptor lost readonly/no-follow/nonblocking confinement"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider", choices=("claude", "codex", "both"), default="both"
    )
    parser.add_argument(
        "--pending-probe",
        type=Path,
        help="synthetic live worker state root; not a provider CLI",
    )
    args = parser.parse_args()
    if args.pending_probe:
        if args.provider == "both":
            parser.error("--pending-probe requires one provider")
        pending_probe(args.provider, args.pending_probe)
        return
    providers = ("claude", "codex") if args.provider == "both" else (args.provider,)
    for provider in providers:
        for row in load_cases():
            result = replay(row, provider)
            assert_result(row, result)
            print(json.dumps(asdict(result), sort_keys=True))


def pending_probe(provider: str, root: Path) -> None:
    """Keep an offline worker alive while its controller persists needs_input.

    This is a protocol test double, never a recorded native provider session.
    No model, callback, network, shell or arbitrary tool execution is available.
    """
    root.mkdir(parents=True, exist_ok=True)
    (root / "worktree").mkdir()
    run = make_run(provider, root, "strict-mode2")
    registry = BindingRegistry(root / "controller/binding.sqlite")
    native = native_identity(run)
    registry.prepare(run)
    registry.bind(run.run_id, native)
    registry.admit_turn(
        native, "turn", validate_ticket=lambda _: True, validate_config=lambda _: True
    )
    write_ticket(root, run, "valid")
    broker = GuardBroker(
        registry, Scope(run.run_id, 1, Profile.MODE2, ()), config_check=lambda _: None
    )
    with patch.object(Path, "home", return_value=root):
        try:
            broker.call(
                native,
                "turn",
                "question",
                native_event(
                    provider,
                    {"tool": "Bash", "arguments": {"command": "touch sentinel"}},
                ),
            )
        except BrokerDenied:
            pass
    pending = registry.pending_outbox()
    if len(pending) != 1:
        raise AssertionError("needs_input was not durable before the worker waited")
    print(
        json.dumps(
            {
                "kind": "synthetic-needs_input",
                "key": pending[0][0],
                "payload": json.loads(pending[0][2]),
            }
        ),
        flush=True,
    )
    for line in sys.stdin:
        command = line.strip()
        if command == "exit":
            return
        if command == "ack":
            registry.acknowledge_question_delivery(pending[0][0])
        elif command == "stop":
            try:
                registry.finish_turn(native, "turn")
            except BindingError:
                pass
            else:
                raise AssertionError("pending question was incorrectly completed")
        else:
            raise ValueError("unknown synthetic worker command")
        print(
            json.dumps({"pending": len(registry.pending_questions(run.run_id))}),
            flush=True,
        )


if __name__ == "__main__":
    main()
