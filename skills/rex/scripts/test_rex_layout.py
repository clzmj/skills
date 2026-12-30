#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""rex-run --group/--beside against a fake rex that does the split geometry."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import reap_blocks
import rex_autoclose
import rex_client
import rex_layout
from rex_layout import Direction, Grid

SCRIPTS = Path(__file__).resolve().parent

# `fail_split` in the state file closes that split's anchor and fails, as a race would.
FAKE_REX = """
import fcntl, json, sys, time
from pathlib import Path

root = Path(sys.argv[0]).resolve().parents[1]
args = sys.argv[1:]
while args[0] in ("-S", "--timeout"):
    args = args[2:]
lock = open(root / "rex.lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
with (root / "rex.log").open("a") as log:
    log.write(json.dumps(args) + "\\n")
path = root / "rex.json"
state = json.loads(path.read_text()) if path.exists() else {"next": 0, "windows": {}}

def option(name):
    return args[args.index(name) + 1]

def new_id(kind):
    state["next"] += 1
    return f"{kind}:{state['next']:04}"

def leaves(node):
    if isinstance(node, str):
        return [node]
    return leaves(node["before"]) + leaves(node["after"])

def view(node, x=0.0, y=0.0, w=1.0, h=1.0):
    if isinstance(node, str):
        return {"rect": [x, y, w, h], "block_id": node}
    r = node["ratio"]
    if node["direction"] == "horizontal":
        sides = (view(node["before"], x, y, w * r, h),
                 view(node["after"], x + w * r, y, w * (1 - r), h))
    else:
        sides = (view(node["before"], x, y, w, h * r),
                 view(node["after"], x, y + h * r, w, h * (1 - r)))
    split = {"direction": node["direction"], "ratio": r,
             "before": sides[0], "after": sides[1]}
    return {"rect": [x, y, w, h], "split": split}

def replace(node, block, new):
    # The tree with block's leaf swapped for new; None closes it.
    if isinstance(node, str):
        return new if node == block else node
    before = replace(node["before"], block, new)
    after = replace(node["after"], block, new)
    if before is None or after is None:
        return before or after
    return {**node, "before": before, "after": after}

def border(node, direction, first, second):
    # The innermost split in direction with first before and second after.
    if isinstance(node, str):
        return None
    for side in ("before", "after"):
        if found := border(node[side], direction, first, second):
            return found
    if (node["direction"] == direction and first in leaves(node["before"])
            and second in leaves(node["after"])):
        return node

def close(block):
    kept = {w: replace(tree, block, None) for w, tree in state["windows"].items()}
    state["windows"] = {w: tree for w, tree in kept.items() if tree}

def window_of(block):
    return next((w for w, t in state["windows"].items() if block in leaves(t)), None)

def shell(block):
    return state.get("shells", {}).get(block)

if args[0] == "ls":
    out = {"sessions": [{"session_id": "s1"}]}
elif args[:2] == ["block", "ls"]:
    out = {"blocks": [
        {"block_id": b, "window_id": w, "label": "shell" if shell(b) else "run",
         "flavor": "com.superlogical.terminal.shell", "host_id": "here"}
        for w, tree in state["windows"].items() for b in leaves(tree)]}
elif args[:2] == ["client", "ls"]:
    out = {"clients": []}
elif args[:2] == ["window", "ls"]:
    out = {"windows": [{"window_id": w, "layers": [{"blocks": leaves(tree)}]}
                       for w, tree in state["windows"].items()]}
elif args[0] == "move":
    block, side, anchor = args[3:6]
    close(block)
    window = window_of(anchor)
    node = {"direction": "horizontal" if side == "right" else "vertical",
            "ratio": 0.5, "before": anchor, "after": block}
    state["windows"][window] = replace(state["windows"][window], anchor, node)
    out = {}
elif args[:2] == ["block", "call"]:
    home = str(root)
    zsh = {"name": "zsh", "cwd": home, "pid": 123}
    screen = shell(args[5])
    out = ({"child": zsh, "foreground": zsh, "home": home} if args[6] == "process"
           else {"content": screen})
elif args[:2] == ["block", "close"]:
    close(args[-1])
    out = {}
elif args[:2] == ["session", "inspect"]:
    out = {"windows": [
        {"window_id": window, "label": state.get("labels", {}).get(window, ""),
         "layers": [{
            "blocks": [{"block_id": block} for block in leaves(tree)],
            "layout": view(tree)}]}
        for window, tree in state["windows"].items()]}
elif args[:2] == ["window", "new"]:
    window, block = new_id("window"), new_id("block")
    state["windows"][window] = block
    out = {"window_id": window, "block_ids": [block]}
elif args[0] == "split":
    anchor = option("-b")
    window = window_of(anchor)
    if window is None or state.pop("fail_split", False):
        if window:
            close(anchor)
            path.write_text(json.dumps(state))
        sys.exit("no such block")
    time.sleep(0.02)
    block = new_id("block")
    node = {"direction": "horizontal" if option("--split") == "right" else "vertical",
            "ratio": 1 - int(option("--ratio")) / 100, "before": anchor, "after": block}
    state["windows"][window] = replace(state["windows"][window], anchor, node)
    out = {"block_ids": [block]}
elif args[:3] == ["api", "call", "server.status"]:
    out = {"host_id": "here"}
elif args[:2] == ["api", "call"]:
    assert args[2:4] == ["-s", "s1"] and args[4] == "session.resize_pane", args
    if state.get("fail_resize"):
        sys.exit("resize failed")
    move = json.loads(args[5])
    first, second = move["before_block_id"], move["after_block_id"]
    node = border(state["windows"][window_of(first)], move["direction"], first, second)
    if node is None or not 0 < move["ratio"] < 1:
        sys.exit("bad_request")
    node["ratio"] = move["ratio"]
    out = {"revision": 1}
path.write_text(json.dumps(state))
print(json.dumps(out))
"""


# The shell is pid 123 on "tty" null, with a job when the state says so.
FAKE_PS = """
import json, sys
from pathlib import Path

path = Path(sys.argv[0]).resolve().parents[1] / "rex.json"
state = json.loads(path.read_text()) if path.exists() else {}
print("123 1 null")
if state.get("jobs"):
    print("124 123 null")
"""


class LayoutCli(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        (self.home / "bin").mkdir()
        for name, body in (("rex", FAKE_REX), ("claude", ""), ("ps", FAKE_PS)):
            path = self.home / "bin" / name
            path.write_text(f"#!{sys.executable}\n{body}")
            path.chmod(0o755)
        (self.home / "brief.md").write_text("do it")
        self.environment = {
            "HOME": str(self.home),
            "PATH": f"{self.home / 'bin'}:/usr/bin:/bin",
            "REX_SERVER": "unix:///nowhere",
            "REX_VISIBLE_STATE_DIR": str(self.home / "state"),
        }
        self.runs = 0

    def command(self, *extra):
        self.runs += 1
        return [
            sys.executable,
            str(SCRIPTS / "rex_run.py"),
            *("--no-ticket", "--reason", "x", "--label", f"run{self.runs}"),
            *("--role", "normal", "--callback", "jim", "--session", "s1"),
            *("--worktree", str(self.home), "--brief", str(self.home / "brief.md")),
            *extra,
        ]

    def run_cli(self, *extra, **environment):
        return subprocess.run(
            self.command(*extra),
            env={**self.environment, **environment},
            capture_output=True,
            text=True,
            check=False,
        )

    def launch(self, *extra, **environment):
        result = self.run_cli(*extra, **environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def calls(self, *verb):
        lines = (self.home / "rex.log").read_text().splitlines()
        return [c for c in map(json.loads, lines) if c[: len(verb)] == list(verb)]

    def splits(self):
        """(anchor, direction) of each split."""
        found = []
        for call in self.calls("split"):
            self.assertEqual(call[call.index("--ratio") + 1], "50")
            found.append((call[call.index("-b") + 1], call[call.index("--split") + 1]))
        return found

    def windows(self):
        """window -> block -> [x, y, width, height]."""
        result = subprocess.run(
            [self.home / "bin/rex", "session", "inspect", "s1", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )

        def walk(node):
            if "split" not in node:
                return {node["block_id"]: node["rect"]}
            return walk(node["split"]["before"]) | walk(node["split"]["after"])

        return {
            window["window_id"]: walk(window["layers"][0]["layout"])
            for window in json.loads(result.stdout)["windows"]
        }

    def assert_even(self):
        """Columns share the width, and the panes of a column share its height."""
        for panes in self.windows().values():
            columns = {}
            for x, _, width, height in panes.values():
                columns.setdefault(round(x, 3), []).append((width, height))
            for column in columns.values():
                for width, height in column:
                    self.assertAlmostEqual(width, 1 / len(columns), delta=0.001)
                    self.assertAlmostEqual(height, 1 / len(column), delta=0.001)

    def close(self, *blocks):
        for block in blocks:
            subprocess.run(
                [self.home / "bin/rex", "block", "close", "-s", "s1", block],
                capture_output=True,
                check=True,
            )

    def add_shell(self, screen, **extra):
        """A session's default window, as `rex new` leaves it."""
        state = {"next": 90, "windows": {"window:0": "block:0"}, **extra}
        state["shells"] = {"block:0": screen}
        (self.home / "rex.json").write_text(json.dumps(state))

    def test_a_new_session_keeps_no_default_shell(self):
        for flags in ([], ["--group", "g"]):
            with self.subTest(flags=flags):
                self.add_shell("me@host:~$ ")
                run = self.launch(*flags)
                self.assertEqual(list(self.windows()), [run["window_id"]])

    def test_a_used_shell_and_a_failed_launch_keep_the_default_shell(self):
        self.add_shell("$ ls\n$ ")
        self.launch()
        self.assertIn("window:0", self.windows())
        self.add_shell("me@host:~$ ")
        (self.home / "bin/rex").write_text("#!/bin/sh\nexit 1\n")
        self.assertEqual(self.run_cli().returncode, 14)
        state = json.loads((self.home / "rex.json").read_text())
        self.assertIn("window:0", state["windows"])

    def test_the_home_window_the_caller_and_a_shell_with_a_job_stay(self):
        for why, extra, environment in (
            ("home window", {"labels": {"window:0": "home"}}, {}),
            ("caller's window", {}, {"REX_BLOCK": "block:0"}),
            ("has a job", {"jobs": True}, {}),
        ):
            with self.subTest(why):
                self.add_shell("me@host:~$ ", **extra)
                self.launch(**environment)
                self.assertIn("window:0", self.windows())

    def test_a_closed_column_is_refilled_before_overflowing(self):
        for closed in ((1,), (1, 2)):
            with self.subTest(closed=closed):
                (self.home / "rex.json").unlink(missing_ok=True)
                (self.home / "rex.log").unlink(missing_ok=True)
                group = f"g{len(closed)}"
                flags = ("--group", group, "--grid", "3x3")
                runs = [self.launch(*flags) for _ in range(9)]
                window = runs[0]["window_id"]
                # Columns are runs 0,3,6 then 1,4,7 then 2,5,8.
                for column in closed:
                    self.close(
                        *(runs[column + 3 * row]["block_id"] for row in range(3))
                    )
                for _ in range(3 * len(closed)):
                    self.assertEqual(self.launch(*flags)["window_id"], window)
                    self.assert_even()
                [panes] = self.windows().values()
                self.assertEqual(len({round(x, 3) for x, *_ in panes.values()}), 3)
                self.assertNotEqual(self.launch(*flags)["window_id"], window)
                self.assertEqual(self.titles(), [group, f"{group} (2)"])

    def test_beside_a_pane_in_a_column_with_rows_goes_below_it(self):
        flags = ("--grid", "2x2")
        first = self.launch("--group", "g", *flags)["block_id"]
        for _ in range(2):
            self.launch("--group", "g", *flags)
        self.launch("--beside", first, *flags)
        self.assertEqual(self.splits()[-1], (first, "below"))
        self.assert_even()

    def test_beside_with_another_group_is_an_error(self):
        first = self.launch("--group", "g")["block_id"]
        result = self.run_cli("--beside", first, "--group", "other")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.launch("--beside", first, "--group", "g")

    def test_a_beside_window_outside_any_group_is_rebalanced_later(self):
        self.add_shell("$ ls\n$ ")
        first = self.launch("--beside", "block:0")["block_id"]
        self.launch("--beside", first)
        self.close(first)
        self.rebalance()
        self.assert_even()

    def resize_by_hand(self):
        """The one window as 80/20, which no rex-run call asks for."""
        [(window, panes)] = self.windows().items()
        [anchor, *_] = panes
        subprocess.run(
            [self.home / "bin/rex", "split", "-s", "s1", "-b", anchor]
            + ["--split", "right", "--ratio", "20"],
            capture_output=True,
            check=True,
        )
        return window

    def test_a_beside_window_is_left_alone_once_its_run_has_closed(self):
        for how in ("--rebalance", "reaper"):
            with self.subTest(how=how):
                (self.home / "rex.json").unlink(missing_ok=True)
                anchor = self.launch()["block_id"]
                run = self.launch("--beside", anchor)["block_id"]
                self.close(run)
                self.resize_by_hand()
                sized = self.windows()
                if how == "reaper":
                    self.in_process()
                    with (
                        patch.object(reap_blocks, "log"),
                        patch.dict("os.environ", self.environment),
                    ):
                        reap_blocks.main([])
                else:
                    self.assertEqual(self.rebalance(), [])
                self.assertEqual(self.windows(), sized)
                self.assertEqual(list((self.home / "state/groups").glob("*.json")), [])

    def test_closing_the_beside_run_ends_the_tracking_of_its_window(self):
        anchor = self.launch()["block_id"]
        run = self.launch("--beside", anchor)["block_id"]
        self.in_process()
        result = rex_autoclose.close_own_tab(
            run,
            rex_client.rex_json,
            rex_client.rex_cli,
            subprocess.run,
            lambda: None,
        )
        self.assertEqual(result.outcome, rex_autoclose.AutocloseOutcome.CLOSED)
        self.assertEqual(list((self.home / "state/groups").glob("*.json")), [])

    def test_a_pane_beside_a_non_member_makes_it_a_member(self):
        self.launch("--group", "g")
        tab = self.launch()["block_id"]
        self.launch("--group", "g", "--beside", tab)
        self.assertEqual(self.run_cli("--group", "h", "--beside", tab).returncode, 2)

    def test_the_reaper_tick_evens_panes_closed_by_hand(self):
        self.uneven_group()
        self.in_process()
        with (
            patch.object(reap_blocks, "log"),
            patch.dict("os.environ", self.environment),
        ):
            reap_blocks.main(["--dry-run"])
            with self.assertRaises(AssertionError):
                self.assert_even()
            reap_blocks.main([])
        self.assert_even()

    def test_a_failed_lock_after_a_close_is_not_a_skip(self):
        runs = self.columns()
        self.in_process()
        with patch.object(rex_layout, "group_lock", side_effect=OSError("lock")):
            result = rex_autoclose.close_own_tab(
                runs[1]["block_id"],
                rex_client.rex_json,
                rex_client.rex_cli,
                subprocess.run,
                lambda: None,
            )
        self.assertEqual(result.outcome, rex_autoclose.AutocloseOutcome.CLOSED)
        self.assertEqual(result.reason, rex_autoclose.AutocloseReason.NOT_REBALANCED)

    def titles(self):
        return [c[c.index("-s") + 2] for c in self.calls("window", "new")]

    def test_6x3_stays_even_at_every_step_and_overflows_at_19(self):
        runs = []
        for count in range(1, 20):
            runs.append(self.launch("--group", "per-1"))
            with self.subTest(panes=count):
                self.assert_even()
        ids = [run["block_id"] for run in runs]
        self.assertEqual(len({run["window_id"] for run in runs[:18]}), 1)
        self.assertEqual(
            self.splits(),
            [
                *((ids[i], "right") for i in range(5)),
                *((ids[i], "below") for i in range(12)),
            ],
        )
        self.assertNotEqual(runs[18]["window_id"], runs[0]["window_id"])
        self.assertEqual(self.titles(), ["per-1", "per-1 (2)"])
        self.assertEqual(self.calls("focus"), [])
        for call in self.calls("split"):
            self.assertIn("--focus=false", call)
            self.assertIn("--keep-open", call)
            self.assertEqual(call[call.index("-c") + 1], str(self.home))
            self.assertEqual(call[-3:-1], ["--", "/bin/sh"])

    def test_columns_5_and_6_free_means_no_stacking(self):
        runs = [self.launch("--group", "g")["block_id"] for _ in range(4)]
        self.launch("--beside", runs[0])  # Narrow by now: goes below.
        for columns in (5, 6):
            self.launch("--group", "g")
            self.assert_even()
            [panes] = self.windows().values()
            self.assertEqual(len({round(x, 3) for x, *_ in panes.values()}), columns)

    def test_refills_stay_even_after_panes_close(self):
        ids = [self.launch("--group", "g")["block_id"] for _ in range(9)]
        self.close(ids[1], ids[7], ids[3])
        for _ in range(5):
            self.launch("--group", "g")
            self.assert_even()

    def test_a_failed_resize_does_not_fail_the_launch(self):
        self.launch("--group", "g")
        self.launch("--group", "g")
        state = json.loads((self.home / "rex.json").read_text())
        (self.home / "rex.json").write_text(json.dumps({**state, "fail_resize": True}))
        result = self.run_cli("--group", "g")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not balanced", result.stderr)
        self.assertEqual(len(self.splits()), 2)

    def columns(self):
        """Three panes side by side: closing the middle one leaves 1/3 and 2/3."""
        return [self.launch("--group", "g", "--grid", "3x1") for _ in range(3)]

    def uneven_group(self):
        runs = self.columns()
        self.close(runs[1]["block_id"])
        with self.assertRaises(AssertionError):
            self.assert_even()
        return runs

    def rebalance(self, *target):
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "rex_run.py"), "--rebalance", *target],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["rebalanced"]

    def test_rebalance_evens_a_group_or_window_once(self):
        window = self.uneven_group()[0]["window_id"]
        for target in ([], ["g"], [window]):
            with self.subTest(target=target):
                state = (self.home / "rex.json").read_text()
                self.assertEqual(self.rebalance(*target), [window])
                self.assert_even()
                resizes = len(self.calls("api"))
                self.assertEqual(self.rebalance(*target), [])
                self.assertEqual(len(self.calls("api")), resizes)
                (self.home / "rex.json").write_text(state)
        self.assertEqual(self.calls("focus"), [])

    def test_rebalance_skips_what_is_gone(self):
        self.assertEqual(self.rebalance(), [])
        first = self.launch("--group", "g")
        self.close(first["block_id"])
        for target in (["g"], [first["window_id"]], ["never"]):
            self.assertEqual(self.rebalance(*target), [])

    def test_the_next_launch_evens_panes_closed_by_hand(self):
        self.uneven_group()
        self.launch()
        self.assert_even()

    def in_process(self):
        """The fake rex as autoclose and the reaper reach it."""
        fake = str(self.home / "bin/rex")
        for each in (
            patch.object(rex_client, "STATE", self.home / "state"),
            patch.object(rex_client, "rex_cli", lambda: [fake]),
        ):
            each.start()
            self.addCleanup(each.stop)
        return fake

    def test_autoclose_evens_the_group_window_it_closed_a_pane_of(self):
        runs = self.columns()
        self.in_process()
        result = rex_autoclose.close_own_tab(
            runs[1]["block_id"],
            rex_client.rex_json,
            rex_client.rex_cli,
            subprocess.run,
            lambda: None,
        )
        self.assertEqual(result.outcome, rex_autoclose.AutocloseOutcome.CLOSED)
        self.assert_even()

    def test_a_reaper_close_evens_the_group_and_a_dry_run_does_not(self):
        runs = self.columns()
        self.in_process()
        resizes = len(self.calls("api"))
        verdict = reap_blocks.Verdict(True, reap_blocks.Reason.ORPHAN)
        close = ("block", "close", "-s", "s1", runs[1]["block_id"])
        for dry_run in (True, False):
            with (
                patch.object(reap_blocks, "log"),
                patch.object(reap_blocks, "save_scrollback"),
            ):
                reap_blocks.settle(
                    *("x", lambda: verdict, lambda: verdict, close, "s1", dry_run),
                    block=runs[1]["block_id"],
                )
            self.assertEqual(len(self.calls("api")) > resizes, not dry_run)
        self.assert_even()

    def test_grid_precedence_is_flag_then_environment_then_config(self):
        config = self.home / ".config/agent-tooling/rex-layout.toml"
        config.parent.mkdir(parents=True)
        config.write_text('grid = "1x2"\n')
        for group, flags, environment, directions in (
            ("config", [], {}, ["below"]),
            ("env", [], {"REX_GRID": "3x1"}, ["right", "right"]),
            (
                "flag",
                ["--grid", "2x2"],
                {"REX_GRID": "3x1"},
                ["right", "below", "below"],
            ),
        ):
            with self.subTest(group=group):
                (self.home / "rex.log").unlink(missing_ok=True)
                (self.home / "rex.json").unlink(missing_ok=True)
                for _ in range(len(directions) + 2):
                    self.launch("--group", group, *flags, **environment)
                    self.assert_even()
                self.assertEqual(
                    [direction for _, direction in self.splits()][: len(directions)],
                    directions,
                )
                self.assertEqual(self.titles(), [group, f"{group} (2)"])

    def test_bad_grid_or_group_is_a_usage_error(self):
        for extra, environment in (
            (["--group", "g", "--grid", "0x3"], {}),
            (["--group", "g", "--grid", "six"], {}),
            (["--group", "g"], {"REX_GRID": "6"}),
            (["--group", "../g"], {}),
            (["--grid", "2x2"], {}),
            (["--beside", ""], {}),  # An unset shell variable.
        ):
            with self.subTest(extra=extra, environment=environment):
                self.assertEqual(self.run_cli(*extra, **environment).returncode, 2)

    def test_a_closed_anchor_falls_back_to_a_live_pane_then_a_new_window(self):
        first, second = (self.launch("--group", "g")["block_id"] for _ in range(2))
        self.close(second)
        third = self.launch("--group", "g")["block_id"]
        self.assertEqual(self.splits()[-1], (first, "right"))
        self.close(first, third)
        self.launch("--group", "g")
        self.assertEqual(self.titles(), ["g", "g"])

    def test_a_pane_that_closes_during_the_split_is_replanned(self):
        first, second = (self.launch("--group", "g")["block_id"] for _ in range(2))
        state = json.loads((self.home / "rex.json").read_text())
        (self.home / "rex.json").write_text(json.dumps({**state, "fail_split": True}))
        self.launch("--group", "g")
        self.assertEqual([anchor for anchor, _ in self.splits()[-2:]], [second, first])

    def test_beside_splits_right_then_below_when_narrow(self):
        first = self.launch("--group", "g", "--grid", "2x2")
        anchor = first["block_id"]
        beside = self.launch("--beside", anchor, "--grid", "2x2")
        self.assert_even()
        self.assertEqual(beside["window_id"], first["window_id"])
        self.launch("--beside", anchor.removeprefix("block:"), "--grid", "2x2")
        self.assertEqual(self.splits(), [(anchor, "right"), (anchor, "below")])
        # Both joined the anchor's group, so the fourth pane fills the window.
        self.assert_even()
        self.launch("--group", "g", "--grid", "2x2")
        self.assert_even()
        self.assertEqual(self.splits()[-1], (beside["block_id"], "below"))
        self.launch("--group", "g", "--grid", "2x2")
        self.assertEqual(self.titles(), ["g", "g (2)"])

    def test_beside_a_closed_block_uses_its_group(self):
        first, second = (self.launch("--group", "g")["block_id"] for _ in range(2))
        self.close(second)
        self.launch("--beside", second)
        self.assertEqual(self.splits()[-1][0], first)

    def test_beside_an_unknown_block_opens_a_tab(self):
        result = self.run_cli("--beside", "block:gone")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("block:gone", result.stderr)
        self.assertEqual(self.titles(), ["run1"])

    def test_concurrent_launches_share_one_window(self):
        processes = [
            subprocess.Popen(
                self.command("--group", "g"),
                env=self.environment,
                stdout=subprocess.DEVNULL,
            )
            for _ in range(6)
        ]
        self.assertEqual([process.wait() for process in processes], [0] * 6)
        self.assertEqual([len(panes) for panes in self.windows().values()], [6])

    def test_without_the_flags_each_run_is_its_own_tab(self):
        self.launch()
        self.launch()
        self.assertEqual(self.titles(), ["run1", "run2"])
        self.assertEqual(self.splits(), [])
        self.assertFalse((self.home / "state/groups").exists())


class GridSplit(unittest.TestCase):
    def test_a_free_column_is_filled_before_any_stacking(self):
        # A one-pane column splits right; without one, a column is carried over.
        for columns, expected in (
            ([["a", "b"], ["c"]], rex_layout.Split("c", Direction.RIGHT)),
            ([["a"], ["b", "c"]], rex_layout.Split("a", Direction.RIGHT)),
            ([["a", "b"]], rex_layout.Split("a", Direction.RIGHT, ("b",))),
        ):
            with self.subTest(columns=columns):
                self.assertEqual(rex_layout.grid_split(columns, Grid(3, 2)), expected)

    def test_full_grid_has_no_split(self):
        self.assertIsNone(rex_layout.grid_split([["a"]], Grid(1, 1)))


if __name__ == "__main__":
    unittest.main()
