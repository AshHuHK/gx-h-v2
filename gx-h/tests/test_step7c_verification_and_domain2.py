"""Step 7C acceptance & regression tests:

Part A (Commit 1: 7C-core):
- Unified pure verification-state projection in `gx_core.jobs.verification` shared by
  `object_envelope`, `report_view`, and `cross_run_rsi`.
- Phase 5D archived DB (`gxr_01m9v4m4v0ef8vpngv`) bidirectional lock:
  31/31 explicit `verification_skip` -> `NOT_APPLICABLE` (`accepted=None`);
  97/97 receipted nodes -> `69 ACCEPTED / 24 UNKNOWN / 4 CONTRADICTED` unchanged.
- Retracted receipt NEVER downgrades to `NOT_APPLICABLE`/skip; cursor-exact `as_of_seq` invariance.
- Surgical deletions: single `verifier_provenance` helper & shared published `(output_name, sha256)` lookup.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.jobs import verification
from gx_core.jobs.service import JobService
from gx_core.native_release import native_state
from gx_core.p0 import (
    capability_views,
    catalog_index,
    consumption_gate,
    cross_run_rsi,
    harness_policy,
    manifest as exec_manifest,
    object_envelope,
    report_view,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v6_recipes,
    v62_sources,
)
from gx_core.persistence import store
from gx_core.plugins import catalog_invariants, loader as plugin_loader
from tests.test_v6_decisions import bind_native_fixture, branch, draft

REPO = config.HARNESS_ROOT.parent
PHASE5D_DB = Path(
    "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/"
    "runs/phase5d-mdm2-1ycr-macrocycle-medium-oauth/state/gx.db"
)
PHASE5D_RUN_ID = "gxr_01m9v4m4v0ef8vpngv"


class Step7CVerificationCoreTests(unittest.TestCase):
    def test_01_phase5d_archived_db_31_skips_and_97_receipts_bidirectional_lock(self):
        """Bidirectional lock on Phase 5D archived DB (`gxr_01m9v4m4v0ef8vpngv`):
        - All 31 explicit `verification_skip` jobs (27 fixed + 4 controls) -> NOT_APPLICABLE across
          `verification.project_run_verification_states`, `object_envelope`, `report_view`, and `cross_run_rsi`.
        - All 97 receipted nodes keep exact `69 ACCEPTED / 24 UNKNOWN / 4 CONTRADICTED`.
        """
        if not PHASE5D_DB.is_file():
            self.skipTest(f"Archived Phase 5D DB unavailable: {PHASE5D_DB}")

        conn = self.enterContext(closing(sqlite3.connect(f"file:{PHASE5D_DB}?mode=ro&immutable=1", uri=True)))
        conn.row_factory = sqlite3.Row
        max_seq = int(
            conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (PHASE5D_RUN_ID,)).fetchone()[0]
        )

        # 1. Shared batch projection matches object_envelope 1-to-1 at max cursor.
        jobs_by_id, receipts_by_job, _ = object_envelope.run_jobs_and_receipts_at(
            conn, PHASE5D_RUN_ID, as_of_seq=max_seq
        )
        direct_states = verification.project_run_verification_states(
            conn, PHASE5D_RUN_ID, as_of_seq=max_seq
        )
        self.assertEqual(
            {jid: st.to_envelope_dict() for jid, st in direct_states.items()},
            receipts_by_job,
        )

        # 2. All 31 explicit verification_skip jobs agree across object_envelope, cross_run_rsi, and report_view.
        skip_jobs = sorted(
            jid for jid, rec in receipts_by_job.items() if rec["overall_scientific_verdict"] == "NOT_APPLICABLE"
        )
        self.assertEqual(len(skip_jobs), 31, skip_jobs)
        rsi_skip_counts: dict[tuple[bool, str, bool | None], int] = {}
        sealed_jobs_sample = []
        for jid in skip_jobs:
            j = jobs_by_id[jid]
            res = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                conn,
                PHASE5D_RUN_ID,
                capability=j["capability"],
                job_id=jid,
                result_ref=j["output_refs"][0] if j["output_refs"] else None,
            )
            key = (res["applicable"], res["status"], res["accepted"])
            rsi_skip_counts[key] = rsi_skip_counts.get(key, 0) + 1
            raw_out = json.loads(
                conn.execute("SELECT outcome_json FROM jobs WHERE job_id=?", (jid,)).fetchone()[0]
            )
            sealed_jobs_sample.append({
                "job_id": jid,
                "capability": j["capability"],
                "status": j["status"],
                "verification_skip": raw_out.get("verification_skip"),
            })
        self.assertEqual(rsi_skip_counts, {(False, "NOT_APPLICABLE", None): 31})

        # Sealed report_view decodes the exact same 31 skips through the shared pure decoder.
        _exec_layer, verif_layer = report_view._project_execution_and_verification({"jobs": sealed_jobs_sample})
        self.assertEqual(len(verif_layer.receipts), 31)
        self.assertTrue(all(r.overall_verdict == "NOT_APPLICABLE" for r in verif_layer.receipts))

        # 3. All 97 receipted nodes keep exact 69 ACCEPTED / 24 UNKNOWN / 4 CONTRADICTED.
        receipted_jobs = {
            r[0]
            for r in conn.execute(
                "SELECT job_id FROM p0_sci_verification_receipts WHERE run_id=?", (PHASE5D_RUN_ID,)
            )
        }
        nodes = conn.execute(
            """SELECT node_id, job_id, result_ref, json_extract(spec_json, '$.capability') AS cap
               FROM v6_nodes WHERE run_id=? AND job_id IS NOT NULL ORDER BY node_id""",
            (PHASE5D_RUN_ID,),
        ).fetchall()
        rec_nodes = [n for n in nodes if n["job_id"] in receipted_jobs]
        self.assertEqual(len(rec_nodes), 97)
        verdict_counts: dict[tuple[bool, str, bool | None], int] = {}
        for n in rec_nodes:
            res = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                conn,
                PHASE5D_RUN_ID,
                capability=n["cap"],
                job_id=n["job_id"],
                result_ref=n["result_ref"],
            )
            key = (res["applicable"], res["status"], res["accepted"])
            verdict_counts[key] = verdict_counts.get(key, 0) + 1
        self.assertEqual(
            verdict_counts,
            {
                (True, "ACCEPTED", True): 69,
                (True, "UNKNOWN", None): 24,
                (True, "CONTRADICTED", False): 4,
            },
        )

    def test_02_retracted_receipt_never_downgrades_to_skip_and_cursor_exact_projection(self):
        """Retracted receipt NEVER downgrades to NOT_APPLICABLE/skip even if outcome_json has verification_skip;
        as_of_seq without precomputed published_refs stays cursor-exact; unsettled jobs never leak premature skip.
        """
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.row_factory = sqlite3.Row
        db.executescript(
            """
            CREATE TABLE runs(run_id TEXT PRIMARY KEY, inputs_json TEXT);
            INSERT INTO runs VALUES('r1', '{}');
            CREATE TABLE jobs(
                job_id TEXT PRIMARY KEY, run_id TEXT, capability_id TEXT,
                capability_version TEXT, status TEXT, outcome_json TEXT
            );
            CREATE TABLE artifacts(
                run_id TEXT, artifact_ref TEXT, sha256 TEXT, published INTEGER,
                kind TEXT, job_id TEXT, rel_path TEXT, origin TEXT, put_by TEXT, provenance_json TEXT
            );
            CREATE TABLE events(
                event_id INTEGER PRIMARY KEY, run_id TEXT, kind TEXT,
                subject_id TEXT, new_state TEXT, payload_json TEXT
            );
            """
        )
        consumption_gate.ensure_tables(db)
        sha_out = "a" * 64
        skip_doc = {"applicable": False, "reason": "non_structural_summary", "operator_version": "op/1"}

        # Job A: settled at event 5 with explicit verification_skip only.
        db.execute(
            "INSERT INTO jobs VALUES('jA','r1','meter-summary','1','SUCCEEDED',?)",
            (json.dumps({"verification_skip": skip_doc}),),
        )
        db.execute("INSERT INTO events VALUES(5,'r1','job.transition','jA','SUCCEEDED','{}')")
        db.execute(
            "INSERT INTO artifacts VALUES('r1','artA',?,1,'json','jA','summary.json','JOB_OUTPUT','m','{\"output_name\":\"summary.json\"}')",
            (sha_out,),
        )
        db.execute("INSERT INTO events VALUES(5,'r1','artifact.published','artA',NULL,'{}')" if False else
                   "INSERT INTO events VALUES(6,'r1','artifact.published','artA',NULL,'{}')")

        # Job B: settled at event 7 with an outcome verification_skip, then reassessed with receipt R_B at event 10.
        db.execute(
            "INSERT INTO jobs VALUES('jB','r1','meter-balance','1','SUCCEEDED',?)",
            (json.dumps({"verification_skip": skip_doc}),),
        )
        db.execute("INSERT INTO events VALUES(7,'r1','job.transition','jB','SUCCEEDED','{}')")
        db.execute(
            "INSERT INTO artifacts VALUES('r1','artB',?,1,'json','jB','balance.json','JOB_OUTPUT','m','{\"output_name\":\"balance.json\"}')",
            (sha_out,),
        )
        db.execute("INSERT INTO events VALUES(8,'r1','artifact.published','artB',NULL,'{}')")
        db.execute("INSERT INTO events VALUES(10,'r1','artifact.published','R_B',NULL,'{}')")
        rec_b = {
            "schema": verification.RECEIPT_SCHEMA,
            "overall_scientific_verdict": "VERIFIED",
            "operator_version": "meter-verifier/1",
            "verifier_id": "org.gx.test.verifier/1",
            "verifier_digest": "d" * 64,
            "verifier_scope": "independent_package",
            "schema_validation": {"valid": True, "checked_count": 1},
            "consumption_eligibility": [{
                "output_name": "balance.json",
                "member_id": "m1",
                "structure_sha256": sha_out,
                "eligibility_status": "ELIGIBLE",
                "reason": "ok",
            }],
        }
        consumption_gate.record_receipt_and_eligibility(
            db,
            run_id="r1",
            job_id="jB",
            capability="meter-balance@1",
            receipt_artifact_ref="R_B",
            receipt_sha256="b" * 64,
            receipt_doc=rec_b,
            published_by_name={"balance.json": {"artifact_ref": "artB", "sha256": sha_out}},
            settlement_event_id=10,
        )

        # Job C: still RUNNING with a stale/premature outcome_json — MUST NOT project!
        db.execute(
            "INSERT INTO jobs VALUES('jC','r1','meter-summary','1','RUNNING',?)",
            (json.dumps({"verification_skip": skip_doc}),),
        )
        db.commit()

        # Cursor 8 (before R_B at 10, without passing published_refs): jA and jB both show skip; jC absent.
        at8 = verification.project_run_verification_states(db, "r1", as_of_seq=8)
        self.assertEqual(set(at8.keys()), {"jA", "jB"})
        self.assertEqual(at8["jA"].overall_verdict, "NOT_APPLICABLE")
        self.assertFalse(at8["jA"].applicable)
        self.assertEqual(at8["jB"].overall_verdict, "NOT_APPLICABLE")
        self.assertFalse(at8["jB"].applicable)

        # Cursor 12 (after R_B at 10, without passing published_refs): jB upgraded to VERIFIED receipt!
        at12 = verification.project_run_verification_states(db, "r1", as_of_seq=12)
        self.assertTrue(at12["jB"].applicable)
        self.assertTrue(at12["jB"].from_receipt_row)
        self.assertEqual(at12["jB"].overall_verdict, "VERIFIED")
        self.assertEqual(at12["jB"].verifier_id, "org.gx.test.verifier/1")
        self.assertNotIn("jC", at12)

        # Now retract R_B: jB MUST stay applicable=True, retracted=True -> cross_run_rsi returns UNKNOWN, NEVER skip!
        def fake_source(_query, ref):
            return SimpleNamespace(
                reason_code="SOURCE_RETRACTED" if ref == "R_B" else "OK",
                provenance_basis=[ref],
            )

        with patch.object(v62_sources.EvidenceQuery, "source", fake_source):
            st_b = verification.project_job_verification_state(db, "r1", "jB", check_retraction=True)
            self.assertIsNotNone(st_b)
            self.assertTrue(st_b.applicable)
            self.assertTrue(st_b.retracted)
            self.assertEqual(st_b.overall_verdict, "VERIFIED")

            with patch.object(consumption_gate, "governed_structural_method", return_value=True):
                rsi_a = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                    db, "r1", capability="meter-summary@1", job_id="jA", result_ref="artA"
                )
                self.assertEqual((rsi_a["applicable"], rsi_a["status"], rsi_a["accepted"]), (False, "NOT_APPLICABLE", None))

                rsi_b = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                    db, "r1", capability="meter-balance@1", job_id="jB", result_ref="artB"
                )
                self.assertEqual((rsi_b["applicable"], rsi_b["status"], rsi_b["accepted"]), (True, "UNKNOWN", None))

    def test_03_surgical_deletions_provenance_and_published_output_ref_lookup(self):
        """Verify shared verifier_provenance absent-key/null semantics and published (output_name, sha256) lookup."""
        # 1. verifier_provenance matches OutputVerifier._provenance_fields & settlement omit_empty semantics
        v_none = verification.OutputVerifier("op/1", lambda **kw: verification.NotApplicable("x"))
        self.assertEqual(v_none._provenance_fields(), {})
        self.assertEqual(verification.verifier_provenance(v_none, omit_empty=True), {})

        v_empty = verification.OutputVerifier(
            "op/1", lambda **kw: verification.NotApplicable("x"),
            verifier_id="vid/1", verifier_digest="", verifier_scope=None,
        )
        self.assertEqual(v_empty._provenance_fields(), {"verifier_id": "vid/1", "verifier_digest": ""})
        self.assertEqual(verification.verifier_provenance(v_empty, omit_empty=True), {"verifier_id": "vid/1"})

        v_full = verification.OutputVerifier(
            "op/1", lambda **kw: verification.NotApplicable("x"),
            verifier_id="vid/1", verifier_digest="e" * 64, verifier_scope="independent_package",
        )
        expected_full = {
            "verifier_id": "vid/1",
            "verifier_digest": "e" * 64,
            "verifier_scope": "independent_package",
        }
        self.assertEqual(v_full._provenance_fields(), expected_full)
        self.assertEqual(verification.verifier_provenance(expected_full, omit_empty=True), expected_full)
        self.assertEqual(verification.verifier_provenance(None, omit_empty=True), {})

        # 2. Shared published-output lookup requires exact (output_name, sha256) match & cursor filtering
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.executescript(
            """
            CREATE TABLE artifacts(
                run_id TEXT, job_id TEXT, artifact_ref TEXT, sha256 TEXT, published INTEGER, provenance_json TEXT
            );
            CREATE TABLE events(event_id INTEGER PRIMARY KEY, run_id TEXT, kind TEXT, subject_id TEXT);
            """
        )
        sha1, sha2 = "1" * 64, "2" * 64
        db.execute(
            "INSERT INTO artifacts VALUES('r1','j1','gxa_1',?,1,'{\"output_name\":\"cohort.json\"}')", (sha1,)
        )
        db.execute(
            "INSERT INTO artifacts VALUES('r1','j1','gxa_2',?,1,'{\"output_name\":\"late.json\"}')", (sha2,)
        )
        db.execute("INSERT INTO events VALUES(5,'r1','artifact.published','gxa_1')")
        db.execute("INSERT INTO events VALUES(20,'r1','artifact.published','gxa_2')")

        idx_at10 = verification.published_outputs_at(db, "r1", "j1", 10)
        self.assertEqual(verification.published_output_ref(idx_at10, "cohort.json", sha1), "gxa_1")
        self.assertIsNone(verification.published_output_ref(idx_at10, "cohort.json", sha2))  # wrong SHA
        self.assertIsNone(verification.published_output_ref(idx_at10, "late.json", sha2))    # after cursor 10

        # bind_published_cohort_refs preserves existing cohort_ref and resolves missing exact (name, sha)
        subjects = [
            {"cohort_output": "cohort.json", "cohort_sha256": sha1},
            {"cohort_output": "cohort.json", "cohort_sha256": sha2},
            {"cohort_output": "cohort.json", "cohort_sha256": sha1, "cohort_ref": "gxa_existing"},
        ]
        bound = verification.bind_published_cohort_refs(subjects, idx_at10, mutate=False)
        self.assertEqual(bound[0]["cohort_ref"], "gxa_1")
        self.assertIsNone(bound[1]["cohort_ref"])
        self.assertEqual(bound[2]["cohort_ref"], "gxa_existing")
        self.assertNotIn("cohort_ref", subjects[0])  # non-mutating copy

        # Mutating mode (used by jobs/service.py) sets cohort_ref in-place only when missing & matched
        mem_idx = verification.index_published_outputs([
            ("cohort.json", {"artifact_ref": "gxa_1", "sha256": sha1}),
        ])
        verification.bind_published_cohort_refs(subjects, mem_idx, mutate=True)
        self.assertEqual(subjects[0]["cohort_ref"], "gxa_1")
        self.assertNotIn("cohort_ref", subjects[1])
        self.assertEqual(subjects[2]["cohort_ref"], "gxa_existing")

    def test_04_codex_r01_blockers_a_b_unsettled_receipt_and_display_count(self):
        """Codex R01 falsification lock for 7C-core:
        - Blocker A: summary_json={"overall_scientific_verdict":"VERIFIED"} NEVER upgrades recorded
          CONTRADICTED column to ACCEPTED; also covers evaluation_error, schema_valid=0, empty summary,
          and non-integer display counter `eligible_member_count: "oops"`.
        - Blocker B: Unmocked historical retraction via real `source.transition -> RETRACTED` at event 4:
          `as_of_seq=3` MUST return `retracted=False`, `as_of_seq=4` MUST return `retracted=True, applicable=True`
          (never downgrading to prior verification_skip) for both batch and single-job calls.
        - Shared settlement visibility: RUNNING job with a receipt row in p0_sci_verification_receipts is
          excluded on both outcome and receipt paths (with and without as_of_seq); superseded receipts
          across cursors transition NOT_APPLICABLE -> VERIFIED -> CONTRADICTED cleanly.
        """
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(closing(store.open_store(tmp / "r01_lock.db")))
        consumption_gate.ensure_tables(db)
        now = "2026-12-15T00:00:00Z"
        sha_out = "c" * 64
        sha_rec = "d" * 64

        def _add_run(rid: str):
            db.execute(
                "INSERT INTO runs(run_id, project_ref, objective, status, inputs_json, created_at, updated_at) "
                "VALUES(?, 'proj', 'obj', 'RUNNING', '{}', ?, ?)",
                (rid, now, now),
            )

        def _add_job(jid: str, rid: str, status: str, outcome: dict | None = None):
            db.execute(
                "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, status, "
                "idempotency_key, submit_intent_json, input_manifest_ref, outcome_json, created_at) "
                "VALUES(?, ?, 'legacy-tool', '1', ?, ?, '{}', 'man', ?, ?)",
                (jid, rid, status, f"idem-{jid}", json.dumps(outcome if outcome is not None else {}), now),
            )

        def _add_art(ref: str, rid: str, jid: str, kind: str, rel: str, sha: str, origin: str, prov: dict):
            db.execute(
                "INSERT INTO artifacts(artifact_ref, namespace, rel_path, sha256, bytes, kind, run_id, job_id, origin, put_by, published, provenance_json, created_at) "
                "VALUES(?, ?, ?, ?, 10, ?, ?, ?, ?, 'gx', 1, ?, ?)",
                (ref, f"runs/{rid}", rel, sha, kind, rid, jid, origin, json.dumps(prov), now),
            )

        def _add_ev(ev_id: int, rid: str, skind: str, sid: str, kind: str, new_state: str | None = None, payload: dict | None = None):
            db.execute(
                "INSERT INTO events(event_id, run_id, ts, subject_kind, subject_id, kind, new_state, actor, evidence_level, payload_json) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, 'gx', 'EXECUTION_OBSERVED', ?)",
                (ev_id, rid, now, skind, sid, kind, new_state, json.dumps(payload or {})),
            )

        _add_run("r1")

        # --- Blocker A: recorded CONTRADICTED vs conflicting summary_json, bad display int, schema_valid=0, eval_error ---
        _add_job("jA", "r1", "SUCCEEDED", {})
        _add_art("outA", "r1", "jA", "json", "out.json", sha_out, "JOB_OUTPUT", {"output_name": "out.json"})
        _add_art("recA", "r1", "jA", "sci_verification_receipt", "receipt.json", sha_rec, "BACKEND", {})
        _add_ev(1, "r1", "job", "jA", "job.transition", "SUCCEEDED")
        _add_ev(2, "r1", "artifact", "outA", "artifact.published")
        _add_ev(3, "r1", "artifact", "recA", "artifact.published")
        db.execute(
            """INSERT INTO p0_sci_verification_receipts
               (job_id, run_id, capability, receipt_artifact_ref, receipt_sha256,
                overall_scientific_verdict, schema_valid, operator_version, summary_json, recorded_at)
               VALUES('jA','r1','legacy-tool@1','recA',?,'CONTRADICTED',1,'op/1','{}',?)""",
            (sha_rec, now),
        )
        db.commit()

        with patch.object(consumption_gate, "governed_structural_method", return_value=True):
            # 1) Empty summary {} -> CONTRADICTED
            r_empty = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                db, "r1", capability="legacy-tool@1", job_id="jA", result_ref="outA"
            )
            self.assertEqual((r_empty["status"], r_empty["accepted"], r_empty["rejected"]), ("CONTRADICTED", False, True))

            # 2) Summary claims VERIFIED + malformed display counter "oops" -> MUST STILL BE CONTRADICTED, NO ValueError!
            db.execute(
                "UPDATE p0_sci_verification_receipts SET summary_json=? WHERE job_id='jA'",
                (json.dumps({"overall_scientific_verdict": "VERIFIED", "eligible_member_count": "oops"}),),
            )
            r_flip = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                db, "r1", capability="legacy-tool@1", job_id="jA", result_ref="outA"
            )
            self.assertEqual((r_flip["status"], r_flip["accepted"], r_flip["rejected"]), ("CONTRADICTED", False, True))

            # 3) Recorded VERIFIED + schema_valid=0 -> REJECTED
            db.execute(
                "UPDATE p0_sci_verification_receipts SET overall_scientific_verdict='VERIFIED', schema_valid=0, summary_json='{}' WHERE job_id='jA'"
            )
            r_sv0 = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                db, "r1", capability="legacy-tool@1", job_id="jA", result_ref="outA"
            )
            self.assertEqual((r_sv0["status"], r_sv0["accepted"], r_sv0["rejected"]), ("REJECTED", False, True))

            # 4) Recorded VERIFIED + evaluation_error -> UNKNOWN (accepted=None)
            db.execute(
                "UPDATE p0_sci_verification_receipts SET overall_scientific_verdict='VERIFIED', schema_valid=1, summary_json=? WHERE job_id='jA'",
                (json.dumps({"evaluation_error": True}),),
            )
            r_err = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                db, "r1", capability="legacy-tool@1", job_id="jA", result_ref="outA"
            )
            self.assertEqual((r_err["status"], r_err["accepted"], r_err["rejected"]), ("UNKNOWN", None, False))

            # 5) Recorded VERIFIED + summary CONTRADICTED -> unexplained conflict cannot grant ACCEPTED (stays UNKNOWN)
            db.execute(
                "UPDATE p0_sci_verification_receipts SET overall_scientific_verdict='VERIFIED', schema_valid=1, summary_json=? WHERE job_id='jA'",
                (json.dumps({"overall_scientific_verdict": "CONTRADICTED"}),),
            )
            r_conf = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                db, "r1", capability="legacy-tool@1", job_id="jA", result_ref="outA"
            )
            self.assertEqual((r_conf["status"], r_conf["accepted"]), ("UNKNOWN", None))

        # --- Blocker B: Unmocked real `source.transition -> RETRACTED` respects as_of_seq cursor ---
        skip_doc = {"applicable": False, "reason": "prior_skip", "operator_version": "op/1"}
        _add_job("jB", "r1", "SUCCEEDED", {"verification_skip": skip_doc})
        _add_art("outB", "r1", "jB", "json", "outB.json", sha_out, "JOB_OUTPUT", {"output_name": "outB.json"})
        _add_art("recB", "r1", "jB", "sci_verification_receipt", "recB.json", sha_rec, "BACKEND", {})
        _add_ev(11, "r1", "job", "jB", "job.transition", "SUCCEEDED")
        _add_ev(12, "r1", "artifact", "outB", "artifact.published")
        _add_ev(
            13, "r1", "artifact", "recB", "artifact.published",
            payload={
                "sha256": sha_rec,
                "evidence_origin": {"kind": "PRIMARY_ACQUIRED", "history_complete": True, "source_role": "receipt"},
            },
        )
        db.execute(
            """INSERT INTO sources(source_id, namespace, status, kind, blob_artifact_ref, blob_sha256,
               text_coverage, segments_count, created_at)
               VALUES('src_recB', 'r1', 'RETRACTED', 'receipt', 'recB', ?, 'FULL', 0, ?)""",
            (sha_rec, now),
        )
        db.execute(
            """INSERT INTO p0_sci_verification_receipts
               (job_id, run_id, capability, receipt_artifact_ref, receipt_sha256,
                overall_scientific_verdict, schema_valid, operator_version, summary_json, recorded_at)
               VALUES('jB','r1','legacy-tool@1','recB',?,'VERIFIED',1,'op/1',?,?)""",
            (sha_rec, json.dumps({"settlement_event_id": 13}), now),
        )
        # Real unmocked retraction at event 14!
        _add_ev(14, "r1", "source", "src_recB", "source.transition", "RETRACTED")
        db.commit()

        # Verify ground-truth EvidenceQuery at cursors 13 vs 14 (ZERO mocks!)
        self.assertEqual(consumption_gate._receipt_reader(db, "r1", 13).source("recB").reason_code, "VERIFIED_ORIGIN")
        self.assertEqual(consumption_gate._receipt_reader(db, "r1", 14).source("recB").reason_code, "SOURCE_RETRACTED")

        # Batch AND single-job at as_of_seq=13 -> NOT retracted (cannot see event 14 retraction!)
        st13_single = verification.project_job_verification_state(db, "r1", "jB", as_of_seq=13, check_retraction=True)
        st13_batch = verification.project_run_verification_states(db, "r1", as_of_seq=13, check_retraction=True).get("jB")
        self.assertEqual(st13_single, st13_batch)
        self.assertIsNotNone(st13_single)
        self.assertTrue(st13_single.applicable)
        self.assertFalse(st13_single.retracted)

        # Batch AND single-job at as_of_seq=14 -> retracted=True AND applicable=True (NEVER downgrades to skip!)
        st14_single = verification.project_job_verification_state(db, "r1", "jB", as_of_seq=14, check_retraction=True)
        st14_batch = verification.project_run_verification_states(db, "r1", as_of_seq=14, check_retraction=True).get("jB")
        self.assertEqual(st14_single, st14_batch)
        self.assertIsNotNone(st14_single)
        self.assertTrue(st14_single.applicable)
        self.assertTrue(st14_single.retracted)

        # --- Shared settlement visibility: RUNNING job with a receipt row MUST be excluded with and without cursor ---
        _add_job("jRun", "r1", "RUNNING", {})
        db.execute(
            """INSERT INTO p0_sci_verification_receipts
               (job_id, run_id, capability, receipt_artifact_ref, receipt_sha256,
                overall_scientific_verdict, schema_valid, operator_version, summary_json, recorded_at)
               VALUES('jRun','r1','legacy-tool@1','recRun',?,'VERIFIED',1,'op/1','{}',?)""",
            (sha_rec, now),
        )
        db.commit()
        self.assertNotIn("jRun", verification.project_run_verification_states(db, "r1"))
        self.assertIsNone(verification.project_job_verification_state(db, "r1", "jRun"))
        self.assertNotIn("jRun", verification.project_run_verification_states(db, "r1", as_of_seq=20))

        # --- Superseded receipts across cursors: NOT_APPLICABLE (8) -> VERIFIED (10) -> CONTRADICTED (15) ---
        _add_job("jSup", "r1", "SUCCEEDED", {"verification_skip": skip_doc})
        _add_ev(7, "r1", "job", "jSup", "job.transition", "SUCCEEDED")
        _add_ev(10, "r1", "artifact", "recS1", "artifact.published")
        _add_ev(15, "r1", "artifact", "recS2", "artifact.published")
        db.execute(
            """INSERT INTO p0_sci_verification_receipts_superseded
               (job_id, run_id, capability, receipt_artifact_ref, receipt_sha256,
                overall_scientific_verdict, schema_valid, operator_version, summary_json, recorded_at)
               VALUES('jSup','r1','legacy-tool@1','recS1',?,'VERIFIED',1,'op/1',?,?)""",
            (sha_rec, json.dumps({"settlement_event_id": 10}), now),
        )
        db.execute(
            """INSERT INTO p0_sci_verification_receipts
               (job_id, run_id, capability, receipt_artifact_ref, receipt_sha256,
                overall_scientific_verdict, schema_valid, operator_version, summary_json, recorded_at)
               VALUES('jSup','r1','legacy-tool@1','recS2',?,'CONTRADICTED',1,'op/1',?,?)""",
            (sha_rec, json.dumps({"settlement_event_id": 15}), now),
        )
        db.commit()
        self.assertEqual(verification.project_job_verification_state(db, "r1", "jSup", as_of_seq=8).overall_verdict, "NOT_APPLICABLE")
        self.assertEqual(verification.project_job_verification_state(db, "r1", "jSup", as_of_seq=10).overall_verdict, "VERIFIED")
        self.assertEqual(verification.project_job_verification_state(db, "r1", "jSup", as_of_seq=14).overall_verdict, "VERIFIED")
        self.assertEqual(verification.project_job_verification_state(db, "r1", "jSup", as_of_seq=15).overall_verdict, "CONTRADICTED")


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


class Step7CDomain2MeterEnergyTests(unittest.TestCase):
    """2nd non-biology domain (电表时序与电量守恒) proving 0-line gx_core/ & contracts/ onboarding."""

    def test_05_domain2_zero_import_discovery_execution_verdicts_and_blocker_c_controls(self):
        """End-to-end meter telemetry & energy conservation audit + Codex R01 Blocker C controls:
        - Zero-import catalog discovery (bilingual query: '电量守恒' & 'meter_telemetry').
        - Data method (`meter-telemetry-ingest@1`) -> SUCCEEDED + explicit `verification_skip` (`NOT_APPLICABLE`),
          projected identically across `verification`, `object_envelope`, and `cross_run_rsi`.
        - Domain method (`meter-energy-balance@1`) verified independently from frozen `admission.inputs` via
          read-only `ctx.read_json` across:
          * Run 1 (Site Alpha): balanced (VERIFIED), violated (CONTRADICTED), dropout (UNASSESSED).
          * Run 2 (Site Beta, cross-run recipe reuse across ALL Codex Blocker C controls):
            - Beta reported_loss=15 (main=500, sub=485) -> VERIFIED / ELIGIBLE / ACCEPTED
            - Beta reported_loss=0  (main=500, sub=485) -> CONTRADICTED / INELIGIBLE_CONTRADICTED / CONTRADICTED
            - Beta reported_loss missing (main=500) -> SUCCEEDED with inferred_gap=15, UNASSESSED / UNKNOWN
            - Beta reported_loss missing (main=10000) -> SUCCEEDED with inferred_gap=9515, UNASSESSED / UNKNOWN
            - Beta reported_loss missing + independent physical refutation (sub=600 > main=500) -> CONTRADICTED!
          * Direct adversarial fabrication check: balance.json stuffing reported_loss_kwh=15 when frozen
            admission inputs have None -> verifier catches fabrication via ctx.read_json -> CONTRADICTED!
        """
        # 1. Fresh-process zero-import discovery of both 2nd-domain capabilities via static catalog index
        probe = r"""
import json, sys
from gx_core.p0 import catalog_index
from gx_core.plugins import loader
before = set(sys.modules)
boots = 0
orig = loader.bootstrap
def _spy(*a, **kw):
    global boots
    boots += 1
    return orig(*a, **kw)
loader.bootstrap = _spy
snap = catalog_index._snapshot(include_archived=False)
by_ref = {r["capability_version"]: r for r in snap.methods}
added = [m for m in (set(sys.modules) - before) if m.startswith("gx_ext_")]
print(json.dumps({
    "boots": boots,
    "added_ext": added,
    "has_ingest": "meter-telemetry-ingest@1" in by_ref,
    "has_balance": "meter-energy-balance@1" in by_ref,
    "ingest_cat": by_ref.get("meter-telemetry-ingest@1", {}).get("plugin_category"),
    "balance_cat": by_ref.get("meter-energy-balance@1", {}).get("plugin_category"),
}))
"""
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{config.HARNESS_ROOT}:{REPO}"},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        disc = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(disc["boots"], 0, disc)
        self.assertEqual(disc["added_ext"], [], disc)
        self.assertTrue(disc["has_ingest"] and disc["has_balance"], disc)
        self.assertEqual(disc["ingest_cat"], "small_module")
        self.assertEqual(disc["balance_cat"], "method_model")

        # 2. Run 1 (Site Alpha): balanced (VERIFIED), violated (CONTRADICTED), dropout (UNASSESSED)
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(stage))

        datasets = {
            "balanced": {
                "site_id": "site_alpha_balanced",
                "intervals": [
                    {"ts": "2026-12-01T00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 40.0, "it": 55.0}},
                    {"ts": "2026-12-01T01:00Z", "main_kwh": 120.0, "submeters": {"hvac": 50.0, "it": 64.0}},
                ],
                "reported_loss_kwh": 11.0,
            },
            "violated": {
                "site_id": "site_alpha_violated",
                "intervals": [
                    {"ts": "2026-12-01T00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 70.0, "it": 60.0}},
                ],
                "reported_loss_kwh": 2.0,
            },
            "dropout": {
                "site_id": "site_alpha_dropout",
                "intervals": [
                    {"ts": "2026-12-01T00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 40.0, "it": None}},
                ],
            },
        }
        spec_path = stage / "meter_spec.json"
        spec_path.write_text(json.dumps({"site_id": "site_alpha", "tolerance_kwh": 0.05}), encoding="utf-8")
        input_files = [{"role": "meter_spec", "path": str(spec_path)}]
        for tag, payload in datasets.items():
            p = stage / f"raw_{tag}.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            input_files.append({"role": f"raw_{tag}", "path": str(p)})

        conn = self.enterContext(closing(store.open_store(stage / "meter.db")))
        run_id = v6_goal.start(
            conn,
            {
                "mode": "goal",
                "harness_policy": harness_policy.VERSION,
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "project": "meter-energy-domain2",
                "research_effort": "quick",
                "objective": "Audit electrical feeder energy conservation across sites.",
                "capabilities": ["meter-telemetry-ingest@1", "meter-energy-balance@1"],
                "input_files": input_files,
            },
            run_key="meter-domain2-run1",
            current=None,
        )["run_id"]

        inputs_env = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])
        brief = {"run_id": run_id, "scope": "run", "materials": []}
        zh_hits = catalog_index.query(conn, run_id, brief, {"kind": "method", "query": "电量守恒"}, inputs_env["inputs"])
        self.assertIn("meter-energy-balance@1", [it["reference"] for it in zh_hits["items"]])

        ref_by_role = {f["role"]: f["artifact_ref"] for f in inputs_env["files"]}
        ops = []
        for tag in ("balanced", "violated", "dropout"):
            ops.append({
                "op": "add_node",
                "node": f"local:ingest-{tag}",
                "branch": "local:sample",
                "capability": "meter-telemetry-ingest@1",
                "inputs": [{"role": "raw_telemetry", "ref": ref_by_role[f"raw_{tag}"]}],
                "parameters": {},
                "depends_on": [],
                "question": f"Normalize {tag} telemetry",
            })
            ops.append({
                "op": "add_node",
                "node": f"local:balance-{tag}",
                "branch": "local:sample",
                "capability": "meter-energy-balance@1",
                "inputs": [
                    {"role": "telemetry_series", "ref": f"local:ingest-{tag}", "output": "telemetry_series.json"},
                    {"role": "meter_spec", "ref": ref_by_role["meter_spec"]},
                ],
                "parameters": {},
                "depends_on": [f"local:ingest-{tag}"],
                "question": f"Audit {tag} energy conservation",
            })

        decision = draft({**branch(), "budget_limits": {"job_submissions": 6, "cpu_seconds": 180}}, *ops)
        adopted = v6_decisions.adopt(conn, **bind_native_fixture(conn, run_id, stage), decision=decision)
        aliases = adopted["aliases"]
        node_aliases = {k: v for k, v in aliases.items() if k != "local:sample"}
        settled = _settle_nodes(conn, run_id, list(node_aliases.values()))
        for local_name, nid in node_aliases.items():
            self.assertEqual(settled[nid]["status"], "SUCCEEDED", (local_name, settled[nid]))

        for tag in ("balanced", "violated", "dropout"):
            nid = aliases[f"local:ingest-{tag}"]
            jid = settled[nid]["job_id"]
            outcome_doc = json.loads(conn.execute("SELECT outcome_json FROM jobs WHERE job_id=?", (jid,)).fetchone()[0])
            self.assertFalse(outcome_doc["verification_skip"]["applicable"])
            st = verification.project_job_verification_state(conn, run_id, jid)
            self.assertEqual((st.applicable, st.overall_verdict), (False, "NOT_APPLICABLE"))
            rsi = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                conn, run_id, capability="meter-telemetry-ingest@1", job_id=jid, result_ref=settled[nid]["result_ref"]
            )
            self.assertEqual((rsi["applicable"], rsi["status"], rsi["accepted"]), (False, "NOT_APPLICABLE", None))

        expected_alpha = {
            "balanced": ("VERIFIED", True, "ACCEPTED", True, False),
            "violated": ("CONTRADICTED", True, "CONTRADICTED", False, True),
            "dropout": ("UNASSESSED", True, "UNKNOWN", None, False),
        }
        assets = ArtifactService(conn)
        for tag, (exp_verdict, exp_app, exp_rsi_status, exp_acc, exp_rej) in expected_alpha.items():
            nid = aliases[f"local:balance-{tag}"]
            jid = settled[nid]["job_id"]
            comp = exec_manifest.read_manifest(conn, jid)["completion"]
            rec_meta = comp["sci_verification_receipt"]
            self.assertEqual(rec_meta["overall_scientific_verdict"], exp_verdict)
            self.assertEqual(rec_meta["verifier_id"], "org.gx.meter_energy.conservation_verifier/1")
            self.assertEqual(rec_meta["verifier_scope"], "independent_package")
            rsi = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                conn, run_id, capability="meter-energy-balance@1", job_id=jid, result_ref=settled[nid]["result_ref"]
            )
            self.assertEqual(
                (rsi["applicable"], rsi["status"], rsi["accepted"], rsi["rejected"]),
                (exp_app, exp_rsi_status, exp_acc, exp_rej),
                (tag, rsi),
            )

        latest_seq = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)).fetchone()[0])
        view = report_view.ReportView.from_document({
            "run_id": run_id,
            "closure": {"closed_event": latest_seq},
            "final_decision": {
                "decision_ref": "gxa_dec_meter",
                "rendered": {"reason": "Meter audit done.", "rationale": "Checked 3 sites.", "unresolved": []},
            },
            "jobs": [],
        })
        layers = object_envelope.project_evidence_layers(conn, run_id, view=view)
        self.assertEqual(layers.execution.succeeded_count, 6)
        self.assertEqual(layers.verification.verified_count, 1)
        self.assertEqual(layers.verification.contradicted_count, 1)
        self.assertEqual(layers.verification.unassessed_count, 1)
        self.assertTrue(layers.verification.has_execution_verification_divergence)
        self.assertEqual(sum(1 for r in layers.verification.receipts if r.overall_verdict == "NOT_APPLICABLE"), 3)

        # 3. Save reusable cross-run recipe from Run 1 and instantiate across ALL FIVE Codex R01 Blocker C controls!
        recipe_card = v6_recipes.save(
            conn,
            run_id,
            {
                "recipe_id": "meter-conservation-audit",
                "version": "1",
                "title": "Meter telemetry normalization and feeder energy conservation audit",
                "units": "kWh",
                "missing_values": "Report inferred gap diagnostically and mark conservation UNASSESSED",
                "id_alignment": "By site_id and named ports",
                "nodes": [
                    {"slot": "ingest", "node_id": aliases["local:ingest-balanced"]},
                    {"slot": "balance", "node_id": aliases["local:balance-balanced"]},
                ],
                "inputs": [
                    {"name": "raw_telemetry", "artifact_ref": ref_by_role["raw_balanced"]},
                    {"name": "meter_spec", "artifact_ref": ref_by_role["meter_spec"]},
                ],
            },
        )
        self.assertEqual(recipe_card["reference"], "meter-conservation-audit@1")

        # 5 Site Beta controls exercising the EXACT same saved recipe:
        beta_cases = {
            "loss15": (
                {
                    "site_id": "site_beta_loss15",
                    "intervals": [{"ts": "2026-12-10T00:00Z", "main_kwh": 500.0, "submeters": {"cold_room": 310.0, "lighting": 175.0}}],
                    "reported_loss_kwh": 15.0,
                },
                "VERIFIED", "ACCEPTED", True, False, 15.0, 0.0,
            ),
            "loss0": (
                {
                    "site_id": "site_beta_loss0",
                    "intervals": [{"ts": "2026-12-10T00:00Z", "main_kwh": 500.0, "submeters": {"cold_room": 310.0, "lighting": 175.0}}],
                    "reported_loss_kwh": 0.0,
                },
                "CONTRADICTED", "CONTRADICTED", False, True, 0.0, -15.0,
            ),
            "missing500": (
                {
                    "site_id": "site_beta_missing500",
                    "intervals": [{"ts": "2026-12-10T00:00Z", "main_kwh": 500.0, "submeters": {"cold_room": 310.0, "lighting": 175.0}}],
                },
                "UNASSESSED", "UNKNOWN", None, False, None, None,
            ),
            "missing10000": (
                {
                    "site_id": "site_beta_missing10000",
                    "intervals": [{"ts": "2026-12-10T00:00Z", "main_kwh": 10000.0, "submeters": {"cold_room": 310.0, "lighting": 175.0}}],
                },
                "UNASSESSED", "UNKNOWN", None, False, None, None,
            ),
            "missing_sub_gt_main": (
                {
                    "site_id": "site_beta_missing_contra",
                    "intervals": [{"ts": "2026-12-10T00:00Z", "main_kwh": 500.0, "submeters": {"cold_room": 350.0, "lighting": 250.0}}],
                },
                "CONTRADICTED", "CONTRADICTED", False, True, None, None,
            ),
        }
        beta_spec = stage / "beta_spec.json"
        beta_spec.write_text(json.dumps({"site_id": "site_beta", "tolerance_kwh": 0.1}), encoding="utf-8")
        # Codex R02 C1 controls: meter_spec carrying reported_loss_kwh=15 for (a) matching site_id vs (b) foreign site_id
        same_site_loss_spec = stage / "beta_same_site_loss15_spec.json"
        same_site_loss_spec.write_text(
            json.dumps({"site_id": "site_beta_missing500", "tolerance_kwh": 0.1, "reported_loss_kwh": 15.0}),
            encoding="utf-8",
        )
        foreign_site_loss_spec = stage / "beta_foreign_site_loss15_spec.json"
        foreign_site_loss_spec.write_text(
            json.dumps({"site_id": "unrelated_alpha", "tolerance_kwh": 0.1, "reported_loss_kwh": 15.0}),
            encoding="utf-8",
        )
        # Codex R03 lock: missing/empty site_id in raw telemetry MUST NEVER match placeholder "unknown_site" in meter_spec
        placeholder_loss_spec = stage / "beta_placeholder_loss15_spec.json"
        placeholder_loss_spec.write_text(
            json.dumps({"site_id": "unknown_site", "tolerance_kwh": 0.1, "reported_loss_kwh": 15.0}),
            encoding="utf-8",
        )
        raw_no_site = stage / "beta_missing_no_site.json"
        raw_no_site.write_text(
            json.dumps({
                "intervals": [{"ts": "2026-12-10T00:00Z", "main_kwh": 500.0, "submeters": {"cold_room": 310.0, "lighting": 175.0}}],
            }),
            encoding="utf-8",
        )
        raw_empty_site = stage / "beta_missing_empty_site.json"
        raw_empty_site.write_text(
            json.dumps({
                "site_id": "",
                "intervals": [{"ts": "2026-12-10T00:00Z", "main_kwh": 500.0, "submeters": {"cold_room": 310.0, "lighting": 175.0}}],
            }),
            encoding="utf-8",
        )
        r2_input_files = [
            {"role": "meter_spec", "path": str(beta_spec)},
            {"role": "same_site_loss_spec", "path": str(same_site_loss_spec)},
            {"role": "foreign_site_loss_spec", "path": str(foreign_site_loss_spec)},
            {"role": "placeholder_loss_spec", "path": str(placeholder_loss_spec)},
            {"role": "raw_no_site", "path": str(raw_no_site)},
            {"role": "raw_empty_site", "path": str(raw_empty_site)},
        ]
        for key, (payload, *_rest) in beta_cases.items():
            p = stage / f"beta_{key}.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            r2_input_files.append({"role": f"raw_{key}", "path": str(p)})

        run2_id = v6_goal.start(
            conn,
            {
                "mode": "goal",
                "harness_policy": harness_policy.VERSION,
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "project": "meter-energy-domain2",
                "research_effort": "quick",
                "objective": "Audit electrical feeder energy conservation across sites.",
                "capabilities": ["meter-telemetry-ingest@1", "meter-energy-balance@1"],
                "input_files": r2_input_files,
            },
            run_key="meter-domain2-run2",
            current=None,
        )["run_id"]
        r2_inputs = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run2_id,)).fetchone()[0])
        r2_refs = {f["role"]: f["artifact_ref"] for f in r2_inputs["files"]}

        r2_cat = catalog_index.query(
            conn, run2_id, {"run_id": run2_id, "scope": "run", "materials": []},
            {"kind": "recipe", "query": "meter-conservation-audit"}, r2_inputs["inputs"],
        )
        self.assertIn("meter-conservation-audit@1", [it["reference"] for it in r2_cat["items"]])

        r2_ops = []
        for key in beta_cases:
            inst = v6_recipes.instantiate(
                conn,
                run2_id,
                {
                    "recipe": recipe_card["reference"],
                    "digest": recipe_card["digest"],
                    "prefix": f"b_{key}",
                    "branch": "local:sample",
                    "inputs": {
                        "raw_telemetry": r2_refs[f"raw_{key}"],
                        "meter_spec": r2_refs["meter_spec"],
                    },
                },
            )
            r2_ops.extend(inst["ops"])

        # C1 cross-site loss attribution variants reusing the exact same saved recipe:
        # 1) Same-site spec loss15 on missing500 -> VERIFIED / ACCEPTED (reported_loss_source="meter_spec")
        # 2) Foreign-site (`unrelated_alpha`) spec loss15 on missing500 -> UNASSESSED / UNKNOWN (ignored!)
        # 3) Foreign-site (`unrelated_alpha`) spec loss15 on missing_sub_gt_main -> STILL CONTRADICTED (physical refutation!)
        c1_variants = [
            ("c1_same_site_spec", "raw_missing500", "same_site_loss_spec"),
            ("c1_foreign_site_spec", "raw_missing500", "foreign_site_loss_spec"),
            ("c1_foreign_site_contra", "raw_missing_sub_gt_main", "foreign_site_loss_spec"),
            ("c1_nosite_placeholder", "raw_no_site", "placeholder_loss_spec"),
            ("c1_emptysite_placeholder", "raw_empty_site", "placeholder_loss_spec"),
        ]
        for prefix, raw_role, spec_role in c1_variants:
            inst = v6_recipes.instantiate(
                conn,
                run2_id,
                {
                    "recipe": recipe_card["reference"],
                    "digest": recipe_card["digest"],
                    "prefix": prefix,
                    "branch": "local:sample",
                    "inputs": {
                        "raw_telemetry": r2_refs[raw_role],
                        "meter_spec": r2_refs[spec_role],
                    },
                },
            )
            r2_ops.extend(inst["ops"])

        dec2 = draft({**branch(), "budget_limits": {"job_submissions": 20, "cpu_seconds": 420}}, *r2_ops)
        adopted2 = v6_decisions.adopt(conn, **bind_native_fixture(conn, run2_id, stage), decision=dec2)
        node_aliases2 = {k: v for k, v in adopted2["aliases"].items() if k != "local:sample"}
        settled2 = _settle_nodes(conn, run2_id, list(node_aliases2.values()))

        for key, (_payload, exp_verdict, exp_rsi, exp_acc, exp_rej, exp_loss, exp_res) in beta_cases.items():
            bal_nid = adopted2["aliases"][f"local:b_{key}-balance"]
            self.assertEqual(settled2[bal_nid]["status"], "SUCCEEDED", (key, settled2[bal_nid]))
            bal_doc = assets.read_json(settled2[bal_nid]["result_ref"])
            self.assertEqual(bal_doc["reported_loss_kwh"], exp_loss, (key, bal_doc))
            if exp_loss is None:
                self.assertIsNone(bal_doc["reported_loss_source"])
                self.assertIsNotNone(bal_doc["inferred_unaccounted_gap_kwh"])
            if exp_res is not None:
                self.assertAlmostEqual(bal_doc["conservation_residual_kwh"], exp_res, places=5)
            bal_jid = settled2[bal_nid]["job_id"]
            st = verification.project_job_verification_state(conn, run2_id, bal_jid)
            self.assertIsNotNone(st)
            self.assertEqual(st.overall_verdict, exp_verdict, (key, st))
            rsi = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                conn, run2_id, capability="meter-energy-balance@1", job_id=bal_jid, result_ref=settled2[bal_nid]["result_ref"]
            )
            self.assertEqual((rsi["status"], rsi["accepted"], rsi["rejected"]), (exp_rsi, exp_acc, exp_rej), (key, rsi))

        # Assert C1 cross-site loss attribution semantics end-to-end:
        # (a) Same-site spec loss15 -> VERIFIED / ACCEPTED with reported_loss_source="meter_spec"
        same_nid = adopted2["aliases"]["local:c1_same_site_spec-balance"]
        same_doc = assets.read_json(settled2[same_nid]["result_ref"])
        self.assertEqual((same_doc["reported_loss_kwh"], same_doc["reported_loss_source"], same_doc["status"]), (15.0, "meter_spec", "conserved"))
        self.assertEqual(verification.project_job_verification_state(conn, run2_id, settled2[same_nid]["job_id"]).overall_verdict, "VERIFIED")
        same_rsi = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
            conn, run2_id, capability="meter-energy-balance@1", job_id=settled2[same_nid]["job_id"], result_ref=settled2[same_nid]["result_ref"]
        )
        self.assertEqual((same_rsi["status"], same_rsi["accepted"], same_rsi["rejected"]), ("ACCEPTED", True, False))

        # (b) Foreign-site (`unrelated_alpha`) spec loss15 -> IGNORED! UNASSESSED / UNKNOWN
        for_nid = adopted2["aliases"]["local:c1_foreign_site_spec-balance"]
        for_doc = assets.read_json(settled2[for_nid]["result_ref"])
        self.assertEqual((for_doc["reported_loss_kwh"], for_doc["reported_loss_source"], for_doc["status"]), (None, None, "unassessable_missing_loss_measurement"))
        for_jid = settled2[for_nid]["job_id"]
        for_comp = exec_manifest.read_manifest(conn, for_jid)["completion"]["sci_verification_receipt"]
        self.assertEqual(for_comp["overall_scientific_verdict"], "UNASSESSED")
        for_rec_doc = assets.read_json(for_comp["artifact_ref"])
        self.assertTrue(for_rec_doc["layer1_frozen_intent"]["unattributed_spec_loss_ignored"])
        self.assertEqual(for_rec_doc["consumption_eligibility"][0]["reason"], "unattributed_spec_loss_ignored_unassessable")
        for_rsi = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
            conn, run2_id, capability="meter-energy-balance@1", job_id=for_jid, result_ref=settled2[for_nid]["result_ref"]
        )
        self.assertEqual((for_rsi["status"], for_rsi["accepted"], for_rsi["rejected"]), ("UNKNOWN", None, False))

        # (c) Foreign-site spec loss15 on sub_total > main -> STILL CONTRADICTED (physical refutation preserved!)
        fcon_nid = adopted2["aliases"]["local:c1_foreign_site_contra-balance"]
        self.assertEqual(verification.project_job_verification_state(conn, run2_id, settled2[fcon_nid]["job_id"]).overall_verdict, "CONTRADICTED")

        # (d) Codex R03 lock: missing or empty site_id in raw telemetry -> ingest emits site_id=None (NOT "unknown_site"),
        #     and placeholder meter_spec {"site_id":"unknown_site","reported_loss_kwh":15} MUST be ignored -> UNASSESSED / UNKNOWN!
        for pfx in ("c1_nosite_placeholder", "c1_emptysite_placeholder"):
            ing_nid = adopted2["aliases"][f"local:{pfx}-ingest"]
            ing_doc = assets.read_json(settled2[ing_nid]["result_ref"])
            self.assertIsNone(ing_doc["site_id"], (pfx, ing_doc))
            bal_nid = adopted2["aliases"][f"local:{pfx}-balance"]
            bal_doc = assets.read_json(settled2[bal_nid]["result_ref"])
            self.assertEqual(
                (bal_doc["reported_loss_kwh"], bal_doc["reported_loss_source"], bal_doc["inferred_unaccounted_gap_kwh"], bal_doc["status"]),
                (None, None, 15.0, "unassessable_missing_loss_measurement"),
                (pfx, bal_doc),
            )
            bal_jid = settled2[bal_nid]["job_id"]
            comp_rec = exec_manifest.read_manifest(conn, bal_jid)["completion"]["sci_verification_receipt"]
            self.assertEqual(comp_rec["overall_scientific_verdict"], "UNASSESSED", (pfx, comp_rec))
            rec_doc = assets.read_json(comp_rec["artifact_ref"])
            self.assertTrue(rec_doc["layer1_frozen_intent"]["unattributed_spec_loss_ignored"], (pfx, rec_doc))
            self.assertEqual(rec_doc["consumption_eligibility"][0]["reason"], "unattributed_spec_loss_ignored_unassessable")
            prsi = cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                conn, run2_id, capability="meter-energy-balance@1", job_id=bal_jid, result_ref=settled2[bal_nid]["result_ref"]
            )
            self.assertEqual((prsi["status"], prsi["accepted"], prsi["rejected"]), ("UNKNOWN", None, False), (pfx, prsi))

        # 4. Adversarial checks (Blocker C fabrication + Codex R02 C2 full delivered-output fidelity):
        #    (a) balance.json fabricating reported_loss_kwh=15 when frozen admission inputs had None -> CONTRADICTED
        missing_bal_nid = adopted2["aliases"]["local:b_missing500-balance"]
        missing_bal_jid = settled2[missing_bal_nid]["job_id"]
        orig_adm = exec_manifest.read_manifest(conn, missing_bal_jid)["admission"]
        reg = plugin_loader.bootstrap(selected=[("org.gx.meter-energy-verifier", "1.0.0")])
        v_contrib = reg.get("org.gx.meter-energy-verifier", "1.0.0").contributions.verifiers[
            "org.gx.meter_energy.conservation_verifier/1"
        ]
        ov = verification.OutputVerifier(
            operator_version=v_contrib.operator_version,
            evaluate=v_contrib.evaluate,
            verifier_id=v_contrib.verifier_id,
            sandboxed=True,
        )
        fabricated_path = stage / "fabricated_balance.json"
        fabricated_bytes = json.dumps({
            "schema": "gx.meter_energy_balance/1",
            "site_id": "site_beta_missing500",
            "tolerance_kwh": 0.1,
            "timestamps_monotonic": True,
            "sensor_dropout": False,
            "main_meter_kwh": 500.0,
            "submeter_kwh_by_id": {"cold_room": 310.0, "lighting": 175.0},
            "submeter_total_kwh": 485.0,
            "reported_loss_kwh": 15.0,  # FABRICATED — absent from frozen admission inputs!
            "reported_loss_source": "self_filled",
            "inferred_unaccounted_gap_kwh": 15.0,
            "conservation_residual_kwh": 0.0,
            "status": "conserved",
        }).encode("utf-8")
        fabricated_path.write_bytes(fabricated_bytes)
        fab_rec = ov.assess(
            conn=conn,
            run_id=run2_id,
            job_id="gxj_fab_test",
            capability="meter-energy-balance@1",
            staged_files={"balance.json": (fabricated_path, hashlib.sha256(fabricated_bytes).hexdigest())},
            admission=orig_adm,
        )
        self.assertIsInstance(fab_rec, verification.Receipt)
        self.assertEqual(fab_rec.document["overall_scientific_verdict"], "CONTRADICTED", fab_rec.document)
        self.assertEqual(
            fab_rec.document["consumption_eligibility"][0]["reason"],
            "output_contradicts_frozen_inputs",
        )
        self.assertIn(
            "fabricated_reported_loss_without_input",
            fab_rec.document["layer3_coordinate_recomputation"]["output_contradictions"],
        )

        # (b) Codex R02 C2 full delivered-output fidelity on real `loss15` admission:
        #     Clean untampered balance.json -> VERIFIED / ELIGIBLE;
        #     EVERY single-field tamper (re-hashed) -> CONTRADICTED / INELIGIBLE_CONTRADICTED!
        loss15_nid = adopted2["aliases"]["local:b_loss15-balance"]
        loss15_jid = settled2[loss15_nid]["job_id"]
        loss15_adm = exec_manifest.read_manifest(conn, loss15_jid)["admission"]
        clean_loss15 = assets.read_json(settled2[loss15_nid]["result_ref"])

        clean_path = stage / "clean_loss15.json"
        clean_bytes = json.dumps(clean_loss15, sort_keys=True).encode("utf-8")
        clean_path.write_bytes(clean_bytes)
        clean_rec = ov.assess(
            conn=conn,
            run_id=run2_id,
            job_id="gxj_c2_clean",
            capability="meter-energy-balance@1",
            staged_files={"balance.json": (clean_path, hashlib.sha256(clean_bytes).hexdigest())},
            admission=loss15_adm,
        )
        self.assertEqual(clean_rec.document["overall_scientific_verdict"], "VERIFIED", clean_rec.document)
        self.assertEqual(clean_rec.document["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")

        c2_tampers = [
            ("residual", lambda d: d.__setitem__("conservation_residual_kwh", 1000.0), "conservation_residual_mismatch"),
            ("submeter_item", lambda d: d["submeter_kwh_by_id"].__setitem__("cold_room", 1310.0), "submeter_readings_mismatch"),
            ("submeter_total", lambda d: d.__setitem__("submeter_total_kwh", 1485.0), "submeter_total_mismatch"),
            ("loss_source", lambda d: d.__setitem__("reported_loss_source", "meter_spec"), "reported_loss_source_mismatch"),
            ("status", lambda d: d.__setitem__("status", "conservation_anomaly"), "status_mismatch"),
        ]
        for label, mutator, exp_code in c2_tampers:
            tampered = json.loads(json.dumps(clean_loss15))
            mutator(tampered)
            tpath = stage / f"tamper_{label}.json"
            tbytes = json.dumps(tampered, sort_keys=True).encode("utf-8")
            tpath.write_bytes(tbytes)
            trec = ov.assess(
                conn=conn,
                run_id=run2_id,
                job_id=f"gxj_c2_{label}",
                capability="meter-energy-balance@1",
                staged_files={"balance.json": (tpath, hashlib.sha256(tbytes).hexdigest())},
                admission=loss15_adm,
            )
            self.assertEqual(trec.document["overall_scientific_verdict"], "CONTRADICTED", (label, trec.document))
            self.assertEqual(
                trec.document["consumption_eligibility"][0]["eligibility_status"],
                "INELIGIBLE_CONTRADICTED",
                (label, trec.document),
            )
            self.assertEqual(
                trec.document["consumption_eligibility"][0]["reason"],
                "output_contradicts_frozen_inputs",
                (label, trec.document),
            )
            self.assertIn(
                exp_code,
                trec.document["layer3_coordinate_recomputation"]["output_contradictions"],
                (label, trec.document),
            )

        # (c) Legacy persisted "unknown_site" telemetry_series + "unknown_site" spec loss15 -> still UNASSESSED (never matched!)
        #     and rounded boundary tolerance (main=500.0, sub=500.1, loss=0.0, tol=0.1) -> VERIFIED / ELIGIBLE.
        legacy_series_ref = assets.put(
            run_id=run2_id,
            kind="json_report",
            media_type="application/json",
            origin="HOST_PUT",
            put_by="test",
            content=json.dumps({
                "schema": "gx.meter_telemetry_series/1",
                "site_id": "unknown_site",
                "interval_count": 1,
                "timestamps_monotonic": True,
                "sensor_dropout": False,
                "main_meter_kwh": 500.0,
                "submeter_kwh_by_id": {"cold_room": 310.0, "lighting": 175.0},
                "reported_loss_kwh": None,
            }),
        ).artifact_ref
        legacy_bal_path = stage / "legacy_unknown_bal.json"
        legacy_bal_bytes = json.dumps({
            "schema": "gx.meter_energy_balance/1",
            "site_id": "unknown_site",
            "tolerance_kwh": 0.1,
            "timestamps_monotonic": True,
            "sensor_dropout": False,
            "main_meter_kwh": 500.0,
            "submeter_kwh_by_id": {"cold_room": 310.0, "lighting": 175.0},
            "submeter_total_kwh": 485.0,
            "reported_loss_kwh": None,
            "reported_loss_source": None,
            "inferred_unaccounted_gap_kwh": 15.0,
            "conservation_residual_kwh": None,
            "status": "unassessable_missing_loss_measurement",
        }, sort_keys=True).encode("utf-8")
        legacy_bal_path.write_bytes(legacy_bal_bytes)
        legacy_rec = ov.assess(
            conn=conn,
            run_id=run2_id,
            job_id="gxj_legacy_unknown_site",
            capability="meter-energy-balance@1",
            staged_files={"balance.json": (legacy_bal_path, hashlib.sha256(legacy_bal_bytes).hexdigest())},
            admission={
                "inputs": [
                    {"role": "telemetry_series", "artifact_ref": legacy_series_ref},
                    {"role": "meter_spec", "artifact_ref": r2_refs["placeholder_loss_spec"]},
                ]
            },
        )
        self.assertEqual(legacy_rec.document["overall_scientific_verdict"], "UNASSESSED", legacy_rec.document)
        self.assertTrue(legacy_rec.document["layer1_frozen_intent"]["unattributed_spec_loss_ignored"])
        self.assertEqual(
            legacy_rec.document["consumption_eligibility"][0]["reason"],
            "unattributed_spec_loss_ignored_unassessable",
        )

        # Boundary tolerance: main=500.0, sub=500.1, loss=0.0, tol=0.1 -> rounded residual 0.1 <= 0.1 -> VERIFIED / ELIGIBLE
        bnd_series_ref = assets.put(
            run_id=run2_id,
            kind="json_report",
            media_type="application/json",
            origin="HOST_PUT",
            put_by="test",
            content=json.dumps({
                "schema": "gx.meter_telemetry_series/1",
                "site_id": "site_beta_boundary",
                "interval_count": 1,
                "timestamps_monotonic": True,
                "sensor_dropout": False,
                "main_meter_kwh": 500.0,
                "submeter_kwh_by_id": {"cold_room": 310.0, "lighting": 190.1},
                "reported_loss_kwh": 0.0,
            }),
        ).artifact_ref
        bnd_bal_path = stage / "boundary_tol_bal.json"
        bnd_bal_bytes = json.dumps({
            "schema": "gx.meter_energy_balance/1",
            "site_id": "site_beta_boundary",
            "tolerance_kwh": 0.1,
            "timestamps_monotonic": True,
            "sensor_dropout": False,
            "main_meter_kwh": 500.0,
            "submeter_kwh_by_id": {"cold_room": 310.0, "lighting": 190.1},
            "submeter_total_kwh": 500.1,
            "reported_loss_kwh": 0.0,
            "reported_loss_source": "telemetry_series",
            "inferred_unaccounted_gap_kwh": -0.1,
            "conservation_residual_kwh": 0.1,
            "status": "conserved",
        }, sort_keys=True).encode("utf-8")
        bnd_bal_path.write_bytes(bnd_bal_bytes)
        bnd_rec = ov.assess(
            conn=conn,
            run_id=run2_id,
            job_id="gxj_boundary_tol",
            capability="meter-energy-balance@1",
            staged_files={"balance.json": (bnd_bal_path, hashlib.sha256(bnd_bal_bytes).hexdigest())},
            admission={
                "inputs": [
                    {"role": "telemetry_series", "artifact_ref": bnd_series_ref},
                    {"role": "meter_spec", "artifact_ref": r2_refs["meter_spec"]},
                ]
            },
        )
        self.assertEqual(bnd_rec.document["overall_scientific_verdict"], "VERIFIED", bnd_rec.document)
        self.assertEqual(bnd_rec.document["consumption_eligibility"][0]["eligibility_status"], "ELIGIBLE")

    def test_06_domain2_release_catalog_invariants_and_zero_pyc(self):
        """Release catalog report passes with strict taxonomy on org.gx.meter-energy-audit/1.0.0 and 0 .pyc."""
        rep = catalog_invariants.release_catalog_report()
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["problems"], [])
        self.assertEqual(rep["checked"]["static_catalog_index"], "valid")
        self.assertIn("org.gx.meter-energy-audit/1.0.0", rep["checked"]["strict_taxonomy_packages"])
        pyc = list((config.HARNESS_ROOT / "plugins").rglob("*.pyc"))
        self.assertEqual(pyc, [], pyc)


if __name__ == "__main__":
    unittest.main()
