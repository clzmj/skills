#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Install independent Rex hooks without changing Python hooks or host trust.

With claude-code selected, also install the Rex Claude subagents.
"""

import argparse
import json
import os
import plistlib
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from agent_types import HookEvent
from question_model import FLAG_ENV
from ticket_guard import ENFORCING_ENV

GUARD_SCRIPT = "ticket_guard.py"
# Runs in the host's shell before uv, so a broken runtime cannot block an unenforced session.
GUARD_PRECHECK = f'[ -n "{"".join("$" + name for name in ENFORCING_ENV)}" ] || exit 0; '
# Any failure of an enforced guard (no uv, crash) must be exit 2: other codes do not block.
GUARD_FALLBACK = " || exit 2"
# Claude Code releases before this ignore onFailure, so a hook timeout is not fail-closed there.
MINIMUM_CLAUDE_CODE = (2, 1, 295)
# Names the backup that the install which wrote the current rex-run shim replaced, when it was not ours.
RESTORE_RECORD = "rex-run.restore"
# Hooks and the instruction block that older installs added; every install removes them.
RETIRED_SCRIPTS = ("rex_visible.py", "codex_sessions.py")
RETIRED_BLOCK = "rex-visible"
# reap_blocks.py's schedule: a systemd user timer, or a launchd agent on macOS.
REAPER_UNIT = "rex-reaper"
REAPER_LABEL = "com.clzmj.rex-reaper"
REAPER_MINUTES = 10
REAPER_ERRORS = ".local/state/rex/reaper.err.log"


class QuestionEscalation(StrEnum):
    OFF = "off"
    ON = "on"

    @property
    def environment_value(self) -> str:
        return "1" if self is QuestionEscalation.ON else "0"


@dataclass(frozen=True, slots=True)
class HookSpec:
    script: str
    event: HookEvent
    matcher: str | None
    timeout: int
    fail_closed: bool = False  # Claude Code >= 2.1.295: a crash or timeout blocks.


CODEX_QUESTION_TOOL_MATCHER = "^(request_user_input|request_user_input_async)$"
CLAUDE_QUESTION_TOOL_MATCHER = "^AskUserQuestion$"
BROADEN_POST_TOOL_USE = frozenset({"claude_sessions.py"})


def write(path, content):
    if path.exists() and path.read_text() == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stem = path.name + ".agent-tooling-backup-" + time.strftime("%Y%m%d-%H%M%S")
        backup, number = path.with_name(stem), 0
        # Stamps have one-second resolution; never overwrite a backup.
        while backup.exists():
            number += 1
            backup = path.with_name(f"{stem}-{number}")
        shutil.copy2(path, backup)
    temporary = path.with_name(path.name + ".agent-tooling.tmp")
    temporary.write_text(content)
    temporary.replace(path)
    return True


def with_block(before, name, text):
    begin, end = f"<!-- {name}:start -->", f"<!-- {name}:end -->"
    addition = f"{begin}\n{text.strip()}\n{end}"
    if begin in before and end in before:
        return re.sub(
            re.escape(begin) + r".*?" + re.escape(end),
            lambda _: addition,
            before,
            flags=re.DOTALL,
        )
    return before.rstrip() + ("\n\n" if before.strip() else "") + addition + "\n"


def without_block(before, name):
    """Drop a marked block and the blank lines it left.

    Without a start marker followed by an end marker, the text is returned unchanged.
    """
    begin, end = f"<!-- {name}:start -->", f"<!-- {name}:end -->"
    after, found_blocks = re.subn(
        r"\n*" + re.escape(begin) + r".*?" + re.escape(end) + r"\n*",
        lambda found: "\n\n" if found.start() and found.end() < len(before) else "\n",
        before,
        flags=re.DOTALL,
    )
    return after.lstrip("\n") if found_blocks else before


def remove_hooks(data, scripts, home, root):
    """Delete this installer's handlers for scripts. True when anything was removed."""
    removed = False
    hooks = data.get("hooks", {})
    for event, groups in list(hooks.items()):
        emptied = False
        for group in list(groups):
            handlers = group.get("hooks", [])
            kept = [
                handler
                for handler in handlers
                if not any(
                    owned_handler(handler.get("command", ""), script, home, root)
                    for script in scripts
                )
            ]
            if len(kept) == len(handlers):
                continue
            removed = emptied = True
            if kept:
                group["hooks"] = kept
            else:
                groups.remove(group)
        if emptied and not groups:
            del hooks[event]
    return removed


def owned_handler(command, script, home, root):
    try:
        words = shlex.split(command.removesuffix(GUARD_FALLBACK))
    except ValueError:
        return False
    if script == GUARD_SCRIPT and words and Path(words[-1]).name == script:
        path = Path(words[-1])  # The guard takes no argv; older installs passed "hook".
    else:
        try:
            hook_index = words.index("hook", 2)
        except ValueError:
            return False
        path = Path(words[hook_index - 1])
    if path.name != script or not path.is_absolute():
        return False
    return (
        path.parent == root
        or path.parent == home / "Developer/tools/rex-visible"
        or path.parent == Path(__file__).resolve().parent
        or str(path.parent).endswith(
            ("/skills/python-tooling/scripts/rex", "/skills/rex/scripts")
        )
    )


def _hook_specs(codex):
    specs = []
    if not codex:
        events = (
            HookEvent.SESSION_START,
            HookEvent.USER_PROMPT_SUBMIT,
            HookEvent.SUBAGENT_START,
            HookEvent.SUBAGENT_STOP,
            HookEvent.PRE_TOOL_USE,
            HookEvent.POST_TOOL_USE,
            HookEvent.STOP,
            HookEvent.STOP_FAILURE,
            HookEvent.SESSION_END,
            HookEvent.TEAMMATE_IDLE,
            HookEvent.TASK_CREATED,
            HookEvent.TASK_COMPLETED,
            HookEvent.NOTIFICATION,
            HookEvent.PERMISSION_REQUEST,
            HookEvent.POST_MODEL_SWITCH,
        )
        for event in events:
            timeout = (
                3
                if event == HookEvent.SESSION_END
                else (20 if event == HookEvent.SUBAGENT_START else 5)
            )
            # PostToolUse remains a broad lifecycle observer; only this script
            # participates in the legacy matcher broadening migration below.
            specs.append(HookSpec("claude_sessions.py", event, None, timeout))
    agent = "codex" if codex else "claude"
    matcher = CODEX_QUESTION_TOOL_MATCHER if codex else CLAUDE_QUESTION_TOOL_MATCHER
    specs.extend(
        (
            HookSpec(
                "question_hooks.py",
                HookEvent.PRE_TOOL_USE,
                matcher,
                60 if not codex else 10,
            ),
            HookSpec("question_hooks.py", HookEvent.POST_TOOL_USE, matcher, 10),
            HookSpec("question_hooks.py", HookEvent.USER_PROMPT_SUBMIT, None, 5),
            HookSpec("question_hooks.py", HookEvent.STOP, None, 5),
            HookSpec("question_hooks.py", HookEvent.SESSION_END, None, 5),
            HookSpec("question_hooks.py", HookEvent.SUBAGENT_STOP, None, 5),
        )
    )
    if not codex:
        specs.append(
            HookSpec("question_hooks.py", HookEvent.PERMISSION_REQUEST, matcher, 60)
        )
    if not codex:
        specs.extend(
            (
                HookSpec("ticket_guard.py", HookEvent.SESSION_START, None, 10),
                HookSpec(
                    "ticket_guard.py",
                    HookEvent.USER_PROMPT_SUBMIT,
                    None,
                    10,
                    fail_closed=True,
                ),
                HookSpec(
                    "ticket_guard.py", HookEvent.PRE_TOOL_USE, "*", 10, fail_closed=True
                ),
            )
        )
    return [
        (spec, agent if spec.script == "question_hooks.py" else None) for spec in specs
    ]


def _command(
    spec,
    root,
    uv,
    agent,
    question_escalation: QuestionEscalation = QuestionEscalation.OFF,
):
    words = [
        "env",
        f"{FLAG_ENV}={question_escalation.environment_value}",
        uv,
        "run",
        "--script",
        str(root / spec.script),
    ]
    if spec.script == GUARD_SCRIPT:
        return GUARD_PRECHECK + shlex.join(words) + GUARD_FALLBACK
    words.append("hook")
    if spec.script == "question_hooks.py":
        words.extend(("--agent", agent))
    return shlex.join(words)


def _matches_spec(group, spec):
    return group.get("matcher") == spec.matcher


def _apply_spec(
    data,
    spec,
    root,
    home,
    uv,
    agent,
    sibling_matchers=None,
    question_escalation: QuestionEscalation = QuestionEscalation.OFF,
):
    groups = data.setdefault("hooks", {}).setdefault(spec.event.value, [])
    command = _command(spec, root, uv, agent, question_escalation)
    matches = []
    sibling_matchers = sibling_matchers or {spec.matcher}
    # A script/event pair can own several matcher groups. Move only handlers
    # that belong to this spec; leave mixed groups and their matchers intact.
    for group in list(groups):
        owned = [
            handler
            for handler in group.get("hooks", [])
            if owned_handler(handler.get("command", ""), spec.script, home, root)
        ]
        if not owned:
            continue
        if _matches_spec(group, spec):
            matches.extend((group, handler) for handler in owned)
        elif group.get("matcher") in sibling_matchers:
            continue
        else:
            owned_ids = {id(handler) for handler in owned}
            remaining = [
                handler
                for handler in group.get("hooks", [])
                if id(handler) not in owned_ids
            ]
            if remaining:
                group["hooks"] = remaining
            else:
                groups.remove(group)
    if matches:
        keeper_group, keeper = matches[0]
        keeper["command"] = command
        keeper["timeout"] = spec.timeout
        if spec.fail_closed:
            keeper["onFailure"] = "block"
        # De-duplicate exact owned handlers in this matcher's group.
        keepers = keeper_group.get("hooks", [])
        seen_keeper = False
        for handler in list(keepers):
            if owned_handler(handler.get("command", ""), spec.script, home, root):
                if not seen_keeper:
                    seen_keeper = True
                else:
                    duplicate_index = next(
                        index
                        for index, candidate in enumerate(keepers)
                        if candidate is handler
                    )
                    keepers.pop(duplicate_index)
        for group, handler in matches[1:]:
            match_index = next(
                (
                    index
                    for index, candidate in enumerate(group.get("hooks", []))
                    if candidate is handler
                ),
                None,
            )
            if match_index is not None:
                group["hooks"].pop(match_index)
            if not group.get("hooks"):
                groups.remove(group)
        return
    handler = {
        "type": "command",
        "command": command,
        "timeout": spec.timeout,
        **({"onFailure": "block"} if spec.fail_closed else {}),
    }
    groups.append(
        {
            "hooks": [handler],
            **({"matcher": spec.matcher} if spec.matcher is not None else {}),
        }
    )


def rex_hooks(
    data,
    root,
    home,
    uv,
    codex,
    question_escalation: QuestionEscalation = QuestionEscalation.OFF,
):
    all_specs = _hook_specs(codex)
    for spec, agent in all_specs:
        # The legacy observer behavior intentionally makes this script a global
        # PostToolUse observers, while question_hooks retain exact ownership.
        if (
            spec.event == HookEvent.POST_TOOL_USE
            and spec.script in BROADEN_POST_TOOL_USE
        ):
            groups = data.setdefault("hooks", {}).setdefault(spec.event.value, [])
            for group in list(groups):
                owned = [
                    handler
                    for handler in group.get("hooks", [])
                    if owned_handler(
                        handler.get("command", ""), spec.script, home, root
                    )
                ]
                if owned and group.get("matcher"):
                    if len(owned) == len(group["hooks"]):
                        group.pop("matcher")
                    else:
                        group["hooks"] = [
                            handler
                            for handler in group["hooks"]
                            if handler not in owned
                        ]
                        groups.append({"hooks": owned})
        sibling_matchers = {
            other.matcher
            for other, _ in all_specs
            if other.script == spec.script and other.event == spec.event
        }
        _apply_spec(
            data, spec, root, home, uv, agent, sibling_matchers, question_escalation
        )


def _has_enabled_owned_hook(data, root, home, codex):
    scripts = {spec.script for spec, _ in _hook_specs(codex)}
    return any(
        f"{FLAG_ENV}=1" in shlex.split(handler.get("command", ""))
        for groups in data.get("hooks", {}).values()
        for group in groups
        for handler in group.get("hooks", [])
        if any(
            owned_handler(handler.get("command", ""), script, home, root)
            for script in scripts
        )
    )


def claude_code_warning():
    """Empty when Claude Code honours onFailure, else a warning. Never refuses the install."""
    try:
        output = subprocess.run(
            ["claude", "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        output = ""
    found = re.search(r"\d+\.\d+\.\d+", output)
    if found and tuple(map(int, found.group().split("."))) >= MINIMUM_CLAUDE_CODE:
        return ""
    minimum = ".".join(map(str, MINIMUM_CLAUDE_CODE))
    return (
        f"Claude Code {found.group() if found else 'version unknown'} is below {minimum} or could not be read; "
        f"the ticket guard requires Claude Code >= {minimum} for onFailure: block. Install continues; upgrade Claude Code."
    )


def install_launcher(home, runtime, uv):
    """~/.local/bin/rex-run, a shim over the installed runtime. True when changed."""
    shim = home / ".local/bin/rex-run"
    ours = str(runtime / "rex_run.py").encode()
    before = shim.read_bytes() if shim.exists() else None
    changed = write(
        shim,
        f'#!/bin/sh\nexec {shlex.join([uv, "run", "--script", str(runtime / "rex_run.py")])} "$@"\n',
    )
    shim.chmod(0o755)
    if changed:
        record = runtime / RESTORE_RECORD
        if before is None or ours not in before:
            backups = shim.parent.glob(shim.name + ".agent-tooling-backup-*")
            replaced = next(
                (path.name for path in backups if path.read_bytes() == before), None
            )
            if replaced:
                record.write_text(replaced)
            else:
                # Nothing was replaced, so uninstall has nothing to restore.
                record.unlink(missing_ok=True)
        # A backup of our own earlier shim keeps the record of the foreign file it replaced.
    return changed


def reaper_files(home, runtime, uv):
    """The schedule files of this platform and their content."""
    words = [uv, "run", "--script", str(runtime / "reap_blocks.py")]
    # A timer's PATH is bare. Only the tools' folders: the installer's own PATH
    # holds throwaway entries, such as uv's environment for this script.
    tools = (shutil.which(name) for name in ("rex", "gh", "glab", "git"))
    folders = [str(Path(tool).parent) for tool in tools if tool]
    search = os.pathsep.join(
        dict.fromkeys([*folders, "/usr/local/bin", "/usr/bin", "/bin"])
    )
    if sys.platform == "darwin":
        agent = {
            "Label": REAPER_LABEL,
            "ProgramArguments": words,
            "EnvironmentVariables": {"PATH": search},
            "StartInterval": REAPER_MINUTES * 60,
            # launchd discards stderr otherwise; the folder is made by install().
            "StandardErrorPath": str(home / REAPER_ERRORS),
        }
        path = home / "Library/LaunchAgents" / f"{REAPER_LABEL}.plist"
        return {path: plistlib.dumps(agent).decode()}

    def quoted(word):
        word = word.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return f'"{word}"'

    units = home / ".config/systemd/user"
    command = " ".join(quoted(word).replace("$", "$$") for word in words)
    return {
        units / f"{REAPER_UNIT}.service": "[Unit]\n"
        "Description=Close finished Rex run tabs\n\n"
        "[Service]\nType=oneshot\n"
        f"Environment={quoted('PATH=' + search)}\n"
        f"ExecStart={command}\n",
        units / f"{REAPER_UNIT}.timer": "[Unit]\n"
        "Description=Close finished Rex run tabs\n\n"
        "[Timer]\n"
        f"OnBootSec={REAPER_MINUTES}min\n"
        f"OnActiveSec={REAPER_MINUTES}min\n"
        f"OnUnitActiveSec={REAPER_MINUTES}min\n\n"
        "[Install]\nWantedBy=timers.target\n",
    }


def schedule_reaper(home):
    """Load the written schedule. Empty, or why it is not running. Never refuses the install."""
    if home != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
        return ""  # Only the account's own home has a user service manager to tell.
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        plist = str(home / "Library/LaunchAgents" / f"{REAPER_LABEL}.plist")
        commands = [
            ["launchctl", "bootout", f"{domain}/{REAPER_LABEL}"],  # Fails when new.
            ["launchctl", "bootstrap", domain, plist],
        ]
        # bootout can return before a running job has stopped; bootstrap then fails.
        attempts = 5
    else:
        timer = f"{REAPER_UNIT}.timer"
        commands = [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", timer],
            ["systemctl", "--user", "restart", timer],
        ]
        attempts = 1
    for command in commands:
        for attempt in range(attempts if command[1] == "bootstrap" else 1):
            if attempt:
                time.sleep(1)
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, timeout=30, check=False
                )
                failed = result.returncode and command[1] != "bootout"
            except (OSError, subprocess.TimeoutExpired):
                failed = True
            if not failed:
                break
        if failed:
            return f"The Rex tab reaper is installed but not scheduled: {shlex.join(command)} failed."
    return ""


def uninstall_ticket_guard(home):
    """Remove the three guard hooks and our rex-run shim, restoring the rex-run that install replaced. Returns changed paths."""
    runtime = home / ".local/share/agent-tooling/rex"
    changed = []
    path = home / ".claude/settings.json"
    if path.exists():
        data = json.loads(path.read_text())
        removed = remove_hooks(data, (GUARD_SCRIPT,), home, runtime)
        if removed and write(path, json.dumps(data, indent=2) + "\n"):
            changed.append(str(path))
    shim = home / ".local/bin/rex-run"
    ours = str(runtime / "rex_run.py").encode()
    if shim.is_file() and ours in shim.read_bytes():
        shim.unlink()
        changed.append(str(shim))
        record = runtime / RESTORE_RECORD
        if record.is_file():
            name = record.read_text().strip()
            backup = shim.parent / name
            if (
                "/" not in name
                and name.startswith(shim.name + ".agent-tooling-backup-")
                and backup.is_file()
                and ours not in backup.read_bytes()
            ):
                shutil.copy2(backup, shim)
        record.unlink(missing_ok=True)
    return changed


def install(
    home, agents, question_escalation: QuestionEscalation = QuestionEscalation.OFF
):
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is required; install uv and ensure it is on PATH")
    uv = str(Path(uv).absolute())
    source = Path(__file__).resolve().parent
    runtime = home / ".local/share/agent-tooling/rex"
    if source != runtime.resolve():
        # Include the callback used by the existing lifecycle handlers; no extra hooks.
        shutil.copytree(
            source,
            runtime,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", ".state", "*.pyc"),
        )
    changed = []
    warnings = (
        [warning]
        if "claude-code" in agents and (warning := claude_code_warning())
        else []
    )
    downgrades_question_escalation = False
    if "claude-code" in agents and install_launcher(home, runtime, uv):
        changed.append(str(home / ".local/bin/rex-run"))
    if "claude-code" in agents:
        (home / REAPER_ERRORS).parent.mkdir(parents=True, exist_ok=True)
        for path, content in reaper_files(home, runtime, uv).items():
            if write(path, content):
                changed.append(str(path))
    for agent in agents:
        codex = agent == "codex"
        path = home / (".codex/hooks.json" if codex else ".claude/settings.json")
        data = json.loads(path.read_text()) if path.exists() else {}
        if question_escalation is QuestionEscalation.OFF and _has_enabled_owned_hook(
            data, runtime, home, codex
        ):
            downgrades_question_escalation = True
        remove_hooks(data, RETIRED_SCRIPTS, home, runtime)
        rex_hooks(data, runtime, home, uv, codex, question_escalation)
        if write(path, json.dumps(data, indent=2) + "\n"):
            changed.append(str(path))
        instructions = home / (".codex/AGENTS.md" if codex else ".claude/CLAUDE.md")
        text = instructions.read_text() if instructions.exists() else ""
        text = without_block(text, RETIRED_BLOCK)
        if codex:
            text = with_block(
                text,
                "codex-coordination",
                "## Conversational agent coordination\n\nUse direct tools for small deterministic work. Delegate bounded work to fresh focused workers with compact context. Read "
                + str(runtime / "COORDINATION.md")
                + " once before coordinating, then consult changed sections. Keep ownership clear. Access other machines only through their configured Rex connection, never SSH.",
            )
        else:
            text = with_block(
                text,
                "claude-coordination",
                "## Conversational agent coordination\n\nCoordinate the user's objective using Claude's native Agent and SendMessage tools when available. Before delegation, background work, or session coordination, read "
                + str(runtime / "COORDINATION.md")
                + ". Keep clear ownership. Preserve normal permissions and host trust. Access other machines only through their configured Rex connection, never SSH.",
            )
        if write(instructions, text):
            changed.append(str(instructions))

    return {
        "runtime": str(runtime),
        "changed": changed,
        "warnings": warnings,
        "question_escalation": question_escalation.value,
        "GROKBOT_QE": question_escalation.environment_value,
        "downgrades_question_escalation": downgrades_question_escalation,
        "hook_review": "Review new or changed hooks in the host's /hooks menu. This installer never changes hook trust or tool permissions.",
        "guard_admission": "Claude compatibility retained; all Codex and new strict native profiles refuse launch until their transport and containment are qualified. Installing policy modules does not qualify a route.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--agents",
        nargs="+",
        choices=("codex", "claude-code"),
        default=["codex", "claude-code"],
    )
    parser.add_argument(
        "--home", type=Path, default=Path.home(), help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--question-escalation",
        type=QuestionEscalation,
        choices=list(QuestionEscalation),
        default=QuestionEscalation.OFF,
        help="Operator-controlled question escalation for installed hooks (default: off).",
    )
    parser.add_argument(
        "--uninstall-ticket-guard",
        action="store_true",
        help="Remove the Claude ticket guard hooks and the rex-run shim (restoring a replaced one), then exit.",
    )
    args = parser.parse_args()
    home = args.home.expanduser().resolve()
    if args.uninstall_ticket_guard:
        print(json.dumps({"changed": uninstall_ticket_guard(home)}, indent=2))
        sys.exit(0)
    receipt = install(home, args.agents, args.question_escalation)
    if "claude-code" in args.agents and (warning := schedule_reaper(home)):
        receipt["warnings"].append(warning)
    if "claude-code" in args.agents:
        import install_claude_agents  # imports this module, so not at the top

        if any(install_claude_agents.SOURCE.glob("*.md")):
            changed, skipped = install_claude_agents.install(home / ".claude/agents")
            receipt["changed"] += changed
            receipt["skipped_agents"] = skipped
        else:
            print(
                "Claude subagents not updated: the runtime copy has no definitions. "
                "Run the installer from the skills repository.",
                file=sys.stderr,
            )
    for warning in receipt["warnings"]:
        print(f"Warning: {warning}", file=sys.stderr)
    if receipt["downgrades_question_escalation"]:
        print(
            "Warning: reinstalling without --question-escalation changes existing GROKBOT_QE=1 hooks to GROKBOT_QE=0.",
            file=sys.stderr,
        )
    print(json.dumps(receipt, indent=2))
