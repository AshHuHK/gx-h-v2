"""The lineage chain of an evaluation record follows what its output was made from.

A job settled now records lineage reading 2 in its completion. The chain of one of its outputs follows the inputs the
job sealed for that output, whatever their ports are called, and a target preparation is a step like any other. A
completion sealed before records no reading and is read as it always was (upcasters, reading 1): the inputs admitted
under five port names, target preparations left out. A chain crosses both, each job read by its own completion.
Every chain is read from the evidence table the closed run exports.
"""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.jobs.service import JobService
from gx_core.p0 import evidence_audit_closeout as closeout
from tests import test_track25_consensus_families as families
from tests import test_track25_evaluation_roles as roles
from tests.test_phase1_commit1c import _run_real_job_settle


class LineageReadings(unittest.TestCase):
    def setUp(self):
        self.fixture = roles.RoleEvidenceExport()
        self.addCleanup(self.fixture.doCleanups)
        self.study, self.work = self.fixture.study()
        self.conn, self.assets = self.study.conn, ArtifactService(self.study.conn)

    def pin(self, role, ref):
        return {"role": role, "artifact_ref": ref, "sha256": self.assets.describe(ref)["sha256"]}

    def job(self, job, capability, inputs, outputs, *, kind="gx_candidate_cohort", made_from=None):
        """Settle a job of the run on the frozen criteria and `inputs` ((role, artifact) pairs); return its outputs.

        `made_from` maps an output to the roles it was made from, as a method declares them; without it the job
        declares none, so each output was made from all of the job's inputs.
        """
        contract = [{"name": name, "kind": kind, "required": True} for name in outputs]
        settle = JobService._settle

        def declared(service, row, outcome):
            admission = json.loads(self.conn.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?",
                                                     (row["job_id"],)).fetchone()[0])
            admission["output_declarations"] = [dict(item, source_roles=made_from[item["name"]]) for item in contract]
            self.conn.execute("UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=? WHERE job_id=?",
                              (json.dumps(admission), ids.sha256_of_obj(admission), row["job_id"]))
            return settle(service, row, outcome)
        with patch.object(JobService, "_settle", declared) if made_from else patch.object(JobService, "_settle", settle):
            result = _run_real_job_settle(
                self.conn, self.assets, run_id=self.study.run_id, job_id=job, capability_id=capability,
                capability_version="1", admission_inputs=[self.pin("evaluation_criteria", self.fixture.criteria),
                                                          *(self.pin(role, ref) for role, ref in inputs)],
                outputs_contract=contract, staged_files={name: json.dumps(doc).encode() for name, doc in outputs.items()})
        self.assertEqual(result["status"], "SUCCEEDED", dict(result))
        return {Path(path).name: ref for path, ref in self.conn.execute(
            "SELECT rel_path, artifact_ref FROM artifacts WHERE job_id=? AND published=1", (job,))}

    def cohort(self, candidate):
        return self.fixture.cohort([self.fixture.row(candidate, "evaluation-" + candidate)])

    def reseal(self, job, change):
        """Seal the job's completion again with `change` applied to it."""
        completion = json.loads(self.conn.execute("SELECT completion_json FROM p0_execution_manifests WHERE job_id=?",
                                                  (job,)).fetchone()[0])
        change(completion)
        self.conn.execute("UPDATE p0_execution_manifests SET completion_json=?, completion_sha256=? WHERE job_id=?",
                          (ids.canonical_json(completion), ids.sha256_of_obj(completion), job))

    def unrecorded(self, job):
        """Seal the job's completion again without its lineage reading, as completions were sealed before it."""
        self.reseal(job, lambda completion: self.assertEqual(completion.pop("lineage_reading"), 2))

    def chains(self):
        """{(job, candidate): the jobs of the lineage chain of its evaluation record} in the exported table."""
        table = self.fixture.export(self.study, self.work)[0]["evidence_table"]
        return {(record["job_id"], record["candidate"]): [step["job_id"] for step in record["lineage_chain"]]
                for record in table["evaluation_records"]}, table

    def test_a_chain_reads_each_job_by_its_own_completion(self):
        design = self.job("gxj_design", "rfd4-binder-design", [], {"backbones.json": self.cohort("B")})
        # One capability version registers one output contract, so both preparations publish target.json.
        old_prep = self.job("gxj_old_prep", "macrocycle-target-prep", [], {"target.json": self.cohort("T0")})
        reference = self.job("gxj_reference", "colabdesign-af2-design", [], {"reference.json": self.cohort("R")})
        sequences = self.job("gxj_sequences", "mpnn-sequence-design",
                             [("backbone", design["backbones.json"]), ("structure", old_prep["target.json"]),
                              ("reference", reference["reference.json"])], {"sequences.json": self.cohort("S")})
        self.unrecorded("gxj_sequences")
        prep = self.job("gxj_prep", "macrocycle-target-prep", [], {"target.json": self.cohort("T")})
        self.job("gxj_fold", "boltz2-fold", [("designs", sequences["sequences.json"]), ("target", prep["target.json"])],
                 {"folds.json": self.cohort("S")})
        chains, _ = self.chains()
        # The fold job is read with reading 2: both of its inputs, the target preparation among them. The sequence
        # job is read with reading 1: its backbone, not its target preparation nor its input under another name.
        self.assertEqual(sorted(chains["gxj_fold", "S"]), ["gxj_design", "gxj_fold", "gxj_prep", "gxj_sequences"])
        self.assertEqual(len(chains["gxj_fold", "S"]), 4)
        self.assertEqual(chains["gxj_sequences", "S"], ["gxj_design", "gxj_sequences"])

    def test_each_output_is_followed_through_the_inputs_it_was_made_from(self):
        first = self.job("gxj_first", "rfd4-binder-design", [], {"first.json": self.cohort("A")})
        second = self.job("gxj_second", "colabdesign-af2-design", [], {"second.json": self.cohort("B")})
        both = self.job("gxj_both", "mpnn-sequence-design", [("left", first["first.json"]), ("right", second["second.json"])],
                        {"left.json": self.cohort("A"), "right.json": self.cohort("B")},
                        made_from={"left.json": ["left"], "right.json": ["right"]})
        self.job("gxj_fold", "boltz2-fold", [("subject", both["left.json"])], {"fold.json": self.cohort("A")})
        # A job that took both outputs reaches the job that made them through each of them.
        self.job("gxj_pair", "colabfold-af2-fold", [("subject", both["left.json"]), ("control", both["right.json"])],
                 {"pair.json": self.cohort("A")})
        chains, _ = self.chains()
        self.assertEqual(chains["gxj_both", "A"], ["gxj_first", "gxj_both"])
        self.assertEqual(chains["gxj_both", "B"], ["gxj_second", "gxj_both"])
        self.assertEqual(chains["gxj_fold", "A"], ["gxj_first", "gxj_both", "gxj_fold"])
        self.assertEqual(sorted(chains["gxj_pair", "A"]), ["gxj_both", "gxj_first", "gxj_pair", "gxj_second"])
        self.assertEqual(len(chains["gxj_pair", "A"]), 4)

    def test_a_consensus_over_inputs_under_any_port_name_has_its_generator_in_its_lineage(self):
        design = self.job("gxj_design", "colabdesign-af2-design", [], {"designs.json": self.cohort("M")})
        criteria = self.assets.describe(self.fixture.criteria)["sha256"]
        consensus = self.job("gxj_consensus", "fixture-consensus-reader", [("readings", design["designs.json"])],
                             {"consensus.json": families.ec3_report("M", criteria, "MET")}, kind="json_report")
        chains, table = self.chains()
        self.assertEqual(chains["gxj_consensus", "M"], ["gxj_design", "gxj_consensus"])
        adjudication, = [row for row in table["molecule_adjudications"] if row["candidate"] == "M"]
        consensus_family, = [entry for entry in adjudication["orthogonality"]["per_evaluation"]
                             if entry["evaluator_family"] == "gx_consensus"]
        self.assertEqual(consensus_family["generator_families"], ["alphafold2"])
        # The same consensus read from a completion sealed before the reading: its input is under none of the five
        # names, so its chain is itself alone.
        self.unrecorded("gxj_consensus")
        self.assertEqual([step["job_id"] for step in closeout._trace_lineage_chain(
            self.conn, "gxj_consensus", "fixture-consensus-reader@1", output_ref=consensus["consensus.json"])],
            ["gxj_consensus"])

    def test_a_walk_without_the_closeouts_reader_reads_each_job_as_the_closeout_does(self):
        # The consensus binder walks with the default reader. A job whose sealed completion did not succeed is read
        # by both as one that recorded no reading: its input under another name is not followed.
        first = self.job("gxj_first", "rfd4-binder-design", [], {"first.json": self.cohort("A")})
        middle = self.job("gxj_middle", "mpnn-sequence-design", [("designs", first["first.json"])],
                          {"middle.json": self.cohort("A")})
        fold = self.job("gxj_fold", "boltz2-fold", [("subject", middle["middle.json"])], {"fold.json": self.cohort("A")})
        self.reseal("gxj_middle", lambda completion: completion.update(status="FAILED"))
        chains, _ = self.chains()
        self.assertEqual(chains["gxj_fold", "A"], ["gxj_middle", "gxj_fold"])
        self.assertEqual([step["job_id"] for step in closeout._trace_lineage_chain(
            self.conn, "gxj_fold", "boltz2-fold@1", output_ref=fold["fold.json"])], chains["gxj_fold", "A"])


if __name__ == "__main__":
    unittest.main()
