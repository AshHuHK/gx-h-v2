"""A frozen coordinate measurement, a changed criterion, and a fresh assessment of the same bytes."""
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout as closeout, manifest
from tests import test_unified_assessment_receipts as receipt_fixture
from tests.test_recorded_conformer_digests import MODEL


class CoordinateReceiptReplay(unittest.TestCase):
    def test_closed_cursor_reads_its_receipt_and_explicit_reevaluation_remeasures(self):
        # The original operator called this otherwise complete chain PASS with one missing O.
        model = MODEL.decode().replace("ATOM 10 O O ALA P 1 P 1 2.8 5 1\n", "")
        self.assertNotEqual(model.encode(), MODEL)
        measure = closeout._sm.check_clashes_and_hotspots
        start = receipt_fixture.series.start_series_goal

        def historical_measurement(*args, **kwargs):
            facts = measure(*args, **kwargs)
            return dict(facts, all_atom_assessable=True, all_atom_clash_status="PASS", backbone_clash_status="PASS")

        def bind_hotspot(case, db, work, *, readings, extra_files):
            # Bind this fixture's generated cohort and criteria to the same hotspot-bearing target.
            target = dict(readings, hotspot_residues=[{"chain": "A", "scheme": "author", "number": 1}])
            path = Path(extra_files[0]["path"])
            original = path.read_bytes()
            criteria = json.loads(original)
            old_target = criteria["target_spec_sha256"]
            criteria["target_spec_sha256"] = hashlib.sha256(json.dumps(target).encode()).hexdigest()
            path.write_text(json.dumps(criteria))
            script = receipt_fixture.series.FIXTURE / "measure.py"
            script.write_text(script.read_text().replace(old_target, criteria["target_spec_sha256"]).replace(
                hashlib.sha256(original).hexdigest(), hashlib.sha256(path.read_bytes()).hexdigest()))
            return start(case, db, work, readings=target, extra_files=extra_files)

        study = receipt_fixture.UnifiedAssessmentReceipts()
        self.addCleanup(study.doCleanups)
        with patch.object(receipt_fixture, "TWO_CHAINS", model), patch.object(receipt_fixture.series, "start_series_goal", bind_hotspot), \
                patch.object(closeout._sm, "check_clashes_and_hotspots", historical_measurement):
            _, archived, _ = study.study({"frozen_closure_geometry": receipt_fixture.claimed_range([0.128, 0.138])},
                                         [("AG", "AG", 1.33)], {})
        db, _, job, _ = study.artifacts
        table = archived["evidence_table"]
        cursor = table["through_event"]
        pin = manifest.read_manifest(db, job)["completion"]["sci_verification_receipt"]
        assets = ArtifactService(db)
        receipt = json.loads(assets.read_bytes(pin["artifact_ref"], expected_sha256=pin["sha256"]))
        row, = receipt["layer3_coordinate_recomputation"]["structures"]
        recorded = row["clashes_and_hotspots"]
        self.assertEqual((recorded["all_atom_clash_status"], recorded["backbone_clash_status"],
                          recorded["hotspot_verdict"], recorded["min_hotspot_hits"]), ("PASS", "PASS", "MET", 0))

        self.assertEqual(closeout.build_evidence_table(db, study.run, through_event=cursor), table)
        independent = closeout.build_evidence_table(db, study.run, through_event=cursor, remeasure_coordinates=True)
        audit, = [v["hotspot_audit"] for v in independent["evaluation_records"] if v.get("hotspot_audit")]
        self.assertEqual((audit["all_atom_clash_status"], audit["backbone_clash_status"]), ("UNASSESSED", "UNASSESSED"))
        rechecked = closeout.reevaluate_snapshot(db, study.run, claimed_result=archived, through_event=cursor)
        self.assertEqual(rechecked["current"]["evidence_table_digest"], independent["evidence_table_digest"])
        self.assertNotEqual(rechecked["current"]["evidence_table_digest"], table["evidence_table_digest"])

        other = closeout._audit_job_structure_hotspots(db, assets, study.run, job, candidate_struct_sha=row["sha256"],
                    read_job_receipt=lambda _: receipt, min_hotspot_hits=1, through_event=cursor)
        self.assertEqual((other["min_hotspot_hits"], other["hotspot_verdict"], other["all_atom_clash_status"]),
                         (1, "UNMET", "UNASSESSED"))
