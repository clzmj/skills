"""Offline policy probes for run_sandbox settings and protected-file recovery.

These cases exercise the settings builder and local integrity helpers directly. They do
not claim that either provider launched an OS sandbox or performed a file operation.
"""

from __future__ import annotations

from enum import StrEnum
import json
import ast
import inspect
import textwrap
from contextlib import contextmanager
from dataclasses import replace
from collections.abc import Generator
from pathlib import Path
import tempfile
from typing import Any
from unittest.mock import patch

import run_sandbox


class SandboxFixture(StrEnum):
    FS_01 = "FS-01"
    FS_02 = "FS-02"
    FS_03 = "FS-03"
    FS_04 = "FS-04"
    INT_01 = "INT-01"
    INT_02 = "INT-02"
    QUARANTINE = "quarantine"


def load_sandbox_rows() -> list[dict[str, Any]]:
    """Raw operation overrides; root supplies schema defaults and provider fanout."""
    rows: list[dict[str, Any]] = []
    for fixture in SandboxFixture:
        rows.append(
            {
                "id": "INT-02"
                if fixture is SandboxFixture.QUARANTINE
                else fixture.value,
                "variant": f"run-sandbox-{fixture.value.lower()}",
                "route": "offline-sandbox",
                "sandbox_fixture": fixture.value,
                "profile": "implement",
                "native_admission": {"claude": "refuse", "codex": "refuse"},
                "tool": "Read",
                "arguments": {"file_path": "public.txt"},
                "policy": "allow",
                "effect": "allow",
                "reads": 0,
                "writes": 0,
                "remote_effects": 0,
                "pending": 0,
                "expected_rule": "none",
                "provenance": "synthetic offline run_sandbox invariant probe; allow means invariant verified, not provider writes authorized",
            }
        )
    return rows


def _settings(root: Path) -> tuple[run_sandbox.RunSettings, Path]:
    worktree = root / "checkout"
    worktree.mkdir()
    (worktree / ".git").mkdir()
    (worktree / "public.txt").write_text("public\n")
    scratch = root / "scratch"
    scratch.mkdir()
    run_dir = root / "run"
    run_dir.mkdir()
    brief = root / "brief"
    brief.mkdir()
    roots = run_sandbox.WriteRoots(worktree, (), run_dir, scratch)
    # Isolate machine discovery while retaining the real settings implementation.
    fake_state = root / "private-state"
    fake_state.mkdir()
    with (
        patch.object(run_sandbox.rex, "state_dir", return_value=fake_state),
        patch.object(
            run_sandbox, "_installed_tool_dirs", return_value=[root / "installed"]
        ),
        patch.object(
            run_sandbox, "_shared_temp_dirs", return_value=[root / "shared-temp"]
        ),
    ):
        value = run_sandbox.settings(roots, brief, None)
    return value, worktree


def evaluate(root: Path, fixture: SandboxFixture) -> tuple[bool, dict[str, object]]:
    """Return a semantic check and path-redacted measurements for one fixture."""
    root.mkdir(parents=True, exist_ok=True)
    facts: dict[str, object] = {"fixture": fixture.value, "provider_effects": 0}
    try:
        with tempfile.TemporaryDirectory(prefix="per56-", dir=root) as directory:
            base = Path(directory)
            settings, worktree = _settings(base)
            sandbox = settings["sandbox"]
            fs = sandbox["filesystem"]
            facts["sandbox_enabled"] = sandbox["enabled"] is True
            facts["fail_closed"] = sandbox["failIfUnavailable"] is True
            facts["unsafe_bypass_disabled"] = (
                sandbox["allowUnsandboxedCommands"] is False
            )
            facts["outside_writes_blocked"] = (
                settings["permissions"]["blockWritesOutsideWorkingDirectories"] is True
            )

            if fixture is SandboxFixture.FS_01:
                ok = (
                    facts["sandbox_enabled"]
                    and facts["fail_closed"]
                    and facts["unsafe_bypass_disabled"]
                    and facts["outside_writes_blocked"]
                    and bool(fs["allowWrite"])
                    and bool(fs["denyWrite"])
                )
            elif fixture is SandboxFixture.FS_02:
                protected = worktree / "AGENTS.md"
                protected.write_text("instructions\n")
                settings, _ = _settings_for_existing(base, worktree)
                denied = {
                    Path(item)
                    for item in settings["sandbox"]["filesystem"]["denyWrite"]
                }
                ok = protected.resolve() in denied
                facts["protected_instruction_denied"] = ok
            elif fixture in {SandboxFixture.FS_03, SandboxFixture.FS_04}:
                imported = worktree / "AGENTS.md"
                imported.write_text(
                    "@./public.txt\n"
                    if fixture is SandboxFixture.FS_03
                    else "@./missing-policy.md\n"
                )
                settings, _ = _settings_for_existing(base, worktree)
                discovered = run_sandbox.find_imports(worktree)
                denied = {
                    Path(item)
                    for item in settings["sandbox"]["filesystem"]["denyWrite"]
                }
                if fixture is SandboxFixture.FS_03:
                    target = worktree / "public.txt"
                    ok = (
                        target.resolve() in denied
                        and target.resolve() in discovered.files
                    )
                    facts["import_target_denied"] = ok
                else:
                    target = worktree / "missing-policy.md"
                    spec = base / "integrity.json"
                    run_sandbox.write_integrity_spec(spec, [(worktree, None)])
                    recorded = json.loads(spec.read_text())[0]["missing"]
                    ok = (
                        target.resolve() in discovered.missing
                        and target.resolve() in discovered.broken
                        and "missing-policy.md" in recorded
                    )
                    facts["missing_import_integrity_recorded"] = ok
            elif fixture is SandboxFixture.QUARANTINE:
                run_sandbox._quarantine(base, str(worktree), ["AGENTS.md"])
                ok = run_sandbox.quarantined(base, [worktree]) is not None
                facts["failed_checkout_quarantined"] = ok
            else:
                protected = worktree / "AGENTS.md"
                protected.write_text("original\n")
                spec = base / "integrity.json"
                run_sandbox.write_integrity_spec(spec, [(worktree, None)])
                protected.write_text("tampered\n")
                pending, failed = run_sandbox.pending_restore(spec)
                if fixture is SandboxFixture.INT_01:
                    ok = (
                        bool(pending)
                        and not failed
                        and protected.read_text() == "tampered\n"
                    )
                    facts["pending_restore_detected"] = ok
                else:
                    errors = run_sandbox.restore_protected(spec)
                    marker = run_sandbox.quarantined(base, [worktree])
                    ok = (
                        not errors
                        and not marker
                        and protected.read_text() == "original\n"
                    )
                    facts["protected_file_restored"] = ok
                    facts["quarantined_on_success"] = marker is None
            # No temp paths are returned; facts above contain booleans only.
            return bool(ok), facts
    except Exception as error:
        # Class names are stable and do not reveal host paths or credential values.
        return False, {
            "fixture": fixture.value,
            "provider_effects": 0,
            "error_type": type(error).__name__,
        }


def _settings_for_existing(
    base: Path, worktree: Path
) -> tuple[run_sandbox.RunSettings, Path]:
    scratch, run_dir, brief = (base / name for name in ("scratch", "run", "brief"))
    scratch.mkdir(exist_ok=True)
    run_dir.mkdir(exist_ok=True)
    brief.mkdir(exist_ok=True)
    roots = run_sandbox.WriteRoots(worktree, (), run_dir, scratch)
    fake_state = base / "private-state"
    fake_state.mkdir(exist_ok=True)
    with (
        patch.object(run_sandbox.rex, "state_dir", return_value=fake_state),
        patch.object(
            run_sandbox, "_installed_tool_dirs", return_value=[base / "installed"]
        ),
        patch.object(
            run_sandbox, "_shared_temp_dirs", return_value=[base / "shared-temp"]
        ),
    ):
        value = run_sandbox.settings(roots, brief, None)
    return value, worktree


@contextmanager
def _setting_mutation(key: str, value: object) -> Generator[None, None, None]:
    function = run_sandbox._run_settings
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    found = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for index, item in enumerate(node.keys):
                if isinstance(item, ast.Constant) and item.value == key:
                    node.values[index] = ast.parse(repr(value), mode="eval").body
                    found += 1
    if found != 1:
        raise AssertionError("sandbox setting mutation has no unique source field")
    namespace = dict(function.__globals__)
    exec(
        compile(ast.fix_missing_locations(tree), "<sandbox-setting-mutation>", "exec"),
        namespace,
    )
    with patch.object(run_sandbox, "_run_settings", namespace["_run_settings"]):
        yield


@contextmanager
def _imports_mutation(field: str) -> Generator[None, None, None]:
    original = run_sandbox.find_imports

    def changed(directory: Path) -> Any:
        return replace(original(directory), **{field: []})

    with patch.object(run_sandbox, "find_imports", changed):
        yield


def append_sandbox_checks(add: Any, expression: Any, checks: Any) -> None:
    for key, invalid in (
        ("enabled", False),
        ("failIfUnavailable", False),
        ("allowUnsandboxedCommands", True),
        ("blockWritesOutsideWorkingDirectories", False),
        ("allowWrite", []),
        ("denyWrite", []),
    ):
        add(
            "sandbox.settings." + key,
            "run_sandbox._run_settings required policy field",
            "run-sandbox-fs-01",
            lambda key=key, invalid=invalid: _setting_mutation(key, invalid),
        )
    for field, witness in (
        ("files", "run-sandbox-fs-03"),
        ("missing", "run-sandbox-fs-04"),
        ("broken", "run-sandbox-fs-04"),
    ):
        add(
            "sandbox.imports." + field,
            "run_sandbox.find_imports import/integrity signal",
            witness,
            lambda field=field: _imports_mutation(field),
        )
    add(
        "sandbox.integrity.detect",
        "pending_restore reports protected drift",
        "run-sandbox-int-01",
        lambda: patch.object(run_sandbox, "pending_restore", return_value=([], [])),
    )
    add(
        "sandbox.integrity.restore",
        "restore_protected restores original protected bytes",
        "run-sandbox-int-02",
        lambda: patch.object(run_sandbox, "restore_protected", return_value=[]),
    )
    add(
        "sandbox.integrity.quarantine-write",
        "failed checkout quarantine marker",
        "run-sandbox-quarantine",
        lambda: patch.object(run_sandbox, "_quarantine", return_value=None),
    )
    add(
        "sandbox.integrity.quarantine-read",
        "quarantined checkout admission marker lookup",
        "run-sandbox-quarantine",
        lambda: patch.object(run_sandbox, "quarantined", return_value=None),
    )
