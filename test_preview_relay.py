"""Real-socket proof for the shipped runner's preview publisher.

The runner ships inside ``sealed/payload.tar.seal``, so this test unseals
it (``SEAL_KEY`` in the environment, or ``HARNESS_DIR`` pointing at an
already unsealed tree) and drives the real ``terminal_runner`` against a
real websocket edge and a real loopback HTTP server. Nothing here is
mocked: the PTY is real, the runner socket is real, and the dev server
is a real ``ThreadingHTTPServer``.

    SEAL_KEY=... python -m pytest test_preview_relay.py -q

What it proves, in order:

1. the runner attaches with ``Authorization: Bearer <token>`` and
   ``?preview=1``;
2. PTY bytes keep flowing as ``0x00`` frames on that same socket;
3. it publishes the listening dev port through the control API;
4. ``0x04`` requests are proxied to ``127.0.0.1:<port>`` with the
   viewer's ``Authorization``/``Host``/``Content-Length`` stripped;
5. unpublishing, a foreign path, a foreign method and a CRLF header are
   each refused with the documented ``err`` code;
6. ``cancel`` stops the upstream work and sends nothing more;
7. a dead listener is revoked;
8. a ``1011`` close reconnects with backoff, a ``1008`` close stops.
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

websockets = pytest.importorskip("websockets")
from websockets.asyncio.server import serve  # noqa: E402

MSG_HTTP = 0x04


# ── Unsealing ────────────────────────────────────────────────────────


def _harness_dir(tmp_path) -> str:
    explicit = os.environ.get("HARNESS_DIR", "").strip()
    if explicit:
        return explicit
    key = os.environ.get("SEAL_KEY", "").strip()
    if not key:
        pytest.skip("needs HARNESS_DIR or SEAL_KEY to reach the sealed runner")
    repo = os.path.dirname(os.path.abspath(__file__))
    out = tmp_path / "harness"
    subprocess.run(
        [
            sys.executable,
            os.path.join(repo, "seal", "seal.py"),
            "unseal",
            "--in",
            os.path.join(repo, "sealed", "payload.tar.seal"),
            "--out",
            str(out),
        ],
        check=True,
        capture_output=True,
        env={**os.environ, "SEAL_KEY": key},
    )
    return str(out)


@pytest.fixture(scope="module")
def runner(tmp_path_factory):
    path = _harness_dir(tmp_path_factory.mktemp("harness"))
    if path not in sys.path:
        sys.path.insert(0, path)
    import terminal_runner

    return terminal_runner


# ── The machine's dev server ────────────────────────────────────────


class _DevServer(BaseHTTPRequestHandler):
    """Echoes what actually reached the listener."""

    def _reply(self):
        if self.path.startswith("/slow"):
            time.sleep(2.0)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        payload = json.dumps(
            {
                "method": self.command,
                "path": self.path,
                "headers": {name.lower(): value for name, value in self.headers.items()},
                "body": body,
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _reply
    do_POST = _reply

    def log_message(self, *_args):
        pass


# ── The edge's control API ──────────────────────────────────────────


class _Control:
    def __init__(self):
        self.published = []
        self.revoked = []
        self.lock = threading.Lock()
        self.server = None


class _ControlHandler(BaseHTTPRequestHandler):
    control: _Control

    def _json(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        with self.control.lock:
            self.control.published.append(
                (body.get("port"), self.headers.get("Authorization"), body)
            )
        self._json(
            200,
            {
                "preview": {
                    "id": f"pv-{body.get('port')}",
                    "port": body.get("port"),
                    "url": f"https://edge.example/p/tok-{body.get('port')}/",
                }
            },
        )

    def do_DELETE(self):
        preview_id = self.path.rsplit("/", 1)[-1]
        with self.control.lock:
            self.control.revoked.append(preview_id)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_args):
        pass


# ── The stack ───────────────────────────────────────────────────────


class Stack:
    def __init__(self, runner):
        self.runner = runner
        self.control = _Control()
        self.edge = {"connections": 0, "frames": [], "headers": {}, "path": "", "ws": None}
        self.sequence = 0

    async def start(self, session_id="preview-session", token="session-token"):
        dev = ThreadingHTTPServer(("127.0.0.1", 0), _DevServer)
        self.dev = dev
        self.dev_port = dev.server_address[1]
        threading.Thread(target=dev.serve_forever, daemon=True).start()

        handler = type("BoundControl", (_ControlHandler,), {"control": self.control})
        control = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.control.server = control
        self.control_port = control.server_address[1]
        threading.Thread(target=control.serve_forever, daemon=True).start()

        self.connected = asyncio.Event()

        async def edge_handler(ws):
            self.edge["connections"] += 1
            self.edge["ws"] = ws
            self.edge["headers"] = dict(ws.request.headers)
            self.edge["path"] = ws.request.path
            self.connected.set()
            try:
                async for message in ws:
                    if isinstance(message, bytes):
                        self.edge["frames"].append(message)
            except Exception:
                pass

        self.server = await serve(edge_handler, "127.0.0.1", 0).__aenter__()
        self.edge_port = self.server.sockets[0].getsockname()[1]
        self.session_id = session_id
        self.token = token
        self.url = (
            f"ws://127.0.0.1:{self.edge_port}/terminal/runner/{session_id}?keep=1"
        )

    def start_runner(self, command="printf 'hello-from-pty\\n'; sleep 60"):
        return asyncio.create_task(
            self.runner.run_bridge(
                self.url,
                command,
                self.token,
                api_base_url=f"http://127.0.0.1:{self.control_port}",
                deca_api_key="deca-key",
                session_id=self.session_id,
            )
        )

    async def stop(self):
        try:
            await self.server.__aexit__(None, None, None)
        except Exception:
            pass
        for server in (getattr(self, "dev", None), self.control.server):
            if server is not None:
                server.shutdown()
                server.server_close()

    # ── Frames ──────────────────────────────────────────────────────

    def preview_frames(self, request_id=None):
        decoded = []
        for raw in list(self.edge["frames"]):
            if raw[:1] != bytes([MSG_HTTP]):
                continue
            header, body = self.runner.decode_preview_frame(raw)
            if request_id is None or header.get("id") == request_id:
                decoded.append((header, body))
        return decoded

    async def wait_for(self, predicate, timeout=20.0, label="condition"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = predicate()
            if found:
                return found
            await asyncio.sleep(0.05)
        raise AssertionError(f"timed out waiting for {label}")

    async def request(self, method, path, *, preview, port, headers=None, body=b""):
        self.sequence += 1
        request_id = f"{self.sequence:016x}"
        await self.edge["ws"].send(
            self.runner.encode_preview_frame(
                {
                    "v": 1,
                    "t": "req",
                    "id": request_id,
                    "method": method,
                    "path": path,
                    "port": port,
                    "preview": preview,
                    "headers": headers or {},
                }
            )
        )
        for start in range(0, len(body), 1024):
            await self.edge["ws"].send(
                self.runner.encode_preview_frame(
                    {"v": 1, "t": "req_body", "id": request_id},
                    body[start : start + 1024],
                )
            )
        await self.edge["ws"].send(
            self.runner.encode_preview_frame({"v": 1, "t": "req_end", "id": request_id})
        )
        return request_id

    async def await_frame(self, request_id, kind, timeout=20.0):
        def hit():
            for header, body in self.preview_frames(request_id):
                if header.get("t") == kind:
                    return (header, body)
            return None

        return await self.wait_for(hit, timeout=timeout, label=f"{kind} for {request_id}")

    async def await_body(self, request_id, timeout=20.0):
        def done():
            bodies = [
                body
                for header, body in self.preview_frames(request_id)
                if header.get("t") == "res_body"
            ]
            ended = any(
                header.get("t") == "res_end"
                for header, _body in self.preview_frames(request_id)
            )
            return b"".join(bodies) if ended else None

        return await self.wait_for(done, timeout=timeout, label="response body")


# ── Tests ───────────────────────────────────────────────────────────


def _run(runner, coroutine_factory):
    async def main():
        stack = Stack(runner)
        await stack.start()
        try:
            return await coroutine_factory(stack)
        finally:
            await stack.stop()

    return asyncio.run(main())


def test_preview_frames_cross_a_real_socket(runner):
    async def scenario(stack):
        task = stack.start_runner()
        try:
            await asyncio.wait_for(stack.connected.wait(), timeout=10)

            # 1. The attach carries the token and asks for previews.
            assert stack.edge["headers"].get("authorization") == "Bearer session-token"
            assert "preview=1" in stack.edge["path"]
            assert "keep=1" in stack.edge["path"]

            # 2. PTY bytes still travel as 0x00 frames on that socket.
            await stack.wait_for(
                lambda: any(
                    raw[:1] == b"\x00" and b"hello-from-pty" in raw
                    for raw in stack.edge["frames"]
                ),
                label="PTY output",
            )

            # 3. The listening dev port was published, with the key.
            published = await stack.wait_for(
                lambda: [
                    entry for entry in stack.control.published if entry[0] == stack.dev_port
                ],
                label="publish of the dev port",
            )
            _port, authorization, body_payload = published[0]
            assert authorization == "Bearer deca-key"
            assert body_payload["relay_session_id"] == stack.session_id
            assert body_payload["chat_session_id"] == stack.session_id

            preview_id = f"pv-{stack.dev_port}"

            # 4. A real GET crosses the relay intact.
            request_id = await stack.request(
                "GET",
                "/hello?x=1",
                preview=preview_id,
                port=stack.dev_port,
                headers={
                    "Authorization": "Bearer viewer-secret",
                    "Host": "preview.example",
                    "Content-Length": "999",
                    "Accept": "*/*",
                },
            )
            head, _ = await stack.await_frame(request_id, "res")
            assert head["status"] == 200
            body = await stack.await_body(request_id)
            echo = json.loads(body)
            assert echo["path"] == "/hello?x=1"
            assert echo["headers"].get("authorization") is None
            assert echo["headers"].get("host") == f"127.0.0.1:{stack.dev_port}"
            assert echo["method"] == "GET"

            # A body crosses too, with a fresh Content-Length.
            posted = await stack.request(
                "POST",
                "/items",
                preview=preview_id,
                port=stack.dev_port,
                headers={"Content-Type": "text/plain"},
                body=b"hello body",
            )
            head, _ = await stack.await_frame(posted, "res")
            assert head["status"] == 200
            echo = json.loads(await stack.await_body(posted))
            assert echo["body"] == "hello body"
            assert echo["headers"]["content-length"] == str(len(b"hello body"))

            # 5. Everything else is refused, with the documented codes.
            cases = [
                (
                    "GET",
                    "/",
                    "pv-not-published",
                    stack.dev_port,
                    {},
                    "port_not_published",
                ),
                ("GET", "http://evil.example/", preview_id, stack.dev_port, {}, "bad_path"),
                ("GET", "//evil.example/", preview_id, stack.dev_port, {}, "bad_path"),
                ("TRACE", "/", preview_id, stack.dev_port, {}, "method_not_allowed"),
                (
                    "GET",
                    "/",
                    preview_id,
                    stack.dev_port,
                    {"X-Injected": "a\r\nX-Evil: 1"},
                    "bad_header",
                ),
            ]
            for method, path, preview, port, headers, code in cases:
                refused = await stack.request(
                    method, path, preview=preview, port=port, headers=headers
                )
                head, _ = await stack.await_frame(refused, "err")
                assert head["code"] == code, (method, path, head)

            # 6. cancel stops the work and sends nothing further.
            cancelled = await stack.request(
                "GET", "/slow", preview=preview_id, port=stack.dev_port
            )
            await asyncio.sleep(0.3)
            await stack.edge["ws"].send(
                stack.runner.encode_preview_frame(
                    {"v": 1, "t": "cancel", "id": cancelled}
                )
            )
            await asyncio.sleep(2.5)
            assert stack.preview_frames(cancelled) == []

            # 7. A dead listener is revoked.
            stack.dev.shutdown()
            stack.dev.server_close()
            await stack.wait_for(
                lambda: preview_id in stack.control.revoked,
                label="revocation of the dead listener",
            )

            # 8. 1008 stops the runner instead of reconnecting.
            await stack.edge["ws"].close(1008, "auth_failed")
            await asyncio.wait_for(task, timeout=20)
            assert stack.edge["connections"] == 1
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

    _run(runner, scenario)


def test_reconnect_republishes_and_1008_stops(runner):
    async def scenario(stack):
        task = stack.start_runner("sleep 60")
        try:
            await asyncio.wait_for(stack.connected.wait(), timeout=10)
            first = stack.edge["ws"]
            await stack.wait_for(
                lambda: any(entry[0] == stack.dev_port for entry in stack.control.published),
                label="first publish",
            )

            # A transient close reconnects (1 s +- 20 % jitter).
            await first.close(1011, "relay restarted")
            await stack.wait_for(
                lambda: stack.edge["connections"] >= 2, label="reconnect", timeout=15
            )
            assert stack.edge["headers"].get("authorization") == "Bearer session-token"
            assert "preview=1" in stack.edge["path"]
            await stack.wait_for(
                lambda: len(
                    [e for e in stack.control.published if e[0] == stack.dev_port]
                )
                >= 2,
                label="re-publish after reconnect",
                timeout=20,
            )

            # 1008 means the edge no longer knows the session: stop.
            await stack.edge["ws"].close(1008, "Session not found")
            await asyncio.wait_for(task, timeout=20)
            connections = stack.edge["connections"]
            await asyncio.sleep(1.5)
            assert stack.edge["connections"] == connections
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

    _run(runner, scenario)
