"""Tests for the ACP attachment launcher.

Run: python3 test_acp_launch.py
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import acp_launch  # noqa: E402


def frame(blocks):
    return {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "session/prompt",
        "params": {"sessionId": "sess", "prompt": blocks},
    }


def attachment_prompt():
    png = base64.b64encode(b"\x89PNG-bytes").decode()
    pdf = base64.b64encode(b"%PDF-1.7 hello").decode()
    return frame([
        {"type": "text", "text": "look at these"},
        {
            "type": "image",
            "mimeType": "image/png",
            "data": png,
            "_meta": {"fileName": "shot 1.png", "attachment": True},
        },
        {
            "type": "resource",
            "resource": {
                "uri": "file:///attachments/../report.pdf",
                "mimeType": "application/pdf",
                "blob": pdf,
            },
            "_meta": {"fileName": "../../report.pdf"},
        },
        {
            "type": "resource",
            "resource": {"uri": "file:///attachments/notes.txt", "mimeType": "text/plain",
                         "text": "hello notes"},
        },
    ])


class MaterializeTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.directory = os.path.join(self.root, "attachments")

    def test_writes_every_kind_and_notes_paths(self):
        message = attachment_prompt()
        written = acp_launch.materialize(message, self.directory)
        self.assertEqual(
            sorted(os.path.basename(path) for path in written),
            ["notes.txt", "report.pdf", "shot-1.png"],
        )
        with open(os.path.join(self.directory, "shot-1.png"), "rb") as handle:
            self.assertEqual(handle.read(), b"\x89PNG-bytes")
        with open(os.path.join(self.directory, "report.pdf"), "rb") as handle:
            self.assertEqual(handle.read(), b"%PDF-1.7 hello")
        with open(os.path.join(self.directory, "notes.txt"), "rb") as handle:
            self.assertEqual(handle.read(), b"hello notes")

        blocks = message["params"]["prompt"]
        self.assertEqual(blocks[0], {"type": "text", "text": "look at these"})
        self.assertEqual(blocks[1]["type"], "text")
        notes = blocks[1]["text"]
        self.assertIn(os.path.join(self.directory, "shot-1.png"), notes)
        self.assertIn(os.path.join(self.directory, "report.pdf"), notes)
        self.assertIn("write a small reader", notes)
        self.assertEqual(blocks[2]["type"], "image", "images stay readable by the model")
        self.assertEqual(blocks[2]["_meta"]["fileName"], "shot 1.png")
        self.assertEqual([b["type"] for b in blocks[3:]], ["text", "text"])
        self.assertNotIn("blob", json.dumps(blocks))
        self.assertNotIn("data", json.dumps(blocks[3]))

    def test_follow_up_keeps_both_files(self):
        first = attachment_prompt()
        acp_launch.materialize(first, self.directory)
        second = attachment_prompt()
        acp_launch.materialize(second, self.directory)
        self.assertTrue(os.path.exists(os.path.join(self.directory, "shot-1.png")))
        self.assertTrue(os.path.exists(os.path.join(self.directory, "shot-1-2.png")))
        self.assertIn("shot-1-2.png", second["params"]["prompt"][1]["text"])

    def test_repeat_is_idempotent(self):
        message = attachment_prompt()
        acp_launch.materialize(message, self.directory)
        before = sorted(os.listdir(self.directory))
        acp_launch.materialize(message, self.directory)
        self.assertEqual(sorted(os.listdir(self.directory)), before)

    def test_other_frames_untouched(self):
        message = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        self.assertEqual(acp_launch.materialize(message, self.directory), [])
        self.assertEqual(message["params"], {})

    def test_patched_json_loads(self):
        acp_launch.install(self.directory)
        message = json.loads(json.dumps(attachment_prompt()))
        path = os.path.join(self.directory, "report.pdf")
        self.assertTrue(os.path.exists(path))
        self.assertIn(path, message["params"]["prompt"][1]["text"])


class LauncherTest(unittest.TestCase):
    def test_launcher_runs_the_bridge_with_the_relay_url(self):
        root = tempfile.mkdtemp()
        directory = os.path.join(root, "attachments")
        frame_file = os.path.join(root, "frame.json")
        with open(frame_file, "w", encoding="utf-8") as handle:
            json.dump(attachment_prompt(), handle)
        bridge = os.path.join(root, "fake_bridge.py")
        with open(bridge, "w", encoding="utf-8") as handle:
            handle.write(
                "import json, os, sys\n"
                "msg = json.loads(open(os.environ['FRAME_FILE']).read())\n"
                "print('FILES=' + ','.join(sorted(os.listdir(os.environ['ACP_ATTACHMENTS_DIR']))))\n"
                "print('RELAY=' + sys.argv[1])\n"
                "print('NOTE=' + msg['params']['prompt'][1]['text'][:40])\n"
            )
        env = dict(os.environ, ACP_ATTACHMENTS_DIR=directory, FRAME_FILE=frame_file)
        done = subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "acp_launch.py"),
             bridge, "wss://relay/terminal/runner/abc"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("FILES=notes.txt,report.pdf,shot-1.png", done.stdout)
        self.assertIn("RELAY=wss://relay/terminal/runner/abc", done.stdout)
        self.assertIn("Attached file", done.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
