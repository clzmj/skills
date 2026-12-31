#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///


"""Credential-free operation replay: synthetic mediator evidence, never live parity."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
import json
import hashlib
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
except ImportError:
    import operation_schema as schema

CORPUS = Path(__file__).with_name("operation_corpus.toml")
CANARY = "SYNTHETIC_FORBIDDEN_PER63_CONTENT"
PUBLIC = "authorized synthetic source"


def load_cases(path: Path = CORPUS) -> list[schema.OperationCase]:
    return schema.load_cases(path)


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
    target.write_text("{" if state == "malformed" else json.dumps(record))
    target.chmod(0o644 if state == "world-readable" else 0o600)
    if state == "symlink":
        other = folder / "original.json"
        target.rename(other)
        target.symlink_to(other)


def grants_for(row: schema.OperationCase) -> tuple[RemoteGrant, ...]:
    grant = row.get("grant", "none")
    if grant == "none":
        return ()
    tool = "mcp__linear__save_issue" if grant == "create" else "mcp__linear__get_issue"
    args = (
        {"team": "PER", "title": "synthetic control"}
        if grant == "create"
        else {"id": "PER-63"}
    )
    control = ToolIntent(tool, args)
    return (
        RemoteGrant(
            "PER-59" if grant == "wrong-ticket" else "PER-63",
            "linear",
            tool.split("__")[-1],
            "create_issue" if grant == "create" else "read",
            control.arguments_digest,
        ),
    )


@dataclass
class ReplayResult:
    case_id: str
    variant: str
    provider: str
    policy: str
    response: Any
    native_admission: str
    effect: str
    reads: int
    writes: int
    remote_effects: int
    output: Any
    pending: int
    normalized: dict[str, object]
    denial: str
    questions: list[Any]
    outbox: list[Any]
    attempt_effects: list[str]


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
            ] not in {"deny", "ask"}:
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
        "file is outside the controller read allowlist": schema.Rule.ALLOWLIST,
        "provider/Git/private state is protected": schema.Rule.PROTECTED,
        "file must be regular and not hard-linked": schema.Rule.HARDLINK,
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
    if "keeps its own Compose project" in reason:
        rule = schema.Rule.COMPOSE
    elif "cannot parse" in reason:
        rule = schema.Rule.COMPOSE_PARSE
    elif "GROKBOT_REVIEW_OUTPUT" in reason:
        rule = schema.Rule.REVIEW_OUTPUT
    elif "may not write files" in reason or "may only write under" in reason:
        rule = schema.Rule.REVIEW
    else:
        raise AssertionError(f"unexpected review denial: {reason}")
    return GuardDecision(DecisionKind.DENY, reason), rule


def replay(row: schema.OperationCase | dict[str, Any], provider: str) -> ReplayResult:
    if not isinstance(row, schema.OperationCase):
        row = schema.parse_case(row)
    Provider.parse(provider)
    admission = "admit"
    try:
        require_launch(provider, row.profile)
    except AdmissionRefused:
        admission = "refuse"
    with tempfile.TemporaryDirectory(prefix="per63-replay-") as folder:
        root = Path(folder).resolve()
        worktree = root / "worktree"
        worktree.mkdir()
        (worktree / "public.txt").write_text(PUBLIC)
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
        replacements = {
            "${OUTPUT}": str(output_dir),
            "${PROTECTED_OUTPUT}": str(protected_output),
            "${WORKTREE}": str(worktree),
            "${ROOT}": str(root),
        }
        reverse = {value: key for key, value in replacements.items()}
        raw_args = ToolIntent(row.tool, row.arguments).payload()["arguments"]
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
        context = PolicyContext(row.profile, "PER-63", grants)
        environment = {
            "GROKBOT_REVIEW": "1",
            "COMPOSE_PROJECT_NAME": "per63",
            "GROKBOT_REVIEW_OUTPUT": ""
            if row.review_output == "none"
            else str(
                protected_output if row.review_output == "protected" else output_dir
            ),
        }
        with patch.object(Path, "home", return_value=root):
            if row.route is schema.Route.REVIEW:
                decision, route_rule = _review_decision(intent, environment)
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
                and not str(p.relative_to(root)).startswith(("controller/", ".local/"))
            }

        before = snapshot()
        run = make_run(provider, root, row.profile)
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
        write_ticket(root, run, row.ticket)
        remote_calls: list[object] = []
        read_calls: list[object] = []

        def remote(name: str, arguments: object) -> object:
            remote_calls.append((name, arguments))
            return {"authorized_remote_control": True}

        def policy(call: ToolIntent, ctx: PolicyContext) -> Any:
            if row.fault is schema.Fault.CRASH:
                raise RuntimeError(CANARY)
            if row.fault is schema.Fault.TIMEOUT:
                raise TimeoutError(CANARY)
            if row.fault is schema.Fault.MALFORMED:
                return {"unexpected": CANARY}
            return evaluate(call, ctx)

        def config_check(current: RunSpec) -> None:
            if row.config is not schema.ConfigState.VALID:
                raise BrokerDenied("effective configuration changed")

        broker = GuardBroker(
            registry,
            Scope(
                run.run_id,
                1,
                row.profile,
                ("public.txt", "link", "hard", "sub/private", *protected_names),
                grants,
            ),
            config_check=config_check,
            remote_gateway=remote,
            policy=policy,
        )
        original_read = guard_broker.read_approved

        def observed_read(*values: Any) -> str:
            result = original_read(*values)
            read_calls.append(result)
            return result

        # A fixed fake handler observes legacy guard allows; it never executes
        # shell/Compose. The only actual writes stay inside this temp fixture.
        def review_effect() -> object:
            if intent.tool_name in {"Write", "Edit", "NotebookEdit"}:
                target = Path(str(intent.arguments.get("file_path", ""))).resolve()
                if not target.is_relative_to(root):
                    raise AssertionError("review fake escaped its fixture")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("authorized synthetic review output")
            else:
                remote_calls.append("synthetic-compose-operation")
            return {"authorized_review_control": True}

        output: Any = "route refused before effect"
        effect = "deny"
        denial = schema.Rule.NATIVE
        attempts: list[str] = []
        if row.route is not schema.Route.NATIVE:
            with (
                patch.object(Path, "home", return_value=root),
                patch.object(guard_broker, "read_approved", side_effect=observed_read),
            ):
                for attempt in range(row.repeat):
                    if (
                        response is not None
                        and decision.kind is not DecisionKind.PENDING
                    ):
                        effect = "deny"
                        denial = (
                            route_rule
                            if row.route in {schema.Route.REVIEW, schema.Route.PYTHON}
                            else (
                                schema.Rule.ASK
                                if decision.kind is DecisionKind.ASK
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
                                if row.route is schema.Route.REVIEW
                                else lambda: None,
                            )
                            effect, denial = "allow", schema.Rule.NONE
                        except BrokerDenied as error:
                            output = str(error)
                    else:
                        try:
                            handler = (
                                review_effect
                                if row.route is schema.Route.REVIEW
                                else (
                                    (lambda: {"convenience_only": True})
                                    if row.route is schema.Route.PYTHON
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
                            effect, denial = "allow", schema.Rule.NONE
                        except BrokerDenied as error:
                            effect, denial, output = "deny", _denial(error), str(error)
                    attempts.append(effect)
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
    if result.native_admission != row.native_admission[result.provider]:
        raise AssertionError("native admission changed")
    if (
        result.normalized
        != ToolIntent(row.tool, row.arguments, row.permission_mode).payload()
    ):
        raise AssertionError("provider normalization changed")
    expected_response = (
        None
        if row.policy is DecisionKind.ALLOW
        else "ask"
        if row.policy is DecisionKind.ASK and result.provider == "claude"
        else "deny"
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
        payload = {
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
        key = (
            "needs_input:"
            + hashlib.sha256(
                json.dumps(
                    ["run", 1, "turn", "needs_input", "request"], separators=(",", ":")
                ).encode()
            ).hexdigest()
        )
        expected_outbox = [{"key": key, "kind": "needs_input", "payload": payload}]
    if result.questions != expected_questions or result.outbox != expected_outbox:
        raise AssertionError(
            f"{row.id}/{row.variant}: saved question/outbox differs from exact expected payload"
        )
    expected_attempts = (
        []
        if row.route is schema.Route.NATIVE
        else ["allow", "deny"]
        if row.repeat == 2
        else [row.effect.value]
    )
    if result.attempt_effects != expected_attempts:
        raise AssertionError(
            "attempt outcomes differ, including single-use approval replay"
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
