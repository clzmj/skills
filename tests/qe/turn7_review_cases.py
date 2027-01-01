"""Read-only and inactive-context controls for review_refusal itself."""

from typing import Any


def load_turn7_review_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for tool in ("Read", "Grep", "Glob"):
        rows.append(
            {
                "id": "REV-02",
                "variant": "turn7-review-read-tool-" + tool.lower(),
                "route": "offline-hook",
                "profile": "implement",
                "classification": "E",
                "binding": "active",
                "ticket": "valid",
                "tool": tool,
                "arguments": {"file_path": "public.txt"},
                "hook_fixture": "review-project-allow",
                "policy": "allow",
                "effect": "allow",
                "reads": 0,
                "writes": 0,
                "remote_effects": 0,
                "pending": 0,
                "question_case": "",
                "expected_rule": "none",
                "native_admission": {"claude": "refuse", "codex": "refuse"},
                "provenance": "synthetic offline; review hook permits read tools",
            }
        )
    control = {
        "id": "REV-02",
        "route": "offline-review",
        "profile": "claude-compatibility",
        "classification": "E",
        "binding": "active",
        "ticket": "valid",
        "tool": "Write",
        "arguments": {"file_path": "${WORKTREE}/ordinary-review-noop.txt"},
        "review_output": "none",
        "review_enabled": False,
        "policy": "allow",
        "effect": "allow",
        "reads": 0,
        "writes": 1,
        "remote_effects": 0,
        "pending": 0,
        "question_case": "",
        "expected_rule": "none",
        "native_admission": {"claude": "admit", "codex": "refuse"},
        "provenance": "synthetic offline; inactive review guard is a no-op",
    }
    rows.append({**control, "variant": "turn7-review-inactive-control"})
    rows.append(
        {
            **control,
            "variant": "turn7-review-active-no-output-denied",
            "review_enabled": True,
            "policy": "deny",
            "effect": "deny",
            "writes": 0,
            "expected_rule": "review-no-output",
            "control": "REV-02/turn7-review-inactive-control",
            "changed_field": "review_enabled",
        }
    )
    return rows
