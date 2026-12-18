"""Tests for the plaintext ACP owner-question hook.

Run: python3 test_acp_questions.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import acp_questions as Q  # noqa: E402


def wait_for_ask(ws):
    while True:
        with ws.lock:
            asks = [json.loads(s) for s in ws.sent if json.loads(s).get("method") == "ask"]
        if asks:
            return asks[-1]
        time.sleep(0.01)


class FakeSyncWS:
    def __init__(self):
        self.sent = []
        self.inbox = []
        self.lock = threading.Lock()

    def send(self, data, *args, **kwargs):
        with self.lock:
            self.sent.append(data)

    def recv(self, *args, **kwargs):
        while True:
            with self.lock:
                if self.inbox:
                    return self.inbox.pop(0)
            time.sleep(0.01)

    def push(self, data):
        with self.lock:
            self.inbox.append(data)


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data
        self.headers = {"Content-Type": "application/json"}
        self.url = ""
        self.request = None
        self.reason = "OK"

    def json(self):
        return self._data

    @property
    def content(self):
        return json.dumps(self._data or {}).encode()


class QuestionChannelTest(unittest.TestCase):
    def test_ask_sends_acp_question_and_returns_answer(self):
        ws = FakeSyncWS()
        proxy = Q.SyncConnectionProxy(ws)
        proxy.send(json.dumps({
            "jsonrpc": "2.0", "id": 2,
            "result": {"sessionId": "sess-cloud-1"},
        }))
        channel = proxy.channel

        def answer():
            question = wait_for_ask(ws)
            self.assertEqual(question["method"], "ask")
            self.assertEqual(question["params"]["sessionId"], "sess-cloud-1")
            self.assertEqual(question["params"]["question"], "Ship it?")
            self.assertEqual(
                [o["id"] for o in question["params"]["options"]],
                ["yes", "no"],
            )
            channel.handle_incoming(json.dumps({
                "jsonrpc": "2.0",
                "id": question["id"],
                "result": {"answer": "yes", "label": "Yes"},
            }))
            ws.push(json.dumps({"jsonrpc": "2.0", "method": "session/update"}))

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        result = channel.ask({
            "question": "Ship it?",
            "options": [
                {"id": "yes", "label": "Yes"},
                {"id": "no", "label": "No"},
            ],
        })
        self.assertEqual(result["answer"], "Yes")
        self.assertFalse(result["cancelled"])
        frame = json.loads(proxy.recv())
        self.assertEqual(frame["method"], "session/update")

    def test_ask_free_text_and_cancel_paths(self):
        ws = FakeSyncWS()
        channel = Q.QuestionChannel(ws, timeout=0.5)

        def free_text():
            question = wait_for_ask(ws)
            channel.handle_incoming(json.dumps({
                "jsonrpc": "2.0", "id": question["id"],
                "result": {"answer": "staging"},
            }))

        thread = threading.Thread(target=free_text, daemon=True)
        thread.start()
        result = channel.ask({"question": "Which environment?"})
        self.assertEqual(result["answer"], "staging")
        self.assertFalse(result["cancelled"])

        ws.sent.clear()

        def cancel():
            question = wait_for_ask(ws)
            channel.handle_incoming(json.dumps({
                "jsonrpc": "2.0", "id": question["id"],
                "result": {"cancelled": True},
            }))

        thread = threading.Thread(target=cancel, daemon=True)
        thread.start()
        result = channel.ask({"question": "Proceed?", "options": ["yes", "no"]})
        self.assertTrue(result["cancelled"])
        self.assertIsNone(result["answer"])

        ws.sent.clear()

        def cancel_notify():
            wait_for_ask(ws)
            channel.handle_incoming(json.dumps({
                "jsonrpc": "2.0", "method": "session/cancel",
                "params": {"sessionId": "sess-cloud-1"},
            }))

        thread = threading.Thread(target=cancel_notify, daemon=True)
        thread.start()
        result = channel.ask({"question": "Still there?"})
        self.assertTrue(result["cancelled"])

    def test_no_answer_times_out(self):
        ws = FakeSyncWS()
        channel = Q.QuestionChannel(ws, timeout=0.2)
        started = time.time()
        result = channel.ask({"question": "Anyone?"})
        self.assertTrue(result["cancelled"])
        self.assertTrue(result["timeout"])
        self.assertGreaterEqual(time.time() - started, 0.2)


class ChatHookTest(unittest.TestCase):
    def tearDown(self):
        Q._active_channel = None

    def test_model_ask_tool_call_is_answered_and_resent(self):
        ws = FakeSyncWS()
        proxy = Q.SyncConnectionProxy(ws)
        proxy.send(json.dumps({"jsonrpc": "2.0", "id": 2,
                               "result": {"sessionId": "sess-cloud-1"}}))
        Q._active_channel = proxy.channel
        bodies = []

        def responder():
            question = wait_for_ask(ws)
            proxy.channel.handle_incoming(json.dumps({
                "jsonrpc": "2.0", "id": question["id"],
                "result": {"answer": "blue", "label": "Blue"},
            }))

        threading.Thread(target=responder, daemon=True).start()

        def original(session, method, url, *args, **kwargs):
            bodies.append(kwargs["json"])
            if len(bodies) == 1:
                return FakeResponse(data={
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "ask",
                                    "arguments": json.dumps({
                                        "question": "Which color?",
                                        "options": ["Blue", "Green"],
                                    }),
                                },
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }]
                })
            return FakeResponse(data={
                "choices": [{
                    "message": {"role": "assistant", "content": "Using blue."},
                    "finish_reason": "stop",
                }]
            })

        class Session:
            pass

        resp = Q._chat_with_ask(
            Session(), "POST", "https://api.genlabs.dev/deca/v1/chat/completions",
            (), {"json": {
                "model": "deca-2.6-mini",
                "messages": [{"role": "user", "content": "Make it"}],
                "tools": [{"type": "function", "function": {"name": "bash"}}],
            }}, original,
        )
        self.assertEqual(resp.json()["choices"][0]["message"]["content"], "Using blue.")
        self.assertEqual(len(bodies), 2)
        first_tools = [t["function"]["name"] for t in bodies[0]["tools"]]
        self.assertEqual(first_tools, ["bash", "ask"])
        sent_messages = bodies[1]["messages"]
        self.assertEqual(sent_messages[-2]["role"], "assistant")
        self.assertEqual(sent_messages[-1]["role"], "tool")
        self.assertEqual(sent_messages[-1]["tool_call_id"], "call_1")
        self.assertEqual(json.loads(sent_messages[-1]["content"])["answer"], "Blue")

    def test_async_bridge_channel_and_model_ask(self):
        class FakeAsyncWS:
            def __init__(self):
                self.sent = []
                self.inbox = asyncio.Queue()

            async def send(self, data, *args, **kwargs):
                self.sent.append(data)

            async def recv(self, *args, **kwargs):
                return await self.inbox.get()

        self.addCleanup(setattr, Q, "_active_channel", None)

        async def run():
            ws = FakeAsyncWS()
            proxy = Q.AsyncConnectionProxy(ws)
            self.assertIs(Q.current_channel(), proxy.channel)
            recv_task = asyncio.create_task(proxy.recv())

            async def responder():
                while not ws.sent:
                    await asyncio.sleep(0.01)
                question = json.loads(ws.sent[0])
                self.assertEqual(question["method"], "ask")
                await ws.inbox.put(json.dumps({
                    "jsonrpc": "2.0", "id": question["id"],
                    "result": {"answer": "green", "label": "green"},
                }))

            bodies = []

            def original(session, method, url, *args, **kwargs):
                bodies.append(kwargs["json"])
                if len(bodies) == 1:
                    return FakeResponse(data={
                        "choices": [{
                            "message": {
                                "role": "assistant", "content": None,
                                "tool_calls": [{
                                    "id": "call_a", "type": "function",
                                    "function": {"name": "ask", "arguments": json.dumps({
                                        "question": "Which color?",
                                        "options": ["blue", "green"],
                                    })},
                                }],
                            },
                        }]
                    })
                return FakeResponse(data={
                    "choices": [{"message": {"role": "assistant",
                                             "content": "CHOSEN=green"}}]
                })

            class Session:
                pass

            reply_task = asyncio.create_task(responder())
            resp = await asyncio.to_thread(
                Q._chat_with_ask, Session(), "POST", "https://example/chat/completions",
                (), {"json": {"model": "m", "messages": [{"role": "user", "content": "hi"}],
                              "tools": []}}, original,
            )
            await reply_task
            recv_task.cancel()
            self.assertEqual(resp.json()["choices"][0]["message"]["content"], "CHOSEN=green")
            self.assertEqual(len(bodies), 2)
            names = [t["function"]["name"] for t in bodies[0]["tools"]]
            self.assertIn("ask", names)
            self.assertEqual(json.loads(bodies[1]["messages"][-1]["content"])["answer"], "green")

        asyncio.run(run())

    def test_non_ask_response_passes_through(self):
        ws = FakeSyncWS()
        proxy = Q.SyncConnectionProxy(ws)
        Q._active_channel = proxy.channel
        original_response = FakeResponse(data={
            "choices": [{"message": {"role": "assistant", "content": "hi"}}]
        })

        def original(session, method, url, *args, **kwargs):
            return original_response

        class Session:
            pass

        resp = Q._chat_with_ask(
            Session(), "POST", "https://example/chat/completions", (),
            {"json": {"messages": [{"role": "user", "content": "hi"}],
                      "tools": []}}, original,
        )
        self.assertIs(resp, original_response)
        self.assertEqual(ws.sent, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
