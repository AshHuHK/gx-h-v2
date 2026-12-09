"""Holo measurements through the signed worker, its coordinate readers and GX settlement."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import gemmi

from gx_core.artifacts import ArtifactService
from gx_core.p0 import v6_goal, v6_jobs
from gx_core.persistence import store
from tests.test_endpoints_enzyme_and_sources import close_decision, export, withdraw
from tests.test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
from tests.test_enzyme_stage2_3_plugins import _build_novel_holo_enzyme_pdb


ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "plugins/installed"
SHARED = PLUGINS / "org.gx.enzyme-panel/1.1.0/job-scripts/enzyme_panel_lib.py"
LEGACY = PLUGINS / "org.gx.enzyme-panel/1.0.0/enzyme_panel_lib.py"
KABSCH = ROOT / "gx_libs/gx_struct_math/kabsch.py"
HOLO = PLUGINS / "org.gx.eval-enzyme-holo/1.1.0/job-scripts/eval_enzyme_holo.py"
ATLAS = PLUGINS / "org.gx.enzyme-atlas/1.0.0/job-scripts/motif_extract.py"
PROV = {"track": "de_novo", "templates": "off", "design_msa": "empty"}


def isolated(args, work):
    p = subprocess.run([sys.executable, "-I", "-B", *map(str, args)], cwd=work, capture_output=True, text=True)
    if p.returncode:
        raise AssertionError(p.stderr)
    return p.stdout


def altered_axis(pdb, case):
    structure = gemmi.read_pdb_string(pdb.decode())
    chain = structure[0]["Z"]
    ligand = chain[0]
    axis = ligand["O1"][0]
    if case == "exclusive_altloc":
        ligand["C1"][0].altloc, axis.altloc = "A", "B"
    else:
        atom = axis.clone()
        ligand.remove_atom("O1", axis.altloc)
        if case in ("other_chain", "insertion_code"):
            other = gemmi.Residue()
            other.name, other.het_flag = ligand.name, "H"
            other.seqid = gemmi.SeqId(ligand.seqid.num, "A" if case == "insertion_code" else " ")
            other.add_atom(atom)
            if case == "other_chain":
                chain = structure[0].add_chain(gemmi.Chain("Q"))
            chain.add_residue(other)
    return structure.make_pdb_string().encode()


class HoloConvergence(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.full = _build_novel_holo_enzyme_pdb()
        self.ref = self.work / "ref.pdb"
        self.ref.write_bytes(self.full)
        self.spec = self.work / "motif-spec.json"
        residues = [(5, "S", "nucleophile", "OG"), (10, "D", "acid_base", "OD1"), (16, "H", "general_base", "NE2")]
        doc = {"motif_id": "fixture", "required_metals": ["ZN"], "substrate_resnames": ["EST"],
               "catalytic_residues": [{"chain": "A", "auth_seq_id": n, "aa": aa, "role": role,
                                       "chemical_role": role, "active_atom": atom} for n, aa, role, atom in residues],
               "nac_constraints": [{"catalytic_chain": "A", "catalytic_auth_seq_id": 5, "catalytic_atom": "OG",
                                    "substrate_atom": "C1", "substrate_axis_atom": "O1",
                                    "distance_window_angstrom": [2.4, 3.8], "angle_window_deg": [75, 145]}]}
        self.spec.write_text(json.dumps(doc))
        isolated([ATLAS, "--structure", self.ref, "--motif-spec", self.spec, "--shared", LEGACY, "--out", self.work / "motif"], self.work)
        self.motif = self.work / "motif/catalytic-motif.json"

    def worker(self, pdb, *, motif=None, **prov):
        p = self.work / "pred.pdb"
        p.write_bytes(pdb)
        provenance = self.work / "prov.json"
        provenance.write_text(json.dumps(dict(PROV, **prov)))
        out = self.work / "out"
        isolated([HOLO, "--structure", p, "--catalytic-motif", motif or self.motif, "--fold-provenance", provenance,
                  "--apo-structure", provenance, "--shared", SHARED, "--kabsch-mod", KABSCH, "--out", out], self.work)
        return json.loads((out / "report.json").read_bytes())["tiers"]

    def test_angle_requires_one_residue_instance_and_one_conformation(self):
        tier = self.worker(self.full)["holo_nac_geometry"]
        self.assertEqual(tier["status"], "PASS")
        self.assertEqual(tier["nac_checks"][0]["attack_angle_deg"], 108.45)
        for case in ("missing", "other_chain", "insertion_code", "exclusive_altloc"):
            with self.subTest(case=case):
                tier = self.worker(altered_axis(self.full, case))["holo_nac_geometry"]
                self.assertEqual(tier["status"], "UNASSESSED")
                self.assertIsNone(tier["nac_checks"][0]["angle_passed"])
                self.assertIsNone(tier["nac_checks"][0]["attack_angle_deg"])

    def test_distance_is_independent_of_unavailable_angle(self):
        geom = altered_axis(self.full, "missing")
        doc = json.loads(self.motif.read_bytes())
        rule = doc["nac_constraints"][0]
        motif = self.work / "ranges.json"
        rule["distance_window_angstrom"] = [0.25, 0.5]
        motif.write_text(json.dumps(doc))
        reject = self.worker(geom, motif=motif)["holo_nac_geometry"]
        self.assertEqual(reject["status"], "FAIL")
        self.assertIs(reject["nac_checks"][0]["distance_passed"], False)
        self.assertIsNone(reject["nac_checks"][0]["angle_passed"])
        del rule["angle_window_deg"]
        rule["distance_window_angstrom"] = [2.4, 3.8]
        motif.write_text(json.dumps(doc))
        distance = self.worker(geom, motif=motif)["holo_nac_geometry"]
        self.assertEqual(distance["status"], "PASS")
        self.assertIsNone(distance["nac_checks"][0]["angle_passed"])

    def test_identity_boolean_and_measured_catalysis_bind_to_source_and_subject(self):
        for declared, expected in ((True, "PASS"), (False, "UNASSESSED"), ("false", "UNASSESSED")):
            self.assertEqual(self.worker(self.full, substrate_identity_confirmed=declared)["holo_nac_geometry"]["status"], expected)
        claim = {"structure_sha256": hashlib.sha256(self.full).hexdigest(), "source_ref": "assay#row-1", "confirmed_active": True}
        row = dict(claim, row_id="row-1")
        cases = [(row, "CONFIRMED_ACTIVE", 1), (dict(row, confirmed_active=False), "MEASURED_INACTIVE", 1),
                 (dict(claim, n_measured=1), "UNASSESSED", 0),
                 ({"measurements": [dict(claim, confirmed_active="false")]}, "UNASSESSED", 0),
                 ({"measurements": [dict(claim, source_ref=None)]}, "UNASSESSED", 0),
                 ({"measurements": [dict(claim, structure_sha256="0" * 64)]}, "UNASSESSED", 0),
                 ({"measurements": [claim, claim]}, "CONFIRMED_ACTIVE", 1),
                 ({"measurements": [claim, dict(claim, confirmed_active=False, source_ref="assay#row-2")]}, "UNASSESSED", 2)]
        for record, expected, n in cases:
            with self.subTest(record=record):
                result = self.worker(self.full, experimental_catalysis=record)["experimental_catalysis"]
                self.assertEqual((result["status"], result["n_measured"]), (expected, n))
                if n:
                    self.assertEqual(result["source_rows"][0]["row_id"], "row-1")
        attached = self.worker(self.full, measurements=[claim])["experimental_catalysis"]
        self.assertEqual((attached["status"], attached["n_measured"]), ("CONFIRMED_ACTIVE", 1))

    def test_sa_mpnn_and_ligandmpnn_readers_preserve_coordinates_b_factors_and_metals(self):
        structure = gemmi.read_pdb_string(self.full.decode())
        structure.setup_entities()
        structure.assign_label_seq_id()
        cif = self.work / "ref.cif"
        structure.make_mmcif_document().write_file(str(cif))
        script = """
from pathlib import Path
import json, runpy, sys
lib, structure, gx_libs = map(Path, sys.argv[1:])
sys.path.insert(0, str(gx_libs))
parsed = runpy.run_path(str(lib))["parse_structure_coords"](structure.read_bytes(), filename=structure.name)
print(json.dumps({
    "chains": {k: [[r["auth_seq_id"], r["resname"], r["aa"], r["atoms"], r["bfactors"]] for r in v]
               for k, v in parsed["chains"].items()},
    "hetero": [[r[k] for k in ("chain", "auth_seq_id", "resname", "atom_name", "element", "xyz", "is_metal")]
               for r in parsed["hetatms"]]
}))
"""
        for fmt in (self.ref, cif):
            with self.subTest(fmt=fmt.suffix):
                views = [json.loads(isolated(["-c", script, lib, fmt, KABSCH.parents[1]], self.work)) for lib in (LEGACY, SHARED)]
                self.assertEqual(views[0], views[1])
                self.assertEqual(views[1]["chains"]["A"][4][4]["OG"], 92.)
                self.assertEqual([r[2] for r in views[1]["hetero"] if r[-1]], ["ZN"])

    def test_gx_only_publishes_declared_geometry_metrics_and_withholds_retracted_sources(self):
        missing = self.work / "incomplete.pdb"
        missing.write_bytes(altered_axis(self.full, "missing"))
        confirmed = self.work / "confirmed.json"
        claim = {"source_ref": "assay#row-1", "confirmed_active": True, "structure_sha256": hashlib.sha256(self.full).hexdigest()}
        confirmed.write_text(json.dumps(dict(PROV, experimental_catalysis={"measurements": [claim]})))
        unverified = self.work / "unverified.json"
        unverified.write_text(json.dumps(dict(PROV, experimental_catalysis={"measurements": [dict(claim, confirmed_active="false")]})))
        paths = {"full": self.ref, "missing": missing, "motif": self.motif, "confirmed": confirmed, "unverified": unverified}
        state, run = _admit_study(self.work, run_key="holo-geometry-observations", goal="Assess supplied structure and measurements.",
                                  input_files=[{"role": k, "path": str(p)} for k,p in paths.items()],
                                  extra_spec={"capability_collections": ["enzyme_activity"]})
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            pins = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
            refs = {r["role"]: r["artifact_ref"] for r in pins["files"]}
            outputs, metrics = [], []
            for structure, provenance, angle, experimental in (("full", "confirmed", 108.45, "CONFIRMED_ACTIVE"),
                                                             ("missing", "unverified", None, "UNASSESSED")):
                job = _run_review_node(db, run, state, capability="eval-enzyme-holo@3",
                                       inputs=[refs[k] for k in (structure, "motif", provenance)],
                                       branch_name=structure, node_name="holo_" + structure)
                self.assertEqual(job["status"], "SUCCEEDED", job)
                ref = job["result_ref"]
                raw = ArtifactService(db).read_json(ref)
                self.assertEqual(raw["tiers"]["holo_nac_geometry"]["nac_checks"][0]["attack_angle_deg"], angle)
                self.assertEqual(raw["tiers"]["experimental_catalysis"]["status"], experimental)
                outputs.append(ref)
            v6_goal.ensure_task(db, run)
            call = lead(db, run, state)
            for ref in outputs:
                page = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})
                self.assertEqual({r["id"] for r in page["endpoint_rows"]}, {"motif_heavy_atom_rmsd_angstrom", "mean_plddt"})
                metrics.extend(ref + "#" + item["key"] for item in page["endpoint_rows"])
            decision = close_decision(outputs)
            decision["metric_refs"] = metrics
            call("gx_decide_revision", {"decision": decision})
            v6_jobs.advance(db, run)
            before, _ = export(db, run, self.work)
            self.assertEqual(sorted((r["metric_id"], r["value"]) for r in before["formal_readings"]),
                             sorted([("motif_heavy_atom_rmsd_angstrom", 0.), ("mean_plddt", 90.)] * 2))
            self.assertEqual({r["source_type"] for r in before["formal_readings"]}, {"derived_analysis"})
            withdraw(db, run, refs["confirmed"], "json")
            after, _ = export(db, run, self.work)
            self.assertEqual(sorted((r["metric_id"], r["value"]) for r in after["formal_readings"]),
                             sorted([("motif_heavy_atom_rmsd_angstrom", 0.), ("mean_plddt", 90.)]))
            hidden = after["final_decision"]["withheld_readings"]
            self.assertEqual({r["metric_id"] for r in hidden}, {"motif_heavy_atom_rmsd_angstrom", "mean_plddt"})
            self.assertEqual({r["reason_code"] for r in hidden}, {"SOURCE_RETRACTED"})
            self.assertEqual({r["source_ref"] for r in hidden}, {outputs[0]})
            self.assertEqual({r["source_ref"] for r in after["formal_readings"]}, {outputs[1]})
