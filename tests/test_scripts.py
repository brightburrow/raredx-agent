import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import benchmark  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
