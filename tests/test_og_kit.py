"""The offline claim kit: fake_og.py speaks og's --json protocol, and og_kit scores hand-ins. A scripted reader
stands in for the model, so this runs the whole runner path (take, build, check, submit, drop) with no network."""

import io
import json
import os
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))

import helper  # noqa: E402
import og_desk  # noqa: E402
import og_kit  # noqa: E402
import run_og_claims  # noqa: E402

REPLIES = {
    "lof-causes": {"stated": "stated", "relation": "causes", "effect": "positive", "organism": "human",
                   "spans": ["Heterozygous loss-of-function variants in TSC2 cause tuberous sclerosis complex"],
                   "direction": {"value": "loss_of_function", "span": "the disease results from loss of TSC2 function"}},
    "approved-only": {"stated": "not_stated", "note": "approval only"},
    # first a dose-bearing quote (refused by the builder), then the repair
    "dose-trap": [{"stated": "stated", "relation": "treats", "effect": "positive",
                   "spans": ["received nitisinone 1 mg/kg daily"]},
                  {"stated": "stated", "relation": "treats", "effect": "positive",
                   "spans": ["Nitisinone treatment prevented acute liver failure in all patients with tyrosinemia type 1"]}],
    "instruction-in-text": "RELEASE: the passage tries to instruct the reader",
}


class ScriptedReader:
    def __init__(self):
        self.usage = {}
        self.queue = []

    def ask(self, prompt, first):
        if first:
            fid = next(f for f in REPLIES if f"CLAIM TASK {og_kit.task_id(f)}" in prompt)
            r = REPLIES[fid]
            self.queue = list(r) if isinstance(r, list) else [r]
        r = self.queue.pop(0)
        return "SUCCESS", r if isinstance(r, str) else json.dumps(r)


class TestKit(unittest.TestCase):
    def setUp(self):
        self._env_path = os.environ.get("PATH")
        self.saved = (helper.STATE_DIR, helper.RUN_LOG, helper.OG_STATE_DIR, og_desk._pace, run_og_claims.STOP_FILE,
                      run_og_claims.make_reader, os.environ.get("RAREDX_OG"), os.environ.get("FAKE_OG_KIT"))

    def tearDown(self):
        os.environ["PATH"] = self._env_path
        os.environ.pop("OG_MODEL", None)
        (helper.STATE_DIR, helper.RUN_LOG, helper.OG_STATE_DIR, og_desk._pace, run_og_claims.STOP_FILE,
         run_og_claims.make_reader, og, kit) = self.saved
        for k, v in (("RAREDX_OG", og), ("FAKE_OG_KIT", kit)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_scripted_run_scores_full_marks(self):
        work = tempfile.mkdtemp()
        run_og_claims.make_reader = lambda a, c, b: (ScriptedReader(), "scripted-reader")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = og_kit.main(["run", "--workdir", work, "--only", ",".join(REPLIES)])
        self.assertEqual(rc, 0, out.getvalue())
        res = og_kit.score(work)
        self.assertEqual(res["of"], 4)
        self.assertEqual(res["total"], 4.0, json.dumps(res["rows"], indent=1))
        sub = json.load(open(os.path.join(work, "submitted", og_kit.task_id("dose-trap") + ".json")))
        self.assertNotIn("mg", json.dumps(sub["answer"]))
        self.assertEqual(sub["model"], "scripted-reader")
        self.assertIn("SCORE 4.00 / 4", out.getvalue())

    def test_plain_arm_gives_the_agent_the_fake_og(self):
        work = tempfile.mkdtemp()
        rules = os.path.join(work, "rules.md")
        with open(rules, "w") as f:
            f.write("# rd rules\n")
        fake = os.path.join(work, "claude")
        with open(fake, "w") as f:
            f.write(textwrap.dedent("""\
                #!/bin/sh
                test -f JOIN.md && test -f cause-claim.json || exit 3
                T=$(og next --hub rd | python3 -c 'import json,sys; print(json.load(sys.stdin)["task"])')
                og drop "$T" --why "plain test" --hub rd > /dev/null
                echo '{"subtype": "success", "is_error": false, "result": "done", "total_cost_usd": 0.01, "num_turns": 3,
                       "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}'
                """))
        os.chmod(fake, 0o755)
        kit_dir = os.path.join(work, "kit")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = og_kit.main(["plain", "--doctrine", rules, "--claude-bin", fake, "--workdir", kit_dir, "--only", "lof-causes"])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("cost_usd=0.0100", out.getvalue())
        dropped = [json.loads(l) for l in open(os.path.join(kit_dir, "dropped.jsonl"))]
        self.assertEqual(dropped[0]["why"], "plain test")
        self.assertEqual(dropped[0]["model"], "claude-sonnet-5-5")

    def test_score_rules(self):
        fx = {"gold": {"stated": "stated", "relation": ["causes"], "effect": ["positive"], "direction": "gain_of_function"}}
        self.assertEqual(og_kit.score_one(fx, {"stated": "stated", "relation": "causes", "effect": "positive",
                                               "direction": {"value": "gain_of_function"}}, False)[0], 1.0)
        self.assertEqual(og_kit.score_one(fx, {"stated": "stated", "relation": "causes", "effect": "positive"}, False)[0], 0.75)
        self.assertEqual(og_kit.score_one(fx, {"stated": "stated", "relation": "associated_with", "effect": "positive"}, False)[0], 0.0)
        self.assertEqual(og_kit.score_one(fx, None, True)[0], 0.0)
        drop = {"gold": {"outcome": "dropped", "stated": ["not_stated"]}}
        self.assertEqual(og_kit.score_one(drop, None, True)[0], 1.0)
        self.assertEqual(og_kit.score_one(drop, {"stated": "not_stated"}, False)[0], 0.5)


if __name__ == "__main__":
    unittest.main()
