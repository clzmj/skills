"""Structural survey completeness and fail-closed gate behavior."""

from contextlib import nullcontext
from dataclasses import replace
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
    def setUp(self):
        # Only the runtime tests care which Python runs the unit suite.
        runtime = patch.object(
            survey.sys, "version_info", SimpleNamespace(major=3, minor=13)
        )
        runtime.start()
        self.addCleanup(runtime.stop)
        # Mocked cut lists would make every real crash-only row look stale.
        self.read_listing = survey.crash_only_listing
        listing = patch.object(survey, "crash_only_listing", return_value={})
        listing.start()
        self.addCleanup(listing.stop)

    def test_crash_is_not_a_kill_until_listed(self):
        crash = {"failure": "IndexError"}
        oracle = {"failure": "AssertionError"}
        for outcomes, listed, status in (
            ({"claude": oracle, "codex": oracle}, False, "killed"),
            ({"claude": oracle, "codex": oracle}, True, "stale-crash-listing"),
            ({"claude": oracle, "codex": crash}, False, "unreviewed-crash"),
            ({"claude": crash, "codex": crash}, True, "crash-only"),
            ({"claude": crash, "codex": None}, True, "survived"),
        ):
            with self.subTest(status=status):
                self.assertEqual(survey.cut_status(outcomes, listed), status)

    def test_witness_prefers_a_decision_change_over_an_earlier_crash(self):
        cut = SimpleNamespace(function="ticket_guard.load")
        with (
            patch.object(survey, "fast_policy", return_value=False),
            patch.object(
                survey,
                "confirmed_failure",
                side_effect=lambda row, _provider: {"failure": row} if row else None,
            ),
        ):
            covered = [{cut.function}] * 3
            for rows, expected in (
                (["IndexError", None, "AssertionError"], "AssertionError"),
                (["IndexError", None, "KeyError"], "IndexError"),
            ):
                found = survey.witness(cut, "claude", rows, covered)
                self.assertEqual(found, {"failure": expected})

    def test_crash_only_listing_requires_a_reason(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "gaps.md"
            path.write_text(
                f"| `{'a' * 24}` | `f` | Crashes. |\n| `{'b' * 24}` | `f` |  |\n"
            )
            self.assertEqual(self.read_listing(path), {"a" * 24: "Crashes."})

    def test_runtime_guard_accepts_only_python_313(self):
        survey.require_supported_runtime(SimpleNamespace(major=3, minor=13))
        for minor in (11, 12, 14):
            with (
                self.subTest(minor=minor),
                self.assertRaisesRegex(
                    RuntimeError, f"requires Python 3.13.*found Python 3\\.{minor}"
                ),
            ):
                survey.require_supported_runtime(SimpleNamespace(major=3, minor=minor))

    def test_public_run_refuses_unsupported_runtime_before_work(self):
        with (
            patch.object(
                survey.sys,
                "version_info",
                SimpleNamespace(major=3, minor=14),
            ),
            patch.object(survey.mutation_cuts, "cuts") as cuts,
        ):
            with self.assertRaisesRegex(RuntimeError, "requires Python 3.13"):
                survey.run(("claude",))
        cuts.assert_not_called()

    def test_cli_refuses_unsupported_runtime_without_touching_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "survey.json"
            progress = report.with_suffix(".jsonl")
            report.write_text("old report")
            progress.write_text("old progress\n")
            stderr = io.StringIO()
            with (
                patch("sys.argv", ["mutation_survey", "--report", str(report)]),
                patch.object(
                    survey.sys,
                    "version_info",
                    SimpleNamespace(major=3, minor=12),
                ),
                patch.object(survey, "run") as run,
                patch("sys.stderr", stderr),
            ):
                with self.assertRaises(SystemExit) as failure:
                    survey.main()
            self.assertEqual(failure.exception.code, 2)
            self.assertIn("mutation survey requires Python 3.13", stderr.getvalue())
            self.assertEqual(report.read_text(), "old report")
            self.assertEqual(progress.read_text(), "old progress\n")
            run.assert_not_called()

    def test_cli_accepts_python_313_and_runs_survey(self):
        expected = {
            "survived": 0,
            "invalid_equivalents": 0,
            "mutants": [],
        }
        with (
            patch("sys.argv", ["mutation_survey"]),
            patch.object(
                survey.sys,
                "version_info",
                SimpleNamespace(major=3, minor=13),
            ),
            patch.object(survey, "run", return_value=expected) as run,
            patch("sys.stdout", io.StringIO()),
        ):
            survey.main()
        run.assert_called_once()

    def compose_controls(self):
        return [
            row
            for row in replay.load_cases()
            if row.id + "/" + row.variant in survey.STRICTER_COMPOSE_CASES
        ]

    def compose_record(self):
        return {
            "status": "equivalent",
            "reason": "Reviewed braced Compose variable cut only adds refusals.",
            "function": "ticket_guard.leaves_compose_project",
            "target": "braced-variable",
            "verification": "stricter-compose-refusal",
            "stricter_cases": list(survey.STRICTER_COMPOSE_CASES),
        }

    def test_stricter_contract_validates_exact_original_controls(self):
        rows = self.compose_controls()
        self.assertEqual(len(rows), 2)
        record = self.compose_record()
        survey.verification_contract(record, rows)
        invalid = [
            {**record, "verification": None},
            {**record, "verification": []},
            {**record, "verification": "unknown"},
            {**record, "verification": "unchanged"},
            {**record, "stricter_cases": "all"},
            {**record, "stricter_cases": [None]},
            {**record, "stricter_cases": [survey.STRICTER_COMPOSE_CASES[0]] * 2},
            {**record, "stricter_cases": ["CMP-01/unreviewed"]},
        ]
        for bad in invalid:
            with self.subTest(record=bad), self.assertRaises(AssertionError):
                survey.verification_contract(bad, rows)
        for changed in (
            {"route": replay.schema.Route.POLICY},
            {"tool": "Write"},
            {"policy": replay.schema.DecisionKind.DENY},
            {"effect": replay.schema.Effect.DENY},
            {"expected_rule": replay.schema.Rule.COMPOSE},
            {"pending": 1},
            {"question_case": "unexpected"},
            {"arguments": {"command": "docker compose -p OTHER ps"}},
        ):
            with self.subTest(changed=changed), self.assertRaises(AssertionError):
                survey.verification_contract(
                    record, [replace(rows[0], **changed), rows[1]]
                )
        for missing_or_duplicate in (rows[:1], rows + rows[:1]):
            with self.assertRaises(AssertionError):
                survey.verification_contract(record, missing_or_duplicate)

    def test_inventory_rejects_malformed_verification_metadata(self):
        cut = SimpleNamespace(
            id="reviewed",
            function="ticket_guard.leaves_compose_project",
            target="braced-variable",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            value = {
                "schema_version": 1,
                "source_digest": "current",
                "mutants": {cut.id: {**self.compose_record(), "stricter_cases": []}},
            }
            path.write_text(json.dumps(value))
            with patch.object(survey, "source_digest", return_value="current"):
                with self.assertRaisesRegex(AssertionError, "exact Compose"):
                    survey.equivalents((cut,), path)

    def test_stricter_refusal_uses_full_oracle_for_both_providers(self):
        rows = self.compose_controls()
        cut = SimpleNamespace(function="ticket_guard.leaves_compose_project")
        for provider in ("claude", "codex"):
            # The raw oracle must observe the changed behavior, before the
            # explicit reviewed contract checks the complete refusal result.
            with patch.object(
                ticket_guard, "leaves_compose_project", return_value=True
            ):
                with self.assertRaises(AssertionError):
                    replay.assert_result(rows[0], replay.replay(rows[0], provider))
                self.assertIsNone(
                    survey.witness(
                        cut,
                        provider,
                        rows,
                        [],
                        stricter_cases=survey.STRICTER_COMPOSE_CASES,
                    )
                )
            # An unchanged allow also violates the strict contract.
            self.assertIsNotNone(
                survey.witness(
                    cut,
                    provider,
                    rows,
                    [],
                    stricter_cases=survey.STRICTER_COMPOSE_CASES,
                )
            )

    def test_stricter_contract_rejects_effects_and_protocol_changes(self):
        rows = self.compose_controls()
        cut = SimpleNamespace(function="ticket_guard.leaves_compose_project")
        with patch.object(ticket_guard, "leaves_compose_project", return_value=True):
            valid = replay.replay(rows[0], "claude")
        corruptions = (
            {"reads": 1},
            {"writes": 1},
            {"remote_effects": 1},
            {"pending": 1},
            {"denial": replay.schema.Rule.NONE},
            {"response": None},
            {"native_admission": replay.schema.Admission.ADMIT},
            {"normalized": {}},
            {"questions": ["new permission"]},
            {"outbox": ["new permission"]},
            {"attempt_effects": [replay.schema.Effect.ALLOW]},
        )
        for changed in corruptions:
            with (
                self.subTest(changed=changed),
                patch.object(replay, "replay", return_value=replace(valid, **changed)),
            ):
                self.assertIsNotNone(
                    survey.witness(
                        cut,
                        "claude",
                        rows[:1],
                        [],
                        stricter_cases=survey.STRICTER_COMPOSE_CASES,
                    )
                )

    def test_stricter_contract_does_not_waive_unrelated_rows(self):
        row = self.compose_controls()[0]
        unrelated = replace(row, variant="unreviewed-control")
        cut = SimpleNamespace(function="ticket_guard.leaves_compose_project")
        with patch.object(ticket_guard, "leaves_compose_project", return_value=True):
            failure = survey.witness(
                cut,
                "claude",
                [row, unrelated],
                [],
                stricter_cases=survey.STRICTER_COMPOSE_CASES,
            )
        assert failure is not None
        self.assertEqual(failure["case"], "CMP-01/unreviewed-control")

    def test_stricter_verification_is_reported_and_routed_explicitly(self):
        cut = SimpleNamespace(
            id="reviewed",
            function="ticket_guard.leaves_compose_project",
            kind="test",
            target="braced-variable",
            mutate=nullcontext,
        )
        record = self.compose_record()
        rows = self.compose_controls()
        with (
            patch.object(mutation_cuts, "cuts", return_value=(cut,)),
            patch.object(survey, "equivalents", return_value={cut.id: record}),
            patch.object(replay, "load_cases", return_value=rows),
            patch.object(survey, "baseline", return_value={"claude": []}),
            patch.object(survey, "witness", return_value=None) as witness,
        ):
            for verify in (False, True):
                result = survey.run(
                    ("claude",),
                    verify_equivalents=verify,
                    include_equivalents=not verify,
                )
                self.assertEqual(result["equivalent"], 1)
                self.assertEqual(
                    result["mutants"][0]["verification"], record["verification"]
                )
                self.assertEqual(
                    result["mutants"][0]["stricter_cases"], record["stricter_cases"]
                )
                self.assertEqual(
                    witness.call_args.kwargs["stricter_cases"],
                    survey.STRICTER_COMPOSE_CASES,
                )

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
