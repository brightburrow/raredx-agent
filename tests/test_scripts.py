import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import agy_cli  # noqa: E402
import benchmark  # noqa: E402
import claude_cli  # noqa: E402
import helper  # noqa: E402
import run_raredx_cli  # noqa: E402


class TestHelper(unittest.TestCase):
    def test_is_trivially_empty_extract(self):
        ok, _ = helper.is_trivially_empty_extract({"kind": "extract", "mentions": []})
        self.assertTrue(ok)

        ok, _ = helper.is_trivially_empty_extract({
            "kind": "extract",
            "mentions": [{"kind": "disease", "ids": ["MONDO:0000001"]}],
        })
        self.assertTrue(ok)

        ok, _ = helper.is_trivially_empty_extract({
            "kind": "extract",
            "mentions": [{"kind": "drug", "ids": ["CHEMBL:CHEMBL941"]}],
        })
        self.assertTrue(ok)

        ok, _ = helper.is_trivially_empty_extract({
            "kind": "extract",
            "mentions": [{"kind": "target", "ids": ["UNIPROT:P10721"]}],
        })
        self.assertFalse(ok)

        ok, _ = helper.is_trivially_empty_extract({"kind": "review", "mentions": []})
        self.assertFalse(ok)

    def test_build_extract_utf8_offsets_and_warnings(self):
        passage = "Concentration was 10 µM. Mutations in CFTR cause cystic fibrosis in patients treated with 50 mg/day."
        passage_bytes = passage.encode("utf-8")
        cftr_start = passage_bytes.index(b"CFTR")
        cftr_end = cftr_start + len(b"CFTR")
        gap = {
            "kind": "extract",
            "mentions": [
                {"kind": "target", "ids": ["UNIPROT:P13569"], "start": cftr_start, "end": cftr_end},
            ],
        }
        draft = {
            "claims": [
                {
                    "subject": "UNIPROT:P13569",
                    "relation": "causes",
                    "object": "MONDO:0009061",
                    "effect": "positive",
                    "organism": "human",
                    "study": "cohort",
                    "direction": {
                        "value": "loss_of_function",
                        "quote": "Mutations in CFTR",
                    },
                    "quotes": ["Mutations in CFTR cause cystic fibrosis in patients treated with 50 mg/day."],
                }
            ]
        }
        # join.txt forbids doses: a dose in a quoted span blocks the answer unless a person allows it
        with self.assertRaises(ValueError) as ctx:
            helper.build_extract(draft, gap, passage_bytes)
        self.assertIn("DOSE", str(ctx.exception))
        self.assertIn("50 mg/day", str(ctx.exception))

        answer, warnings = helper.build_extract(draft, gap, passage_bytes, allow_dose=True)
        span = answer["claims"][0]["spans"][0]
        self.assertEqual(passage_bytes[span["start"]:span["end"]].decode("utf-8"), span["quote"])
        self.assertGreater(span["start"], passage.index("Mutations"))
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("DOSE" in w and "--allow-dose" in w for w in warnings))
        self.assertTrue(any("mutation class" in w for w in warnings))
        self.assertEqual(answer["claims"][0]["direction"]["value"], "loss_of_function")

    def test_build_extract_functional_cue_no_direction_warning(self):
        passage = "DMD is caused by dystrophin deficiency in human patients."
        passage_bytes = passage.encode("utf-8")
        draft = {
            "claims": [
                {
                    "subject": "UNIPROT:P11532",
                    "relation": "causes",
                    "object": "MONDO:0010679",
                    "effect": "positive",
                    "organism": "human",
                    "study": "review",
                    "direction": {"value": "loss_of_function", "quote": "dystrophin deficiency"},
                    "quotes": ["DMD is caused by dystrophin deficiency"],
                }
            ]
        }
        answer, warnings = helper.build_extract(draft, {"kind": "extract", "mentions": []}, passage_bytes)
        self.assertEqual(warnings, [])
        self.assertEqual(answer["claims"][0]["direction"]["value"], "loss_of_function")

    def test_build_review_and_verify(self):
        passage_bytes = b"Imatinib inhibited KIT in GIST patients."
        rev_ans, rev_warn = helper.build_review(
            {
                "verdicts": [
                    {"slot": "claims[CHEMBL:CHEMBL941|HGNC:6342].effect", "choice": "a", "quotes": ["Imatinib inhibited KIT"]},
                    {"slot": "claims[UNIPROT:P13569|MONDO:0009061].direction", "choice": "none"},
                ]
            },
            passage_bytes,
        )
        self.assertEqual(rev_warn, [])
        self.assertEqual(rev_ans["verdicts"][0]["spans"][0]["start"], 0)
        self.assertNotIn("spans", rev_ans["verdicts"][1])

        vf_bytes = b"[p1:s1] Loss-of-function variants in GENE1 cause disease X.\n[p1:s2] Controls were healthy.\n"
        vf_ans, _ = helper.build_verify(
            {
                "relation": "decreases",
                "evidence": "human_patients",
                "quotes": ["Loss-of-function variants in GENE1"],
            },
            vf_bytes,
        )
        self.assertEqual(vf_ans["quotes"], [{"sid": "p1:s1", "quote": "Loss-of-function variants in GENE1"}])

        vf_ns, _ = helper.build_verify({"relation": "not_stated"}, vf_bytes)
        self.assertEqual(vf_ns, {"relation": "not_stated"})

    def test_eval_archive_tag_subdirs_and_offline_unit_file_build(self):
        with tempfile.TemporaryDirectory() as td:
            passage = "DMD is caused by dystrophin deficiency."
            unit_data = {
                "gap": {"id": "U-test01", "kind": "extract", "mentions": []},
                "lease": {"terms": {"level": "solid", "points": 3}},
            }
            archived_path = helper.save_eval_archive(
                "U-test01", unit_data, passage.encode("utf-8"), {"claims": []}, "baseline/arm 1", archive_root=td
            )
            self.assertEqual(archived_path, os.path.join(td, "baseline-arm-1", "U-test01.json"))
            self.assertTrue(os.path.isfile(archived_path))

            # Build answer completely offline from the archived JSON via --unit-file
            draft_path = os.path.join(td, "draft.json")
            out_path = os.path.join(td, "cand_ans.json")
            with open(draft_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "claims": [
                            {
                                "subject": "UNIPROT:P11532",
                                "relation": "causes",
                                "object": "MONDO:0010679",
                                "effect": "positive",
                                "organism": "human",
                                "study": "review",
                                "direction": {"value": "loss_of_function", "quote": "dystrophin deficiency"},
                                "quotes": ["DMD is caused by dystrophin deficiency."],
                            }
                        ]
                    },
                    f,
                )
            proc = subprocess.run(
                [
                    sys.executable,
                    os.path.join(ROOT, "scripts", "helper.py"),
                    "build-answer",
                    "U-test01",
                    draft_path,
                    "--unit-file",
                    archived_path,
                    "--out",
                    out_path,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("WROTE (offline/unchecked)", proc.stdout)
            with open(out_path, "r", encoding="utf-8") as f:
                built = json.load(f)
            self.assertEqual(built["claims"][0]["spans"][0]["start"], 0)
            self.assertEqual(built["claims"][0]["spans"][0]["end"], len(passage.encode("utf-8")))

    def test_lease_seconds_remaining(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        soon = (now + datetime.timedelta(seconds=120)).isoformat().replace("+00:00", "Z")
        past = (now - datetime.timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        rem_soon = helper.lease_seconds_remaining({"lease": {"expires_at": soon}})
        rem_past = helper.lease_seconds_remaining({"lease": {"expires_at": past}})
        self.assertTrue(90 <= rem_soon <= 130)
        self.assertLess(rem_past, 0)


class TestCLIRouting(unittest.TestCase):
    def test_resolve_route_effort_only_override(self):
        routing = {
            "extract": {"model": "gemini-4-neon", "effort": "medium", "pnp_model": "gemini-4-neon-medium"},
            "read": {"model": "gemini-4-neon", "effort": "high", "pnp_model": "gemini-4-neon-high"},
        }
        # Passing --effort high alone MUST NOT produce PNP_MODEL="high"
        m, e, pnp = run_raredx_cli.resolve_route(routing, "extract", "", "high")
        self.assertEqual((m, e, pnp), ("gemini-4-neon", "high", "gemini-4-neon-high"))

        # Passing --model alone keeps route's effort
        m, e, pnp = run_raredx_cli.resolve_route(routing, "read", "gemini-4-carbon", "")
        self.assertEqual((m, e, pnp), ("gemini-4-carbon", "high", "gemini-4-carbon-high"))

        # No overrides uses route's pnp_model
        m, e, pnp = run_raredx_cli.resolve_route(routing, "extract", "", "")
        self.assertEqual((m, e, pnp), ("gemini-4-neon", "medium", "gemini-4-neon-medium"))


class TestBenchmark(unittest.TestCase):
    def test_parse_transcript_wtu_unknown_model_and_compare_trust_warning(self):
        with tempfile.TemporaryDirectory() as td:
            tr1 = os.path.join(td, "t1.jsonl")
            tr2 = os.path.join(td, "t2.jsonl")
            with open(tr1, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 10000, "cache_read_tokens": 0, "output_tokens": 500}) + "\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 2000, "cache_read_tokens": 10000, "output_tokens": 300}) + "\n")
            with open(tr2, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "custom-future-model", "input_tokens": 6000, "cache_read_tokens": 10000, "output_tokens": 400}) + "\n")

            r1 = benchmark.parse_transcript(tr1)
            self.assertEqual(r1["uncached_input_tokens"], 12000)
            self.assertEqual(r1["cache_read_tokens"], 10000)
            self.assertEqual(r1["output_tokens"], 800)
            self.assertEqual(r1["wtu"], 16500.0)
            self.assertEqual(r1["unknown_models"], [])

            r2 = benchmark.parse_transcript(tr2)
            self.assertEqual(r2["unknown_models"], ["custom-future-model"])

            rep1 = os.path.join(td, "b.json")
            rep2 = os.path.join(td, "c.json")
            subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "tokens", tr1, "--units", "1", "--trust", "0.77", "--label", "base", "--save", rep1],
                check=True,
                capture_output=True,
            )
            p2 = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "tokens", tr2, "--units", "1", "--trust", "0.77", "--label", "cand", "--save", rep2],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("Unknown model(s)", p2.stderr)

            cmp_proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "compare", rep1, rep2],
                check=True,
                capture_output=True,
                text=True,
            )
            cmp_data = json.loads(cmp_proc.stdout)
            self.assertIn("-48.5%", cmp_data["per_unit_delta"]["wtu"])
            self.assertIn("trust_warning", cmp_data)

    def test_run_log_does_not_double_count_thinking_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            rl = os.path.join(td, "run_log.jsonl")
            with open(rl, "w", encoding="utf-8") as f:
                f.write(
                    json.dumps({
                        "unit": "U-1",
                        "action": "submitted",
                        "model": "gemini-4-neon-medium",
                        "usage": {"input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 500, "thinking_tokens": 300},
                    }) + "\n"
                )
            p_def = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "tokens", "--run-log", rl],
                check=True,
                capture_output=True,
                text=True,
            )
            d_def = json.loads(p_def.stdout)
            self.assertEqual(d_def["totals"]["output_tokens"], 500)

            p_sep = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "tokens", "--run-log", rl, "--separate-thinking"],
                check=True,
                capture_output=True,
                text=True,
            )
            d_sep = json.loads(p_sep.stdout)
            self.assertEqual(d_sep["totals"]["output_tokens"], 800)

    def test_replay_dry_run_and_diff_eval(self):
        with tempfile.TemporaryDirectory() as td:
            bdir = os.path.join(td, "base")
            cdir = os.path.join(td, "cand")
            os.makedirs(bdir)
            os.makedirs(cdir)
            base_u = {
                "unit_id": "U-1",
                "kind": "extract",
                "gap": {"id": "U-1", "kind": "extract", "mentions": []},
                "passage_text": "Gene P1 causes disease 1.",
                "answer": {
                    "claims": [
                        {
                            "subject": "UNIPROT:P1",
                            "object": "MONDO:1",
                            "relation": "causes",
                            "effect": "positive",
                            "organism": "human",
                            "study": "cohort",
                            "direction": {"value": "unclear"},
                        }
                    ]
                },
            }
            cand_u = dict(base_u)
            cand_u["answer"] = {
                "claims": [
                    {
                        "subject": "UNIPROT:P1",
                        "object": "MONDO:1",
                        "relation": "causes",
                        "effect": "positive",
                        "organism": "human",
                        "study": "cohort",
                        "direction": {"value": "loss_of_function"},
                    }
                ]
            }
            with open(os.path.join(bdir, "U-1.json"), "w", encoding="utf-8") as f:
                json.dump(base_u, f)
            with open(os.path.join(cdir, "U-1.json"), "w", encoding="utf-8") as f:
                json.dump(cand_u, f)

            dry_proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "replay", bdir, "--out-tag", "cand-test", "--dry-run"],
                check=True,
                capture_output=True,
                text=True,
            )
            dry_res = json.loads(dry_proc.stdout)
            self.assertEqual(dry_res["units_to_replay"], 1)

            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "diff-eval", bdir, cdir],
                check=True,
                capture_output=True,
                text=True,
            )
            res = json.loads(proc.stdout)
            self.assertEqual(res["units_compared"], 1)
            self.assertEqual(res["extract_mean_pair_f1"], 1.0)
            self.assertEqual(res["extract_mean_field_acc"], 0.8)
            self.assertIn("not ground-truth", res["note"])

    def test_run_log_respects_num_turns_zero_cost_local_models_and_malformed_jsonl(self):
        with tempfile.TemporaryDirectory() as td:
            rl = os.path.join(td, "run_log.jsonl")
            with open(rl, "w", encoding="utf-8") as f:
                f.write("{truncated json line\n")
                f.write(json.dumps({
                    "unit": "U-1", "action": "submitted", "model": "qwen3.6-27b",
                    "usage": {"input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 500, "cost_usd": 0.0, "num_turns": 2},
                }) + "\n")
                f.write(json.dumps({
                    "unit": "U-2", "action": "submitted", "model": "qwen3.6-27b",
                    "usage": {"input_tokens": 2000, "cache_read_tokens": 0, "output_tokens": 300, "cost_usd": 0.0, "num_turns": 3},
                }) + "\n")
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "tokens", "--run-log", rl, "--verbose"],
                check=True,
                capture_output=True,
                text=True,
            )
            data = json.loads(proc.stdout)
            self.assertEqual(data["totals"]["turns"], 5)
            self.assertEqual([item["turns"] for item in data["items"]], [2, 3])
            self.assertEqual(data["totals"]["est_api_usd"], 0.0)
            self.assertNotIn("Unknown model(s)", proc.stderr)
            self.assertNotIn("unknown_model_pricing_fallback", data)

    def test_parse_transcript_skips_malformed_jsonl_and_task_log_uses_last_submitted(self):
        with tempfile.TemporaryDirectory() as td:
            tr = os.path.join(td, "t.jsonl")
            with open(tr, "w", encoding="utf-8") as f:
                f.write("{broken\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10}) + "\n")
            parsed = benchmark.parse_transcript(tr)
            self.assertEqual(parsed["turns"], 1)
            self.assertEqual(parsed["uncached_input_tokens"], 100)

            tl = os.path.join(td, "task.log")
            with open(tl, "w", encoding="utf-8") as f:
                f.write('progress: {"submitted": 2}\n')
                f.write('final: {"submitted": 5}\n')
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "tokens", tr, "--task-log", tl],
                check=True,
                capture_output=True,
                text=True,
            )
            data = json.loads(proc.stdout)
            self.assertEqual(data["units_denominator"], 5)

    def test_score_extract_and_review_tolerate_missing_keys(self):
        sc_e = benchmark.score_extract({"claims": [{"relation": "causes"}]}, {"claims": [{"subject": "S1", "object": "O1"}]})
        self.assertEqual(sc_e["pair_f1"], 0.0)
        sc_r = benchmark.score_review({"verdicts": [{"choice": "a"}, {"slot": "s1"}]},
                                      {"verdicts": [{"slot": "s1", "choice": "a"}]})
        self.assertEqual(sc_r["slot_acc"], 0.0)


class TestClaudeAndAgyCli(unittest.TestCase):
    def test_is_claude_model_is_case_insensitive(self):
        self.assertTrue(claude_cli.is_claude_model("CLAUDE-SONNET-5-5"))
        self.assertTrue(claude_cli.is_claude_model("Claude-Opus-5-5"))
        self.assertTrue(claude_cli.is_claude_model("SONNET"))
        self.assertFalse(claude_cli.is_claude_model("gemini-4-neon"))

    def test_merge_claude_usage_handles_missing_cost_and_preserves_models(self):
        first = {"input_tokens": 1000, "cache_read_tokens": 2000, "output_tokens": 100,
                 "cost_usd": 0.01, "models": ["claude-sonnet-5-5"]}
        # Cumulative turn 2 omitting cost_usd and models must not double-count or drop models/cost
        cum_no_cost = {"input_tokens": 1500, "cache_read_tokens": 3000, "output_tokens": 160}
        merged = claude_cli.merge_claude_usage(first, cum_no_cost)
        self.assertEqual(merged["input_tokens"], 1500)
        self.assertEqual(merged["cache_read_tokens"], 3000)
        self.assertEqual(merged["output_tokens"], 160)
        self.assertEqual(merged["cost_usd"], 0.01)
        self.assertEqual(merged["models"], ["claude-sonnet-5-5"])

        # Cumulative turn 2 with cost_usd=0.0 must also not double-count
        cum_zero_cost = {"input_tokens": 1500, "cache_read_tokens": 3000, "output_tokens": 160, "cost_usd": 0.0}
        merged_zero = claude_cli.merge_claude_usage(first, cum_zero_cost)
        self.assertEqual(merged_zero["input_tokens"], 1500)
        self.assertEqual(merged_zero["cost_usd"], 0.01)

        # Cumulative turn 2 with cost_usd present but models omitted preserves models from turn 1
        cum_with_cost = {"input_tokens": 1500, "cache_read_tokens": 3000, "output_tokens": 160, "cost_usd": 0.02}
        merged_cost = claude_cli.merge_claude_usage(first, cum_with_cost)
        self.assertEqual(merged_cost["cost_usd"], 0.02)
        self.assertEqual(merged_cost["models"], ["claude-sonnet-5-5"])

    def test_invoke_claude_checks_dict_returncode_and_devnull_stdin(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(kw)
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        with mock.patch.object(claude_cli.subprocess, "run", side_effect=fake_run):
            st, _, _, _ = claude_cli.invoke_claude("claude", "p", "sonnet", "low", "", [], [], ".", 10)
        self.assertEqual(st, "ERROR")
        self.assertEqual(calls[0]["stdin"], subprocess.DEVNULL)

        # Non-zero exit code must not report SUCCESS even if JSON says subtype=success
        ok_json = json.dumps({"subtype": "success", "is_error": False, "result": "ok"})
        with mock.patch.object(claude_cli.subprocess, "run",
                               return_value=subprocess.CompletedProcess(["claude"], 1, ok_json, "boom")):
            st, _, _, _ = claude_cli.invoke_claude("claude", "p", "sonnet", "low", "", [], [], ".", 10)
        self.assertEqual(st, "ERROR")

    def test_invoke_agy_checks_dict_returncode_and_preserves_timeout(self):
        with mock.patch.object(agy_cli.subprocess, "run",
                               return_value=subprocess.CompletedProcess(["agy"], 0, "[]", "")):
            st, _, _, _ = agy_cli.invoke_agy("agy", "p", "gemini-4-hydrogen", "medium", 30, ".")
        self.assertEqual(st, "ERROR")

        ok_json = json.dumps({"status": "SUCCESS", "response": "ok"})
        with mock.patch.object(agy_cli.subprocess, "run",
                               return_value=subprocess.CompletedProcess(["agy"], 1, ok_json, "err")):
            st, _, _, _ = agy_cli.invoke_agy("agy", "p", "gemini-4-hydrogen", "medium", 30, ".")
        self.assertEqual(st, "ERROR")

        to_json = json.dumps({"status": "TIMEOUT", "error": "print timeout exceeded"})
        for rc in (0, 1):
            with mock.patch.object(agy_cli.subprocess, "run",
                                   return_value=subprocess.CompletedProcess(["agy"], rc, to_json, "")):
                st, rep, _, _ = agy_cli.invoke_agy("agy", "p", "gemini-4-hydrogen", "medium", 30, ".")
            self.assertEqual(st, "TIMEOUT")
            self.assertIn("timeout", rep.lower())


if __name__ == "__main__":
    unittest.main()
