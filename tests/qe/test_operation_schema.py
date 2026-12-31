"""Reject malformed corpus documents before any authority/effect setup."""

from dataclasses import FrozenInstanceError
from pathlib import Path
import tempfile
import unittest
from typing import Any

from . import operation_replay as replay


class SchemaTests(unittest.TestCase):
    def valid(self):
        return dict(replay.load_cases()[0])

    def test_unknown_fields_and_closed_enum_values_are_refused(self):
        for field in (
            "binding",
            "ticket",
            "fault",
            "grant",
            "route",
            "classification",
            "profile",
            "policy",
            "effect",
            "expected_rule",
            "config",
            "native_shape",
            "review_output",
            "review_guard",
            "review_position",
            "broker_scope",
            "authority",
            "read_fixture",
            "review_fixture",
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                replay.schema.parse_case(
                    {**self.valid(), field: "unknown-future-value"}
                )
        with self.assertRaisesRegex(ValueError, "unknown corpus"):
            replay.schema.parse_case({**self.valid(), "ticket_typo": "valid"})

    def test_shapes_counts_admission_and_pending_contracts_are_validated(self):
        bad = [
            ("arguments", []),
            ("reads", True),
            ("writes", -1),
            ("pending", 0.0),
            ("repeat", 3),
            ("question_case", "M2-03"),
            ("native_admission", {"codex": "refuse"}),
            ("native_admission", {"claude": "maybe", "codex": "refuse"}),
            ("variant", ""),
            ("tool", 7),
            ("id", "invalid"),
        ]
        for key, value in bad:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                replay.schema.parse_case({**self.valid(), key: value})
        with self.assertRaises(ValueError):
            replay.schema.parse_case({**self.valid(), "route": "native-admission"})

    def test_rows_and_nested_arguments_are_immutable(self):
        row = replay.load_cases()[0]
        unsafe: Any = row
        with self.assertRaises(FrozenInstanceError):
            setattr(row, "ticket", replay.schema.TicketState.MISSING)
        with self.assertRaises(TypeError):
            unsafe.arguments["file_path"] = "changed"
        with self.assertRaises(TypeError):
            unsafe.native_admission["codex"] = replay.schema.Admission.ADMIT

    def test_document_and_default_unknown_keys_and_duplicates_are_refused(self):
        source = replay.CORPUS.read_text()
        for text in (
            source.replace("schema_version = 3", "schema_version = 99", 1),
            source.replace("[defaults]", "[defaults]\nunknown = 'value'", 1),
            "unknown = true\n" + source,
            source
            + source[
                source.index("[[cases]]") : source.index(
                    "[[cases]]", source.index("[[cases]]") + 1
                )
            ],
        ):
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "bad.toml"
                path.write_text(text)
                with self.assertRaises(ValueError):
                    replay.load_cases(path)


if __name__ == "__main__":
    unittest.main()
