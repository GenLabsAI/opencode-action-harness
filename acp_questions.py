"""Owner-question path for the cloud ACP bridge, kept in plaintext.

The sealed bridge owns the model tool loop (bash, view, write, edit, ls,
grep, glob, browser, memory).  This module adds one more model tool, ``ask``,
without touching the sealed payload:

* the model is offered an ``ask`` function with a question and optional
  choices;
* when the model calls ``ask``, the bridge's ACP relay socket sends a
  JSON-RPC request ``{"method": "ask", ...}`` and waits for the owner's
  answer;
* the hub stores the pending question, exposes it on
  ``GET .../question`` and unblocks the runner with the answer
  ``POST .../answer`` sends;
* the answer is returned to the model as the tool result, so the agent
  continues with it.

If the owner never answers, the wait times out (``ACP_ASK_TIMEOUT_S``,
default 600 s) or a hub cancel answers the question with ``cancelled``, and
the tool returns that to the model instead of hanging the run forever.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import queue
import threading
import time
import uuid

ASK_TOOL_NAME = "ask"
ASK_TIMEOUT_ENV = "ACP_ASK_TIMEOUT_S"
DEFAULT_ASK_TIMEOUT_S = 600.0
DEFAULT_SESSION_ID = "sess-cloud-1"

ASK_TOOL = {
    "type": "function",
    "function": {
        "name": ASK_TOOL_NAME,
        "description": (
            "Ask the owner a question and wait for their answer. Use this "
            "when you need a decision, missing information or approval from "
            "the owner instead of guessing. Returns the owner's answer."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The question to ask the owner.",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional choices. The owner picks one, or types a "
                        "free-text answer when allow_free_text is true."
                    ),
                },
                "allow_free_text": {
                    "type": "boolean",
                    "description": (
                        "Allow a free-text answer when options are given. "
                        "Defaults to true."
                    ),
                },
            },
            "required": ["question"],
        },
    },
}


def _ask_timeout() -> float:
    try:
        value = float(os.environ.get(ASK_TIMEOUT_ENV, DEFAULT_ASK_TIMEOUT_S))
        return value if value > 0 else DEFAULT_ASK_TIMEOUT_S
    except (TypeError, ValueError):
        return DEFAULT_ASK_TIMEOUT_S


def _decode_frame(raw):
    if isinstance(raw, (bytes, bytearray)):
        if not raw:
            return None
        if raw[0] in (0x01, 0x02, 0x03, 0x04):
            return None
        if raw[0] == 0x00:
            raw = raw[1:]
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except Exception:
            return None
        return value if isinstance(value, dict) else None
    if isinstance(raw, dict):
        return raw
    return None


def _session_id_from(msg):
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    result = msg.get("result") if isinstance(msg.get("result"), dict) else {}
    for value in (
        params.get("sessionId"),
        msg.get("sessionId"),
        result.get("sessionId"),
    ):
        if isinstance(value, str) and value:
            return value
    return ""


def _normalize_options(value):
    if isinstance(value, list):
        raw = value
    elif isinstance(value, str) and value.strip():
        raw = [value]
    else:
        raw = []
    options = []
    for item in raw[:50]:
        if isinstance(item, dict):
            oid = (
                item.get("id")
                or item.get("optionId")
                or item.get("value")
                or item.get("key")
                or item.get("label")
                or item.get("name")
            )
            label = (
                item.get("label")
                or item.get("name")
                or item.get("title")
                or item.get("text")
                or oid
            )
            if oid is None:
                continue
            option = {"id": str(oid), "label": str(label or oid)}
            if item.get("description"):
                option["description"] = str(item.get("description"))
            options.append(option)
        elif isinstance(item, (str, int, float)):
            text = str(item)
            options.append({"id": text, "label": text})
    return options


def _answer_from_message(msg):
    if msg.get("error") is not None:
        error = msg.get("error")
        message = error.get("message") if isinstance(error, dict) else str(error)
        return {"cancelled": False, "answer": None, "error": message}
    result = msg.get("result")
    if isinstance(result, dict):
        outcome = result.get("outcome")
        if (
            result.get("cancelled")
            or result.get("action") in ("cancel", "decline")
            or (isinstance(outcome, dict) and outcome.get("outcome") == "cancelled")
        ):
            return {"cancelled": True, "answer": None}
        answer = result.get("label")
        if answer is None:
            answer = result.get("answer")
        if answer is None and "content" in result:
            content = result.get("content")
            if isinstance(content, dict):
                answer = content.get("answer") or content.get("option_id")
            else:
                answer = content
        if isinstance(answer, (dict, list)):
            answer = json.dumps(answer, ensure_ascii=False)
        return {"cancelled": False, "answer": answer}
    if isinstance(result, (dict, list)):
        return {"cancelled": False, "answer": json.dumps(result, ensure_ascii=False)}
    return {"cancelled": False, "answer": result}


class QuestionChannel:
    """One bridge relay socket, with pending ``ask`` requests routed out of recv."""

    def __init__(self, ws, timeout=None):
        self.ws = ws
        self.timeout = timeout if timeout is not None else _ask_timeout()
        self.session_id = DEFAULT_SESSION_ID
        self._lock = threading.Lock()
        self._pending = {}

    # -- relay taps -----------------------------------------------------

    def note_outgoing(self, data):
        msg = _decode_frame(data)
        if not msg:
            return
        sid = _session_id_from(msg)
        if sid:
            self.session_id = sid

    def handle_incoming(self, data):
        msg = _decode_frame(data)
        if not msg:
            return False
        sid = _session_id_from(msg)
        if sid:
            self.session_id = sid
        if "id" in msg and ("result" in msg or "error" in msg):
            qid = str(msg.get("id"))
            with self._lock:
                box = self._pending.pop(qid, None)
            if box is not None:
                try:
                    box.put_nowait(msg)
                except queue.Full:
                    pass
                return True
        if msg.get("method") == "session/cancel" and "id" not in msg:
            with self._lock:
                items = list(self._pending.items())
                self._pending.clear()
            for _qid, box in items:
                try:
                    box.put_nowait({"result": {"cancelled": True}})
                except queue.Full:
                    pass
            # The bridge must still see the cancel notification.
        return False

    # -- outgoing -------------------------------------------------------

    def send_json(self, payload):
        self.note_outgoing(payload)
        data = json.dumps(payload, ensure_ascii=False)
        threadsafe = getattr(self.ws, "send_threadsafe", None)
        if threadsafe is not None:
            threadsafe(data)
            return None
        result = self.ws.send(data)
        if hasattr(result, "__await__"):
            return result
        return None

    def ask(self, args):
        args = args if isinstance(args, dict) else {}
        question = args.get("question") or args.get("message") or args.get("text")
        if not isinstance(question, str) or not question.strip():
            question = "The agent has a question."
        question = question.strip()
        options = _normalize_options(args.get("options", args.get("choices")))
        params = {
            "sessionId": self.session_id or DEFAULT_SESSION_ID,
            "question": question,
        }
        if options:
            params["options"] = options
            allow = args.get("allow_free_text", args.get("allowFreeText", True))
            params["allow_free_text"] = bool(allow)
        qid = "deca-ask-" + uuid.uuid4().hex[:16]
        payload = {
            "jsonrpc": "2.0",
            "id": qid,
            "method": ASK_TOOL_NAME,
            "params": params,
        }
        box = queue.Queue(maxsize=1)
        with self._lock:
            self._pending[qid] = box
        started = time.time()
        try:
            sent = self.send_json(payload)
            if hasattr(sent, "__await__"):
                # Sync caller cannot drive an async socket; fail closed.
                return {"cancelled": True, "timeout": False, "answer": None,
                        "error": "async send"}
            try:
                msg = box.get(timeout=self.timeout)
            except queue.Empty:
                return {"cancelled": True, "timeout": True, "answer": None}
        except Exception as exc:  # noqa: BLE001 - never break the turn
            return {"cancelled": True, "timeout": False, "answer": None,
                    "error": str(exc)}
        finally:
            with self._lock:
                self._pending.pop(qid, None)
            print(
                f"acp questions: ask {qid} waited {time.time() - started:.1f}s",
                flush=True,
            )
        result = _answer_from_message(msg)
        result["question_id"] = qid
        return result


class SyncConnectionProxy:
    """Wrap a sync ``websockets`` connection."""

    def __init__(self, ws, channel=None):
        self._ws = ws
        self.channel = channel or QuestionChannel(ws)

    def send(self, data, *args, **kwargs):
        self.channel.note_outgoing(data)
        return self._ws.send(data, *args, **kwargs)

    def recv(self, *args, **kwargs):
        while True:
            data = self._ws.recv(*args, **kwargs)
            if self.channel.handle_incoming(data):
                continue
            return data

    def recv_bytes(self, *args, **kwargs):
        while True:
            data = self._ws.recv_bytes(*args, **kwargs)
            if self.channel.handle_incoming(data):
                continue
            return data

    def __iter__(self):
        while True:
            try:
                yield self.recv()
            except Exception:
                return

    def __getattr__(self, name):
        return getattr(self._ws, name)


class AsyncConnectionProxy:
    """Wrap an async ``websockets`` connection."""

    def __init__(self, ws, channel=None):
        self._ws = ws
        self.channel = channel or QuestionChannel(ws)
        self.channel.ws = self
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._thread_id = threading.get_ident()
        if current_channel() is None:
            _set_channel(self.channel)

    def send_threadsafe(self, data):
        """Send from a worker thread (the model tool loop) onto the event loop."""
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("async websocket loop is not running")
        if threading.get_ident() == self._thread_id:
            raise RuntimeError("ask cannot block on the event loop thread")
        future = asyncio.run_coroutine_threadsafe(self._ws.send(data), loop)
        return future.result(timeout=10)

    async def send(self, data, *args, **kwargs):
        self.channel.note_outgoing(data)
        return await self._ws.send(data, *args, **kwargs)

    async def recv(self, *args, **kwargs):
        while True:
            data = await self._ws.recv(*args, **kwargs)
            if self.channel.handle_incoming(data):
                continue
            return data

    async def recv_bytes(self, *args, **kwargs):
        while True:
            data = await self._ws.recv_bytes(*args, **kwargs)
            if self.channel.handle_incoming(data):
                continue
            return data

    def __aiter__(self):
        return self

    async def __anext__(self):
        while True:
            try:
                return await self.recv()
            except StopAsyncIteration:
                raise

    async def __aenter__(self):
        enter = getattr(self._ws, "__aenter__", None)
        if enter is not None:
            await enter()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        exit_fn = getattr(self._ws, "__aexit__", None)
        if exit_fn is not None:
            return await exit_fn(exc_type, exc, tb)
        close = getattr(self._ws, "close", None)
        if close is not None:
            result = close()
            if hasattr(result, "__await__"):
                await result
        return False

    def __getattr__(self, name):
        return getattr(self._ws, name)


class _AsyncConnectProxy:
    def __init__(self, connectable):
        self._connectable = connectable
        self._proxy = None

    def __await__(self):
        ws = yield from self._connectable.__await__()
        self._proxy = AsyncConnectionProxy(ws)
        return self._proxy

    async def __aenter__(self):
        ws = await self._connectable
        self._proxy = AsyncConnectionProxy(ws)
        return self._proxy

    async def __aexit__(self, exc_type, exc, tb):
        if self._proxy is not None:
            return await self._proxy.__aexit__(exc_type, exc, tb)
        return False


_active_channel = None
_hooks_installed = False
_hook_lock = threading.Lock()


def current_channel():
    return _active_channel


def _set_channel(channel):
    global _active_channel
    _active_channel = channel
    return channel


def _install_websocket_hooks():
    try:
        import websockets
    except Exception:
        return

    try:
        import websockets.sync.client as ws_sync

        original_sync_connect = ws_sync.connect

        def sync_connect(*args, **kwargs):
            ws = original_sync_connect(*args, **kwargs)
            proxy = SyncConnectionProxy(ws)
            if current_channel() is None:
                _set_channel(proxy.channel)
            return proxy

        ws_sync.connect = sync_connect
    except Exception:
        pass

    def patch_async(module):
        original_connect = getattr(module, "connect", None)
        if original_connect is None or getattr(original_connect, "_acp_questions", False):
            return

        def connect(*args, **kwargs):
            return _AsyncConnectProxy(original_connect(*args, **kwargs))

        connect._acp_questions = True
        module.connect = connect

    patch_async(websockets)
    for name in ("websockets.asyncio.client", "websockets.client"):
        try:
            module = __import__(name, fromlist=["connect"])
        except Exception:
            continue
        patch_async(module)


def _is_ask_call(tool_call):
    if not isinstance(tool_call, dict):
        return False
    fn = tool_call.get("function")
    return isinstance(fn, dict) and fn.get("name") == ASK_TOOL_NAME


def _parse_args(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except Exception:
            return {"question": raw}
        return value if isinstance(value, dict) else {"question": str(value)}
    return {}


def _with_ask_tool(body):
    tools = body.get("tools")
    if isinstance(tools, list):
        if any(
            isinstance(tool, dict)
            and isinstance(tool.get("function"), dict)
            and tool["function"].get("name") == ASK_TOOL_NAME
            for tool in tools
        ):
            return tools
        return list(tools) + [ASK_TOOL]
    return [ASK_TOOL]


def _response_json(resp):
    try:
        return resp.json()
    except Exception:
        return None


def _sse_completion(raw):
    """Collect text and tool calls from an SSE chat-completion stream."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    text_parts = []
    tool_calls = {}
    for line in raw.splitlines():
        if isinstance(line, bytes):
            try:
                line = line.decode("utf-8")
            except UnicodeDecodeError:
                continue
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            chunk = json.loads(payload)
        except Exception:
            continue
        choices = chunk.get("choices") if isinstance(chunk, dict) else None
        if not isinstance(choices, list) or not choices:
            continue
        delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
        if not isinstance(delta, dict):
            continue
        content = delta.get("content")
        if isinstance(content, str) and content:
            text_parts.append(content)
        for item in delta.get("tool_calls") or []:
            if not isinstance(item, dict):
                continue
            index = item.get("index", 0)
            slot = tool_calls.setdefault(
                index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
            )
            if item.get("id"):
                slot["id"] = item["id"]
            fn = item.get("function") if isinstance(item.get("function"), dict) else {}
            if fn.get("name"):
                slot["function"]["name"] += str(fn["name"])
            if fn.get("arguments"):
                slot["function"]["arguments"] += str(fn["arguments"])
    return "".join(text_parts), [tool_calls[key] for key in sorted(tool_calls)]


def _synthetic_response(template, content, content_type=None):
    import requests

    resp = requests.Response()
    resp.status_code = template.status_code
    resp.headers.update(template.headers)
    if content_type:
        resp.headers["Content-Type"] = content_type
    resp._content = content
    resp._content_consumed = True
    resp.encoding = "utf-8"
    resp.url = getattr(template, "url", "")
    resp.request = getattr(template, "request", None)
    resp.reason = getattr(template, "reason", "")
    return resp


def _ask_result_text(result):
    return json.dumps(result, ensure_ascii=False)


def _chat_with_ask(session, method, url, args, kwargs, original):
    conn = current_channel()
    if conn is None or not isinstance(kwargs.get("json"), dict):
        return original(session, method, url, *args, **kwargs)
    body = copy.deepcopy(kwargs["json"])
    if not isinstance(body.get("messages"), list):
        return original(session, method, url, *args, **kwargs)

    stream = bool(body.get("stream"))
    body["tools"] = _with_ask_tool(body)
    messages = body["messages"]
    max_rounds = 8
    resp = None
    for _round in range(max_rounds):
        next_kwargs = dict(kwargs)
        next_kwargs["json"] = body
        resp = original(session, method, url, *args, **next_kwargs)
        status_ok = 200 <= int(getattr(resp, "status_code", 0) or 0) < 300
        if not status_ok:
            return resp

        if stream:
            try:
                raw = resp.content
            except Exception:
                return resp
            text, tool_calls = _sse_completion(raw)
            if not tool_calls or not all(_is_ask_call(tc) for tc in tool_calls):
                return _synthetic_response(
                    resp, raw, resp.headers.get("Content-Type", "text/event-stream")
                )
            assistant_message = {
                "role": "assistant",
                "content": text or None,
                "tool_calls": tool_calls,
            }
        else:
            data = _response_json(resp)
            if not isinstance(data, dict):
                return resp
            choices = data.get("choices")
            if not isinstance(choices, list) or not choices:
                return resp
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            if not isinstance(message, dict):
                return resp
            tool_calls = message.get("tool_calls") or []
            if not isinstance(tool_calls, list) or not tool_calls:
                return resp
            if not all(_is_ask_call(tc) for tc in tool_calls):
                return resp
            assistant_message = {
                "role": "assistant",
                "content": message.get("content"),
                "tool_calls": tool_calls,
            }

        messages.append(assistant_message)
        for call in tool_calls:
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            result = conn.ask(_parse_args(fn.get("arguments")))
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or "",
                    "content": _ask_result_text(result),
                }
            )
        body["messages"] = messages
        body["tools"] = _with_ask_tool(body)
    return resp


def _install_requests_hooks():
    try:
        import requests
    except Exception:
        return
    original = requests.Session.request

    if getattr(original, "_acp_questions", False):
        return

    def request(self, method, url, *args, **kwargs):
        try:
            if (
                str(method).upper() == "POST"
                and "chat/completions" in str(url)
                and isinstance(kwargs.get("json"), dict)
                and current_channel() is not None
            ):
                return _chat_with_ask(self, method, url, args, kwargs, original)
        except Exception as exc:  # noqa: BLE001 - never break a model call
            print(f"acp questions: ask hook skipped: {exc}", flush=True)
        return original(self, method, url, *args, **kwargs)

    request._acp_questions = True
    requests.Session.request = request


def install():
    """Install the websocket and HTTP hooks before the bridge runs."""
    global _hooks_installed
    with _hook_lock:
        if _hooks_installed:
            return
        _install_websocket_hooks()
        _install_requests_hooks()
        _hooks_installed = True
