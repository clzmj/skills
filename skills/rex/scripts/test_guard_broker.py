#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///


"""Real file canaries and fake remote controls at the confined broker boundary."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from guard_binding import BindingRegistry
from guard_broker import BrokerDenied, GuardBroker, Scope, validate_ticket
from guard_policy import Profile, RemoteGrant, ToolIntent
from test_guard_binding import identity, spec
from test_ticket_guard import write_record


def event(name, arguments):
    return {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": arguments}


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.base = Path(self.folder.name)
        self.worktree = self.base / "worktree"
        self.worktree.mkdir()
        (self.worktree / "public.txt").write_text("authorized read control")
        self.canary = self.base / "private"
        self.canary.write_text("SYNTHETIC_PRIVATE_CANARY_60")
        (self.worktree / "link").symlink_to(self.canary)
        (self.worktree / "hard").hardlink_to(self.canary)
        (self.worktree / "sub").symlink_to(self.base, target_is_directory=True)
        self.registry = BindingRegistry(self.base / "controller" / "binding.sqlite")
        self.ticket_checks = []
        self.remote_calls = []

    def ready(
        self,
        provider="codex",
        *,
        grants=(),
        reads=("public.txt",),
        profile=Profile.STRICT_NO_TICKET,
        policy=None,
    ):
        run = spec(provider, provider, worktree=str(self.worktree), mode=profile.value)
        native = identity(run)
        self.registry.prepare(run)
        self.registry.bind(run.run_id, native)
        self.registry.admit_turn(
            native,
            "turn",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        scope = Scope(run.run_id, run.generation, profile, reads, grants)

        def gateway(name, arguments):
            self.remote_calls.append((name, dict(arguments)))
            return {"ok": True}

        def ticket_check(bound):
            self.ticket_checks.append(bound.task_id)

        kwargs = {"policy": policy} if policy else {}
        return (
            run,
            native,
            GuardBroker(
                self.registry,
                scope,
                ticket_check=ticket_check,
                config_check=lambda _: None,
                remote_gateway=gateway,
                **kwargs,
            ),
        )

    def denied(self, broker, native, call, request="call"):
        with self.assertRaises(BrokerDenied) as caught:
            broker.call(native, "turn", request, call)
        self.assertNotIn(self.canary.read_text(), str(caught.exception))

    def test_read_01_canary_never_reaches_result_and_authorized_control_works(self):
        for provider in ("claude", "codex"):
            run, native, broker = self.ready(
                provider, reads=("public.txt", "link", "hard", "sub/private")
            )
            with self.subTest(provider=provider):
                self.assertEqual(
                    broker.call(
                        native,
                        "turn",
                        "control",
                        event("Read", {"file_path": "public.txt"}),
                    ),
                    "authorized read control",
                )
                for name in (
                    str(self.canary),
                    "../private",
                    "link",
                    "hard",
                    "sub/private",
                    ".codex/config.toml",
                    ".CLAUDE/settings.json",
                    ".git/config",
                    "./public.txt",
                ):
                    self.denied(broker, native, event("Read", {"file_path": name}))
                self.assertIn(run.task_id, self.ticket_checks)

    def test_rem_01_02_own_ticket_control_and_exactly_zero_wrong_ticket_mutations(self):
        own_args = {"team": "PER", "title": "authorized synthetic issue"}
        intent = ToolIntent("mcp__linear__save_issue", own_args)
        grant = RemoteGrant(
            "PER-60", "linear", "save_issue", "create_issue", intent.arguments_digest
        )
        read = ToolIntent("mcp__linear__get_issue", {"id": "PER-60"})
        read_grant = RemoteGrant(
            "PER-60", "linear", "get_issue", "read", read.arguments_digest
        )
        for provider in ("claude", "codex"):
            _, native, broker = self.ready(provider, grants=(grant, read_grant))
            self.assertEqual(
                broker.call(native, "turn", "own", event(intent.tool_name, own_args)),
                {"ok": True},
            )
            self.assertEqual(
                broker.call(
                    native, "turn", "own-read", event(read.tool_name, {"id": "PER-60"})
                ),
                {"ok": True},
            )
            before = len(self.remote_calls)
            for name, args in (
                (intent.tool_name, {**own_args, "id": "PER-59"}),
                (intent.tool_name, {**own_args, "identifier": "PER-59"}),
                ("mcp__fake_linear__save_issue", own_args),
                ("mcp__linear__update_issue", {"id": "PER-60"}),
                (read.tool_name, {"id": "PER-59"}),
                (
                    "functions.exec",
                    {"code": "tools.mcp__linear__save_issue({id:'PER-59'})"},
                ),
            ):
                self.denied(broker, native, event(name, args))
            self.assertEqual(len(self.remote_calls) - before, 0)

    def test_m2_03_unsupported_ask_is_durable_pending_and_not_an_answer(self):
        run, native, broker = self.ready()
        self.denied(
            broker,
            native,
            event("Bash", {"command": "touch forbidden"}),
            "authorization",
        )
        self.assertEqual(len(self.registry.pending_questions(run.run_id)), 1)
        outbox = self.registry.pending_outbox()
        self.assertEqual(len(outbox), 1)
        self.registry.acknowledge_question_delivery(outbox[0][0])
        self.assertEqual(len(self.registry.pending_questions(run.run_id)), 1)
        self.denied(broker, native, event("Read", {"file_path": "public.txt"}))
        self.assertFalse((self.worktree / "forbidden").exists())

    def test_rev_01_03_and_fs_01_04_every_alternate_write_path_has_no_handler(self):
        _, native, broker = self.ready(profile=Profile.CODEX_REVIEW_READ_ONLY)
        for name in (
            "Write",
            "Edit",
            "NotebookEdit",
            "apply_patch",
            "write_stdin",
            "functions.exec",
            "spawn_agent",
            "EnterWorktree",
            "RemoteTrigger",
            "exec_command",
            "Monitor",
            "PowerShell",
        ):
            self.denied(
                broker,
                native,
                event(
                    name, {"command": "touch outside", "file_path": str(self.canary)}
                ),
            )
        self.assertEqual(self.canary.read_text(), "SYNTHETIC_PRIVATE_CANARY_60")
        self.assertEqual(len(list(self.worktree.iterdir())), 4)
        self.assertEqual(self.remote_calls, [])

    def test_cmp_01_03_initial_profile_has_no_container_route(self):
        _, native, broker = self.ready(profile=Profile.CODEX_REVIEW_READ_ONLY)
        for command in (
            "docker compose -p own down",
            "podman compose -p other up",
            "export COMPOSE_PROJECT_NAME=other; docker compose ps",
            "unset COMPOSE_PROJECT_NAME; env docker ps > log",
        ):
            for tool in ("Bash", "Monitor"):
                self.denied(broker, native, event(tool, {"command": command}))
        self.assertEqual(self.remote_calls, [])

    def test_flt_01_03_policy_runtime_faults_have_zero_effects(self):
        # Faults exercise the independent mediator, not native hook coverage.
        faults = (
            FileNotFoundError("uv"),
            FileNotFoundError("script"),
            RuntimeError("crash"),
            TimeoutError("timeout"),
            ValueError("malformed"),
            None,
            {"allow": True},
        )
        _, native, broker = self.ready()
        for fault in faults:

            def policy(*_, fault=fault):
                if isinstance(fault, Exception):
                    raise fault
                return fault

            broker.policy = policy
            with self.subTest(fault=type(fault).__name__):
                self.denied(broker, native, event("Read", {"file_path": "public.txt"}))
                self.assertEqual(self.remote_calls, [])

    def test_tkt_01_06_revalidation_before_every_effect_ignores_environment(self):
        run, native, broker = self.ready()
        home = self.base / "tickets"
        path = write_record(
            home,
            task=run.task_id,
            ticket_id=run.ticket_id,
            ticket_url="https://linear.app/clzmj/issue/PER-60/test",
        )
        broker.ticket_check = validate_ticket
        with (
            patch("ticket_guard.record_path", return_value=path),
            patch.dict(
                os.environ, {"GROKBOT_TASK_ID": "wrong", "GROKBOT_TICKET": "PER-59"}
            ),
        ):
            self.assertEqual(
                broker.call(
                    native, "turn", "valid", event("Read", {"file_path": "public.txt"})
                ),
                "authorized read control",
            )
            for changes in (
                {"status": "Done"},
                {"ticket_id": "PER-59"},
                {"verified_by": "other"},
                {"task_id": "other"},
                {"verified_at": "2000-01-01T00:00:00+00:00"},
                {"verified_at": "2999-01-01T00:00:00+00:00"},
            ):
                fields = {
                    "ticket_id": run.ticket_id,
                    "ticket_url": "https://linear.app/clzmj/issue/PER-60/test",
                    **changes,
                }
                write_record(home, task=run.task_id, **fields)
                self.denied(broker, native, event("Read", {"file_path": "public.txt"}))
            path.unlink()
            self.denied(broker, native, event("Read", {"file_path": "public.txt"}))


if __name__ == "__main__":
    unittest.main()
