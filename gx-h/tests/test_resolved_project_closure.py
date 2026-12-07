"""Receipt, consumption and closeout all use the atom pair resolved on the sealed conformer."""
import hashlib
import json
import unittest
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate as gate
from tests import test_unified_assessment_receipts as fixture


def pair_coordinates(insertion="", *, oxt=False, triplet=False):
    """Two Gly termini with both C and N present at each author residue."""
    atom_table, connection_table = fixture.TWO_CHAINS.split("#\nloop_\n_struct_conn", 1)
    headers, _ = atom_table.split("ATOM", 1)
    atoms = []

    def residue(chain, comp, label, author, code, coordinates):
        for atom, (x, y, z) in coordinates.items():
            element = atom[0]
            atoms.append(f"ATOM {len(atoms)+1} {element} {atom} {comp} {chain} {label} {chain} {author} "
                         f"{x} {y} {z} {code or '.'}")

    residue("A", "GLY", 1, 1, "", {"N": (21, 5, 1), "CA": (21, 6, 1), "C": (22, 6, 1), "O": (22, 6, 2)})
    residue("P", "GLY", 1, 1, "", {"N": ("1.346", 3, 1), "CA": (2, 4, 1),
                                     "C": (3, 5, 1), "O": (3, 6, 1)})
    if triplet:
        residue("P", "ALA", 2, 2, "", {"N": (2, 7, 1), "CA": (2, 6, 1), "C": (1, 6, 1),
                                         "O": (1, 7, 1), "CB": (2, 6, 2)})
    label = 3 if triplet else 2
    author = label - 1 if insertion else label
    terminal = {"N": (1, 5, 1), "CA": (0, 4, 1), "C": (0, 3, 1), "O": (0, 3, 2)}
    if oxt:
        terminal["OXT"] = (-1, 3, 1)
    residue("P", "GLY", label, author, insertion, terminal)
    headers += "_atom_site.pdbx_PDB_ins_code\n"
    # Record label numbers explicitly in the deposited bond as well as author numbers.
    headers2, _ = connection_table.split("edge_p")
    connection = f"edge_p covale P {author} GLY C P 1 GLY N {label} 1\n"
    return (headers + "\n".join(atoms) + "\n#\nloop_\n_struct_conn" + headers2 +
            "_struct_conn.ptnr1_label_seq_id\n_struct_conn.ptnr2_label_seq_id\n" + connection)


def experiment(*, insertion="", oxt=False, length=1.33, project_window=(1.28, 1.38), rotation=0, triplet=False):
    original = "GAG" if triplet else "GG"
    name = original[rotation:] + original[:rotation]
    coords = pair_coordinates(insertion, oxt=oxt, triplet=triplet)
    actual = coords.replace("1.346 3 1", f"{length} 3 1")
    sha = hashlib.sha256(actual.encode()).hexdigest()
    target = {"schema": "gx.target_spec/1", "target_id": "audit-fixture",
              "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
              "design_constraints": {"chemistry": "head_to_tail_amide"}}
    target_sha = hashlib.sha256(json.dumps(target).encode()).hexdigest()
    criteria = fixture.criteria(1, False, direct=False)
    criteria["target_spec_sha256"] = target_sha
    criteria["dimensions"]["geometry"].update(required=True, closure_required=True,
        chemistry="head_to_tail_amide", bond_range_angstrom=list(project_window))
    rule_sha = hashlib.sha256(json.dumps(criteria).encode()).hexdigest()
    cohort = fixture.cohort(name, 1, rule_sha, "MET")
    candidate, = cohort["candidates"]
    candidate.update(sequence=name, chemistry="head_to_tail_amide", structure={
        "artifact_ref": name + ".cif", "sha256": sha, "format": "mmcif"})
    candidate["evaluation_lineage"].pop("seed")
    candidate["evaluation_lineage"]["target_spec_sha256"] = target_sha
    bounds = criteria["dimensions"]["geometry"]["bond_range_angstrom"]
    claims = {"frozen_closure_geometry": fixture.claimed_range([round(x/10, 3) for x in bounds])}
    solver = {"scope": {"port": "solver.structure"}, "bond": {"value": length, "unit": "angstrom"}}
    claims["solver_fit"] = {"metric_id": "bond", "output_name": "solver.json", "scope": solver["scope"],
        "operator": "in", "threshold": [1.28, 1.38], "unit": "angstrom", "reason": "solver convergence interval"}
    case = fixture.UnifiedAssessmentReceipts()
    try:
        with patch.object(fixture, "TWO_CHAINS", coords):
            brief, result, markdown = case.study(claims, [(name, original, length)], {"solver.json": solver},
                project_window=bounds, cohort_body=json.dumps(cohort))
        db, _, job, _ = case.artifacts
        ref, = db.execute("SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?", (job,)).fetchone()
        receipt = ArtifactService(db).read_json(ref)
        case.assertTrue(receipt["schema_validation"]["valid"], receipt["schema_validation"])
        structure, = receipt["layer3_coordinate_recomputation"]["structures"]
        row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "frozen_closure_geometry"
                and r["affects_promotion"]]
        try:
            consume = gate.check_artifact_consumable(db, case.run, row["structure_ref"], consumption_path="named_port",
                consumer_capability="fixture-solver@1", output_name="structure", explicit_purpose=gate.PURPOSE_BACKBONE)
        except gate.ConsumptionEligibilityBlocked as exc:
            consume = dict(exc.details, eligible=False)
        return {"physical": structure["closure"], "brief": brief["closure_assessments"][0],
                "binding": case.admission["science_contract"].get("claim_bindings", {}).get("frozen_closure_geometry"),
                "solver": brief["scientific_settlements"][0]["required_claim_assessments"][0],
                "row": row, "promotable": result["promotable_candidates"],
                "verdict": result["molecule_adjudications"][0]["molecule_verdict"], "consume": consume,
                "markdown": markdown, "candidate": name}
    finally:
        case.doCleanups()


class ResolvedProjectClosure(unittest.TestCase):
    def check_disposition(self, observed, value, status, verdict):
        for source in ("brief", "row"):
            self.assertEqual((observed[source]["value"], observed[source]["status"]), (value, status))
        self.assertEqual(observed["verdict"], verdict)
        self.assertEqual(observed["promotable"], [observed["candidate"]] if verdict == "PROMOTABLE" else [])
        self.assertTrue(any("frozen_closure_geometry" in line and status in line for line in observed["markdown"].splitlines()))

    def test_numbering_and_insertions_preserve_measurement_and_consumption(self):
        for code, author in (("", 2), ("A", 1)):
            with self.subTest(code=code):
                observed = experiment(insertion=code)
                self.check_disposition(observed, 1.33, "MET", "PROMOTABLE")
                end = observed["physical"]["endpoint_a"]
                self.assertEqual((end["auth_seq_id"], end["ins_code"], end["label_seq_id"]), (author, code, 2))
                self.assertTrue(observed["consume"]["checked"] and observed["consume"]["eligible"])
                self.assertEqual(observed["row"]["claim_binding_id"], observed["binding"]["binding_id"])
                target, = observed["row"]["bound_evaluations"]
                self.assertTrue(target["cohort_ref"].startswith("gxa_"))
                self.assertEqual(target["cohort_pointer"], "/candidates/0")

    def test_independent_coordinate_review_targets_the_admitted_upstream_row(self):
        from tests.test_reviewer_binding_scope import ReviewerBindingScope
        case = ReviewerBindingScope()
        try:
            observed = case.experiment("pass", review_geometry=True)
        finally:
            case.doCleanups()
        binding = observed["geometry_binding"]
        row, = [r for r in observed["coordinate_rows"] if r["claim_binding_id"] == binding["binding_id"]]
        self.assertEqual(row["bound_evaluations"], binding["subjects"])
        self.assertEqual(row["bound_evaluations"], observed["coordinate_brief"]["bound_evaluations"])
        self.assertEqual((row["status"], row["value"], row["affects_promotion"]), ("UNMET", 1.33, True))
        self.assertEqual(observed["formal"], {"AG": "UNMET", "AS": "PROMOTABLE"})
        self.assertEqual(observed["promotable"], ["AS"])

    def test_scoped_coordinate_window_does_not_add_a_missing_sibling_measurement(self):
        case = fixture.UnifiedAssessmentReceipts()
        try:
            predicate = dict(fixture.claimed_range([0.14, 0.15]), scope={"candidate": "GA"})
            _, result, _ = case.study({"frozen_closure_geometry": predicate},
                                      [("AG", "AG", 1.33), ("AS", "AS", 1.33)], {})
        finally:
            case.doCleanups()
        rows = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "frozen_closure_geometry"]
        self.assertEqual([(r["candidate"], r["status"], r["affects_promotion"]) for r in rows], [("AG", "UNMET", True)])
        self.assertEqual(result["promotable_candidates"], ["AS"])

    def test_free_oxt_refutes_the_admitted_closure_only(self):
        observed = experiment(oxt=True)
        self.assertTrue(observed["physical"]["residual_oxt_present"])
        self.assertTrue(observed["physical"]["bond_length_in_range"])
        self.check_disposition(observed, 1.33, "UNMET", "UNMET")
        self.assertEqual(observed["brief"]["topology_refutations"], ["residual_oxt_present"])
        self.assertTrue(any("frozen_closure_geometry" in line and "residual_oxt_present" in line
                            for line in observed["markdown"].splitlines()))
        self.assertEqual(observed["solver"]["status"], "MET")

    def test_explicit_pdb_endpoints_and_released_plugin_display(self):
        from gx_struct_math import check_specified_closure, parse_pdb_text
        pdb = ("ATOM      1  N   GLY P   1       1.330   3.000   1.000  1.00 20.00           N\n"
               "ATOM      2  C   GLY P   1       4.000   4.000   1.000  1.00 20.00           C\n"
               "ATOM      3  N   GLY P   1A      2.000   6.000   1.000  1.00 20.00           N\n"
               "ATOM      4  C   GLY P   1A      0.000   3.000   1.000  1.00 20.00           C\n")
        parsed = parse_pdb_text(pdb)
        fresh = check_specified_closure(parsed, "P", resolved_measurement=True, require_struct_conn=False,
            endpoint_a={"auth_seq_id": "1A", "atom": "C"}, endpoint_b={"auth_seq_id": 1, "atom": "N"})
        self.assertEqual((fresh["bond_length_angstrom"], fresh["endpoint_a"]["ins_code"]), (1.33, "A"))
        from gx_struct_math import parse_mmcif_text
        precision = parse_mmcif_text(pair_coordinates().replace("1.346 3 1", "1.330004 3 1"))
        historical = check_specified_closure(precision, "P")
        self.assertEqual(historical["bond_length_angstrom"], 1.33)
        self.assertEqual(historical["endpoint_a"], {"auth_seq_id": 2, "comp_id": "GLY", "atom": "C"})
        self.assertEqual(check_specified_closure(precision, "P", resolved_measurement=True)["bond_length_angstrom"], 1.330004)

    def test_project_units_and_solver_range_stay_separate_with_insertions(self):
        observed = experiment(insertion="C", length=1.39, project_window=(1.38, 1.40))
        self.check_disposition(observed, 1.39, "MET", "PROMOTABLE")
        self.assertEqual(observed["solver"]["status"], "UNMET")
        self.assertEqual(observed["solver"]["scope"], {"port": "solver.structure"})

    @settings(max_examples=8, deadline=None)
    @given(code=st.characters(min_codepoint=65, max_codepoint=90),
           rotation=st.integers(min_value=0, max_value=2), oxt=st.booleans())
    def test_rotations_and_legal_insertions_preserve_closure_truth(self, code, rotation, oxt):
        observed = experiment(insertion=code, rotation=rotation, triplet=True, oxt=oxt)
        self.check_disposition(observed, 1.33, "UNMET" if oxt else "MET", "UNMET" if oxt else "PROMOTABLE")
        self.assertEqual(observed["physical"]["endpoint_a"]["ins_code"], code)
