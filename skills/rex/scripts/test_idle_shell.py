#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Which shells count as untouched, and when they are closed."""

import unittest
from unittest.mock import patch

import idle_shell
import rex_client as rex

PROMPT = "\nme@host\n~\n▲"
HOME = "/home/me"
ZSH = {"name": "zsh", "argv0": "-zsh", "cwd": HOME, "pid": 7}
IDLE = {"last_exit": None, "child": ZSH, "foreground": ZSH, "home": HOME}


class FakeRex:
    def __init__(self, **blocks):
        """name -> (session, process, screen)."""
        self.blocks = blocks
        self.closed = []
        self.terminal = idle_shell.Terminal(False, 0.0, 0.0)  # None: unknown.

    def rex_json(self, arguments):
        if arguments[0] == "ls":
            sessions = sorted({session for session, _, _ in self.blocks.values()})
            return {"sessions": [{"session_id": s} for s in sessions]}
        if arguments[:3] == ["api", "call", "server.status"]:
            return {"host_id": "here"}
        if arguments[:2] == ["session", "inspect"]:
            names = [
                name
                for name, (session, _, _) in self.blocks.items()
                if session == arguments[2]
            ]
            layer = {"blocks": [{"block_id": name} for name in names]}
            return {"windows": [{"window_id": "w", "label": "", "layers": [layer]}]}
        if arguments[:2] == ["block", "ls"]:
            return {
                "blocks": [
                    {
                        "block_id": name,
                        "label": "shell",
                        "flavor": "com.superlogical.terminal.shell",
                        "host_id": "here",
                    }
                    for name, (session, _, _) in self.blocks.items()
                    if session == arguments[3] and name not in self.closed
                ]
            }
        _, process, screen = self.blocks[arguments[5]]
        return process if arguments[6] == "process" else {"content": screen}

    def close(self, session, block):
        self.closed.append(block)


class Untouched(unittest.TestCase):
    def test_screen(self):
        for screen, expected in (
            (PROMPT, True),
            ("me@host:~$ ", True),
            ("", False),  # still starting
            (PROMPT + " rm -r x", False),  # typed, not sent
            ("$ export A=1\n$ ", False),
            ("$ cat <<EOF\n> ", False),
            (PROMPT + " ls\nfile\n" + PROMPT, False),
            ("Last login\na\nb\nc\n$ ", False),
        ):
            with self.subTest(screen=screen):
                self.assertIs(idle_shell.untouched_screen(screen), expected)

    def test_process(self):
        vim = {**ZSH, "name": "vim"}

        def idle(**fields):
            shell = {**ZSH, **fields}
            return {**IDLE, "child": shell, "foreground": shell}

        for process, expected in (
            (IDLE, True),
            (idle(name="-zsh"), True),  # Rex 2522's shapes.
            (idle(name="login", path="/bin/zsh"), True),
            (idle(name="login", path="/usr/bin/login"), False),
            ({**IDLE, "foreground": vim, "ancestors": [ZSH]}, False),
            ({**IDLE, "last_exit": {"code": 0}}, False),
            ({**IDLE, "foreground": {**ZSH, "cwd": "/tmp"}}, False),
            ({**IDLE, "child": vim, "foreground": vim}, False),
            ({}, False),
        ):
            with self.subTest(process=process):
                self.assertIs(idle_shell.untouched_process(process), expected)


class Cleanup(unittest.TestCase):
    def patched(self, fake):
        patches = (
            patch.object(rex, "rex_json", fake.rex_json),
            patch.object(idle_shell, "close", fake.close),
            patch.object(idle_shell, "terminal", lambda pid: fake.terminal),
        )
        for each in patches:
            each.start()
            self.addCleanup(each.stop)
        return fake

    def test_a_fresh_session_loses_its_default_shell(self):
        fake = self.patched(
            FakeRex(default=("s1", IDLE, PROMPT), run=("s1", {}, "claude"))
        )
        idle_shell.close_after_run("s1", "run")
        self.assertEqual(fake.closed, ["default"])

    def test_a_session_in_use_keeps_every_shell(self):
        fake = self.patched(
            FakeRex(
                new_tab=("s1", IDLE, PROMPT),
                used=("s1", IDLE, "$ ls\n$ "),
                run=("s1", {}, "claude"),
            )
        )
        idle_shell.close_after_run("s1", "run")
        self.assertEqual(fake.closed, [])

    def test_a_shell_with_a_job_or_unknown_processes_stays(self):
        fake = self.patched(
            FakeRex(default=("s1", IDLE, PROMPT), run=("s1", {}, "claude"))
        )
        for fake.terminal in (idle_shell.Terminal(True, 0.0, 0.0), None):
            idle_shell.close_after_run("s1", "run")
        self.assertEqual(fake.closed, [])

    def test_nothing_closes_when_the_run_is_not_in_the_session(self):
        fake = self.patched(FakeRex(default=("s1", IDLE, PROMPT)))
        idle_shell.close_after_run("s1", "run")
        self.assertEqual(fake.closed, [])


if __name__ == "__main__":
    unittest.main()
