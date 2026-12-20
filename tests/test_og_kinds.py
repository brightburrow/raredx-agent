"""Recheck, paper and counter tasks: the builders, the rubric each reader gets, and which kinds the runner takes."""

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import helper  # noqa: E402
import og_counter  # noqa: E402
import og_desk  # noqa: E402
import og_kinds  # noqa: E402
import og_paper  # noqa: E402
import run_og_claims  # noqa: E402

SOURCE = ("title: A cohort.\nActivating variants in PIK3CA cause lymphedema in these patients. "
          "Alpelisib binds PIK3CA in cells. KRAS was studied too.").encode("utf-8")
ENTITIES = [{"id": "HGNC:8975", "name": "PIK3CA"}, {"id": "HGNC:6407", "name": "KRAS"},
            {"id": "CHEBI:1", "name": "alpelisib"}, {"id": "ORPHA:79383", "name": "lymphedema"}]


def paper_take(entities=ENTITIES):
    return {"task": "ab" * 32, "pack": {"kind": "paper", "ask": {"plain": "Read this one paper whole", "payload": {
        "source": "sha256:" + "1" * 64, "source_sha256": "sha256:" + "2" * 64, "entities": entities}}}}


def pair(subject, relation, obj, effect="positive", quotes=("Activating variants in PIK3CA cause lymphedema",)):
    return {"subject": subject, "relation": relation, "object": obj, "effect": effect, "quotes": list(quotes)}


class TestPaperBuilder(unittest.TestCase):
    def test_builds_offsets_and_maps_names(self):
        answer, warnings = og_paper.build_paper({"pairs": [
            pair("HGNC:8975", "causes", "ORPHA:79383"),
            pair("alpelisib", "binds", "PIK3CA", quotes=["Alpelisib binds PIK3CA"])]}, paper_take(), SOURCE)
        a = answer["pairs"][0]["spans"][0]
        self.assertEqual(SOURCE[a["start"]:a["end"]].decode(), a["quote"])
        self.assertEqual(answer["pairs"][1]["subject"], "CHEBI:1")
        self.assertEqual(answer["pairs"][1]["object"], "HGNC:8975")
        self.assertEqual(len([w for w in warnings if "is a name" in w]), 2)

    def test_refuses_what_the_rules_forbid(self):
        cases = [
            (pair("HGNC:9999", "causes", "ORPHA:79383"), "not one of the listed entities"),
            (pair("ORPHA:79383", "causes", "HGNC:8975"), "swap"),
            (pair("CHEBI:1", "binds", "HGNC:8975", "negative", ["Alpelisib binds PIK3CA"]), "negative does not apply"),
            (pair("HGNC:8975", "causes", "HGNC:8975"), "same id"),
            (pair("HGNC:8975", "causes", "ORPHA:79383", quotes=["words not in the source"]), "not found"),
            (pair("HGNC:8975", "causes", "ORPHA:79383", quotes=[]), "at least 1"),
        ]
        for p, why in cases:
            with self.subTest(why=why):
                with self.assertRaises(ValueError) as e:
                    og_paper.build_paper({"pairs": [p]}, paper_take(), SOURCE)
                self.assertIn(why, str(e.exception))
        # Both subject and object in NOT_SUBJECT_PREFIXES must be refused, and treats on HP: refused
        ents = ENTITIES + [{"id": "HP:0001004", "name": "lymphedema phenotype"}]
        with self.assertRaisesRegex(ValueError, "neither"):
            og_paper.build_paper({"pairs": [pair("ORPHA:79383", "associated_with", "HP:0001004")]}, paper_take(ents), SOURCE)
        with self.assertRaisesRegex(ValueError, "phenotype"):
            og_paper.build_paper({"pairs": [pair("CHEBI:1", "treats", "HP:0001004")]}, paper_take(ents), SOURCE)

    def test_impossible_paper_detected_zero_token(self):
        self.assertTrue(og_paper.impossible_reason(paper_take([{"id": "HGNC:8975", "name": "PIK3CA"}])))
        self.assertTrue(og_paper.impossible_reason(paper_take([
            {"id": "ORPHA:79383", "name": "lymphedema"}, {"id": "HP:0001004", "name": "edema"}])))
        self.assertEqual(og_paper.impossible_reason(paper_take(ENTITIES)), "")
        take = paper_take([{"id": "ORPHA:79383", "name": "lymphedema"}, {"id": "HP:0001004", "name": "edema"}])
        reader = mock.Mock()
        reader.usage = {}
        with mock.patch.object(helper, "og_load_take", return_value=take), \
                mock.patch.object(run_og_claims, "drop") as dr:
            res = run_og_claims.work_one(take["task"], reader, "m", 1500, log=lambda *_: None)
        self.assertEqual(res, "dropped")
        reader.ask.assert_not_called()
        self.assertIn("no drug or gene", dr.call_args[0][1])

    def test_no_pair_is_nothing_stated(self):
        with self.assertRaises(og_kinds.NothingStated):
            og_paper.build_paper({"pairs": []}, paper_take(), SOURCE)

    def test_a_pair_twice_is_kept_once(self):
        answer, warnings = og_paper.build_paper({"pairs": [
            pair("HGNC:8975", "causes", "ORPHA:79383"), pair("HGNC:8975", "associated_with", "ORPHA:79383")]},
            paper_take(), SOURCE)
        self.assertEqual(len(answer["pairs"]), 1)
        self.assertTrue(any("each pair once" in w for w in warnings))

    def test_refuses_a_dose(self):
        src = b"PIK3CA inhibitor alpelisib at 250 mg daily improved lymphedema."
        with self.assertRaises(ValueError) as e:
            og_paper.build_paper({"pairs": [pair("CHEBI:1", "treats", "ORPHA:79383",
                                                 quotes=["alpelisib at 250 mg daily improved lymphedema"])]},
                                 paper_take(), src)
        self.assertIn("DOSE", str(e.exception))

    def test_prompt_lists_entities_and_whole_source(self):
        with mock.patch.object(og_paper.og_claim, "id_names", return_value=[]):
            ctx = og_paper.paper_context(paper_take(), SOURCE)
        view = og_paper.prompt_view(ctx)
        self.assertIn("- HGNC:8975  PIK3CA", view)
        self.assertIn(SOURCE.decode(), view)


class TestCounterBuilder(unittest.TestCase):
    take = {"task": "cd" * 32, "pack": {"kind": "counter", "ask": {"plain": "Does source X contradict or limit claim Y",
            "payload": {"claim": "sha256:" + "e" * 64, "source_sha256": "sha256:" + "2" * 64,
                        "around": {"start": 0, "end": 17}}}}}

    def test_findings(self):
        a, _ = og_counter.build_counter({"finding": "limits", "quotes": ["KRAS was studied too"]}, self.take, SOURCE)
        self.assertEqual(a["finding"], "limits")
        self.assertEqual(SOURCE[a["spans"][0]["start"]:a["spans"][0]["end"]], b"KRAS was studied too")
        a, w = og_counter.build_counter({"finding": "none_found", "quotes": ["KRAS was studied too"], "note": "x"},
                                        self.take, SOURCE)
        self.assertEqual(a, {"finding": "none_found"})
        self.assertEqual(len(w), 2)
        with self.assertRaises(ValueError) as e:
            og_counter.build_counter({"finding": "contradicts"}, self.take, SOURCE)
        self.assertIn("no evidence span", str(e.exception))
        with self.assertRaises(ValueError):
            og_counter.build_counter({"finding": "refutes", "quotes": ["KRAS was studied too"]}, self.take, SOURCE)

    def test_claim_comes_from_og_show(self):
        self.assertEqual(og_counter.claim_id(self.take), "e" * 64)
        shown = {"task": {"kind": "claim", "ask": {
            "plain": "Does this one paper state that KRAS is linked to Noonan syndrome? Unproven research leads.",
            "payload": {"subject": "HGNC:6407", "object": "ORPHA:648"}}}}
        c = og_counter.claim_of(shown)
        self.assertEqual(c["ask"], "Does this one paper state that KRAS is linked to Noonan syndrome?")
        with mock.patch.object(og_counter.og_claim, "id_names", return_value=[]):
            view = og_counter.prompt_view(og_counter.counter_context(self.take, SOURCE, c))
        self.assertIn("SUBJECT: HGNC:6407", view)
        self.assertIn("<<<AROUND\ntitle: A cohort.\n", view)


class TestKinds(unittest.TestCase):
    def test_rubrics_custom_dir_and_minimal_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            # 1. Empty rubric dir -> minimal schema prompt (no committed template required)
            og_kinds.clear_cache()
            claim_min = og_kinds.rubric("claim", rubric_dir=d, include_doctrine=False)
            self.assertIn("minimal schema prompt", claim_min)
            self.assertIn('"stated"', claim_min)
            self.assertIn("RELEASE:", claim_min)
            self.assertEqual(og_kinds.rubric("recheck", rubric_dir=d, include_doctrine=False), claim_min)
            self.assertIn("Paper task (minimal schema prompt)",
                          og_kinds.rubric("paper", rubric_dir=d, include_doctrine=False))
            self.assertIn("Counter task (minimal schema prompt)",
                          og_kinds.rubric("counter", rubric_dir=d, include_doctrine=False))
            self.assertEqual(og_kinds.rubric_source("claim", rubric_dir=d, include_doctrine=False), "minimal-schema")

            # 2. init_rubrics seeds starter files and refuses overwrite unless force=True
            seeded = og_kinds.init_rubrics(target_dir=d, force=False, include_doctrine=False)
            self.assertEqual({k: v["status"] for k, v in seeded.items()},
                             {"claim": "created", "paper": "created", "counter": "created"})
            again = og_kinds.init_rubrics(target_dir=d, force=False, include_doctrine=False)
            self.assertEqual({k: v["status"] for k, v in again.items()},
                             {"claim": "exists", "paper": "exists", "counter": "exists"})
            forced = og_kinds.init_rubrics(target_dir=d, force=True, include_doctrine=False)
            self.assertEqual({k: v["status"] for k, v in forced.items()},
                             {"claim": "overwritten", "paper": "overwritten", "counter": "overwritten"})

            # 3. Custom user rubric files splice PAPER_FROM_CLAIM sections cleanly
            with open(os.path.join(d, "claim-rubric.md"), "w", encoding="utf-8") as f:
                f.write("# Custom claim\n\n## stated (required)\nS\n\n"
                        "## relation (what the subject does to the object)\nR\n\n"
                        "## effect\nE\n\n## Traps\nT\n")
            with open(os.path.join(d, "paper-rubric.md"), "w", encoding="utf-8") as f:
                f.write("# Paper rubric\n\nP\n")
            with open(os.path.join(d, "counter-rubric.md"), "w", encoding="utf-8") as f:
                f.write("# Counter rubric\n\nC\n")
            og_kinds.clear_cache()
            paper = og_kinds.rubric("paper", rubric_dir=d)
            self.assertIn("# Paper rubric", paper)
            for t in og_kinds.PAPER_FROM_CLAIM:
                self.assertIn("## " + t, paper)
            self.assertNotIn("## stated (required)", paper)
            self.assertEqual(og_kinds.rubric("recheck", rubric_dir=d), og_kinds.rubric("claim", rubric_dir=d))
            self.assertIn("# Counter rubric", og_kinds.rubric("counter", rubric_dir=d))

    def test_hunt_is_given_back_with_its_reason(self):
        self.assertIn("pins no papers", og_kinds.give_back_reason("hunt"))
        self.assertIn("claim, recheck, paper, counter", og_kinds.give_back_reason("split"))

    def test_take_asks_og_for_any_kind_and_gives_back_hunt(self):
        og = mock.Mock(wraps=og_desk)
        og.task_view = og_desk.task_view
        og.next_task = mock.Mock(return_value={"task": "ef" * 32, "pack": {"kind": "hunt"}})
        og.drop = mock.Mock(return_value={})
        with tempfile.TemporaryDirectory() as d, mock.patch.object(helper, "_og", return_value=og), \
                mock.patch.object(helper, "OG_STATE_DIR", d), mock.patch.object(helper, "append_run_log"):
            view = helper.og_take_task(og_kinds.SUPPORTED, "m")
        self.assertEqual(og.next_task.call_args[0][0], "")  # several kinds: og next takes one --kind, so none
        self.assertTrue(view["unexpected_kind"])
        self.assertIn("pins no papers", og.drop.call_args[0][1])

    def test_one_kind_is_passed_to_og(self):
        self.assertEqual(helper.og_kind_arg(("claim",)), "claim")
        self.assertEqual(helper.og_kinds_of("claim, paper"), ("claim", "paper"))

    def test_board_filters_by_kinds(self):
        rows = {"tasks": [{"id": "a" * 64, "kind": "paper", "you": "takeable"},
                          {"id": "b" * 64, "kind": "hunt", "you": "takeable"},
                          {"id": "c" * 64, "kind": "recheck", "you": "takeable", "live": {"holders": 1}}]}
        self.assertEqual(og_desk.takeable(rows, ("paper", "recheck")), ["a" * 64, "c" * 64])
        self.assertEqual(og_desk.takeable(rows, "paper"), ["a" * 64])

    def test_runner_refuses_an_unknown_kind(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write('{"owner_approved": true}')
        with mock.patch("sys.stderr"):
            self.assertEqual(run_og_claims.main(["--config", f.name, "--backend", "lmstudio", "--kind", "hunt",
                                                 "--no-launch"]), 2)
        os.unlink(f.name)


if __name__ == "__main__":
    unittest.main()
