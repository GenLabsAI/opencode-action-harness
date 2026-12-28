"""Checks that no raw runner input or readable job line reaches public data.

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
SCRIPTS = HERE / ".github" / "scripts"
MASK_SCRIPT = HERE / "mask_runner_secrets.py"
LOAD_SCRIPT = SCRIPTS / "load_inputs.py"
ENTRY_SCRIPT = SCRIPTS / "entry.sh"
EXPR_START = "$" + chr(123) * 2
FAKE_KEY = "deca_oc_TEST_KEY_DO_NOT_PRINT_1234567890"
FAKE_SESSION_TOKEN = "test-session-token-DO-NOT-PRINT-1234567890"
FAKE_PROMPT = "SECRET-PROMPT-LINE-ONE\nSECRET-PROMPT-LINE-TWO-9f2c"


class WorkflowKeyMaskingTest(unittest.TestCase):
    def _workflows(self):
        return sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))

    def _run_mask_script(self, inputs, raw=None):
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            if raw is not None:
                event_path.write_text(raw, encoding="utf-8")
            else:
                event_path.write_text(json.dumps({"inputs": inputs}), encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(MASK_SCRIPT)],
                env=dict(os.environ, GITHUB_EVENT_PATH=str(event_path)),
                capture_output=True,
                text=True,
                timeout=30,
            )

    @staticmethod
    def _unescape_data(value: str) -> str:
        return (
            value.replace("%0D", "\r")
            .replace("%0A", "\n")
            .replace("%25", "%")
        )

    def test_no_public_config_contains_a_literal_deca_key(self):
        files = list(self._workflows()) + [HERE / "action.yml"] + list(SCRIPTS.glob("*"))
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(
                text,
                r"deca_oc_[A-Za-z0-9_-]{8,}",
                f"literal Deca API key found in {path.name}",
            )

    def test_workflows_are_generic_and_single_step(self):
        for path in self._workflows():
            text = path.read_text(encoding="utf-8")
            self.assertIn('name: "Runner"', text, f"{path.name}: workflow name")
            self.assertIn('run-name: "run"', text, f"{path.name}: run name")
            self.assertIn('\n  job:\n    name: "job"', text, f"{path.name}: job name")
            self.assertIn('\n      - name: "step"', text, f"{path.name}: step name")
            self.assertEqual(text.count("\n      - name:"), 1, f"{path.name}: step count")
            self.assertNotIn("\n        uses:", text, f"{path.name}: external action")
            self.assertNotRegex(text, r"(?im)^\s*uses:", f"{path.name}: external action")
            for forbidden in (
                "upload-artifact",
                "download-artifact",
                "actions/cache",
                "GITHUB_STEP_SUMMARY",
                "GITHUB_OUTPUT",
                "add-mask",
                "echo ",
                "printf ",
                "set -x",
                "::error",
                "::warning",
                "::notice",
            ):
                self.assertNotIn(forbidden, text, f"{path.name}: forbidden surface {forbidden}")

    def test_workflows_expose_no_input_values_in_config_or_logs(self):
        input_names = (
            "session_id",
            "relay_url",
            "session_token",
            "state_key",
            "deca_api_key",
            "api_base_url",
            "allowed_hosts",
            "command",
            "github_pat",
            "job_id",
            "chat_session_id",
            "task",
            "model",
        )
        for path in self._workflows():
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("github.event.inputs", text, path.name)
            self.assertNotRegex(text, r"(?m)^\s+(?!job:|job$)[A-Za-z_]+:\s*" + re.escape(EXPR_START) + r"\s*inputs\.", path.name)
            for name in input_names:
                self.assertNotRegex(
                    text,
                    re.escape(EXPR_START) + r"\s*(?:github\.event\.)?inputs\." + name,
                    f"{path.name}: input expression {name}",
                )
            env_keys = re.findall(r"(?m)^\s{10}([A-Za-z0-9_]+):\s*", text)
            self.assertTrue(set(env_keys) <= {"A", "B", "C", "D", "E"}, f"{path.name}: env keys {env_keys}")
            self.assertNotIn("inputs", re.search(r"concurrency:.*?(?=\n\s+timeout|\n\s+permissions)", text, re.S).group(0))
            self.assertNotRegex(text, r"(?m)^\s{10}(?:DECA_API_KEY|ACP_SESSION_TOKEN|GH_TOKEN|DECA_AGENT_TASK):")

    def test_mask_step_comes_first_in_entry_and_entry_is_quiet(self):
        text = ENTRY_SCRIPT.read_text(encoding="utf-8")
        mask_index = text.find("mask_runner_secrets.py")
        load_index = text.find("load_inputs.py")
        self.assertNotEqual(mask_index, -1)
        self.assertNotEqual(load_index, -1)
        self.assertLess(mask_index, load_index)
        self.assertLess(load_index, text.find("sandbox_run.sh"))
        self.assertLess(load_index, text.find("run_containerized.sh"))
        self.assertNotIn("set -x", text)
        self.assertNotRegex(text, r"(?m)^\s*echo\s", "entry must not echo")
        self.assertNotRegex(text, r"(?m)^\s*printf\s", "entry must not print to stdout")
        self.assertNotIn("GITHUB_STEP_SUMMARY", text)
        self.assertNotIn("GITHUB_OUTPUT", text)
        self.assertNotIn("GITHUB_ENV", text)
        self.assertIn("log_shroud.py", text)
        self.assertIn("sandbox_run.sh", text)
        self.assertIn("API_KEY_FALLBACK", text)
        self.assertIn("export DECA_API_KEY=\"$API_KEY_FALLBACK\"", text)

    def test_releases_are_drafts_and_scripts_emit_no_readable_status(self):
        entry = ENTRY_SCRIPT.read_text(encoding="utf-8")
        run_container = (HERE / "run_containerized.sh").read_text(encoding="utf-8")
        sandbox = (HERE / "sandbox_run.sh").read_text(encoding="utf-8")
        shroud = (HERE / "log_shroud.py").read_text(encoding="utf-8")
        for name, text in (("entry", entry), ("run_containerized", run_container)):
            creates = text.count("gh release create")
            drafts = text.count("--draft")
            self.assertGreaterEqual(creates, 1, name)
            self.assertGreaterEqual(drafts, creates, f"{name}: public release create")
        self.assertNotRegex(sandbox, r"(?m)^\s*echo\b", "sandbox must not echo status lines")
        self.assertNotIn("deca-sandbox:", sandbox)
        self.assertNotIn("deca-log:", shroud)
        self.assertNotRegex(shroud, r"_safe_print\(\s*\"[^\"]*[A-Za-z]{2,}", "readable shroud line")

    def test_sandbox_env_keeps_host_secrets_out(self):
        sandbox = (HERE / "sandbox_run.sh").read_text(encoding="utf-8")
        keys_block = re.search(r"keys = \[(.*?)\]", sandbox, re.S)
        self.assertIsNotNone(keys_block)
        keys = re.findall(r'"([A-Z0-9_]+)"', keys_block.group(1))
        self.assertNotIn("GH_TOKEN", keys)
        self.assertNotIn("GITHUB_TOKEN", keys)
        self.assertNotIn("DECA_AGENT_STATE_PASSWORD", keys)
        self.assertIn("DECA_API_KEY", keys)
        self.assertIn("ACP_SESSION_TOKEN", keys)

        builder = re.search(
            r"python3 - \"\$AGENT_HOME\".*?<<'PY'\n(.*?)\nPY",
            sandbox,
            re.S,
        )
        self.assertIsNotNone(builder)
        fake_env = dict(os.environ)
        fake_env.update(
            {
                "GH_TOKEN": "fake-workflow-token",
                "GITHUB_TOKEN": "fake-workflow-token",
                "DECA_AGENT_STATE_PASSWORD": "fake-state-password",
                "DECA_API_KEY": "fake-deca-key",
                "ACP_SESSION_TOKEN": "fake-relay-token",
                "SANDBOX_MODE": "acp",
            }
        )
        fake_env.pop("SANDBOX_GITHUB_TOKEN", None)
        done = subprocess.run(
            [
                sys.executable,
                "-",
                "/home/decaagent",
                "/usr/bin/python3",
                "https://api.genlabs.dev",
                "sid",
                "wss://relay.invalid",
                "crush",
            ],
            input=builder.group(1),
            env=fake_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        emitted = {
            line.split("=", 1)[0]: line.split("=", 1)[1]
            for line in done.stdout.splitlines()
            if "=" in line
        }
        self.assertNotIn("GH_TOKEN", emitted)
        self.assertNotIn("GITHUB_TOKEN", emitted)
        self.assertNotIn("DECA_AGENT_STATE_PASSWORD", emitted)
        self.assertEqual(emitted.get("DECA_API_KEY"), "fake-deca-key")
        self.assertEqual(emitted.get("ACP_SESSION_TOKEN"), "fake-relay-token")

    def test_mask_script_masks_every_input_including_prompt(self):
        inputs = {
            "deca_api_key": FAKE_KEY,
            "session_token": FAKE_SESSION_TOKEN,
            "task": FAKE_PROMPT,
            "session_id": "sid-secret-123",
            "relay_url": "wss://relay.invalid/secret-path",
            "state_key": "chat-secret-456",
        }
        done = self._run_mask_script(inputs)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, "")
        lines = done.stdout.splitlines()
        self.assertTrue(lines)
        self.assertTrue(all(line.startswith("::add-mask::") for line in lines))
        masked = [self._unescape_data(line[len("::add-mask::"):]) for line in lines]
        self.assertEqual(masked, list(inputs.values()))
        self.assertIn("%0A", done.stdout)
        self.assertNotIn(FAKE_PROMPT, done.stdout)

        # Model the runner: apply the mask commands to later public log lines.
        public_lines = [
            f"  DECA_API_KEY: {FAKE_KEY}",
            f"  task: {FAKE_PROMPT}",
            f"  session_id: sid-secret-123",
            f"  relay_url: wss://relay.invalid/secret-path",
        ]
        rendered = "\n".join(public_lines)
        for value in masked:
            rendered = rendered.replace(value, "***")
        for value in inputs.values():
            self.assertNotIn(value, rendered)
        self.assertIn("DECA_API_KEY: ***", rendered)

    def test_mask_script_fails_closed_with_no_output(self):
        for raw, env_extra in (("{not json", {}), (None, {"GITHUB_EVENT_PATH": ""})):
            with tempfile.TemporaryDirectory() as tmp:
                event_path = Path(tmp) / "event.json"
                if raw is not None:
                    event_path.write_text(raw, encoding="utf-8")
                env = dict(os.environ, GITHUB_EVENT_PATH=str(event_path))
                env.update(env_extra)
                done = subprocess.run(
                    [sys.executable, str(MASK_SCRIPT)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(done.stdout, "")
                self.assertEqual(done.stderr, "")

    def test_load_inputs_is_private_and_stdout_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            event_path = Path(tmp) / "event.json"
            out_path = Path(tmp) / "env"
            event_path.write_text(
                json.dumps(
                    {
                        "inputs": {
                            "session_id": "sid-1",
                            "relay_url": "wss://relay.invalid/x",
                            "session_token": FAKE_SESSION_TOKEN,
                            "deca_api_key": FAKE_KEY,
                            "task": FAKE_PROMPT,
                            "command": "sh",
                            "github_pat": "enc-pat",
                        }
                    }
                ),
                encoding="utf-8",
            )
            env = dict(
                os.environ,
                GITHUB_EVENT_PATH=str(event_path),
                GITHUB_WORKFLOW_REF="GenLabsAI/opencode-action-harness/.github/workflows/terminal-session.yml@refs/heads/main",
            )
            done = subprocess.run(
                [sys.executable, str(LOAD_SCRIPT), str(out_path)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout, "")
            self.assertEqual(done.stderr, "")
            self.assertEqual(os.stat(out_path).st_mode & 0o777, 0o600)
            text = out_path.read_text(encoding="utf-8")
            for expected in (
                "export DECA_SESSION_ID=sid-1",
                f"export DECA_API_KEY={FAKE_KEY}",
                f"export ACP_SESSION_TOKEN={FAKE_SESSION_TOKEN}",
                "export COMMAND=sh",
                "export DECA_API_BASE_URL=https://api.genlabs.dev",
            ):
                self.assertIn(expected, text)
            check = subprocess.run(
                [
                    "bash",
                    "-c",
                    '. "$1"; printf "%s" "$DECA_AGENT_TASK"',
                    "_",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(check.returncode, 0, check.stderr)
            self.assertEqual(check.stdout, FAKE_PROMPT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
