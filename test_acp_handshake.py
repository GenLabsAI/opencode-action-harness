"""The ACP handshake must not wait for the environment to be prepared.

Star's `initialize` deadline is short and starts as soon as the runner
connects, so a bridge that runs `.agents/setup` (or restores a snapshot)
before answering `initialize` makes a cold cloud session look like a
runner that never became ready. The handshake is answered first; the
setup work runs beside it, and only `session/prompt` waits for it.

Run against an unsealed payload:

    HARNESS_DIR=/path/to/harness python3 test_acp_handshake.py

The payload is sealed in the repository, so CI unseals it first (see
.github/workflows/acp-handshake.yml).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest

import websockets

# How long the fake .agents/setup script sleeps. Comfortably longer than
# the handshake budget below, so a bridge that gates the handshake on
# setup cannot pass by accident.
SETUP_SLEEP_S = 8
# The handshake must answer well before setup finishes. Real runners
# answer `initialize` in well under a second once they are connected.
HANDSHAKE_BUDGET_S = 3.0

SETUP_SCRIPT = "\n".join([
    "#!/bin/sh",
    "set -eu",
    'echo "setup started"',
    f"sleep {SETUP_SLEEP_S}",
    'echo "setup finished"',
    "",
])

# The production shape: a real clone of a repository, authenticated with a
# real GitHub token. This is the work a credentialed cloud session does
# before its first turn, and it is what used to delay `initialize`.
REAL_SETUP_SCRIPT = "\n".join([
    "#!/bin/sh",
    "set -eu",
    'repo_dir="${ACP_WORKSPACE}/star"',
    'if [ ! -d "$repo_dir/.git" ]; then',
    '  mkdir -p "$(dirname "$repo_dir")"',
    '  git clone --quiet https://github.com/GenLabsAI/star "$repo_dir"',
    "fi",
    'echo "setup: ready at $repo_dir"',
    "",
])

# A credential in the init frame is what makes the setup real work: it is
# what the clone and the push authenticate with.
DUMMY_TOKEN = "ghp_dummyhandshaketoken000000000000000000"


def harness_dir() -> str:
    directory = os.environ.get("HARNESS_DIR", "")
    if not directory or not os.path.isfile(os.path.join(directory, "acp_bridge.py")):
        raise unittest.SkipTest("set HARNESS_DIR to an unsealed payload directory")
    return directory


class Relay:
    """A two-sided relay: runner and browser frames cross over."""

    def __init__(self):
        self.runner = None
        self.browser = None
        self.ready = asyncio.Event()
        self.server = None
        self.port = 0

    async def start(self):
        self.server = await websockets.serve(self.handle, "127.0.0.1", 0, max_size=8 << 20)
        self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, ws):
        path = getattr(getattr(ws, "request", None), "path", "") or ""
        if "/runner/" in path:
            self.runner = ws
            other = lambda: self.browser  # noqa: E731
        else:
            self.browser = ws
            other = lambda: self.runner  # noqa: E731
        self.ready.set()
        try:
            async for message in ws:
                peer = other()
                if peer is not None:
                    await peer.send(message)
        except Exception:
            pass

    async def stop(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


class HandshakeTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.workspace = os.path.join(self.root, "workspace")
        self.state = os.path.join(self.root, "state")
        os.makedirs(self.workspace, exist_ok=True)
        os.makedirs(self.state, exist_ok=True)

    def run_handshake(self, git_token: str, setup_script: str = SETUP_SCRIPT):
        """Return (initialize_s, session_new_s, setup_seconds, setup_seen)."""
        return asyncio.run(self._run_handshake(git_token, setup_script))

    async def _run_handshake(self, git_token: str, setup_script: str):
        relay = Relay()
        await relay.start()
        env = dict(os.environ)
        env.update({
            "ACP_WORKSPACE": self.workspace,
            "ACP_STATE_DIR": self.state,
            "ACP_IDLE_S": "3",
            "ACP_IDLE_KEEPALIVE_S": "1",
            "PYTHONUNBUFFERED": "1",
        })
        bridge = await asyncio.create_subprocess_exec(
            sys.executable, os.path.join(harness_dir(), "acp_bridge.py"),
            f"ws://127.0.0.1:{relay.port}/terminal/runner/handshake",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        try:
            star = await websockets.connect(
                f"ws://127.0.0.1:{relay.port}/terminal/browser/handshake", max_size=8 << 20)
            try:
                await asyncio.wait_for(relay.ready.wait(), 20)
                frames = []

                async def read(timeout):
                    while True:
                        raw = await asyncio.wait_for(star.recv(), timeout)
                        data = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
                        while data and ord(data[0]) <= 0x03:
                            data = data[1:]
                        if not data:
                            continue  # a bare ping byte, not a frame
                        try:
                            message = json.loads(data)
                        except ValueError:
                            continue
                        frames.append(message)
                        return message

                while True:
                    message = await read(20)
                    if message.get("type") == "acp_ready":
                        break

                started = time.monotonic()
                await star.send(json.dumps({
                    "type": "acp_init",
                    "model": "m",
                    "base_url": "http://127.0.0.1:1/v1",
                    "api_key": "k",
                    "git_token": git_token,
                    "resume_key": "handshake",
                    "setup_script": setup_script,
                    "setup_hash": "h",
                    "resume_script": "",
                }))
                await star.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                            "params": {"protocolVersion": 1}}))
                await star.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/new",
                                            "params": {"cwd": "/tmp", "mcpServers": []}}))

                initialize_s = None
                session_new_s = None
                setup_s = None
                setup_seen = False
                while True:
                    message = await read(SETUP_SLEEP_S + 25)
                    now = time.monotonic() - started
                    if message.get("id") == 1 and message.get("method") is None:
                        initialize_s = initialize_s if initialize_s is not None else now
                    if message.get("id") == 2 and message.get("method") is None:
                        session_new_s = session_new_s if session_new_s is not None else now
                    if "[orb] setup" in json.dumps(message):
                        setup_seen = True
                        setup_s = setup_s if setup_s is not None else now
                    if initialize_s is not None and session_new_s is not None and setup_seen:
                        break
                return initialize_s, session_new_s, setup_s, setup_seen
            finally:
                await star.close()
        finally:
            try:
                await asyncio.wait_for(bridge.wait(), 30)
            except asyncio.TimeoutError:
                bridge.kill()
                await bridge.wait()
            await relay.stop()

    def check(self, git_token: str, label: str, setup_script: str = SETUP_SCRIPT,
              minimum_setup_s: float = HANDSHAKE_BUDGET_S):
        initialize_s, session_new_s, setup_s, setup_seen = self.run_handshake(
            git_token, setup_script)
        self.assertIsNotNone(initialize_s, label + ": initialize was never answered")
        self.assertLess(
            initialize_s, HANDSHAKE_BUDGET_S,
            f"{label}: initialize answered only after {initialize_s:.1f}s, "
            f"which is the setup window; the handshake must not wait for it",
        )
        self.assertLess(
            session_new_s or 99, HANDSHAKE_BUDGET_S,
            f"{label}: session/new answered after {session_new_s}s; "
            "the handshake must not wait for setup",
        )
        self.assertTrue(setup_seen, label + ": setup never ran")
        self.assertGreater(
            setup_s or 0, minimum_setup_s,
            f"{label}: setup finished in {setup_s}s, so the test proves nothing",
        )

    def test_handshake_is_answered_before_setup_without_a_credential(self):
        self.check("", "no credential")

    def test_handshake_is_answered_before_setup_with_a_credential(self):
        self.check(DUMMY_TOKEN, "with credential")

    def test_handshake_is_answered_before_a_real_authenticated_clone(self):
        """The production shape: real clone, real credential.

        PROBE_GIT_TOKEN is the workflow's own GitHub token (set by
        .github/workflows/acp-handshake.yml), so the clone is the same
        authenticated work a cloud session does before its first turn.
        """
        token = os.environ.get("PROBE_GIT_TOKEN", "")
        if not token:
            raise unittest.SkipTest("set PROBE_GIT_TOKEN to run the real-clone case")
        self.check(token, "real clone", REAL_SETUP_SCRIPT, minimum_setup_s=1.0)



if __name__ == "__main__":
    unittest.main(verbosity=2)
