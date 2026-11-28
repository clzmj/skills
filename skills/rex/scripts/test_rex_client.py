#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import rex_client as client


class RexClientTests(unittest.TestCase):
    def test_remote_default_cannot_be_inherited(self):
        result = client.subprocess.CompletedProcess(
            [], 0, '{"endpoint":"unix:///run/user/1001/rex/server.sock"}', ""
        )
        with (
            patch.dict(client.os.environ, {"REX_SERVER": "some-other-machine:22"}),
            patch.object(client.shutil, "which", return_value="/bin/rex"),
            patch.object(client.subprocess, "run", return_value=result) as discover,
        ):
            self.assertEqual(
                client.rex_cli()[2], "unix:///run/user/1001/rex/server.sock"
            )
            self.assertNotIn("REX_SERVER", discover.call_args.kwargs["env"])
            self.assertEqual(discover.call_args.args[0][-2:], ["whoami", "--json"])

    def test_existing_local_endpoint_needs_no_discovery(self):
        with (
            patch.dict(client.os.environ, {"REX_SERVER": "unix:///custom/rex.sock"}),
            patch.object(client.shutil, "which", return_value="/bin/rex"),
            patch.object(client.subprocess, "run") as discover,
        ):
            self.assertEqual(client.rex_cli()[2], "unix:///custom/rex.sock")
            discover.assert_not_called()

    def test_local_discovery_rejects_remote_or_invalid_metadata(self):
        for code, output in [
            (0, '{"endpoint":"https://remote.example"}'),
            (0, "[]"),
            (0, "invalid"),
            (1, ""),
        ]:
            result = client.subprocess.CompletedProcess([], code, output, "")
            with (
                self.subTest(output=output),
                patch.dict(client.os.environ, {}, clear=True),
                patch.object(client.shutil, "which", return_value="/bin/rex"),
                patch.object(client.subprocess, "run", return_value=result),
            ):
                with self.assertRaises(RuntimeError):
                    client.rex_cli()

    def test_main_session_uses_live_environment_without_creation(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(client, "STATE", Path(folder)),
            patch.dict(client.os.environ, {"REX_SESSION": "main"}, clear=True),
            patch.object(
                client, "rex_json", return_value={"sessions": [{"session_id": "main"}]}
            ) as call,
        ):
            self.assertEqual(client.main_session(), "main")
            self.assertEqual(call.call_count, 1)

    def test_unique_claude_foreground_is_supported_without_creating_a_session(self):
        layout = {
            "windows": [
                {
                    "layers": [
                        {
                            "blocks": [
                                {
                                    "creator_name": "com.superlogical.terminal",
                                    "block_id": "claude",
                                }
                            ]
                        }
                    ]
                }
            ]
        }
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(client, "STATE", Path(folder)),
            patch.dict(client.os.environ, {}, clear=True),
            patch.object(
                client,
                "rex_json",
                side_effect=[
                    {"sessions": [{"session_id": "main"}]},
                    layout,
                    {"foreground": {"name": "claude"}},
                ],
            ) as calls,
        ):
            self.assertEqual(client.main_session("claude-root"), "main")
            self.assertFalse(
                any(call.args[0][0] == "new" for call in calls.call_args_list)
            )

    def test_ambiguous_or_missing_host_never_creates_session(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(client, "STATE", Path(folder)),
            patch.dict(client.os.environ, {}, clear=True),
            patch.object(client, "rex_json", return_value={"sessions": []}) as call,
        ):
            with self.assertRaisesRegex(RuntimeError, "unambiguously"):
                client.main_session()
            call.assert_called_once_with(["ls", "--json"])


if __name__ == "__main__":
    unittest.main()
