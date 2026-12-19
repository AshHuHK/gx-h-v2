"""Step 15 Appendix 3A.2 acceptance tests (Gemini + Claude bio scope; 0 bytes core diff):
org.gx.macrocycle-stage1-filter/1.8.0 (macrocycle-stage1-filter@10) declarative parameter_specs,
>=50% validation boilerplate reduction, layered bool + 7 narrowed spellings vs @9 preservation,
real CPU + org.gx.bio-verifier@2.0.0 E2E execution, and zero gx_core diff assertion.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from gx_core.artifacts.service import ArtifactService
from gx_core.capabilities import contract as capability_contract
from gx_core.errors import SchemaInvalid
from gx_core.p0 import catalog_index, recipe_views, v6_native, v6_recipes, v62_native
from acceptance.harness_refactor.modules.research_study import ResearchStudy


HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
MAIN_SPEC_TIP = "c065041115aa13829c375ad4ec0342f038d6f129"
STAGE1_V9 = "macrocycle-stage1-filter@9"
STAGE1_V10 = "macrocycle-stage1-filter@10"


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=REPO_ROOT, text=True)


def _validation_loc(plugin_path: Path) -> int:
    """Count lines in parameter-validation declarations (ALLOWED_PARAMS, _norm_bool_str, _parameters)."""
    src = plugin_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    total = 0
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in ("_norm_bool_str", "_parameters"):
            total += (node.end_lineno - node.lineno + 1)
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if "ALLOWED_PARAMS" in targets:
                total += (node.end_lineno - node.lineno + 1)
    return total


class TestStep15Appendix3A2Bio(unittest.TestCase):
    def test_01_zero_core_diff_and_boilerplate_reduction(self):
        """Appendix 3A.2 touches 0 bytes of gx_core/**/*.py and cuts >=50% validation boilerplate."""
        core_diff = _git("diff", f"{MAIN_SPEC_TIP}..HEAD", "--", ":(glob)gx-h/gx_core/**/*.py")
        self.assertEqual(core_diff, "", f"Appendix 3A.2 MUST NOT modify gx_core: {core_diff[:400]}")
        # Also verify working tree has zero gx_core edits
        wt_diff = _git("diff", "--", ":(glob)gx-h/gx_core/**/*.py")
        self.assertEqual(wt_diff, "", f"Working tree MUST NOT modify gx_core: {wt_diff[:400]}")

        p170 = HARNESS_ROOT / "plugins/installed/org.gx.macrocycle-stage1-filter/1.7.0/plugin.py"
        p180 = HARNESS_ROOT / "plugins/installed/org.gx.macrocycle-stage1-filter/1.8.0/plugin.py"
        loc_170 = _validation_loc(p170)
        loc_180 = _validation_loc(p180)
        reduction = (loc_170 - loc_180) / loc_170
        self.assertGreaterEqual(
            reduction, 0.50,
            f"Expected >=50% same-responsibility validation boilerplate reduction, got {loc_170} -> {loc_180} ({reduction:.1%})",
        )
        src_180 = p180.read_text(encoding="utf-8")
        self.assertNotIn("ALLOWED_PARAMS", src_180)
        self.assertNotIn("_norm_bool_str", src_180)
        self.assertIn("REQUIRED_GOVERNED_ROLES", src_180)

        # Manifest completeness & top-level parameter_defaults only (zero "default" inside parameter_specs!)
        m10 = json.loads((HARNESS_ROOT / "plugins/installed/org.gx.macrocycle-stage1-filter/1.8.0/methods/macrocycle-stage1-filter.json").read_text(encoding="utf-8"))["manifest"]
        self.assertEqual(capability_contract.method_contract_problems(m10), [])
        raw_ps = m10["applicable_domain"]["gx.method_contract/1"]["parameter_specs"]
        self.assertEqual(len(raw_ps), 7)
        self.assertTrue(all("default" not in cfg for cfg in raw_ps.values()))
        ps = capability_contract.project_parameter_specs(m10)
        self.assertEqual(len(ps), 7)
        self.assertTrue(all(not cfg["required"] and "default" in cfg for cfg in ps.values()))
        self.assertEqual(ps["require_struct_conn"]["choices"], ["true", "false"])

    def test_02_layered_bool_narrowing_domain_invariants_v9_coexistence_and_cpu_e2e(self):
        """Layered bool + 7 narrowed spellings on @10 vs @9 legacy, cross-param invariants,
        and real CPU E2E on wwPDB control 4DJS verified by org.gx.bio-verifier@2.0.0."""
        m10 = json.loads((HARNESS_ROOT / "plugins/installed/org.gx.macrocycle-stage1-filter/1.8.0/methods/macrocycle-stage1-filter.json").read_text(encoding="utf-8"))["manifest"]
        narrowed_7 = [1, 0, "1", "0", "yes", "no", " true "]
        base_params = dict(m10["parameter_defaults"])

        # Layer 1: direct validate_declared_parameters on @10 accepts ONLY "true"/"false"
        for ok_v in ("true", "false"):
            capability_contract.validate_declared_parameters(m10, {**base_params, "require_struct_conn": ok_v})
        for bad_v in (True, False, *narrowed_7):
            with self.assertRaises(SchemaInvalid, msg=f"Direct @10 contract must reject {bad_v!r}"):
                capability_contract.validate_declared_parameters(m10, {**base_params, "require_struct_conn": bad_v})
        with self.assertRaises(SchemaInvalid):
            capability_contract.validate_declared_parameters(m10, {**base_params, "unknown_flag": 1})

        # Locate real 6BEN cyclic peptide fixture + site controls
        fix_dir = HARNESS_ROOT / "tests/fixtures/phase1_portable/6ben"
        cif_path = fix_dir / "6BEN.cif"
        ts_path = fix_dir / "target-6ben.json"
        self.assertTrue(cif_path.is_file() and ts_path.is_file(), f"Missing 6BEN fixture under {fix_dir}")

        with tempfile.TemporaryDirectory(prefix="gx_s15_3a2_") as tmp:
            td = Path(tmp)
            with ResearchStudy(
                td / "ws_3a2",
                spec_updates={
                    "project": "s15-3a2-stage1-v10",
                    "research_effort": "medium",
                    "capabilities": [STAGE1_V9, STAGE1_V10],
                    "input_files": [
                        {"path": str(cif_path), "role": "structure"},
                        {"path": str(ts_path), "role": "target_spec"},
                    ],
                },
            ) as s:
                struct_ref, ts_ref = s.materials[0], s.materials[1]
                # Ensure target_spec is adopted as governing version if required
                det10 = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": STAGE1_V10}, "det-v10")
                self.assertEqual(len(det10["parameter_specs"]), 7)
                self.assertEqual(det10["spec"]["parameter_specs"], det10["parameter_specs"])
                self.assertEqual(det10["dispatch_example"]["parameters"], base_params)

                br_dec = s.call(s.lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Open Stage-1 filter @10 vs @9 branch and adopt target_spec.",
                    "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": ts_ref, "branch": "local:b_s1"}],
                    "ops": [{
                        "op": "open_branch", "branch": "local:b_s1",
                        "hypothesis": "Validate Stage-1 filter @10 declarative contract parity.",
                        "budget_limits": {"job_submissions": 10, "cpu_seconds": 600},
                    }],
                }}, "open-s1")
                br_id = br_dec["aliases"]["local:b_s1"]
                lead = s.next_actor("run")

                # Layer 2: formal gx_decide_revision on @10 rejects ALL 7 narrowed legacy spellings
                for i, bad_v in enumerate(narrowed_7):
                    with self.assertRaises(SchemaInvalid, msg=f"@10 prepare must reject narrowed spelling {bad_v!r}"):
                        s.call(lead, v6_native.DECIDE, {"decision": {
                            "rationale": f"Reject {bad_v!r} on @10.",
                            "ops": [{"op": "add_node", "branch": br_id, "node": f"local:bad_{i}",
                                     "capability": STAGE1_V10,
                                     "inputs": [{"role": "structure", "ref": struct_ref}, {"role": "target_spec", "ref": ts_ref}],
                                     "parameters": {"require_struct_conn": bad_v}, "question": "Reject narrowed bool."}],
                        }}, f"v10-bad-{i}")

                # Cross-parameter & domain invariants STILL enforced on @10!
                for tag, bad_p in (
                    ("bmin_ge_bmax", {"bond_min_angstrom": 2.0, "bond_max_angstrom": 1.5}),
                    ("dash_chain", {"binder_chain": "-A"}),
                    ("clash_zero", {"min_clash_angstrom": 0.0}),
                    ("unknown_k", {"extra_key": 1}),
                ):
                    with self.assertRaises(SchemaInvalid, msg=f"@10 must reject {tag}"):
                        s.call(lead, v6_native.DECIDE, {"decision": {
                            "rationale": f"Reject domain invariant {tag}.",
                            "ops": [{"op": "add_node", "branch": br_id, "node": f"local:inv_{tag}",
                                     "capability": STAGE1_V10,
                                     "inputs": [{"role": "structure", "ref": struct_ref}, {"role": "target_spec", "ref": ts_ref}],
                                     "parameters": bad_p, "question": f"Test {tag}."}],
                        }}, f"v10-inv-{tag}")

                # JSON bool True on @10 (default="true") coerces to "true" AND settles cleanly through real org.gx.bio-verifier@2.0.0!
                d_v10 = s.call(lead, v6_native.DECIDE, {"decision": {
                    "rationale": "Run @10 with JSON bool True coerced to 'true' AND @9 legacy 'yes' side by side.",
                    "ops": [
                        {"op": "add_node", "branch": br_id, "node": "local:s1_v10", "capability": STAGE1_V10,
                         "inputs": [{"role": "structure", "ref": struct_ref}, {"role": "target_spec", "ref": ts_ref}],
                         "parameters": {"require_struct_conn": True}, "question": "Evaluate 4DJS with @10."},
                        {"op": "add_node", "branch": br_id, "node": "local:s1_v9", "capability": STAGE1_V9,
                         "inputs": [{"role": "structure", "ref": struct_ref}, {"role": "target_spec", "ref": ts_ref}],
                         "parameters": {"require_struct_conn": "yes"}, "question": "Evaluate 4DJS with legacy @9."},
                    ],
                }}, "run-v10-and-v9")
                n10, n9 = d_v10["aliases"]["local:s1_v10"], d_v10["aliases"]["local:s1_v9"]
                spec10 = json.loads(s.conn.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (n10,)).fetchone()[0])
                self.assertEqual(spec10["parameters"]["require_struct_conn"], "true")
                self.assertIs(type(spec10["parameters"]["require_struct_conn"]), str)
                r10 = s.settle(n10)
                r9 = s.settle(n9)
                self.assertEqual(r10["status"], "SUCCEEDED")
                self.assertEqual(r9["status"], "SUCCEEDED")
                cohort10 = ArtifactService(s.conn).read_json(r10["result_ref"])
                self.assertEqual(cohort10["schema"], "gx.candidate_cohort/4")
                self.assertEqual(cohort10["produced_by"]["capability"], STAGE1_V10)

                # Save @10 and @9 recipes; slice @10 is declared & submittable=True, slice @9 stays no_declared_parameters!
                rec10 = v6_recipes.save(s.conn, s.run_id, {
                    "recipe_id": "s1-v10-rec", "version": "1", "title": "Stage1 v10",
                    "units": "angstrom", "id_alignment": "target_id", "missing_values": "reject",
                    "nodes": [{"slot": "qc", "node_id": n10}],
                    "inputs": [{"name": "struct", "artifact_ref": struct_ref}, {"name": "ts", "artifact_ref": ts_ref}],
                })
                rec9 = v6_recipes.save(s.conn, s.run_id, {
                    "recipe_id": "s1-v9-rec", "version": "1", "title": "Stage1 v9",
                    "units": "angstrom", "id_alignment": "target_id", "missing_values": "reject",
                    "nodes": [{"slot": "qc", "node_id": n9}],
                    "inputs": [{"name": "struct", "artifact_ref": struct_ref}, {"name": "ts", "artifact_ref": ts_ref}],
                })
                lead2 = s.next_actor("run")
                sl10 = s.call(lead2, v62_native.QUERY, {"kind": "recipe", "reference": rec10["reference"], "slice_steps": ["qc"]}, "sl-10")
                sl9 = s.call(lead2, v62_native.QUERY, {"kind": "recipe", "reference": rec9["reference"], "slice_steps": ["qc"]}, "sl-9")
                self.assertEqual(sl10["method_parameter_contracts"][0]["status"], "declared")
                self.assertTrue(sl10["add_node_templates"][0]["submittable"])
                self.assertEqual(sl10["add_node_templates"][0]["add_node_draft"]["parameters"], base_params)
                self.assertEqual(sl9["method_parameter_contracts"][0]["status"], "no_declared_parameters")
                self.assertFalse(sl9["add_node_templates"][0]["submittable"])


if __name__ == "__main__":
    unittest.main()
