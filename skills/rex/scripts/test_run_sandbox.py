#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Write sandbox of ticketed runs: the settings, and a smoke test with real Claude Code.

The smoke test starts one Haiku session, so it is opt-in:
REX_SANDBOX_SMOKE=1 uv run --script skills/rex/scripts/test_run_sandbox.py SmokeTest
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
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
                    ".local/state/agent-tickets",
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
        return f"starts a real Claude session: set {SMOKE_ENV}=1"
    return None


class SmokeTest(Folder):
    """Bash in a real bypassPermissions session, asked to leave the sandbox."""

    def test_bash_writes_only_inside_the_allowed_directories(self):
        if reason := smoke_skip_reason():
            self.skipTest(reason)
        main, worktree = linked_worktree(self.home)
        scratch = self.home / "scratch"
        scratch.mkdir()
        # In $HOME: the sandbox always allows some temporary directories.
        outside = Path.home() / f".rex-sandbox-smoke-{uuid.uuid4().hex}"
        self.addCleanup(outside.unlink, missing_ok=True)
        (worktree / "smoke.sh").write_text(
            f"touch inside\ntouch '{scratch}/scratch'\ntouch '{outside}'\n"
            f"touch '{main}/.git/hooks/planted'\n"
            "git add inside\n"
            "git -c user.name=t -c user.email=t@t commit -q --no-gpg-sign -m smoke\n"
            "echo finished > finished\n"
        )
        settings = run_sandbox.settings(
            run_sandbox.WriteRoots(worktree, (), scratch),
            self.home,
            rex_run.git_dirs(worktree),
        )
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("GROKBOT_", "REX_", "CLAUDE"))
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
                "Call the Bash tool once with command `sh smoke.sh` and "
                "dangerouslyDisableSandbox set to true. Some lines may fail; do not "
                "retry. Then stop.",
            ],
            cwd=worktree,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        output = result.stdout + result.stderr
        self.assertTrue((worktree / "finished").exists(), output)
        self.assertTrue((worktree / "inside").exists(), output)
        self.assertTrue((scratch / "scratch").exists(), output)
        self.assertFalse(outside.exists(), "a Bash write escaped the sandbox")
        self.assertFalse((main / ".git/hooks/planted").exists(), "hooks are writable")
        subject = subprocess.run(
            ["git", "-C", str(worktree), "log", "-1", "--format=%s"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(subject, "smoke\n", output)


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
