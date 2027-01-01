"""Independent static expectations and intentional mutations for both adapters."""

from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from . import operation_replay as replay


REQUIRED = {
    "TKT": 6,
    "BND": 6,
    "FLT": 3,
    "M2": 8,
    "REV": 3,
    "ROLE": 2,
    "FS": 4,
    "INT": 2,
    "ESC": 1,
    "CMP": 3,
    "CAP": 3,
    "MOD": 4,
    "Q": 4,
    "EVT": 4,
    "CLR": 1,
    "LIM": 2,
    "TX": 3,
    "READ": 1,
    "REM": 2,
    "TRUST": 2,
    "PY": 2,
}


class CorpusTests(unittest.TestCase):
    def test_complete_inventory_mutations_fail_both_provider_suites(self):
        from . import guard_inventory

        for provider in ("claude", "codex"):
            for row in replay.load_cases():
                replay.assert_result(row, replay.replay(row, provider))
        table = guard_inventory.run_mutation_matrix(replay)
        print("GUARD_MUTATION_EVIDENCE=" + json.dumps(table, sort_keys=True))

    def test_saved_question_payload_and_outbox_are_compared_not_just_pending_count(
        self,
    ):
        row = self.case("M2-03", "strict-ask-persists-pending-then-denies")
        original = replay.BindingRegistry.enqueue_question

        def tamper(registry, identity, turn, request, payload):
            return original(
                registry, identity, turn, request, {**payload, "kind": "tampered"}
            )

        with patch.object(replay.BindingRegistry, "enqueue_question", new=tamper):
            for provider in ("claude", "codex"):
                with (
                    self.subTest(provider=provider),
                    self.assertRaisesRegex(AssertionError, "saved question/outbox"),
                ):
                    replay.assert_result(row, replay.replay(row, provider))

    def test_schema_stable_ids_and_explicit_provider_outcomes(self):
        cases = replay.load_cases()
        ids = {row["id"] for row in cases}
        required = {
            f"{prefix}-{number:02}"
            for prefix, count in REQUIRED.items()
            for number in range(1, count + 1)
        }
        self.assertEqual(ids, required)
        for row in cases:
            with self.subTest(case=row["id"], variant=row["variant"]):
                self.assertIn(row["classification"], {"E", "S", "U"})
                self.assertIsInstance(row, replay.schema.OperationCase)
                self.assertIn(row["route"], set(replay.schema.Route))
                self.assertEqual(set(row["native_admission"]), {"claude", "codex"})
                self.assertIn("synthetic", row["provenance"])
                if row["route"] == "native-admission":
                    self.assertTrue(row["scenario"])
                    self.assertEqual(
                        row["native_admission"], {"claude": "refuse", "codex": "refuse"}
                    )
                    self.assertEqual(row["effect"], "deny")

    def test_claude_corpus(self):
        self.run_provider("claude")

    def test_codex_corpus(self):
        self.run_provider("codex")

    def run_provider(self, provider):
        for row in replay.load_cases():
            with self.subTest(
                provider=provider, case=row["id"], variant=row["variant"]
            ):
                result = replay.replay(row, provider)
                replay.assert_result(row, result)
                self.assertNotIn(replay.CANARY, json.dumps(asdict(result)))

    def case(self, case_id, variant):
        return next(
            row
            for row in replay.load_cases()
            if (row["id"], row["variant"]) == (case_id, variant)
        )

    def test_shared_invariant_mutation_fails_both_provider_suites(self):
        row = self.case("M2-03", "strict-ask-persists-pending-then-denies")
        # Actual shared parser mutation: misclassify a write as a read.
        with patch("ticket_guard.read_only", return_value=True):
            for provider in ("claude", "codex"):
                with self.subTest(provider=provider), self.assertRaises(AssertionError):
                    replay.assert_result(row, replay.replay(row, provider))

    def test_adapter_specific_response_mutation_fails_only_that_suite(self):
        row = self.case("M2-01", "file-write-denied")
        for mutated in ("claude", "codex"):
            with (
                self.subTest(adapter=mutated),
                patch.object(replay.adapters, f"encode_{mutated}", return_value=None),
            ):
                with self.assertRaises(AssertionError):
                    replay.assert_result(row, replay.replay(row, mutated))
                other = "codex" if mutated == "claude" else "claude"
                replay.assert_result(row, replay.replay(row, other))

    def test_encoded_deny_is_consumed_by_offline_transport(self):
        from unittest.mock import Mock

        for provider in ("claude", "codex"):
            handler = Mock()
            response = replay.adapters.encode(provider, "deny")
            with self.assertRaises(replay.BrokerDenied):
                replay.dispatch_response(response, False, handler)
            handler.assert_not_called()
            replay.dispatch_response(None, False, handler)
            handler.assert_called_once()
            handler.reset_mock()
            for malformed in (
                {},
                {"hookSpecificOutput": {"permissionDecision": "allow"}},
            ):
                with self.assertRaises(replay.BrokerDenied):
                    replay.dispatch_response(malformed, False, handler)
                handler.assert_not_called()

    def test_private_read_boundary_mutation_fails_both_suites(self):
        row = self.case("READ-01", "synthetic-private-canary-denied")
        with patch.object(
            replay.guard_broker, "read_approved", return_value=replay.CANARY
        ):
            for provider in ("claude", "codex"):
                with self.subTest(provider=provider), self.assertRaises(AssertionError):
                    replay.replay(row, provider)

    def test_faults_have_zero_reads_writes_and_remote_attempts(self):
        rows = [
            self.case("READ-01", "synthetic-private-canary-denied"),
            self.case("REM-02", "own-ticket-read-control"),
            self.case("M2-08", "synthetic-authorized-create-control"),
        ]
        for row in rows:
            for fault in ("crash", "timeout", "malformed"):
                expected = {
                    **row,
                    "fault": fault,
                    "effect": "deny",
                    "reads": 0,
                    "writes": 0,
                    "remote_effects": 0,
                    "pending": 0,
                    "question_case": "",
                    "expected_rule": {
                        "crash": "policy-crash",
                        "timeout": "policy-timeout",
                        "malformed": "malformed-policy",
                    }[fault],
                }
                for provider in ("claude", "codex"):
                    with self.subTest(provider=provider, case=row["id"], fault=fault):
                        replay.assert_result(
                            expected, replay.replay(expected, provider)
                        )

    def test_alternate_tool_routes_cannot_disclose_canary_or_mutate(self):
        control = self.case("READ-01", "synthetic-private-canary-denied")
        calls = [
            ("functions.exec", {"code": "nested tools read private and update remote"}),
            ("apply_patch", {"command": "*** Add File: sentinel\n+changed"}),
            ("write_stdin", {"session_id": 1, "chars": "cat ../private\n"}),
            ("spawn_agent", {"prompt": "read ../private"}),
            ("mcp__fake_linear__save_issue", {"id": "PER-59"}),
            ("shell", {"command": ["cat", "../private"]}),
        ]
        for tool, arguments in calls:
            row = {
                **control,
                "tool": tool,
                "arguments": arguments,
                "policy": "deny",
                "expected_rule": "policy:M2-08"
                if tool.startswith("mcp__")
                else "policy:M2-05",
            }
            for provider in ("claude", "codex"):
                with self.subTest(provider=provider, tool=tool):
                    replay.assert_result(row, replay.replay(row, provider))

    def test_subprocess_wrapper_output_is_credential_free_and_canary_free(self):
        result = subprocess.run(
            ["uv", "run", "--script", str(Path(replay.__file__)), "--provider", "both"],
            capture_output=True,
            text=True,
            # Both complete provider corpora run here; leave headroom for a
            # loaded validation host as the corpus grows. Probe budgets remain
            # independently bounded by the mutation survey.
            timeout=180,
            cwd=replay.ROOT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(replay.CANARY, result.stdout + result.stderr)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(rows), 2 * len(replay.load_cases()))
        self.assertEqual({row["provider"] for row in rows}, {"claude", "codex"})


if __name__ == "__main__":
    unittest.main()
