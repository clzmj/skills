"""Inventory completeness is independent from successful mutation execution."""

from dataclasses import replace
import copy
import unittest
from unittest.mock import patch

from . import operation_replay as replay
from . import guard_inventory as inventory
from . import guard_scope


class InventoryTests(unittest.TestCase):
    def test_function_inventory_requires_explicit_disposition_and_real_owners(self):
        names = {check.name for check in inventory.inventory()}
        records = guard_scope.entries()
        for key in (
            "ticket_guard.read_only",
            "ticket_guard.main",
            "guard_binding.BindingRegistry.bind",
            "run_sandbox.settings",
        ):
            with self.subTest(function=key):
                incomplete = dict(records)
                del incomplete[key]
                with self.assertRaisesRegex(
                    AssertionError, "unreviewed guard functions"
                ):
                    guard_scope.validate(names, incomplete)
        missing_owner = copy.deepcopy(records)
        missing_owner["run_sandbox.settings"]["owners"] = []
        with self.assertRaisesRegex(AssertionError, "owner"):
            guard_scope.validate(names, missing_owner)

    def test_whole_body_inventory_detects_new_functions_and_non_predicate_edits(self):
        names = {check.name for check in inventory.inventory()}
        functions = guard_scope.functions()
        with patch.object(
            guard_scope,
            "functions",
            return_value={**functions, "ticket_guard.new_guard": "new"},
        ):
            with self.assertRaisesRegex(AssertionError, "unreviewed guard functions"):
                guard_scope.validate(names)
        # A changed list-building statement has a different whole-body hash even
        # when its if/return catalogue stays unchanged.
        functions["run_sandbox.settings"] = "changed-list-building-body"
        with patch.object(guard_scope, "functions", return_value=functions):
            with self.assertRaisesRegex(AssertionError, "function changed"):
                guard_scope.validate(names)

    def test_exclusions_are_owned_and_not_counted_as_provider_mutations(self):
        names = {check.name for check in inventory.inventory()}
        excluded = inventory.excluded_inventory()
        self.assertTrue(excluded)
        self.assertTrue(
            all(
                row["name"] not in names and row["owners"] and row["tickets"]
                for row in excluded
            )
        )
        functions = guard_scope.entries()
        for name, ticket in (
            ("run_sandbox.settings", "PER-56"),
            ("guard_binding.BindingRegistry.bind", "PER-62"),
        ):
            self.assertEqual(functions[name]["status"], "excluded")
            self.assertIn(ticket, functions[name]["tickets"])
            self.assertFalse(functions[name]["checks"])
        for name in (
            "grokbot_callback.bound_config",
            "grokbot_callback.send_bound_callback",
            "codex_sessions.bound_event",
            "reap_blocks.reap",
        ):
            with self.subTest(function=name):
                self.assertEqual(functions[name]["status"], "excluded")
                self.assertEqual(
                    set(functions[name]["tickets"]), {"PER-62", "PER-64", "PER-69"}
                )

    def test_catalogue_and_all_declared_mutations_have_witnesses(self):
        inventory.validate_inventory(inventory.inventory(), replay.load_cases())

    def test_every_entry_requires_its_own_mutation_and_witness(self):
        checks = inventory.inventory()
        rows = replay.load_cases()
        for check in checks:
            with self.subTest(check=check.name):
                with self.assertRaisesRegex(AssertionError, "incomplete"):
                    inventory.validate_entry(replace(check, mutate=None), rows)
                with self.assertRaisesRegex(AssertionError, "no witness"):
                    inventory.validate_entry(
                        replace(check, selector=lambda _: False), rows
                    )

    def test_source_guard_cannot_be_dropped_from_inventory(self):
        checks = inventory.inventory()
        for name in (
            "remote-grant.ticket",
            "remote-grant.method",
            "broker.config.effect",
            "broker.scope.generation",
            "broker.read.regular-file",
        ):
            with self.subTest(name=name), self.assertRaises(AssertionError):
                inventory.validate_inventory(
                    tuple(check for check in checks if check.name != name),
                    replay.load_cases(),
                )


if __name__ == "__main__":
    unittest.main()
