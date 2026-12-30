"""Close default shells nobody has used. Every doubt keeps the shell. Stdlib only.

For a session rex-run has just launched into; orphans anywhere else are reap_blocks'.
"""

import re
import subprocess
from dataclasses import dataclass
from typing import Any

import rex_client as rex

SHELLS = frozenset({"bash", "fish", "sh", "zsh"})
SHELL_FLAVOR = "com.superlogical.terminal.shell"
DEFAULT_LABEL = "shell"
PROMPT_ENDS = ("$", "%", "#", ">", "❯", "▲", "➜", "»", "λ")
# A prompt mark with text after it: a command was typed there.
TYPED = re.compile(f"[{re.escape(''.join(PROMPT_ENDS))}] +\\S")
PROMPT_LINES = 4  # The most one prompt, and nothing else, takes.
ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    subprocess.SubprocessError,
)


@dataclass(frozen=True, slots=True)
class Block:
    block_id: str
    default_shell: bool  # Flavor and label are still those of a default shell.


def blocks(session: str) -> list[Block]:
    """Every block of a session, those in no window included."""
    return [
        Block(
            str(row["block_id"]),
            row.get("flavor") == SHELL_FLAVOR and row.get("label") == DEFAULT_LABEL,
        )
        for row in rex.rex_json(["block", "ls", "-s", session, "--json"])["blocks"]
    ]


def untouched_screen(screen: str) -> bool:
    """One prompt waiting for input: nothing typed, run or printed.

    shortcut: a cleared screen looks new; use Rex's command history if it gets one.
    """
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    return (
        0 < len(lines) <= PROMPT_LINES
        and lines[-1].endswith(PROMPT_ENDS)
        and not any(line.startswith(lines[-1]) for line in lines[:-1])
        and not any(TYPED.search(line) for line in lines)
    )


def untouched_process(process: dict[str, Any]) -> bool:
    """A live shell, running nothing, still in the home folder."""
    foreground = process.get("foreground") or {}
    return (
        not process.get("last_exit")
        and not process.get("ancestors")
        and foreground == process.get("child")
        and foreground.get("name") in SHELLS
        and foreground.get("cwd") is not None
        and foreground.get("cwd") == process.get("home")
    )


def untouched(session: str, block: Block) -> bool:
    if not block.default_shell:
        return False
    call = ["block", "call", "-s", session, "-b", block.block_id]
    if not untouched_process(rex.rex_json([*call, "process"])):
        return False
    screen = rex.rex_json([*call, "format", '{"format":"text","trim":true}'])
    return untouched_screen(screen["content"])


def close(session: str, block: str) -> None:
    subprocess.run(
        [*rex.rex_cli(), "block", "close", "-s", session, block],
        capture_output=True,
        text=True,
        check=True,
    )


def close_after_run(session: str, run_block: str) -> None:
    """Drop a new session's default shell once the run is in it.

    Only when the session holds nothing but the run and untouched shells, so a
    tab opened in a session in use stays.
    """
    found = blocks(session)
    others = [block for block in found if block.block_id != run_block]
    if len(others) < len(found) and all(untouched(session, b) for b in others):
        for block in others:
            close(session, block.block_id)
