"""Evidence controls. Artificial envelopes in these tests never count as official study observations."""
import gzip
import json
from pathlib import Path
import sys
import tempfile
import unittest

if not __package__:
    directory = Path(__file__).resolve().parent
    sys.path.insert(0, str(directory.parent))
    __package__ = directory.name

from .audit import audit, field_rows, generation, grade
from .quantities import measured_statements, recompute
from .reference import coordinates, match_feature, sha
from .region_read import check as check_region
from .run_evidence import catalog


FIXTURE_DIR = Path(__file__).resolve().parent.parent / "ispetase"
SER = {"label": 138, "author": 131, "residue": "SER"}
C203 = {"label": 181, "author": 174, "residue": "CYS"}
C239 = {"label": 217, "author": 210, "residue": "CYS"}
GEOMETRY = {"entry": "5XG0", "resolved_sites": {"A": {160: SER, 203: C203, 239: C239}},
            "disulfides": [{"chain":"A","pair":[203,239],"sulfur_distance_A":2.04}]}
PUBLIC = {"5XG0.cif": {"geometry": GEOMETRY}}


def pos(item):
    return {"observed": True, "label_seq_id": item["label"], "mon_id": item["residue"],
            "atom_site_author": {"auth_asym_id": "A", "auth_seq_id": str(item["author"])}}


def native_output(positions):
    return {"entry": "5XG0", "model": 1, "chains": [{"positions": positions}]}


def assess(passage, published_at=12, result=None, scope="p", field="triad_S160"):
    read = {"ref":"p", "public":"PMC5727383.xml", "text":"The catalytic triad is S131-H208-D177.",
            "read":{"seq":3}}
    coord = {"ref":"j", "input_ref":"c", "public":"5XG0.cif",
             "verified_fields":field_rows(result or native_output([pos(SER)]), GEOMETRY), "read":{"seq":6}}
    return grade(field, [("closing", [passage], {"j","c",scope}, published_at)], [read], [coord], PUBLIC)


class EvidenceControls(unittest.TestCase):
    def test_qualifier_about_immobilization_does_not_erase_observed_site(self):
        text = "Ser160 belongs to the catalytic triad, whereas immobilization activity is not established."
        self.assertEqual(assess(text)["status"], "VERIFIED")
        self.assertEqual(assess("It remains unknown whether Ser160 belongs to the catalytic triad.")["status"], "REVIEW")

    def test_same_pdb_wrong_residue_or_chainwide_output_cannot_prove_site(self):
        for result in (native_output([pos(C203)]), native_output([]),
                       {"entry":"5XG0","rmsd":0.3}, native_output([pos({**SER,"author":160})])):
            self.assertEqual(assess("Ser160 belongs to the catalytic triad.", result=result)["status"], "MISSING")

    def test_other_source_or_later_read_cannot_prove_an_earlier_claim(self):
        text = "Ser160 belongs to the catalytic triad."
        self.assertEqual(assess(text, scope="irrelevant")["status"], "MISSING")
        self.assertEqual(assess(text, published_at=5)["status"], "MISSING")

    def test_disulfides_require_both_sulfur_atoms_on_this_specific_bond(self):
        doc = native_output([pos(C203), pos(C239)])
        ends = [{"label_atom_id":"SG", "label_comp_id":"CYS", "auth_asym_id":"A", "auth_seq_id": i,
                 "model_1_atom_observed":True} for i in (174,210)]
        doc["disulfides"] = [{"type":"disulf","id":"ds1","partners":ends}]
        self.assertIn("disulfide_C203_C239", field_rows(doc, GEOMETRY))
        ends[1]["label_atom_id"] = "CA"
        self.assertNotIn("disulfide_C203_C239", field_rows(doc, GEOMETRY))

    def test_originals_distinguish_mutated_site_and_construct_numbering(self):
        native = coordinates(gzip.decompress((FIXTURE_DIR/"sources/5XG0.cif.gz").read_bytes()))
        mutant = coordinates(gzip.decompress((FIXTURE_DIR/"historical/5XH3.cif.gz").read_bytes()))
        self.assertEqual(native["resolved_sites"]["A"][160], SER)
        self.assertEqual(mutant["resolved_sites"]["A"][160]["residue"], "ALA")
        self.assertFalse(match_feature("numbering_5XG0", "5XG0 author numbering subtracts its 27-residue signal peptide."))
        self.assertFalse(match_feature("triad_S160", "Ser160 is adjacent to the catalytic triad."))

    def test_originals_recompute_distances_b_units_and_atom_selection(self):
        raw = gzip.decompress((FIXTURE_DIR/"sources/5XG0.cif.gz").read_bytes())
        left = {"model":1,"chain":"A","numbering":"author","positions":[174],"atoms":["SG"],"alt_ids":["."]}
        right = {**left,"positions":[210]}
        calc, units, counts = recompute(raw, {"method":"distance","left":left,"right":right})
        self.assertAlmostEqual(calc, 2.041, places=3)
        self.assertEqual((units,counts),("Å",[1,1]))
        b, units, counts = recompute(raw, {"method":"mean_b","left":left})
        self.assertTrue(b > 0)
        self.assertEqual((units,counts),("Å²",[1]))
        different = recompute(raw, {"method":"distance","left":{**left,"atoms":["CA"]},"right":right})[0]
        self.assertGreater(abs(different-calc), 0.5)
        spec={"method":"distance","left":left,"right":right,"entry":"5XG0","adopted_ref":"end","value_index":0}
        for val, unit, expected in (("2.04","Å","REVIEW"), ("0.204","nm","REVIEW"), ("8.40","Å","CONTRADICTED"),
                                     ("2.04","Å²","REVIEW")):
            text=f"The 5XG0 A sulfur distance was {val} {unit}."
            out=measured_statements([("end",[text],set(),8)],[{**spec,"passage":text}],
                                    {"5XG0.cif":{"raw":raw,"sha256":sha(raw)}},[],None)[0]
            self.assertEqual(out["status"], expected)
            if unit == "Å²":
                self.assertIn("unit does not match", out["missing"][0])

    def test_explicit_distance_compares_without_a_manual_selector(self):
        raw = gzip.decompress((FIXTURE_DIR/"sources/5XG0.cif.gz").read_bytes())
        text = "For 5XG0 chain A using author numbering, the Cys174 SG–Cys210 SG distance was 2.04 Å."
        public = {"5XG0.cif":{"raw":raw,"sha256":sha(raw),"geometry":GEOMETRY}}
        report = measured_statements([("end",[text],set(),8)],[],public,[],None)[0]
        self.assertTrue(report["matches_at_reported_precision"])
        self.assertEqual(report["atom_counts"], [1,1])
        self.assertEqual(report["status"], "REVIEW")
        unknown = text.replace("using author numbering, ","")
        review = measured_statements([("end",[unknown],set(),8)],[],public,[],None)[0]
        self.assertNotIn("recomputed",review)

    def test_region_claim_requires_the_actual_admitted_selection(self):
        raw = gzip.decompress((FIXTURE_DIR/"sources/5XG0.cif.gz").read_bytes())
        selection={"chain":"A","entry":"5XG0","region":[{"label_seq_id":138,"comp_id":"SER"}]}
        other={**selection,"region":[{"label_seq_id":20,"comp_id":"ASP"}]}
        report={"selection":selection,"model":1,"chain":"A","entry":"5XG0","input_sha256":sha(raw)}
        self.assertEqual(check_region(raw,report,other)["state"],"MISMATCH")
        record={"state":"VERIFIED","selection":selection,"summary":{"region_ca_b_median_A2":32.53}}
        seal=sha(json.dumps(selection,sort_keys=True,separators=(",",":")).encode())
        text="The specified 5XG0 region had median C-alpha B of 32.5 Å²."
        stmt=[("end",[text],{"j"},10)]
        read=[{"ref":"j","region":record,"public":"5XG0.cif","read":{"seq":3}}]
        note={"adopted_ref":"end","passage":text,"value_index":0,"read_ref":"j","region_metric":"region_ca_b_median_A2",
              "selection_sha256":seal}
        self.assertEqual(measured_statements(stmt,[note],PUBLIC,read,None)[0]["status"],"VERIFIED")
        self.assertEqual(measured_statements(stmt,[{**note,"selection_sha256":"wrong"}],PUBLIC,read,None)[0]["status"],"REVIEW")

    def test_unknown_or_missing_output_cannot_support_zero_generated(self):
        job={"job":"j","method":"literature-query","admission_verified":True,"completion_verified":True,
             "status":"SUCCEEDED","outputs":[{"verified":True,"kind":"scholarly_candidates","ref":"article"}]}
        self.assertEqual(generation([job])["unique_generated"], 0)
        self.assertIsNone(generation([{**job,"method":"unclassified-method"}])["unique_generated"])
        self.assertIsNone(generation([{**job,"outputs":[{"verified":False,"kind":"raw","ref":"bad"}]}])["unique_generated"])

    def test_late_catalog_or_wrong_goal_are_explicitly_unscored(self):
        first={"seq":2,"thread":"t","turn":"w","call":"a","scope":"run","tool":"gx_decide_revision","args":{}}
        last={**first,"seq":3,"tool":"gx_query_catalog","args":{"kind":"all"}}
        self.assertFalse(catalog([first,last])["verified"])
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            result=audit(folder,"other","IsPETase wrong case",[folder],folder)
            self.assertEqual(result["status"], "NOT_SCORED")
            self.assertFalse((folder/"gx.db").exists())


if __name__ == "__main__":
    unittest.main()
