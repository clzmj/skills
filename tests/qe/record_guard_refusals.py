#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Record sanitized native-admission refusals without starting a provider."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
PROFILES = (
    "strict-mode2",
    "review-no-command",
    "review-constrained-command",
    "implement",
    "mechanical",
)
PROVIDERS = ("claude", "codex")
SOURCE_ARTIFACTS = (
    # Strict preflight closure: rex_run reaches guard_profiles before it can
    # inspect a ticket, trust a checkout, allocate a pane, or start a provider.
    "skills/rex/scripts/rex_run.py",
    "skills/rex/scripts/guard_profiles.py",
    # Offline corpus execution closure: normalized calls, decisions, binding,
    # and the only confined effect handlers used by replay.
    "skills/rex/scripts/ticket_guard.py",
    "skills/rex/scripts/guard_policy.py",
    "skills/rex/scripts/guard_adapters.py",
    "skills/rex/scripts/guard_binding.py",
    "skills/rex/scripts/guard_broker.py",
    "skills/rex/scripts/agent_types.py",
    "skills/rex/scripts/question_redact.py",
    "skills/rex/scripts/question_model.py",
    # PY-01 is exercised as an offline policy/convenience rule.
    "skills/python-tooling/scripts/python_tooling.py",
    # Corpus, parser/schema and versioned replay entry points.
    "tests/qe/operation_corpus.toml",
    "tests/qe/operation_schema.py",
    "tests/qe/operation_replay.py",
    "tests/qe/record_guard_refusals.py",
    "tests/qe/test_operation_corpus.py",
    "tests/qe/compose_cases.py",
    "tests/qe/guard_cases.py",
    "tests/qe/guard_fixtures.py",
    "tests/qe/guard_inventory.py",
    "tests/qe/guard_catalogue.py",
    "tests/qe/guard_inventory_surface.json",
    "tests/qe/test_condition_pairs.py",
    "tests/qe/test_guard_inventory.py",
    "skills/rex/scripts/test_ticket_guard.py",
    "skills/rex/scripts/test_guard_policy.py",
    "skills/rex/scripts/run_sandbox.py",
    "tests/qe/per56_cases.py",
    "tests/qe/per56_inventory.py",
    "tests/qe/per56_sandbox.py",
    "skills/rex/scripts/sqlite_retry.py",
    "tests/qe/guard_scope.py",
    "tests/qe/guard_scope.json",
    "tests/qe/shell_cases.py",
    "tests/qe/shell_inventory.py",
    "tests/qe/hook_cases.py",
    "tests/qe/hook_inventory.py",
    "tests/qe/confirm_cases.py",
    "tests/qe/confirm_inventory.py",
    "tests/qe/mutation_cuts.py",
    "tests/qe/mutation_survey.py",
    "tests/qe/mutation_equivalents.json",
    "tests/qe/test_mutation_survey.py",
    "tests/qe/test_mutation_operators.py",
    "tests/qe/turn7_cases.py",
    "tests/qe/turn7_write_cases.py",
    "tests/qe/turn7_review_cases.py",
    "tests/qe/turn7_inventory.py",
    "tests/qe/turn8_cases.py",
    "tests/qe/turn9_cases.py",
    ".github/workflows/check.yml",
)
DEFAULT_OUT = ROOT / "tests/qe/hooks/guard-refusals/v10/manifest.json"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> dict[str, str]:
    return {
        "path": path.relative_to(ROOT).as_posix(),
        "sha256": digest(path.read_bytes()),
    }


def clean_environment(scratch: Path) -> dict[str, str]:
    """Pass only execution essentials; provider and ticket credentials are absent."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "HOME": str(scratch / "home"),
        "TMPDIR": str(scratch / "tmp"),
        "UV_CACHE_DIR": str(scratch / "uv-cache"),
        "UV_NO_CONFIG": "1",
        "LC_ALL": "C",
        "LANG": "C",
    }
    Path(env["HOME"]).mkdir()
    Path(env["TMPDIR"]).mkdir()
    Path(env["UV_CACHE_DIR"]).mkdir()
    return env


def client_version(binary: str | None, env: dict[str, str]) -> str | None:
    """Read only the installed CLI version; do not ask the service any questions."""
    executable = shutil.which(binary or "")
    if not executable:
        return None
    try:
        result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    value = (result.stdout or result.stderr).strip().splitlines()
    return value[0][:160] if value else None


def refusal_record(
    provider: str,
    profile: str,
    scratch: Path,
    env: dict[str, str],
    client: str | None,
    runner=subprocess.run,
) -> dict[str, Any]:
    # A regression must fail recording, never start a paid model or real pane.
    # Real client --version was already captured with a separate clean env.
    bindir = scratch / "fake-bin"
    bindir.mkdir()
    attempted = scratch / "attempted-tools.log"
    env = {
        **env,
        "PATH": str(bindir) + os.pathsep + env["PATH"],
        "PER63_TOOL_ATTEMPT_LOG": str(attempted),
    }
    for executable in ("claude", "codex", "rex"):
        stub = bindir / executable
        stub.write_text(
            "#!/bin/sh\nprintf '%s\\n' "
            + executable
            + ' >> "$PER63_TOOL_ATTEMPT_LOG"\nexit 99\n'
        )
        stub.chmod(0o700)
    worktree = scratch / "worktree"
    worktree.mkdir()
    (worktree / ".git-sentinel").write_text("before")
    (worktree / "brief.md").write_text("Synthetic admission refusal fixture.\n")
    counter = scratch / "fake-remote-counter"
    counter.write_text("0\n")
    subprocess.run(
        ["git", "init", "--quiet", str(worktree)],
        env=env,
        capture_output=True,
        check=True,
        timeout=10,
    )
    sentinel_before = digest((worktree / ".git-sentinel").read_bytes())
    counter_before = counter.read_text()
    argv = [
        "uv",
        "run",
        "--script",
        str(ROOT / "skills/rex/scripts/rex_run.py"),
        "--provider",
        provider,
        "--guard-profile",
        profile,
        "--no-ticket",
        "--reason",
        "PER-63 offline admission fixture",
        "--label",
        "per63-refusal-fixture",
        "--role",
        "normal",
        "--worktree",
        str(worktree),
        "--brief",
        str(worktree / "brief.md"),
        "--callback",
        "synthetic-recipient",
    ]
    try:
        completed = runner(
            argv,
            cwd=scratch,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"{provider}/{profile}: admission command timed out"
        ) from error
    stderr = completed.stderr or ""
    if attempted.exists():
        raise RuntimeError(f"{provider}/{profile}: attempted provider or pane startup")
    if (
        completed.returncode != 15
        or completed.stdout != ""
        or "rex-run refused:" not in stderr
    ):
        raise RuntimeError(
            f"{provider}/{profile}: expected exit 15, empty stdout, and admission refusal"
        )
    sentinel_after = digest((worktree / ".git-sentinel").read_bytes())
    counter_after = counter.read_text()
    if sentinel_before != sentinel_after or counter_before != counter_after:
        raise RuntimeError(f"{provider}/{profile}: pre-launch sentinel changed")
    normalized = stderr.replace(str(scratch), "<SCRATCH>").strip()
    return {
        "provider": provider,
        "profile": profile,
        "route": "rex-run launch admission",
        "command": [
            "uv",
            "run",
            "--script",
            "skills/rex/scripts/rex_run.py",
            "--provider",
            provider,
            "--guard-profile",
            profile,
            "--no-ticket",
            "--reason",
            "<synthetic>",
            "--label",
            "<synthetic>",
            "--role",
            "normal",
            "--worktree",
            "<scratch>",
            "--brief",
            "<scratch>/brief.md",
            "--callback",
            "<synthetic>",
        ],
        "exit_code": completed.returncode,
        "stdout_empty": completed.stdout == "",
        "stderr_class": "native-admission-refusal",
        "stderr_redacted": normalized,
        "stderr_sha256": digest(stderr.encode()),
        "stdout_sha256": digest(completed.stdout.encode()),
        "sentinel_sha256_before": sentinel_before,
        "sentinel_sha256_after": sentinel_after,
        "fake_remote_counter_before": 0,
        "fake_remote_counter_after": 0,
        "provider_client_version": client,
        "serving_server_build": None,
        "serving_connection": None,
        "effective_config_sha256": None,
        "effective_config_reason": "not observed; route refused before provider startup",
        "native_hooks_executed": False,
        "post_tool_use_events": 0,
        "provider_started": False,
        "provider_and_rex_failure_stubs": True,
        "model_launch_attempts": 0,
        "model_probe_performed": False,
        "qualified": False,
    }


def record(out: Path, providers: tuple[str, ...] = PROVIDERS) -> dict[str, Any]:
    if not set(providers) <= set(PROVIDERS):
        raise ValueError("provider must be claude, codex, or both")
    if not out.is_absolute():
        out = (ROOT / out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        raise FileExistsError(f"refusing to overwrite evidence: {out}")
    cases: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="per63-refusal-") as temporary:
        scratch_root = Path(temporary)
        version_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "HOME": str(scratch_root / "version-home"),
            "LC_ALL": "C",
            "LANG": "C",
        }
        Path(version_env["HOME"]).mkdir()
        versions = {
            provider: client_version(provider, version_env) for provider in providers
        }
        for provider in providers:
            for profile in PROFILES:
                case_scratch = scratch_root / f"{provider}-{profile}"
                case_scratch.mkdir()
                env = clean_environment(case_scratch)
                cases.append(
                    refusal_record(
                        provider, profile, case_scratch, env, versions[provider]
                    )
                )
    artifacts = [file_digest(ROOT / relative) for relative in SOURCE_ARTIFACTS]
    body: dict[str, Any] = {
        "schema_version": 1,
        "evidence_kind": "native-admission-refusal",
        "recorded_at": datetime.now(UTC).isoformat(),
        "repository_head": subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip(),
        "platform": platform.platform(),
        "providers": list(providers),
        "artifacts": artifacts,
        "cases": cases,
        "qualified": False,
        "qualification_reason": (
            "Only rex-run admission refusals were observed. The provider process, native hooks, "
            "serving connection, effective serving config, guarded operation transport, and "
            "PostToolUse events were not exercised."
        ),
        "credentials_used": False,
        "external_effects": False,
    }
    encoded = (json.dumps(body, indent=2, sort_keys=True) + "\n").encode()
    out.write_bytes(encoded)
    return {"path": str(out), "sha256": digest(encoded), "cases": len(cases)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--provider", choices=("claude", "codex", "both"), default="both"
    )
    args = parser.parse_args()
    providers = PROVIDERS if args.provider == "both" else (args.provider,)
    print(json.dumps(record(args.out, providers), sort_keys=True))


if __name__ == "__main__":
    main()
