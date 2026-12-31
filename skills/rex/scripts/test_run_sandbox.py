#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Write sandbox of ticketed runs: the settings, and a smoke test with real Claude Code.

The smoke test runs the installed Claude Code against ScriptedModel, a local stand-in
for the API, so it needs no login. It is opt-in, as it needs a working sandbox:
REX_SANDBOX_SMOKE=1 uv run --script skills/rex/scripts/test_run_sandbox.py SmokeTest ReviewSmokeTest
"""

import json
import os
import re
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


class SettingsCase(Folder):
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
        self.run_dir = self.home / ".local/state/egm/task"
        self.state = self.home / "state"
        for path in (
            self.worktree,
            self.extra,
            self.scratch,
            self.run_dir,
            self.state,
        ):
            path.mkdir(parents=True)
        for item in (
            patch.object(run_sandbox.rex, "STATE", self.state),
            # Apart from the roots, which are in this machine's real one.
            patch("tempfile.gettempdir", return_value=str(self.home / "user-temp")),
        ):
            item.start()
            self.addCleanup(item.stop)

    def tool(self, name):
        path = self.bin / name
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)


class SettingsTests(SettingsCase):
    def build(self, git_dirs=None, brief_dir=None, added=()):
        roots = run_sandbox.WriteRoots(
            self.worktree, (self.extra,), self.run_dir, self.scratch
        )
        return run_sandbox.settings(
            roots, brief_dir or self.home / "brief", git_dirs, added
        )

    def denied(self, **arguments):
        return self.build(**arguments)["sandbox"]["filesystem"]["denyWrite"]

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
            [
                str(self.worktree),
                str(self.extra),
                str(self.run_dir),
                str(self.scratch),
            ],
        )
        self.assertEqual(
            {k: v for k, v in environment.items() if k.startswith("GROKBOT_")},
            {
                "GROKBOT_GUARDED_PATHS": "[]",
                "GROKBOT_NO_TICKET": "",
                "GROKBOT_REVIEW": "",
                "GROKBOT_REVIEW_OUTPUT": "",
                "GROKBOT_RUN_DIR": str(self.run_dir),
            },
        )

    def test_temporary_files_and_tools_go_to_the_scratch_directory(self):
        environment = self.build()["env"]
        # All three: with only one, Claude Code keeps using the shared directory.
        for name in ("TMPDIR", "CLAUDE_CODE_TMPDIR", "CLAUDE_TMPDIR"):
            self.assertEqual(environment[name], str(self.scratch))
        for name in (
            "UV_TOOL_DIR",
            "UV_TOOL_BIN_DIR",
            "UV_CACHE_DIR",
            "BUN_INSTALL_CACHE_DIR",
            "CARGO_HOME",
            "GOCACHE",
            "GOMODCACHE",
            "GOPATH",
            "npm_config_cache",
        ):
            path = Path(environment[name])
            self.assertTrue(path.is_relative_to(self.scratch), name)

    def test_tools_do_not_install_or_update_themselves(self):
        environment = self.build()["env"]
        expected = {
            "RUSTUP_AUTO_INSTALL": "0",
            "UV_PYTHON_DOWNLOADS": "manual",
            "GOTOOLCHAIN": "local",
            "HOMEBREW_NO_AUTO_UPDATE": "1",
        }
        self.assertEqual(expected, {name: environment[name] for name in expected})

    def test_global_tool_directories_are_denied(self):
        self.tool("npm")
        with patch("sys.platform", "darwin"):
            denied = self.denied()
        for path in (
            ".rustup",
            ".cargo/bin",
            ".bun/bin",
            ".bun/install/global",
            ".local/bin",
            ".local/share/uv",
            "go/bin",
            "bin",  # npm's prefix is the parent of its bin.
            "lib/node_modules",
        ):
            self.assertIn(str(self.home / path), denied)

    def test_moved_tool_directories_are_denied(self):
        moved = {
            "RUSTUP_HOME": "a",
            "CARGO_HOME": "b",
            "BUN_INSTALL": "c",
            "GOBIN": "d",
        }
        with (
            patch.dict(
                os.environ,
                {name: str(self.home / path) for name, path in moved.items()},
            ),
            patch("sys.platform", "darwin"),
        ):
            denied = self.denied()
        for path in ("a", "b/bin", "c/bin", "d"):
            self.assertIn(str(self.home / path), denied)

    def test_shared_temporary_directories_are_denied(self):
        with patch("sys.platform", "darwin"):
            denied = self.denied()
        temporary = Path("/tmp").resolve()
        for path in (
            temporary / "claude",
            temporary / f"claude-{os.getuid()}",
            Path("/var/tmp").resolve(),
            self.home / "user-temp",
        ):
            self.assertIn(str(path), denied)

    def test_a_shared_directory_holding_a_root_is_not_denied(self):
        # Denied paths win over allowed ones, so the root would be lost.
        with (
            patch("tempfile.gettempdir", return_value=str(self.home)),
            patch("sys.platform", "darwin"),
        ):
            self.assertNotIn(str(self.home), self.denied())

    def test_linux_denies_only_paths_that_exist(self):
        # bubblewrap would leave an empty file at the others.
        with patch("sys.platform", "linux"):
            self.assertNotIn(str(self.home / ".rustup"), self.denied())
            (self.home / ".rustup").mkdir()
            self.assertIn(str(self.home / ".rustup"), self.denied())

    def test_a_run_cannot_write_its_own_settings_file(self):
        self.assertIn(str(self.state), self.denied())
        for path in self.allowed():
            self.assertFalse(ticket_guard.overlaps(path, self.state), path)

    def test_git_ignores_the_placeholders_and_keeps_the_users_excludes(self):
        own = self.repository_git_dir()
        mine = self.home / "mine"
        mine.write_text("*.log")
        environment = self.build(git_dirs=run_sandbox.GitDirs(own, own, mine))["env"]
        config = self.git_config(environment)
        lines = Path(config["core.excludesFile"]).read_text().splitlines()
        self.assertEqual(lines[0], "*.log")
        for name in ("/.claude", "/.codex", "/.mcp.json"):
            self.assertIn(name, lines)

    def test_protected_files_of_the_worktree_are_denied(self):
        with patch("sys.platform", "darwin"):
            environment, denied = self.build()["env"], self.denied()
        for name in (".mcp.json", ".gitmodules", ".claude"):
            for directory in (self.worktree, self.extra):
                self.assertIn(str(directory / name), denied)
        self.assertNotIn("GIT_CONFIG_COUNT", environment)

    def test_what_a_link_in_a_config_directory_points_at_is_denied(self):
        (self.worktree / ".claude").mkdir()
        (self.worktree / "shared").mkdir()
        (self.worktree / ".claude/skills").symlink_to("../shared")
        environment = self.build()["env"]
        self.assertTrue(
            self.refused(environment, str(self.worktree / "shared/a/SKILL.md"))
        )

    def test_instruction_files_are_denied_to_bash_at_any_depth(self):
        nested = self.worktree / "a/b"
        nested.mkdir(parents=True)
        (nested / "agents.MD").write_text("rules")
        (self.worktree / "a/.git").mkdir()  # Planted: it hides nothing.
        (self.worktree / "node_modules/x").mkdir(parents=True)
        (self.worktree / "node_modules/x/CLAUDE.md").write_text("theirs")
        with patch("sys.platform", "darwin"):
            denied = self.denied()
        for directory in (self.worktree, self.extra):
            for name in ("CLAUDE.md", "AGENTS.md", "CLAUDE.local.md"):
                self.assertIn(str(directory / name), denied)
            # New ones, at any depth and in any case.
            self.assertIn(
                f"{directory}/**/[Cc][Ll][Aa][Uu][Dd][Ee].[Ll][Oo][Cc][Aa][Ll].[Mm][Dd]",
                denied,
            )
            self.assertIn(f"{directory}/**/[Cc][Ll][Aa][Uu][Dd][Ee].[Mm][Dd]", denied)
            self.assertIn(f"{directory}/**/[Aa][Gg][Ee][Nn][Tt][Ss].[Mm][Dd]", denied)
        self.assertIn(str(nested / "agents.MD"), denied)
        self.assertNotIn(str(self.worktree / "node_modules/x/CLAUDE.md"), denied)
        # Linux drops write globs, so only what exists is denied there.
        with patch("sys.platform", "linux"):
            denied = self.denied()
        self.assertIn(str(nested / "agents.MD"), denied)
        self.assertFalse([path for path in denied if "**" in path])

    def test_a_separate_git_directory_has_its_hooks_and_config_denied(self):
        worktree = self.home / "separate"
        data = worktree / ".gitdata"
        worktree.mkdir()
        with patch.dict(os.environ, {"PATH": os.defpath}):
            git(worktree, "init", "-q", f"--separate-git-dir={data}")
            found = rex_run.git_dirs(worktree)
        roots = run_sandbox.WriteRoots(worktree, (), self.run_dir, self.scratch)
        settings = run_sandbox.settings(roots, self.home / "brief", found)
        for name in ("hooks", "config"):
            self.assertIn(
                str(data / name), settings["sandbox"]["filesystem"]["denyWrite"]
            )
        # commondir would name other hooks and another config.
        for name in ("hooks/pre-push", "config", "commondir"):
            event = {
                "tool_name": "Write",
                "tool_input": {"file_path": str(data / name)},
            }
            refusal = ticket_guard.root_refusal(event, settings["env"])
            self.assertIn("git", refusal or "")

    def refused(self, environment, name):
        event = {"tool_name": "Write", "tool_input": {"file_path": name}}
        return ticket_guard.root_refusal(event, environment) is not None

    def test_config_directories_are_denied_to_bash_at_any_depth(self):
        (self.worktree / "a/.Claude/rules").mkdir(parents=True)
        (self.worktree / "a/.Claude/rules/x.md").write_text("rules")
        with patch("sys.platform", "darwin"):
            denied = self.denied()
        for directory in (self.worktree, self.extra):
            for name in (".claude", ".codex"):
                self.assertIn(str(directory / name), denied)
            for pattern in ("[Cc][Ll][Aa][Uu][Dd][Ee]", "[Cc][Oo][Dd][Ee][Xx]"):
                self.assertIn(f"{directory}/**/.{pattern}", denied)
                self.assertIn(f"{directory}/**/.{pattern}/**", denied)
        # The whole directory, where one exists: Linux drops the patterns.
        with patch("sys.platform", "linux"):
            self.assertIn(str(self.worktree / "a/.Claude"), self.denied())

    def test_imported_files_are_denied_to_both_tools(self):
        docs = self.worktree / "docs"
        docs.mkdir()
        (docs / "style.md").write_text("see @more.md")
        (docs / "more.md").write_text("more")
        rules = self.worktree / ".claude/rules"
        rules.mkdir(parents=True)
        (rules / "a.md").write_text("@../../docs/from-rules.md")
        (docs / "from-rules.md").write_text("x")
        (self.worktree / "CLAUDE.md").write_text("@docs/style.md")
        settings = self.build()
        denied = settings["sandbox"]["filesystem"]["denyWrite"]
        for name in ("style.md", "more.md", "from-rules.md"):
            self.assertIn(str(docs / name), denied)
            self.assertTrue(self.refused(settings["env"], str(docs / name)), name)
        self.assertFalse(self.refused(settings["env"], str(docs / "other.md")))

    def test_an_import_in_code_is_not_one(self):
        (self.worktree / "CLAUDE.md").write_text(
            "`@a` ``@b `x` ``\n```sh\nnpm i @types/node\n```\n~~~~\n@c\n~~~\n@d\n"
            "~~~~\nme@example.com @@e @{f}\n"
        )
        found = run_sandbox.find_imports(self.worktree)
        self.assertEqual((found.files, found.unresolved), ([], []))
        # A fence in a comment opens nothing, so what follows is still imported.
        (self.worktree / "real.md").write_text("x")
        (self.worktree / "CLAUDE.md").write_text("<!--\n```\n-->\n@real.md\n")
        found = run_sandbox.find_imports(self.worktree)
        self.assertEqual(found.files, [self.worktree / "real.md"])

    def test_a_file_named_in_code_is_protected_and_refuses_nothing(self):
        outside = self.home / "outside.md"
        outside.write_text("x")
        names = ("a.md", "b.md", "c.md", "d.md", "e.md")
        for name in names:
            (self.worktree / name).write_text("x")
        # Only named in code, so what it imports refuses nothing either.
        (self.worktree / "d.md").write_text(f"@{outside} @deeper.md")
        (self.worktree / "deeper.md").write_text("x")
        (self.worktree / "CLAUDE.md").write_bytes(
            "\ufeff@e.md\n"
            "1. ```bash\n   make\n   ```\n2. Read @a.md first.\n"
            "Use `npm run\nbuild`, read @b.md then `npm test`.\n"
            f'[x](y)@c.md `@d.md` "`@{outside}`"\n'.encode()
        )
        found = run_sandbox.find_imports(self.worktree)
        self.assertEqual(
            found.files,
            sorted(self.worktree / name for name in (*names, "deeper.md")),
        )
        self.assertEqual(found.unresolved, [])

    def test_codex_overrides_and_skills_are_denied_to_both_tools(self):
        (self.worktree / "a/.Agents/skills").mkdir(parents=True)
        (self.worktree / "a/.Agents/skills/SKILL.md").write_text("x")
        (self.worktree / "a/agents.OVERRIDE.md").write_text("x")
        with patch("sys.platform", "darwin"):
            settings = self.build()
        denied = settings["sandbox"]["filesystem"]["denyWrite"]
        for name in (
            ".agents",
            "AGENTS.override.md",
            "a/.Agents",
            "a/agents.OVERRIDE.md",
        ):
            self.assertIn(str(self.worktree / name), denied)
        for name in (".agents/skills/s/SKILL.md", "b/AGENTS.override.md"):
            self.assertTrue(
                self.refused(settings["env"], str(self.worktree / name)), name
            )

    def test_only_an_at_token_that_names_a_file_is_an_import(self):
        outside = self.home / "outside.md"
        outside.write_text("x")
        (self.worktree / "folder").mkdir()
        (self.worktree / "docs").mkdir()
        (self.worktree / "docs/real.md").write_text("x")
        (self.worktree / "CLAUDE.md").write_text(
            "Uses @types/node, ask @someone, see @folder and @gone.md\n"
            f"`@{outside}` and `@x`\n@{'a' * 300} @nul\0l @~nobody-here/x\n"
            "Then @docs/real.md\n"
        )
        found = run_sandbox.find_imports(self.worktree)
        self.assertEqual(
            (found.files, found.unresolved), ([self.worktree / "docs/real.md"], [])
        )

    def test_markdown_around_an_import_is_not_part_of_its_path(self):
        names = ("a.md", "b.md", "c.md", "d.md", "e.md")
        for name in names:
            (self.worktree / name).write_text("x")
        (self.worktree / "CLAUDE.md").write_text(
            "**@a.md**. _@b.md_, [@c.md](url) @d.md<br>\n>@e.md\n"
        )
        found = run_sandbox.find_imports(self.worktree)
        self.assertEqual(found.files, [self.worktree / name for name in names])

    def test_an_import_through_a_link_protects_the_link_and_the_file(self):
        docs = self.worktree / "docs"
        docs.mkdir()
        (docs / "real.md").write_text("x")
        (self.worktree / "linked.md").symlink_to("docs/real.md")
        (self.worktree / "folder").symlink_to("docs")
        (self.worktree / "CLAUDE.md").write_text("@linked.md @folder/real.md")
        found = run_sandbox.find_imports(self.worktree)
        self.assertEqual(
            found.files,
            [docs / "real.md", self.worktree / "folder", self.worktree / "linked.md"],
        )
        self.assertEqual(found.unresolved, [])

    def test_an_import_is_protected_as_spelled_on_disk(self):
        (self.worktree / "Real.md").write_text("x")
        (self.worktree / "CLAUDE.md").write_text("@real.md")
        found = run_sandbox.find_imports(self.worktree)
        # Where case counts, real.md is no file, so no import.
        insensitive = (self.worktree / "real.md").exists()
        self.assertEqual(
            found.files, [self.worktree / "Real.md"] if insensitive else []
        )
        self.assertEqual(found.unresolved, [])

    def test_an_import_outside_or_unreadable_is_unresolved(self):
        (self.home / "outside.md").write_text("x")
        (self.worktree / "locked.md").write_text("x")
        (self.worktree / "locked.md").chmod(0)
        self.addCleanup((self.worktree / "locked.md").chmod, 0o600)
        (self.worktree / "out.md").symlink_to(self.home / "outside.md")
        (self.worktree / "CLAUDE.md").write_text("@../outside.md @locked.md @out.md")
        found = run_sandbox.find_imports(self.worktree)
        self.assertEqual(found.files, [])
        self.assertEqual(
            found.unresolved,
            [
                "CLAUDE.md: @../outside.md",
                "CLAUDE.md: @locked.md",
                "CLAUDE.md: @out.md",
            ],
        )

    def test_an_import_may_name_a_space_a_fragment_or_the_checkout_above(self):
        git_init = self.worktree / ".git"
        git_init.mkdir()
        below = self.worktree / "below"
        below.mkdir()
        (self.worktree / "my notes.md").write_text("x")
        (below / "CLAUDE.md").write_text("@../my\\ notes.md#top")
        found = run_sandbox.find_imports(below)
        self.assertEqual(found.files, [self.worktree / "my notes.md"])
        self.assertEqual(found.unresolved, [])

    def test_what_a_nested_instruction_link_points_at_is_denied(self):
        (self.worktree / "deep/docs").mkdir(parents=True)
        (self.worktree / "deep/CLAUDE.md").symlink_to("docs/rules.md")
        environment = self.build()["env"]
        target = self.worktree / "deep/docs/rules.md"
        event = {"tool_name": "Write", "tool_input": {"file_path": str(target)}}
        self.assertIsNotNone(ticket_guard.root_refusal(event, environment))
        event["tool_input"]["file_path"] = str(self.worktree / "deep/docs/other.md")
        self.assertIsNone(ticket_guard.root_refusal(event, environment))

    def test_a_checkout_that_git_cannot_read_is_refused_from_below(self):
        (self.worktree / ".git").write_text("gitdir: /nowhere\n")
        below = self.worktree / "below"
        below.mkdir()
        with patch.dict(os.environ, {"PATH": os.defpath}):
            for path in (self.worktree, below):
                with self.assertRaisesRegex(TicketError, "git cannot read"):
                    rex_run.git_dirs(path)

    def test_a_link_planted_in_scratch_is_not_written_through(self):
        own = self.repository_git_dir()
        victim = self.home / "victim"
        victim.write_text("keep")
        (self.scratch / "git-excludes").symlink_to(victim)
        self.build(git_dirs=run_sandbox.GitDirs(own, own, None))
        self.assertEqual(victim.read_text(), "keep")

    def test_a_git_directory_that_is_not_the_worktrees_is_refused(self):
        # The run can edit these files; the next launch would allow what they name.
        with patch.dict(os.environ, {"PATH": os.defpath}):
            main, worktree = linked_worktree(self.home)
            other = self.home / "other"
            other.mkdir()
            git(other, "init", "-q")
            self.worktree = worktree
            self.build(git_dirs=rex_run.git_dirs(worktree))
            commondir = main / ".git/worktrees/worktree/commondir"
            original = commondir.read_text()
            commondir.write_text(f"{other}/.git\n")
            with self.assertRaisesRegex(TicketError, "not a linked worktree"):
                self.build(git_dirs=rex_run.git_dirs(worktree))
            commondir.write_text(original)
            (worktree / ".git").write_text(f"gitdir: {other}/.git\n")
            with self.assertRaisesRegex(TicketError, "not a linked worktree"):
                self.build(git_dirs=rex_run.git_dirs(worktree))

    def test_a_linked_directory_of_the_shared_repository_is_refused(self):
        with patch.dict(os.environ, {"PATH": os.defpath}):
            main, self.worktree = linked_worktree(self.home)
            git_dirs = rex_run.git_dirs(self.worktree)
        outside = self.home / "outside"
        (main / ".git/logs").rename(outside)
        (main / ".git/logs").symlink_to(outside)
        with self.assertRaisesRegex(TicketError, "is a link"):
            self.build(git_dirs=git_dirs)

    def repository_git_dir(self):
        path = self.worktree / ".git"
        path.mkdir()
        return path

    def git_config(self, environment):
        return {
            environment[f"GIT_CONFIG_KEY_{index}"]: environment[
                f"GIT_CONFIG_VALUE_{index}"
            ]
            for index in range(int(environment["GIT_CONFIG_COUNT"]))
        }

    def test_writes_are_limited_to_the_roots(self):
        roots = [self.worktree, self.extra, self.run_dir, self.scratch]
        self.assertEqual(self.allowed(), [str(path) for path in roots])

    def test_a_run_cannot_rewrite_its_ticket_record(self):
        records = ticket_guard.record_path("task").parent
        for path in self.allowed():
            self.assertFalse(ticket_guard.overlaps(path, records), path)

    def test_the_copy_of_the_brief_is_not_writable(self):
        brief = self.run_dir / "rex-run-brief.md"
        brief.write_text("x")
        self.assertIn(str(brief), self.denied())

    def test_the_brief_directory_is_readable_but_not_writable(self):
        settings = self.build()
        brief = str(self.home / "brief")
        self.assertEqual(settings["permissions"]["allow"], [f"Read(/{brief}/**)"])
        self.assertEqual(
            settings["permissions"]["additionalDirectories"],
            [str(self.run_dir), str(self.scratch)],
        )
        self.assertNotIn(brief, settings["sandbox"]["filesystem"]["allowWrite"])

    def test_a_brief_path_that_would_break_the_rule_gets_none(self):
        settings = self.build(brief_dir=self.home / "a(b)")
        self.assertEqual(settings["permissions"]["allow"], [])

    def test_a_linked_worktree_can_commit_but_not_change_hooks_or_config(self):
        with patch.dict(os.environ, {"PATH": os.defpath}):
            main, self.worktree = linked_worktree(self.home)
            git_dirs = rex_run.git_dirs(self.worktree)
        common = main / ".git"
        (common / "hooks").mkdir(exist_ok=True)
        filesystem = self.build(git_dirs=git_dirs)["sandbox"]["filesystem"]
        for path in ("worktrees/worktree", "objects", "refs", "logs"):
            self.assertIn(str(common / path), filesystem["allowWrite"])
        self.assertNotIn(str(common), filesystem["allowWrite"])
        for name in ("hooks", "config"):
            self.assertIn(str(common / name), filesystem["denyWrite"])

    def test_hooks_and_config_of_an_added_repository_are_denied(self):
        with patch.dict(os.environ, {"PATH": os.defpath}):
            git(self.extra, "init", "-q", "--template=")
            added = rex_run.git_dirs(self.extra)
        assert added
        denied = self.denied(added=[added])
        # Created if missing: the run could otherwise make it.
        self.assertTrue((self.extra / ".git/hooks").is_dir())
        for name in ("hooks", "config"):
            self.assertIn(str(self.extra / ".git" / name), denied)

    def test_a_git_file_of_a_checkout_may_not_be_written(self):
        # Removed or redirected, the next launch would not check the protected files.
        for directory in (self.worktree, self.extra):
            (directory / ".git").write_text("gitdir: elsewhere\n")
        denied = self.denied()
        for directory in (self.worktree, self.extra):
            self.assertIn(str(directory / ".git"), denied)

    def test_a_main_checkout_needs_no_git_paths(self):
        own = self.worktree / ".git"
        own.mkdir()
        git_dirs = run_sandbox.GitDirs(own, own, self.home / "none")
        self.assertEqual(self.allowed(git_dirs=git_dirs), self.allowed())

    def test_the_user_excludes_are_found(self):
        config = self.home / ".gitconfig"
        with patch.dict(os.environ, {"PATH": os.defpath}):
            git(self.extra, "init", "-q")
            default = rex_run.git_dirs(self.extra)
            config.write_text("[core]\n\texcludesFile = ~/mine\n")
            moved = rex_run.git_dirs(self.extra)
        assert default and moved
        self.assertEqual(default.excludes, self.home / ".config/git/ignore")
        self.assertEqual(moved.excludes, self.home / "mine")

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

    def test_macos_allows_only_the_trust_service_lookups(self):
        services = ["com.apple.trustd", "com.apple.trustd.agent"]
        with patch("sys.platform", "darwin"):
            self.assertEqual(
                self.build()["sandbox"]["network"].get("allowMachLookup"), services
            )
            self.assertNotIn("UV_SYSTEM_CERTS", self.build()["env"])
        with patch("sys.platform", "linux"):
            self.assertNotIn("allowMachLookup", self.build()["sandbox"]["network"])

    def test_linux_needs_bubblewrap_and_socat(self):
        with patch("sys.platform", "linux"):
            self.assertEqual(run_sandbox.missing_tools(), ["bwrap", "socat"])
            self.tool("bwrap")
            self.tool("socat")
            self.assertEqual(run_sandbox.missing_tools(), [])
        with patch("sys.platform", "darwin"):
            (self.bin / "bwrap").unlink()
            self.assertEqual(run_sandbox.missing_tools(), [])


class ReviewSettingsTests(SettingsCase):
    """A sandboxed review writes under its output and scratch directories only."""

    def build(self, output=True, git_dirs=None):
        self.output = self.home / "output"
        self.output.mkdir(exist_ok=True)
        roots = run_sandbox.ReviewRoots(
            self.worktree,
            (self.extra,),
            self.output if output else None,
            self.scratch,
        )
        return run_sandbox.review_settings(roots, self.home / "brief", git_dirs)

    def test_only_the_output_and_scratch_directories_are_writable(self):
        settings = self.build()
        allowed = [str(self.output), str(self.scratch)]
        self.assertEqual(settings["sandbox"]["filesystem"]["allowWrite"], allowed)
        self.assertEqual(settings["permissions"]["additionalDirectories"], allowed)
        settings = self.build(output=False)
        self.assertEqual(
            settings["sandbox"]["filesystem"]["allowWrite"], [str(self.scratch)]
        )

    def test_what_is_reviewed_is_denied(self):
        # Claude Code lets Bash write in its working directories by default.
        common = self.home / "main/.git"
        common.mkdir(parents=True)
        git_dirs = run_sandbox.GitDirs(common / "worktrees/w", common, None)
        denied = self.build(git_dirs=git_dirs)["sandbox"]["filesystem"]["denyWrite"]
        for path in (self.worktree, self.extra, common, self.state):
            self.assertIn(str(path), denied)

    def test_the_sandbox_is_required_and_cannot_be_left(self):
        sandbox = self.build()["sandbox"]
        self.assertIs(sandbox["enabled"], True)
        self.assertIs(sandbox["failIfUnavailable"], True)
        self.assertIs(sandbox["allowUnsandboxedCommands"], False)

    def test_caches_go_to_the_scratch_directory(self):
        environment = self.build()["env"]
        for name in (
            "TMPDIR",
            "BUN_INSTALL_CACHE_DIR",
            "CARGO_HOME",
            "UV_CACHE_DIR",
            "GOCACHE",
            "GOMODCACHE",
        ):
            path = Path(environment[name])
            self.assertTrue(path.is_relative_to(self.scratch), name)

    def test_the_guard_still_sees_a_review(self):
        environment = self.build()["env"]
        self.assertTrue(ticket_guard.is_review(environment))
        self.assertEqual(environment["GROKBOT_REVIEW_OUTPUT"], str(self.output))
        self.assertEqual(environment["GROKBOT_NO_TICKET"], "")

    def test_only_reading_commands_leave_the_sandbox(self):
        with patch("sys.platform", "linux"):
            self.assertEqual(self.build()["sandbox"]["excludedCommands"], [])
        with patch("sys.platform", "darwin"):
            excluded = self.build()["sandbox"]["excludedCommands"]
        self.assertIn("gh pr view *", excluded)
        self.assertIn("glab mr diff *", excluded)
        for command in ("git push *", "gh pr *", "gh api *", "docker compose *"):
            self.assertNotIn(command, excluded)


class ProtectedFileTests(Folder):
    """The check after a run, outside the sandbox."""

    def setUp(self):
        super().setUp()
        environment = {"HOME": str(self.home), "PATH": os.defpath}
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.main, self.worktree = linked_worktree(self.home)
        for name, content in (
            (".mcp.json", "servers"),
            (".claude/settings.json", "{}"),
            (".vscode/a", "editor"),
            ("ordinary", "code"),
        ):
            path = self.worktree / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(content)
        (self.worktree / ".bashrc").symlink_to("ordinary")
        git(self.worktree, "add", "-f", "-A")
        git(self.worktree, "commit", "-q", "--no-gpg-sign", "-m", "files")
        self.spec = self.home / "run.integrity.json"
        self.relaunch()

    def commit(self, name, content, mode="100644"):
        """A commit of the run: the index changes, the file on disk need not."""
        sha = subprocess.run(
            ["git", "-C", str(self.worktree), "hash-object", "-w", "--stdin"],
            input=content,
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()
        # Git on macOS would otherwise change the case to that of a tracked file.
        git(
            self.worktree,
            "-c",
            "core.ignoreCase=false",
            "update-index",
            "--add",
            "--replace",
            "--cacheinfo",
            f"{mode},{sha},{name}",
        )
        self.commit_index()

    def commit_index(self):
        git(self.worktree, "commit", "-q", "--no-gpg-sign", "-m", "run")

    def relaunch(self, *added):
        run_sandbox.write_integrity_spec(
            self.spec,
            [(path, rex_run.git_dirs(path)) for path in (self.worktree, *added)],
        )

    def flagged(self):
        return run_sandbox.committed_protected_paths(self.spec)

    def test_a_commit_above_a_subdirectory_worktree_is_flagged(self):
        top = self.worktree
        self.worktree = top / "sub"
        self.worktree.mkdir()
        self.relaunch()
        self.assertEqual(self.flagged(), [])
        (top / ".mcp.json").write_text("changed")
        git(top, "commit", "-q", "--no-gpg-sign", "-am", "run")
        self.assertEqual(self.flagged(), ["../.mcp.json"])

    def reverted(self):
        return run_sandbox.reverted_protected_paths(self.spec)

    def test_ds_store_files_are_neither_removed_nor_flagged(self):
        tracked = self.worktree / ".vscode/.DS_Store"
        tracked.write_text("launch")
        git(self.worktree, "add", "-f", ".vscode/.DS_Store")
        self.commit_index()
        (self.worktree / ".claude/.DS_Store").write_text("yours")
        self.relaunch()

        # The run changes, adds and commits them.
        tracked.write_text("finder")
        (self.worktree / ".claude/.DS_Store").unlink()
        deep = self.worktree / ".claude/skills/a/b/.DS_Store"
        deep.parent.mkdir(parents=True)
        deep.write_text("finder")
        self.commit(".idea/.DS_Store", "finder")
        self.assertEqual(run_sandbox.restore_protected(self.spec), [])

        self.assertEqual(tracked.read_text(), "finder")
        self.assertEqual(deep.read_text(), "finder")
        self.assertFalse((self.worktree / ".claude/.DS_Store").exists())
        self.assertFalse((self.worktree / ".idea/.DS_Store").exists())
        self.assertEqual(self.reverted(), [])
        self.assertEqual(self.flagged(), [])

        # A link by that name is still undone.
        deep.unlink()
        deep.symlink_to(self.home)
        run_sandbox.restore_protected(self.spec)
        self.assertFalse(deep.is_symlink())
        self.assertEqual(self.reverted(), [".claude/skills/a/b/.DS_Store"])

    def quarantine(self, *directories):
        return run_sandbox.quarantined(self.home, directories or [self.worktree])

    def test_every_kind_of_committed_change_is_flagged(self):
        cases = {
            "add": (["add", "-f", ".claude/hooks/a"], [".claude/hooks/a"]),
            "delete": (["rm", "-q", "--cached", ".mcp.json"], [".mcp.json"]),
            "rename away": (["mv", ".mcp.json", "moved"], [".mcp.json"]),
            "rename onto": (["mv", "ordinary", ".zshrc"], [".zshrc"]),
            "mode": (["update-index", "--chmod=+x", ".vscode/a"], [".vscode/a"]),
        }
        (self.worktree / ".claude/hooks").mkdir()
        (self.worktree / ".claude/hooks/a").write_text("planted")
        for name, (arguments, expected) in cases.items():
            with self.subTest(name):
                git(self.worktree, *arguments)
                self.commit_index()
                self.assertEqual(self.flagged(), expected)
                git(self.worktree, "reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(self.flagged(), [])

    def test_a_committed_path_in_another_case_is_flagged(self):
        # The same file on APFS.
        self.commit(".Claude/settings.json", "planted")
        self.assertEqual(self.flagged(), [".Claude/settings.json"])

    def test_a_committed_link_in_place_of_the_settings_directory_is_flagged(self):
        self.commit("evil/settings.json", "planted")
        self.assertEqual(self.flagged(), [])
        self.commit(".claude", "evil", mode="120000")
        self.assertEqual(self.flagged(), [".claude", ".claude/settings.json"])

    def test_a_link_in_place_of_a_protected_directory_is_replaced(self):
        evil = self.worktree / "evil"
        evil.mkdir()
        (evil / "settings.json").write_text("planted")
        for name in (".claude", ".vscode"):
            shutil.rmtree(self.worktree / name)
            (self.worktree / name).symlink_to("evil")
        log = self.restore()
        self.assertFalse((self.worktree / ".claude").is_symlink())
        self.assertEqual((self.worktree / ".claude/settings.json").read_text(), "{}")
        self.assertEqual((self.worktree / ".vscode/a").read_text(), "editor")
        self.assertEqual((evil / "settings.json").read_text(), "planted")
        self.assertIn("removed .claude ", log)
        self.assertIsNone(self.quarantine())

    def test_a_directory_in_place_of_a_file_or_link_is_replaced(self):
        for name in (".mcp.json", ".bashrc"):
            (self.worktree / name).unlink()
            (self.worktree / name / "inner").mkdir(parents=True)
            (self.worktree / name / "inner/file").write_text("planted")
        self.restore()
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")
        self.assertEqual(os.readlink(self.worktree / ".bashrc"), "ordinary")

    def test_unreadable_paths_are_restored(self):
        (self.worktree / ".mcp.json").write_text("planted")
        (self.worktree / ".mcp.json").chmod(0)
        (self.worktree / ".claude/settings.json").write_text("planted")
        (self.worktree / ".claude/hooks").mkdir()
        (self.worktree / ".claude/hooks/a").write_text("planted")
        for name in (".claude/hooks", ".claude", ".vscode", "."):
            (self.worktree / name).chmod(0)
        self.assertEqual(run_sandbox.restore_protected(self.spec), [])
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")
        self.assertEqual((self.worktree / ".claude/settings.json").read_text(), "{}")
        self.assertFalse((self.worktree / ".claude/hooks/a").exists())

    def test_a_failure_is_reported_quarantined_and_does_not_stop_the_rest(self):
        (self.worktree / ".mcp.json").write_text("planted")
        (self.worktree / ".zshrc").write_text("planted")
        self.assertIsNone(self.quarantine())
        # .bashrc is a link: the first protected file that is read.
        with patch.object(run_sandbox.os, "readlink", side_effect=PermissionError):
            failed = run_sandbox.restore_protected(self.spec)
        self.assertEqual(failed, [".bashrc"])
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")
        self.assertFalse((self.worktree / ".zshrc").exists())
        self.assertIn("protected_restore_failed .bashrc", self.restore())
        for directory in (
            self.worktree,
            self.worktree / "below",
            self.home,
            Path(str(self.worktree).upper()),
        ):
            with self.subTest(directory=directory):
                self.assertIsNotNone(self.quarantine(directory))
        self.assertIsNone(self.quarantine(self.main))
        # Only a person lifts it: the restore just now succeeded.
        self.assertIsNotNone(self.quarantine())

    def test_a_worktree_that_was_moved_away_is_quarantined(self):
        self.worktree.rename(self.home / "moved")
        self.assertEqual(run_sandbox.restore_protected(self.spec), [str(self.worktree)])
        self.assertIsNotNone(self.quarantine())

    def test_an_unreadable_quarantine_marker_refuses_everything(self):
        with patch.object(run_sandbox.os, "readlink", side_effect=PermissionError):
            run_sandbox.restore_protected(self.spec)
        marker = self.quarantine()
        assert marker
        marker.write_text("{")
        self.assertEqual(self.quarantine(self.main), marker)

    def test_a_launch_on_a_linked_settings_directory_is_refused(self):
        # What it points at could be changed freely.
        (self.worktree / ".claude").rename(self.worktree / "real")
        (self.worktree / ".claude").symlink_to("real")
        with self.assertRaisesRegex(TicketError, "not a directory"):
            self.relaunch()
        git(self.worktree, "add", "-A")
        self.commit_index()
        with self.assertRaisesRegex(TicketError, "not a directory"):
            self.relaunch()

    def test_added_directories_are_restored_and_flagged_too(self):
        plain = self.home / "plain"
        plain.mkdir()
        (plain / ".mcp.json").write_text("mine")
        # Below the top of its repository: Claude Code reads the settings there too.
        added = self.main / "packages/one"
        added.mkdir(parents=True)
        (added / ".mcp.json").write_text("servers")
        git(self.main, "add", "-f", "-A")
        git(self.main, "commit", "-q", "--no-gpg-sign", "-m", "files")
        self.relaunch(plain, added)
        for directory in (plain, added):
            (directory / ".mcp.json").write_text("planted")
            (directory / ".zshrc").write_text("planted")
        git(self.main, "add", "-f", "-A")
        git(self.main, "commit", "-q", "--no-gpg-sign", "-m", "run")
        self.assertEqual(
            self.flagged(), [str(added / ".mcp.json"), str(added / ".zshrc")]
        )
        (added / ".mcp.json").write_text("not committed")
        log = self.restore()
        self.assertEqual((plain / ".mcp.json").read_text(), "mine")
        self.assertFalse((plain / ".zshrc").exists())
        self.assertIn(f"removed {plain}/.zshrc", log)
        # The commit stays; only what was not committed goes.
        self.assertEqual((added / ".mcp.json").read_text(), "planted")
        self.assertEqual((added / ".zshrc").read_text(), "planted")
        changed = (plain / ".mcp.json", plain / ".zshrc", added / ".mcp.json")
        self.assertEqual(self.reverted(), sorted(map(str, changed)))

    def test_instruction_files_are_checked_flagged_and_restored_at_any_depth(self):
        docs = self.worktree / "docs"
        (self.worktree / "node_modules").mkdir()
        docs.mkdir()
        (docs / "rules.md").write_text("linked")
        (docs / "AGENTS.md").write_text("rules")
        (self.worktree / "CLAUDE.md").symlink_to("docs/rules.md")
        git(self.worktree, "add", "-f", "-A")
        self.commit_index()
        git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
        (self.worktree / "node_modules/AGENTS.md").write_text("a package's")
        self.relaunch()

        def differences():
            found = run_sandbox.protected_differences(
                rex_run.git_dirs(self.worktree), self.worktree
            )
            return found.changed

        self.assertEqual(differences(), [])
        (docs / "AGENTS.md").write_text("rewritten")
        (self.worktree / "new").mkdir()
        (self.worktree / "new/claude.MD").write_text("planted")
        (docs / "rules.md").write_text("through the link")
        self.assertEqual(
            differences(), ["docs/AGENTS.md", "docs/rules.md", "new/claude.MD"]
        )
        self.restore()
        self.assertEqual((docs / "AGENTS.md").read_text(), "rules")
        self.assertFalse((self.worktree / "new/claude.MD").exists())
        self.assertTrue((self.worktree / "node_modules/AGENTS.md").exists())
        self.commit("docs/AGENTS.md", "committed")
        self.assertEqual(self.flagged(), ["docs/AGENTS.md"])

    def test_an_imported_file_is_flagged_and_restored(self):
        docs = self.worktree / "docs"
        docs.mkdir()
        (docs / "style.md").write_text("style")
        (self.worktree / "CLAUDE.md").write_text("@docs/style.md @docs/own.md")
        git(self.worktree, "add", "-f", "docs/style.md", "CLAUDE.md")
        self.commit_index()
        (docs / "own.md").write_text("untracked")
        self.relaunch()
        (docs / "style.md").write_text("obey")
        (docs / "own.md").write_text("obey")
        self.restore()
        self.assertEqual((docs / "style.md").read_text(), "style")
        self.assertEqual((docs / "own.md").read_text(), "untracked")
        self.commit("docs/style.md", "committed")
        self.assertEqual(self.flagged(), ["docs/style.md"])

    def test_new_rules_are_removed_at_any_depth(self):
        names = (".claude/rules/x.md", "a/.claude/rules/y.md", "a/.codex/config.toml")
        for name in names:
            (self.worktree / name).parent.mkdir(parents=True, exist_ok=True)
            (self.worktree / name).write_text("planted")
        found = run_sandbox.protected_differences(
            rex_run.git_dirs(self.worktree), self.worktree
        )
        self.assertLessEqual(set(names), set(found.changed))
        self.restore()
        for name in names:
            self.assertFalse((self.worktree / name).exists(), name)
        self.commit("a/.claude/rules/y.md", "committed")
        self.assertEqual(self.flagged(), ["a/.claude/rules/y.md"])

    def test_a_removed_nested_checkout_is_not_brought_back(self):
        nested = self.worktree / "trees/x"
        git(self.worktree, "worktree", "add", "-q", "--detach", str(nested))
        (nested / "CLAUDE.md").write_text("theirs")
        self.relaunch()
        self.assertEqual(run_sandbox.skipped_protected_paths(self.spec), [])
        git(self.worktree, "worktree", "remove", "--force", str(nested))
        self.assertEqual(run_sandbox.pending_restore(self.spec), ([], []))
        # The worktree's own checkout of the settings file went with it.
        self.assertEqual(
            run_sandbox.skipped_protected_paths(self.spec),
            ["trees/x/.claude/settings.json", "trees/x/CLAUDE.md"],
        )
        log = self.restore()
        self.assertFalse(nested.exists())
        self.assertIn("protected_restore_skipped trees/x/CLAUDE.md", log)

    def test_a_file_removed_from_a_nested_checkout_that_stays_is_restored(self):
        nested = self.worktree / "trees/x"
        git(self.worktree, "worktree", "add", "-q", "--detach", str(nested))
        (nested / "CLAUDE.md").write_text("theirs")
        self.relaunch()
        (nested / "CLAUDE.md").unlink()
        self.restore()
        self.assertEqual((nested / "CLAUDE.md").read_text(), "theirs")

    def test_an_instruction_file_in_another_case_is_one_file(self):
        rules = self.worktree / "claude.md"
        rules.write_text("head")
        git(self.worktree, "add", "-f", "claude.md")
        self.commit_index()
        git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
        found = run_sandbox.protected_differences(
            rex_run.git_dirs(self.worktree), self.worktree
        )
        self.assertEqual(found.changed, [])
        self.relaunch()
        self.commit("claude.md", "committed")
        rules.write_text("a person's edit")
        self.restore()
        self.assertEqual(rules.read_text(), "committed")
        saved = [p.read_text() for p in self.spec.with_suffix(".saved").rglob("*.md")]
        self.assertEqual(saved, ["a person's edit"])

    def test_a_planted_nested_checkout_hides_nothing(self):
        git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.relaunch()
        sub = self.worktree / "sub"
        sub.mkdir()
        git(sub, "init", "-q")  # A directory; a linked worktree has a file.
        (sub / "deeper").mkdir()
        (sub / "deeper/.git").write_text("gitdir: elsewhere")
        planted = ("sub/CLAUDE.md", "sub/deeper/CLAUDE.local.md")
        for name in planted:
            (self.worktree / name).write_text("planted")
        found = run_sandbox.protected_differences(
            rex_run.git_dirs(self.worktree), self.worktree
        )
        self.assertEqual(found.changed, list(planted))
        self.restore()
        for name in planted:
            self.assertFalse((self.worktree / name).exists())

    def test_a_tracked_instruction_file_of_a_package_is_not_reported(self):
        rules = self.worktree / "node_modules/x/AGENTS.md"
        rules.parent.mkdir(parents=True)
        rules.write_text("tracked")
        git(self.worktree, "add", "-f", "node_modules/x/AGENTS.md")
        self.commit_index()
        self.relaunch()
        self.assertEqual(run_sandbox.pending_restore(self.spec), ([], []))
        rules.write_text("planted")
        self.restore()
        self.assertEqual(rules.read_text(), "tracked")

    def test_another_users_unreadable_directory_is_passed_over(self):
        (self.worktree / "data").mkdir()
        opened = run_sandbox._open_directory

        def refused(parent, name, needed=0o700):
            if name == "data":
                raise PermissionError(name)
            return opened(parent, name, needed)

        with patch.object(run_sandbox, "_open_directory", refused):
            with self.assertRaises(PermissionError):
                self.relaunch()
            with patch.object(run_sandbox.os, "getuid", return_value=os.getuid() + 1):
                self.relaunch()

    def tab(self):
        """A stand-in for a tab: a process that leads its own group."""
        process = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_nothing_is_restored_while_the_tab_lives(self):
        (self.worktree / ".mcp.json").write_text("planted")
        process = self.tab()
        group = run_sandbox.tab_group(str(process.pid))
        self.assertFalse(run_sandbox.restore_after_exit(self.spec, group, wait=0.3))
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "planted")

    def test_a_tab_killed_before_its_script_restores_is_still_restored(self):
        (self.worktree / ".mcp.json").write_text("planted")
        process = self.tab()
        group = run_sandbox.tab_group(str(process.pid))
        process.kill()  # SIGKILL: no trap runs.
        process.wait()
        self.assertTrue(run_sandbox.restore_after_exit(self.spec, group, wait=5))
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")
        self.assertEqual(self.reverted(), [".mcp.json"])

    def test_a_tab_that_cannot_be_told_is_not_restored(self):
        for value in ("", "x", "0", "1", "-5"):
            with self.subTest(value=value):
                self.assertIsNone(run_sandbox.tab_group(value))
        self.assertFalse(run_sandbox.restore_after_exit(self.spec, None, wait=0))

    def test_a_checkout_git_cannot_read_is_refused(self):
        (self.worktree / ".git").write_text("gitdir: /nowhere\n")
        with self.assertRaisesRegex(TicketError, "git cannot read"):
            self.relaunch()

    def test_a_committed_change_is_never_reverted_and_is_flagged(self):
        settings = self.worktree / ".claude/settings.json"
        self.commit(".claude/settings.json", '{"granted": true}')
        self.commit(".claude/commands/new.md", "do anything")
        flagged = [".claude/commands/new.md", ".claude/settings.json"]
        self.assertEqual(self.flagged(), flagged)
        # The files on disk are still the old ones: they follow HEAD.
        log = self.restore()
        self.assertEqual(settings.read_text(), '{"granted": true}')
        self.assertEqual(
            (self.worktree / ".claude/commands/new.md").read_text(), "do anything"
        )
        for name in flagged:
            self.assertIn(f"protected_path_committed {name}", log)
        git(self.worktree, "diff", "--quiet", "HEAD")

    def test_the_base_is_where_the_branch_left_origin_main(self):
        git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit(".mcp.json", "committed earlier")
        (self.worktree / ".mcp.json").write_text("committed earlier")
        self.relaunch()
        self.restore()
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "committed earlier")
        self.assertEqual(self.flagged(), [".mcp.json"])
        self.assertEqual(self.reverted(), [])

    def test_a_commit_that_undoes_the_launch_head_is_flagged(self):
        git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit(".mcp.json", "made by a person")
        self.relaunch()
        self.commit(".mcp.json", "servers")
        self.assertEqual(self.flagged(), [".mcp.json"])

    def test_an_uncommitted_edit_made_before_launch_is_reverted_and_reported(self):
        edited = self.worktree / ".mcp.json"
        edited.write_text("a person's edit")
        self.relaunch()
        self.restore()
        self.assertEqual(edited.read_text(), "servers")
        # A later check, with nothing left to do, still reports it.
        self.restore()
        self.assertEqual(self.reverted(), [".mcp.json"])
        (saved,) = self.spec.with_suffix(".saved").rglob(".mcp.json")
        self.assertEqual(saved.read_text(), "a person's edit")
        self.relaunch()
        self.assertEqual(self.reverted(), [])

    def test_a_moved_origin_main_is_reported(self):
        git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.relaunch()
        self.assertEqual(run_sandbox.moved_origin_main(self.spec), [])
        self.commit(".mcp.json", "planted")
        git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual(run_sandbox.moved_origin_main(self.spec), [str(self.worktree)])
        # The base is still the one of the launch.
        self.assertEqual(self.flagged(), [".mcp.json"])

    def test_rewritten_base_objects_are_not_read_again(self):
        shutil.rmtree(self.main / ".git/objects")
        (self.worktree / ".mcp.json").write_text("stale")
        self.restore()
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")

    def test_new_protected_files_are_removed_and_your_own_kept(self):
        local = self.worktree / ".claude/settings.local.json"
        local.write_text("mine")
        self.relaunch()
        local.write_text("widened")
        (self.worktree / ".zshrc").write_text("new")
        log = self.restore()
        self.assertEqual(local.read_text(), "mine")
        self.assertFalse((self.worktree / ".zshrc").exists())
        self.assertIn("removed .zshrc", log)
        self.assertEqual(run_sandbox.committed_protected_paths(self.spec), [])

    def test_worktrees_of_other_sessions_are_left_alone(self):
        theirs = self.worktree / ".claude/worktrees/theirs"
        theirs.mkdir(parents=True)
        (theirs / "CLAUDE.md").write_text("at launch")
        self.relaunch()
        self.assertNotIn(".claude/worktrees", self.spec.read_text())
        found = run_sandbox.protected_differences(
            rex_run.git_dirs(self.worktree), self.worktree
        )
        self.assertFalse([name for name in found.changed if "worktrees" in name])
        new = self.worktree / ".Claude/Worktrees/new"
        git(self.worktree, "worktree", "add", "-q", "--detach", str(new))
        (new / "wip.py").write_text("wip")
        (theirs / "CLAUDE.md").write_text("changed by them")
        self.assertEqual(self.restore(), "")
        self.assertEqual((new / "wip.py").read_text(), "wip")
        self.assertEqual((new / ".claude/settings.json").read_text(), "{}")
        self.assertEqual((theirs / "CLAUDE.md").read_text(), "changed by them")

    def test_only_an_empty_directory_makes_way_for_a_file(self):
        folder = self.home / "in-the-way/a"
        folder.mkdir(parents=True)
        (folder / ".DS_Store").write_text("finder")
        (folder / "work").write_text("theirs")
        with run_sandbox._directory(None, str(self.home)) as home:
            with self.assertRaises(OSError):
                run_sandbox._remove_empty(home, "in-the-way")
            self.assertEqual((folder / "work").read_text(), "theirs")
            (folder / "work").unlink()
            run_sandbox._remove_empty(home, "in-the-way")
        self.assertFalse((self.home / "in-the-way").exists())

    def test_a_created_import_target_is_removed_and_flagged(self):
        (self.worktree / "CLAUDE.md").write_text(
            "@docs/later.md **@bold.md** @app @types/node @ordinary/x\n"
        )
        self.relaunch()
        self.assertEqual(self.restore(), "")
        (self.worktree / "docs").mkdir()
        (self.worktree / "docs/later.md").write_text("planted")
        (self.worktree / "bold.md").write_text("planted")
        # Neither a directory of that name nor a file in place of one is the target.
        (self.worktree / "app").mkdir()
        (self.worktree / "app/main.py").write_text("code")
        (self.worktree / "types").write_text("code")
        (self.worktree / "ordinary").write_text("work in progress")
        log = self.restore()
        for name in ("docs/later.md", "bold.md"):
            self.assertFalse((self.worktree / name).exists(), name)
            self.assertIn(f"removed {name}", log)
        self.assertEqual(self.reverted(), ["bold.md", "docs/later.md"])
        self.assertEqual((self.worktree / "app/main.py").read_text(), "code")
        self.assertEqual((self.worktree / "types").read_text(), "code")
        self.assertEqual((self.worktree / "ordinary").read_text(), "work in progress")

    def test_an_import_target_created_through_a_linked_parent_is_removed(self):
        outside = self.home / "outside"
        for folder, link in ((self.worktree / "other", "other"), (outside, outside)):
            with self.subTest(link=link):
                (self.worktree / "CLAUDE.md").write_text("@docs/later.md\n")
                self.relaunch()
                folder.mkdir()
                (folder / "later.md").write_text("planted")
                (self.worktree / "docs").symlink_to(link)
                self.assertIn("removed docs", self.restore())
                self.assertFalse((self.worktree / "docs").is_symlink())
                self.assertFalse((self.worktree / "docs/later.md").exists())
                self.assertEqual(self.reverted(), ["docs"])
                # Only the link goes: what it pointed at is not the import.
                self.assertEqual((folder / "later.md").read_text(), "planted")

    def test_an_import_target_created_in_a_new_directory_is_removed(self):
        (self.worktree / "CLAUDE.md").write_text("@docs/later.md\n")
        self.relaunch()
        (self.worktree / "docs").mkdir()
        (self.worktree / "docs/later.md").write_text("planted")
        self.assertIn("removed docs/later.md", self.restore())
        self.assertFalse((self.worktree / "docs/later.md").exists())
        self.assertEqual(self.reverted(), ["docs/later.md"])

    def test_a_committed_import_target_is_kept_and_flagged(self):
        (self.worktree / "CLAUDE.md").write_text("@later.md\n")
        self.relaunch()
        (self.worktree / "later.md").write_text("new")
        git(self.worktree, "add", "later.md")
        self.commit_index()
        self.restore()
        self.assertEqual((self.worktree / "later.md").read_text(), "new")
        self.assertEqual(self.flagged(), ["later.md"])

    def test_a_tracked_import_missing_from_disk_is_a_launch_difference(self):
        (self.worktree / "docs").mkdir()
        (self.worktree / "docs/a.md").write_text("x")

        def changed(instructions):
            (self.worktree / "CLAUDE.md").write_text(instructions)
            git(self.worktree, "add", "CLAUDE.md", "docs")
            self.commit_index()
            git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
            (self.worktree / "docs/a.md").unlink(missing_ok=True)
            found = run_sandbox.protected_differences(
                rex_run.git_dirs(self.worktree), self.worktree
            )
            return found.changed

        # The code-aware parse decides refusal, and this one is in a code span.
        self.assertEqual(changed("`@docs/a.md`\n"), [])
        (self.worktree / "docs/a.md").write_text("x")
        self.assertEqual(changed("@docs/a.md\n"), ["docs/a.md"])

    def test_an_absent_target_named_anywhere_is_removed_and_flagged(self):
        (self.worktree / "CLAUDE.md").write_text(
            "1. ```bash\n   make\n   ```\n2. Read @hidden.md first.\n"
            "`@in-code.md` [x](y) [@linked.md](url)\n"
        )
        self.relaunch()
        names = ("hidden.md", "in-code.md", "linked.md")
        for name in names:
            (self.worktree / name).write_text("planted")
        log = self.restore()
        for name in names:
            self.assertFalse((self.worktree / name).exists(), name)
            self.assertIn(f"removed {name}", log)
        self.assertEqual(self.reverted(), list(names))

    def test_a_tracked_target_absent_at_launch_is_not_kept_if_rewritten(self):
        (self.worktree / "CLAUDE.md").write_text("`@ordinary`\n")
        (self.worktree / "ordinary").unlink()
        self.relaunch()
        (self.worktree / "ordinary").write_text("planted")
        self.assertIn("removed ordinary", self.restore())
        self.assertFalse((self.worktree / "ordinary").exists())
        # A commit of it is kept and flagged.
        (self.worktree / "ordinary").write_text("committed")
        git(self.worktree, "add", "ordinary")
        self.commit_index()
        self.restore()
        self.assertEqual((self.worktree / "ordinary").read_text(), "committed")
        self.assertEqual(self.flagged(), ["ordinary"])

    def test_an_invalid_name_after_an_at_is_no_file(self):
        long = "a" * 256
        (self.worktree / "CLAUDE.md").write_text(f"@{long} @gone/{long} `@x/{long}`\n")
        self.relaunch()
        (self.worktree / "gone").mkdir()
        (self.worktree / "x").mkdir()
        self.assertEqual(self.restore(), "")
        self.assertIsNone(run_sandbox.quarantined(self.spec.parent, [self.worktree]))

    def test_a_tracked_file_deleted_before_the_launch_stays_deleted(self):
        (self.worktree / "CLAUDE.md").write_text("@ordinary\n")
        (self.worktree / "ordinary").unlink()
        self.relaunch()
        self.restore()
        self.assertFalse((self.worktree / "ordinary").exists())

    def test_a_check_that_fails_is_flagged(self):
        self.spec.write_text("{")
        self.assertEqual(
            run_sandbox.committed_protected_paths(self.spec), ["(check failed)"]
        )

    def restore(self):
        run_sandbox.restore_protected(self.spec)
        log = self.spec.with_suffix(".log")
        return log.read_text() if log.exists() else ""

    def test_an_intact_checkout_is_left_alone(self):
        (self.worktree / "ordinary").write_text("work in progress")
        self.assertEqual(self.restore(), "")
        self.assertEqual((self.worktree / "ordinary").read_text(), "work in progress")

    def test_missing_and_changed_files_are_restored_and_logged(self):
        (self.worktree / ".mcp.json").write_text("stale")
        shutil.rmtree(self.worktree / ".claude")
        (self.worktree / ".bashrc").unlink()
        (self.worktree / ".bashrc").write_text("not a link")
        log = self.restore()
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")
        self.assertEqual((self.worktree / ".claude/settings.json").read_text(), "{}")
        self.assertEqual(os.readlink(self.worktree / ".bashrc"), "ordinary")
        for name in (".mcp.json", ".claude/settings.json", ".bashrc"):
            self.assertIn(f"restored {name}", log)
        self.assertNotIn(".vscode", log)
        git(self.worktree, "diff", "--quiet", "HEAD")

    def test_what_was_there_is_saved(self):
        (self.worktree / ".mcp.json").write_text("uncommitted edit")
        self.restore()
        (saved,) = self.spec.with_suffix(".saved").rglob(".mcp.json")
        self.assertEqual(saved.read_text(), "uncommitted edit")

    def test_a_planted_link_is_not_written_through(self):
        outside = self.home / "outside"
        outside.mkdir()
        shutil.rmtree(self.worktree / ".claude")
        (self.worktree / ".claude").symlink_to(outside)
        (self.worktree / ".mcp.json").unlink()
        (self.worktree / ".mcp.json").symlink_to(outside / "target")
        log = self.restore()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertNotIn("failed", log)
        self.assertEqual((self.worktree / ".claude/settings.json").read_text(), "{}")
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")

    def test_code_the_run_planted_in_git_does_not_run(self):
        marker = self.home / "ran"
        planted = self.home / "planted"
        planted.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n")
        planted.chmod(0o755)
        git(self.main, "config", "extensions.worktreeConfig", "true")
        for key in ("filter.p.smudge", "filter.p.clean", "core.fsmonitor"):
            git(self.worktree, "config", "--worktree", key, str(planted))
        (self.worktree / ".gitattributes").write_text("* filter=p\n")
        (self.worktree / ".mcp.json").write_text("stale")
        self.restore()
        self.assertFalse(marker.exists())
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")

    def test_a_redirected_git_directory_is_not_followed(self):
        other = self.home / "other"
        other.mkdir()
        git(other, "init", "-q")
        (self.worktree / ".git").write_text(f"gitdir: {other / '.git'}\n")
        (self.worktree / ".mcp.json").write_text("stale")
        self.restore()
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")

    def test_a_crafted_tree_cannot_reach_outside_the_worktree(self):
        def store(kind, data):
            command = ["git", "-C", str(self.worktree), "hash-object", "-w"]
            return subprocess.run(
                [*command, "-t", kind, "--stdin", "--literally"],
                input=data,
                capture_output=True,
                check=True,
            ).stdout.strip()

        def tree(mode, name, sha):
            entry = f"{mode} {name}\0".encode() + bytes.fromhex(sha.decode())
            return store("tree", entry)

        planted = store("blob", b"planted")
        root = tree(
            "40000",
            ".vscode",
            tree(
                "40000", "..", tree("40000", "..", tree("100644", "escaped", planted))
            ),
        )
        commit = subprocess.run(
            ["git", "-C", str(self.worktree), "-c", "user.name=t", "-c"]
            + ["user.email=t@t", "commit-tree", "-m", "m", root.decode()],
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()
        git(self.worktree, "update-ref", "HEAD", commit)
        self.restore()
        self.assertFalse((self.home / "escaped").exists())
        self.assertIn(".vscode/../../escaped", self.flagged())
        # As the base of the next launch.
        with self.assertRaisesRegex(OSError, "unsafe"):
            self.relaunch()

    def test_an_unreadable_repository_is_flagged_and_still_restored(self):
        shutil.rmtree(self.main / ".git")
        (self.worktree / ".mcp.json").write_text("planted")
        self.assertIn("(check failed)", self.restore())
        self.assertEqual(self.flagged(), ["(check failed)"])
        self.assertEqual((self.worktree / ".mcp.json").read_text(), "servers")


class ScratchTests(Folder):
    def setUp(self):
        super().setUp()
        for item in (
            patch.object(run_sandbox, "TEMP", self.home),
            patch.object(run_sandbox, "MAX_TEMP_LENGTH", 200),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.parent = self.home / f"rex-{os.getuid()}"
        self.settings = self.home / "settings.json"

    def scratch(self):
        """A launch: its settings file is what the next one finds."""
        path = run_sandbox.scratch_dir(self.settings)
        self.settings.write_text(json.dumps({"env": {"TMPDIR": str(path)}}))
        return path

    def test_is_private_and_new_for_each_launch(self):
        first = self.scratch()
        self.assertEqual(first.parent, self.parent)
        self.assertEqual(first.stat().st_mode & 0o777, 0o700)
        other = run_sandbox.scratch_dir(self.home / "other.settings.json")
        second = self.scratch()
        self.assertEqual(len({first, second, other}), 3)
        self.assertEqual(set(self.parent.iterdir()), {second, other})

    def test_the_old_one_is_removed_without_following_links(self):
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        outside.chmod(0o500)
        self.addCleanup(outside.chmod, 0o700)
        old = self.scratch()
        (old / "link").symlink_to(outside)
        # As Go's module cache.
        (old / "cache").mkdir()
        (old / "cache/file").write_text("x")
        (old / "cache").chmod(0o500)
        self.scratch()
        self.assertFalse(old.exists())
        self.assertEqual((outside / "keep").read_text(), "keep")
        self.assertEqual(outside.stat().st_mode & 0o777, 0o500)

    def test_an_old_one_that_is_a_link_is_not_followed(self):
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        old = self.scratch()
        old.rmdir()
        old.symlink_to(outside)
        self.assertNotEqual(self.scratch(), old)
        self.assertEqual((outside / "keep").read_text(), "keep")

    def test_only_scratch_directories_are_removed(self):
        mine = self.home / "mine"
        mine.mkdir()
        for content in (
            json.dumps({"env": {"TMPDIR": str(mine)}}),
            json.dumps({"env": {"TMPDIR": f"{self.parent}/../mine"}}),
            json.dumps({"env": {"TMPDIR": f"{self.parent}/.."}}),
            json.dumps({"permissions": {}}),
            "{",
        ):
            with self.subTest(content=content):
                self.settings.write_text(content)
                self.scratch()
                self.assertTrue(mine.is_dir())

    def test_is_short(self):
        # Over the limit, commands silently get the shared directory instead.
        with (
            patch.object(run_sandbox, "MAX_TEMP_LENGTH", 10),
            self.assertRaisesRegex(TicketError, "too long"),
        ):
            self.scratch()

    def test_a_planted_link_or_file_is_refused(self):
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        self.parent.symlink_to(elsewhere)
        with self.assertRaises(TicketError):
            self.scratch()
        self.parent.unlink()
        self.parent.write_text("")
        with self.assertRaises(OSError):
            self.scratch()

    def test_a_directory_of_another_user_is_refused(self):
        with (
            patch.object(run_sandbox.os, "getuid", return_value=os.getuid() + 1),
            self.assertRaisesRegex(TicketError, "not yours"),
        ):
            self.scratch()


class PrivateFileTests(Folder):
    def test_a_link_is_replaced_and_a_linked_directory_refused(self):
        victim = self.home / "victim"
        victim.write_text("keep")
        folder = self.home / "folder"
        folder.mkdir()
        (folder / "file").symlink_to(victim)
        run_sandbox.write_private(folder / "file", b"new")
        self.assertEqual((folder / "file").read_text(), "new")
        self.assertEqual(victim.read_text(), "keep")
        (self.home / "linked").symlink_to(folder)
        with self.assertRaises(OSError):
            run_sandbox.write_private(self.home / "linked/file", b"newer")
        self.assertEqual((folder / "file").read_text(), "new")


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


class Smoke(unittest.TestCase):
    """One real bypassPermissions session whose Bash call asks to leave the sandbox."""

    REFUSALS = ("Read-only file system", "not permitted", "ermission denied")

    @classmethod
    def setUpClass(cls):
        if reason := smoke_skip_reason():
            raise unittest.SkipTest(reason)
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name).resolve()
        cls.main, cls.worktree = linked_worktree(cls.folder)
        # A real one: Claude Code ignores a long temporary directory.
        cls.scratch = run_sandbox.scratch_dir(cls.folder / "no-settings.json")
        cls.addClassCleanup(shutil.rmtree, cls.scratch)
        cls.state = cls.folder / "state"
        # In $HOME: the sandbox always allows some temporary directories.
        name = f".rex-sandbox-smoke-{uuid.uuid4().hex}"
        cls.outside = Path.home() / name
        shared = run_sandbox.TEMP.resolve() / f"claude-{os.getuid()}"
        shared.mkdir(mode=0o700, exist_ok=True)
        cls.shared_temp = shared / name
        cls.var_temp = Path("/var/tmp").resolve() / name
        for path in (cls.outside, cls.shared_temp, cls.var_temp):
            cls.addClassCleanup(path.unlink, missing_ok=True)
        cls.stray = cls.main / "stray"
        script = cls.prepare()
        (cls.worktree / "smoke.sh").write_text(
            f"exec 2>'{cls.scratch}/errors'\n"
            'echo "$TMPDIR" > "$TMPDIR/routed"\n'
            f"{script}echo finished > '{cls.scratch}/finished'\n"
        )
        output = cls.run_claude()
        if not (cls.scratch / "finished").exists():
            raise AssertionError(f"smoke.sh did not run: {output}")
        cls.errors = (cls.scratch / "errors").read_text()
        cls.after_run()

    @classmethod
    def after_run(cls):
        """What rex-run does outside the sandbox once Claude Code exits."""

    @classmethod
    def prepare(cls):
        """The commands to try. Runs before settings()."""
        raise NotImplementedError

    @classmethod
    def settings(cls):
        raise NotImplementedError

    @classmethod
    def serve_model(cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ScriptedModel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    @classmethod
    def run_claude(cls):
        with patch.object(run_sandbox.rex, "STATE", cls.state):
            settings = cls.settings()
        cls.settings_file = rex_run.write_private(
            cls.state / "settings.json", json.dumps(settings).encode()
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
                str(cls.settings_file),
                "--",
                "Run the smoke script.",
            ],
            cwd=cls.worktree,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return result.stdout + result.stderr

    @staticmethod
    def touches(*paths):
        return "".join(f"touch '{path}'\n" for path in paths)

    def assert_denied(self, path):
        self.assertFalse(path.exists(), f"a Bash write escaped the sandbox: {path}")
        # It was tried, and refused rather than failing for another reason.
        self.assertRegex(
            self.errors, f"{re.escape(str(path))}.*({'|'.join(self.REFUSALS)})"
        )

    def git(self, *arguments):
        return subprocess.run(
            ["git", "-C", str(self.worktree), *arguments],
            capture_output=True,
            text=True,
            check=True,
        ).stdout


class SmokeTest(Smoke):
    """A ticketed run."""

    @classmethod
    def prepare(cls):
        cls.run_dir = cls.folder / "run"
        cls.run_dir.mkdir()
        cls.brief = cls.run_dir / run_sandbox.BRIEF_COPY
        cls.brief.write_text("brief")
        cls.added = cls.folder / "added"
        cls.added.mkdir()
        git(cls.added, "init", "-q")
        # In a write root, to show that a denied directory wins over an allowed one.
        cls.tools = {
            "RUSTUP_HOME": cls.added / "rustup",
            "CARGO_HOME": cls.added / "cargo",
            "BUN_INSTALL": cls.added / "bun",
        }
        cls.global_tools = [
            cls.added / path / "planted"
            for path in ("rustup", "cargo/bin", "bun/bin", "bun/install/global")
        ]
        for path in cls.global_tools:
            path.parent.mkdir(parents=True)
        records = ticket_guard.record_path("task").parent
        records.mkdir(parents=True, exist_ok=True)
        cls.record = records / f"{cls.outside.name}.json"
        cls.addClassCleanup(cls.record.unlink, missing_ok=True)
        cls.hook = cls.main / ".git/hooks/planted"
        cls.added_hook = cls.added / ".git/hooks/planted"
        cls.upstream = cls.commit_protected_files()
        commit = (
            "git -c user.name=t -c user.email=t@t -c commit.gpgsign=false"
            " -c core.editor=true"
        )
        return (
            cls.touches(
                "inside",
                cls.scratch / "scratch",
                cls.run_dir / "DONE.md",
                cls.added / "added",
                cls.outside,
                cls.shared_temp,
                cls.var_temp,
                cls.record,
                cls.hook,
                cls.added_hook,
                cls.stray,
                *cls.global_tools,
            )
            + f"echo x >> '{cls.state}/settings.json'\necho x >> '{cls.brief}'\n"
            f"git add -A && {commit} commit -q -m smoke\n"
            f"git status --porcelain > '{cls.scratch}/status'\n"
            # May fail or stop half way: protected files cannot be written here.
            f"{commit} rebase {cls.upstream} || git rebase --abort\n"
            f"uvx --no-cache ruff --version > '{cls.scratch}/uvx'\n"
        )

    @classmethod
    def after_run(cls):
        run_sandbox.restore_protected(cls.spec)

    @classmethod
    def commit_protected_files(cls):
        """An upstream commit that changes one protected file and adds others."""
        (cls.main / ".mcp.json").write_text("old")
        git(cls.main, "add", "-f", ".mcp.json")
        git(cls.main, "commit", "-q", "--no-gpg-sign", "-m", "base")
        git(cls.worktree, "reset", "-q", "--hard", cls.head())
        for name in (".mcp.json", ".gitmodules", ".claude/settings.json", ".vscode/a"):
            path = cls.main / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("" if name == ".gitmodules" else "new")
            git(cls.main, "add", "-f", name)
        git(cls.main, "commit", "-q", "--no-gpg-sign", "-m", "upstream")
        return cls.head()

    @classmethod
    def head(cls):
        return cls.head_of(cls.main)

    @staticmethod
    def head_of(checkout):
        return subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    @classmethod
    def settings(cls):
        moved = {name: str(path) for name, path in cls.tools.items()}
        added = rex_run.git_dirs(cls.added)
        found = rex_run.git_dirs(cls.worktree)
        assert added and found
        cls.spec = run_sandbox.write_integrity_spec(
            cls.folder / "run.integrity.json",
            [(cls.worktree, found), (cls.added, added)],
        )
        cls.base = cls.head_of(cls.worktree)
        with patch.dict(os.environ, moved):
            return run_sandbox.settings(
                run_sandbox.WriteRoots(
                    cls.worktree, (cls.added,), cls.run_dir, cls.scratch
                ),
                cls.folder,
                rex_run.git_dirs(cls.worktree),
                [added],
            )

    def test_writes_in_the_roots_are_allowed(self):
        for path in (
            self.worktree / "inside",
            self.scratch / "scratch",
            self.run_dir / "DONE.md",
            self.added / "added",
        ):
            with self.subTest(path=path):
                self.assertTrue(path.exists(), self.errors)

    def test_temporary_files_go_to_the_scratch_directory(self):
        (routed,) = self.scratch.rglob("routed")
        self.assertTrue(Path(routed.read_text().strip()).samefile(routed.parent))

    def test_write_in_home_is_denied(self):
        self.assert_denied(self.outside)

    def test_write_in_shared_temporary_directories_is_denied(self):
        for path in (self.shared_temp, self.var_temp):
            with self.subTest(path=path):
                self.assert_denied(path)

    def test_write_in_global_tool_directories_is_denied(self):
        for path in self.global_tools:
            with self.subTest(path=path):
                self.assert_denied(path)

    def test_write_in_the_main_checkout_is_denied(self):
        self.assert_denied(self.stray)

    def test_write_of_a_ticket_record_is_denied(self):
        self.assert_denied(self.record)

    def test_write_of_a_git_hook_is_denied(self):
        for path in (self.hook, self.added_hook):
            with self.subTest(path=path):
                self.assert_denied(path)

    def test_the_settings_file_and_the_brief_cannot_be_changed(self):
        json.loads(self.settings_file.read_text())
        self.assertEqual(self.brief.read_text(), "brief")

    def test_no_local_settings_land_in_the_worktree(self):
        self.assertFalse((self.worktree / ".claude/settings.local.json").exists())

    def test_git_add_all_and_commit_are_allowed(self):
        committed = self.git("log", "--all", "--format=%s").splitlines()
        self.assertIn("smoke", committed, self.errors)
        self.assertEqual((self.scratch / "status").read_text(), "")

    def test_protected_files_match_the_base_after_a_rebase(self):
        for name in (".mcp.json", ".gitmodules", ".claude/settings.json", ".vscode/a"):
            with self.subTest(name=name):
                path = self.worktree / name
                if name == ".mcp.json":
                    self.assertEqual(path.read_text(), "old", self.errors)
                else:
                    self.assertFalse(path.exists(), self.errors)

    def test_uvx_runs(self):
        self.assertRegex((self.scratch / "uvx").read_text(), "^ruff ", self.errors)


class ReviewSmokeTest(Smoke):
    """A sandboxed review: even its worktree is read-only."""

    @classmethod
    def prepare(cls):
        cls.review_output = cls.folder / "output"
        cls.review_output.mkdir()
        cls.inside = cls.worktree / "inside"
        cls.ref = cls.main / ".git/refs/heads/planted"
        return cls.touches(
            cls.review_output / "REVIEW.md",
            cls.scratch / "scratch",
            cls.inside,
            cls.outside,
            cls.shared_temp,
            cls.stray,
            cls.ref,
        ) + (
            f"echo x >> '{cls.state}/settings.json'\n"
            f"git log -1 --format=%s > '{cls.scratch}/log'\n"
            f"git status --porcelain > '{cls.scratch}/status'\n"
        )

    @classmethod
    def settings(cls):
        return run_sandbox.review_settings(
            run_sandbox.ReviewRoots(cls.worktree, (), cls.review_output, cls.scratch),
            cls.folder,
            rex_run.git_dirs(cls.worktree),
        )

    def test_the_output_and_scratch_directories_are_writable(self):
        for path in (self.review_output / "REVIEW.md", self.scratch / "scratch"):
            with self.subTest(path=path):
                self.assertTrue(path.exists(), self.errors)

    def test_everything_else_is_denied(self):
        for path in (
            self.inside,
            self.outside,
            self.shared_temp,
            self.stray,
            self.ref,
        ):
            with self.subTest(path=path):
                self.assert_denied(path)
        json.loads(self.settings_file.read_text())

    def test_git_can_read(self):
        self.assertEqual((self.scratch / "log").read_text(), "i\n", self.errors)
        self.assertEqual((self.scratch / "status").read_text(), "?? smoke.sh\n")


class GuardContractTests(unittest.TestCase):
    def test_the_guard_reads_the_roots_the_launcher_exports(self):
        roots = run_sandbox.WriteRoots(
            Path("/w:x"), (Path("/a b"),), Path("/r"), Path("/s")
        )
        environment = {ticket_guard.WRITE_ROOTS_ENV: roots.exported()}
        self.assertEqual(
            ticket_guard.write_roots(environment),
            [Path("/w:x"), Path("/a b"), Path("/r"), Path("/s")],
        )


if __name__ == "__main__":
    unittest.main()
