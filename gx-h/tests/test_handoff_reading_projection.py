"""Sourced structural background survives native report and claim submission."""
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v62a.interleavings_fixture import draft
from acceptance.v623 import test_close_metrics as closing_fixture
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.p0 import v6_native, v623_endpoint_use
from tests.test_wave2_brain_autonomy import _open_adhoc_module, _open_wave25_study


class HandoffReadingProjection(unittest.TestCase):
    def test_sourced_background_does_not_create_a_formal_reading(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        spec = folder / "sample.json"
        spec.write_text(json.dumps({
            "schema": "gx.target_spec/2",
            "entities": [{"role": "target", "chain": "A", "sequence": "A" * 119}],
            "numbering": [{"chain": "A", "from_scheme": "label", "to_scheme": "author",
                           "valid_over": [{"start": 1, "end": 119}], "offset": -2}],
        }))
        study = _open_wave25_study(self, input_files=[{"path": str(spec), "role": "material"}])
        source = study.materials[0]
        text = "Chain A has 119 aa; author=label−2 describes the numbering in the source."
        claim = {"level": "open", "statement": text, "scope": "The cited structure only",
                 "criteria": "A matched measurement", "limitations": "An annotation of 119 aa",
                 "rationale": text, "evidence_refs": [source]}
        staged = study.call(study.lead, "gx_stage_claim", claim, "background")
        self.assertEqual(staged["status"], "PROPOSED")
        proof = ArtifactService(study.conn).read_json(staged["claim_ref"])
        self.assertEqual(proof["qualitative_notes"]["statement"], text)
        self.assertEqual(proof["verified_metrics"], [])
        with self.assertRaises(SchemaInvalid):
            study.call(study.lead, "gx_stage_claim",
                       {**claim, "statement": "Measured response was 8.1.", "level": "limited_support"},
                       "unsupported-direction")
        module = _open_adhoc_module(study, "structure-context", inputs=[source])
        worker = study.next_actor(module["scope"])
        study.call(worker, "gx_read_artifact", {"ref": source}, "original")
        study.call(study.lead, v6_native.DECIDE, {"decision": draft(
            watches=[{"event": "goal_changed", "subject_ref": "run"}])}, "wait")
        result = study.report(worker, source, "structure-background", text=text, gaps=["No measurement of the 119 aa sample."],
                              next_steps=["Verify the author=label−2 conversion."])
        bundle = ArtifactService(study.conn).read_json(result["report_ref"])
        self.assertEqual(bundle["qualitative_notes"]["findings"][0]["text"], text)
        self.assertEqual(bundle["findings"][0]["evidence_status"], "UNVERIFIED")
        self.assertEqual(bundle["formal_readings"], [])
        self.assertEqual(study.rows("SELECT job_id FROM jobs"), [])

    def test_module_projects_received_named_rows_like_global_export(self):
        _, (study, assets, _, _, output, worker) = closing_fixture.EndpointClose.measured(self)
        closing_fixture.EndpointClose.read_page(self, study, worker, output, 0, "present-before-writing")
        result = study.report(worker, output, "delivered-rows", findings=[],
                              metric_refs=[{"artifact_ref": output, "metric_id": "coverage"}])
        report = assets.read_json(result["report_ref"])
        formal = report["formal_readings"]
        self.assertTrue(formal)
        metrics = {m["metric_ref"]: m for m in report["verified_metrics"]}
        used = [{"source_ref": row["source_ref"], "metric_ref": row["metric_ref"],
                 "event_id": row["delivery_event_id"], "reading": metrics[row["metric_ref"]]} for row in formal]
        self.assertTrue(all(row["delivery_event_id"] for row in formal))
        self.assertEqual(formal, v623_endpoint_use.build_formal_readings_from_used_endpoints(
            study.conn, study.run_id, used))
