"""Compare the measured instance at CPU settlement, handoff, consumption and closeout."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import gemmi

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate as gate, manifest, research_report, v6_goal, v62_outputs
from gx_core.web import research
from gx_struct_math import parse_mmcif_text
from gx_struct_math.conformer import coordinate_facts
from tests import test_faithful_structure_readings as deposited
from tests import test_handoff_and_inflight_claims as pipeline
from tests import test_resolved_project_closure as project


def add_chain_q(text):
    doc = gemmi.cif.read_string(text)
    block = doc.sole_block()
    atoms = block.get_mmcif_category("_atom_site.", raw=True)
    for values in atoms.values():
        values.append(values[0])
    atoms["label_asym_id"][-1] = atoms["auth_asym_id"][-1] = "Q"
    atoms["id"][-1] = str(len(atoms["id"]))
    atoms["Cartn_x"][-1] = "50"
    block.set_mmcif_category("_atom_site.", atoms, raw=True)
    return doc.as_string()


def with_duplicate(xs):
    def atoms(a):
        index = deposited.idx(a, 1, "N")
        for col in a.values():
            col.append(col[index])
        a["id"][-1] = "500"
        a["Cartn_x"][index], a["Cartn_x"][-1] = map(str, xs)
    return deposited.fixture(atoms=atoms)


class CoordinateHandoffInstances(unittest.TestCase):
    def test_ordinary_forward_inherits_only_bound_selection(self):
        original, control = pipeline._build_two_candidate_cif()
        case = pipeline.HandoffAndInflightClaims()
        self.addCleanup(case.doCleanups)
        # A registered document archive forwards coordinate bytes without evaluating them.
        with patch.object(pipeline, "HANDOFF_CAP", "document-archive@1"), \
             patch.object(pipeline, "_build_two_candidate_cif", return_value=(add_chain_q(original), control)):
            tmp, db, rid, src, _, _, gen, reviewer, _ = case._run_pipeline(hops=2)
        review = manifest.read_manifest(db, reviewer["job_id"])["admission"]
        forwarded, = [pin for pin in review["inputs"] if pin["role"] == "structure"]
        root = manifest.read_manifest(db, gen["job_id"])["completion"]
        direct, = [item for item in root["outputs"] if item["output_name"] == "selected.cif"]
        assets = ArtifactService(db)
        forwarded_job = assets.describe(forwarded["artifact_ref"])["job_id"]
        self.assertFalse(manifest.read_manifest(db, forwarded_job)["completion"].get("sci_verification_receipt"))
        self.assertEqual(set(v62_outputs._settled_coordinate_selection(assets, root, direct)["chains"]), {"A", "P"})
        self.assertNotEqual(direct["artifact_ref"], forwarded["artifact_ref"])
        consume = gate.check_artifact_consumable(db, rid, forwarded["artifact_ref"],
            consumer_capability="fixture@1", consumption_path="direct_artifact_ref", explicit_purpose=gate.PURPOSE_BACKBONE)
        self.assertTrue(consume["checked"] and consume["eligible"], consume)
        result = case._close_and_export(tmp, db, rid, src)
        row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "independent_check"]
        self.assertEqual((row["status"], row["affects_promotion"], result["promotable_candidates"]),
                         ("UNMET", True, ["AS"]))
        subject, = row["bound_evaluations"]
        self.assertEqual((subject["conformer_structure_sha256"], subject["cohort_pointer"]),
                         (direct["sha256"], "/candidates/0"))
        self.assertEqual(subject["cohort_ref"], next(o["artifact_ref"] for o in root["outputs"]
                                                     if o["output_name"] == "cohort.json"))
        cursor = result["report_view"]["as_of_seq"]
        run = db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
        goal = db.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
        packet = json.loads(db.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? "
            "ORDER BY event_cursor DESC LIMIT 1", (rid,)).fetchone()[0])
        lead = v6_goal._brief(db, run, goal, packet["head"], [], cursor, None)
        pi = research.basis(tmp, run["project_ref"], rid, {"before_event": [str(cursor)]})
        for rows in ([r for job in lead["scientific_settlements"] for r in job.get("required_claim_assessments", [])],
                     pi["evidence_table"]["rows"]):
            same, = [r for r in rows if r.get("claim_binding_id") == row["claim_binding_id"]]
            self.assertEqual((same["status"], same["affects_promotion"], same["bound_evaluations"]),
                             ("UNMET", True, [subject]))
        paths = research_report.export(db, rid, tmp, {}, as_of_seq=cursor)
        self.assertIn(row["claim_binding_id"], Path(paths["report"]).read_text())

    def test_measured_model_and_connection_identity(self):
        original, control = pipeline._build_two_candidate_cif()
        doc = gemmi.cif.read_string(add_chain_q(original))
        block = doc.sole_block()
        atoms = block.get_mmcif_category("_atom_site.", raw=True)
        def model(number):
            atoms["pdbx_PDB_model_num"] = [str(number)] * len(atoms["id"])
            block.set_mmcif_category("_atom_site.", atoms, raw=True)
            return doc.as_string()
        two, one = model(2), model(1)
        bonds = block.get_mmcif_category("_struct_conn.", raw=True)
        bonds["conn_type_id"] = ["disulf"]
        block.set_mmcif_category("_struct_conn.", bonds, raw=True)
        disulf = doc.as_string()

        self.assertEqual(coordinate_facts(two.encode()), coordinate_facts(one.encode()))
        self.assertNotEqual(coordinate_facts(one.encode()), coordinate_facts(disulf.encode()))
        start = pipeline.series.start_series_goal
        for forwarded, same in [(one, True), (disulf, False)]:
            with self.subTest(same=same):
                case = pipeline.HandoffAndInflightClaims()
                self.addCleanup(case.doCleanups)
                def install(*args, **kwargs):
                    with (pipeline.series.FIXTURE / "handoff.py").open("a") as worker:
                        worker.write(f"(Path(sys.argv[-1])/'remeasured.cif').write_text({forwarded!r})\n")
                    return start(*args, **kwargs)
                with patch.object(pipeline, "HANDOFF_CAP", "document-archive@1"), \
                     patch.object(pipeline.series, "start_series_goal", install), \
                     patch.object(pipeline, "_build_two_candidate_cif", return_value=(two, control)):
                    tmp, db, rid, _, refs, _ = case._setup_workspace()
                    gen, branch = case._dispatch(tmp, db, rid, pipeline.GENERATOR, refs, local_name="gen")
                    sent, _ = case._dispatch(tmp, db, rid, pipeline.HANDOFF_CAP, [*refs, gen["node_id"]],
                        local_name="copy", branch_id=branch, parent=gen["node_id"], output_port="selected.cif")
                self.assertEqual((gen["status"], sent["status"]), ("SUCCEEDED", "SUCCEEDED"))
                output, = manifest.read_manifest(db, sent["job_id"])["completion"]["outputs"]
                found, subjects = v62_outputs._trace_coordinate_subjects(db, ArtifactService(db),
                    output["artifact_ref"], "head_to_tail_amide")
                self.assertEqual(len(subjects), 1)
                self.assertEqual(subjects[0].get("conformer_relation") != "new_conformer", same)
                try:
                    receipt = gate.check_artifact_consumable(db, rid, output["artifact_ref"],
                        consumer_capability="fixture@1", consumption_path="direct_artifact_ref",
                        explicit_purpose=gate.PURPOSE_BACKBONE)
                    allowed = receipt["checked"] and receipt["eligible"]
                except gate.ConsumptionEligibilityBlocked as exc:
                    self.assertEqual(exc.details["eligibility_status"], "INELIGIBLE_UNASSESSED")
                    allowed = False
                self.assertEqual(allowed, same)

    def test_repeated_endpoint_permutations_keep_exact_and_interval_answers_distinct(self):
        for xs, state in [((1.30, 1.35), "MET"), ((1.50, 1.60), "UNMET"), ((1.33, 1.55), "UNASSESSED")]:
            for order in (xs, xs[::-1]):
                with self.subTest(order=order):
                    text = with_duplicate(order)
                    residue = parse_mmcif_text(text).chain("P").residues[0]
                    with patch.object(project, "pair_coordinates", return_value=text):
                        observed = project.experiment()
                    self.assertEqual((observed["physical"]["project_bond_status"], observed["brief"]["status"],
                                      observed["row"]["status"], observed["consume"]["eligible"],
                                      bool(observed["promotable"])), (state, state, state, state=="MET", state=="MET"))
                    self.assertIsNone(observed["physical"]["bond_length_angstrom"])
                    self.assertEqual(observed["row"]["bond_length_candidates_angstrom"], sorted(xs))
                    self.assertEqual(residue.applicable_site("N", ""), residue.atoms.get("N"))
                    self.assertIsNone(residue.sites.get(("N", "")))
                    self.assertEqual(sorted(a.x for a in residue.applicable_placements("N", "")), sorted(xs))
                    self.assertIn(state, observed["markdown"])
                    self.assertIn(" / ".join(f"{d:g}" for d in sorted(xs)), observed["row"]["raw_display"])
