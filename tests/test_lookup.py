import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import helper  # noqa: E402

ROWS = {
    "MONDO": [
        {"id": "MONDO:0005494", "label": "triple-negative breast carcinoma", "obsolete": False, "synonyms": []},
        {"id": "MONDO:0010200", "label": "Wilson disease", "obsolete": False, "synonyms": []},
        {"id": "MONDO:0019087", "label": "cholangiocarcinoma", "obsolete": False, "synonyms": []},
    ],
    "ORPHA": [],
    "UNIPROT": [
        {"id": "UNIPROT:O15379", "label": "Histone deacetylase 3", "obsolete": False, "synonyms": ["HDAC3"]},
        {"id": "UNIPROT:P14625", "label": "Endoplasmin", "obsolete": False,
         "synonyms": ["HSP90B1", "Heat shock protein 90 kDa beta member 1"]},
    ],
}


class TestLookup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for prefix, rows in ROWS.items():
            with open(os.path.join(self.tmp.name, f"release.{prefix}.jsonl"), "w") as f:
                f.write("".join(json.dumps(r) + "\n" for r in rows))
        self._old = helper.DATA_DIR
        helper.DATA_DIR = self.tmp.name
        helper._TABLE_CACHE.clear()

    def tearDown(self):
        helper.DATA_DIR = self._old
        helper._TABLE_CACHE.clear()
        self.tmp.cleanup()

    def run_lookup(self, *argv):
        args = helper.build_parser().parse_args(["lookup", *argv])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = args.func(args)
        return rc, out.getvalue(), err.getvalue()

    def test_exact_unchanged(self):
        rc, out, _ = self.run_lookup("--for", "target", "HDAC3")
        self.assertEqual(rc, 0)
        self.assertIn('"UNIPROT:O15379"', out)
        self.assertNotIn("approximate", out)

    def test_variant_is_marked_approximate(self):
        rc, out, _ = self.run_lookup("--for", "disease", "triple-negative breast cancer")
        self.assertEqual(rc, 0)
        self.assertIn("APPROXIMATE", out)
        self.assertIn('"approximate": true', out)
        self.assertIn("MONDO:0005494", out)

    def test_spelling_is_marked_approximate(self):
        rc, out, _ = self.run_lookup("MONDO", "Wilsons disease")
        self.assertEqual(rc, 0)
        self.assertIn('"approx_spelling"', out)

    def test_no_broader_or_related_guess(self):
        # A narrower disease must not be offered its broader parent, nor a gene its paralog.
        rc, _, err = self.run_lookup("--for", "disease", "intrahepatic cholangiocarcinoma")
        self.assertEqual(rc, 1)
        self.assertIn("NONE", err)
        rc, _, err = self.run_lookup("--for", "target", "Heat shock protein HSP 90-alpha")
        self.assertEqual(rc, 1)

    def test_exact_flag_skips_approximate(self):
        rc, _, _ = self.run_lookup("--exact", "--for", "disease", "triple-negative breast cancer")
        self.assertEqual(rc, 1)

    def test_several_names_in_one_call(self):
        rc, out, _ = self.run_lookup("--for", "target", "HDAC3", "HSP90AA1", "Histone deacetylase 3")
        self.assertEqual(rc, 0)
        self.assertEqual(out.count("== "), 3)
        self.assertIn("== HSP90AA1\nNONE", out)
        self.assertEqual(out.count("UNIPROT:O15379"), 2)


if __name__ == "__main__":
    unittest.main()
