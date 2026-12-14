"""Compare the published coordinate measurement with its annotated, same-source copy."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.p0.v62_sources import EvidenceQuery
from tests import test_host_closure_chain_identity as closure


class EvidenceActivityIdentity(unittest.TestCase):
    def test_review_note_preserves_the_original_measurement_binding(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = closure.HostClosureChainIdentity()
        self.addCleanup(fixture.doCleanups)
        study, output, raw, _ = fixture.settled_measurement(work, "A", "Z")
        lead = study.next_actor("run")
        ref = output["artifact_ref"]
        copy = study.call(lead, "gx_python_transform", {
            "inputs": [ref], "output_filename": "annotated.json",
            "code": ("import json\ndoc=json.load(open(INPUTS[0]['path']))\n"
                     "doc['limitations']=doc.get('limitations','')+' Copied for review.'\n"
                     "json.dump(doc, open(OUTPUT_PATH,'w'), indent=4)"),
        }, "annotate")["artifact_ref"]
        result, report = fixture.close_measurement(study, work, output, lead)
        rows = [r for r in result["evidence_table"]["rows"] if r["metric_id"] == "closure_distance_angstrom"]
        self.assertEqual({r["source_artifact_ref"] for r in rows}, {ref, copy})
        self.assertEqual({(r["status"], r["value"]) for r in rows}, {("UNASSESSED", None)})
        self.assertEqual(len({r["source_sha256"] for r in rows}), 2)
        self.assertEqual(len({r["measurement_key"] for r in rows}), 1)
        self.assertTrue(all("label_asym_id=Z" in r["note"] for r in rows))
        self.assertEqual(report.count("| closure_distance_angstrom | UNASSESSED"), 2)
        self.assertEqual(raw["measured"], 1.3351)
        query = EvidenceQuery.current(study.conn, study.run_id, "LEAD")
        for row in rows:
            assessment = query.assess(row["source_artifact_ref"], "REPORT_FORMAL_METRIC",
                                      measurement={"measurement_key": row["measurement_key"], "status": "MET"})
            self.assertEqual((assessment.status, assessment.provenance_basis["measurement_status"]),
                             ("UNKNOWN", "UNASSESSED"))
            self.assertIn("label_asym_id=Z", assessment.provenance_basis["measurement"]["note"])

    def test_annotating_a_new_binding_cannot_rescore_a_measured_conformer(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = closure.HostClosureChainIdentity()
        self.addCleanup(fixture.doCleanups)
        study, output, _, _ = fixture.settled_measurement(work, "A", "A")
        lead = study.next_actor("run")
        ref = output["artifact_ref"]
        copied = study.call(lead, "gx_python_transform", {
            "inputs": [ref], "output_filename": "other-binding.json",
            "code": ("import json\nd=json.load(open(INPUTS[0]['path']))\n"
                     "d['candidates'][0]['structure']['sha256']='ab'*32\n"
                     "json.dump(d, open(OUTPUT_PATH,'w'), indent=4)"),
        }, "edit-binding")["artifact_ref"]
        result, md = fixture.close_measurement(study, work, output, lead)
        by_ref = {r["source_artifact_ref"]: r for r in result["evidence_table"]["rows"]
                  if r["metric_id"] == "closure_distance_angstrom"}
        self.assertEqual(by_ref[ref]["status"], "OBSERVED_NO_THRESHOLD")
        self.assertEqual((by_ref[copied]["status"], by_ref[copied]["value"]), ("UNASSESSED", None))
        self.assertEqual(by_ref[copied]["measurement_key"], by_ref[ref]["measurement_key"])
        self.assertIn("republished_binding_differs_from_original_evaluation", md)

    def test_corrected_binding_runs_a_new_evaluation_and_retains_the_first(self):
        from hashlib import sha256
        from unittest.mock import patch
        from acceptance.v62a.interleavings_fixture import branch, draft
        from gx_core.capabilities import manifest as methods
        from gx_core.p0 import manifest, upgrade_flags, v6_native
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        structure = closure.FIXTURES / "6ben/6BEN.cif"
        inputs = [{"role": "structure", "path": str(structure)}]
        for label in ("Z", "A"):
            p = work / (label + ".json")
            p.write_text(json.dumps({"schema": "gx.target_spec/1", "target_id": "chain-control",
                    "entities": [{"role": "target", "chain": "A", "label_asym_id": label}],
                    "structure": {"format": "mmcif", "artifact_ref": structure.name, "sha256": sha256(structure.read_bytes()).hexdigest()},
                    "design_constraints": {"chemistry": "head_to_tail_amide"}}))
            inputs.append({"role": "target_spec", "path": str(p)})
        from tests.frozen_method_fixture import frozen_options
        capability = closure.HostClosureChainIdentity.capability
        study = _open_wave25_study(self, extra_spec={"research_effort": "quick",
            "capability_options": frozen_options(capability),
            "feature_flags": {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True}}, input_files=inputs)
        original_resolver = methods.resolve_path
        def resolve(template, **kwargs):
            if template == "{harness}/var/science-data/cyclic-closure-controls":
                return closure.FIXTURES / "cyclic_closure_controls"
            return original_resolver(template, **kwargs)
        structure, wrong, corrected = study.materials
        outputs = []
        with patch.object(methods, "resolve_path", side_effect=resolve):
            for name, target in (("first", wrong), ("corrected", corrected)):
                node = dict(op="add_node", branch="local:" + name, node="local:measure-" + name,
                            capability=capability, inputs=[structure, target], parameters={}, depends_on=[],
                            question="Measure the declared closing bond.")
                request = draft(dict(branch(name), budget_limits={"job_submissions": 1, "cpu_seconds": 300}),
                                node, watches=[{"event": "job_settled", "subject_ref": node["node"]}])
                decision = study.call(study.lead, v6_native.DECIDE, {"decision": request}, name)
                job = study.settle(decision["aliases"][node["node"]])
                self.assertEqual(job["status"], "SUCCEEDED")
                output, = manifest.read_manifest(study.conn, job["job_id"])["completion"]["outputs"]
                outputs.append(output)
                study.next_actor("run")
        fixture = closure.HostClosureChainIdentity()
        self.addCleanup(fixture.doCleanups)
        result, _ = fixture.close_measurement(study, work, outputs[-1], study.lead)
        rows = [r for r in result["evidence_table"]["rows"] if r["metric_id"] == "closure_distance_angstrom"]
        self.assertEqual({(r["value"], r["status"]) for r in rows},
                         {(None, "UNASSESSED"), (1.3351, "OBSERVED_NO_THRESHOLD")})
        self.assertEqual({r["source_artifact_ref"] for r in rows}, {o["artifact_ref"] for o in outputs})
        self.assertEqual(len({r["measurement_activity_id"] for r in rows}), 2)
        self.assertEqual(len({r["measurement_key"] for r in rows}), 2)
        query = EvidenceQuery.current(study.conn, study.run_id, "LEAD")
        checked = next(r for r in rows if r["value"] is not None)
        approved = query.assess(checked["source_artifact_ref"], "REPORT_FORMAL_METRIC",
                                measurement={"measurement_key": checked["measurement_key"], "status": "UNMET"})
        self.assertEqual((approved.status, approved.provenance_basis["measurement"]["value"]),
                         ("ELIGIBLE", 1.3351))
        self.assertEqual(approved.provenance_basis["measurement_status"], "OBSERVED_NO_THRESHOLD")
        wrong = next(r for r in rows if r["value"] is None)
        self.assertEqual(query.assess(wrong["source_artifact_ref"], "REPORT_FORMAL_METRIC", measurement={
            "measurement_key": checked["measurement_key"]}).reason_code, "MEASUREMENT_UNBOUND")

    def test_successor_output_and_second_material_handoff_retain_measurement(self):
        from copy import copy
        import os
        from unittest.mock import patch
        from gx_core.p0 import conversation, conversation_delivery, research_report, v62_outputs
        from gx_core.p0.roots import Roots

        self.enterContext(patch.dict(os.environ, GX_ENABLE_EVIDENCE_TABLE_AND_ASYNC_AUDIT="1"))
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = closure.HostClosureChainIdentity()
        self.addCleanup(fixture.doCleanups)
        study, output, _, _ = fixture.settled_measurement(work, "A", "Z")
        result, _ = fixture.close_measurement(study, work, output, study.next_actor("run"))
        original, = [r for r in result["evidence_table"]["rows"] if r["metric_id"] == "closure_distance_angstrom"]
        ref = original["source_artifact_ref"]
        job, = study.conn.execute("SELECT job_id FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()
        record, = v62_outputs.published_outputs(study.conn, study.run_id, job)
        pin = {"artifact_ref": ref, "sha256": record["sha256"], "output_name": record["output_name"],
               "job_id": job, "role": "measured_cohort"}
        for generation in range(2):
            # The named output first becomes a public child input; it then qualifies
            # for parent_material_refs at the next handoff. Neither child evaluates again.
            options = {"parent_material_refs": [ref]} if generation else {"parent_outputs": [pin]}
            mid = "follow-archived-measurement-" + str(generation)
            objective = "Interpret the earlier measured closing bond."
            conversation.send(study.conn, study.run_id, objective, mid, successor=options)
            opts, = study.conn.execute("SELECT successor_json FROM p0_conversation_messages WHERE message_id=?",
                                      (mid,)).fetchone()
            child = copy(study)
            child.run_id = conversation_delivery.start_successor(study.conn, study.state, study.run_id, mid, objective,
                                           json.loads(opts), native_owner=True)["run_id"]
            child.roots = Roots(child.conn, run_id=child.run_id, cwd=child.state, token_budget=10)
            child.roots.client = study.roots.client
            child.actors = {}
            lead = child.next_actor("run")
            inputs, = child.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (child.run_id,)).fetchone()
            ref = json.loads(inputs)["files"][0]["artifact_ref"]
            child.call(lead, "gx_read_artifact", {"ref": ref}, "read-copy")
            child.call(lead, "gx_close_run", {"conclusion": "The prior result remains unassessed.",
                       "evidence_refs": [ref], "unresolved": [], "stop_reason": "SCIENTIFIC_COMPLETION"}, "close")
            child.advance()
            self.assertEqual(child.rows("SELECT job_id FROM jobs WHERE run_id=?", child.run_id), [])
            export = research_report.export(child.conn, child.run_id, work / mid, {})
            result = json.loads(Path(export["result"]).read_bytes())
            row, = [r for r in result["evidence_table"]["rows"] if r["metric_id"] == "closure_distance_angstrom"]
            self.assertEqual((row["source_artifact_ref"], row["measurement_key"], row["status"], row["value"]),
                             (ref, original["measurement_key"], "UNASSESSED", None))
            self.assertEqual((row["source_sha256"], row["original_measurement_ref"]),
                             (original["source_sha256"], original["source_artifact_ref"]))
            self.assertIn("label_asym_id=Z", row["note"])
            self.assertIn("| closure_distance_angstrom | UNASSESSED", Path(export["report"]).read_text())
            query = EvidenceQuery.current(child.conn, child.run_id, "LEAD")
            self.assertEqual(query.assess(ref, "REPORT_FORMAL_METRIC", measurement={
                "measurement_key": original["measurement_key"]}).provenance_basis["measurement_status"], "UNASSESSED")
            study = child
