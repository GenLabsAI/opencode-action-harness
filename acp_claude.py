"""Run the Claude Code harness as the cloud ACP agent for one relay session.

The sealed cloud bridge serves today's cloud turns. This runner serves the
turns that ask for the Claude Code harness: star sends
{"type": "acp_init", "harness": "claude-code", ...} over the relay, and this
process starts @agentclientprotocol/claude-agent-acp (Claude Code) in the
checked-out project and passes ACP frames between the relay and the
harness's stdio.

It fails loudly, and never falls back to another agent, when the harness is
not requested, when no Claude credential is present, or when the harness
cannot start.

Run: python3 acp_claude.py <relay-url>
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time

from websockets.sync.client import connect

HARNESS_PACKAGE = os.environ.get(
    "ACP_CLAUDE_PACKAGE", "@agentclientprotocol/claude-agent-acp@0.117.1"
)
PROJECT_DIR = "/tmp/claude-project"


class Fail(Exception):
    """A condition the turn must report instead of guessing."""


def log(message: str) -> None:
    print(f"acp_claude: {message}", file=sys.stderr, flush=True)


def frame_json(raw):
    """Decode one relay frame: JSON text, or binary with a type byte."""
    if isinstance(raw, (bytes, bytearray)):
        if not raw:
            return None
        if raw[0] in (0x01, 0x02, 0x03):
            return None
        if raw[0] == 0x00:
            raw = raw[1:]
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


class Runner:
    def __init__(self, relay_url: str):
        self.relay_url = relay_url
        token = os.environ.get("ACP_SESSION_TOKEN", "")
        headers = {"Authorization": f"Bearer {token}"} if token else None
        self.ws = connect(relay_url, additional_headers=headers, max_size=32 << 20)
        self.harness = None
        self.running = True

    # -- relay output -----------------------------------------------------

    def send(self, message: dict) -> None:
        try:
            self.ws.send(json.dumps(message))
        except Exception as exc:  # A dead socket ends the turn.
            log(f"relay send failed: {exc}")
            self.running = False

    def send_error(self, text: str) -> None:
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "harness",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"\n\n{text}\n"},
                    },
                },
            }
        )

    # -- project ----------------------------------------------------------

    def prepare_project(self, init: dict) -> str:
        setup = (init.get("setup_script") or "").strip()
        url = (init.get("repo_url") or "").strip()
        token = (init.get("git_token") or "").strip()
        branch = (init.get("repo_branch") or "").strip()
        commit = (init.get("repo_commit") or "").strip()

        if not url:
            os.makedirs(PROJECT_DIR, exist_ok=True)
            if setup:
                self.run_script(setup, PROJECT_DIR, "setup")
            return PROJECT_DIR

        shutil.rmtree(PROJECT_DIR, ignore_errors=True)
        os.makedirs(os.path.dirname(PROJECT_DIR), exist_ok=True)
        clone_url = url
        if token and url.startswith("https://"):
            clone_url = url.replace("https://", f"https://x-access-token:{token}@", 1)
        cmd = ["git", "clone", "--quiet"]
        if branch:
            cmd += ["--branch", branch]
        cmd += [clone_url, PROJECT_DIR]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise Fail(f"Could not clone the repository: {proc.stderr.strip()[:300]}")
        if token:
            subprocess.run(
                ["git", "remote", "set-url", "origin", url],
                cwd=PROJECT_DIR, capture_output=True,
            )
        if commit:
            subprocess.run(
                ["git", "checkout", "--quiet", commit],
                cwd=PROJECT_DIR, capture_output=True, text=True,
            )
        if setup:
            self.run_script(setup, PROJECT_DIR, "setup")
        return PROJECT_DIR

    def run_script(self, script: str, cwd: str, name: str) -> None:
        log(f"running the {name} script")
        proc = subprocess.run(
            ["bash", "-lc", script], cwd=cwd, text=True,
            capture_output=True, timeout=1200,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise Fail(f"The {name} script failed: {tail}")

    # -- harness ----------------------------------------------------------

    def start_harness(self, init: dict, cwd: str) -> None:
        api_key = (init.get("anthropic_api_key") or "").strip() or os.environ.get(
            "ANTHROPIC_API_KEY", ""
        ).strip()
        oauth = (init.get("claude_code_oauth_token") or "").strip() or os.environ.get(
            "CLAUDE_CODE_OAUTH_TOKEN", ""
        ).strip()
        if not api_key and not oauth:
            raise Fail(
                "The Claude Code harness needs a Claude credential on this "
                "cloud machine. Set ANTHROPIC_API_KEY (or a Claude Code "
                "login token) on the machine that starts the cloud turn."
            )

        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/root"),
            "TERM": "xterm-256color",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        if api_key:
            env["ANTHROPIC_API_KEY"] = api_key
        if oauth:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth
        if init.get("anthropic_base_url"):
            env["ANTHROPIC_BASE_URL"] = init["anthropic_base_url"]
        if init.get("anthropic_model"):
            env["ANTHROPIC_MODEL"] = init["anthropic_model"]

        command = os.environ.get("ACP_CLAUDE_CMD", "").strip()
        args = command.split() if command else ["npx", "-y", HARNESS_PACKAGE]
        log(f"starting the Claude Code harness: {' '.join(args)}")
        self.harness = subprocess.Popen(
            args, cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        threading.Thread(target=self.pump_harness, daemon=True).start()
        threading.Thread(target=self.pump_harness_log, daemon=True).start()

    def pump_harness(self) -> None:
        """Forward the harness's JSON-RPC lines to the relay."""
        for line in self.harness.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            self.send(message)
        self.send({"type": "exit", "code": self.harness.returncode or 0})
        self.running = False

    def pump_harness_log(self) -> None:
        for line in self.harness.stderr:
            log(line.rstrip())

    def to_harness(self, message: dict) -> None:
        if not self.harness or not self.harness.stdin:
            return
        try:
            self.harness.stdin.write(json.dumps(message) + "\n")
            self.harness.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            log(f"harness stdin closed: {exc}")
            self.running = False

    # -- turn -------------------------------------------------------------

    def run(self) -> int:
        harness_started = False
        attachments = os.environ.get("ACP_ATTACHMENTS_DIR", "")
        try:
            for raw in self.ws:
                message = frame_json(raw)
                if message is None:
                    continue
                kind = message.get("type")
                if kind in ("acp_init", "acp_resume", "acp_pause"):
                    if kind == "acp_init" and not harness_started:
                        harness_started = True
                        if message.get("harness") != "claude-code":
                            raise Fail(
                                "This cloud worker runs the Claude Code "
                                "harness; the turn did not ask for it "
                                '(acp_init.harness != "claude-code").'
                            )
                        if attachments:
                            os.makedirs(attachments, exist_ok=True)
                        cwd = self.prepare_project(message)
                        resume = (message.get("resume_script") or "").strip()
                        if resume:
                            self.run_script(resume, cwd, "resume")
                        self.start_harness(message, cwd)
                    elif kind == "acp_pause":
                        self.stop_harness()
                    continue
                if "method" in message or "result" in message or "error" in message:
                    self.to_harness(message)
        except Fail as exc:
            log(f"turn failed: {exc}")
            self.send_error(f"Cloud Claude Code turn failed: {exc}")
            self.send({"type": "exit", "code": 2})
            return 2
        except Exception as exc:  # A dead relay ends the turn.
            log(f"relay closed: {exc}")
        finally:
            self.stop_harness()
        return 0

    def stop_harness(self) -> None:
        if not self.harness:
            return
        if self.harness.poll() is None:
            self.harness.terminate()
            try:
                self.harness.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.harness.kill()
        self.harness = None


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: acp_claude.py <relay-url>", file=sys.stderr)
        return 64
    try:
        runner = Runner(sys.argv[1])
    except Exception as exc:
        log(f"could not connect to the relay: {exc}")
        return 1
    code = runner.run()
    log("turn finished")
    return code


if __name__ == "__main__":
    sys.exit(main())
