"""Minimal deterministic reproduction tests for GX Track 2.2 Batch 2.

Covers all Batch 2 fixes:
1. Mode A routing separation between inherited capability ceiling and actual task purpose
   ("整理文献、无需计算" 3-field delegation routes to OAuth science_analysis, not Kimi compute_design).
2. Two-generation minimal idempotency key compatibility (pre-Track-2.1 keyless retry reserves 0 extra
   budget instead of 7+6=13; explicit-key same-param retry avoids false IdempotencyConflict).
3. Active native subagent fallback guard blocking duplicate paid GX fallback while the same
   delegation's native child is still active, while preserving Lead's freedom to launch a second
   independent review (isolated / distinct operation_key / after child completion).
4. ToolPrior extraction & store divergence preservation (two manuals with opposite findings on the
   same method version both survive and coexist) and retracted-state preservation on resubmission.
5. Catalog receipt returning BOTH verified dedicated and verified generic hints through the real
   transactional `gx_query_catalog` path, with exposure `displayed_to_seat` logged strictly from the
   actual receipt returned to the model.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import budgets
from gx_core.domain import ids
from gx_core.errors import IdempotencyConflict, ScopeDenied
from gx_core.hostobs import host_policy
from gx_core.p0 import (
    cross_run_rsi,
    pools,
    profiles,
    v62_native,
)
from gx_core.persistence import store

from .test_wave2_brain_autonomy import _open_wave25_study


def _set_run_mode_a(conn, run_id: str, state_dir: Path) -> None:
    env = {
        **os.environ,
        "KIMI_API_KEY": "sk-test-key-00000000000000000000",
        "GX_KIMI_BASE_URL": "https://api.kimi.com/coding/v1",
    }
    with patch.dict(os.environ, env, clear=True):
        with profiles.selection_scope(brain_mode="mode-a", state_dir=state_dir):
            doc, digest, host = host_policy.p0_host()
    with store.transaction(conn, transaction_owner="Test", operation="set_mode_a", run_id=run_id) as tx:
        tx.execute(
            "UPDATE runs SET agent_policy_json=?, agent_policy_sha256=?, host_json=? WHERE run_id=?",
            (ids.canonical_json(doc), digest, ids.canonical_json(host), run_id),
        )


class Track22Batch2Tests(unittest.TestCase):
    def test_01_mode_a_readonly_literature_delegation_routes_to_oauth_not_kimi(self):
        """In mode-a, a 3-field delegation for read-only literature analysis routes to OAuth
        science_analysis even when the Run grants CPU/compute capabilities inherited as a ceiling."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "modea_lit"
            note = Path(tmp) / "lit_notes.md"
            note.write_text("# Literature Notes\nMechanism comparison across enzyme variants.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as study:
                _set_run_mode_a(study.conn, study.run_id, Path(tmp) / "state")
                txt_ref = study.materials[0]

                # Read-only literature 3-field delegation omitting capabilities inherits fixture-grid@1
                # as its permission ceiling, yet routes to OAuth science_analysis (NOT Kimi!).
                lit_open = study.call(
                    study.lead,
                    v62_native.OPEN,
                    {
                        "question": "整理相关文献与机制背景，无需计算",
                        "expected_output": "带出处的文献整理摘要表",
                        "input_refs": [txt_ref],
                    },
                    "open-modea-lit",
                )
                self.assertIn("fixture-grid@1", lit_open["effective_grant"]["capabilities"])
                self.assertEqual(lit_open["seat_spec"]["seat_category"], "science_analysis")
                self.assertEqual(lit_open["seat_spec"]["pool_id"], pools.OAUTH_POOL)
                self.assertEqual(lit_open["seat_spec"]["model_provider"], "openai")

                # Contrast: a 3-field delegation whose actual work purpose IS compute routes to Kimi compute_design.
                comp_open = study.call(
                    study.lead,
                    v62_native.OPEN,
                    {
                        "question": "运行 fixture-grid@1 计算并筛选候选参数组合",
                        "expected_output": "计算结果矩阵与最优组合",
                        "input_refs": [txt_ref],
                    },
                    "open-modea-comp",
                )
                self.assertEqual(comp_open["seat_spec"]["seat_category"], "compute_design")
                self.assertEqual(comp_open["seat_spec"]["pool_id"], pools.KIMI_POOL)
                self.assertEqual(comp_open["seat_spec"]["model_provider"], "kimi")

                # Direct classify_seat_category check: inherited ceiling with requested_seat_category='science_analysis'
                # is NOT overridden to compute_design by inherited GPU methods.
                cat_inherited = pools.classify_seat_category(
                    scope="module:m1",
                    module_id="ad_hoc",
                    capabilities=["macrocycle-boltzgen-generate@1", "enzyme-epistasis-review@2"],
                    capability_cards=[{"capability_version": "macrocycle-boltzgen-generate@1", "cost_class": "gpu"}],
                    tools=["gx_decide_revision", "gx_submit_module_report"],
                    requested_seat_category="science_analysis",
                    capabilities_inherited=True,
                    focus="整理 Boltz2 相关文献与机制，无需计算",
                    expected_delivery="文献摘要",
                )
                self.assertEqual(cat_inherited, "science_analysis")

    def test_02_two_gen_idempotency_compat_zero_double_reserve_and_no_false_conflict(self):
        """Legacy pre-Track-2.1 3-field delegations (hashed with capabilities:[]) replay cleanly after
        upgrade: (a) keyless retry reserves 0 extra budget (stays 1 module, no 7+6=13 double reserve);
        (b) explicit-key retry avoids false IdempotencyConflict; (c) changed content still conflicts."""
        study = _open_wave25_study(self)
        _, txt_ref = study.materials[0], study.materials[1]
        lead = study.lead
        parent_budget_ref = budgets.budget_for(study.conn, run_id=study.run_id)

        # (a) Open a keyless 3-field delegation, then rewrite its stored open_key & auto_minimal_caller_sha256
        # to exact pre-Track-2.1 (Gen 1) format (`"capabilities": []` instead of `"capabilities_omitted": True`).
        keyless_args = {
            "question": "汇总输入实验条件并列出缺失字段",
            "expected_output": "实验条件清单",
            "input_refs": [txt_ref],
        }
        first_open = study.call(lead, v62_native.OPEN, keyless_args, "open-legacy-keyless-1")
        mid1 = first_open["module_instance_id"]
        task_meta = study.conn.execute(
            "SELECT goal_version FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
            (study.run_id, lead.task_id),
        ).fetchone()
        legacy_static = {
            "module_id": first_open["module_id"],
            "module_version": first_open["module_version"],
            "focus": keyless_args["question"],
            "expected_delivery": keyless_args["expected_output"],
            "input_refs": sorted(keyless_args["input_refs"]),
            "capabilities": [],
        }
        legacy_sha = ids.sha256_of_obj(legacy_static)
        legacy_key = "auto-mod-" + ids.sha256_of_obj(
            [study.run_id, task_meta["goal_version"], lead.task_id, legacy_sha]
        )[:24]
        self.assertNotEqual(legacy_key, first_open["operation_key"])
        legacy_receipt = {
            **first_open,
            "operation_key": legacy_key,
            "auto_minimal_caller_sha256": legacy_sha,
        }
        with store.transaction(study.conn, transaction_owner="Test", operation="rewrite_gen1_keyless", run_id=study.run_id) as tx:
            tx.execute(
                "UPDATE v62_modules SET open_key=?, receipt_json=? WHERE module_instance_id=?",
                (legacy_key, store._j(legacy_receipt), mid1),
            )

        reserved_before = dict(budgets.state(study.conn, parent_budget_ref)["reserved"])
        mod_count_before = study.conn.execute(
            "SELECT COUNT(*) FROM v62_modules WHERE run_id=?", (study.run_id,)
        ).fetchone()[0]

        # Retry exact same keyless 3-field call with a new call_id (simulating retry after upgrade)
        replayed = study.call(lead, v62_native.OPEN, keyless_args, "open-legacy-keyless-retry")
        self.assertEqual(replayed["module_instance_id"], mid1)
        self.assertEqual(
            study.conn.execute("SELECT COUNT(*) FROM v62_modules WHERE run_id=?", (study.run_id,)).fetchone()[0],
            mod_count_before,
        )
        self.assertEqual(dict(budgets.state(study.conn, parent_budget_ref)["reserved"]), reserved_before)

        # (b) Explicit operation_key Gen 1 record -> same-param retry must replay without IdempotencyConflict
        explicit_args = {
            "operation_key": "exp-legacy-key-01",
            "question": "核查样本映射与命名规则",
            "expected_output": "命名核查表",
            "input_refs": [txt_ref],
        }
        exp_open = study.call(lead, v62_native.OPEN, explicit_args, "open-legacy-exp-1")
        mid2 = exp_open["module_instance_id"]
        exp_legacy_static = {
            "module_id": exp_open["module_id"],
            "module_version": exp_open["module_version"],
            "focus": explicit_args["question"],
            "expected_delivery": explicit_args["expected_output"],
            "input_refs": sorted(explicit_args["input_refs"]),
            "capabilities": [],
        }
        exp_legacy_sha = ids.sha256_of_obj(exp_legacy_static)
        exp_legacy_receipt = {**exp_open, "auto_minimal_caller_sha256": exp_legacy_sha}
        with store.transaction(study.conn, transaction_owner="Test", operation="rewrite_gen1_exp", run_id=study.run_id) as tx:
            tx.execute(
                "UPDATE v62_modules SET receipt_json=? WHERE module_instance_id=?",
                (store._j(exp_legacy_receipt), mid2),
            )

        replayed_exp = study.call(lead, v62_native.OPEN, explicit_args, "open-legacy-exp-retry")
        self.assertEqual(replayed_exp["module_instance_id"], mid2)

        # (c) Explicit operation_key with genuinely different content must still raise IdempotencyConflict
        with self.assertRaises(IdempotencyConflict):
            study.call(
                lead,
                v62_native.OPEN,
                {**explicit_args, "question": "完全不同的研究问题"},
                "open-legacy-exp-conflict",
            )

    def test_03_active_native_subagent_blocks_duplicate_paid_fallback_while_preserving_independent_review(self):
        """While a native subagent for the same delegation is still active, switching to a keyless paid
        GX fallback seat is refused (0 duplicate modules/budget); Lead retains freedom to open an
        independent review (isolated or explicit operation_key) or a new consultation after completion."""
        study = _open_wave25_study(self)
        _, txt_ref = study.materials[0], study.materials[1]
        lead = study.lead
        parent_budget_ref = budgets.budget_for(study.conn, run_id=study.run_id)

        # Simulate an active native subagent spawned by Run Lead (e.g. wait timed out while still running)
        child_tid = "thr_native_active_1"
        with store.transaction(study.conn, transaction_owner="Test", operation="seed_active_native", run_id=study.run_id) as tx:
            tx.execute(
                "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified,awaiting_turn) "
                "VALUES(?,?,?,?,?,1,1)",
                (child_tid, study.run_id, lead.thread, lead.thread, lead.turn),
            )

        reserved_before = dict(budgets.state(study.conn, parent_budget_ref)["reserved"])
        fallback_args = {
            "question": "核查对照参数和字段格式",
            "expected_output": "字段格式核对结果",
            "input_refs": [txt_ref],
            "consultation_kind": "consultation",
        }
        # (a) Keyless consultation fallback is blocked while native child is active
        with self.assertRaises(ScopeDenied) as ctx:
            study.call(lead, v62_native.OPEN, fallback_args, "fallback-while-active")
        self.assertEqual(ctx.exception.details.get("reason"), "native_subagent_still_active")
        self.assertEqual(
            study.conn.execute("SELECT COUNT(*) FROM v62_modules WHERE run_id=?", (study.run_id,)).fetchone()[0],
            0,
        )
        self.assertEqual(dict(budgets.state(study.conn, parent_budget_ref)["reserved"]), reserved_before)

        # (b) Lead's intentional independent second review on the same question is ALLOWED:
        #     (i) isolated blind review
        indep_iso = study.call(
            lead,
            v62_native.OPEN,
            {
                "question": "核查对照参数和字段格式",
                "expected_output": "独立盲评核对结果",
                "input_refs": [txt_ref],
                "communication": "isolated",
            },
            "indep-review-isolated",
        )
        self.assertTrue(indep_iso["module_instance_id"].startswith("module_"))

        #     (ii) explicit distinct operation_key for an independent review
        indep_key = study.call(
            lead,
            v62_native.OPEN,
            {
                **fallback_args,
                "operation_key": "independent-second-review-01",
            },
            "indep-review-explicit-key",
        )
        self.assertNotEqual(indep_key["module_instance_id"], indep_iso["module_instance_id"])

        # (c) Once the native child reaches terminal state, even a plain keyless consultation succeeds
        with store.transaction(study.conn, transaction_owner="Test", operation="finish_native_child", run_id=study.run_id) as tx:
            tx.execute(
                "INSERT INTO p0_native_child_usage(child_id,turn_id,owner_turn,prior_tokens,total_tokens,terminal) "
                "VALUES(?,?,?,100,250,1)",
                (child_tid, "turn_child_done_1", lead.turn),
            )
            tx.execute(
                "UPDATE p0_native_child_meters SET awaiting_turn=0 WHERE child_id=?",
                (child_tid,),
            )

        after_done = study.call(lead, v62_native.OPEN, fallback_args, "fallback-after-native-done")
        self.assertTrue(after_done["module_instance_id"].startswith("module_"))

    def test_04_toolprior_two_manuals_divergence_and_retracted_preservation(self):
        """(a) Two manuals with opposite opinions on the same method version in one consultation report
        both survive extraction and coexist in site_rsi.db; (b) retracting an experience is never
        overwritten back to pending_verification/shadow/active by idempotent resubmission."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "two_manuals"
            site_db = Path(tmp) / "site_rsi.db"
            man_a_path = Path(tmp) / "manual_a.md"
            man_b_path = Path(tmp) / "manual_b.md"
            man_a_path.write_text("# Manual A\nfixture-grid@1 performs best with strict mode enabled.\n", encoding="utf-8")
            man_b_path.write_text("# Manual B\nfixture-grid@1 fails under strict mode on sparse panels; disable strict mode.\n", encoding="utf-8")

            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [
                        {"path": str(man_a_path), "role": "material"},
                        {"path": str(man_b_path), "role": "material"},
                    ],
                    "feature_flags": {
                        "enable_cross_run_rsi": True,
                        "rsi_mode": "shadow",
                        "site_rsi_db_path": str(site_db),
                    },
                },
            ) as study:
                man_a_ref, man_b_ref = study.materials[0], study.materials[1]
                c_open = study.call(
                    study.lead,
                    v62_native.OPEN,
                    {
                        "question": "比较两份手册对 fixture-grid@1 的用法差异",
                        "expected_output": "手册对比",
                        "input_refs": [man_a_ref, man_b_ref],
                        "consultation_kind": "consultation",
                    },
                    "open-consult-2manuals",
                )
                c_seat = study.bind(c_open["task_id"])
                study.call(c_seat, "gx_read_artifact", {"ref": man_a_ref}, "read-a")
                study.call(c_seat, "gx_read_artifact", {"ref": man_b_ref}, "read-b")
                rep = study.call(
                    c_seat,
                    v62_native.REPORT,
                    {
                        "operation_key": "rep-two-manuals",
                        "status": "COMPLETE",
                        "findings": [
                            {
                                "text": "Manual A recommends enabling strict mode for fixture-grid@1.",
                                "source_refs": [man_a_ref],
                            },
                            {
                                "text": "Manual B warns against strict mode for fixture-grid@1 on sparse panels.",
                                "source_refs": [man_b_ref],
                            },
                        ],
                        "artifact_refs": [man_a_ref, man_b_ref],
                        "gaps": [],
                        "next_steps": ["Keep both manual findings distinct."],
                    },
                    "submit-two-manuals",
                )

                rsi = cross_run_rsi.SiteRsiStore(site_db)
                priors = rsi.list_tool_priors(capability_version="fixture-grid@1", include_unverified=True)
                self.assertEqual(len(priors), 2)
                bodies = {p["hint_body"] for p in priors}
                self.assertTrue(any("Manual A recommends" in b for b in bodies))
                self.assertTrue(any("Manual B warns against" in b for b in bodies))
                self.assertEqual(len({p["identity"]["provenance_key"] for p in priors}), 2)

                # (b) Retract Manual A prior, then resubmit both via extract_experience (unverified -> pending_verification)
                # and via re-running record_priors_from_consultation_report. Retracted status MUST be preserved!
                prior_a = next(p for p in priors if "Manual A" in p["hint_body"])
                prior_b = next(p for p in priors if "Manual B" in p["hint_body"])
                ret = rsi.retract_experience(
                    experience_id=prior_a["experience_id"],
                    experience_version=prior_a["experience_version"],
                    reason="superseded_by_erratum",
                )
                self.assertEqual(ret["status"], "retracted")

                resub_pending = rsi.extract_experience(
                    experience_id=prior_a["experience_id"],
                    experience_version=prior_a["experience_version"],
                    kind="ToolPrior",
                    capability_id="fixture-grid",
                    capability_version="fixture-grid@1",
                    handoff_edge=None,
                    applicability=prior_a["applicability"],
                    hint_title=prior_a["hint_title"],
                    hint_body=prior_a["hint_body"],
                    source_run_id=prior_a["source_run_id"],
                    source_failed_job_id=c_open["module_instance_id"],
                    source_recovery_job_id=rep["report_ref"],
                    explicit_retry_link_verified=False,
                    chain_integrity_verified=False,
                    verifier_explanation=f"consultation_report:{rep['report_ref']}",
                    provenance={
                        "cited_source_refs": prior_a["provenance"].get("cited_source_refs"),
                        "finding_digest": prior_a["provenance"].get("finding_digest"),
                    },
                )
                self.assertEqual(resub_pending["status"], "retracted")
                self.assertTrue(resub_pending.get("preserved_retracted"))

                # Re-running consultation extraction on the same report must also keep prior_a retracted
                cross_run_rsi.record_priors_from_consultation_report(
                    study.conn,
                    study.run_id,
                    module_instance_id=c_open["module_instance_id"],
                    report_ref=rep["report_ref"],
                    site_db_path=site_db,
                )
                sconn = cross_run_rsi._connect_site_db(site_db, create=False)
                try:
                    st_a = sconn.execute(
                        "SELECT status, retract_reason FROM rsi_experiences WHERE experience_id=?",
                        (prior_a["experience_id"],),
                    ).fetchone()
                    st_b = sconn.execute(
                        "SELECT status FROM rsi_experiences WHERE experience_id=?",
                        (prior_b["experience_id"],),
                    ).fetchone()
                finally:
                    sconn.close()
                self.assertEqual(st_a["status"], "retracted")
                self.assertEqual(st_a["retract_reason"], "superseded_by_erratum")
                self.assertEqual(st_b["status"], "shadow")

    def test_05_catalog_receipt_returns_verified_dedicated_plus_general_hints_and_truthful_exposure_logging(self):
        """Through the real transactional gx_query_catalog path, when BOTH a verified dedicated hint
        (matching target_spec input conditions) and a verified general hint exist for a method, the
        receipt returns BOTH hints and records displayed_to_seat=1 strictly from the returned receipt."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "catalog_ded_gen"
            site_db = Path(tmp) / "site_rsi.db"
            tspec_path = Path(tmp) / "target_spec.json"
            tspec_path.write_text(
                json.dumps(
                    {
                        "schema": "gx.target_spec/2",
                        "entities": [
                            {"id": "rec_A", "role": "receptor", "chain": "A"},
                            {"id": "pep_B", "role": "binder", "chain": "B"},
                        ],
                        "design_constraints": {"fixed_receptor": True},
                    }
                ),
                encoding="utf-8",
            )

            rsi = cross_run_rsi.SiteRsiStore(site_db)
            controls = {"positive": True, "boundary": True, "legitimate_heterogeneous": True}
            # 1) Verified DEDICATED hint (requires has_target_spec + fixed_receptor)
            ded = rsi.extract_experience(
                experience_id="tp_dedicated_fixed_rec",
                experience_version=1,
                kind="ToolPrior",
                capability_id="fixture-grid",
                capability_version="fixture-grid@1",
                handoff_edge=None,
                applicability={"has_target_spec": True, "fixed_receptor": True},
                hint_title="Dedicated fixed-receptor guidance",
                hint_body="With fixed_receptor target_spec, pin receptor chain A before invoking fixture-grid@1.",
                source_run_id="gxr_hist_ded",
                source_recovery_job_id="gxj_hist_ded",
                explicit_retry_link_verified=True,
                chain_integrity_verified=True,
                controls_verified=controls,
                requested_status="active",
                provenance={"source_label": "verified_dedicated_run"},
            )
            # 2) Verified GENERAL hint (empty applicability {})
            gen = rsi.extract_experience(
                experience_id="tp_general_grid",
                experience_version=1,
                kind="ToolPrior",
                capability_id="fixture-grid",
                capability_version="fixture-grid@1",
                handoff_edge=None,
                applicability={},
                hint_title="General grid guidance",
                hint_body="Always inspect grid summary units on fixture-grid@1 outputs.",
                source_run_id="gxr_hist_gen",
                source_recovery_job_id="gxj_hist_gen",
                explicit_retry_link_verified=True,
                chain_integrity_verified=True,
                controls_verified=controls,
                requested_status="active",
                provenance={"source_label": "verified_general_run"},
            )
            self.assertEqual(ded["status"], "active")
            self.assertEqual(gen["status"], "active")

            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(tspec_path), "role": "target_spec"}],
                    "feature_flags": {
                        "enable_cross_run_rsi": True,
                        "rsi_mode": "on",
                        "site_rsi_db_path": str(site_db),
                    },
                },
            ) as study:
                # Query through the real transactional v6_native entry
                receipt = study.call(
                    study.lead,
                    v62_native.QUERY,
                    {"kind": "method", "reference": "fixture-grid@1"},
                    "q-ded-and-gen",
                )
                self.assertIn("rsi_hints", receipt)
                returned_ids = [h["experience_id"] for h in receipt["rsi_hints"]]
                # Dedicated hint MUST NOT be dropped by an in-transaction generic-only lookup!
                self.assertEqual(returned_ids, ["tp_dedicated_fixed_rec", "tp_general_grid"])
                # Write and query share unified identity fields (provenance_key, applicability, experience_version)
                self.assertEqual(receipt["rsi_hints"][0]["identity"], ded["identity"])
                self.assertEqual(receipt["rsi_hints"][1]["identity"], gen["identity"])

                # Exposure table strictly records displayed_to_seat=1 for the 2 actually returned hints
                sconn = cross_run_rsi._connect_site_db(site_db, create=False)
                try:
                    exp_rows = sconn.execute(
                        "SELECT experience_id, displayed_to_seat FROM rsi_exposures WHERE run_id=? ORDER BY experience_id",
                        (study.run_id,),
                    ).fetchall()
                finally:
                    sconn.close()
                self.assertEqual(
                    [(r["experience_id"], int(r["displayed_to_seat"])) for r in exp_rows],
                    [("tp_dedicated_fixed_rec", 1), ("tp_general_grid", 1)],
                )

                # A failed/unauthorized catalog query MUST NOT log phantom displayed_to_seat=1 records
                with self.assertRaises(ScopeDenied):
                    study.call(
                        study.lead,
                        v62_native.QUERY,
                        {"kind": "method", "reference": "nonexistent-method@99"},
                        "q-unauthorized-ref",
                    )
                sconn = cross_run_rsi._connect_site_db(site_db, create=False)
                try:
                    phantom_count = sconn.execute(
                        "SELECT COUNT(*) FROM rsi_exposures WHERE run_id=? AND capability_version='nonexistent-method@99'",
                        (study.run_id,),
                    ).fetchone()[0]
                finally:
                    sconn.close()
                self.assertEqual(phantom_count, 0)


if __name__ == "__main__":
    unittest.main()
