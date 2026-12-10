"""Tests for the hub rules the helper enforces (doses, quotes, pacing) and the Claude Code backend.

Nothing here contacts og or the hub.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import benchmark  # noqa: E402
import claude_cli  # noqa: E402
import helper  # noqa: E402

REAL_SLEEP = time.sleep  # setUp below patches time.sleep (helper.time is the same module)


def done(code: int, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["claude"], returncode=code, stdout=out, stderr=err)


class SandboxedHelper(unittest.TestCase):
    """Points the helper's state paths at a temporary directory."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.td.name, "state")
        self.patches = [
            mock.patch.object(helper, "STATE_DIR", self.state),
            mock.patch.object(helper, "RUN_LOG", os.path.join(self.state, "run_log.jsonl")),
            mock.patch.object(helper, "PACE_PATH", os.path.join(self.state, "desk_pace.json")),
            mock.patch.object(helper, "CONFIG_PATH", os.path.join(self.state, "config.json")),
            mock.patch.object(helper.time, "sleep", lambda s: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()


class TestDoseRule(unittest.TestCase):
    def test_dose_detector_positives(self):
        for text in ["10 mg/kg", "20 mg/m2", "400 mg daily", "1.1 x 10^14 vg/kg", "5 mg·kg−1", "2 g/day",
                     "300 mg orally", "given 50 mg of drug", "30 Gy", "dosed in mg/kg", "2.5 mg twice daily",
                     "3 × 10¹³ vg/kg", "100 IU/kg", "a 10-mg dose", "0.5 mL/kg"]:
            self.assertIsNotNone(helper.find_dose(text), text)

    def test_dose_detector_negatives(self):
        for text in ["IC50 of 10 nM", "10 µM", "Kd = 3.2 nM", "ALT 45 U/L", "glucose 120 mg/dL", "12 ng/mL",
                     "p < 0.05", "n = 12 patients", "for 2 weeks", "Exon 51", "HbA1c 7%", "6 months of treatment"]:
            self.assertIsNone(helper.find_dose(text), text)


class TestQuoteNormalization(unittest.TestCase):
    def test_curly_quotes_dashes_and_spaces_map_to_exact_bytes(self):
        passage = "Loss‑of‑function of the “CFTR” channel causes  disease.".encode("utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            r = helper.resolve_span_item(passage, 'Loss-of-function of the "CFTR" channel causes disease')
        self.assertEqual(passage[r["start"]:r["end"]].decode("utf-8"), r["quote"])
        self.assertTrue(r["quote"].startswith("Loss‑of‑function"))
        self.assertIn("NOTE", err.getvalue())

    def test_verbatim_quote_unchanged_and_missing_quote_fails(self):
        passage = "Café data: β-catenin rose.".encode("utf-8")
        r = helper.resolve_span_item(passage, "β-catenin rose")
        self.assertEqual(r["quote"], "β-catenin rose")
        self.assertEqual(r["start"], passage.index("β".encode("utf-8")))
        with self.assertRaises(ValueError):
            helper.resolve_span_item(passage, "alpha-catenin rose")


class TestPacing(SandboxedHelper):
    def test_pace_desk_spaces_requests(self):
        with mock.patch.object(helper.time, "sleep", REAL_SLEEP):
            pace = os.path.join(self.state, "p.json")
            w1 = helper.pace_desk(0.3, pace)
            t0 = time.time()
            w2 = helper.pace_desk(0.3, pace)
            self.assertEqual(w1, 0.0)
            self.assertGreater(w2, 0.15)
            self.assertGreaterEqual(time.time() - t0, 0.15)

    def test_gap_counts_from_the_end_of_the_previous_call(self):
        with mock.patch.object(helper.time, "sleep", REAL_SLEEP):
            pace = os.path.join(self.state, "p.json")
            helper.pace_desk(0.3, pace)
            REAL_SLEEP(0.25)              # og still running: its request may come late
            helper.mark_desk_done(pace)
            t0 = time.time()
            helper.pace_desk(0.3, pace)
            self.assertGreaterEqual(time.time() - t0, 0.25)

    def test_min_interval_never_below_three_seconds(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "config.json"), "w") as f:
            json.dump({"min_request_interval_s": 1}, f)
        self.assertEqual(helper.min_request_interval(), 3.0)


class TestClaudeBackend(unittest.TestCase):
    def test_usage_normalization_from_model_usage(self):
        env = {"total_cost_usd": 0.0421, "num_turns": 6, "modelUsage": {"claude-sonnet-5-5": {
            "inputTokens": 1200, "outputTokens": 900, "cacheReadInputTokens": 40000, "cacheCreationInputTokens": 3000}}}
        u = claude_cli.normalize_claude_usage(env)
        self.assertEqual(u["input_tokens"], 4200)
        self.assertEqual(u["cache_read_tokens"], 40000)
        self.assertEqual(u["cache_creation_tokens"], 3000)
        self.assertEqual(u["output_tokens"], 900)
        self.assertEqual(u["cost_usd"], 0.0421)
        self.assertEqual(u["models"], ["claude-sonnet-5-5"])

    def test_usage_normalization_from_plain_usage(self):
        u = claude_cli.normalize_claude_usage({"usage": {"input_tokens": 10, "cache_read_input_tokens": 5,
                                                         "cache_creation_input_tokens": 2, "output_tokens": 7}})
        self.assertEqual((u["input_tokens"], u["cache_read_tokens"], u["output_tokens"]), (12, 5, 7))

    def test_merge_cumulative_and_incremental(self):
        a = {"input_tokens": 100, "cache_read_tokens": 1000, "output_tokens": 50, "cost_usd": 0.01}
        cumulative = {"input_tokens": 150, "cache_read_tokens": 2500, "output_tokens": 90, "cost_usd": 0.02}
        self.assertEqual(claude_cli.merge_claude_usage(a, cumulative), cumulative)
        turn_only = {"input_tokens": 40, "cache_read_tokens": 1500, "output_tokens": 30, "cost_usd": 0.005}
        m = claude_cli.merge_claude_usage(a, turn_only)
        self.assertEqual((m["input_tokens"], m["output_tokens"]), (140, 80))
        self.assertAlmostEqual(m["cost_usd"], 0.015)

    def test_command_shape(self):
        cmd = claude_cli.build_claude_cmd("claude", "PROMPT", "sonnet", "medium", "RUBRIC", ["Read"], ["WebFetch"], resume="S1")
        self.assertEqual(cmd[:3], ["claude", "-p", "PROMPT"])
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")
        self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1], "RUBRIC")
        self.assertEqual(cmd[cmd.index("--resume") + 1], "S1")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read")
        self.assertEqual(cmd[cmd.index("--disallowedTools") + 1], "WebFetch")

    def test_invoke_parses_result_and_timeout(self):
        env = {"subtype": "success", "is_error": False, "result": "DONE", "session_id": "abc",
               "total_cost_usd": 0.01, "usage": {"input_tokens": 1, "output_tokens": 2}}
        with mock.patch.object(claude_cli.subprocess, "run", return_value=done(0, out=json.dumps(env))):
            st, reply, usage, sid = claude_cli.invoke_claude("claude", "p", "sonnet", "low", "", [], [], ".", 10)
        self.assertEqual((st, reply, sid), ("SUCCESS", "DONE", "abc"))
        with mock.patch.object(claude_cli.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 1)):
            st, _, _, _ = claude_cli.invoke_claude("claude", "p", "sonnet", "low", "", [], [], ".", 1)
        self.assertEqual(st, "TIMEOUT")

    def test_parse_timeout(self):
        self.assertEqual(claude_cli.parse_timeout_s("15m"), 900)
        self.assertEqual(claude_cli.parse_timeout_s("90s"), 90)
        self.assertEqual(claude_cli.parse_timeout_s("600"), 600)


class TestConfig(unittest.TestCase):
    def test_example_config_is_for_og_claim_tasks(self):
        import run_og_claims
        with open(os.path.join(ROOT, "state", "config.example.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertFalse(cfg["owner_approved"])
        self.assertEqual(run_og_claims.default_backend(cfg), "claude")
        self.assertEqual(run_og_claims.claim_route(cfg, "claude")["model"], "claude-sonnet-5-5")
        self.assertTrue(run_og_claims.claim_route(cfg, "agy")["model"].startswith("gemini"))
        self.assertEqual(run_og_claims.claim_route(cfg, "lmstudio")["effort"], "xhigh")


class TestBenchmarkRates(unittest.TestCase):
    def test_claude_model_names_match_rates(self):
        for name, rates in [("claude-sonnet-5-5", (2.00, 0.10, 10.00)), ("claude-sonnet-5.5", (2.00, 0.10, 10.00)),
                            ("sonnet", (2.00, 0.10, 10.00)), ("claude-opus-5-5", (4.00, 0.20, 20.00)),
                            ("claude-haiku-5-5", (0.10, 0.01, 0.50))]:
            got, known = benchmark.match_rates(name)
            self.assertTrue(known, name)
            self.assertEqual(got, rates, name)
        _, known = benchmark.match_rates("custom-future-model")
        self.assertFalse(known)


if __name__ == "__main__":
    unittest.main()
