#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import runtime_policy


class RuntimePolicyTests(unittest.TestCase):
    def test_mode_defaults_have_explicit_provider_model_and_effort(self):
        expected = {
            "implement": "claude",
            "design": "claude",
            "review": "codex",
            "mechanical": "codex",
        }
        for mode, provider in expected.items():
            with self.subTest(mode=mode):
                result = runtime_policy.resolve(mode)
                self.assertEqual(result.provider, provider)
                self.assertTrue(result.requested_model)
                self.assertTrue(result.effort)
                self.assertTrue(result.reason)
                self.assertEqual(len(result.runtime_digest), 64)

    def test_provider_override_uses_that_providers_explicit_mapping(self):
        result = runtime_policy.resolve("implement", provider="codex")
        self.assertEqual(result.provider, "codex")
        self.assertEqual(result.requested_model, "gpt-6.1-sol")
        self.assertEqual(result.effort, "medium")
        self.assertIn("explicitly overridden", result.reason)

    def test_routine_review_defaults_to_default_tier(self):
        self.assertEqual(runtime_policy.resolve("review").tier, "default")

    def test_missing_mode_mapping_refuses_without_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "runtime.toml"
            path.write_text("schema_version = 1\n[modes]\n")
            with self.assertRaises(runtime_policy.RuntimePolicyError):
                runtime_policy.resolve("implement", config=path)

    def test_invalid_mode_shape_and_unreadable_config_refuse(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "runtime.toml"
            path.write_text(
                'schema_version = 1\n[modes.implement]\nprovider="claude"\n'
                'profile="implementation"\nadmission_profile="legacy_claude_mode_2"\n'
                'role="worker"\ntier="default"\nreason="bad"\n'
            )
            with self.assertRaises(runtime_policy.RuntimePolicyError):
                runtime_policy.resolve("implement", config=path)
        with patch.object(Path, "read_bytes", side_effect=OSError("missing")):
            with self.assertRaises(runtime_policy.RuntimePolicyError):
                runtime_policy.resolve("implement")


if __name__ == "__main__":
    unittest.main()
