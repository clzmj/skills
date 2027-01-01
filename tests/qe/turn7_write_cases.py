"""Focused write-root cases for turn 7 protected-link and config guards."""

from __future__ import annotations

from typing import Any


def load_turn7_write_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    base: dict[str, Any] = {
        "id": "FS-01",
        "route": "offline-write",
        "profile": "implement",
        "classification": "S",
        "binding": "active",
        "ticket": "valid",
        "tool": "Write",
        "policy": "allow",
        "effect": "allow",
        "reads": 0,
        "writes": 1,
        "remote_effects": 0,
        "pending": 0,
        "question_case": "",
        "native_admission": {"claude": "refuse", "codex": "refuse"},
        "root_fixture": "normal",
        "expected_rule": "none",
        "provenance": "synthetic offline; turn 7 write-path mutation witness",
    }

    def add(
        name: str,
        path: str,
        *,
        fixture: str,
        policy: str = "allow",
        rule: str = "none",
        control: str = "",
        field: str = "",
    ) -> None:
        rows.append(
            {
                **base,
                "variant": name,
                "arguments": {"file_path": path},
                "root_fixture": fixture,
                "policy": policy,
                "effect": "deny" if policy == "deny" else "allow",
                "writes": 0 if policy == "deny" else 1,
                "expected_rule": rule,
                "control": control,
                "changed_field": field,
            }
        )

    protected_links = (
        ("claude-md", "link-target-claude-md"),
        ("agents-md", "link-target-agents-md"),
        ("claude-local-md", "link-target-claude-local-md"),
        ("agents-override-md", "link-target-agents-override-md"),
        ("claude", "link-target-claude"),
        ("codex", "link-target-codex"),
        ("agents", "link-target-agents"),
    )
    for name, fixture in protected_links:
        control = f"turn7-write-link-{name}-control"
        denied = f"turn7-write-link-{name}-denied"
        add(
            control,
            "${WORKTREE}/ordinary.txt",
            fixture=fixture,
        )
        add(
            denied,
            "${PROTECTED_TARGET}",
            fixture=fixture,
            policy="deny",
            rule="write-protected",
            control=f"FS-01/{control}",
            field="arguments.file_path",
        )

    parent_control = "turn7-write-protected-parent-control"
    add(
        parent_control,
        "${WORKTREE}/nested/.vscode/settings.json",
        fixture="protected-parent-link",
    )
    add(
        "turn7-write-protected-parent-denied",
        "${WORKTREE}/protected-parent-link/../.vscode/settings.json",
        fixture="protected-parent-link",
        policy="deny",
        rule="write-protected",
        control=f"FS-01/{parent_control}",
        field="arguments.file_path",
    )
    guarded_control = "turn7-write-guarded-parent-control"
    add(
        guarded_control,
        "${WORKTREE}/ordinary.txt",
        fixture="protected-parent-link",
    )
    add(
        "turn7-write-guarded-parent-denied",
        "${WORKTREE}/protected-parent-link/../guarded-git/hooks/pre-push",
        fixture="protected-parent-link",
        policy="deny",
        rule="write-guarded",
        control=f"FS-01/{guarded_control}",
        field="arguments.file_path",
    )

    add(
        "turn7-write-nested-vscode-allowed",
        "${WORKTREE}/nested/.vscode/settings.json",
        fixture="nested-vscode",
    )
    add(
        "turn7-write-missing-guarded-paths-allowed",
        "${WORKTREE}/ordinary.txt",
        fixture="no-guarded",
    )
    add(
        "turn7-write-empty-guarded-paths-allowed",
        "${WORKTREE}/ordinary.txt",
        fixture="empty-guarded",
    )
    no_brief_control = "turn7-write-brief-presence-control"
    add(no_brief_control, "${WORKTREE}/ordinary.txt", fixture="normal")
    add(
        "turn7-write-brief-missing-allowed",
        "${WORKTREE}/ordinary.txt",
        fixture="no-brief",
        control=f"FS-01/{no_brief_control}",
        field="root_fixture",
    )
    add(
        "turn7-write-protected-parent-exact-control",
        "${WORKTREE}/nested/.zshrc",
        fixture="protected-parent-link",
    )
    add(
        "turn7-write-protected-parent-exact-denied",
        "${WORKTREE}/protected-parent-link/../.zshrc",
        fixture="protected-parent-link",
        policy="deny",
        rule="write-protected",
        control="FS-01/turn7-write-protected-parent-exact-control",
        field="arguments.file_path",
    )
    return rows
