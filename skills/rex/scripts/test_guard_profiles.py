#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///


"""Native refusal is a tested outcome, never a silently skipped profile."""

from contextlib import redirect_stderr
from dataclasses import fields, replace
import io
import unittest
from unittest.mock import patch

from guard_profiles import (
    AdmissionRefused,
    CapabilityReport,
    Profile,
    Provider,
    require_launch,
)
import rex_run


class AdmissionTests(unittest.TestCase):
    def test_all_codex_profiles_and_new_claude_profiles_refuse(self):
        for provider in Provider:
            for profile in Profile:
                with self.subTest(provider=provider, profile=profile):
                    if (provider, profile) == (Provider.CLAUDE, Profile.LEGACY):
                        require_launch(provider, profile)
                    else:
                        with self.assertRaisesRegex(AdmissionRefused, "before launch"):
                            require_launch(provider, profile)

    def test_cap_01_effective_lower_layer_overrides_no_subagents(self):
        # --no-subagents is intentionally absent from authority. It does not
        # remove the effective lower-layer capability from serving state.
        report = CapabilityReport(
            Provider.CODEX, Profile.REVIEW, "exec", multi_agent_v2=True
        )
        with self.assertRaisesRegex(AdmissionRefused, "CAP-01"):
            require_launch(Provider.CODEX, Profile.REVIEW, report)
        with self.assertRaises(AdmissionRefused):
            require_launch(
                Provider.CODEX, Profile.REVIEW, replace(report, multi_agent_v2=False)
            )

    def test_cap_03_every_observed_field_invalidates_evidence(self):
        report = CapabilityReport(Provider.CODEX, Profile.REVIEW, "exec")
        for field in fields(report):
            if field.name in ("provider", "profile"):
                continue
            before = getattr(report, field.name)
            after = (
                True
                if field.name in ("multi_agent_v2", "hooks_trusted")
                else (
                    ("changed",)
                    if field.name in ("tools", "plugins", "mcp_servers", "nested_tools")
                    else "changed"
                )
            )
            with self.subTest(field=field.name):
                self.assertNotEqual(before, after)
                self.assertNotEqual(
                    report.digest, replace(report, **{field.name: after}).digest
                )

    def test_fs_int_cmp_esc_write_container_and_retry_profiles_refused(self):
        for profile in (Profile.MECHANICAL, Profile.IMPLEMENT):
            with (
                self.subTest(profile=profile),
                self.assertRaisesRegex(
                    AdmissionRefused, "PER-56.*integrity/quarantine"
                ),
            ):
                require_launch(Provider.CODEX, profile)

    def test_native_admission_refuses_before_hook_runtime_trust_or_spawn(self):
        argv = [
            "--no-ticket",
            "--reason",
            "diagnose",
            "--label",
            "per-60",
            "--role",
            "normal",
            "--worktree",
            "/missing",
            "--brief",
            "/missing",
            "--callback",
            "fake-requester",
        ]
        # This is an admission/refusal oracle, not simulated native hook fault
        # qualification. Real mediator fault injections live in broker tests.
        for profile in Profile:
            with (
                self.subTest(profile=profile),
                patch.object(rex_run, "launch_script") as launch,
                patch.object(rex_run, "pre_trust") as trust,
                patch.object(rex_run, "open_tab") as open_tab,
                patch.object(rex_run.ticket_guard, "load") as ticket,
                redirect_stderr(io.StringIO()) as errors,
            ):
                status = rex_run.main(
                    argv + ["--provider", "codex", "--guard-profile", profile]
                )
                self.assertEqual(status, 15)
                self.assertIn("refused before launch", errors.getvalue())
                for effect in (launch, trust, open_tab, ticket):
                    effect.assert_not_called()

    def test_mode_does_not_fall_back_to_claude(self):
        with self.assertRaises(AdmissionRefused):
            require_launch("codex", Profile.LEGACY)


if __name__ == "__main__":
    unittest.main()
