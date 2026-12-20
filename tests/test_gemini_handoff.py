"""Tests for the optional gemini-handoff backend and opt-in runner flags (--board-priority, --skip-switched-off, --workers)."""

import argparse
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
sys.path.insert(0, HERE)

import dashboard  # noqa: E402
import gemini_handoff_cli as gh  # noqa: E402
import helper  # noqa: E402
import og_desk  # noqa: E402
import run_og_claims as roc  # noqa: E402
from test_og_claim import GOOD, StateCase, TASK, make_take  # noqa: E402


class TestGeminiHandoffAdapter(unittest.TestCase):
    def test_route_normalization_and_defaults(self):
        r = gh.normalize_route()
        self.assertEqual((r["model"], r["web_model"], r["effort"], r["mode"], r["pnp_model"]),
                         ("gemini-4-hydrogen", "Hydrogen", "medium", "chat", "gemini-4-hydrogen-medium"))
        r2 = gh.normalize_route("gemini-4-hydrogen-low", "", "chat")
        self.assertEqual((r2["model"], r2["web_model"], r2["effort"], r2["pnp_model"]),
                         ("gemini-4-hydrogen", "Hydrogen", "low", "gemini-4-hydrogen-low"))
        r3 = gh.normalize_route("Neon", "high", "task")
        self.assertEqual((r3["model"], r3["web_model"], r3["effort"], r3["mode"], r3["pnp_model"]),
                         ("gemini-4-neon", "Neon", "", "task", "gemini-4-neon"))
        r4 = gh.normalize_route("Neon", "high", "chat")
        self.assertEqual((r4["model"], r4["web_model"], r4["effort"], r4["mode"], r4["pnp_model"]),
                         ("gemini-4-neon", "Neon", "high", "chat", "gemini-4-neon-high"))
        with self.assertRaises(ValueError):
            gh.normalize_route("gemini-4-hydrogen", "xhigh", "chat")
        with self.assertRaises(ValueError):
            gh.normalize_route("gemini-4-hydrogen-xhigh", "", "chat")
        self.assertEqual(roc.claim_route({}, "gemini-handoff")["pnp_model"], "gemini-4-hydrogen-medium")

    def test_discovery_reads_skill_manifest_and_returns_empty_when_missing(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"AGY_GEMINI_HANDOFF_CLI": "", "PATH": ""}):
            self.assertEqual(gh.find_gemini_handoff(home=home), "")
            cli = os.path.join(home, "custom", "gemini_handoff.py")
            os.makedirs(os.path.dirname(cli))
            with open(cli, "w", encoding="utf-8") as f:
                f.write("#!/usr/bin/env python3\n")
            skill_dir = os.path.join(home, ".agents", "skills", "gemini-handoff")
            os.makedirs(skill_dir)
            with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as f:
                f.write(f"- **Local CLI:** `{cli}`\n")
            self.assertEqual(gh.find_gemini_handoff(home=home), cli)

    def test_missing_skill_exits_cleanly_before_taking_task(self):
        with mock.patch.object(gh, "find_gemini_handoff", return_value=""):
            args = argparse.Namespace(gemini_handoff_bin="", no_launch=False, model="", effort="",
                                      timeout="5m", claude_bin="", agy_bin="", handoff_mode="")
            with self.assertRaises(SystemExit) as cm:
                roc.preflight_handoff(args, {})
            self.assertIn("No task was taken", str(cm.exception))

    def test_build_ask_cmd_enforces_fail_closed_root_and_flags(self):
        cmd = gh.build_ask_cmd("/tmp/gemini_handoff.py", "/tmp/work/prompt.md", "/tmp/work",
                               "raredx:abc:1", "Hydrogen", "medium", "chat", 240, new_tab=True, port=9223)
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(cmd[cmd.index("--allowed-root") + 1], "/tmp/work")
        self.assertEqual(cmd[cmd.index("--prompt-file") + 1], "/tmp/work/prompt.md")
        self.assertEqual(cmd[cmd.index("--model") + 1], "Hydrogen")
        self.assertEqual(cmd[cmd.index("--thinking") + 1], "medium")
        self.assertEqual(cmd[cmd.index("--mode") + 1], "chat")
        self.assertIn("--new-tab", cmd)
        self.assertIn("--no-notify", cmd)
        self.assertIn("--json", cmd)
        cmd_task = gh.build_ask_cmd("/tmp/gemini_handoff.py", "/tmp/work/prompt.md", "/tmp/work",
                                    "raredx:abc:1", "Neon", "high", "task", 240)
        self.assertNotIn("--thinking", cmd_task)

    def test_invoke_handles_ok_human_gate_and_rate_limit(self):
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "fake_handoff.py")
            with open(fake, "w", encoding="utf-8") as f:
                f.write(
                    "import json, os, sys\n"
                    "p = sys.argv[sys.argv.index('--prompt-file') + 1]\n"
                    "root = sys.argv[sys.argv.index('--allowed-root') + 1]\n"
                    "assert os.path.isabs(p) and os.path.isabs(root), (p, root)\n"
                    "txt = open(p, encoding='utf-8').read()\n"
                    "if 'CAPTCHA' in txt:\n"
                    "    print(json.dumps({'ok': False, 'error': 'captcha needed'})); sys.exit(10)\n"
                    "if 'LIMIT' in txt:\n"
                    "    print(json.dumps({'ok': False, 'error': 'rate limit'})); sys.exit(12)\n"
                    "if 'SECRET' in txt:\n"
                    "    print(json.dumps({'ok': False, 'error': 'prompt contained secret'})); sys.exit(15)\n"
                    "print(json.dumps({'ok': True, 'reply': '{\"stated\":\"not_stated\"}', 'tab_id': 'T1', 'active_model': 'Hydrogen'}))\n"
                )
            route = gh.normalize_route("gemini-4-hydrogen", "medium", "chat")
            cwd = os.path.join(d, "run")
            st, rep, usage, meta = gh.invoke_handoff(fake, "hello", cwd, "raredx:1", route, 30, first=True)
            self.assertEqual((st, rep, meta["tab_id"]), ("SUCCESS", '{"stated":"not_stated"}', "T1"))
            self.assertEqual(usage["models"], ["gemini-4-hydrogen-medium"])
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(cwd, "prompt.md")).st_mode), 0o600)
            st2, err2, _, _ = gh.invoke_handoff(fake, "CAPTCHA", cwd, "raredx:1", route, 30, first=True)
            self.assertEqual(st2, "HUMAN_GATE")
            self.assertIn("captcha", err2)
            st3, err3, _, _ = gh.invoke_handoff(fake, "LIMIT", cwd, "raredx:1", route, 30, first=True)
            self.assertEqual(st3, "RATE_LIMIT")
            self.assertIn("rate limit", err3)
            # EXIT_SECRET_BLOCKED (15) must map to HUMAN_GATE (halts run) instead of generic ERROR
            st4, err4, _, _ = gh.invoke_handoff(fake, "SECRET", cwd, "raredx:1", route, 30, first=True)
            self.assertEqual(st4, "HUMAN_GATE")
            self.assertIn("secret", err4.lower())
            # Relative cwd resolves to absolute paths for --prompt-file and --allowed-root
            old_cwd = os.getcwd()
            try:
                os.chdir(d)
                st5, rep5, _, _ = gh.invoke_handoff(fake, "relative path test", "rel_sub", "raredx:2", route, 30, first=True)
            finally:
                os.chdir(old_cwd)
            self.assertEqual((st5, rep5), ("SUCCESS", '{"stated":"not_stated"}'))

    def test_configured_port_rejects_bool_and_out_of_range_values(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(gh.configured_port(True, home=home), gh.DEFAULT_PORT)
            self.assertEqual(gh.configured_port(False, home=home), gh.DEFAULT_PORT)
            self.assertEqual(gh.configured_port(0, home=home), gh.DEFAULT_PORT)
            self.assertEqual(gh.configured_port(-5, home=home), gh.DEFAULT_PORT)
            self.assertEqual(gh.configured_port(70000, home=home), gh.DEFAULT_PORT)
            self.assertEqual(gh.configured_port(9333, home=home), 9333)
            self.assertEqual(gh.configured_port("9334", home=home), 9334)
            cfg_dir = os.path.join(home, ".config", "agy-gemini-handoff")
            os.makedirs(cfg_dir)
            with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"port": True}, f)
            self.assertEqual(gh.configured_port(None, home=home), gh.DEFAULT_PORT)
            with open(os.path.join(cfg_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"port": 9444}, f)
            self.assertEqual(gh.configured_port(None, home=home), 9444)

    def test_close_tab_safe_never_closes_last_tab(self):
        pages = [{"id": "BASE", "type": "page"}, {"id": "TASK1", "type": "page"}]
        closed = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/json/list":
                    body = json.dumps(pages).encode()
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/json/close/"):
                    tid = self.path.split("/json/close/", 1)[1]
                    closed.append(tid)
                    pages[:] = [p for p in pages if p["id"] != tid]
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"Target is closing")
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            self.assertTrue(gh.close_tab_safe(port, "TASK1"))
            self.assertEqual(closed, ["TASK1"])
            # Now only 1 page tab remains: must refuse to close the last tab
            self.assertFalse(gh.close_tab_safe(port, "BASE"))
            self.assertEqual(closed, ["TASK1"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_dashboard_accepts_optional_gemini_handoff_backend(self):
        cmd = dashboard.build_command({"backend": "gemini-handoff", "model": "gemini-4-hydrogen", "effort": "medium"}, 5)
        self.assertIn("--backend", cmd)
        self.assertEqual(cmd[cmd.index("--backend") + 1], "gemini-handoff")
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-hydrogen")
        with self.assertRaises(ValueError):
            dashboard.build_command({"backend": "gemini-handoff", "model": "sonnet"}, 5)


class TestBoardPriorityAndSwitchedOff(unittest.TestCase):
    def test_takeable_default_unchanged_and_priority_prefers_uncontested_high_value(self):
        board = {"tasks": [
            {"id": "1" * 64, "kind": "paper", "price": 72, "race": 1, "holders": 0, "dead_ends": 2,
             "you": "takeable", "live": {"holders": 0, "leased": 0, "full": False}},
            {"id": "2" * 64, "kind": "recheck", "price": 3, "race": 4, "holders": 3, "dead_ends": 0,
             "you": "takeable", "live": {"holders": 3, "leased": 1, "full": False}},
            {"id": "3" * 64, "kind": "recheck", "price": 3, "race": 4, "holders": 3, "dead_ends": 0,
             "you": "takeable", "live": {"holders": 3, "leased": 0, "full": False}},
            {"id": "4" * 64, "kind": "claim", "price": 3, "race": 4, "holders": 2, "dead_ends": 0,
             "you": "takeable", "live": {"holders": 2, "leased": 0, "full": False}},
            {"id": "5" * 64, "kind": "counter", "price": 6, "race": 3, "holders": 2, "dead_ends": 0,
             "you": "takeable", "live": {"holders": 2, "leased": 0, "full": False}},
        ]}
        # Default (priority=False): fewest holders first -> paper (0), claim (2), counter (2), recheck (3)...
        default_order = og_desk.takeable(board, ("claim", "recheck", "paper", "counter"), limit=10)
        self.assertEqual(default_order[0], "1" * 64)
        # Opt-in (priority=True): uncontested counter (6p) -> claim (3p) -> uncontested recheck (3p) -> paper(de=2) -> contested recheck
        prio_order = og_desk.takeable(board, ("claim", "recheck", "paper", "counter"), limit=10, priority=True)
        self.assertEqual(prio_order[:3], ["5" * 64, "4" * 64, "3" * 64])
        self.assertEqual(prio_order[-1], "2" * 64)  # contested last seat comes dead last

    def test_takeable_priority_prefers_fresh_low_race_and_randomizes_ties(self):
        import random
        # Fresh h0/3 claim must beat deeply disputed h13/14 claim even though seats_left is 3 vs 1
        board = {"tasks": [
            {"id": "a" * 64, "kind": "claim", "price": 3, "race": 14, "holders": 13, "dead_ends": 0,
             "you": "takeable", "live": {"holders": 13, "leased": 0, "full": False}},
            {"id": "b" * 64, "kind": "claim", "price": 3, "race": 3, "holders": 0, "dead_ends": 0,
             "you": "takeable", "live": {"holders": 0, "leased": 0, "full": False}},
        ]}
        prio = og_desk.takeable(board, ("claim",), limit=10, priority=True)
        self.assertEqual(prio, ["b" * 64, "a" * 64])

        # Equal-priority ties randomize across different seeds while staying inside the same tier
        equal_tasks = [
            {"id": f"{i:064x}", "kind": "claim", "price": 3, "race": 3, "holders": 0, "dead_ends": 0,
             "you": "takeable", "live": {"holders": 0, "leased": 0, "full": False}}
            for i in range(1, 21)
        ]
        # Add one crowded race=14 task that must stay last even under randomization
        crowded = {"id": "f" * 64, "kind": "claim", "price": 3, "race": 14, "holders": 13, "dead_ends": 0,
                   "you": "takeable", "live": {"holders": 13, "leased": 0, "full": False}}
        b2 = {"tasks": equal_tasks + [crowded]}
        o1 = og_desk.takeable(b2, ("claim",), limit=25, priority=True, randomize=True, rng=random.Random(1))
        o2 = og_desk.takeable(b2, ("claim",), limit=25, priority=True, randomize=True, rng=random.Random(2))
        self.assertNotEqual(o1[:20], o2[:20])
        self.assertEqual(o1[-1], "f" * 64)
        self.assertEqual(o2[-1], "f" * 64)

    def test_switched_off_kinds_parses_status_json(self):
        st = {"switches": {"off": [
            {"cause": "rd", "switch": "kinds_off", "value": ["paper"]},
            {"cause": "other", "switch": "kinds_off", "value": ["claim"]},
        ]}}
        self.assertEqual(og_desk.switched_off_kinds(st, hub="rd"), {"paper"})

    def test_recently_submitted_and_own_read_recorded_to_avoid_stale_board_retries(self):
        import datetime
        now = datetime.datetime.now(datetime.timezone.utc)
        iso = lambda h: (now - datetime.timedelta(hours=h)).isoformat().replace("+00:00", "Z")
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write(json.dumps({"at": iso(1), "unit": "a" * 64, "action": "submitted"}) + "\n")
            f.write(json.dumps({"at": iso(30), "unit": "b" * 64, "action": "submitted"}) + "\n")
            f.write(json.dumps({"at": iso(1), "unit": "c" * 64, "action": "released"}) + "\n")
            log_p = f.name
        try:
            self.assertEqual(roc.recently_submitted(24, log_p), {"a" * 64})
        finally:
            os.unlink(log_p)
        board = {"tasks": [
            {"id": "1" * 64, "kind": "recheck", "you": "takeable"},
            {"id": "2" * 64, "kind": "recheck", "you": "takeable"},
        ]}
        rejected = set()

        def fake_take(kinds, model, task=""):
            if task == "1" * 64:
                raise og_desk.Refused("own-read", "already read", "", 2, {})
            return {"task": task, "kind": "recheck", "price": 3}

        with mock.patch.object(roc.og_desk, "board", return_value=board), \
             mock.patch.object(roc.helper, "og_take_task", side_effect=fake_take):
            view = roc.take_from_board("m", log=lambda *_: None, kinds=("recheck",), rejected_out=rejected)
        self.assertEqual(view["task"], "2" * 64)
        self.assertEqual(rejected, {"1" * 64})


class TestOptInRunnerModes(StateCase):
    def test_human_gate_drops_task_and_halts_run_immediately(self):
        cfg = os.path.join(self.state, "config.json")
        with open(cfg, "w") as f:
            json.dump({"owner_approved": True, "max_units_per_run": 5}, f)
        self.og.answer("next", dict(self.take, ok=True, verb="next", cause="rd"))

        class GateReader:
            usage = {}

            def ask(self, prompt, first):
                return "HUMAN_GATE", "CAPTCHA detected in isolated Chrome"

        saved_mr, saved_stop = roc.make_reader, roc.STOP_FILE
        roc.make_reader = lambda a, c, b: (GateReader(), "gemini-4-hydrogen-medium")
        roc.STOP_FILE = os.path.join(self.state, "stop_requested")
        try:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = roc.main(["--config", cfg, "--allow-sleep"])
        finally:
            roc.make_reader, roc.STOP_FILE = saved_mr, saved_stop
        self.assertEqual(rc, 4)
        self.assertIn("human_gate", err.getvalue())
        self.assertEqual([c["argv"][0] for c in self.og.calls()], ["next", "drop"])

    def test_skip_switched_off_drops_disabled_kind_and_continues(self):
        cfg = os.path.join(self.state, "config.json")
        with open(cfg, "w") as f:
            json.dump({"owner_approved": True, "max_units_per_run": 1}, f)
        self.og.answer("status", {"ok": True, "verb": "status", "switches": {
            "off": [{"cause": "rd", "switch": "kinds_off", "value": ["paper"]}]}})
        self.og.answer("next", dict(self.take, ok=True, verb="next", cause="rd"))
        self.og.answer("submit", {"ok": True, "verb": "submit", "stage": "sealed"})

        class OkReader:
            usage = {}

            def ask(self, prompt, first):
                return "SUCCESS", GOOD

        saved_mr, saved_stop = roc.make_reader, roc.STOP_FILE
        roc.make_reader = lambda a, c, b: (OkReader(), "m")
        roc.STOP_FILE = os.path.join(self.state, "stop_requested")
        try:
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = roc.main(["--config", cfg, "--skip-switched-off", "--allow-sleep"])
        finally:
            roc.make_reader, roc.STOP_FILE = saved_mr, saved_stop
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("Skipping hub switched-off kind(s): paper", out.getvalue())
        self.assertIn("kinds=claim,recheck,counter", out.getvalue())
        self.assertIn('"submitted": 1', out.getvalue())

    def test_workers_runs_tasks_concurrently_without_overlap(self):
        cfg = os.path.join(self.state, "config.json")
        with open(cfg, "w") as f:
            json.dump({"owner_approved": True, "max_units_per_run": 4}, f)
        tids = [f"{i:064x}" for i in range(1, 5)]
        takes = [dict(make_take(self.closure), task=tid, ok=True, verb="next", cause="rd") for tid in tids]
        self.og.sequence("next", [(t, 0) for t in takes])
        self.og.answer("submit", {"ok": True, "verb": "submit", "stage": "sealed"})

        active = [0]
        peak = [0]
        seen_readers = []
        lk = threading.Lock()

        class SlowReader:
            def __init__(self):
                self.usage = {}
                self.closed = False

            def ask(self, prompt, first):
                with lk:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                time.sleep(0.15)
                with lk:
                    active[0] -= 1
                return "SUCCESS", GOOD

            def close(self):
                self.closed = True

        def fake_mr(a, c, b):
            r = SlowReader()
            seen_readers.append(r)
            return r, "m"

        saved_mr, saved_stop = roc.make_reader, roc.STOP_FILE
        roc.make_reader = fake_mr
        roc.STOP_FILE = os.path.join(self.state, "stop_requested")
        try:
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = roc.main(["--config", cfg, "--workers", "2", "--allow-sleep"])
        finally:
            roc.make_reader, roc.STOP_FILE = saved_mr, saved_stop
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn('"submitted": 4', out.getvalue())
        self.assertGreaterEqual(peak[0], 2, "expected 2 workers to run concurrently")
        self.assertEqual(len(seen_readers), 2)
        self.assertTrue(all(r.closed for r in seen_readers))


if __name__ == "__main__":
    unittest.main()
