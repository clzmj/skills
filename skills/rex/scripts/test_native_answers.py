"""Native answer shapes preserve question identity and cannot elevate review."""

import unittest
from native_answers import prepare_reply


class NativeAnswerTests(unittest.TestCase):
    def test_codex_exact_ids_and_claude_original_inputs(self):
        codex = {
            "method": "item/tool/requestUserInput",
            "params": {"questions": [{"id": "q1", "question": "Choose?"}]},
        }
        reply = {"answers": {"q1": {"answers": ["yes"]}}}
        self.assertEqual(prepare_reply("codex", codex, reply), reply)
        claude = {
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "AskUserQuestion",
                "input": {"questions": [{"question": "Choose?", "multiSelect": False}]},
            }
        }
        result = prepare_reply("claude", claude, {"answers": {"Choose?": "yes"}})
        self.assertEqual(result["behavior"], "allow")
        self.assertEqual(
            result["updatedInput"]["questions"], claude["request"]["input"]["questions"]
        )
        self.assertEqual(result["updatedInput"]["answers"], {"Choose?": "yes"})

    def test_unknown_keys_acknowledgements_and_escalation_refuse(self):
        cases = [
            (
                "codex",
                {"method": "item/commandExecution/requestApproval"},
                {"decision": "accept"},
            ),
            (
                "claude",
                {
                    "request": {
                        "subtype": "can_use_tool",
                        "tool_name": "Write",
                        "input": {"file_path": "forbidden"},
                    }
                },
                {"behavior": "allow"},
            ),
            (
                "codex",
                {
                    "method": "item/tool/requestUserInput",
                    "params": {"questions": [{"id": "one"}]},
                },
                {"answers": {"other": {"answers": ["yes"]}}},
            ),
            (
                "claude",
                {
                    "request": {
                        "subtype": "can_use_tool",
                        "tool_name": "AskUserQuestion",
                        "input": {"questions": [{"question": "Choose?"}]},
                    }
                },
                {"accepted": True},
            ),
        ]
        for provider, request, response in cases:
            with (
                self.subTest(provider=provider, request=request),
                self.assertRaises(ValueError),
            ):
                prepare_reply(provider, request, response)
        self.assertEqual(
            prepare_reply(
                "codex",
                {"method": "item/fileChange/requestApproval"},
                {"decision": "decline"},
            ),
            {"decision": "decline"},
        )


if __name__ == "__main__":
    unittest.main()
