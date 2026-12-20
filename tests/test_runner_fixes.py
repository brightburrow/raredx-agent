"""Regression tests for scripts/run_og_claims.py audit fixes (#30-1..12, #31-2, --with-note, low items)."""

import argparse
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, HERE)

import gemini_handoff_cli as gh  # noqa: E402
import helper  # noqa: E402
import local_llm  # noqa: E402
import og_desk  # noqa: E402
import og_kinds  # noqa: E402
import run_og_claims as roc  # noqa: E402
from test_og_claim import GOOD, StateCase, TASK, make_take  # noqa: E402


class TestDropAndStopRunPropagation(StateCase):
    """#30-1 & #30-4: StopRun propagation, failed drop() handling, and retry usage deduplication."""

    def test_drop_passes_raise_stop_and_returns_bool(self):
        seen = []

        def fake_drop(ns):
            seen.append(ns)
            return 0

        with mock.patch.object(helper, "cmd_og_drop", side_effect=fake_drop):
            self.assertTrue(roc.drop(TASK, "why\nline", "m", {"total_tokens": 10}))
        self.assertTrue(getattr(seen[0], "raise_stop", False))
        self.assertEqual(seen[0].why, "why line")

        with mock.patch.object(helper, "cmd_og_drop", return_value=5):
            self.assertFalse(roc.drop(TASK, "why", "m", {}))

        with mock.patch.object(helper, "cmd_og_drop",
                               side_effect=og_desk.StopRun("paused", "hub paused", "", 2, {})):
            with self.assertRaises(og_desk.StopRun):
                roc.drop(TASK, "why", "m", {})

    def test_work_one_returns_error_when_drop_fails(self):
        self.hold()
        with mock.patch.object(roc, "drop", return_value=False):
            # Unsupported kind
            hunt_take = dict(self.take, pack={"kind": "hunt", "ask": {"plain": "?", "payload": {}}})
            with mock.patch.object(helper, "og_load_take", return_value=hunt_take):
                self.assertEqual(roc.work_one(TASK, mock.Mock(usage={}), "m", 200, log=lambda *_: None), "error")
            # Short lease
            with mock.patch.object(og_desk, "lease_seconds_left", return_value=10):
                self.assertEqual(roc.work_one(TASK, mock.Mock(usage={}), "m", 200, log=lambda *_: None), "error")
            # Reader RELEASE line
            rdr_rel = mock.Mock(usage={}, timeout_s=60)
            rdr_rel.ask.return_value = ("SUCCESS", "RELEASE: unclear")
            self.assertEqual(roc.work_one(TASK, rdr_rel, "m", 200, log=lambda *_: None), "error")
            # Reader non-SUCCESS
            rdr_err = mock.Mock(usage={}, timeout_s=60)
            rdr_err.ask.return_value = ("ERROR", "boom")
            self.assertEqual(roc.work_one(TASK, rdr_err, "m", 200, log=lambda *_: None), "error")
            # Two invalid replies
            rdr_bad = mock.Mock(usage={}, timeout_s=60)
            rdr_bad.ask.return_value = ("SUCCESS", "not json")
            self.assertEqual(roc.work_one(TASK, rdr_bad, "m", 200, log=lambda *_: None), "error")

    def test_submit_with_retry_passes_raise_stop_and_omit_retry_usage(self):
        seen_ns = []

        def fake_submit(ns):
            seen_ns.append(ns)
            return 5 if len(seen_ns) == 1 else 0

        saved_waits = roc.SUBMIT_RETRY_WAITS_S
        roc.SUBMIT_RETRY_WAITS_S = (0, 0)
        try:
            with mock.patch.object(helper, "cmd_og_submit", side_effect=fake_submit):
                res = roc._submit_with_retry(TASK, "m", "ok", '{"total_tokens": 500}', self.take, log=lambda *_: None)
        finally:
            roc.SUBMIT_RETRY_WAITS_S = saved_waits
        self.assertEqual(res, "submitted")
        self.assertEqual(len(seen_ns), 2)
        self.assertTrue(all(getattr(ns, "raise_stop", False) for ns in seen_ns))
        self.assertTrue(getattr(seen_ns[0], "omit_retry_usage", False))
        self.assertTrue(getattr(seen_ns[1], "omit_retry_usage", False))

        # Final attempt (i == len(SUBMIT_RETRY_WAITS_S)) sets omit_retry_usage=False so final failure records usage once
        seen_final = []

        def always_fail(ns):
            seen_final.append(ns)
            return 5

        roc.SUBMIT_RETRY_WAITS_S = (0,)
        try:
            with mock.patch.object(helper, "cmd_og_submit", side_effect=always_fail):
                res2 = roc._submit_with_retry(TASK, "m", "ok", '{"total_tokens": 500}', self.take, log=lambda *_: None)
        finally:
            roc.SUBMIT_RETRY_WAITS_S = saved_waits
        self.assertEqual(res2, "error")
        self.assertEqual([ns.omit_retry_usage for ns in seen_final], [True, False])

    def test_submit_with_retry_propagates_stop_run_without_retrying(self):
        calls = [0]

        def raise_stop(ns):
            calls[0] += 1
            self.assertTrue(getattr(ns, "raise_stop", False))
            raise og_desk.StopRun("upgrade-tool", "too old", "og upgrade", 5, {})

        with mock.patch.object(helper, "cmd_og_submit", side_effect=raise_stop):
            with self.assertRaises(og_desk.StopRun):
                roc._submit_with_retry(TASK, "m", "ok", "{}", self.take, log=lambda *_: None)
        self.assertEqual(calls[0], 1)

    def test_submit_with_retry_switched_off_failed_drop_returns_error(self):
        with mock.patch.object(helper, "cmd_og_submit", return_value=5), \
             mock.patch.object(og_desk, "status", return_value={"switches": {"off": [
                 {"cause": "rd", "switch": "kinds_off", "value": ["claim"]}
             ]}}), \
             mock.patch.object(roc, "drop", return_value=False) as dr:
            res = roc._submit_with_retry(TASK, "m", "ok", '{"total_tokens": 100}', self.take,
                                         log=lambda *_: None, skip_switched_off=True, kind="claim")
        self.assertEqual(res, "error")
        self.assertEqual(dr.call_args[0][3], {"total_tokens": 100})

        with mock.patch.object(helper, "cmd_og_submit", return_value=5), \
             mock.patch.object(og_desk, "status", return_value={"switches": {"off": [
                 {"cause": "rd", "switch": "kinds_off", "value": ["claim"]}
             ]}}), \
             mock.patch.object(roc, "drop", return_value=True):
            res_ok = roc._submit_with_retry(TASK, "m", "ok", "{}", self.take,
                                            log=lambda *_: None, skip_switched_off=True, kind="claim")
        self.assertEqual(res_ok, "switched_off")

    def test_end_to_end_helper_submit_retry_dedupes_usage_and_stop_run_propagates(self):
        self.hold()
        helper.og_build(TASK, {"stated": "not_stated"})
        self.og.sequence("submit", [
            ({"ok": False, "verb": "submit", "refused": "door-unreachable", "fact": "blip", "fix": "", "exit": 5}, 5),
            ({"ok": True, "verb": "submit", "stage": "sealed"}, 0),
        ])
        saved_waits = roc.SUBMIT_RETRY_WAITS_S
        roc.SUBMIT_RETRY_WAITS_S = (0, 0)
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                res = roc._submit_with_retry(
                    TASK, "m", "ok", json.dumps({"total_tokens": 500, "cost_usd": 0.01}),
                    self.take, log=lambda *_: None,
                )
        finally:
            roc.SUBMIT_RETRY_WAITS_S = saved_waits
        self.assertEqual(res, "submitted")
        rows = self.log()
        self.assertEqual([r["action"] for r in rows], ["error", "submitted"])
        self.assertEqual(sum((r.get("usage") or {}).get("total_tokens", 0) for r in rows), 500)
        self.assertAlmostEqual(sum((r.get("usage") or {}).get("cost_usd", 0.0) for r in rows), 0.01)

        # End-to-end StopRun(exit=5) on submit propagates immediately in 1 og call (never retried!)
        self.hold()
        helper.og_build(TASK, {"stated": "not_stated"})
        self.og.answer("submit", {"ok": False, "verb": "submit", "refused": "upgrade-tool", "fact": "old", "fix": "", "exit": 5}, 5)
        before = len(self.og.calls())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(og_desk.StopRun) as cm:
                roc._submit_with_retry(TASK, "m", "ok", "{}", self.take, log=lambda *_: None)
        self.assertEqual(cm.exception.code, "upgrade-tool")
        self.assertEqual(len(self.og.calls()) - before, 1)

        # End-to-end StopRun on drop propagates, while transient drop returns False leaving take.json held
        self.og.answer("drop", {"ok": False, "verb": "drop", "refused": "paused", "fact": "paused", "fix": "", "exit": 2}, 2)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(og_desk.StopRun):
                roc.drop(TASK, "why", "m", {})
        self.assertTrue(os.path.exists(helper.og_take_path(TASK)))

        self.og.answer("drop", {"ok": False, "verb": "drop", "refused": "door-unreachable", "fact": "down", "fix": "", "exit": 5}, 5)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertFalse(roc.drop(TASK, "why", "m", {}))
        self.assertTrue(os.path.exists(helper.og_take_path(TASK)))


class TestTransientCounterShowDrop(StateCase):
    """#30-5: transient DoorClosed/RetryLater in og_task_context drops with transient marker and is not blacklisted."""

    def test_counter_transient_og_show_not_files_missing_and_not_blacklisted(self):
        counter_take = dict(self.take, pack={
            "kind": "counter", "price": 6, "level": 0,
            "ask": {"plain": "Counter?", "payload": {"claim": "sha256:" + "e" * 64, "source_sha256": "sha256:" + "1" * 64}},
        })
        os.makedirs(helper.OG_STATE_DIR, exist_ok=True)
        helper._save_json(helper.og_take_path(TASK), counter_take)
        with mock.patch.object(helper, "og_task_context",
                               side_effect=og_desk.DoorClosed("door-unreachable", "timeout", "", 5, {})):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                r = roc.work_one(TASK, mock.Mock(usage={}), "m", 200, log=lambda *_: None)
        self.assertEqual(r, "dropped")
        drop_call = self.og.calls()[-1]
        self.assertEqual(drop_call["argv"][0], "drop")
        why_idx = drop_call["argv"].index("--why")
        self.assertEqual(drop_call["argv"][why_idx + 1], "taken-in-error")
        self.assertTrue(drop_call["argv"][why_idx + 2].startswith("transient:"))
        self.assertNotIn(TASK, roc.recently_given_back(24, helper.RUN_LOG))


class TestWithNoteFlag(StateCase):
    """Cross-module contract with dashboard.py: --with-note overrides config omit_note: true."""

    def _run_with_flags(self, cfg_omit_note: bool, extra_flags: list):
        cfg = os.path.join(self.state, "config.json")
        with open(cfg, "w") as f:
            json.dump({"owner_approved": True, "max_units_per_run": 1, "omit_note": cfg_omit_note}, f)
        self.og.answer("next", dict(self.take, ok=True, verb="next", cause="rd"))
        self.og.answer("submit", {"ok": True, "verb": "submit", "stage": "sealed"})
        reply = json.dumps({
            "stated": "stated", "relation": "inhibits", "effect": "positive",
            "note": "keep or strip me",
            "spans": ["Rapamycin inhibits MTOR in these cells"],
        })
        built = []
        orig_build = helper.og_build

        def spy_build(*a, **kw):
            res = orig_build(*a, **kw)
            built.append(res[1])
            return res

        class R:
            usage = {}

            def ask(self, prompt, first):
                return "SUCCESS", reply

        saved = (roc.make_reader, roc.STOP_FILE, helper.og_build)
        roc.make_reader = lambda a, c, b: (R(), "m")
        roc.STOP_FILE = os.path.join(self.state, "stop_requested")
        helper.og_build = spy_build
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = roc.main(["--config", cfg, "--allow-sleep"] + extra_flags)
        finally:
            roc.make_reader, roc.STOP_FILE, helper.og_build = saved
        self.assertEqual(rc, 0)
        return built[0]

    def test_with_note_overrides_config_omit_note_true(self):
        stripped = self._run_with_flags(True, [])
        self.assertNotIn("note", stripped)
        kept = self._run_with_flags(True, ["--with-note"])
        self.assertEqual(kept.get("note"), "keep or strip me")
        stripped_cli = self._run_with_flags(False, ["--no-note"])
        self.assertNotIn("note", stripped_cli)


class TestStopDuringStartupAndHeldTasks(StateCase):
    """#30-6 & #30-L1: stop_requested around ensure_server(), held_tasks() guards, no wasted extra_readers."""

    def test_stop_created_during_ensure_server_halts_before_run_and_stops_server(self):
        cfg = os.path.join(self.state, "config.json")
        with open(cfg, "w") as f:
            json.dump({"owner_approved": True, "max_units_per_run": 5}, f)
        stop_file = os.path.join(self.state, "stop_requested")
        # Stale pre-existing stop file BEFORE main() must be cleared before ensure_server
        open(stop_file, "w").close()
        fake_server = mock.Mock()

        def fake_ensure_server(settings, log_path):
            # Stale stop file should already be cleared by main() before ensure_server starts
            self.assertFalse(os.path.exists(stop_file))
            # User runs --stop while server is booting!
            open(stop_file, "w").close()
            return fake_server

        with mock.patch.object(roc, "STOP_FILE", stop_file), \
             mock.patch.object(roc, "WORKSPACE", self.state), \
             mock.patch.object(local_llm, "ensure_server", side_effect=fake_ensure_server), \
             mock.patch.object(roc, "run", side_effect=AssertionError("run() should not execute after startup stop")):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = roc.main(["--config", cfg, "--backend", "lmstudio", "--allow-sleep"])
        self.assertEqual(rc, 0)
        self.assertIn("Stop requested during startup", out.getvalue())
        fake_server.stop.assert_called_once()

    def test_held_tasks_honors_stop_requested_and_max_reader_errors(self):
        t1, t2, t3 = "1" * 64, "2" * 64, "3" * 64
        stop_file = os.path.join(self.state, "stop_requested")
        args = argparse.Namespace(timeout="5m", level="", wait_s=0, context_bytes=200, workers=1)
        worked = []

        def fake_work(tid, *a, **kw):
            worked.append(tid)
            if tid == t1:
                open(stop_file, "w").close()
            return "submitted"

        with mock.patch.object(roc, "STOP_FILE", stop_file), \
             mock.patch.object(roc, "make_reader", return_value=(mock.Mock(timeout_s=60, usage={}), "m")), \
             mock.patch.object(roc, "held_tasks", return_value=[t1, t2, t3]), \
             mock.patch.object(helper, "og_load_take", return_value=self.take), \
             mock.patch.object(roc, "work_one", side_effect=fake_work), \
             mock.patch.object(roc, "take_next", side_effect=AssertionError("should stop after held task 1")):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = roc.run(args, {}, "lmstudio", 10)
        self.assertEqual(rc, 0)
        self.assertEqual(worked, [t1])

        # Consecutive reader_errors inside held_tasks() must stop at MAX_READER_ERRORS (2), not burn task 3
        worked.clear()

        def fail_reader(tid, *a, **kw):
            worked.append(tid)
            return "reader_error"

        with mock.patch.object(roc, "STOP_FILE", stop_file), \
             mock.patch.object(roc, "make_reader", return_value=(mock.Mock(timeout_s=60, usage={}), "m")), \
             mock.patch.object(roc, "held_tasks", return_value=[t1, t2, t3]), \
             mock.patch.object(helper, "og_load_take", return_value=self.take), \
             mock.patch.object(roc, "work_one", side_effect=fail_reader):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc2 = roc.run(args, {}, "lmstudio", 10)
        self.assertEqual(rc2, 4)
        self.assertEqual(worked, [t1, t2])

    def test_no_extra_readers_created_when_active_kinds_empty_after_held_tasks(self):
        t1 = "1" * 64
        args = argparse.Namespace(timeout="5m", level="", wait_s=0, context_bytes=200,
                                  workers=4, kind="claim", skip_switched_off=True)
        mr_calls = [0]

        def fake_mr(*a, **kw):
            mr_calls[0] += 1
            return mock.Mock(timeout_s=60, usage={}), "m"

        with mock.patch.object(roc, "STOP_FILE", os.path.join(self.state, "stop_requested")), \
             mock.patch.object(roc, "make_reader", side_effect=fake_mr), \
             mock.patch.object(roc, "_filter_switched_off_at_start", return_value=("claim",)), \
             mock.patch.object(roc, "held_tasks", return_value=[t1]), \
             mock.patch.object(helper, "og_load_take", return_value=self.take), \
             mock.patch.object(roc, "work_one", return_value="switched_off"):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = roc.run(args, {}, "lmstudio", 10)
        self.assertEqual(rc, 0)
        self.assertEqual(mr_calls[0], 1)


class TestMultiWorkerShutdownAndLocking(StateCase):
    """#30-2 & #30-7: worker crash/SIGTERM shutdown under --workers > 1 and state_lock released during take_next()."""

    def test_worker_exception_sets_stop_event_and_prevents_other_worker_taking_more(self):
        args = argparse.Namespace(timeout="5m", level="", wait_s=0, context_bytes=200, workers=2)
        taken = [0]
        both_started = threading.Barrier(2, timeout=5)

        def fake_take(*a, **kw):
            taken[0] += 1
            return {"task": f"{taken[0]:064x}", "kind": "claim", "price": 3}

        def fake_work(tid, *a, **kw):
            idx = int(tid, 16)
            if idx <= 2:
                both_started.wait()
            if idx == 1:
                raise RuntimeError("unexpected worker crash")
            time.sleep(0.05)
            return "submitted"

        with mock.patch.object(roc, "STOP_FILE", os.path.join(self.state, "stop_requested")), \
             mock.patch.object(roc, "make_reader", side_effect=lambda *a: (mock.Mock(timeout_s=60, usage={}), "m")), \
             mock.patch.object(roc, "held_tasks", return_value=[]), \
             mock.patch.object(roc, "recently_given_back", return_value=set()), \
             mock.patch.object(roc, "recently_submitted", return_value=set()), \
             mock.patch.object(roc, "take_next", side_effect=fake_take), \
             mock.patch.object(roc, "work_one", side_effect=fake_work):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "unexpected worker crash"):
                    roc.run(args, {}, "lmstudio", None)
        # Worker 2 must NOT keep taking tasks after worker 1 crashed
        self.assertEqual(taken[0], 2)

    def test_sigterm_exits_promptly_under_multi_worker_until_stop(self):
        cfg_path = os.path.join(self.state, "config.json")
        ready_path = os.path.join(self.state, "ready")
        with open(cfg_path, "w") as f:
            json.dump({"owner_approved": True, "max_units_per_run": 100}, f)
        driver = textwrap.dedent(f"""
            import os, sys, threading, time
            sys.path.insert(0, {os.path.join(ROOT, "scripts")!r})
            import run_og_claims as roc
            roc.WORKSPACE = {self.state!r}
            roc.STOP_FILE = {os.path.join(self.state, "stop_requested")!r}
            counter = [0]
            lock = threading.Lock()
            class DummyReader:
                usage = {{}}
                timeout_s = 60
                def close(self): pass
            roc.make_reader = lambda a, c, b: (DummyReader(), "m")
            roc.held_tasks = lambda: []
            roc.recently_given_back = lambda *a, **k: set()
            roc.recently_submitted = lambda *a, **k: set()
            def fake_take(*a, **k):
                with lock:
                    counter[0] += 1
                    n = counter[0]
                return {{"task": f"{{n:064x}}", "kind": "claim", "price": 3}}
            def fake_work(tid, *a, **k):
                if not os.path.exists({ready_path!r}):
                    open({ready_path!r}, "w").write("1")
                time.sleep(0.05)
                return "submitted"
            roc.take_next = fake_take
            roc.work_one = fake_work
            sys.exit(roc.main(["--config", {cfg_path!r}, "--workers", "2", "--until-stop", "--allow-sleep"]))
        """)
        proc = subprocess.Popen([sys.executable, "-c", driver], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not os.path.exists(ready_path):
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f"exited early ({proc.returncode}): {out!r} {err!r}")
                time.sleep(0.02)
            self.assertTrue(os.path.exists(ready_path))
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 128 + signal.SIGTERM)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for s in (proc.stdout, proc.stderr):
                if s is not None:
                    s.close()

    def test_state_lock_not_held_across_take_next_wait(self):
        """Worker 2 hitting ReaderHalted must set stop_event immediately while worker 1 is blocked in take_next()."""
        args = argparse.Namespace(timeout="5m", level="", wait_s=0, context_bytes=200, workers=2)
        worker1_in_take = threading.Event()
        worker2_halted_at = [None]
        take_call = [0]

        def fake_take(*a, **kw):
            take_call[0] += 1
            if take_call[0] == 1:
                return {"task": "1" * 64, "kind": "claim", "price": 3}
            worker1_in_take.set()
            # Block until stop_event wakes us (or 5s timeout if state_lock were held!)
            ev = roc._active_stop_event
            self.assertIsNotNone(ev)
            ev.wait(5.0)
            return None

        def fake_work(tid, *a, **kw):
            self.assertTrue(worker1_in_take.wait(3.0), "worker 1 never entered blocking take_next")
            worker2_halted_at[0] = time.monotonic()
            raise roc.ReaderHalted("human_gate", "captcha")

        t0 = time.monotonic()
        with mock.patch.object(roc, "STOP_FILE", os.path.join(self.state, "stop_requested")), \
             mock.patch.object(roc, "make_reader", side_effect=lambda *a: (mock.Mock(timeout_s=60, usage={}), "m")), \
             mock.patch.object(roc, "held_tasks", return_value=[]), \
             mock.patch.object(roc, "recently_given_back", return_value=set()), \
             mock.patch.object(roc, "recently_submitted", return_value=set()), \
             mock.patch.object(roc, "take_next", side_effect=fake_take), \
             mock.patch.object(roc, "work_one", side_effect=fake_work):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = roc.run(args, {}, "lmstudio", 10)
        elapsed = time.monotonic() - t0
        self.assertEqual(rc, 4)
        self.assertIsNotNone(worker2_halted_at[0])
        self.assertLess(elapsed, 2.0, "ReaderHalted blocked waiting for take_next")


class TestLocalModelPnpRubricDetachAndErrors(unittest.TestCase):
    """#30-8, #30-11, #30-12, and low fixes (awake.wait, LocalServerError/AmbiguousModel in make_reader)."""

    def test_local_model_and_effort_override_updates_pnp_model(self):
        cfg = {"local_servers": {"lmstudio": {
            "model": "", "effort": "medium", "pnp_model": "muse-glimmer-1.5-q4-med",
        }}}
        with mock.patch.object(local_llm, "detect_served_model", return_value="muse-glimmer-1.5-q4"):
            r0, pnp0 = roc.make_reader(argparse.Namespace(model="", effort="", timeout="5m"), cfg, "lmstudio")
            self.assertEqual((r0.model, r0.effort, pnp0), ("muse-glimmer-1.5-q4", "medium", "muse-glimmer-1.5-q4-med"))

            r1, pnp1 = roc.make_reader(argparse.Namespace(model="override-model", effort="", timeout="5m"), cfg, "lmstudio")
            self.assertEqual((r1.model, r1.effort, pnp1), ("override-model", "medium", "override-model"))

            r2, pnp2 = roc.make_reader(argparse.Namespace(model="override-model", effort="high", timeout="5m"), cfg, "lmstudio")
            self.assertEqual((r2.model, r2.effort, pnp2), ("override-model", "high", "override-model-high"))

            r3, pnp3 = roc.make_reader(argparse.Namespace(model="", effort="high", timeout="5m"), cfg, "lmstudio")
            self.assertEqual((r3.model, r3.effort, pnp3), ("muse-glimmer-1.5-q4", "high", "muse-glimmer-1.5-q4-high"))

    def test_detach_plist_preserves_runtime_and_api_key_env_vars(self):
        env = {
            "PATH": "/usr/bin",
            "HOME": "/h",
            "RAREDX_OG": "/custom/og",
            "RAREDX_RUBRIC_DIR": "/custom/rubrics",
            "RAREDX_LOCAL_API_KEY": "local-secret",
            "AGY_GEMINI_HANDOFF_CLI": "/custom/gemini_handoff.py",
            "MY_CUSTOM_API_KEY": "custom-secret",
            "SECRET": "must-be-dropped",
        }
        p = roc.detach_plist(["python3", "run.py"], "/tmp/x.log", env, extra_env_keys=("MY_CUSTOM_API_KEY",))
        ev = p["EnvironmentVariables"]
        self.assertEqual(ev["RAREDX_OG"], "/custom/og")
        self.assertEqual(ev["RAREDX_RUBRIC_DIR"], "/custom/rubrics")
        self.assertEqual(ev["RAREDX_LOCAL_API_KEY"], "local-secret")
        self.assertEqual(ev["AGY_GEMINI_HANDOFF_CLI"], "/custom/gemini_handoff.py")
        self.assertEqual(ev["MY_CUSTOM_API_KEY"], "custom-secret")
        self.assertNotIn("SECRET", ev)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"local_servers": {"lmstudio": {"api_key_env": "MY_CUSTOM_API_KEY"}}}, f)
            cfg_p = f.name
        try:
            self.assertEqual(roc._config_api_key_envs(["--config", cfg_p]), ["MY_CUSTOM_API_KEY"])
            self.assertEqual(roc._config_api_key_envs([f"--config={cfg_p}"]), ["MY_CUSTOM_API_KEY"])
        finally:
            os.unlink(cfg_p)

    def test_relative_rubric_dir_resolves_against_workspace_from_other_cwd(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as other_cwd:
            rub_dir = os.path.join(ws, "state", "rubrics")
            os.makedirs(rub_dir)
            with open(os.path.join(rub_dir, "claim-rubric.md"), "w", encoding="utf-8") as f:
                f.write("# Custom WS Claim Rubric\nUnique marker XYZ.\n")
            old_cwd = os.getcwd()
            os.chdir(other_cwd)
            og_kinds.clear_cache()
            try:
                with mock.patch.object(roc, "WORKSPACE", ws), \
                     mock.patch.object(local_llm, "detect_served_model", return_value="m1"):
                    args = argparse.Namespace(model="", effort="", timeout="5m", rubric_dir="")
                    reader, _ = roc.make_reader(args, {"rubric_dir": "state/rubrics"}, "lmstudio")
                    self.assertIn("Unique marker XYZ.", reader.system)
                    resolved = roc._resolve_rubric_dir(argparse.Namespace(rubric_dir="state/rubrics"), {})
                    self.assertEqual(resolved, rub_dir)
            finally:
                os.chdir(old_cwd)
                og_kinds.clear_cache()

    def test_no_launch_local_server_errors_exit_cleanly_without_traceback(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "config.json")
            with open(cfg, "w") as f:
                json.dump({"owner_approved": True, "local_servers": {"lmstudio": {"model": ""}}}, f)
            for exc in (local_llm.LocalServerError("connection refused"),
                        local_llm.AmbiguousModel(["m1", "m2"])):
                err = io.StringIO()
                with mock.patch.object(roc, "WORKSPACE", td), \
                     mock.patch.object(roc, "STOP_FILE", os.path.join(td, "stop")), \
                     mock.patch.object(local_llm, "detect_served_model", side_effect=exc), \
                     redirect_stderr(err), redirect_stdout(io.StringIO()):
                    rc = roc.main(["--config", cfg, "--backend", "lmstudio", "--no-launch", "--allow-sleep"])
                self.assertEqual(rc, 4)
                self.assertIn("No task was taken", err.getvalue())

    def test_main_waits_on_awake_after_terminate(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "config.json")
            with open(cfg, "w") as f:
                json.dump({"owner_approved": True}, f)
            fake_awake = mock.Mock()
            fake_awake.poll.return_value = None
            with mock.patch.object(roc, "WORKSPACE", td), \
                 mock.patch.object(roc, "STOP_FILE", os.path.join(td, "stop")), \
                 mock.patch.object(roc, "keep_awake", return_value=fake_awake), \
                 mock.patch.object(roc, "run", return_value=0):
                rc = roc.main(["--config", cfg, "--backend", "claude"])
            self.assertEqual(rc, 0)
            fake_awake.terminate.assert_called_once()
            fake_awake.wait.assert_called_once_with(timeout=5)


class TestGeminiHandoffTabLeakFix(unittest.TestCase):
    """#31-2: GeminiHandoffReader must clean up previous tabs/sessions even on KeyboardInterrupt or TIMEOUT."""

    def _make_reader(self, cwd: str):
        route = gh.normalize_route("gemini-4-hydrogen", "medium", "chat")
        return roc.GeminiHandoffReader("/fake/cli", route, "RUBRIC", 60, cwd, port=9222)

    def test_keyboard_interrupt_during_task2_cleans_prev_tab_and_both_sessions(self):
        cwd = tempfile.mkdtemp(prefix="raredx-gh-test-")
        closed_tabs = []
        reset_sessions = []

        def fake_invoke(cli, text, d, session, route, timeout_s, first=True, port=None, no_launch=False):
            if session.endswith(":1"):
                return "SUCCESS", "{}", {}, {"tab_id": "TAB_1"}
            raise KeyboardInterrupt("user interrupt mid-task-2")

        with mock.patch.object(gh, "invoke_handoff", side_effect=fake_invoke), \
             mock.patch.object(gh, "close_tab_safe", side_effect=lambda p, tid: closed_tabs.append(tid) or True), \
             mock.patch.object(gh, "reset_session", side_effect=lambda cli, s, port=None: reset_sessions.append(s)):
            rdr = self._make_reader(cwd)
            st, _ = rdr.ask("prompt 1", True)
            self.assertEqual(st, "SUCCESS")
            with self.assertRaises(KeyboardInterrupt):
                rdr.ask("prompt 2", True)
            rdr.close()
        self.assertEqual(closed_tabs, ["TAB_1"])
        self.assertEqual(len(reset_sessions), 2)
        self.assertTrue(reset_sessions[0].endswith(":1"))
        self.assertTrue(reset_sessions[1].endswith(":2"))
        self.assertFalse(os.path.exists(cwd))

    def test_timeout_without_tab_id_still_cleans_prev_tab_and_sessions(self):
        cwd = tempfile.mkdtemp(prefix="raredx-gh-test-")
        closed_tabs = []
        reset_sessions = []

        def fake_invoke(cli, text, d, session, route, timeout_s, first=True, port=None, no_launch=False):
            if session.endswith(":1"):
                return "SUCCESS", "{}", {}, {"tab_id": "TAB_1"}
            return "TIMEOUT", "timed out", {}, {}

        with mock.patch.object(gh, "invoke_handoff", side_effect=fake_invoke), \
             mock.patch.object(gh, "close_tab_safe", side_effect=lambda p, tid: closed_tabs.append(tid) or True), \
             mock.patch.object(gh, "reset_session", side_effect=lambda cli, s, port=None: reset_sessions.append(s)):
            rdr = self._make_reader(cwd)
            rdr.ask("prompt 1", True)
            st, _ = rdr.ask("prompt 2", True)
            self.assertEqual(st, "TIMEOUT")
            self.assertEqual(closed_tabs, ["TAB_1"])
            self.assertEqual(len(reset_sessions), 1)
            rdr.close()
        self.assertEqual(closed_tabs, ["TAB_1"])
        self.assertEqual(len(reset_sessions), 2)
        self.assertFalse(os.path.exists(cwd))

    def test_reused_tab_id_is_not_closed_prematurely(self):
        cwd = tempfile.mkdtemp(prefix="raredx-gh-test-")
        closed_tabs = []
        reset_sessions = []

        def fake_invoke(cli, text, d, session, route, timeout_s, first=True, port=None, no_launch=False):
            return "SUCCESS", "{}", {}, {"tab_id": "SAME_TAB"}

        with mock.patch.object(gh, "invoke_handoff", side_effect=fake_invoke), \
             mock.patch.object(gh, "close_tab_safe", side_effect=lambda p, tid: closed_tabs.append(tid) or True), \
             mock.patch.object(gh, "reset_session", side_effect=lambda cli, s, port=None: reset_sessions.append(s)):
            rdr = self._make_reader(cwd)
            rdr.ask("prompt 1", True)
            rdr.ask("prompt 2", True)
            self.assertEqual(closed_tabs, [])  # SAME_TAB is still active!
            self.assertEqual(len(reset_sessions), 1)
            rdr.close()
        self.assertEqual(closed_tabs, ["SAME_TAB"])
        self.assertEqual(len(reset_sessions), 2)


if __name__ == "__main__":
    unittest.main()
