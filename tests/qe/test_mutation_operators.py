"""Focused behavioral tests for newly supported mutation operators."""

import unittest

from . import mutation_cuts
import ticket_guard


class NewMutationOperatorTests(unittest.TestCase):
    def cut(self, function: str, kind: str, target: str):
        return next(
            cut
            for cut in mutation_cuts.cuts()
            if cut.function == "ticket_guard." + function
            and cut.kind == kind
            and target in cut.target
        )

    def test_enum_member_cuts_remove_each_file_tool_from_membership(self):
        for tool in ("Edit", "MultiEdit", "NotebookEdit"):
            with self.subTest(tool=tool):
                cut = self.cut(
                    "unticketed_decision",
                    "drop-enum-member",
                    f"member[{ticket_guard.FileTool(tool).name}]",
                )
                decision = ticket_guard.unticketed_decision(
                    {"tool_name": tool, "tool_input": {}}
                )
                self.assertIsNotNone(decision)
                assert decision is not None
                self.assertEqual(decision[0], ticket_guard.Decision.DENY)
                with cut.mutate():
                    self.assertIsNone(
                        ticket_guard.unticketed_decision(
                            {"tool_name": tool, "tool_input": {}}
                        )
                    )

    def test_boolean_assignment_flip_changes_branch_classification(self):
        cut = self.cut("_lists_only", "assign-true", '"id":"listing"')
        words = ["pwn"]
        self.assertFalse(ticket_guard._lists_only(words, ticket_guard.BRANCH_FLAGS))
        with cut.mutate():
            self.assertTrue(ticket_guard._lists_only(words, ticket_guard.BRANCH_FLAGS))

    def test_set_string_character_cuts_admit_remote_transport_punctuation(self):
        slash_cut = self.cut(
            "_remote_reads", "drop-set-string-character", "character[1]='/'"
        )
        colon_cut = self.cut(
            "_remote_reads", "drop-set-string-character", "character[0]=':'"
        )
        self.assertFalse(ticket_guard.read_only("git remote show host:repo"))
        with colon_cut.mutate():
            self.assertTrue(ticket_guard.read_only("git remote show host:repo"))
        self.assertFalse(ticket_guard.read_only("git remote show ./repo"))
        with slash_cut.mutate():
            self.assertTrue(ticket_guard.read_only("git remote show ./repo"))


if __name__ == "__main__":
    unittest.main()
