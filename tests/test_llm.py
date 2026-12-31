"""Checks llm.py against a small fake server that answers like Groq. No key and no internet are needed."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from opsledger.agent import TOOLS
from opsledger.config import Settings
from opsledger.llm import LLM, LLMUnavailable

ANSWER = {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
          "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
          "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
              "role": "assistant", "content": None, "tool_calls": [
                  {"id": "c1", "type": "function",
                   "function": {"name": "order_lookup", "arguments": "{\"order_id\": \"ORD-1001\"}"}}]}}]}


class FakeGroq(unittest.TestCase):
    def setUp(self):
        self.requests, self.answers = [], {}
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.requests.append(body)
                planned = test.answers.get(body["model"], [])
                status = planned.pop(0) if planned else 200
                data = json.dumps(ANSWER if status == 200 else {"error": {"message": "planned"}}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                if status == 429:
                    self.send_header("retry-after", "1")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.settings = Settings(_env_file=None, groq_api_key="test", llm_models="a,b",
                                 llm_base_url=f"http://127.0.0.1:{server.server_port}")

    def ask(self, max_wait=0):
        return LLM(self.settings, max_wait=max_wait)([{"role": "user", "content": "hi"}], TOOLS)

    def test_tool_call_and_tokens_are_read(self):
        reply = self.ask()
        self.assertEqual(reply.message["tool_calls"][0]["function"]["name"], "order_lookup")
        self.assertEqual((reply.model, reply.input_tokens, reply.output_tokens), ("a", 7, 3))
        self.assertEqual(len(self.requests[0]["tools"]), len(TOOLS))

    def test_special_hyphens_and_spaces_become_plain(self):
        ANSWER["choices"][0]["message"]["content"] = "30\u202fdays [RF\u20111]"
        self.addCleanup(ANSWER["choices"][0]["message"].update, content=None)
        self.assertEqual(self.ask().message["content"], "30 days [RF-1]")

    def test_next_model_is_used_at_the_limit_or_after_an_error(self):
        for status in (429, 400, 500):
            self.answers = {"a": [status]}
            self.assertEqual(self.ask().model, "b")

    def test_short_wait_when_every_model_is_at_its_limit(self):
        self.answers = {"a": [429], "b": [429]}
        reply = self.ask(max_wait=3)
        self.assertEqual((reply.model, reply.waited), ("a", 1))

    def test_gives_up_when_the_wait_is_too_long(self):
        self.answers = {"a": [429], "b": [429]}
        with self.assertRaises(LLMUnavailable):
            self.ask()

    def test_refused_key_is_not_tried_again(self):
        self.answers = {"a": [401]}
        with self.assertRaisesRegex(LLMUnavailable, "key was refused"):
            self.ask()
        self.assertEqual(len(self.requests), 1)


if __name__ == "__main__":
    unittest.main()
