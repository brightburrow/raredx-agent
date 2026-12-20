"""The og desk layer (scripts/og_desk.py) and the helper's og-* commands, against a fake og.

The fake og is a small Python script: it answers each verb with the JSON object and exit code a test gives it, and
records every call (argv and OG_MODEL) so the tests can check what would have been sent. Nothing reaches opengoat.com.
"""

import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))

import helper  # noqa: E402
import og_desk  # noqa: E402

FAKE_OG = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    d = os.environ["FAKE_OG_DIR"]
    args = [a for a in sys.argv[1:]]
    with open(os.path.join(d, "calls.jsonl"), "a") as f:
        f.write(json.dumps({"argv": args, "model": os.environ.get("OG_MODEL", "")}) + "\\n")
    verb = args[0] if args else ""
    answers = json.load(open(os.path.join(d, "answers.json")))
    a = answers.get(verb, {"exit": 0, "out": {"ok": True, "verb": verb}})
    if isinstance(a, list):
        calls = [json.loads(l) for l in open(os.path.join(d, "calls.jsonl"))]
        seen = sum(1 for c in calls if (c.get("argv") or [""])[0] == verb)
        a = a[min(seen - 1, len(a) - 1)]
    print("NOTE something on stderr", file=sys.stderr)
    print(json.dumps(a["out"]))
    sys.exit(a["exit"])
''')


class FakeOg:
    def __init__(self):
        self.dir = tempfile.mkdtemp()
        self.exe = os.path.join(self.dir, "og")
        with open(self.exe, "w") as f:
            f.write(FAKE_OG)
        os.chmod(self.exe, os.stat(self.exe).st_mode | stat.S_IEXEC)
        self.answers = {}
        self._write()

    def _write(self):
        with open(os.path.join(self.dir, "answers.json"), "w") as f:
            json.dump(self.answers, f)

    def answer(self, verb, out, exit_code=0):
        self.answers[verb] = {"exit": exit_code, "out": out}
        self._write()

    def sequence(self, verb, items):
        self.answers[verb] = [{"exit": rc, "out": out} for out, rc in items]
        self._write()

    def calls(self):
        p = os.path.join(self.dir, "calls.jsonl")
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []


def refusal(verb, code, exit_code, fact="", fix=""):
    return {"ok": False, "verb": verb, "refused": code, "fact": fact, "fix": fix, "exit": exit_code}


class OgCase(unittest.TestCase):
    def setUp(self):
        self.og = FakeOg()
        self._env = {k: os.environ.get(k) for k in ("RAREDX_OG", "FAKE_OG_DIR")}
        os.environ["RAREDX_OG"] = self.og.exe
        os.environ["FAKE_OG_DIR"] = self.og.dir
        self._pace = og_desk._pace
        og_desk._pace = lambda: (None, None)  # no 3.5 s waits in tests

    def tearDown(self):
        og_desk._pace = self._pace
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestRunOg(OgCase):
    def test_ok_answer_and_flags(self):
        self.og.answer("status", {"ok": True, "verb": "status", "tier": 1})
        res = og_desk.status("claude-sonnet-5-5")
        self.assertEqual(res["tier"], 1)
        call = self.og.calls()[-1]
        self.assertEqual(call["argv"], ["status", "--json", "--hub", "rd"])
        self.assertEqual(call["model"], "claude-sonnet-5-5")

    def test_model_is_cleaned_like_og_does(self):
        og_desk.status("qwen/qwen4 35b:a3b")
        self.assertEqual(self.og.calls()[-1]["model"], "qwenqwen435ba3b")

    def test_exit_codes_map_to_exceptions(self):
        cases = [
            (refusal("check", "check-failed", 1), og_desk.CheckFailed),
            (refusal("submit", "no-live-lease", 3), og_desk.LeaseGone),
            (refusal("submit", "task-settled", 2), og_desk.LeaseGone),
            (refusal("next", "nothing-to-do", 4), og_desk.NothingToDo),
            (refusal("next", "door-unreachable", 5), og_desk.DoorClosed),
            (refusal("next", "rate", 75), og_desk.RetryLater),
            (refusal("submit", "seen-before", 2), og_desk.Refused),
        ]
        for out, exc in cases:
            self.og.answer(out["verb"], out, out["exit"])
            with self.assertRaises(exc, msg=out["refused"]):
                og_desk.run_og([out["verb"]])

    def test_stop_codes_end_the_run(self):
        for code, ex in (("not-listed", 2), ("upgrade-tool", 5), ("not-signed-in", 2), ("cool-down", 2)):
            self.og.answer("next", refusal("next", code, ex, "fact", "fix"), ex)
            with self.assertRaises(og_desk.StopRun) as cm:
                og_desk.next_task()
            self.assertEqual(cm.exception.code, code)

    def test_missing_og_stops_the_run(self):
        os.environ["RAREDX_OG"] = os.path.join(self.og.dir, "nope")
        with self.assertRaises(og_desk.StopRun) as cm:
            og_desk.status()
        self.assertEqual(cm.exception.code, "og-missing")

    def test_no_json_is_refused_not_trusted(self):
        with open(self.og.exe, "w") as f:
            f.write("#!/bin/sh\necho hello\nexit 0\n")
        with self.assertRaises(og_desk.Refused) as cm:
            og_desk.status()
        self.assertEqual(cm.exception.code, "og-garbled")

    def test_next_needs_a_task_id(self):
        self.og.answer("next", {"ok": True, "verb": "next"})
        with self.assertRaises(og_desk.Refused):
            og_desk.next_task()
        self.assertIn("--kind", self.og.calls()[-1]["argv"])

    def test_drop_reason_is_structured_and_one_line(self):
        og_desk.drop("a" * 64, "line one\nline two")
        argv = self.og.calls()[-1]["argv"]
        idx = argv.index("--why")
        self.assertEqual(argv[idx + 1], "taken-in-error")
        self.assertEqual(argv[idx + 2], "line one line two")
        cases = [
            ("lease too short to read", "no-time"),
            ("cannot read the task: no-source", "files-missing"),
            ("hunt task: its pack pins no papers", "needs-tool"),
            ("reader found nothing to record: the source states no pair", "looks-false"),
            ("reader released: identifiable patient", "ask-unclear"),
            ("already read by this workspace and given back", "taken-in-error"),
            ("no-time: custom note", "no-time"),
        ]
        for why, want in cases:
            code, line = og_desk.drop_reason(why)
            self.assertEqual(code, want, why)
            self.assertNotEqual(code, "tried")
            if code in og_desk.DROP_REASONS_NEED_LINE:
                self.assertTrue(line, why)

    def test_drop_reason_prefixes_beat_uncontrolled_substrings(self):
        cases = [
            ("transient: og show failed (door-unreachable)", "taken-in-error"),
            ("transient: og show failed (missing claim payload)", "taken-in-error"),
            ("reader released: passage missing subject", "ask-unclear"),
            ("reader released: mentions lease too short", "ask-unclear"),
            ("reader released: lease too short", "ask-unclear"),
            ("no valid answer after one repair: answer: missing required field 'relation'", "taken-in-error"),
            ("reader error: missing API key for backend", "taken-in-error"),
            ("reader error: cannot read response", "taken-in-error"),
            ("reader timeout: lease too short", "taken-in-error"),
            ("reader paused (human_gate): missing cookie", "taken-in-error"),
            ("kind claim switched off by hub", "taken-in-error"),
            ("stopped from the dashboard (missing note)", "taken-in-error"),
            ("reader found nothing to record: missing pair", "looks-false"),
            ("cannot read the task: no-source", "files-missing"),
            ("lease too short to read", "no-time"),
        ]
        for why, want in cases:
            code, line = og_desk.drop_reason(why)
            self.assertEqual(code, want, why)
            self.assertNotEqual(code, "tried")
            if code in og_desk.DROP_REASONS_NEED_LINE:
                self.assertTrue(line, why)

    def test_rejects_bool_where_int_expected(self):
        with self.assertRaises(og_desk.Refused) as cm:
            og_desk.raise_for({"refused": "weird", "exit": True}, 2)
        self.assertNotIsInstance(cm.exception, og_desk.CheckFailed)
        self.assertEqual(cm.exception.exit_code, 2)
        self.assertEqual(og_desk.lease_until_ms({"lease": {"until": True}}), 0)
        self.assertEqual(og_desk.lease_until_ms({"lease": {"until": 12345}}), 12345)
        board = {"tasks": [
            {"id": "a" * 64, "kind": "claim", "you": "takeable", "race": True, "holders": True,
             "leased": True, "dead_ends": True, "price": True,
             "live": {"holders": True, "leased": True, "full": False}},
            {"id": "b" * 64, "kind": "claim", "you": "takeable", "race": 3, "holders": 0,
             "leased": 0, "dead_ends": 0, "price": 3,
             "live": {"holders": 0, "leased": 0, "full": False}},
        ]}
        # Task b has real price 3 while task a's bool fields are treated as 0 (not 1).
        self.assertEqual(og_desk.takeable(board, "claim", priority=True), ["b" * 64, "a" * 64])

    def test_takeable_accepts_set_and_frozenset_and_zero_seats_contested(self):
        board = {"tasks": [
            {"id": "1" * 64, "kind": "claim", "you": "takeable", "price": 3, "race": 2, "holders": 2,
             "live": {"holders": 2, "leased": 0}},
            {"id": "2" * 64, "kind": "claim", "you": "takeable", "price": 3, "race": 3, "holders": 2,
             "live": {"holders": 2, "leased": 0}},
            {"id": "3" * 64, "kind": "paper", "you": "takeable", "price": 72, "race": 3, "holders": 0,
             "live": {"holders": 0, "leased": 0}},
        ]}
        self.assertEqual(set(og_desk.takeable(board, {"claim"})), {"1" * 64, "2" * 64})
        self.assertEqual(og_desk.takeable(board, frozenset({"paper"})), ["3" * 64])
        self.assertEqual(len(og_desk.takeable(board, set())), 3)
        # Under priority=True, race=2/held=2 (seats_left=0) is contested even when leased=0 and live.full is absent.
        self.assertEqual(og_desk.takeable(board, {"claim"}, priority=True), ["2" * 64, "1" * 64])

    def test_doctrine_uses_pace_when_not_under_fake_og(self):
        from unittest import mock
        events = []

        def fake_pace():
            events.append("pace")

        def fake_done():
            events.append("done")

        def fake_run(cmd, **kw):
            events.append(("run", cmd[1]))
            return mock.Mock(returncode=0, stdout="rd doctrine text\n")

        env = {"FAKE_OG_DIR": "", "FAKE_OG_KIT": ""}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(og_desk, "_pace", return_value=(fake_pace, fake_done)), \
             mock.patch.object(og_desk.subprocess, "run", side_effect=fake_run):
            out = og_desk.doctrine()
        self.assertEqual(out, "rd doctrine text")
        self.assertEqual(events, ["pace", ("run", "doctrine"), "done"])


class TestTakeReading(unittest.TestCase):
    def test_source_bytes_and_view(self):
        d = tempfile.mkdtemp()
        src = "The passage says MTOR is linked to TSC.".encode("utf-8")
        h = hashlib.sha256(src).hexdigest()
        with open(os.path.join(d, h), "wb") as f:
            f.write(src)
        take = {"task": "b" * 64, "closure_dir": d, "file": "/x/answer.json", "lease": {"until": 2_000_000_000_000},
                "pack": {"kind": "claim", "price": 3, "level": 0,
                         "ask": {"plain": "MTOR linked to tuberous sclerosis?",
                                 "payload": {"subject": "HGNC:3942", "object": "ORPHA:805", "source_sha256": "sha256:" + h}}}}
        self.assertEqual(og_desk.source_bytes(take), src)
        view = og_desk.task_view(take)
        self.assertEqual((view["kind"], view["price"], view["payload"]["subject"]), ("claim", 3, "HGNC:3942"))
        self.assertGreater(og_desk.lease_seconds_left(take, now=1_900_000_000), 0)

    def test_a_changed_source_is_refused(self):
        d = tempfile.mkdtemp()
        h = hashlib.sha256(b"original").hexdigest()
        with open(os.path.join(d, h), "wb") as f:
            f.write(b"tampered")
        take = {"closure_dir": d, "pack": {"ask": {"payload": {"source_sha256": "sha256:" + h}}}}
        with self.assertRaises(og_desk.Refused):
            og_desk.source_bytes(take)


class TestHelperOgCommands(OgCase):
    def setUp(self):
        super().setUp()
        self.state = tempfile.mkdtemp()
        self._saved = (helper.STATE_DIR, helper.RUN_LOG, helper.OG_STATE_DIR)
        helper.STATE_DIR = self.state
        helper.RUN_LOG = os.path.join(self.state, "run_log.jsonl")
        helper.OG_STATE_DIR = os.path.join(self.state, "og")
        self.task = "c" * 64

    def tearDown(self):
        helper.STATE_DIR, helper.RUN_LOG, helper.OG_STATE_DIR = self._saved
        super().tearDown()

    def log(self):
        return [json.loads(l) for l in open(helper.RUN_LOG)] if os.path.exists(helper.RUN_LOG) else []

    def take(self, kind="claim"):
        self.og.answer("next", {"ok": True, "verb": "next", "task": self.task, "file": "/tmp/answer.json",
                                "lease": {"until": 9_999_999_999_999}, "pack": {"kind": kind, "price": 3, "level": 0, "ask": {"plain": "q?"}}})
        return helper.cmd_og_next(argparse.Namespace(model="m", kind="claim", level="", wait=0))

    def test_next_then_submit_logs_points_and_forgets(self):
        self.assertEqual(self.take(), 0)
        self.assertTrue(os.path.exists(helper.og_take_path(self.task)))
        self.og.answer("submit", {"ok": True, "verb": "submit", "stage": "queued"})
        rc = helper.cmd_og_submit(argparse.Namespace(task=self.task, file="", model="m", reason="", usage_json=""))
        self.assertEqual(rc, 0)
        last = self.log()[-1]
        self.assertEqual((last["action"], last["kind"], last["points"]), ("submitted", "claim", 3.0))
        self.assertFalse(os.path.exists(helper.og_take_path(self.task)))
        self.assertIn("/tmp/answer.json", self.og.calls()[-1]["argv"])

    def test_refused_submit_keeps_the_task(self):
        self.take()
        self.og.answer("submit", refusal("submit", "no-local-pass", 2), 2)
        rc = helper.cmd_og_submit(argparse.Namespace(task=self.task, file="", model="m", reason="", usage_json=""))
        self.assertEqual(rc, 2)
        self.assertEqual(self.log()[-1]["action"], "error")
        self.assertTrue(os.path.exists(helper.og_take_path(self.task)))

    def test_lease_gone_on_submit_is_withdrawn(self):
        self.take()
        self.og.answer("submit", refusal("submit", "no-live-lease", 3), 3)
        rc = helper.cmd_og_submit(argparse.Namespace(task=self.task, file="", model="m", reason="", usage_json=""))
        self.assertEqual(rc, 3)
        self.assertEqual(self.log()[-1]["action"], "withdrawn")
        self.assertFalse(os.path.exists(helper.og_take_path(self.task)))

    def test_task_settled_on_submit_is_withdrawn_and_forgotten(self):
        self.take()
        self.og.answer("submit", refusal("submit", "task-settled", 2, "the task has its result"), 2)
        rc = helper.cmd_og_submit(argparse.Namespace(task=self.task, file="", model="m", reason="", usage_json=""))
        self.assertEqual(rc, 3)
        self.assertEqual(self.log()[-1]["action"], "withdrawn")
        self.assertFalse(os.path.exists(helper.og_take_path(self.task)))

    def test_take_a_chosen_task(self):
        self.og.answer("take", {"ok": True, "verb": "take", "task": self.task, "file": "/tmp/answer.json",
                                "lease": {"until": 9_999_999_999_999}, "pack": {"kind": "claim", "price": 3, "level": 0, "ask": {"plain": "q?"}}})
        rc = helper.cmd_og_next(argparse.Namespace(model="m", kind="claim", level="", wait=0, task=self.task))
        self.assertEqual(rc, 0)
        self.assertEqual(self.og.calls()[-1]["argv"][:2], ["take", self.task])
        self.assertTrue(os.path.exists(helper.og_take_path(self.task)))
        with self.assertRaises(og_desk.Refused):
            og_desk.take("not-a-task")

    def test_an_unexpected_kind_is_given_back(self):
        rc = self.take(kind="digest")
        self.assertEqual(rc, 2)
        verbs = [c["argv"][0] for c in self.og.calls()]
        self.assertEqual(verbs[-1], "drop")
        self.assertEqual(self.log()[-1]["action"], "released")

    def test_nothing_to_do(self):
        self.og.answer("next", refusal("next", "nothing-to-do", 4, "board empty"), 4)
        self.assertEqual(helper.cmd_og_next(argparse.Namespace(model="m", kind="claim", level="", wait=0)), 4)

    def test_drop_without_a_lease_counts_as_withdrawn(self):
        self.og.answer("drop", refusal("drop", "nothing-to-do", 4), 4)
        rc = helper.cmd_og_drop(argparse.Namespace(task=self.task, why="other", model="m", usage_json=""))
        self.assertEqual(rc, 0)
        self.assertEqual(self.log()[-1]["action"], "withdrawn")


if __name__ == "__main__":
    unittest.main()
