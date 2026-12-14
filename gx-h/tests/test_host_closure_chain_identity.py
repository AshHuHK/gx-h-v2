"""Verify chain identity on the originals used by the signed closure worker, through export."""
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.v62a.interleavings_fixture import branch, draft
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import manifest as method_manifest
from gx_core.p0 import manifest, research_report, sci_verification, upgrade_flags, v6_native, v621_metrics
from tests.frozen_method_fixture import frozen_options
from tests.test_declared_consumer_preflight import FIXTURES
from tests.test_wave2_brain_autonomy import _open_wave25_study


class HostClosureChainIdentity(unittest.TestCase):
    capability = "macrocycle-closure-check@4"

    def settled_measurement(self, work, author, label, structure=None):
        structure = structure or FIXTURES / "6ben/6BEN.cif"
        sha = hashlib.sha256(structure.read_bytes()).hexdigest()
        spec = {"schema": "gx.target_spec/1", "target_id": "chain-control",
                "entities": [{"role": "target", "chain": author, "label_asym_id": label}],
                "structure": {"format": "mmcif", "artifact_ref": structure.name, "sha256": sha},
                "design_constraints": {"chemistry": "head_to_tail_amide"}}
        target = work / "target-spec.json"
        target.write_text(json.dumps(spec))
        self.assertTrue(sci_verification.validate_science_io_document(spec)["valid"])
        study = _open_wave25_study(self, extra_spec={
            "research_effort": "quick",
            "capability_options": frozen_options(self.capability),
            "feature_flags": {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True}},
            input_files=[{"role": "structure", "path": str(structure)}, {"role": "target_spec", "path": str(target)}])

        # Mount the deposited self-calibration controls shipped with the CPU test suite.
        resolve = method_manifest.resolve_path
        def resolve_fixture(template, **kw):
            if template == "{harness}/var/science-data/cyclic-closure-controls":
                return FIXTURES / "cyclic_closure_controls"
            return resolve(template, **kw)

        inputs = study.materials
        node = dict(op="add_node", branch="local:check", node="local:measure", capability=self.capability,
                    inputs=inputs, parameters={}, depends_on=[], question="Measure the declared closing bond.")
        proposal = draft(dict(branch("check"), budget_limits={"job_submissions": 1, "cpu_seconds": 300}), node,
                         watches=[{"event": "job_settled", "subject_ref": "local:measure"}])
        with patch.object(method_manifest, "resolve_path", side_effect=resolve_fixture):
            edit = study.call(study.lead, v6_native.DECIDE, {"decision": proposal}, "measure")
            job = study.settle(edit["aliases"]["local:measure"])
        self.assertEqual(job["status"], "SUCCEEDED")
        completion = manifest.read_manifest(study.conn, job["job_id"])["completion"]
        output, = completion["outputs"]
        assets = ArtifactService(study.conn)
        data = assets.read_bytes(output["artifact_ref"], expected_sha256=output["sha256"])
        host = assets.read_json(completion["sci_verification_receipt"]["artifact_ref"])

        return study, output, json.loads(data)["candidates"][0]["closure"], host

    def close_measurement(self, study, work, output, lead):
        from acceptance.v623.test_close_metrics import EndpointClose
        page = EndpointClose.read_page(self, study, lead, output["artifact_ref"], 0, "read-measurement")
        close = study.call(lead, "gx_close_run", {"conclusion": "The sealed structure and the declared chain were checked.",
                                                  "evidence_refs": [output["artifact_ref"]],
                                                  "metric_refs": [f"{output['artifact_ref']}#{r['key']}" for r in page["endpoint_rows"]],
                                                  "unresolved": []}, "close")
        self.assertEqual(close["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, work, {"command": "gx-p0 research"})
        result = json.loads(Path(paths["result"]).read_bytes())
        self.assertEqual(result["goal_status"], "CLOSED")
        return result, Path(paths["report"]).read_text()

    def measure(self, work, author, label, *, structure=None, assessed=None):
        study, output, raw, host = self.settled_measurement(work, author, label, structure)
        result, report = self.close_measurement(study, work, output, study.next_actor("run"))
        used = {r["metric_id"] for r in result["formal_readings"]}
        self.assertIn("controls_passed", used)
        self.assertEqual("closed_candidates" in used, author == label if assessed is None else assessed)
        row, = (r for r in result["evidence_table"]["rows"] if r["metric_id"] == "closure_distance_angstrom")
        self.assertEqual(row["source_artifact_ref"], output["artifact_ref"])
        measures = {m["metric_id"]: m for m in v621_metrics.from_output(study.conn, study.run_id, output["artifact_ref"])}
        self.assertEqual(measures["controls_passed"]["value"], 3)
        rendered, = (line for line in report.splitlines() if "| closure_distance_angstrom |" in line)
        return raw, host, row, rendered, measures["closed_candidates"]

    def test_reformatted_measurement_inherits_original_chain_conflict(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        study, output, raw, host = self.settled_measurement(work, "A", "Z")
        self.assertEqual(raw["measured"], 1.3351)
        lead = study.next_actor("run")
        origin = output["artifact_ref"]
        copied = study.call(lead, "gx_python_transform", {
            "inputs": [origin], "output_filename": "reformatted.json",
            "code": "import json\ndoc = json.load(open(INPUTS[0]['path']))\njson.dump(doc, open(OUTPUT_PATH, 'w'), indent=5)",
        }, "reformat")["artifact_ref"]
        assets = ArtifactService(study.conn)
        self.assertEqual(assets.read_json(origin), assets.read_json(copied))
        hashes = {ref: assets.describe(ref)["sha256"] for ref in (origin, copied)}
        self.assertNotEqual(hashes[origin], hashes[copied])
        result, report = self.close_measurement(study, work, output, lead)
        rows = {r["source_artifact_ref"]: r for r in result["evidence_table"]["rows"]
                if r["metric_id"] == "closure_distance_angstrom"}
        self.assertEqual(set(rows), set(hashes))
        self.assertEqual(rows[copied]["role_assessment"], "REPEATED_PUBLICATION")
        self.assertEqual([(r["value"], r["status"]) for r in rows.values()], [(None, "UNASSESSED")] * 2)
        for ref, row in rows.items():
            self.assertEqual(row["source_sha256"], hashes[ref])
            self.assertEqual(row["note"], host["unassessed_measurements"][hashes[origin]][row["source_pointer"]])
        lines = [line for line in report.splitlines() if "| closure_distance_angstrom |" in line]
        self.assertEqual(len(lines), 2)
        self.assertTrue(all("UNASSESSED" in line and "label_asym_id=Z" in line and "1.3351" not in line
                            for line in lines))
        for ref, sha in hashes.items():
            self.assertTrue(any(f"{ref} (SHA-256 {sha})" in line for line in lines))

    def test_matched_author_and_label_chain_retains_observed_distance(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        raw, host, row, rendered, count = self.measure(work, "A", "A")
        self.assertEqual((raw["source_chain"], raw["measured"], raw["closed"]), ("A", 1.3351, True))
        self.assertEqual((row["value"], row["status"]), (1.3351, "OBSERVED_NO_THRESHOLD"))
        self.assertNotIn("unassessed_measurements", host)
        self.assertIn("1.3351 angstrom", rendered)
        self.assertEqual(count["value"], 1)

    def test_absent_label_retains_raw_closure_but_not_formal_measurement(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        raw, host, row, rendered, count = self.measure(work, "A", "Z")
        self.assertEqual((raw["source_chain"], raw["measured"], raw["closed"]), ("A", 1.3351, True))
        self.assertEqual((row["value"], row["status"]), (None, "UNASSESSED"))
        self.assertIn("label_asym_id=Z", row["note"])
        self.assertIn("unassessed_measurements", host)
        self.assertIn("UNASSESSED", rendered)
        self.assertNotIn("1.3351", rendered)
        self.assertEqual(count["schema"], v621_metrics.MISSING)

    def test_absent_author_id_is_reported_even_when_the_worker_has_no_score(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        raw, _, row, rendered, count = self.measure(work, "Z", "A")
        self.assertIsNone(raw["measured"])
        self.assertEqual((row["value"], row["status"]), (None, "UNASSESSED"))
        self.assertIn("chain=Z", row["note"])
        self.assertIn("UNASSESSED", rendered)
        self.assertEqual(count["schema"], v621_metrics.MISSING)

    def test_solvent_on_same_author_chain_cannot_identify_the_measured_peptide(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        structure = work / "peptide-and-water.cif"
        source = (FIXTURES / "6ben/6BEN.cif").read_text()
        start = source.index("HETATM 1    N N    . DAR")
        water = "HETATM 99001 O O . HOH Z 2 . ? 10.0 20.0 30.0 1.00 0.00 ? 401 HOH A O 1\n"
        structure.write_text(source[:start] + water + source[start:])
        raw, _, row, rendered, count = self.measure(work, "A", "Z", structure=structure, assessed=False)
        self.assertEqual((raw["source_chain"], raw["measured"], raw["closed"]), ("A", 1.3351, True))
        self.assertEqual((row["value"], row["status"]), (None, "UNASSESSED"))
        self.assertIn("UNASSESSED", rendered)
        self.assertEqual(count["schema"], v621_metrics.MISSING)
        raw, _, row, rendered, count = self.measure(work, "A", "A", structure=structure, assessed=True)
        self.assertEqual(raw["endpoints"], [["GLN", 8], ["DAR", 1]])
        self.assertEqual((row["value"], row["status"]), (1.3351, "OBSERVED_NO_THRESHOLD"))
        self.assertIn("1.3351 angstrom", rendered)
        self.assertEqual(count["value"], 1)

    def test_deposited_identifiers_are_scoped_to_the_model_and_namespace(self):
        # Model two has A/A; the measured first model pairs author A with label X instead.
        cif = (b"data_pair\nloop_\n_atom_site.auth_asym_id\n_atom_site.label_asym_id\n"
               b"_atom_site.pdbx_PDB_model_num\nA X 1\nB A 1\nA A 2\n")
        expected = {"X": {"A"}, "A": {"B"}}
        self.assertEqual(sci_verification._deposited_chain_pairs(cif)[0], expected)
        self.assertEqual(sci_verification._deposited_chain_pairs(gzip.compress(cif))[0], expected)
        no_label = b"data_missing\nloop_\n_atom_site.auth_asym_id\nA\n"
        self.assertEqual(sci_verification._deposited_chain_pairs(no_label), ({}, {}, {}))
