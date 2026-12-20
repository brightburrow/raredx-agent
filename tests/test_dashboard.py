import ast
import contextlib
import datetime
import fcntl
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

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

    def test_unit_rows_rejects_bool_total_tokens(self):
        for flag in (True, False):
            rows = dashboard.unit_rows([{
                "at": "2026-12-19T00:00:00Z", "unit": "U-B", "kind": "claim",
                "action": "submitted", "usage": {
                    "input_tokens": 500, "output_tokens": 100, "total_tokens": flag,
                },
            }])
            self.assertEqual(rows[0]["total_tokens"], 600)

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
                    {"max_units": 3.9}, {"max_units": float("inf")}, {"max_units": float("nan")},
                    {"backend": "gemini; rm"}, {"backend": 123}, {"model": "opus; rm -rf /"},
                    {"model": ["opus"]}, {"effort": "max"}, {"effort": True},
                    {"backend": "gemini-handoff", "effort": "xhigh"},
                    {"kinds": ["hunt"]}, {"kinds": [123]},
                    {"until_stop": "false"}, {"no_note": "false"}, {"board_priority": "true"},
                    {"skip_switched_off": 1},
                    {"workers": 0}, {"workers": 17}, {"workers": "two"}, {"workers": True},
                    {"workers": 2.9}, {"workers": float("inf")}):
            with self.assertRaises(ValueError, msg=bad):
                dashboard.build_command(bad, 5)
        # gemini-handoff via config backend also rejects xhigh, while allowing low/medium/high
        with self.assertRaises(ValueError):
            dashboard.build_command({"effort": "xhigh"}, 5, cfg_backend="gemini-handoff")
        self.assertEqual(
            dashboard.build_command({"backend": "gemini-handoff", "effort": "high"}, 5)[3:],
            ["--max-units", "5", "--backend", "gemini-handoff", "--effort", "high"],
        )

    def test_with_note_override_when_cfg_omit_note_true(self):
        self.assertEqual(
            dashboard.build_command({"no_note": False}, 5, cfg_omit_note=True)[3:],
            ["--max-units", "5", "--with-note"],
        )
        self.assertEqual(
            dashboard.build_command({"no_note": False}, 5, cfg_omit_note=False)[3:],
            ["--max-units", "5"],
        )
        self.assertEqual(
            dashboard.build_command({}, 5, cfg_omit_note=True)[3:],
            ["--max-units", "5"],
        )
        self.assertEqual(
            dashboard.build_command({"no_note": True}, 5, cfg_omit_note=True)[3:],
            ["--max-units", "5", "--no-note"],
        )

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

    def test_config_view_bad_cap_and_isolated_routes_and_relative_rubric_dir(self):
        with tempfile.TemporaryDirectory() as d:
            ws = os.path.join(d, "ws")
            rub_dir = os.path.join(ws, "state", "rubrics")
            os.makedirs(rub_dir)
            with open(os.path.join(rub_dir, "claim-rubric.md"), "w", encoding="utf-8") as f:
                f.write("# Claim rubric\n")
            cfg_path = os.path.join(ws, "state", "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "owner_approved": True,
                    "max_units_per_run": "abc",
                    "og_backend": "claude",
                    "rubric_dir": "state/rubrics",
                    "local_servers": {
                        "lmstudio": {"max_tokens": "not-an-int"},
                    },
                }, f)
            saved = (dashboard.CONFIG_PATH, dashboard.WORKSPACE)
            orig_cwd = os.getcwd()
            try:
                dashboard.CONFIG_PATH = cfg_path
                dashboard.WORKSPACE = ws
                os.chdir(tempfile.gettempdir())
                view = dashboard.config_view()
                self.assertEqual(view["max_units_per_run"], 5)
                self.assertIn("claude", view["all_routes"])
                self.assertIn("agy", view["all_routes"])
                self.assertIn("gemini-handoff", view["all_routes"])
                self.assertIn("mtplx", view["all_routes"])
                self.assertNotIn("lmstudio", view["all_routes"])
                self.assertIn("error", view["routes"])
                self.assertEqual(view["routes"]["claim"]["pnp_model"], "claude-sonnet-5-5")
                self.assertEqual(view["rubric_source"], os.path.join("state", "rubrics", "claim-rubric.md"))
            finally:
                os.chdir(orig_cwd)
                dashboard.CONFIG_PATH, dashboard.WORKSPACE = saved

    def test_route_pnp_model_overrides_missing_config_and_run_pnp_fallbacks(self):
        with tempfile.TemporaryDirectory() as d:
            saved = (dashboard.CONFIG_PATH, dashboard.WORKSPACE)
            try:
                dashboard.WORKSPACE = d
                dashboard.CONFIG_PATH = os.path.join(d, "missing.json")
                self.assertEqual(dashboard.route_pnp_model(backend="claude"), "claude-sonnet-5-5")
                self.assertEqual(dashboard.route_pnp_model(backend="claude", model="opus"), "claude-opus-5-5")
                self.assertEqual(dashboard.route_pnp_model(backend="agy"), "unknown")
                self.assertEqual(dashboard.route_pnp_model(backend="gemini-handoff"), "unknown")
                self.assertEqual(dashboard.route_pnp_model(backend="lmstudio"), "unknown")
                self.assertEqual(dashboard.route_pnp_model(), "unknown")

                # With config present, respect overrides for agy & gemini-handoff
                cfg_path = os.path.join(d, "config.json")
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump({
                        "owner_approved": True,
                        "og_backend": "agy",
                        "og_routing": {
                            "claim": {"model": "claude-sonnet-5-5", "effort": "medium"},
                            "claim_agy": {"model": "gemini-4-hydrogen", "effort": "medium", "pnp_model": "gemini-4-hydrogen-medium"},
                        },
                        "local_servers": {
                            "lmstudio": {"pnp_model": "muse-glimmer-1.5-q4-med"},
                        },
                    }, f)
                dashboard.CONFIG_PATH = cfg_path
                self.assertEqual(dashboard.route_pnp_model(backend="agy", model="gemini-4-neon", effort="low"), "gemini-4-neon-low")
                self.assertEqual(dashboard.route_pnp_model(backend="agy", effort="high"), "gemini-4-hydrogen-high")
                self.assertEqual(
                    dashboard.route_pnp_model(backend="gemini-handoff", model="gemini-4-carbon", effort="high"),
                    "gemini-4-carbon-high",
                )

                # run_pnp_model: persisted pnp_model wins
                self.assertEqual(dashboard.run_pnp_model({"pnp_model": "claude-opus-5-5", "backend": "claude"}), "claude-opus-5-5")
                # Pre-PR#36 adopted entry without pnp_model/backend: parses log header first
                log_dir = os.path.join(d, "state", "dashboard", "runs")
                os.makedirs(log_dir)
                rel_log = os.path.join("state", "dashboard", "runs", "run-old.log")
                with open(os.path.join(d, rel_log), "w", encoding="utf-8") as f:
                    f.write("rd runner: backend=lmstudio model=detected-local-q4 max_units=5 kinds=claim\n")
                self.assertEqual(
                    dashboard.run_pnp_model({"args": ["--max-units", "5", "--backend", "lmstudio"], "log": rel_log}),
                    "detected-local-q4",
                )
                # Without log header, falls back to parsing --backend/--model/--effort from args
                self.assertEqual(
                    dashboard.run_pnp_model({"args": ["--max-units", "5", "--backend", "claude", "--model", "opus"]}),
                    "claude-opus-5-5",
                )
                self.assertEqual(
                    dashboard.run_pnp_model({"args": ["--max-units", "5", "--backend=lmstudio"]}),
                    "muse-glimmer-1.5-q4-med",
                )
            finally:
                dashboard.CONFIG_PATH, dashboard.WORKSPACE = saved


class TestReadLog(unittest.TestCase):
    def test_only_files_under_runs_dir(self):
        self.assertEqual(dashboard.read_log("../../rare-diseases/.pnp/key", 0)["text"], "")
        self.assertEqual(dashboard.read_log("state/config.json", 0)["text"], "")

    def test_read_log_does_not_split_utf8_across_chunk_or_tail_seek(self):
        with tempfile.TemporaryDirectory() as d:
            saved = (dashboard.WORKSPACE, dashboard.RUNS_DIR)
            try:
                dashboard.WORKSPACE = d
                dashboard.RUNS_DIR = os.path.join(d, "state", "dashboard", "runs")
                os.makedirs(dashboard.RUNS_DIR)
                rel = os.path.join("state", "dashboard", "runs", "run-utf8.log")
                # Place 3-byte UTF-8 "→" (\xe2\x86\x92) right across the 64 KiB boundary
                payload = ("a" * (dashboard.LOG_CHUNK - 1) + "→end\n").encode("utf-8")
                with open(os.path.join(d, rel), "wb") as f:
                    f.write(payload)
                c1 = dashboard.read_log(rel, 0)
                c2 = dashboard.read_log(rel, c1["offset"])
                self.assertNotIn("\ufffd", c1["text"])
                self.assertNotIn("\ufffd", c2["text"])
                self.assertEqual(c1["text"] + c2["text"], payload.decode("utf-8"))
                self.assertEqual(c2["offset"], len(payload))

                # Tail seek landing mid-codepoint advances past continuation bytes
                rel2 = os.path.join("state", "dashboard", "runs", "run-tail.log")
                payload2 = (b"a" * 10) + "→".encode("utf-8") + (b"y" * (dashboard.LOG_CHUNK - 1))
                with open(os.path.join(d, rel2), "wb") as f:
                    f.write(payload2)
                tail = dashboard.read_log(rel2, -1)
                self.assertNotIn("\ufffd", tail["text"])
                self.assertTrue(tail["text"].startswith("y"))
            finally:
                dashboard.WORKSPACE, dashboard.RUNS_DIR = saved


class TestRunnerAndProcesses(unittest.TestCase):
    def test_cmd_matches_workspace_runner_strict_and_handles_spaces(self):
        ws = "/Users/me/My Projects/raredx-agent"
        self.assertTrue(dashboard._cmd_matches_workspace_runner(
            f"/usr/bin/python3 -u {ws}/scripts/run_og_claims.py --max-units 5", ws))
        self.assertTrue(dashboard._cmd_matches_workspace_runner(
            f"/Users/me/My Projects/.venv/bin/python3.12 -u {ws}/scripts/run_og_claims.py --until-stop", ws))
        self.assertTrue(dashboard._cmd_matches_workspace_runner(
            "python3 scripts/run_og_claims.py --max-units 5", ws))
        self.assertTrue(dashboard._cmd_matches_workspace_runner(
            "python3 ./scripts/run_raredx_cli.py --max-units 2", ws))

        for nope in (
            f"vim {ws}/scripts/run_og_claims.py",
            "vim scripts/run_og_claims.py",
            "grep foo scripts/run_og_claims.py",
            "cat scripts/run_og_claims.py",
            f"less {ws}/scripts/run_og_claims.py",
            "python3 -c \"print('scripts/run_og_claims.py')\"",
            "python3 scripts/other.py scripts/run_og_claims.py",
            f"python3 {ws}/scripts/run_og_claims.py --dry-run",
            f"python3 {ws}/scripts/run_og_claims.py --stop",
            "python3 /Users/me/Other Projects/raredx-agent/scripts/run_og_claims.py",
        ):
            self.assertFalse(dashboard._cmd_matches_workspace_runner(nope, ws), msg=nope)

    def test_external_runner_pids_flock_probe(self):
        with tempfile.TemporaryDirectory() as d:
            lock_path = os.path.join(d, "runner.lock")
            saved_lock = dashboard.LOCK_FILE
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                dashboard.LOCK_FILE = lock_path
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.write(fd, b"54321\n")
                with mock.patch.object(dashboard.subprocess, "run", return_value=mock.Mock(stdout="", returncode=0)):
                    self.assertEqual(dashboard.external_runner_pids(set()), [54321])
                    self.assertEqual(dashboard.external_runner_pids({54321}), [])
                fcntl.flock(fd, fcntl.LOCK_UN)
                with mock.patch.object(dashboard.subprocess, "run", return_value=mock.Mock(stdout="", returncode=0)):
                    self.assertEqual(dashboard.external_runner_pids(set()), [])
            finally:
                os.close(fd)
                dashboard.LOCK_FILE = saved_lock

    def test_recover_rejects_unrelated_pid_and_prefers_newest_alive(self):
        with tempfile.TemporaryDirectory() as d:
            saved = (dashboard.RUNS_INDEX, dashboard.RUNS_DIR, dashboard.WORKSPACE)
            try:
                dashboard.WORKSPACE = d
                dashboard.RUNS_INDEX = os.path.join(d, "runs.json")
                dashboard.RUNS_DIR = os.path.join(d, "runs")
                # Own PID is alive, but running unittest — must NOT be adopted!
                dashboard.save_json(dashboard.RUNS_INDEX, [{
                    "id": "stale-1", "pid": os.getpid(), "started_at": "2026-12-19T00:00:00Z",
                    "ended_at": None, "log": "",
                }])
                r1 = dashboard.Runner()
                self.assertIsNone(r1.current)
                self.assertIsNotNone(r1.runs()[0]["ended_at"])

                # Two open alive runner entries (newest first): adopts newest only
                dashboard.save_json(dashboard.RUNS_INDEX, [
                    {"id": "newest", "pid": 11111, "started_at": "2026-12-19T02:00:00Z", "ended_at": None},
                    {"id": "oldest", "pid": 22222, "started_at": "2026-12-19T01:00:00Z", "ended_at": None},
                ])
                with mock.patch.object(dashboard, "is_workspace_runner_pid", return_value=True):
                    r2 = dashboard.Runner()
                self.assertEqual(r2.current["id"], "newest")
            finally:
                dashboard.RUNS_INDEX, dashboard.RUNS_DIR, dashboard.WORKSPACE = saved

    def test_stop_now_blocks_concurrent_start_and_release_timeout_continues(self):
        with tempfile.TemporaryDirectory() as d:
            saved = (dashboard.WORKSPACE, dashboard.STATE_DIR, dashboard.CONFIG_PATH,
                     dashboard.RUNS_INDEX, dashboard.RUNS_DIR, dashboard.STOP_FILE, dashboard.LOCK_FILE)
            try:
                dashboard.WORKSPACE = d
                dashboard.STATE_DIR = os.path.join(d, "state")
                dashboard.CONFIG_PATH = os.path.join(dashboard.STATE_DIR, "config.json")
                dashboard.RUNS_INDEX = os.path.join(dashboard.STATE_DIR, "dashboard", "runs.json")
                dashboard.RUNS_DIR = os.path.join(dashboard.STATE_DIR, "dashboard", "runs")
                dashboard.STOP_FILE = os.path.join(dashboard.STATE_DIR, "stop_requested")
                dashboard.LOCK_FILE = os.path.join(dashboard.STATE_DIR, "runner.lock")
                os.makedirs(dashboard.STATE_DIR)
                with open(dashboard.CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump({"owner_approved": True, "max_units_per_run": 5, "og_backend": "claude"}, f)
                runner = dashboard.Runner()
                fake_proc = mock.Mock()
                fake_proc.pid = 77777
                fake_proc.poll.return_value = None
                runner.proc = fake_proc
                runner.current = {
                    "id": "run-1", "pid": 77777, "backend": "claude", "pnp_model": "claude-opus-5-5",
                    "started_at": "2026-12-19T00:00:00Z", "ended_at": None, "args": ["--model", "opus"],
                }

                entered_release = threading.Event()
                allow_release = threading.Event()
                seen_pnp = []

                def fake_release(note, backend="", pnp_model=""):
                    seen_pnp.append(pnp_model)
                    entered_release.set()
                    allow_release.wait(timeout=5)
                    return ["T-1"]

                with mock.patch.object(dashboard.os, "getpgid", return_value=77777), \
                     mock.patch.object(dashboard.os, "killpg"), \
                     mock.patch.object(dashboard, "pid_alive", return_value=False), \
                     mock.patch.object(dashboard, "release_held", side_effect=fake_release):
                    res = {}
                    def _do_stop():
                        res["note"] = runner.stop_now()
                    t = threading.Thread(target=_do_stop)
                    t.start()
                    self.assertTrue(entered_release.wait(timeout=5))
                    # Simulate _wait having cleared proc/current while release_held is still running
                    with runner.lock:
                        runner.proc = None
                        runner.current = None
                    with self.assertRaises(RuntimeError) as ctx:
                        runner.start({"max_units": 1})
                    self.assertIn("releasing", str(ctx.exception).lower())
                    allow_release.set()
                    t.join(timeout=5)
                self.assertEqual(seen_pnp, ["claude-opus-5-5"])
                self.assertIn("Gave back T-1", res["note"])
                self.assertFalse(runner.releasing)
            finally:
                (dashboard.WORKSPACE, dashboard.STATE_DIR, dashboard.CONFIG_PATH,
                 dashboard.RUNS_INDEX, dashboard.RUNS_DIR, dashboard.STOP_FILE, dashboard.LOCK_FILE) = saved

        # release_held catches TimeoutExpired on first task and still drops second task
        calls = []
        def fake_subproc(cmd, **kw):
            calls.append(cmd)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(cmd, 180)
            return mock.Mock(returncode=0)
        with mock.patch.object(dashboard, "held_units", return_value=[{"id": "T-A"}, {"id": "T-B"}]), \
             mock.patch.object(dashboard.subprocess, "run", side_effect=fake_subproc):
            done = dashboard.release_held("dashboard_stop_now", backend="claude", pnp_model="claude-opus-5-5")
        self.assertEqual(done, ["T-B"])
        self.assertEqual(len(calls), 2)
        self.assertIn("claude-opus-5-5", calls[1])

    def test_start_unique_run_id_same_second_and_persists_pnp_model(self):
        with tempfile.TemporaryDirectory() as d:
            saved = (dashboard.WORKSPACE, dashboard.STATE_DIR, dashboard.CONFIG_PATH,
                     dashboard.RUNS_INDEX, dashboard.RUNS_DIR, dashboard.STOP_FILE, dashboard.LOCK_FILE)
            try:
                dashboard.WORKSPACE = d
                dashboard.STATE_DIR = os.path.join(d, "state")
                dashboard.CONFIG_PATH = os.path.join(dashboard.STATE_DIR, "config.json")
                dashboard.RUNS_INDEX = os.path.join(dashboard.STATE_DIR, "dashboard", "runs.json")
                dashboard.RUNS_DIR = os.path.join(dashboard.STATE_DIR, "dashboard", "runs")
                dashboard.STOP_FILE = os.path.join(dashboard.STATE_DIR, "stop_requested")
                dashboard.LOCK_FILE = os.path.join(dashboard.STATE_DIR, "runner.lock")
                os.makedirs(dashboard.STATE_DIR)
                with open(dashboard.CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump({"owner_approved": True, "max_units_per_run": 5, "og_backend": "claude",
                               "omit_note": True}, f)
                runner = dashboard.Runner()
                fixed_now = datetime.datetime(2026, 12, 19, 12, 0, 0)

                class FixedDT(datetime.datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return fixed_now if tz is None else fixed_now.replace(tzinfo=tz)

                p1 = mock.Mock(pid=90001)
                p1.poll.return_value = 0
                p1.wait.return_value = 0
                p2 = mock.Mock(pid=90002)
                p2.poll.return_value = 0
                p2.wait.return_value = 0
                with mock.patch.object(dashboard.datetime, "datetime", FixedDT), \
                     mock.patch.object(dashboard, "external_runner_pids", return_value=[]), \
                     mock.patch.object(dashboard.subprocess, "Popen", side_effect=[p1, p2]):
                    r1 = runner.start({"backend": "claude", "model": "opus", "max_units": 2, "no_note": False})
                    time.sleep(0.05)
                    r2 = runner.start({"backend": "claude", "model": "haiku", "max_units": 2, "no_note": True})
                    time.sleep(0.05)
                self.assertEqual(r1["id"], "20261219-120000")
                self.assertEqual(r2["id"], "20261219-120000-2")
                self.assertNotEqual(r1["log"], r2["log"])
                self.assertEqual(r1["pnp_model"], "claude-opus-5-5")
                self.assertEqual(r2["pnp_model"], "claude-haiku-5-5")
                self.assertIn("--with-note", r1["args"])
                self.assertIn("--no-note", r2["args"])
                self.assertEqual(len(runner.runs()), 2)
            finally:
                (dashboard.WORKSPACE, dashboard.STATE_DIR, dashboard.CONFIG_PATH,
                 dashboard.RUNS_INDEX, dashboard.RUNS_DIR, dashboard.STOP_FILE, dashboard.LOCK_FILE) = saved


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
        resp_headers = dict(r.getheaders())
        c.close()
        return r.status, data, resp_headers

    def test_units_endpoint(self):
        status, data, _ = self.req("GET", "/api/units")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["summary"]["submitted"], 2)

    def test_page_served_with_security_headers(self):
        status, data, hdrs = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>raredx Runner</title>", data)
        self.assertEqual(hdrs.get("Referrer-Policy"), "no-referrer")
        csp = hdrs.get("Content-Security-Policy", "")
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("form-action 'none'", csp)

    def test_foreign_host_refused_and_case_insensitive_localhost_allowed(self):
        status, _, _ = self.req("GET", "/api/units", headers={"Host": "evil.example:80"})
        self.assertEqual(status, 403)
        status, _, _ = self.req("GET", "/api/units", headers={"Host": f"LOCALHOST:{self.port}"})
        self.assertEqual(status, 200)

    def test_cross_site_post_refused_and_case_insensitive_origin_and_ctype(self):
        status, _, _ = self.req("POST", "/api/start", body=b"{}",
                                headers={"Content-Type": "application/json", "Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        # Case-insensitive Origin + Content-Type accepted (reaches idle stop -> 409)
        status, _, _ = self.req("POST", "/api/stop", body=b'{"mode":"now"}',
                                headers={"Content-Type": "Application/JSON; charset=utf-8",
                                         "Origin": f"http://LOCALHOST:{self.port}"})
        self.assertEqual(status, 409)
        # Spoofed prefix application/json-evil must be 415
        status, _, _ = self.req("POST", "/api/stop", body=b"{}",
                                headers={"Content-Type": "application/json-evil"})
        self.assertEqual(status, 415)

    def test_form_post_refused(self):
        status, _, _ = self.req("POST", "/api/start", body=b"max_units=5",
                                headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 415)

    def test_content_length_bounds(self):
        # Negative Content-Length -> 400 (raw socket so http.client doesn't overwrite header)
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            raw = (
                f"POST /api/stop HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: -1\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ).encode("ascii")
            s.sendall(raw)
            resp = s.recv(4096).decode("utf-8", "replace")
        self.assertIn("400", resp.splitlines()[0])

        # Oversized Content-Length (> 16384) -> 413
        big = b'{"x":"' + (b"a" * 20000) + b'"}'
        status, _, _ = self.req("POST", "/api/stop", body=big,
                                headers={"Content-Type": "application/json"})
        self.assertEqual(status, 413)

    def test_stop_when_idle(self):
        status, data, _ = self.req("POST", "/api/stop", body=b'{"mode":"now"}',
                                   headers={"Content-Type": "application/json"})
        self.assertEqual(status, 409)
        self.assertIn("Nothing is running", json.loads(data)["error"])


class TestDashboardHtmlAndWorkflow(unittest.TestCase):
    def test_dashboard_html_fixes(self):
        with open(os.path.join(ROOT, "scripts", "dashboard.html"), "r", encoding="utf-8") as f:
            html = f.read()
        self.assertNotRegex(html, r"font:\s*500\s+\d+px/1\s+inherit")
        self.assertIn("--text-3: #636366;", html)
        self.assertIn("max-width:100%", html)
        self.assertIn("syncUntilStop();", html)
        self.assertIn("xhigh|max|auto", html)
        self.assertIn("Runs locally (127.0.0.1 only). The runner keeps the hub's pacing and your approval in state/config.json.", html)
        self.assertNotIn("Runs on this Mac only", html)
        self.assertIn("until-stop", html)
        self.assertIn("Config error", html)

    def test_workflow_validation_quoting_and_prompt(self):
        wf_path = os.path.join(ROOT, "scripts", "run_raredx_workflow.py")
        with open(wf_path, "r", encoding="utf-8") as f:
            src = f.read()
        # Syntax check (workflow scripts use top-level await inside run_workflow's async wrapper)
        indented = "async def _wf():\n" + "\n".join("    " + ln for ln in src.splitlines()) + "\n"
        ast.parse(indented)

        # Execute setup + prompt construction in an isolated temp workspace with spaces in path
        with tempfile.TemporaryDirectory() as d:
            ws = os.path.join(d, "My Space Workspace")
            os.makedirs(os.path.join(ws, "state", "rubrics"))
            os.makedirs(os.path.join(ws, "scripts"))
            for fname in ("claim-rubric.md", "paper-rubric.md", "counter-rubric.md"):
                with open(os.path.join(ws, "state", "rubrics", fname), "w", encoding="utf-8") as f:
                    f.write(f"# Dummy {fname}\n")
            with open(os.path.join(ws, "state", "config.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "owner_approved": True,
                    "max_units_per_run": 10,
                    "batch_size": 4,
                    "rubric_dir": os.path.join(ws, "state", "rubrics"),
                }, f)

            import asyncio
            captured = []

            async def fake_agent(prompt, **kw):
                captured.append(prompt)
                if kw.get("role") == "Pre-flight og check":
                    return {"ok": True, "note": "ok"}
                return {"stop_all": True, "stop_reason": "done", "units": []}

            def run_wf(wf_args):
                captured.clear()
                ns = {
                    "args": wf_args,
                    "log": lambda *a, **kw: None,
                    "phase": lambda *a, **kw: None,
                    "agent": fake_agent,
                }
                code = compile(indented, wf_path, "exec")
                orig_cwd = os.getcwd()
                saved_path = list(sys.path)
                try:
                    os.chdir(ws)
                    with contextlib.redirect_stdout(io.StringIO()):
                        exec(code, ns)
                        asyncio.run(ns["_wf"]())
                finally:
                    os.chdir(orig_cwd)
                    sys.path[:] = saved_path
                return list(captured)

            # Invalid kinds rejected
            with self.assertRaises(ValueError):
                run_wf({"kinds": "hunt", "pnp_model": "gemini-4-hydrogen-medium"})
            with self.assertRaises(ValueError):
                run_wf({"kinds": "claim; rm -rf /", "pnp_model": "gemini-4-hydrogen-medium"})

            # max_units=0 runs pre-flight only (0 batches; does NOT fall back to config 10)
            prompts_zero = run_wf({"max_units": 0, "batch_size": 0, "pnp_model": "gemini-4-hydrogen-medium"})
            self.assertEqual(len(prompts_zero), 1)

            # Valid run with spaces in workspace & pnp_model shell-quoted, prompt handles all error paths
            prompts = run_wf({"max_units": 2, "batch_size": 0, "kinds": "claim, paper", "pnp_model": "my model"})
            # batch_size=0 clamped to 1 (not config 4), so max_units=2 -> 2 batches (stopped early after 1st batch due to stop_all=True)
            self.assertEqual(len(prompts), 2)
            worker_p = prompts[1]
            self.assertIn("Work up to 1 task(s)", worker_p)
            self.assertIn("kinds=claim,paper", worker_p)
            self.assertIn("'my model'", worker_p)
            self.assertIn("My Space Workspace/scripts/helper.py'", worker_p)
            self.assertIn("My Space Workspace/state/og'/<task>.draft.json", worker_p)
            self.assertIn("OG_STOP_RUN", worker_p)
            self.assertIn("OG_SHOW_ERROR", worker_p)
            self.assertIn("exit 3 (lease gone)", worker_p)
            self.assertIn("JSONL", worker_p)


if __name__ == "__main__":
    unittest.main()
