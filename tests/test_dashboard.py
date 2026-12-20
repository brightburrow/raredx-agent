import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import dashboard  # noqa: E402
import run_raredx_cli  # noqa: E402

ROWS = [
    {"at": "2026-12-03T04:39:32Z", "unit": "U-1", "kind": "read", "level": "hard", "points": 10,
     "model": "claude-opus-5-5", "action": "submitted", "reason": "",
     "usage": {"input_tokens": 100, "cache_read_tokens": 1000, "output_tokens": 50, "total_tokens": 1150,
               "cost_usd": 0.40, "num_turns": 9}},
    {"at": "2026-12-03T04:40:00Z", "unit": "U-2", "kind": "link", "level": "warmup", "points": 1,
     "model": "claude-haiku-5-5", "action": "submitted", "reason": "link_fast_label"},
    {"at": "2026-12-03T04:41:00Z", "unit": "U-3", "kind": "read", "level": "hard", "points": 10,
     "model": "claude-opus-5-5", "action": "released", "reason": "ERROR:limit",
     "usage": {"input_tokens": 10, "cache_read_tokens": 0, "output_tokens": 5, "cost_usd": 0.10}},
]


class TestSummary(unittest.TestCase):
    def test_unit_rows_newest_first_and_flat(self):
        rows = dashboard.unit_rows(ROWS)
        self.assertEqual([r["unit"] for r in rows], ["U-3", "U-2", "U-1"])
        self.assertEqual(rows[0]["total_tokens"], 15)  # computed when total_tokens is absent
        self.assertIsNone(rows[1]["cost_usd"])          # no usage: no cost, not $0
        self.assertEqual(rows[2]["turns"], 9)

    def test_summarize(self):
        s = dashboard.summarize(ROWS)
        self.assertEqual(s["submitted"], 2)
        self.assertEqual(s["released"], 1)
        self.assertAlmostEqual(s["cost_usd"], 0.5)
        self.assertAlmostEqual(s["cost_per_submitted_usd"], 0.25)
        self.assertEqual(s["tokens"], 1165)
        self.assertEqual(s["by_kind"]["read"], {"units": 2, "submitted": 1, "cost_usd": 0.5, "tokens": 1165})
        self.assertEqual(s["points_sent"], 11)
        self.assertEqual(s["priced_submitted"], 2)
        self.assertEqual(s["free_submitted"], 0)
        # Adding free local Qwen units keeps priced-model average distinct from global average
        mixed = ROWS + [{"at": "2026-12-13T00:00:00Z", "unit": "U-4", "kind": "claim", "level": "2", "points": 3,
                         "model": "qwen4-35b-a3b", "action": "submitted", "reason": "stated/causes/positive",
                         "usage": {"input_tokens": 500, "output_tokens": 100, "total_tokens": 600, "cost_usd": 0.0}}]
        sm = dashboard.summarize(mixed)
        self.assertEqual((sm["priced_submitted"], sm["free_submitted"]), (2, 1))
        self.assertAlmostEqual(sm["cost_per_priced_submitted_usd"], 0.25)
        self.assertIn("qwen4-35b-a3b", sm["by_model"])

    def test_read_run_log_skips_bad_lines(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "run_log.jsonl")
            with open(p, "w") as f:
                f.write(json.dumps(ROWS[0]) + "\nnot json\n\n[1]\n")
            self.assertEqual(len(dashboard.read_run_log(p)), 1)


class TestBuildCommand(unittest.TestCase):
    def test_defaults_to_config_cap(self):
        cmd = dashboard.build_command({}, 5)
        self.assertEqual(cmd[3:], ["--max-units", "5"])

    def test_all_options(self):
        cmd = dashboard.build_command({"max_units": "3", "backend": "claude", "model": "sonnet", "effort": "high"}, 5)
        self.assertTrue(cmd[2].endswith("run_og_claims.py"))
        self.assertEqual(cmd[3:], ["--max-units", "3", "--backend", "claude", "--model", "sonnet", "--effort", "high"])

    def test_gemini_and_local_backends(self):
        self.assertEqual(dashboard.build_command({"backend": "agy"}, 5)[3:], ["--max-units", "5", "--backend", "agy"])
        self.assertEqual(dashboard.build_command({"backend": "agy", "model": "gemini-4-hydrogen", "effort": "medium"}, 5)[3:],
                         ["--max-units", "5", "--backend", "agy", "--model", "gemini-4-hydrogen", "--effort", "medium"])
        self.assertEqual(dashboard.build_command({"backend": "lmstudio", "effort": "xhigh", "max_units": 500}, 5)[3:],
                         ["--max-units", "500", "--backend", "lmstudio", "--effort", "xhigh"])
        self.assertEqual(dashboard.build_command({"kinds": ["claim", "paper"]}, 5)[3:],
                         ["--max-units", "5", "--kind", "claim,paper"])
        self.assertEqual(dashboard.build_command({"kinds": ["claim", "recheck", "paper", "counter"]}, 5)[3:],
                         ["--max-units", "5"])
        for b in ("agy", "lmstudio", "mtplx"):
            with self.assertRaises(ValueError):
                dashboard.build_command({"backend": b, "model": "sonnet"}, 5)
        with self.assertRaises(ValueError):  # the config's backend counts when the form leaves it empty
            dashboard.build_command({"model": "sonnet"}, 5, cfg_backend="agy")

    def test_new_run_options(self):
        cmd = dashboard.build_command({
            "until_stop": True,
            "backend": "lmstudio",
            "board_priority": True,
            "skip_switched_off": True,
            "no_note": True,
            "workers": 3,
        }, 5)
        self.assertEqual(cmd[3:], [
            "--until-stop", "--backend", "lmstudio",
            "--board-priority", "--skip-switched-off", "--no-note", "--workers", "3",
        ])
        # workers=1 is the default and omitted cleanly
        cmd1 = dashboard.build_command({"max_units": 10, "workers": 1, "board_priority": True}, 5)
        self.assertEqual(cmd1[3:], ["--max-units", "10", "--board-priority"])

    def test_old_desk_fields_are_not_passed(self):
        cmd = dashboard.build_command({"kind": "read", "level": "hard", "archive": True}, 5)
        self.assertEqual(cmd[3:], ["--max-units", "5"])

    def test_rejects_bad_input(self):
        for bad in ({"max_units": 0}, {"max_units": 501}, {"max_units": "x"}, {"max_units": True},
                    {"backend": "gemini; rm"}, {"model": "opus; rm -rf /"}, {"effort": "max"},
                    {"kinds": ["hunt"]}, {"workers": 0}, {"workers": 17}, {"workers": "two"}, {"workers": True}):
            with self.assertRaises(ValueError, msg=bad):
                dashboard.build_command(bad, 5)

    def test_config_view_and_route_pnp_model_per_backend(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "owner_approved": True,
                    "max_units_per_run": 15,
                    "og_backend": "lmstudio",
                    "omit_note": True,
                    "local_servers": {
                        "lmstudio": {
                            "base_url": "http://127.0.0.1:8083/v1",
                            "model": "muse-glimmer-1.5-q4-dflash2",
                            "pnp_model": "muse-glimmer-1.5-q4-med",
                            "effort": "medium",
                        }
                    },
                }, f)
            saved = dashboard.CONFIG_PATH
            try:
                dashboard.CONFIG_PATH = cfg_path
                view = dashboard.config_view()
                self.assertEqual(view["backend"], "lmstudio")
                self.assertTrue(view["omit_note"])
                self.assertEqual(view["all_routes"]["lmstudio"]["pnp_model"], "muse-glimmer-1.5-q4-med")
                self.assertIn("claude", view["all_routes"])
                self.assertIn("gemini-handoff", view["all_routes"])
                self.assertEqual(dashboard.route_pnp_model(backend="lmstudio"), "muse-glimmer-1.5-q4-med")
                self.assertEqual(dashboard.route_pnp_model(backend="claude"), "claude-sonnet-5-5")
            finally:
                dashboard.CONFIG_PATH = saved


class TestReadLog(unittest.TestCase):
    def test_only_files_under_runs_dir(self):
        self.assertEqual(dashboard.read_log("../../rare-diseases/.pnp/key", 0)["text"], "")
        self.assertEqual(dashboard.read_log("state/config.json", 0)["text"], "")


class TestStopFile(unittest.TestCase):
    def test_stop_requested_consumes_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "stop_requested")
            self.assertFalse(run_raredx_cli.stop_requested(p))
            open(p, "w").close()
            self.assertTrue(run_raredx_cli.stop_requested(p))
            self.assertFalse(os.path.exists(p))


class TestHttpGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.saved = (dashboard.RUN_LOG, dashboard.RUNS_INDEX, dashboard.RUNS_DIR)
        dashboard.RUN_LOG = os.path.join(cls.tmp.name, "run_log.jsonl")
        dashboard.RUNS_INDEX = os.path.join(cls.tmp.name, "runs.json")
        dashboard.RUNS_DIR = os.path.join(cls.tmp.name, "runs")
        with open(dashboard.RUN_LOG, "w") as f:
            for r in ROWS:
                f.write(json.dumps(r) + "\n")
        dashboard.Handler.runner = dashboard.Runner()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        cls.port = cls.httpd.server_address[1]
        dashboard.Handler.port = cls.port
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        dashboard.RUN_LOG, dashboard.RUNS_INDEX, dashboard.RUNS_DIR = cls.saved
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def test_units_endpoint(self):
        status, data = self.req("GET", "/api/units")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["summary"]["submitted"], 2)

    def test_page_served(self):
        status, data = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>raredx Runner</title>", data)

    def test_foreign_host_refused(self):
        status, _ = self.req("GET", "/api/units", headers={"Host": "evil.example:80"})
        self.assertEqual(status, 403)

    def test_cross_site_post_refused(self):
        status, _ = self.req("POST", "/api/start", body=b"{}",
                             headers={"Content-Type": "application/json", "Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_form_post_refused(self):
        status, _ = self.req("POST", "/api/start", body=b"max_units=5",
                             headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 415)

    def test_stop_when_idle(self):
        status, data = self.req("POST", "/api/stop", body=b'{"mode":"now"}',
                                headers={"Content-Type": "application/json"})
        self.assertEqual(status, 409)
        self.assertIn("Nothing is running", json.loads(data)["error"])


if __name__ == "__main__":
    unittest.main()
