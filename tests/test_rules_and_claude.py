"""Tests for the join.txt rule fixes (doses, pacing, leases, exit codes, LINK) and the Claude Code backend.

Nothing here contacts the desk: every rare.sh call is replaced by a fake.
"""

import argparse
import contextlib
import datetime
import io
import json
import os

os.environ.setdefault("RAREDX_ALLOW_RETIRED_DESK", "1")  # these tests drive the retired desk on purpose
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
import run_raredx_cli  # noqa: E402

REAL_SLEEP = time.sleep  # setUp below patches time.sleep (helper.time is the same module)


def iso_in(seconds: float) -> str:
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)
    return t.isoformat().replace("+00:00", "Z")


def done(code: int, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["rare.sh"], returncode=code, stdout=out, stderr=err)


class SandboxedHelper(unittest.TestCase):
    """Points every helper path at a temporary directory and records rare.sh calls."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        root = self.td.name
        self.rx = os.path.join(root, "rx")
        os.makedirs(self.rx)
        self.state = os.path.join(root, "state")
        self.patches = [
            mock.patch.object(helper, "RX_DIR", self.rx),
            mock.patch.object(helper, "STATE_DIR", self.state),
            mock.patch.object(helper, "RUN_LOG", os.path.join(self.state, "run_log.jsonl")),
            mock.patch.object(helper, "LEASES_PATH", os.path.join(self.state, "leases.json")),
            mock.patch.object(helper, "PACE_PATH", os.path.join(self.state, "desk_pace.json")),
            mock.patch.object(helper, "CONFIG_PATH", os.path.join(self.state, "config.json")),
            mock.patch.object(helper.time, "sleep", lambda s: None),
        ]
        for p in self.patches:
            p.start()
        self.calls = []
        self.replies = []

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()

    def fake_rare(self, *replies):
        self.replies = list(replies)

        def _run(rare_args, pnp_model="", pnp_link=""):
            self.calls.append(list(rare_args))
            return self.replies.pop(0)
        return mock.patch.object(helper, "run_rare_cmd", _run)

    def hold(self, uid="U-00000000000000aa", kind="extract", expires=iso_in(900), level="solid", points=3):
        with open(os.path.join(self.rx, f"{uid}.json"), "w", encoding="utf-8") as f:
            json.dump({"gap": {"id": uid, "kind": kind},
                       "lease": {"id": "L-1", "expires_at": expires, "terms": {"level": level, "points": points}}}, f)
        for suffix in (".draft.json", ".answer.json"):
            with open(os.path.join(self.rx, uid + suffix), "w", encoding="utf-8") as f:
                f.write("{}")
        return uid

    def log_rows(self):
        path = os.path.join(self.state, "run_log.jsonl")
        if not os.path.isfile(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    @staticmethod
    def quiet(fn, *a, **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = fn(*a, **kw)
        return rc, out.getvalue(), err.getvalue()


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

    def test_dose_blocks_review_verify_and_read(self):
        passage = b"Patients given 10 mg/kg improved. Imatinib inhibited KIT."
        review = {"verdicts": [{"slot": "claims[CHEMBL:CHEMBL941|HGNC:6342].effect", "choice": "a",
                                "quotes": ["Patients given 10 mg/kg improved"]}]}
        with self.assertRaises(ValueError):
            helper.build_review(review, passage)
        ans, warns = helper.build_review(review, passage, allow_dose=True)
        self.assertEqual(len(warns), 1)

        vf = b"[s1] Patients given 10 mg/kg improved markedly.\n[s2] Controls did not.\n"
        with self.assertRaises(ValueError):
            helper.build_verify({"relation": "improves", "evidence": "human_patients",
                                 "quotes": ["Patients given 10 mg/kg improved"]}, vf)
        with self.assertRaises(ValueError) as ctx:
            helper.build_verify({"relation": "not_stated", "population": "children on 20 mg/m2"}, vf)
        self.assertIn("population", str(ctx.exception))

        paper = "Treatment with 400 mg daily of drug X reduced symptoms in all twelve patients studied."
        with self.assertRaises(ValueError):
            helper.build_read({"claims": [{"quotes": ["Treatment with 400 mg daily of drug X reduced symptoms"]}]},
                              "U-x", paper_text=paper)

    def test_dose_free_quote_passes(self):
        passage = b"Imatinib inhibited KIT in GIST patients given 400 mg daily."
        ans, warns = helper.build_review({"verdicts": [{"slot": "claims[A:1|B:2].effect", "choice": "a",
                                                        "quotes": ["Imatinib inhibited KIT in GIST patients"]}]}, passage)
        self.assertEqual(warns, [])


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

    def test_verify_and_read_fold(self):
        vf = "[s1] The drug’s effect was “marked” in carriers.\n".encode("utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            ans, _ = helper.build_verify({"relation": "improves", "evidence": "human_patients",
                                          "quotes": ["The drug's effect was \"marked\""]}, vf)
        self.assertEqual(ans["quotes"][0], {"sid": "s1", "quote": "The drug’s effect was “marked”"})

        paper = "Results\nThe variant – a deletion – abolished channel activity in patient cells."
        with contextlib.redirect_stderr(io.StringIO()):
            ans, _ = helper.build_read({"claims": [{"quotes": ["The variant - a deletion - abolished channel activity"]}]},
                                       "U-x", paper_text=paper)
        self.assertEqual(ans["claims"][0]["quotes"][0], "The variant – a deletion – abolished channel activity")

    def test_escaped_html_inline_tags_fold_to_exact_bytes(self):
        passage = "The MODY-associated &lt;i&gt;KCNK16&lt;/i&gt; L114P mutation increases secretion (p < 0.05).".encode("utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            r = helper.resolve_span_item(passage, "The MODY-associated KCNK16 L114P mutation increases secretion")
        self.assertEqual(passage[r["start"]:r["end"]].decode("utf-8"), r["quote"])
        self.assertEqual(r["quote"], "The MODY-associated &lt;i&gt;KCNK16&lt;/i&gt; L114P mutation increases secretion")
        # Comparisons like p < 0.05 stay intact and are not stripped as tags
        r2 = helper.resolve_span_item(passage, "increases secretion (p < 0.05)")
        self.assertEqual(r2["quote"], "increases secretion (p < 0.05)")

    def test_normalized_quote_keeps_exact_byte_offsets_after_invalid_utf8(self):
        # Lone invalid bytes + truncated multi-byte prefix before an em-dash quote:
        # naive decode("utf-8", "replace") + encode() would shift offsets by +2 bytes per bad byte
        raw = b"\x80\xff" + "Rapamycin—MTOR".encode("utf-8") + b"\xfe end"
        with contextlib.redirect_stderr(io.StringIO()):
            r = helper.resolve_span_item(raw, "Rapamycin-MTOR")
        self.assertEqual((r["start"], r["end"]), (2, 2 + len("Rapamycin—MTOR".encode("utf-8"))))
        self.assertEqual(r["quote"], "Rapamycin—MTOR")
        self.assertEqual(raw[r["start"]:r["end"]], r["quote"].encode("utf-8"))

        # Truncated leading 2-byte prefix of a 3-byte UTF-8 sequence (mid-character window cut)
        raw2 = b"\xe2\x80" + "Loss\u2011of\u2011function".encode("utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            r2 = helper.resolve_span_item(raw2, "Loss-of-function")
        self.assertEqual((r2["start"], r2["end"]), (2, len(raw2)))
        self.assertEqual(raw2[r2["start"]:r2["end"]], r2["quote"].encode("utf-8"))


class TestLinkRule(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        rows = {
            "MONDO": [
                {"id": "MONDO:0009061", "label": "cystic fibrosis", "obsolete": False, "synonyms": ["CF", "mucoviscidosis"]},
                {"id": "MONDO:0000001", "label": "old fibrosis", "obsolete": True, "synonyms": ["cystic fibrosis"]},
            ],
            "ORPHA": [{"id": "ORPHA:586", "label": "Cystic fibrosis", "obsolete": False, "synonyms": []}],
            "HP": [{"id": "HP:0001945", "label": "Fever", "obsolete": False, "synonyms": ["pyrexia"]}],
        }
        for pre, rs in rows.items():
            with open(os.path.join(self.td.name, f"release.{pre}.jsonl"), "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(r) for r in rs) + "\n")
        self.p = mock.patch.object(helper, "DATA_DIR", self.td.name)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.td.cleanup()

    def unit(self, mention: str, expect: str = "disease"):
        passage = f"Patients with {mention} were seen.".encode("utf-8")
        s = passage.index(mention.encode("utf-8"))
        return {"kind": "link", "expect": expect, "mention": {"start": s, "end": s + len(mention.encode("utf-8"))}}, passage

    def test_accepts_label_or_synonym_any_case_and_punctuation(self):
        gap, passage = self.unit("Cystic Fibrosis")
        with contextlib.redirect_stdout(io.StringIO()):
            ans, _ = helper.build_link({"id": "MONDO:0009061"}, gap, passage)
        self.assertEqual(ans, {"id": "MONDO:0009061"})
        gap, passage = self.unit("muco-viscidosis")
        with self.assertRaises(ValueError):  # a hyphen inside a word is not just punctuation between words
            helper.build_link({"id": "MONDO:0009061"}, gap, passage)
        gap, passage = self.unit("Mucoviscidosis")
        with contextlib.redirect_stdout(io.StringIO()):
            helper.build_link({"id": "MONDO:0009061"}, gap, passage)

    def test_rejects_non_matching_obsolete_and_wrong_prefix(self):
        gap, passage = self.unit("lung fibrosis")
        with self.assertRaises(ValueError) as ctx:
            helper.build_link({"id": "MONDO:0009061"}, gap, passage)
        self.assertIn("link-candidates", str(ctx.exception))
        gap, passage = self.unit("cystic fibrosis")
        with self.assertRaises(ValueError):
            helper.build_link({"id": "MONDO:0000001"}, gap, passage)
        with self.assertRaises(ValueError):
            helper.build_link({"id": "HP:0001945"}, gap, passage)
        with self.assertRaises(ValueError):
            helper.build_link({"id": "MONDO:9999999"}, gap, passage)
        gap, passage = self.unit("Wnt signaling", expect="pathway")
        with self.assertRaises(ValueError):
            helper.build_link({"id": "GO:0016055"}, gap, passage)

    def test_candidates_and_fast_choice(self):
        cands = helper.link_candidates("cystic fibrosis", "disease")
        self.assertEqual(sorted(c["id"] for c in cands), ["MONDO:0009061", "ORPHA:586"])
        self.assertEqual(helper.link_fast_choice("cystic fibrosis", cands, "disease"),
                         ("MONDO:0009061", "unique_exact_label"))
        cf = helper.link_candidates("CF", "disease")
        self.assertEqual([c["id"] for c in cf], ["MONDO:0009061"])
        self.assertEqual(helper.link_fast_choice("CF", cf, "disease")[0], None)  # short abbreviation: ask a model
        self.assertEqual(helper.link_fast_choice("pyrexia", helper.link_candidates("pyrexia", "phenotype"), "phenotype"),
                         ("HP:0001945", "unique_exact_synonym"))
        self.assertEqual(helper.link_fast_choice("x", [], "disease"), (None, "no_exact_label_or_synonym"))


class TestPacingAndLeases(SandboxedHelper):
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
            REAL_SLEEP(0.25)              # rare.sh still running: its desk request may come late
            helper.mark_desk_done(pace)
            t0 = time.time()
            helper.pace_desk(0.3, pace)
            self.assertGreaterEqual(time.time() - t0, 0.25)

    def test_min_interval_never_below_three_seconds(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "config.json"), "w") as f:
            json.dump({"min_request_interval_s": 1}, f)
        self.assertEqual(helper.min_request_interval(), 3.0)

    def test_desk_commands_are_paced_local_ones_are_not(self):
        with mock.patch.object(helper, "pace_desk") as pace, mock.patch.object(helper, "mark_desk_done") as mark, \
                mock.patch.object(helper.subprocess, "run", return_value=done(0)):
            helper.run_rare_cmd(["show", "U-1"])
            self.assertEqual((pace.call_count, mark.call_count), (0, 0))
            for cmd in ("next", "beat", "answer", "release"):
                helper.run_rare_cmd([cmd, "U-1"])
            self.assertEqual((pace.call_count, mark.call_count), (4, 4))

    def test_recorded_lease_extends_remaining_time(self):
        uid = self.hold(expires=iso_in(120))
        data = helper.read_held_unit(uid)
        self.assertLess(helper.lease_seconds_remaining(data, uid), 130)
        helper.record_lease_expiry(uid, iso_in(1200))
        self.assertGreater(helper.lease_seconds_remaining(data, uid), 1100)
        helper.forget_lease(uid)
        self.assertLess(helper.lease_seconds_remaining(data, uid), 130)

    def beat_args(self, uid, **kw):
        a = dict(unit=uid, model="claude-sonnet-5-5", pnp_link="off", min_age_s=300, force=False)
        a.update(kw)
        return argparse.Namespace(**a)

    def test_beat_skips_fresh_lease_and_records_renewal(self):
        uid = self.hold(expires=iso_in(1150))  # renewed ~50 s ago
        with self.fake_rare():
            rc, out, _ = self.quiet(helper.cmd_beat, self.beat_args(uid))
        self.assertEqual((rc, self.calls), (0, []))
        self.assertIn("BEAT_SKIPPED", out)

        uid2 = self.hold("U-00000000000000bb", expires=iso_in(800))  # ~400 s since renewal
        new_exp = iso_in(1200)
        with self.fake_rare(done(0, out=f"lease until {new_exp}\n")):
            rc, out, _ = self.quiet(helper.cmd_beat, self.beat_args(uid2))
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [["beat", uid2]])
        self.assertGreater(helper.lease_seconds_remaining(helper.read_held_unit(uid2), uid2), 1100)

    def test_beat_410_drops_unit(self):
        uid = self.hold(expires=iso_in(600))
        with self.fake_rare(done(3, err="STOP: the lease is gone")):
            rc, _, _ = self.quiet(helper.cmd_beat, self.beat_args(uid))
        self.assertEqual(rc, 3)
        self.assertEqual(self.log_rows()[-1]["action"], "withdrawn")
        self.assertFalse(os.path.exists(os.path.join(self.rx, f"{uid}.draft.json")))


class TestExitCodes(SandboxedHelper):
    def rel_args(self, uid):
        return argparse.Namespace(unit=uid, reason="other", model="claude-sonnet-5-5", pnp_link="off", note="", usage_json="")

    def sub_args(self, uid):
        return argparse.Namespace(unit=uid, model="claude-sonnet-5-5", pnp_link="off", answer=None, reason="",
                                  usage_json="", beat_threshold_s=360)

    def test_release_logs_real_outcome(self):
        uid = self.hold()
        with self.fake_rare(done(0, out="released")):
            self.assertEqual(self.quiet(helper.cmd_release, self.rel_args(uid))[0], 0)
        self.assertEqual(self.log_rows()[-1]["action"], "released")

        uid = self.hold("U-00000000000000cc")
        with self.fake_rare(done(3, err="STOP: gone")):
            self.assertEqual(self.quiet(helper.cmd_release, self.rel_args(uid))[0], 3)
        self.assertEqual(self.log_rows()[-1]["action"], "withdrawn")

        uid = self.hold("U-00000000000000dd")
        with self.fake_rare(done(1, err="no such unit here")):
            self.assertEqual(self.quiet(helper.cmd_release, self.rel_args(uid))[0], 1)
        self.assertEqual(self.log_rows()[-1]["action"], "error")
        self.assertTrue(os.path.exists(os.path.join(self.rx, f"{uid}.draft.json")))  # kept for a retry

    def test_submit_retries_transient_then_reports_5_and_keeps_unit(self):
        uid = self.hold()
        busy = done(1, err="the desk said (503): busy")
        with self.fake_rare(busy, busy, busy):
            rc, _, _ = self.quiet(helper.cmd_submit, self.sub_args(uid))
        self.assertEqual(rc, 5)
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(os.path.exists(os.path.join(self.rx, f"{uid}.answer.json")))
        self.assertEqual(self.log_rows()[-1]["action"], "error")

    def test_submit_transient_then_success(self):
        uid = self.hold()
        with self.fake_rare(done(1, err="the desk said (429): slow down"), done(0, out="answered")):
            rc, _, _ = self.quiet(helper.cmd_submit, self.sub_args(uid))
        self.assertEqual(rc, 0)
        self.assertEqual(self.log_rows()[-1]["action"], "submitted")

    def test_submit_local_check_refusal_is_repairable(self):
        uid = self.hold()
        with self.fake_rare(done(1, err="REFUSED: claims[0] bad. Nothing was sent; the lease is still yours")):
            rc, _, _ = self.quiet(helper.cmd_submit, self.sub_args(uid))
        self.assertEqual(rc, 4)
        with self.fake_rare(done(1, err="REFUSED by the desk: span mismatch")):
            rc, _, _ = self.quiet(helper.cmd_submit, self.sub_args(uid))
        self.assertEqual(rc, 4)

    def test_submit_beats_near_expiry_and_records_it(self):
        uid = self.hold(expires=iso_in(200))
        new_exp = iso_in(1200)
        with self.fake_rare(done(0, out=f"lease until {new_exp}"), done(0, out="answered")):
            rc, _, _ = self.quiet(helper.cmd_submit, self.sub_args(uid))
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in self.calls], ["beat", "answer"])

    def test_next_releases_hypothesize(self):
        hyp = "U-00000000000000ee"
        err = f"REFUSED: hypothesize units are not open to outside contributors. Give it back: tools/rare.sh release {hyp} other"
        with self.fake_rare(done(2, err=err), done(0, out="released")):
            rc, _, _ = self.quiet(helper.cmd_next, argparse.Namespace(model="m", pnp_link="off", kind=None, level=None, another=False))
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls[1], ["release", hyp, "other"])
        self.assertEqual(self.log_rows()[-1]["kind"], "hypothesize")

    def test_next_reports_unit_or_wait(self):
        uid = "U-00000000000000ff"

        def take(rare_args, pnp_model="", pnp_link=""):
            self.hold(uid, kind="verify")
            return done(0, out="UNIT ...")
        with mock.patch.object(helper, "run_rare_cmd", take):
            rc, out, _ = self.quiet(helper.cmd_next, argparse.Namespace(model="m", pnp_link="off", kind="verify", level=None, another=False))
        self.assertEqual(rc, 0)
        self.assertIn(f"NEXT_UNIT {uid} verify", out)
        with self.fake_rare(done(0, out="no unit right now\nask again in 90 s\n")):
            rc, out, _ = self.quiet(helper.cmd_next, argparse.Namespace(model="m", pnp_link="off", kind=None, level=None, another=True))
        self.assertIn("NEXT_WAIT 90", out)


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

    def test_command_shape_and_permissions(self):
        allowed, disallowed = claude_cli.solver_permissions("U-1")
        cmd = claude_cli.build_claude_cmd("claude", "PROMPT", "sonnet", "medium", "RUBRIC", allowed, disallowed, resume="S1")
        self.assertEqual(cmd[:3], ["claude", "-p", "PROMPT"])
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")
        self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1], "RUBRIC")
        self.assertEqual(cmd[cmd.index("--resume") + 1], "S1")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        deny = cmd[cmd.index("--disallowedTools") + 1]
        self.assertIn("Read(./rare-diseases/.pnp/key)", deny)
        self.assertIn("Bash(*rare.sh*)", deny)
        self.assertIn("Bash(python3 scripts/helper.py submit *)", deny)
        allow = cmd[cmd.index("--allowedTools") + 1]
        self.assertIn("Bash(python3 scripts/helper.py build-answer *)", allow)
        self.assertNotIn("submit", allow)
        off_allowed, _ = claude_cli.solver_permissions(offline_paths=["//tmp/x/**"])
        self.assertIn("Edit(//tmp/x/**)", off_allowed)
        self.assertFalse(any("helper.py show" in a for a in off_allowed))

    def test_invoke_parses_result_and_timeout(self):
        env = {"subtype": "success", "is_error": False, "result": "DONE", "session_id": "abc",
               "total_cost_usd": 0.01, "usage": {"input_tokens": 1, "output_tokens": 2}}
        with mock.patch.object(claude_cli.subprocess, "run", return_value=done(0, out=json.dumps(env))):
            st, reply, usage, sid = claude_cli.invoke_claude("claude", "p", "sonnet", "low", "", [], [], ".", 10)
        self.assertEqual((st, reply, sid), ("SUCCESS", "DONE", "abc"))
        with mock.patch.object(claude_cli.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 1)):
            st, _, _, _ = claude_cli.invoke_claude("claude", "p", "sonnet", "low", "", [], [], ".", 1)
        self.assertEqual(st, "TIMEOUT")

    def test_headless_solver_is_told_to_write_the_draft_with_write_tool(self):
        # In dontAsk mode Bash runs only the allowed helper commands; a model that writes the draft with
        # `python3 -c` or a heredoc is denied and gives up (seen with Sonnet medium in the token test).
        self.assertIn("Write tool", run_raredx_cli.RUNNER_NOTE)
        prompt = run_raredx_cli.solve_prompt("U-1", "extract", "L1", "claude-sonnet-5-5", "")
        self.assertIn("with the Write tool (not Bash)", prompt)
        allowed, _ = claude_cli.solver_permissions("U-1")
        self.assertIn("Edit(./rare-diseases/.pnp/raredx/**)", allowed)
        self.assertFalse(any(a.startswith("Bash(python3 -c") for a in allowed))

    def test_parse_timeout(self):
        self.assertEqual(claude_cli.parse_timeout_s("15m"), 900)
        self.assertEqual(claude_cli.parse_timeout_s("90s"), 90)
        self.assertEqual(claude_cli.parse_timeout_s("600"), 600)


class TestRouting(unittest.TestCase):
    def test_claude_route_reports_bare_model_id(self):
        routing = claude_cli.DEFAULT_CLAUDE_ROUTING
        self.assertEqual(run_raredx_cli.resolve_route(routing, "verify", "", "", effort_in_pnp=False),
                         ("claude-sonnet-5-5", "high", "claude-sonnet-5-5"))
        self.assertEqual(run_raredx_cli.resolve_route(routing, "read", "", "", effort_in_pnp=False),
                         ("claude-sonnet-5-5", "medium", "claude-sonnet-5-5"))
        self.assertEqual(run_raredx_cli.resolve_route(routing, "extract", "opus", "high", effort_in_pnp=False),
                         ("claude-opus-5-5", "high", "claude-opus-5-5"))

    def test_claude_backend_never_takes_gemini_routes(self):
        cfg = {"cli_routing": {"extract": {"model": "gemini-4-neon", "effort": "medium"}}}
        with contextlib.redirect_stderr(io.StringIO()):
            r = run_raredx_cli.routing_for_backend(cfg, "claude")
        self.assertEqual(r, claude_cli.DEFAULT_CLAUDE_ROUTING)
        self.assertEqual(run_raredx_cli.routing_for_backend(cfg, "agy"), cfg["cli_routing"])
        cfg2 = {"cli_routing_claude": {"extract": {"model": "sonnet", "effort": "low"}}, "cli_routing": cfg["cli_routing"]}
        self.assertEqual(run_raredx_cli.routing_for_backend(cfg2, "claude"), cfg2["cli_routing_claude"])

    def test_example_config_is_for_og_claim_tasks(self):
        import run_og_claims
        with open(os.path.join(ROOT, "state", "config.example.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertFalse(cfg["owner_approved"])
        self.assertEqual(run_og_claims.default_backend(cfg), "claude")
        self.assertEqual(run_og_claims.claim_route(cfg, "claude")["model"], "claude-sonnet-5-5")
        self.assertEqual(run_og_claims.claim_route(cfg, "agy")["model"], "gemini-4-hydrogen")
        self.assertEqual(run_og_claims.claim_route(cfg, "agy")["effort"], "medium")
        self.assertEqual(run_og_claims.claim_route(cfg, "lmstudio")["effort"], "xhigh")

    def test_claude_settings_guards_og_allow_dose_and_path_qualified_og(self):
        import fnmatch
        with open(os.path.join(ROOT, ".claude", "settings.json"), encoding="utf-8") as f:
            perms = json.load(f)["permissions"]
        for cmd in ("build-answer", "og-build"):
            for pat in (
                f"Bash(python3 scripts/helper.py {cmd} * --allow-dose*)",
                f"Bash(python3 scripts/helper.py {cmd} --allow-dose*)",
                f"Bash(python3 scripts/helper.py {cmd} * --allow-d*)",
                f"Bash(python3 scripts/helper.py {cmd} --allow-d*)",
            ):
                self.assertIn(pat, perms["ask"])
        self.assertNotIn("Bash(python3 scripts/og_kit.py *)", perms["allow"])
        self.assertIn("Bash(python3 scripts/og_kit.py *)", perms["ask"])
        denied_verbs = ("next", "take", "wait", "submit", "drop", "say", "msg", "add",
                        "milestone", "report", "papercut", "pnp forecast")
        for verb in denied_verbs:
            for pat in (
                f"Bash(og {verb}*)",
                f"Bash(*/og {verb}*)",
                f"Bash(og -* {verb}*)",
                f"Bash(og --* {verb}*)",
                f"Bash(*/og -* {verb}*)",
                f"Bash(*/og --* {verb}*)",
            ):
                self.assertIn(pat, perms["deny"])
        deny_bash = [p[5:-1] for p in perms["deny"] if p.startswith("Bash(") and p.endswith(")")]
        for blocked in (
            "og --hub rd next",
            "og --json submit abc f.json",
            "og -h wait",
            "/Users/me/.local/bin/og --hub rd drop abc --why other",
            "/usr/local/bin/og -v pnp forecast",
        ):
            self.assertTrue(any(fnmatch.fnmatch(blocked, p) for p in deny_bash), blocked)
        for safe in (
            'python3 scripts/helper.py og-drop abc "next time" --model m',
            "python3 scripts/helper.py og-build abc draft.json",
            "og --hub rd status",
        ):
            self.assertFalse(any(fnmatch.fnmatch(safe, p) for p in deny_bash), safe)


class TestSecurityAndHelperFixes(SandboxedHelper):
    def setUp(self):
        super().setUp()
        self.og_state = os.path.join(self.state, "og")
        self._og_patch = mock.patch.object(helper, "OG_STATE_DIR", self.og_state)
        self._og_patch.start()

    def tearDown(self):
        self._og_patch.stop()
        super().tearDown()

    def test_license_is_canonical_apache_2_0(self):
        with open(os.path.join(ROOT, "LICENSE"), encoding="utf-8") as f:
            txt = f.read()
        for expected in (
            "Apache License",
            "Version 2.0, January 2004",
            "institute patent litigation against any entity",
            "all copyright, patent, trademark, and\n          attribution notices",
            "of TITLE, NON-INFRINGEMENT, MERCHANTABILITY, or FITNESS FOR A\n      PARTICULAR PURPOSE.",
            "determining the\n      appropriateness of using or redistributing the Work",
            "In no event and under no legal theory,\n      whether in tort (including negligence), contract, or otherwise,",
            "arising as a\n      result of this License",
            "acceptance of support, warranty, indemnity,",
            "END OF TERMS AND CONDITIONS",
        ):
            self.assertIn(expected, txt)
        for garbled in (
            "determining the judgment",
            "under no event shall any Contributor",
            "arising as of the result",
            "associated with your own assumptions",
        ):
            self.assertNotIn(garbled, txt)

    def test_parser_disables_flag_abbreviation_on_parent_and_subparsers(self):
        parser = helper.build_parser()
        for bad_argv in (
            ["og-build", "t1", "d.json", "--allow-d"],
            ["og-build", "t1", "d.json", "--a"],
            ["og-build", "--allow-d", "t1", "d.json"],
            ["build-answer", "U-1", "d.json", "--allow-d"],
            ["build-answer", "--allow-d", "U-1", "d.json"],
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit, msg=bad_argv):
                    parser.parse_args(bad_argv)
        args1 = parser.parse_args(["og-build", "--allow-dose", "t1", "d.json"])
        self.assertTrue(args1.allow_dose)
        args2 = parser.parse_args(["build-answer", "--allow-dose", "U-1", "d.json"])
        self.assertTrue(args2.allow_dose)

    def test_dose_detector_concentration_negatives_and_spelled_out_positives(self):
        for text in ("50 ng/µL", "10 ug/uL", "20 µg/µl", "10 IU/µL", "10 µg/g", "500 mg/100 mL",
                     "50 ng/μL", "500 mg/100mL"):
            self.assertIsNone(helper.find_dose(text), text)
        for text in ("10 milligrams daily", "2 grams daily", "200 micrograms/kg", "2-g/day",
                     "2 g/24 h", "50 mL/24 h", "20 mg/m²", "50 units/m²"):
            self.assertIsNotNone(helper.find_dose(text), text)

    def test_resolve_span_item_rejects_bool_negative_empty_and_oob_offsets(self):
        raw = b"hello world"
        r_bool = helper.resolve_span_item(raw, {"start": False, "end": True, "quote": "h"})
        self.assertIs(type(r_bool["start"]), int)
        self.assertIs(type(r_bool["end"]), int)
        self.assertEqual((r_bool["start"], r_bool["end"]), (0, 1))

        r_neg = helper.resolve_span_item(raw, {"start": -5, "end": -1, "quote": "worl"})
        self.assertEqual((r_neg["start"], r_neg["end"]), (6, 10))

        r_oob = helper.resolve_span_item(raw, {"start": 0, "end": 999, "quote": "hello world"})
        self.assertEqual((r_oob["start"], r_oob["end"]), (0, len(raw)))

        dup = b"ab ab"
        with self.assertRaises(ValueError):
            helper.resolve_span_item(dup, {"start": -2, "end": 0, "quote": "ab"})
        with self.assertRaises(ValueError):
            helper.resolve_span_item(dup, {"start": 0, "end": 99, "quote": "ab"})
        with self.assertRaises(ValueError):
            helper.resolve_span_item(dup, {"start": 2, "end": 1, "quote": "ab"})
        with self.assertRaises(ValueError):
            helper.resolve_span_item(dup, {"start": 0, "end": 0, "quote": ""})
        r_ok = helper.resolve_span_item(dup, {"start": 3, "end": 5, "quote": "ab"})
        self.assertEqual((r_ok["start"], r_ok["end"]), (3, 5))

    def _seed_og_take(self, task="a" * 64, kind="claim"):
        os.makedirs(self.og_state, exist_ok=True)
        take = {"task": task, "file": os.path.join(self.og_state, f"{task}.answer.json"),
                "pack": {"kind": kind, "price": 3, "level": 1, "ask": {"plain": "q?"}}}
        helper._save_json(helper.og_take_path(task), take)
        with open(take["file"], "w", encoding="utf-8") as f:
            f.write("{}\n")
        return task

    def test_cmd_og_submit_and_drop_raise_stop_and_omit_retry_usage(self):
        import og_desk
        task = self._seed_og_take()
        usage = json.dumps({"total_tokens": 500, "cost_usd": 0.01})
        stop_err = og_desk.StopRun("paused", "hub paused", "wait", 5, {})

        # Backwards-compatible default (no raise_stop): returns int exit code and prints OG_STOP_RUN
        with mock.patch.object(og_desk, "submit", side_effect=stop_err):
            rc, _, err = self.quiet(helper.cmd_og_submit,
                                    argparse.Namespace(task=task, file="", model="m", reason="", usage_json=usage))
        self.assertEqual(rc, 5)
        self.assertIn("OG_STOP_RUN", err)
        self.assertTrue(os.path.exists(helper.og_take_path(task)))

        # With raise_stop=True: logs error, prints OG_STOP_RUN, and raises StopRun
        with mock.patch.object(og_desk, "submit", side_effect=stop_err):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                with self.assertRaises(og_desk.StopRun):
                    helper.cmd_og_submit(argparse.Namespace(
                        task=task, file="", model="m", reason="", usage_json=usage, raise_stop=True))
        self.assertIn("OG_STOP_RUN", err_buf.getvalue())

        # With omit_retry_usage=True on DoorClosed/RetryLater: logs "{}" (empty usage), no double-counting
        for retry_err in (og_desk.DoorClosed("door-unreachable", "blip", "", 5, {}),
                          og_desk.RetryLater("og-timeout", "slow", "", 75, {})):
            with mock.patch.object(og_desk, "submit", side_effect=retry_err):
                rc, _, _ = self.quiet(helper.cmd_og_submit, argparse.Namespace(
                    task=task, file="", model="m", reason="", usage_json=usage, omit_retry_usage=True))
            self.assertEqual(rc, retry_err.exit_code)
            self.assertEqual(self.log_rows()[-1].get("usage"), {})

        # Non-retryable Refused still preserves usage even with omit_retry_usage=True
        with mock.patch.object(og_desk, "submit", side_effect=og_desk.Refused("no-local-pass", "bad", "", 2, {})):
            rc, _, _ = self.quiet(helper.cmd_og_submit, argparse.Namespace(
                task=task, file="", model="m", reason="", usage_json=usage, omit_retry_usage=True))
        self.assertEqual(rc, 2)
        self.assertEqual(self.log_rows()[-1].get("usage"), {"total_tokens": 500, "cost_usd": 0.01})

        # cmd_og_drop: default returns rc, raise_stop=True re-raises StopRun and keeps take.json
        with mock.patch.object(og_desk, "drop", side_effect=stop_err):
            rc, _, err = self.quiet(helper.cmd_og_drop,
                                    argparse.Namespace(task=task, why="other", model="m", usage_json=usage))
        self.assertEqual(rc, 5)
        self.assertIn("OG_STOP_RUN", err)
        self.assertTrue(os.path.exists(helper.og_take_path(task)))

        with mock.patch.object(og_desk, "drop", side_effect=stop_err):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                with self.assertRaises(og_desk.StopRun):
                    helper.cmd_og_drop(argparse.Namespace(
                        task=task, why="other", model="m", usage_json=usage, raise_stop=True))
        self.assertIn("OG_STOP_RUN", err_buf.getvalue())
        self.assertTrue(os.path.exists(helper.og_take_path(task)))

    def test_og_take_task_keeps_take_file_when_unexpected_kind_drop_fails(self):
        import og_desk
        task = "b" * 64
        take = {"task": task, "file": "a.json", "pack": {"kind": "hunt", "price": 1, "level": 0, "ask": {"plain": "q"}}}

        # Failed drop (DoorClosed / StopRun / Refused) must NOT delete .take.json
        for err in (
            og_desk.DoorClosed("door-unreachable", "down", "", 5, {}),
            og_desk.StopRun("paused", "paused", "", 2, {}),
            og_desk.Refused("refused", "nope", "", 2, {}),
        ):
            with mock.patch.object(og_desk, "next_task", return_value=take), \
                 mock.patch.object(og_desk, "drop", side_effect=err):
                with self.assertRaises(type(err)):
                    helper.og_take_task("claim", "m")
            self.assertTrue(os.path.exists(helper.og_take_path(task)), type(err).__name__)

        # LeaseGone / NothingToDo on drop DOES forget .take.json and logs withdrawn
        for gone in (og_desk.LeaseGone("no-live-lease", "gone", "", 3, {}),
                     og_desk.NothingToDo("nothing-to-do", "gone", "", 4, {})):
            with mock.patch.object(og_desk, "next_task", return_value=take), \
                 mock.patch.object(og_desk, "drop", side_effect=gone):
                view = helper.og_take_task("claim", "m")
            self.assertTrue(view["unexpected_kind"])
            self.assertFalse(os.path.exists(helper.og_take_path(task)), type(gone).__name__)
            self.assertEqual(self.log_rows()[-1]["action"], "withdrawn")

        # Successful drop forgets .take.json and logs released
        with mock.patch.object(og_desk, "next_task", return_value=take), \
             mock.patch.object(og_desk, "drop", return_value={"ok": True}):
            view = helper.og_take_task("claim", "m")
        self.assertTrue(view["unexpected_kind"])
        self.assertFalse(os.path.exists(helper.og_take_path(task)))
        self.assertEqual(self.log_rows()[-1]["action"], "released")

    def test_og_task_context_requires_subject_and_object_and_og_show_handles_stop_run(self):
        import hashlib
        import og_desk
        task = "d" * 64
        closure = os.path.join(self.state, "closure")
        os.makedirs(closure, exist_ok=True)
        src = b"Sample paper text."
        h = hashlib.sha256(src).hexdigest()
        with open(os.path.join(closure, h), "wb") as f:
            f.write(src)
        take = {
            "task": task, "closure_dir": closure, "file": "a.json",
            "pack": {"kind": "counter", "price": 5, "level": 1,
                     "ask": {"plain": "q", "payload": {"claim": "sha256:" + "1" * 64, "source_sha256": "sha256:" + h}}},
        }
        helper._save_json(helper.og_take_path(task), take)

        # Missing object must fail (even when subject is present)
        missing_obj = {"task": {"kind": "claim", "ask": {"plain": "q?", "payload": {"subject": "HGNC:1"}}}}
        with mock.patch.object(og_desk, "show", return_value=missing_obj):
            with self.assertRaisesRegex(ValueError, "subject and object"):
                helper.og_task_context(task)

        # Missing subject must also fail
        missing_subj = {"task": {"kind": "claim", "ask": {"plain": "q?", "payload": {"object": "MONDO:1"}}}}
        with mock.patch.object(og_desk, "show", return_value=missing_subj):
            with self.assertRaisesRegex(ValueError, "subject and object"):
                helper.og_task_context(task)

        # Both subject and object present succeeds
        both_ok = {"task": {"kind": "claim", "ask": {"plain": "q?", "payload": {"subject": "HGNC:1", "object": "MONDO:1"}}}}
        with mock.patch.object(og_desk, "show", return_value=both_ok):
            _, _, ctx = helper.og_task_context(task)
        self.assertEqual(ctx["claim"]["subject"], "HGNC:1")
        self.assertEqual(ctx["claim"]["object"], "MONDO:1")

        # StopRun in cmd_og_show must print OG_STOP_RUN via _og_fail, not swallow as OG_SHOW_ERROR
        stop = og_desk.StopRun("paused", "hub paused", "wait", 5, {})
        with mock.patch.object(og_desk, "show", side_effect=stop):
            rc, _, err = self.quiet(helper.cmd_og_show, argparse.Namespace(task=task, context=100, json=False))
        self.assertEqual(rc, 5)
        self.assertIn("OG_STOP_RUN", err)
        self.assertNotIn("OG_SHOW_ERROR", err)

    def test_cmd_og_status_preserves_switches(self):
        import og_desk
        payload = {"tier": 1, "switches": {"off": [{"switch": "kinds_off", "value": ["paper"]}]}, "extra": "drop"}
        with mock.patch.object(og_desk, "status", return_value=payload):
            rc, out, _ = self.quiet(helper.cmd_og_status, argparse.Namespace(model="m"))
        self.assertEqual(rc, 0)
        parsed = json.loads(out)
        self.assertIn("switches", parsed)
        self.assertEqual(parsed["switches"], payload["switches"])
        self.assertNotIn("extra", parsed)

    def test_cmd_check_og_fails_when_doctrine_version_missing(self):
        import og_desk
        with mock.patch.object(og_desk, "version", return_value="9.9.9"), \
             mock.patch.object(og_desk, "run_og", return_value={"ok": True}):
            rc, out, err = self.quiet(helper.cmd_check_og, argparse.Namespace(strict=True))
        self.assertEqual(rc, 1)
        self.assertNotIn("OG_OK", out)
        self.assertIn("UPSTREAM_CHANGED", err)

    def test_og_wait_for_task_allows_wait_s_30(self):
        import og_desk
        calls = []

        class FakeOgWait:
            NothingToDo = og_desk.NothingToDo
            StopRun = og_desk.StopRun

            def wait(self, left, model="", kind=""):
                calls.append(left)
                return {"task": "e" * 64, "pack": {"kind": "claim"}}

        res = helper._og_wait_for_task(FakeOgWait(), 30, "m", "claim")
        self.assertEqual(res["task"], "e" * 64)
        self.assertEqual(calls, [30])

    def test_cmd_stats_skips_malformed_jsonl_lines(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "run_log.jsonl"), "w", encoding="utf-8") as f:
            f.write('{"action": "submitted", "kind": "claim", "model": "m", "points": 3, "usage": {"total_tokens": 100}}\n')
            f.write('{"action": "submitted", truncated\n')
            f.write('null\n')
            f.write('{"action": "released", "kind": "claim", "model": "m", "points": 0}\n')
        rc, out, _ = self.quiet(helper.cmd_stats, argparse.Namespace())
        self.assertEqual(rc, 0)
        summary = json.loads(out)
        self.assertEqual(summary["actions"], {"submitted": 1, "released": 1})
        self.assertEqual(summary["submitted_nominal_points"], 3)
        self.assertEqual(summary["tracked_tokens"], {"total_tokens": 100})

    def test_cmd_og_build_check_prints_errors_on_failure(self):
        import og_desk
        task = self._seed_og_take()
        draft = os.path.join(self.state, "draft.json")
        with open(draft, "w", encoding="utf-8") as f:
            json.dump({"stated": "not_stated"}, f)
        chk_err = og_desk.CheckFailed("check-failed", "bad answer", "", 1,
                                      {"errors": ["answer.spans: missing", "answer.effect: invalid"]})
        with mock.patch.object(helper, "og_build", return_value=(helper.og_answer_path(task), {"stated": "not_stated"}, [])), \
             mock.patch.object(og_desk, "check", side_effect=chk_err):
            rc, _, err = self.quiet(helper.cmd_og_build, argparse.Namespace(
                task=task, draft=draft, allow_dose=False, check=True, model="m"))
        self.assertEqual(rc, 1)
        self.assertIn("answer.spans: missing", err)
        self.assertIn("answer.effect: invalid", err)

    def test_save_json_uses_unique_temp_files_safely(self):
        import threading
        target = os.path.join(self.state, "concurrent.json")
        errors = []

        def worker(idx):
            try:
                for n in range(25):
                    helper._save_json(target, {"worker": idx, "n": n})
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        with open(target, encoding="utf-8") as fh:
            self.assertIsInstance(json.load(fh), dict)
        leftovers = [f for f in os.listdir(self.state) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])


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
