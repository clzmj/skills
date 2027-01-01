"""One-field controls for inline path-pair and Compose membership cuts."""

from typing import Any


def load_turn8_rows() -> list[dict[str, Any]]:
    common: dict[str, Any] = {
        "id": "REV-02",
        "route": "offline-review",
        "profile": "implement",
        "classification": "S",
        "binding": "active",
        "ticket": "valid",
        "tool": "Write",
        "arguments": {"file_path": "${CURRENT_OUTPUT}/report.md"},
        "policy": "allow",
        "effect": "allow",
        "reads": 0,
        "writes": 1,
        "remote_effects": 0,
        "pending": 0,
        "question_case": "",
        "expected_rule": "none",
        "native_admission": {"claude": "refuse", "codex": "refuse"},
        "review_output": "owned",
        "review_fixture": "linked-guards",
        "provenance": "synthetic offline; turn 8 inline collection witness",
    }
    rows: list[dict[str, Any]] = []
    for name, guard, output in (
        ("logical-guard-parent", ".local/share/agent-tooling", "guard-parent"),
        ("resolved-guard-target", ".claude", "resolved-guard"),
    ):
        control = f"turn8-{name}-control"
        rows.append({**common, "variant": control, "review_guard": guard})
        rows.append(
            {
                **common,
                "variant": f"turn8-{name}-denied",
                "review_guard": guard,
                "review_output": output,
                "policy": "deny",
                "effect": "deny",
                "writes": 0,
                "expected_rule": "review-output",
                "control": f"REV-02/{control}",
                "changed_field": "review_output",
            }
        )
    write = {
        **common,
        "id": "FS-01",
        "route": "offline-write",
        "variant": "turn8-guarded-realpath-control",
        "root_fixture": "guarded-realpath",
        "arguments": {"file_path": "${WORKTREE}/ordinary.txt"},
        "review_fixture": "normal",
    }
    rows.append(write)
    rows.append(
        {
            **write,
            "variant": "turn8-guarded-realpath-denied",
            "arguments": {"file_path": "${WORKTREE}/guarded-alias/../hooks/pre-push"},
            "policy": "deny",
            "effect": "deny",
            "writes": 0,
            "expected_rule": "write-guarded",
            "control": "FS-01/turn8-guarded-realpath-control",
            "changed_field": "arguments.file_path",
        }
    )
    for tool in ("Bash", "Monitor"):
        rows.append(
            {
                **common,
                "id": "CMP-01",
                "variant": "turn8-braced-project-allow-" + tool.lower(),
                "tool": tool,
                "arguments": {
                    "command": "docker compose -p ${COMPOSE_PROJECT_NAME} ps"
                },
                "compose_project": "per57_review_1",
                "writes": 0,
                "remote_effects": 1,
                "review_fixture": "normal",
            }
        )
    rows.append(
        {
            **common,
            "id": "TKT-01",
            "variant": "turn8-deep-json-record-denied",
            "route": "offline-hook",
            "arguments": {
                "file_path": "${WORKTREE}/record-url.txt",
                "content": "synthetic",
            },
            "review_fixture": "normal",
            "hook_fixture": "deep-record",
            "hook_expected": "permission-deny",
            "hook_decision": "deny",
            "policy": "deny",
            "effect": "deny",
            "writes": 0,
            "expected_rule": "hook-bad-record",
            "control": "TKT-01/hook-record-url-write-control",
            "changed_field": "hook_fixture",
        }
    )
    return rows
