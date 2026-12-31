#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Local Rex CLI helpers and the runtime state directory. Stdlib only."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

STATE = Path(
    os.environ.get(
        "REX_VISIBLE_STATE_DIR", str(Path.home() / ".local/state/rex-visible")
    )
).expanduser()
BLOCK_PREFIX = "block:"


def state_dir() -> Path:
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)
    return STATE


def atomic_json(path: Path, data: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


# Where Rex.app keeps its server's binary, under the home folder, per version.
BUNDLED_REX = (
    "Library/Application Support/com.superlogical.rex/RexServer/Versions/*/"
    "Rex Server.app/Contents/MacOS/rex"
)


def rex_binary() -> str:
    """REX_BIN, else `rex` on PATH, else the newest one inside the Mac app."""
    if found := os.environ.get("REX_BIN") or shutil.which("rex"):
        return found
    # Versions/<number>/Rex Server.app/Contents/MacOS/rex: compared as numbers.
    bundled = max(
        (path for path in Path.home().glob(BUNDLED_REX) if os.access(path, os.X_OK)),
        key=lambda path: [int(n) for n in re.findall(r"\d+", path.parents[3].name)],
        default=None,
    )
    if not bundled:
        raise RuntimeError("Rex CLI is unavailable")
    return str(bundled)


def rex_cli() -> list[str]:
    executable = rex_binary()
    # Discover the platform's canonical local endpoint without inheriting a remote.
    server = os.environ.get("REX_SERVER", "")
    if not server.startswith("unix://"):
        environment = dict(os.environ)
        environment.pop("REX_SERVER", None)
        result = subprocess.run(
            [executable, "--timeout", "5s", "--autostart=false", "whoami", "--json"],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        if result.returncode:
            raise RuntimeError("Cannot discover the local Rex server with rex whoami")
        try:
            server = json.loads(result.stdout).get("endpoint", "")
        except (ValueError, AttributeError):
            raise RuntimeError("Rex returned invalid local server metadata") from None
        if not isinstance(server, str) or not server.startswith("unix://"):
            raise RuntimeError(
                "The local Rex runner requires a Unix socket; use a configured Rex connection directly for remote work"
            )
    return [executable, "-S", server, "--timeout", "5s"]


def rex_json(arguments: list[str]) -> Any:
    result = subprocess.run(
        rex_cli() + arguments, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return json.loads(result.stdout)


def blocks(layout: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        b
        for w in layout.get("windows", [])
        for layer in w.get("layers", [])
        for b in layer.get("blocks", [])
    ]


def main_session(thread: str | None = None) -> str:
    """Resolve an existing local host, failing closed rather than creating one."""
    state_dir()
    thread = (
        thread
        or os.environ.get("REX_COORD_THREAD")
        or os.environ.get("CODEX_THREAD_ID", "")
    )
    key = hashlib.sha256(thread.encode()).hexdigest()[:16]
    binding = STATE / ("main-" + key + ".json")
    sessions = rex_json(["ls", "--json"])["sessions"]
    live = {s["session_id"] for s in sessions}
    saved = json.loads(binding.read_text()) if binding.exists() else {}
    # The root's binding takes precedence over a native child's inherited location.
    for candidate in (saved.get("session_id"), os.environ.get("REX_SESSION")):
        if candidate in live:
            atomic_json(binding, {"session_id": candidate})
            return candidate
    candidates = []
    for session in sessions:
        sid = session["session_id"]
        for block in blocks(rex_json(["session", "inspect", sid, "--json"])):
            if block.get("creator_name") != "com.superlogical.terminal":
                continue
            process = rex_json(
                ["block", "call", "-s", sid, "-b", block["block_id"], "process"]
            )
            if (process.get("foreground") or {}).get("name") in ("codex", "claude"):
                candidates.append(sid)
                break
    if len(candidates) != 1:
        raise RuntimeError(
            "Cannot identify the main agent Rex session unambiguously. Supply its existing REX_SESSION; no session was created."
        )
    atomic_json(binding, {"session_id": candidates[0]})
    return candidates[0]
