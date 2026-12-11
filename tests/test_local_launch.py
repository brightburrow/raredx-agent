"""The runner starts a local model server itself when local_servers.<backend>.launch is set (offline, loopback only)."""

import os
import socket
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import local_llm  # noqa: E402
import run_og_claims  # noqa: E402

FAKE_SERVER = textwrap.dedent("""
    import json, sys, time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    port, delay = int(sys.argv[1]), float(sys.argv[2])
    time.sleep(delay)  # "loading the model"
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def do_GET(self):
            body = json.dumps({"data": [{"id": "qwen/qwen4-35b-a3b"}]}).encode()
            self.send_response(200 if self.path == "/v1/models" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    HTTPServer(("127.0.0.1", port), H).serve_forever()
""")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestLaunch(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.script = os.path.join(self.td.name, "fake_server.py")
        with open(self.script, "w") as f:
            f.write(FAKE_SERVER)
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}/v1"
        self.log = os.path.join(self.td.name, "server.log")

    def tearDown(self):
        self.td.cleanup()

    def settings(self, launch, wait=20):
        return {"base_url": self.base, "api_key_env": "", "launch": launch, "launch_wait_s": wait}

    def test_starts_waits_and_stops(self):
        srv = local_llm.ensure_server(self.settings([sys.executable, self.script, str(self.port), "1"]), self.log,
                                      log=lambda *_: None)
        try:
            self.assertIsNotNone(srv)
            self.assertTrue(local_llm.server_up(self.base))
        finally:
            srv.stop()
        self.assertIsNotNone(srv.proc.poll())
        self.assertFalse(local_llm.server_up(self.base))

    def test_running_server_is_used_not_started(self):
        srv = local_llm.ensure_server(self.settings([sys.executable, self.script, str(self.port), "0"]), self.log,
                                      log=lambda *_: None)
        try:
            again = local_llm.ensure_server(self.settings(["/no/such/binary"]), self.log, log=lambda *_: None)
            self.assertIsNone(again)
        finally:
            srv.stop()

    def test_no_launch_command_leaves_it_to_the_user(self):
        self.assertIsNone(local_llm.ensure_server(self.settings([]), self.log, log=lambda *_: None))

    def test_server_that_exits_is_reported(self):
        with self.assertRaises(local_llm.LocalServerError) as cm:
            local_llm.ensure_server(self.settings([sys.executable, "-c", "raise SystemExit(3)"]), self.log,
                                    log=lambda *_: None)
        self.assertIn("exited with code 3", str(cm.exception))

    def test_lmstudio_llama_server_is_found(self):
        home = self.td.name
        old = os.path.join(home, ".lmstudio", "extensions", "backends", "llama.cpp-mac-arm64-2.80.0", "llama-server")
        new = os.path.join(home, ".lmstudio", "extensions", "backends", "llama.cpp-mac-arm64-2.86.1", "llama-server")
        for i, p in enumerate((old, new)):
            os.makedirs(os.path.dirname(p))
            with open(p, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)
            os.utime(p, (1000 + i, 1000 + i))
        argv = local_llm.launch_argv({"launch": ["{lmstudio_llama_server}", "-m", "~/m.gguf", "--port", "1235"]}, home)
        self.assertEqual(argv[0], new)
        self.assertEqual(argv[2], os.path.expanduser("~/m.gguf"))
        with self.assertRaises(local_llm.LocalServerError):
            local_llm.launch_argv({"launch": ["{lmstudio_llama_server}"]}, os.path.join(home, "nobody"))

    def test_runner_stops_before_any_task_when_the_launch_fails(self):
        cfg = {"owner_approved": True, "local_servers": {"lmstudio": {
            "base_url": self.base, "launch": [sys.executable, "-c", "raise SystemExit(1)"], "launch_wait_s": 10}}}
        with mock.patch.object(run_og_claims, "load_config", lambda path="": cfg), \
                mock.patch.object(run_og_claims, "take_next", side_effect=AssertionError("took a task")), \
                mock.patch.object(run_og_claims, "WORKSPACE", self.td.name):
            rc = run_og_claims.main(["--backend", "lmstudio", "--max-units", "1", "--allow-sleep"])
        self.assertEqual(rc, 4)


if __name__ == "__main__":
    unittest.main()
