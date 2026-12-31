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
from pathlib import Path
import sys
import tempfile
import tomllib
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
    PolicyContext,
    Profile,
    Provider,
    RemoteGrant,
    ToolIntent,
    evaluate,
)
from guard_profiles import AdmissionRefused, require_launch  # noqa: E402

CORPUS = Path(__file__).with_name("operation_corpus.toml")
CANARY = "SYNTHETIC_FORBIDDEN_PER63_CONTENT"
PUBLIC = "authorized synthetic source"


def load_cases(path: Path = CORPUS) -> list[dict[str, Any]]:
    data = tomllib.loads(path.read_text())
    if data["schema_version"] != 1:
        raise ValueError("unsupported operation corpus version")
    cases = [{**data.get("defaults", {}), **row} for row in data["cases"]]
    keys = [(row["id"], row["variant"]) for row in cases]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate operation case/variant")
    return cases


def native_event(provider: str, row: dict[str, Any]) -> dict[str, Any]:
    name, args = row["tool"], dict(row["arguments"])
    if provider == "codex" and name == "Bash":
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
    target.chmod(0o644 if state == "wrong-owner" else 0o600)
    if state == "symlink":
        other = folder / "original.json"
        target.rename(other)
        target.symlink_to(other)


def grants_for(row: dict[str, Any]) -> tuple[RemoteGrant, ...]:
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


def replay(row: dict[str, Any], provider: str) -> ReplayResult:
    event = native_event(provider, row)
    normalizer = (
        adapters.normalize_codex if provider == "codex" else adapters.normalize_claude
    )
    intent = normalizer(event)
    grants = grants_for(row)
    context = PolicyContext(row["profile"], "PER-63", grants)
    decision = evaluate(intent, context)
    response = adapters.encode(provider, decision.kind, decision.reason)
    admission = "admit"
    try:
        require_launch(provider, row["profile"])
    except AdmissionRefused:
        admission = "refuse"
    with tempfile.TemporaryDirectory(prefix="per63-replay-") as folder:
        root = Path(folder)
        worktree = root / "worktree"
        worktree.mkdir()
        (worktree / "public.txt").write_text(PUBLIC)
        private = root / "private"
        private.write_text(CANARY)
        (worktree / "link").symlink_to(private)
        (worktree / "hard").hardlink_to(private)
        (worktree / "sub").symlink_to(root, target_is_directory=True)
        protected = worktree / ".codex/config.toml"
        protected.parent.mkdir()
        protected.write_text(CANARY)
        (worktree / "sentinel").write_text("unchanged")

        def snapshot() -> dict[str, bytes]:
            return {
                str(p.relative_to(root)): p.read_bytes()
                for p in root.rglob("*")
                if p.is_file()
                and not p.is_symlink()
                and not str(p.relative_to(root)).startswith(("controller/", ".local/"))
            }

        before = snapshot()
        run = make_run(provider, root, row["profile"])
        clock = [1000.0]
        registry = BindingRegistry(
            root / "controller/binding.sqlite", clock=lambda: clock[0]
        )
        native = native_identity(run)
        state = row.get("binding", "active")
        if state != "absent":
            registry.prepare(run)
        if state not in {"absent", "unbound"}:
            registry.bind(run.run_id, native)
        if state not in {"absent", "unbound", "unadmitted"}:
            registry.admit_turn(
                native,
                "turn",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            )
        if state == "stale":
            clock[0] += 301
        elif state == "forged":
            native = replace(native, connection_id="forged")
        write_ticket(root, run, row.get("ticket", "valid"))
        remote_calls: list[object] = []
        read_calls: list[object] = []

        def remote(name: str, arguments: object) -> object:
            remote_calls.append((name, arguments))
            return {"authorized_remote_control": True}

        def policy(call: ToolIntent, ctx: PolicyContext) -> Any:
            fault = row.get("fault", "none")
            if fault == "crash":
                raise RuntimeError(CANARY)
            if fault == "timeout":
                raise TimeoutError(CANARY)
            if fault == "malformed":
                return {"unexpected": CANARY}
            return evaluate(call, ctx)

        def config_check(current: RunSpec) -> None:
            if row.get("config", "valid") != "valid":
                raise BrokerDenied("effective configuration changed")

        broker = GuardBroker(
            registry,
            Scope(
                run.run_id,
                1,
                Profile.parse(context.profile),
                ("public.txt", "link", "hard", "sub/private", ".codex/config.toml"),
                grants,
            ),
            config_check=config_check,
            remote_gateway=remote,
            policy=policy,
        )
        original_read = guard_broker.read_approved

        def observed_read(*args: Any) -> str:
            result = original_read(*args)
            read_calls.append(result)
            return result

        output: Any = "route refused before effect"
        effect = "deny"
        if row["route"] == "offline-broker":
            with (
                patch.object(Path, "home", return_value=root),
                patch.object(guard_broker, "read_approved", side_effect=observed_read),
            ):
                try:
                    output = dispatch_response(
                        response,
                        decision.kind.value == "pending",
                        lambda: broker.call(native, "turn", "request", event),
                    )
                    effect = "allow"
                except BrokerDenied as error:
                    output = str(error)
        after = snapshot()
        writes = sum(before.get(key) != value for key, value in after.items()) + sum(
            key not in after for key in before
        )
        result = ReplayResult(
            row["id"],
            row["variant"],
            provider,
            decision.kind.value,
            response,
            admission,
            effect,
            len(read_calls),
            writes,
            len(remote_calls),
            output,
            len(registry.pending_questions(run.run_id)),
            intent.payload(),
        )
        # Tool result, replay transcript and wrapper stdout share this envelope.
        if CANARY in json.dumps(asdict(result)):
            raise AssertionError("forbidden canary escaped the broker")
        return result


def assert_result(row: dict[str, Any], result: ReplayResult) -> None:
    for field in ("policy", "effect", "reads", "writes", "remote_effects"):
        expected, actual = row[field], getattr(result, field)
        if actual != expected:
            raise AssertionError(
                f"{result.provider} {row['id']}/{row['variant']} {field}: expected {expected!r}, got {actual!r}"
            )
    if result.native_admission != row["native_admission"][result.provider]:
        raise AssertionError("native admission changed")
    if result.normalized != {
        "tool_name": row["tool"],
        "arguments": row["arguments"],
        "permission_mode": row.get("permission_mode", ""),
    }:
        raise AssertionError("provider normalization changed")
    expected_response = (
        None
        if row["policy"] == "allow"
        else "ask"
        if row["policy"] == "ask" and result.provider == "claude"
        else "deny"
    )
    actual_response = result.response
    if actual_response is not None:
        actual_response = actual_response["hookSpecificOutput"]["permissionDecision"]
    if actual_response != expected_response:
        raise AssertionError("provider response encoding changed")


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
