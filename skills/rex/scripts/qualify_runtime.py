#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Capture host runtime metadata and validate native qualification evidence.

This tool never starts a model turn, enables a gate, or authorizes a route.
`capture` is read-only; explicit `init-config` installs private references from
dedicated Doppler-supplied secrets without changing legacy callbacks or trust.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


FORMAT = "rex-native-runtime-evidence/v1"


def historical_envelopes(root: Path) -> dict[str, Any]:
    sources = []
    for provider, version, name in (
        ("codex", "0.167.2", "codex-p9.jsonl"),
        ("claude", "2.1.325", "claude-p13.jsonl"),
    ):
        relative = Path("tests/qe/hooks") / name
        path = root / relative
        events = []
        for line in path.read_text().splitlines():
            payload = json.loads(line).get("payload", {})
            event = payload.get("hook_event_name")
            if event not in {
                "PreToolUse",
                "PostToolUse",
                "PermissionRequest",
                "Stop",
                "SessionEnd",
                "SubagentStart",
                "SubagentStop",
            }:
                continue
            tool = payload.get("tool_name")
            if tool and tool not in {
                "request_user_input",
                "request_user_input_async",
                "AskUserQuestion",
            }:
                continue
            value = {"hook_event_name": event}
            if tool:
                value["tool_name"] = tool
            response = payload.get("tool_response")
            if isinstance(response, dict) and type(response.get("accepted")) is bool:
                value["tool_response"] = {"accepted": response["accepted"]}
            if value not in events:
                events.append(value)
        sources.append(
            {
                "provider": provider,
                "recording_version_from_evidence_doc": version,
                "source": str(relative),
                "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "events": events,
            }
        )
    return {
        "schema": "rex.recorded-native-envelopes.v1",
        "scope": "historical recorded hook envelope projection; no content/identity/usage reconstruction",
        "version_evidence": "docs/qe/question-delivery-evidence.md V1 2026-11-16",
        "current_serving_qualification": False,
        "sources": sources,
    }


def init_config(home: Path, environment: dict[str, str]) -> dict[str, str]:
    """Explicit host-only setup; never generate or borrow credential values."""
    config = home / ".config/agent-tooling/rex"
    state = home / ".local/state/skills-rex-native"
    names = {
        "skills-local-rex-resolver-control.key": "SKILLS_LOCAL_REX_RESOLVER_CONTROL",
        "skills-local-rex-resolver-requester.key": "SKILLS_LOCAL_REX_RESOLVER_REQUESTER",
        "skills-local-rex-callback-receiver.key": "SKILLS_LOCAL_REX_CALLBACK_RECEIVER",
    }
    values = {name: environment.get(variable, "") for name, variable in names.items()}
    if (
        any(
            len(value) < 32 or not value.isascii() or "\n" in value or "\r" in value
            for value in values.values()
        )
        or len(set(values.values())) != 3
    ):
        raise ValueError(
            "three distinct dedicated skills/local purpose credentials are required"
        )
    files = [
        config / "resolver.json",
        config / "bound-callback.json",
        *(config / "keys" / name for name in names),
    ]
    if any(path.exists() or path.is_symlink() for path in files):
        raise ValueError(
            "host configuration already exists; rotation is an explicit operator task"
        )
    for path in (
        config,
        config / "keys",
        state,
        state / "resolver",
        state / "receiver",
    ):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if (
            path.resolve() != path.absolute()
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError(
                "host configuration/state directories must be private and unsymlinked"
            )
    documents = {
        config / "resolver.json": {
            "schema": "rex.resolver.v1",
            "project": "skills",
            "environment": "local",
            "purpose": "per-62-resolver",
            "socket_path": str(state / "resolver/controller.sock"),
            "registry": str(state / "controller.sqlite3"),
            "control_key_file": str(
                config / "keys/skills-local-rex-resolver-control.key"
            ),
            "requester_key_file": str(
                config / "keys/skills-local-rex-resolver-requester.key"
            ),
            "requester": "dinesh",
        },
        config / "bound-callback.json": {
            "schema": "rex.bound-callback.v1",
            "project": "skills",
            "environment": "local",
            "purpose": "per-62-callback",
            "url": "http://127.0.0.1:8765/callback",
            "header": "Authorization",
            "secret_file": str(config / "keys/skills-local-rex-callback-receiver.key"),
        },
    }
    created = []
    try:
        content = {config / "keys" / name: value for name, value in values.items()}
        content.update(
            {
                path: json.dumps(data, indent=2) + "\n"
                for path, data in documents.items()
            }
        )
        for path, value in content.items():
            fd = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            created.append(path)
            with os.fdopen(fd, "w") as stream:
                stream.write(value)
                stream.flush()
                os.fsync(stream.fileno())
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return {
        "resolver": str(config / "resolver.json"),
        "callback": str(config / "bound-callback.json"),
        "state": str(state),
    }


def capture_daemon_readonly() -> dict[str, Any]:
    """Observe an existing daemon and account-limit schema; never start a turn."""
    from native_providers import subscription_environment
    from native_websocket import WebSocketStdioProcess

    env = subscription_environment()
    version = subprocess.run(
        ["codex", "app-server", "daemon", "version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    if version.returncode:
        raise ValueError("existing daemon version read unavailable")
    metadata = json.loads(version.stdout)
    versions = {
        key: value
        for key, value in metadata.items()
        if "version" in key.lower() and isinstance(value, (str, type(None)))
    }
    with tempfile.TemporaryDirectory(
        prefix="per62-daemon-readonly-", dir="/private/tmp"
    ) as directory:
        socket_path = metadata.get("socketPath")
        if not isinstance(socket_path, str) or not Path(socket_path).is_absolute():
            raise ValueError("existing daemon endpoint unavailable")
        process = WebSocketStdioProcess(
            ["codex", "app-server", "proxy", "--sock", socket_path],
            cwd=directory,
            env=env,
        )

        def rpc(ident, method, params):
            process.send({"id": ident, "method": method, "params": params})
            import time

            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                frame = process.read(max(0, deadline - time.monotonic()))
                if frame and frame[1].get("id") == ident:
                    response = frame[1]
                    if "error" in response or not isinstance(
                        response.get("result"), dict
                    ):
                        raise ValueError("daemon metadata RPC unavailable")
                    return response["result"]
            raise ValueError("daemon metadata RPC timeout")

        try:
            initialized = rpc(
                1,
                "initialize",
                {"clientInfo": {"name": "skills-per62-readonly-probe", "version": "1"}},
            )
            process.send({"method": "initialized", "params": {}})
            result = rpc(2, "account/rateLimits/read", {})
        finally:
            process.close()

    def snapshot(raw):
        if not isinstance(raw, dict):
            return None
        value = {
            key: raw[key]
            for key in ("limitId", "planType", "rateLimitReachedType")
            if key in raw and (raw[key] is None or isinstance(raw[key], str))
        }
        for window in ("primary", "secondary"):
            source = raw.get(window)
            if isinstance(source, dict):
                value[window] = {
                    key: source[key]
                    for key in ("usedPercent", "windowDurationMins")
                    if type(source.get(key)) in (int, float)
                }
        return value

    limits = result.get("rateLimits")
    selected = snapshot(limits)
    return {
        "schema": "rex.codex-readonly-observation.v1",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "capture_scope": "existing daemon version and account/rateLimits/read only",
        "no_threads_or_turns_created": True,
        "daemon_versions": versions,
        "daemon_metadata_sha256": hashlib.sha256(version.stdout.encode()).hexdigest(),
        "initialize_keys": sorted(initialized),
        "rpc_result_sha256": hashlib.sha256(
            json.dumps(result, sort_keys=True).encode()
        ).hexdigest(),
        "result": {"rateLimits": selected},
        "qualification": "not established",
        "usage_semantics": "account snapshot only; selected model/pool provenance remains unqualified",
    }


REQUIREMENTS = (
    "client_and_serving_daemon_provenance",
    "native_handshake_and_barriers_exec_and_daemon",
    "effective_cap01_cap02_cap03_and_multi_agent_v2",
    "scoped_linear_read_write_fake_canary_and_counters",
    "explicit_authorized_own_ticket_host_control",
    "receiver_dedup_needs_input_process_alive",
    "active_and_waiting_over_10m_heartbeat",
    "mac_split_smoke",
    "cleanup",
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_digest(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def run_metadata(argv: list[str], *, timeout: int = 20) -> tuple[bytes, int]:
    """Run a fixed introspection argv without a shell and discard stderr."""
    try:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return b"", 127
    return completed.stdout, completed.returncode


def first_line(data: bytes) -> str | None:
    line = data.decode("utf-8", errors="replace").splitlines()
    return line[0].strip()[:200] if line and line[0].strip() else None


def tree_digest(root: Path) -> tuple[str, int]:
    records: list[tuple[str, str]] = []
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        relative = path.relative_to(root).as_posix()
        records.append((relative, sha256(path.read_bytes())))
    if not records:
        raise ValueError("schema generator produced no files")
    return canonical_digest(records), len(records)


def schema_generations(root: Path) -> list[str]:
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and path.name in {"v1", "v2"}
    )


def capture(*, include_schema: bool = True) -> dict[str, Any]:
    tools: dict[str, Any] = {}
    for name, version_args, help_args in (
        ("codex", ["codex", "--version"], ["codex", "app-server", "--help"]),
        ("claude", ["claude", "--version"], ["claude", "--help"]),
    ):
        executable = shutil.which(name)
        if executable is None:
            tools[name] = {"available": False}
            continue
        version_data, version_status = run_metadata(version_args)
        help_data, help_status = run_metadata(help_args)
        tools[name] = {
            "available": True,
            "version": first_line(version_data) if version_status == 0 else None,
            "version_source_sha256": sha256(version_data)
            if version_status == 0
            else None,
            "help_exit_code": help_status,
            "help_source_sha256": sha256(help_data) if help_status == 0 else None,
        }

    schema: dict[str, Any] = {"captured": False, "reason": "not requested"}
    codex = tools.get("codex", {})
    if include_schema and codex.get("available"):
        with tempfile.TemporaryDirectory(
            prefix="rex-per62-schema-", dir="/private/tmp"
        ) as temp:
            output = Path(temp) / "schema"
            _, status = run_metadata(
                ["codex", "app-server", "generate-json-schema", "--out", str(output)],
                timeout=40,
            )
            if status == 0 and output.is_dir():
                digest, file_count = tree_digest(output)
                schema = {
                    "captured": True,
                    "source_sha256": digest,
                    "file_count": file_count,
                    "protocol_generations": schema_generations(output),
                    "output_location": "temporary directory under /private/tmp",
                }
            else:
                schema = {"captured": False, "reason": "schema generation unavailable"}
    return {
        "format": FORMAT,
        "captured_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "capture_scope": "version/help/schema introspection only; no model turns",
        "tools": tools,
        "app_server_schema": schema,
        "qualification": {
            "status": "not_run",
            "requirements": {key: "not_run" for key in REQUIREMENTS},
        },
        "route_authorization": "none",
    }


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("evidence must be a JSON object")
    return value


def evidence_findings(evidence: dict[str, Any]) -> list[str]:
    findings: list[str] = []
    if evidence.get("format") != FORMAT:
        findings.append("unsupported or missing format")
    qualification = evidence.get("qualification")
    if not isinstance(qualification, dict):
        return findings + ["missing qualification object"]
    requirements = qualification.get("requirements")
    if not isinstance(requirements, dict):
        return findings + ["missing requirements object"]
    for requirement in REQUIREMENTS:
        if requirements.get(requirement) != "passed":
            findings.append(f"incomplete: {requirement}")
    unknown = sorted(set(requirements) - set(REQUIREMENTS))
    findings.extend(f"unknown requirement: {key}" for key in unknown)
    if qualification.get("status") != "complete":
        findings.append("qualification status is not complete")
    if evidence.get("route_authorization") != "none":
        findings.append("route authorization field must remain none")
    return findings


def evidence_fingerprint(evidence: dict[str, Any]) -> str:
    """Digest observations whose changes require a fresh qualification run."""
    return canonical_digest(
        {
            "format": evidence.get("format"),
            "tools": evidence.get("tools"),
            "app_server_schema": evidence.get("app_server_schema"),
            "qualification": evidence.get("qualification"),
        }
    )


def refusal_reason(args: argparse.Namespace) -> str | None:
    if getattr(args, "gate", False):
        return "this CLI cannot enable runtime gates or authorize routes"
    if getattr(args, "live", False):
        return "live qualification requires a separately reviewed host adapter; none is configured"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "inventory", help="read installed client versions and safe help hashes"
    )
    commands.add_parser(
        "init-config",
        help="explicitly initialize private local references from dedicated Doppler variables",
    )
    daemon_parser = commands.add_parser(
        "daemon-readonly",
        help="read existing Codex daemon/limit metadata without creating threads or turns",
    )
    daemon_parser.add_argument("--out", type=Path, required=True)
    projected = commands.add_parser(
        "project-historical",
        help="regenerate sanitized projections from existing recorded hook fixtures",
    )
    projected.add_argument("--source-root", type=Path, default=Path.cwd())
    projected.add_argument("--out", type=Path, required=True)
    capture_parser = commands.add_parser(
        "capture", help="capture sanitized host metadata to JSON"
    )
    capture_parser.add_argument("--out", type=Path, required=True)
    capture_parser.add_argument("--no-schema", action="store_true")
    check_parser = commands.add_parser(
        "check", help="refuse incomplete qualification evidence"
    )
    check_parser.add_argument("evidence", type=Path)
    check_parser.add_argument(
        "--gate", action="store_true", help="always refused; cannot enable gates"
    )
    check_parser.add_argument(
        "--live", action="store_true", help="always refused without reviewed adapter"
    )
    replay_parser = commands.add_parser(
        "replay", help="validate an offline recorded metadata fixture"
    )
    replay_parser.add_argument("fixture", type=Path)
    args = parser.parse_args(argv)

    refused = refusal_reason(args)
    if refused:
        print(json.dumps({"result": "refused", "reason": refused}, sort_keys=True))
        return 2
    try:
        if args.command == "project-historical":
            result = historical_envelopes(args.source_root)
            args.out.write_text(json.dumps(result, indent=2) + "\n")
            print(
                json.dumps(
                    {
                        "result": "projected_recorded_envelopes",
                        "route_authorization": "none",
                        "out": str(args.out),
                    }
                )
            )
            return 0
        if args.command == "daemon-readonly":
            result = capture_daemon_readonly()
            args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
            print(
                json.dumps(
                    {
                        "result": "recorded_readonly_daemon_metadata",
                        "route_authorization": "none",
                        "out": str(args.out),
                    }
                )
            )
            return 0
        if args.command == "init-config":
            print(
                json.dumps(
                    {
                        "result": "created_private_host_config",
                        **init_config(Path.home(), dict(os.environ)),
                    },
                    sort_keys=True,
                )
            )
            return 0
        if args.command == "inventory":
            result = capture(include_schema=False)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "capture":
            result = capture(include_schema=not args.no_schema)
            args.out.write_text(
                json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            print(
                json.dumps(
                    {
                        "result": "captured_metadata_only",
                        "out": str(args.out),
                        "route_authorization": "none",
                    }
                )
            )
            return 0
        evidence = load_json(args.evidence if args.command == "check" else args.fixture)
        if args.command == "replay":
            if (
                evidence.get("capture_scope")
                != "version/help/schema introspection only; no model turns"
            ):
                raise ValueError("fixture is not a metadata-only capture")
            print(
                json.dumps(
                    {
                        "result": "fixture_replayed",
                        "fingerprint": evidence_fingerprint(evidence),
                        "qualification": "not established",
                        "route_authorization": "none",
                    },
                    sort_keys=True,
                )
            )
            return 0
        findings = evidence_findings(evidence)
        print(
            json.dumps(
                {
                    "result": "refused" if findings else "evidence_complete_only",
                    "findings": findings,
                    "route_authorization": "none",
                },
                sort_keys=True,
            )
        )
        return 2 if findings else 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(
            json.dumps(
                {"result": "invalid_evidence", "reason": str(exc)[:300]}, sort_keys=True
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
