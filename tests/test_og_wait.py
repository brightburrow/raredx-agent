"""og wait can wake with no task (a verdict landed, or the rules changed): the runner must not treat that as a take."""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import helper  # noqa: E402
import og_desk  # noqa: E402


class FakeOg:
    OgError, StopRun, NothingToDo = og_desk.OgError, og_desk.StopRun, og_desk.NothingToDo

    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def wait(self, timeout_s, model="", kind=""):
        self.calls.append(timeout_s)
        self.kinds = getattr(self, "kinds", []) + [kind]
        return self.answers.pop(0)


class TestOgWait(unittest.TestCase):
    def test_waits_again_after_a_verdict(self):
        og = FakeOg([{"woke": "verdict"}, {"task": "abc", "pack": {"kind": "claim"}}])
        self.assertEqual(helper._og_wait_for_task(og, 600, "m")["task"], "abc")
        self.assertEqual(len(og.calls), 2)

    def test_wait_asks_for_the_kind_this_client_answers(self):
        og = FakeOg([{"task": "abc", "pack": {"kind": "claim"}}])
        helper._og_wait_for_task(og, 600, "m", "claim")
        self.assertEqual(og.kinds, ["claim"])
        with mock.patch.object(og_desk, "run_og", return_value={}) as r:
            og_desk.wait(600, "m", "claim")
        self.assertEqual(r.call_args[0][0][:3], ["wait", "--kind", "claim"])

    def test_rules_change_stops_the_run(self):
        og = FakeOg([{"woke": "doctrine", "doctrine_version": "ffff00001111"}])
        with self.assertRaises(og_desk.StopRun) as e:
            helper._og_wait_for_task(og, 600, "m")
        self.assertIn("ffff00001111", e.exception.fact)

    def test_no_time_left_is_nothing_to_do(self):
        og = FakeOg([{"woke": "verdict"}] * 3)
        with mock.patch.object(helper.time, "time", side_effect=[0, 0, 590, 590]):
            with self.assertRaises(og_desk.NothingToDo):
                helper._og_wait_for_task(og, 600, "m")

    def test_take_without_task_id_is_never_dropped(self):
        og = FakeOg([])
        og.task_view = og_desk.task_view
        og.next_task = lambda kind, model, level: {"woke": "verdict"}
        og.drop = mock.Mock()
        with mock.patch.object(helper, "_og", return_value=og):
            with self.assertRaises(og_desk.OgError):
                helper.og_take_task("claim", "m")
        og.drop.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestGiveBackGuard(unittest.TestCase):
    def test_run_ends_after_three_other_kinds_in_a_row(self):
        import types
        import run_og_claims as roc
        reader = types.SimpleNamespace(timeout_s=60, usage={})
        views = [{"task": f"t{i}", "unexpected_kind": True} for i in range(10)]
        args = types.SimpleNamespace(timeout="15m", level="", wait_s=600, context_bytes=1500)
        with mock.patch.object(roc, "make_reader", return_value=(reader, "m")), \
             mock.patch.object(roc, "stop_requested", return_value=False), \
             mock.patch.object(roc, "held_tasks", return_value=[]), \
             mock.patch.object(roc, "take_next", side_effect=views) as tn, \
             mock.patch.object(roc, "work_one") as wo:
            self.assertEqual(roc.run(args, {}, "lmstudio", 500), 0)
        self.assertEqual(tn.call_count, roc.MAX_GIVEN_BACK)
        wo.assert_not_called()


class TestSkipGivenBack(unittest.TestCase):
    """og next re-offered one given-back paper 22 times in a row (12 Dec): read it once, then leave it alone."""

    def _run(self, views, work_result="dropped", skip=()):
        import types
        import run_og_claims as roc
        reader = types.SimpleNamespace(timeout_s=60, usage={})
        args = types.SimpleNamespace(timeout="15m", level="", wait_s=0, context_bytes=1500)
        with mock.patch.object(roc, "make_reader", return_value=(reader, "m")), \
             mock.patch.object(roc, "stop_requested", return_value=False), \
             mock.patch.object(roc, "held_tasks", return_value=[]), \
             mock.patch.object(roc, "recently_given_back", return_value=set(skip)), \
             mock.patch.object(roc, "take_next", side_effect=views) as tn, \
             mock.patch.object(roc, "drop") as dr, \
             mock.patch.object(roc, "work_one", return_value=work_result) as wo, \
             mock.patch("builtins.print"):
            roc.run(args, {}, "lmstudio", 500)
        return tn, dr, wo

    def test_a_task_given_back_is_not_read_again(self):
        views = [{"task": "p1", "kind": "paper", "price": 72}] * 3 + [None]
        tn, dr, wo = self._run(views)
        self.assertEqual(wo.call_count, 1)  # read once; the two repeats go straight back, unread
        self.assertEqual(dr.call_count, 2)
        self.assertFalse(tn.call_args_list[0].kwargs["prefer_board"])
        self.assertTrue(tn.call_args_list[2].kwargs["prefer_board"])
        self.assertIn("p1", tn.call_args_list[2].kwargs["exclude"])

    def test_repeats_end_the_run(self):
        import run_og_claims as roc
        views = [{"task": "old", "kind": "paper", "price": 72}] * 20
        tn, dr, wo = self._run(views, skip={"old"})
        wo.assert_not_called()
        self.assertEqual(dr.call_count, roc.MAX_REPEATS)

    def test_recently_given_back_reads_the_run_log(self):
        import datetime
        import json
        import tempfile
        import run_og_claims as roc
        now = datetime.datetime.now(datetime.timezone.utc)
        iso = lambda d: (now - d).isoformat().replace("+00:00", "Z")
        rows = [{"at": iso(datetime.timedelta(hours=1)), "unit": "a", "action": "released", "reason": "reader found nothing"},
                {"at": iso(datetime.timedelta(hours=30)), "unit": "b", "action": "released", "reason": "x"},
                {"at": iso(datetime.timedelta(hours=1)), "unit": "c", "action": "released", "reason": "unexpected kind"},
                {"at": iso(datetime.timedelta(hours=1)), "unit": "e", "action": "released", "reason": "reader timeout: 60s"},
                {"at": iso(datetime.timedelta(hours=1)), "unit": "f", "action": "released", "reason": "lease too short to read"},
                {"at": iso(datetime.timedelta(hours=1)), "unit": "h", "action": "released", "reason": "lease nearly over"},
                {"at": iso(datetime.timedelta(hours=1)), "unit": "g", "action": "released", "reason": "stopped from the dashboard (dashboard_stop_now)"},
                {"at": iso(datetime.timedelta(hours=1)), "unit": "i", "action": "released", "reason": "transient: og show failed (door-unreachable: blip)"},
                {"at": iso(datetime.timedelta(hours=1)), "unit": "d", "action": "submitted", "reason": "x"}]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write("\n".join(json.dumps(r) for r in rows) + "\n")
        self.assertEqual(roc.recently_given_back(24, f.name), {"a"})
        os.unlink(f.name)

    def test_take_next_wakes_immediately_when_stop_event_set(self):
        import threading
        import time
        import run_og_claims as roc
        ev = threading.Event()
        err = og_desk.DoorClosed("door-unreachable", "blip", "", 5, {})
        saved_waits = roc.RETRY_WAITS_S
        roc.RETRY_WAITS_S = (30,)
        t = threading.Timer(0.08, ev.set)
        t.start()
        t0 = time.monotonic()
        try:
            with mock.patch.object(roc.helper, "og_take_task", side_effect=err), \
                 mock.patch.object(roc, "take_from_board", return_value=None):
                res = roc.take_next("m", "", 0, log=lambda *_: None, stop_event=ev)
        finally:
            t.cancel()
            roc.RETRY_WAITS_S = saved_waits
        elapsed = time.monotonic() - t0
        self.assertIsNone(res)
        self.assertLess(elapsed, 2.0)

    def test_board_leaves_out_excluded_tasks(self):
        import run_og_claims as roc
        board = {"tasks": [{"id": c * 64, "kind": "paper", "you": "takeable"} for c in "abc"]}
        with mock.patch.object(roc.og_desk, "board", return_value=board), \
             mock.patch.object(roc.helper, "og_take_task", side_effect=lambda k, m, task: {"task": task}) as take:
            self.assertEqual(roc.take_from_board("m", kinds=("paper",), exclude={"a" * 64})["task"], "b" * 64)

    def test_empty_board_nothing_to_do_returns_none(self):
        import run_og_claims as roc
        err = roc.og_desk.NothingToDo("nothing-to-do", "empty board", "", 4, {})
        with mock.patch.object(roc.og_desk, "board", side_effect=err):
            self.assertIsNone(roc.take_from_board("m", log=lambda *_: None))

    def test_board_cache_avoids_refetching_and_keeps_untried_ids(self):
        import run_og_claims as roc
        board = {"tasks": [{"id": c * 64, "kind": "claim", "you": "takeable"} for c in "abcd"]}
        cache = roc.BoardCache(ttl_s=60.0)
        with mock.patch.object(roc.og_desk, "board", return_value=board) as bcall, \
             mock.patch.object(roc.helper, "og_take_task", side_effect=lambda k, m, task: {"task": task}):
            self.assertEqual(roc.take_from_board("m", kinds=("claim",), board_cache=cache)["task"], "a" * 64)
            self.assertEqual(roc.take_from_board("m", kinds=("claim",), board_cache=cache)["task"], "b" * 64)
            self.assertEqual(roc.take_from_board("m", kinds=("claim",), exclude={"c" * 64}, board_cache=cache)["task"], "d" * 64)
        self.assertEqual(bcall.call_count, 1)
