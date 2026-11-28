#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Installing removes what older installs registered, and no hook opens a Rex tab."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import install_hooks as installer

HOSTS = {
    "claude-code": (".claude/settings.json", ".claude/CLAUDE.md"),
    "codex": (".codex/hooks.json", ".codex/AGENTS.md"),
}
RETIRED = ("rex_visible.py", "codex_sessions.py")
OLD_BLOCK = (
    "<!-- rex-visible:start -->\n## Visible terminal work\n\nOld text.\n"
    "<!-- rex-visible:end -->"
)
UNRELATED = (
    "/usr/bin/python3 /opt/agent-tooling/python_tooling.py",
    "/Applications/Orca.app/orca hook",
    "rex __internal session-start",
    "/usr/bin/python3 /custom/grokbot_callback.py hook",
    "/usr/bin/python3 /custom/rex_visible.py hook",
)


def group(command: str, matcher: str | None = None) -> dict[str, Any]:
    handler = {"type": "command", "command": command}
    return {"hooks": [handler], **({"matcher": matcher} if matcher else {})}


def commands(path: Path) -> list[str]:
    return [
        handler["command"]
        for groups in json.loads(path.read_text())["hooks"].values()
        for entry in groups
        for handler in entry["hooks"]
    ]


def retired(found: list[str], home: Path) -> list[str]:
    runtime = home / ".local/share/agent-tooling/rex"
    return [
        command
        for command in found
        if any(
            installer.owned_handler(command, script, home, runtime)
            for script in RETIRED
        )
    ]


class RetiredHookTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        for target in (
            patch.object(installer, "claude_code_warning", return_value=""),
            patch.object(installer.shutil, "which", return_value="/opt/tools/uv"),
        ):
            target.start()
            self.addCleanup(target.stop)

    def old_settings(self) -> dict[str, Any]:
        runtime = self.home / ".local/share/agent-tooling/rex"
        old = [
            group(
                shlex.join(
                    ["env", "GROKBOT_QE=0", "uv", "run", "--script"]
                    + [str(runtime / script), "hook"]
                )
            )
            for script in RETIRED
        ]
        return {
            "model": "keep",
            "hooks": {
                "SessionStart": [*old, *map(group, UNRELATED)],
                "PreToolUse": [
                    {**old[0], "matcher": "Bash|exec_command|shell|shell_command"}
                ],
                "SomeOtherEvent": list(old),
            },
        }

    def test_old_entries_and_block_are_removed_once_with_a_backup(self) -> None:
        for agent, (settings_name, instructions_name) in HOSTS.items():
            with self.subTest(agent=agent):
                settings = self.home / settings_name
                instructions = self.home / instructions_name
                settings.parent.mkdir()
                before = json.dumps(self.old_settings())
                settings.write_text(before)
                instructions.write_text(f"Mine\n\n{OLD_BLOCK}\n\nAlso mine\n")
                installer.install(self.home, [agent])
                found = commands(settings)
                self.assertEqual(retired(found, self.home), [])
                for command in UNRELATED:
                    self.assertEqual(found.count(command), 1, command)
                data = json.loads(settings.read_text())
                self.assertEqual(data["model"], "keep")
                self.assertNotIn("SomeOtherEvent", data["hooks"])
                text = instructions.read_text()
                self.assertNotIn("rex-visible", text)
                self.assertNotIn("Old text.", text)
                self.assertTrue(text.startswith("Mine\n\nAlso mine\n"), text)
                after = settings.read_text(), instructions.read_text()
                self.assertEqual(installer.install(self.home, [agent])["changed"], [])
                self.assertEqual(
                    after, (settings.read_text(), instructions.read_text())
                )
                for path, original in ((settings, before), (instructions, None)):
                    backups = list(
                        path.parent.glob(path.name + ".agent-tooling-backup-*")
                    )
                    self.assertEqual(len(backups), 1, backups)
                    if original is not None:
                        self.assertEqual(backups[0].read_text(), original)

    def test_missing_files_and_files_without_retired_hooks(self) -> None:
        for agent, (settings_name, instructions_name) in HOSTS.items():
            for existing in (None, {"hooks": {"Stop": [group(UNRELATED[0])]}}):
                with self.subTest(agent=agent, existing=bool(existing)):
                    home = self.home / f"{agent}-{bool(existing)}"
                    settings = home / settings_name
                    if existing:
                        settings.parent.mkdir(parents=True)
                        settings.write_text(json.dumps(existing))
                    installer.install(home, [agent])
                    self.assertEqual(retired(commands(settings), home), [])
                    if existing:
                        self.assertIn(UNRELATED[0], commands(settings))
                    self.assertNotIn(
                        "rex-visible", (home / instructions_name).read_text()
                    )
                    self.assertEqual(installer.install(home, [agent])["changed"], [])

    def test_coordination_block_forbids_ssh_and_its_edit_is_reported(self) -> None:
        for agent, (_, instructions_name) in HOSTS.items():
            with self.subTest(agent=agent):
                instructions = self.home / instructions_name
                changed = installer.install(self.home, [agent])["changed"]
                self.assertIn(str(instructions), changed)
                block = instructions.read_text().split("-coordination:start -->")[1]
                self.assertIn(
                    "Access other machines only through their configured Rex "
                    "connection, never SSH.",
                    block.split("-coordination:end -->")[0],
                )
                self.assertEqual(installer.install(self.home, [agent])["changed"], [])

    def test_a_mere_mention_of_the_old_block_name_is_left_alone(self) -> None:
        original = "\n\nState lives in ~/.local/state/rex-visible.\n"
        for agent, (_, instructions_name) in HOSTS.items():
            with self.subTest(agent=agent):
                instructions = self.home / instructions_name
                instructions.parent.mkdir(exist_ok=True)
                instructions.write_text(original)
                installer.install(self.home, [agent])
                text = instructions.read_text()
                self.assertTrue(text.startswith(original), repr(text[:80]))

    def test_a_start_marker_without_an_end_marker_is_left_alone(self) -> None:
        original = "\n\n<!-- rex-visible:start -->\nHalf a block.\n"
        for agent, (_, instructions_name) in HOSTS.items():
            with self.subTest(agent=agent):
                instructions = self.home / instructions_name
                instructions.parent.mkdir(exist_ok=True)
                instructions.write_text(original)
                installer.install(self.home, [agent])
                text = instructions.read_text()
                self.assertTrue(text.startswith(original), repr(text[:80]))


class InstalledHookTests(unittest.TestCase):
    def test_no_installed_hook_opens_a_rex_tab_or_denies_bash(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            with patch.object(installer, "claude_code_warning", return_value=""):
                installer.install(home, ["claude-code"])
            log = home / "rex.log"
            fake = home / "bin/rex"
            fake.parent.mkdir()
            fake.write_text(f'#!/bin/sh\necho "$@" >> {shlex.quote(str(log))}\n')
            fake.chmod(0o755)
            environment = {
                "HOME": str(home),
                "PATH": os.pathsep.join([str(fake.parent), os.environ["PATH"]]),
                "UV_PYTHON": sys.executable,
                "UV_CACHE_DIR": str(home / "uv-cache"),
            }
            settings = json.loads((home / ".claude/settings.json").read_text())
            session = "11111111-2222-3333-4444-555555555555"
            ran = 0
            for event in ("SessionStart", "UserPromptSubmit", "PreToolUse"):
                for entry in settings["hooks"].get(event, []):
                    for handler in entry["hooks"]:
                        payload = {
                            "hook_event_name": event,
                            "session_id": session,
                            "cwd": str(home),
                            "tool_name": "Bash",
                            "tool_input": {"command": "terraform apply"},
                        }
                        result = subprocess.run(
                            handler["command"],
                            shell=True,
                            input=json.dumps(payload),
                            env=environment,
                            cwd=home,
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        ran += 1
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertNotIn("deny", result.stdout, handler["command"])
            self.assertGreater(ran, 3)
            calls = log.read_text() if log.exists() else ""
            for verb in ("window", "split", "new"):
                self.assertNotIn(verb, calls.split())


if __name__ == "__main__":
    unittest.main()
