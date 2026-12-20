"""Wave 3 Macrocycle Overhaul tests: AF2 #1 priority, ColabDesign v2, Eval/Workflow Cards, audit_gx fixes."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import jsonschema

from gx_core import config
from gx_core.capabilities import manifest as cap_manifest
from gx_core.p0 import capability_summary, catalog_index, molecule_adjudication, research, version_routing
from gx_core.persistence import store


WAVE3_METHODS = {
    "af2-macrocycle-cofold-eval@1": ("org.gx.model-af2-macrocycle@1.0.0", 100),
    "colabfold-af2-fold@2": ("org.gx.model-colabfold@1.1.0", 120),
    "protenix-20250630-fold-msa@2": ("org.gx.model-protenix@1.2.1", 75),
    "protenix-20250630-macrocycle-cofold-eval@2": ("org.gx.model-protenix@1.3.1", 75),
    "colabdesign-protein-design@2": ("org.gx.model-colabdesign@2.0.0", 65),
    "colabdesign-macrocycle-design@1": ("org.gx.model-colabdesign@2.0.0", 70),
    "macrocycle-stage1-filter@5": ("org.gx.macrocycle-stage1-filter@1.3.0", 95),
    "eval-macrocycle-profile-freeze@1": ("org.gx.eval-cards.macrocycle@1.0.0", 95),
    "eval-macrocycle-af2-cyclic-refold@1": ("org.gx.eval-cards.macrocycle@1.0.0", 92),
    "eval-macrocycle-orthogonal-consensus@1": ("org.gx.eval-cards.macrocycle@1.0.0", 94),
    "eval-macrocycle-interface-developability@1": ("org.gx.eval-cards.macrocycle@1.0.0", 93),
    "eval-protein-binder-standard@1": ("org.gx.eval-cards.macrocycle@1.0.0", 60),
}

EXPECTED_EVAL_CARDS = {
    "macrocycle-stage1-filter@10",
    "eval-macrocycle-profile-freeze@4",
    "eval-macrocycle-orthogonal-consensus@7",
    "eval-macrocycle-interface-developability@8",
    "eval-protein-binder-standard@5",
}

EXPECTED_WORKFLOW_IDS = {
    "wf-macrocycle-rfpeptides",
    "wf-macrocycle-boltzgen",
    "wf-macrocycle-rfd4",
    "wf-macrocycle-colabdesign",
    "wf-macrocycle-noncanonical",
}


class Wave3MacrocycleOverhaulTests(unittest.TestCase):
    def _open_macrocycle_run(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        goal_text = (
            "设计靶向蛋白质表面的大环肽结合剂，包含 RFpeptides / BoltzGen / RFD4 / ColabDesign 生成、"
            "AF2-cyclic 主复折叠优先验证、Protenix / Boltz-2 / AF3 正交共折叠与评测卡筛选。"
        )
        args = SimpleNamespace(
            command="research", state=state, run_key="wave3-macrocycle-ut", run_id=None,
            goal=goal_text, goal_file=None, goal_config=None, research_effort=None,
            capability=None, input=None, timeout=0,
        )
        with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}):
            started = research.execute(args, state)
        run_id = started["run_id"]
        conn = self.enterContext(closing(store.open_store(state / "gx.db")))
        inputs = json.loads(
            conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
        )["inputs"]
        brief = {"scope": "run", "question": goal_text, "catalog_discovery": {"question": goal_text}}
        return conn, run_id, brief, inputs

    def test_01_all_wave3_plugins_and_playbook_loaded_zero_unavailable(self):
        snap = catalog_index._snapshot(include_archived=True)
        self.assertEqual(snap.unavailable, (), f"Unavailable plugins: {snap.unavailable}")
        by_cap = {m["capability_version"]: m for m in snap.methods}
        for cap, (provider, weight) in WAVE3_METHODS.items():
            self.assertIn(cap, by_cap, f"Missing capability {cap}")
            row = by_cap[cap]
            self.assertEqual(row["provider"], provider)
            self.assertEqual(row.get("selection_weight"), weight, f"Unexpected weight for {cap}")

        # Verify playbook 2.0.0 loaded as a skill with all 5 workflow cards
        playbooks = [s for s in snap.skills if s.get("reference") == "macrocycle-design-playbook@2.0.0"]
        self.assertEqual(len(playbooks), 1)
        pb = playbooks[0]
        self.assertEqual(pb.get("selection_weight"), 90)
        self.assertIn("workflow", pb.get("views", []))
        wf_card = pb.get("workflow_card") or {}
        self.assertEqual(wf_card.get("default_primary_workflow"), "wf-macrocycle-rfd4")
        self.assertEqual(wf_card.get("primary_generator"), "rfd4-macrocycle-design@1")
        self.assertEqual(wf_card.get("primary_refolder"), "af2-macrocycle-cofold-eval@1")
        self.assertEqual(set((wf_card.get("effort_scaling_policy") or {}).keys()), {"quick", "medium", "deep"})
        self.assertEqual(by_cap["rfd4-macrocycle-design@1"].get("selection_weight"), 85)
        self.assertGreater(
            by_cap["rfd4-macrocycle-design@1"]["selection_weight"],
            by_cap["rfpeptides-macrocycle-design@1"]["selection_weight"],
        )
        self.assertGreater(
            by_cap["rfd4-macrocycle-design@1"]["selection_weight"],
            by_cap["colabdesign-macrocycle-design@1"]["selection_weight"],
        )
        wfs = {w["id"]: w for w in wf_card.get("workflows", [])}
        self.assertEqual(set(wfs.keys()), EXPECTED_WORKFLOW_IDS)
        for wf_id, wf in wfs.items():
            self.assertTrue(wf.get("selected_eval_cards"), f"Workflow {wf_id} missing selected_eval_cards")

    def test_02_af2_highest_priority_for_macrocycle_and_general_refolding(self):
        conn, run_id, brief, inputs = self._open_macrocycle_run()

        # Generic macrocycle refold queries must rank AF2-cyclic #1 above Protenix, Boltz-2, AF3
        for q in ("环肽复折叠", "正交復折疊 環肽", "macrocycle refold"):
            res = catalog_index.query(conn, run_id, brief, {"kind": "method", "query": q, "limit": 20}, inputs)
            refs = [item["reference"] for item in res.get("items", [])]
            self.assertTrue(refs, f"No results for {q!r}")
            self.assertEqual(
                refs[0], "af2-macrocycle-cofold-eval@6",
                f"Expected af2-macrocycle-cofold-eval@6 ranked #1 for {q!r}, got top5={refs[:5]}",
            )
            # Check relative order among refolders that appear
            for competitor in (
                "protenix-20250630-macrocycle-cofold-eval@7",
                "macrocycle-boltz2-cofold-eval@9",
                "af3-macrocycle-cofold-eval@4",
                "protenix-macrocycle-cofold-eval@1",
            ):
                if competitor in refs:
                    self.assertLess(
                        refs.index("af2-macrocycle-cofold-eval@6"),
                        refs.index(competitor),
                        f"AF2 should outrank {competitor} for {q!r}: {refs[:10]}",
                    )

        # General protein folding queries must put colabfold-af2-fold default #1 well ahead of Protenix/AF3
        cf_default = version_routing.family_declaration("colabfold-af2-fold")["verified_default"]
        for fq in ("structure prediction fold", "蛋白折叠", "蛋白结构预测", "protein folding"):
            fold_res = catalog_index.query(conn, run_id, brief, {"kind": "method", "query": fq, "limit": 25}, inputs)
            fold_refs = [item["reference"] for item in fold_res.get("items", [])]
            self.assertTrue(fold_refs and fold_refs[0] == cf_default, f"Query {fq!r} top5={fold_refs[:5]}")
            for other in ("protenix-20250630-fold-msa@2", "af3-fold@3", "protenix-v2-fold@2"):
                if other in fold_refs:
                    self.assertLess(
                        fold_refs.index(cf_default),
                        fold_refs.index(other),
                        f"{cf_default} should outrank {other} for {fq!r}: {fold_refs[:10]}",
                    )

        # Generic MSA queries must put colabfold-mmseqs-search@2 #1 far ahead of slow af3-msa-template-search@3
        for mq in ("多序列比對", "多序列比对", "MSA", "protein MSA"):
            msa_res = catalog_index.query(conn, run_id, brief, {"kind": "method", "query": mq, "limit": 15}, inputs)
            msa_refs = [item["reference"] for item in msa_res.get("items", [])]
            self.assertTrue(msa_refs and msa_refs[0] == "colabfold-mmseqs-search@2", f"Query {mq!r} top5={msa_refs[:5]}")
            if "af3-msa-template-search@3" in msa_refs:
                self.assertLess(
                    msa_refs.index("colabfold-mmseqs-search@2"),
                    msa_refs.index("af3-msa-template-search@3"),
                    f"colabfold-mmseqs-search@2 should outrank af3-msa-template-search@3 for {mq!r}: {msa_refs[:8]}",
                )

        # Verify large protein weight advantage of ColabFold + MMseqs2 over AF3
        snap_by_cap = {m["capability_version"]: m for m in catalog_index._snapshot().methods}
        self.assertGreaterEqual(
            snap_by_cap["colabfold-af2-fold@2"]["selection_weight"] - snap_by_cap["af3-fold@3"]["selection_weight"],
            70,
        )
        self.assertGreaterEqual(
            snap_by_cap["colabfold-mmseqs-search@2"]["selection_weight"] - snap_by_cap["af3-msa-template-search@3"]["selection_weight"],
            70,
        )
        self.assertLess(snap_by_cap["af3-msa-template-search@3"]["selection_weight"], 50)
        self.assertLess(snap_by_cap["af3-fold@3"]["selection_weight"], 50)
        self.assertLess(snap_by_cap["af3-macrocycle-cofold-eval@4"]["selection_weight"], 50)

        # Exact model queries must STILL preserve exact-model ranking #1
        for q, expected_first in (
            ("AF3 環肽復折疊", "af3-macrocycle-cofold-eval@4"),
            ("Protenix 20250630 环肽复折叠", "protenix-20250630-macrocycle-cofold-eval@7"),
            ("Boltz2 环肽复折叠", "macrocycle-boltz2-cofold-eval@9"),
        ):
            r = catalog_index.query(conn, run_id, brief, {"kind": "method", "query": q, "limit": 10}, inputs)
            refs = [item["reference"] for item in r.get("items", [])]
            self.assertIn(expected_first, refs[:3], f"Exact query {q!r} missed {expected_first} in top3={refs[:3]}")

        # capability_summary._score_row must score AF2 (weight 100) ahead of AF3 (weight 65)
        af2_score = capability_summary._score_row({
            "reference": "af2-macrocycle-cofold-eval@1", "status": "selectable",
            "selection_weight": 100, "views": ["model", "evaluation"],
            "environment_readiness": {"state": "ready"},
        }, ())
        af3_score = capability_summary._score_row({
            "reference": "af3-macrocycle-cofold-eval@2", "status": "selectable",
            "selection_weight": 65, "views": ["model", "evaluation"],
            "environment_readiness": {"state": "ready"},
        }, ())
        self.assertLess(af2_score, af3_score)

    def test_03_colabdesign_v2_discovered_in_macrocycle_and_protein_design(self):
        snap = catalog_index._snapshot()
        by_cap = {m["capability_version"]: m for m in snap.methods}
        cd_mc = by_cap["colabdesign-macrocycle-design@3"]
        self.assertIn("macrocycle_design", cd_mc["collections"])
        self.assertIn("protein_design", cd_mc["collections"])
        cd_prot = by_cap["colabdesign-protein-design@2"]
        self.assertIn("protein_design", cd_prot["collections"])
        self.assertGreater(cd_prot["selection_weight"], by_cap["colabdesign-af2-design@1"].get("selection_weight", 50))

        conn, run_id, brief, inputs = self._open_macrocycle_run()
        for q in ("ColabDesign 环肽", "AfCycDesign"):
            r = catalog_index.query(conn, run_id, brief, {"kind": "method", "query": q, "limit": 10}, inputs)
            refs = [item["reference"] for item in r.get("items", [])]
            self.assertTrue(refs and refs[0] == "colabdesign-macrocycle-design@3", f"Query {q!r} top5={refs[:5]}")

    def test_04_eval_cards_and_workflow_cards_views(self):
        conn, run_id, brief, inputs = self._open_macrocycle_run()

        eval_res = catalog_index.query(conn, run_id, brief, {"kind": "all", "view": "evaluation", "limit": 100}, inputs)
        eval_refs = {item["reference"] for item in eval_res.get("items", [])}
        self.assertTrue(
            EXPECTED_EVAL_CARDS.issubset(eval_refs),
            f"Missing eval cards in view=evaluation: {sorted(EXPECTED_EVAL_CARDS - eval_refs)}",
        )
        # Detail inspection returns structured eval_card payload (archived @1 still inspectable by exact pin)
        ec2 = catalog_index.query(conn, run_id, brief, {"reference": "eval-macrocycle-af2-cyclic-refold@1"}, inputs)
        self.assertIsInstance(ec2.get("eval_card"), dict)
        self.assertEqual(ec2["eval_card"].get("id"), "eval-macrocycle-af2-cyclic-refold@1")
        self.assertEqual(ec2["eval_card"].get("stage"), "stage2a")

        wf_res = catalog_index.query(conn, run_id, brief, {"kind": "all", "view": "workflow", "limit": 100}, inputs)
        wf_refs = {item["reference"] for item in wf_res.get("items", [])}
        self.assertIn("macrocycle-design-playbook@2.3.0", wf_refs)
        pb_detail = catalog_index.query(conn, run_id, brief, {"reference": "macrocycle-design-playbook@2.3.0"}, inputs)
        self.assertIsInstance(pb_detail.get("workflow_card"), dict)
        self.assertEqual(len(pb_detail["workflow_card"].get("workflows", [])), 5)
        self.assertEqual(pb_detail.get("version_status"), "verified_default")

    def test_05_adjudication_cross_target_stage1_conflict_and_anti_circular(self):
        schema_path = config.HARNESS_ROOT / "contracts" / "science_io.schema.json"
        root_schema = json.loads(schema_path.read_text())
        validator = jsonschema.Draft202012Validator(
            {"$ref": "#/$defs/MoleculeAdjudication", "$defs": root_schema["$defs"]}
        )

        def _rec(key, eid, job_id, stage, disp, cap, target_sha, conf_sha="c" * 64):
            overall = "PROMOTABLE" if disp in ("PROMOTABLE", "STAGE1_PASSED") else disp
            return {
                "canonical_entity_key": key,
                "evaluation_id": eid,
                "job_id": job_id,
                "stage": stage,
                "disposition": disp,
                "overall_verdict": overall,
                "capability": cap,
                "capability_version": "1",
                "member_id": "m0",
                "input_structure_artifact_ref": "art:s0",
                "parent_cohort_artifact_ref": "art:p0",
                "evaluation_criteria_artifact_ref": "art:ec0",
                "target_spec_artifact_ref": "art:ts0",
                "input_structure_sha256": conf_sha,
                "parent_cohort_sha256": "d" * 64,
                "conformer_structure_sha256": conf_sha,
                "evaluation_criteria_sha256": "e" * 64,
                "target_spec_sha256": target_sha,
                "site_contact_verdict": "PASS",
                "pose_preservation_verdict": "PASS",
                "geometry_verdict": "PASS",
                "verdicts": {"overall_verdict": overall},
                "parent_identity_verified": True,
                "pre_frozen_policy": "unanimous_pass",
            }

        # Case A: cross-target collision -> must be divergent, never silently promotable
        res_target = molecule_adjudication.adjudicate(
            [
                _rec("head_tail:ACDEFGH", "eval_t1", "job-1", "stage2", "PROMOTABLE", "af2-macrocycle-cofold-eval", "a" * 64),
                _rec("head_tail:ACDEFGH", "eval_t2", "job-2", "stage2", "PROMOTABLE", "protenix-20250630-macrocycle-cofold-eval", "b" * 64),
            ],
            generated_keys=["head_tail:ACDEFGH"],
        )
        validator.validate(res_target)
        self.assertEqual(res_target["unique_molecules"][0]["bucket"], "divergent")

        # Case B: Stage-1 REJECTED vs Stage-2 PROMOTABLE -> divergent
        res_s1 = molecule_adjudication.adjudicate(
            [
                _rec("head_tail:ACDEFGH", "eval_s1", "job-s1", "stage1", "REJECTED", "macrocycle-stage1-filter", "a" * 64),
                _rec("head_tail:ACDEFGH", "eval_s2", "job-s2", "stage2", "PROMOTABLE", "af2-macrocycle-cofold-eval", "a" * 64),
            ],
            generated_keys=["head_tail:ACDEFGH"],
        )
        validator.validate(res_s1)
        self.assertEqual(res_s1["unique_molecules"][0]["bucket"], "divergent")

        # Case C: Anti-circular validation (AF2-only on AF2-family parent -> insufficient_evidence;
        # adding independent non-AF2 orthogonal PROMOTABLE -> promotable)
        af2_only = molecule_adjudication.adjudicate(
            [
                _rec("head_tail:GKLMPQR", "eval_af2_holdout", "job-af2", "stage2", "PROMOTABLE", "af2-macrocycle-cofold-eval", "a" * 64),
            ],
            generated_keys=["head_tail:GKLMPQR"],
            non_orthogonal_eval_ids={"eval_af2_holdout"},
        )
        validator.validate(af2_only)
        self.assertEqual(af2_only["unique_molecules"][0]["bucket"], "insufficient_evidence")

        with_ortho = molecule_adjudication.adjudicate(
            [
                _rec("head_tail:GKLMPQR", "eval_af2_holdout", "job-af2", "stage2", "PROMOTABLE", "af2-macrocycle-cofold-eval", "a" * 64),
                _rec("head_tail:GKLMPQR", "eval_protenix", "job-ptx", "stage2", "PROMOTABLE", "protenix-20250630-macrocycle-cofold-eval", "a" * 64),
            ],
            generated_keys=["head_tail:GKLMPQR"],
            non_orthogonal_eval_ids={"eval_af2_holdout"},
        )
        validator.validate(with_ortho)
        self.assertEqual(with_ortho["unique_molecules"][0]["bucket"], "promotable")

    def test_06_collection_parity_and_env_allowlist(self):
        self.assertIn("NUMPY_MADVISE_HUGEPAGE", cap_manifest.LAUNCH_ENV_ALLOWED)
        limits = json.loads((config.CONFIG_DIR / "limits.json").read_text())
        allowed_gpu_scopes = set(limits["switches"]["gpu_jobs"]["scope"])
        plugins_root = config.HARNESS_ROOT / "plugins" / "installed"
        for rel in (
            "org.gx.model-af2-macrocycle/1.0.0",
            "org.gx.model-colabfold/1.1.0",
            "org.gx.model-protenix/1.2.1",
            "org.gx.model-protenix/1.3.1",
            "org.gx.model-colabdesign/2.0.0",
        ):
            for mf in (plugins_root / rel / "methods").glob("*.json"):
                doc = json.loads(mf.read_text())
                gpu = (doc.get("manifest") or {}).get("resources", {}).get("gpu")
                if isinstance(gpu, dict):
                    self.assertIn(
                        gpu.get("scope"), allowed_gpu_scopes,
                        f"{mf.name} declares disallowed gpu.scope={gpu.get('scope')!r}",
                    )
        from gx_core.p0 import capability_views
        wp = json.loads((config.CONFIG_DIR / "workflow_packages.json").read_text())
        ssa = json.loads((config.CONFIG_DIR / "science_site_access.json").read_text())
        self.assertEqual(ssa.get("schema"), capability_views.SITE_ACCESS_V2_SCHEMA)
        default_cols, effective, _ = capability_views.resolve_site_collections()
        for coll in ("macrocycle_design", "fold_orthogonal", "protein_design"):
            self.assertIn(coll, default_cols)
            self.assertNotIn(coll, ssa, f"gx.site_access/2 must not duplicate collection mirror {coll}")
            self.assertEqual(
                wp["research_method_collections"][coll],
                effective[coll],
                f"Resolved collection mismatch against workflow_packages.json for {coll}",
            )

    def test_07_pending_v6_nodes_with_list_inputs_does_not_crash(self):
        conn, run_id, _, _ = self._open_macrocycle_run()
        conn.execute("PRAGMA foreign_keys=OFF")
        # Insert a minimal pending job + pending v6_node with list-typed inputs (audit B:P2-06)
        conn.execute(
            "INSERT INTO jobs(job_id, run_id, task_id, capability_id, capability_version, status, "
            "idempotency_key, submit_intent_json, input_manifest_ref, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "job-pending-b206", run_id, "task-b206", "af2-macrocycle-cofold-eval", "1", "QUEUED",
                "idem-b206", "{}", "art:manifest-b206", "2026-12-02T00:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "node-b206", run_id, "br-b206", 1, "art:dec-b206",
                json.dumps({"capability": "af2-macrocycle-cofold-eval@1", "inputs": ["art:missing-list-input"]}),
                "op-b206", "PENDING",
            ),
        )
        conn.commit()
        rep = molecule_adjudication.report(conn, run_id)
        self.assertIsInstance(rep, dict)
        self.assertIn("node-b206", rep["unmapped_unexecuted_jobs"])


if __name__ == "__main__":
    unittest.main()
