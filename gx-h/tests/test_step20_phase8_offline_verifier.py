"""Unit tests & mandatory negative controls for Step 20 (Phase 8 Track 8D) offline verifier.

Enforces:
  1. Strict Track 8C gx_core budget guard: baseline 03e2a5dc locked at 547fa42d1a360e824cf8cf2561a1599d94239f25;
     only approved Arm 1 (+1 LOC limit description in gx-h/gx_core/p0/v62_native.py) may differ under gx-h/gx_core.
  2. Three mandatory negative controls on verify_cross_run_reuse_conn:
     (a) missing provenance_json.parent_artifact_refs -> fails closed (0 counted),
     (b) missing or mismatched parent_sha256s -> fails closed (0 counted),
     (c) equal-size distinct sets (|delivered|=4, |bound_or_cited|=4, intersection=3) -> 2x2 = (3,1,1,1), sets_identical=False.
  3. Dual M3 denominator: 0 transferred outputs -> N/A (not 0/0 error).
  4. Stage-2 M4 literal-reason platform autocancellation filter.
  5. Outbound host + substring scan positive controls.
  6. Historical b02 fixture regression (when host DB exists): exact (53, 1, 1, 5) & 67 verified edges,
     plus exact per-run TOOL_OUTPUT_CONFIRMED repeat rates (R1 28/2064, R2 32/1094).
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from tests import step20_phase8_eval_lib as ev

LOCKED_BASELINE_COMMIT = "03e2a5dc0dd0fbd7c050fb1f8710aab1a9944845"
LOCKED_PHASE8_END_COMMIT = "1ae39c6a520c7ea5ae02f9fb83dacc0f6beee4ee"
LOCKED_GX_CORE_TREE = "547fa42d1a360e824cf8cf2561a1599d94239f25"
APPROVED_8C_CORE_FILE = "gx-h/gx_core/p0/v62_native.py"
REPO_ROOT = Path(__file__).resolve().parents[2]
B02_DB = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step19_7c_bio_live/workspaces/b02/state/gx.db")


def _make_min_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE artifacts (
            artifact_ref TEXT, run_id TEXT, origin TEXT, sha256 TEXT, provenance_json TEXT, published INTEGER
        );
        CREATE TABLE events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, kind TEXT, ts TEXT, actor TEXT, subject_id TEXT, payload_json TEXT
        );
        CREATE TABLE v6_decisions (run_id TEXT, decision_ref TEXT, request_json TEXT);
        CREATE TABLE jobs (run_id TEXT, job_id TEXT, submit_intent_json TEXT);
        CREATE TABLE v6_nodes (run_id TEXT, node_id TEXT, spec_json TEXT);
        CREATE TABLE v62_module_reports (run_id TEXT, report_ref TEXT, receipt_json TEXT);
        CREATE TABLE p0_derived_transforms (
            run_id TEXT, artifact_ref TEXT, artifact_sha256 TEXT, parent_refs_json TEXT, parent_sha256s_json TEXT
        );
        """
    )


class TestStep20Phase8OfflineVerifier(unittest.TestCase):
    def test_01_gx_core_locked_track8c_budget(self) -> None:
        base_tree = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", f"{LOCKED_BASELINE_COMMIT}:gx-h/gx_core"], text=True
        ).strip()
        self.assertEqual(base_tree, LOCKED_GX_CORE_TREE)
        phase8_range = f"{LOCKED_BASELINE_COMMIT}..{LOCKED_PHASE8_END_COMMIT}"
        changed = [
            line.strip()
            for line in subprocess.check_output(
                ["git", "-C", str(REPO_ROOT), "diff", "--name-only", phase8_range, "--", "gx-h/gx_core"],
                text=True,
            ).splitlines()
            if line.strip()
        ]
        self.assertEqual(changed, [APPROVED_8C_CORE_FILE], f"Unexpected gx_core diff scope in {phase8_range}: {changed}")
        numstat = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", "--numstat", phase8_range, "--", APPROVED_8C_CORE_FILE],
            text=True,
        ).strip()
        added, deleted, _ = numstat.split("\t")
        self.assertEqual((int(added), int(deleted)), (1, 0), f"Expected exact +1/-0 LOC Track 8C Arm 1 diff, got {numstat}")

    def test_02_negative_controls_missing_ref_missing_sha_and_equal_size_distinct_sets(self) -> None:
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        _make_min_schema(con)

        # Seed 6 parent JOB_OUTPUTs and 6 transferred INGEST artifacts in child run
        shas = {f"gxa_p{i}": f"{i:064x}" for i in range(1, 7)}
        for ref, sha in shas.items():
            con.execute(
                "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
                (f"orig_{ref}", "run_parent", "JOB_OUTPUT", sha, "{}"),
            )
            con.execute(
                "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
                (ref, "run_child", "INGEST", sha, json.dumps({"role": f"prior_0{ref[-1]}_item"})),
            )

        # Delivered set: {p1, p2, p3, p4} (size 4)
        for ref in ("gxa_p1", "gxa_p2", "gxa_p3", "gxa_p4"):
            con.execute(
                "INSERT INTO events (run_id, kind, ts, actor, subject_id, payload_json) VALUES (?,?,?,?,?,?)",
                ("run_child", "gx.evidence.delivered", "2026-12-20T00:00:00Z", "lead", ref, "{}"),
            )

        # Explicit 6-class ref: p5 (NOT delivered -> proves equal-size distinct sets!)
        con.execute(
            "INSERT INTO v6_decisions VALUES (?,?,?)",
            ("run_child", "dec1", json.dumps({"decision": {"evidence_refs": ["gxa_p5"], "ops": []}})),
        )

        # Valid published transform binding {p1, p2, p3} with exact both-side parent_artifact_refs & shas
        valid_refs = ["gxa_p1", "gxa_p2", "gxa_p3"]
        valid_shas = {r: shas[r] for r in valid_refs}
        con.execute(
            "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
            (
                "gxa_dt_ok",
                "run_child",
                "DERIVED",
                "a" * 64,
                json.dumps({"parent_artifact_refs": valid_refs, "parent_sha256s": valid_shas}),
            ),
        )
        con.execute(
            "INSERT INTO p0_derived_transforms VALUES (?,?,?,?,?)",
            ("run_child", "gxa_dt_ok", "a" * 64, json.dumps(valid_refs), json.dumps(valid_shas)),
        )

        # NEGATIVE CONTROL A: p4 has parent_refs_json & parent_sha256s_json, but MISSING from provenance.parent_artifact_refs
        con.execute(
            "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
            (
                "gxa_dt_missing_ref",
                "run_child",
                "DERIVED",
                "b" * 64,
                json.dumps({"parent_refs": ["gxa_p4"], "parent_sha256s": {"gxa_p4": shas["gxa_p4"]}}),
            ),
        )
        con.execute(
            "INSERT INTO p0_derived_transforms VALUES (?,?,?,?,?)",
            ("run_child", "gxa_dt_missing_ref", "b" * 64, json.dumps(["gxa_p4"]), json.dumps({"gxa_p4": shas["gxa_p4"]})),
        )

        # NEGATIVE CONTROL B: p6 has parent_artifact_refs, but MISSING provenance parent_sha256s
        con.execute(
            "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
            (
                "gxa_dt_missing_sha",
                "run_child",
                "DERIVED",
                "c" * 64,
                json.dumps({"parent_artifact_refs": ["gxa_p6"]}),
            ),
        )
        con.execute(
            "INSERT INTO p0_derived_transforms VALUES (?,?,?,?,?)",
            ("run_child", "gxa_dt_missing_sha", "c" * 64, json.dumps(["gxa_p6"]), json.dumps({"gxa_p6": shas["gxa_p6"]})),
        )

        res = ev.verify_cross_run_reuse_conn(con, "run_parent", "run_child")
        con.close()

        # Assert negative controls A & B failed closed
        pb = res["published_python_transform_parent_bindings"]
        self.assertEqual(pb["unique_transferred_refs_bound"], 3)
        self.assertEqual(pb["verified_parent_binding_edges"], 3)
        self.assertEqual(pb["unverified_missing_provenance_parent_artifact_refs"], 1)
        self.assertEqual(pb["unverified_sha_mismatch_or_missing"], 1)

        # Assert negative control C: |delivered|=4, |bound_or_cited|=4, intersection=3 -> (3, 1, 1, 1)
        c2 = res["contingency_2x2"]
        self.assertEqual(res["delivery"]["delivered_count"], 4)
        self.assertEqual(c2["delivered_and_bound_or_cited"], 3)
        self.assertEqual(c2["delivered_and_neither"], 1)
        self.assertEqual(c2["not_delivered_and_bound_or_cited"], 1)
        self.assertEqual(c2["not_delivered_and_neither"], 1)
        self.assertFalse(c2["sets_identical"])

    def test_02b_negative_control_wrong_parent_or_unmatched_sha256_fails_closed(self) -> None:
        """Codex Final R01 Catch #1: self-consistent child prior_result with SHA-256 B when parent_rid
        only published JOB_OUTPUT SHA-256 A MUST fail closed (0 verified edges, 0 2x2 reuse credit)."""
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        _make_min_schema(con)

        sha_a = "a" * 64
        sha_b = "b" * 64
        con.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,1)", ("gxa_parent_a", "run_parent", "JOB_OUTPUT", sha_a, "{}"))
        con.execute(
            "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
            ("gxa_child_b", "run_child", "INGEST", sha_b, json.dumps({"role": "prior_result"})),
        )
        con.execute(
            "INSERT INTO events (run_id, kind, ts, actor, subject_id, payload_json) VALUES (?,?,?,?,?,?)",
            ("run_child", "gx.evidence.delivered", "2026-12-20T00:00:00Z", "gx", "gxa_child_b", "{}"),
        )
        # Child transform & provenance are internally consistent on B, yet B is NOT in run_parent!
        con.execute(
            "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
            ("gxa_t_wrong", "run_child", "HOST_PUT", "c" * 64, json.dumps({"parent_artifact_refs": ["gxa_child_b"], "parent_sha256s": {"gxa_child_b": sha_b}})),
        )
        con.execute(
            "INSERT INTO p0_derived_transforms VALUES (?,?,?,?,?)",
            ("run_child", "gxa_t_wrong", "c" * 64, json.dumps(["gxa_child_b"]), json.dumps({"gxa_child_b": sha_b})),
        )
        res = ev.verify_cross_run_reuse_conn(con, "run_parent", "run_child")
        con.close()

        self.assertEqual(res["declared_prior_result_count"], 1)
        self.assertEqual(res["transferred_parent_sha256_matched_parent_job_output"], 0)
        self.assertEqual(res["unmatched_parent_job_output_count"], 1)
        self.assertEqual(res["unmatched_parent_refs"], ["gxa_child_b"])
        self.assertEqual(res["published_python_transform_parent_bindings"]["verified_parent_binding_edges"], 0)
        self.assertEqual(res["contingency_2x2"]["delivered_and_bound_or_cited"], 0)
        self.assertFalse(res["contingency_2x2"]["sets_identical"])
        self.assertIn("unscoreable_unmatched_parent_sha256", res["contingency_2x2_status"])

        # Codex Final R02 Catch #1a: same SHA-256 in parent_rid, but published=0 -> MUST fail closed (0 verified edges)!
        con2 = sqlite3.connect(":memory:")
        con2.row_factory = sqlite3.Row
        _make_min_schema(con2)
        con2.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,0)", ("gxa_p_unpub", "run_parent", "JOB_OUTPUT", sha_a, "{}"))
        con2.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,1)", ("gxa_c_unpub", "run_child", "INGEST", sha_a, json.dumps({"role": "prior_result"})))
        con2.execute(
            "INSERT INTO events (run_id, kind, ts, actor, subject_id, payload_json) VALUES (?,?,?,?,?,?)",
            ("run_child", "gx.evidence.delivered", "2026-12-20T00:00:00Z", "gx", "gxa_c_unpub", "{}"),
        )
        con2.execute(
            "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
            ("gxa_t_unpub", "run_child", "HOST_PUT", "d" * 64, json.dumps({"parent_artifact_refs": ["gxa_c_unpub"], "parent_sha256s": {"gxa_c_unpub": sha_a}})),
        )
        con2.execute(
            "INSERT INTO p0_derived_transforms VALUES (?,?,?,?,?)",
            ("run_child", "gxa_t_unpub", "d" * 64, json.dumps(["gxa_c_unpub"]), json.dumps({"gxa_c_unpub": sha_a})),
        )
        res_unpub = ev.verify_cross_run_reuse_conn(con2, "run_parent", "run_child")
        con2.close()
        self.assertEqual(res_unpub["declared_prior_result_count"], 1)
        self.assertEqual(res_unpub["transferred_parent_sha256_matched_parent_job_output"], 0)
        self.assertEqual(res_unpub["unmatched_parent_job_output_count"], 1)
        self.assertEqual(res_unpub["published_python_transform_parent_bindings"]["verified_parent_binding_edges"], 0)
        self.assertEqual(res_unpub["contingency_2x2"]["delivered_and_bound_or_cited"], 0)
        self.assertFalse(res_unpub["contingency_2x2"]["sets_identical"])

        # Codex Final R02 Catch #1b: mixed parent (published=1 A + published=0 B) -> ONLY A scores (1 verified edge, 1 unmatched)!
        con3 = sqlite3.connect(":memory:")
        con3.row_factory = sqlite3.Row
        _make_min_schema(con3)
        con3.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,1)", ("gxa_p_pub_a", "run_parent", "JOB_OUTPUT", sha_a, "{}"))
        con3.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,0)", ("gxa_p_unpub_b", "run_parent", "JOB_OUTPUT", sha_b, "{}"))
        con3.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,1)", ("gxa_c_a", "run_child", "INGEST", sha_a, json.dumps({"role": "prior_result"})))
        con3.execute("INSERT INTO artifacts VALUES (?,?,?,?,?,1)", ("gxa_c_b", "run_child", "INGEST", sha_b, json.dumps({"role": "prior_result"})))
        for cref in ("gxa_c_a", "gxa_c_b"):
            con3.execute(
                "INSERT INTO events (run_id, kind, ts, actor, subject_id, payload_json) VALUES (?,?,?,?,?,?)",
                ("run_child", "gx.evidence.delivered", "2026-12-20T00:00:00Z", "gx", cref, "{}"),
            )
        con3.execute(
            "INSERT INTO artifacts VALUES (?,?,?,?,?,1)",
            ("gxa_t_mix", "run_child", "HOST_PUT", "e" * 64, json.dumps({"parent_artifact_refs": ["gxa_c_a", "gxa_c_b"], "parent_sha256s": {"gxa_c_a": sha_a, "gxa_c_b": sha_b}})),
        )
        con3.execute(
            "INSERT INTO p0_derived_transforms VALUES (?,?,?,?,?)",
            ("run_child", "gxa_t_mix", "e" * 64, json.dumps(["gxa_c_a", "gxa_c_b"]), json.dumps({"gxa_c_a": sha_a, "gxa_c_b": sha_b})),
        )
        res_mix = ev.verify_cross_run_reuse_conn(con3, "run_parent", "run_child")
        con3.close()
        self.assertEqual(res_mix["declared_prior_result_count"], 2)
        self.assertEqual(res_mix["transferred_parent_sha256_matched_parent_job_output"], 1)
        self.assertEqual(res_mix["unmatched_parent_job_output_count"], 1)
        self.assertEqual(res_mix["unmatched_parent_refs"], ["gxa_c_b"])
        self.assertEqual(res_mix["published_python_transform_parent_bindings"]["verified_parent_binding_edges"], 1)
        self.assertEqual(res_mix["contingency_2x2"]["delivered_and_bound_or_cited"], 1)
        self.assertEqual(res_mix["contingency_2x2"]["total"], 1)

    def test_03_dual_m3_denominator_zero_transferred_outputs(self) -> None:
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        _make_min_schema(con)
        res = ev.verify_cross_run_reuse_conn(con, "run_p", "run_c")
        con.close()
        self.assertEqual(res["transferred_parent_outputs"], 0)
        self.assertIn("N/A", res["contingency_2x2_status"])

    def test_04_stage2_m4_literal_reason_platform_autocancel_filter(self) -> None:
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        _make_min_schema(con)
        con.execute(
            "INSERT INTO events (run_id, kind, ts, actor, subject_id, payload_json) VALUES (?,?,?,?,?,?)",
            ("r1", "task.transition", "2026-12-20T00:00:01Z", "gx", "gxt_1", json.dumps({"to": "CANCELLED", "reason": "Operator assigned a new material"})),
        )
        con.execute(
            "INSERT INTO events (run_id, kind, ts, actor, subject_id, payload_json) VALUES (?,?,?,?,?,?)",
            ("r1", "task.transition", "2026-12-20T00:00:02Z", "gx", "gxt_2", json.dumps({"to": "CANCELLED", "reason": "A new scoped material grant was assigned"})),
        )
        con.execute(
            "INSERT INTO events (run_id, kind, ts, actor, subject_id, payload_json) VALUES (?,?,?,?,?,?)",
            ("r1", "v6.decision.committed", "2026-12-20T00:00:03Z", "lead", "d2", json.dumps({"decision_id": "gxa_d2"})),
        )
        con.execute(
            "INSERT INTO v6_decisions VALUES (?,?,?)",
            ("r1", "gxa_d2", json.dumps({"decision": {"mode": "amend", "ops": [{"op": "stop_branch", "branch": "b1"}], "evidence_refs": ["gxa_new"]}})),
        )
        out = ev.audit_stage2_m4_separation_conn(con, "r1", 1)
        con.close()
        self.assertEqual(len(out["platform_autocancellations"]), 2)
        self.assertEqual(len(out["non_platform_cancellations"]), 0)
        self.assertEqual(len(out["post_delivery_lead_decisions"]), 1)
        self.assertEqual(out["post_delivery_lead_decisions"][0]["stopped_branches"], ["b1"])

    def test_04b_stage2_m4_top_level_events_columns_and_batch_window(self) -> None:
        """Architect Final R01 Catch #1: real GX task.transition rows store prev_state/new_state/reason
        in top-level events columns with payload_json='{}', and multi-file Stage-2 batches must start at
        the FIRST v621.material.assigned event (matching s1b events 117 & 124)."""
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript(
            """
            CREATE TABLE events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT, ts TEXT, kind TEXT, actor TEXT, subject_kind TEXT, subject_id TEXT,
                prev_state TEXT, new_state TEXT, reason TEXT, payload_json TEXT
            );
            CREATE TABLE v6_decisions (run_id TEXT, decision_ref TEXT, request_json TEXT);
            """
        )
        con.execute(
            "INSERT INTO events (event_id, run_id, ts, kind, actor, subject_kind, subject_id, prev_state, new_state, reason, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (116, "r_s1b", "2026-12-20T00:01:00Z", "v621.material.assigned", "op", "artifact", "gxa_csv", None, None, None, "{}"),
        )
        con.execute(
            "INSERT INTO events (event_id, run_id, ts, kind, actor, subject_kind, subject_id, prev_state, new_state, reason, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (117, "r_s1b", "2026-12-20T00:01:01Z", "task.transition", "gx", "task", "gxt_plan1", "CLAIMED", "CANCELLED", "Operator assigned a new material", "{}"),
        )
        con.execute(
            "INSERT INTO events (event_id, run_id, ts, kind, actor, subject_kind, subject_id, prev_state, new_state, reason, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (123, "r_s1b", "2026-12-20T00:01:02Z", "v621.material.assigned", "op", "artifact", "gxa_dict", None, None, None, "{}"),
        )
        con.execute(
            "INSERT INTO events (event_id, run_id, ts, kind, actor, subject_kind, subject_id, prev_state, new_state, reason, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (124, "r_s1b", "2026-12-20T00:01:03Z", "task.transition", "gx", "task", "gxt_plan2", "CLAIMED", "CANCELLED", "Operator assigned a new material", "{}"),
        )
        # Auto-detect full batch starting at event 116!
        out = ev.audit_stage2_m4_separation_conn(con, "r_s1b", after_event_id=None)
        con.close()
        self.assertEqual(out["after_event_id"], 116)
        self.assertEqual(out["material_assignment_event_ids"], [116, 123])
        self.assertEqual([c["event_id"] for c in out["platform_autocancellations"]], [117, 124])
        self.assertEqual(out["non_platform_cancellations"], [])

        # Also verify against frozen host Study 1 DBs when present
        s1a_db = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step20_phase8_surfrad/study1_runs/s1a_pre_study2_archive/gx.db")
        s1b_db = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step20_phase8_surfrad/study1_runs/workspaces/s1b/state/gx.db")
        if s1a_db.is_file() and s1b_db.is_file():
            con_a = ev.open_ro(s1a_db)
            try:
                out_a = ev.audit_stage2_m4_separation_conn(con_a, "gxr_01maawzdpzstsa9tds", after_event_id=None)
                self.assertEqual(out_a["after_event_id"], 94)
                self.assertEqual(out_a["material_assignment_event_ids"], [94, 97, 119])
                self.assertEqual(len(out_a["platform_autocancellations"]), 0)
            finally:
                con_a.close()
            con_b = ev.open_ro(s1b_db)
            try:
                out_b = ev.audit_stage2_m4_separation_conn(con_b, "gxr_01maawzdq4d5p2hve0", after_event_id=None)
                self.assertEqual(out_b["after_event_id"], 116)
                self.assertEqual(out_b["material_assignment_event_ids"], [116, 123, 149])
                self.assertEqual([c["event_id"] for c in out_b["platform_autocancellations"]], [117, 124])
            finally:
                con_b.close()

    def test_05_outbound_and_substring_scan_with_positive_controls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "clean.db"
            con = sqlite3.connect(p)
            con.execute("CREATE TABLE notes (id INTEGER, body TEXT)")
            con.execute("INSERT INTO notes VALUES (1, 'normal irradiance observation')")
            con.commit()
            con.close()
            res = ev.audit_outbound_and_leakage_scan(p)
            self.assertEqual(res["status"], "current_scan_no_hits_with_verified_positive_controls")
            self.assertTrue(res["positive_controls"]["substring_detected"])
            self.assertTrue(res["positive_controls"]["outbound_host_detected"])
            self.assertEqual(res["substring_hits"], [])
            self.assertEqual(res["outbound_host_hits"], [])

    def test_06_historical_b02_fixture_exact_regression(self) -> None:
        if not B02_DB.is_file():
            self.skipTest("b02 historical DB not present on this host")
        reuse = ev.verify_cross_run_reuse(B02_DB, "gxr_01maa48r5xxnag1x00", "gxr_01maaaqvvharf7bh23")
        c2 = reuse["contingency_2x2"]
        self.assertEqual(
            (c2["delivered_and_bound_or_cited"], c2["delivered_and_neither"], c2["not_delivered_and_bound_or_cited"], c2["not_delivered_and_neither"]),
            (53, 1, 1, 5),
        )
        self.assertEqual(reuse["published_python_transform_parent_bindings"]["verified_parent_binding_edges"], 67)
        self.assertEqual(reuse["published_python_transform_parent_bindings"]["max_single_transform_bound_refs"], 48)
        con = ev.open_ro(B02_DB)
        try:
            m1 = ev.extract_m2_per_run_telemetry_conn(con, "gxr_01maa48r5xxnag1x00")
            m2 = ev.extract_m2_per_run_telemetry_conn(con, "gxr_01maaaqvvharf7bh23")
        finally:
            con.close()
        self.assertEqual(m1["confirmed_same_reader_same_turn_repeats"]["repeat_count"], 28)
        self.assertEqual(m1["confirmed_same_reader_same_turn_repeats"]["confirmed_dedup_total"], 2064)
        self.assertEqual(m2["confirmed_same_reader_same_turn_repeats"]["repeat_count"], 32)
        self.assertEqual(m2["confirmed_same_reader_same_turn_repeats"]["confirmed_dedup_total"], 1094)


if __name__ == "__main__":
    unittest.main()
