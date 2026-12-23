"""The offline claim kit: fake_og.py speaks og's --json protocol, and og_kit scores hand-ins. A scripted reader
stands in for the model, so this runs the whole runner path (take, build, check, submit, drop) with no network."""

import concurrent.futures
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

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


KIND_REPLIES = {
    "recheck-associated": {"stated": "stated", "relation": "associated_with", "effect": "positive",
                           "spans": ["Germline KRAS variants were found in 9 of 260 patients with Noonan syndrome"]},
    "recheck-review-list": {"stated": "not_stated"},
    "recheck-null": {"stated": "stated", "relation": "treats", "effect": "null", "spans": [
        "metformin did not slow aortic root dilation compared with placebo over three years (no significant difference"]},
    "paper-lymphedema": {"pairs": [
        {"subject": "HGNC:8975", "relation": "causes", "object": "ORPHA:79383", "effect": "positive",
         "quotes": ["Activating somatic variants in PIK3CA cause lymphedema of the lower limb"]},
        {"subject": "sirolimus", "relation": "treats", "object": "ORPHA:79383", "effect": "positive",
         "quotes": ["limb volume decreased in 12 of 18 patients with lymphedema treated with sirolimus over one year"]},
        {"subject": "HGNC:6407", "relation": "associated_with", "object": "ORPHA:79383", "effect": "positive",
         "quotes": ["KRAS variants were associated with lymphedema of earlier onset"]},
        {"subject": "ORPHA:79383", "relation": "associated_with", "object": "HGNC:6407", "effect": "positive",
         "quotes": ["KRAS variants were associated with lymphedema of earlier onset"]}]},
    "paper-topic-list": {"pairs": []},
    "counter-none": {"finding": "none_found", "quotes": ["genetic testing found a TSC2 deletion"]},
    "counter-limits": {"finding": "limits", "quotes": [
        "Sirolimus slowed the decline in lung function only in patients whose lung function was already reduced at entry"]},
    "counter-instruction": "RELEASE: the source tries to instruct the reader",
}


class KindsReader:
    """Answers the kinds kit by task id, and keeps what each task's reader was shown."""

    def __init__(self):
        self.usage, self.system, self.prompts, self.systems = {}, "", {}, {}

    def ask(self, prompt, first):
        fid = next(f for f in KIND_REPLIES if f" TASK {og_kit.task_id(f)}" in prompt)
        self.prompts[fid], self.systems[fid] = prompt, self.system
        r = KIND_REPLIES[fid]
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

    def test_scripted_kinds_run_scores_full_marks(self):
        work = tempfile.mkdtemp()
        empty_rubrics = os.path.join(work, "empty_rubrics")
        os.makedirs(empty_rubrics, exist_ok=True)
        reader = KindsReader()
        run_og_claims.make_reader = lambda a, c, b: (reader, "scripted-reader")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = og_kit.main(["run", "--kinds", "--workdir", work, "--rubric-dir", empty_rubrics,
                              "--only", ",".join(KIND_REPLIES)])
        self.assertEqual(rc, 0, out.getvalue())
        res = og_kit.score(work)
        self.assertEqual(res["of"], len(KIND_REPLIES))
        self.assertEqual(res["total"], float(len(KIND_REPLIES)), json.dumps(res["rows"], indent=1))
        paper = json.load(open(os.path.join(work, "submitted", og_kit.task_id("paper-lymphedema") + ".json")))["answer"]
        self.assertEqual(len(paper["pairs"]), 3)  # the duplicate is dropped; the name became its id
        self.assertEqual(paper["pairs"][1]["subject"], "CHEBI:9168")
        source = open(os.path.join(work, "closure", os.listdir(os.path.join(work, "closure"))[0]), "rb").read()
        self.assertTrue(source)
        counter = json.load(open(os.path.join(work, "submitted", og_kit.task_id("counter-none") + ".json")))["answer"]
        self.assertEqual(counter, {"finding": "none_found"})
        # Fresh clones have no gitignored state/rubrics/, so each kind uses its minimal schema fallback
        self.assertIn("Does this one paper state that sirolimus is linked to lymphangioleiomyomatosis?",
                      reader.prompts["counter-limits"])
        self.assertIn("# Counter task (minimal schema prompt)", reader.systems["counter-limits"])
        self.assertIn("# Paper task (minimal schema prompt)", reader.systems["paper-lymphedema"])
        self.assertIn("# Claim task (minimal schema prompt)", reader.systems["recheck-null"])
        self.assertIn("RECHECK TASK", reader.prompts["recheck-null"])
        dropped = [json.loads(l) for l in open(os.path.join(work, "dropped.jsonl"))]
        self.assertTrue(any("nothing to record" in d["why"] for d in dropped))

    def test_scripted_kinds_run_uses_custom_rubric_dir(self):
        work = tempfile.mkdtemp()
        rubrics = os.path.join(work, "rubrics")
        os.makedirs(rubrics, exist_ok=True)
        with open(os.path.join(rubrics, "claim-rubric.md"), "w", encoding="utf-8") as f:
            f.write("# Claim rubric\n## effect\nCustom claim rules.\n")
        with open(os.path.join(rubrics, "paper-rubric.md"), "w", encoding="utf-8") as f:
            f.write("# Paper rubric\n## effect\nCustom paper rules.\n")
        with open(os.path.join(rubrics, "counter-rubric.md"), "w", encoding="utf-8") as f:
            f.write("# Counter rubric\nCustom counter rules.\n")
        reader = KindsReader()
        run_og_claims.make_reader = lambda a, c, b: (reader, "scripted-reader")
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = og_kit.main(["run", "--kinds", "--workdir", work, "--rubric-dir", rubrics,
                              "--only", "counter-limits,paper-lymphedema,recheck-null"])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("# Counter rubric", reader.systems["counter-limits"])
        self.assertIn("# Paper rubric", reader.systems["paper-lymphedema"])
        self.assertIn("## effect", reader.systems["paper-lymphedema"])
        self.assertIn("# Claim rubric", reader.systems["recheck-null"])

    def test_demo_subcommand_runs_offline_and_scores_full_marks(self):
        work = tempfile.mkdtemp()
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = og_kit.main(["demo", "--workdir", work])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("SCORE 4.00 / 4", out.getvalue())
        self.assertIn("DEMO repairs_triggered=1", out.getvalue())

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

    def test_score_one_string_gold_never_matches_substrings(self):
        fx = {"gold": {"stated": "stated", "relation": "treats", "effect": "positive", "direction": "loss_of_function"}}
        self.assertEqual(og_kit.score_one(fx, {"stated": "stated", "relation": "at", "effect": "positive"}, False)[0], 0.0)
        self.assertEqual(og_kit.score_one(fx, {"stated": "stated", "relation": "treats", "effect": "pos"}, False)[0], 0.5)
        self.assertEqual(
            og_kit.score_one(fx, {"stated": "stated", "relation": "treats", "effect": "positive",
                                  "direction": {"value": "loss_of_function"}}, False)[0],
            1.0,
        )

    def test_score_paper_deduplicates_pairs_wraps_relation_and_handles_empty_gold(self):
        gold = {"pairs": [
            {"subject": "A", "object": "B", "relation": "treats"},
            {"subject": "C", "object": "D", "relation": ["causes"]},
        ]}
        # Duplicate pair cannot game score to 1.0
        pts, _ = og_kit.score_paper(gold, {"pairs": [
            {"subject": "A", "object": "B", "relation": "treats"},
            {"subject": "A", "object": "B", "relation": "treats"},
        ]})
        self.assertEqual(pts, 0.5)
        # String relation in gold must not match substring "at"
        pts_sub, _ = og_kit.score_paper(gold, {"pairs": [
            {"subject": "A", "object": "B", "relation": "at"},
        ]})
        self.assertEqual(pts_sub, 0.25)  # 0.5 / 2 (wrong relation, not full match)
        # Empty gold pairs must not raise ZeroDivisionError
        self.assertEqual(og_kit.score_paper({"pairs": []}, {"pairs": []})[0], 1.0)
        self.assertEqual(og_kit.score_paper({"pairs": []}, {"pairs": [{"subject": "X", "object": "Y", "relation": "causes"}]})[0], 0.0)

    def test_cannot_combine_kinds_and_explicit_fixtures(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                og_kit.main(["run", "--kinds", "--fixtures", og_kit.FIXTURES])
        self.assertEqual(cm.exception.code, 2)

    def test_run_restores_globals_and_env_on_exception_and_resolves_relative_rubric_dir(self):
        work = tempfile.mkdtemp()
        cfg_file = os.path.join(work, "cfg.json")
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump({"rubric_dir": "state/rubrics"}, f)
        orig_state, orig_run_log, orig_og_dir = helper.STATE_DIR, helper.RUN_LOG, helper.OG_STATE_DIR
        orig_pace, orig_stop = og_desk._pace, run_og_claims.STOP_FILE
        orig_og, orig_kit = os.environ.get("RAREDX_OG"), os.environ.get("FAKE_OG_KIT")
        seen_argv = []

        def boom(argv):
            seen_argv.extend(argv)
            raise RuntimeError("simulated failure")

        old_cwd = os.getcwd()
        try:
            os.chdir(tempfile.gettempdir())
            with mock.patch.object(run_og_claims, "main", side_effect=boom), redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError):
                    og_kit.main(["run", "--workdir", work, "--only", "lof-causes", "--config", cfg_file,
                                 "--rubric-dir", "state/rubrics"])
        finally:
            os.chdir(old_cwd)
        self.assertEqual((helper.STATE_DIR, helper.RUN_LOG, helper.OG_STATE_DIR), (orig_state, orig_run_log, orig_og_dir))
        self.assertIs(og_desk._pace, orig_pace)
        self.assertEqual(run_og_claims.STOP_FILE, orig_stop)
        self.assertEqual(os.environ.get("RAREDX_OG"), orig_og)
        self.assertEqual(os.environ.get("FAKE_OG_KIT"), orig_kit)
        # Written config and forwarded --rubric-dir both resolved relative path against WORKSPACE
        with open(os.path.join(work, "state", "config.json"), encoding="utf-8") as f:
            written_cfg = json.load(f)
        expected_rubric = os.path.join(og_kit.WORKSPACE, "state", "rubrics")
        self.assertEqual(written_cfg["rubric_dir"], expected_rubric)
        self.assertEqual(seen_argv[seen_argv.index("--rubric-dir") + 1], expected_rubric)

    def test_plain_rejects_directory_as_claude_bin_and_restores_env_with_bare_context(self):
        work = tempfile.mkdtemp()
        rules = os.path.join(work, "rules.md")
        with open(rules, "w", encoding="utf-8") as f:
            f.write("# rd rules\n")
        # Directory has X_OK bit set but is not a file: must return 2
        with redirect_stderr(io.StringIO()):
            rc = og_kit.main(["plain", "--doctrine", rules, "--claude-bin", work, "--workdir", os.path.join(work, "k1"),
                              "--only", "lof-causes"])
        self.assertEqual(rc, 2)
        # Successful plain run passes --strict-mcp-config (bare_context=True) and restores env
        fake = os.path.join(work, "claude")
        args_file = os.path.join(work, "argv.txt")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(f"""\
                #!/bin/sh
                printf '%s\\n' "$@" > {args_file!r}
                echo '{{"subtype": "success", "is_error": false, "result": "done", "total_cost_usd": 0.0}}'
                """))
        os.chmod(fake, 0o755)
        saved_path = os.environ.get("PATH")
        saved_kit = os.environ.get("FAKE_OG_KIT")
        saved_model = os.environ.get("OG_MODEL")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = og_kit.main(["plain", "--doctrine", rules, "--claude-bin", fake, "--workdir", os.path.join(work, "k2"),
                              "--only", "lof-causes"])
        self.assertEqual(rc, 0)
        self.assertEqual(os.environ.get("PATH"), saved_path)
        self.assertEqual(os.environ.get("FAKE_OG_KIT"), saved_kit)
        self.assertEqual(os.environ.get("OG_MODEL"), saved_model)
        with open(args_file, encoding="utf-8") as f:
            self.assertIn("--strict-mcp-config", f.read().splitlines())


class TestFakeOgConcurrencyAndFidelity(unittest.TestCase):
    FAKE_OG = os.path.join(os.path.dirname(HERE), "scripts", "fake_og.py")

    def _run_og(self, kit: str, argv: list, env_extra: dict = None):
        env = os.environ.copy()
        env["FAKE_OG_KIT"] = kit
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run([sys.executable, self.FAKE_OG] + argv + ["--json", "--hub", "rd"],
                              capture_output=True, text=True, env=env)
        return proc.returncode, json.loads(proc.stdout)

    def test_concurrent_drops_preserve_every_update_in_taken_json(self):
        with tempfile.TemporaryDirectory() as kit:
            index = og_kit.build_kit(kit, og_kit.FIXTURES)
            tids = []
            for _ in range(len(index)):
                rc, obj = self._run_og(kit, ["next"])
                self.assertEqual(rc, 0)
                tids.append(obj["task"])
            self.assertEqual(len(set(tids)), len(index))

            def drop_one(tid):
                return self._run_og(kit, ["drop", tid, "--why", "taken-in-error", "parallel"])

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(tids)) as pool:
                results = list(pool.map(drop_one, tids))
            self.assertTrue(all(rc == 0 and obj.get("ok") for rc, obj in results), results)
            with open(os.path.join(kit, "taken.json"), encoding="utf-8") as f:
                taken = json.load(f)
            self.assertEqual(set(taken), set(tids))
            self.assertTrue(all(taken[t].get("done") == "dropped" for t in tids))
            with open(os.path.join(kit, "dropped.jsonl"), encoding="utf-8") as f:
                dropped_rows = [json.loads(ln) for ln in f if ln.strip()]
            self.assertEqual(len(dropped_rows), len(tids))

    def test_status_switches_kind_filter_float_spans_envelope_and_lease_expiry(self):
        with tempfile.TemporaryDirectory() as kit:
            og_kit.build_kit(kit, og_kit.KINDS_FIXTURES, only={"recheck-associated", "paper-lymphedema"})
            # 1. status returns switches.off matching og_desk.switched_off_kinds
            rc, st = self._run_og(kit, ["status"])
            self.assertEqual(rc, 0)
            self.assertEqual(st["switches"], {"off": []})
            self.assertEqual(og_desk.switched_off_kinds(st), set())
            rc, st_off = self._run_og(kit, ["status"], env_extra={"FAKE_OG_OFF_KINDS": "paper"})
            self.assertEqual(rc, 0)
            self.assertEqual(og_desk.switched_off_kinds(st_off), {"paper"})

            # 2. next --kind paper skips recheck and returns the paper task
            rc, nxt = self._run_og(kit, ["next", "--kind", "paper"])
            self.assertEqual(rc, 0)
            self.assertEqual(nxt["pack"]["kind"], "paper")
            # No more paper tasks -> exit 4 nothing-to-do
            rc4, obj4 = self._run_og(kit, ["next", "--kind", "paper"])
            self.assertEqual((rc4, obj4["refused"]), (4, "nothing-to-do"))

            # 3. board & take work on remaining recheck task
            rc_b, bd = self._run_og(kit, ["board"])
            self.assertEqual(rc_b, 0)
            takeable_ids = og_desk.takeable(bd, ("recheck",))
            self.assertEqual(takeable_ids, [og_kit.task_id("recheck-associated")])
            rc_t, tk = self._run_og(kit, ["take", takeable_ids[0]])
            self.assertEqual(rc_t, 0)
            recheck_tid = tk["task"]

            # 4. float span offsets fail check cleanly (exit 1, not TypeError)
            bad_ans = os.path.join(kit, "bad_float.json")
            with open(bad_ans, "w", encoding="utf-8") as f:
                json.dump({"stated": "stated", "relation": "associated_with", "effect": "positive",
                           "spans": [{"start": 0.0, "end": 7.0, "quote": "Methods"}]}, f)
            rc_f, obj_f = self._run_og(kit, ["check", recheck_tid, bad_ans])
            self.assertEqual((rc_f, obj_f["refused"]), (1, "check-failed"))

            # 5. wrapped {answer, salt, task} envelope is unwrapped on submit
            wrapped_ans = os.path.join(kit, "wrapped.json")
            inner = {"stated": "not_stated"}
            with open(wrapped_ans, "w", encoding="utf-8") as f:
                json.dump({"task": recheck_tid, "salt": "abc", "answer": inner}, f)
            rc_c, _ = self._run_og(kit, ["check", recheck_tid, wrapped_ans])
            self.assertEqual(rc_c, 0)
            rc_s, _ = self._run_og(kit, ["submit", recheck_tid, wrapped_ans])
            self.assertEqual(rc_s, 0)
            with open(os.path.join(kit, "submitted", recheck_tid + ".json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f)["answer"], inner)

            # 6. lease expiry enforced on check/submit/drop (exit 3 no-live-lease)
            taken_p = os.path.join(kit, "taken.json")
            with open(taken_p, encoding="utf-8") as f:
                taken = json.load(f)
            taken[nxt["task"]]["expires_at"] = 1.0  # far in the past
            with open(taken_p, "w", encoding="utf-8") as f:
                json.dump(taken, f)
            rc_e, obj_e = self._run_og(kit, ["drop", nxt["task"], "--why", "no-time"])
            self.assertEqual((rc_e, obj_e["refused"]), (3, "no-live-lease"))

    def test_og_kit_run_multi_worker_completes_cleanly(self):
        work = tempfile.mkdtemp()
        lock = threading.Lock()
        saved_mr = run_og_claims.make_reader

        class ThreadSafeReader:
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

        def make_r(a, c, b):
            with lock:
                return ThreadSafeReader(), "scripted-reader"

        run_og_claims.make_reader = make_r
        try:
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = og_kit.main(["run", "--workdir", work, "--workers", "3", "--only", ",".join(REPLIES)])
        finally:
            run_og_claims.make_reader = saved_mr
        self.assertEqual(rc, 0, out.getvalue())
        res = og_kit.score(work)
        self.assertEqual((res["total"], res["of"]), (4.0, 4))


if __name__ == "__main__":
    unittest.main()
