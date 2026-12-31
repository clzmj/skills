#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Offline tests for native runtime evidence validation."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qualify_runtime as qualification


FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "tests/qe/hooks/native-runtime-observations-v1.json"
)


class QualificationEvidenceTests(unittest.TestCase):
    def test_explicit_host_config_uses_dedicated_references_without_overwriting(self):
        from native_resolver import ResolverConfig

        with tempfile.TemporaryDirectory(prefix="p62-") as directory:
            home = Path(directory).resolve()
            values = {
                "SKILLS_LOCAL_REX_RESOLVER_CONTROL": "c" * 64,
                "SKILLS_LOCAL_REX_RESOLVER_REQUESTER": "r" * 64,
                "SKILLS_LOCAL_REX_CALLBACK_RECEIVER": "w" * 64,
            }
            output = qualification.init_config(home, values)
            config = ResolverConfig.load(Path(output["resolver"]))
            self.assertEqual(config.requester, "dinesh")
            callback = json.loads(Path(output["callback"]).read_text())
            self.assertNotIn("w" * 64, Path(output["callback"]).read_text())
            self.assertEqual(Path(callback["secret_file"]).read_text(), "w" * 64)
            with self.assertRaises(ValueError):
                qualification.init_config(home, values)

    def test_host_config_missing_or_shared_credentials_fail_before_writes(self):
        with tempfile.TemporaryDirectory(prefix="p62-") as directory:
            for values in (
                {},
                {
                    "SKILLS_LOCAL_REX_RESOLVER_CONTROL": "same" * 16,
                    "SKILLS_LOCAL_REX_RESOLVER_REQUESTER": "same" * 16,
                    "SKILLS_LOCAL_REX_CALLBACK_RECEIVER": "same" * 16,
                },
            ):
                with self.assertRaises(ValueError):
                    qualification.init_config(Path(directory).resolve(), values)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_recorded_fixture_is_metadata_only_and_incomplete(self) -> None:
        evidence = qualification.load_json(FIXTURE)
        self.assertEqual(
            evidence["capture_scope"],
            "version/help/schema introspection only; no model turns",
        )
        self.assertEqual(evidence["route_authorization"], "none")
        self.assertEqual(evidence["qualification"]["status"], "not_run")
        self.assertTrue(qualification.evidence_findings(evidence))

    def test_historical_projection_regenerates_exact_recorded_fixture(self):
        root = Path(__file__).resolve().parents[3]
        expected = json.loads(
            (root / "tests/qe/hooks/recorded-native-envelopes-v1.json").read_text()
        )
        self.assertEqual(qualification.historical_envelopes(root), expected)
        self.assertEqual(
            qualification.load_json(FIXTURE)["app_server_schema"][
                "protocol_generations"
            ],
            ["v1", "v2"],
        )

    def test_complete_evidence_shape_is_only_completeness(self) -> None:
        evidence = qualification.load_json(FIXTURE)
        evidence["qualification"] = {
            "status": "complete",
            "requirements": {key: "passed" for key in qualification.REQUIREMENTS},
        }
        self.assertEqual(qualification.evidence_findings(evidence), [])
        evidence["route_authorization"] = "authorized"
        self.assertTrue(qualification.evidence_findings(evidence))

    def test_changed_metadata_invalidates_fingerprint(self) -> None:
        evidence = qualification.load_json(FIXTURE)
        changed = copy.deepcopy(evidence)
        changed["tools"]["codex"]["version"] = "codex-cli changed"
        self.assertNotEqual(
            qualification.evidence_fingerprint(evidence),
            qualification.evidence_fingerprint(changed),
        )

    def test_gate_and_live_flags_are_refused(self) -> None:
        self.assertEqual(qualification.main(["check", str(FIXTURE), "--gate"]), 2)
        self.assertEqual(qualification.main(["check", str(FIXTURE), "--live"]), 2)

    def test_no_credentials_or_synthetic_events_in_fixture(self) -> None:
        raw = FIXTURE.read_text(encoding="utf-8").lower()
        for forbidden in (
            "doppler_token",
            "api_key",
            "oauth_token",
            "quota_event",
            "linear_token",
        ):
            self.assertNotIn(forbidden, raw)


if __name__ == "__main__":
    unittest.main()
