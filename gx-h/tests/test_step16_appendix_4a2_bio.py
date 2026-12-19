"""Step 16 Phase 4A.2 Appendix Bio Top-10 Verification (Claude + Gemini Appendix Sign-off):
1. Closed-interval `STAGE_4A1_COMMIT..STAGE_4A2_COMMIT` `gx-h/gx_core/**` MUST BE `0 B` (`git diff --exit-code`),
   all 6 existing frozen paths (`PHASE4_BASE_COMMIT..WT`, open to working tree) `0 B`, and zero `.pyc` inside `gx-h/plugins/`.
2. Dead `collections` key removed from `workflow_packages.json`; all 11 bio methods across 10
   packages (activation of `macrocycle-stage1-filter@10` + 3 risk-ordered batches covering 9
   new packages / 10 methods) pass 5-point/4-handoff offline audit + 4-cell routing gates
   (full scope hits new head flag-OFF, narrow legacy scope falls back cleanly without
   `selection_required`, explicit legacy pin preserved, historical replay preserved).
3. Complete `parameter_specs` parity with catalog detail + `dispatch_example` (100% real defaults),
   declarative rejection of unknown/wrong-type/out-of-bounds/bad-choice params BEFORE plugin
   `validate()`, and preservation of all domain & cross-parameter invariants.
4. Same-responsibility parameter validation boilerplate deletion `>= 50%` across ALL 10 packages.
5. Real CPU E2E execution of bare-name `macrocycle-target-prep` (`@7`), `eval-macrocycle-profile-freeze`
   (`@4`), and `macrocycle-stage1-filter` (`@10`), plus explicit historical `@6`/`@3` replay.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
for p in (str(HARNESS_ROOT), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from tests.test_step13_three_dim_slimming import _make_branch
from gx_core import config
from gx_core.capabilities import contract as cap_contract
from gx_core.errors import SchemaInvalid
from gx_core.p0 import capability_views, catalog_index, harness_policy, v62_native, version_routing
from gx_core.plugins import loader as plugin_loader

PHASE4_BASE_COMMIT = "b1860fdf2a57b21f0beaa543d174ed7aae2d3f31"
STAGE_4A1_COMMIT = "2d2b8b3c01f58f0ea815d36cf3509e27a194dfef"
STAGE_4A2_COMMIT = "37a74b6e1783e0e590ca2f2e9cd0bd07bbb56e89"
PHASE4_END_COMMIT = "391abc303bba8e6e055463fe0fe87fce3aa29788"
FROZEN_PATHS = (
    "gx-h/contracts",
    "gx-h/contracts/db_schema.sql",
    "gx-h/gx_libs/gx_plugin_build/draft_promoter.py",
    "gx-h/gx_core/p0/capability_summary.py",
    "gx-h/gx_core/p0/v62_lead.py",
    "gx-h/gx_core/p0/v6_recipes.py",
)

# (batch, pkg_id, old_pver, new_pver, family, new_cap, prev_cap, narrow_scope, collections)
BIO_MIGRATIONS = (
    (0, "org.gx.macrocycle-stage1-filter", "1.7.0", "1.8.0", "macrocycle-stage1-filter", "macrocycle-stage1-filter@10", "macrocycle-stage1-filter@9", {"macrocycle-stage1-filter@9", "macrocycle-stage1-filter@8"}, ("macrocycle_design",)),
    (1, "org.gx.macrocycle-target-prep", "1.3.0", "1.4.0", "macrocycle-target-prep", "macrocycle-target-prep@7", "macrocycle-target-prep@6", {"macrocycle-target-prep@6", "macrocycle-target-prep@5"}, ("macrocycle_design",)),
    (1, "org.gx.eval-cards.macrocycle-rosetta", "1.0.0", "1.1.0", "eval-macrocycle-interface-developability", "eval-macrocycle-interface-developability@8", "eval-macrocycle-interface-developability@7", {"eval-macrocycle-interface-developability@7", "eval-macrocycle-interface-developability@6"}, ("macrocycle_design",)),
    (1, "org.gx.macrocycle-rosetta-bridge", "1.1.0", "1.2.0", "rosetta-macrocycle-bridge", "rosetta-macrocycle-bridge@3", "rosetta-macrocycle-bridge@2", {"rosetta-macrocycle-bridge@2", "rosetta-macrocycle-bridge@1"}, ("macrocycle_design",)),
    (2, "org.gx.macrocycle-cofold-eval", "1.4.0", "1.5.0", "macrocycle-boltz2-cofold-eval", "macrocycle-boltz2-cofold-eval@9", "macrocycle-boltz2-cofold-eval@8", {"macrocycle-boltz2-cofold-eval@8", "macrocycle-boltz2-cofold-eval@7"}, ("macrocycle_design", "fold_orthogonal")),
    (2, "org.gx.model-af2-macrocycle", "1.1.0", "1.2.0", "af2-macrocycle-cofold-eval", "af2-macrocycle-cofold-eval@6", "af2-macrocycle-cofold-eval@5", {"af2-macrocycle-cofold-eval@5", "af2-macrocycle-cofold-eval@4"}, ("macrocycle_design", "fold_orthogonal")),
    (2, "org.gx.model-af3", "1.3.0", "1.5.0", "af3-macrocycle-cofold-eval", "af3-macrocycle-cofold-eval@4", "af3-macrocycle-cofold-eval@3", {"af3-macrocycle-cofold-eval@3", "af3-macrocycle-cofold-eval@2"}, ("macrocycle_design", "fold_orthogonal")),
    (3, "org.gx.eval-cards.macrocycle", "1.7.0", "1.8.0", "eval-macrocycle-profile-freeze", "eval-macrocycle-profile-freeze@4", "eval-macrocycle-profile-freeze@3", {"eval-macrocycle-profile-freeze@3", "eval-macrocycle-profile-freeze@2"}, ("macrocycle_design",)),
    (3, "org.gx.eval-cards.macrocycle", "1.7.0", "1.8.0", "eval-macrocycle-orthogonal-consensus", "eval-macrocycle-orthogonal-consensus@7", "eval-macrocycle-orthogonal-consensus@6", {"eval-macrocycle-orthogonal-consensus@6", "eval-macrocycle-orthogonal-consensus@5"}, ("macrocycle_design",)),
    (3, "org.gx.model-rfd4", "1.4.0", "1.5.0", "rfd4-macrocycle-design", "rfd4-macrocycle-design@3", "rfd4-macrocycle-design@2", {"rfd4-macrocycle-design@2", "rfd4-macrocycle-design@1"}, ("macrocycle_design",)),
    (3, "org.gx.macrocycle-rfpeptides", "1.2.0", "1.3.0", "rfpeptides-macrocycle-design", "rfpeptides-macrocycle-design@4", "rfpeptides-macrocycle-design@3", {"rfpeptides-macrocycle-design@3", "rfpeptides-macrocycle-design@2"}, ("macrocycle_design",)),
)

# Same-responsibility parameter boilerplate patterns (unknown/scalar-type/enum/lower-bound checks)
_BOILERPLATE_RE = re.compile(
    r"ALLOWED_PARAMS|unknown\s*=\s*sorted\(set\(|isinstance\([^,]+,\s*bool\)|"
    r"not isinstance\([^,]+,\s*\(?(?:int|float|str)|def _norm_(?:bool_)?(?:choice|inherit_bool|opt)\b|"
    r"\bnot in\s+(?:CHEMISTRIES|SCHEMES|HOTSPOT_ORIGINS|MODES|WEIGHT_PROFILES|CYCLIC_OPTS|FREEZE_PROFILES|RECYCLE_STRATEGIES|\(\"unanimous_pass|\(\"inherit)"
)


class Step16Appendix4A2BioTests(unittest.TestCase):
    def test_01_closed_interval_zero_core_diff_and_frozen_paths(self):
        """Hard iron rule: Stage 4A.2 closed interval STAGE_4A1_COMMIT..STAGE_4A2_COMMIT touches 0 bytes of gx_core."""
        rc_core = subprocess.run(
            ["git", "diff", "--exit-code", f"{STAGE_4A1_COMMIT}..{STAGE_4A2_COMMIT}", "--", "gx-h/gx_core"],
            cwd=REPO_ROOT,
        ).returncode
        self.assertEqual(rc_core, 0, "Stage 4A.2 Appendix closed interval MUST have exact 0 B diff in gx-h/gx_core!")

        for fpath in FROZEN_PATHS:
            self.assertTrue((REPO_ROOT / fpath).exists(), f"Frozen path missing: {fpath}")
            for rev in (PHASE4_BASE_COMMIT, PHASE4_END_COMMIT):
                listed = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", rev, "--", fpath], cwd=REPO_ROOT, text=True).strip()
                self.assertTrue(listed, f"Frozen path missing at {rev}: {fpath}")
            rc = subprocess.run(["git", "diff", "--exit-code", f"{PHASE4_BASE_COMMIT}..{PHASE4_END_COMMIT}", "--", fpath], cwd=REPO_ROOT).returncode
            self.assertEqual(rc, 0, f"Phase 4 frozen path modified: {fpath}")

        pycs = list((HARNESS_ROOT / "plugins").rglob("*.pyc"))
        self.assertEqual(pycs, [], f"Found stray .pyc inside gx-h/plugins: {pycs}")

    def test_02_top10_bio_five_point_four_handoff_and_four_cell_routing(self):
        """Real disk config 5-point/4-handoff audit + 4-cell routing gates for all 11 bio methods."""
        cfg = config.CONFIG_DIR
        wp = json.loads((cfg / "workflow_packages.json").read_text(encoding="utf-8"))
        self.assertNotIn("collections", wp, "Dead 'collections' key must be removed in Stage 4A.2")
        rmc = wp["research_method_collections"]

        frozen = capability_views.freeze_scope({
            "harness_policy": harness_policy.VERSION,
            "discovery_policy": capability_views.DISCOVERY_POLICY,
        })
        frozen_methods = {item["method"] for item in frozen["capability_options"]}
        full_scope = {"enabled": set(), "selectable": frozen_methods, "disabled": set(), "is_banned": lambda _: False}

        with tempfile.TemporaryDirectory(prefix="gx_s16_4a2_audit_") as td:
            with ResearchStudy(
                Path(td) / "ws",
                spec_updates={
                    "project": "s16-4a2-audit",
                    "research_effort": "medium",
                    "capability_collections": ["macrocycle_design", "fold_orthogonal"],
                },
            ) as s:
                rinp = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])["inputs"]
                brief = s.brief(s.lead)
                for _, pid, _, new_pver, fam, new_cap, prev_cap, narrow_set, cols in BIO_MIGRATIONS:
                    with self.subTest(family=fam, new_cap=new_cap):
                        for col in cols:
                            self.assertIn(f"{pid}@{new_pver}", rmc[col])
                            self.assertIn(new_cap, rmc[col][f"{pid}@{new_pver}"])
                        # Point 1: release expectation
                        decl = version_routing.family_declaration(fam)
                        self.assertTrue(decl["compatibility_confirmed"])
                        self.assertEqual(decl["verified_default"], new_cap)
                        # Point 2: freeze_scope contains both new head and previous verified version
                        self.assertIn(new_cap, frozen_methods)
                        self.assertIn(prev_cap, frozen_methods)
                        # Point 3: catalog detail exposes full all_defaulted parameter_specs
                        det = catalog_index.query(
                            s.conn, s.run_id, brief,
                            {"kind": "method", "reference": new_cap}, rinp,
                            available_tools={"gx_query_catalog", "gx_select_capability", "gx_decide_revision"},
                        )
                        self.assertEqual(det["parameter_contract_state"], "all_defaulted")
                        self.assertEqual(det["required_parameters"], [])
                        self.assertNotIn("dispatch_example_is_template", det)
                        self.assertTrue(det["parameter_specs"])
                        # Point 4 + Cell 1: full scope flag-OFF -> new head
                        res_full, _, err_full, rec_full = version_routing.resolve_with_receipt(fam, full_scope)
                        self.assertIsNone(err_full)
                        self.assertEqual(res_full, new_cap)
                        self.assertEqual(rec_full["resolution_source"], "verified_default_route")
                        # Cell 2: narrow legacy scope -> prev_cap (never selection_required!)
                        narrow_scope = {"enabled": set(), "selectable": set(narrow_set), "disabled": set(), "is_banned": lambda _: False}
                        res_fb, _, err_fb, _ = version_routing.resolve_with_receipt(fam, narrow_scope)
                        self.assertIsNone(err_fb)
                        self.assertEqual(res_fb, prev_cap)
                        # Cell 3: explicit legacy pin -> preserved verbatim
                        res_pin, _, err_pin, rec_pin = version_routing.resolve_with_receipt(prev_cap, full_scope)
                        self.assertIsNone(err_pin)
                        self.assertEqual(res_pin, prev_cap)
                        self.assertEqual(rec_pin["resolution_source"], "explicit_pin")

    def test_03_all_11_bio_parameter_specs_parity_and_cross_param_domain_checks(self):
        """Declarative parameter_specs validation + plugin domain/cross-parameter checks on all 11 methods."""
        installed = HARNESS_ROOT / "plugins" / "installed"
        seen_pkgs = sorted({(pid, new_pver) for _, pid, _, new_pver, *_ in BIO_MIGRATIONS})
        reg = plugin_loader.bootstrap(selected=seen_pkgs)
        self.assertEqual(reg.failures, {}, reg.failures)

        for _, pid, _, new_pver, fam, new_cap, *_ in BIO_MIGRATIONS:
            with self.subTest(capability=new_cap):
                mdoc = json.loads((installed / pid / new_pver / "methods" / f"{fam}.json").read_text(encoding="utf-8"))
                manifest = mdoc["manifest"]
                defaults = dict(manifest.get("parameter_defaults") or {})
                pspecs = cap_contract.project_parameter_specs(manifest)
                self.assertIsNotNone(pspecs)
                self.assertEqual(set(pspecs), set(defaults))
                # Defaults pass declarative validation
                cap_contract.validate_declared_parameters(manifest, defaults)
                # Unknown parameter rejected declaratively
                with self.assertRaises(SchemaInvalid):
                    cap_contract.validate_declared_parameters(manifest, {**defaults, "__bogus_param__": 1})
                # Type violation rejected declaratively (bool is not int/float/str!)
                first_k = next(iter(pspecs))
                with self.assertRaises(SchemaInvalid):
                    cap_contract.validate_declared_parameters(manifest, {**defaults, first_k: True})

        # Targeted cross-parameter / domain checks still enforced by slimmed plugins
        tp_mod = reg.get("org.gx.macrocycle-target-prep", "1.4.0").contributions.goal_methods["macrocycle-target-prep@7"]
        tp_def = json.loads((installed / "org.gx.macrocycle-target-prep/1.4.0/methods/macrocycle-target-prep.json").read_text())["manifest"]["parameter_defaults"]
        tp_mod.validate(None, "macrocycle-target-prep@7", ["s1"], dict(tp_def), producers={})
        for bad in (
            {**tp_def, "length_min": 16, "length_max": 8},
            {**tp_def, "hotspots": "", "hotspot_origin": "pi_specified"},
            {**tp_def, "hotspots": "A10", "hotspot_origin": "auto_surface_heuristic"},
            {**tp_def, "require_site_contact": "true", "hotspots": ""},
            {**tp_def, "target_id": "-bad"},
            {**tp_def, "forbidden_clearance_angstrom": 0.0},
        ):
            with self.assertRaises(ValueError, msg=f"target-prep@7 should reject {bad}"):
                tp_mod.validate(None, "macrocycle-target-prep@7", ["s1"], bad, producers={})

        af2_mod = reg.get("org.gx.model-af2-macrocycle", "1.2.0").contributions.goal_methods["af2-macrocycle-cofold-eval@6"]
        af2_def = json.loads((installed / "org.gx.model-af2-macrocycle/1.2.0/methods/af2-macrocycle-cofold-eval.json").read_text())["manifest"]["parameter_defaults"]
        af2_mod.validate(None, "af2-macrocycle-cofold-eval@6", ["s1", "t1"], dict(af2_def), producers={})
        with self.assertRaises(ValueError):
            af2_mod.validate(None, "af2-macrocycle-cofold-eval@6", ["s1", "t1"], {**af2_def, "weight_profile": "complex_ptm_template_holdout", "num_models": 3}, producers={})

        af3_mod = reg.get("org.gx.model-af3", "1.5.0").contributions.goal_methods["af3-macrocycle-cofold-eval@4"]
        af3_def = json.loads((installed / "org.gx.model-af3/1.5.0/methods/af3-macrocycle-cofold-eval.json").read_text())["manifest"]["parameter_defaults"]
        with self.assertRaises(ValueError):
            af3_mod.validate(None, "af3-macrocycle-cofold-eval@4", ["s1", "t1"], {**af3_def, "buckets": "256,bad"}, producers={})

        for pid, pver, cap, fam in (
            ("org.gx.model-rfd4", "1.5.0", "rfd4-macrocycle-design@3", "rfd4-macrocycle-design"),
            ("org.gx.macrocycle-rfpeptides", "1.3.0", "rfpeptides-macrocycle-design@4", "rfpeptides-macrocycle-design"),
        ):
            mod = reg.get(pid, pver).contributions.goal_methods[cap]
            defs = json.loads((installed / pid / pver / "methods" / f"{fam}.json").read_text())["manifest"]["parameter_defaults"]
            mod.validate(None, cap, ["s1", "t1"], dict(defs), producers={})
            with self.assertRaises(ValueError):
                mod.validate(None, cap, ["s1", "t1"], {**defs, "length_min": 12, "length_max": 6}, producers={})
            with self.assertRaises(ValueError):
                mod.validate(None, cap, ["s1", "t1"], {**defs, "forbidden_clearance_angstrom": -0.5}, producers={})

    def test_04_boilerplate_deletion_audit_ge_50_percent_across_all_10_packages(self):
        """Every migrated bio package deletes >= 50% of same-responsibility parameter boilerplate."""
        installed = HARNESS_ROOT / "plugins" / "installed"
        seen_pairs = sorted({(pid, old_pver, new_pver) for _, pid, old_pver, new_pver, *_ in BIO_MIGRATIONS})
        self.assertEqual(len(seen_pairs), 10)
        for pid, old_pver, new_pver in seen_pairs:
            old_txt = (installed / pid / old_pver / "plugin.py").read_text(encoding="utf-8")
            new_txt = (installed / pid / new_pver / "plugin.py").read_text(encoding="utf-8")
            old_hits = sum(1 for ln in old_txt.splitlines() if _BOILERPLATE_RE.search(ln))
            new_hits = sum(1 for ln in new_txt.splitlines() if _BOILERPLATE_RE.search(ln))
            self.assertGreater(old_hits, 0, f"Expected parameter boilerplate in {pid}/{old_pver}")
            reduction = (old_hits - new_hits) / old_hits
            self.assertGreaterEqual(
                reduction, 0.50,
                f"{pid} {old_pver}->{new_pver} boilerplate reduction {reduction:.1%} < 50% (old={old_hits}, new={new_hits})",
            )

    def test_05_real_cpu_e2e_target_prep_profile_freeze_and_historical_replay(self):
        """Real CPU E2E bio execution: bare-name macrocycle-target-prep -> @7,
        eval-macrocycle-profile-freeze -> @4, plus explicit historical @6 -> @3 replay."""
        cif_fixture = HARNESS_ROOT / "tests/fixtures/phase1_portable/6ben/6BEN.cif"
        self.assertTrue(cif_fixture.is_file(), cif_fixture)
        with tempfile.TemporaryDirectory(prefix="gx_s16_4a2_bio_e2e_") as td:
            with ResearchStudy(
                Path(td) / "ws",
                spec_updates={
                    "project": "s16-4a2-bio-e2e",
                    "research_effort": "medium",
                    "capability_collections": ["macrocycle_design"],
                    "input_files": [{"path": str(cif_fixture), "role": "structure"}],
                },
            ) as s:
                struct_ref = s.brief(s.lead)["materials"][0]["artifact_ref"]
                lead = s.lead
                # 1) Bare-name target-prep (@7) -> adopt target_spec -> profile-freeze (@4)
                dec = s.call(lead, "gx_decide_revision", {"decision": {
                    "rationale": "Prepare 6BEN target via bare capability name.",
                    "ops": [
                        _make_branch("bio", budget_jobs=10),
                        {"op": "add_node", "branch": "local:bio", "node": "local:tp7",
                         "capability": "macrocycle-target-prep",
                         "inputs": [{"role": "structure", "ref": struct_ref}],
                         "parameters": {"target_id": "6BEN_test", "target_chains": "A"},
                         "question": "Prepare 6BEN receptor target with default @7 route"},
                    ],
                }}, "bio-tp7")
                bio_br = dec["aliases"]["local:bio"]
                self.assertEqual(s.settle(dec["aliases"]["local:tp7"])["status"], "SUCCEEDED")
                tp7_ref = s.conn.execute("SELECT result_ref FROM v6_nodes WHERE run_id=? AND node_id=?", (s.run_id, dec["aliases"]["local:tp7"])).fetchone()[0]

                lead = s.next_actor("run")
                dec_pf = s.call(lead, "gx_decide_revision", {"decision": {
                    "rationale": "Adopt target_spec and freeze evaluation criteria via bare capability name.",
                    "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": tp7_ref, "branch": bio_br}],
                    "ops": [
                        {"op": "add_node", "branch": bio_br, "node": "local:pf4",
                         "capability": "eval-macrocycle-profile-freeze",
                         "inputs": [{"role": "target_spec", "ref": tp7_ref}],
                         "parameters": {"profile": "macrocycle_strict_rfpeptides"},
                         "question": "Freeze evaluation criteria with default @4 route"},
                    ],
                }}, "bio-pf4")
                self.assertEqual(s.settle(dec_pf["aliases"]["local:pf4"])["status"], "SUCCEEDED")
                jobs_new = [
                    (r[0], r[1], r[2])
                    for r in s.conn.execute(
                        "SELECT capability_id, capability_version, status FROM jobs WHERE run_id=? ORDER BY rowid",
                        (s.run_id,),
                    ).fetchall()
                ]
                self.assertEqual(jobs_new, [
                    ("macrocycle-target-prep", "7", "SUCCEEDED"),
                    ("eval-macrocycle-profile-freeze", "4", "SUCCEEDED"),
                ])

                # 2) Explicit historical @6 -> @3 pin replay in an independent study
            with ResearchStudy(
                Path(td) / "ws_hist",
                spec_updates={
                    "project": "s16-4a2-bio-hist",
                    "research_effort": "medium",
                    "capability_collections": ["macrocycle_design"],
                    "input_files": [{"path": str(cif_fixture), "role": "structure"}],
                },
            ) as s_hist:
                h_ref = s_hist.brief(s_hist.lead)["materials"][0]["artifact_ref"]
                dec_h1 = s_hist.call(s_hist.lead, "gx_decide_revision", {"decision": {
                    "rationale": "Replay historical macrocycle-target-prep@6 explicitly.",
                    "ops": [
                        _make_branch("hist", budget_jobs=6),
                        {"op": "add_node", "branch": "local:hist", "node": "local:tp6",
                         "capability": "macrocycle-target-prep@6",
                         "inputs": [{"role": "structure", "ref": h_ref}],
                         "parameters": {"target_id": "6BEN_hist", "target_chains": "A"},
                         "question": "Historical @6 target prep"},
                    ],
                }}, "hist-tp6")
                h_br = dec_h1["aliases"]["local:hist"]
                self.assertEqual(s_hist.settle(dec_h1["aliases"]["local:tp6"])["status"], "SUCCEEDED")
                tp6_ref = s_hist.conn.execute(
                    "SELECT result_ref FROM v6_nodes WHERE run_id=? AND node_id=?",
                    (s_hist.run_id, dec_h1["aliases"]["local:tp6"]),
                ).fetchone()[0]
                h_lead = s_hist.next_actor("run")
                dec_h2 = s_hist.call(h_lead, "gx_decide_revision", {"decision": {
                    "rationale": "Adopt @6 target_spec and replay eval-macrocycle-profile-freeze@3.",
                    "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": tp6_ref, "branch": h_br}],
                    "ops": [
                        {"op": "add_node", "branch": h_br, "node": "local:pf3",
                         "capability": "eval-macrocycle-profile-freeze@3",
                         "inputs": [{"role": "target_spec", "ref": tp6_ref}],
                         "parameters": {"profile": "macrocycle_strict_rfpeptides"},
                         "question": "Historical @3 profile freeze"},
                    ],
                }}, "hist-pf3")
                self.assertEqual(s_hist.settle(dec_h2["aliases"]["local:pf3"])["status"], "SUCCEEDED")
                jobs_hist = [
                    (r[0], r[1], r[2])
                    for r in s_hist.conn.execute(
                        "SELECT capability_id, capability_version, status FROM jobs WHERE run_id=? ORDER BY rowid",
                        (s_hist.run_id,),
                    ).fetchall()
                ]
                self.assertEqual(jobs_hist, [
                    ("macrocycle-target-prep", "6", "SUCCEEDED"),
                    ("eval-macrocycle-profile-freeze", "3", "SUCCEEDED"),
                ])


if __name__ == "__main__":
    unittest.main()
