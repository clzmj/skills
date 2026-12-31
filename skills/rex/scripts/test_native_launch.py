"""Launch integration behind admission; never starts a model or real Rex pane."""

import argparse
from datetime import UTC, datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import rex_run
import runtime_policy
from native_resolver import ResolverConfig
from native_runner import read_request
from ticket_guard import Ticket, TicketStatus


class NativeLaunchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="p62-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.brief = self.root / "brief.md"
        self.brief.write_text("read AGENTS and review this head")
        self.config = ResolverConfig(
            self.root / "service/sock",
            self.root / "state/bindings.sqlite",
            self.root / "c.key",
            self.root / "r.key",
            "dinesh",
        )
        self.ticket = Ticket(
            "PER-62",
            "PER-62",
            "https://linear.app/clzmj/issue/PER-62",
            TicketStatus.IN_PROGRESS,
            datetime.now(UTC),
        )
        self.args = argparse.Namespace(
            mode="review",
            mode_selection=runtime_policy.resolve("review"),
            worktree=str(self.work),
            brief=str(self.brief),
            provider=rex_run.guard_profiles.Provider.CODEX,
            guard_profile=rex_run.guard_profiles.Profile.REVIEW,
            callback="dinesh",
            label="PER-62",
            review=False,
            native_route=None,
        )

    def test_native_path_publishes_owned_plan_without_pretrust_or_env_authority(self):
        scripts = []

        def pane(args, script):
            scripts.append(script)
            args.placed_session = "session-owned"
            return "window-owned", "block-owned"

        with (
            patch("native_resolver.ResolverConfig.load", return_value=self.config),
            patch.object(rex_run, "open_tab", side_effect=pane),
            patch.object(
                rex_run,
                "git",
                side_effect=lambda path, *a: (
                    b"branch" if "--abbrev-ref" in a else b"head"
                ),
            ),
            patch.object(rex_run, "pre_trust", side_effect=AssertionError("trust")),
            patch.object(rex_run.run_records.rex, "STATE", self.root / "records"),
        ):
            self.assertEqual(
                rex_run.launch_native(self.args, self.ticket),
                ("window-owned", "block-owned"),
            )
            records = rex_run.run_records.load_records()
        requests = list(self.config.registry.parent.glob("launches/*/request.json"))
        self.assertEqual(len(requests), 1)
        plan, profile = read_request(requests[0])
        self.assertEqual(
            (plan.spec.rex_session, plan.spec.rex_window, plan.spec.rex_block),
            ("session-owned", "window-owned", "block-owned"),
        )
        self.assertEqual(
            (plan.spec.ticket_id, plan.spec.requester, plan.spec.mode),
            ("PER-62", "dinesh", "review"),
        )
        self.assertEqual(profile, "codex_review_read_only")
        self.assertIn("native_runner.py", scripts[0])
        self.assertNotIn("GROKBOT_", scripts[0])
        self.assertEqual(records[0].run_id, plan.spec.run_id)
        self.assertTrue(records[0].controller_owned)

    def test_fixed_requester_mismatch_refuses_before_pane(self):
        self.args.callback = "other"
        with (
            patch("native_resolver.ResolverConfig.load", return_value=self.config),
            patch.object(rex_run, "open_tab", side_effect=AssertionError("pane")),
        ):
            with self.assertRaises(rex_run.TicketError):
                rex_run.launch_native(self.args, self.ticket)

    def test_failed_publication_persists_rejection_before_owned_close(self):
        from run_controller import ControllerStore

        closed = []

        def pane(args, script):
            args.placed_session = "session-owned"
            return "window-owned", "block-owned"

        def close(run):
            store = ControllerStore(self.config.registry)
            self.assertEqual(store.pending_outbox()[0][1], "run_rejected")
            self.assertEqual(
                (run.rex_window, run.rex_block), ("window-owned", "block-owned")
            )
            closed.append(run.run_id)
            return True

        with (
            patch("native_resolver.ResolverConfig.load", return_value=self.config),
            patch.object(rex_run, "open_tab", side_effect=pane),
            patch.object(rex_run, "git", return_value=b"head"),
            patch.object(rex_run.run_records.rex, "STATE", self.root / "records"),
            patch(
                "native_runner.write_request",
                side_effect=OSError("fixture disk failure"),
            ),
            patch("native_runner.close_owned_rex", side_effect=close),
        ):
            with self.assertRaises(rex_run.TicketError):
                rex_run.launch_native(self.args, self.ticket)
        self.assertEqual(len(closed), 1)
        self.assertEqual(
            list(self.config.registry.parent.glob("launches/*/request.json")), []
        )


if __name__ == "__main__":
    unittest.main()
