#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Ticket guardrail: launcher refusals, hook enforcement, callback fields, install."""

import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import grokbot_callback as callback
import install_hooks as installer
import ticket_guard

SCRIPTS = Path(__file__).resolve().parent
TICKET_ID = "PER-7"
OTHER_ID = "PER-8"
LINEAR = "https://linear.app/clzmj/issue/"
URL = LINEAR + "PER-7/demo-ticket"
OTHER_URL = LINEAR + "PER-8/other"
PR_OPEN = '[{"url": "u", "state": "OPEN"}]'
TASK = "demo-task"
claude_code_warning = installer.claude_code_warning  # unpatched, for its own tests
VALID_IDENTIFIERS = (
    "ISA-7",
    "MUL-7",
    "AE-7",
    "PER-7",
    "LOM-6",
    "NRT-6",
    "RVL-6",
    "A1-12",
    "ABCDEFGHIJ-1",
)
INVALID_IDENTIFIERS = (
    "lom-6",
    "Lom-6",
    "LOM-",
    "LOM",
    "LOM-06",
    "LOM-0",
    "1AB-6",
    "ABCDEFGHIJK-1",
    # A team key is 2 to 10 characters.
    "A-1",
    "LO_M-6",
    "LOM-6x",
    "xx/LOM-6",
    "LOM-6-7",
    "LOM-\u0666",
)


def write_record(home, task=TASK, raw=None, age_hours=0.0, **fields):
    path = home / ".local/state/agent-tickets" / f"{task}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "task_id": task,
        "ticket_url": URL,
        "ticket_id": TICKET_ID,
        "status": "In Progress",
        "verified_at": (datetime.now(UTC) - timedelta(hours=age_hours)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "verified_by": "dinesh",
        **fields,
    }
    path.write_text(raw if raw is not None else json.dumps(record))
    path.chmod(0o600)
    return path


class Sandbox(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.rex_log = self.home / "rex.log"
        self.fake(
            "rex",
            f'echo "$@" >> {shlex.quote(str(self.rex_log))}\n'
            'echo \'{"window_id": "w1", "block_ids": ["b1"]}\'\n',
        )
        self.fake(
            "claude",
            'env > "$HOME/claude.env"\nprintf "%s\\n" "$@" > "$HOME/claude.args"\n',
        )
        self.worktree = self.home / "work tree"
        self.worktree.mkdir()
        self.brief = self.home / "brief dir" / "brief.md"
        self.brief.parent.mkdir()
        self.brief.write_text("do it")
        self.environment = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "REX_SERVER": "unix:///nowhere",
            "REX_VISIBLE_STATE_DIR": str(self.home / "state"),
        }

    def fake(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)


class LauncherTests(Sandbox):
    def launch(self, *extra, **overrides):
        options = {
            "ticket": URL,
            "label": TASK,
            "role": "normal",
            "worktree": str(self.worktree),
            "brief": str(self.brief),
            "callback": "dinesh",
            "session": "s1",
            **overrides,
        }
        argv = [item for key, value in options.items() for item in (f"--{key}", value)]
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "rex_run.py"), *argv, *extra],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def assert_refused(self, result, code, text):
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertIn(text, result.stderr)
        self.assertFalse(self.rex_log.exists(), "a refused run must not open a tab")

    def test_refuses_without_record(self):
        self.assert_refused(self.launch(), 4, "no ticket record")

    def test_refuses_bad_ticket_argument(self):
        write_record(self.home)
        for value in (
            "nonsense",
            "https://app.example.com/p/4233f9dc5b7981c3ba8dd57a99b94956",
            *INVALID_IDENTIFIERS,
            *(f"{LINEAR}{identifier}/a-slug" for identifier in INVALID_IDENTIFIERS),
            "https://evil.example/clzmj/issue/PER-7/x",
            "https://linear.app/other/issue/PER-7/x",
            "http://linear.app/clzmj/issue/PER-7",
        ):
            with self.subTest(value=value):
                self.assert_refused(self.launch(ticket=value), 11, "not a Linear")

    def test_accepts_identifier_or_issue_url_for_every_team(self):
        for identifier in VALID_IDENTIFIERS:
            url = f"{LINEAR}{identifier}/a-slug"
            write_record(self.home, ticket_id=identifier, ticket_url=url)
            for value in (identifier, url, f"{LINEAR}{identifier}"):
                with self.subTest(value=value):
                    result = self.launch(ticket=value)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_refuses_a_record_whose_ticket_is_not_an_issue(self):
        for identifier in INVALID_IDENTIFIERS:
            write_record(
                self.home,
                ticket_id=identifier,
                ticket_url=f"{LINEAR}{identifier}/a-slug",
            )
            with self.subTest(identifier=identifier):
                self.assert_refused(self.launch(ticket=TICKET_ID), 5, "invalid")

    def test_refuses_a_record_whose_url_is_not_its_ticket(self):
        for url in (
            f"{LINEAR}RVL-6/a-slug",
            "https://linear.app/other/issue/LOM-6/a-slug",
            "https://evil.example/clzmj/issue/LOM-6/a-slug",
            "http://linear.app/clzmj/issue/LOM-6/a-slug",
        ):
            write_record(self.home, ticket_id="LOM-6", ticket_url=url)
            with self.subTest(url=url):
                self.assert_refused(self.launch(ticket="LOM-6"), 5, "invalid")

    def test_refuses_other_ticket(self):
        write_record(self.home)
        self.assert_refused(self.launch(ticket=OTHER_ID), 10, "does not match")

    def test_refuses_wrong_task_id(self):
        write_record(self.home, task_id="other-task")
        self.assert_refused(self.launch(), 6, "task id")

    def test_refuses_closed_status(self):
        for status in ("Done", "Canceled", "Duplicate"):
            write_record(self.home, status=status)
            self.assert_refused(self.launch(), 7, status)

    def test_refuses_stale_record(self):
        write_record(self.home, age_hours=25)
        self.assert_refused(self.launch(), 8, "older than")

    def test_refuses_corrupt_record(self):
        for fields in (
            {"raw": "{"},
            {"raw": "[]"},
            {"status": "Archived"},
            {"verified_by": "me"},
            {"verified_at": "2026-01-01T00:00:00"},
            {"ticket_url": OTHER_URL},
            {"ticket_id": URL},
        ):
            write_record(self.home, **fields)
            self.assert_refused(self.launch(), 5, "invalid")

    def test_refuses_label_that_escapes_the_record_directory(self):
        self.assert_refused(self.launch(label="../x"), 3, "task id")

    def test_refuses_model_outside_policy_and_missing_paths(self):
        write_record(self.home)
        self.assert_refused(self.launch(model="gpt"), 12, "model")
        self.assert_refused(self.launch(brief=str(self.home / "none.md")), 13, "brief")
        self.assert_refused(
            self.launch(worktree=str(self.home / "none")), 13, "worktree"
        )

    def test_valid_record_opens_a_tab_that_exports_the_ticket(self):
        write_record(self.home)
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "window_id": "w1",
                "block_id": "b1",
                "ticket": {"id": TICKET_ID, "url": URL},
            },
        )
        logged = self.rex_log.read_text()
        self.assertIn(
            f"window new -s s1 {TASK} -c {self.worktree} --focus=false --keep-open --json -- /bin/sh",
            logged,
        )
        script = self.home / "state" / f"rex-run-{TASK}.sh"
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o700)
        subprocess.run(
            ["/bin/sh", str(script)],
            env={**self.environment, "GROKBOT_NO_PR": "1"},
            check=True,
        )
        environment = dict(
            line.split("=", 1)
            for line in (self.home / "claude.env").read_text().splitlines()
            if "=" in line
        )
        self.assertEqual(
            (environment["GROKBOT_TICKET"], environment["GROKBOT_TICKET_URL"]),
            (TICKET_ID, URL),
        )
        self.assertEqual(
            (environment["GROKBOT_TASK_ID"], environment["GROKBOT_CALLBACK"]),
            (TASK, "dinesh"),
        )
        self.assertEqual(environment["GROKBOT_BRIEF"], str(self.brief))
        self.assertAlmostEqual(
            int(environment["GROKBOT_LAUNCHED_AT"]), time.time(), delta=60
        )
        self.assertNotIn("GROKBOT_NO_PR", environment)
        self.assertEqual(environment["GROKBOT_AUTOCLOSE"], "1")
        arguments = (self.home / "claude.args").read_text().splitlines()
        self.assertEqual(arguments[:4], ["--model", "sonnet", "--effort", "medium"])
        self.assertIn(json.dumps(str(self.brief.parent)), "\n".join(arguments))
        for flag in (
            "--disallowedTools",
            "--permission-mode",
            "--allowedTools",
            "--setting-sources",
        ):
            self.assertNotIn(flag, arguments)
        self.assertNotIn("GROKBOT_REVIEW_OUTPUT", environment)

    def test_each_ticketed_run_gets_its_own_compose_project(self):
        write_record(self.home)
        script = self.home / "state" / f"rex-run-{TASK}.sh"
        for brief, project in (
            ("do it", "demotask"),
            ("Never run `COMPOSE_PROJECT_NAME=prose docker compose down`.", "demotask"),
            ("export COMPOSE_PROJECT_NAME=prose\n", "demotask"),
            ("```sh\nCOMPOSE_PROJECT_NAME=example\n```\n", "demotask"),
            ("```env\nCOMPOSE_PROJECT_NAME=$OTHER\n```\n", "demotask"),
            ("```env\nA=1\nexport COMPOSE_PROJECT_NAME=shared\n```\n", "shared"),
            ('```env\nCOMPOSE_PROJECT_NAME="my_db-2"\n```\n', "my_db-2"),
            ("````md\n```env\nCOMPOSE_PROJECT_NAME=quoted\n```\n````\n", "demotask"),
            ("~~~\n```env\nCOMPOSE_PROJECT_NAME=quoted\n```\n~~~\n", "demotask"),
            ("```env\nCOMPOSE_PROJECT_NAME=unclosed\n", "demotask"),
            ("```sh\nls\n```\n```env\nCOMPOSE_PROJECT_NAME=later\n```\n", "later"),
        ):
            with self.subTest(brief=brief):
                self.brief.write_text(brief)
                self.assertEqual(self.launch().returncode, 0)
                line = f"export COMPOSE_PROJECT_NAME={project}\n"
                self.assertIn(line, script.read_text())

    def test_review_and_no_pr_and_model_override(self):
        write_record(self.home)
        result = self.launch("--review", "--no-pr", model="opus")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{TASK}-review", self.rex_log.read_text())
        script = (self.home / "state" / f"rex-run-{TASK}-review.sh").read_text()
        for expected in (
            "--model opus",
            "--disallowedTools",
            "--setting-sources user ",
            "GROKBOT_REVIEW=1",
            "GROKBOT_NO_PR=1",
        ):
            self.assertIn(expected, script)
        for absent in (
            "--permission-mode",
            "--allowedTools",
            "export GROKBOT_REVIEW_OUTPUT",
            "export GROKBOT_AUTOCLOSE",
        ):
            self.assertNotIn(absent, script)
        # A reviewer must not inherit the opt-in from its caller either.
        self.assertRegex(script, r"unset [A-Z_ ]*GROKBOT_AUTOCLOSE")

    def test_review_output_allows_write_only_under_the_directory(self):
        write_record(self.home)
        output = self.home / "review out"
        output.mkdir()
        result = self.launch("--review", "--review-output", str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        script = self.home / "state" / f"rex-run-{TASK}-review.sh"
        subprocess.run(["/bin/sh", str(script)], env=self.environment, check=True)
        arguments = (self.home / "claude.args").read_text().splitlines()
        resolved = output.resolve()
        self.assertEqual(
            arguments[arguments.index("--setting-sources") : -2],
            [
                "--setting-sources",
                "user",
                "--allowedTools",
                f"Edit(/{resolved}/**)",
                "--disallowedTools",
                "Edit",
                "NotebookEdit",
            ],
        )
        self.assertIn(json.dumps(str(resolved)), "\n".join(arguments))
        self.assertNotIn("--permission-mode", arguments)
        environment = (self.home / "claude.env").read_text().splitlines()
        self.assertIn(f"GROKBOT_REVIEW_OUTPUT={resolved}", environment)

    def test_review_output_refusals(self):
        write_record(self.home)
        self.assert_refused(
            self.launch("--review-output", str(self.home)), 2, "requires --review"
        )
        globbed = self.home / "a*b"
        globbed.mkdir()
        for value, text in (
            (str(self.home / "none"), "not a directory"),
            (str(globbed), "permission-rule characters"),
        ):
            self.assert_refused(
                self.launch("--review", "--review-output", value), 13, text
            )

    def test_review_output_must_be_apart_from_worktree_home_and_root(self):
        write_record(self.home)
        inside = self.worktree / "out"
        inside.mkdir()
        link = self.home / "link"
        link.symlink_to(inside)
        for value in (self.worktree, inside, link, self.home, self.home.parent, "/"):
            self.assert_refused(
                self.launch("--review", "--review-output", str(value)),
                13,
                "must be apart",
            )

    def test_review_output_refuses_guard_state(self):
        write_record(self.home)
        for name in (
            ".claude",
            ".claude/agents",
            ".agents",
            ".local",
            ".local/bin",
            ".local/share",
            ".local/share/agent-tooling/rex",
            ".local/state/agent-tickets",
        ):
            path = self.home / name
            path.mkdir(parents=True, exist_ok=True)
            with self.subTest(name=name):
                result = self.launch("--review", "--review-output", str(path))
                self.assertEqual(result.returncode, 13, result.stderr)
                self.assertIn("guard state", result.stderr)

    def test_review_output_refusal_ignores_letter_case(self):
        write_record(self.home)
        for name in (".claude", ".local/bin"):
            (self.home / name).mkdir(parents=True)
        for name in (".CLAUDE", ".Local/BIN"):
            path = self.home / name
            path.mkdir(parents=True, exist_ok=True)  # the same directory on APFS
            with self.subTest(name=name):
                result = self.launch("--review", "--review-output", str(path))
                self.assertEqual(result.returncode, 13, result.stderr)
                self.assertIn("guard state", result.stderr)

    def test_review_output_overlapping_the_worktree_in_another_case_is_refused(self):
        write_record(self.home)
        nested = self.home / "outer" / "tree"
        nested.mkdir(parents=True)
        for worktree, output in (
            (self.worktree, self.home / "WORK TREE"),
            (self.worktree, self.home / "WORK TREE" / "x"),
            (nested, self.home / "OUTER"),
        ):
            output.mkdir(parents=True, exist_ok=True)  # the same directory on APFS
            with self.subTest(output=output):
                result = self.launch(
                    "--review",
                    "--review-output",
                    str(output),
                    worktree=str(worktree),
                )
                self.assertEqual(result.returncode, 13, result.stderr)
                self.assertIn("must be apart", result.stderr)

    def test_rex_failure_is_reported(self):
        write_record(self.home)
        self.fake("rex", "echo boom >&2\nexit 1\n")
        result = self.launch()
        self.assertEqual(result.returncode, 14, result.stderr)
        self.assertIn("boom", result.stderr)


class HookTests(Sandbox):
    def hook(self, event, raw=None, **environment):
        data = (
            raw
            if raw is not None
            else json.dumps({"hook_event_name": event, "tool_name": "Bash"})
        )
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "ticket_guard.py"), "hook"],
            input=data,
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin", **environment},
            capture_output=True,
            text=True,
            check=False,
        )

    def assert_blocked(self, **environment):
        prompt = self.hook("UserPromptSubmit", **environment)
        self.assertEqual(prompt.returncode, 0, prompt.stderr)
        self.assertEqual(json.loads(prompt.stdout)["decision"], "block")
        tool = json.loads(self.hook("PreToolUse", **environment).stdout)[
            "hookSpecificOutput"
        ]
        self.assertEqual(
            (tool["hookEventName"], tool["permissionDecision"]), ("PreToolUse", "deny")
        )
        self.assertTrue(tool["permissionDecisionReason"])

    VALID = {"GROKBOT_TASK_ID": TASK, "GROKBOT_TICKET": TICKET_ID}

    def test_enforced_sessions_without_a_ticket_are_blocked(self):
        for environment in (
            {"GROKBOT_CALLBACK": "dinesh"},
            {"GROKBOT_TASK_ID": TASK},
            {"REX_BLOCK": "block:1"},
        ):
            self.assert_blocked(**environment)

    def test_record_failures_are_blocked(self):
        self.assert_blocked(**self.VALID)  # missing record
        for fields in (
            {"raw": "{"},
            {"task_id": "other"},
            {"status": "Done"},
            {"age_hours": 25},
        ):
            write_record(self.home, **fields)
            self.assert_blocked(**self.VALID)
        write_record(self.home)
        self.assert_blocked(
            GROKBOT_TASK_ID=TASK
        )  # record alone, not launched with the ticket
        self.assert_blocked(GROKBOT_TASK_ID=TASK, GROKBOT_TICKET=OTHER_ID)

    def test_valid_ticket_is_allowed_without_granting_permission(self):
        write_record(self.home)
        for event in ("UserPromptSubmit", "PreToolUse"):
            result = self.hook(event, **self.VALID)
            self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        context = json.loads(self.hook("SessionStart", **self.VALID).stdout)[
            "hookSpecificOutput"
        ]
        self.assertIn(URL, context["additionalContext"])

    def test_age_limit_can_only_be_lowered(self):
        write_record(self.home, age_hours=25)
        self.assert_blocked(GROKBOT_TICKET_MAX_AGE_HOURS="48", **self.VALID)
        write_record(self.home, age_hours=2)
        self.assert_blocked(GROKBOT_TICKET_MAX_AGE_HOURS="1", **self.VALID)
        self.assert_blocked(GROKBOT_TICKET_MAX_AGE_HOURS="inf", **self.VALID)

    def test_record_must_be_a_private_regular_file(self):
        path = write_record(self.home)
        path.chmod(0o400)
        self.assertEqual(self.hook("PreToolUse", **self.VALID).stdout, "")
        for mode in (0o644, 0o640, 0o620, 0o604):
            path.chmod(mode)
            self.assert_blocked(**self.VALID)
        path.chmod(0o600)
        target = path.with_name("real.json")
        path.rename(target)
        path.symlink_to(target)
        self.assert_blocked(**self.VALID)

    def test_record_owned_by_another_user_is_refused(self):
        write_record(self.home)
        with (
            patch.object(ticket_guard.Path, "home", return_value=self.home),
            patch.object(ticket_guard.os, "getuid", return_value=os.getuid() + 1),
            self.assertRaises(ticket_guard.TicketError),
        ):
            ticket_guard.load(TASK)

    def test_unenforced_session_is_untouched(self):
        for event in ("SessionStart", "UserPromptSubmit", "PreToolUse"):
            result = self.hook(event)
            self.assertEqual(
                (result.returncode, result.stdout, result.stderr), (0, "", "")
            )
        self.assertEqual(self.hook("", raw="not json").returncode, 0)

    def test_guard_crash_fails_closed_when_enforced(self):
        for raw in ("not json", "[]"):
            self.assertEqual(self.hook("", raw=raw, REX_BLOCK="block:1").returncode, 2)


class ReviewWriteTests(Sandbox):
    def setUp(self):
        super().setUp()
        write_record(self.home)
        self.output = self.home / "review out"
        self.outside = self.home / "outside"
        (self.output / "sub").mkdir(parents=True)
        (self.outside / "deep").mkdir(parents=True)
        (self.output / "escape").symlink_to(self.outside)
        (self.output / "dangling").symlink_to(self.outside / "new.md")
        (self.outside / "back").symlink_to(self.output / "sub")
        self.session = {
            "GROKBOT_TASK_ID": TASK,
            "GROKBOT_TICKET": TICKET_ID,
            "GROKBOT_REVIEW": "1",
            "GROKBOT_REVIEW_OUTPUT": str(self.output),
        }

    def call(self, tool, target, raw=None, **environment):
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        data = {
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": {key: str(target)},
        }
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "ticket_guard.py")],
            input=raw or json.dumps(data),
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin", **environment},
            capture_output=True,
            text=True,
            check=False,
        )

    def denied(self, tool, target, **environment):
        result = self.call(tool, target, **environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        if not result.stdout:
            return False
        decision = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        return True

    TOOLS = ("Write", "Edit", "NotebookEdit")

    def test_a_review_may_not_name_another_compose_project(self):
        for command, blocked in (
            ("docker compose -p per57 down -v", True),
            ("docker compose --project-name=per57 down -v", True),
            ("COMPOSE_PROJECT_NAME=per57 docker compose down -v", True),
            ("unset COMPOSE_PROJECT_NAME && docker compose down -v", True),
            ("env -u COMPOSE_PROJECT_NAME docker compose down -v", True),
            ("docker compose -pper57 down -v", True),
            ("docker compose -p per57 exec db psql", True),
            ("docker compose exec -p per57 db psql", True),
            ("docker-compose -f a.yml -p per57 exec db ls", True),
            ("cd x\ndocker --context c compose -p per57 down", True),
            ("true && (docker compose -p per57 down)", True),
            ("bash -lc 'docker compose -p per57 down -v'", True),
            ('echo "$(docker compose -p per57 down -v)"', True),
            ("export COMPOSE_PROJECT_NAME=per57; docker compose down -v", True),
            ("env -i PATH=$PATH docker compose down -v", True),
            ("env --unset=COMPOSE_PROJECT_NAME docker compose down -v", True),
            ("docker compose -p per57 down # it's unparseable", True),
            ("docker compose down -v", False),
            ("docker compose -p per57_review_1 exec db ls", False),
            ("env -u COMPOSE_PROJECT_NAME docker compose down -v", True),
            (
                "env -u UNRELATED_VARIABLE docker compose -p per57_review_1 down -v",
                False,
            ),
            ("export -n COMPOSE_PROJECT_NAME; docker compose down -v", True),
            (
                "export -n UNRELATED_VARIABLE; docker compose -p per57_review_1 down -v",
                False,
            ),
            ("env -i docker compose down -v", True),
            (
                "env -i COMPOSE_PROJECT_NAME=per57_review_1 docker compose down -v",
                False,
            ),
            ("sudo docker compose down -v", True),
            ("sudo docker compose -p per57_review_1 down -v", False),
            ("sh -c 'docker compose -p other down -v'", True),
            ("sh -c 'docker compose -p per57_review_1 down -v'", False),
            ('eval "docker compose -p other down -v"', True),
            ('eval "docker compose -p per57_review_1 down -v"', False),
            ("readonly COMPOSE_PROJECT_NAME; docker compose down -v", True),
            (
                "readonly COMPOSE_PROJECT_NAME=per57_review_1; docker compose down -v",
                False,
            ),
            ("docker-compose -p other down -v", True),
            ("docker-compose -p per57_review_1 down -v", False),
            ("podman-compose -p other down -v", True),
            ("podman-compose -p per57_review_1 down -v", False),
            ("docker compose --project-name=other down -v", True),
            ("docker compose --project-name=per57_review_1 down -v", False),
            ("docker compose -pper57 down -v", True),
            ("docker compose -pper57_review_1 down -v", False),
            ("sudo -E docker compose -p other down -v", True),
            ("sudo -E docker compose -p per57_review_1 down -v", False),
            ('docker compose -p "$COMPOSE_PROJECT_NAME" exec db ls', False),
            ("COMPOSE_PROJECT_NAME=per57_review_1 docker compose exec db ls", False),
            ("docker compose exec db psql -p 5432", False),
            ("docker compose exec -u root db psql -p 5432", False),
            ('docker compose run -p "8080:80" web', False),
            ("docker compose run -p 8080:80 web", False),
            ("grep -n 'COMPOSE_PROJECT_NAME=' rex_run.py", False),
            ("git log --grep compose -p", False),
            ("rg -n COMPOSE_PROJECT_NAME env", False),
            ("grep -rn COMPOSE_PROJECT_NAME env .", False),
            ("docker compose ps && grep -n COMPOSE_PROJECT_NAME= README.md", False),
            ("sudo --preserve-env=COMPOSE_PROJECT_NAME docker compose down", False),
            ("podman compose down -v", False),
            ("podman compose -p per57_review_1 down", False),
            ('rg -n "docker\'s `compose`" README.md', False),
            ('echo "`docker compose -p per57 down`"', True),
            ("echo $COMPOSE_PROJECT_NAME", False),
            # Behind wrappers and shell keywords.
            ("timeout 60 env COMPOSE_PROJECT_NAME=x docker compose down -v", True),
            ("timeout 60 env -i docker compose down -v", True),
            ("nice env -u COMPOSE_PROJECT_NAME docker compose down -v", True),
            ("nice -n 5 env COMPOSE_PROJECT_NAME=x make down", True),
            ("command env -uCOMPOSE_PROJECT_NAME docker compose down", True),
            ("sudo -u root COMPOSE_PROJECT_NAME=x docker compose down", True),
            ("sudo docker compose down -v", True),
            ("xargs env COMPOSE_PROJECT_NAME=x docker compose down", True),
            ("xargs docker compose --project-name", True),
            ("timeout 60 docker compose --project-name per57 down", True),
            ("sh -c 'COMPOSE_PROJECT_NAME=x docker compose down'", True),
            ("sh -e -c 'docker compose -p x down'", True),
            ("bash -ceu 'docker compose -p per57 down -v'", True),
            ("sh -xec 'docker compose -p per57 down'", True),
            ("env -S'docker compose -p per57 down'", True),
            ("env --split-string='docker compose -p per57 down'", True),
            ("env -iS 'docker compose -p per57 down'", True),
            ("podman compose -p per57 down -v", True),
            ("podman compose --project-name per57 down", True),
            ("podman-compose -p per57 down", True),
            ("timeout 60 podman compose -p per57 down", True),
            ("env -i podman compose down -v", True),
            ("sudo --preserve-env=PATH docker compose down", True),
            ("bash -o pipefail -c 'docker compose -p x down'", True),
            ("COMPOSE_PROJECT_NAME=x sh -c 'docker compose down'", True),
            ("env -i bash -c 'docker compose down'", True),
            ('eval "docker compose -p per57 down -v"', True),
            ("env -S 'docker compose -p per57 down'", True),
            ("if true; then COMPOSE_PROJECT_NAME=x docker compose down; fi", True),
            ("for a in 1; do COMPOSE_PROJECT_NAME=x docker compose down; done", True),
            ("{ COMPOSE_PROJECT_NAME=x docker compose down; }", True),
            ("! COMPOSE_PROJECT_NAME=x docker compose down", True),
            ("export COMPOSE_PROJECT_NAME+=x; docker compose down", True),
            # Unparseable is refused only when it names a container tool.
            ("echo 'open", False),
            ('bash -c "echo \'open"', False),
            ("ls # it's a comment", False),
            ("cat <<'EOF' > notes.md\nit's fine\nEOF", False),
            ("docker compose down -v # it's gone", True),
            ("Docker-Compose down 'open", True),
            ("podman rm x # it's gone", True),
            ("export COMPOSE_PROJECT_NAME=x # it's set", True),
            ("dock\\\ner ps # it's split", True),
            ('bash -c "docker compose down \'open"', True),
            # Every name of a declaration command counts, wherever it stands.
            (
                "export DOCKER_BUILDKIT COMPOSE_PROJECT_NAME=per57; docker compose down -v",
                True,
            ),
            (
                "declare -x FOO COMPOSE_PROJECT_NAME=per57; docker compose down -v",
                True,
            ),
            ("unset DOCKER_HOST COMPOSE_PROJECT_NAME && docker compose down -v", True),
            ("builtin export COMPOSE_PROJECT_NAME=per57; docker compose down -v", True),
            ("builtin unset COMPOSE_PROJECT_NAME; docker compose down -v", True),
            (
                "function f { export COMPOSE_PROJECT_NAME=x; }; f; docker compose down",
                True,
            ),
            ("2>/dev/null unset COMPOSE_PROJECT_NAME; docker compose down -v", True),
            (">log 2>&1 export A COMPOSE_PROJECT_NAME=x; docker compose down", True),
            ("export -n COMPOSE_PROJECT_NAME; docker compose down -v", True),
            ("declare +x COMPOSE_PROJECT_NAME; docker compose down -v", True),
            ("typeset +x A COMPOSE_PROJECT_NAME; docker compose down -v", True),
            (
                "f() { local +x COMPOSE_PROJECT_NAME; docker compose down -v; }; f",
                True,
            ),
            ("typeset +x COMPOSE_PROJECT_NAME; docker compose down -v", True),
            ("docker compose 2>/dev/null exec db psql -p 5432", False),
            ("docker compose >log 2>&1 exec db psql -p 5432", False),
            ("docker compose 2>/dev/null -p per57 down", True),
            ("docker compose -p 2>/dev/null per57 down", True),
            ("docker compose --parallel 1 >log -p per57 down -v", True),
            ("docker compose --parallel 1 -p >log per57 down -v", True),
            ('docker compose -f ">" -p per57 down -v', True),
            ("f() { typeset COMPOSE_PROJECT_NAME; docker compose down -v; }; f", True),
            ("f() { local COMPOSE_PROJECT_NAME; docker compose down -v; }; f", True),
            ("f() { declare -x COMPOSE_PROJECT_NAME; docker compose down; }; f", True),
            ("f() { local A COMPOSE_PROJECT_NAME; docker compose down -v; }; f", True),
            ("typeset -p COMPOSE_PROJECT_NAME; docker compose down", False),
            ("command -p typeset +x COMPOSE_PROJECT_NAME; docker compose down", True),
            ("command -p declare +x COMPOSE_PROJECT_NAME; docker compose down", True),
            ("command -p typeset -p COMPOSE_PROJECT_NAME; docker compose down", False),
            ("docker compose --parallel >log 1 exec db psql -p 5432", False),
            ("docker compose --parallel 2>&1 1 exec db psql -p 5432", False),
            ('docker compose >"$(docker compose -p per57 down)" ps', True),
            ("readonly COMPOSE_PROJECT_NAME; docker compose down", True),
            ("f() { readonly -x COMPOSE_PROJECT_NAME; docker compose down; }; f", True),
            ("command -p export -n COMPOSE_PROJECT_NAME; docker compose down", True),
            ("readonly -p COMPOSE_PROJECT_NAME; docker compose down", False),
            ("export COMPOSE_PROJECT_NAME; docker compose down", False),
            ("declare -p COMPOSE_PROJECT_NAME", False),
            ("export A B=1; docker compose down", False),
            ("2>/dev/null rg -n COMPOSE_PROJECT_NAME env", False),
            ("timeout 60 docker compose down -v", False),
            ("sudo -E docker compose down", False),
            ("sudo docker compose -p per57_review_1 down", False),
            ("timeout 60 env A=1 docker compose exec -i db ls", False),
            ("bash -c 'docker compose ps'", False),
            # Systematic parser controls, also consumed by the provider corpus.
            ("bash -c 'docker compose -p per57_review_1 down'", False),
            ("sh -c 'docker compose -p per57_review_1 down'", False),
            ("zsh -c 'docker compose -p per57_review_1 down'", False),
            ("env -S 'docker compose -p per57_review_1 down'", False),
            ("env --split-string 'docker compose -p per57_review_1 down'", False),
            ("env -S'docker compose -p per57_review_1 down'", False),
            ("env --split-string='docker compose -p per57_review_1 down'", False),
            ('echo "$(docker compose -p per57_review_1 down)"', False),
            ('echo "`docker compose -p per57_review_1 down`"', False),
            (
                "docker compose -p per57_review_1 --ansi fixture exec db psql -p 5432",
                False,
            ),
            (
                "docker compose -p per57_review_1 --env-file fixture exec db psql -p 5432",
                False,
            ),
            (
                "docker compose -p per57_review_1 --file fixture exec db psql -p 5432",
                False,
            ),
            (
                "docker compose -p per57_review_1 --parallel fixture exec db psql -p 5432",
                False,
            ),
            (
                "docker compose -p per57_review_1 --profile fixture exec db psql -p 5432",
                False,
            ),
            (
                "docker compose -p per57_review_1 --progress fixture exec db psql -p 5432",
                False,
            ),
            (
                "docker compose -p per57_review_1 --project-directory fixture exec db psql -p 5432",
                False,
            ),
            ("docker compose -p per57_review_1 -f fixture exec db psql -p 5432", False),
            (
                "docker compose -p per57_review_1 exec --entrypoint -pother db true",
                False,
            ),
            ("docker compose -p per57_review_1 exec --env -pother db true", False),
            ("docker compose -p per57_review_1 exec --index -pother db true", False),
            ("docker compose -p per57_review_1 exec --label -pother db true", False),
            ("docker compose -p per57_review_1 exec --name -pother db true", False),
            ("docker compose -p per57_review_1 exec --user -pother db true", False),
            ("docker compose -p per57_review_1 exec --volume -pother db true", False),
            ("docker compose -p per57_review_1 exec --workdir -pother db true", False),
            ("docker compose -p per57_review_1 exec -e -pother db true", False),
            ("docker compose -p per57_review_1 exec -l -pother db true", False),
            ("docker compose -p per57_review_1 exec -u -pother db true", False),
            ("docker compose -p per57_review_1 exec -v -pother db true", False),
            ("docker compose -p per57_review_1 exec -w -pother db true", False),
            ("docker compose -p per57_review_1 run -p --project-name other", False),
            (
                "docker compose -p per57_review_1 run --publish --project-name other",
                False,
            ),
            (
                "docker compose -p per57_review_1 exec web app --project-name other",
                False,
            ),
            (
                "docker compose -p per57_review_1 run web app --project-name other",
                False,
            ),
            ("declare COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("env COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("export COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("function COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("local COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("nice COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("readonly COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("sudo COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("timeout COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("typeset COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("unset COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("xargs COMPOSE_PROJECT_NAME=per57_review_1 make down", False),
            ("bash -c 'docker compose -p per57 down'", True),
            ("sh -c 'docker compose -p per57 down'", True),
            ("zsh -c 'docker compose -p per57 down'", True),
            ("env -S 'docker compose -p per57 down'", True),
            ("env --split-string 'docker compose -p per57 down'", True),
            ("env -S'docker compose -p per57 down'", True),
            ("env --split-string='docker compose -p per57 down'", True),
            ('echo "$(docker compose -p per57 down)"', True),
            ('echo "`docker compose -p per57 down`"', True),
            ("docker compose -p per57 --ansi fixture exec db psql -p 5432", True),
            ("docker compose -p per57 --env-file fixture exec db psql -p 5432", True),
            ("docker compose -p per57 --file fixture exec db psql -p 5432", True),
            ("docker compose -p per57 --parallel fixture exec db psql -p 5432", True),
            ("docker compose -p per57 --profile fixture exec db psql -p 5432", True),
            ("docker compose -p per57 --progress fixture exec db psql -p 5432", True),
            (
                "docker compose -p per57 --project-directory fixture exec db psql -p 5432",
                True,
            ),
            ("docker compose -p per57 -f fixture exec db psql -p 5432", True),
            ("docker compose -p per57 exec --entrypoint -pother db true", True),
            ("docker compose -p per57 exec --env -pother db true", True),
            ("docker compose -p per57 exec --index -pother db true", True),
            ("docker compose -p per57 exec --label -pother db true", True),
            ("docker compose -p per57 exec --name -pother db true", True),
            ("docker compose -p per57 exec --user -pother db true", True),
            ("docker compose -p per57 exec --volume -pother db true", True),
            ("docker compose -p per57 exec --workdir -pother db true", True),
            ("docker compose -p per57 exec -e -pother db true", True),
            ("docker compose -p per57 exec -l -pother db true", True),
            ("docker compose -p per57 exec -u -pother db true", True),
            ("docker compose -p per57 exec -v -pother db true", True),
            ("docker compose -p per57 exec -w -pother db true", True),
            ("docker compose -p per57 run -p --project-name other", True),
            ("docker compose -p per57 run --publish --project-name other", True),
            ("docker compose -p per57 exec web app --project-name other", True),
            ("docker compose -p per57 run web app --project-name other", True),
            ("declare COMPOSE_PROJECT_NAME=per57 make down", True),
            ("env COMPOSE_PROJECT_NAME=per57 make down", True),
            ("export COMPOSE_PROJECT_NAME=per57 make down", True),
            ("function COMPOSE_PROJECT_NAME=per57 make down", True),
            ("local COMPOSE_PROJECT_NAME=per57 make down", True),
            ("nice COMPOSE_PROJECT_NAME=per57 make down", True),
            ("readonly COMPOSE_PROJECT_NAME=per57 make down", True),
            ("sudo COMPOSE_PROJECT_NAME=per57 make down", True),
            ("timeout COMPOSE_PROJECT_NAME=per57 make down", True),
            ("typeset COMPOSE_PROJECT_NAME=per57 make down", True),
            ("unset COMPOSE_PROJECT_NAME=per57 make down", True),
            ("xargs COMPOSE_PROJECT_NAME=per57 make down", True),
            ("COMPOSE_PROJECT_NAME+=per57_review_1 docker compose down", True),
            ("COMPOSE_PROJECT_NAME=per57_review_1 docker compose down", False),
        ):
            data = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
            }
            with self.subTest(command=command):
                own = {"COMPOSE_PROJECT_NAME": "per57_review_1"}
                result = self.call(
                    "Bash", "", raw=json.dumps(data), **self.session, **own
                )
                self.assertEqual("deny" in result.stdout, blocked, result.stderr)

    def test_a_review_monitor_may_not_name_another_compose_project(self):
        for command, blocked in (
            ("docker compose -p per57 down -v", True),
            ("bash -ceu 'docker compose -p per57 down -v'", True),
            ("podman compose -p per57 down", True),
            ("rg -n COMPOSE_PROJECT_NAME env", False),
            ("docker compose -p per57_review_1 exec db ls", False),
            ("env -u COMPOSE_PROJECT_NAME docker compose down -v", True),
            (
                "env -u UNRELATED_VARIABLE docker compose -p per57_review_1 down -v",
                False,
            ),
            ("export -n COMPOSE_PROJECT_NAME; docker compose down -v", True),
            (
                "export -n UNRELATED_VARIABLE; docker compose -p per57_review_1 down -v",
                False,
            ),
            ("env -i podman compose down -v", True),
            (
                "env -i COMPOSE_PROJECT_NAME=per57_review_1 podman compose down -v",
                False,
            ),
            ("sudo docker-compose down -v", True),
            ("sudo docker-compose -p per57_review_1 down -v", False),
            ("sh -c 'podman-compose -p other down -v'", True),
            ("sh -c 'podman-compose -p per57_review_1 down -v'", False),
            ('eval "podman compose -p other down -v"', True),
            ('eval "podman compose -p per57_review_1 down -v"', False),
            ("readonly COMPOSE_PROJECT_NAME; podman compose down -v", True),
            (
                "readonly COMPOSE_PROJECT_NAME=per57_review_1; podman compose down -v",
                False,
            ),
            ("podman compose --project-name=other down -v", True),
            ("podman compose --project-name=per57_review_1 down -v", False),
            ("podman compose -pper57 down -v", True),
            ("podman compose -pper57_review_1 down -v", False),
        ):
            for tool in ("Bash", "Monitor"):
                data = {
                    "hook_event_name": "PreToolUse",
                    "tool_name": tool,
                    "tool_input": {"command": command},
                }
                with self.subTest(tool=tool, command=command):
                    own = {"COMPOSE_PROJECT_NAME": "per57_review_1"}
                    result = self.call(
                        tool, "", raw=json.dumps(data), **self.session, **own
                    )
                    self.assertEqual("deny" in result.stdout, blocked, result.stderr)

    def test_writes_inside_the_directory_are_allowed(self):
        for tool in self.TOOLS:
            for target in (
                self.output / "a.md",
                self.output / "new" / "a.md",
                self.output / "sub" / ".." / "a.md",
            ):
                with self.subTest(tool=tool, target=target):
                    self.assertFalse(self.denied(tool, target, **self.session))

    def test_writes_outside_the_directory_are_denied(self):
        for tool in self.TOOLS:
            for target in (
                self.outside / "a.md",
                f"{self.output}/../outside/a.md",
                f"{self.output}-sibling/a.md",
                self.output / "escape" / "a.md",
                self.output / "dangling",
                f"{self.output}/escape/deep/../../a.md",
                f"{self.outside}/back/../a.md",  # lexically outside, physically inside
                "relative.md",
            ):
                with self.subTest(tool=tool, target=target):
                    self.assertTrue(self.denied(tool, target, **self.session))

    def test_directory_swapped_for_a_symlink_is_denied(self):
        moved = self.home / "moved"
        self.output.rename(moved)
        self.output.symlink_to(self.outside)
        self.assertTrue(self.denied("Write", self.output / "a.md", **self.session))

    def test_unsafe_output_directory_denies_every_write(self):
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        (self.home / ".agents").symlink_to(dotfiles)
        for output in (
            "/",
            self.home,
            self.home.parent,
            self.home / ".claude",
            self.home / ".claude" / "agents",
            self.home / ".local",
            self.home / ".local/share/agent-tooling",
            self.home / ".local/state/agent-tickets",
            dotfiles,
            self.home / ".CLAUDE",
            self.home / ".AGENTS",  # guard directory spelled in another case
            self.home / ".local/BIN",  # does not exist yet
            str(self.home).upper(),
        ):
            self.session["GROKBOT_REVIEW_OUTPUT"] = str(output)
            with self.subTest(output=output):
                target = Path(output) / "a.md"
                self.assertTrue(self.denied("Write", target, **self.session))

    def test_output_directory_alone_is_enough_to_guard(self):
        del self.session["GROKBOT_REVIEW"]
        self.assertTrue(self.denied("Write", self.outside / "a.md", **self.session))

    def test_review_without_an_output_directory_denies_every_write(self):
        del self.session["GROKBOT_REVIEW_OUTPUT"]
        for tool in self.TOOLS:
            self.assertTrue(
                self.denied(tool, self.output / "a.md", **self.session), tool
            )
        self.assertFalse(self.denied("Bash", "x", **self.session))

    def test_other_sessions_and_tools_are_untouched(self):
        plain = {"GROKBOT_TASK_ID": TASK, "GROKBOT_TICKET": TICKET_ID}
        self.assertFalse(self.denied("Write", self.outside / "a.md", **plain))
        self.assertFalse(self.denied("Read", self.outside / "a.md", **self.session))

    def test_malformed_input_fails_closed(self):
        event = '"hook_event_name": "PreToolUse"'
        for raw in (
            "not json",
            f"{{{event}}}",
            f'{{{event}, "tool_name": "Write"}}',
            f'{{{event}, "tool_name": "Write", "tool_input": {{"file_path": 1}}}}',
            f'{{{event}, "tool_name": "Write", "tool_input": {{"file_path": "/a\\u0000"}}}}',
        ):
            with self.subTest(raw=raw):
                result = self.call("Write", "", raw=raw, **self.session)
                self.assertEqual(result.returncode, 2, result.stdout)


class CallbackTicketTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.spooled = []
        environment = {
            "HOME": str(self.home),
            "GROKBOT_CALLBACK": "dinesh",
            "GROKBOT_TASK_ID": TASK,
            "GROKBOT_TICKET": TICKET_ID,
            "GROKBOT_BRIEF": str(self.brief),
        }
        for item in (
            patch.dict(os.environ, environment, clear=True),
            patch.object(callback.rex, "STATE", self.home / "state"),
            patch.object(
                callback,
                "git_metadata",
                return_value={
                    "repo": str(self.worktree),
                    "branch": "feat",
                    "head_sha": "abc",
                },
            ),
            patch.object(callback, "spool", side_effect=self.spooled.append),
        ):
            item.start()
            self.addCleanup(item.stop)

    def finish(
        self, session="f0578d19", gh=(0, "[]"), name="Stop", agent="claude", **fields
    ):
        base = {"session_id": session, "cwd": str(self.worktree)}
        callback.notify(agent, {**base, "hook_event_name": "UserPromptSubmit"})
        self.spooled.clear()
        callback.notify(
            agent,
            {**base, "hook_event_name": name, "last_assistant_message": "ok", **fields},
        )
        return self.body(gh)

    def body(self, gh=(0, "[]")):
        completed = subprocess.CompletedProcess([], gh[0], gh[1], "")
        with patch.object(callback.subprocess, "run", return_value=completed):
            return callback.payload(self.spooled[-1])

    def assert_blocked_label(self, body):
        self.assertEqual(body["suggested_label"], "Blocked")

    def assert_suggested(self, body, status, reason=False):
        self.assertEqual(
            (body["ticket_id"], body["ticket_url"], body["suggested_status"]),
            (TICKET_ID, URL, status),
        )
        self.assertEqual("status_reason" in body, reason)

    def test_open_pr_suggests_in_review(self):
        write_record(self.home)
        body = self.finish(
            gh=(0, '[{"url": "https://github.com/o/r/pull/1", "state": "OPEN"}]')
        )
        self.assert_suggested(body, "In Progress", reason=True)
        self.assertEqual(
            (body["event"], body["pr_url"]),
            ("run_finished", "https://github.com/o/r/pull/1"),
        )

    def test_no_pr_brief_suggests_done_and_otherwise_in_progress(self):
        write_record(self.home)
        body = self.finish(session="a")
        self.assert_suggested(body, "In Progress", reason=True)
        self.assertNotIn("pr_url", body)
        self.assert_suggested(
            self.finish(session="b", gh=(1, "")), "In Progress", reason=True
        )
        with patch.dict(os.environ, {"GROKBOT_NO_PR": "1"}):
            self.assert_suggested(self.finish(session="c"), "Done")
        with patch.dict(os.environ, {"GROKBOT_REVIEW": "1"}):
            self.assert_suggested(self.finish(session="d"), "In Progress", reason=True)

    def test_failed_and_blocked_runs(self):
        write_record(self.home)
        body = self.finish(session="a", name="StopFailure", error="rate_limit")
        self.assert_suggested(body, "In Progress", reason=True)
        self.assertIn("rate_limit", body["status_reason"])
        (self.brief.parent / "QUESTION.md").write_text("?")
        os.utime(self.brief.parent / "QUESTION.md", (4_000_000_000, 4_000_000_000))
        self.assert_blocked_label(self.finish(session="b"))

    def test_only_questions_suggest_blocked(self):
        write_record(self.home)
        body = self.finish(
            session="a",
            name="PermissionRequest",
            tool_name="Bash",
            tool_input={"command": "x"},
        )
        self.assertEqual((body["event"], body["ticket_id"]), ("needs_input", TICKET_ID))
        self.assertNotIn("suggested_status", body)
        self.assert_blocked_label(
            self.finish(
                session="b",
                name="PermissionRequest",
                tool_name="AskUserQuestion",
                tool_input={"questions": []},
            )
        )
        self.assert_blocked_label(
            self.finish(
                session="c",
                name="Notification",
                notification_type="elicitation_dialog",
                message="which?",
            )
        )

    def test_merged_pr_of_this_head_suggests_done_and_open_wins(self):
        write_record(self.home)
        merged = {
            "url": "https://github.com/o/r/pull/1",
            "state": "MERGED",
            "headRefOid": "abc",
        }
        older = {**merged, "url": "https://github.com/o/r/pull/0", "headRefOid": "old"}
        closed = {**merged, "state": "CLOSED"}
        opened = {**merged, "url": "https://github.com/o/r/pull/2", "state": "OPEN"}
        body = self.finish(session="a", gh=(0, json.dumps([merged])))
        self.assert_suggested(body, "Done")
        self.assertEqual(body["pr_url"], merged["url"])
        body = self.finish(session="b", gh=(0, json.dumps([merged, opened])))
        self.assert_suggested(body, "In Progress", reason=True)
        self.assertEqual(body["pr_url"], opened["url"])
        body = self.finish(session="c", gh=(0, json.dumps([older, closed])))
        self.assert_suggested(body, "In Progress", reason=True)
        self.assertNotIn("pr_url", body)
        with patch.object(
            callback.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "[]", ""),
        ) as run:
            callback.payload(self.spooled[-1])
        self.assertIn("all", run.call_args.args[0])

    def test_enforced_run_without_ticket_is_rejected_not_finished(self):
        callback.notify(
            "claude",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "a",
                "cwd": str(self.worktree),
            },
        )
        callback.notify(
            "claude",
            {"hook_event_name": "Stop", "session_id": "a", "cwd": str(self.worktree)},
        )
        self.assertEqual(
            {item["event"] for item in self.spooled}, {"run_rejected_no_ticket"}
        )
        body = self.body()
        self.assertEqual(
            (body["event"], body["status"]), ("run_rejected_no_ticket", "failed")
        )
        self.assertIn("no ticket record", body["status_reason"])
        self.assertNotIn("suggested_status", body)

    def notify(self, name, **fields):
        callback.notify(
            "claude",
            {
                "hook_event_name": name,
                "session_id": "a",
                "cwd": str(self.worktree),
                **fields,
            },
        )

    def test_record_aging_or_closing_mid_run_still_finishes_once(self):
        for fields in ({"age_hours": 25}, {"status": "Done"}):
            with (
                self.subTest(fields=fields),
                patch.object(
                    callback.rex,
                    "STATE",
                    self.home / f"state-{len(fields)}-{'status' in fields}",
                ),
            ):
                write_record(self.home)
                self.notify("UserPromptSubmit")
                self.spooled.clear()
                write_record(self.home, **fields)
                self.notify("Stop", last_assistant_message="ok")
                self.assertEqual(
                    [item["event"] for item in self.spooled], ["run_finished"]
                )
                self.assert_suggested(
                    self.body(gh=(0, PR_OPEN)), "In Progress", reason=True
                )
                self.assertEqual(self.body()["ticket_url"], URL)

    def test_idle_release_and_superseding_stop_on_an_aged_record_stay_finished(self):
        write_record(self.home)
        self.notify("UserPromptSubmit")
        self.spooled.clear()
        write_record(self.home, age_hours=25)
        task = [{"id": "shell-1", "status": "running", "type": "shell"}]
        self.notify("Stop", background_tasks=task, last_assistant_message="waiting")
        self.notify("Notification", notification_type="idle_prompt")
        self.notify("Stop", last_assistant_message="ok")
        self.assertEqual(
            [
                (item["event"], item.get("revision", 0), "ticket" in item)
                for item in self.spooled
            ],
            [("run_finished", 0, True), ("run_finished", 1, True)],
        )

    def test_rejection_is_reported_once_per_session(self):
        for _ in range(3):
            self.notify("UserPromptSubmit")
        self.assertEqual(
            [item["event"] for item in self.spooled], ["run_rejected_no_ticket"]
        )

    def test_a_second_expiry_after_a_passing_prompt_is_reported_again(self):
        for age_hours in (25, 25, 0, 25, 25):
            write_record(self.home, age_hours=age_hours)
            self.notify("UserPromptSubmit")
        self.assertEqual(
            [item["event"] for item in self.spooled],
            ["run_rejected_no_ticket"] * 2,
        )

    def test_record_deleted_mid_run_reports_the_launch_ticket_with_a_reason(self):
        with patch.dict(os.environ, {"GROKBOT_TICKET_URL": URL}):
            path = write_record(self.home)
            self.notify("UserPromptSubmit")
            self.spooled.clear()
            path.unlink()
            self.notify("PermissionRequest", tool_name="AskUserQuestion", tool_input={})
            asked = self.body()
            self.notify("Stop", last_assistant_message="ok")
            finished = self.body(gh=(0, '[{"url": "u", "state": "OPEN"}]'))
        self.assert_blocked_label(asked)
        self.assert_suggested(finished, "In Progress", reason=True)
        for body in (asked, finished):
            self.assertIn("refusal NO_RECORD", body["status_reason"])
            self.assertNotIn(str(self.home), body["status_reason"])

    def finish_after_record_deleted(self, session):
        path = write_record(self.home)
        base = {"session_id": session, "cwd": str(self.worktree)}
        callback.notify("claude", {**base, "hook_event_name": "UserPromptSubmit"})
        path.unlink()
        self.spooled.clear()
        callback.notify(
            "claude",
            {**base, "hook_event_name": "Stop", "last_assistant_message": "ok"},
        )
        return self.body(gh=(0, '[{"url": "u", "state": "OPEN"}]'))

    def test_launch_fallback_counts_only_a_question_newer_than_the_brief(self):
        question = self.brief.parent / "QUESTION.md"
        os.utime(self.brief, (2_000_000_000, 2_000_000_000))
        question.write_text("?")
        with patch.dict(os.environ, {"GROKBOT_TICKET_URL": URL}):
            # left by an earlier run in this state dir
            os.utime(question, (1_000_000_000, 1_000_000_000))
            stale = self.finish_after_record_deleted("a")
            os.utime(question, (2_000_000_001, 2_000_000_001))  # written by this run
            current = self.finish_after_record_deleted("b")
        self.assert_suggested(stale, "In Progress", reason=True)
        self.assert_blocked_label(current)

    def test_launch_fallback_prefers_the_launch_time_over_the_brief(self):
        question = self.brief.parent / "QUESTION.md"
        question.write_text("?")
        os.utime(
            self.brief, (2_000_000_000, 2_000_000_000)
        )  # edited after the question
        launched = {"GROKBOT_TICKET_URL": URL, "GROKBOT_LAUNCHED_AT": "1500000000"}
        with patch.dict(os.environ, launched):
            os.utime(question, (1_000_000_000, 1_000_000_000))
            stale = self.finish_after_record_deleted("a")
            os.utime(question, (1_600_000_000, 1_600_000_000))
            current = self.finish_after_record_deleted("b")
        self.assert_suggested(stale, "In Progress", reason=True)
        self.assert_blocked_label(current)

    def test_unusable_launch_time_falls_back_to_the_brief(self):
        question = self.brief.parent / "QUESTION.md"
        question.write_text("?")
        os.utime(self.brief, (1_000_000_000, 1_000_000_000))
        os.utime(question, (1_500_000_000, 1_500_000_000))
        for number, value in enumerate(("soon", "nan", "inf", "-inf")):
            launched = {"GROKBOT_TICKET_URL": URL, "GROKBOT_LAUNCHED_AT": value}
            with self.subTest(value=value), patch.dict(os.environ, launched):
                body = self.finish_after_record_deleted(f"s{number}")
                self.assert_blocked_label(body)

    def test_launch_ticket_fallback_needs_a_matching_id_and_url(self):
        other = OTHER_URL
        with patch.dict(os.environ, {"GROKBOT_TICKET_URL": other}):
            path = write_record(self.home)
            self.notify("UserPromptSubmit")
            path.unlink()
            self.notify("Stop", last_assistant_message="ok")
        self.assertNotIn("ticket_id", self.body())

    def test_codex_runs_are_not_rejected(self):
        self.assertEqual(self.finish(agent="codex")["event"], "run_finished")


def without_claude(test):
    stub = patch.object(installer, "claude_code_warning", return_value="")
    stub.start()
    test.addCleanup(stub.stop)


class InstalledCommandTests(Sandbox):
    """Runs the exact command strings written to settings.json, as the host shell would."""

    def setUp(self):
        super().setUp()
        without_claude(self)

    def commands(self, uv):
        with patch.object(installer.shutil, "which", return_value=str(uv)):
            installer.install(self.home, ["claude-code"])
        hooks = json.loads((self.home / ".claude/settings.json").read_text())["hooks"]
        return {
            event: handler
            for event, groups in hooks.items()
            for group in groups
            for handler in group["hooks"]
            if "ticket_guard.py" in handler["command"]
        }

    def run_hook(self, handler, event, **environment):
        return subprocess.run(
            ["/bin/sh", "-c", handler["command"]],
            input=json.dumps({"hook_event_name": event}),
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin", **environment},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_broken_runtime_fails_open_when_unenforced_and_closed_when_enforced(self):
        handlers = self.commands(self.home / "gone/uv")
        for event, handler in handlers.items():
            result = self.run_hook(handler, event)
            self.assertEqual(
                (result.returncode, result.stdout, result.stderr), (0, "", ""), event
            )
        for name in ticket_guard.ENFORCING_ENV:
            for event in ("UserPromptSubmit", "PreToolUse"):
                # Exit 2 blocks on its own, without the host honouring onFailure.
                self.assertEqual(
                    self.run_hook(handlers[event], event, **{name: "x"}).returncode, 2
                )
                self.assertEqual(handlers[event]["onFailure"], "block")

    def test_crashing_runtime_blocks_the_prompt_the_callback_would_reject(self):
        # So the callback never consumes the turn of a prompt that actually ran.
        self.fake("uv", "exit 1\n")
        handlers = self.commands(self.bin / "uv")
        for event in ("UserPromptSubmit", "PreToolUse"):
            self.assertEqual(
                self.run_hook(handlers[event], event, REX_BLOCK="b").returncode, 2
            )
            self.assertEqual(self.run_hook(handlers[event], event).returncode, 0)

    def test_uv_is_spawned_only_for_enforced_sessions_which_are_still_blocked(self):
        marker = self.home / "spawned"
        self.fake(
            "uv",
            f'touch {shlex.quote(str(marker))}\nshift 2\nexec {shlex.quote(sys.executable)} "$@"\n',
        )
        handlers = self.commands(self.bin / "uv")
        self.assertEqual(
            self.run_hook(handlers["PreToolUse"], "PreToolUse").returncode, 0
        )
        self.assertFalse(marker.exists(), "an unenforced tool call must not start uv")
        result = self.run_hook(
            handlers["PreToolUse"], "PreToolUse", REX_BLOCK="block:1"
        )
        self.assertTrue(marker.exists())
        self.assertEqual(
            json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"],
            "deny",
            result.stderr,
        )
        result = self.run_hook(
            handlers["UserPromptSubmit"], "UserPromptSubmit", GROKBOT_CALLBACK="dinesh"
        )
        self.assertEqual(json.loads(result.stdout)["decision"], "block", result.stderr)


class InstallTests(unittest.TestCase):
    def setUp(self):
        without_claude(self)

    def test_installs_guard_fail_closed_and_launcher_shim(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            with patch.object(installer.shutil, "which", return_value="/opt/tools/uv"):
                installer.install(home, ["claude-code"])
                self.assertEqual(
                    installer.install(home, ["claude-code"])["changed"], []
                )
            hooks = json.loads((home / ".claude/settings.json").read_text())["hooks"]
            guards = {
                event: (group.get("matcher"), handler.get("onFailure"))
                for event, groups in hooks.items()
                for group in groups
                for handler in group["hooks"]
                if "ticket_guard.py" in handler["command"]
            }
            self.assertEqual(
                guards,
                {
                    "SessionStart": (None, None),
                    "UserPromptSubmit": (None, "block"),
                    "PreToolUse": ("*", "block"),
                },
            )
            shim = home / ".local/bin/rex-run"
            self.assertTrue(os.access(shim, os.X_OK))
            self.assertIn(
                str(home / ".local/share/agent-tooling/rex/rex_run.py"),
                shim.read_text(),
            )
            self.assertTrue(
                (home / ".local/share/agent-tooling/rex/ticket_guard.py").exists()
            )

    def test_upgrade_keeps_user_hooks_and_makes_the_old_guard_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            old = f"env GROKBOT_QE=0 /opt/tools/uv run --script {home}/.local/share/agent-tooling/rex/ticket_guard.py hook"
            mine = {"type": "command", "command": "echo mine /tmp/ticket_guard.py"}
            settings = home / ".claude/settings.json"
            settings.parent.mkdir()
            settings.write_text(
                json.dumps(
                    {
                        "model": "opus",
                        "hooks": {
                            "PreToolUse": [
                                {
                                    "matcher": "*",
                                    "hooks": [
                                        mine,
                                        {"type": "command", "command": old},
                                    ],
                                }
                            ],
                            "Stop": [{"hooks": [mine]}],
                        },
                    }
                )
            )
            with patch.object(installer.shutil, "which", return_value="/opt/tools/uv"):
                installer.install(home, ["claude-code"])
            data = json.loads(settings.read_text())
            guards = [
                handler
                for group in data["hooks"]["PreToolUse"]
                for handler in group["hooks"]
                if handler["command"].endswith("/rex/ticket_guard.py || exit 2")
            ]
            self.assertEqual(
                [handler.get("onFailure") for handler in guards], ["block"]
            )
            self.assertNotIn(old, settings.read_text())
            for event in ("PreToolUse", "Stop"):
                self.assertIn(
                    mine,
                    [
                        handler
                        for group in data["hooks"][event]
                        for handler in group["hooks"]
                    ],
                )

            installer.uninstall_ticket_guard(home)
            data = json.loads(settings.read_text())
            commands = [
                handler["command"]
                for groups in data["hooks"].values()
                for group in groups
                for handler in group["hooks"]
            ]
            self.assertFalse(
                [command for command in commands if "/rex/ticket_guard.py" in command]
            )
            self.assertEqual(commands.count(mine["command"]), 2)
            self.assertTrue(
                any("claude_sessions.py" in command for command in commands)
            )
            self.assertEqual(data["model"], "opus")
            self.assertFalse((home / ".local/bin/rex-run").exists())
            self.assertEqual(installer.uninstall_ticket_guard(home), [])

    def test_uninstall_removes_old_guard_forms_and_prunes_empty_events(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            script = f"{home}/.local/share/agent-tooling/rex/ticket_guard.py"
            run = f"env GROKBOT_QE=0 /opt/tools/uv run --script {script}"
            commands = (f"{run} hook", f"exec {run}", f"{run} || exit 2")
            settings = home / ".claude/settings.json"
            settings.parent.mkdir()
            settings.write_text(
                json.dumps(
                    {
                        "hooks": {
                            event: [
                                {"hooks": [{"type": "command", "command": command}]}
                            ]
                            for event, command in zip(
                                ("SessionStart", "UserPromptSubmit", "PreToolUse"),
                                commands,
                                strict=True,
                            )
                        }
                    }
                )
            )
            installer.uninstall_ticket_guard(home)
            self.assertEqual(json.loads(settings.read_text())["hooks"], {})

    def test_uninstall_restores_the_foreign_rex_run_not_an_older_shim_of_ours(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            shim = home / ".local/bin/rex-run"
            shim.parent.mkdir(parents=True)
            shim.write_text("mine")
            shim.chmod(0o700)
            for stamp, uv in (("1", "/opt/tools/uv"), ("2", "/opt/other/uv")):
                with (
                    patch.object(installer.shutil, "which", return_value=uv),
                    patch.object(installer.time, "strftime", return_value=stamp),
                ):
                    installer.install(home, ["claude-code"])
            self.assertIn(str(shim), installer.uninstall_ticket_guard(home))
            self.assertEqual(shim.read_text(), "mine")
            self.assertEqual(stat.S_IMODE(shim.stat().st_mode), 0o700)
            self.assertEqual(installer.uninstall_ticket_guard(home), [])

    def test_backups_made_in_the_same_second_keep_the_foreign_rex_run(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            shim = home / ".local/bin/rex-run"
            shim.parent.mkdir(parents=True)
            stale = shim.with_name("rex-run.agent-tooling-backup-1")
            stale.write_text("stale")
            shim.write_text("mine")
            for uv in ("/opt/tools/uv", "/opt/other/uv"):
                with (
                    patch.object(installer.shutil, "which", return_value=uv),
                    patch.object(installer.time, "strftime", return_value="1"),
                ):
                    installer.install(home, ["claude-code"])
            self.assertEqual(stale.read_text(), "stale")
            installer.uninstall_ticket_guard(home)
            self.assertEqual(shim.read_text(), "mine")

    def test_foreign_rex_run_is_backed_up_and_survives_uninstall(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            shim = home / ".local/bin/rex-run"
            shim.parent.mkdir(parents=True)
            shim.write_text("mine")
            installer.uninstall_ticket_guard(home)
            self.assertEqual(shim.read_text(), "mine")
            with patch.object(installer.shutil, "which", return_value="/opt/tools/uv"):
                installer.install(home, ["claude-code"])
            self.assertEqual(
                [
                    path.read_text()
                    for path in shim.parent.glob("rex-run.agent-tooling-backup-*")
                ],
                ["mine"],
            )

    def test_uninstall_does_not_restore_a_backup_from_an_earlier_install(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            shim = home / ".local/bin/rex-run"
            shim.parent.mkdir(parents=True)
            shim.write_text("mine")
            with patch.object(installer.shutil, "which", return_value="/opt/tools/uv"):
                installer.install(home, ["claude-code"])
            installer.uninstall_ticket_guard(home)
            self.assertEqual(shim.read_text(), "mine")
            shim.unlink()  # Removed on purpose; the old backup must not come back.
            with patch.object(installer.shutil, "which", return_value="/opt/tools/uv"):
                installer.install(home, ["claude-code"])
            installer.uninstall_ticket_guard(home)
            self.assertFalse(shim.exists())

    def test_install_warns_below_claude_code_minimum_and_still_installs(self):
        for output, expected in (
            ("2.1.295 (Claude Code)", []),
            ("2.1.294 (Claude Code)", ["2.1.294"]),
            ("", ["version unknown"]),
        ):
            with tempfile.TemporaryDirectory() as folder:
                home = Path(folder).resolve()
                completed = subprocess.CompletedProcess([], 0, output, "")
                with (
                    patch.object(
                        installer.shutil, "which", return_value="/opt/tools/uv"
                    ),
                    patch.object(installer.subprocess, "run", return_value=completed),
                    patch.object(installer, "claude_code_warning", claude_code_warning),
                ):
                    receipt = installer.install(home, ["claude-code"])
                self.assertEqual(len(receipt["warnings"]), len(expected), output)
                for text in expected:
                    self.assertIn(text, receipt["warnings"][0])
                self.assertTrue((home / ".local/bin/rex-run").exists())

    def test_non_utf8_version_output_does_not_abort(self):
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "claude"
            fake.write_text("#!/bin/sh\nprintf '2.1.294 \\377\\376'\n")
            fake.chmod(0o755)
            with patch.dict(os.environ, {"PATH": folder}):
                self.assertIn("2.1.294", claude_code_warning())

    def test_codex_only_install_adds_no_guard_or_shim(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            installer.install(home, ["codex"])
            self.assertNotIn("ticket_guard", (home / ".codex/hooks.json").read_text())
            self.assertFalse((home / ".local/bin").exists())


class ReadOnlyCommandTests(unittest.TestCase):
    def test_read_only_commands(self):
        for command in (
            "cat README.md",
            "ls -la",
            "git status",
            "git -C . log --oneline",
            "git --no-pager diff HEAD~1",
            "git branch",
            "git branch --list",
            "git branch --list 'feat/*'",
            "git branch -a -v",
            "git branch --show-current",
            "git tag -l 'v*'",
            "git remote",
            "git remote -v",
            "git remote get-url origin",
            "git remote show -n origin",
            "gh auth status",
            "gh pr view 1 --json title",
            "gh run list -L 5",
            "glab auth status",
            "glab mr view 3",
            "rg foo | wc -l",
            "rg -i 'a|b;c>d$' .",
            'grep -rn "x && y" src',
            "ls; pwd && date -u +%F || true",
            "ls missing 2>/dev/null | head -5",
            "cat x 2>/dev/null",
            "hostname -s",
            "echo done",
            "printf done",
            "cat -n a b",
            "grep --color=never --file=patterns src",
            "git log --format=%H --grep=signature",
            "printf '%s %% %s' a b",
        ):
            with self.subTest(command=command):
                self.assertTrue(ticket_guard.read_only(command))

    def test_everything_else_asks(self):
        for command in (
            "",
            "rm x",
            "ls && rm -rf /",
            "cat a > b",
            "cat a >> b",
            "cat a <> b",
            "ls &> b",
            "ls 2>&1",
            "ls 2> /dev/null",
            "ls 2>/dev/nullx",
            "ls 2>/dev/null/x",
            "ls a2>/dev/null",
            "echo $(whoami)",
            'echo "$(id)"',
            "echo `id`",
            'echo "`id`"',
            "cat $HOME/x",
            "cat <(ls)",
            "cat <<EOF",
            "(ls)",
            "{ ls; }",
            "ls\nrm x",
            "ls\rrm x",
            "ls 'a\nb'",
            "ls \\\nx",
            "ls \\; rm x",
            "ls # x",
            "ls 'unterminated",
            "ls &",
            "ls & rm x",
            "ls |& sh",
            "ls ;; rm x",
            "ls;",
            "git status; touch x",
            "cat a | sh",
            "find . -exec rm {} ;",
            "sed -i s/a/b/ f",
            "env ls",
            "xargs rm",
            "FOO=1 ls",
            "/bin/ls",
            "./ls",
            "printf -v PATH .",
            "grep --filter='*:sh' x f",
            "grep --pager=sh x f",
            "grep --view=sh x f",
            "grep --save-config=f x",
            "grep --config=f x",
            "printf '\\x25n' PATH",
            "printf 'a\\n'",
            "cat --paging=always --pager=sh notes.txt",
            "cat --paging=always --pager 'touch /tmp/x' README.md",
            "cat cache --clear --target d",
            "cat cache -c",
            "cat --generate-config-file",
            "git log --format=%GK",
            "git log --format=%+GK",
            "git log '--format=%G?'",
            "git show --pretty=format:%GS",
            "git branch '--format=%(signature:grade)'",
            "git tag -l --sort=signature:key",
            "date -f +%Y +%s +2030",
            "printf %n PATH",
            "printf '%5n' PATH",
            "printf %d PATH=7",
            "printf '%*s' PATH=7 x",
            "printf -- %n PATH",
            "printf -vPATH .",
            "rg foo *",
            "git branch{,x}",
            "rg --pre sh x",
            "rg --pre=sh x",
            "rg --pre-glob x y",
            "rg --hostname-bin x y",
            "rg -z x",
            "rg --search-zip x",
            "file -C -m x",
            "file -z x",
            "date -s 2020",
            "date --set=2020",
            "date 010100002027",
            "hostname evil",
            "hostname -F x",
            "git",
            "git push",
            "git checkout x",
            "git -c core.pager=sh log",
            "git --exec-path=. status",
            "git -C",
            "git diff --output=x",
            "git diff --output x",
            "git log --outp=x",
            "git diff --ext-diff",
            "git show --textconv",
            "git log --show-signature",
            "git branch -D foo",
            "git branch -d foo",
            "git branch -m a b",
            "git branch -M a b",
            "git branch -c a b",
            "git branch -C a b",
            "git branch --delete foo",
            "git branch --move a b",
            "git branch --copy a b",
            "git branch newname",
            "git branch -v newname",
            "git branch --list -D foo",
            "git branch -u origin/x",
            "git branch --set-upstream-to=x",
            "git branch --edit-description",
            "git tag v1",
            "git tag -a v1",
            "git tag -d v1",
            "git tag -f v1",
            "git tag -l -d v1",
            "git remote add x y",
            "git remote -v add x y",
            "git remote remove x",
            "git remote update",
            "git remote show https://example.com/x",
            "git remote show ext::sh",
            "gh pr merge 1",
            "gh pr create",
            "gh api /x",
            "gh",
            "gh pr",
            "gh auth status --show-token",
            "gh auth status -t",
            "gh pr view 1 --web",
            "gh pr view -w",
            "gh repo view -cw",
            "glab mr merge 1",
            "glab auth status -t",
            "glab mr view --web",
            "glab pr view 1",
            "gh mr view 1",
        ):
            with self.subTest(command=command):
                self.assertFalse(ticket_guard.read_only(command))


class UnticketedTests(Sandbox):
    """Mode 2: planning and diagnosis without a ticket."""

    MARKER = {"GROKBOT_NO_TICKET": "1"}

    def launch(self, *argv):
        base = ["--label", TASK, "--role", "normal", "--callback", "jim"]
        base += ["--worktree", str(self.worktree), "--brief", str(self.brief)]
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "rex_run.py"),
                *base,
                "--session",
                "s1",
                *argv,
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_launch_exports_the_marker_and_keeps_the_callback(self):
        result = self.launch("--no-ticket", "--reason", "diagnosis")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "window_id": "w1",
                "block_id": "b1",
                "no_ticket": True,
                "no_ticket_reason": "diagnosis",
            },
        )
        script = self.home / "state" / f"rex-run-{TASK}.sh"
        inherited = {"GROKBOT_TICKET": TICKET_ID, "GROKBOT_TICKET_URL": URL}
        subprocess.run(
            ["/bin/sh", str(script)],
            env={**self.environment, **inherited},
            check=True,
        )
        environment = (self.home / "claude.env").read_text()
        for line in (
            "GROKBOT_NO_TICKET=1",
            "GROKBOT_NO_TICKET_REASON=diagnosis",
            "GROKBOT_CALLBACK=jim",
            f"GROKBOT_TASK_ID={TASK}",
        ):
            self.assertIn(line + "\n", environment)
        self.assertNotIn("GROKBOT_TICKET", environment.replace("GROKBOT_TICKET_", "_"))
        self.assertNotIn("GROKBOT_TICKET_URL", environment)
        self.assertNotIn("GROKBOT_AUTOCLOSE", environment)
        arguments = (self.home / "claude.args").read_text().splitlines()
        # The worktree's settings must not be able to turn the limits off.
        self.assertIn("user", arguments[arguments.index("--setting-sources") + 1])
        self.assertIn("AGENTS.md", arguments[-1])
        self.assertEqual(
            arguments[arguments.index("--disallowedTools") + 1 :][:3],
            ["Edit", "Write", "NotebookEdit"],
        )

    def test_a_ticketed_run_clears_an_inherited_marker(self):
        write_record(self.home)
        self.assertEqual(self.launch("--ticket", "PER-7").returncode, 0)
        script = self.home / "state" / f"rex-run-{TASK}.sh"
        subprocess.run(
            ["/bin/sh", str(script)],
            env={**self.environment, **self.MARKER, "GROKBOT_NO_TICKET_REASON": "x"},
            check=True,
        )
        self.assertNotIn("GROKBOT_NO_TICKET", (self.home / "claude.env").read_text())

    def test_the_launch_pre_trusts_the_checkout(self):
        checkout = self.home / "Developer/github/repo"
        checkout.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        config = self.home / ".claude.json"
        config.write_text('{"projects": {}}')
        result = self.launch(
            "--no-ticket", "--reason", "x", "--worktree", str(checkout)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        projects = json.loads(config.read_text())["projects"]
        self.assertIs(projects[str(checkout)]["hasTrustDialogAccepted"], True)

    def test_refused_combinations(self):
        for argv in (
            ["--no-ticket", "--reason", "x", "--ticket", "PER-7"],
            ["--no-ticket"],
            ["--no-ticket", "--reason", "  "],
            ["--ticket", "PER-7", "--reason", "x"],
            ["--no-ticket", "--reason", "x", "--review"],
            ["--no-ticket", "--reason", "x", "--review", "--review-output", "/tmp"],
            [],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.launch(*argv).returncode, 2)
                self.assertFalse(self.rex_log.exists())

    def test_label_must_still_be_a_task_id(self):
        result = self.launch("--no-ticket", "--reason", "x", "--label", "../x")
        self.assertEqual(result.returncode, 3, result.stderr)

    def decision(self, tool, tool_input=None, permission_mode=None, **environment):
        data = {
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": tool_input or {},
        }
        if permission_mode:
            data["permission_mode"] = permission_mode
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "ticket_guard.py"), "hook"],
            input=json.dumps(data),
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin", **environment},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        if not result.stdout:
            return None
        return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_prompts_are_not_blocked(self):
        data = json.dumps({"hook_event_name": "UserPromptSubmit"})
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "ticket_guard.py"), "hook"],
            input=data,
            env={"HOME": str(self.home), "GROKBOT_CALLBACK": "jim", **self.MARKER},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_the_marker_alone_restricts_tools(self):
        for tool in ("Write", "Edit", "NotebookEdit"):
            self.assertEqual(self.decision(tool, **self.MARKER), "deny", tool)
        for tool in ("Bash", "Monitor", "PowerShell"):
            self.assertEqual(self.decision(tool, **self.MARKER), "ask", tool)
        for tool in ("Read", "Grep", "Glob", "Agent"):
            self.assertIsNone(self.decision(tool, **self.MARKER), tool)

    def test_read_only_bash_is_left_to_the_normal_permission_mode(self):
        for command in ("git status", "cat README.md | wc -l"):
            with self.subTest(command=command):
                tool_input = {"command": command}
                self.assertIsNone(self.decision("Bash", tool_input, **self.MARKER))
                for tool in ("Monitor", "PowerShell"):
                    self.assertEqual(
                        self.decision(tool, tool_input, **self.MARKER), "ask", tool
                    )
        for tool_input in (
            {"command": "rm x"},
            {"command": 1},
            {"command": "ls", "dangerouslyDisableSandbox": True},
        ):
            with self.subTest(tool_input=tool_input):
                self.assertEqual(
                    self.decision("Bash", tool_input, **self.MARKER), "ask"
                )

    def test_real_claude_bash_hook_ignores_standard_metadata_only_for_classification(
        self,
    ):
        metadata_shapes = (
            {"description": "Check the worktree status"},
            {"timeout": 120000},
            {"run_in_background": False},
            {"run_in_background": True},
            {
                "description": "Check the worktree status",
                "timeout": 120000,
                "run_in_background": False,
            },
        )
        for command, expected_default, expected_bypass in (
            ("git status", None, None),
            ("touch x", "ask", None),
        ):
            for metadata in metadata_shapes:
                with self.subTest(command=command, metadata=metadata):
                    payload = {"command": command, **metadata}
                    self.assertEqual(
                        self.decision("Bash", payload, **self.MARKER), expected_default
                    )
                    bypass = {"permission_mode": "bypassPermissions", **self.MARKER}
                    self.assertEqual(
                        self.decision("Bash", payload, **bypass), expected_bypass
                    )

        # Recognized metadata does not make arbitrary execution read-only.
        for extra in (
            {"shell": "/bin/sh"},
            {"args": ["-c", "git status"]},
            {"env": {"PATH": "/tmp/bin"}},
            {"future_option": True},
        ):
            payload = {"command": "git status", **metadata, **extra}
            with self.subTest(extra=extra):
                self.assertEqual(self.decision("Bash", payload, **self.MARKER), "ask")
                bypass = {"permission_mode": "bypassPermissions", **self.MARKER}
                self.assertEqual(self.decision("Bash", payload, **bypass), "ask")

    def test_bypass_mode_stops_asking_about_bash_only(self):
        command = {"command": "rm x"}
        bypass = {"permission_mode": "bypassPermissions", **self.MARKER}
        self.assertIsNone(self.decision("Bash", command, **bypass))
        for mode in (None, "default", "acceptEdits", "plan"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self.decision("Bash", command, permission_mode=mode, **self.MARKER),
                    "ask",
                )
        for tool in ("Monitor", "PowerShell"):
            self.assertEqual(self.decision(tool, command, **bypass), "ask", tool)
        for tool in ("Edit", "Write", "NotebookEdit", "EnterWorktree"):
            self.assertEqual(self.decision(tool, **bypass), "deny", tool)
        self.assertEqual(self.decision("mcp__github__get_issue", **bypass), "deny")

    def test_tools_that_leave_the_session_or_add_worktrees_are_denied(self):
        for tool, tool_input in (
            ("EnterWorktree", {}),
            ("RemoteTrigger", {}),
            ("Agent", {"isolation": "worktree"}),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(self.decision(tool, tool_input, **self.MARKER), "deny")

    def test_linear_reads_and_issue_creation_pass_other_mcp_is_denied(self):
        for tool, tool_input in (
            ("mcp__claude_ai_Linear__CreateIssue", {}),
            ("mcp__claude_ai_Linear__RetrieveEntities", {}),
            ("mcp__claude_ai_Linear__SearchEntities", {}),
            ("mcp__claude_ai_Linear__ListIssues", {}),
            ("mcp__linear__get_issue", {}),
            ("mcp__linear-server__save_issue", {"team": "PER", "title": "new"}),
        ):
            with self.subTest(tool=tool):
                self.assertIsNone(self.decision(tool, tool_input, **self.MARKER))
        for tool, tool_input in (
            ("mcp__claude_ai_Linear__UpdateIssue", {}),
            ("mcp__claude_ai_Linear__DeleteIssue", {}),
            ("mcp__claude_ai_Linear__CreateIssueLabel", {}),
            ("mcp__claude_ai_Linear__PostComment", {}),
            ("mcp__linear__save_issue", {"team": "PER", "title": "t", "id": "PER-7"}),
            ("mcp__linear__save_issue", {"team": "PER", "title": "t", "issueId": "x"}),
            ("mcp__linear__save_issue", {"team": "PER", "title": "t", "issue_id": "x"}),
            (
                "mcp__linear__save_issue",
                {"team": "PER", "title": "t", "identifier": "x"},
            ),
            ("mcp__linear__save_issue", {"title": "no team"}),
            ("mcp__linear__save_issue", {"team": "PER"}),
            ("mcp__linear__save_issue", {"team": "PER", "title": ""}),
            ("mcp__linear__save_issue", {}),
            ("mcp__linear-fake__get_issue", {}),
            ("mcp__linear-fake__save_issue", {"team": "PER", "title": "t"}),
            ("mcp__linear__get_and_set", {}),
            ("mcp__claude_ai_Linear__GetAndSet", {}),
            ("mcp__github__get_issue", {}),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(self.decision(tool, tool_input, **self.MARKER), "deny")

    def test_callback_reports_an_unticketed_finish(self):
        spooled = []
        environment = {
            "HOME": str(self.home),
            "GROKBOT_CALLBACK": "jim",
            "GROKBOT_TASK_ID": TASK,
            "GROKBOT_NO_TICKET_REASON": "diagnosis",
            **self.MARKER,
        }
        metadata = {"repo": str(self.worktree), "branch": "f", "head_sha": "a"}
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(callback.rex, "STATE", self.home / "state"),
            patch.object(callback, "git_metadata", return_value=metadata),
            patch.object(callback, "spool", side_effect=spooled.append),
        ):
            base = {"session_id": "s", "cwd": str(self.worktree)}
            for name in ("UserPromptSubmit", "Stop"):
                callback.notify("claude", {**base, "hook_event_name": name})
            body = callback.payload(spooled[-1])
        self.assertNotIn("run_rejected_no_ticket", [e["event"] for e in spooled])
        self.assertEqual(
            (body["event"], body["no_ticket"], body["no_ticket_reason"]),
            ("run_finished", True, "diagnosis"),
        )
        self.assertIn("no_ticket_reason", body["untrusted"])
        for key in ("ticket_id", "ticket_url", "suggested_status", "suggested_label"):
            self.assertNotIn(key, body)


if __name__ == "__main__":
    unittest.main()
