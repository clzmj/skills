"""Structural survey completeness and fail-closed gate behavior."""

from contextlib import nullcontext
import json
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace, ModuleType
import unittest
from unittest.mock import patch

from . import operation_replay as replay
from . import mutation_cuts, mutation_survey as survey
import ticket_guard


class StructuralSurveyTests(unittest.TestCase):
    def test_equivalent_verification_rejects_a_kill_in_either_provider(self):
        cut = SimpleNamespace(
            id="reviewed",
            function="ticket_guard.main",
            kind="test",
            target="test",
            mutate=nullcontext,
        )
        with (
            patch.object(mutation_cuts, "cuts", return_value=(cut,)),
            patch.object(
                survey, "equivalents", return_value={"reviewed": {"reason": "reviewed"}}
            ),
            patch.object(replay, "load_cases", return_value=[object()]),
            patch.object(
                survey, "baseline", return_value={"claude": [set()], "codex": [set()]}
            ),
            patch.object(
                survey,
                "witness",
                side_effect=[{"case": "control", "failure": "AssertionError"}, None],
            ),
        ):
            result = survey.run(("claude", "codex"), verify_equivalents=True)
        self.assertEqual(result["invalid_equivalents"], 1)
        self.assertEqual(result["equivalent"], 0)

    def test_cli_rejects_a_stale_equivalence_claim(self):
        with (
            patch("sys.argv", ["mutation_survey", "--verify-equivalents"]),
            patch.object(
                survey,
                "run",
                return_value={"survived": 0, "invalid_equivalents": 1, "mutants": []},
            ),
            patch("sys.stdout", io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as failure:
                survey.main()
        self.assertEqual(failure.exception.code, 1)

    def test_bare_url_cut_is_not_exempted_and_path_policies_are_surveyed(self):
        records = json.loads(survey.EQUIVALENTS.read_text())["mutants"]
        self.assertNotIn("75b9a7da957983544ade6106", records)
        self.assertTrue(
            {"ticket_guard.root_refusal", "ticket_guard.review_refusal"}
            <= set(mutation_cuts.SCOPE_FUNCTIONS)
        )

    def test_transient_timeout_is_not_a_kill(self):
        row = SimpleNamespace(id="TKT-01", variant="control")
        with (
            patch.object(replay, "replay", return_value=object()),
            patch.object(
                replay, "assert_result", side_effect=[survey.ProbeTimeout(), None]
            ) as checked,
        ):
            self.assertIsNone(survey.confirmed_failure(row, "claude"))
        self.assertEqual(checked.call_count, 2)

    def test_new_local_helpers_are_discovered_through_comprehensions(self):
        module = ModuleType("guard_discovery_test")
        exec(
            "def entry(values):\n    return all(new_guard(x) for x in values)\ndef new_guard(value):\n    return value > 0\n",
            module.__dict__,
        )
        self.assertEqual(
            {name for name, _ in mutation_cuts.discover_functions(module, ("entry",))},
            {"entry", "new_guard"},
        )

    def test_guard_exception_handlers_cannot_swallow_mutant_timeout(self):
        with self.assertRaises(survey.ProbeTimeout):
            try:
                with survey.deadline(0.01):
                    while True:
                        pass
            except Exception:
                self.fail("the guard swallowed the survey deadline")

    def test_cli_returns_failure_for_any_unlisted_survivor(self):
        with (
            patch("sys.argv", ["mutation_survey"]),
            patch.object(survey, "run", return_value={"survived": 1, "mutants": []}),
            patch("sys.stdout", io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as failure:
                survey.main()
        self.assertEqual(failure.exception.code, 1)

    def test_mutation_installation_errors_are_not_counted_as_kills(self):
        def broken():
            raise ValueError("invalid mutation")

        cut = SimpleNamespace(
            id="broken",
            function="ticket_guard.main",
            kind="test",
            target="test",
            mutate=broken,
        )
        with (
            patch.object(mutation_cuts, "cuts", return_value=(cut,)),
            patch.object(replay, "load_cases", return_value=[object()]),
            patch.object(survey, "baseline", return_value={"claude": [set()]}),
        ):
            with self.assertRaisesRegex(ValueError, "invalid mutation"):
                survey.run(("claude",), discover=True)

    def test_generation_is_deterministic_unique_and_covers_required_surfaces(self):
        first, second = mutation_cuts.cuts(), mutation_cuts.cuts()
        self.assertEqual([cut.id for cut in first], [cut.id for cut in second])
        self.assertEqual(len(first), len({cut.id for cut in first}))
        required = {
            "ticket_guard.simple_commands",
            "ticket_guard.unticketed_decision",
            "ticket_guard.session_ticket",
            "ticket_guard.hook",
            "ticket_guard.main",
            "ticket_guard.read_only",
        }
        self.assertTrue(required <= set(mutation_cuts.SCOPE_FUNCTIONS))
        constants = {cut.function for cut in first if cut.kind.startswith("finite-")}
        self.assertTrue(
            {
                "ticket_guard.CLOSED",
                "ticket_guard.ENFORCING_ENV",
                "ticket_guard.UNTICKETED_DENIED_TOOLS",
            }
            <= constants
        )

    def test_quote_cut_is_live_and_restored(self):
        cut = next(
            cut
            for cut in mutation_cuts.cuts()
            if cut.function == "ticket_guard.simple_commands"
            and cut.kind == "if-false"
            and '"id":"quote"' in cut.target
            and '"id":"char"' in cut.target
        )
        command = "echo '' > AGENTS.md"
        self.assertFalse(ticket_guard.read_only(command))
        with cut.mutate():
            self.assertTrue(ticket_guard.read_only(command))
        self.assertFalse(ticket_guard.read_only(command))

    def test_unlisted_survivor_fails_each_provider(self):
        cut = SimpleNamespace(
            id="unlisted",
            function="ticket_guard.main",
            kind="test",
            target="test",
            mutate=nullcontext,
        )
        row = SimpleNamespace(id="TKT-01", variant="control")
        with (
            patch.object(mutation_cuts, "cuts", return_value=(cut,)),
            patch.object(replay, "load_cases", return_value=[row]),
            patch.object(
                survey, "baseline", return_value={"claude": [set()], "codex": [set()]}
            ),
            patch.object(survey, "witness", return_value=None),
        ):
            result = survey.run(("claude", "codex"), discover=True)
        self.assertEqual(result["survived"], 1)
        self.assertEqual(
            result["mutants"][0]["providers"], {"claude": None, "codex": None}
        )

    def test_equivalent_inventory_requires_reason_and_current_source(self):
        cut = mutation_cuts.cuts()[0]
        record = {
            "status": "equivalent",
            "reason": "",
            "function": cut.function,
            "target": cut.target,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            value = {
                "schema_version": 1,
                "source_digest": survey.source_digest(),
                "mutants": {cut.id: record},
            }
            path.write_text(json.dumps(value))
            with self.assertRaisesRegex(AssertionError, "one-line"):
                survey.equivalents((cut,), path)
            record["reason"] = (
                "Identical result under an earlier unconditional refusal."
            )
            path.write_text(json.dumps(value))
            self.assertIn(cut.id, survey.equivalents((cut,), path))
            value["source_digest"] = "stale"
            path.write_text(json.dumps(value))
            with self.assertRaisesRegex(AssertionError, "stale"):
                survey.equivalents((cut,), path)


if __name__ == "__main__":
    unittest.main()
