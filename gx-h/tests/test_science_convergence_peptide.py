"""Structure measurements through released CPU methods, named job inputs and scientific settlement."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.native_release import native_state
from gx_core.persistence import store
from gx_core.p0 import consumption_gate, evidence_audit_closeout, manifest, sci_verification, v6_goal, v6_jobs, v62_outputs
from tests.frozen_method_fixture import frozen_options
from tests.test_enzyme_pipeline_v3 import _admit_study, lead
from tests.test_property_deposited_placements import COLUMNS
from tests.test_recorded_conformer_digests import MODEL
from tests.test_v6_decisions import branch
from tests.test_track25_consensus_families import criteria

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "plugins" / "installed"
STAGE = "macrocycle-stage1-filter@8"
CONSENSUS = "eval-macrocycle-orthogonal-consensus@6"
STAGE_WORKER = PLUGINS / "org.gx.macrocycle-stage1-filter/1.6.0/job-scripts/stage1_filter_v8.py"


def write_json(path, doc):
    path.write_text(json.dumps(doc))
    return path


def complex_cif(*, displacement=0, missing_ca=(), extra_receptor=()):
    sequence = ("ALA", "GLY", "SER", "GLY", "LEU", "VAL")
    lines = ["data_complex", "loop_", *("_atom_site." + name for name in COLUMNS)]
    receptor = list(zip(sequence, [(1, 2, 3), (3, 2, 3), (1, 5, 3), (1, 2, 7)]))
    ligand = [(res, (4*i, 5, 10 + (displacement if i else 0))) for i, res in enumerate(sequence)]
    extra = [(res, (4*i, 21, 2)) for i, res in enumerate(extra_receptor)]
    for chain, residues in (("A", receptor), ("B", extra), ("P", ligand)):
        for i, (res, (x, y, z)) in enumerate(residues, 1):
            for atom, dx, dy in (("N", -1, 0), ("CA", 0, 0), ("C", 1, 0), ("O", 1, 1)):
                if chain == "P" and i in missing_ca and atom == "CA":
                    continue
                lines.append(f"ATOM {len(lines)} {atom[0]} {atom} . {res} {chain} {i} {chain} {i} {x+dx} {y+dy} {z}")
    return "\n".join(lines) + "\n"


class PeptideConvergence(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target = {"schema": "gx.target_spec/1", "target_id": "audit-fixture",
                       "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
                       "design_constraints": {"chemistry": "head_to_tail_amide"}}

    def run_graph(self, files, nodes, adopted, *, after=None):
        state, run = _admit_study(self.work, run_key="peptide-geometry", goal="Compare deposited coordinates.",
                                  input_files=[{"role": role, "path": str(path)} for role, path in files.items()],
                                  extra_spec={"capability_collections": ["macrocycle_design"],
                                              "capability_options": frozen_options(STAGE, "macrocycle-closure-check@4")})
        self.enterContext(native_state(state))
        db = self.enterContext(closing(store.open_store(state / "gx.db")))
        frozen = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
        refs = {item["role"]: item["artifact_ref"] for item in frozen["files"]}
        v6_goal.ensure_task(db, run)
        call = lead(db, run, state)
        ops = [{**branch("qc"), "budget_limits": {"job_submissions": len(nodes), "cpu_seconds": 1200}}]
        for name, method, materials, ports in nodes:
            parents = [value for value in materials if value.startswith("local:")] + list((after or {}).get(name, ()))
            ops.append(dict(op="add_node", branch="local:qc", node="local:" + name, capability=method,
                            inputs=[refs.get(role, role) for role in materials], parameters={}, depends_on=parents,
                            question="Which measurements are supported by these coordinates?"))
            if ports:
                ops[-1]["input_ports"] = ports
        decision = dict(ops=ops, rationale="Measure the supplied conformers and preserve their input bindings.",
                        adopt_governing_versions=[{"role": role, "artifact_ref": refs[role], "branch": "local:qc"}
                                                  for role in adopted])
        result = call("gx_decide_revision", {"decision": decision})
        node_ids = {name: result["aliases"]["local:" + name] for name, *_ in nodes}
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            v6_jobs.advance(db, run)
            rows = {r["node_id"]: dict(r) for r in db.execute("SELECT * FROM v6_nodes WHERE run_id=?", (run,))}
            if all(rows[n]["status"] in v6_jobs.NODE_TERMINAL for n in node_ids.values()):
                break
            time.sleep(0.05)
        manifests = {}
        for name, node in node_ids.items():
            self.assertEqual(rows[node]["status"], "SUCCEEDED", rows[node])
            manifests[name] = manifest.read_manifest(db, rows[node]["job_id"])
        return db, run, refs, manifests

    def test_stage1_unknown_chirality_through_named_passing_coordinate_and_next_job(self):
        coordinates = self.work / "coordinates.cif"
        data = MODEL.replace(b"2.2 3 0", b"2.2 3 1.0")
        coordinates.write_bytes(data)
        target = write_json(self.work / "target.json", self.target)
        db, run, _, receipts = self.run_graph({"structure": coordinates, "target_spec": target}, [
            ("initial", STAGE, ["structure", "target_spec"], []),
            ("remeasure", "macrocycle-closure-check@4", ["local:initial", "target_spec"], [{"index": 0, "output": "passing-candidate.cif"}]),
        ], ["target_spec"])
        assets = ArtifactService(db)
        initial = receipts["initial"]["completion"]
        outputs = {item["output_name"]: item for item in initial["outputs"]}
        pin = outputs["passing-candidate.cif"]
        delivered = next(i for i in receipts["remeasure"]["admission"]["inputs"] if i["role"] == "structure")
        self.assertEqual((delivered["artifact_ref"], delivered["sha256"]), (pin["artifact_ref"], sha256(data).hexdigest()))
        self.assertEqual(assets.read_bytes(delivered["artifact_ref"]), data)
        cohort = json.loads(assets.read_bytes(outputs["candidate-cohort.json"]["artifact_ref"]))
        self.assertTrue(sci_verification.validate_science_io_document(cohort)["valid"])
        candidate, = cohort["candidates"]
        self.assertEqual(candidate["verdicts"]["overall_verdict"], "STAGE1_BACKBONE_PASSED")
        self.assertEqual(candidate["verdicts"]["chirality_verdict"], "UNASSESSED")
        self.assertFalse(candidate["verdicts"]["passed_all"])
        self.assertEqual(cohort["denominators"]["promotable"], 0)
        rows = db.execute("SELECT eligibility_status, verified_dimensions_json FROM p0_consumption_eligibility_log "
                          "WHERE artifact_ref=? AND downstream_purpose=?", (pin["artifact_ref"],
                          consumption_gate.PURPOSE_BACKBONE)).fetchall()
        self.assertTrue(rows)
        for status, verified in rows:
            self.assertEqual(status, "ELIGIBLE")
            self.assertNotIn("chirality", json.loads(verified))

    def test_incomplete_backbone_can_supply_its_original_coordinates_for_closure(self):
        structure = self.work / "missing_oxygen.cif"
        structure.write_bytes(b"".join(row for row in MODEL.splitlines(keepends=True) if b"O O GLY P" not in row))
        target = write_json(self.work / "target.json", self.target)
        db, run, refs, receipts = self.run_graph({"structure": structure, "target_spec": target}, [
            ("initial", STAGE, ["structure", "target_spec"], []),
            ("closure", "macrocycle-closure-check@4", ["structure", "target_spec"], []),
        ], ["target_spec"], after={"closure": ["local:initial"]})
        pins = {o["output_name"]: o for o in receipts["initial"]["completion"]["outputs"]}
        self.assertNotIn("passing-candidate.cif", pins)
        assets = ArtifactService(db)
        qc = json.loads(assets.read_bytes(pins["stage1-qc.json"]["artifact_ref"]))
        self.assertEqual(qc["clashes"]["backbone_clash_status"], "UNASSESSED")
        self.assertEqual(qc["overall_verdict"], "INSUFFICIENT_EVIDENCE")
        model = next(i for i in receipts["closure"]["admission"]["inputs"] if i["role"] == "structure")
        self.assertEqual((model["artifact_ref"], model["sha256"]),
                         (refs["structure"], sha256(structure.read_bytes()).hexdigest()))

        report_ref = pins["candidate-cohort.json"]["artifact_ref"]
        reference = dict(consumer_capability=CONSENSUS, consumption_path="direct_artifact_ref",
                         explicit_purpose=consumption_gate.PURPOSE_GENERAL)
        with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as withheld:
            consumption_gate.check_artifact_consumable(db, run, report_ref, **reference)
        self.assertEqual(withheld.exception.details["eligibility_status"], "INELIGIBLE_UNASSESSED")

    def test_downstream_report_preserves_real_refutation_of_the_bound_source_at_its_cursor(self):
        structure = self.work / "inverted.cif"
        data = MODEL.replace(b"2.2 3 0", b"2.2 3 2")
        structure.write_bytes(data)
        target = write_json(self.work / "target.json", self.target)
        db, run, refs, receipts = self.run_graph({"structure": structure, "target_spec": target},
            [("initial", STAGE, ["structure", "target_spec"], [])], ["target_spec"])
        completed = receipts["initial"]["completion"]
        report = next(o for o in completed["outputs"] if o["output_name"] == "candidate-cohort.json")
        candidate, = json.loads(ArtifactService(db).read_bytes(report["artifact_ref"]))["candidates"]
        self.assertEqual(candidate["verdicts"]["chirality_verdict"], "CONTRADICTED")
        pin = completed["sci_verification_receipt"]["artifact_ref"]
        cursor = db.execute("SELECT MIN(settlement_event_id) FROM p0_consumption_eligibility_log "
                            "WHERE receipt_artifact_ref=?", (pin,)).fetchone()[0]
        subject = dict(artifact_ref=refs["structure"], structure_sha256=sha256(data).hexdigest(),
                       purpose=consumption_gate.PURPOSE_GENERAL)
        self.assertEqual(consumption_gate._query_eligibility_rows(db, run, through_event=cursor - 1, **subject), [])
        for ref in (refs["structure"], report["artifact_ref"]):
            with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked) as measured:
                consumption_gate.check_artifact_consumable(db, run, ref, consumer_capability=CONSENSUS,
                    explicit_purpose=consumption_gate.PURPOSE_GENERAL, through_event=cursor,
                    member_id=candidate["member_id"], consumption_path="direct_artifact_ref")
            self.assertEqual(measured.exception.details["eligibility_status"], "INELIGIBLE_CONTRADICTED")

    def consensus_case(self, *, displacement, missing_ca, extra_receptor, expected):
        target = {**self.target, "entities": [
            {"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}, {"role": "target", "chain": "B"},
        ]}
        files = {"target_spec": write_json(self.work / "target.json", target)}
        t_sha = sha256(files["target_spec"].read_bytes()).hexdigest()
        rule = dict(criteria(2, True), target_spec_sha256=t_sha)
        files["evaluation_criteria"] = write_json(self.work / "criteria.json", rule)
        c_sha = sha256(files["evaluation_criteria"].read_bytes()).hexdigest()
        for side, cap, text in (
            ("primary", "af2-macrocycle-cofold-eval@5", complex_cif(extra_receptor=extra_receptor)),
            ("secondary", "macrocycle-boltz2-cofold-eval@8", complex_cif(displacement=displacement,
                                                     missing_ca=missing_ca, extra_receptor=extra_receptor)),
        ):
            model = self.work / (side + ".cif")
            model.write_text(text)
            files[side + "_structure"] = model
            key = "head_tail:AGSGLV"
            row = {"candidate_id": side, "member_id": side, "canonical_entity_key": key, "sequence": "AGSGLV",
                   "chemistry": "head_to_tail_amide", "structure": {"format": "mmcif", "sha256": sha256(model.read_bytes()).hexdigest()},
                   "evaluation_lineage": {"evaluation_id": side, "stage": "cofold", "target_spec_sha256": t_sha,
                                          "evaluation_criteria_sha256": c_sha},
                   "lineage_chain": [{"capability": "rfd4-macrocycle-design@1"}, {"capability": cap}],
                   "verdicts": {"overall_verdict": "PROMOTABLE", "passed_all": True, "chemical_identity_verdict": "PASS"},
                   "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.2}}
            files[side + "_cohort"] = write_json(self.work / (side + ".json"),
                {"schema": "gx.candidate_cohort/4", "cohort_id": side, "target_id": target["target_id"],
                 "produced_by": {"capability": cap}, "candidates": [row]})
        slots = ["primary_cohort", "secondary_cohort", "primary_structure", "secondary_structure",
                 "target_spec", "evaluation_criteria"]
        db, run, _, receipts = self.run_graph(files, [("compare", CONSENSUS, slots, [])], ["target_spec", "evaluation_criteria"])
        contract = receipts["compare"]["admission"]["science_contract"]
        self.assertEqual(contract["input_views"], {role: "gx.consensus_cohort_input/1" for role in slots[:2]})
        self.assertEqual(contract["criteria_sha256"], c_sha)
        completion = receipts["compare"]["completion"]
        report_pin = next(item for item in completion["outputs"] if item["output_name"] == "consensus-verdict.json")
        report = json.loads(ArtifactService(db).read_bytes(report_pin["artifact_ref"]))
        molecule, = report["molecules"]
        self.assertEqual(molecule["inter_model_rmsd_status"], expected)
        fit = molecule["rmsd_alignment_detail"]
        self.assertEqual((fit["paired_ligand_atom_count"], fit["expected_ligand_atom_count"]), (6-len(missing_ca), 6))
        formal = molecule["direct_inter_model_ligand_rmsd_angstrom"]
        outputs = completion.get("reading_assessments", {}).get("outputs", {})
        pointer = "/molecules/0/" + v62_outputs.CONSENSUS_METRIC
        recorded = [item["status"] for item in outputs.get("consensus-verdict.json", {}).get(pointer, ())]
        if missing_ca:
            self.assertIsNone(formal)
            self.assertAlmostEqual(fit["observed_ligand_rmsd_angstrom"], 0)
            self.assertEqual(recorded, [])
        else:
            self.assertAlmostEqual(formal, (5/6)**0.5 * displacement)
            self.assertEqual(recorded, [expected])
        table = evidence_audit_closeout.build_evidence_table(db, run)
        exported = [row for row in table["rows"] if row.get("metric_id") == v62_outputs.CONSENSUS_METRIC]
        self.assertEqual([row["status"] for row in exported], [expected], exported)

    def test_consensus_rejects_moving_ligand_with_identical_receptor_sequence(self):
        self.consensus_case(displacement=8, missing_ca=(), extra_receptor=("ALA", "GLY", "SER", "GLY", "LEU", "VAL"),
                            expected="UNMET")

    def test_consensus_equal_models_with_short_second_receptor(self):
        self.consensus_case(displacement=0, missing_ca=(), extra_receptor=("GLY", "ALA"), expected="MET")

    def test_partial_rmsd_has_no_whole_ligand_reading_at_settlement_or_export(self):
        self.consensus_case(displacement=8, missing_ca=(2, 3, 4, 5, 6), extra_receptor=("GLY", "ALA"), expected="UNASSESSED")

    def test_stage1_complete_inverted_and_unresolved_roles(self):
        target = self.work / "target.json"
        structure = self.work / "candidate.cif"
        glycine = b"".join(line.replace(b"ALA P 1", b"GLY P 1").replace(b"P 1 ALA N", b"P 1 GLY N")
                           for line in MODEL.splitlines(keepends=True) if b"CB ALA P" not in line)
        second = []
        for line in MODEL.splitlines():
            fields = line.split()
            if line.startswith(b"ATOM ") and fields[5] == b"P":
                fields[1] = str(50 + len(second)).encode()
                fields[5] = fields[7] = b"B"
                second.append(b" ".join(fields))
        multi = MODEL.replace(b"#\nloop_\n_struct_conn", b"\n".join(second) + b"\n#\nloop_\n_struct_conn")
        for label, model, roles, disposition in [
            ("ordinary", MODEL, self.target["entities"], "PROMOTABLE"),
            ("glycine", glycine, self.target["entities"], "PROMOTABLE"),
            ("inverted", MODEL.replace(b"2.2 3 0", b"2.2 3 2"), self.target["entities"], "CONTRADICTED"),
            ("second_receptor", multi, [*self.target["entities"], {"role": "target", "chain": "B"}], "REJECTED"),
            ("no_design", MODEL, [{"role": "binder", "chain": "Z"}], "INSUFFICIENT_EVIDENCE"),
        ]:
            with self.subTest(case=label):
                out = self.work / label
                write_json(target, {**self.target, "entities": roles})
                structure.write_bytes(model)
                subprocess.run([sys.executable, "-I", "-B", str(STAGE_WORKER), "--structure", str(structure),
                                "--target-spec", str(target), "--controls", str(ROOT / "var/science-data/cyclic-closure-controls"),
                                "--out", str(out)], check=True, capture_output=True)
                cohort = json.loads((out / "candidate-cohort.json").read_text())
                valid = sci_verification.validate_science_io_document(cohort)
                self.assertTrue(valid["valid"], valid["errors"])
                qc = json.loads((out / "stage1-qc.json").read_text())
                self.assertEqual(qc["overall_verdict"], disposition)
                self.assertEqual((out / "passing-candidate.cif").exists(), disposition == "PROMOTABLE")
                if label == "glycine":
                    self.assertEqual(qc["chirality"]["verdict"], "NOT_APPLICABLE")
                    candidate = cohort["candidates"][0]
                    self.assertEqual(candidate["verdicts"]["chirality_verdict"], "N/A")
                    self.assertTrue(candidate["verdicts"]["passed_all"])
                    chirality_filter = next(f for f in candidate["filters"] if f["filter"] == "chirality_tetrahedral_volume")
                    self.assertEqual((chirality_filter["measured"], chirality_filter["passed"]), ("NOT_APPLICABLE", True))
                if label == "inverted":
                    self.assertEqual(qc["chirality"]["verdict"], "CONTRADICTED")
                if label == "second_receptor":
                    self.assertGreater(qc["clashes"]["cross_interface_severe_clash_count_range"][0], 0)
                    self.assertEqual(set(qc["clashes"]["receptor_chains"]), {"A", "B"})


if __name__ == "__main__":
    unittest.main()
