"""The structure verifier records the digest of the atoms and bonds it evaluated, once, where it measured them.

The digest is taken under the selection the measurement row names, so a reader that compares it compares what was
measured. Rows that evaluated no atoms of their own record none: a member whose structure file is not among the
outputs, a sequence designed on a backbone, a file with no atoms. A store made before the record gains the column,
and its rows read None, which means not recorded.
"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from gx_core.p0 import consumption_gate as gate, manifest, sci_verification
from gx_struct_math import conformer
from tests import test_handoff_and_inflight_claims as cpu
from tests import test_property_cohort_isolation as isolation
from tests.test_phase1_commit1c import _open_temp_db, _publish_file, _run_real_job_settle, _seed_run
from tests.test_track25_consensus_families import cohort

CRITERIA = "c" * 64
MODEL = cpu._build_two_candidate_cif()[0].encode()
NO_ATOMS = b"data_none\n#\n"
STRUCTURE = {"name": "model.cif", "kind": "predicted_structure", "required": True}


class Settled(unittest.TestCase):
    """A run whose jobs settle through the job service, so that the structure verifier writes their rows."""

    def setUp(self):
        self.conn, self.assets = _open_temp_db(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(self.conn.close)
        self.run_id = "gxr_recorded_digests"
        _seed_run(self.conn, self.run_id)

    def settle(self, job, *, outputs, files, inputs=()):
        """Settle the job; return {(member, output): the digests its rows recorded}."""
        settled = _run_real_job_settle(
            self.conn, self.assets, run_id=self.run_id, job_id=job, capability_id=job.removeprefix("gxj_"),
            capability_version="1", admission_inputs=list(inputs), outputs_contract=outputs, staged_files=files)
        self.assertEqual(settled["status"], "SUCCEEDED", dict(settled))
        found = {}
        for member, output, digest in self.conn.execute("SELECT member_id, output_name, conformer_digest "
                                                        "FROM p0_consumption_eligibility_log WHERE job_id=?", (job,)):
            found.setdefault((member, output), set()).add(digest)
        return found

    def measured(self, job, name, data):
        """The sealed receipt's measurement row of one output, and the digest of its atoms under its selection."""
        pin = manifest.read_manifest(self.conn, job)["completion"]["sci_verification_receipt"]
        receipt = json.loads(self.assets.read_bytes(pin["artifact_ref"], expected_sha256=pin["sha256"]))
        row = sci_verification.evaluated_coordinate_row(receipt, hashlib.sha256(data).hexdigest(), name)
        selection = sci_verification.evaluated_selection(row)
        self.assertTrue(selection["chains"], row)
        return row, conformer.conformer_digest(conformer.coordinate_facts(data, **selection))


class SettledDigests(Settled):
    def test_a_measured_structure_records_the_digest_of_its_selection_and_rows_without_atoms_record_none(self):
        doc = cohort("Measured", 1, CRITERIA, "MET")
        measured, = doc["candidates"]
        measured.update(sequence="AG", structure=dict(artifact_ref="model.cif", sha256=hashlib.sha256(MODEL).hexdigest(),
                                                      format="mmcif"))
        missing, = cohort("Missing", 1, CRITERIA, "MET")["candidates"]
        missing.update(sequence="AS", structure=dict(artifact_ref="absent.cif", sha256="1" * 64, format="mmcif"))
        doc["candidates"].append(missing)
        self.assertTrue(sci_verification.validate_science_io_document(doc)["valid"], doc)
        rows = self.settle("gxj_structure-evaluation", files={
            "cohort.json": json.dumps(doc).encode(), "model.cif": MODEL, "empty.cif": NO_ATOMS}, outputs=[
                {"name": "cohort.json", "kind": "gx_candidate_cohort", "required": True},
                STRUCTURE, dict(STRUCTURE, name="empty.cif")])
        row, digest = self.measured("gxj_structure-evaluation", "model.cif", MODEL)
        self.assertEqual(row["conformer_digest"], digest)
        # The member whose file is not among the outputs and the file with no atoms are recorded without one.
        self.assertEqual(rows, {("Measured", "model.cif"): {digest}, ("Missing", "cohort.json"): {None},
                                ("empty", "empty.cif"): {None}})

    def test_a_sequence_designed_on_a_backbone_records_none(self):
        backbone = _publish_file(self.conn, self.assets, run_id=self.run_id, namespace=f"{self.run_id}/in",
                                 rel_path="backbone.cif", src=isolation.BACKBONE, kind="mmcif_structure", origin="INGEST")
        rows = self.settle("gxj_sequence-design", inputs=[
            {"role": "structure", "artifact_ref": backbone["artifact_ref"], "sha256": backbone["sha256"]}],
            outputs=[{"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
            files={"candidate-cohort.json": json.dumps(isolation.cohort(1, backbone["sha256"], {})).encode()})
        self.assertEqual(rows, {(member, "candidate-cohort.json"): {None} for member in isolation.MEMBERS})


class StoreBeforeTheRecord(Settled):
    def test_a_table_made_without_the_column_gains_it_and_its_rows_read_none(self):
        # The table as a store made before this record has it, with one row.
        gate.ensure_tables(self.conn)
        self.conn.execute("ALTER TABLE p0_consumption_eligibility_log DROP COLUMN conformer_digest")
        self.conn.execute(
            "INSERT INTO p0_consumption_eligibility_log(run_id, member_id, structure_sha256, criteria_sha256, "
            "downstream_purpose, job_id, eligibility_status, reason, recorded_at) "
            "VALUES(?, 'old', ?, ?, ?, 'gxj_old', 'ELIGIBLE', 'verified_eligible', '2026-01-01T00:00:00Z')",
            (self.run_id, "2" * 64, CRITERIA, gate.PURPOSE_GENERAL))
        self.conn.commit()
        rows = self.settle("gxj_structure-evaluation", outputs=[STRUCTURE], files={"model.cif": MODEL})
        _, digest = self.measured("gxj_structure-evaluation", "model.cif", MODEL)
        self.assertEqual(rows, {("model", "model.cif"): {digest}})
        self.assertEqual([tuple(row) for row in self.conn.execute(
            "SELECT conformer_digest FROM p0_consumption_eligibility_log WHERE member_id='old'")], [(None,)])
