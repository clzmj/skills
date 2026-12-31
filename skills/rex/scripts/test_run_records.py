#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Compatibility and fail-closed ownership tests for run records."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run_records


class RunRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)

    def test_legacy_records_keep_default_unbound_metadata(self):
        legacy = {
            "block_id": "block:legacy",
            "kind": "ticket",
            "task_id": "PER-62",
            "ticket_id": "PER-62",
            "worktree": "/work",
            "branch": "topic",
            "brief": "/brief.md",
            "launched_at": 123.0,
        }
        path = self.state / "runs/legacy.json"
        path.parent.mkdir()
        path.write_text(json.dumps(legacy))
        with patch.object(run_records.rex, "STATE", self.state):
            (record,) = run_records.load_records()
        self.assertEqual(
            (record.run_id, record.generation, record.provider, record.mode),
            ("", 0, "", ""),
        )
        self.assertFalse(record.controller_owned)

    def test_bound_record_fields_round_trip(self):
        record = run_records.RunRecord(
            "block:bound",
            run_records.RunKind.NO_TICKET,
            "task",
            "",
            "/work",
            "",
            "/brief",
            123.0,
            "run-1",
            2,
            "codex",
            "implement",
        )
        with patch.object(run_records.rex, "STATE", self.state):
            run_records.save_record(record)
            (loaded,) = run_records.load_records()
        self.assertEqual(loaded, record)
        self.assertTrue(loaded.controller_owned)

    def test_malformed_record_loads_as_owned_sentinel(self):
        path = self.state / "runs/broken.json"
        path.parent.mkdir()
        path.write_text('{"run_id":')
        with patch.object(run_records.rex, "STATE", self.state):
            (record,) = run_records.load_records()
        self.assertEqual(record.block_id, "block:broken")
        self.assertTrue(record.malformed)
        self.assertTrue(record.controller_owned)

    def test_mismatched_block_id_cannot_escape_ownership(self):
        value = {
            "block_id": "block:other",
            "kind": "ticket",
            "task_id": "task",
            "ticket_id": "PER-62",
            "worktree": "/work",
            "branch": "topic",
            "brief": "/brief.md",
            "launched_at": 123.0,
        }
        path = self.state / "runs/actual.json"
        path.parent.mkdir()
        path.write_text(json.dumps(value))
        with patch.object(run_records.rex, "STATE", self.state):
            (record,) = run_records.load_records()
        self.assertEqual(record.block_id, "block:actual")
        self.assertTrue(record.malformed)


if __name__ == "__main__":
    unittest.main()
