"""Reconnect the ACP bridge's runner WebSocket across relay process restarts.

The bridge exits when its runner socket drops.  The relay keeps the session
in Postgres, so a replacement API process accepts the same session id/token.
This wrapper hides the socket drop from the bridge: recv and send wait for a
fresh connection and retry the operation.  A 1008 close or 401/403/404
handshake means the relay no longer knows the session, so it stops as before.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time


def _status_of(exc):
    return getattr(getattr(exc, "response", None), "status_code", None)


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
        if self._fatal(ws):
            raise ConnectionError("relay closed the session (1008)")
        if ws is not None and not getattr(ws, "closed", False):
            return ws
        async with self._lock:
            ws = self._ws
            if self._fatal(ws):
                raise ConnectionError("relay closed the session (1008)")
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
                    status = _status_of(exc)
                    if status in (401, 403, 404):
                        raise ConnectionError(f"relay rejected reconnect: {status}") from exc
                    print(f"relay reconnect: retry in {delay:.1f}s ({type(exc).__name__})",
                          file=sys.stderr, flush=True)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2.0, 5.0)
            raise RuntimeError("relay socket closed")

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
                raise RuntimeError("relay socket closed")
            ws = await self._ensure()
            try:
                return await ws.recv(*args, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._closing or self._fatal(ws):
                    raise
                print(f"relay reconnect: recv lost ({type(exc).__name__})",
                      file=sys.stderr, flush=True)
                await asyncio.sleep(0.1)
                await self._drop(ws)

    async def send(self, message):
        while True:
            if self._closing:
                raise RuntimeError("relay socket closed")
            ws = await self._ensure()
            try:
                await ws.send(message)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._closing or self._fatal(ws):
                    raise
                print(f"relay reconnect: send lost ({type(exc).__name__})",
                      file=sys.stderr, flush=True)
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


class SyncReconnectingWebSocket:
    def __init__(self, orig_connect, uri, args, kwargs):
        self._orig_connect = orig_connect
        self._uri = uri
        self._args = tuple(args)
        self._kwargs = dict(kwargs)
        self._ws = None
        self._closing = False
        self._lock = threading.Lock()

    def _open(self, ws):
        if ws is None:
            return False
        try:
            if getattr(ws, "close_code", None) is not None:
                return False
            return getattr(ws, "state", None) is None or str(getattr(ws, "state")).endswith("OPEN")
        except Exception:
            return False

    def _ensure(self):
        ws = self._ws
        if self._fatal(ws):
            raise ConnectionError("relay closed the session (1008)")
        if self._open(ws):
            return ws
        with self._lock:
            ws = self._ws
            if self._fatal(ws):
                raise ConnectionError("relay closed the session (1008)")
            if self._open(ws):
                return ws
            delay = 0.5
            while not self._closing:
                try:
                    ws = self._orig_connect(self._uri, *self._args, **self._kwargs)
                    self._ws = ws
                    print("relay reconnect: attached", file=sys.stderr, flush=True)
                    return ws
                except Exception as exc:
                    status = _status_of(exc)
                    if status in (401, 403, 404):
                        raise ConnectionError(f"relay rejected reconnect: {status}") from exc
                    print(f"relay reconnect: retry in {delay:.1f}s ({type(exc).__name__})",
                          file=sys.stderr, flush=True)
                    time.sleep(delay)
                    delay = min(delay * 2.0, 5.0)
            raise RuntimeError("relay socket closed")

    def _drop(self, bad):
        with self._lock:
            if self._ws is bad:
                try:
                    bad.close()
                except Exception:
                    pass
                self._ws = None

    def _fatal(self, ws):
        return getattr(ws, "close_code", None) == 1008

    def recv(self, *args, **kwargs):
        while True:
            if self._closing:
                raise RuntimeError("relay socket closed")
            ws = self._ensure()
            try:
                return ws.recv(*args, **kwargs)
            except TimeoutError:
                raise
            except Exception as exc:
                if self._closing or self._fatal(ws):
                    raise
                print(f"relay reconnect: recv lost ({type(exc).__name__})",
                      file=sys.stderr, flush=True)
                time.sleep(0.1)
                self._drop(ws)

    def send(self, message):
        while True:
            if self._closing:
                raise RuntimeError("relay socket closed")
            ws = self._ensure()
            try:
                ws.send(message)
                return
            except Exception as exc:
                if self._closing or self._fatal(ws):
                    raise
                print(f"relay reconnect: send lost ({type(exc).__name__})",
                      file=sys.stderr, flush=True)
                time.sleep(0.1)
                self._drop(ws)

    def ping(self, *args, **kwargs):
        while True:
            ws = self._ensure()
            try:
                return ws.ping(*args, **kwargs)
            except Exception:
                if self._closing:
                    raise
                self._drop(ws)

    def pong(self, *args, **kwargs):
        ws = self._ensure()
        return ws.pong(*args, **kwargs)

    def close(self, *args, **kwargs):
        self._closing = True
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close(*args, **kwargs)
            except Exception:
                pass

    def __enter__(self):
        self._ensure()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            if self._closing:
                raise StopIteration
            ws = self._ensure()
            try:
                return ws.recv()
            except TimeoutError:
                raise
            except Exception as exc:
                if self._closing or self._fatal(ws):
                    raise StopIteration from exc
                self._drop(ws)

    @property
    def closed(self):
        return self._closing or not self._open(self._ws)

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
    harness_dir = "/deca-harness"
    if os.path.isdir(harness_dir) and harness_dir not in sys.path:
        sys.path.insert(0, harness_dir)

    async_factory = None
    async_connect = None
    try:
        import websockets
        from websockets.asyncio.client import connect as async_connect
        websockets.connect = lambda uri, *args, **kwargs: ReconnectingWebSocket(async_connect, uri, kwargs)
        async_factory = websockets.connect
        for mod_name in ("websockets.asyncio.client", "websockets.client", "websockets.legacy.client"):
            try:
                module = __import__(mod_name, fromlist=["connect"])
                if hasattr(module, "connect"):
                    module.connect = async_factory
            except Exception:
                pass
    except Exception as exc:
        websockets = None
        print(f"relay reconnect: async install failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
    sync_client = None
    try:
        import websockets.sync.client as sync_client
        orig_sync = sync_client.connect
        def sync_factory(uri, *args, **kwargs):
            return SyncReconnectingWebSocket(orig_sync, uri, args, kwargs)
        sync_client.connect = sync_factory
        try:
            import websockets.sync as sync_module
            if hasattr(sync_module, "connect"):
                sync_module.connect = sync_factory
        except Exception:
            pass
    except Exception as exc:
        print(f"relay reconnect: sync install failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
    print(
        f"relay reconnect: installed async={async_factory is not None} sync={sync_client is not None} "
        f"websockets={getattr(websockets, '__version__', None)} at {getattr(websockets, '__file__', None)}",
        file=sys.stderr, flush=True,
    )
