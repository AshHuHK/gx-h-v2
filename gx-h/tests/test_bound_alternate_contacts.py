"""Check the same selected residue alternate in closure and its measured contacts."""
import hashlib
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import gemmi
from gx_core.artifacts import ArtifactService
from gx_struct_math import check_clashes_and_hotspots, check_specified_closure, parse_mmcif_text
from gx_struct_math.conformer import coordinate_facts
from tests import test_faithful_structure_readings as deposit
from tests import test_unified_assessment_receipts as worker


class BoundAlternateContacts(unittest.TestCase):
    def test_distinct_rotation_and_operator_alias(self):
        for second, verdict in [("7", "PASS"), ("2", "FAIL")]:
            with self.subTest(second=second):
                def links(c):
                    c["ptnr1_symmetry"], c["ptnr2_symmetry"] = ["1"], [second]
                doc = gemmi.cif.read_string(deposit.fixture(links=links, crystal=True))
                block = doc.sole_block()
                block.set_pair("_symmetry.space_group_name_H-M", "'P 1 1 2'")
                block.set_mmcif_category("_space_group_symop.", {"id":["1","2","7"],
                                         "operation_xyz":["x,y,z","-x,-y,z","x,y,z"]})
                hit = deposit.report(doc.as_string())
                self.assertEqual((hit["verdict"], hit["bond_length_angstrom"]), (verdict, 1.33))
                original = coordinate_facts(doc.as_string().encode())
                connections = block.get_mmcif_category("_struct_conn.")
                connections["ptnr2_symmetry"] = ["1"]
                block.set_mmcif_category("_struct_conn.", connections)
                identity = coordinate_facts(doc.as_string().encode())
                self.assertEqual(original == identity, verdict == "PASS")

    def test_deposited_connection_selects_clashing_atom_and_common_sites(self):
        # The A and B conformers share their amide endpoints. Only terminal CA(B)
        # collides with receptor CA. Moving that same receptor atom is the control.
        for selected, near, expected in [("A", True, 0), ("B", True, 1), ("B", False, 0)]:
            with self.subTest(selected=selected, near=near), ExitStack() as cleanup:
                def sites(a):
                    at = deposit.idx(a, 2, "CA")
                    for col in a.values():
                        col.append(col[at])
                    a["id"][-1] = str(len(a["id"]))
                    a["label_alt_id"] = ["."] * len(a["id"])
                    a["label_alt_id"][at], a["label_alt_id"][-1] = "A", "B"
                    a["Cartn_x"][at], a["Cartn_x"][-1] = "50", "100"
                    rec = next(i for i, label in enumerate(a["label_asym_id"])
                               if label == "A" and a["label_atom_id"][i] == "CA")
                    a["Cartn_x"][rec] = "100" if near else "110"
                    a["Cartn_y"][rec], a["Cartn_z"][rec] = a["Cartn_y"][-1], a["Cartn_z"][-1]

                def bond(c):
                    c["pdbx_ptnr1_label_alt_id"], c["pdbx_ptnr2_label_alt_id"] = [selected], [selected]

                cif = deposit.fixture(atoms=sites, links=bond)
                model = parse_mmcif_text(cif)
                closure = check_specified_closure(model, "P", resolved_measurement=True)
                self.assertEqual((closure["verdict"], closure["bond_length_angstrom"]), ("PASS", 1.33))
                clash = check_clashes_and_hotspots(model, ligand_chain_id="P", receptor_chain_id="A", closure=closure)
                self.assertEqual(clash["cross_interface_severe_clash_count"], expected)
                self.check_export(cif, expected, cleanup)

    def check_export(self, cif, expected, cleanup):
        run = worker.UnifiedAssessmentReceipts()
        cleanup.callback(run.doCleanups)
        start = worker.series.start_series_goal

        def with_hotspot(case, db, work, *, readings, extra_files):
            target = dict(readings, hotspot_residues=[{"chain":"A", "scheme":"author", "number":1}])
            path = Path(extra_files[0]["path"])
            previous = path.read_bytes()
            rule = json.loads(previous)
            original_target = rule["target_spec_sha256"]
            rule["target_spec_sha256"] = hashlib.sha256(json.dumps(target).encode()).hexdigest()
            path.write_text(json.dumps(rule))
            script = worker.series.FIXTURE / "measure.py"
            script.write_text(script.read_text().replace(original_target, rule["target_spec_sha256"])
                              .replace(hashlib.sha256(previous).hexdigest(), hashlib.sha256(path.read_bytes()).hexdigest()))
            return start(case, db, work, readings=target, extra_files=extra_files)

        with patch.object(worker, "TWO_CHAINS", cif), patch.object(worker.series, "start_series_goal", with_hotspot):
            _, report, _ = run.study({"frozen_closure_geometry": worker.claimed_range([0.128, 0.138])},
                                     [("GG", "GG", 1.33)], {})
        db, _, job, _ = run.artifacts
        ref, = db.execute("SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?", (job,)).fetchone()
        structure, = ArtifactService(db).read_json(ref)["layer3_coordinate_recomputation"]["structures"]
        audited, = [evaluation["hotspot_audit"] for evaluation in report["evidence_table"]["evaluation_records"]
                    if evaluation.get("hotspot_audit")]
        self.assertEqual(report["goal_status"], "CLOSED")
        self.assertEqual((structure["clashes_and_hotspots"]["cross_interface_severe_clash_count"],
                          audited["cross_interface_severe_clash_count"]), (expected, expected))
