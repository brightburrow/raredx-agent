import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import benchmark  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
