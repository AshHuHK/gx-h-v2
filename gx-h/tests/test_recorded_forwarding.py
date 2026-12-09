"""Settlement seals, beside a coordinate output's source inputs, what its readers used to decide by reading files.

For each bound coordinate parent: whether the output carries the atoms the parent was evaluated on. For an output its
own job did not measure: the selection it inherits. Every record holds what the readers decide from the files for the
same output after the run, with the parent's side taken from its recorded digest, or from its file where it has none.
Writing the record never fails a job, and a file that cannot be read while the job settles is never sealed as an answer.

The readers read the record. The property tests of coordinate transfers hold when no reader parses a coordinate file
(only the structure verifier and the recorder do, while a job settles), and hold alike when the jobs settle without
the record, and without the record and the digest, as the archives' jobs did.
"""
import json
import random
import traceback
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest, sci_verification, upcasters, v62_outputs
from gx_struct_math import conformer
from tests import test_coordinate_handoff_instances as coordinates
from tests import test_forwarded_coordinate_evidence as forwarded
from tests import test_handoff_and_inflight_claims as cpu
from tests import test_property_coordinate_instances as p4
from tests import test_scientific_handoff_readers as readers

SELECTED = {"model_id": None, "chains": ["A", "P"], "inherited_selection": True}


class RecordedForwarding(unittest.TestCase):
    def sealed(self, db):
        """{output name: (its record, what the readers decide from the files)} for every coordinate output with a
        coordinate parent. The readers are asked as for outputs settled before the record, whole files compared."""
        assets, found = ArtifactService(db), {}
        for (job,) in db.execute("SELECT job_id FROM p0_execution_manifests WHERE completion_json IS NOT NULL"):
            completion = manifest.read_manifest(db, job)["completion"]
            for output in completion["outputs"]:
                item = assets.describe(output["artifact_ref"])
                handoff = v62_outputs._coordinate_handoff(db, assets, item)
                parents = [parent for _, parent in handoff[2] if v62_outputs._is_coordinate_item(parent)]
                if not (parents and v62_outputs._is_coordinate_item(item)):
                    self.assertNotIn("forwarding", output, output["output_name"])
                    continue
                with patch.object(upcasters, "unrecorded_forwarding", lambda output, record: record()):
                    selected = v62_outputs._coordinate_scope(db, assets, item, handoff)
                    decided = {"parents": [{"artifact_ref": parent["artifact_ref"], "sha256": parent["sha256"],
                                            "same_instance": v62_outputs._same_coordinate_instance(
                                                assets, item, parent, selected,
                                                v62_outputs._coordinate_scope(db, assets, parent))}
                                           for parent in parents]}
                if not v62_outputs._settled_coordinate_selection(assets, completion, output):
                    decided["selection"] = selected
                found[f"{job}/{output['output_name']}"] = output.get("forwarding"), json.loads(json.dumps(decided))
        return found

    def records(self, db):
        """Check every record against the readers; return {output name: record}, in the order the jobs ran."""
        found = self.sealed(db)
        for name, (recorded, decided) in found.items():
            self.assertEqual(recorded, decided, name)
        ordered = db.execute("SELECT job_id FROM jobs ORDER BY created_at, job_id").fetchall()
        rank = {job: index for index, (job,) in enumerate(ordered)}
        return [(name.partition("/")[2], recorded)
                for name, (recorded, _) in sorted(found.items(), key=lambda kv: rank[kv[0].partition("/")[0]])]

    def transfer(self, edit):
        """The P4 transfer, whose copy is evaluated by its own job; return its records, read before the run closes."""
        seen, close = [], cpu.HandoffAndInflightClaims._close_and_export

        def closing(case, tmp, db, rid, src):
            seen.extend(self.records(db))
            return close(case, tmp, db, rid, src)
        study = readers.ScientificHandoffReaders()
        try:
            with patch.object(cpu.HandoffAndInflightClaims, "_close_and_export", closing):
                study.exercise(edit=edit)
        finally:
            study.doCleanups()
        return seen

    def parents(self, records):
        return [(name, [parent["same_instance"] for parent in record["parents"]], record.get("selection"))
                for name, record in records]

    def test_an_evaluated_copy_records_whether_it_carries_the_evaluated_atoms(self):
        rewritten = p4.rewritten(["a bystander chain", "a comment"], random.Random(1))
        for label, edit, same in (("verbatim", "", True), ("rewritten", rewritten, True),
                                  ("edited", p4.rewritten([], random.Random(1), "a ligand atom moved"), False)):
            with self.subTest(label):
                # Its own job measured the copy, so the record holds no selection.
                self.assertEqual(self.parents(self.transfer(edit)), [("remeasured.cif", [same], None)])

    def test_a_parent_settled_without_a_digest_is_compared_by_its_file(self):
        def unrecorded(facts):
            raise ValueError("settled before the digest was recorded")
        with patch.object(sci_verification, "conformer", SimpleNamespace(
                coordinate_facts=conformer.coordinate_facts, conformer_digest=unrecorded)):
            records = self.transfer(p4.rewritten(["a bystander chain"], random.Random(2)))
        self.assertEqual(self.parents(records), [("remeasured.cif", [True], None)])

    def test_an_unmeasured_forward_records_the_selection_it_inherits_on_each_hop(self):
        original, control = cpu._build_two_candidate_cif()
        case = cpu.HandoffAndInflightClaims()
        self.addCleanup(case.doCleanups)
        with patch.object(cpu, "HANDOFF_CAP", "document-archive@1"), \
             patch.object(cpu, "_build_two_candidate_cif", return_value=(coordinates.add_chain_q(original), control)):
            db = case._run_pipeline(hops=2)[1]
        # The measured chains are A and P; the bystander chain Q is carried along unmeasured.
        self.assertEqual(self.parents(self.records(db)), [("remeasured.cif", [True], SELECTED)] * 2)

    def test_a_forward_with_two_coordinate_inputs_records_each_and_inherits_from_the_one_it_carries(self):
        test = forwarded.ForwardedCoordinateEvidence("test_two_coordinate_inputs_resolve_one_selected_structure_across_readers")
        self.addCleanup(test.doCleanups)
        db = test.pipeline(two=True)[2]
        (name, record), = self.records(db)
        same = {parent["artifact_ref"]: parent["same_instance"] for parent in record["parents"]}
        self.assertEqual((name, sorted(same.values()), record["selection"]), ("remeasured.cif", [False, True], SELECTED))

    def test_an_unmeasured_forward_is_read_with_the_selection_it_recorded(self):
        test = forwarded.ForwardedCoordinateEvidence("test_two_coordinate_inputs_resolve_one_selected_structure_across_readers")
        self.addCleanup(test.doCleanups)
        db = test.pipeline(two=True)[2]
        assets = ArtifactService(db)
        forward, = [output for (job,) in db.execute("SELECT job_id FROM p0_execution_manifests WHERE completion_json IS NOT NULL")
                    for output in manifest.read_manifest(db, job)["completion"]["outputs"] if "forwarding" in output]
        # Deciding it again would compare the two coordinate inputs as whole files.
        with patch.object(conformer, "coordinate_facts", side_effect=AssertionError("a coordinate file was parsed")):
            selected = v62_outputs._coordinate_scope(db, assets, assets.describe(forward["artifact_ref"]))
        self.assertEqual(selected, dict(SELECTED, chains=("A", "P")))

    def test_a_forward_beside_a_prepared_receptor_records_the_complex_it_carries(self):
        for comment in (False, True):
            with self.subTest(comment=comment):
                test = p4.AccompanyingInputs("test_its_own_prepared_receptor_beside_the_forwarded_complex_changes_nothing")
                self.addCleanup(test.doCleanups)
                run = test.forward("receptor.cif", comment=comment)
                (name, record), = self.records(run["db"])
                same = {parent["artifact_ref"]: parent["same_instance"] for parent in record["parents"]}
                self.assertEqual(same, {run["outputs"]["selected.cif"]["artifact_ref"]: True,
                                        run["outputs"]["receptor.cif"]["artifact_ref"]: False})
                self.assertEqual(record["selection"]["inherited_selection"], True)

    def test_a_record_that_cannot_be_written_leaves_the_output_to_its_readers_and_the_job_settles(self):
        def unwritable(*args, **kwargs):
            raise RuntimeError("the record could not be written")
        original, control = cpu._build_two_candidate_cif()
        case = cpu.HandoffAndInflightClaims()
        self.addCleanup(case.doCleanups)
        # The readers decide an output without a record by the same function, so only settlement's entry fails.
        with patch.object(cpu, "HANDOFF_CAP", "document-archive@1"), \
             patch.object(v62_outputs, "settled_forwarding", unwritable):
            db = case._run_pipeline()[1]     # it checks that every job succeeded
        (name, (recorded, decided)), = self.sealed(db).items()
        self.assertEqual((name.partition("/")[2], recorded), ("remeasured.cif", None))
        self.assertEqual([parent["same_instance"] for parent in decided["parents"]], [True])

    def test_a_file_unreadable_while_the_job_settles_leaves_the_output_to_its_readers(self):
        settle = v62_outputs.settled_forwarding

        def unreadable(*args):
            with patch.object(ArtifactService, "read_bytes", side_effect=OSError("storage unavailable")):
                return settle(*args)
        case = cpu.HandoffAndInflightClaims()
        self.addCleanup(case.doCleanups)
        with patch.object(cpu, "HANDOFF_CAP", "document-archive@1"), \
             patch.object(v62_outputs, "settled_forwarding", unreadable):
            db = case._run_pipeline()[1]     # it checks that every job succeeded
        # Not knowing, settlement sealed nothing; read once the files can be read, the copy carries its parent's atoms.
        (name, (recorded, decided)), = self.sealed(db).items()
        self.assertEqual((name.partition("/")[2], recorded), ("remeasured.cif", None))
        self.assertEqual([parent["same_instance"] for parent in decided["parents"]], [True])

    def test_parents_unreadable_while_the_job_settles_leave_the_output_to_its_readers(self):
        settle, read = v62_outputs.settled_forwarding, ArtifactService.read_bytes

        def parents_unreadable(conn, assets, admission, completion, output):
            def flaky(service, ref, *args, **kwargs):
                if ref != output["artifact_ref"] and v62_outputs._is_coordinate_item(service.describe(ref)):
                    raise OSError("storage unavailable")
                return read(service, ref, *args, **kwargs)
            with patch.object(ArtifactService, "read_bytes", flaky):
                return settle(conn, assets, admission, completion, output)
        test = forwarded.ForwardedCoordinateEvidence("test_two_coordinate_inputs_resolve_one_selected_structure_across_readers")
        self.addCleanup(test.doCleanups)
        with patch.object(v62_outputs, "settled_forwarding", parents_unreadable):
            db = test.pipeline(two=True)[2]
        # The output and every receipt could be read, its two coordinate parents could not. Settlement sealed nothing,
        # not even the answers it could still reach; read afterwards, the forward has what its control records.
        (name, (recorded, decided)), = self.sealed(db).items()
        self.assertEqual((name.partition("/")[2], recorded), ("remeasured.cif", None))
        self.assertEqual((sorted(parent["same_instance"] for parent in decided["parents"]), decided["selection"]),
                         ([False, True], SELECTED))

    def test_a_parents_receipt_unreadable_once_while_the_job_settles_is_not_sealed_as_another_selection(self):
        settle, read = v62_outputs.settled_forwarding, ArtifactService.read_bytes

        def receipt_unreadable_once(conn, assets, admission, completion, output):
            own, failed = (completion.get("sci_verification_receipt") or {}).get("artifact_ref"), []

            def flaky(service, ref, *args, **kwargs):
                # The first read of a parent's receipt fails, as the forward's inherited selection is decided; every
                # coordinate file, the forward's own receipt and every later read succeed.
                if not failed and ref != own and not v62_outputs._is_coordinate_item(service.describe(ref)):
                    failed.append(ref)
                    raise OSError("storage unavailable")
                return read(service, ref, *args, **kwargs)
            with patch.object(ArtifactService, "read_bytes", flaky):
                return settle(conn, assets, admission, completion, output)
        test = forwarded.ForwardedCoordinateEvidence("test_two_coordinate_inputs_resolve_one_selected_structure_across_readers")
        self.addCleanup(test.doCleanups)
        with patch.object(v62_outputs, "settled_forwarding", receipt_unreadable_once):
            db = test.pipeline(two=True)[2]
        # Skipping that parent, the steps the recorder shares with the readers reach a selection that looks known. It
        # is not sealed; read afterwards, the forward has what its control records.
        (name, (recorded, decided)), = self.sealed(db).items()
        self.assertEqual((name.partition("/")[2], recorded), ("remeasured.cif", None))
        self.assertEqual((sorted(parent["same_instance"] for parent in decided["parents"]), decided["selection"]),
                         ([False, True], SELECTED))


class ParsedOnlyWhileSettling:
    """No coordinate file is parsed but by the structure verifier and the recorder, while a job settles."""

    def setUp(self):
        super().setUp()
        settling, parsed, facts = [], [], conformer.coordinate_facts

        def guarded(*args, **kwargs):
            if not settling:
                parsed.append("".join(traceback.format_stack(limit=8)[:-1]))
            return facts(*args, **kwargs)

        def settles(real):
            def run(*args, **kwargs):
                settling.append(real)
                try:
                    return real(*args, **kwargs)
                finally:
                    settling.pop()
            return run
        for owner, name, value in ((conformer, "coordinate_facts", guarded),
                                   (v62_outputs, "settled_forwarding", settles(v62_outputs.settled_forwarding)),
                                   (sci_verification, "verify_staged_job_outputs",
                                    settles(sci_verification.verify_staged_job_outputs))):
            patcher = patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(lambda: self.assertEqual(parsed, [], "a reader parsed a coordinate file"))


class SettledWithoutTheRecord:
    """Every job settles without the record, as one whose record could not be written: every reader decides from the
    files, a parent's side from the digest its job recorded."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(v62_outputs, "settled_forwarding", lambda *args, **kwargs: None)
        patcher.start()
        self.addCleanup(patcher.stop)


class SettledBeforeTheDigest(SettledWithoutTheRecord):
    """Every job settles as the archives' jobs did, before the record and the digest: every reader decides from the
    files alone. (TransferredFiles asserts the digests its jobs record, so it is not run this way.)"""

    def setUp(self):
        super().setUp()

        def unrecorded(facts):
            raise ValueError("settled before the digest was recorded")
        patcher = patch.object(sci_verification, "conformer", SimpleNamespace(
            coordinate_facts=conformer.coordinate_facts, conformer_digest=unrecorded))
        patcher.start()
        self.addCleanup(patcher.stop)


class TransferredFilesParsedOnlyWhileSettling(ParsedOnlyWhileSettling, p4.TransferredFiles):
    pass


class AccompanyingInputsParsedOnlyWhileSettling(ParsedOnlyWhileSettling, p4.AccompanyingInputs):
    pass


class InheritedRefutationsParsedOnlyWhileSettling(ParsedOnlyWhileSettling, p4.InheritedRefutations):
    pass


class TransferredFilesSettledWithoutTheRecord(SettledWithoutTheRecord, p4.TransferredFiles):
    pass


class AccompanyingInputsSettledWithoutTheRecord(SettledWithoutTheRecord, p4.AccompanyingInputs):
    pass


class InheritedRefutationsSettledWithoutTheRecord(SettledWithoutTheRecord, p4.InheritedRefutations):
    pass


class AccompanyingInputsSettledBeforeTheDigest(SettledBeforeTheDigest, p4.AccompanyingInputs):
    pass


class InheritedRefutationsSettledBeforeTheDigest(SettledBeforeTheDigest, p4.InheritedRefutations):
    pass


if __name__ == "__main__":
    unittest.main()
