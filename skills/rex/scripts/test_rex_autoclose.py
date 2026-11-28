#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""A run's own Rex tab closes only after DONE.md, a clean root Stop and delivery."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import grokbot_callback as callback
import rex_autoclose
import test_grokbot_callback as host
from rex_autoclose import AutocloseOutcome as Outcome
from rex_autoclose import AutocloseReason as Reason

TASK = "close-task"
LAUNCHED = 1_500_000_000
OWN = "block:own"


class FakeRex:
    """The `rex_json`, `rex_cli` and `subprocess.run` calls autoclose makes."""

    def __init__(self):
        self.windows = {"window:home": ("home", ["block:home"])}
        self.windows["window:own"] = (TASK, [OWN])
        self.closed: list[list[str]] = []
        self.close_code = 0

    def json(self, arguments):
        if arguments[0] == "ls":
            return {"sessions": [{"session_id": "session:other"}, {"session_id": "s1"}]}
        if arguments[2] != "s1":
            return {"session_id": arguments[2], "windows": []}
        return {
            "session_id": "s1",
            "windows": [
                {
                    "window_id": window,
                    "label": label,
                    "layers": [{"blocks": [{"block_id": block} for block in blocks]}],
                }
                for window, (label, blocks) in self.windows.items()
            ],
        }

    def cli(self):
        return ["rex"]

    def run(self, command, **_):
        self.closed.append(command)
        return subprocess.CompletedProcess(command, self.close_code, "", "")

    def close(self, session="", block=OWN):
        return rex_autoclose.close_own_tab(
            session, block, self.json, self.cli, self.run
        )


CLOSE_OWN = ["rex", "window", "close", "-s", "s1", "window:own"]


class OwnTabTests(unittest.TestCase):
    def setUp(self):
        self.rex = FakeRex()

    def assert_kept(self, reason, **arguments):
        result = self.rex.close(**arguments)
        self.assertEqual((result.outcome, result.reason), (Outcome.SKIPPED, reason))
        self.assertEqual(self.rex.closed, [])

    def test_closes_only_the_window_of_the_given_block(self):
        for session in ("", "s1"):
            self.rex.closed.clear()
            result = self.rex.close(session)
            self.assertEqual((result.outcome, result.reason), (Outcome.CLOSED, None))
            self.assertEqual(self.rex.closed, [CLOSE_OWN])

    def test_window_with_two_blocks_is_kept(self):
        self.rex.windows["window:own"] = (TASK, [OWN, "block:split"])
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED)

    def test_home_window_is_kept(self):
        self.rex.windows["window:own"] = ("home", [OWN])
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED)

    def test_last_window_is_kept(self):
        del self.rex.windows["window:home"]
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED)

    def test_no_block_in_the_environment_is_kept(self):
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED, block="")

    def test_rex_error_is_kept(self):
        def broken(_):
            raise RuntimeError("no server")

        self.rex.json = broken
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED)

    def test_missing_block_is_success_without_a_close(self):
        for session in ("", "s1", "session:gone"):
            result = self.rex.close(session, block="block:gone")
            self.assertEqual(
                (result.outcome, result.reason), (Outcome.CLOSED, Reason.ALREADY_GONE)
            )
        self.assertEqual(self.rex.closed, [])

    def test_failed_close_of_a_present_block_is_reported(self):
        self.rex.close_code = 1
        result = self.rex.close()
        self.assertEqual(
            (result.outcome, result.reason), (Outcome.SKIPPED, Reason.CLOSE_FAILED)
        )

    def test_block_that_vanished_during_a_failed_close_is_success(self):
        def vanish(command, **_):
            del self.rex.windows["window:own"]
            return subprocess.CompletedProcess(command, 1, "", "")

        self.rex.run = vanish
        result = self.rex.close()
        self.assertEqual(
            (result.outcome, result.reason), (Outcome.CLOSED, Reason.ALREADY_GONE)
        )


class FlowTests(unittest.TestCase):
    """Hook to closer, with the callback suite's local webhook and temp state."""

    close_server = host.CallbackTests.close_server
    data = host.CallbackTests.data
    drain = host.CallbackTests.drain

    def setUp(self):
        host.CallbackTests.setUp(self)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.fake = FakeRex()
        for item in (
            patch.dict(
                os.environ,
                {
                    "GROKBOT_AUTOCLOSE": "1",
                    "GROKBOT_TASK_ID": TASK,
                    "GROKBOT_RUN_DIR": str(self.run_dir),
                    "GROKBOT_LAUNCHED_AT": str(LAUNCHED),
                    "REX_BLOCK": OWN,
                    "REX_SESSION": "s1",
                },
            ),
            patch.object(callback.rex, "rex_json", self.fake.json),
            patch.object(callback.rex, "rex_cli", self.fake.cli),
            patch.object(rex_autoclose, "WAIT_SECONDS", 0.2),
            patch.object(rex_autoclose, "POLL_SECONDS", 0.01),
        ):
            item.start()
            self.addCleanup(item.stop)

    def done(self, text="finished", name="DONE.md"):
        (self.run_dir / name).write_text(text)

    def hook(self, name="Stop", **fields):
        """Run one hook and return the argv of each closer it started."""
        with patch.object(callback.subprocess, "Popen") as launch:
            callback.notify("claude", self.data(name, **fields))
        return [
            call.args[0][2:]
            for call in launch.call_args_list
            if Path(call.args[0][1]).name == "rex_autoclose.py"
        ]

    def finish(self, argv):
        """The detached closer, in process; `subprocess.run` is only the close here."""
        with patch.object(rex_autoclose.subprocess, "run", self.fake.run):
            rex_autoclose.main(argv)

    def receipts(self):
        lines = (self.root / "state/grokbot-callback-receipts.jsonl").read_text()
        return [
            (row["outcome"], row.get("reason"))
            for row in map(json.loads, lines.splitlines())
            if row["outcome"].startswith("autoclose_")
        ]

    def assert_no_close(self, reason, closers):
        self.assertEqual(closers, [])
        self.assertEqual(self.receipts()[-1], ("autoclose_skipped", reason))

    def stop_after_prompt(self, **fields):
        self.hook("UserPromptSubmit")
        return self.hook(**fields)

    def test_clean_stop_sends_run_finished_then_closes_the_own_window_once(self):
        self.done()
        closers = self.stop_after_prompt()
        self.assertEqual(len(closers), 1)
        order = []
        run = self.fake.run

        def closing(command, **kwargs):
            order.append([body["event"] for body, _ in self.requests])
            return run(command, **kwargs)

        self.fake.run = closing
        with patch.object(rex_autoclose.time, "sleep", lambda _: self.drain()):
            self.finish(closers[0])
        self.assertEqual(order, [["run_finished"]])
        self.assertEqual(self.fake.closed, [CLOSE_OWN])
        self.assertEqual(self.receipts()[-1], ("autoclose_closed", None))
        self.assertEqual(self.hook(), [])  # A second Stop of the same turn.
        self.assertEqual(self.receipts()[-1][0], "autoclose_skipped")

    def test_stop_without_done_does_not_close(self):
        self.assert_no_close("no_done", self.stop_after_prompt())

    def test_unusable_done_does_not_close(self):
        target = self.root / "elsewhere"
        target.write_text("finished")
        done = self.run_dir / "DONE.md"
        for make in (
            lambda: done.write_text(""),
            lambda: done.symlink_to(target),
            done.mkdir,
        ):
            make()
            self.assert_no_close("no_done", self.stop_after_prompt())
            done.rmdir() if done.is_dir() and not done.is_symlink() else done.unlink()

    def test_stale_done_or_unknown_launch_time_does_not_close(self):
        self.done()
        os.utime(self.run_dir / "DONE.md", (LAUNCHED - 1, LAUNCHED - 1))
        self.assert_no_close("stale_done", self.stop_after_prompt())
        self.done()
        for value in ("", "nan", "soon"):
            with patch.dict(os.environ, {"GROKBOT_LAUNCHED_AT": value}):
                self.assert_no_close("stale_done", self.stop_after_prompt())

    def test_question_does_not_close(self):
        self.done()
        self.done(name="QUESTION.md")
        self.assert_no_close("question", self.stop_after_prompt())

    def test_default_run_dir_comes_from_the_task_id(self):
        directory = self.root / ".local/state/egm" / TASK
        directory.mkdir(parents=True)
        (directory / "DONE.md").write_text("finished")
        with patch.dict(os.environ, {"HOME": str(self.root), "GROKBOT_RUN_DIR": ""}):
            self.assertEqual(len(self.stop_after_prompt()), 1)
            with patch.dict(os.environ, {"GROKBOT_TASK_ID": f"../egm/{TASK}"}):
                self.assert_no_close("no_done", self.stop_after_prompt())

    def test_live_background_work_does_not_close(self):
        self.done()
        task = {"id": "shell", "status": "running"}
        for fields in ({"background_tasks": [task]}, {"session_crons": [{"id": "c"}]}):
            self.assert_no_close("background", self.stop_after_prompt(**fields))
        # A stale task no longer holds run_finished, but it still blocks the close.
        self.stop_after_prompt(background_tasks=[task])
        self.assert_no_close("background", self.hook(background_tasks=[task]))

    def test_child_and_failed_stops_do_not_close(self):
        self.done()
        self.hook("UserPromptSubmit")
        self.hook("SubagentStart", agent_id="child")
        self.assert_no_close("not_root", self.hook("SubagentStop", agent_id="child"))
        self.assert_no_close("not_root", self.hook(agent_id="child"))
        self.assert_no_close("not_clean_stop", self.hook("StopFailure"))
        self.assert_no_close("not_clean_stop", self.stop_after_prompt(error="boom"))

    def test_idle_release_does_not_close_but_a_later_clean_stop_may(self):
        self.done()
        self.stop_after_prompt(background_tasks=[{"id": "shell", "status": "running"}])
        released = self.hook("Notification", notification_type="idle_prompt")
        self.assert_no_close("not_clean_stop", released)
        self.assertEqual(len(self.hook()), 1)

    def test_run_without_opt_in_does_not_close(self):
        self.done()
        with patch.dict(os.environ, {"GROKBOT_AUTOCLOSE": ""}):
            self.assert_no_close("not_opted_in", self.stop_after_prompt())

    def test_failed_or_unconfirmed_delivery_keeps_the_tab(self):
        self.done()
        for statuses in ([500, 500, 500], None):
            (closer,) = self.stop_after_prompt()
            if statuses:
                self.statuses[:] = statuses
                self.drain()
            self.finish(closer)
            self.assertEqual(
                self.receipts()[-1], ("autoclose_skipped", "delivery_failed")
            )
        self.assertEqual(self.fake.closed, [])
        # Autoclose receipts must not turn a failed delivery into a pending one.
        self.assertEqual(len(callback.health()["failed"]), 1)

    def test_activity_during_the_wait_keeps_the_tab(self):
        self.done()
        for name, fields in (
            ("PreToolUse", {"tool_name": "Bash"}),
            ("UserPromptSubmit", {}),
            ("Stop", {"session_crons": [{"id": "c"}]}),
        ):
            with self.subTest(name=name):
                (closer,) = self.stop_after_prompt()
                self.drain()
                self.hook(name, **fields)
                self.finish(closer)
                self.assertEqual(self.receipts()[-1], ("autoclose_skipped", "resumed"))
        self.assertEqual(self.fake.closed, [])

    def test_question_written_during_the_wait_keeps_the_tab(self):
        self.done()
        (closer,) = self.stop_after_prompt()
        self.drain()
        self.done(name="QUESTION.md")
        self.finish(closer)
        self.assertEqual(self.receipts()[-1], ("autoclose_skipped", "question"))
        self.assertEqual(self.fake.closed, [])


if __name__ == "__main__":
    unittest.main()
