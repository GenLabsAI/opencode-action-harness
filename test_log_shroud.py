"""Tests for log_shroud.py: command output never reaches the public stdout.

Run: python3 test_log_shroud.py
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SHROUD = os.path.join(HERE, "log_shroud.py")
SECRET = "TOPSECRET-COMMAND-OUTPUT-9f2c"


class _Recorder(http.server.BaseHTTPRequestHandler):
    records: list = []
    status = 200

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        payload = None
        try:
            payload = json.loads(body.decode("utf-8"))
            plain = base64.b64decode(payload.get("chunk") or "")
        except Exception:
            plain = b""
        type(self).records.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization", ""),
                "seq": payload.get("seq") if isinstance(payload, dict) else None,
                "plain": plain,
            }
        )
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, *_args):
        pass


class ShroudTest(unittest.TestCase):
    def setUp(self):
        _Recorder.records = []
        _Recorder.status = 200
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _run(self, command, status=200):
        _Recorder.status = status
        env = dict(
            os.environ,
            DECA_SESSION_ID="session-abc",
            DECA_API_BASE_URL=self.base,
            DECA_API_KEY="deca_oc_testkey",
        )
        return subprocess.run(
            [sys.executable, SHROUD, "--", *command],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _assert_no_plaintext(self, done):
        combined = done.stdout + "\n" + done.stderr
        self.assertNotIn(SECRET, combined)
        self.assertNotIn("RuntimeError", combined)
        self.assertNotIn("Traceback", combined)
        for line in done.stdout.splitlines():
            if not line:
                continue
            self.assertRegex(
                line,
                r"^deca-log-v1\.[A-Za-z0-9+/=]+\.[A-Za-z0-9+/=]+$",
                f"unexpected public log line: {line!r}",
            )

    def _uploaded_text(self):
        return b"".join(record["plain"] for record in _Recorder.records)

    def test_stdout_and_stderr_are_hidden_and_uploaded(self):
        done = self._run(
            [
                sys.executable,
                "-c",
                "import sys; print('" + SECRET + " stdout'); "
                "print('" + SECRET + " stderr', file=sys.stderr); sys.exit(7)",
            ]
        )
        self.assertEqual(done.returncode, 7, done.stderr)
        self._assert_no_plaintext(done)
        self.assertTrue(_Recorder.records, "shroud did not upload any chunk")
        for record in _Recorder.records:
            self.assertEqual(
                record["path"],
                "/deca/v1/terminal/session/session-abc/runner-log",
            )
            self.assertEqual(record["auth"], "Bearer deca_oc_testkey")
        uploaded = self._uploaded_text().decode("utf-8", "replace")
        self.assertIn(SECRET + " stdout", uploaded)
        self.assertIn(SECRET + " stderr", uploaded)

    def test_crash_traceback_is_hidden(self):
        done = self._run(
            [
                sys.executable,
                "-c",
                "raise RuntimeError('" + SECRET + " crash stack')",
            ]
        )
        self.assertNotEqual(done.returncode, 0)
        self._assert_no_plaintext(done)
        uploaded = self._uploaded_text().decode("utf-8", "replace")
        self.assertIn(SECRET + " crash stack", uploaded)
        self.assertIn("RuntimeError", uploaded)

    def test_upload_failure_never_leaks_to_public_log(self):
        done = self._run(
            [sys.executable, "-c", "print('" + SECRET + "'); raise SystemExit(3)"],
            status=500,
        )
        self.assertEqual(done.returncode, 3)
        self._assert_no_plaintext(done)

    def test_missing_upload_config_still_hides_output(self):
        env = dict(
            os.environ,
            DECA_SESSION_ID="",
            DECA_API_BASE_URL=self.base,
            DECA_API_KEY="",
        )
        done = subprocess.run(
            [sys.executable, SHROUD, "--", sys.executable, "-c", "print('" + SECRET + "')"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0)
        self._assert_no_plaintext(done)
        self.assertEqual(_Recorder.records, [])

    def test_no_child_command_prints_only_opaque_line(self):
        done = subprocess.run(
            [sys.executable, SHROUD],
            env=dict(os.environ, DECA_SESSION_ID="", DECA_API_KEY=""),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 64)
        self._assert_no_plaintext(done)
        self.assertEqual(len(done.stdout.splitlines()), 1)

    def test_sealed_stdout_is_ciphertext_not_base64_of_plaintext(self):
        done = self._run(
            [sys.executable, "-c", "print('" + SECRET + "')"]
        )
        self.assertEqual(done.returncode, 0)
        lines = [line for line in done.stdout.splitlines() if line.startswith("deca-log-v1.")]
        self.assertTrue(lines)
        for line in lines:
            _prefix, nonce, ciphertext = line.split(".", 2)
            raw_nonce = base64.b64decode(nonce)
            raw_cipher = base64.b64decode(ciphertext)
            self.assertEqual(len(raw_nonce), 12)
            self.assertRegex(ciphertext, r"^[A-Za-z0-9+/=]+$")
            self.assertNotIn(SECRET.encode(), raw_cipher)
            self.assertNotIn(SECRET.encode(), base64.b64decode(ciphertext, validate=False))
        # The uploaded copy is the plaintext the owner reads through Deca.
        self.assertIn(SECRET, self._uploaded_text().decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
