"""Focused behavioral tests for newly supported mutation operators."""

import ast
import inspect

import unittest
from unittest.mock import patch

from . import mutation_cuts
import ticket_guard


def _constructor_contains_list(value):
    return value in list(["keep", "drop"])


def _constructor_contains_tuple(value):
    return value in tuple(("keep", "drop"))


def _constructor_contains_set(value):
    return value in set({"keep", "drop"})


def _constructor_contains_frozenset(value):
    return value in frozenset(("keep", "drop"))


class _AttributeHolder:
    member = "drop"


_MIXED_NAME = "keep"
_ATTRIBUTE_HOLDER = _AttributeHolder()


def _mixed_member_contains(value):
    return value in (_MIXED_NAME, _ATTRIBUTE_HOLDER.member)


def _singleton_set_contains(value):
    return value in {"drop"}


def _annotation_and_runtime_tuple(value: tuple[str, str]) -> tuple[str, str]:
    return value[0], _MIXED_NAME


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

    def test_member_drop_cuts_cover_mixed_name_and_attribute_tuples(self):
        # These two decisions depend on expressions rather than only string
        # constants. The generator must retain both members as independent cuts.
        root_cuts = [
            cut
            for cut in mutation_cuts.cuts()
            if cut.function == "ticket_guard.root_refusal"
            and cut.kind == "drop-literal-member"
            and '"target"' in cut.target
        ]
        review_cuts = [
            cut
            for cut in mutation_cuts.cuts()
            if cut.function == "ticket_guard.unsafe_write_root"
            and cut.kind == "drop-literal-member"
            and "member[1]" in cut.target
        ]
        self.assertTrue(root_cuts)
        self.assertEqual(len(review_cuts), 1)
        source = ast.parse(inspect.getsource(_mixed_member_contains))
        tuple_index = next(
            index
            for index, node in enumerate(ast.walk(source))
            if isinstance(node, ast.Tuple)
        )
        self.assertTrue(_mixed_member_contains("drop"))
        with mutation_cuts._ast_mutation(
            _mixed_member_contains, tuple_index, "drop-literal-member", 1
        ):
            self.assertFalse(_mixed_member_contains("drop"))

    def test_unpacking_targets_do_not_generate_member_drops(self):
        for context in (ast.Store(), ast.Del()):
            self.assertFalse(
                mutation_cuts._collection_member_candidate(
                    ast.Tuple(elts=[ast.Name(id="binding", ctx=context)], ctx=context)
                )
            )
        self.assertFalse(
            any(
                cut.kind == "drop-literal-member" and '"Store"' in cut.target
                for cut in mutation_cuts.cuts()
            )
        )

    def test_annotation_tuples_are_excluded_but_runtime_tuple_is_eligible(self):
        source = ast.parse(inspect.getsource(_annotation_and_runtime_tuple))
        annotation_ids = mutation_cuts._annotation_node_ids(source)
        tuples = [node for node in ast.walk(source) if isinstance(node, ast.Tuple)]
        annotation_tuples = [node for node in tuples if id(node) in annotation_ids]
        runtime_tuples = [node for node in tuples if id(node) not in annotation_ids]
        self.assertEqual(len(annotation_tuples), 2)
        self.assertEqual(len(runtime_tuples), 1)
        self.assertTrue(all(id(node) in annotation_ids for node in annotation_tuples))
        self.assertNotIn(id(runtime_tuples[0]), annotation_ids)
        self.assertTrue(mutation_cuts._collection_member_candidate(runtime_tuples[0]))

    def test_singleton_set_member_drop_flips_membership(self):
        source = ast.parse(inspect.getsource(_singleton_set_contains))
        set_index = next(
            index
            for index, node in enumerate(ast.walk(source))
            if isinstance(node, ast.Set)
        )
        self.assertTrue(_singleton_set_contains("drop"))
        with mutation_cuts._ast_mutation(
            _singleton_set_contains, set_index, "drop-literal-member", 0
        ):
            self.assertFalse(_singleton_set_contains("drop"))

    def test_literal_constructor_collections_are_cut_memberwise(self):
        for function in (
            _constructor_contains_list,
            _constructor_contains_tuple,
            _constructor_contains_set,
            _constructor_contains_frozenset,
        ):
            with self.subTest(constructor=function.__name__):
                with patch.object(
                    mutation_cuts, "FUNCTIONS", ((function.__name__, function),)
                ):
                    members = [
                        cut
                        for cut in mutation_cuts.cuts()
                        if cut.kind == "drop-constructor-member"
                    ]
                self.assertEqual(len(members), 2)
                cut = next(c for c in members if c.target.endswith("member[1]"))
                self.assertTrue(function("drop"))
                with cut.mutate():
                    self.assertFalse(function("drop"))


if __name__ == "__main__":
    unittest.main()
