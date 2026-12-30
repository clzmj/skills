"""What rex-run, autoclose and the reaper share to clean up shells and sessions.

close_after_run closes default shells nobody has used in a session rex-run has
just launched into; orphans anywhere else are reap_blocks'. Every doubt keeps.
Stdlib only.
"""

import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import rex_client as rex

SHELLS = frozenset({"bash", "fish", "sh", "zsh"})
SHELL_FLAVOR = "com.superlogical.terminal.shell"
SHELL_LABEL = "shell"  # Rex's default: a renamed block is somebody's.
ZSH_NAMES = frozenset({"zsh", "-zsh"})  # Process names of a zsh.
LOGIN_ZSH = ("login", "/bin/zsh")  # A process name and the executable behind it.
MAC_LOGIN = ("login", "/usr/bin/login")  # What a Mac tab starts, to run the shell.
MAC_SHELL = ("zsh", "-zsh")  # The name and argv0 of that login shell.
HOME_WINDOW = "home"  # Neither autoclose nor a launch closes anything in it.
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
            row.get("flavor") == SHELL_FLAVOR and row.get("label") == SHELL_LABEL,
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
    child = process.get("child") or {}
    foreground = process.get("foreground") or {}
    name = foreground.get("name")
    ancestors = [found.get("pid") for found in process.get("ancestors") or ()]
    if (child.get("name"), child.get("path")) == MAC_LOGIN:  # The zsh is login's child.
        shell = ancestors == [child.get("pid")] and (
            (name, foreground.get("argv0")) == MAC_SHELL
        )
    else:
        shell = (
            not ancestors
            and foreground == child
            and (
                name in SHELLS | ZSH_NAMES
                or (name, foreground.get("path")) == LOGIN_ZSH
            )
        )
    return (
        shell
        and not process.get("last_exit")
        and foreground.get("cwd") is not None
        and foreground.get("cwd") == process.get("home")
    )


@dataclass(frozen=True, slots=True)
class Terminal:
    jobs: bool  # Anything but the shell itself uses it.
    idle_seconds: float  # Since it was read or written.


def terminal(pid: int, starter: int | None = None) -> Terminal | None:
    """What the process table and the device tell of the process's terminal.

    `starter` is what runs the shell there, login on a Mac: not one of its jobs.
    """
    table = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,tty="],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    rows = [line.split() for line in table.stdout.splitlines()]
    rows = [(int(row[0]), int(row[1]), row[2]) for row in rows if len(row) == 3]
    tty = next((tty for found, _, tty in rows if found == pid), "?")
    if tty.startswith("?"):
        return None
    # Children are its jobs, stopped ones too; the terminal catches disowned ones.
    jobs = any(
        parent == pid or (other == tty and found not in (pid, starter))
        for found, parent, other in rows
    )
    status = (Path("/dev") / tty).stat()  # Read and written: typed and printed.
    return Terminal(jobs, time.time() - max(status.st_atime, status.st_mtime))


def this_host(host_id: str) -> bool:
    """Whether a block's host is the server's own: ps and /dev see no other."""
    status = ["api", "call", "server.status"]
    return bool(host_id) and rex.rex_json(status).get("host_id") == host_id


def jobless(session: str, block: str, pid: int | None, starter: int | None) -> bool:
    """No job or child under the shell. False when that cannot be told."""
    listed = rex.rex_json(["block", "ls", "-s", session, "--json"])["blocks"]
    host = next(
        (row.get("host_id", "") for row in listed if row["block_id"] == block), ""
    )
    if not pid or not this_host(host):
        return False
    found = terminal(pid, starter)
    return found is not None and not found.jobs


def session_emptied(
    session: str, closed_in: str | None, rex_json: Callable[[list[str]], Any]
) -> bool:
    """Whether our close left the session with nothing: no other window, no block.

    Another window may have just been opened: the reaper gives those two runs.
    """
    sessions = rex_json(["ls", "--json"])["sessions"]
    if session not in {entry["session_id"] for entry in sessions}:
        return False
    windows = rex_json(["window", "ls", "-s", session, "--json"])["windows"]
    if any(window["window_id"] != closed_in for window in windows):
        return False
    # Every block, detached ones included: any of them keeps the session.
    return not rex_json(["block", "ls", "-s", session, "--json"])["blocks"]


def untouched(session: str, block: Block) -> bool:
    if not block.default_shell:
        return False
    call = ["block", "call", "-s", session, "-b", block.block_id]
    process = rex.rex_json([*call, "process"])
    if not untouched_process(process):
        return False
    shell, starter = process["foreground"].get("pid"), process["child"].get("pid")
    if not jobless(session, block.block_id, shell, starter):
        return False
    screen = rex.rex_json([*call, "format", '{"format":"text","trim":true}'])
    return untouched_screen(screen["content"])


def runs_zsh(session: str, block: str) -> bool:
    call = ["block", "call", "-s", session, "-b", block, "process"]
    shell = rex.rex_json(call).get("foreground") or {}
    name = shell.get("name")
    return name in ZSH_NAMES or (name, shell.get("path")) == LOGIN_ZSH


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
    tab opened in a session in use stays. Such a shell is new: no idle wait, and
    it goes though it is its window's only pane. A focused pane goes only if it is
    a zsh (a window naming no focused pane: each counts). Never in the home window
    or the caller's.
    """
    found = blocks(session)
    others = [block for block in found if block.block_id != run_block]
    if len(others) == len(found) or not all(untouched(session, b) for b in others):
        return
    caller = os.environ.get("REX_BLOCK", "").removeprefix(rex.BLOCK_PREFIX)
    kept: set[str] = set()
    for window in rex.rex_json(["session", "inspect", session, "--json"])["windows"]:
        panes = [b["block_id"] for layer in window["layers"] for b in layer["blocks"]]
        if window.get("label") == HOME_WINDOW or caller in {
            pane.removeprefix(rex.BLOCK_PREFIX) for pane in panes
        }:
            kept.update(panes)
        focus = (window.get("focused_block_id") or "").removeprefix(rex.BLOCK_PREFIX)
        shells = {block.block_id.removeprefix(rex.BLOCK_PREFIX) for block in others}
        for pane in panes:
            bare = pane.removeprefix(rex.BLOCK_PREFIX)
            if bare in shells and focus in ("", bare) and not runs_zsh(session, pane):
                kept.add(pane)
    for block in others:
        if block.block_id not in kept:
            close(session, block.block_id)
