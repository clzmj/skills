#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""rex-run launch preparation: repository pre-trust and the launch script."""

import argparse
import json
import os
import shlex
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import rex_run


class Home(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        patcher = patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = self.home / ".claude.json"

    def directory(self, relative):
        path = self.home / relative
        path.mkdir(parents=True)
        return path


class PreTrustTests(Home):
    def repository(self, relative):
        path = self.directory(relative)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        return path

    def write(self, content, mode=0o600):
        self.config.write_text(
            content if isinstance(content, str) else json.dumps(content)
        )
        self.config.chmod(mode)

    def projects(self):
        return json.loads(self.config.read_text())["projects"]

    def trusted(self, path):
        return self.projects().get(str(path), {}).get("hasTrustDialogAccepted")

    def test_trusts_directories_inside_either_root(self):
        for relative in ("Developer/github/o/repo", "Developer/gitlab/repo"):
            with self.subTest(relative=relative):
                path = self.repository(relative)
                rex_run.pre_trust(path)
                self.assertIs(self.trusted(path), True)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)

    def test_preserves_other_keys_entries_fields_and_mode(self):
        path = self.repository("Developer/github/repo")
        other = {"allowedTools": ["x"], "hasTrustDialogAccepted": False}
        self.write(
            {
                "oauthAccount": {"name": "né"},
                "projects": {"/other": other, str(path): {"history": [1]}},
            },
            mode=0o640,
        )
        rex_run.pre_trust(path)
        data = json.loads(self.config.read_text())
        self.assertEqual(data["oauthAccount"], {"name": "né"})
        self.assertEqual(data["projects"]["/other"], other)
        self.assertEqual(
            data["projects"][str(path)],
            {"history": [1], "hasTrustDialogAccepted": True},
        )
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)
        self.assertEqual(list(self.home.glob(".claude.json*")), [self.config])

    def test_adds_a_missing_projects_key(self):
        path = self.repository("Developer/github/repo")
        self.write({"theme": "dark"})
        rex_run.pre_trust(path)
        self.assertIs(self.trusted(path), True)
        self.assertEqual(json.loads(self.config.read_text())["theme"], "dark")

    def test_leaves_what_it_cannot_parse_safely_untouched(self):
        path = self.repository("Developer/github/repo")
        for content in (
            "{not json",
            "",
            "[1]",
            '{"projects": []}',
            '{"projects": null}',
            json.dumps({"projects": {str(path): "odd"}}),
            '{"k": "\\ud800"}',
        ):
            with self.subTest(content=content):
                self.write(content)
                rex_run.pre_trust(path)
                self.assertEqual(self.config.read_text(), content)
                self.assertEqual(list(self.home.glob(".claude.json*")), [self.config])

    def test_trusts_only_the_top_of_a_checkout(self):
        repository = self.repository("Developer/github/owner/repo")
        inner = self.directory("Developer/github/owner/repo/src")
        for path in (repository.parent, inner):
            with self.subTest(path=path):
                rex_run.pre_trust(path)
                self.assertFalse(self.config.exists())

    def test_an_unexpected_failure_does_not_stop_the_launch(self):
        path = self.repository("Developer/github/repo")
        with patch.object(rex_run, "trustable", side_effect=RuntimeError):
            rex_run.pre_trust(path)
        self.assertFalse(self.config.exists())

    def test_never_trusts_outside_the_roots(self):
        github = self.repository("Developer/github")
        self.directory("Developer/gitlab")
        outside = self.repository("elsewhere")
        (github / "escape").symlink_to(outside)
        for path in (
            github,
            self.home / "Developer/gitlab",
            self.home,
            outside,
            self.repository("Developer/github-evil/repo"),
            github / "escape",
            github / ".." / ".." / "elsewhere",
        ):
            with self.subTest(path=path):
                rex_run.pre_trust(path)
                self.assertFalse(self.config.exists())

    def test_a_symlinked_config_stays_a_symlink(self):
        path = self.repository("Developer/github/repo")
        target = self.home / "dotfiles.json"
        target.write_text("{}")
        self.config.symlink_to(target)
        rex_run.pre_trust(path)
        self.assertTrue(self.config.is_symlink())
        self.assertIs(self.trusted(path), True)

    def test_gives_up_while_claude_code_holds_the_config_lock(self):
        path = self.repository("Developer/github/repo")
        self.write({})
        lock = self.directory(".claude.json.lock")
        with patch.object(rex_run, "LOCK_WAIT_SECONDS", 0.1):
            rex_run.pre_trust(path)
        self.assertEqual(self.config.read_text(), "{}")
        self.assertTrue(lock.is_dir())

    def test_a_worktree_also_trusts_its_repository_inside_the_roots(self):
        for repository, expected in (
            ("Developer/github/repo", True),
            ("elsewhere/repo", None),
        ):
            with self.subTest(repository=repository):
                main = self.directory(repository)
                worktree = self.home / "Developer/github" / f"wt-{main.parent.name}"
                for command in (
                    ["init", "-q"],
                    ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q"]
                    + ["--allow-empty", "--no-gpg-sign", "-m", "i"],
                    ["worktree", "add", "-q", str(worktree)],
                ):
                    subprocess.run(["git", "-C", str(main), *command], check=True)
                rex_run.pre_trust(worktree)
                self.assertIs(self.trusted(worktree), True)
                self.assertIs(self.trusted(main), expected)


class LaunchScriptTests(Home):
    def command(self, **overrides):
        worktree = self.directory("work")
        brief = self.directory("brief") / "brief.md"
        brief.write_text("x")
        arguments = dict(
            role="normal",
            model=None,
            worktree=str(worktree),
            brief=str(brief),
            add_dir=[],
            review_output=None,
            review=False,
            no_pr=False,
            label="task",
            reason="why",
            callback="jim",
        )
        with patch("shutil.which", return_value="/bin/claude"):
            script = rex_run.launch_script(
                argparse.Namespace(**{**arguments, **overrides}), None
            )
        return shlex.split(script.splitlines()[-1])[1:]

    def test_the_brief_directory_is_granted_without_an_add_dir_prompt(self):
        extra = self.directory("extra")
        command = self.command(add_dir=[str(extra)])
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(
            settings,
            {"permissions": {"additionalDirectories": [str(self.home / "brief")]}},
        )
        # A directory the caller adds keeps Claude Code's own check.
        self.assertEqual(command[command.index("--add-dir") + 1], str(extra))
        self.assertEqual(command.count("--add-dir"), 1)

    def test_multiedit_is_not_denied_by_name(self):
        command = self.command()
        denied = command[command.index("--disallowedTools") + 1 : command.index("--")]
        self.assertEqual(denied, ["Edit", "Write", "NotebookEdit"])


if __name__ == "__main__":
    unittest.main()
