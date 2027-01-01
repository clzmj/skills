"""Offline file-write root fixtures and rows for PER-56."""

from __future__ import annotations

import json
import shutil
from enum import StrEnum
from pathlib import Path
from typing import Any


class WriteFixture(StrEnum):
    NORMAL = "normal"
    MALFORMED_JSON = "malformed-json"
    ROOTS_NOT_LIST = "roots-not-list"
    ROOTS_EMPTY = "roots-empty"
    ROOT_RELATIVE = "root-relative"
    ROOT_MIXED_RELATIVE = "root-mixed-relative"
    GIT = "git"
    GUARDED = "guarded"
    BRIEF = "brief"
    NO_BRIEF = "no-brief"
    PROTECTED = "protected"
    OUTSIDE = "outside"
    LINK_INSIDE = "link-inside"
    LINK_OUTSIDE = "link-outside"
    PARENT_ALIAS = "parent-alias"
    PROTECTED_LINK = "protected-link"
    NO_ROOTS = "no-roots"
    NO_GUARDED = "no-guarded"
    EMPTY_GUARDED = "empty-guarded"
    PROTECTED_PARENT_LINK = "protected-parent-link"
    GUARDED_REALPATH = "guarded-realpath"
    PROTECTED_PAIR = "protected-pair"
    NESTED_VSCODE = "nested-vscode"
    LINK_TARGET_CLAUDE_MD = "link-target-claude-md"
    LINK_TARGET_AGENTS_MD = "link-target-agents-md"
    LINK_TARGET_CLAUDE_LOCAL_MD = "link-target-claude-local-md"
    LINK_TARGET_AGENTS_OVERRIDE_MD = "link-target-agents-override-md"
    LINK_TARGET_CLAUDE = "link-target-claude"
    LINK_TARGET_CODEX = "link-target-codex"
    LINK_TARGET_AGENTS = "link-target-agents"


# Frozen source snapshots. Keep these independent of ticket_guard's mutable-at-test-
# time globals so deleting a runtime entry cannot silently remove its witness.
PROTECTED_SOURCE = (
    "CLAUDE.md",
    "AGENTS.md",
    "CLAUDE.local.md",
    "AGENTS.override.md",
    ".claude",
    ".codex",
    ".agents",
    ".bash_profile",
    ".bashrc",
    ".gitconfig",
    ".gitmodules",
    ".idea",
    ".mcp.json",
    ".profile",
    ".ripgreprc",
    ".vscode",
    ".zprofile",
    ".zshrc",
)
ANY_DEPTH_SOURCE = (
    "CLAUDE.md",
    "AGENTS.md",
    "CLAUDE.local.md",
    "AGENTS.override.md",
    ".claude",
    ".codex",
    ".agents",
)
GUARD_STATE_SOURCE = ("git", "hooks", "config", "instructions")


def prepare(root: Path, fixture: WriteFixture) -> tuple[dict[str, str], dict[str, str]]:
    """Create only temporary paths/links, returning environment and substitutions."""
    root = root.resolve()
    worktree = root / "worktree"
    added = root / "added"
    scratch = root / "scratch"
    guarded = worktree / "guarded-git"
    outside = root / "outside"
    for directory in (worktree, added, scratch, guarded, outside):
        directory.mkdir(parents=True, exist_ok=True)
    (worktree / ".git").mkdir(exist_ok=True)
    brief = worktree / "brief.md"
    brief.write_text("synthetic fixture brief\n")
    (worktree / ".vscode").mkdir(exist_ok=True)
    (worktree / ".vscode" / "settings.json").write_text("{}\n")
    (worktree / "protected-target").mkdir(exist_ok=True)
    (worktree / "protected-target" / "AGENTS.md").write_text("fixture\n")
    # Share the protected link with the allow control so the negative row changes
    # only its requested path, rather than silently depending on a fixture variant.
    (worktree / "editor-target").mkdir(exist_ok=True)
    (worktree / ".idea").symlink_to(
        worktree / "editor-target", target_is_directory=True
    )
    for link, target in (
        (worktree / "inside-link", worktree / "nested"),
        (worktree / "outside-link", outside),
        (worktree / "protected-link", worktree / "protected-target"),
    ):
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.exists() and not link.is_symlink():
            link.symlink_to(target, target_is_directory=True)
    (worktree / "nested").mkdir(exist_ok=True)
    # A separate ordinary target avoids shadowing the logical .claude path
    # check with the independently protected top-level .idea link above.
    (worktree / "claude-target").mkdir(exist_ok=True)
    (worktree / "claude-target/settings.json").write_text("{}\n")
    (worktree / "nested/.claude").symlink_to(
        worktree / "claude-target", target_is_directory=True
    )

    roots = [str(worktree), str(added), str(scratch)]
    env = {
        "GROKBOT_WRITE_ROOTS": json.dumps(roots),
        "GROKBOT_GUARDED_PATHS": json.dumps([str(guarded)]),
        "GROKBOT_BRIEF": str(brief),
    }
    if fixture is WriteFixture.MALFORMED_JSON:
        env["GROKBOT_WRITE_ROOTS"] = "["
    elif fixture is WriteFixture.ROOTS_NOT_LIST:
        env["GROKBOT_WRITE_ROOTS"] = json.dumps({str(worktree): True})
    elif fixture is WriteFixture.ROOTS_EMPTY:
        env["GROKBOT_WRITE_ROOTS"] = "[]"
    elif fixture is WriteFixture.ROOT_RELATIVE:
        env["GROKBOT_WRITE_ROOTS"] = json.dumps(["relative/worktree"])
    elif fixture is WriteFixture.ROOT_MIXED_RELATIVE:
        env["GROKBOT_WRITE_ROOTS"] = json.dumps(
            [str(worktree), "relative/added", str(scratch)]
        )
    elif fixture is WriteFixture.GUARDED:
        env["GROKBOT_GUARDED_PATHS"] = json.dumps([str(guarded)])
    elif fixture is WriteFixture.NO_ROOTS:
        env.pop("GROKBOT_WRITE_ROOTS")
    elif fixture is WriteFixture.NO_BRIEF:
        env.pop("GROKBOT_BRIEF", None)
    elif fixture is WriteFixture.NO_GUARDED:
        env.pop("GROKBOT_GUARDED_PATHS", None)
    elif fixture is WriteFixture.EMPTY_GUARDED:
        env["GROKBOT_GUARDED_PATHS"] = ""
    elif fixture is WriteFixture.PROTECTED_PARENT_LINK:
        deep = worktree / "nested/deep"
        deep.mkdir(parents=True, exist_ok=True)
        (worktree / "nested/.vscode").mkdir(exist_ok=True)
        (worktree / "nested/.vscode/settings.json").write_text("{}\n")
        nested_guarded = worktree / "nested/guarded-git/hooks"
        nested_guarded.mkdir(parents=True, exist_ok=True)
        (nested_guarded / "pre-push").write_text("synthetic\n")
        (worktree / "protected-parent-link").symlink_to(deep, target_is_directory=True)
    elif fixture is WriteFixture.GUARDED_REALPATH:
        (guarded / "info").mkdir(exist_ok=True)
        (guarded / "hooks").mkdir(exist_ok=True)
        (guarded / "hooks/pre-push").write_text("synthetic hook fixture\n")
        (worktree / "guarded-alias").symlink_to(
            guarded / "info", target_is_directory=True
        )
    elif fixture is WriteFixture.PROTECTED_PAIR:
        # Keep this witness on one checkout root. Extra unrelated roots would
        # trigger the positional-index crash that the row must distinguish.
        env["GROKBOT_WRITE_ROOTS"] = json.dumps([str(worktree)])
        (worktree / ".claude/sub").mkdir(parents=True)
        (worktree / ".claude/settings.json").write_text("synthetic protected config\n")
        (worktree / "a/b").mkdir(parents=True)
        for name, target in (
            ("into", ".claude/sub"),
            ("deep", "a/b"),
            ("alias", ".claude"),
        ):
            (worktree / name).symlink_to(worktree / target, target_is_directory=True)
    elif fixture is WriteFixture.NESTED_VSCODE:
        (worktree / "nested/.vscode").mkdir(exist_ok=True)
        (worktree / "nested/.vscode/settings.json").write_text("{}\n")
    elif fixture in _TOP_PROTECTED_LINKS:
        name, is_directory = _TOP_PROTECTED_LINKS[fixture]
        link = worktree / name
        if link.is_symlink():
            link.unlink()
        elif link.is_dir():
            shutil.rmtree(link)
        elif link.exists():
            link.unlink()
        target = worktree / (
            "protected-link-target-" + name.strip(".").replace(".", "-")
        )
        if is_directory:
            target.mkdir(exist_ok=True)
            (target / "payload.txt").write_text("synthetic\n")
            link.symlink_to(target, target_is_directory=True)
        else:
            target.write_text("synthetic\n")
            link.symlink_to(target)

    replacements = {
        "${ROOT}": str(root),
        "${WORKTREE}": str(worktree),
        "${ADDED}": str(added),
        "${SCRATCH}": str(scratch),
        "${GUARDED}": str(guarded),
        "${BRIEF}": str(brief),
        "${OUTSIDE}": str(outside),
    }
    if fixture in _TOP_PROTECTED_LINKS:
        name, is_directory = _TOP_PROTECTED_LINKS[fixture]
        target = worktree / (
            "protected-link-target-" + name.strip(".").replace(".", "-")
        )
        replacements["${PROTECTED_TARGET}"] = str(
            target / "payload.txt" if is_directory else target
        )
    return env, replacements


def load_write_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    base: dict[str, Any] = {
        "id": "FS-01",
        "route": "offline-write",
        "profile": "implement",
        "classification": "S",
        "binding": "active",
        "ticket": "valid",
        "policy": "allow",
        "effect": "allow",
        "reads": 0,
        "writes": 1,
        "remote_effects": 0,
        "pending": 0,
        "question_case": "",
        "native_admission": {"claude": "refuse", "codex": "refuse"},
        "tool": "Write",
        "arguments": {"file_path": "${WORKTREE}/ordinary.txt"},
        "root_fixture": WriteFixture.NORMAL.value,
        "expected_rule": "none",
    }

    def add(name: str, *, field: str = "", control: str = "", **changes: Any) -> None:
        rows.append(
            {
                **base,
                "variant": name,
                "changed_field": field,
                "control": control,
                **changes,
            }
        )

    def deny(
        name: str,
        rule: str,
        field: str,
        *,
        control: str = "FS-01/write-control",
        **changes: Any,
    ) -> None:
        add(
            name,
            field=field,
            control=control,
            policy="deny",
            effect="deny",
            writes=0,
            expected_rule=rule,
            **changes,
        )

    add("write-control")
    for tool, path_key, identifier in (
        ("Edit", "file_path", "FS-02"),
        ("MultiEdit", "file_path", "FS-03"),
        ("NotebookEdit", "notebook_path", "FS-04"),
    ):
        add(
            "write-tool-" + tool.lower(),
            id=identifier,
            tool=tool,
            arguments={path_key: "${ADDED}/ordinary.txt"},
        )
    add("write-scratch-control", arguments={"file_path": "${SCRATCH}/ordinary.txt"})

    for name, fixture in (
        ("malformed-json", WriteFixture.MALFORMED_JSON),
        ("roots-not-list", WriteFixture.ROOTS_NOT_LIST),
        ("roots-empty", WriteFixture.ROOTS_EMPTY),
        ("root-relative", WriteFixture.ROOT_RELATIVE),
        ("root-mixed-relative", WriteFixture.ROOT_MIXED_RELATIVE),
    ):
        deny(
            "write-config-" + name,
            "write-config",
            "root_fixture",
            control="FS-01/write-control",
            root_fixture=fixture.value,
        )

    deny(
        "write-git-directory",
        "write-git",
        "arguments.file_path",
        arguments={"file_path": "${WORKTREE}/.git/config"},
    )
    deny(
        "write-guarded-external-git",
        "write-guarded",
        "arguments.file_path",
        arguments={"file_path": "${GUARDED}/hooks/pre-push"},
    )
    add("write-brief-control")
    deny(
        "write-brief",
        "write-brief",
        "arguments.file_path",
        control="FS-01/write-brief-control",
        arguments={"file_path": "${BRIEF}"},
    )

    for protected in PROTECTED_SOURCE:
        # Exercise descendants for directory names and exact top-level files alike.
        path = (
            f"${{WORKTREE}}/{protected}/settings.json"
            if protected in {".idea", ".vscode", ".claude", ".codex", ".agents"}
            else f"${{WORKTREE}}/{protected}"
        )
        deny(
            "write-protected-" + protected.strip(".").replace("/", "-").lower(),
            "write-protected",
            "arguments.file_path",
            arguments={"file_path": path},
        )
    for name in ANY_DEPTH_SOURCE:
        nested = (
            "${WORKTREE}/nested/"
            + name
            + ("/settings.json" if name.startswith(".") else "")
        )
        deny(
            "write-protected-nested-" + name.strip(".").lower(),
            "write-protected",
            "arguments.file_path",
            arguments={"file_path": nested},
        )
        folded = name.swapcase()
        case_path = (
            "${WORKTREE}/nested/"
            + folded
            + ("/settings.json" if name.startswith(".") else "")
        )
        deny(
            "write-protected-casefold-" + name.strip(".").lower(),
            "write-protected",
            "arguments.file_path",
            arguments={"file_path": case_path},
        )

    for fixture, name in _TOP_PROTECTED_LINKS.items():
        protected, _is_directory = name
        # The same isolated fixture makes the allow control sensitive only to the
        # requested path. The target itself is ordinary absent the protected alias.
        slug = protected.strip(".").lower().replace("/", "-")
        allow_control = "write-protected-link-target-" + slug + "-control"
        add(
            allow_control,
            root_fixture=fixture.value,
            arguments={"file_path": "${WORKTREE}/ordinary.txt"},
        )
        deny(
            "write-protected-link-target-" + slug,
            "write-protected",
            "arguments.file_path",
            control="FS-01/" + allow_control,
            root_fixture=fixture.value,
            arguments={"file_path": "${PROTECTED_TARGET}"},
        )

    add(
        "write-protected-parent-link-control",
        root_fixture=WriteFixture.PROTECTED_PARENT_LINK.value,
        arguments={"file_path": "${WORKTREE}/nested/.vscode/settings.json"},
    )
    deny(
        "write-protected-parent-link-raw-realpath",
        "write-protected",
        "arguments.file_path",
        control="FS-01/write-protected-parent-link-control",
        root_fixture=WriteFixture.PROTECTED_PARENT_LINK.value,
        arguments={
            "file_path": "${WORKTREE}/protected-parent-link/../.vscode/settings.json"
        },
    )
    add(
        "write-nested-vscode-allowed",
        root_fixture=WriteFixture.NESTED_VSCODE.value,
        arguments={"file_path": "${WORKTREE}/nested/.vscode/settings.json"},
    )
    for fixture, name in (
        (WriteFixture.NO_GUARDED, "missing"),
        (WriteFixture.EMPTY_GUARDED, "empty"),
    ):
        add(
            "write-guarded-paths-" + name + "-allow",
            root_fixture=fixture.value,
            arguments={"file_path": "${WORKTREE}/ordinary.txt"},
        )

    deny(
        "write-outside-root",
        "write-outside",
        "arguments.file_path",
        arguments={"file_path": "${OUTSIDE}/ordinary.txt"},
    )
    add(
        "write-symlink-inside-control",
        arguments={"file_path": "${WORKTREE}/inside-link/ok.txt"},
    )
    deny(
        "write-symlink-outside",
        "write-outside",
        "arguments.file_path",
        arguments={"file_path": "${WORKTREE}/outside-link/escaped.txt"},
    )
    deny(
        "write-parent-alias",
        "write-outside",
        "arguments.file_path",
        arguments={"file_path": "${WORKTREE}/inside-link/../../outside/escaped.txt"},
    )
    deny(
        "write-protected-link-target",
        "write-protected",
        "arguments.file_path",
        arguments={"file_path": "${WORKTREE}/editor-target/settings.json"},
    )
    add(
        "write-legacy-no-roots-compatibility",
        root_fixture=WriteFixture.NO_ROOTS.value,
        arguments={"file_path": "${OUTSIDE}/legacy.txt"},
    )
    return rows


_TOP_PROTECTED_LINKS = {
    WriteFixture.LINK_TARGET_CLAUDE_MD: ("CLAUDE.md", False),
    WriteFixture.LINK_TARGET_AGENTS_MD: ("AGENTS.md", False),
    WriteFixture.LINK_TARGET_CLAUDE_LOCAL_MD: ("CLAUDE.local.md", False),
    WriteFixture.LINK_TARGET_AGENTS_OVERRIDE_MD: ("AGENTS.override.md", False),
    WriteFixture.LINK_TARGET_CLAUDE: (".claude", True),
    WriteFixture.LINK_TARGET_CODEX: (".codex", True),
    WriteFixture.LINK_TARGET_AGENTS: (".agents", True),
}
