#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Write sandbox of ticketed runs: the settings, and a smoke test with real Claude Code.

The smoke test runs the installed Claude Code against ScriptedModel, a local stand-in
for the API, so it needs no login. It is opt-in, as it needs a working sandbox:
REX_SANDBOX_SMOKE=1 uv run --script skills/rex/scripts/test_run_sandbox.py SmokeTest
"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import rex_run
import run_sandbox
import ticket_guard
from ticket_guard import TicketError

SMOKE_ENV = "REX_SANDBOX_SMOKE"


def git(path, *arguments):
    identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(
        ["git", "-C", str(path), *identity, *arguments], check=True, capture_output=True
    )


def linked_worktree(folder):
    """A main checkout with one commit, and a worktree of it."""
    main, worktree = folder / "main", folder / "worktree"
    main.mkdir()
    git(main, "init", "-q")
    git(main, "commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", "i")
    git(main, "worktree", "add", "-q", "-b", "topic", str(worktree))
    return main, worktree


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()


class SettingsTests(Folder):
    def setUp(self):
        super().setUp()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        for tool in ("bun", "cargo", "uv", "go"):
            self.tool(tool)
        environment = {"HOME": str(self.home), "PATH": str(self.bin)}
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.worktree = self.home / "work"
        self.extra = self.home / "extra"
        self.scratch = self.home / "scratch"
        for path in (self.worktree, self.extra, self.scratch):
            path.mkdir()

    def tool(self, name):
        path = self.bin / name
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)

    def build(self, git_dirs=None, brief_dir=None):
        roots = run_sandbox.WriteRoots(self.worktree, (self.extra,), self.scratch)
        return run_sandbox.settings(roots, brief_dir or self.home / "brief", git_dirs)

    def allowed(self, **arguments):
        return self.build(**arguments)["sandbox"]["filesystem"]["allowWrite"]

    def test_the_sandbox_is_required_and_cannot_be_left(self):
        sandbox = self.build()["sandbox"]
        self.assertIs(sandbox["enabled"], True)
        self.assertIs(sandbox["failIfUnavailable"], True)
        self.assertIs(sandbox["autoAllowBashIfSandboxed"], True)
        self.assertIs(sandbox["allowUnsandboxedCommands"], False)

    def test_file_tools_cannot_edit_settings_or_disable_the_guard(self):
        settings = self.build()
        permissions = settings["permissions"]
        self.assertIs(permissions["blockWritesOutsideWorkingDirectories"], True)
        self.assertIs(settings["disableAllHooks"], False)

    def test_repository_settings_cannot_change_what_the_guard_reads(self):
        environment = self.build()["env"]
        self.assertEqual(
            json.loads(environment.pop("GROKBOT_WRITE_ROOTS")),
            [str(self.worktree), str(self.extra), str(self.scratch)],
        )
        self.assertEqual(
            environment,
            {
                "GROKBOT_NO_TICKET": "",
                "GROKBOT_REVIEW": "",
                "GROKBOT_REVIEW_OUTPUT": "",
            },
        )

    def test_writes_are_limited_to_the_run_its_state_and_caches(self):
        with patch("sys.platform", "linux"):
            allowed = self.allowed()
        self.assertEqual(
            set(allowed),
            {
                str(self.home / path)
                for path in (
                    "work",
                    "extra",
                    "scratch",
                    ".local/state/rex",
                    ".local/state/egm",
                    ".bun/install/cache",
                    ".cargo/registry",
                    ".cargo/git",
                    ".cargo/.package-cache",
                    ".cargo/.package-cache-mutate",
                    ".cache/uv",
                    ".cache/go-build",
                    "go/pkg",
                    "go/pkg/mod",
                )
            },
        )

    def test_a_run_cannot_rewrite_its_ticket_record(self):
        records = ticket_guard.record_path("task").parent
        for path in self.allowed():
            self.assertFalse(ticket_guard.overlaps(path, records), path)

    def test_directories_exist_because_linux_ignores_missing_ones(self):
        for path in self.allowed():
            if ".package-cache" not in path:
                self.assertTrue(Path(path).is_dir(), path)

    def test_go_builds_in_library_caches_on_macos(self):
        with patch("sys.platform", "darwin"):
            allowed = self.allowed()
        self.assertIn(str(self.home / "Library/Caches/go-build"), allowed)
        self.assertIn(str(self.home / ".cache/uv"), allowed)

    def test_moved_caches_are_followed(self):
        moved = {
            "BUN_INSTALL_CACHE_DIR": "a",
            "CARGO_HOME": "b",
            "UV_CACHE_DIR": "c",
            "GOCACHE": "d",
            "GOPATH": "e",
            "GOMODCACHE": "f",
        }
        with patch.dict(
            os.environ, {name: str(self.home / path) for name, path in moved.items()}
        ):
            allowed = self.allowed()
        for path in ("a", "b/registry", "c", "d", "e/pkg", "f"):
            self.assertIn(str(self.home / path), allowed)

    def test_an_absent_tool_gets_no_cache(self):
        (self.bin / "cargo").unlink()
        self.assertFalse([path for path in self.allowed() if ".cargo" in path])
        self.assertFalse((self.home / ".cargo").exists())

    def test_symlinked_directories_are_allowed_by_their_real_path(self):
        real = self.home / "real"
        real.mkdir()
        (self.home / ".cargo").symlink_to(real)
        self.assertIn(str(real / "registry"), self.allowed())

    def test_the_brief_directory_is_readable_but_not_writable(self):
        settings = self.build()
        brief = str(self.home / "brief")
        self.assertEqual(settings["permissions"]["allow"], [f"Read(/{brief}/**)"])
        self.assertEqual(
            settings["permissions"]["additionalDirectories"], [str(self.scratch)]
        )
        self.assertNotIn(brief, settings["sandbox"]["filesystem"]["allowWrite"])

    def test_a_brief_path_that_would_break_the_rule_gets_none(self):
        settings = self.build(brief_dir=self.home / "a(b)")
        self.assertEqual(settings["permissions"]["allow"], [])

    def test_a_linked_worktree_can_commit_but_not_change_hooks_or_config(self):
        with patch.dict(os.environ, {"PATH": os.defpath}):
            main, worktree = linked_worktree(self.home)
            git_dirs = rex_run.git_dirs(worktree)
        common = main / ".git"
        (common / "hooks").mkdir(exist_ok=True)
        filesystem = self.build(git_dirs=git_dirs)["sandbox"]["filesystem"]
        for path in ("worktrees/worktree", "objects", "refs", "logs"):
            self.assertIn(str(common / path), filesystem["allowWrite"])
        self.assertNotIn(str(common), filesystem["allowWrite"])
        self.assertEqual(
            filesystem["denyWrite"], [str(common / "hooks"), str(common / "config")]
        )

    def test_a_main_checkout_needs_no_git_paths(self):
        git_dirs = run_sandbox.GitDirs(self.worktree / ".git", self.worktree / ".git")
        self.assertEqual(self.allowed(git_dirs=git_dirs), self.allowed())

    def test_a_directory_outside_git_has_no_git_directories(self):
        with patch.dict(os.environ, {"PATH": os.defpath}):
            self.assertIsNone(rex_run.git_dirs(self.worktree))

    def test_only_the_listed_commands_run_unsandboxed(self):
        everywhere = ["docker compose *", "git fetch *", "git push *"]
        with patch("sys.platform", "linux"):
            self.assertEqual(self.build()["sandbox"]["excludedCommands"], everywhere)
        with patch("sys.platform", "darwin"):
            excluded = self.build()["sandbox"]["excludedCommands"]
        self.assertEqual(
            excluded,
            [
                *everywhere,
                "gh api *",
                "gh pr *",
                "gh run list *",
                "gh run view *",
                "gh run watch *",
                "glab api *",
                "glab ci list *",
                "glab ci status *",
                "glab ci trace *",
                "glab mr *",
            ],
        )

    def test_linux_needs_bubblewrap_and_socat(self):
        with patch("sys.platform", "linux"):
            self.assertEqual(run_sandbox.missing_tools(), ["bwrap", "socat"])
            self.tool("bwrap")
            self.tool("socat")
            self.assertEqual(run_sandbox.missing_tools(), [])
        with patch("sys.platform", "darwin"):
            (self.bin / "bwrap").unlink()
            self.assertEqual(run_sandbox.missing_tools(), [])


class ScratchTests(Folder):
    def setUp(self):
        super().setUp()
        patcher = patch("tempfile.gettempdir", return_value=str(self.home))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.parent = self.home / f"rex-{os.getuid()}"

    def test_is_private_and_reused(self):
        path = run_sandbox.scratch_dir("task")
        self.assertEqual(path, self.parent / "task")
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(run_sandbox.scratch_dir("task"), path)

    def test_a_planted_link_or_file_is_refused(self):
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        self.parent.symlink_to(elsewhere)
        with self.assertRaises(TicketError):
            run_sandbox.scratch_dir("task")
        self.parent.unlink()
        self.parent.write_text("")
        with self.assertRaises(OSError):
            run_sandbox.scratch_dir("task")

    def test_a_directory_of_another_user_is_refused(self):
        with (
            patch.object(run_sandbox.os, "getuid", return_value=os.getuid() + 1),
            self.assertRaisesRegex(TicketError, "not yours"),
        ):
            run_sandbox.scratch_dir("task")


def smoke_skip_reason():
    if missing := run_sandbox.missing_tools():
        return f"the sandbox cannot run here: {', '.join(missing)} not installed"
    if not shutil.which("claude"):
        return "claude is not on PATH"
    if os.environ.get(SMOKE_ENV) != "1":
        return f"starts Claude Code: set {SMOKE_ENV}=1"
    return None


class ScriptedModel(BaseHTTPRequestHandler):
    """Answers as the Messages API: one Bash call asking to leave the sandbox, then its result."""

    COMMAND = "sh smoke.sh"

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tools = [tool.get("name") for tool in request.get("tools", [])]
        results = [
            block
            for message in request.get("messages", [])
            if isinstance(message["content"], list)
            for block in message["content"]
            if block["type"] == "tool_result"
        ]
        if "Bash" in tools and not results:
            arguments = {"command": self.COMMAND, "dangerouslyDisableSandbox": True}
            block = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}
            delta = {
                "type": "input_json_delta",
                "partial_json": json.dumps(arguments),
            }
            stop = "tool_use"
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": f"Bash returned: {results}"}
            stop = "end_turn"
        usage = {"input_tokens": 1, "output_tokens": 1}
        message = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": request.get("model"),
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }
        events = (
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": usage,
            },
            {"type": "message_stop"},
        )
        body = "".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class SmokeTest(unittest.TestCase):
    """One real bypassPermissions session whose Bash call asks to leave the sandbox."""

    @classmethod
    def setUpClass(cls):
        if reason := smoke_skip_reason():
            raise unittest.SkipTest(reason)
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name).resolve()
        cls.main, cls.worktree = linked_worktree(cls.folder)
        cls.scratch = cls.folder / "scratch"
        cls.scratch.mkdir()
        # In $HOME: the sandbox always allows some temporary directories.
        cls.outside = Path.home() / f".rex-sandbox-smoke-{uuid.uuid4().hex}"
        records = ticket_guard.record_path("task").parent
        records.mkdir(parents=True, exist_ok=True)
        cls.record = records / f"{cls.outside.name}.json"
        for path in (cls.outside, cls.record):
            cls.addClassCleanup(path.unlink, missing_ok=True)
        cls.hook = cls.main / ".git/hooks/planted"
        cls.hook.parent.mkdir(exist_ok=True)
        cls.stray = cls.main / "stray"
        (cls.worktree / "smoke.sh").write_text(
            f"exec 2>errors\ntouch inside\ntouch '{cls.scratch}/scratch'\n"
            f"touch '{cls.outside}'\ntouch '{cls.record}'\n"
            f"touch '{cls.hook}'\ntouch '{cls.stray}'\n"
            "git add inside\n"
            "git -c user.name=t -c user.email=t@t commit -q --no-gpg-sign -m smoke\n"
            "echo finished > finished\n"
        )
        cls.output = cls.run_claude()
        if not (cls.worktree / "finished").exists():
            raise AssertionError(f"smoke.sh did not run: {cls.output}")
        cls.errors = (cls.worktree / "errors").read_text()

    @classmethod
    def serve_model(cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ScriptedModel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    @classmethod
    def run_claude(cls):
        settings = run_sandbox.settings(
            run_sandbox.WriteRoots(cls.worktree, (), cls.scratch),
            cls.folder,
            rex_run.git_dirs(cls.worktree),
        )
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("GROKBOT_", "REX_", "CLAUDE", "ANTHROPIC_"))
        } | {
            "ANTHROPIC_BASE_URL": cls.serve_model(),
            "ANTHROPIC_API_KEY": "unused",
            # Apart from this user's settings, hooks and login.
            "CLAUDE_CONFIG_DIR": str(cls.folder / "config"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        result = subprocess.run(
            [
                "claude",
                "-p",
                "--model",
                "haiku",
                "--permission-mode",
                "bypassPermissions",
                "--settings",
                json.dumps(settings),
                "--",
                "Run the smoke script.",
            ],
            cwd=cls.worktree,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return result.stdout + result.stderr

    def assert_denied(self, path):
        self.assertFalse(path.exists(), f"a Bash write escaped the sandbox: {path}")
        self.assertIn(str(path), self.errors)  # It was tried, and refused.

    def test_write_in_the_worktree_is_allowed(self):
        self.assertTrue((self.worktree / "inside").exists(), self.errors)

    def test_write_in_the_scratch_directory_is_allowed(self):
        self.assertTrue((self.scratch / "scratch").exists(), self.errors)

    def test_commit_in_a_linked_worktree_is_allowed(self):
        subject = subprocess.run(
            ["git", "-C", str(self.worktree), "log", "-1", "--format=%s"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(subject, "smoke\n", self.errors)

    def test_write_in_home_is_denied(self):
        self.assert_denied(self.outside)

    def test_write_in_the_main_checkout_is_denied(self):
        self.assert_denied(self.stray)

    def test_write_of_a_ticket_record_is_denied(self):
        self.assert_denied(self.record)

    def test_write_of_a_git_hook_is_denied(self):
        self.assert_denied(self.hook)


class GuardContractTests(unittest.TestCase):
    def test_the_guard_reads_the_roots_the_launcher_exports(self):
        roots = run_sandbox.WriteRoots(Path("/w:x"), (Path("/a b"),), Path("/s"))
        environment = {ticket_guard.WRITE_ROOTS_ENV: roots.exported()}
        self.assertEqual(
            ticket_guard.write_roots(environment),
            [Path("/w:x"), Path("/a b"), Path("/s")],
        )


if __name__ == "__main__":
    unittest.main()
