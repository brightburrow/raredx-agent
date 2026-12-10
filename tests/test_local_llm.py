"""Offline tests for the local model server readers (MTPLX, LM Studio): a fake OpenAI-compatible server
on 127.0.0.1 plays scripted replies; nothing reaches a real model or og."""

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import dashboard  # noqa: E402
import local_llm  # noqa: E402


class FakeServer:
    """Answers /v1/chat/completions from a script, and records every request body."""

    def __init__(self, replies=None, models=None, lmstudio_models=None):
        self.replies = list(replies or [])
        self.requests = []
        self.paths = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                fake.paths.append(self.path)
                if self.path == "/v1/models":
                    return self._send(200, {"data": [{"id": m} for m in (models or [])]})
                if self.path == "/api/v0/models" and lmstudio_models is not None:
                    return self._send(200, {"data": lmstudio_models})
                return self._send(404, {"error": "not found"})

            def do_POST(self):  # noqa: N802
                fake.paths.append(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                fake.requests.append(json.loads(self.rfile.read(n)))
                code, obj = fake.replies.pop(0) if fake.replies else (500, {"error": "script ran out"})
                return self._send(code, obj)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def reply(content="", tool_calls=None, usage=None, model="qwen3.8-27b"):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return 200, {"model": model, "choices": [{"index": 0, "message": msg,
                                               "finish_reason": "tool_calls" if tool_calls else "stop"}],
                 "usage": usage or {"prompt_tokens": 100, "completion_tokens": 10}}


class TestChat(unittest.TestCase):
    def setUp(self):
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()

    def server(self, *a, **kw):
        s = FakeServer(*a, **kw)
        self.servers.append(s)
        return s

    def chat(self, srv, **kw):
        args = dict(base_url=srv.base_url, model="qwen/qwen4-35b-a3b",
                    messages=[{"role": "system", "content": "SYSTEM"}, {"role": "user", "content": "TASK"}], timeout_s=30)
        args.update(kw)
        return local_llm.chat(**args)

    def test_one_turn_with_no_tools(self):
        srv = self.server([reply('<think>hmm</think>{"verdict": "stated"}')])
        status, content, usage, messages = self.chat(srv)
        self.assertEqual(status, "SUCCESS")
        self.assertEqual(content, '{"verdict": "stated"}')
        self.assertEqual(messages[-1], {"role": "assistant", "content": content})
        self.assertNotIn("tools", srv.requests[0])
        self.assertNotIn("reasoning_effort", srv.requests[0])  # no effort set: the model's default
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["cost_usd"]), (100, 10, 0.0))

    def test_effort_sent_and_retried_without_when_refused(self):
        srv = self.server([(400, {"error": "unsupported parameter: reasoning_effort"}), reply("{}")])
        status, _, _, _ = self.chat(srv, effort="xhigh")
        self.assertEqual(status, "SUCCESS")
        self.assertEqual(srv.requests[0]["reasoning_effort"], "xhigh")
        self.assertNotIn("reasoning_effort", srv.requests[1])

    def test_server_error_and_unreachable(self):
        srv = self.server([(500, {"error": "boom"})])
        status, text, _, _ = self.chat(srv)
        self.assertEqual(status, "ERROR")
        self.assertIn("HTTP 500", text)
        status, text, _, _ = local_llm.chat(base_url="http://127.0.0.1:9/v1", model="m",
                                            messages=[{"role": "user", "content": "p"}], timeout_s=5)
        self.assertEqual(status, "ERROR")
        self.assertIn("cannot reach", text)


class TestHelpers(unittest.TestCase):
    def test_clean_pnp_model(self):
        self.assertEqual(local_llm.clean_pnp_model("qwen/qwen3.6-27b"), "qwen3.6-27b")
        self.assertEqual(local_llm.clean_pnp_model("mtplx-qwen38-27b-optimized-speed"), "qwen38-27b-optimized-speed")
        self.assertEqual(local_llm.clean_pnp_model("Qwen3.8 27B (4bit)!"), "qwen3.827b4bit")
        self.assertEqual(len(local_llm.clean_pnp_model("a" * 80)), 40)

    def test_strip_thinking_and_extract_json(self):
        self.assertEqual(local_llm.strip_thinking("<think>a\nb</think>\nDONE"), "DONE")
        self.assertEqual(local_llm.strip_thinking("reasoning only</think>DONE"), "DONE")
        self.assertEqual(local_llm.extract_json_object('x {"id": "MONDO:1"} y'), {"id": "MONDO:1"})
        self.assertIsNone(local_llm.extract_json_object("no json here"))


class TestServer(unittest.TestCase):
    def test_server_settings_overlay_the_preset(self):
        cfg = {"local_servers": {"lmstudio": {"base_url": "http://127.0.0.1:1235/v1/", "model": "qwen/qwen4-35b-a3b",
                                              "pnp_model": "qwen4-35b-a3b", "effort": "xhigh"}}}
        s = local_llm.server_settings(cfg, "lmstudio")
        self.assertEqual((s["base_url"], s["model"], s["pnp_model"], s["effort"]),
                         ("http://127.0.0.1:1235/v1", "qwen/qwen4-35b-a3b", "qwen4-35b-a3b", "xhigh"))
        self.assertEqual(local_llm.server_settings({}, "mtplx")["base_url"], "http://127.0.0.1:8000/v1")

    def test_detect_served_model(self):
        srv = FakeServer(models=["qwen/qwen3.6-27b", "google/gemma-4-31b"],
                         lmstudio_models=[{"id": "qwen/qwen3.6-27b", "type": "llm", "state": "not-loaded"},
                                          {"id": "text-embedding-x", "type": "embeddings", "state": "loaded"},
                                          {"id": "google/gemma-4-31b", "type": "llm", "state": "loaded"}])
        try:
            self.assertEqual(local_llm.detect_served_model("lmstudio", srv.base_url), "google/gemma-4-31b")
            self.assertEqual(local_llm.detect_served_model("mtplx", srv.base_url), "qwen/qwen3.6-27b")
        finally:
            srv.close()
        # A small helper model loaded beside the big one: refuse to guess
        srv = FakeServer(models=["phonon-40m-multilingual", "qwen/qwen4-35b-a3b"],
                         lmstudio_models=[{"id": "phonon-40m-multilingual", "type": "llm", "state": "loaded"},
                                          {"id": "qwen/qwen4-35b-a3b", "type": "llm", "state": "loaded"}])
        try:
            with self.assertRaises(local_llm.AmbiguousModel) as cm:
                local_llm.detect_served_model("lmstudio", srv.base_url)
            self.assertEqual(cm.exception.candidates, ["phonon-40m-multilingual", "qwen/qwen4-35b-a3b"])
        finally:
            srv.close()
        srv = FakeServer(models=["mtplx-qwen38-27b-optimized-speed"])  # no LM Studio REST API: falls back to /v1/models
        try:
            self.assertEqual(local_llm.detect_served_model("lmstudio", srv.base_url), "mtplx-qwen38-27b-optimized-speed")
        finally:
            srv.close()
        with self.assertRaises(local_llm.LocalServerError):
            local_llm.detect_served_model("mtplx", "http://127.0.0.1:9/v1", timeout=2)

    def test_loopback_skips_proxy(self):
        self.assertTrue(local_llm._is_loopback("http://127.0.0.1:8000/v1"))
        self.assertTrue(local_llm._is_loopback("http://localhost:1234/v1"))
        self.assertTrue(local_llm._is_loopback("http://[::1]:1234/v1"))
        self.assertFalse(local_llm._is_loopback("http://192.168.1.20:1234/v1"))


class TestDashboardBackend(unittest.TestCase):
    def test_backend_option(self):
        cmd = dashboard.build_command({"backend": "lmstudio", "effort": "low"}, 5)
        self.assertEqual(cmd[3:], ["--max-units", "5", "--backend", "lmstudio", "--effort", "low"])
        cmd = dashboard.build_command({"backend": "claude", "model": "opus"}, 5, "mtplx")
        self.assertEqual(cmd[3:], ["--max-units", "5", "--backend", "claude", "--model", "opus"])

    def test_claude_model_refused_for_a_local_backend(self):
        with self.assertRaises(ValueError):
            dashboard.build_command({"backend": "mtplx", "model": "sonnet"}, 5)
        with self.assertRaises(ValueError):
            dashboard.build_command({"model": "sonnet"}, 5, "lmstudio")
        with self.assertRaises(ValueError):
            dashboard.build_command({"backend": "ollama; rm -rf /"}, 5)


if __name__ == "__main__":
    unittest.main()
