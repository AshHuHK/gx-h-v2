"""Offline comprehensive acceptance test suite for Repair v2.1 Science Plugins (1.2.0 / @3 & gx.candidate_cohort/3).

Verifies:
1. CONTRACT_SHA immutability and ZERO modifications to any 1.0.0/ or 1.1.0/ plugin files.
2. bin/gx-p0 plugin verify on all 15 macrocycle packages (1.0.0, 1.1.0, 1.2.0), catalog_index
   ranking (@3 < @2 < @1, playbook 1.2.0 < 1.1.0 < 1.0.0), manifest bundle validation,
   and required_governed_roles declarations in both gx_plugin.json labels and plugin.py describe().
3. Anti-laundering Stage 1a (boltzgen@3) -> Stage 1b (stage1-filter@3) _struct_conn provenance
   both WITH and WITHOUT parent_cohort, plus native _struct_conn preservation.
4. Head-to-tail closing chemical geometry sanity checks (residual OXT rejection, collapsed peptide
   angle rejection, CA-CA < 2.2 A collapse rejection), real 4DJS/7BOB/6RLV & 6BEN controls,
   6BEN-minus-closure negative control, and synthetic _make_ring_atoms compatibility.
5. Per-evaluation evaluation_id & evaluation_lineage across repeated boltz2-cofold-eval@3 runs
   on the same canonical macrocycle under distinct criteria and distinct conformations, plus
   metric_specs extraction for all four @3 manifests.
"""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
sys.path.insert(0, str(GX_H))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gx_core import contracts  # noqa: E402
from gx_core.capabilities import manifest as cap_manifest, shipped  # noqa: E402
from gx_core.p0 import capability_views, catalog_index, harness_policy, v621_metrics  # noqa: E402
from gx_core.plugins import loader  # noqa: E402

import test_repair_v2_science_verdicts as tv2  # noqa: E402

SCHEMA_PATH = GX_H / "contracts/science_io.schema.json"
PLUGINS = GX_H / "plugins/installed"
REAL_CONTROLS = GX_H / "var/science-data/cyclic-closure-controls"
REAL_6BEN = ROOT / "acceptance/science_capabilities/structure_controls/materials/6BEN.cif"
REAL_6BEN_STRIPPED = ROOT / "acceptance/science_capabilities/structure_controls/materials/6BEN-minus-closure.cif"

TARGET_PREP_V3 = PLUGINS / "org.gx.macrocycle-target-prep/1.2.0/job-scripts/target_prep.py"
BOLTZGEN_V3 = PLUGINS / "org.gx.macrocycle-boltzgen/1.2.0/job-scripts/boltzgen_macrocycle.py"
STAGE1_V3 = PLUGINS / "org.gx.macrocycle-stage1-filter/1.2.0/job-scripts/stage1_filter.py"
COFOLD_V3 = PLUGINS / "org.gx.macrocycle-cofold-eval/1.2.0/job-scripts/boltz2_cofold_eval.py"

EXPECTED_CONTRACT_SHA = "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_realistic_ring_atoms(
    chain: str,
    n_res: int = 8,
    *,
    center: tuple[float, float, float] = (8.0, -3.5, 1.35),
    radius: float = 5.0,
    closing_bond: float = 1.33,
    comp_ids: list[str] | None = None,
    add_oxt: bool = False,
    collapse_angle: bool = False,
    collapse_ca_ca: bool = False,
) -> list[dict[str, Any]]:
    """Generate a cyclic peptide ring with realistic closing amide angles (~120 deg) and optional defects."""
    atoms = tv2._make_ring_atoms(
        chain,
        n_res=n_res,
        center=center,
        radius=radius,
        closing_bond=closing_bond,
        comp_ids=comp_ids,
    )
    # Adjust N(first), C(last), and O(last) to realistic ~120 deg sp2 geometry unless defect requested
    ca_first = next(a for a in atoms if a["seq_idx"] == 1 and a["atom_name"] == "CA")
    n_first = next(a for a in atoms if a["seq_idx"] == 1 and a["atom_name"] == "N")
    ca_last = next(a for a in atoms if a["seq_idx"] == n_res and a["atom_name"] == "CA")
    c_last = next(a for a in atoms if a["seq_idx"] == n_res and a["atom_name"] == "C")
    o_last = next(a for a in atoms if a["seq_idx"] == n_res and a["atom_name"] == "O")

    if collapse_angle:
        # Fold N(first) and C(last) sharply back toward CA(first)/CA(last) -> acute ~35 deg angles
        n_first["x"] = ca_first["x"] - 0.3
        n_first["y"] = ca_first["y"] - 1.2
        n_first["z"] = ca_first["z"]
        c_last["x"] = n_first["x"] + 0.1
        c_last["y"] = n_first["y"] + math.sqrt(max(0.01, closing_bond * closing_bond - 0.01))
        c_last["z"] = n_first["z"]
    elif collapse_ca_ca:
        # Move CA(last) to within 1.8 A of CA(first) while keeping C-N = closing_bond and angles valid
        ca_last["x"] = ca_first["x"] - 1.8
        ca_last["y"] = ca_first["y"]
        ca_last["z"] = ca_first["z"]
        n_first["x"] = ca_first["x"] - 0.3
        n_first["y"] = ca_first["y"] - 1.3
        n_first["z"] = ca_first["z"]
        c_last["x"] = n_first["x"] - closing_bond
        c_last["y"] = n_first["y"]
        c_last["z"] = n_first["z"]
        o_last["x"] = c_last["x"] + 0.5
        o_last["y"] = c_last["y"] - 1.0
        o_last["z"] = c_last["z"]
    else:
        # Place N(first) offset outward in +x so C(last)-N(first)-CA(first) ~ 125 deg and O-C-N ~ 120 deg
        n_first["x"] = ca_first["x"] + 0.9
        n_first["y"] = ca_first["y"] - 0.8
        n_first["z"] = ca_first["z"]
        c_last["x"] = n_first["x"] - 0.2
        c_last["y"] = n_first["y"] - math.sqrt(max(0.01, closing_bond * closing_bond - 0.04))
        c_last["z"] = n_first["z"]
        o_last["x"] = c_last["x"] + 1.05
        o_last["y"] = c_last["y"] - 0.55
        o_last["z"] = c_last["z"]

    if add_oxt:
        atoms.append({
            "group_PDB": "ATOM",
            "element": "O",
            "atom_name": "OXT",
            "comp_id": c_last["comp_id"],
            "chain": chain,
            "seq_idx": n_res,
            "auth_seq_id": n_res,
            "x": c_last["x"] - 0.9,
            "y": c_last["y"] - 0.9,
            "z": c_last["z"] + 0.4,
        })
    return atoms


class RepairV21PluginsV3Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = tv2._load_validator()

    def test_01_contract_sha_and_immutability_of_v1_v2_packages(self) -> None:
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_SHA)

        # Verify science_io.schema.json preserves v1/v2 and adds v3 definitions
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        for name in (
            "TargetSpec",
            "CandidateCohort",
            "TargetSpecV2",
            "CandidateCohortV2",
            "EvaluationCriteria",
            "topology_evidence",
            "chemical_geometry_checks",
            "evaluation_lineage",
            "topology_evidence_v3",
            "CandidateCohortV3",
        ):
            self.assertIn(name, schema["$defs"], f"Missing $defs/{name}")
        one_of_refs = [item.get("$ref") for item in schema["oneOf"]]
        self.assertIn("#/$defs/CandidateCohortV3", one_of_refs)

        # Verify ZERO diffs under any 1.0.0/ or 1.1.0/ plugin directory
        git_status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        for line in git_status.stdout.splitlines():
            path_str = line[3:].strip()
            self.assertNotIn("/1.0.0/", path_str, f"Immutability violation under 1.0.0/: {line}")
            self.assertNotIn("/1.1.0/", path_str, f"Immutability violation under 1.1.0/: {line}")

    def test_02_plugin_verify_catalog_ranking_and_required_governed_roles(self) -> None:
        all_15 = [
            "org.gx.macrocycle-target-prep@1.0.0",
            "org.gx.macrocycle-boltzgen@1.0.0",
            "org.gx.macrocycle-stage1-filter@1.0.0",
            "org.gx.macrocycle-cofold-eval@1.0.0",
            "org.gx.knowledge.macrocycle-design-playbook@1.0.0",
            "org.gx.macrocycle-target-prep@1.1.0",
            "org.gx.macrocycle-boltzgen@1.1.0",
            "org.gx.macrocycle-stage1-filter@1.1.0",
            "org.gx.macrocycle-cofold-eval@1.1.0",
            "org.gx.knowledge.macrocycle-design-playbook@1.1.0",
            "org.gx.macrocycle-target-prep@1.2.0",
            "org.gx.macrocycle-boltzgen@1.2.0",
            "org.gx.macrocycle-stage1-filter@1.2.0",
            "org.gx.macrocycle-cofold-eval@1.2.0",
            "org.gx.knowledge.macrocycle-design-playbook@1.2.0",
        ]
        res = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "verify", *all_15],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr + "\n" + res.stdout)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["failures"], {})
        self.assertEqual(len(payload["plugins"]), 15)

        # Verify catalog_index ranking: @3 before @2 before @1, playbook 1.2.0 before 1.1.0 before 1.0.0
        snap = catalog_index._snapshot()
        self.assertEqual(snap.unavailable, ())
        method_refs = [m["capability_version"] for m in snap.methods]
        for family in (
            "macrocycle-target-prep",
            "macrocycle-boltzgen-generate",
            "macrocycle-stage1-filter",
            "macrocycle-boltz2-cofold-eval",
        ):
            i3 = method_refs.index(f"{family}@3")
            i2 = method_refs.index(f"{family}@2")
            i1 = method_refs.index(f"{family}@1")
            self.assertLess(i3, i2, f"{family}@3 should rank before @2")
            self.assertLess(i2, i1, f"{family}@2 should rank before @1")

        skill_refs = [s["reference"] for s in snap.skills]
        self.assertLess(
            skill_refs.index("macrocycle-design-playbook@1.2.0"),
            skill_refs.index("macrocycle-design-playbook@1.1.0"),
        )
        self.assertLess(
            skill_refs.index("macrocycle-design-playbook@1.1.0"),
            skill_refs.index("macrocycle-design-playbook@1.0.0"),
        )

        # Verify default site freeze_scope exposes all 4 @3 methods and preserves @2 coexistence
        frozen = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
        })
        by_method = {opt["method"]: opt["provider"] for opt in frozen["capability_options"]}
        self.assertEqual(by_method["macrocycle-target-prep@3"], "org.gx.macrocycle-target-prep@1.2.0")
        self.assertEqual(by_method["macrocycle-boltzgen-generate@3"], "org.gx.macrocycle-boltzgen@1.2.0")
        self.assertEqual(by_method["macrocycle-stage1-filter@3"], "org.gx.macrocycle-stage1-filter@1.2.0")
        self.assertEqual(by_method["macrocycle-boltz2-cofold-eval@3"], "org.gx.macrocycle-cofold-eval@1.2.0")
        self.assertEqual(by_method["macrocycle-target-prep@2"], "org.gx.macrocycle-target-prep@1.1.0")

        # Verify required_governed_roles in BOTH gx_plugin.json labels AND plugin.py describe() hook
        expected_roles = {
            ("org.gx.macrocycle-target-prep", "1.2.0", "macrocycle-target-prep@3", "methods/macrocycle-target-prep.json"): ("", []),
            ("org.gx.macrocycle-boltzgen", "1.2.0", "macrocycle-boltzgen-generate@3", "methods/macrocycle-boltzgen-generate.json"): ("target_spec", ["target_spec"]),
            ("org.gx.macrocycle-stage1-filter", "1.2.0", "macrocycle-stage1-filter@3", "methods/macrocycle-stage1-filter.json"): ("target_spec", ["target_spec"]),
            ("org.gx.macrocycle-cofold-eval", "1.2.0", "macrocycle-boltz2-cofold-eval@3", "methods/macrocycle-boltz2-cofold-eval.json"): ("target_spec,evaluation_criteria", ["target_spec", "evaluation_criteria"]),
        }
        reg = loader.bootstrap(selected=[(pid, ver) for pid, ver, _, _ in expected_roles])
        self.assertEqual(dict(reg.failures), {})
        for (pid, ver, cap, mpath), (exp_label, exp_list) in expected_roles.items():
            pkg = reg.get(pid, ver)
            self.assertEqual(pkg.manifest.labels.get("gx_required_governed_roles"), exp_label, pid)
            gm = pkg.contributions.goal_methods[cap]
            self.assertIsNotNone(gm.describe, f"{cap} must register describe hook")
            desc = gm.describe(cap)
            self.assertEqual(desc["required_governed_roles"], exp_list, cap)
            bundle = shipped._package_bundle(pkg, mpath)
            self.assertEqual(bundle["entry_script"]["sha256"], bundle["manifest"]["source"]["sha256"], cap)
            bundle_for_check = {
                **bundle,
                "entry_script": {**bundle["entry_script"], "artifact_ref": "art_verified_entry"},
            }
            self.assertEqual(cap_manifest.bundle_problems(bundle_for_check), [], f"manifest problems for {cap}")

        # Verify stage1-filter@3 bind() (2 and 3 inputs) and cofold-eval@3 bind() (2, 3, and 4 inputs)
        s1_pkg = reg.get("org.gx.macrocycle-stage1-filter", "1.2.0")
        s1_gm = s1_pkg.contributions.goal_methods["macrocycle-stage1-filter@3"]
        s1_def = json.loads(s1_pkg.read_file("methods/macrocycle-stage1-filter.json"))["manifest"]["parameter_defaults"]
        self.assertEqual(
            s1_gm.bind(None, "macrocycle-stage1-filter@3", ["s", "ts"], s1_def)[0],
            {"structure": "s", "target_spec": "ts", "parent_cohort": "ts"},
        )
        self.assertEqual(
            s1_gm.bind(None, "macrocycle-stage1-filter@3", ["s", "ts", "pc"], s1_def)[0],
            {"structure": "s", "target_spec": "ts", "parent_cohort": "pc"},
        )

        co_pkg = reg.get("org.gx.macrocycle-cofold-eval", "1.2.0")
        co_gm = co_pkg.contributions.goal_methods["macrocycle-boltz2-cofold-eval@3"]
        co_def = json.loads(co_pkg.read_file("methods/macrocycle-boltz2-cofold-eval.json"))["manifest"]["parameter_defaults"]
        self.assertEqual(
            co_gm.bind(None, "macrocycle-boltz2-cofold-eval@3", ["s", "ts"], co_def)[0],
            {"structure": "s", "target_spec": "ts", "evaluation_criteria": "ts", "parent_cohort": "ts"},
        )
        self.assertEqual(
            co_gm.bind(None, "macrocycle-boltz2-cofold-eval@3", ["s", "ts", "ec"], co_def)[0],
            {"structure": "s", "target_spec": "ts", "evaluation_criteria": "ec", "parent_cohort": "ts"},
        )
        self.assertEqual(
            co_gm.bind(None, "macrocycle-boltz2-cofold-eval@3", ["s", "ts", "ec", "pc"], co_def)[0],
            {"structure": "s", "target_spec": "ts", "evaluation_criteria": "ec", "parent_cohort": "pc"},
        )

    def test_03_anti_laundering_stage1a_to_stage1b_gx_annotated_and_native_struct_conn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            target_atoms = tv2._make_target_atoms("A", n_res=20)
            target_cif = tv2._write_mmcif(t / "target.cif", target_atoms)
            prep_out = t / "prep"
            r_prep = tv2._run_py(TARGET_PREP_V3, [
                "--structure", str(target_cif),
                "--target-id", "anti_launder_target",
                "--target-chains", "A",
                "--hotspots", "A:3,A:4",
                "--forbidden-residues", "A:18",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "10",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--out", str(prep_out),
            ])
            self.assertEqual(r_prep.returncode, 0, r_prep.stderr)
            ts_path = prep_out / "target-spec.json"
            ts_sha = _sha256_file(ts_path)

            # Fake offline BoltzGen assets
            moldir = t / "mols"
            moldir.mkdir()
            ckpts = {}
            for name in ("design.ckpt", "ifold.ckpt", "folding.ckpt", "affinity.ckpt"):
                p = t / name
                p.write_bytes(b"stub")
                ckpts[name] = p

            # Case A: Mock BoltzGen emits closed ring WITHOUT native _struct_conn
            ring_no_conn = _make_realistic_ring_atoms("B", n_res=8, center=(8.0, -3.5, 1.35), closing_bond=1.33)
            raw_no_conn = tv2._write_mmcif(t / "raw_no_conn.cif", target_atoms + ring_no_conn, struct_conns=None)
            raw_no_conn_sha = _sha256_file(raw_no_conn)
            mock_bg_a = tv2._make_mock_boltzgen_bin(t / "mock_bg_a.py", [raw_no_conn])
            bg_out_a = t / "bg_a"
            r_bg_a = tv2._run_py(BOLTZGEN_V3, [
                "--structure", str(prep_out / "prepared-target.cif"),
                "--target-spec", str(ts_path),
                "--moldir", str(moldir),
                "--design-ckpt", str(ckpts["design.ckpt"]),
                "--ifold-ckpt", str(ckpts["ifold.ckpt"]),
                "--folding-ckpt", str(ckpts["folding.ckpt"]),
                "--affinity-ckpt", str(ckpts["affinity.ckpt"]),
                "--boltzgen-bin", str(mock_bg_a),
                "--num-designs", "1",
                "--length-min", "0",
                "--length-max", "0",
                "--seed", "42",
                "--inverse-fold-avoid", "CYS",
                "--step-scale", "2.0",
                "--noise-scale", "0.88",
                "--forbidden-clearance-angstrom=-1.0",
                "--out", str(bg_out_a),
            ])
            self.assertEqual(r_bg_a.returncode, 0, r_bg_a.stderr)
            cohort_a = json.loads((bg_out_a / "candidate-cohort.json").read_text())
            self.assertEqual(cohort_a["schema"], "gx.candidate_cohort/3")
            tv2._assert_schema_valid(self.validator, cohort_a)

            # Verify EVERY metric_spec in boltzgen@3 extracts cleanly!
            bg_m = json.loads(
                (PLUGINS / "org.gx.macrocycle-boltzgen/1.2.0/methods/macrocycle-boltzgen-generate.json").read_text()
            )["manifest"]
            for m_name, m_spec in bg_m["outputs"][0]["metric_specs"].items():
                calc = v621_metrics.calculate(m_spec, cohort_a)
                self.assertIsNotNone(calc["value"], f"boltzgen@3 metric {m_name} returned None")

            cand_a = cohort_a["candidates"][0]
            te_a = cand_a["topology_evidence"]
            rmc_a = te_a["raw_model_connectivity"]
            gx_a = te_a["gx_added_annotation"]
            self.assertFalse(rmc_a["present"])
            self.assertFalse(rmc_a["origin_raw_model_connectivity"])
            self.assertEqual(rmc_a["declared_connections"], 0)
            self.assertEqual(rmc_a["raw_structure_sha256"], raw_no_conn_sha)
            self.assertNotEqual(rmc_a["raw_structure_sha256"], rmc_a["annotated_structure_sha256"])
            self.assertEqual(rmc_a["gx_annotated_connection_ids"], ["covale_gx1"])
            self.assertTrue(gx_a["appended"])
            self.assertFalse(gx_a["counts_as_independent_evidence"])
            self.assertEqual(gx_a["annotation_marker"], "GX_DERIVED_CLOSURE_ANNOTATION")

            derived_cif_a = bg_out_a / "structures/boltzgen-000.cif"
            derived_text_a = derived_cif_a.read_text(encoding="utf-8")
            self.assertIn("# GX_ADDED_STRUCT_CONN_ANNOTATION", derived_text_a)
            self.assertIn("GX_DERIVED_CLOSURE_ANNOTATION", derived_text_a)
            self.assertIn("covale_gx1", derived_text_a)
            derived_sha_a = _sha256_file(derived_cif_a)
            self.assertEqual(rmc_a["annotated_structure_sha256"], derived_sha_a)

            # Stage 1b WITH parent_cohort: ZERO laundering!
            s1_with_pc = t / "s1_with_pc"
            r_s1_pc = tv2._run_py(STAGE1_V3, [
                "--structure", str(derived_cif_a),
                "--target-spec", str(ts_path),
                "--parent-cohort", str(bg_out_a / "candidate-cohort.json"),
                "--controls", str(REAL_CONTROLS),
                "--binder-chain", "B",
                "--bond-min-angstrom", "1.28",
                "--bond-max-angstrom", "1.38",
                "--require-struct-conn", "true",
                "--min-clash-angstrom", "2.0",
                "--forbidden-clearance-angstrom=-1.0",
                "--out", str(s1_with_pc),
            ])
            self.assertEqual(r_s1_pc.returncode, 0, r_s1_pc.stderr)
            s1_doc_pc = json.loads((s1_with_pc / "candidate-cohort.json").read_text())
            self.assertEqual(s1_doc_pc["schema"], "gx.candidate_cohort/3")
            tv2._assert_schema_valid(self.validator, s1_doc_pc)
            c1_pc = s1_doc_pc["candidates"][0]
            self.assertEqual(c1_pc["verdicts"]["overall_verdict"], "PROMOTABLE")
            self.assertEqual(c1_pc["closure"]["declared_connections"], 1)
            self.assertFalse(c1_pc["topology_evidence"]["raw_model_connectivity"]["present"])
            self.assertFalse(c1_pc["topology_evidence"]["raw_model_connectivity"]["origin_raw_model_connectivity"])
            self.assertTrue(c1_pc["topology_evidence"]["raw_model_connectivity"]["inherited_from_upstream_cohort"])
            self.assertTrue(c1_pc["topology_evidence"]["raw_model_connectivity"]["input_file_had_gx_annotation"])
            self.assertEqual(c1_pc["topology_evidence"]["raw_model_connectivity"]["raw_structure_sha256"], raw_no_conn_sha)
            self.assertEqual(c1_pc["topology_evidence"]["raw_model_connectivity"]["annotated_structure_sha256"], derived_sha_a)
            self.assertTrue(c1_pc["topology_evidence"]["gx_added_annotation"]["appended"])
            self.assertFalse(c1_pc["topology_evidence"]["gx_added_annotation"]["counts_as_independent_evidence"])
            self.assertEqual(c1_pc["evaluation_lineage"]["member_id"], "boltzgen-000")
            self.assertEqual(c1_pc["evaluation_lineage"]["parent_cohort_sha256"], _sha256_file(bg_out_a / "candidate-cohort.json"))
            self.assertEqual(c1_pc["evaluation_lineage"]["target_spec_sha256"], ts_sha)
            # passing-candidate.cif bytes preserved identically
            self.assertEqual(_sha256_file(s1_with_pc / "passing-candidate.cif"), derived_sha_a)

            # Stage 1b WITHOUT parent_cohort (and with target_spec 2-input fallback): STILL ZERO laundering!
            for label, pc_arg in (("no_pc", ""), ("fallback_ts", str(ts_path))):
                s1_no_pc = t / f"s1_{label}"
                r_s1_no = tv2._run_py(STAGE1_V3, [
                    "--structure", str(derived_cif_a),
                    "--target-spec", str(ts_path),
                    "--parent-cohort", pc_arg,
                    "--controls", str(REAL_CONTROLS),
                    "--binder-chain", "B",
                    "--bond-min-angstrom", "1.28",
                    "--bond-max-angstrom", "1.38",
                    "--require-struct-conn", "true",
                    "--min-clash-angstrom", "2.0",
                    "--forbidden-clearance-angstrom=-1.0",
                    "--out", str(s1_no_pc),
                ])
                self.assertEqual(r_s1_no.returncode, 0, r_s1_no.stderr)
                s1_doc_no = json.loads((s1_no_pc / "candidate-cohort.json").read_text())
                self.assertEqual(s1_doc_no["schema"], "gx.candidate_cohort/3")
                tv2._assert_schema_valid(self.validator, s1_doc_no)
                c1_no = s1_doc_no["candidates"][0]
                self.assertEqual(c1_no["verdicts"]["overall_verdict"], "PROMOTABLE")
                self.assertEqual(c1_no["closure"]["declared_connections"], 1)
                self.assertFalse(c1_no["topology_evidence"]["raw_model_connectivity"]["present"])
                self.assertFalse(c1_no["topology_evidence"]["raw_model_connectivity"]["inherited_from_upstream_cohort"])
                self.assertTrue(c1_no["topology_evidence"]["raw_model_connectivity"]["input_file_had_gx_annotation"])
                self.assertTrue(c1_no["topology_evidence"]["gx_added_annotation"]["appended"])
                self.assertFalse(c1_no["topology_evidence"]["gx_added_annotation"]["counts_as_independent_evidence"])

            # Case B: Mock BoltzGen emits closed ring WITH native _struct_conn -> raw_model_connectivity.present == True across both stages!
            raw_native = tv2._write_mmcif(
                t / "raw_native.cif",
                target_atoms + ring_no_conn,
                struct_conns=[("covale1", "covale", "B", "ALA", 8, "C", "B", "ALA", 1, "N")],
            )
            mock_bg_b = tv2._make_mock_boltzgen_bin(t / "mock_bg_b.py", [raw_native])
            bg_out_b = t / "bg_b"
            r_bg_b = tv2._run_py(BOLTZGEN_V3, [
                "--structure", str(prep_out / "prepared-target.cif"),
                "--target-spec", str(ts_path),
                "--moldir", str(moldir),
                "--design-ckpt", str(ckpts["design.ckpt"]),
                "--ifold-ckpt", str(ckpts["ifold.ckpt"]),
                "--folding-ckpt", str(ckpts["folding.ckpt"]),
                "--affinity-ckpt", str(ckpts["affinity.ckpt"]),
                "--boltzgen-bin", str(mock_bg_b),
                "--num-designs", "1",
                "--length-min", "0",
                "--length-max", "0",
                "--seed", "42",
                "--inverse-fold-avoid", "CYS",
                "--step-scale", "2.0",
                "--noise-scale", "0.88",
                "--forbidden-clearance-angstrom=-1.0",
                "--out", str(bg_out_b),
            ])
            self.assertEqual(r_bg_b.returncode, 0, r_bg_b.stderr)
            cohort_b = json.loads((bg_out_b / "candidate-cohort.json").read_text())
            tv2._assert_schema_valid(self.validator, cohort_b)
            cand_b = cohort_b["candidates"][0]
            self.assertTrue(cand_b["topology_evidence"]["raw_model_connectivity"]["present"])
            self.assertFalse(cand_b["topology_evidence"]["gx_added_annotation"]["appended"])
            self.assertEqual(cand_b["topology_evidence"]["raw_model_connectivity"]["gx_annotated_connection_ids"], [])

            s1_native = t / "s1_native"
            r_s1_nat = tv2._run_py(STAGE1_V3, [
                "--structure", str(bg_out_b / "structures/boltzgen-000.cif"),
                "--target-spec", str(ts_path),
                "--parent-cohort", str(bg_out_b / "candidate-cohort.json"),
                "--controls", str(REAL_CONTROLS),
                "--binder-chain", "B",
                "--bond-min-angstrom", "1.28",
                "--bond-max-angstrom", "1.38",
                "--require-struct-conn", "true",
                "--min-clash-angstrom", "2.0",
                "--forbidden-clearance-angstrom=-1.0",
                "--out", str(s1_native),
            ])
            self.assertEqual(r_s1_nat.returncode, 0, r_s1_nat.stderr)
            s1_doc_nat = json.loads((s1_native / "candidate-cohort.json").read_text())
            tv2._assert_schema_valid(self.validator, s1_doc_nat)
            c1_nat = s1_doc_nat["candidates"][0]
            self.assertEqual(c1_nat["verdicts"]["overall_verdict"], "PROMOTABLE")
            self.assertTrue(c1_nat["topology_evidence"]["raw_model_connectivity"]["present"])
            self.assertFalse(c1_nat["topology_evidence"]["gx_added_annotation"]["appended"])
            self.assertFalse(c1_nat["topology_evidence"]["gx_added_annotation"]["counts_as_independent_evidence"])

    def test_04_chemical_geometry_sanity_checks_6ben_and_real_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # Minimal monomer target spec (head_to_tail_amide, no forbidden residues)
            monomer_spec = {
                "schema": "gx.target_spec/2",
                "target_id": "monomer_qc",
                "entities": [{"chain": "A", "role": "binder", "molecule": "peptide"}],
                "hotspot_origin": "auto_surface_heuristic",
                "design_constraints": {
                    "length_range": {"min": 4, "max": 20},
                    "chemistry": "head_to_tail_amide",
                },
                "screening": {"decision": "permitted", "owner": "test"},
            }
            ts_mono = t / "mono_spec.json"
            ts_mono.write_text(json.dumps(monomer_spec, indent=2), encoding="utf-8")

            def _run_s1(cif_path: Path, out_name: str, binder_chain: str = "") -> dict[str, Any]:
                out_dir = t / out_name
                res = tv2._run_py(STAGE1_V3, [
                    "--structure", str(cif_path),
                    "--target-spec", str(ts_mono),
                    "--controls", str(REAL_CONTROLS),
                    "--binder-chain", binder_chain,
                    "--bond-min-angstrom", "1.28",
                    "--bond-max-angstrom", "1.38",
                    "--require-struct-conn", "true",
                    "--min-clash-angstrom", "2.0",
                    "--forbidden-clearance-angstrom=-1.0",
                    "--out", str(out_dir),
                ])
                self.assertEqual(res.returncode, 0, f"{out_name}: {res.stderr}")
                doc = json.loads((out_dir / "candidate-cohort.json").read_text())
                self.assertEqual(doc["schema"], "gx.candidate_cohort/3")
                tv2._assert_schema_valid(self.validator, doc)
                return doc

            # 1) 6BEN intact positive control PASSES with real 4DJS/7BOB/6RLV calibration!
            doc_6ben = _run_s1(REAL_6BEN, "s1_6ben_intact", binder_chain="A")
            c_6ben = doc_6ben["candidates"][0]
            self.assertEqual(c_6ben["verdicts"]["overall_verdict"], "PROMOTABLE")
            self.assertEqual(c_6ben["closure"]["declared_connections"], 1)
            self.assertTrue(c_6ben["topology_evidence"]["raw_model_connectivity"]["present"])
            self.assertFalse(c_6ben["topology_evidence"]["gx_added_annotation"]["appended"])
            geom_6ben = c_6ben["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"]
            self.assertTrue(geom_6ben["passed"])
            self.assertTrue(geom_6ben["oxt_absent_at_c_terminus"])
            self.assertTrue(geom_6ben["angles_valid"])
            self.assertGreaterEqual(geom_6ben["closing_ca_distance_angstrom"], 2.2)

            # 2) 6BEN stripped negative control REJECTS!
            doc_6ben_neg = _run_s1(REAL_6BEN_STRIPPED, "s1_6ben_stripped", binder_chain="A")
            c_neg = doc_6ben_neg["candidates"][0]
            self.assertEqual(c_neg["verdicts"]["overall_verdict"], "REJECTED")
            self.assertEqual(c_neg["closure"]["declared_connections"], 0)
            self.assertFalse(c_neg["topology_evidence"]["raw_model_connectivity"]["present"])
            self.assertFalse((t / "s1_6ben_stripped/passing-candidate.cif").exists())

            # 3) Real 4DJS head-to-tail control PASSES chemical geometry checks!
            doc_4djs = _run_s1(REAL_CONTROLS / "cpsea_head_tail_4djs.cif.gz", "s1_4djs", binder_chain="L")
            geom_4djs = doc_4djs["candidates"][0]["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"]
            self.assertTrue(geom_4djs["passed"], geom_4djs)
            self.assertTrue(geom_4djs["oxt_absent_at_c_terminus"])
            self.assertTrue(geom_4djs["angles_valid"])

            # 4) Synthetic _make_ring_atoms from test_repair_v2_science_verdicts PASSES chemical geometry checks!
            v2_ring_cif = tv2._write_mmcif(
                t / "v2_ring.cif",
                tv2._make_ring_atoms("A", n_res=8, radius=5.0, closing_bond=1.33),
                struct_conns=[("covale1", "covale", "A", "ALA", 8, "C", "A", "ALA", 1, "N")],
            )
            doc_v2_ring = _run_s1(v2_ring_cif, "s1_v2_ring", binder_chain="A")
            self.assertEqual(doc_v2_ring["candidates"][0]["verdicts"]["overall_verdict"], "PROMOTABLE")
            self.assertTrue(
                doc_v2_ring["candidates"][0]["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"]["passed"]
            )

            # 5) Residual C-terminal OXT -> REJECTED!
            oxt_cif = tv2._write_mmcif(
                t / "ring_oxt.cif",
                _make_realistic_ring_atoms("A", n_res=8, closing_bond=1.33, add_oxt=True),
                struct_conns=[("covale1", "covale", "A", "ALA", 8, "C", "A", "ALA", 1, "N")],
            )
            doc_oxt = _run_s1(oxt_cif, "s1_oxt", binder_chain="A")
            c_oxt = doc_oxt["candidates"][0]
            self.assertEqual(c_oxt["verdicts"]["geometry_verdict"], "FAIL")
            self.assertEqual(c_oxt["verdicts"]["overall_verdict"], "REJECTED")
            g_oxt = c_oxt["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"]
            self.assertFalse(g_oxt["oxt_absent_at_c_terminus"])
            self.assertFalse(g_oxt["passed"])
            self.assertFalse((t / "s1_oxt/passing-candidate.cif").exists())

            # 6) Extreme collapsed closing peptide angle -> REJECTED!
            ang_cif = tv2._write_mmcif(
                t / "ring_bad_angle.cif",
                _make_realistic_ring_atoms("A", n_res=8, closing_bond=1.33, collapse_angle=True),
                struct_conns=[("covale1", "covale", "A", "ALA", 8, "C", "A", "ALA", 1, "N")],
            )
            doc_ang = _run_s1(ang_cif, "s1_bad_angle", binder_chain="A")
            c_ang = doc_ang["candidates"][0]
            self.assertEqual(c_ang["verdicts"]["geometry_verdict"], "FAIL")
            self.assertEqual(c_ang["verdicts"]["overall_verdict"], "REJECTED")
            g_ang = c_ang["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"]
            self.assertFalse(g_ang["angles_valid"])
            self.assertFalse(g_ang["passed"])

            # 7) Extreme collapsed closing CA-CA < 2.2 A -> REJECTED!
            caca_cif = tv2._write_mmcif(
                t / "ring_bad_caca.cif",
                _make_realistic_ring_atoms("A", n_res=8, closing_bond=1.33, collapse_ca_ca=True),
                struct_conns=[("covale1", "covale", "A", "ALA", 8, "C", "A", "ALA", 1, "N")],
            )
            doc_caca = _run_s1(caca_cif, "s1_bad_caca", binder_chain="A")
            c_caca = doc_caca["candidates"][0]
            self.assertEqual(c_caca["verdicts"]["geometry_verdict"], "FAIL")
            self.assertEqual(c_caca["verdicts"]["overall_verdict"], "REJECTED")
            g_caca = c_caca["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"]
            self.assertLess(g_caca["closing_ca_distance_angstrom"], 2.2)
            self.assertFalse(g_caca["passed"])

    def test_05_cofold_eval_v3_evaluation_lineage_distinct_ids_and_metric_specs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cache_dir = tv2._make_fake_boltz_cache(t / "cache")
            target_atoms = tv2._make_target_atoms("A", n_res=20)
            target_cif = tv2._write_mmcif(t / "target.cif", target_atoms)

            # Stage 0: target_prep@3
            prep_out = t / "prep"
            r_prep = tv2._run_py(TARGET_PREP_V3, [
                "--structure", str(target_cif),
                "--target-id", "lineage_target",
                "--target-chains", "A",
                "--hotspots", "A:3,A:4",
                "--forbidden-residues", "A:18",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "10",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--min-hotspot-hits", "1",
                "--min-hotspot-coverage", "0.5",
                "--out", str(prep_out),
            ])
            self.assertEqual(r_prep.returncode, 0, r_prep.stderr)
            ts_path = prep_out / "target-spec.json"
            ec1_path = prep_out / "evaluation-criteria.json"
            ts_sha = _sha256_file(ts_path)
            ec1_sha = _sha256_file(ec1_path)

            # Second criteria on same TargetSpec (adds a pre-observation confidence_gate)
            ec2_doc = json.loads(ec1_path.read_text(encoding="utf-8"))
            ec2_doc["criteria_version"] = "1.2.0-gated"
            ec2_doc["confidence_gates"] = [{
                "metric": "iptm",
                "operator": "ge",
                "threshold": 0.70,
                "scope": "complex",
                "origin": "pi_specified",
                "required": True,
            }]
            tv2._assert_schema_valid(self.validator, ec2_doc)
            ec2_path = t / "evaluation-criteria-v2.json"
            ec2_path.write_text(json.dumps(ec2_doc, indent=2) + "\n", encoding="utf-8")
            ec2_sha = _sha256_file(ec2_path)
            self.assertNotEqual(ec1_sha, ec2_sha)

            # Conformation 1 & Conformation 2 of the SAME canonical macrocycle sequence
            ring_conf1 = _make_realistic_ring_atoms("B", n_res=8, center=(8.0, -3.5, 1.35), closing_bond=1.33)
            ring_conf2 = _make_realistic_ring_atoms("B", n_res=8, center=(8.3, -3.4, 1.45), closing_bond=1.33)
            cif_conf1 = tv2._write_mmcif(
                t / "conf1.cif",
                target_atoms + ring_conf1,
                struct_conns=[("covale1", "covale", "B", "ALA", 8, "C", "B", "ALA", 1, "N")],
            )
            cif_conf2 = tv2._write_mmcif(
                t / "conf2.cif",
                target_atoms + ring_conf2,
                struct_conns=[("covale1", "covale", "B", "ALA", 8, "C", "B", "ALA", 1, "N")],
            )

            # Run Stage 1 on conf1 to get a parent_cohort
            s1_out = t / "s1_conf1"
            r_s1 = tv2._run_py(STAGE1_V3, [
                "--structure", str(cif_conf1),
                "--target-spec", str(ts_path),
                "--controls", str(REAL_CONTROLS),
                "--binder-chain", "B",
                "--bond-min-angstrom", "1.28",
                "--bond-max-angstrom", "1.38",
                "--require-struct-conn", "true",
                "--min-clash-angstrom", "2.0",
                "--forbidden-clearance-angstrom=-1.0",
                "--out", str(s1_out),
            ])
            self.assertEqual(r_s1.returncode, 0, r_s1.stderr)
            pc_path = s1_out / "candidate-cohort.json"
            pc_sha = _sha256_file(pc_path)

            # Mock Boltz-2 outputting raw refolded model WITHOUT _struct_conn
            raw_refold = tv2._write_mmcif(t / "raw_refold.cif", target_atoms + ring_conf1, struct_conns=None)
            raw_refold_sha = _sha256_file(raw_refold)
            mock_b2 = tv2._make_mock_boltz2_bin(
                t / "mock_b2.py",
                raw_refold,
                confidence={"iptm": 0.84, "ptm": 0.89, "complex_plddt": 0.88},
                plddt_len=28,
            )

            def _run_cofold(struct_path: Path, ec_path: Path, out_name: str, pc: Path | None = None) -> dict[str, Any]:
                out_dir = t / out_name
                argv = [
                    "--structure", str(struct_path),
                    "--target-spec", str(ts_path),
                    "--evaluation-criteria", str(ec_path),
                    "--parent-cohort", str(pc) if pc is not None else "",
                    "--boltz-cache", str(cache_dir),
                    "--boltz-bin", str(mock_b2),
                    "--mode", "auto",
                    "--binder-chain", "B",
                    "--seed", "42",
                    "--recycling-steps", "3",
                    "--sampling-steps", "50",
                    "--diffusion-samples", "1",
                    "--out", str(out_dir),
                ]
                res = tv2._run_py(COFOLD_V3, argv)
                self.assertEqual(res.returncode, 0, f"{out_name}: {res.stderr}")
                doc = json.loads((out_dir / "candidate-cohort.json").read_text())
                self.assertEqual(doc["schema"], "gx.candidate_cohort/3")
                tv2._assert_schema_valid(self.validator, doc)
                return doc

            # Run 1: conf1 + ec1 + parent_cohort
            co1 = _run_cofold(s1_out / "passing-candidate.cif", ec1_path, "co_run1", pc=pc_path)
            # Run 2: conf1 + ec2 (different criteria on SAME canonical macrocycle!)
            co2 = _run_cofold(s1_out / "passing-candidate.cif", ec2_path, "co_run2", pc=pc_path)
            # Run 3: conf2 + ec1 (different conformation of SAME canonical macrocycle!)
            co3 = _run_cofold(cif_conf2, ec1_path, "co_run3", pc=None)

            c1, c2, c3 = co1["candidates"][0], co2["candidates"][0], co3["candidates"][0]
            # Same canonical entity key, THREE distinct evaluation_ids!
            self.assertEqual(c1["canonical_entity_key"], c2["canonical_entity_key"])
            self.assertEqual(c1["canonical_entity_key"], c3["canonical_entity_key"])
            self.assertEqual(len({c1["evaluation_id"], c2["evaluation_id"], c3["evaluation_id"]}), 3)

            # Check complete evaluation_lineage fields
            lin1 = c1["evaluation_lineage"]
            self.assertEqual(lin1["stage"], "stage2_cofold")
            self.assertEqual(lin1["parent_cohort_sha256"], pc_sha)
            self.assertEqual(lin1["target_spec_sha256"], ts_sha)
            self.assertEqual(lin1["evaluation_criteria_sha256"], ec1_sha)
            self.assertEqual(lin1["input_structure_sha256"], _sha256_file(s1_out / "passing-candidate.cif"))
            self.assertEqual(lin1["raw_structure_sha256"], raw_refold_sha)
            self.assertNotEqual(lin1["raw_structure_sha256"], lin1["annotated_structure_sha256"])

            self.assertEqual(c2["evaluation_lineage"]["evaluation_criteria_sha256"], ec2_sha)
            self.assertEqual(c3["evaluation_lineage"]["input_structure_sha256"], _sha256_file(cif_conf2))
            self.assertIsNone(c3["evaluation_lineage"]["parent_cohort_sha256"])

            # Verify GX-tagged _struct_conn on refolded-complex.cif and zero raw_model_connectivity laundering
            refolded_text = (t / "co_run1/refolded-complex.cif").read_text(encoding="utf-8")
            self.assertIn("# GX_ADDED_STRUCT_CONN_ANNOTATION", refolded_text)
            self.assertIn("GX_DERIVED_CLOSURE_ANNOTATION", refolded_text)
            self.assertFalse(c1["topology_evidence"]["raw_model_connectivity"]["present"])
            self.assertTrue(c1["topology_evidence"]["gx_added_annotation"]["appended"])
            self.assertFalse(c1["topology_evidence"]["gx_added_annotation"]["counts_as_independent_evidence"])
            self.assertTrue(c1["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"]["passed"])
            self.assertEqual(c1["verdicts"]["overall_verdict"], "PROMOTABLE")

            # Post-refold residual OXT -> geometry_verdict=FAIL, overall_verdict=REJECTED
            raw_refold_oxt = tv2._write_mmcif(
                t / "raw_refold_oxt.cif",
                target_atoms + _make_realistic_ring_atoms("B", n_res=8, center=(8.0, -3.5, 1.35), add_oxt=True),
            )
            mock_b2_oxt = tv2._make_mock_boltz2_bin(t / "mock_b2_oxt.py", raw_refold_oxt, plddt_len=28)
            r_oxt = tv2._run_py(COFOLD_V3, [
                "--structure", str(cif_conf1),
                "--target-spec", str(ts_path),
                "--evaluation-criteria", str(ec1_path),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_b2_oxt),
                "--mode", "auto",
                "--binder-chain", "B",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(t / "co_oxt"),
            ])
            self.assertEqual(r_oxt.returncode, 0, r_oxt.stderr)
            co_oxt = json.loads((t / "co_oxt/candidate-cohort.json").read_text())
            tv2._assert_schema_valid(self.validator, co_oxt)
            self.assertEqual(co_oxt["candidates"][0]["verdicts"]["geometry_verdict"], "FAIL")
            self.assertEqual(co_oxt["candidates"][0]["verdicts"]["overall_verdict"], "REJECTED")
            self.assertFalse(
                co_oxt["candidates"][0]["topology_evidence"]["coordinate_measured_closure"]["chemical_geometry_checks"]["oxt_absent_at_c_terminus"]
            )

            # Verify EVERY metric_spec across target-prep@3, stage1-filter@3, and cofold-eval@3 extracts cleanly!
            for manifest_rel, doc_path in (
                ("org.gx.macrocycle-target-prep/1.2.0/methods/macrocycle-target-prep.json", prep_out / "residue-crosswalk.json"),
                ("org.gx.macrocycle-stage1-filter/1.2.0/methods/macrocycle-stage1-filter.json", s1_out / "candidate-cohort.json"),
                ("org.gx.macrocycle-cofold-eval/1.2.0/methods/macrocycle-boltz2-cofold-eval.json", t / "co_run1/candidate-cohort.json"),
            ):
                m_doc = json.loads((PLUGINS / manifest_rel).read_text())["manifest"]
                target_doc = json.loads(doc_path.read_text())
                out_with_metrics = next(o for o in m_doc["outputs"] if o.get("metric_specs"))
                for m_name, m_spec in out_with_metrics["metric_specs"].items():
                    calc = v621_metrics.calculate(m_spec, target_doc)
                    self.assertIsNotNone(calc["value"], f"{manifest_rel} metric {m_name} returned None")


if __name__ == "__main__":
    unittest.main()
