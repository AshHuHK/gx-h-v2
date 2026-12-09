"""A review is bound to the model it reads: a stated selection of the evaluated atoms keeps the original evaluation,
another model is a new conformer of the same candidate, and one atom moved across the frozen range changes only its row.

Every case dispatches registered CPU methods, settles them, closes the run and reads the claims back through the
Lead, the PI, the evidence table and the exported report.
"""
import json
import unittest
from unittest.mock import patch

from gx_core.p0 import v6_goal, v62_outputs
from gx_core.web import research
from tests import test_handoff_and_inflight_claims as cpu
from tests import test_property_coordinate_instances as transfers
from tests import test_scientific_handoff_readers as readers

ORIGINAL = cpu._build_two_candidate_cif()[0]
MOVED = transfers.CHANGED["a ligand atom moved"](ORIGINAL)
# Each worker's method file and script, and the structure that a TargetSpec it publishes names.
PUBLISHERS = {"generator": ("series.json", "measure.py", "selected.cif"),
              "forwarder": ("handoff.json", "handoff.py", "remeasured.cif")}


def deposition(*models, representative=None):
    """One file holding these single-model files as models 1, 2, ...; optionally declaring its representative."""
    doc, block, _ = transfers.atom_table(models[0])
    rows = [dict(row, pdbx_PDB_model_num=str(number)) for number, text in enumerate(models, 1)
            for row in transfers.atom_table(text)[2]]
    for serial, row in enumerate(rows, 1):
        row["id"] = str(serial)
    text = transfers.with_atoms(doc, block, rows)
    if representative is not None:
        block.set_pair("_pdbx_nmr_representative.conformer_id", str(representative))
        text = doc.as_string()
    return text


def stating(name, model):
    """Python for a worker: publish the run's TargetSpec again, naming its output `name` and the model of it to read."""
    return ("import hashlib, json\n"
            "spec = json.loads(Path(sys.argv[1]).read_bytes())\n"
            f"data = (Path(sys.argv[-1]) / {name!r}).read_bytes()\n"
            f"spec['structure'] = dict(format='mmcif', artifact_ref={name!r}, model={model!r},"
            " sha256=hashlib.sha256(data).hexdigest())\n"
            f"(Path(sys.argv[-1]) / {name.replace('.cif', '-spec.json')!r}).write_text(json.dumps(spec))\n")


def selection(model):
    """The only selection recovered for a structure from its settlement receipt: this model of the two named chains."""
    return {json.dumps(dict(model_id=model, chains=["A", "P"]), sort_keys=True)}


class ReadModels(unittest.TestCase):
    def review(self, text=None, *, stated=None, original):
        """Generate, forward `text` (by default the selected file unchanged) and review the copy.

        `stated` maps a worker to the model it names in a TargetSpec published beside its structure. Returns the
        readers' view and the selection recovered for each published structure while the claim was bound and read.
        """
        start = cpu.series.start_series_goal

        def install(*args, **kwargs):
            pkg = cpu.series.FIXTURE
            for worker, model in (stated or {}).items():
                rules, script, name = PUBLISHERS[worker]
                method = json.loads((pkg / rules).read_bytes())
                outputs = method["manifest"]["outputs"]
                outputs.append(dict(outputs[0], name=name.replace(".cif", "-spec.json"), kind="file:gx_target_spec",
                                    media_type="application/json"))
                (pkg / rules).write_text(json.dumps(method))
                with (pkg / script).open("a") as worker_script:
                    worker_script.write(stating(name, model))
            return start(*args, **kwargs)

        seen = {}
        recover = v62_outputs._settled_coordinate_selection

        def recorded(assets, completion, output):
            scope = recover(assets, completion, output)
            if output:
                seen.setdefault(output["output_name"], set()).add(json.dumps(scope, sort_keys=True))
            return scope

        study = readers.ScientificHandoffReaders()
        edit = f"p.write_text({text!r})" if text else ""
        try:
            with (patch.object(cpu.series, "start_series_goal", install),
                  patch.object(v62_outputs, "_settled_coordinate_selection", recorded)):
                result = study.verify_original(edit=edit) if original else study.exercise(edit=edit)
        finally:
            study.doCleanups()
        return result, seen


class ModelChanges(ReadModels):
    def test_another_model_of_the_forwarded_file_is_a_new_conformer_of_the_same_candidate(self):
        # The selected file has one model. Its copy adds a model with one ligand atom moved, and that model is read.
        for case, text, stated, read in [
            ("another model declared representative", deposition(ORIGINAL, MOVED, representative=2), None, "2"),
            ("the models swapped", deposition(MOVED, ORIGINAL, representative=1), None, "1"),
            ("another model named by a TargetSpec", deposition(ORIGINAL, MOVED), {"forwarder": 2}, "2"),
        ]:
            with self.subTest(case):
                result, seen = self.review(text, stated=stated, original=False)
                self.assertEqual((seen["selected.cif"], seen["remeasured.cif"]), (selection(None), selection(read)))
                binding = result["binding"]["binding_id"]
                subject, = result["binding"]["subjects"]
                self.assertEqual((subject.get("conformer_relation"), subject["conformer_structure_sha256"]),
                                 ("new_conformer", result["input"]["sha256"]))
                parent = subject["parent_candidate_ref"]
                self.assertEqual((parent["candidate"], parent["cohort_pointer"], parent["conformer_structure_sha256"]),
                                 ("AG", "/candidates/0", result["original_sha"]))
                pi, = [r for r in result["pi"]["evidence_table"]["rows"] if r.get("claim_binding_id") == binding]
                for row in (result["saved"], result["lead"], result["formal"], pi):
                    self.assertEqual(row["claim_binding_id"], binding)
                    self.assertEqual(row["bound_evaluations"], [subject])
                    self.assertEqual((row["status"], row["conformer_relation"], row["affects_promotion"]),
                                     ("UNMET", "new_conformer", False))
                    self.assertEqual((row["candidate"], row["canonical_entity_key"], row["parent_candidate_ref"]),
                                     ("AG", parent["canonical_entity_key"], parent))
                self.assertIn(binding, result["report"])
                self.assertEqual(set(result["promoted"]), {"AG", "AS"})


class StatedSelections(ReadModels):
    def test_omitted_and_stated_selection_of_the_same_model_keep_the_original_evaluation(self):
        # verify_original reads the same refutation on the same cohort row through every reader.
        second = deposition(ORIGINAL, MOVED)
        for case, text, stated, generated, forwarded in [
            ("stated at generation, omitted downstream", None, {"generator": 1}, "1", None),
            ("omitted at generation, stated downstream", None, {"forwarder": 1}, None, "1"),
            ("stated downstream on a copy with a second model", second, {"forwarder": 1}, None, "1"),
            ("declared downstream on a copy with a second model", deposition(ORIGINAL, MOVED, representative=1),
             None, None, "1"),
        ]:
            with self.subTest(case):
                _, seen = self.review(text, stated=stated, original=True)
                self.assertEqual((seen["selected.cif"], seen["remeasured.cif"]),
                                 (selection(generated), selection(forwarded)))


# The atom that closes the binder ring, on the axis of its bond to the last residue's C at the origin. The frozen
# criteria accept that bond between 1.28 and 1.38 Å; no other measured row of the fixture reads atom positions.
CLOSURE_N = "N N ALA P 1 P 1 {} 3 1"


def verdicts(case, tmp, db, rid, src):
    """Close the run; return the verdict on each candidate's rows as the table, the PI and the Lead read them."""
    view = transfers.read_back(case, tmp, db, rid, src, dimension="frozen_closure_geometry")
    run = db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
    goal = db.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
    head = json.loads(db.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? "
                                 "ORDER BY event_cursor DESC LIMIT 1", (rid,)).fetchone()[0])["head"]
    lead = v6_goal._brief(db, run, goal, head, [], view["cursor"], None)["scientific_assessments"]
    pi = research.basis(tmp, run["project_ref"], rid, {"before_event": [str(view["cursor"])]})["evidence_table"]["rows"]
    result = view["result"]

    def rows(found):
        return sorted((r["dimension"], r["candidate"], r["status"]) for r in found if r.get("candidate"))

    return dict(table=rows(result["evidence_table"]["rows"]), pi=rows(pi), lead=rows(lead), measured=view["formal"],
                molecules={m["candidate"]: m["molecule_verdict"] for m in result["molecule_adjudications"]},
                promoted=result["promotable_candidates"], report=view["report"])


class AtomAcrossThreshold(unittest.TestCase):
    def measure(self, member=None, length=None):
        files = list(cpu._build_two_candidate_cif())
        if member:
            index = ("AG", "AS").index(member)
            files[index] = files[index].replace(CLOSURE_N.format(1.33), CLOSURE_N.format(length))
            self.assertNotIn(CLOSURE_N.format(1.33), files[index])
        case = cpu.HandoffAndInflightClaims()
        try:
            with patch.object(cpu, "_build_two_candidate_cif", return_value=tuple(files)):
                tmp, db, rid, src, refs, _ = case._setup_workspace()
            gen, _ = case._dispatch(tmp, db, rid, cpu.GENERATOR, refs, local_name="gen")
            self.assertEqual(gen["status"], "SUCCEEDED", dict(gen))
            return verdicts(case, tmp, db, rid, src)
        finally:
            case.doCleanups()

    def test_one_atom_moved_across_the_frozen_bond_range_changes_only_its_own_row(self):
        before = self.measure()
        self.assertEqual(sorted(before["promoted"]), ["AG", "AS"])
        for member, length, status in [("AG", 1.45, "UNMET"), ("AS", 1.25, "UNMET"), ("AG", 1.30, "MET")]:
            with self.subTest(member=member, length=length):
                after = self.measure(member, length)
                moved = ("frozen_closure_geometry", member)
                for reader in ("table", "pi", "lead"):
                    self.assertEqual(after[reader], sorted((d, c, status if (d, c) == moved else s)
                                                           for d, c, s in before[reader]), reader)
                row, = [r for r in after["measured"] if r["candidate"] == member]
                self.assertEqual((row["value"], row["status"]), (length, status))
                self.assertIn(row["raw_display"], after["report"])
                refuted = {member: "UNMET"} if status == "UNMET" else {}
                self.assertEqual(after["molecules"], dict(before["molecules"], **refuted))
                self.assertEqual(after["promoted"], [c for c in before["promoted"] if c not in refuted])


if __name__ == "__main__":
    unittest.main()
