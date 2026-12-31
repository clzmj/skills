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
import shutil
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
        os.environ.pop("CLAUDE_CONFIG_DIR", None)  # patch.dict puts it back.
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

    def setUp(self):
        super().setUp()
        self.write({"projects": {}})

    def assert_untouched(self, path, content='{"projects": {}}'):
        rex_run.pre_trust(path)
        self.assertEqual(self.config.read_text(), content)

    def projects(self):
        return json.loads(self.config.read_text())["projects"]

    def trusted(self, path):
        return self.projects().get(str(path), {}).get("hasTrustDialogAccepted")

    def test_trusts_a_checkout_wherever_it_is(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        for relative in (
            "Developer/github/o/repo",
            "Developer/gitlab/repo",
            "Developer/arch-designs/arch-loom",
            "elsewhere",
            Path(folder.name).resolve() / "repo",  # outside $HOME
        ):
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

    def test_does_not_create_a_missing_config(self):
        path = self.repository("Developer/github/repo")
        self.config.unlink()
        rex_run.pre_trust(path)
        self.assertEqual(list(self.home.glob(".claude.json*")), [])

    def test_leaves_what_it_cannot_parse_safely_untouched(self):
        path = self.repository("Developer/github/repo")
        for content in (
            "{not json",
            "",
            "[1]",
            '{"theme": "dark"}',
            '{"projects": "odd"}',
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
                self.assert_untouched(path)

    def test_an_unexpected_failure_does_not_stop_the_launch(self):
        path = self.repository("Developer/github/repo")
        with patch.object(rex_run, "checkout", side_effect=RuntimeError):
            self.assert_untouched(path)

    def test_does_not_trust_a_directory_outside_git(self):
        plain = self.directory("plain")
        (plain / "link").symlink_to(self.repository("repo") / ".git")
        for path in (self.home, plain, plain / "link"):
            with self.subTest(path=path):
                self.assert_untouched(path)

    def symlinked_config(self):
        target = self.directory("dotfiles") / "claude.json"
        target.write_text('{"projects": {}}')
        self.config.unlink()
        self.config.symlink_to(target)
        return target

    def test_a_symlinked_config_stays_a_symlink(self):
        path = self.repository("Developer/github/repo")
        self.symlinked_config()
        rex_run.pre_trust(path)
        self.assertTrue(self.config.is_symlink())
        self.assertIs(self.trusted(path), True)

    def test_gives_up_while_the_config_lock_is_held(self):
        path = self.repository("Developer/github/repo")
        target = self.symlinked_config()
        # Claude Code locks beside the link; the target's lock is taken too.
        for held in (self.config, target):
            with self.subTest(held=held):
                lock = held.with_name(held.name + ".lock")
                lock.mkdir()
                with patch.object(rex_run, "LOCK_WAIT_SECONDS", 0.1):
                    self.assert_untouched(path)
                self.assertEqual(list(self.home.rglob("*.lock")), [lock])
                lock.rmdir()

    def test_a_symlinked_config_directory_takes_one_lock(self):
        path = self.repository("Developer/github/repo")
        real = self.directory("real-config")
        (real / ".claude.json").write_text('{"projects": {}}')
        (self.home / "linked-config").symlink_to(real)
        with (
            patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": f"{self.home}/linked-config"}),
            patch.object(rex_run, "LOCK_WAIT_SECONDS", 0.1),
        ):
            rex_run.pre_trust(path)
        data = json.loads((real / ".claude.json").read_text())
        self.assertIs(data["projects"][str(path)]["hasTrustDialogAccepted"], True)

    def test_a_lock_that_cannot_be_removed_does_not_keep_the_other(self):
        first, second = self.home / "a.json", self.home / "b.json"
        rmdir = Path.rmdir

        def stuck(lock):
            if lock.name == "b.json.lock":  # released first
                raise OSError
            rmdir(lock)

        with patch.object(Path, "rmdir", stuck):
            with rex_run.config_lock(first, second):
                pass
        self.assertEqual([p.name for p in self.home.glob("*.lock")], ["b.json.lock"])

    def test_the_config_is_flushed_to_disk_before_it_replaces_the_old_one(self):
        path = self.repository("Developer/github/repo")
        calls = []
        with (
            patch("os.fsync", side_effect=lambda _: calls.append("fsync")),
            patch("os.replace", side_effect=lambda *_: calls.append("replace")),
        ):
            rex_run.pre_trust(path)
        self.assertEqual(calls, ["fsync", "replace"])

    def test_follows_claude_config_dir(self):
        path = self.repository("Developer/github/repo")
        moved = self.directory("claude-config") / ".claude.json"
        moved.write_text('{"projects": {}}')
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(moved.parent)}):
            self.assert_untouched(path)
        data = json.loads(moved.read_text())
        self.assertIs(data["projects"][str(path)]["hasTrustDialogAccepted"], True)

    def git(self, path, *arguments):
        identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "-C", str(path), *identity, *arguments], check=True)

    def commit(self, path):
        (path / "tracked").write_text("x")
        self.git(path, "add", "tracked")
        self.git(path, "commit", "-q", "--no-gpg-sign", "-m", "i")

    def add_worktree(self, repository, relative):
        path = self.home / relative
        self.git(repository, "worktree", "add", "-q", "-b", path.name, str(path))
        return path

    def bare_repository(self, relative):
        source = self.repository("source")
        self.commit(source)
        path = self.home / relative
        self.git(source, "clone", "-q", "--bare", str(source), str(path))
        return path

    def assert_trusts_only(self, launched, *expected):
        rex_run.pre_trust(launched)
        self.assertEqual(set(self.projects()), {str(path) for path in expected})

    def test_a_worktree_also_trusts_its_repository_wherever_it_is(self):
        main = self.repository("Developer/arch-designs/repo")
        self.commit(main)
        worktree = self.add_worktree(main, "elsewhere/wt")
        self.assert_trusts_only(worktree, worktree, main)

    def test_trusts_home_when_home_is_the_checkout(self):
        self.git(self.home, "init", "-q")
        self.commit(self.home)
        self.assert_trusts_only(self.home, self.home)

    def test_a_bare_dot_git_does_not_make_its_folder_trusted(self):
        for folder in ("proj", "."):  # "." puts the bare repository in $HOME.
            with self.subTest(folder=folder):
                self.write({"projects": {}})
                bare = self.bare_repository(Path(folder) / ".git")
                worktree = self.add_worktree(bare, f"trees/{bare.parent.name}")
                self.assert_trusts_only(worktree, worktree)
                shutil.rmtree(bare)
                shutil.rmtree(self.home / "source")

    def test_a_separate_git_dir_named_dot_git_trusts_its_folder(self):
        # git names the folder as a work tree, and launching into it trusts it.
        real = self.directory("real")
        store = self.directory("store")
        self.git(real, "init", "-q", f"--separate-git-dir={store / '.git'}")
        self.commit(real)
        worktree = self.add_worktree(real, "wt")
        self.assert_trusts_only(worktree, worktree, store)

    def test_trusts_a_main_checkout_whatever_state_its_files_are_in(self):
        def empty(main):
            self.git(main, "rm", "-q", "tracked")
            self.git(main, "commit", "-q", "--no-gpg-sign", "-m", "empty")

        def unborn(main):
            self.git(main, "symbolic-ref", "HEAD", "refs/heads/unborn")
            (main / ".git/index").unlink()
            (main / "tracked").unlink()

        def modified(main):
            (main / "tracked").write_text("changed")

        def deleted(main):
            (main / "tracked").unlink()

        def skip_worktree(main):
            self.git(main, "update-index", "--skip-worktree", "tracked")

        def assume_unchanged(main):
            self.git(main, "update-index", "--assume-unchanged", "tracked")

        def touched(main):
            os.utime(main / "tracked", (0, 0))

        def broken_submodule(main):
            (main / "tracked").write_text("changed")
            head = "1" * 40
            self.git(main, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
            (main / "sub").mkdir()
            (main / "sub/.git").write_text("gitdir: /nonexistent\n")

        def sparse(main):
            self.git(main, "sparse-checkout", "set", "--no-cone", "/absent")
            self.assertFalse((main / "tracked").exists())

        for state in (
            empty,
            unborn,
            modified,
            deleted,
            skip_worktree,
            assume_unchanged,
            touched,
            broken_submodule,
            sparse,
        ):
            with self.subTest(state=state.__name__):
                self.write({"projects": {}})
                main = self.repository(f"{state.__name__}/main")
                self.commit(main)
                worktree = self.add_worktree(
                    main, f"{state.__name__}/wt-{state.__name__}"
                )
                state(main)
                self.assert_trusts_only(worktree, worktree, main)

    def test_trusts_a_copied_checkout_with_stale_index_stat_data(self):
        source = self.repository("source")
        self.commit(source)
        main = self.home / "copy"
        shutil.copytree(source, main)
        worktree = self.add_worktree(main, "wt")
        self.assert_trusts_only(worktree, worktree, main)

    def test_does_not_trust_a_main_folder_whose_work_tree_is_elsewhere(self):
        main = self.repository("main")
        self.commit(main)
        worktree = self.add_worktree(main, "wt")
        self.git(main, "config", "core.worktree", str(self.directory("other")))
        self.assert_trusts_only(worktree, worktree)

    def test_a_repository_that_cannot_be_checked_still_trusts_the_worktree(self):
        main = self.repository("repo")
        self.commit(main)
        worktree = self.add_worktree(main, "wt")
        read = rex_run.git

        def fail_in_main(path, *arguments):
            if path == main:
                raise subprocess.TimeoutExpired("git", 10)
            return read(path, *arguments)

        with patch.object(rex_run, "git", fail_in_main):
            self.assert_trusts_only(worktree, worktree)

    def test_a_main_path_that_is_not_utf8_keeps_the_worktree_trusted(self):
        try:
            main = self.repository(os.fsdecode(b"ma\xffin"))
        except OSError:
            self.skipTest("the filesystem refuses names that are not UTF-8")
        self.commit(main)
        worktree = self.add_worktree(main, "wt")
        self.assert_trusts_only(worktree, worktree)

    def test_records_a_symlinked_checkout_under_its_resolved_path(self):
        path = self.repository("repo")
        (self.home / "link").symlink_to(path)
        self.assert_trusts_only(self.home / "link", path)


class LaunchRecordTests(Home):
    def mode_args(self, *extra):
        worktree = self.directory("repo")
        brief = self.home / "brief.md"
        brief.write_text("brief")
        return [
            "--mode",
            "review",
            "--label",
            "PER-62",
            "--worktree",
            str(worktree),
            "--brief",
            str(brief),
            "--callback",
            "bot",
            *extra,
        ]

    def test_mode_positional_ticket_defaults_and_refuses_before_effects(self):
        argv = self.mode_args("PER-62-1")
        with (
            patch.object(
                rex_run.ticket_guard, "load", side_effect=AssertionError("ticket read")
            ),
            patch.object(rex_run, "pre_trust", side_effect=AssertionError("trust")),
            patch.object(rex_run, "open_tab", side_effect=AssertionError("pane")),
        ):
            self.assertEqual(rex_run.main(argv), rex_run.Refusal.UNSUPPORTED_PROFILE)

    def test_mode_rejects_model_effort_and_guard_profile_conflicts(self):
        base = self.mode_args("PER-62-1")
        for option in (
            ("--model", "sonnet"),
            ("--effort", "low"),
            ("--guard-profile", "implement"),
        ):
            with self.subTest(option=option), self.assertRaises(SystemExit):
                rex_run.main([*base, *option])

    def test_mode_accepts_explicit_matching_tier_and_effort(self):
        selected = rex_run.runtime_policy.resolve(
            "review", tier="default", effort="medium"
        )
        self.assertEqual((selected.tier, selected.effort), ("default", "medium"))

    def test_a_launch_records_the_run_for_the_reaper(self):
        worktree = self.directory("repo")
        subprocess.run(["git", "init", "-q", "-b", "topic", worktree], check=True)
        subprocess.run(
            ["git", "-C", worktree, "-c", "user.name=t", "-c", "user.email=t@t"]
            + ["commit", "-qm", "x", "--allow-empty"],
            check=True,
        )
        brief = self.home / "brief.md"
        brief.write_text("x")
        argv = ["--no-ticket", "--worktree", str(worktree), "--brief", str(brief)]
        with (
            patch.object(rex_run.rex, "STATE", self.home / "state"),
            patch.object(rex_run, "launch_script", return_value=""),
            patch.object(rex_run, "open_tab", return_value=("window:1", "block:1")),
        ):
            argv += ["--label", "spike", "--reason", "why", "--role", "normal"]
            argv += ["--callback", "bot"]
            self.assertEqual(rex_run.main(argv), 0)
            (record,) = rex_run.run_records.load_records()
        self.assertEqual(
            (record.block_id, record.kind, record.task_id, record.branch),
            ("block:1", rex_run.run_records.RunKind.NO_TICKET, "spike", "topic"),
        )
        self.assertEqual((record.worktree, record.brief), (str(worktree), str(brief)))


class LaunchScriptTests(Home):
    def script(self, **overrides):
        worktree = self.directory("work")
        brief = self.directory("brief") / "brief.md"
        brief.write_text("x")
        arguments = dict(
            role="normal",
            model=None,
            worktree=str(worktree),
            brief=str(brief),
            add_dir=[],
            accept_protected=[],
            review_output=None,
            review=False,
            sandbox=False,
            no_pr=False,
            label="task",
            reason="why",
            callback="jim",
        )
        with (
            patch("shutil.which", return_value="/bin/claude"),
            patch.object(rex_run.rex, "STATE", self.home / "state"),
        ):
            script = rex_run.launch_script(
                argparse.Namespace(**{**arguments, **overrides}), None
            )
        return script

    def command(self, **overrides):
        return shlex.split(self.script(**overrides).splitlines()[-1])[1:]

    def test_every_review_gets_a_compose_project_of_its_own(self):
        brief = self.directory("named") / "brief.md"
        brief.write_text("```env\nCOMPOSE_PROJECT_NAME=per57\n```\n")
        with patch.object(rex_run.rex, "STATE", self.home / "state"):
            plain = self.home / "plain.md"
            plain.write_text("x")
            run = rex_run.compose_project("PER-57", plain, False)
            reviews = [rex_run.compose_project("PER-57", brief, True) for _ in range(2)]
        self.assertEqual(run, "per57")
        self.assertEqual(reviews, ["per57-review-1", "per57-review-2"])

    def test_a_compose_name_outside_the_env_block_is_ignored(self):
        brief = self.directory("prose") / "brief.md"
        brief.write_text(
            "COMPOSE_PROJECT_NAME=bare\n```sh\nCOMPOSE_PROJECT_NAME=sh\n```\n"
            "```env\nFOO=1\n```\nCOMPOSE_PROJECT_NAME=after\n"
        )
        self.assertEqual(rex_run.compose_project("PER-57", brief, False), "per57")

    def test_the_tab_reads_the_config_that_was_trusted(self):
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / "cfg")}):
            script = self.script()
        self.assertIn(f"export CLAUDE_CONFIG_DIR={self.home / 'cfg'}\n", script)

    def test_the_brief_directory_is_granted_without_an_add_dir_prompt(self):
        extra = self.directory("extra")
        command = self.command(add_dir=[str(extra)])
        settings = json.loads(
            Path(command[command.index("--settings") + 1]).read_text()
        )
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
