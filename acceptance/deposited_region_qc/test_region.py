"""Recompute archival regional measurements with different readers and labelled missing-data controls."""
import json
import math
from pathlib import Path
import runpy
import tempfile
import unittest

from acceptance.deposited_region_qc import reference

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "examples/plugins/deposited-region-qc"
READER = ROOT / "gx-h/plugins/installed/org.gx.polymer-record-qc/1.0.0/job-scripts/records.py"
MEASURE = runpy.run_path(str(PLUGIN / "region.py"))["measure"]
CALMODULIN = ROOT / "acceptance/science_assets/reuse/materials/1CLL.cif"


class TestRegion(unittest.TestCase):
    def test_frozen_reference_and_all_positive_and_negative_values(self):
        readback = reference.report()
        self.assertEqual(readback, json.loads(reference.FORMAL.with_name("reference.json").read_bytes()))
        self.assertEqual(reference.fixture_manifest(readback), json.loads(reference.FORMAL.read_bytes()))
        for sample in ("positive", "negative"):
            expected = readback[sample]
            out = MEASURE(reference.STRUCTURE, expected["selection"], READER)
            self.assertEqual(out["input_sha256"], readback["mmcif_sha256"])
            self.assertEqual(out["numbering_reader_sha256"], reference.digest(READER))
            for key, v in expected["summary"].items():
                if v is None:
                    self.assertIsNone(out[key], key)
                else:
                    self.assertAlmostEqual(out[key], v, places=8, msg=key)
            for row, val in zip(out["region_positions"], expected["positions"], strict=True):
                self.assertEqual(row["label_seq_id"], val["position"])
                self.assertEqual(row["ca_b_A2"], val["ca_b_A2"])
                for actual, wanted in zip(row["reference_distances"], val["distance_A_by_ref"], strict=True):
                    if wanted is None:
                        self.assertIsNone(actual)
                    else:
                        self.assertAlmostEqual(actual["distance_A"], wanted, places=8)
        self.assertEqual(out["region_positions"][0]["pdb_seq_num"], "1")
        self.assertEqual(out["region_positions"][0]["auth_seq_num"], "?")
        self.assertIsNone(out["region_positions"][0]["atom_site_author"])
        self.assertEqual(out["region_positions"][2]["atom_site_author"]["auth_seq_id"], "4")
        self.assertFalse(out["reference_atoms"][1]["observed_sites"])

    def test_wrong_chain_identity_and_author_crosswalk_are_rejected(self):
        for case in json.loads(reference.FORMAL.read_bytes())["cases"]:
            if case["control"] == "error":
                with self.assertRaises(ValueError) as failure:
                    MEASURE(reference.STRUCTURE, json.loads(case["parameters"]["selection"]), READER)
                self.assertIn(case["expected_error"]["stderr_contains"], str(failure.exception))
        selector = reference.report()["positive"]["selection"]
        selector["region"][0]["auth_seq_id"] = "4"
        with self.assertRaisesRegex(ValueError, "auth_seq_id"):
            MEASURE(reference.STRUCTURE, selector, READER)
        selector["entry"] = "OTHER"
        with self.assertRaisesRegex(ValueError, "deposited entry"):
            MEASURE(reference.STRUCTURE, selector, READER)

    def test_deposited_alternate_and_explicit_noncorrespondence_of_author_and_label(self):
        selector = {"entry": "1CLL", "chain": "A", "region": [{"label_seq_id": 118, "comp_id": "ASP"}],
                    "reference_atoms": [{"label_seq_id": 118, "comp_id": "ASP", "atom_id": "OD1"}]}
        fallback = json.loads(CALMODULIN.with_name("sources.json").read_bytes())["1CLL"]["sha256"]
        self.assertEqual(reference.digest(CALMODULIN), fallback)
        result = MEASURE(CALMODULIN, selector, READER)
        row, = result["region_positions"]
        self.assertEqual(row["named_alt_ids"], ["A", "B"])
        # Independent atom records from the public 1CLL original, with alt-specific XYZ.
        ca = (29.839, 1.168, -1.812)
        d = [math.dist(ca, (31.940, 2.877, -0.421)), math.dist(ca, (30.962, 0.421, 0.650))]
        self.assertEqual(result["region_alt_positions"], 1)
        self.assertEqual(row["ca_b_A2"], 10.40)
        self.assertAlmostEqual(row["nearest_reference_distance_A"], min(d), places=8)
        self.assertEqual(row["reference_distances"][0]["reference_alt_id"], "B")

    def test_absent_b_and_missing_reference_set_preserve_measurement_denominators(self):
        selector = reference.report()["positive"]["selection"]
        source = reference.STRUCTURE.read_text()
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "absent-B-derived.cif"
            marker = "_atom_site.B_iso_or_equiv "
            self.assertEqual(source.count(marker), 1)
            file.write_text(source.replace(marker, "_atom_site.test_hidden_B "))
            record = MEASURE(file, selector, READER)
            self.assertEqual((record["region_b_observed"], record["region_ca_observed"], record["distance_observed"]), (0, 3, 3))
            self.assertIsNone(record["region_ca_b_median_A2"])
            selector.pop("reference_atoms")
            record = MEASURE(reference.STRUCTURE, selector, READER)
            self.assertEqual((record["reference_requested"], record["distance_observed"]), (0, 0))
            self.assertIsNone(record["min_nearest_reference_A"])
            self.assertEqual(record["region_b_observed"], 3)

    def test_nmr_model_one_has_observed_coordinates_and_no_diffraction_b_summary(self):
        structure = reference.MATERIALS / "6BEN.cif"
        selector = {"entry": "6BEN", "chain": "A", "region": [{"label_seq_id": 1, "comp_id": "DAR"}],
                    "reference_atoms": [{"label_seq_id": 8, "comp_id": "GLN", "atom_id": "C"}]}
        record = MEASURE(structure, selector, READER)
        self.assertEqual((record["model"], record["region_ca_observed"], record["distance_observed"]), (1, 1, 1))
        self.assertFalse(record["diffraction_b_summary"])
        self.assertEqual(record["region_b_observed"], 0)
        self.assertIsNone(record["region_ca_b_median_A2"])

    def test_conditional_alternates_and_occupancy_weighted_b(self):
        selector = {"entry": "1CLL", "chain": "A", "region": [{"label_seq_id": 118, "comp_id": "ASP"}],
                    "reference_atoms": [{"label_seq_id": 118, "comp_id": "ASP", "atom_id": "OD1"}]}
        source = CALMODULIN.read_text()
        raw, = [s for s in source.splitlines(keepends=True) if s.startswith("ATOM   892 ")]
        tokens = raw.split()
        self.assertEqual([tokens[i] for i in (3, 4, 8, 13, 14)], ["CA", ".", "118", "1.00", "10.40"])
        a, b = tokens.copy(), tokens.copy()
        a[4], a[13], a[14] = "A", "0.25", "20.0"
        b[1], b[4], b[10], b[13], b[14] = "9999", "B", "36.000", "0.75", "40.0"
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "derived-split-ca.cif"
            file.write_text(source.replace(raw, " ".join(a) + "\n" + " ".join(b) + "\n"))
            row = MEASURE(file, selector, READER)["region_positions"][0]
            self.assertEqual(row["ca_b_A2"], 35.0)
            self.assertEqual(row["reference_distances"][0]["ca_alt_id"], row["reference_distances"][0]["reference_alt_id"])
            first = math.dist((29.839, 1.168, -1.812), (31.940, 2.877, -0.421))
            second = math.dist((36.000, 1.168, -1.812), (30.962, 0.421, 0.650))
            self.assertAlmostEqual(row["nearest_reference_distance_A"], min(first, second), places=8)
