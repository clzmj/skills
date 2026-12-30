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

def shell(block):
    return state.get("shells", {}).get(block)

if args[0] == "ls":
    out = {"sessions": [{"session_id": "s1"}]}
elif args[:2] == ["block", "ls"]:
    out = {"blocks": [
        {"block_id": b, "label": "shell" if shell(b) else "run",
         "flavor": "com.superlogical.terminal.shell"}
        for panes in state["windows"].values() for b in panes]}
elif args[:2] == ["block", "call"]:
    home = str(root)
    zsh = {"name": "zsh", "cwd": home}
    screen = shell(args[5])
    out = ({"child": zsh, "foreground": zsh, "home": home} if args[6] == "process"
           else {"content": screen})
elif args[:2] == ["block", "close"]:
    for panes in state["windows"].values():
        panes.pop(args[-1], None)
    state["windows"] = {w: p for w, p in state["windows"].items() if p}
    out = {}
elif args[:2] == ["session", "inspect"]:
    out = {"windows": [
        {"window_id": window, "layers": [{
            "blocks": [{"block_id": block} for block in blocks],
            "layout": {"rect": [0, 0, 1, 1], "split": {"nodes": [
                {"block_id": block, "rect": rect} for block, rect in blocks.items()]}},
        }]}
        for window, blocks in state["windows"].items()]}
elif args[:2] == ["window", "new"]:
    window, block = new_id("window"), new_id("block")
    state["windows"][window] = {block: [0, 0, 1, 1]}
    out = {"window_id": window, "block_ids": [block]}
elif args[0] == "split":
    anchor = option("-b")
    window = next((w for w, blocks in state["windows"].items() if anchor in blocks), None)
    if window is None or state.pop("fail_split", False):
        if window:
            del state["windows"][window][anchor]
            path.write_text(json.dumps(state))
        sys.exit("no such block")
    time.sleep(0.02)
    block, share = new_id("block"), int(option("--ratio")) / 100
    x, y, w, h = state["windows"][window][anchor]
    if option("--split") == "right":
        old, new = [x, y, w * (1 - share), h], [x + w * (1 - share), y, w * share, h]
    else:
        old, new = [x, y, w, h * (1 - share)], [x, y + h * (1 - share), w, h * share]
    state["windows"][window].update({anchor: old, block: new})
    out = {"block_ids": [block]}
path.write_text(json.dumps(state))
print(json.dumps(out))
"""


class LayoutCli(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        (self.home / "bin").mkdir()
        for name, body in (("rex", FAKE_REX), ("claude", "")):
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
        """(anchor, direction, new pane's percent) of each split."""
        return [
            tuple(c[c.index(name) + 1] for name in ("-b", "--split", "--ratio"))
            for c in self.calls("split")
        ]

    def windows(self):
        return json.loads((self.home / "rex.json").read_text())["windows"]

    def close(self, *blocks):
        state = json.loads((self.home / "rex.json").read_text())
        for panes in state["windows"].values():
            for block in blocks:
                panes.pop(block, None)
        state["windows"] = {w: p for w, p in state["windows"].items() if p}
        (self.home / "rex.json").write_text(json.dumps(state))

    def add_shell(self, screen):
        """A session's default window, as `rex new` leaves it."""
        state = {"next": 90, "windows": {"window:0": {"block:0": [0, 0, 1, 1]}}}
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
        self.assertIn("window:0", self.windows())

    def titles(self):
        return [c[c.index("-s") + 2] for c in self.calls("window", "new")]

    def test_6x3_fills_columns_then_rows_evenly_and_overflows_at_19(self):
        runs = [self.launch("--group", "per-1") for _ in range(19)]
        ids = [run["block_id"] for run in runs]
        self.assertEqual(len({run["window_id"] for run in runs[:18]}), 1)
        self.assertEqual(
            self.splits(),
            [
                *(
                    (ids[i], "right", percent)
                    for i, percent in enumerate(("83", "80", "75", "67", "50"))
                ),
                *((ids[i], "below", "67") for i in range(6)),
                *((ids[i + 6], "below", "50") for i in range(6)),
            ],
        )
        self.assertNotEqual(runs[18]["window_id"], runs[0]["window_id"])
        self.assertEqual(self.titles(), ["per-1", "per-1 (2)"])
        for x, y, width, height in self.windows()[runs[0]["window_id"]].values():
            self.assertAlmostEqual(width, 1 / 6, delta=0.01)
            self.assertAlmostEqual(height, 1 / 3, delta=0.01)
        for call in self.calls("split"):
            self.assertIn("--focus=false", call)
            self.assertIn("--keep-open", call)
            self.assertEqual(call[call.index("-c") + 1], str(self.home))
            self.assertEqual(call[-3:-1], ["--", "/bin/sh"])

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
                for _ in range(len(directions) + 2):
                    self.launch("--group", group, *flags, **environment)
                self.assertEqual(
                    [direction for _, direction, _ in self.splits()][: len(directions)],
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
        ):
            with self.subTest(extra=extra, environment=environment):
                self.assertEqual(self.run_cli(*extra, **environment).returncode, 2)

    def test_a_closed_anchor_falls_back_to_a_live_pane_then_a_new_window(self):
        first, second = (self.launch("--group", "g")["block_id"] for _ in range(2))
        self.close(second)
        third = self.launch("--group", "g")["block_id"]
        self.assertEqual(self.splits()[-1][:2], (first, "right"))
        self.close(first, third)
        self.launch("--group", "g")
        self.assertEqual(self.titles(), ["g", "g"])

    def test_a_pane_that_closes_during_the_split_is_replanned(self):
        first, second = (self.launch("--group", "g")["block_id"] for _ in range(2))
        state = json.loads((self.home / "rex.json").read_text())
        (self.home / "rex.json").write_text(json.dumps({**state, "fail_split": True}))
        self.launch("--group", "g")
        self.assertEqual(
            [anchor for anchor, _, _ in self.splits()[-2:]], [second, first]
        )

    def test_beside_splits_right_then_below_when_narrow(self):
        first = self.launch("--group", "g", "--grid", "2x2")
        anchor = first["block_id"]
        beside = self.launch("--beside", anchor, "--grid", "2x2")
        self.assertEqual(beside["window_id"], first["window_id"])
        self.launch("--beside", anchor.removeprefix("block:"), "--grid", "2x2")
        self.assertEqual(
            self.splits(), [(anchor, "right", "50"), (anchor, "below", "50")]
        )
        # Both joined the anchor's group, so the fourth pane fills the window.
        self.launch("--group", "g", "--grid", "2x2")
        self.assertEqual(self.splits()[-1][:2], (beside["block_id"], "below"))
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
    def test_a_column_that_lost_its_top_row_still_gets_rows_first(self):
        sizes = {block: (0.5, 0.5) for block in "abc"}
        split = rex_layout.grid_split([["a", "b"], ["c"]], sizes, Grid(3, 2))
        assert split is not None
        self.assertEqual((split.anchor, split.direction), ("c", Direction.BELOW))

    def test_full_grid_has_no_split(self):
        sizes = {"a": (1.0, 1.0)}
        self.assertIsNone(rex_layout.grid_split([["a"]], sizes, Grid(1, 1)))


if __name__ == "__main__":
    unittest.main()
