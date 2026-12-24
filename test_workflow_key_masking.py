"""Checks that no raw Deca key can reach a public workflow log.

Run: python3 test_workflow_key_masking.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKFLOWS = HERE / ".github" / "workflows"
MASK_SCRIPT = HERE / "mask_runner_secrets.py"
SECRET_NAMES = ("deca_api_key", "session_token", "github_pat")
FAKE_KEY = "deca_oc_TEST_KEY_DO_NOT_PRINT_1234567890"
FAKE_SESSION_TOKEN = "test-session-token-DO-NOT-PRINT-1234567890"


class WorkflowKeyMaskingTest(unittest.TestCase):
    def _workflows(self):
        return sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))

    def test_no_workflow_contains_a_literal_deca_key(self):
        files = list(self._workflows()) + [HERE / "action.yml"]
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(
                text,
                r"deca_oc_[A-Za-z0-9_-]{8,}",
                f"literal Deca API key found in {path.name}",
            )

    def test_mask_step_runs_before_any_secret_reference(self):
        for path in self._workflows():
            text = path.read_text(encoding="utf-8")
            if not any(name in text for name in SECRET_NAMES):
                continue
            marker = "\n    steps:\n"
            self.assertIn(marker, text, f"{path.name}: no steps block")
            steps = text.split(marker, 1)[1]
            mask_index = steps.find("mask_runner_secrets.py")
            self.assertNotEqual(
                mask_index,
                -1,
                f"{path.name}: missing mask_runner_secrets.py step",
            )
            for name in SECRET_NAMES:
                first = steps.find(name)
                if first != -1:
                    self.assertLess(
                        mask_index,
                        first,
                        f"{path.name}: mask step must come before first use of {name}",
                    )

    def test_mask_step_references_no_secret_expression(self):
        for path in self._workflows():
            text = path.read_text(encoding="utf-8")
            mask_index = text.find("mask_runner_secrets.py")
            if mask_index == -1:
                continue
            start = text.rfind("- name:", 0, mask_index)
            end = text.find("- name:", mask_index + 1)
            if end == -1:
                end = len(text)
            block = text[start:end]
            self.assertNotIn("${{{", block, f"{path.name}: mask step uses an expression")
            self.assertNotIn("inputs.", block, f"{path.name}: mask step reads inputs")
            for name in SECRET_NAMES:
                self.assertNotIn(name, block, f"{path.name}: mask step names a secret input")

    def test_no_secret_expression_in_run_script_or_command(self):
        # Values may appear in an env/with mapping, but not inside a script or
        # command line where the runner prints the substituted text.
        for path in self._workflows():
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "${{{" not in line:
                    continue
                if not any(name in line for name in SECRET_NAMES):
                    continue
                self.assertRegex(
                    line.strip(),
                    r"^[A-Za-z0-9_]+:\s*\$\{\{.*(deca_api_key|session_token|github_pat).*\}\}$",
                    f"{path.name}:{lineno}: secret expression outside an env/with mapping: {line.strip()}",
                )

    def test_deca_api_key_env_uses_repo_secret_fallback(self):
        for path in self._workflows():
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), 1):
                if re.match(r"^\s+DECA_API_KEY:\s*", line):
                    self.assertIn(
                        "secrets.DECA_API_KEY",
                        line,
                        f"{path.name}:{lineno}: DECA_API_KEY env must use the repo secret fallback",
                    )

    def test_no_debug_path_prints_the_key(self):
        for path in self._workflows():
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(
                text,
                r"(?im)^\s*set\s+-x\b",
                f"{path.name}: set -x can print secrets",
            )
            for lineno, line in enumerate(text.splitlines(), 1):
                if re.search(
                    r"\b(echo|printf|printenv|cat)\b.*(DECA_API_KEY|deca_api_key|session_token)",
                    line,
                ):
                    self.fail(f"{path.name}:{lineno}: debug path may print a key: {line.strip()}")

    def test_mask_script_emits_only_add_mask_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text(
                json.dumps(
                    {
                        "inputs": {
                            "deca_api_key": FAKE_KEY,
                            "session_token": FAKE_SESSION_TOKEN,
                            "state_key": "not-a-secret",
                        }
                    }
                ),
                encoding="utf-8",
            )
            env = dict(os.environ, GITHUB_EVENT_PATH=str(event_path))
            done = subprocess.run(
                [sys.executable, str(MASK_SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stderr, "")
            self.assertEqual(
                done.stdout.splitlines(),
                [f"::add-mask::{FAKE_KEY}", f"::add-mask::{FAKE_SESSION_TOKEN}"],
            )

    def test_simulated_public_log_has_no_raw_key_after_mask(self):
        # Model the runner: apply every add-mask value to later log lines,
        # including the step env block that used to leak the key.
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text(
                json.dumps(
                    {
                        "inputs": {
                            "deca_api_key": FAKE_KEY,
                            "session_token": FAKE_SESSION_TOKEN,
                        }
                    }
                ),
                encoding="utf-8",
            )
            done = subprocess.run(
                [sys.executable, str(MASK_SCRIPT)],
                env=dict(os.environ, GITHUB_EVENT_PATH=str(event_path)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            masks = [
                line[len("::add-mask::"):]
                for line in done.stdout.splitlines()
                if line.startswith("::add-mask::")
            ]
            self.assertEqual(masks, [FAKE_KEY, FAKE_SESSION_TOKEN])
            public_lines = [
                f"  DECA_API_KEY: {FAKE_KEY}",
                f"  ACP_SESSION_TOKEN: {FAKE_SESSION_TOKEN}",
            ]
            rendered = "\n".join(
                self._mask_line(line, masks) for line in public_lines
            )
            self.assertNotIn(FAKE_KEY, rendered)
            self.assertRegex(rendered, r"DECA_API_KEY: \*+")
            self.assertNotIn(FAKE_SESSION_TOKEN, rendered)
            self.assertRegex(rendered, r"ACP_SESSION_TOKEN: \*+")

    @staticmethod
    def _mask_line(line: str, masks: list[str]) -> str:
        for value in masks:
            line = line.replace(value, "***")
        return line

    def test_mask_script_fails_closed_on_bad_event_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            event_path.write_text("{not json", encoding="utf-8")
            done = subprocess.run(
                [sys.executable, str(MASK_SCRIPT)],
                env=dict(os.environ, GITHUB_EVENT_PATH=str(event_path)),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(done.returncode, 0)
            self.assertNotIn("deca_oc_", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
