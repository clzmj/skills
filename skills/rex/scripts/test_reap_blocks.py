#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The reaper's decision, pane reading, and its CLI against fake rex and gh."""

import io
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
import rex_balance as balance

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
        return reap.pane_state(reap.Process.parse(process), text)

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

    def test_underline_codes_do_not_turn_typed_text_into_a_suggestion(self):
        for style in ("\x1b[58;2;1;2;3m", "\x1b[4:2m", "\x1b[58:2::1:2:3m"):
            with self.subTest(style=style):
                self.assertEqual(
                    self.state(screen(f"{style}typed")), reap.PaneState.UNSENT
                )
        colon_gray = "\x1b[38:2::95:95:95mTry x\x1b[0m"
        self.assertEqual(self.state(screen(colon_gray)), reap.PaneState.IDLE)

    def test_running_work_is_busy(self):
        for extra in (
            "· esc to interrupt",
            "· 1 shell · ↓ to manage",
            "· 2 local agents",
            "· 1 background task",
            "· 1 monitor",
            "· 1 sh…",
            "· 1 teammate",
            "· 1 remote agent",
            "· 3 crons",
        ):
            with self.subTest(extra=extra):
                text = screen(footer=f"{FOOTER} {extra}")
                self.assertEqual(self.state(text), reap.PaneState.BUSY)

    # Shaped on captures from a Mac with a custom status line; names replaced.
    STATUS = "   ~/D/g/o/r/per-9  feat/per-9-thing  ↑|  ↑10  ^+6472 -9  !13  Opus 5.6  🌕 36%  1.5×(10:20am–3:20pm)"
    MODE = "  ⏵⏵ auto mode on (shift+tab to cycle) · MR !12"

    def test_a_status_line_may_sit_above_the_mode_line(self):
        cut = "   ~/D/g/o/r/per-9  feat/per-9-thi…"
        for status, mode in (
            (self.STATUS, self.MODE),
            (self.STATUS, "  ⏵⏵ auto mode on"),
            (self.STATUS, "  ⏸ plan mode on (shift+tab to cycle)"),
            (cut, self.MODE),
        ):
            with self.subTest(status=status, mode=mode):
                text = screen(footer=f"{status}\r\n{mode}")
                self.assertEqual(self.state(text), reap.PaneState.IDLE)
        text = screen("fix it", footer=f"{self.STATUS}\r\n{self.MODE}")
        self.assertEqual(self.state(text), reap.PaneState.UNSENT)

    def test_work_named_on_the_mode_line_under_a_status_line_is_busy(self):
        for mode in (
            f"{self.MODE} · esc to interrupt",
            "  ⏵⏵ auto mode on · 1 shell · ↓ to manage",
        ):
            with self.subTest(mode=mode):
                text = screen(footer=f"{self.STATUS}\r\n{mode}")
                self.assertEqual(self.state(text), reap.PaneState.BUSY)

    def test_other_footers_of_several_lines_are_unreadable(self):
        for footer in (
            (self.STATUS, "  ? for shortcuts"),
            (self.STATUS, self.MODE, "  ◯ main"),
            (self.MODE, "  ◯ main"),
            ("one", "two", "three"),
        ):
            with self.subTest(footer=footer):
                text = screen(footer="\r\n".join(footer))
                self.assertEqual(self.state(text), reap.PaneState.UNREADABLE)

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


class OriginTests(unittest.TestCase):
    def test_a_host_ssh_config_could_hand_to_a_shell_is_not_resolved(self):
        for origin in ("git@$(id):o/r.git", "git@-oX:o/r", "ssh://git@a;b/o/r"):
            with self.subTest(origin=origin):
                with patch.object(reap.subprocess, "run") as run:
                    self.assertEqual(reap.origin_host(origin), origin)
                run.assert_not_called()


class LinearTests(unittest.TestCase):
    def lookup(self, answer):
        with (
            patch.dict(os.environ, {reap.LINEAR_KEY_ENV: "fake"}),
            patch.object(reap.urllib.request, "urlopen", side_effect=answer),
        ):
            return reap.linear_state("PER-9")

    def test_workflow_state_types(self):
        for kind, expected in (
            ("completed", reap.WorkState.DONE),
            ("canceled", reap.WorkState.DONE),
            ("started", reap.WorkState.NOT_DONE),
        ):
            body = {"data": {"issue": {"state": {"type": kind}}}}
            with self.subTest(kind=kind):
                answer = [io.BytesIO(json.dumps(body).encode())]
                self.assertEqual(self.lookup(answer), expected)

    def test_failures_are_unknown(self):
        for answer in ([OSError()], [io.BytesIO(b'{"errors": []}')]):
            self.assertEqual(self.lookup(answer), reap.WorkState.UNKNOWN)

    def test_without_a_key_it_is_not_asked(self):
        with patch.dict(os.environ, clear=True):
            self.assertIsNone(reap.linear_state("PER-9"))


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


def running(name="zsh", path="/bin/zsh", *, pid=100, argv0="-zsh", cwd="/home/u"):
    """A process as Rex 2522's `block call ... process` returns it."""
    return {
        "pid": pid,
        "name": name,
        "path": path,
        "invoked_path": path,
        "argv0": argv0,
        "cwd": cwd,
    }


def shell(pid=100, foreground=None, **child_fields):
    child = running(pid=pid, **child_fields)
    return {
        "last_exit": None,
        "child": child,
        "foreground": foreground or child,
        "home": "/home/u",
    }


# Probed on Rex 2522: an idle default tab on the Mac, exactly as returned.
MAC_IDLE_TAB = json.loads(
    '{"last_exit":null,"child":{"pid":69692,"user_id":0,"user":"root","name":"login",'
    '"path":"/usr/bin/login"},"foreground":{"pid":69697,"user_id":501,"user":"carlos",'
    '"name":"zsh","path":"/bin/zsh","invoked_path":"/bin/zsh","argv0":"-zsh",'
    '"cwd":"/Users/carlos"},"ancestors":[{"pid":69692,"name":"login",'
    '"path":"/usr/bin/login"}],"home":"/Users/carlos"}'
)


class ShellTests(unittest.TestCase):
    def test_a_mac_tab_runs_its_shell_under_login(self):
        def reason(**changes):
            foreground = {**MAC_IDLE_TAB["foreground"], **changes.pop("shell", {})}
            process = {**MAC_IDLE_TAB, "foreground": foreground, **changes}
            return reap.shell_process(reap.Process.parse(process))

        login = MAC_IDLE_TAB["ancestors"][0]
        nested = {"pid": 69697, "name": "zsh", "path": "/bin/zsh"}
        self.assertEqual(reason(), reap.Reason.ORPHAN)
        self.assertEqual(reason(shell={"cwd": "/tmp"}), reap.Reason.NOT_HOME)
        for shell_fields in ({"name": "bash"}, {"argv0": "zsh"}):
            self.assertEqual(reason(shell=shell_fields), reap.Reason.NOT_DEFAULT_SHELL)
        # Not known to be login's own child.
        for ancestors in ([], [{**login, "pid": 1}]):
            self.assertEqual(reason(ancestors=ancestors), reap.Reason.NOT_DEFAULT_SHELL)
        # A job, or a shell within the shell.
        self.assertEqual(reason(ancestors=[nested, login]), reap.Reason.FOREGROUND_JOB)
        elsewhere = {**MAC_IDLE_TAB["child"], "path": "/tmp/login"}
        self.assertEqual(reason(child=elsewhere), reap.Reason.NOT_DEFAULT_SHELL)

    def test_only_an_idle_default_zsh_at_home_qualifies(self):
        job = running("btm", "/opt/homebrew/bin/btm", pid=101, argv0="btm")
        claude = running("claude", "/Users/u/.local/bin/claude", argv0="claude")
        login = running("login", "/usr/bin/login", argv0="login")
        for process, expected in (
            (shell(), reap.Reason.ORPHAN),
            (shell(name="-zsh"), reap.Reason.ORPHAN),
            (shell(name="login"), reap.Reason.ORPHAN),  # The child is /bin/zsh.
            (shell(foreground=job), reap.Reason.FOREGROUND_JOB),
            (shell(cwd="/home/u/project"), reap.Reason.NOT_HOME),
            (
                shell(name="bash", path="/bin/bash", argv0="-bash"),
                reap.Reason.NOT_DEFAULT_SHELL,
            ),
            (
                shell(name="login", path="/usr/bin/login"),
                reap.Reason.NOT_DEFAULT_SHELL,
            ),
            # The shell under a separate login process is not the child: kept.
            (
                {**shell(), "child": {**login, "pid": 99}},
                reap.Reason.NOT_DEFAULT_SHELL,
            ),
            (
                {**shell(), "child": claude, "foreground": claude},
                reap.Reason.NOT_DEFAULT_SHELL,
            ),
            (EXITED, reap.Reason.UNREADABLE),
            ({}, reap.Reason.UNREADABLE),
        ):
            with self.subTest(process=process):
                parsed = reap.Process.parse(process)
                self.assertEqual(reap.shell_process(parsed), expected)

    def test_jobs_input_and_idle_time(self):
        def check(reason, jobs=False, text="~\n▲ \n", idle=3600.0):
            verdict = reap.decide_shell(jobs, text, idle)
            self.assertEqual(
                (verdict.close, verdict.reason),
                (reason == reap.Reason.ORPHAN, reason),
            )

        for text in ("~\n▲ \n", "❯\n", "host% \n", "u@host ~ % \n\n"):
            check(reap.Reason.ORPHAN, text=text)
        for text in ("▲ rm -rf x\n", "▲ echo \\\nquote>\n", "bck-i-search: _\n", ""):
            check(reap.Reason.UNSENT, text=text)
        check(reap.Reason.BACKGROUND_JOBS, jobs=True)
        check(reap.Reason.UNREADABLE, jobs=None)
        check(reap.Reason.TOO_RECENT, idle=3599.0)
        check(reap.Reason.TOO_RECENT, idle=None)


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
elif args[:3] == ["api", "call", "server.status"]:
    print(json.dumps({"host_id": "here"}))
elif args[:2] == ["block", "ls"]:
    # Rex 2522 takes no other flags; --local is not one of them.
    unknown = [a for a in args if a.startswith("-") and a not in ("-s", "--json")]
    if unknown:
        sys.exit(f"Error: unknown flag: {unknown[0]}\\n\\nUsage:\\n  rex block ls")
    blocks = [
        {
            "block_id": b,
            "label": pane.get("label", "shell"),
            "flavor": "com.superlogical.terminal.shell",
            "window_id": pane.get("window", "window:" + b),
            "host_id": "elsewhere" if pane.get("remote") else "here",
        }
        for b, pane in world[session()].items()
    ]
    print(json.dumps({"blocks": blocks}))
elif args[:2] == ["window", "ls"]:
    path = root / "windows.json"
    windows = json.loads(path.read_text()) if path.exists() else {}
    print(json.dumps({"windows": windows.get(session(), [])}))
    # "fills" counts down: windows get a block after that many looks.
    fills = root / "fills"
    left = int(fills.read_text()) - 1 if fills.exists() else -1
    if left >= 0:
        fills.write_text(str(left))
    if left == 0:
        for window in windows.get(session(), []):
            window["layers"] = [{"blocks": ["block:x"]}]
        path.write_text(json.dumps(windows))
elif args[:2] == ["session", "inspect"]:
    path = root / "windows.json"
    windows = json.loads(path.read_text()) if path.exists() else {}
    path = root / "active.json"
    active = json.loads(path.read_text()) if path.exists() else {}
    view = {"windows": windows.get(args[2], [])}
    if args[2] in active:
        view["active_window_id"] = active[args[2]]
    print(json.dumps(view))
elif args[:2] == ["client", "ls"]:
    path = root / "clients.json"
    print(path.read_text() if path.exists() else '{"clients": []}')
elif args[:2] == ["block", "call"]:
    pane = world[session()][args[args.index("-b") + 1]]
    if "format" in args:
        # As Rex does: the live screen only when an area asks for it.
        live = "area" in json.loads(args[-1])
        with (root / "reads").open("a") as reads:
            reads.write("live\\n" if live else "everything\\n")
        history = "" if live else pane.get("history", "")
        print(json.dumps({"content": history + pane["screen"]}))
    else:
        print(json.dumps(pane["process"]))
elif args[:2] == ["block", "capture"]:
    block = args[args.index("-b") + 1]
    pane = world[session()][block]
    if (root / "registers").exists():  # A run record written mid-pass.
        runs = root / "state/runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / f"{block.removeprefix('block:')}.json").write_text("{}")
    with (root / "reads").open("a") as reads:
        reads.write("everything\\n")
    sys.stdout.write(pane.get("history", "") + pane["screen"])
else:
    with (root / "calls").open("a") as calls:
        calls.write(" ".join(args) + "\\n")
    if args[:2] == ["block", "close"] and (root / "close-fails").exists():
        del world[session()][args[-1]]
        save()
        sys.exit("timed out")
    if args[:2] == ["block", "close"]:
        del world[session()][args[-1]]
    elif args[:2] == ["session", "kill"]:
        del world[args[2]]
    elif args[:2] == ["window", "close"]:
        path = root / "windows.json"
        windows = json.loads(path.read_text())
        windows[session()] = [
            w for w in windows[session()] if w["window_id"] != args[-1]
        ]
        path.write_text(json.dumps(windows))
    elif args[:2] == ["api", "call"] and (root / "resize-fails").exists():
        sys.exit("bad_request")
    save()
    print("{}")
"""

FAKE_PS = """
import os, pathlib
path = pathlib.Path(os.environ["FAKE"]) / "ps.txt"
print(path.read_text() if path.exists() else "")
"""

FAKE_GH = """
import os, pathlib, sys
answer = pathlib.Path(os.environ["FAKE"]) / "gh.json"
if not answer.exists():
    sys.exit(1)
print(answer.read_text())
"""


FAKE_GLAB = """
import os, pathlib
print((pathlib.Path(os.environ["FAKE"]) / "glab.json").read_text())
"""

# `ssh -G <host>` prints the resolved configuration without connecting.
FAKE_SSH = """
import sys
aliases = {"hub-work": "github.com", "lab-work": "gitlab.com"}
host = sys.argv[-1]
print(f"user git\\nhostname {aliases.get(host, host)}\\nport 22")
"""


def split(ratio, before, after, direction="horizontal"):
    node = {"direction": direction, "ratio": ratio, "before": before, "after": after}
    return {"split": node}


class BalanceTests(unittest.TestCase):
    def ratios(self, layout):
        borders = balance.uneven_borders(layout)
        return sorted((b.before, b.after, b.ratio) for b in borders)

    def test_columns_get_even_widths_and_rows_even_heights(self):
        a, b, c, d = ({"block_id": name} for name in "abcd")
        rows = split(0.7, c, d, "vertical")
        layout = split(0.2, split(0.9, a, b), rows)
        self.assertEqual(
            self.ratios(layout),
            # Two columns on the left, one (of two rows) on the right.
            [("a", "b", 0.5), ("b", "c", 2 / 3), ("c", "d", 0.5)],
        )

    def test_even_panes_and_single_panes_need_nothing(self):
        a, b = {"block_id": "a"}, {"block_id": "b"}
        for layout in (a, split(0.5, a, b)):
            self.assertEqual(self.ratios(layout), [])


class CliTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        for name, source in (
            ("rex", FAKE_REX),
            ("gh", FAKE_GH),
            ("glab", FAKE_GLAB),
            ("ssh", FAKE_SSH),
            ("ps", FAKE_PS),
        ):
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

    def claude(self):
        return {"process": CLAUDE, "screen": screen(GHOST)}

    def pr(self, state, head=None, age=3600):
        """A PR closed `age` seconds ago; recorded runs launched 7200 ago."""
        closed = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
        row = {"state": state, "headRefOid": head or self.head, "closedAt": closed}
        (self.root / "gh.json").write_text(json.dumps([row]))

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
        self.assertIn("keep block:shell orphan not_default_shell", output)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.log.exists())

    def test_closes_logs_and_removes_only_an_emptied_session(self):
        self.pr("MERGED")
        self.block("alone")
        self.block("done", "s2")
        self.block("shell", "s2", record=False)
        # The removed session is not visited again.
        self.assertNotIn("keep s1", self.run_reaper())
        self.assertEqual(
            self.calls(),
            [
                "block close -s s1 block:alone",
                "session kill s1",
                "block close -s s2 block:done",
            ],
        )
        self.assertIn("block:alone PER-9 work_done", self.log.read_text())
        (self.root / "calls").unlink()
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

    def test_controller_bound_record_is_never_closed_by_legacy_reaper(self):
        self.pr("MERGED")
        self.block("bound")
        path = self.state / "runs/bound.json"
        value = json.loads(path.read_text())
        value.update(
            run_id="run-1",
            generation="generation-1",
            provider="codex",
            mode="implement",
        )
        path.write_text(json.dumps(value))
        self.assertIn("keep block:bound controller_owned", self.run_reaper())
        self.assertEqual(self.calls(), [])
        self.assertTrue(path.exists())

    def test_malformed_record_remains_owned_and_is_not_closed_as_orphan(self):
        self.block("broken")
        path = self.state / "runs/broken.json"
        path.write_text('{"run_id":')
        self.assertIn("keep block:broken invalid_record", self.run_reaper())
        self.assertEqual(self.calls(), [])
        self.assertTrue(path.exists())

    def test_a_kept_on_error_item_says_what_failed_on_one_line(self):
        self.pr("MERGED")
        self.block("done")
        (self.root / "clients.json").write_text("[]")
        self.assertIn(
            "keep block:done error TypeError: list indices must be integers",
            self.run_reaper("--dry-run"),
        )
        (self.root / "clients.json").unlink()
        (self.root / "close-fails").touch()
        output = self.run_reaper()
        # A failed command says what Rex printed, not only its exit status.
        self.assertIn("keep block:done error CalledProcessError: timed out\n", output)
        self.assertIn(
            "could not close block:done PER-9: CalledProcessError: timed out",
            self.log.read_text(),
        )

    def test_a_close_that_errors_is_still_logged(self):
        self.pr("MERGED")
        self.block("done")
        (self.root / "close-fails").touch()
        self.assertIn("keep block:done error", self.run_reaper())
        self.assertIn("closing block:done PER-9 work_done", self.log.read_text())
        self.assertIn("could not close block:done PER-9", self.log.read_text())

    def test_scrollback_is_saved_privately_before_a_close(self):
        self.pr("MERGED")
        self.block("done")
        self.run_reaper()
        saved = self.root / ".local/state/rex/reaped/done.txt"
        self.assertIn("● done", saved.read_text())
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(saved.parent.stat().st_mode & 0o777, 0o700)

    def test_a_block_whose_scrollback_cannot_be_saved_is_kept(self):
        self.pr("MERGED")
        self.block("done")
        folder = self.root / ".local/state/rex"
        folder.mkdir(parents=True)
        (folder / "reaped").write_text("in the way")
        self.assertIn("keep block:done error", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def tty(self, name, idle):
        """A fake terminal nothing was typed or printed on for `idle` seconds."""
        tty = self.root / f"tty-{name}"
        tty.touch()
        then = time.time() - idle
        os.utime(tty, (then, then))
        return tty

    def test_a_recorded_run_with_an_active_terminal_is_kept(self):
        with (self.root / "ps.txt").open("w") as table:
            for pid, (name, idle) in enumerate(
                (("typing", 60), ("quiet", 7200), ("remote", 60)), 200
            ):
                process = {**CLAUDE, "child": {"invoked_path": "claude", "pid": pid}}
                pane = {"process": process, "screen": screen()}
                pane["remote"] = name == "remote"
                self.block(name, kind=reap.RunKind.REVIEW, pane=pane)
                table.write(f"{pid} 1 {self.tty(name, idle)}\n")
        output = self.run_reaper("--dry-run")
        self.assertIn("keep block:typing PER-9 too_recent", output)
        self.assertIn("would close block:quiet PER-9 idle", output)
        # ps only sees this host: there the last hook is all there is.
        self.assertIn("would close block:remote PER-9 idle", output)

    def orphan(self, name, session="s1", *, idle=7200, jobs="", window="", **pane):
        """An unrecorded shell block with its own fake terminal."""
        pid = 100 + len(self.world.get(session, {})) + 10 * len(self.world)
        tty = self.tty(name, idle)
        self.world.setdefault(session, {})[f"block:{name}"] = {
            "process": shell(pid=pid),
            "screen": "~\n▲ \n",
            **pane,
            **({"window": window} if window != "" else {}),
        }
        with (self.root / "ps.txt").open("a") as table:
            table.write(f"{pid} 1 {tty}\n{jobs.format(pid=pid, tty=tty)}")

    def test_idle_orphan_shells_are_reaped_and_others_kept(self):
        self.orphan("idle")
        self.orphan("typing", "s2", screen="▲ deploy\n")
        self.orphan("background", "s2", jobs="900 {pid} {tty}\n")
        self.orphan("disowned", "s2", jobs="901 1 {tty}\n")
        self.orphan("recent", "s2", idle=60)
        self.orphan("remote", "s2", remote=True)
        self.orphan("renamed", "s2", label="admin")
        dry = self.run_reaper("--dry-run")
        self.assertIn("would close block:idle orphan orphan_shell", dry)
        self.assertEqual(self.calls(), [])
        output = self.run_reaper()
        self.assertEqual(
            self.calls(), ["block close -s s1 block:idle", "session kill s1"]
        )
        for name, reason in (
            ("typing", "unsent_text"),
            ("background", "background_jobs"),
            ("disowned", "background_jobs"),
            ("recent", "too_recent"),
            ("remote", "not_default_shell"),
            ("renamed", "not_default_shell"),
        ):
            self.assertIn(f"keep block:{name} orphan {reason}", output)
        self.assertIn("closed block:idle orphan orphan_shell", self.log.read_text())
        self.assertTrue((self.root / ".local/state/rex/reaped/idle.txt").exists())

    def test_a_shell_missing_from_the_process_table_is_kept(self):
        self.orphan("idle")
        (self.root / "ps.txt").write_text("")
        self.assertIn("keep block:idle orphan unreadable", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_a_block_with_an_unreadable_record_is_not_an_orphan(self):
        self.orphan("idle")
        (self.state / "runs").mkdir(parents=True)
        (self.state / "runs/idle.json").write_text("{")
        self.assertIn("keep block:idle invalid_record", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def windows(self, session, *windows):
        (self.root / "windows.json").write_text(json.dumps({session: list(windows)}))

    def test_a_window_is_closed_once_empty_on_two_runs(self):
        self.orphan("busy", idle=60)
        empty = {"window_id": "window:empty", "layers": [{"blocks": []}]}
        used = {"window_id": "window:block:busy", "layers": [{"blocks": []}]}
        self.windows("s1", empty, used)
        self.assertIn("keep window:empty too_recent", self.run_reaper("--dry-run"))
        # The dry run was not a first look.
        self.assertIn("keep window:empty too_recent", self.run_reaper())
        for _ in range(2):
            self.assertIn("would close window:empty", self.run_reaper("--dry-run"))
        self.assertEqual(self.calls(), [])
        self.run_reaper()
        self.assertEqual(self.calls(), ["window close -s s1 window:empty"])
        self.assertIn("closed window:empty", self.log.read_text())

    def test_a_window_filled_between_runs_starts_over(self):
        self.world["hand"] = {}
        window = {"window_id": "window:left", "layers": []}
        self.windows("hand", window)
        self.run_reaper()
        self.windows("hand", {**window, "layers": [{"blocks": ["block:x"]}]})
        self.run_reaper()
        self.windows("hand", window)
        self.assertIn("keep window:left too_recent", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_a_window_filled_at_the_recheck_starts_over(self):
        self.world["hand"] = {}
        window = {"window_id": "window:left", "layers": []}
        self.windows("hand", window)
        self.run_reaper()
        # Seen empty by the session check, the listing and the verdict: not the recheck.
        (self.root / "fills").write_text("3")
        self.assertIn("keep window:left empty_window", self.run_reaper())
        (self.root / "fills").unlink()
        self.windows("hand", window)
        self.assertIn("keep window:left too_recent", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_a_session_with_another_window_outlives_its_last_block(self):
        self.orphan("idle", window="window:a")
        other = {"window_id": "window:just-opened", "layers": []}
        self.windows("s1", {"window_id": "window:a", "layers": []}, other)
        self.run_reaper()
        self.assertEqual(self.calls(), ["block close -s s1 block:idle"])

    def test_closing_an_empty_window_removes_no_session_in_that_run(self):
        self.world["hand"] = {}
        self.windows("hand", {"window_id": "window:left", "layers": []})
        self.run_reaper()
        self.run_reaper()
        self.assertEqual(self.calls(), ["window close -s hand window:left"])

    def test_a_session_with_no_window_and_no_block_is_removed(self):
        self.world["gone"] = {}
        self.assertIn("keep gone too_recent", self.run_reaper("--dry-run"))
        self.assertIn("keep gone too_recent", self.run_reaper())
        self.assertIn("would close gone empty_session", self.run_reaper("--dry-run"))
        self.assertEqual(self.calls(), [])
        self.run_reaper()
        self.assertEqual(self.calls(), ["session kill gone"])
        self.assertIn("closed gone empty_session", self.log.read_text())

    def test_a_session_with_a_block_outside_every_window_is_kept(self):
        # A running job in a detached block: no window, but not empty.
        self.orphan("detached", jobs="900 {pid} {tty}\n", window=None)
        self.run_reaper()
        self.run_reaper()
        self.assertEqual(self.calls(), [])

    def test_an_idle_ctrl_shell_and_its_session_are_closed(self):
        self.orphan("coordinator", window="window:ctrl")
        ctrl = {"window_id": "window:ctrl", "label": "ctrl", "layers": []}
        self.windows("s1", ctrl)
        self.run_reaper()
        self.assertEqual(
            self.calls(), ["block close -s s1 block:coordinator", "session kill s1"]
        )

    def attach(self, *sessions):
        """An app attached to `sessions`, listed as Rex 2522 lists its clients."""
        clients = [
            {"client_id": "client:app", "session_ids": list(sessions)},
            # Attached to nothing, such as the reaper's own CLI: no field at all.
            {"client_id": "client:cli"},
            {"client_id": "client:other"},
        ]
        (self.root / "clients.json").write_text(json.dumps({"clients": clients}))

    def shown(self, **sessions):
        """Each session's active window, as (name, focused block's name)."""
        active = {s: f"window:{window}" for s, (window, _) in sessions.items()}
        (self.root / "active.json").write_text(json.dumps(active))
        windows = {
            s: [
                {
                    "window_id": f"window:{window}",
                    "focused_block_id": f"block:{block}",
                    "layers": [],
                }
            ]
            for s, (window, block) in sessions.items()
        }
        (self.root / "windows.json").write_text(json.dumps(windows))

    def terminal_run(self, name, session="s1", *, window="w"):
        """A finished run whose terminal has been quiet for two hours."""
        pid = 500 + len(self.rows)
        tty = self.tty(name, 7200)
        with (self.root / "ps.txt").open("a") as table:
            table.write(f"{pid} 1 {tty}\n")
        process = {**CLAUDE, "child": {"invoked_path": "/x/bin/claude", "pid": pid}}
        pane = {"process": process, "screen": screen(GHOST)}
        self.block(name, session, pane={**pane, "window": f"window:{window}"})

    def closed_blocks(self):
        return [c.split()[-1] for c in self.calls() if c.startswith("block close")]

    def test_a_focused_block_is_kept_however_long_it_has_been_idle(self):
        self.pr("MERGED")
        self.terminal_run("read")  # Untouched for two hours.
        self.terminal_run("beside")
        self.terminal_run("away", window="x")
        self.terminal_run("unwatched", "s2", window="y")  # No client there.
        self.attach("s1")
        self.shown(s1=("w", "read"), s2=("y", "unwatched"))
        for arguments in (("--dry-run",), ()):
            output = self.run_reaper(*arguments)
            self.assertIn("keep block:read PER-9 focused", output)
        self.assertEqual(
            self.closed_blocks(), ["block:away", "block:beside", "block:unwatched"]
        )
        self.assertFalse((self.root / ".local/state/rex/reaped/read.txt").exists())

    def test_a_window_that_names_no_focused_block_counts_as_focused(self):
        self.pr("MERGED")
        self.terminal_run("read")
        self.shown(s1=("w", "read"))
        self.attach("s1")
        window = {"window_id": "window:w", "layers": []}
        self.windows("s1", window)
        self.assertIn("keep block:read PER-9 focused", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_a_dry_run_looks_up_the_work_of_a_run_still_too_recent(self):
        self.pr("MERGED")
        self.block("fresh", minutes=1)
        output = self.run_reaper("--dry-run")
        self.assertIn("keep block:fresh PER-9 too_recent", output)

    def test_nothing_of_a_protected_pane_is_saved(self):
        self.pr("MERGED")
        self.orphan("shell", window="window:home")
        self.block("done", pane={**self.claude(), "window": "window:home"})
        home = {"window_id": "window:home", "label": "home", "layers": []}
        self.windows("s1", home)
        output = self.run_reaper()
        self.assertIn("keep block:shell orphan home_window", output)
        self.assertIn("keep block:done PER-9 home_window", output)
        self.assertFalse((self.root / ".local/state/rex/reaped").exists())
        self.assertFalse((self.root / "reads").exists())  # Not even read.
        self.assertEqual(self.calls(), [])

    def test_the_home_window_is_kept(self):
        self.pr("MERGED")
        self.block("done", pane={**self.claude(), "window": "window:home"})
        home = {"window_id": "window:home", "label": "home", "layers": []}
        self.windows("s1", home)
        self.assertIn("keep block:done PER-9 home_window", self.run_reaper())
        del self.world["s1"]["block:done"]
        self.rows.clear()
        self.run_reaper()
        self.assertIn("keep window:home home_window", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_the_callers_window_is_kept(self):
        self.pr("MERGED")
        self.block("done", pane={**self.claude(), "window": "window:mine"})
        self.world["s1"]["block:me"] = {
            "process": {},
            "screen": "",
            "window": "window:mine",
        }
        self.env["REX_BLOCK"] = "block:me"
        self.assertIn("keep block:done PER-9 caller_window", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_unreadable_focus_keeps(self):
        self.pr("MERGED")
        self.block("done")
        (self.root / "clients.json").write_text("[]")
        self.assertIn("keep block:done error", self.run_reaper())
        # Attached, but Rex does not say which window the session shows.
        (self.root / "clients.json").unlink()
        self.attach("s1")
        self.assertIn("keep block:done PER-9 focused", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_a_run_recorded_during_the_pass_keeps_its_block(self):
        self.orphan("new")
        (self.root / "registers").touch()
        self.assertIn("keep block:new orphan not_finished", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def mac_tab(self, name, session, jobs=""):
        """An idle Mac tab: login and its zsh share the terminal."""
        tty = self.tty(name, 7200)
        self.world.setdefault(session, {})[f"block:{name}"] = {
            "process": MAC_IDLE_TAB,
            "screen": "carlos@mac ~ % \n",
        }
        with (self.root / "ps.txt").open("a") as table:
            table.write(f"69692 1 {tty}\n69697 69692 {tty}\n{jobs.format(tty=tty)}")

    def test_an_idle_mac_tab_is_closed(self):
        self.mac_tab("idle", "s1")
        self.run_reaper()
        self.assertEqual(
            self.calls(), ["block close -s s1 block:idle", "session kill s1"]
        )

    def test_a_mac_tab_with_a_job_is_kept(self):
        # A child of the shell, then a disowned one that only shares the terminal.
        for jobs in ("900 69697 {tty}\n", "901 1 {tty}\n"):
            with self.subTest(jobs=jobs):
                (self.root / "ps.txt").unlink(missing_ok=True)
                self.mac_tab("busy", "s1", jobs)
                self.assertIn(
                    "keep block:busy orphan background_jobs", self.run_reaper()
                )
        self.assertEqual(self.calls(), [])

    def test_a_shell_running_a_foreground_job_is_kept(self):
        self.orphan("ctrl")
        process = self.world["s1"]["block:ctrl"]["process"]
        job = {**process["child"], "pid": 999, "name": "btm", "argv0": "btm"}
        process["foreground"] = job
        output = self.run_reaper()
        self.assertIn("keep block:ctrl orphan foreground_job", output)
        self.assertEqual(self.calls(), [])

    def test_exited_panes_close_after_30_minutes_whatever_their_label(self):
        pane = {"process": EXITED, "screen": "$ exit\n", "label": "chmod-tickets"}
        self.world["s1"] = {"block:chmod": pane}
        self.assertIn("keep block:chmod orphan too_recent", self.run_reaper())
        self.age_sightings(29 * 60)
        self.assertIn("keep block:chmod orphan too_recent", self.run_reaper())
        self.age_sightings(2 * 60)
        dry = self.run_reaper("--dry-run")
        self.assertIn("would close block:chmod orphan exited_pane", dry)
        self.assertEqual(self.calls(), [])
        self.run_reaper()
        self.assertEqual(
            self.calls(), ["block close -s s1 block:chmod", "session kill s1"]
        )
        saved = self.root / ".local/state/rex/reaped/chmod.txt"
        self.assertEqual(saved.read_text(), "$ exit\n")

    def test_a_pane_that_ran_again_and_exited_again_waits_anew(self):
        pane = {"process": EXITED, "screen": "first\n"}
        self.world["s1"] = {"block:again": pane}
        self.run_reaper()
        self.age_sightings(31 * 60)
        pane["screen"] = "second\n"
        self.assertIn("keep block:again orphan too_recent", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def age_sightings(self, seconds):
        path = self.state / "reaper-sightings.json"
        seen = json.loads(path.read_text())
        path.write_text(json.dumps({key: at - seconds for key, at in seen.items()}))

    def test_a_long_scrollback_is_read_only_to_be_saved(self):
        history = "old output\n" * 50_000
        self.orphan("kept", screen="▲ deploy\n", history=history)
        self.run_reaper()
        self.assertEqual((self.root / "reads").read_text().split(), ["live"])
        (self.root / "reads").unlink()
        self.orphan("idle", "s2", history=history)
        self.run_reaper()
        # Judged and rechecked on the live screen; saved whole, once.
        reads = (self.root / "reads").read_text().split()
        self.assertEqual(sorted(reads), ["everything", "live", "live", "live"])
        saved = (self.root / ".local/state/rex/reaped/idle.txt").read_text()
        self.assertEqual(saved.count("old output"), 50_000)

    def shared_window(self):
        """Two idle shells that will close beside a busy one, in one window."""
        for name, job in (("idle", ""), ("busy", "900 {pid} {tty}\n")):
            self.orphan(name, jobs=job, window="window:w")
        panes = [{"block_id": f"block:{name}"} for name in ("busy", "left", "right")]
        layout = split(0.8, panes[0], split(0.9, panes[1], panes[2]))
        self.windows("s1", {"window_id": "window:w", "layers": [{"layout": layout}]})

    def resizes(self):
        prefix = "api call -s s1 session.resize_pane "
        return [
            json.loads(call.removeprefix(prefix))
            for call in self.calls()
            if call.startswith(prefix)
        ]

    def test_the_window_is_rebalanced_after_a_close(self):
        self.shared_window()
        self.run_reaper("--dry-run")
        self.assertEqual(self.calls(), [])
        self.run_reaper()
        self.assertEqual(self.calls()[0], "block close -s s1 block:idle")
        self.assertEqual(
            sorted((r["before_block_id"], r["ratio"]) for r in self.resizes()),
            [("block:busy", 1 / 3), ("block:left", 0.5)],
        )

    def test_a_failed_rebalance_is_logged_and_the_close_stands(self):
        self.shared_window()
        (self.root / "resize-fails").touch()
        self.assertIn("closed block:idle orphan", self.run_reaper())
        self.assertIn("could not rebalance window:w", self.log.read_text())

    def test_a_pr_finished_before_the_run_launched_is_not_its_work(self):
        self.pr("MERGED", age=86400)
        self.block("done")
        self.assertIn("work_open", self.run_reaper())
        self.assertEqual(self.calls(), [])

    def test_ssh_host_aliases(self):
        self.git("remote", "set-url", "origin", "git@hub-work:o/r.git")
        self.pr("MERGED")
        self.block("done")
        self.assertIn("would close block:done", self.run_reaper("--dry-run"))

    def test_gitlab_merge_requests(self):
        self.block("done")
        for origin in ("https://gitlab.com/o/r.git", "ssh://git@lab-work/o/r.git"):
            self.git("remote", "set-url", "origin", origin)
            for state, expected in (("merged", "work_done"), ("opened", "work_open")):
                with self.subTest(origin=origin, state=state):
                    merged = datetime.now(UTC).isoformat()
                    row = {"state": state, "sha": self.head, "merged_at": merged}
                    (self.root / "glab.json").write_text(json.dumps([row]))
                    self.assertIn(expected, self.run_reaper("--dry-run"))

    def test_an_exited_pane_ignores_rows_its_children_left_behind(self):
        self.pr("MERGED")
        for name, pane in (
            ("exited", {"process": EXITED, "screen": ""}),
            ("live", None),
        ):
            self.block(name, pane=pane)
            self.rows.append(
                {
                    **self.rows[-1],
                    "key": f"{name}-child",
                    "id": f"{name}-child",
                    "parent": name,
                    "status": "running",
                }
            )
        output = self.run_reaper("--dry-run")
        self.assertIn("would close block:exited PER-9 work_done", output)
        self.assertIn("keep block:live PER-9 not_finished", output)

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
