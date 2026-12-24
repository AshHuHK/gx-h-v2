"""Phase 21A Commit 1 tests: R03 hygiene fixes and live community_lead anti-laundering guard."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from gx_core.artifacts.service import ArtifactService
from gx_core.domain import ids
from gx_core.p0 import (
    object_envelope,
    research_report,
    v62_maturity,
    v62_outputs,
    v62_rounds,
    v62_sources,
)
from gx_core.persistence import store


class Phase21Commit1HygieneAndCommunityGuardTests(unittest.TestCase):
    def _fresh_conn(self) -> tuple[sqlite3.Connection, Path]:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        db_path = root / "state" / "gx.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = store.open_store(db_path)
        self.addCleanup(conn.close)
        return conn, root

    def _insert_run(self, conn: sqlite3.Connection, run_id: str, objective: str) -> None:
        conn.execute(
            "INSERT INTO runs(run_id, project_ref, objective, status, inputs_json, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (run_id, "proj_test", objective, "RUNNING", "{}", "2026-12-24T00:00:00Z", "2026-12-24T00:00:00Z"),
        )

    def test_01_changed_refs_generator_materialized_once_matches_list(self):
        """object_envelope.project_affected_branches handles single-use iterators identically to lists."""
        conn, _ = self._fresh_conn()
        run_id = "gxr_gen_test"
        conn.execute("PRAGMA foreign_keys=OFF")
        with store.transaction(conn):
            self._insert_run(conn, run_id, "test")
            for jid, out_ref, out_name in (("gxj_a", "gxa_out_a", "a.json"), ("gxj_d", "gxa_out_d", "d.json")):
                conn.execute(
                    "INSERT INTO jobs(job_id, run_id, task_id, capability_id, capability_version, status, "
                    "idempotency_key, submit_intent_json, input_manifest_ref, outcome_json, created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        jid, run_id, "gxt_1", "demo-cap", "1", "SUCCEEDED",
                        f"idem_{jid}", "{}", f"im_{jid}",
                        json.dumps({"outputs": [{"artifact_ref": out_ref, "output_name": out_name}]}),
                        "2026-12-24T00:00:00Z",
                    ),
                )
                conn.execute(
                    "INSERT INTO artifacts(artifact_ref, run_id, job_id, kind, namespace, rel_path, media_type, "
                    "bytes, sha256, origin, provenance_json, published, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        out_ref, run_id, jid, "demo_out", run_id, out_name, "application/json",
                        2, "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
                        "JOB_OUTPUT", "{}", 1, "2026-12-24T00:00:00Z",
                    ),
                )
            for idx, (nid, jid, spec) in enumerate((
                ("n_a", "gxj_a", {"capability": "demo-cap@1"}),
                ("n_b", None, {"capability": "demo-cap@1", "evidence_gate": {"producer_node": "n_a"}}),
                ("n_c", None, {"capability": "demo-cap@1", "depends_on": ["n_a"]}),
                ("n_d", "gxj_d", {"capability": "demo-cap@1"}),
            )):
                conn.execute(
                    "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, "
                    "operation_key, status, job_id) VALUES(?,?,?,?,?,?,?,?,?)",
                    (nid, run_id, "run", 1, "gxd_1", json.dumps(spec), f"op_{idx}", "SUCCEEDED" if jid else "PENDING", jid),
                )

        res_list = object_envelope.project_affected_branches(conn, run_id, ["gxa_out_a"])
        res_gen = object_envelope.project_affected_branches(conn, run_id, iter(["gxa_out_a"]))
        self.assertEqual(res_gen, res_list)
        self.assertEqual({x["node_id"] for x in res_gen["affected_nodes"]}, {"n_a", "n_b", "n_c"})
        self.assertEqual([x["node_id"] for x in res_gen["unaffected_valid_nodes"]], ["n_d"])
        # None input also handled cleanly without TypeError
        res_none = object_envelope.project_affected_branches(conn, run_id, None)
        self.assertEqual(res_none["affected_nodes"], [])

    def test_02_delivered_summary_metric_rendering_and_explicit_unresolved_gap(self):
        """research_report._render_delivered_summary expands verified tags and marks missing/truncated gaps."""
        conn, _ = self._fresh_conn()
        metrics = [
            {
                "schema": "gx.verified_metric/1",
                "metric_ref": "metric_obs_pos",
                "artifact_ref": "gxa_src1",
                "metric_id": "observed_positions",
                "scope": {"object": "1VYM"},
                "display": "768",
                "unit": "1",
            },
            {
                "schema": "gx.verified_metric/1",
                "metric_ref": "metric_decl_pos",
                "artifact_ref": "gxa_src1",
                "metric_id": "declared_positions",
                "scope": {"object": "1VYM"},
                "display": "783",
                "unit": "1",
            },
        ]
        raw_text = (
            "1VYM has {{metric:gxa_src1:observed_positions}} of {{metric:gxa_src1:declared_positions}} "
            "positions, {{metric:gxa_src1:missing_metric}} and {{metric:gxa_src1:disulfi"
        )
        rendered = research_report._render_delivered_summary(
            conn, "gxr_dummy", raw_text, metrics=metrics, render_version="atomic_v1"
        )
        self.assertNotIn("{{metric:", rendered)
        self.assertIn("1VYM has 768 of 783 positions", rendered)
        self.assertIn("[Unresolved metric gxa_src1:missing_metric:", rendered)
        self.assertIn("[Malformed metric citation]", rendered)

    def test_03_community_lead_never_launders_into_formal_evidence_or_maturity(self):
        """Adversarial test: community_lead stays non-formal across _nature(reviewed=True), rounds, maturity, and transforms."""
        conn, _ = self._fresh_conn()
        run_id = "gxr_comm_guard"
        arts = ArtifactService(conn)

        lead_doc = {
            "source_id": "wechat:test123",
            "provider": "wechat",
            "canonical_url": "https://mp.weixin.qq.com/s/test123",
            "acquisition_mode": "manual_import",
            "evidence_kind": "community_lead",
            "disposition": "requires_primary_source_followup",
            "title": "Some WeChat post claiming 10x improvement",
            "paragraphs": [{"locator": "paragraph:1", "text": "We saw 10x gain; see DOI 10.1038/s41586-024-00001-1."}],
            "primary_source_candidates": [{"identifier": "doi:10.1038/s41586-024-00001-1", "locator": "paragraph:1"}],
        }
        lead_bytes = json.dumps(lead_doc, ensure_ascii=False).encode("utf-8")
        lead_sha = hashlib.sha256(lead_bytes).hexdigest()

        with store.transaction(conn):
            self._insert_run(conn, run_id, "test community guard")
            pub_lead = arts.publish_bytes(
                namespace=run_id,
                rel_path="community-lead.json",
                kind="community_lead",
                data=lead_bytes,
                expected_sha256=lead_sha,
                media_type="application/json",
                run_id=run_id,
                actor="tester",
                origin="INGEST",
                provenance={"evidence_kind": "community_lead", "disposition": "requires_primary_source_followup"},
            )
            lead_ref = pub_lead.artifact_ref

            # Also publish an untyped JSON artifact whose body itself declares community_lead (no kind/provenance hint)
            untyped_pub = arts.publish_bytes(
                namespace=run_id,
                rel_path="raw_xhs_export.json",
                kind="run_input",
                data=lead_bytes,
                expected_sha256=lead_sha,
                media_type="application/json",
                run_id=run_id,
                actor="tester",
                origin="INGEST",
                provenance={},
            )
            untyped_ref = untyped_pub.artifact_ref

            # Also simulate a gx_python_transform derived artifact whose parent is lead_ref
            derived_bytes = json.dumps({"summary_ratio": 10.0}).encode("utf-8")
            derived_sha = hashlib.sha256(derived_bytes).hexdigest()
            derived_pub = arts.publish_bytes(
                namespace=run_id,
                rel_path="derived.json",
                kind="derived_transform",
                data=derived_bytes,
                expected_sha256=derived_sha,
                media_type="application/json",
                run_id=run_id,
                actor="tester",
                origin="BACKEND",
                provenance={},
            )
            derived_ref = derived_pub.artifact_ref
            conn.execute(
                "INSERT INTO p0_derived_transforms(transform_id, run_id, scope, task_id, thread_id, turn_id, "
                "call_id, operation_key, artifact_ref, artifact_sha256, parent_refs_json, parent_sha256s_json, "
                "script_sha256, output_filename, media_type, bytes, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "gxtf_1", run_id, "run", "gxt_1", "th_1", "tu_1",
                    "call_1", "op_tf_1", derived_ref, derived_sha,
                    json.dumps([lead_ref]), json.dumps({lead_ref: lead_sha}),
                    "0" * 64, "derived.json", "application/json", len(derived_bytes), "2026-12-24T00:00:00Z",
                ),
            )

        # 1) v62_sources._nature MUST return 'community_lead' even when reviewed=True
        src_with_prov = {
            "namespace": run_id,
            "blob_artifact_ref": lead_ref,
            "provenance_json": json.dumps({"evidence_kind": "community_lead"}),
        }
        self.assertEqual(v62_sources._nature(src_with_prov, reviewed=False, conn=conn), "community_lead")
        self.assertEqual(v62_sources._nature(src_with_prov, reviewed=True, conn=conn), "community_lead")

        # Even if provenance_json omitted evidence_kind, inspecting the blob artifact catches community_lead!
        src_no_prov = {
            "namespace": run_id,
            "blob_artifact_ref": untyped_ref,
            "provenance_json": "{}",
        }
        self.assertEqual(v62_sources._nature(src_no_prov, reviewed=True, conn=conn), "community_lead")

        # Real sqlite3.Row regression check: _nature MUST work on sqlite3.Row (which has no .get() method!)
        sql_row_comm = conn.execute(
            "SELECT ? AS namespace, ? AS blob_artifact_ref, ? AS provenance_json",
            (run_id, lead_ref, "{}"),
        ).fetchone()
        self.assertEqual(v62_sources._nature(sql_row_comm, reviewed=False, conn=conn), "community_lead")
        self.assertEqual(v62_sources._nature(sql_row_comm, reviewed=True, conn=conn), "community_lead")
        sql_row_primary = conn.execute(
            "SELECT ? AS namespace, ? AS blob_artifact_ref, ? AS provenance_json",
            (run_id, "gxa_non_comm_primary", json.dumps({"role": "published_paper"})),
        ).fetchone()
        self.assertEqual(v62_sources._nature(sql_row_primary, reviewed=False, conn=conn), "module_suggestion")
        self.assertEqual(v62_sources._nature(sql_row_primary, reviewed=True, conn=conn), "formal_evidence")

        # 2) v62_maturity.qualified_ground MUST reject BOTH reviewed community_lead AND derived_transform from it
        claim = {"statement": "Compound X gives 10x gain", "scope": "in_vitro", "maturity_lineage": ["gxh_1@1"]}
        reviewed_comm_fact = {
            "source_class": "reviewed_source_evidence",
            "record_nature": v62_sources._nature(src_with_prov, reviewed=True, conn=conn),
            "verdict": "SUPPORTED",
            "direction": "supports",
            "applicability": "in_vitro",
            "claim": claim["statement"],
            "target_claim_ref": "gxh_1@1",
        }
        self.assertFalse(v62_maturity.qualified_ground(reviewed_comm_fact, claim, require_acquisition=False))

        # 3) v62_outputs.classify MUST classify lead_ref & untyped_ref as community_lead,
        #    and propagate community_lead into derived_ref's upstream_natures
        cls_lead = v62_outputs.classify(conn, run_id, lead_ref)
        self.assertEqual(cls_lead["nature"], "community_lead")
        self.assertIn("community_lead", cls_lead["upstream_natures"])

        cls_untyped = v62_outputs.classify(conn, run_id, untyped_ref)
        self.assertEqual(cls_untyped["nature"], "community_lead")

        cls_derived = v62_outputs.classify(conn, run_id, derived_ref)
        self.assertIn("community_lead", cls_derived["upstream_natures"])
        self.assertFalse(cls_derived.get("original_inputs_grounded", False))
        derived_fact = {
            "source_class": "job_output",
            "record_nature": cls_derived["nature"],
            "output_provenance": cls_derived,
        }
        self.assertFalse(v62_maturity.qualified_ground(derived_fact, claim, require_acquisition=False))

        # 4) v62_rounds._reference MUST return None for community_lead and derived_ref
        cursor = v62_rounds._cursor(conn, run_id)
        self.assertIsNone(v62_rounds._reference(conn, run_id, lead_ref, "run", cursor))
        self.assertIsNone(v62_rounds._reference(conn, run_id, derived_ref, "run", cursor))

        # 5) Sanity: normal primary paper with reviewed=True STILL returns 'formal_evidence'
        primary_src = {"namespace": run_id, "blob_artifact_ref": None, "provenance_json": "{}"}
        self.assertEqual(v62_sources._nature(primary_src, reviewed=True, conn=conn), "formal_evidence")
        self.assertEqual(v62_sources._nature(primary_src, reviewed=False, conn=conn), "module_suggestion")

    def test_04_community_lead_extraction_and_review_retain_restriction_through_transform(self):
        """Codex #3 regression: community_lead -> extraction -> review -> derived_transform MUST retain
        upstream_natures=['community_lead'] and fail require_acquisition=True/False, while independent
        primary paper acquisition -> review -> transform stays unrestricted.
        """
        conn, _ = self._fresh_conn()
        run_id = "gxr_comm_review_tf"
        arts = ArtifactService(conn)

        lead_bytes = json.dumps({
            "schema": "gx.community-lead/2",
            "evidence_kind": "community_lead",
            "disposition": "requires_primary_source_followup",
            "title": "Community post",
        }).encode("utf-8")
        lead_sha = hashlib.sha256(lead_bytes).hexdigest()

        primary_bytes = b"<article><body><p>Primary peer-reviewed paper text.</p></body></article>"
        primary_sha = hashlib.sha256(primary_bytes).hexdigest()

        with store.transaction(conn):
            self._insert_run(conn, run_id, "test community review transform guard")
            pub_lead = arts.publish_bytes(
                namespace=run_id, rel_path="lead.json", kind="community_lead",
                data=lead_bytes, expected_sha256=lead_sha, media_type="application/json",
                run_id=run_id, actor="tester", origin="INGEST",
                provenance={"evidence_kind": "community_lead"},
            )
            pub_primary = arts.publish_bytes(
                namespace=run_id, rel_path="primary.xml", kind="scholarly_original",
                data=primary_bytes, expected_sha256=primary_sha, media_type="application/xml",
                run_id=run_id, actor="tester", origin="INGEST",
                provenance={"role": "published_paper"},
            )

            # 1) Extraction & Review of community_lead (both with record_nature='community_lead' AND with omitted record_nature!)
            ext_comm_bytes = json.dumps({
                "schema": "gx.v62.source_extraction.1",
                "record_nature": "community_lead",
                "source_ref": pub_lead.artifact_ref,
                "quote": "10x gain",
            }).encode("utf-8")
            ext_comm_sha = hashlib.sha256(ext_comm_bytes).hexdigest()
            pub_ext_comm = arts.publish_bytes(
                namespace=run_id, rel_path="ext_comm.json", kind=v62_sources.EXTRACTION,
                data=ext_comm_bytes, expected_sha256=ext_comm_sha, media_type="application/json",
                run_id=run_id, actor="th_1", origin="BACKEND", provenance={},
            )
            rev_comm_bytes = json.dumps({
                "schema": "gx.v62.evidence_review.1",
                "record_nature": "community_lead",
                "source_ref": pub_lead.artifact_ref,
                "evidence_ref": pub_ext_comm.artifact_ref,
                "verdict": "SUPPORTED",
            }).encode("utf-8")
            rev_comm_sha = hashlib.sha256(rev_comm_bytes).hexdigest()
            pub_rev_comm = arts.publish_bytes(
                namespace=run_id, rel_path="rev_comm.json", kind=v62_sources.REVIEW_RECORD,
                data=rev_comm_bytes, expected_sha256=rev_comm_sha, media_type="application/json",
                run_id=run_id, actor="th_2", origin="BACKEND", provenance={},
            )
            # Review omitting record_nature still traces back through evidence_ref -> source_ref -> community_lead!
            rev_stripped_bytes = json.dumps({
                "schema": "gx.v62.evidence_review.1",
                "evidence_ref": pub_ext_comm.artifact_ref,
                "verdict": "SUPPORTED",
            }).encode("utf-8")
            rev_stripped_sha = hashlib.sha256(rev_stripped_bytes).hexdigest()
            pub_rev_stripped = arts.publish_bytes(
                namespace=run_id, rel_path="rev_stripped.json", kind=v62_sources.REVIEW_RECORD,
                data=rev_stripped_bytes, expected_sha256=rev_stripped_sha, media_type="application/json",
                run_id=run_id, actor="th_2", origin="BACKEND", provenance={},
            )

            # 2) Independent primary paper extraction & review (must NOT be flagged community_lead!)
            rev_prim_bytes = json.dumps({
                "schema": "gx.v62.evidence_review.1",
                "record_nature": "formal_evidence",
                "source_ref": pub_primary.artifact_ref,
                "verdict": "SUPPORTED",
            }).encode("utf-8")
            rev_prim_sha = hashlib.sha256(rev_prim_bytes).hexdigest()
            pub_rev_prim = arts.publish_bytes(
                namespace=run_id, rel_path="rev_prim.json", kind=v62_sources.REVIEW_RECORD,
                data=rev_prim_bytes, expected_sha256=rev_prim_sha, media_type="application/json",
                run_id=run_id, actor="th_2", origin="BACKEND", provenance={},
            )

            # 3) Derived transforms built on top of each review/extraction
            tf_refs = {}
            for tag, parent_ref, parent_sha in (
                ("from_ext_comm", pub_ext_comm.artifact_ref, ext_comm_sha),
                ("from_rev_comm", pub_rev_comm.artifact_ref, rev_comm_sha),
                ("from_rev_stripped", pub_rev_stripped.artifact_ref, rev_stripped_sha),
                ("from_rev_prim", pub_rev_prim.artifact_ref, rev_prim_sha),
            ):
                b = json.dumps({"tag": tag, "val": 1}).encode("utf-8")
                s = hashlib.sha256(b).hexdigest()
                pub = arts.publish_bytes(
                    namespace=run_id, rel_path=f"tf_{tag}.json", kind="derived_transform",
                    data=b, expected_sha256=s, media_type="application/json",
                    run_id=run_id, actor="th_1", origin="BACKEND", provenance={},
                )
                conn.execute(
                    "INSERT INTO p0_derived_transforms(transform_id, run_id, scope, task_id, thread_id, turn_id, "
                    "call_id, operation_key, artifact_ref, artifact_sha256, parent_refs_json, parent_sha256s_json, "
                    "script_sha256, output_filename, media_type, bytes, created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        f"gxtf_{tag}", run_id, "run", "gxt_1", "th_1", "tu_1",
                        f"call_{tag}", f"op_{tag}", pub.artifact_ref, s,
                        json.dumps([parent_ref]), json.dumps({parent_ref: parent_sha}),
                        "0" * 64, f"tf_{tag}.json", "application/json", len(b), "2026-12-24T00:00:00Z",
                    ),
                )
                tf_refs[tag] = pub.artifact_ref

        claim = {"statement": "Compound X works", "scope": "in_vitro", "maturity_lineage": ["gxh_1@1"]}
        for tag in ("from_ext_comm", "from_rev_comm", "from_rev_stripped"):
            cls = v62_outputs.classify(conn, run_id, tf_refs[tag])
            self.assertIn("community_lead", cls["upstream_natures"], f"{tag} dropped community_lead!")
            self.assertFalse(cls.get("original_inputs_grounded", False))
            self.assertFalse(cls.get("independence_complete", False))
            fact = {"source_class": "job_output", "record_nature": cls["nature"], "output_provenance": cls}
            self.assertFalse(v62_maturity.qualified_ground(fact, claim, require_acquisition=True))
            self.assertFalse(v62_maturity.qualified_ground(fact, claim, require_acquisition=False))

        # Independent primary paper follow-up remains unrestricted (NOT tagged community_lead!)
        cls_prim = v62_outputs.classify(conn, run_id, tf_refs["from_rev_prim"])
        self.assertNotIn("community_lead", cls_prim["upstream_natures"])
        self.assertNotEqual(cls_prim["nature"], "community_lead")


if __name__ == "__main__":
    unittest.main()
