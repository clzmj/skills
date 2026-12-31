"""Synthetic parser contracts; preserve the historical native question corpus."""

import json
import hashlib
import unittest
from pathlib import Path

import provider_events as p


def hook(**changes):
    value = dict(
        hook_event_name="PreToolUse",
        session_id="native-fixture",
        turn_id="turn-1",
        tool_name="request_user_input",
        tool_use_id="q1",
        tool_input={"questions": [{"id": "choose", "question": "Proceed?"}]},
    )
    value.update(changes)
    return value


class ProviderEventTests(unittest.TestCase):
    def test_recorded_envelopes_preserve_historical_provenance_and_uncertainty(self):
        root = Path(__file__).parents[3]
        fixture = json.loads(
            (root / "tests/qe/hooks/recorded-native-envelopes-v1.json").read_text()
        )
        self.assertFalse(fixture["current_serving_qualification"])
        for source in fixture["sources"]:
            self.assertEqual(
                hashlib.sha256((root / source["source"]).read_bytes()).hexdigest(),
                source["source_sha256"],
            )
            self.assertTrue(source["events"])
            for raw in source["events"]:
                self.assertLessEqual(
                    set(raw), {"hook_event_name", "tool_name", "tool_response"}
                )
                # Correlation/input below are the offline harness, not fields
                # claimed to have been recorded in the sanitized projection.
                event = p.parse_event(
                    {
                        "session_id": "offline",
                        "turn_id": "t",
                        "tool_use_id": "q",
                        "tool_input": {"questions": [{"question": "fixture"}]},
                        **raw,
                    },
                    source["provider"],
                )
                self.assertFalse(event.completed)
                self.assertIsNone(event.usage.value)

    def test_existing_native_question_adapters_preserve_ack_vs_answer(self):
        for provider, tool in (
            ("codex", "request_user_input"),
            ("codex", "request_user_input_async"),
            ("claude", "AskUserQuestion"),
        ):
            with self.subTest(provider=provider, tool=tool):
                raw = hook(tool_name=tool)
                event = p.parse_event(raw, provider)
                self.assertEqual(
                    (event.kind, event.phase, event.request_id),
                    (p.Kind.QUESTION, "request", "q1"),
                )
                ack = p.parse_event(
                    hook(
                        tool_name=tool,
                        hook_event_name="PostToolUse",
                        tool_response={"accepted": True},
                    ),
                    provider,
                )
                self.assertEqual(ack.phase, "ack")
                answer = p.parse_event(
                    hook(
                        tool_name=tool,
                        hook_event_name="PostToolUse",
                        tool_response={"answers": {"choose": "yes"}},
                    ),
                    provider,
                )
                self.assertEqual(
                    answer.phase, "ack" if tool.endswith("_async") else "answer"
                )

    def test_usage_fixtures_and_generic_errors_do_not_claim_subscription_limit(self):
        fixture = json.loads(
            (
                Path(__file__).parents[3] / "tests/qe/hooks/runtime-limits-v1.json"
            ).read_text()
        )
        self.assertEqual(fixture["schema"], "rex.provider-usage-fixture/1")
        for case in fixture["cases"]:
            with self.subTest(case=case["id"]):
                value = case.get("input")
                if "recorded_source" in case:
                    record = json.loads(
                        (
                            Path(__file__).parents[3] / case["recorded_source"]
                        ).read_text()
                    )
                    self.assertTrue(record["no_threads_or_turns_created"])
                    self.assertEqual(record["qualification"], "not established")
                    value = record["result"]
                self.assertEqual(p.usage_evidence(value).value, case["expected"])
        self.assertIsNone(p.usage_evidence({"usage": {"remaining_tokens": 4}}).value)
        self.assertTrue(
            p.usage_evidence(
                {
                    "usage": {
                        "subscription_available": True,
                        "subscription_limit_reached": True,
                    }
                }
            ).value
        )

    def test_stop_missing_provider_and_truncated_results_are_not_success(self):
        for raw, provider in (
            ({"hook_event_name": "Stop"}, "claude"),
            ({"type": "task_complete", "truncated": True}, "codex"),
            ({"type": "result"}, "claude"),
            ({"type": "SessionEnd"}, "claude"),
            ({"type": "task_complete"}, None),
        ):
            event = p.parse_event(raw, provider)
            self.assertFalse(event.completed)
            self.assertIsNone(event.success)

    def test_requested_model_never_fills_unknown_effective_backend(self):
        event = p.parse_event(
            {"type": "task_complete", "requested_backend": "alias", "model": "alias"},
            "codex",
        )
        self.assertEqual(event.requested_backend, "alias")
        self.assertIsNone(event.effective_backend)
        observed = p.parse_event({"effective_backend": "observed-version"}, "codex")
        self.assertEqual(observed.effective_backend, "observed-version")

    def test_daemon_and_exec_final_messages_are_output_not_terminal_authority(self):
        raw = {
            "type": "response_item",
            "payload": {
                "role": "assistant",
                "phase": "final_answer",
                "content": [{"type": "output_text", "text": "findings"}],
            },
        }
        event = p.parse_event(raw, "codex")
        self.assertEqual(
            (event.kind, event.result, event.completed),
            (p.Kind.RESULT, "findings", False),
        )
        event = p.parse_event(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "findings"},
            },
            "codex",
            route="exec",
        )
        self.assertEqual((event.result, event.completed), ("findings", False))
        raw["payload"]["phase"] = "analysis"
        self.assertIsNone(p.parse_event(raw, "codex").result)

    def test_terminal_formats_are_route_specific(self):
        codex = p.parse_event(
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "last_agent_message": "finished"},
            },
            "codex",
        )
        self.assertEqual(
            (codex.completed, codex.success, codex.result), (True, True, "finished")
        )
        for provider, route, raw, success in (
            (
                "claude",
                "exec",
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "ok",
                },
                True,
            ),
            (
                "claude",
                "exec",
                {"type": "result", "subtype": "error_max_turns", "is_error": True},
                False,
            ),
            ("codex", "exec", {"type": "turn.completed"}, True),
            ("codex", "exec", {"type": "turn.failed"}, False),
        ):
            event = p.parse_event(raw, provider, route=route)
            self.assertEqual((event.completed, event.success), (True, success))
        self.assertFalse(
            p.parse_event({"type": "turn.completed"}, "codex", route="daemon").completed
        )

    def test_filter_retains_real_results_and_unknown_remains_unknown(self):
        raw = {"error": {"code": "usage_limit_reached"}}
        event = p.parse_event(raw, "codex")
        self.assertFalse(p.callback_filter(event))
        raw.update({"type": "task_complete", "result": "real findings"})
        self.assertTrue(p.callback_filter(p.parse_event(raw, "codex")))
        for raw in (
            None,
            [],
            {"type": []},
            {"type": "result", "subtype": {}},
            {"tool_name": "request_user_input"},
        ):
            self.assertFalse(p.parse_event(raw, "claude").completed)


if __name__ == "__main__":
    unittest.main()
