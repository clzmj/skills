"""Inventory completeness is independent from successful mutation execution."""

from dataclasses import replace
import unittest

from . import operation_replay as replay
from . import guard_inventory as inventory


class InventoryTests(unittest.TestCase):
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
