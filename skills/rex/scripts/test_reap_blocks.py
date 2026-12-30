#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The reaper's decision, pane reading, and its CLI against fake rex and gh."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import reap_blocks as reap

SCRIPT = Path(__file__).with_name("reap_blocks.py")
RULE = "\x1b[0m\x1b[38;2;138;138;138m" + "─" * 40 + "\x1b[0m"
FOOTER = "  \x1b[38;2;171;0;63m⏵⏵ bypass permissions on\x1b[0m (shift+tab to cycle)"
GHOST = "\x1b[0m\x1b[38;2;95;95;95mmerge MR !14\x1b[0m"


def screen(prompt="", footer=FOOTER, above="● done"):
    return "\r\n".join([above, RULE, f"❯\xa0{prompt}", RULE, footer]) + "\r\n"


CLAUDE = {
    "last_exit": None,
    "child": {"invoked_path": "/x/bin/claude"},
    "foreground": {"invoked_path": "/x/bin/claude"},
}
EXITED = {"last_exit": {"exit_code": 0}}  # Rex leaves the processes out.


class PaneTests(unittest.TestCase):
    def state(self, text, process=CLAUDE):
        return reap.pane_state(process, text)

    def test_empty_and_suggested_prompts_are_idle(self):
        for prompt in ("", GHOST, "\x1b[2mTry x\x1b[22m"):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.state(screen(prompt)), reap.PaneState.IDLE)

    def test_typed_text_is_unsent(self):
        for prompt in ("fix it", GHOST + "x", "\x1b[38;2;0;76;128m/review\x1b[0m"):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.state(screen(prompt)), reap.PaneState.UNSENT)
        second_line = screen("").replace("❯\xa0", "❯\xa0\r\n  more")
        self.assertEqual(self.state(second_line), reap.PaneState.UNSENT)

    def test_running_work_is_busy(self):
        for extra in (
            "· esc to interrupt",
            "· 1 shell · ↓ to manage",
            "· 2 local agents",
            "· 1 background task",
            "· 1 monitor",
            "· 1 sh…",
        ):
            with self.subTest(extra=extra):
                text = screen(footer=f"{FOOTER} {extra}")
                self.assertEqual(self.state(text), reap.PaneState.BUSY)

    def test_anything_else_is_unreadable(self):
        dialog = "Do you want to proceed?\r\n❯ 1. Yes\r\n  2. No\r\n"
        for text in ("", dialog, screen() + "a\r\nb\r\n", "$ ls\r\n"):
            with self.subTest(text=text):
                self.assertEqual(self.state(text), reap.PaneState.UNREADABLE)

    def test_process(self):
        self.assertEqual(self.state("", EXITED), reap.PaneState.EXITED)
        shell = {**CLAUDE, "foreground": {"invoked_path": "/bin/zsh"}}
        for process in (shell, {}, {"child": None, "last_exit": None}):
            with self.subTest(process=process):
                self.assertEqual(
                    self.state(screen(), process), reap.PaneState.UNREADABLE
                )


RECORD = reap.RunRecord(
    block_id="block:one",
    kind=reap.RunKind.TICKET,
    task_id="per-9",
    ticket_id="PER-9",
    worktree="/w",
    branch="per-9",
    brief="/b/brief.md",
    launched_at=1000.0,
)
CLOSABLE = reap.Facts(
    record=RECORD,
    finished=True,
    question=False,
    pane=reap.PaneState.IDLE,
    work=reap.WorkState.DONE,
    idle_seconds=600.0,
)


class DecideTests(unittest.TestCase):
    def check(self, close, reason, **changes):
        verdict = reap.decide(replace(CLOSABLE, **changes))
        self.assertEqual((verdict.close, verdict.reason), (close, reason))

    def test_ticket_run(self):
        self.check(True, reap.Reason.WORK_DONE)
        self.check(True, reap.Reason.WORK_DONE, pane=reap.PaneState.EXITED)
        self.check(False, reap.Reason.NOT_FINISHED, finished=False)
        # A reply just given may still be being read.
        self.check(False, reap.Reason.TOO_RECENT, idle_seconds=599.0)
        self.check(False, reap.Reason.TOO_RECENT, idle_seconds=None)
        self.check(False, reap.Reason.QUESTION, question=True)
        self.check(False, reap.Reason.WORK_OPEN, work=reap.WorkState.NOT_DONE)
        self.check(False, reap.Reason.LOOKUP_FAILED, work=reap.WorkState.UNKNOWN)
        # Idle time alone never closes a ticket run.
        self.check(
            False,
            reap.Reason.WORK_OPEN,
            work=reap.WorkState.NOT_DONE,
            idle_seconds=1e9,
        )

    def test_busy_panes_are_kept(self):
        for pane, reason in (
            (reap.PaneState.BUSY, reap.Reason.BUSY),
            (reap.PaneState.UNSENT, reap.Reason.UNSENT),
            (reap.PaneState.UNREADABLE, reap.Reason.UNREADABLE),
        ):
            self.check(False, reason, pane=pane)

    def test_review_and_no_ticket_runs(self):
        for kind in (reap.RunKind.REVIEW, reap.RunKind.NO_TICKET):
            record = replace(RECORD, kind=kind)
            changes = {"record": record, "work": reap.WorkState.NOT_DONE}
            self.check(True, reap.Reason.IDLE, idle_seconds=1800.0, **changes)
            self.check(False, reap.Reason.TOO_RECENT, idle_seconds=1799.0, **changes)
            self.check(False, reap.Reason.TOO_RECENT, idle_seconds=None, **changes)
            self.check(
                False,
                reap.Reason.NOT_FINISHED,
                finished=False,
                idle_seconds=1e9,
                **changes,
            )


FAKE_REX = """
import json, os, pathlib, sys
root = pathlib.Path(os.environ["FAKE"])
world = json.loads((root / "world.json").read_text())
args = sys.argv[1:]
while args[0] in ("-S", "--timeout"):
    args = args[2:]
def save():
    (root / "world.json").write_text(json.dumps(world))
def session():
    return args[args.index("-s") + 1]
if args[:2] == ["ls", "--json"]:
    print(json.dumps({"sessions": [{"session_id": s} for s in world]}))
elif args[:2] == ["block", "ls"]:
    print(json.dumps({"blocks": [{"block_id": b} for b in world[session()]]}))
elif args[:2] == ["block", "call"]:
    print(json.dumps(world[session()][args[args.index("-b") + 1]]["process"]))
elif args[:2] == ["block", "capture"]:
    sys.stdout.write(world[session()][args[args.index("-b") + 1]]["screen"])
else:
    with (root / "calls").open("a") as calls:
        calls.write(" ".join(args) + "\\n")
    if args[:2] == ["block", "close"]:
        del world[session()][args[-1]]
    elif args[:2] == ["session", "kill"]:
        del world[args[2]]
    save()
"""

FAKE_GH = """
import os, pathlib, sys
answer = pathlib.Path(os.environ["FAKE"]) / "gh.json"
if not answer.exists():
    sys.exit(1)
print(answer.read_text())
"""


class CliTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        for name, source in (("rex", FAKE_REX), ("gh", FAKE_GH)):
            fake = self.root / "bin" / name
            fake.parent.mkdir(exist_ok=True)
            fake.write_text(f"#!{sys.executable}\n{textwrap.dedent(source)}")
            fake.chmod(0o755)
        self.state = self.root / "state"
        self.env = {
            "HOME": str(self.root),
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "FAKE": str(self.root),
            "REX_SERVER": "unix:///fake",
            "REX_VISIBLE_STATE_DIR": str(self.state),
        }
        self.repo = self.root / "repo"
        self.head = self.repository()
        self.log = self.root / ".local/state/rex/reaper.log"
        self.world = {}
        self.rows = []

    def git(self, *arguments):
        return subprocess.run(
            ["git", "-C", str(self.repo), *arguments],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def repository(self):
        self.repo.mkdir()
        self.git("init", "-q", "-b", "per-9")
        self.git(
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "x",
            "--allow-empty",
        )
        self.git("remote", "add", "origin", "git@github.com:o/r.git")
        return self.git("rev-parse", "HEAD")

    def block(
        self,
        name,
        session="s1",
        *,
        kind=reap.RunKind.TICKET,
        record=True,
        status="completed",
        minutes=60,
        pane=None,
    ):
        block = f"block:{name}"
        self.world.setdefault(session, {})[block] = pane or {
            "process": CLAUDE,
            "screen": screen(GHOST),
        }
        updated = datetime.now(UTC) - timedelta(minutes=minutes)
        self.rows.append(
            {
                "key": name,
                "id": name,
                "agent": "claude",
                "parent": "",
                "root": name,
                "depth": 0,
                "task_id": name,
                "requester": "bot",
                "turn": "t",
                "status": status,
                "rex_session": "",
                "rex_block": block,
                "updated_at": updated.isoformat(),
            }
        )
        if record:
            with patch.object(reap.rex, "STATE", self.state):
                reap.save_record(
                    replace(
                        RECORD,
                        block_id=block,
                        kind=kind,
                        task_id=name,
                        worktree=str(self.repo),
                        brief=str(self.root / "brief.md"),
                        launched_at=time.time() - 7200,
                    )
                )

    def pr(self, state, head=None):
        (self.root / "gh.json").write_text(
            json.dumps([{"state": state, "headRefOid": head or self.head}])
        )

    def run_reaper(self, *arguments):
        (self.root / "world.json").write_text(json.dumps(self.world))
        self.state.mkdir(exist_ok=True)
        with sqlite3.connect(self.state / "grokbot-callback.sqlite3") as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, record TEXT)"
            )
            for row in self.rows:
                db.execute(
                    "INSERT OR REPLACE INTO sessions VALUES (?,?)",
                    (row["key"], json.dumps(row)),
                )
        db.close()
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def calls(self):
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_dry_run_reports_and_changes_nothing(self):
        self.pr("MERGED")
        self.block("done")
        self.block("shell", record=False)
        self.block("typing", pane={"process": CLAUDE, "screen": screen("wait")})
        output = self.run_reaper("--dry-run")
        self.assertIn("would close block:done PER-9 work_done", output)
        self.assertIn("keep block:typing PER-9 unsent_text", output)
        self.assertNotIn("block:shell", output)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.log.exists())

    def test_closes_logs_and_removes_only_an_emptied_session(self):
        self.pr("MERGED")
        self.block("alone")
        self.block("done", "s2")
        self.block("shell", "s2", record=False)
        self.run_reaper()
        self.assertEqual(
            self.calls(),
            [
                "block close -s s1 block:alone",
                "session kill s1",
                "block close -s s2 block:done",
            ],
        )
        self.assertIn("block:alone PER-9 work_done", self.log.read_text())
        self.calls_file = (self.root / "calls").unlink()
        self.world = json.loads((self.root / "world.json").read_text())
        self.run_reaper()  # Idempotent.
        self.assertEqual(self.calls(), [])

    def test_a_run_launched_by_another_run_is_reaped(self):
        self.pr("MERGED")
        self.block("child")
        self.rows[-1]["parent"] = "launcher-on-another-block"
        self.assertIn("would close block:child", self.run_reaper("--dry-run"))

    def test_failed_or_unmerged_lookups_keep(self):
        self.block("done")
        self.assertIn("lookup_failed", self.run_reaper())
        self.pr("OPEN")
        self.assertIn("work_open", self.run_reaper())
        self.pr("MERGED", head="0" * 40)  # An older PR of a reused branch name.
        self.assertIn("work_open", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_review_run_closes_once_idle_without_lookups(self):
        self.block("old", kind=reap.RunKind.REVIEW)
        self.block("new", kind=reap.RunKind.NO_TICKET, minutes=5)
        self.block("running", kind=reap.RunKind.REVIEW, status="running")
        self.block("question", "s2", kind=reap.RunKind.REVIEW)
        output = self.run_reaper("--dry-run")
        self.assertIn("would close block:old PER-9 idle", output)
        self.assertIn("keep block:new PER-9 too_recent", output)
        self.assertIn("keep block:running PER-9 not_finished", output)
        (self.root / "brief.md").parent.joinpath("QUESTION.md").write_text("?")
        self.assertIn(
            "keep block:question PER-9 question", self.run_reaper("--dry-run")
        )


if __name__ == "__main__":
    unittest.main()
