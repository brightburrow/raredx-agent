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
