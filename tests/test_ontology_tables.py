import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import helper  # noqa: E402
import og_claim  # noqa: E402
import ontology_tables  # noqa: E402
import run_og_claims  # noqa: E402


SAMPLE_HGNC = """hgnc_id\tsymbol\tname\tlocus_group\tstatus\talias_symbol\tprev_symbol
HGNC:8582\tPAH\tphenylalanine hydroxylase\tprotein-coding gene\tApproved\tPKU1\tPH
HGNC:4624\tGSS\tglutathione synthetase\tprotein-coding gene\tApproved\tGSHS\t
HGNC:99999\tWITHDRAWN1\twithdrawn gene\twithdrawn\tEntry Withdrawn\t\t
"""

SAMPLE_HP_OBO = """format-version: 1.2

[Term]
id: HP:0005667
name: Os odontoideum
namespace: human_phenotype
def: "Separation of the odontoid process from the body of the axis. Extra sentence omitted." [HPO:probinson]
synonym: "Abnormal axis" RELATED []

[Term]
id: HP:0000000
name: Obsolete thing
is_obsolete: true
"""

SAMPLE_MONDO_OBO = """format-version: 1.2

[Term]
id: MONDO:0005148
name: Lafora disease
def: "A progressive myoclonic epilepsy." [MONDO:patterns]
synonym: "Lafora body disease" EXACT []
xref: Orphanet:501 {source="MONDO:equivalentTo"}

[Term]
id: MONDO:0099999
name: Broader epilepsy
def: "Broad group." [MONDO:patterns]
xref: Orphanet:501 {source="MONDO:relatedTo"}
"""

SAMPLE_GO_OBO = """format-version: 1.2

[Term]
id: GO:0006915
name: apoptotic process
namespace: biological_process
def: "A programmed cell death process which begins when a cell receives an internal or external signal." [GOC:go_curators]
synonym: "apoptosis" NARROW []
"""

SAMPLE_ORPHA_XML = """<?xml version="1.0" encoding="UTF-8"?>
<JDBOR>
  <DisorderList count="3">
    <Disorder>
      <OrphaCode>180257</OrphaCode>
      <Name lang="en">Rare malignant breast tumor</Name>
      <Active>true</Active>
      <SynonymList count="1">
        <Synonym lang="en">Rare breast cancer</Synonym>
      </SynonymList>
      <DisorderType><Name lang="en">Category</Name></DisorderType>
      <DisorderGroup><Name lang="en">Group of disorders</Name></DisorderGroup>
    </Disorder>
    <Disorder>
      <OrphaCode>83420</OrphaCode>
      <Name lang="en">Proximal spinal muscular atrophy type 4</Name>
      <Active>true</Active>
      <SynonymList count="1">
        <Synonym lang="en">Spinal muscular atrophy, adult form</Synonym>
      </SynonymList>
      <DisorderType><Name lang="en">Clinical subtype</Name></DisorderType>
      <DisorderGroup><Name lang="en">Subtype of disorder</Name></DisorderGroup>
      <DisorderSummaryInformationAssociationList count="1">
        <DisorderSummaryInformationAssociation>
          <SummaryInformation>
            <SummaryInformationTextSectionAssociationList count="1">
              <SummaryInformationTextSectionAssociation>
                <TextSection>
                  <Contents>A rare genetic motor neuron disorder. Second sentence omitted.</Contents>
                  <TextSectionType><Name lang="en">Definition</Name></TextSectionType>
                </TextSection>
              </SummaryInformationTextSectionAssociation>
            </SummaryInformationTextSectionAssociationList>
          </SummaryInformation>
        </DisorderSummaryInformationAssociation>
      </DisorderSummaryInformationAssociationList>
    </Disorder>
    <Disorder>
      <OrphaCode>96369</OrphaCode>
      <Name lang="en">OBSOLETE: Early-onset schizophrenia</Name>
      <Active>false</Active>
      <DisorderType><Name lang="en">Disease</Name></DisorderType>
      <DisorderGroup><Name lang="en">Disorder</Name></DisorderGroup>
    </Disorder>
  </DisorderList>
</JDBOR>
"""


class TestOntologyTables(unittest.TestCase):
    def tearDown(self):
        helper._TABLE_CACHE.clear()
        og_claim.clear_id_name_cache()

    def test_parse_hgnc_skips_withdrawn_and_keeps_full_name(self):
        rows = ontology_tables.parse_hgnc_tsv(io.StringIO(SAMPLE_HGNC))
        self.assertEqual([r["id"] for r in rows], ["HGNC:8582", "HGNC:4624"])
        pah = rows[0]
        self.assertEqual(pah["label"], "PAH")
        self.assertEqual(pah["name"], "phenylalanine hydroxylase")
        self.assertEqual(pah["kind"], "protein-coding gene")
        self.assertEqual(pah["synonyms"], ["PKU1", "PH"])

    def test_parse_hp_and_mondo_orpha_and_go(self):
        hp = ontology_tables.parse_obo_table(io.StringIO(SAMPLE_HP_OBO), "HP", default_kind="phenotype")
        self.assertEqual(len(hp), 1)
        self.assertEqual(hp[0]["id"], "HP:0005667")
        self.assertEqual(hp[0]["label"], "Os odontoideum")
        self.assertEqual(hp[0]["definition"], "Separation of the odontoid process from the body of the axis.")
        self.assertEqual(hp[0]["synonyms"], ["Abnormal axis"])

        mondo, orpha = ontology_tables.parse_obo_table(
            io.StringIO(SAMPLE_MONDO_OBO), "MONDO", default_kind="disease", extract_orpha=True
        )
        self.assertEqual(len(mondo), 2)
        self.assertEqual(len(orpha), 1)
        self.assertEqual(orpha[0]["id"], "ORPHA:501")
        self.assertEqual(orpha[0]["label"], "Lafora disease")  # equivalentTo beats relatedTo

        go = ontology_tables.parse_obo_table(io.StringIO(SAMPLE_GO_OBO), "GO", default_kind="gene ontology")
        self.assertEqual(go[0]["kind"], "biological process")

    def test_parse_orphanet_xml_and_merge_with_mondo_fallback(self):
        rows = ontology_tables.parse_orphanet_xml(io.StringIO(SAMPLE_ORPHA_XML))
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(set(by_id), {"ORPHA:180257", "ORPHA:83420", "ORPHA:96369"})
        self.assertEqual(by_id["ORPHA:180257"]["label"], "Rare malignant breast tumor")
        self.assertEqual(by_id["ORPHA:180257"]["kind"], "disease category")
        self.assertEqual(by_id["ORPHA:180257"]["synonyms"], ["Rare breast cancer"])
        self.assertEqual(by_id["ORPHA:83420"]["kind"], "disease subtype")
        self.assertEqual(by_id["ORPHA:83420"]["definition"], "A rare genetic motor neuron disorder.")
        self.assertEqual(by_id["ORPHA:96369"]["label"], "Early-onset schizophrenia")

        _, mondo_orpha = ontology_tables.parse_obo_table(
            io.StringIO(SAMPLE_MONDO_OBO), "MONDO", default_kind="disease", extract_orpha=True
        )
        # Fallback adds ORPHA:501 (not in XML) and fills missing def, without overriding Orphanet labels
        merged = {r["id"]: r for r in ontology_tables.merge_orpha_rows(rows, mondo_orpha + [
            {"id": "ORPHA:180257", "label": "Wrong MONDO label", "definition": "Fallback def.", "synonyms": []}
        ])}
        self.assertIn("ORPHA:501", merged)
        self.assertEqual(merged["ORPHA:180257"]["label"], "Rare malignant breast tumor")
        self.assertEqual(merged["ORPHA:180257"]["definition"], "Fallback def.")

    def test_sync_tables_and_id_names_disambiguation(self):
        payloads = {
            ontology_tables.SOURCES["HGNC"]["url"]: SAMPLE_HGNC,
            ontology_tables.SOURCES["HP"]["url"]: SAMPLE_HP_OBO,
            ontology_tables.SOURCES["MONDO"]["url"]: SAMPLE_MONDO_OBO,
            ontology_tables.SOURCES["ORPHA"]["url"]: SAMPLE_ORPHA_XML,
            ontology_tables.SOURCES["GO"]["url"]: SAMPLE_GO_OBO,
        }
        with tempfile.TemporaryDirectory() as d:
            summary = ontology_tables.sync_tables(
                tables_dir=d,
                downloader=lambda url: io.StringIO(payloads[url]),
                log=lambda *_: None,
            )
            self.assertEqual(summary, {"HGNC": 2, "HP": 1, "MONDO": 2, "ORPHA": 4, "GO": 1})
            # Re-running without --force skips existing files
            summary2 = ontology_tables.sync_tables(
                tables_dir=d,
                downloader=lambda url: (_ for _ in ()).throw(AssertionError("should not download")),
                log=lambda *_: None,
            )
            self.assertEqual(summary2["HGNC"], "skipped")
            self.assertEqual(summary2["ORPHA"], "skipped")

            # Wire helper.TABLES_DIR (while leaving DATA_DIR at default non-existent rare-diseases/data)
            with mock.patch.object(helper, "TABLES_DIR", d):
                helper._TABLE_CACHE.clear()
                og_claim.clear_id_name_cache()
                pah = og_claim.id_names("HGNC:8582")
                self.assertIn("phenylalanine hydroxylase", pah[0])
                self.assertIn("protein-coding gene", pah[0])
                axis = og_claim.id_names("HP:0005667")
                self.assertIn("Os odontoideum", axis[0])
                self.assertIn("odontoid process", axis[0])
                orpha = og_claim.id_names("ORPHA:501")
                self.assertIn("Lafora disease", orpha[0])
                cat = og_claim.id_names("ORPHA:180257")
                self.assertIn("Rare malignant breast tumor", cat[0])
                self.assertIn("disease category", cat[0])

                # When DATA_DIR is explicitly monkeypatched to an empty temp dir, local TABLES_DIR does NOT leak
                with tempfile.TemporaryDirectory() as empty_legacy:
                    with mock.patch.object(helper, "DATA_DIR", empty_legacy):
                        helper._TABLE_CACHE.clear()
                        og_claim.clear_id_name_cache()
                        self.assertEqual(og_claim.id_names("HGNC:8582"), [])

    def test_detach_command_sets_unbuffered_flag(self):
        cmd = run_og_claims.detach_command(["--backend", "lmstudio", "--until-stop"])
        self.assertEqual(cmd[1], "-u")
        self.assertEqual(cmd[-3:], ["--backend", "lmstudio", "--until-stop"])

    def test_compact_definition_handles_abbreviations_and_parens(self):
        d = "A programmed cell death process (e.g. DNA damage) that ends a cell. Second sentence."
        self.assertEqual(
            ontology_tables.compact_definition(d),
            "A programmed cell death process (e.g. DNA damage) that ends a cell.",
        )

    def test_clipped_context_preserves_source_title(self):
        src = (
            "=== rec 1 ===\n"
            "title: Mechanism of Sanhua Decoction (SHD) in Ischemic Stroke.\n"
            + ("filler text " * 200)
            + "SHD reduced infarct size in rats."
        ).encode("utf-8")
        ws = src.index(b"SHD reduced")
        take = {
            "task": "t1",
            "pack": {
                "kind": "claim",
                "ask": {
                    "plain": "Map step: does this one paper state that SHD is linked to ischemic stroke?",
                    "payload": {"subject": "HGNC:30633", "object": "HP:0002140", "span": {"start": ws, "end": len(src)}},
                },
            },
        }
        ctx = og_claim.claim_context(take, src, context_bytes=120)
        self.assertFalse(ctx["starts_at_beginning"])
        self.assertIn("Sanhua Decoction", ctx["source_title"])
        pv = og_claim.prompt_view(ctx)
        self.assertIn("SOURCE TITLE (from start of source", pv)
        self.assertIn("Sanhua Decoction", pv)
        # When context includes start of source, SOURCE TITLE is not duplicated
        full_ctx = og_claim.claim_context(take, src, context_bytes=10_000)
        self.assertEqual(full_ctx["source_title"], "")
        self.assertNotIn("SOURCE TITLE", og_claim.prompt_view(full_ctx))
        # Safe anonymized header falls through to the real title on the next line
        safe_src = ("=== rec 1 ===\ntitle: safe\nActual Paper Title Here.\n" + ("x " * 200) + "TARGET").encode("utf-8")
        self.assertEqual(og_claim._source_title(safe_src, 300), "Actual Paper Title Here.")


if __name__ == "__main__":
    unittest.main()
