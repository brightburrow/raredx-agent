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
        old = os.path.join(home, ".lmstudio", "extensions", "backends", "llama.cpp-mac-arm64-2.71.0", "llama-server")
        mid = os.path.join(home, ".lmstudio", "extensions", "backends", "llama.cpp-mac-arm64-2.86.1", "llama-server")
        new = os.path.join(home, ".lmstudio", "extensions", "backends", "llama.cpp-mac-arm64-2.100.0", "llama-server")
        for p in (old, mid, new):
            os.makedirs(os.path.dirname(p))
            with open(p, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)
            # Identical epoch mtimes, matching how LM Studio unpacks backend archives
            os.utime(p, (0, 0))
        argv = local_llm.launch_argv(
            {"launch": ["{lmstudio_llama_server}", "-m", "~/m.gguf", "--model=~/models/x.gguf", "--port", "1235"]}, home
        )
        self.assertEqual(argv[0], new)
        self.assertEqual(argv[2], os.path.expanduser("~/m.gguf"))
        self.assertEqual(argv[3], "--model=" + os.path.expanduser("~/models/x.gguf"))
        with self.assertRaises(local_llm.LocalServerError):
            local_llm.launch_argv({"launch": ["{lmstudio_llama_server}"]}, os.path.join(home, "nobody"))
        with self.assertRaises(local_llm.LocalServerError):
            local_llm.launch_argv({"launch": "llama-server -m foo"}, home)

    def test_runner_stops_before_any_task_when_the_launch_fails(self):
        cfg = {"owner_approved": True, "local_servers": {"lmstudio": {
            "base_url": self.base, "launch": [sys.executable, "-c", "raise SystemExit(1)"], "launch_wait_s": 10}}}
        with mock.patch.object(run_og_claims, "load_config", lambda path="": cfg), \
                mock.patch.object(run_og_claims, "take_next", side_effect=AssertionError("took a task")), \
                mock.patch.object(run_og_claims, "WORKSPACE", self.td.name):
            rc = run_og_claims.main(["--backend", "lmstudio", "--max-units", "1", "--allow-sleep"])
        self.assertEqual(rc, 4)

    def test_sigterm_stops_the_managed_local_server(self):
        import json
        import signal
        import subprocess
        import time
        cfg_path = os.path.join(self.td.name, "config.json")
        ready_path = os.path.join(self.td.name, "entered_run")
        with open(cfg_path, "w") as f:
            json.dump({"owner_approved": True, "local_servers": {"lmstudio": {
                "base_url": self.base,
                "launch": [sys.executable, self.script, str(self.port), "0"],
                "launch_wait_s": 20,
            }}}, f)
        driver = textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {os.path.join(ROOT, "scripts")!r})
            import run_og_claims
            run_og_claims.WORKSPACE = {self.td.name!r}
            def slow_run(*a, **kw):
                open({ready_path!r}, "w").write("ready")
                time.sleep(60)
                return 0
            run_og_claims.run = slow_run
            sys.exit(run_og_claims.main(["--backend", "lmstudio", "--config", {cfg_path!r}, "--allow-sleep"]))
        """)
        proc = subprocess.Popen([sys.executable, "-c", driver], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not os.path.exists(ready_path):
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f"runner exited early ({proc.returncode}): {out!r} {err!r}")
                time.sleep(0.05)
            self.assertTrue(os.path.exists(ready_path), "runner never entered run()")
            self.assertTrue(local_llm.server_up(self.base), "managed server was not started")
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=10)
            self.assertEqual(rc, 128 + signal.SIGTERM)
            self.assertFalse(local_llm.server_up(self.base), "managed server was left running after SIGTERM")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def test_run_lock_blocks_concurrent_runs_and_detach(self):
        import io
        from contextlib import redirect_stderr
        cfg = {"owner_approved": True, "local_servers": {"lmstudio": {"base_url": self.base}}}
        with mock.patch.object(run_og_claims, "WORKSPACE", self.td.name), \
             mock.patch.object(run_og_claims, "load_config", lambda path="": cfg), \
             mock.patch.object(run_og_claims, "run", side_effect=AssertionError("ran while locked")):
            lock = run_og_claims.acquire_run_lock()
            try:
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = run_og_claims.main(["--backend", "lmstudio", "--no-launch", "--allow-sleep"])
                self.assertEqual(rc, 2)
                self.assertIn("Another run is already active", err.getvalue())
                err2 = io.StringIO()
                with redirect_stderr(err2):
                    rc2 = run_og_claims.detach(["--backend", "lmstudio"])
                self.assertEqual(rc2, 2)
                self.assertIn("Another run is already active", err2.getvalue())
            finally:
                lock.release()
            # After release, acquiring succeeds again
            lock2 = run_og_claims.acquire_run_lock()
            lock2.release()


if __name__ == "__main__":
    unittest.main()


class TestDetach(unittest.TestCase):
    def test_plist_runs_once_and_is_never_restarted(self):
        cmd = run_og_claims.detach_command(["--backend", "lmstudio", "--max-units", "175"])
        self.assertEqual(cmd[-4:], ["--backend", "lmstudio", "--max-units", "175"])
        self.assertNotIn("--detach", cmd)
        p = run_og_claims.detach_plist(cmd, "/tmp/x.log", {"PATH": "/usr/bin:/a", "HOME": "/h", "SECRET": "s"})
        self.assertTrue(p["RunAtLoad"])
        self.assertFalse(p["KeepAlive"])
        self.assertEqual(p["ProcessType"], "Standard")
        self.assertEqual(p["Label"], run_og_claims.DETACH_LABEL)
        self.assertEqual(p["EnvironmentVariables"], {"PATH": "/usr/bin:/a", "HOME": "/h"})

    def test_detach_passes_the_other_arguments_on(self):
        with mock.patch.object(run_og_claims, "load_config", return_value={"owner_approved": True}), \
             mock.patch.object(run_og_claims, "detach", return_value=0) as d, \
             mock.patch.object(run_og_claims, "run") as r:
            rc = run_og_claims.main(["--backend", "lmstudio", "--detach", "--max-units", "7"])
        self.assertEqual(rc, 0)
        d.assert_called_once_with(["--backend", "lmstudio", "--max-units", "7"])
        r.assert_not_called()

    def test_detach_still_needs_owner_approval(self):
        with mock.patch.object(run_og_claims, "load_config", return_value={"owner_approved": False}), \
             mock.patch.object(run_og_claims, "detach") as d:
            self.assertEqual(run_og_claims.main(["--detach"]), 2)
        d.assert_not_called()

    def test_detached_child_outlives_its_parent_session(self):
        if sys.platform == "darwin":
            self.skipTest("launchd path; the new-session path is tested off macOS")
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(run_og_claims, "WORKSPACE", d), \
             mock.patch.object(run_og_claims, "detach_command",
                               return_value=[sys.executable, "-c", "import os; print(os.getsid(0))"]):
            self.assertEqual(run_og_claims.detach([]), 0)
            import glob
            import time
            log = glob.glob(os.path.join(d, "state", "og-run-*.log"))[0]
            for _ in range(50):
                if open(log).read().strip():
                    break
                time.sleep(0.1)
            self.assertNotEqual(int(open(log).read().strip()), os.getsid(0))

    def test_stop_writes_the_stop_file(self):
        with tempfile.TemporaryDirectory() as d:
            stop = os.path.join(d, "state", "stop_requested")
            with mock.patch.object(run_og_claims, "STOP_FILE", stop):
                self.assertEqual(run_og_claims.main(["--stop"]), 0)
            self.assertTrue(os.path.exists(stop))
