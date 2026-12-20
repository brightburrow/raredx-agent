"""Offline tests for the local model server backends (MTPLX, LM Studio): a fake OpenAI-compatible server
on 127.0.0.1 plays scripted replies; nothing reaches a real model or the desk."""

import http.client
import io
import json
import os

os.environ.setdefault("RAREDX_ALLOW_RETIRED_DESK", "1")  # these tests drive the retired desk on purpose
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import dashboard  # noqa: E402
import local_llm  # noqa: E402
import run_raredx_cli  # noqa: E402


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


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def call(name, args, cid="c1"):
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class FakeHelper:
    """Stands in for run_helper: records argv; build-answer passes when the draft has `claims`."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[0] == "lookup":
            return subprocess.CompletedProcess(argv, 0, '{"id": "MONDO:0009061", "label": "cystic fibrosis"}\n', "")
        if argv[0] == "build-answer":
            draft = load(argv[2])
            if "claims" in draft:
                return subprocess.CompletedProcess(argv, 0, "OK: ready to submit -> x.answer.json\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "BUILD ERROR: missing claims\n")
        return subprocess.CompletedProcess(argv, 0, "", "")


class SolveCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.draft = os.path.join(self.tmp.name, "U-1.draft.json")
        self.helper = FakeHelper()
        self.dispatch = local_llm.make_tool_runner("U-1", self.draft, self.helper)
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()
        self.tmp.cleanup()

    def server(self, *a, **kw):
        s = FakeServer(*a, **kw)
        self.servers.append(s)
        return s

    def solve(self, srv, **kw):
        args = dict(base_url=srv.base_url, model="mtplx", prompt="solve U-1", dispatch=self.dispatch,
                    system="SYSTEM", timeout_s=30)
        args.update(kw)
        return local_llm.solve(**args)


class TestSolveLoop(SolveCase):
    def test_lookup_then_build_then_done(self):
        srv = self.server([
            reply(tool_calls=[call("lookup", {"kind": "disease", "names": ["cystic fibrosis", "-x"]})]),
            reply(tool_calls=[call("build_answer", {"draft": {"claims": []}}, "c2")],
                  usage={"prompt_tokens": 300, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 250}}),
            reply("<think>checking</think>DONE"),
        ])
        beats = []
        status, text, usage, history = self.solve(srv, heartbeat=lambda: beats.append(1) or 0, effort="high")
        self.assertEqual((status, text), ("SUCCESS", "DONE"))
        self.assertEqual(self.helper.calls[0], ["lookup", "--for", "disease", "--", "cystic fibrosis", "-x"])
        self.assertEqual(self.helper.calls[1], ["build-answer", "U-1", self.draft])
        self.assertEqual(load(self.draft), {"claims": []})
        self.assertEqual(len(beats), 3)  # one lease check before each request
        self.assertEqual(usage["num_turns"], 3)
        self.assertEqual(usage["cache_read_tokens"], 250)
        self.assertEqual(usage["input_tokens"], 100 + 50 + 100)
        self.assertEqual(usage["output_tokens"], 40)
        self.assertEqual(usage["cost_usd"], 0.0)
        self.assertEqual(usage["models"], ["qwen3.8-27b"])
        first = srv.requests[0]
        self.assertEqual(first["messages"][0], {"role": "system", "content": "SYSTEM"})
        self.assertEqual(first["reasoning_effort"], "high")
        self.assertEqual([t["function"]["name"] for t in first["tools"]], ["lookup", "build_answer"])
        tool_msgs = [m for m in srv.requests[2]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["c1", "c2"])
        self.assertIn("OK: ready to submit", tool_msgs[1]["content"])
        self.assertEqual(history[-1]["content"], "DONE")

    def test_default_effort_is_not_sent(self):
        srv = self.server([reply(tool_calls=[call("build_answer", {"draft": {"claims": []}})]), reply("DONE")])
        self.solve(srv, effort="default")
        self.assertNotIn("reasoning_effort", srv.requests[0])

    def test_release(self):
        srv = self.server([reply("The passage names a patient.\nRELEASE: identifiable patient")])
        status, text, _, _ = self.solve(srv)
        self.assertEqual((status, text), ("SUCCESS", "RELEASE:identifiable patient"))

    def test_built_ok_wins_over_release_line_in_solve(self):
        srv = self.server([
            reply(tool_calls=[call("build_answer", {"draft": {"claims": []}})]),
            reply("Answer built OK.\nRELEASE: only needed if text has patient data\nDONE"),
        ])
        status, text, _, _ = self.solve(srv)
        self.assertEqual((status, text), ("SUCCESS", "DONE"))

    def test_http_200_error_without_choices_is_error_in_chat_and_solve(self):
        srv = self.server([(200, {"error": {"message": "context length exceeded"}}),
                           (200, {"error": {"message": "context length exceeded"}})])
        st_c, msg_c, _, _ = local_llm.chat(base_url=srv.base_url, model="m",
                                           messages=[{"role": "user", "content": "hi"}], timeout_s=10)
        self.assertEqual(st_c, "ERROR")
        self.assertIn("context length exceeded", msg_c)
        st_s, msg_s, _, _ = self.solve(srv)
        self.assertEqual(st_s, "ERROR")
        self.assertIn("context length exceeded", msg_s)

    def test_json_in_text_is_built(self):
        srv = self.server([reply('Here is my answer:\n```json\n{"claims": []}\n```')])
        status, text, _, _ = self.solve(srv)
        self.assertEqual((status, text), ("SUCCESS", "DONE"))
        self.assertEqual(self.helper.calls[-1][0], "build-answer")

    def test_done_without_a_build_is_nudged(self):
        srv = self.server([reply("DONE"), reply(tool_calls=[call("build_answer", {"draft": {"claims": []}})]),
                           reply("DONE")])
        status, text, _, _ = self.solve(srv)
        self.assertEqual((status, text), ("SUCCESS", "DONE"))
        self.assertIn("No answer has been built yet", srv.requests[1]["messages"][-1]["content"])

    def test_build_error_goes_back_to_the_model(self):
        srv = self.server([reply(tool_calls=[call("build_answer", {"draft": {"verdicts": []}})]),
                           reply(tool_calls=[call("build_answer", {"draft": '{"claims": []}'}, "c2")]),
                           reply("DONE")])
        status, text, _, _ = self.solve(srv)
        self.assertEqual((status, text), ("SUCCESS", "DONE"))
        self.assertIn("BUILD ERROR", srv.requests[1]["messages"][-1]["content"])

    def test_withdrawn_and_stopped_end_the_unit(self):
        srv = self.server([])
        self.assertEqual(self.solve(srv, heartbeat=lambda: 3)[0], "WITHDRAWN")
        self.assertEqual(self.solve(srv, heartbeat=lambda: 120)[0], "STOPPED")
        self.assertEqual(srv.requests, [])

    def test_reasoning_effort_refused_is_retried_without(self):
        srv = self.server([(400, {"error": "unsupported parameter: reasoning_effort"}),
                           reply(tool_calls=[call("build_answer", {"draft": {"claims": []}})]), reply("DONE")])
        status, _, _, _ = self.solve(srv, effort="medium")
        self.assertEqual(status, "SUCCESS")
        self.assertIn("reasoning_effort", srv.requests[0])
        self.assertNotIn("reasoning_effort", srv.requests[1])

    def test_server_error_and_unreachable(self):
        srv = self.server([(500, {"error": "boom"})])
        status, text, _, _ = self.solve(srv)
        self.assertEqual(status, "ERROR")
        self.assertIn("HTTP 500", text)
        status, text, _, _ = local_llm.solve(base_url="http://127.0.0.1:9/v1", model="m", prompt="p",
                                             dispatch=self.dispatch, timeout_s=5)
        self.assertEqual(status, "ERROR")
        self.assertIn("cannot reach", text)

    def test_repair_turn_continues_the_history(self):
        srv = self.server([reply(tool_calls=[call("build_answer", {"draft": {"claims": []}})]), reply("DONE"),
                           reply(tool_calls=[call("build_answer", {"draft": {"claims": []}}, "c9")]), reply("DONE")])
        _, _, _, history = self.solve(srv)
        status, _, usage, _ = self.solve(srv, prompt=local_llm.repair_prompt("U-1", "BUILD ERROR: x"), history=history)
        self.assertEqual(status, "SUCCESS")
        self.assertEqual(usage["num_turns"], 2)  # a repair turn reports only its own requests
        msgs = srv.requests[2]["messages"]
        self.assertEqual(msgs[0]["content"], "SYSTEM")
        self.assertEqual(sum(1 for m in msgs if m["role"] == "system"), 1)
        self.assertIn("was refused", msgs[-1]["content"])


class TestTools(SolveCase):
    def test_bad_tool_calls_never_reach_the_helper(self):
        for name, args in (("lookup", {"kind": "anything", "names": ["x"]}), ("lookup", {"kind": "target", "names": []}),
                           ("lookup", {"kind": "drug", "names": 123}), ("lookup", {"kind": "drug", "names": [None, 42]}),
                           ("build_answer", {"draft": "not json"}), ("build_answer", {"draft": [1]}),
                           ("shell", {"cmd": "cat .pnp/key"}), ("lookup", "{broken")):
            text, ok = self.dispatch(name, args)
            self.assertTrue(text.startswith("ERROR"), (name, args, text))
            self.assertFalse(ok)
        self.assertEqual(self.helper.calls, [])

    def test_draft_sent_without_the_wrapper(self):
        _, ok = self.dispatch("build_answer", {"claims": []})
        self.assertTrue(ok)

    def test_lookup_caps(self):
        self.dispatch("lookup", {"kind": "target", "names": ["n%d" % i for i in range(40)] + ["x" * 500]})
        argv = self.helper.calls[0]
        self.assertEqual(len(argv), 4 + 25)


class TestHelpers(unittest.TestCase):
    def test_clean_pnp_model(self):
        self.assertEqual(local_llm.clean_pnp_model("qwen/qwen3.6-27b"), "qwen3.6-27b")
        self.assertEqual(local_llm.clean_pnp_model("mtplx-qwen38-27b-optimized-speed"), "qwen38-27b-optimized-speed")
        self.assertEqual(local_llm.clean_pnp_model("Qwen3.8 27B (4bit)!"), "qwen3.827b4bit")
        self.assertEqual(len(local_llm.clean_pnp_model("a" * 80)), 40)

    def test_strip_thinking_and_extract_json(self):
        self.assertEqual(local_llm.strip_thinking("<think>a\nb</think>\nDONE"), "DONE")
        self.assertEqual(local_llm.strip_thinking("reasoning only</think>DONE"), "DONE")
        # Case-insensitive <THINK> / <thought>, multiple orphan closing tags, and unclosed tails
        self.assertEqual(local_llm.strip_thinking("<THINK>draft {\"stated\":\"stated\"}</THINK>{\"stated\":\"not_stated\"}"),
                         '{"stated":"not_stated"}')
        self.assertEqual(local_llm.strip_thinking("<thought>scratch</thought>\n{\"stated\":\"not_stated\"}"),
                         '{"stated":"not_stated"}')
        self.assertEqual(local_llm.strip_thinking("a</think>b</think>{\"stated\":\"not_stated\"}"),
                         '{"stated":"not_stated"}')
        self.assertEqual(local_llm.strip_thinking("scratch</THOUGHT>DONE"), "DONE")
        self.assertEqual(local_llm.strip_thinking('<think>consider {"stated":"stated"}\nRELEASE: bad'), "")
        self.assertEqual(local_llm.strip_thinking('prefix <thought>truncated {"a": 1}'), "prefix")
        self.assertEqual(local_llm.extract_json_object('x {"id": "MONDO:1"} y'), {"id": "MONDO:1"})
        self.assertEqual(local_llm.extract_json_object('note {not json} then {"a": 1} and {"b": 2}'), {"a": 1})
        self.assertEqual(local_llm.extract_json_object('prose {x}\n```json\n{"stated": "not_stated"}\n```\ntrailing }'),
                         {"stated": "not_stated"})
        self.assertIsNone(local_llm.extract_json_object("no json here"))

    def test_http_json_wraps_http_exception_as_local_server_error(self):
        class BrokenResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                raise http.client.IncompleteRead(b"partial")

        class BrokenOpener:
            def open(self, req, timeout=None):
                return BrokenResp()

        with mock.patch.object(local_llm, "_opener", return_value=BrokenOpener()):
            with self.assertRaises(local_llm.LocalServerError):
                local_llm.http_json("http://127.0.0.1:8000/v1/models")

    def test_server_settings_rejects_bare_string_launch(self):
        with self.assertRaises(local_llm.LocalServerError):
            local_llm.server_settings({"local_servers": {"lmstudio": {"launch": "llama-server -m foo"}}}, "lmstudio")

    def test_schema_section(self):
        with open(os.path.join(ROOT, ".agents", "skills", "raredx-worker", "references", "unit-schemas.md"),
                  encoding="utf-8") as f:
            text = f.read()
        for kind in local_llm.KINDS:
            sec = local_llm.schema_section(text, kind)
            self.assertIn(f"`{kind.upper()}`", sec.splitlines()[0], kind)
            self.assertNotIn("\n## ", sec)

    def test_build_unit_prompt(self):
        p = local_llm.build_unit_prompt("U-1", "read", "hard", "UNIT TEXT", "PAPER TEXT", "", "SCHEMA")
        self.assertLess(p.index("UNIT TEXT"), p.index("PAPER TEXT"))
        self.assertIn("SCHEMA", p)
        p = local_llm.build_unit_prompt("U-1", "link", "", "UNIT", "", '{"candidates": []}')
        self.assertIn("LINK CANDIDATES", p)


class TestRouting(unittest.TestCase):
    CFG = {
        "cli_backend": "mtplx",
        "cli_routing": {"extract": {"model": "claude-sonnet-5-5", "effort": "medium"}},
        "local_servers": {"lmstudio": {"base_url": "http://127.0.0.1:1234/v1/", "model": "qwen/qwen3.6-27b"},
                          "mtplx": {"pnp_model": "qwen3.8-27b"}},
        "cli_routing_mtplx": {"read": {"effort": "high"}},
    }

    def test_local_routes_never_take_claude_routes(self):
        r = run_raredx_cli.routing_for_backend(self.CFG, "mtplx")
        self.assertEqual(r["extract"], {"model": "mtplx", "effort": "", "pnp_model": "qwen3.8-27b"})
        self.assertEqual(r["read"]["effort"], "high")
        r = run_raredx_cli.routing_for_backend(self.CFG, "lmstudio")
        self.assertEqual(r["verify"]["model"], "qwen/qwen3.6-27b")
        self.assertEqual(local_llm.server_settings(self.CFG, "lmstudio")["base_url"], "http://127.0.0.1:1234/v1")

    def test_resolve_local_route(self):
        r = run_raredx_cli.routing_for_backend(self.CFG, "mtplx")
        self.assertEqual(local_llm.resolve_local_route(r, "extract", "", "", "mtplx-qwen38-27b-optimized-speed"),
                         ("mtplx", "default", "qwen3.8-27b"))
        self.assertEqual(local_llm.resolve_local_route(r, "read", "", "", ""), ("mtplx", "high", "qwen3.8-27b"))
        r = run_raredx_cli.routing_for_backend(self.CFG, "lmstudio")
        self.assertEqual(local_llm.resolve_local_route(r, "extract", "", "low", ""),
                         ("qwen/qwen3.6-27b", "low", "qwen3.6-27b"))
        self.assertEqual(local_llm.resolve_local_route(r, "extract", "google/gemma-4-31b", "", ""),
                         ("google/gemma-4-31b", "default", "gemma-4-31b"))
        bare = local_llm.local_routing({}, "mtplx")
        self.assertEqual(local_llm.resolve_local_route(bare, "extract", "", "", "mtplx-qwen38-27b-bare-speed")[2],
                         "qwen38-27b-bare-speed")
        self.assertEqual(local_llm.resolve_local_route(bare, "extract", "", "", "")[2], "unknown")
        lm = local_llm.local_routing({}, "lmstudio")
        self.assertEqual(local_llm.resolve_local_route(lm, "read", "", "", "qwen/qwen3.6-27b"),
                         ("qwen/qwen3.6-27b", "default", "qwen3.6-27b"))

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
        # LM Studio REST API returns 200 with 0 loaded models: must return "" instead of unloaded model from /v1/models
        srv = FakeServer(models=["downloaded-but-unloaded"],
                         lmstudio_models=[{"id": "downloaded-but-unloaded", "type": "llm", "state": "not-loaded"}])
        try:
            self.assertEqual(local_llm.detect_served_model("lmstudio", srv.base_url), "")
        finally:
            srv.close()
        with self.assertRaises(local_llm.LocalServerError):
            local_llm.detect_served_model("mtplx", "http://127.0.0.1:9/v1", timeout=2)

    def test_loopback_skips_proxy(self):
        self.assertTrue(local_llm._is_loopback("http://127.0.0.1:8000/v1"))
        self.assertTrue(local_llm._is_loopback("http://localhost:1234/v1"))
        self.assertTrue(local_llm._is_loopback("http://[::1]:1234/v1"))
        self.assertFalse(local_llm._is_loopback("http://192.168.1.20:1234/v1"))


class TestRunnerWithLocalServer(unittest.TestCase):
    """run_raredx_cli.main() end to end on the mtplx backend, with the helper (and so the desk) faked."""

    def run_main(self, replies, argv, models=("mtplx-qwen38-27b-optimized-speed",), cfg_extra=None, lmstudio_models=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rx = tmp.name
        srv = FakeServer(replies, models=list(models), lmstudio_models=lmstudio_models)
        self.addCleanup(srv.close)
        cfg = {"owner_approved": True, "max_units_per_run": 1, "cli_backend": "mtplx",
               "local_servers": {"mtplx": {"base_url": srv.base_url}, "lmstudio": {"base_url": srv.base_url}}}
        cfg.update(cfg_extra or {})
        calls = []

        def fake_helper(args, echo=False):
            calls.append(list(args))
            out, rc = "", 0
            if args[0] == "next":
                if not any(c[0] == "next" for c in calls[:-1]):
                    with open(os.path.join(rx, "U-1.json"), "w") as f:
                        json.dump({"gap": {"kind": "verify"}, "lease": {"terms": {"level": "solid", "points": 2}}}, f)
                    out = "NEXT_UNIT U-1 verify\n"
            elif args[0] == "show":
                out = "VERIFY U-1\n[s1] Drug X improved symptoms in patients with disease Y.\n"
            elif args[0] == "build-answer":
                rc = 0 if "relation" in load(args[2]) else 1
                out = "OK: ready to submit" if rc == 0 else ""
            elif args[0] in ("submit", "release"):
                os.remove(os.path.join(rx, "U-1.json"))
            return subprocess.CompletedProcess(args, rc, out, "" if rc == 0 else "BUILD ERROR: relation missing")

        with mock.patch.object(run_raredx_cli, "RX_DIR", rx), \
                mock.patch.object(run_raredx_cli, "load_config", lambda: cfg), \
                mock.patch.object(run_raredx_cli, "run_helper", fake_helper), \
                mock.patch.object(run_raredx_cli.subprocess, "run",
                                  lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")), \
                mock.patch.object(sys, "argv", ["run_raredx_cli.py"] + argv), \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            rc = run_raredx_cli.main()
        return rc, calls, srv

    def test_verify_unit_is_solved_and_submitted(self):
        draft = {"relation": "improves", "evidence": [{"sid": "s1", "quote": "Drug X improved symptoms"}]}
        rc, calls, srv = self.run_main([reply(tool_calls=[call("build_answer", {"draft": draft})]), reply("DONE")], [])
        self.assertEqual(rc, 0)
        submit = [c for c in calls if c[0] == "submit"]
        self.assertEqual(len(submit), 1)
        self.assertEqual(submit[0][submit[0].index("--model") + 1], "qwen38-27b-optimized-speed")
        self.assertIn("Drug X improved symptoms", srv.requests[0]["messages"][1]["content"])
        self.assertIn("VERIFY", srv.requests[0]["messages"][1]["content"])  # its schema section
        self.assertIn("lookup", srv.requests[0]["messages"][0]["content"])  # the local runner note
        self.assertNotIn("release", [c[0] for c in calls])

    def test_refusal_gets_one_repair_turn_then_release(self):
        bad = {"verdicts": []}
        replies = [reply(tool_calls=[call("build_answer", {"draft": bad})]), reply("DONE"), reply("DONE"), reply("DONE"),
                   reply("DONE"), reply("DONE"), reply("DONE")]
        rc, calls, srv = self.run_main(replies, ["--model", "qwen/qwen3.8-27b"])
        self.assertEqual(rc, 0)
        rel = [c for c in calls if c[0] == "release"]
        self.assertEqual(len(rel), 1)
        self.assertEqual(rel[0][rel[0].index("--model") + 1], "qwen3.8-27b")  # --model names the reader
        self.assertEqual(srv.requests[0]["model"], "qwen/qwen3.8-27b")

    def test_two_loaded_models_need_a_name(self):
        lm = [{"id": "phonon-40m-multilingual", "type": "llm", "state": "loaded"},
              {"id": "qwen/qwen4-35b-a3b", "type": "llm", "state": "loaded"}]
        rc, calls, srv = self.run_main([], ["--backend", "lmstudio"], lmstudio_models=lm,
                                       cfg_extra={"cli_backend": "lmstudio"})
        self.assertEqual((rc, calls), (1, []))
        draft = {"relation": "improves", "evidence": [{"sid": "s1", "quote": "Drug X improved symptoms"}]}
        rc, calls, srv = self.run_main([reply(tool_calls=[call("build_answer", {"draft": draft})]), reply("DONE")],
                                       ["--backend", "lmstudio", "--model", "qwen/qwen4-35b-a3b"], lmstudio_models=lm,
                                       cfg_extra={"cli_backend": "lmstudio"})
        self.assertEqual(rc, 0)
        submit = [c for c in calls if c[0] == "submit"][0]
        self.assertEqual(submit[submit.index("--model") + 1], "qwen4-35b-a3b")
        self.assertEqual(srv.requests[0]["model"], "qwen/qwen4-35b-a3b")

    def test_server_down_stops_before_any_desk_request(self):
        cfg = {"local_servers": {"mtplx": {"base_url": "http://127.0.0.1:9/v1"}}}
        rc, calls, _ = self.run_main([], [], cfg_extra=cfg)
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])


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
