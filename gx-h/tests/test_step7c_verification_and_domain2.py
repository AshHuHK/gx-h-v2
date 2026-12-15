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
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core import config
from gx_core.jobs import verification
from gx_core.p0 import consumption_gate, cross_run_rsi, object_envelope, report_view, v62_sources
from gx_core.persistence import store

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


if __name__ == "__main__":
    unittest.main()
