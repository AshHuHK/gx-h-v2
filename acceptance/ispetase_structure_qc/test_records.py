"""Focused calibration of numbering and deposited links using public mmCIF originals."""
from pathlib import Path
import runpy
import unittest

from Bio.PDB.MMCIF2Dict import MMCIF2Dict

ROOT = Path(__file__).resolve().parents[2]
READER = runpy.run_path(str(ROOT / "gx-h/plugins/installed/org.gx.polymer-record-qc/1.0.0/job-scripts/records.py"))
CRAMBIN = Path(__file__).with_name("materials") / "1CRN.cif"
CALMODULIN = ROOT / "acceptance/science_assets/reuse/materials/1CLL.cif"


class TestDepositedRecords(unittest.TestCase):
    def test_crambin_disulfide_endpoints_and_alternate_specific_record(self):
        document = READER["measure"](CRAMBIN)
        endpoints = [tuple(int(p["label_seq_id"]) for p in d["partners"]) for d in document["disulfides"]]
        self.assertEqual(endpoints, [(3, 40), (4, 32), (16, 26)])
        self.assertTrue(all(p["model_1_atom_observed"] for d in document["disulfides"] for p in d["partners"]))
        # A derived negative control assigns a non-existent alternate to a recorded atom.
        cif = MMCIF2Dict(CRAMBIN)
        cif["_struct_conn.pdbx_ptnr1_label_alt_id"][0] = "Z"
        chains, positions = READER["polymer_positions"](cif)
        sites, _ = READER["model_sites"](cif, chains, positions)
        endpoint = READER["disulfides"](cif, chains, positions, sites)[0]["partners"][0]
        self.assertEqual(endpoint["model_1_atom_alt_ids"], ["."])
        self.assertFalse(endpoint["model_1_atom_observed"])

    def test_one_alternate_position_unknown_auth_for_missing_and_no_disulfides(self):
        q = READER["measure"](CALMODULIN)
        rows = q["chains"][0]["positions"]
        self.assertEqual([(r["label_seq_id"], r["named_alt_ids"]) for r in rows if r["named_alt_ids"]],
                         [(118, ["A", "B"])])
        missing = [r for r in rows if not r["observed"]]
        self.assertEqual([r["label_seq_id"] for r in missing], [1, 2, 3, 148])
        self.assertTrue(all(r["atom_site_author"] is None and r["auth_seq_num"] == "?" for r in missing))
        self.assertTrue(all(r["pdb_seq_num"].isdigit() for r in missing))
        self.assertTrue(q["struct_conn_present"])
        self.assertEqual(q["disulfides"], [])
