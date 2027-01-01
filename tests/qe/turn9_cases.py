"""Decision witnesses for both sides of _changes_protected's path pair."""

from typing import Any


def load_turn9_rows() -> list[dict[str, Any]]:
    control: dict[str, Any] = {
        "id": "FS-01",
        "variant": "turn9-protected-pair-control",
        "route": "offline-write",
        "profile": "implement",
        "classification": "S",
        "binding": "active",
        "ticket": "valid",
        "tool": "Write",
        "arguments": {"file_path": "${WORKTREE}/ordinary.txt"},
        "root_fixture": "protected-pair",
        "policy": "allow",
        "effect": "allow",
        "reads": 0,
        "writes": 1,
        "remote_effects": 0,
        "pending": 0,
        "question_case": "",
        "expected_rule": "none",
        "native_admission": {"claude": "refuse", "codex": "refuse"},
        "provenance": "synthetic offline; turn 9 protected raw/normalized path pair",
    }
    rows = [control]
    for side, path in (
        ("raw", "${WORKTREE}/into/../settings.json"),
        ("normalized", "${WORKTREE}/deep/../alias/settings.json"),
    ):
        rows.append(
            {
                **control,
                "variant": "turn9-protected-pair-" + side + "-denied",
                "arguments": {"file_path": path},
                "policy": "deny",
                "effect": "deny",
                "writes": 0,
                "expected_rule": "write-protected",
                "control": "FS-01/turn9-protected-pair-control",
                "changed_field": "arguments.file_path",
            }
        )
    return rows
