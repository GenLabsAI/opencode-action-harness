"""Reconnect the ACP bridge's runner WebSocket across relay process restarts.

The bridge is sealed and exits when its runner socket drops.  The relay now
keeps the session in Postgres, so a replacement API process accepts the same
session id/token.  This wrapper hides the socket drop from the bridge: recv
and send wait for a fresh connection and retry the operation.  A 1008 close
or 401/403/404 handshake means the relay no longer knows the session, so it
stops as before.
"""

from __future__ import annotations

import asyncio
import sys

_CLOSED = None


def _closed_exc():
    global _CLOSED
    if _CLOSED is None:
        try:
            from websockets.exceptions import ConnectionClosedError
        except Exception:  # pragma: no cover
            class ConnectionClosedError(Exception):
                pass
        _CLOSED = ConnectionClosedError
    return _CLOSED


class ReconnectingWebSocket:
    def __init__(self, orig_connect, uri, kwargs):
        self._orig_connect = orig_connect
        self._uri = uri
        self._kwargs = dict(kwargs)
        self._ws = None
        self._closing = False
        self._lock = asyncio.Lock()

    async def _ensure(self):
        ws = self._ws
        if ws is not None and not getattr(ws, "closed", False):
            return ws
        async with self._lock:
            ws = self._ws
            if ws is not None and not getattr(ws, "closed", False):
                return ws
            delay = 0.5
            while not self._closing:
                try:
                    ws = await self._orig_connect(self._uri, **self._kwargs)
                    self._ws = ws
                    print("relay reconnect: attached", file=sys.stderr, flush=True)
                    return ws
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status in (401, 403, 404):
                        raise ConnectionError(f"relay rejected reconnect: {status}") from exc
                    print(
                        f"relay reconnect: retry in {delay:.1f}s ({type(exc).__name__})",
                        file=sys.stderr,
                        flush=True,
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2.0, 5.0)
            raise _closed_exc()(None, None)

    async def _drop(self, bad):
        async with self._lock:
            if self._ws is bad:
                try:
                    await bad.close()
                except Exception:
                    pass
                self._ws = None

    def _fatal(self, ws):
        return getattr(ws, "close_code", None) == 1008

    async def recv(self, *args, **kwargs):
        while True:
            if self._closing:
                raise _closed_exc()(None, None)
            ws = await self._ensure()
            try:
                return await ws.recv(*args, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._closing:
                    raise
                if self._fatal(ws):
                    raise
                print(
                    f"relay reconnect: recv lost ({type(exc).__name__})",
                    file=sys.stderr,
                    flush=True,
                )
                await asyncio.sleep(0.1)
                await self._drop(ws)

    async def send(self, message):
        while True:
            if self._closing:
                raise _closed_exc()(None, None)
            ws = await self._ensure()
            try:
                await ws.send(message)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._closing:
                    raise
                if self._fatal(ws):
                    raise
                print(
                    f"relay reconnect: send lost ({type(exc).__name__})",
                    file=sys.stderr,
                    flush=True,
                )
                await asyncio.sleep(0.1)
                await self._drop(ws)

    async def ping(self, *args, **kwargs):
        while True:
            ws = await self._ensure()
            try:
                return await ws.ping(*args, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception:
                if self._closing:
                    raise
                await self._drop(ws)

    async def pong(self, *args, **kwargs):
        ws = await self._ensure()
        return await ws.pong(*args, **kwargs)

    async def close(self, code=1000, reason=""):
        self._closing = True
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close(code, reason)
            except Exception:
                pass

    async def __aenter__(self):
        await self._ensure()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()
        return False

    async def _await_connect(self):
        await self._ensure()
        return self

    def __await__(self):
        return self._await_connect().__await__()

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.recv()
        except Exception as exc:
            if self._closing or self._fatal(self._ws):
                raise StopAsyncIteration from exc
            raise

    @property
    def closed(self):
        ws = self._ws
        return self._closing or ws is None or bool(getattr(ws, "closed", False))

    @property
    def close_code(self):
        ws = self._ws
        return None if ws is None else getattr(ws, "close_code", None)

    def __getattr__(self, name):
        ws = self._ws
        if ws is not None:
            return getattr(ws, name)
        raise AttributeError(name)


def install():
    try:
        import websockets
        from websockets.asyncio.client import connect as async_connect
    except Exception:
        return
    orig = async_connect
    def factory(uri, *args, **kwargs):
        return ReconnectingWebSocket(orig, uri, kwargs)
    websockets.connect = factory
    try:
        import websockets.asyncio.client as client_module
        client_module.connect = factory
    except Exception:
        pass
