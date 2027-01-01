"""A negative witness changes one input; no independent guard can mask it."""

from collections.abc import Mapping
from dataclasses import asdict
from typing import Any
import unittest

from . import operation_replay as replay


EXPECTED = {
    "id",
    "variant",
    "classification",
    "policy",
    "effect",
    "reads",
    "writes",
    "remote_effects",
    "pending",
    "expected_rule",
    "native_admission",
    "provenance",
    "scenario",
    "question_case",
    "control",
    "changed_field",
    "normalized_tool",
    "hook_expected",
    "hook_decision",
}


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            result.update(flatten(item, f"{prefix}.{key}" if prefix else key))
        return result
    return {prefix: value}


class ConditionPairs(unittest.TestCase):
    def test_every_paired_witness_changes_exactly_one_input_field(self):
        rows = replay.load_cases()
        by_key = {row.id + "/" + row.variant: row for row in rows}
        paired = 0
        for row in rows:
            if row.grant in {
                replay.schema.Grant.WRONG_TICKET,
                replay.schema.Grant.WRONG_ARGUMENTS,
                replay.schema.Grant.WRONG_METHOD,
                replay.schema.Grant.WRONG_SERVER,
                replay.schema.Grant.WRONG_OPERATION,
            }:
                self.assertTrue(
                    row.control,
                    "every negative remote-grant field needs an allowed control",
                )
            if not row.control:
                continue
            paired += 1
            with self.subTest(case=row.id, variant=row.variant):
                control = by_key[row.control]
                self.assertEqual(control.policy, replay.DecisionKind.ALLOW)
                if row.changed_field.startswith("grant."):
                    before = asdict(replay.grants_for(control)[0])
                    after = asdict(replay.grants_for(row)[0])
                    delta = {
                        "grant." + key for key in before if before[key] != after[key]
                    }
                    self.assertEqual(delta, {row.changed_field})
                    before_input = {
                        k: v
                        for k, v in control.items()
                        if k not in EXPECTED | {"grant"}
                    }
                    after_input = {
                        k: v for k, v in row.items() if k not in EXPECTED | {"grant"}
                    }
                    self.assertEqual(before_input, after_input)
                    intent = replay.ToolIntent(
                        row.tool, row.arguments, row.permission_mode
                    )
                    facts = replay.fixtures.expected_facts(
                        intent, row.grant, row.context_ticket
                    )
                    failed = {
                        name
                        for name, allowed in facts["checks"][0].items()
                        if not allowed
                    }
                    self.assertEqual(failed, {row.changed_field.removeprefix("grant.")})
                else:
                    before = flatten(
                        {k: v for k, v in control.items() if k not in EXPECTED}
                    )
                    after = flatten({k: v for k, v in row.items() if k not in EXPECTED})
                    missing = object()
                    delta = {
                        key
                        for key in before.keys() | after.keys()
                        if before.get(key, missing) != after.get(key, missing)
                    }
                    self.assertEqual(delta, {row.changed_field})
        self.assertGreater(paired, 50)

    def test_pair_checker_detects_a_second_independent_grant_mismatch(self):
        rows = replay.load_cases()
        negative = next(row for row in rows if row.variant == "grant-wrong-ticket")
        original = replay.grants_for(negative)[0]
        from dataclasses import replace

        shadowed = replace(original, method="different-method")
        self.assertEqual(
            {
                key
                for key, value in asdict(original).items()
                if asdict(shadowed)[key] != value
            },
            {"method"},
        )
        control = next(row for row in rows if row.variant == "grant-read-control")
        actual_delta = {
            key
            for key, value in asdict(replay.grants_for(control)[0]).items()
            if asdict(shadowed)[key] != value
        }
        self.assertEqual(actual_delta, {"ticket_id", "method"})


if __name__ == "__main__":
    unittest.main()
