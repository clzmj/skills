#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""A run's own Rex tab closes only after DONE.md, a clean root Stop and delivery."""

import json
import os
import subprocess
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import grokbot_callback as callback
import rex_autoclose
import run_sandbox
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
        self.detached: list[str] = []
        self.close_code = 0

    def blocks(self):
        return [block for _, blocks in self.windows.values() for block in blocks]

    def json(self, arguments):
        if arguments[0] == "ls":
            return {"sessions": [{"session_id": "session:other"}, {"session_id": "s1"}]}
        if arguments[:2] == ["block", "ls"]:
            return {"blocks": [{"block_id": b} for b in self.blocks() + self.detached]}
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
        if command[1:3] == ["block", "close"] and not self.close_code:
            self.windows = {
                window: (label, kept)
                for window, (label, blocks) in self.windows.items()
                if (kept := [b for b in blocks if b != command[-1]])
            }
        return subprocess.CompletedProcess(command, self.close_code, "", "")

    def close(self, block=OWN, blocker=lambda: None):
        return rex_autoclose.close_own_tab(
            block, self.json, self.cli, self.run, blocker
        )


CLOSE_OWN = ["rex", "block", "close", "-s", "s1", OWN]
KILL_SESSION = ["rex", "session", "kill", "s1"]


def row(kind, offset=60.0, **fields):
    """A transcript row stamped `offset` seconds from now."""
    stamp = datetime.fromtimestamp(time.time() + offset, timezone.utc)
    return {"type": kind, "timestamp": stamp.isoformat(), **fields}


def summary(offset=60.0, **fields):
    """Written once every Stop hook has finished."""
    return row("system", offset, subtype="stop_hook_summary", **fields)


def bookkeeping():
    """What Claude Code appends after every Stop, plus a final reply flushed late."""
    return [
        row("assistant", offset=-60),
        row("attachment", attachment={"type": "hook_success", "hookEvent": "Stop"}),
        row("attachment", attachment={"type": "hook_non_blocking_error"}),
        summary(),
        row("system", subtype="turn_duration"),
        {"type": "last-prompt"},
    ]


class OwnTabTests(unittest.TestCase):
    def setUp(self):
        self.rex = FakeRex()

    def assert_kept(self, reason, **arguments):
        result = self.rex.close(**arguments)
        self.assertEqual((result.outcome, result.reason), (Outcome.SKIPPED, reason))
        self.assertEqual(self.rex.closed, [])

    def assert_result(self, result, outcome, reason):
        self.assertEqual((result.outcome, result.reason), (outcome, reason))

    def test_closes_only_the_given_block(self):
        self.assert_result(self.rex.close(), Outcome.CLOSED, None)
        self.assertEqual(self.rex.closed, [CLOSE_OWN])

    def test_a_shared_window_loses_only_the_runs_own_pane(self):
        self.rex.windows["window:own"] = (TASK, [OWN, "block:split"])
        self.assert_result(self.rex.close(), Outcome.CLOSED, None)
        self.assertEqual(self.rex.closed, [CLOSE_OWN])
        self.assertEqual(self.rex.blocks(), ["block:home", "block:split"])

    def test_home_window_is_kept(self):
        self.rex.windows["window:own"] = ("home", [OWN])
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED)

    def test_the_last_run_of_a_session_takes_the_session_with_it(self):
        del self.rex.windows["window:home"]
        self.assert_result(self.rex.close(), Outcome.CLOSED, None)
        self.assertEqual(self.rex.closed, [CLOSE_OWN, KILL_SESSION])

    def test_a_detached_block_keeps_the_session(self):
        del self.rex.windows["window:home"]
        self.rex.detached = ["block:background"]
        self.assert_result(self.rex.close(), Outcome.CLOSED, None)
        self.assertEqual(self.rex.closed, [CLOSE_OWN])

    def test_no_block_in_the_environment_is_kept(self):
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED, block="")

    def test_rex_error_is_kept(self):
        def broken(_):
            raise RuntimeError("no server")

        self.rex.json = broken
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED)

    def test_missing_rex_binary_has_its_own_reason(self):
        def missing():
            raise RuntimeError("Rex CLI is unavailable")

        self.rex.cli = missing
        self.assert_kept(Reason.REX_UNAVAILABLE)

    def test_blocker_found_just_before_the_close_keeps_the_tab(self):
        self.assert_kept(Reason.RESUMED, blocker=lambda: Reason.RESUMED)

    def test_missing_block_is_success_without_a_close(self):
        result = self.rex.close(block="block:gone")
        self.assert_result(result, Outcome.CLOSED, Reason.ALREADY_GONE)
        self.assertEqual(self.rex.closed, [])

    def vanishing_session(self):
        inspect = self.rex.json

        def json_(arguments):
            if "session:other" in arguments:
                raise RuntimeError("session not found")
            return inspect(arguments)

        self.rex.json = json_

    def test_another_session_vanishing_does_not_hide_the_own_block(self):
        self.vanishing_session()
        self.assert_result(self.rex.close(), Outcome.CLOSED, None)

    def test_gone_is_not_assumed_when_a_session_could_not_be_inspected(self):
        self.vanishing_session()
        self.assert_kept(Reason.OWN_TAB_UNVERIFIED, block="block:gone")

    def test_failed_close_of_a_present_block_is_reported(self):
        self.rex.close_code = 1
        self.assert_result(self.rex.close(), Outcome.SKIPPED, Reason.CLOSE_FAILED)

    def test_block_that_vanished_during_a_failed_close_is_success(self):
        def vanish(command, **_):
            del self.rex.windows["window:own"]
            return subprocess.CompletedProcess(command, 1, "", "")

        self.rex.run = vanish
        self.assert_result(self.rex.close(), Outcome.CLOSED, Reason.ALREADY_GONE)


class FlowTests(unittest.TestCase):
    """Hook to closer, with the callback suite's local webhook and temp state."""

    close_server = host.CallbackTests.close_server
    drain = host.CallbackTests.drain

    def data(self, name="Stop", **fields):
        fields.setdefault("transcript_path", str(self.transcript))
        return host.CallbackTests.data(self, name, **fields)

    def append(self, *rows):
        with self.transcript.open("a") as stream:
            stream.writelines(json.dumps(entry) + "\n" for entry in rows)

    def setUp(self):
        host.CallbackTests.setUp(self)
        self.transcript = self.root / "transcript.jsonl"
        self.append(row("assistant", offset=-60))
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
            patch.object(rex_autoclose, "SETTLE_SECONDS", 0),
            patch.object(rex_autoclose, "POLL_SECONDS", 0.01),
        ):
            item.start()
            self.addCleanup(item.stop)

    def done(self, text="finished", name="DONE.md", mtime=None):
        """Dated ahead by default: written during whichever turn the test runs next."""
        (self.run_dir / name).write_text(text)
        mtime = time.time() + 60 if mtime is None else mtime
        os.utime(self.run_dir / name, (mtime, mtime))

    def hook(self, name="Stop", **fields):
        """Run one hook and return (argv, environment) of each closer it started."""
        with patch.object(callback.subprocess, "Popen") as launch:
            callback.notify("claude", self.data(name, **fields))
        return [
            (call.args[0][2:], call.kwargs["env"])
            for call in launch.call_args_list
            if Path(call.args[0][1]).name == "rex_autoclose.py"
        ]

    def finish(self, closer, summarized=True):
        """The detached closer, in process; `subprocess.run` is only the close here."""
        argv, environment = closer
        if summarized and self.transcript.exists() and self.transcript.stat().st_size:
            self.append(summary())
        with (
            patch.dict(os.environ, environment),
            patch.object(rex_autoclose.subprocess, "run", self.fake.run),
        ):
            rex_autoclose.main(argv)

    def receipts(self):
        path = self.root / "state/grokbot-callback-receipts.jsonl"
        lines = path.read_text() if path.exists() else ""
        return [
            (entry["outcome"], entry.get("reason"))
            for entry in map(json.loads, lines.splitlines())
            if entry["outcome"].startswith("autoclose_")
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

    def test_protected_files_are_restored_only_after_the_tab_is_closed(self):
        closer = self.closer_after_clean_stop()
        closer[1]["GROKBOT_INTEGRITY"] = "/state/run.integrity.json"
        closer[1]["GROKBOT_TAB_PID"] = "4242"
        calls = []
        with (
            patch.object(run_sandbox, "tab_group", lambda pid: int(pid)),
            patch.object(
                run_sandbox,
                "restore_after_exit",
                lambda spec, group: calls.append((spec, group, list(self.fake.closed))),
            ),
        ):
            self.finish(closer)
        self.assertEqual(
            calls, [(Path("/state/run.integrity.json"), 4242, [CLOSE_OWN])]
        )

    def test_a_kept_tab_is_not_restored(self):
        closer = self.closer_after_clean_stop()
        closer[1]["GROKBOT_INTEGRITY"] = "/state/run.integrity.json"
        self.append(row("assistant"))
        with patch.object(run_sandbox, "restore_after_exit") as restore:
            self.finish(closer)
        self.assertEqual(self.fake.closed, [])
        restore.assert_not_called()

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
        self.done(mtime=LAUNCHED - 1)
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
        os.utime(directory / "DONE.md", (time.time() + 60,) * 2)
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
        self.assertEqual(self.hook("SubagentStop", agent_id="child"), [])
        self.assertEqual(self.hook(agent_id="child"), [])
        self.assertEqual(self.receipts(), [])  # Children are not decisions.
        self.assert_no_close("not_clean_stop", self.hook("StopFailure"))
        self.assert_no_close("not_clean_stop", self.stop_after_prompt(error="boom"))
        self.assert_no_close(
            "not_clean_stop", self.stop_after_prompt(stop_hook_active=True)
        )

    def test_idle_release_does_not_close_but_a_later_clean_stop_may(self):
        self.done()
        self.stop_after_prompt(background_tasks=[{"id": "shell", "status": "running"}])
        released = self.hook("Notification", notification_type="idle_prompt")
        self.assert_no_close("not_clean_stop", released)
        self.assertEqual(len(self.hook()), 1)

    def test_run_without_opt_in_does_not_close(self):
        self.done()
        with patch.dict(os.environ, {"GROKBOT_AUTOCLOSE": ""}):
            self.assertEqual(self.stop_after_prompt(), [])
        self.assertEqual(self.receipts(), [])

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

    def closer_after_clean_stop(self):
        self.done()
        (closer,) = self.stop_after_prompt()
        self.drain()
        return closer

    def assert_kept(self, closer, reason="resumed", summarized=True):
        self.finish(closer, summarized)
        self.assertEqual(self.receipts()[-1], ("autoclose_skipped", reason))
        self.assertEqual(self.fake.closed, [])

    def test_continuation_after_a_blocked_stop_keeps_the_tab(self):
        feedback = {"content": "Stop hook feedback: not yet"}
        for entry in (
            row("assistant"),
            row("user", isMeta=True, message=feedback),
            row("attachment", attachment={"type": "hook_blocking_error"}),
            {"type": "assistant"},  # No timestamp: assume it is new.
        ):
            with self.subTest(entry=entry):
                closer = self.closer_after_clean_stop()
                self.append(*bookkeeping(), entry)
                self.assert_kept(closer)

    def test_a_hook_that_stopped_claude_keeps_the_tab_and_says_so(self):
        for entry in (
            summary(preventedContinuation=True),
            row("attachment", attachment={"type": "hook_stopped_continuation"}),
        ):
            with self.subTest(entry=entry):
                closer = self.closer_after_clean_stop()
                self.append(entry)
                self.assert_kept(closer, "stopped_by_hook")

    def slow_summary(self, after):
        """A sleep that writes the summary on its `after`th call."""
        calls = []

        def sleep(_):
            calls.append(1)
            if len(calls) == after:
                self.append(summary())

        return calls, sleep

    def test_closes_once_a_late_stop_summary_appears(self):
        closer = self.closer_after_clean_stop()
        calls, sleep = self.slow_summary(after=3)
        with (
            patch.object(rex_autoclose, "WAIT_SECONDS", 60),
            patch.object(rex_autoclose.time, "sleep", sleep),
        ):
            self.finish(closer, summarized=False)
        self.assertGreaterEqual(len(calls), 3)
        self.assertEqual(self.fake.closed, [CLOSE_OWN])

    def test_without_a_stop_summary_the_tab_is_kept(self):
        closer = self.closer_after_clean_stop()
        self.append(summary(offset=-60), row("system", subtype="turn_duration"))
        self.assert_kept(closer, "no_stop_summary", summarized=False)

    def test_closer_called_by_an_older_hook_keeps_the_tab(self):
        argv, environment = self.closer_after_clean_stop()
        self.append(summary())
        older = {**environment, rex_autoclose.STOP_ENV: ""}
        for fields in (argv, [*argv, str(self.transcript), "0", "0.0"]):
            with self.subTest(count=len(fields)):
                self.assert_kept((fields, older), "version_mismatch", summarized=False)

    def test_an_older_closer_called_by_this_hook_neither_crashes_nor_closes(self):
        # It unpacks five fields and closes only if the record has autoclose_turn.
        argv, _ = self.closer_after_clean_stop()
        self.assertEqual(len(argv), 5)
        self.assertNotIn("autoclose_turn", callback.actor_state(argv[1]))

    def test_the_records_every_stop_appends_do_not_keep_the_tab(self):
        closer = self.closer_after_clean_stop()
        self.append(*bookkeeping())
        self.finish(closer, summarized=False)
        self.assertEqual(self.fake.closed, [CLOSE_OWN])
        self.assertEqual(self.receipts()[-1], ("autoclose_closed", None))

    def test_a_reply_that_starts_during_the_settle_keeps_the_tab(self):
        closer = self.closer_after_clean_stop()
        with (
            patch.object(rex_autoclose, "WAIT_SECONDS", 60),
            patch.object(rex_autoclose, "SETTLE_SECONDS", 5),
            patch.object(
                rex_autoclose.time, "sleep", lambda _: self.append(row("assistant"))
            ),
        ):
            self.assert_kept(closer)

    def test_unreadable_or_truncated_transcript_keeps_the_tab(self):
        closer = self.closer_after_clean_stop()
        self.transcript.write_text("")
        self.assert_kept(closer, "no_stop_summary")
        closer = self.closer_after_clean_stop()
        self.transcript.unlink()
        self.assert_kept(closer, "no_stop_summary")

    def test_a_stop_hook_continuation_disarms_the_waiting_closer(self):
        closer = self.closer_after_clean_stop()
        self.hook(stop_hook_active=True)
        self.assert_kept(closer)

    def test_prompt_between_the_lookup_and_the_close_keeps_the_tab(self):
        closer = self.closer_after_clean_stop()
        lookup = self.fake.json

        def prompting(arguments):
            if arguments[0] == "ls":
                self.hook("UserPromptSubmit")
            return lookup(arguments)

        with patch.object(callback.rex, "rex_json", prompting):
            self.assert_kept(closer)

    def test_nested_cli_without_parent_env_does_not_close_the_parents_tab(self):
        self.done()
        self.hook("UserPromptSubmit")
        nested = {"session_id": "0e0e0e0e-nested"}
        self.hook("UserPromptSubmit", **nested)
        self.assert_no_close("not_root", self.hook(**nested))
        self.hook("SessionEnd", **nested)
        self.assertEqual(len(self.hook()), 1)  # The parent still closes itself.
        # A parent that already stopped, say with a stale shell, still owns the tab.
        self.hook("UserPromptSubmit", **nested)
        self.assert_no_close("not_root", self.hook(**nested))

    def test_done_from_an_earlier_turn_does_not_close_a_later_turn(self):
        self.done(mtime=LAUNCHED + 1)
        self.assert_no_close("stale_done", self.stop_after_prompt())

    def test_closer_that_cannot_start_leaves_a_receipt_and_assumptions(self):
        self.done()
        for error in (OSError, ValueError):
            with self.subTest(error=error):
                self.hook("UserPromptSubmit")
                with (
                    patch.dict(os.environ, {callback.FLAG_ENV: "1"}),
                    patch.object(callback.rex_autoclose, "start", side_effect=error),
                    patch.object(callback, "record_assumptions") as record,
                ):
                    self.hook()
                record.assert_called_once()
                self.assertEqual(
                    self.receipts()[-1], ("autoclose_skipped", "start_failed")
                )
                log = self.root / "state/grokbot-callback-receipts.jsonl"
                last = json.loads(log.read_text().splitlines()[-1])
                self.assertEqual(last["agent_session_id"], self.data()["session_id"])


if __name__ == "__main__":
    unittest.main()
