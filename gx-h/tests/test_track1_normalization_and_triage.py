"""Track 1 Item 3 tests: in-place alias normalization before auth/material/budget/idempotency,
explicit naming of missing independent input B, causal post-fix recurrence excluding pre-queued
sibling seeds, active Lead diagnostic help, auto-close + history archival on success (keeping
substantive counterevidence), and both OPEN / unseen_module_report closeout paths."""
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v622.test_close import CloseStudy, close_decision
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied, StaleRevision
from gx_core.p0 import fault_triage, v6_decisions, v6_jobs, v6_native, v62_modules, v62_native
from gx_core.persistence import store
from tests.test_wave2_brain_autonomy import _open_adhoc_module, _open_wave25_study


class TestTrack1NormalizationAndTriage(unittest.TestCase):
    def test_in_place_normalization_respects_auth_materials_and_names_missing_input_b(self):
        study = _open_wave25_study(self)
        cif_ref = study.materials[0]
        m = _open_adhoc_module(study, "norm-seat", inputs=study.materials)
        w = study.next_actor(m["scope"])

        # 1) Unauthorized/unvisible material still refused AFTER in-place alias normalization!
        bad_mat = {
            "summary": "Normalize top-level summary + op aliases then check visibility.",
            "operations": [
                {
                    "op": "submit_job",
                    "method_id": "af3-msa-template-search@3",
                    "input_refs": ["gxa_nonexistent_secret_ref"],
                    "purpose": "Should fail scope/visibility check.",
                }
            ],
        }
        with self.assertRaises((ScopeDenied, SchemaInvalid)):
            study.call(w, v6_native.DECIDE, {"decision": bad_mat}, "norm-bad-mat")

        # 2) Missing independent required input B ('target_spec') on active macrocycle-stage1-filter@9
        #    MUST explicitly name 'target_spec' (B), NOT 'structure' (A)!
        missing_b = {
            "rationale": "Supply structure A only, omitting required target_spec B.",
            "ops": [
                {
                    "op": "add_node",
                    "node": "local:s1_missing_b",
                    "capability": "macrocycle-stage1-filter@9",
                    "inputs": {"structure": cif_ref},
                    "question": "Test missing independent input B.",
                }
            ],
        }
        with self.assertRaises(SchemaInvalid) as exc_b:
            study.call(w, v6_native.DECIDE, {"decision": missing_b}, "missing-b")
        details = exc_b.exception.details
        self.assertIn("target_spec", str(exc_b.exception.message))
        receipt = details.get("prerequisite_receipt") or {}
        if receipt:
            self.assertEqual(receipt["missing_prerequisite"]["role"], "target_spec")
            self.assertEqual(receipt["missing_prerequisite"]["input_port"], "in.target_spec")
        else:
            self.assertEqual(details.get("role"), "target_spec")

    def test_prequeued_sibling_seed_is_not_post_fix_recurrence_while_real_fix_recurrence_is(self):
        study = _open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        assets = ArtifactService(conn)
        struct_a = study.materials[0]
        struct_b = assets.put(
            run_id=rid, kind="structure", media_type="chemical/x-mmcif",
            content="data_sib\n#\n", origin="INGEST", put_by="test",
        ).artifact_ref
        ts_ref = assets.put(
            run_id=rid, kind="gx_target_spec", media_type="application/json",
            content=ids.canonical_json({"schema": "gx.target_spec/2", "target_id": "T1"}),
            origin="INGEST", put_by="test",
        ).artifact_ref
        study.call(study.lead, v6_native.DECIDE, {"decision": {"rationale": "Await inputs.", "evidence_refs": [], "ops": []}}, "wait-inputs")
        for idx, extra in enumerate((struct_b, ts_ref), start=1):
            from gx_core.p0 import v6_goal
            v6_goal.record_observation(conn, rid, extra, source=f"fixture-{idx}")
        lead1 = study.next_actor("run")

        # Queue TWO sibling seeds in the SAME initial decision (seed_1 and pre-queued sibling seed_2!)
        dec_init = study.call(
            lead1,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Launch two parallel seeds before any failure feedback exists.",
                    "evidence_refs": [struct_a, struct_b, ts_ref],
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:seed_1",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": struct_a, "target_spec": ts_ref},
                            "parameters": {},
                            "question": "Seed 1.",
                        },
                        {
                            "op": "add_node",
                            "node": "local:seed_2",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": struct_b, "target_spec": ts_ref},
                            "parameters": {},
                            "question": "Pre-queued sibling seed 2 (different input/seed!).",
                        },
                    ],
                }
            },
            "queue-two-seeds",
        )
        n1 = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (dec_init["aliases"]["local:seed_1"],)).fetchone()
        n2 = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (dec_init["aliases"]["local:seed_2"],)).fetchone()

        # Seed 1 fails first
        v6_jobs._finish(conn, n1, "FAILED", job_id=None, job_status="FAILED",
                        reason="RUNTIME_ERROR: mysterious residue mismatch on cyclic closure")
        # Pre-queued sibling seed 2 fails LATER with same cause (and DIFFERENT input_sig!)
        v6_jobs._finish(conn, n2, "FAILED", job_id=None, job_status="FAILED",
                        reason="RUNTIME_ERROR: mysterious residue mismatch on cyclic closure")

        inc = conn.execute(
            "SELECT * FROM p0_fault_incidents WHERE run_id=? AND capability_id='macrocycle-stage1-filter@9'",
            (rid,),
        ).fetchone()
        self.assertIsNotNone(inc)
        # MUST coalesce into occurrence_count=2, fix_attempts=0, NOT post_fix_recurrence_unknown, ZERO diagnostic wake!
        self.assertEqual(inc["occurrence_count"], 2)
        self.assertEqual(inc["fix_attempts"], 0)
        self.assertEqual(inc["classification"], "recoverable_downstream_fault")
        diag_count = conn.execute(
            "SELECT COUNT(*) FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
            (rid,),
        ).fetchone()[0]
        self.assertEqual(diag_count, 0)

        # NOW Lead receives the failure feedback in a refreshed brief, applies a corrective fix, and THAT job fails!
        struct_fix = assets.put(
            run_id=rid, kind="structure", media_type="chemical/x-mmcif",
            content="data_fix\n#\n", origin="INGEST", put_by="test",
        ).artifact_ref
        from gx_core.p0 import v6_goal
        v6_goal.record_observation(conn, rid, struct_fix, source="fix-input")
        lead2b = study.next_actor("run")
        dec_fix = study.call(
            lead2b,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Apply corrective input fix after seeing seed_1/seed_2 failure feedback.",
                    "evidence_refs": [struct_fix, ts_ref],
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:seed_fix",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": struct_fix, "target_spec": ts_ref},
                            "parameters": {},
                            "question": "Corrective retry after feedback.",
                        }
                    ],
                }
            },
            "apply-fix-after-feedback",
        )
        n_fix = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (dec_fix["aliases"]["local:seed_fix"],)).fetchone()
        v6_jobs._finish(conn, n_fix, "FAILED", job_id=None, job_status="FAILED",
                        reason="RUNTIME_ERROR: mysterious residue mismatch on cyclic closure")

        inc_after = conn.execute(
            "SELECT * FROM p0_fault_incidents WHERE incident_id=?", (inc["incident_id"],)
        ).fetchone()
        self.assertEqual(inc_after["fix_attempts"], 1)
        self.assertEqual(inc_after["classification"], "post_fix_recurrence_unknown")
        # Exactly ONE read-only diagnostic sub-seat opened!
        diag_mods = conn.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
            (rid,),
        ).fetchall()
        self.assertEqual(len(diag_mods), 1)
        self.assertEqual(diag_mods[0]["status"], "OPEN")

        # Now original operation SUCCEEDS -> auto-closes diagnostic sub-seat AND moves technical alert to history!
        lead3 = study.next_actor("run")
        dec_ok = study.call(
            lead3,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Retry after resolving issue.",
                    "evidence_refs": [struct_fix, ts_ref],
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:seed_ok",
                            "capability": "macrocycle-stage1-filter@9",
                            "inputs": {"structure": struct_fix, "target_spec": ts_ref},
                            "parameters": {},
                            "question": "Working attempt.",
                        }
                    ],
                }
            },
            "working-attempt",
        )
        n_ok = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (dec_ok["aliases"]["local:seed_ok"],)).fetchone()
        v6_jobs._finish(conn, n_ok, "SUCCEEDED", job_id=None, job_status="SUCCEEDED", result=struct_fix)

        # Diagnostic seat auto-closed (no longer OPEN!), active brief_incidents is EMPTY, archived in history!
        self.assertEqual(
            conn.execute("SELECT status FROM v62_modules WHERE module_instance_id=?", (diag_mods[0]["module_instance_id"],)).fetchone()[0],
            "CANCELLED",
        )
        self.assertEqual(fault_triage.brief_incidents(conn, rid), [])
        hist = fault_triage.brief_incident_history(conn, rid)
        self.assertTrue(any(h.get("incident_id") == inc["incident_id"] and h["status"] == "RESOLVED" for h in hist))

    def test_lead_active_help_request_and_both_closeout_paths_open_and_unseen_report(self):
        # Track 1.1 Item 2:
        # 1) Pure read-only diagnostic seats do NOT block gx_close_run when OPEN (auto-cancelled on close)
        #    OR when completed-unseen without counterevidence.
        # 2) Non-diagnostic scientific modules STILL block gx_close_run on BOTH paths
        #    (open_modules_pending when OPEN, unseen_module_report when completed-unseen).
        # 3) A diagnostic seat reporting substantive counterevidence STILL blocks close_run until delivered.
        study = _open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        lead = study.lead

        # Case A: Lead actively requests read-only diagnostic help and closes while it is still OPEN -> succeeds & auto-cancels!
        res = study.call(
            lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Need read-only diagnosis of target structure quirks before proceeding.",
                    "evidence_refs": [],
                    "ops": [],
                    "request_diagnostic_help": {
                        "reason": "Inspect input mmCIF numbering anomalies.",
                        "input_refs": [study.materials[0]],
                    },
                }
            },
            "lead-active-help",
        )
        self.assertEqual(res["task_status"], "ACCEPTED")
        self.assertIn("diagnostic_help", res)
        diag_id = res["diagnostic_help"]["module_instance_id"]
        self.assertTrue(res["diagnostic_help"]["readonly_diagnostic"])
        self.assertEqual(res["diagnostic_help"]["capabilities"], [])

        from gx_core.p0 import v6_goal
        v6_goal.record_observation(conn, rid, study.materials[0], source="wake-lead-for-close")
        lead_open = study.next_actor("run")
        c_dec = close_decision([])
        c_dec["stop_reason"] = "INSUFFICIENT_DATA"
        closed_open_diag = study.call(lead_open, v6_native.DECIDE, {"decision": c_dec}, "close-while-diag-open")
        self.assertEqual(closed_open_diag["task_status"], "ACCEPTED")
        self.assertEqual(
            conn.execute("SELECT status FROM v62_modules WHERE module_instance_id=?", (diag_id,)).fetchone()[0],
            "CANCELLED",
        )
        study.advance()
        self.assertEqual(study.rows("SELECT status FROM v6_goals"), [{"status": "CLOSED"}])

        # Case B: Diagnostic seat completes WITHOUT counterevidence while Lead hasn't refreshed -> close_run succeeds!
        study2 = _open_wave25_study(self)
        res2 = study2.call(
            study2.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Request background technical diagnostic check.",
                    "evidence_refs": [],
                    "ops": [],
                    "request_diagnostic_help": {
                        "reason": "Inspect input mmCIF numbering anomalies.",
                        "input_refs": [study2.materials[0]],
                    },
                }
            },
            "lead-active-help-2",
        )
        v6_goal.record_observation(study2.conn, study2.run_id, study2.materials[0], source="wake-lead-2")
        lead2_stale = study2.next_actor("run")
        dw2 = study2.next_actor(res2["diagnostic_help"]["scope"])
        study2.call(dw2, "gx_read_artifact", {"ref": study2.materials[0]}, "diag2-read-mat")
        study2.call(
            dw2,
            v62_native.REPORT,
            {
                "operation_key": "diag-help-rep-2",
                "root_cause": "Leading negative residue numbering in author scheme",
                "failing_handoff": "input_structure:author_seq_id",
            },
            "diag2-submit-help",
        )
        closed_unseen_diag = study2.call(lead2_stale, v6_native.DECIDE, {"decision": c_dec}, "close-unseen-diag")
        self.assertEqual(closed_unseen_diag["task_status"], "ACCEPTED")
        study2.advance()
        self.assertEqual(study2.rows("SELECT status FROM v6_goals"), [{"status": "CLOSED"}])

        # Case C: Non-diagnostic scientific L1 module STILL blocks BOTH closeout paths
        # (open_modules_pending when OPEN; unseen_module_report when completed-unseen)!
        study3 = _open_wave25_study(self)
        sci_mod = _open_adhoc_module(study3, "sci-l1-close-guard", inputs=study3.materials)
        sci_id = sci_mod["module_instance_id"]
        with self.assertRaises(ScopeDenied) as exc_open:
            study3.call(study3.lead, v6_native.DECIDE, {"decision": c_dec}, "close-while-sci-open")
        self.assertEqual(exc_open.exception.details.get("reason"), "open_modules_pending")
        self.assertIn(sci_id, exc_open.exception.details.get("open_module_ids", []))

        sw = study3.next_actor(sci_mod["scope"])
        study3.call(sw, "gx_read_artifact", {"ref": study3.materials[0]}, "sci-read-mat")
        study3.call(
            sw,
            v62_native.REPORT,
            {
                "operation_key": "sci-rep-1",
                "status": "COMPLETE",
                "findings": [{"text": "Evaluated target material.", "source_refs": [study3.materials[0]]}],
                "artifact_refs": [study3.materials[0]],
                "gaps": [],
                "next_steps": ["Proceed to closeout."],
            },
            "sci-submit-rep",
        )
        with self.assertRaises(StaleRevision) as exc_unseen:
            study3.call(study3.lead, v6_native.DECIDE, {"decision": c_dec}, "close-while-sci-unseen")
        self.assertEqual(exc_unseen.exception.details.get("reason"), "unseen_module_report")
        self.assertEqual(exc_unseen.exception.details.get("module_instance_id"), sci_id)

        lead3_final = study3.next_actor("run")
        closed3 = study3.call(lead3_final, v6_native.DECIDE, {"decision": c_dec}, "close-after-sci-delivery")
        self.assertEqual(closed3["task_status"], "ACCEPTED")
        study3.advance()
        self.assertEqual(study3.rows("SELECT status FROM v6_goals"), [{"status": "CLOSED"}])


if __name__ == "__main__":
    unittest.main()
