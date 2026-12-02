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


class TestHelper(unittest.TestCase):
    def test_is_trivially_empty_extract(self):
        # Zero mentions -> empty
        ok, _ = helper.is_trivially_empty_extract({"kind": "extract", "mentions": []})
        self.assertTrue(ok)

        # Only diseases (no legal subject: drug or target) -> empty
        ok, _ = helper.is_trivially_empty_extract({
            "kind": "extract",
            "mentions": [{"kind": "disease", "ids": ["MONDO:0000001"]}],
        })
        self.assertTrue(ok)

        # Only drugs (no legal object: target/pathway/disease/phenotype) -> empty
        ok, _ = helper.is_trivially_empty_extract({
            "kind": "extract",
            "mentions": [{"kind": "drug", "ids": ["CHEMBL:CHEMBL941"]}],
        })
        self.assertTrue(ok)

        # Target + target IS legal (both subject and object can be target)
        ok, _ = helper.is_trivially_empty_extract({
            "kind": "extract",
            "mentions": [{"kind": "target", "ids": ["UNIPROT:P10721"]}],
        })
        self.assertFalse(ok)

        # Non-extract kind -> never trivially empty
        ok, _ = helper.is_trivially_empty_extract({"kind": "review", "mentions": []})
        self.assertFalse(ok)

    def test_build_extract_utf8_offsets_and_warnings(self):
        # Include multi-byte UTF-8 character (µ = 2 bytes) before target quote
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
        answer, warnings = helper.build_extract(draft, gap, passage_bytes)
        span = answer["claims"][0]["spans"][0]
        self.assertEqual(passage_bytes[span["start"]:span["end"]].decode("utf-8"), span["quote"])
        # Verify byte offset accounts for 2-byte µ
        self.assertGreater(span["start"], passage.index("Mutations"))
        # Both dose warning and bare-mutation direction warning must fire (without mutating the answer)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("drug dose" in w for w in warnings))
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


class TestBenchmark(unittest.TestCase):
    def test_parse_transcript_wtu_and_compare(self):
        with tempfile.TemporaryDirectory() as td:
            tr1 = os.path.join(td, "t1.jsonl")
            tr2 = os.path.join(td, "t2.jsonl")
            # Turn 1: 10000 uncached, 0 cache, 500 out; Turn 2: 2000 uncached, 10000 cache, 300 out
            with open(tr1, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 10000, "cache_read_tokens": 0, "output_tokens": 500}) + "\n")
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 2000, "cache_read_tokens": 10000, "output_tokens": 300}) + "\n")
            with open(tr2, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium", "input_tokens": 6000, "cache_read_tokens": 10000, "output_tokens": 400}) + "\n")

            r1 = benchmark.parse_transcript(tr1)
            # uncached=12000, cache=10000 (0.05 -> 500), out=800 (5.0 -> 4000) => WTU = 16500.0
            self.assertEqual(r1["uncached_input_tokens"], 12000)
            self.assertEqual(r1["cache_read_tokens"], 10000)
            self.assertEqual(r1["output_tokens"], 800)
            self.assertEqual(r1["wtu"], 16500.0)

            rep1 = os.path.join(td, "b.json")
            rep2 = os.path.join(td, "c.json")
            subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "tokens", tr1, "--units", "1", "--trust", "0.8", "--label", "base", "--save", rep1],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "tokens", tr2, "--units", "1", "--trust", "0.8", "--label", "cand", "--save", rep2],
                check=True,
                capture_output=True,
            )
            cmp_proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "benchmark.py"), "compare", rep1, rep2],
                check=True,
                capture_output=True,
                text=True,
            )
            cmp_data = json.loads(cmp_proc.stdout)
            self.assertIn("-48.5%", cmp_data["per_unit_delta"]["wtu"])

    def test_diff_eval(self):
        with tempfile.TemporaryDirectory() as td:
            bdir = os.path.join(td, "base")
            cdir = os.path.join(td, "cand")
            os.makedirs(bdir)
            os.makedirs(cdir)
            base_u = {
                "unit_id": "U-1",
                "kind": "extract",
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
            cand_u = {
                "unit_id": "U-1",
                "kind": "extract",
                "answer": {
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
                },
            }
            with open(os.path.join(bdir, "U-1.json"), "w", encoding="utf-8") as f:
                json.dump(base_u, f)
            with open(os.path.join(cdir, "U-1.json"), "w", encoding="utf-8") as f:
                json.dump(cand_u, f)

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


if __name__ == "__main__":
    unittest.main()
