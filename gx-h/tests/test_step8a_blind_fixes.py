"""Step 8A blind-autonomy fixes acceptance & adversarial counterexample suite (WS1-WS4).

Locks every converged Codex & Claude R01/R02 contract without modifying contracts/ or consumption_gate.py:
- WS1: 4-path output `source_roles` parity across all installed methods (with & without `metric_specs`),
  pre- vs post-activation `discriminating_experiment@1` `delegation_options` including `meter-*`, and
  nested child L2 consultation delegation preserving parent intersection & explicit `method_choices`.
- WS2: Per-run `gx.report_export/2` policy preserving v1 archive byte parity; offline DB-free
  `report_view.project_evidence_layers()` bit-for-bit parity with live DB `object_envelope.project_evidence_layers()`;
  Codex R02 traps (retracted VERIFIED receipt, skip+CONTRADICTED dedup precedence, out-of-scope
  evaluation_record non-inflation, 0-job & partial 2/3 coverage); cursor-exact receipt retraction +
  post-close `export(..., as_of_seq=None)` rebuild via `review_refs`; B2 exact verbatim dedup; B4
  compact 0-row `endpoint_compact` passing `verify_export`.
- WS3: Codex R01/R02 `cr0/cr1/cr2` counterexample (structured `hypothesis_ref` targeting vs free-text
  `affected_object` isolation); cursor visibility filtering; `fit_pinned_handoff_header(..., priority_ids=...)`
  preserving `omitted_counterevidence_hypothesis_ids` (Claude 7A B2); `gx_flag_counterevidence(hypothesis_ref=...)`
  validation & `substantive_counterevidence` propagation without inflating `independent_source_count`;
  non-mutating `project_hypotheses_for_export` (preserving `PROPOSED` + `branch_statuses` separately);
  honest `open_hypotheses` vs `distinguishable_competing_hypotheses` & `settled_succeeded_count` vs
  `verified_eligible_count`; `summarize_delta_telemetry` including trimmed-out offers without mutating
  `research_contexts.snapshot_json`; `LEGACY_ADVISORIES_DEPRECATION_TARGET == "step8/8b"`.
- WS4: B5 `_aliases` structured reasons (`missing/invalid/duplicate_local_subject_name`) + `public_field`
  + anonymous `_submission_event`; `material_read_tool` & `brief["materials"][*]["read_with"]`; B6
  `capability_summary` + unscoped browse + explicit query + Chinese compound `"时间序列"` isolation +
  pagination preservation; `_tool_call_diagnostics` counting only real GX callback failures.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.jobs.service import JobService
from gx_core.persistence import store
from gx_core.p0 import (
    capability_summary,
    catalog_index,
    object_envelope,
    report_view,
    research_page,
    research_report,
    seat_routing,
    v62_catalog,
    v62_lead,
    v62_modules,
    v62_native,
    v62_reports,
    v62_rounds,
    v62_sources,
    v6_goal,
    v6_graph,
    v6_jobs,
    v6_native,
)
from gx_core.plugins import static_catalog_index

ARM_AB_DIR = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/step7-blind-autonomy-oauth-20261215")
ARM_AB_DB = ARM_AB_DIR / "state" / "gx.db"
ARM_A_RID = "gxr_01m9xxka9k8f548ddb"
ARM_B_RID = "gxr_01m9xxxkm5p7r3d034"


def _settle_nodes(conn: sqlite3.Connection, run_id: str, node_ids: list[str]) -> dict[str, dict]:
    jobs_svc = JobService(conn)
    v6_jobs.advance(conn, run_id)
    for _ in range(60):
        v6_jobs.advance(conn, run_id)
        rows = {
            r["node_id"]: dict(r)
            for r in conn.execute(
                "SELECT node_id, status, job_id, result_ref FROM v6_nodes WHERE run_id=?",
                (run_id,),
            )
        }
        if all(rows[nid]["status"] in ("SUCCEEDED", "FAILED", "REUSED") for nid in node_ids):
            break
        for nid in node_ids:
            jid = rows[nid].get("job_id")
            if jid and rows[nid]["status"] not in ("SUCCEEDED", "FAILED", "REUSED"):
                jobs_svc.wait(jid, timeout_seconds=15.0)
    v6_jobs.advance(conn, run_id)
    jobs_svc.reconcile(run_id)
    return {
        r["node_id"]: dict(r)
        for r in conn.execute(
            "SELECT node_id, status, job_id, result_ref FROM v6_nodes WHERE run_id=?",
            (run_id,),
        )
    }


def _roles_of_card(card: dict) -> set[str]:
    roles: set[str] = set()
    for out in card.get("_profile_outputs") or card.get("outputs") or ():
        if isinstance(out, dict):
            for role in out.get("source_roles") or ():
                if isinstance(role, str) and role:
                    roles.add(role)
    return roles


class TestStep8ABlindFixes(unittest.TestCase):
    """Step 8A unified acceptance suite for WS1-WS4."""

    def test_01_ws1_four_path_source_roles_parity_and_module_delegation(self):
        # 1. Static index JSON on disk matches catalog_index._snapshot() for every installed method.
        static_doc = json.loads(static_catalog_index.index_path().read_text(encoding="utf-8"))
        self.assertEqual(static_doc.get("projection_version"), static_catalog_index.PROJECTION_VERSION)
        static_methods = {
            (m["capability_version"], m.get("provider")): _roles_of_card(m)
            for m in [*(static_doc.get("active_methods") or ()), *(static_doc.get("archived_extra_methods") or ())]
        }
        snap_methods = {
            (m["capability_version"], m.get("provider")): _roles_of_card(m)
            for m in catalog_index.installed_methods(registered_only=False)
        }
        self.assertEqual(static_methods, snap_methods)

        # Explicitly verify methods WITH metric_specs, WITHOUT metric_specs (meter-*), and non-matching controls.
        by_cap = {cap: roles for (cap, _), roles in snap_methods.items()}
        self.assertIn("meter-telemetry-ingest@1", by_cap)
        self.assertIn("meter-energy-balance@1", by_cap)
        self.assertIn("raw_telemetry", by_cap["meter-telemetry-ingest@1"])
        self.assertEqual(by_cap["meter-energy-balance@1"], {"telemetry_series", "meter_spec"})
        with_roles = [c for c, r in by_cap.items() if r]
        without_roles = [c for c, r in by_cap.items() if not r]
        self.assertGreaterEqual(len(with_roles), 50)
        self.assertGreater(len(without_roles), 0, "Expected non-matching control methods without source_roles")

        # 2. Pre-activation vs post-activation parity on discriminating_experiment@1 delegation_options + L2 nesting.
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            mat = work / "feeder_north.json"
            mat.write_text(
                json.dumps({"site_id": "site_n", "intervals": [{"main_kwh": 100, "sub_kwh": 95}]}),
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "input_files": [{"path": str(mat), "role": "raw_telemetry"}],
                },
            ) as study:
                inputs = json.loads(
                    study.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (study.run_id,)).fetchone()[0]
                )["inputs"]
                # Pre-activation: meter-* NOT yet activated in capability_views, only discoverable in static catalog.
                decl_pre = v62_catalog.resolve(study.conn, study.run_id, "discriminating_experiment", "1")
                _, pre_opts = v62_modules.delegation_options(study.conn, study.run_id, decl_pre, depth=1)
                self.assertIn("meter-telemetry-ingest@1", pre_opts)
                self.assertIn("meter-energy-balance@1", pre_opts)

                # Compare _release_method_card vs _methods for every installed active method.
                active_cards = v62_catalog._methods(study.conn, study.run_id, inputs)
                for card in active_cards:
                    cap = card["capability_version"]
                    if cap in by_cap:
                        self.assertEqual(_roles_of_card(card), by_cap[cap], f"Mismatch on {cap}")

                # Activate meter-energy-balance@1 via gx_select_capability and verify pre == post parity!
                study.call(
                    study.lead,
                    v62_native.QUERY,
                    {"kind": "method", "reference": "meter-energy-balance@1"},
                    "ws1-detail",
                )
                decl_post = v62_catalog.resolve(study.conn, study.run_id, "discriminating_experiment", "1")
                _, post_opts = v62_modules.delegation_options(study.conn, study.run_id, decl_post, depth=1)
                self.assertEqual(set(pre_opts.keys()), set(post_opts.keys()))

                # Open L1 discriminating_experiment@1 explicitly delegating meter-* methods.
                opened_l1 = study.call(
                    study.lead,
                    "gx_open_module",
                    {
                        "module_id": "discriminating_experiment",
                        "module_version": "1",
                        "question": "Check feeder conservation balance with independent meter method.",
                        "expected_output": "Meter energy conservation assessment.",
                        "input_refs": [study.materials[0]],
                        "method_choices": ["meter-energy-balance@1", "meter-telemetry-ingest@1"],
                        "sub_budget": {"api_calls": 10, "worker_tasks": 6, "tokens": 40000},
                        "operation_key": "ws1-open-l1",
                    },
                    "ws1-open-l1",
                )
                l1_mid = opened_l1["module_instance_id"]
                l1_row = v62_modules.require_active(study.conn, study.run_id, f"module:{l1_mid}")
                l1_grant = json.loads(l1_row["grant_json"])
                self.assertIn("meter-energy-balance@1", l1_grant["method_options"])
                self.assertIn("meter-telemetry-ingest@1", l1_grant["method_options"])

                # Child L2 consultation delegation from L1 preserves parent intersection & explicit method_choices!
                l1_worker = study.bind(opened_l1["task_id"])
                opened_l2 = study.call(
                    l1_worker,
                    "gx_open_module",
                    {
                        "module_id": "discriminating_experiment",
                        "module_version": "1",
                        "consultation_kind": "consultation",
                        "question": "Verify single-site balance subset.",
                        "expected_output": "Targeted balance check.",
                        "input_refs": [study.materials[0]],
                        "method_choices": ["meter-energy-balance@1"],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 2, "tokens": 10000},
                        "operation_key": "ws1-open-l2",
                    },
                    "ws1-open-l2",
                )
                l2_row = v62_modules.require_active(study.conn, study.run_id, f"module:{opened_l2['module_instance_id']}")
                l2_grant = json.loads(l2_row["grant_json"])
                self.assertEqual(sorted(l2_grant["method_options"].keys()), ["meter-energy-balance@1"])
                self.assertTrue(l2_grant.get("explicit_method_choices"))

                # Exceeding parent L1's grant in L2 consultation MUST fail closed with ScopeDenied!
                extra_cap = next(c for c in pre_opts if c not in l1_grant["method_options"])
                with self.assertRaises(ScopeDenied):
                    study.call(
                        l1_worker,
                        "gx_open_module",
                        {
                            "module_id": "discriminating_experiment",
                            "module_version": "1",
                            "consultation_kind": "consultation",
                            "question": "Attempt method outside parent grant.",
                            "expected_output": "Should be denied.",
                            "input_refs": [study.materials[0]],
                            "method_choices": [extra_cap],
                            "sub_budget": {"api_calls": 2, "worker_tasks": 1, "tokens": 5000},
                            "operation_key": "ws1-open-l2-bad",
                        },
                        "ws1-open-l2-bad",
                    )

    def test_02_ws2_evidence_layer_cold_read_parity_traps_and_b2_b4(self):
        # 1. Codex R02 synthetic traps on DB-free report_view.project_evidence_layers().
        # Trap A: Retracted VERIFIED receipt MUST NOT count as verified_count; counts in retracted_count == 1.
        doc_retracted = {
            "jobs": [
                {
                    "job_id": "j1",
                    "capability": "meter-energy-balance@1",
                    "status": "SUCCEEDED",
                    "sci_verification_receipt": {
                        "overall_scientific_verdict": "VERIFIED",
                        "recorded_verdict": "VERIFIED",
                        "retracted": True,
                        "artifact_ref": "gxa_rec_1",
                        "verifier_id": "org.gx.meter-energy-verifier",
                    },
                }
            ]
        }
        el_r, vl_r = report_view._project_execution_and_verification(doc_retracted)
        self.assertEqual(el_r.succeeded_count, 1)
        self.assertEqual(vl_r.verified_count, 0)
        self.assertEqual(vl_r.retracted_count, 1)
        self.assertEqual(vl_r.recorded_jobs_count, 1)
        self.assertEqual(vl_r.unrecorded_jobs_count, 0)
        self.assertFalse(vl_r.has_execution_verification_divergence)

        # Trap B: Same job has BOTH verification_skip AND evaluation_record CONTRADICTED -> single CONTRADICTED!
        # Trap C: Out-of-scope evaluation_record (j_outside) MUST NOT inflate recorded_jobs_count!
        # Trap D: Partial coverage (2/3 recorded, 1 unrecorded).
        doc_traps = {
            "jobs": [
                {
                    "job_id": "j_both",
                    "capability": "meter-energy-balance@1",
                    "status": "SUCCEEDED",
                    "verification_skip": {"applicable": False, "reason": "stale_skip"},
                },
                {
                    "job_id": "j_skip_only",
                    "capability": "meter-telemetry-ingest@1",
                    "status": "SUCCEEDED",
                    "verification_skip": {"applicable": False, "reason": "non_claim_data"},
                },
                {
                    "job_id": "j_unrecorded",
                    "capability": "other-tool@1",
                    "status": "SUCCEEDED",
                },
            ],
            "evidence_table": {
                "evaluation_records": [
                    {
                        "job_id": "j_both",
                        "scientific_receipt": {"overall_verdict": "CONTRADICTED", "receipt_artifact_ref": "gxa_eval_1"},
                    },
                    {
                        "job_id": "j_outside",
                        "scientific_receipt": {"overall_verdict": "VERIFIED", "receipt_artifact_ref": "gxa_out_1"},
                    },
                ],
            },
        }
        el_t, vl_t = report_view._project_execution_and_verification(doc_traps)
        self.assertEqual(el_t.succeeded_count, 3)
        self.assertEqual(vl_t.contradicted_count, 1)
        self.assertEqual(vl_t.not_applicable_count, 1)
        self.assertEqual(vl_t.verified_count, 0)
        self.assertEqual(vl_t.recorded_jobs_count, 2)
        self.assertEqual(vl_t.unrecorded_jobs_count, 1)
        self.assertTrue(vl_t.has_execution_verification_divergence)

        # Trap E: Explicit jobs=[] + out-of-scope evaluation_record -> 0 recorded, 0 verified (NOT 1 verified!).
        el_0, vl_0 = report_view._project_execution_and_verification({
            "jobs": [],
            "evidence_table": {
                "evaluation_records": [
                    {"job_id": "j_out", "scientific_receipt": {"overall_verdict": "VERIFIED", "receipt_artifact_ref": "gxa_o"}},
                ],
            },
        })
        self.assertEqual(len(el_0.jobs), 0)
        self.assertEqual(vl_0.recorded_jobs_count, 0)
        self.assertEqual(vl_0.unrecorded_jobs_count, 0)
        self.assertEqual(vl_0.verified_count, 0)
        self.assertEqual(vl_0.receipts, [])

        # Trap F: Legacy document without "jobs" key still reads evaluation_records cleanly.
        _, vl_leg = report_view._project_execution_and_verification({
            "evidence_table": {
                "evaluation_records": [
                    {"job_id": "j_leg", "scientific_receipt": {"overall_verdict": "VERIFIED", "receipt_artifact_ref": "gxa_l"}},
                ],
            },
        })
        self.assertEqual(vl_leg.recorded_jobs_count, 1)
        self.assertEqual(vl_leg.verified_count, 1)

        # Trap G: Valid NATIVE_EMPTY_COHORT verdict preserves original string AND sums cleanly into 5 buckets!
        _, vl_nec = report_view._project_execution_and_verification({
            "jobs": [
                {
                    "job_id": "j_nec",
                    "capability": "rfd4-macrocycle-design@2",
                    "status": "SUCCEEDED",
                    "sci_verification_receipt": {
                        "overall_scientific_verdict": "NATIVE_EMPTY_COHORT",
                        "recorded_verdict": "NATIVE_EMPTY_COHORT",
                        "retracted": False,
                        "artifact_ref": "gxa_nec_1",
                    },
                }
            ]
        })
        self.assertEqual(vl_nec.recorded_jobs_count, 1)
        self.assertEqual(vl_nec.unassessed_count, 1)
        self.assertEqual(vl_nec.receipts[0].overall_verdict, "NATIVE_EMPTY_COHORT")
        self.assertEqual(
            vl_nec.verified_count + vl_nec.contradicted_count + vl_nec.unassessed_count + vl_nec.not_applicable_count + vl_nec.retracted_count,
            vl_nec.recorded_jobs_count,
        )

        # 2. B2 verbatim conclusion/rationale deduplication + B4 compact 0-row endpoint_compact passing verify_export.
        range_spec_0 = {"endpoint_offset": 0, "returned_rows": 0, "view": "compact"}
        ref_0 = report_view.Reference(
            source_ref="gxa_src_1",
            source_sha256="a" * 64,
            delivery_kind="SUMMARY",
            status="ELIGIBLE",
            reason_code="VERIFIED_ORIGIN",
            reader_seat="LEAD",
            recipient_seat="LEAD",
            event_seq=7,
            parser_version="gx.v623.endpoint_compact/1",
            range_spec=range_spec_0,
            locator="table:0",
            summary="empty table summary",
        )
        interp_same = report_view.Interpretation(
            decision_ref="dec_1",
            conclusion="Feeder east exhibits an unattributed conservation gap.",
            rationale="Feeder east exhibits an unattributed conservation gap.",
            limitations=(),
        )
        view_v2 = report_view.ReportView(
            sections=report_view.EvidenceSections(
                scope_id="gxr_test",
                as_of_seq=10,
                rule_version="v621/1",
                interpretation=interp_same,
                references=[ref_0],
                claims=[],
            ),
            record={
                "run_id": "gxr_test",
                "goal": "Test B2 and B4",
                "export_policy": research_report.REPORT_EXPORT_POLICY_V2,
                "report_language": "en",
                "closure": {
                    "mode": "CLOSED",
                    "goal_version": 1,
                    "closed_event": 10,
                    "committed_event": 10,
                    "stop_reason": "SCIENTIFIC_COMPLETION",
                },
                "materials": [],
                "branches": [],
                "decisions": [],
                "decision_rejections": [],
                "rejected_decisions": [],
                "predictions": [],
                "post_read_actions": [],
                "handoffs": [],
                "jobs": [
                    {
                        "job_id": "j1",
                        "node_id": "n1",
                        "capability": "meter-energy-balance@1",
                        "status": "SUCCEEDED",
                        "outputs": [],
                        "sci_verification_receipt": {
                            "overall_scientific_verdict": "CONTRADICTED",
                            "recorded_verdict": "CONTRADICTED",
                            "retracted": False,
                            "artifact_ref": "gxa_rec_1",
                            "verifier_id": "org.gx.meter-energy-verifier",
                        },
                    }
                ],
                "final_decision": {
                    "decision_ref": "dec_1",
                    "evidence_refs": ["gxa_src_1"],
                    "rendered": {"reason": interp_same.conclusion, "rationale": interp_same.rationale, "unresolved": []},
                },
            },
        )
        regions: dict[str, str] = {}
        md_v2 = research_page.page(view_v2, regions=regions)
        self.assertEqual(md_v2.count("Feeder east exhibits an unattributed conservation gap."), 1)
        self.assertIn("## Independent scientific verification", md_v2)
        self.assertIn("CONTRADICTED", md_v2)
        r_start, r_end = regions["reference.0"]
        self.assertIn("Empty compact-endpoint check", md_v2[r_start:r_end])
        with tempfile.TemporaryDirectory() as td:
            p_res = Path(td) / "result.json"
            p_md = Path(td) / "REPORT.md"
            p_res.write_text(json.dumps(view_v2.document(), ensure_ascii=False, indent=2), encoding="utf-8")
            p_md.write_text(md_v2, encoding="utf-8")
            report_view.verify_export(view_v2, p_res, p_md, regions=regions, files={"REPORT.md": md_v2})

        # Non-exact rationale (trailing space) MUST NOT deduplicate.
        interp_diff = report_view.Interpretation(
            decision_ref="dec_1",
            conclusion="Feeder east gap.",
            rationale="Feeder east gap. ",
            limitations=(),
        )
        view_diff = report_view.ReportView(
            sections=report_view.EvidenceSections(
                scope_id="gxr_test",
                as_of_seq=10,
                rule_version="v621/1",
                interpretation=interp_diff,
                references=[],
                claims=[],
            ),
            record={**view_v2.record},
        )
        md_diff = research_page.page(view_diff)
        self.assertEqual(md_diff.count("Feeder east gap."), 2)

        # 3. Real Arm A & Arm B DB-vs-cold-read parity & v1 cold-render byte parity.
        if ARM_AB_DB.exists():
            conn = self.enterContext(closing(sqlite3.connect(f"file:{ARM_AB_DB}?mode=ro&immutable=1", uri=True)))
            conn.row_factory = sqlite3.Row
            for rid, exp_counts, exp_div, rep_rel in (
                (ARM_A_RID, (1, 1, 1, 3), True, f"research/{ARM_A_RID}/REPORT.md"),
                (ARM_B_RID, (1, 0, 0, 3), False, f"research/{ARM_B_RID}/REPORT.md"),
            ):
                with tempfile.TemporaryDirectory() as td:
                    out_dir = Path(td)
                    # v1 cold export matches archived REPORT.md byte-for-byte.
                    exp_v1 = research_report.export(conn, rid, out_dir / "v1", "test-v1", export_policy=None)
                    arch_report = ARM_AB_DIR / "state" / rep_rel
                    if arch_report.exists():
                        self.assertEqual(Path(exp_v1["report"]).read_bytes(), arch_report.read_bytes())

                    # v2 export: DB-free cold-read matches live DB project_evidence_layers() bit-for-bit!
                    exp_v2 = research_report.export(
                        conn, rid, out_dir / "v2", "test-v2", export_policy=research_report.REPORT_EXPORT_POLICY_V2
                    )
                    v2_md = Path(exp_v2["report"]).read_text(encoding="utf-8")
                    self.assertIn("## 独立科学核验", v2_md)
                    _, cold_layers = report_view.cold_read_report(Path(exp_v2["result"]))
                    live_layers = object_envelope.project_evidence_layers(conn, rid)
                    cold_el, cold_vl = cold_layers.execution, cold_layers.verification
                    live_el, live_vl = live_layers.execution, live_layers.verification
                    self.assertEqual(
                        (cold_vl.verified_count, cold_vl.contradicted_count, cold_vl.unassessed_count, cold_vl.not_applicable_count),
                        exp_counts,
                    )
                    self.assertEqual(
                        (cold_vl.verified_count, cold_vl.contradicted_count, cold_vl.unassessed_count, cold_vl.not_applicable_count),
                        (live_vl.verified_count, live_vl.contradicted_count, live_vl.unassessed_count, live_vl.not_applicable_count),
                    )
                    self.assertEqual(cold_vl.has_execution_verification_divergence, exp_div)
                    self.assertEqual(live_vl.has_execution_verification_divergence, exp_div)
                    self.assertEqual(cold_el.succeeded_count, live_el.succeeded_count)

    def test_03_ws2_cursor_exact_retraction_and_post_close_rebuild(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            raw_path = work / "feeder_ok.json"
            spec_path = work / "meter_spec.json"
            raw_path.write_text(
                json.dumps({
                    "site_id": "site_alpha",
                    "intervals": [
                        {"ts": "2026-12-01T00:00Z", "main_kwh": 100.0, "submeters": {"s1": 50.0, "s2": 45.0}},
                        {"ts": "2026-12-01T01:00Z", "main_kwh": 100.0, "submeters": {"s1": 50.0, "s2": 45.0}},
                    ],
                }),
                encoding="utf-8",
            )
            spec_path.write_text(
                json.dumps({"site_id": "site_alpha", "reported_loss_kwh": 10.0, "tolerance_kwh": 1.0}),
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "quick",
                    "capabilities": ["meter-telemetry-ingest@1", "meter-energy-balance@1"],
                    "input_files": [
                        {"path": str(raw_path), "role": "raw_telemetry"},
                        {"path": str(spec_path), "role": "meter_spec"},
                    ],
                },
            ) as study:
                # Codex R02 real producer->consumer verification check in medium mode (reported_loss_kwh=10 -> 0 contradicted;
                # reported_loss_kwh=0 -> 1 contradicted in BOTH snapshot decision_delta AND dispatched p0_roots.brief)!
                for loss_kwh, exp_ver, exp_con in ((10.0, 1, 0), (0.0, 0, 1)):
                    with self.subTest(reported_loss_kwh=loss_kwh):
                        sub_dir = work / f"med_loss_{int(loss_kwh)}"
                        sub_dir.mkdir(parents=True, exist_ok=True)
                        p_raw = sub_dir / "raw.json"
                        p_spec = sub_dir / "spec.json"
                        p_raw.write_text(raw_path.read_text(encoding="utf-8"), encoding="utf-8")
                        p_spec.write_text(
                            json.dumps({"site_id": "site_alpha", "reported_loss_kwh": loss_kwh, "tolerance_kwh": 1.0}),
                            encoding="utf-8",
                        )
                        with ResearchStudy(
                            sub_dir,
                            spec_updates={
                                "research_effort": "medium",
                                "capabilities": ["meter-telemetry-ingest@1", "meter-energy-balance@1"],
                                "input_files": [
                                    {"path": str(p_raw), "role": "raw_telemetry"},
                                    {"path": str(p_spec), "role": "meter_spec"},
                                ],
                            },
                        ) as med_study:
                            mb = med_study.brief(med_study.lead)
                            mm = {m["role"]: m["artifact_ref"] for m in mb["materials"]}
                            d1 = med_study.call(
                                med_study.lead,
                                v6_native.DECIDE,
                                {
                                    "decision": {
                                        "rationale": "Run telemetry ingest and energy balance check.",
                                        "evidence_refs": [mm["raw_telemetry"], mm["meter_spec"]],
                                        "ops": [
                                            {
                                                "op": "open_branch",
                                                "branch": "local:m1",
                                                "hypothesis": "H: energy balance matches reported loss.",
                                                "alternative": "unattributed loss",
                                                "method_family": "meter_conservation",
                                                "discriminating_observation": "balance residual",
                                                "stop_condition": "verified",
                                                "budget_limits": {"job_submissions": 4, "cpu_seconds": 120},
                                            },
                                            {
                                                "op": "add_node",
                                                "node": "local:mi",
                                                "branch": "local:m1",
                                                "capability": "meter-telemetry-ingest@1",
                                                "inputs": [{"role": "raw_telemetry", "ref": mm["raw_telemetry"]}],
                                                "parameters": {},
                                                "depends_on": [],
                                                "question": "Ingest telemetry",
                                            },
                                            {
                                                "op": "add_node",
                                                "node": "local:mb",
                                                "branch": "local:m1",
                                                "capability": "meter-energy-balance@1",
                                                "inputs": [
                                                    {"role": "telemetry_series", "ref": "local:mi", "output": "telemetry_series.json"},
                                                    {"role": "meter_spec", "ref": mm["meter_spec"]},
                                                ],
                                                "parameters": {},
                                                "depends_on": ["local:mi"],
                                                "question": "Check balance",
                                            },
                                        ],
                                    }
                                },
                                f"r02-med-{int(loss_kwh)}",
                            )
                            _settle_nodes(med_study.conn, med_study.run_id, [d1["aliases"]["local:mi"], d1["aliases"]["local:mb"]])
                            tid_next = v6_goal.ensure_task(med_study.conn, med_study.run_id)
                            self.assertIsNotNone(tid_next)
                            lead_next = med_study.bind(tid_next)
                            snap_next = med_study.brief(lead_next)
                            h_seq = snap_next["snapshot_head_seq"]
                            snap_sum = snap_next["decision_delta"]["summary"]
                            self.assertEqual(snap_sum["settled_succeeded"], 2)
                            self.assertEqual(snap_sum["verified_verdict_count"], exp_ver)
                            self.assertEqual(snap_sum["contradicted_verdict_count"], exp_con)
                            self.assertEqual(snap_sum["not_applicable_verdict_count"], 1)
                            self.assertEqual(snap_sum["retracted_verdict_count"], 0)
                            self.assertEqual(snap_sum["unrecorded_verification_count"], 0)
                            # Dispatched p0_roots.brief MUST agree with snapshot & cursor-exact receipts!
                            root_brief = med_study.conn.execute(
                                "SELECT brief FROM p0_roots WHERE run_id=? AND task_id=? ORDER BY rowid DESC LIMIT 1",
                                (med_study.run_id, tid_next),
                            ).fetchone()[0]
                            deliv_dd = v62_rounds._extract_delivered_delta(root_brief)
                            self.assertIsNotNone(deliv_dd)
                            self.assertEqual(deliv_dd["summary"]["verified_verdict_count"], exp_ver)
                            self.assertEqual(deliv_dd["summary"]["contradicted_verdict_count"], exp_con)
                            _, recs_at, _ = object_envelope.run_jobs_and_receipts_at(
                                med_study.conn, med_study.run_id, as_of_seq=h_seq
                            )
                            self.assertEqual(
                                sum(1 for r in recs_at.values() if r.get("overall_scientific_verdict") == "CONTRADICTED"),
                                exp_con,
                            )

                # Verify new non-replay run pins report_export_policy = gx.report_export/2.
                self.assertEqual(
                    research_report.export_policy_for_run(study.conn, study.run_id),
                    research_report.REPORT_EXPORT_POLICY_V2,
                )
                brief = study.brief(study.lead)
                mats = {m["role"]: m["artifact_ref"] for m in brief["materials"]}
                # Verify WS4 read_with is stamped on JSON attachment materials.
                for m in brief["materials"]:
                    self.assertEqual(m.get("read_with"), "gx_read_artifact", m)

                dec1 = study.call(
                    study.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Normalize raw telemetry and verify energy conservation balance.",
                            "evidence_refs": [mats["raw_telemetry"], mats["meter_spec"]],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:alpha",
                                    "hypothesis": "H1: Site alpha conserves energy within reported loss.",
                                    "alternative": "Unattributed loss.",
                                    "method_family": "meter_conservation",
                                    "discriminating_observation": "Balance residual within tolerance.",
                                    "stop_condition": "Verified conservation check.",
                                    "budget_limits": {"job_submissions": 4, "cpu_seconds": 120},
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:n_ingest",
                                    "branch": "local:alpha",
                                    "capability": "meter-telemetry-ingest@1",
                                    "inputs": [{"role": "raw_telemetry", "ref": mats["raw_telemetry"]}],
                                    "parameters": {},
                                    "depends_on": [],
                                    "question": "Normalize site_alpha telemetry",
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:n_bal",
                                    "branch": "local:alpha",
                                    "capability": "meter-energy-balance@1",
                                    "inputs": [
                                        {"role": "telemetry_series", "ref": "local:n_ingest", "output": "telemetry_series.json"},
                                        {"role": "meter_spec", "ref": mats["meter_spec"]},
                                    ],
                                    "parameters": {},
                                    "depends_on": ["local:n_ingest"],
                                    "question": "Check site_alpha energy balance",
                                },
                            ],
                        }
                    },
                    "ws2-dec-1",
                )
                n_ingest_id = dec1["aliases"]["local:n_ingest"]
                n_bal_id = dec1["aliases"]["local:n_bal"]
                settled = _settle_nodes(study.conn, study.run_id, [n_ingest_id, n_bal_id])
                self.assertEqual(settled[n_bal_id]["status"], "SUCCEEDED")
                bal_jid = settled[n_bal_id]["job_id"]
                rec_row = study.conn.execute(
                    "SELECT receipt_artifact_ref, receipt_sha256, overall_scientific_verdict "
                    "FROM p0_sci_verification_receipts WHERE run_id=? AND job_id=?",
                    (study.run_id, bal_jid),
                ).fetchone()
                self.assertIsNotNone(rec_row)
                self.assertEqual(rec_row["overall_scientific_verdict"], "VERIFIED")
                rec_ref = rec_row["receipt_artifact_ref"]
                rec_sha = rec_row["receipt_sha256"]

                # Close the run cleanly on the refreshed Lead task.
                tid2 = v6_goal.ensure_task(study.conn, study.run_id)
                self.assertIsNotNone(tid2)
                lead2 = study.bind(tid2)
                study.call(
                    lead2,
                    "gx_read_artifact",
                    {"ref": settled[n_bal_id]["result_ref"]},
                    "ws2-read-bal",
                )
                study.call(
                    lead2,
                    v6_native.CLOSE,
                    {
                        "conclusion": "Site alpha energy balance verified within tolerance.",
                        "evidence_refs": [settled[n_bal_id]["result_ref"], mats["meter_spec"]],
                        "stop_reason": "SCIENTIFIC_COMPLETION",
                        "unresolved": [],
                    },
                    "ws2-close",
                )
                study.advance()
                close = research_report.completed_close(study.conn, study.run_id)
                self.assertIsNotNone(close)
                close_seq = close["closed_event"]

                # Export 1 at close: VERIFIED, not retracted.
                export_dir = work / "exports"
                exp1 = research_report.export(study.conn, study.run_id, export_dir, "ws2-exp1")
                _, layers1 = report_view.cold_read_report(Path(exp1["result"]))
                vl1 = layers1.verification
                self.assertEqual(vl1.verified_count, 1)
                self.assertEqual(vl1.retracted_count, 0)
                self.assertEqual(vl1.not_applicable_count, 1)

                # Retract the verification receipt AFTER close_seq via real source.transition RETRACTED!
                src_id = f"src_{rec_ref}"
                now = "2026-12-15T23:50:00Z"
                with store.transaction(study.conn):
                    study.conn.execute(
                        """INSERT OR IGNORE INTO sources(
                               source_id, namespace, status, kind, blob_artifact_ref, blob_sha256,
                               text_coverage, segments_count, created_at
                           ) VALUES(?, ?, 'RETRACTED', 'receipt', ?, ?, 'FULL', 0, ?)""",
                        (src_id, study.run_id, rec_ref, rec_sha, now),
                    )
                    store.append_event(
                        study.conn,
                        run_id=study.run_id,
                        actor="test",
                        kind="source.transition",
                        subject_kind="source",
                        subject_id=src_id,
                        new_state="RETRACTED",
                        payload={},
                    )

                # Cursor-exact historical export at as_of_seq=close_seq STILL shows VERIFIED & retracted=False!
                exp_hist = research_report.export(
                    study.conn, study.run_id, work / "exports_hist", "ws2-hist", as_of_seq=close_seq
                )
                _, layers_hist_cold = report_view.cold_read_report(Path(exp_hist["result"]))
                layers_hist_live = object_envelope.project_evidence_layers(
                    study.conn, study.run_id, as_of_seq=close_seq
                )
                vl_hist_cold, vl_hist_live = layers_hist_cold.verification, layers_hist_live.verification
                self.assertEqual(vl_hist_cold.verified_count, 1)
                self.assertEqual(vl_hist_cold.retracted_count, 0)
                self.assertEqual(vl_hist_live.verified_count, 1)
                self.assertEqual(vl_hist_live.retracted_count, 0)

                # Post-retraction export(as_of_seq=None) detects receipt retraction via review_refs & rebuilds at head!
                exp2 = research_report.export(study.conn, study.run_id, export_dir, "ws2-exp2", as_of_seq=None)
                self.assertIn("source-review", exp2["result"])
                _, layers2_cold = report_view.cold_read_report(Path(exp2["result"]))
                layers2_live = object_envelope.project_evidence_layers(study.conn, study.run_id)
                vl2_cold, vl2_live = layers2_cold.verification, layers2_live.verification
                self.assertEqual(vl2_cold.verified_count, 0)
                self.assertEqual(vl2_cold.retracted_count, 1)
                self.assertEqual(vl2_live.verified_count, 0)
                self.assertEqual(vl2_live.retracted_count, 1)

    def test_04_ws3_structured_hypothesis_targeting_handoff_and_export(self):
        # 1. Codex R01/R02 cr0/cr1/cr2 counterexample: free-text affected_object="cr2" NEVER hijacks priority!
        brief_cr = {
            "claims": [
                {"claim_revision_id": "cr0", "statement": "Routine baseline 0", "status": "TENTATIVE"},
                {"claim_revision_id": "cr1", "statement": "Clock offset claim", "hypothesis_ref": "hyp_1@1", "status": "TENTATIVE"},
                {"claim_revision_id": "cr2", "statement": "Propagation delay claim", "hypothesis_ref": "hyp_2@1", "status": "TENTATIVE"},
            ],
            "substantive_counterevidence": [
                {
                    "event_id": 12,
                    "flag_ref": "gxa_flag_cr",
                    "affected_object": "cr2",
                    "hypothesis_ref": "hyp_1@1",
                    "summary": "Adverse pulse contradicts hyp_1@1; free-text mentions cr2",
                }
            ],
            "trigger": {"since_cursor": 10, "through_cursor": 15, "changes": []},
        }
        delta_cr = v62_rounds.decision_delta(brief_cr, since_cursor=10)
        self.assertEqual(delta_cr["affected_hypothesis_ids"], ["hyp_1@1"])
        self.assertEqual(delta_cr.get("affected_descriptions"), ["cr2"])

        sec_h1 = object_envelope.project_hypothesis_brief_section(
            None, None, brief=brief_cr, priority_ids=delta_cr["affected_hypothesis_ids"], max_hypotheses=1
        )
        self.assertEqual([h["id"] for h in sec_h1["active_hypotheses"]], ["cr1"])
        self.assertEqual(sec_h1["active_hypotheses"][0].get("hypothesis_ref"), "hyp_1@1")

        # When structured hypothesis_ref="hyp_2@1" IS passed without hyp_1@1 counterevidence, cr2 IS boosted.
        brief_cr2 = {**brief_cr, "substantive_counterevidence": []}
        sec_h2 = object_envelope.project_hypothesis_brief_section(
            None, None, brief=brief_cr2, priority_ids=["hyp_2@1"], max_hypotheses=1
        )
        self.assertEqual([h["id"] for h in sec_h2["active_hypotheses"]], ["cr2"])

        # 2. Tight-byte fit_pinned_handoff_header(..., priority_ids=...) preserves BOTH omitted adverse IDs AND omitted_hypotheses_count (Claude 7A B2 + 8A §3).
        hdr = {
            "goal_version": 1,
            "snapshot_head_seq": 50,
            "active_hypotheses": [
                {"id": "hyp_a@1", "status": "OPEN", "excerpt": "A" * 80},
                {"id": "hyp_b@1", "status": "OPEN", "excerpt": "B" * 80},
                {"id": "hyp_c@1", "status": "OPEN", "excerpt": "C" * 80},
            ],
        }
        fitted = seat_routing.fit_pinned_handoff_header(hdr, max_bytes=210, priority_ids=["hyp_c@1"])
        self.assertLessEqual(seat_routing._json_bytes(fitted), 210)
        kept_ids = {h["id"] for h in fitted.get("active_hypotheses") or ()}
        omitted_adv = set(fitted.get("omitted_counterevidence_hypothesis_ids") or ())
        self.assertIn("hyp_c@1", kept_ids | omitted_adv)

        hyps_62 = [{"id": f"h_{i}", "status": "OPEN", "excerpt": "x"} for i in range(60)] + [
            {"id": "h_refuted_1", "status": "REFUTED", "excerpt": "r"},
            {"id": "h_affected_1", "status": "OPEN", "excerpt": "a"},
        ]
        fitted_500 = seat_routing.fit_pinned_handoff_header(
            {"goal_version": 1, "active_hypotheses": hyps_62}, 500, priority_ids=["h_affected_1"]
        )
        self.assertLessEqual(seat_routing._json_bytes(fitted_500), 500)
        self.assertEqual(fitted_500.get("omitted_counterevidence_hypothesis_ids"), ["h_affected_1", "h_refuted_1"])
        self.assertGreater(int(fitted_500.get("omitted_hypotheses_count") or 0), 0)

        # 3. Cursor visibility filtering + real gx_flag_counterevidence(hypothesis_ref=...) validation.
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            mat = work / "obs.json"
            mat.write_text(json.dumps({"x": 1}), encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "input_files": [{"path": str(mat), "role": "obs"}],
                },
            ) as study:
                study.call(
                    study.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open hypothesis H1 first.",
                            "evidence_refs": [study.materials[0]],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:b1",
                                    "hypothesis": "H1: clock offset",
                                    "alternative": "H2",
                                    "method_family": "timing",
                                    "discriminating_observation": "sync pulse",
                                    "stop_condition": "resolved",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 60},
                                },
                            ],
                        }
                    },
                    "ws3-open-h1",
                )
                before_h2_seq = int(
                    study.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (study.run_id,)).fetchone()[0]
                )
                obs_ref = ArtifactService(study.conn).put(
                    run_id=study.run_id, content='{"pulse": 1}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(study.conn, study.run_id, obs_ref, source="ws3-obs-1")
                tid_h2 = v6_goal.ensure_task(study.conn, study.run_id)
                self.assertIsNotNone(tid_h2)
                lead_h2 = study.bind(tid_h2)
                # Flag h1_ref during lead_h2's turn so the next task's frozen context visibly includes flag_ref_1!
                h1_only = study.conn.execute(
                    """SELECT h.hypothesis_id, r.revision FROM hypotheses h
                       JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id
                       WHERE h.run_id=? ORDER BY r.rowid LIMIT 1""",
                    (study.run_id,),
                ).fetchone()
                h1_ref_pre = f"{h1_only['hypothesis_id']}@{h1_only['revision']}"
                with self.assertRaises(ScopeDenied):
                    study.call(
                        lead_h2,
                        "gx_flag_counterevidence",
                        {
                            "affected_object": "site_x",
                            "summary": "bad ref",
                            "source_refs": [study.materials[0]],
                            "hypothesis_ref": "hyp_nonexistent@1",
                        },
                        "ws3-flag-bad",
                    )
                with self.assertRaises(SchemaInvalid):
                    study.call(
                        lead_h2,
                        "gx_flag_counterevidence",
                        {
                            "affected_object": "site_x",
                            "summary": "malformed ref",
                            "source_refs": [study.materials[0]],
                            "hypothesis_ref": "not-a-versioned-ref",
                        },
                        "ws3-flag-malformed",
                    )
                study.call(
                    lead_h2,
                    "gx_flag_counterevidence",
                    {
                        "affected_object": "site_x",
                        "summary": "Synchronous reference contradicts H1 clock offset.",
                        "source_refs": [study.materials[0]],
                        "hypothesis_ref": h1_ref_pre,
                    },
                    "ws3-flag-1",
                )
                study.call(
                    lead_h2,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open competing hypothesis H2 in second decision.",
                            "evidence_refs": [study.materials[0]],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:b2",
                                    "hypothesis": "H2: propagation delay",
                                    "alternative": "H1",
                                    "method_family": "propagation",
                                    "discriminating_observation": "speed sweep",
                                    "stop_condition": "resolved",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 60},
                                },
                            ],
                        }
                    },
                    "ws3-open-h2",
                )
                hyps = study.conn.execute(
                    """SELECT h.hypothesis_id, r.revision, MAX(e.event_id) AS event_id
                       FROM hypotheses h
                       JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id
                       JOIN events e ON e.run_id=h.run_id AND e.subject_id=h.hypothesis_id AND e.new_revision=r.revision
                       WHERE h.run_id=?
                       GROUP BY h.hypothesis_id, r.revision
                       ORDER BY event_id""",
                    (study.run_id,),
                ).fetchall()
                self.assertGreaterEqual(len(hyps), 2)
                h1_ref = f"{hyps[0]['hypothesis_id']}@{hyps[0]['revision']}"
                h2_ref = f"{hyps[1]['hypothesis_id']}@{hyps[1]['revision']}"
                self.assertEqual(h1_ref, h1_ref_pre)
                self.assertGreater(int(hyps[1]["event_id"]), before_h2_seq)

                # Cursor visibility: at before_h2_seq, h2_ref does not exist yet so is absent AND cannot boost priority!
                sec_early = object_envelope.project_hypothesis_brief_section(
                    study.conn,
                    study.run_id,
                    brief={"claims": [{"claim_revision_id": "cr_base", "statement": "Base", "status": "TENTATIVE"}]},
                    priority_ids=[h2_ref],
                    as_of_seq=before_h2_seq,
                )
                self.assertNotIn(h2_ref, [h["id"] for h in sec_early["active_hypotheses"]])
                self.assertIn(h1_ref, [h["id"] for h in sec_early["active_hypotheses"]])

                obs_ref2 = ArtifactService(study.conn).put(
                    run_id=study.run_id, content='{"pulse": 2}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(study.conn, study.run_id, obs_ref2, source="ws3-obs-2")
                tid_flag = v6_goal.ensure_task(study.conn, study.run_id)
                self.assertIsNotNone(tid_flag)
                lead_flag = study.bind(tid_flag)
                sub_ce = v62_reports.substantive_counterevidence(study.conn, study.run_id, scope="run", goal_version=1)
                self.assertEqual(len(sub_ce), 1)
                h1_id, h1_rev = h1_ref.split("@", 1)
                self.assertEqual(sub_ce[0].get("hypothesis_refs"), [{"hypothesis_id": h1_id, "revision": int(h1_rev)}])
                self.assertEqual(sub_ce[0].get("independent_source_count"), 1)
                # Verify project_hypotheses_for_export separates targeted counterevidence from decision context
                # AND tests Codex R01: (a) single decision opening 2 branches with a flag never sprays onto both;
                # (b) explicit hypothesis_ref=h1_ref puts ONLY h1_ref in pending_review, NOT h2_ref;
                # (c) same VERIFIED result with opposite directional assessments gives supported vs contradicted!
                exp_h = {h["hypothesis_ref"]: h for h in object_envelope.project_hypotheses_for_export(study.conn, study.run_id)}
                self.assertEqual(exp_h[h1_ref]["derived_evidence_standing"], "pending_review")
                self.assertEqual(len(exp_h[h1_ref]["targeted_counterevidence_refs"]), 1)
                self.assertEqual(exp_h[h2_ref]["derived_evidence_standing"], "no_linked_evidence")
                self.assertEqual(exp_h[h2_ref]["targeted_counterevidence_refs"], [])

                # Same decision opening TWO sibling branches while citing a flag in top-level evidence_refs
                # MUST NOT spray the flag onto sibling branch b_sib2 (only targeted hypothesis_ref binds!).
                flag_ref_1 = exp_h[h1_ref]["targeted_counterevidence_refs"][0]
                study.call(
                    lead_flag,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open two sibling branches in one decision while referencing prior flag.",
                            "evidence_refs": [study.materials[0], flag_ref_1],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:sib1",
                                    "hypothesis": "Sibling H3a",
                                    "alternative": "H3b",
                                    "method_family": "timing",
                                    "discriminating_observation": "check a",
                                    "stop_condition": "done",
                                    "budget_limits": {"job_submissions": 1, "cpu_seconds": 30},
                                },
                                {
                                    "op": "open_branch",
                                    "branch": "local:sib2",
                                    "hypothesis": "Sibling H3b",
                                    "alternative": "H3a",
                                    "method_family": "timing",
                                    "discriminating_observation": "check b",
                                    "stop_condition": "done",
                                    "budget_limits": {"job_submissions": 1, "cpu_seconds": 30},
                                },
                            ],
                        }
                    },
                    "ws3-open-sibs",
                )
                exp_sib = object_envelope.project_hypotheses_for_export(study.conn, study.run_id)
                sibs = [h for h in exp_sib if h["statement"] in ("Sibling H3a", "Sibling H3b")]
                self.assertEqual(len(sibs), 2)
                for sh in sibs:
                    self.assertEqual(sh["targeted_counterevidence_refs"], [])
                    self.assertEqual(sh["decision_context_refs"], [])
                    self.assertEqual(sh["derived_evidence_standing"], "no_linked_evidence")

                # Insert two opposite directional v6_claims assessments targeting h1_ref (opposed) & h2_ref (supported)
                # for the SAME verified observation, plus verify unassessed hypothesis stays unassessed!
                from gx_core.p0 import v6_claims
                now_iso = "2026-12-16T00:00:00Z"
                with store.transaction(study.conn):
                    for cid, target_href, direction in (
                        ("hyp_claim_sup", h2_ref, "supported"),
                        ("hyp_claim_opp", h1_ref, "opposed"),
                    ):
                        cdoc = {
                            "schema": v6_claims.SCHEMA,
                            "hypothesis_id": cid,
                            "claim_revision_id": f"{cid}@1",
                            "hypothesis_ref": target_href,
                            "statement": f"Directional assessment ({direction}) for {target_href}",
                            "scope": {"site": "site_x", "observable": "delta_t"},
                            "maturity": {
                                "stage": "assessed",
                                "direction": direction,
                                "supporting_refs": [study.materials[0]] if direction == "supported" else [],
                                "opposing_refs": [study.materials[0]] if direction == "opposed" else [],
                            },
                        }
                        study.conn.execute(
                            "INSERT INTO hypotheses(hypothesis_id, run_id, head_revision, created_by, created_at) VALUES(?,?,1,'lead',?)",
                            (cid, study.run_id, now_iso),
                        )
                        study.conn.execute(
                            "INSERT INTO hypothesis_revisions(hypothesis_id, revision, parent_revision, document_json, sha256, author_principal, created_at) VALUES(?,1,NULL,?,?,'lead',?)",
                            (cid, json.dumps(cdoc), "a" * 64, now_iso),
                        )
                        store.append_event(
                            study.conn, run_id=study.run_id, actor="lead", kind="v6.claim.adopted",
                            subject_kind="hypothesis", subject_id=cid, new_revision=1, payload={},
                        )
                exp_dir = {h["hypothesis_ref"]: h for h in object_envelope.project_hypotheses_for_export(study.conn, study.run_id)}
                self.assertEqual(exp_dir[h2_ref]["derived_evidence_standing"], "supported")
                self.assertEqual(exp_dir[h1_ref]["derived_evidence_standing"], "contradicted")
                self.assertEqual(len(exp_dir[h2_ref]["directional_assessments"]), 1)
                self.assertEqual(len(exp_dir[h1_ref]["directional_assessments"]), 1)

        # 4. Honest v62_rounds semantics + legacy advisories retired + trimmed-out delta telemetry without mutating DB.
        self.assertFalse(hasattr(v62_rounds, "LEGACY_ADVISORIES_DEPRECATION_TARGET"))
        self.assertFalse(hasattr(v62_rounds, "legacy_advisories_from_delta"))
        snap_honest = {
            "scope": "run",
            "goal_version": 1,
            "evidence_refs": ["gxa_1"],
            "branches": [
                {"branch_id": "b1", "status": "OPEN", "hypothesis": "H1"},
                {"branch_id": "b2", "status": "OPEN", "hypothesis": "H2"},
            ],
            "nodes": [
                {
                    "node_id": "n1",
                    "status": "SUCCEEDED",
                    "verification": {"overall_verdict": "CONTRADICTED", "retracted": False},
                }
            ],
            "trigger": {
                "since_cursor": 1,
                "through_cursor": 5,
                "changes": [{"event_id": 4, "event": "v6.node.settled", "node_id": "n1", "status": "SUCCEEDED", "result_ref": "gxa_1"}],
            },
        }
        d_hon = v62_rounds.decision_delta(snap_honest, since_cursor=1)
        self.assertEqual(d_hon["summary"]["open_hypotheses"], 2)
        self.assertEqual(d_hon["summary"]["distinguishable_competing_hypotheses"], 0)
        self.assertEqual(d_hon["summary"]["settled_succeeded"], 1)
        self.assertEqual(d_hon["summary"]["contradicted_verdict_count"], 1)
        self.assertEqual(d_hon["summary"]["verified_verdict_count"], 0)
        self.assertEqual(d_hon["summary"]["retracted_verdict_count"], 0)
        self.assertEqual(d_hon["summary"]["unrecorded_verification_count"], 0)
        self.assertEqual(d_hon["summary"]["adverse_verification_count"], 1)
        self.assertEqual(d_hon["summary"]["manual_counterevidence_count"], 0)
        self.assertEqual(d_hon["summary"]["priority_zero_count"], 1)
        self.assertEqual(len(d_hon["generative_offers"]), 1)
        self.assertEqual(d_hon["generative_offers"][0]["kind"], "reassess_after_adverse_or_failure")
        # Clean VERIFIED snap with 2 non-discriminating open hypotheses still uses honest wording.
        snap_hon_verified = {
            **snap_honest,
            "nodes": [{"node_id": "n1", "status": "SUCCEEDED", "verification": {"overall_verdict": "VERIFIED", "retracted": False}}],
        }
        d_hon_v = v62_rounds.decision_delta(snap_hon_verified, since_cursor=1)
        self.assertEqual(len(d_hon_v["generative_offers"]), 1)
        self.assertIn("no explicit discriminating relation recorded", d_hon_v["generative_offers"][0]["why_unresolved"])

        # Adverse wave offer explicitly separates settled_succeeded_count from verdict counts (no still_valid_succeeded_count!).
        snap_hon_adv = {
            **snap_honest,
            "substantive_counterevidence": [
                {"event_id": 4, "flag_ref": "gxa_1", "affected_object": "site_x", "summary": "contradicted"}
            ],
        }
        d_hon_adv = v62_rounds.decision_delta(snap_hon_adv, since_cursor=1)
        adv_offer = d_hon_adv["generative_offers"][0]
        self.assertEqual(adv_offer["kind"], "reassess_after_adverse_or_failure")
        self.assertNotIn("still_valid_succeeded_count", adv_offer)
        self.assertEqual(adv_offer["settled_succeeded_count"], 1)
        self.assertEqual(adv_offer["contradicted_verdict_count"], 1)
        self.assertEqual(adv_offer["verified_verdict_count"], 0)

        # Deduplicate REUSED jobs by job_id, count retracted & unrecorded separately, and exclude redacted module branches!
        snap_dedup = {
            **snap_honest,
            "branches": [
                {"branch_id": "b1", "status": "OPEN", "hypothesis": "H1"},
                {"branch_id": "b_mod", "status": "OPEN", "spec": {"module_instance_id": "mod_unreleased"}},
            ],
            "nodes": [
                {"node_id": "n1", "job_id": "j_shared", "branch_id": "b1", "status": "SUCCEEDED", "verification": {"overall_verdict": "VERIFIED", "retracted": False}},
                {"node_id": "n2", "job_id": "j_shared", "branch_id": "b1", "status": "REUSED", "verification": {"overall_verdict": "VERIFIED", "retracted": False}},
                {"node_id": "n3", "job_id": "j_ret", "branch_id": "b1", "status": "SUCCEEDED", "verification": {"overall_verdict": "VERIFIED", "retracted": True}},
                {"node_id": "n4", "job_id": "j_unrec", "branch_id": "b1", "status": "SUCCEEDED"},
                {"node_id": "n_mod", "job_id": "j_mod", "branch_id": "b_mod", "status": "SUCCEEDED", "verification": {"overall_verdict": "CONTRADICTED", "retracted": False}},
            ],
        }
        s_dedup = v62_rounds.decision_delta(snap_dedup, since_cursor=1)["summary"]
        self.assertEqual(s_dedup["verified_verdict_count"], 1)
        self.assertEqual(s_dedup["retracted_verdict_count"], 1)
        self.assertEqual(s_dedup["unrecorded_verification_count"], 1)
        self.assertEqual(s_dedup["contradicted_verdict_count"], 0)

        # Synthetic trimmed-out offer telemetry verification.
        pkt_trim = {
            "run_id": "gxr_t",
            "full_brief_ref": "gxa_full",
            "decision_delta": {
                **d_hon,
                "changed_items": [
                    {"priority": 0, "kind": "counterevidence", "flag_ref": f"gxa_f_{i}", "reason": "x" * 120}
                    for i in range(4)
                ],
            },
        }
        v62_lead._trim_decision_delta(pkt_trim, 650)
        self.assertFalse(pkt_trim["decision_delta"].get("generative_offers"))
        # Compact/trimmed decision_delta omits verdict distribution and points to full_brief_available (never fake zeros!).
        self.assertTrue(pkt_trim["decision_delta"].get("full_brief_available"))
        for vk in ("verified_verdict_count", "contradicted_verdict_count", "unassessed_verdict_count",
                   "not_applicable_verdict_count", "retracted_verdict_count", "unrecorded_verification_count"):
            self.assertNotIn(vk, pkt_trim["decision_delta"].get("summary") or {})
        pkt_stub = {"run_id": "gxr_t", "full_brief_ref": "gxa_full", "decision_delta": dict(d_hon)}
        v62_lead._trim_decision_delta(pkt_stub, 340)
        self.assertTrue(pkt_stub["decision_delta"].get("full_brief_available"))
        for vk in ("verified_verdict_count", "contradicted_verdict_count"):
            self.assertNotIn(vk, pkt_stub["decision_delta"])
            self.assertNotIn(vk, pkt_stub["decision_delta"].get("summary") or {})
        # Read-only summarize_delta_telemetry joins p0_root_deliveries + frozen tasks.input_json.brief cleanly!
        from gx_core.p0 import root_delivery as _rd
        from gx_core.domain import ids as _ids
        mem = self.enterContext(closing(sqlite3.connect(":memory:")))
        mem.row_factory = sqlite3.Row
        mem.executescript(
            """
            CREATE TABLE v6_decision_tasks(task_id TEXT, run_id TEXT, scope TEXT, context_ref TEXT);
            CREATE TABLE research_contexts(run_id TEXT, context_ref TEXT, snapshot_json TEXT);
            CREATE TABLE v6_decisions(run_id TEXT, task_id TEXT, decision_ref TEXT, request_json TEXT, receipt_json TEXT);
            CREATE TABLE tasks(task_id TEXT, run_id TEXT, input_json TEXT);
            CREATE TABLE p0_root_deliveries(run_id TEXT, event_id TEXT, thread_id TEXT, text_sha256 TEXT, state TEXT, turn_id TEXT);
            CREATE TABLE events(event_id INTEGER, run_id TEXT, actor TEXT, subject_id TEXT, kind TEXT, payload_json TEXT);
            """
        )
        full_snap = {"decision_delta": d_hon}
        trim_sha = _rd._digest(v6_native.PREFIX + _ids.canonical_json(pkt_trim))
        full_sha = _rd._digest(v6_native.PREFIX + _ids.canonical_json(full_snap))
        mem.execute("INSERT INTO research_contexts VALUES('r_tel', 'ctx1', ?)", (json.dumps(full_snap),))
        mem.execute("INSERT INTO v6_decision_tasks VALUES('t1', 'r_tel', 'run', 'ctx1')")
        mem.execute("INSERT INTO tasks VALUES('t1', 'r_tel', ?)", (json.dumps({"brief": pkt_trim}),))
        mem.execute("INSERT INTO p0_root_deliveries VALUES('r_tel', 'deliv_1', 'th1', ?, 'acknowledged', 'turn1')", (trim_sha,))
        mem.execute(
            "INSERT INTO events VALUES(1, 'r_tel', 'th1', 'deliv_1', 'gx.native_input.assigned', ?)",
            (json.dumps({"task_id": "t1"}),),
        )
        # Second context delivered WITH offer, including a retry task dispatch at seq=20 -> MUST NOT leak at as_of_seq=15!
        mem.execute("INSERT INTO research_contexts VALUES('r_tel', 'ctx2', ?)", (json.dumps(full_snap),))
        mem.execute("INSERT INTO v6_decision_tasks VALUES('t2', 'r_tel', 'run', 'ctx2')")
        mem.execute("INSERT INTO tasks VALUES('t2', 'r_tel', ?)", (json.dumps({"brief": full_snap}),))
        mem.execute("INSERT INTO p0_root_deliveries VALUES('r_tel', 'deliv_2', 'th2', ?, 'acknowledged', 'turn2')", (full_sha,))
        mem.execute("INSERT INTO p0_root_deliveries VALUES('r_tel', 'deliv_2_retry', 'th2_retry', ?, 'acknowledged', 'turn2r')", (trim_sha,))
        mem.execute(
            "INSERT INTO events VALUES(2, 'r_tel', 'th2', 'deliv_2', 'gx.native_input.assigned', ?)",
            (json.dumps({"task_id": "t2"}),),
        )
        mem.execute(
            "INSERT INTO events VALUES(20, 'r_tel', 'th2_retry', 'deliv_2_retry', 'gx.native_input.assigned', ?)",
            (json.dumps({"task_id": "t2"}),),
        )
        mem.execute(
            "INSERT INTO v6_decisions VALUES('r_tel', 't2', 'dec_rej', ?, ?)",
            (
                json.dumps({"decision": {"evidence_refs": ["gxa_1"], "ops": []}}),
                json.dumps({"event_id": 10, "outcome": "rejected"}),
            ),
        )
        # At as_of_seq=15, only deliv_2 was dispatched (full_snap); deliv_2_retry (at seq=20) MUST NOT leak,
        # and future mutable state='acknowledged' MUST NOT backfill offers_acknowledged at as_of_seq=15!
        tel_before_retry = v62_rounds.summarize_delta_telemetry(mem, "r_tel", as_of_seq=15)
        self.assertEqual(tel_before_retry["offers_generated"], 2)
        self.assertEqual(tel_before_retry["offers_dispatched"], 1)
        self.assertEqual(tel_before_retry["offers_delivered"], 1)
        self.assertEqual(tel_before_retry["offers_acknowledged"], 0)
        self.assertEqual(tel_before_retry["offers_trimmed_out"], 1)
        self.assertEqual(tel_before_retry["traceable_adopted"], 0)
        self.assertEqual(tel_before_retry["unresponded_offers"], 1)
        # At head (after retry at seq=20), latest dispatched root for t2 is th2_retry (trimmed), never double-counted!
        tel_after_retry = v62_rounds.summarize_delta_telemetry(mem, "r_tel")
        self.assertEqual(tel_after_retry["offers_generated"], 2)
        self.assertEqual(tel_after_retry["offers_delivered"], 0)
        self.assertEqual(tel_after_retry["offers_trimmed_out"], 2)
        # Verify research_contexts.snapshot_json remained completely unmutated!
        self.assertEqual(
            json.loads(mem.execute("SELECT snapshot_json FROM research_contexts WHERE context_ref='ctx1'").fetchone()[0]),
            full_snap,
        )

        # Real Arm A & Arm B export hypothesis projection + strict cursor-exact summarize_delta_telemetry (Codex R01 #1 & #2).
        if ARM_AB_DB.exists():
            conn = self.enterContext(closing(sqlite3.connect(f"file:{ARM_AB_DB}?mode=ro&immutable=1", uri=True)))
            conn.row_factory = sqlite3.Row
            # Codex R01 #1: Arm A 211 -> 212 MUST NOT turn background motivation flag (event 59) into contradicted!
            h_a211 = object_envelope.project_hypotheses_for_export(conn, ARM_A_RID, as_of_seq=211)
            h_a212 = object_envelope.project_hypotheses_for_export(conn, ARM_A_RID, as_of_seq=212)
            hyps_a = object_envelope.project_hypotheses_for_export(conn, ARM_A_RID)
            hyps_b = object_envelope.project_hypotheses_for_export(conn, ARM_B_RID)
            self.assertEqual(h_a211[0]["derived_evidence_standing"], "no_linked_evidence")
            self.assertEqual(h_a212[0]["derived_evidence_standing"], "unassessed")
            self.assertEqual(h_a212[0]["targeted_counterevidence_refs"], [])
            self.assertIn("gxa_01m9xxmfjc8s6hfwfd", h_a212[0]["decision_context_refs"])
            self.assertEqual(h_a212[0]["linked_job_ids"], [])
            # Preserves raw PROPOSED status separately from verification_counts & branch_statuses (no unoriented VERIFIED->supported jump).
            self.assertTrue(all(h["recorded_status"] == "PROPOSED" for h in hyps_a))
            self.assertEqual(hyps_b[0]["verification_counts"]["VERIFIED"], 1)
            self.assertEqual(hyps_b[0]["derived_evidence_standing"], "unassessed")

            # Codex R01 #2: Strict cursor isolation in summarize_delta_telemetry (no pre-dispatch delivery / no closeout misattribution!).
            tel_a83 = v62_rounds.summarize_delta_telemetry(conn, ARM_A_RID, as_of_seq=83)
            tel_a87 = v62_rounds.summarize_delta_telemetry(conn, ARM_A_RID, as_of_seq=87)
            tel_a160 = v62_rounds.summarize_delta_telemetry(conn, ARM_A_RID, as_of_seq=160)
            self.assertEqual((tel_a83["offers_delivered"], tel_a83["traceable_adopted"]), (0, 0))
            self.assertEqual((tel_a87["offers_delivered"], tel_a87["unresponded_offers"], tel_a87["traceable_adopted"]), (1, 1, 0))
            self.assertEqual((tel_a160["offers_delivered"], tel_a160["traceable_adopted"]), (1, 1))

            tel_b463 = v62_rounds.summarize_delta_telemetry(conn, ARM_B_RID, as_of_seq=463)
            tel_b464 = v62_rounds.summarize_delta_telemetry(conn, ARM_B_RID, as_of_seq=464)
            tel_b468 = v62_rounds.summarize_delta_telemetry(conn, ARM_B_RID, as_of_seq=468)
            tel_b_end = v62_rounds.summarize_delta_telemetry(conn, ARM_B_RID)
            self.assertEqual((tel_b463["offers_delivered"], tel_b463["traceable_adopted"]), (1, 1))
            self.assertEqual((tel_b464["offers_delivered"], tel_b464["traceable_adopted"]), (1, 1))
            self.assertEqual((tel_b468["offers_delivered"], tel_b468["unresponded_offers"], tel_b468["traceable_adopted"]), (2, 1, 1))
            # Arm B's closing turn on discriminate_or_expand MUST count as unknown_attribution, NOT traceable_adopted!
            self.assertEqual((tel_b_end["offers_delivered"], tel_b_end["traceable_adopted"], tel_b_end["unknown_attribution"]), (2, 1, 1))

    def test_05_ws4_aliases_read_with_catalog_ranking_and_tool_diagnostics(self):
        # 1. B5 _aliases structured reasons + public_field.
        cases = [
            ({"op": "open_branch", "hypothesis": "H"}, "branch", "missing_local_subject_name"),
            ({"op": "open_branch", "branch": "bad_without_prefix", "hypothesis": "H"}, "branch", "invalid_local_subject_name"),
        ]
        for op, field_name, exp_reason in cases:
            with self.assertRaises(SchemaInvalid) as cm:
                v6_graph._aliases([op], "req-b5")
            self.assertEqual(cm.exception.details.get("reason"), exp_reason)
            self.assertEqual(cm.exception.details.get("public_field"), f"ops[0].{field_name}")

        with self.assertRaises(SchemaInvalid) as cm_dup:
            v6_graph._aliases(
                [
                    {"op": "open_branch", "branch": "local:b1", "hypothesis": "H1"},
                    {"op": "open_branch", "branch": "local:b1", "hypothesis": "H2"},
                ],
                "req-b5-dup",
            )
        self.assertEqual(cm_dup.exception.details.get("reason"), "duplicate_local_subject_name")
        self.assertEqual(cm_dup.exception.details.get("public_field"), "ops[1].branch")

        # 2. material_read_tool routing.
        self.assertEqual(v62_sources.material_read_tool("feeder_north.json", origin="UPLOAD"), "gx_read_artifact")
        self.assertEqual(v62_sources.material_read_tool("notes.txt", origin="UPLOAD"), "gx_read_source")
        self.assertEqual(v62_sources.material_read_tool("paper.pdf", origin="UPLOAD"), "gx_read_source")
        self.assertEqual(v62_sources.material_read_tool("summary.md", origin="UPLOAD"), "gx_read_source")
        self.assertEqual(v62_sources.material_read_tool("balance.json", origin="JOB_OUTPUT"), "gx_read_source")

        # 3. B6 catalog ranking + Chinese "时间序列" isolation + _tool_call_diagnostics on real Arm A/B.
        if ARM_AB_DB.exists():
            conn = self.enterContext(closing(sqlite3.connect(f"file:{ARM_AB_DB}?mode=ro&immutable=1", uri=True)))
            conn.row_factory = sqlite3.Row
            diag_a_hist = research_report._tool_call_diagnostics(conn, ARM_A_RID, as_of_seq=100)
            self.assertFalse(diag_a_hist["cursor_bounded"])
            self.assertIsNone(diag_a_hist["total_errors"])
            diag_a = research_report._tool_call_diagnostics(conn, ARM_A_RID, as_of_seq=327)
            diag_b = research_report._tool_call_diagnostics(conn, ARM_B_RID, as_of_seq=513)
            self.assertTrue(diag_a["cursor_bounded"])
            self.assertEqual(diag_a["total_errors"], 19)
            self.assertEqual(diag_a["stage_claim_failures"], 0)
            self.assertEqual(diag_a["read_source_errors"], 9)
            self.assertEqual(diag_b["total_errors"], 18)
            self.assertEqual(diag_b["stage_claim_failures"], 6)
            self.assertEqual(diag_b["read_source_errors"], 8)

            ctx_ref = conn.execute(
                "SELECT context_ref FROM v6_decision_tasks WHERE run_id=? ORDER BY rowid LIMIT 1", (ARM_A_RID,)
            ).fetchone()[0]
            brief = json.loads(
                conn.execute("SELECT snapshot_json FROM research_contexts WHERE context_ref=?", (ctx_ref,)).fetchone()[0]
            )
            inputs = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (ARM_A_RID,)).fetchone()[0])[
                "inputs"
            ]

            # capability_summary puts meter-telemetry-ingest@1 at #1 in top_ready_methods.
            summ = capability_summary.build_summary(conn, ARM_A_RID, brief, inputs)
            self.assertEqual(summ["top_ready_methods"][0]["ref"], "meter-telemetry-ingest@1")

            # Unscoped browse puts BOTH meter methods in top 10 (ahead of colabfold-af2-fold@3).
            unscoped = catalog_index.query(conn, ARM_A_RID, brief, {"limit": 10}, inputs)
            top10_refs = [it["reference"] for it in unscoped["items"]]
            self.assertIn("meter-telemetry-ingest@1", top10_refs)
            self.assertIn("meter-energy-balance@1", top10_refs)

            # Explicit query="meter": meter-energy-balance@1 and meter-telemetry-ingest@1 rank #1/#2 with full recall!
            q_meter = catalog_index.query(conn, ARM_A_RID, brief, {"query": "meter", "limit": 10}, inputs)
            self.assertGreaterEqual(q_meter["total"], 40)
            self.assertEqual(q_meter["items"][0]["reference"], "meter-energy-balance@1")
            self.assertEqual(q_meter["items"][1]["reference"], "meter-telemetry-ingest@1")

            # Codex R01 #3: Chinese compound "时间序列" ranks meter-telemetry-ingest@1 #1 while keeping 100%
            # full-pagination recall of all weaker "序列" fallback items (zero recall narrowing!).
            ts_all_refs, ts_off = [], 0
            while True:
                q_ts = catalog_index.query(conn, ARM_A_RID, brief, {"query": "时间序列", "limit": 15, "offset": ts_off}, inputs)
                ts_all_refs.extend(it["reference"] for it in q_ts["items"])
                if q_ts["next_offset"] is None:
                    break
                ts_off = q_ts["next_offset"]
            self.assertEqual(ts_all_refs[0], "meter-telemetry-ingest@1")
            self.assertGreaterEqual(len(ts_all_refs), 60)
            self.assertTrue(any("mpnn-sequence-design" in r for r in ts_all_refs[1:]))

            # Explicit version lookup & pagination integrity preserved.
            q_ver = catalog_index.query(conn, ARM_A_RID, brief, {"query": "colabfold-af2-fold@3", "limit": 5}, inputs)
            self.assertEqual(q_ver["items"][0]["reference"], "colabfold-af2-fold@3")
            page1 = catalog_index.query(conn, ARM_A_RID, brief, {"query": "meter", "limit": 15, "offset": 0}, inputs)
            page2 = catalog_index.query(conn, ARM_A_RID, brief, {"query": "meter", "limit": 15, "offset": 15}, inputs)
            self.assertEqual(page1["total"], page2["total"])
            self.assertTrue(set(x["reference"] for x in page1["items"]).isdisjoint(x["reference"] for x in page2["items"]))


if __name__ == "__main__":
    unittest.main()
