"""Tests for the relay reconnect wrapper.

Run: python3 test_relay_reconnect.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import relay_reconnect  # noqa: E402


class FakeAsyncWS:
    def __init__(self, incoming=None):
        self.incoming = list(incoming or [])
        self.sent = []
        self.closed = False
        self.close_code = None

    async def recv(self):
        if self.close_code is not None:
            raise ConnectionError("closed")
        if self.incoming:
            return self.incoming.pop(0)
        raise ConnectionError("socket dropped")

    async def send(self, message):
        if self.close_code is not None:
            raise ConnectionError("closed")
        self.sent.append(message)

    async def close(self, code=1000, reason=""):
        self.closed = True
        if self.close_code is None:
            self.close_code = code

    async def ping(self, *args, **kwargs):
        return b"pong"


class FakeSyncWS:
    def __init__(self, incoming=None):
        self.incoming = list(incoming or [])
        self.sent = []
        self.closed = False
        self.close_code = None

    def recv(self):
        if self.close_code is not None:
            raise ConnectionError("closed")
        if self.incoming:
            return self.incoming.pop(0)
        raise ConnectionError("socket dropped")

    def send(self, message):
        if self.close_code is not None:
            raise ConnectionError("closed")
        self.sent.append(message)

    def close(self, *args, **kwargs):
        self.closed = True
        if self.close_code is None:
            self.close_code = 1000

    def ping(self, *args, **kwargs):
        return b"pong"


class AsyncReconnectTest(unittest.IsolatedAsyncioTestCase):
    async def test_recv_and_send_continue_after_socket_drops(self):
        first = FakeAsyncWS()
        second = FakeAsyncWS(incoming=["after restart"])
        calls = []
        dropped = {"value": False}

        async def connect(uri, **kwargs):
            calls.append(uri)
            if not dropped["value"]:
                dropped["value"] = True
                return first
            return second

        ws = relay_reconnect.ReconnectingWebSocket(connect, "wss://relay/x", {})
        self.assertEqual(await ws.recv(), "after restart")
        self.assertEqual(len(calls), 2)
        await ws.send("next frame")
        self.assertEqual(second.sent, ["next frame"])
        await ws.close()

    async def test_send_retries_on_new_socket(self):
        first = FakeAsyncWS()
        second = FakeAsyncWS()
        first.closed = True
        calls = []

        async def connect(uri, **kwargs):
            calls.append(uri)
            return first if len(calls) == 1 else second

        ws = relay_reconnect.ReconnectingWebSocket(connect, "wss://relay/x", {})
        await ws._ensure()
        first.closed = True
        first.close_code = 1012  # old server went away
        await ws.send("keep going")
        self.assertEqual(second.sent, ["keep going"])
        await ws.close()

    async def test_close_code_1008_stays_fatal(self):
        first = FakeAsyncWS()
        first.close_code = 1008

        async def connect(uri, **kwargs):
            raise AssertionError("must not reconnect after 1008")

        ws = relay_reconnect.ReconnectingWebSocket(connect, "wss://relay/x", {})
        ws._ws = first
        with self.assertRaises(ConnectionError):
            await ws.recv()

    async def test_handshake_401_403_404_stays_fatal(self):
        class Response:
            status_code = 404

        class Rejected(Exception):
            response = Response()

        async def connect(uri, **kwargs):
            raise Rejected("not found")

        ws = relay_reconnect.ReconnectingWebSocket(connect, "wss://relay/x", {})
        with self.assertRaises(ConnectionError):
            await ws._ensure()


class SyncReconnectTest(unittest.TestCase):
    def test_recv_continues_across_a_drop(self):
        first = FakeSyncWS()
        second = FakeSyncWS(incoming=["after restart"])
        calls = []

        def connect(uri, *args, **kwargs):
            calls.append(uri)
            return first if len(calls) == 1 else second

        ws = relay_reconnect.SyncReconnectingWebSocket(connect, "wss://relay/x", (), {})
        self.assertEqual(ws.recv(), "after restart")
        self.assertEqual(len(calls), 2)
        ws.send("next")
        self.assertEqual(second.sent, ["next"])
        ws.close()

    def test_close_code_1008_stays_fatal(self):
        first = FakeSyncWS()
        first.close_code = 1008

        def connect(uri, *args, **kwargs):
            raise AssertionError("must not reconnect after 1008")

        ws = relay_reconnect.SyncReconnectingWebSocket(connect, "wss://relay/x", (), {})
        ws._ws = first
        with self.assertRaises(ConnectionError):
            ws.recv()


class RealWebSocketTest(unittest.TestCase):
    """A real websocket server closes the first client socket like a deploy."""

    def test_async_client_rejoins_a_restarted_server_socket(self):
        try:
            import websockets
            from websockets.asyncio.client import connect as async_connect
        except Exception as exc:  # pragma: no cover
            self.skipTest(f"websockets not installed: {exc}")

        state = {"connections": 0}

        async def handler(ws):
            state["connections"] += 1
            if state["connections"] == 1:
                await ws.recv()
                await ws.close(1012, "service restart")
                return
            await ws.send("still streaming")
            await asyncio.sleep(0.1)
            await ws.close()

        async def run():
            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                uri = f"ws://127.0.0.1:{port}/terminal/runner/s1"
                ws = relay_reconnect.ReconnectingWebSocket(async_connect, uri, {})
                await ws._ensure()
                await ws.send("prompt")
                got = await asyncio.wait_for(ws.recv(), timeout=10)
                self.assertEqual(got, "still streaming")
                self.assertEqual(state["connections"], 2)
                await ws.close()

        asyncio.run(run())

    def test_install_patches_websockets_connect(self):
        try:
            import websockets
            import websockets.asyncio.client as async_client
        except Exception as exc:  # pragma: no cover
            self.skipTest(f"websockets not installed: {exc}")
        orig = websockets.connect
        orig_module = async_client.connect
        try:
            relay_reconnect.install()
            ws = websockets.connect("wss://relay/x")
            self.assertIsInstance(ws, relay_reconnect.ReconnectingWebSocket)
            self.assertIsInstance(
                async_client.connect("wss://relay/x"),
                relay_reconnect.ReconnectingWebSocket,
            )
        finally:
            websockets.connect = orig
            async_client.connect = orig_module


if __name__ == "__main__":
    unittest.main(verbosity=2)
