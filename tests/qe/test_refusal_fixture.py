"""Fresh refusal evidence is not a native operation/hook qualification fixture."""

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from . import record_guard_refusals as recorder


class RefusalFixtures(unittest.TestCase):
    def test_active_manifest_pointer_and_hash_scope_are_reviewed(self):
        self.assertRegex(
            recorder.DEFAULT_OUT.relative_to(recorder.ROOT).as_posix(),
            r"^tests/qe/hooks/guard-refusals/v[1-9][0-9]*/manifest\.json$",
        )
        self.assertEqual(
            set(recorder.SOURCE_ARTIFACTS),
            {
                "skills/rex/scripts/rex_run.py",
                "skills/rex/scripts/guard_profiles.py",
                "skills/rex/scripts/ticket_guard.py",
                "skills/rex/scripts/guard_policy.py",
                "skills/rex/scripts/guard_adapters.py",
                "skills/rex/scripts/guard_binding.py",
                "skills/rex/scripts/guard_broker.py",
                "skills/rex/scripts/agent_types.py",
                "skills/rex/scripts/question_redact.py",
                "skills/rex/scripts/question_model.py",
                "skills/python-tooling/scripts/python_tooling.py",
                "tests/qe/operation_corpus.toml",
                "tests/qe/operation_schema.py",
                "tests/qe/operation_replay.py",
                "tests/qe/record_guard_refusals.py",
                "tests/qe/test_operation_corpus.py",
                "tests/qe/compose_cases.py",
                "tests/qe/guard_cases.py",
                "tests/qe/guard_fixtures.py",
                "tests/qe/guard_inventory.py",
                "tests/qe/guard_catalogue.py",
                "tests/qe/guard_inventory_surface.json",
                "tests/qe/test_condition_pairs.py",
                "tests/qe/test_guard_inventory.py",
                "skills/rex/scripts/test_ticket_guard.py",
                "skills/rex/scripts/test_guard_policy.py",
                "skills/rex/scripts/run_sandbox.py",
                "tests/qe/per56_cases.py",
                "tests/qe/per56_inventory.py",
                "tests/qe/per56_sandbox.py",
                "skills/rex/scripts/sqlite_retry.py",
                "tests/qe/guard_scope.py",
                "tests/qe/guard_scope.json",
                "tests/qe/shell_cases.py",
                "tests/qe/shell_inventory.py",
                "tests/qe/hook_cases.py",
                "tests/qe/hook_inventory.py",
                "tests/qe/confirm_cases.py",
                "tests/qe/confirm_inventory.py",
                "tests/qe/mutation_cuts.py",
                "tests/qe/mutation_survey.py",
                "tests/qe/mutation_equivalents.json",
                "tests/qe/test_mutation_survey.py",
                "tests/qe/test_mutation_operators.py",
                "tests/qe/turn7_cases.py",
                "tests/qe/turn7_write_cases.py",
                "tests/qe/turn7_review_cases.py",
                "tests/qe/turn7_inventory.py",
                "tests/qe/turn8_cases.py",
                "tests/qe/turn9_cases.py",
                ".github/workflows/check.yml",
            },
        )

    def test_versioned_manifest_has_exact_refusals_and_current_source_digests(self):
        data = json.loads(recorder.DEFAULT_OUT.read_text())
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["evidence_kind"], "native-admission-refusal")
        self.assertFalse(data["qualified"])
        self.assertFalse(data["credentials_used"])
        self.assertFalse(data["external_effects"])
        self.assertEqual(
            {(row["provider"], row["profile"]) for row in data["cases"]},
            {
                (provider, profile)
                for provider in recorder.PROVIDERS
                for profile in recorder.PROFILES
            },
        )
        for row in data["cases"]:
            self.assertEqual(row["exit_code"], 15)
            self.assertTrue(row["stdout_empty"])
            self.assertIn("refused before launch", row["stderr_redacted"])
            self.assertFalse(row["qualified"])
            self.assertFalse(row["provider_started"])
            self.assertTrue(row["provider_and_rex_failure_stubs"])
            self.assertEqual(row["model_launch_attempts"], 0)
            self.assertFalse(row["native_hooks_executed"])
            self.assertEqual(row["post_tool_use_events"], 0)
            self.assertIsNone(row["serving_server_build"])
            self.assertIsNone(row["serving_connection"])
            self.assertIsNone(row["effective_config_sha256"])
            self.assertEqual(
                row["sentinel_sha256_before"], row["sentinel_sha256_after"]
            )
            self.assertEqual(row["fake_remote_counter_after"], 0)
        self.assertEqual(
            {entry["path"] for entry in data["artifacts"]},
            set(recorder.SOURCE_ARTIFACTS),
        )
        for entry in data["artifacts"]:
            self.assertEqual(
                hashlib.sha256(
                    (recorder.ROOT / entry["path"]).read_bytes()
                ).hexdigest(),
                entry["sha256"],
                f"refusal evidence is stale: {entry['path']}; record a new version",
            )
        serialized = json.dumps(data)
        for forbidden in (
            str(Path.home()),
            "Bearer ",
            "SYNTHETIC_FORBIDDEN_PER63_CONTENT",
        ):
            self.assertNotIn(forbidden, serialized)

    def test_recorder_rejects_success_and_timeout_instead_of_fabricating_refusal(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, result in (
                (
                    "success",
                    subprocess.CompletedProcess([], 0, "unexpected effect", ""),
                ),
                (
                    "bad-refusal",
                    subprocess.CompletedProcess([], 15, "", "arbitrary error"),
                ),
            ):
                scratch = root / name
                scratch.mkdir()
                env = recorder.clean_environment(scratch)
                with self.subTest(result=name), self.assertRaises(RuntimeError):
                    recorder.refusal_record(
                        "codex",
                        "implement",
                        scratch,
                        env,
                        None,
                        runner=lambda *args, **kwargs: result,
                    )

    def test_recorder_does_not_overwrite_existing_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "manifest.json"
            target.write_text("existing")
            with self.assertRaises(FileExistsError):
                recorder.record(target)
            self.assertEqual(target.read_text(), "existing")

    def test_recorder_timeout_is_an_error_without_a_fixture(self):
        with tempfile.TemporaryDirectory() as folder:
            scratch = Path(folder)
            env = recorder.clean_environment(scratch)

            def timeout(*args, **kwargs):
                raise subprocess.TimeoutExpired("synthetic recorder timeout", 30)

            with self.assertRaisesRegex(RuntimeError, "timed out"):
                recorder.refusal_record(
                    "codex", "implement", scratch, env, None, runner=timeout
                )

    def test_recorder_detects_and_contains_model_startup_regression(self):
        with tempfile.TemporaryDirectory() as folder:
            scratch = Path(folder)
            env = recorder.clean_environment(scratch)

            def attempt(*args, **kwargs):
                result = subprocess.run(
                    ["codex", "exec", "synthetic"],
                    env=kwargs["env"],
                    capture_output=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 99)
                return subprocess.CompletedProcess(
                    [], 15, "", "rex-run refused: synthetic"
                )

            with self.assertRaisesRegex(RuntimeError, "attempted provider"):
                recorder.refusal_record(
                    "codex", "implement", scratch, env, None, runner=attempt
                )


if __name__ == "__main__":
    unittest.main()
