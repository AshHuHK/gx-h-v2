"""Phase 18 (Step 31) Batch 1 regression & scientific red-line tests:
1. Stateless gx_task_context default operations folding + explicit include_operations=true expansion
   (modern harness_policy module root + native subagent, invalid-arg rejection, legacy preservation).
2. Continuity-context archival-vs-readable partitioning + deduplicated latest rationale + unified
   authorized_readable_entries filtering proof-only verification receipts & private branches across
   first-screen briefs, gx_task_context refresh, and artifact_not_authorized refusals.
3. Purpose-driven module_report_bundle read_guide (read_v2 gating, v623 verified_readings, subagent
   stripping of root-only endpoint_view='compact', and strict non-relaxation of full-body coverage).
4. Locked contract_digest() and <5,000 B menu schema budget guard.
"""
from __future__ import annotations

import json
import unittest

from gx_core import contracts
from gx_core.artifacts.service import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    derived_handoff,
    evidence_delivery,
    harness_policy,
    module_hierarchy,
    roots,
    v6_native,
    v62_native,
    v62_reports,
    v621_policy,
)
from gx_core.persistence import store
from tests import test_wave2_brain_autonomy as w2


class TestStep31Phase18Batch1(unittest.TestCase):
    def test_01_module_task_context_default_folded_and_explicit_expand(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        opened = w2._open_adhoc_module(study, "m-phase18-ops", inputs=study.materials)
        worker = study.next_actor(opened["scope"])

        # Tool menu exposes optional boolean include_operations on modern module gx_task_context
        w_brief = v6_native.brief(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (worker.task_id,)).fetchone())
        menu = v6_native.tool_specs(roots.WORKER_TOOLS, w_brief, conn=conn, run_id=rid)
        ctx_spec = next(t for t in menu if t["name"] == "gx_task_context")
        self.assertEqual(ctx_spec["inputSchema"]["properties"].get("include_operations"), {"type": "boolean"})
        self.assertLess(len(json.dumps(ctx_spec, separators=(",", ":")).encode("utf-8")), 5000)

        # Seed 8 operations into an immutable research_contexts snapshot and compact the wire brief
        orig_ops = [
            {
                "tool": "gx_query_catalog",
                "operation_key": f"cat-{i}",
                "call_id": f"c-cat-{i}",
                "result_sha256": f"{i}" * 64,
                "artifact_refs": [f"gxa_cat_{i}"],
                "payload": "p" * 240,
            }
            for i in range(8)
        ]
        ctx_row = conn.execute(
            "SELECT rc.* FROM v6_decision_tasks dt JOIN research_contexts rc USING(context_ref, run_id) "
            "WHERE dt.task_id=?",
            (worker.task_id,),
        ).fetchone()
        snap = json.loads(ctx_row["snapshot_json"])
        snap["operations"] = orig_ops
        new_ctx_ref = f"{ctx_row['context_ref']}_p18"
        folded_pkt = v6_native.compact_brief_operations(conn, rid, worker.task_id, snap, same_thread=True)
        self.assertIn("folded_prior_operations", folded_pkt)
        self.assertEqual(
            folded_pkt["folded_prior_operations"]["full_history_via"],
            "gx_task_context(include_operations=true)",
        )
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO research_contexts(context_ref, run_id, version, previous_context_ref, snapshot_json, sha256, event_cursor, created_by, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    new_ctx_ref,
                    rid,
                    int(ctx_row["version"]) + 200,
                    ctx_row["context_ref"],
                    json.dumps(snap),
                    "1" * 64,
                    ctx_row["event_cursor"],
                    "test",
                    ctx_row["created_at"],
                ),
            )
            conn.execute(
                "UPDATE v6_decision_tasks SET context_ref=? WHERE task_id=?",
                (new_ctx_ref, worker.task_id),
            )
            conn.execute(
                "UPDATE p0_roots SET brief=? WHERE task_id=?",
                (v6_native.PREFIX + json.dumps(folded_pkt), worker.task_id),
            )

        # 1) Default {} via real native root tool call keeps operations compact (no re-hydration!)
        default_res = study.call(worker, "gx_task_context", {}, "p18-ctx-default")
        self.assertEqual(len(default_res["operations"]), 2)
        self.assertIn("folded_prior_operations", default_res)

        # 2) Explicit {"include_operations": False} also stays compact
        false_res = study.call(worker, "gx_task_context", {"include_operations": False}, "p18-ctx-false")
        self.assertEqual(len(false_res["operations"]), 2)
        self.assertIn("folded_prior_operations", false_res)

        # 3) Explicit {"include_operations": True} expands all 8 frozen operations in exact order
        expanded_res = study.call(worker, "gx_task_context", {"include_operations": True}, "p18-ctx-expand")
        self.assertEqual(expanded_res["operations"], orig_ops)
        self.assertNotIn("folded_prior_operations", expanded_res)
        self.assertNotIn("folded_read_operations", expanded_res)

        # 4) Invalid arguments rejected cleanly with field='include_operations'
        for bad_args, cid in (
            ({"include_operations": "yes"}, "p18-ctx-bad-type"),
            ({"unknown_flag": True}, "p18-ctx-bad-key"),
        ):
            with self.subTest(bad_args=bad_args):
                with self.assertRaises(SchemaInvalid) as exc:
                    study.call(worker, "gx_task_context", bad_args, cid)
                self.assertEqual(exc.exception.details.get("field"), "include_operations")

        # 6) Module native subagent _child_task_context also supports {} compact & include_operations=True expanded
        stub = object.__new__(roots.Roots)
        stub.conn = conn
        stub.run_id = rid
        stub.mode = study.roots.mode
        stub._tools_for = study.roots._tools_for
        stub._record_child_tool_read = lambda *a, **kw: None
        mod_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (worker.task_id,)).fetchone())
        child_def = stub._child_task_context("mod-sub-1", "turn-1", "call-1", {}, None, mod_row, "oauth", set())
        self.assertEqual(len(child_def["operations"]), 2)
        self.assertIn("folded_prior_operations", child_def)
        child_exp = stub._child_task_context(
            "mod-sub-1", "turn-1", "call-2", {"include_operations": True}, None, mod_row, "oauth", set()
        )
        self.assertEqual(child_exp["operations"], orig_ops)
        self.assertNotIn("folded_prior_operations", child_exp)
        with self.assertRaises(SchemaInvalid):
            stub._child_task_context("mod-sub-1", "turn-1", "call-3", {"bad": 1}, None, mod_row, "oauth", set())

        # 7) Pre-Phase18 folded brief (full_history_via='gx_task_context') still auto-expands on {} for safe in-flight resume,
        #    while topic_page never expands folded operations even if include_operations=True is passed.
        pre_p18_pkt = {
            **folded_pkt,
            "folded_prior_operations": {
                **folded_pkt["folded_prior_operations"],
                "full_history_via": "gx_task_context",
            },
        }
        pre_p18_row = {**mod_row, "brief": v6_native.PREFIX + json.dumps(pre_p18_pkt)}
        pre_p18_ctx = v6_native.current_context(conn, pre_p18_row)
        self.assertEqual(pre_p18_ctx["operations"], orig_ops)
        self.assertNotIn("folded_prior_operations", pre_p18_ctx)
        topic_ctx = v6_native.current_context(conn, mod_row, topic_page={"refresh_topics": True}, include_operations=True)
        self.assertIn("folded_prior_operations", topic_ctx)
        self.assertEqual(len(topic_ctx["operations"]), 2)

        # 5) Legacy (non-harness_policy) packet still rejects args & auto-hydrates on default call
        legacy_pkt = {k: v for k, v in folded_pkt.items() if k != "harness_policy"}
        with self.assertRaises(SchemaInvalid):
            roots.Roots._parse_module_context_args(legacy_pkt, {"include_operations": True})
        row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (worker.task_id,)).fetchone())
        legacy_row = {**row, "brief": v6_native.PREFIX + json.dumps(legacy_pkt)}
        legacy_ctx = v6_native.current_context(conn, legacy_row)
        self.assertEqual(legacy_ctx["operations"], orig_ops)
        self.assertNotIn("folded_prior_operations", legacy_ctx)

    def test_02_continuity_readability_partition_and_proof_only_exclusion(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        arts = ArtifactService(conn)

        # Create: one readable artifact, one out-of-scope historical artifact, one proof-only receipt, one private-branch artifact
        hist_art = arts.publish_bytes(
            namespace=rid, rel_path="hist/old.json", run_id=rid, kind="job_output", data=b'{"old":1}'
        ).artifact_ref
        receipt_art = arts.publish_bytes(
            namespace=rid, rel_path="verify/receipt.json", run_id=rid, kind="verification_receipt", data=b'{"v":1}'
        ).artifact_ref
        priv_art = arts.publish_bytes(
            namespace=rid,
            rel_path="priv/secret.json",
            run_id=rid,
            kind="job_output",
            data=b'{"secret":true}',
            provenance={"pi_private_branch": "br_other_private"},
        ).artifact_ref

        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())
        readable_mat = study.materials[0]
        with store.transaction(conn):
            # Register receipt_art as proof-only in p0_sci_verification_receipts AND put receipt_art + priv_art into p0_root_artifact_reads
            conn.execute(
                "INSERT INTO p0_sci_verification_receipts(job_id, run_id, capability, receipt_artifact_ref, receipt_sha256, overall_scientific_verdict, schema_valid, chiral_inversion_count, receptor_mutation_count, operator_version, summary_json, recorded_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("gxj_proof_1", rid, "cap@1", receipt_art, "a" * 64, "VERIFIED", 1, 0, 0, "1", "{}", "2026-12-24T00:00:00Z"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO p0_root_artifact_reads(root_key, artifact_ref) VALUES (?,?)",
                (lead_row["root_key"], receipt_art),
            )
            conn.execute(
                "INSERT OR IGNORE INTO p0_root_artifact_reads(root_key, artifact_ref) VALUES (?,?)",
                (lead_row["root_key"], priv_art),
            )

        # 1) Unified authorized_readable_entries excludes BOTH proof-only receipts AND cross-branch private artifacts
        entries = v6_native.authorized_readable_entries(conn, lead_row)
        entry_refs = [ref for ref, _ in entries]
        self.assertIn(readable_mat, entry_refs)
        self.assertNotIn(receipt_art, entry_refs)
        self.assertNotIn(priv_art, entry_refs)
        self.assertNotIn(hist_art, entry_refs)

        # 2) Continuity readability projection partitions archival refs vs readable refs & deduplicates latest rationale
        cc_raw = {
            "scope": "run",
            "prior_decisions": [
                {
                    "decision_ref": "gxa_dec_old_1",
                    "outcome": "revised",
                    "event_cursor": 10,
                    "rationale": "First decision rationale.",
                    "evidence_refs": [readable_mat, hist_art],
                    "ops_summary": [],
                },
                {
                    "decision_ref": "gxa_dec_latest_2",
                    "outcome": "revised",
                    "event_cursor": 20,
                    "rationale": "Latest decision rationale duplicated.",
                    "evidence_refs": [hist_art, receipt_art],
                    "ops_summary": [],
                },
            ],
            "decision_rationale_and_evidence": {
                "decision_ref": "gxa_dec_latest_2",
                "rationale": "Latest decision rationale duplicated.",
                "evidence_refs": [readable_mat, hist_art, receipt_art],
            },
            "open_questions_to_verify": [],
            "newly_arrived_answers": [],
            "authorized_read_hints": [
                {"ref": readable_mat, "media_type": "text/plain", "read_views": ["raw"]},
                {"ref": hist_art, "media_type": "application/json", "read_views": ["raw", "json_index", "json_pointer"]},
                {"ref": receipt_art, "media_type": "application/json", "read_views": ["raw"]},
            ],
        }
        cc_proj = module_hierarchy.project_continuity_readability(
            conn, rid, cc_raw, authorized_refs=set(entry_refs)
        )
        # Latest rationale deduplicated from prior_decisions[-1], retained in decision_rationale_and_evidence
        self.assertEqual(cc_proj["prior_decisions"][0]["rationale"], "First decision rationale.")
        self.assertNotIn("rationale", cc_proj["prior_decisions"][1])
        self.assertEqual(cc_proj["decision_rationale_and_evidence"]["rationale"], "Latest decision rationale duplicated.")
        # Zero out-of-scope or proof-only refs in clickable evidence_refs / authorized_read_hints
        self.assertEqual(cc_proj["prior_decisions"][0]["evidence_refs"], [readable_mat])
        self.assertEqual(cc_proj["prior_decisions"][0]["historical_evidence_refs"], [hist_art])
        self.assertNotIn("evidence_refs", cc_proj["prior_decisions"][1])
        self.assertEqual(cc_proj["prior_decisions"][1]["historical_evidence_refs"], [hist_art, receipt_art])
        self.assertEqual(cc_proj["decision_rationale_and_evidence"]["evidence_refs"], [readable_mat])
        self.assertEqual(cc_proj["decision_rationale_and_evidence"]["historical_evidence_refs"], [hist_art, receipt_art])
        self.assertEqual([h["ref"] for h in cc_proj["authorized_read_hints"]], [readable_mat])
        self.assertIn("readability_note", cc_proj)
        # Architect BLOCK & Codex P2 #2 guard: readability_note MUST NOT restrict reading to partial hint subsets
        self.assertNotIn("only on refs", cc_proj["readability_note"])
        self.assertIn("subset", cc_proj["readability_note"])
        self.assertIn("remain readable", cc_proj["readability_note"])

        # 3) artifact_not_authorized refusal available_refs uses the same unified helper (never exposes receipt_art or priv_art)
        with self.assertRaises(ScopeDenied) as exc:
            study.call(study.lead, "gx_read_artifact", {"ref": hist_art}, "p18-read-hist-denied")
        avail = exc.exception.details.get("available_refs") or []
        self.assertIn(readable_mat, avail)
        self.assertNotIn(receipt_art, avail)
        self.assertNotIn(priv_art, avail)
        self.assertNotIn(hist_art, avail)

        # 4) Claude BLOCK regression: minimal binding dict lacking run_id/task_id (e.g. grid_brief) MUST return
        #    structured ScopeDenied with available_refs (never KeyError!), AND orphan refs without an artifacts row
        #    MUST be excluded by _authorized_refs_for_binding (require_artifact_row=True).
        minimal_binding = {"root_key": lead_row["root_key"]}
        with self.assertRaises(ScopeDenied) as min_exc:
            study.roots._artifact_access(minimal_binding, hist_art, metadata=True)
        min_avail = min_exc.exception.details.get("available_refs") or []
        self.assertIn(readable_mat, min_avail)
        self.assertNotIn(priv_art, min_avail)
        self.assertNotIn(receipt_art, min_avail)

        # Isolated orphan check (no artifacts row) under require_artifact_row=True
        import sqlite3 as _sq
        mem = _sq.connect(":memory:")
        mem.row_factory = _sq.Row
        mem.execute("CREATE TABLE p0_root_artifact_reads(root_key TEXT, artifact_ref TEXT)")
        mem.execute("CREATE TABLE artifacts(artifact_ref TEXT, run_id TEXT, kind TEXT, media_type TEXT, rel_path TEXT, bytes INT, provenance_json TEXT)")
        mem.execute("INSERT INTO artifacts VALUES('gxa_real','r1','job_output','application/json','a.json',10,'{}')")
        mem.execute("INSERT INTO p0_root_artifact_reads VALUES('rk1','gxa_real')")
        mem.execute("INSERT INTO p0_root_artifact_reads VALUES('rk1','gxa_orphan_missing')")
        strict_refs = [r for r, _ in v6_native.authorized_readable_entries(mem, {"root_key": "rk1"}, run_id="r1", require_artifact_row=True)]
        self.assertEqual(strict_refs, ["gxa_real"])
        mem.close()

        # 5) Codex P2 #2: when root tool menu lacks gx_read_artifact, current_context MUST NOT emit readable_handles
        no_read_row = {**lead_row, "tool_names_json": json.dumps(["gx_task_context", "gx_submit_module_report"])}
        no_read_ctx = v6_native.current_context(conn, no_read_row)
        self.assertNotIn("readable_handles", no_read_ctx["authorized_read_locators"])

    def test_03_module_report_read_guide_subagent_strip_and_full_body_redline(self):
        bundle_v623 = {
            "schema": "gx.v623.module_report_bundle.1",
            "module_instance_id": "mod_1",
            "module_id": "ad_hoc",
            "module_version": 1,
            "round": 1,
            "version": 1,
            "goal_version": 1,
            "status": "COMPLETE",
            "author": {"kind": "MODULE", "task_id": "gxt_1"},
            "researcher_statement": {
                "findings": [{"text": "Observed shifted pose on m2.", "source_refs": ["gxa_s1"]}],
                "qualitative_notes": [],
                "gaps": ["Requires experimental binding validation."],
                "next_steps": ["Test alternative H3 loop."],
            },
            "verified_metrics": [
                {
                    "metric_ref": "gxa_s1#iptm",
                    "metric_id": "m_iptm_1",
                    "key": "iptm",
                    "display": "0.85",
                    "value": 0.85,
                    "unit": "score",
                    "source_ref": "gxa_s1",
                }
            ],
            "sources": [{"artifact_ref": "gxa_s1", "kind": "job_output", "receipts": []}],
            "findings": [{"text": "Observed shifted pose on m2.", "source_refs": ["gxa_s1"]}],
            "gaps": ["Requires experimental binding validation."],
            "next_steps": ["Test alternative H3 loop."],
            "artifact_refs": ["gxa_s1"],
        }
        # 1) read_v2=True emits author_reasoning + verified_readings (with compact) + raw_original
        guide_v2 = v62_reports.report_read_guide(bundle_v623, read_v2=True, allow_compact_endpoints=True)
        self.assertEqual(guide_v2["author_reasoning"]["json_pointer"], "/researcher_statement")
        self.assertEqual(guide_v2["author_reasoning"]["status"], "AUTHOR_INTERPRETATION_ONLY")
        self.assertEqual(guide_v2["verified_readings"], {"endpoint_offset": 0, "endpoint_view": "compact"})
        self.assertIn("raw_original", guide_v2)

        # 2) Legacy read_v2=False omits json_pointer author_reasoning
        guide_legacy = v62_reports.report_read_guide(bundle_v623, read_v2=False, allow_compact_endpoints=True)
        self.assertNotIn("author_reasoning", guide_legacy)
        self.assertIn("verified_readings", guide_legacy)

        # 3) Truncated _preview attaches read_guide when room permits and drops cleanly under tight limit
        idx = v62_reports._index_entry(bundle_v623, "gxa_rep_1", read_v2=True)
        self.assertIn("read_guide", idx)
        # Force truncation by choosing limit < _size(full) while > _size(preview with read_guide)
        preview = v62_reports._preview(
            {**bundle_v623, "qualitative_notes": [{"text": "Q" * 1500, "source_refs": ["gxa_s1"]}]},
            idx,
            limit=1200,
        )
        self.assertIsNotNone(preview)
        self.assertTrue(preview.get("truncated"))
        self.assertIn("read_guide", preview)

        # 4) Subagent _child_task_context strips root-only endpoint_view='compact' from BOTH module_reports AND module_report_index
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())
        pkt = v6_native.brief(lead_row)
        pkt["module_reports"] = [{"report_ref": "gxa_rep_1", "status": "COMPLETE", "read_guide": guide_v2}]
        pkt["module_report_index"] = [{"report_ref": "gxa_rep_idx_only", "status": "COMPLETE", "read_guide": guide_v2}]
        patched_lead = {**lead_row, "brief": v6_native.PREFIX + json.dumps(pkt)}
        stub = object.__new__(roots.Roots)
        stub.conn = conn
        stub.run_id = rid
        stub.mode = study.roots.mode
        stub._tools_for = study.roots._tools_for
        stub._record_child_tool_read = lambda *a, **kw: None
        child_ctx = stub._child_task_context("child-tid-1", "turn-1", "call-1", {}, None, patched_lead, "oauth", set())
        self.assertEqual(
            child_ctx["module_reports"][0]["read_guide"]["verified_readings"],
            {"endpoint_offset": 0},
        )
        self.assertNotIn("endpoint_view", child_ctx["module_reports"][0]["read_guide"]["verified_readings"])
        self.assertEqual(
            child_ctx["module_report_index"][0]["read_guide"]["verified_readings"],
            {"endpoint_offset": 0},
        )
        self.assertNotIn("endpoint_view", child_ctx["module_report_index"][0]["read_guide"]["verified_readings"])

        # Codex P2 #1: report_handle_hint derives from actual report_guide (GX-authored / 0-metric report never told endpoint_offset)
        no_metrics_guide = v62_reports.report_read_guide({**bundle_v623, "verified_metrics": []}, read_v2=True)
        self.assertNotIn("verified_readings", no_metrics_guide)
        hint_no_m = v6_native._read_handle_hint(
            {"kind": "module_report_bundle", "media_type": "application/json", "bytes": 45000},
            read_v2=True,
            allow_compact_endpoints=True,
            report_guide=no_metrics_guide,
        )
        self.assertEqual(hint_no_m, "json_pointer:/researcher_statement|bytes")
        hint_gx = v6_native._read_handle_hint(
            {"kind": "module_report_bundle", "media_type": "application/json", "bytes": 45000},
            read_v2=True,
            allow_compact_endpoints=True,
            report_guide=v62_reports.report_read_guide({**bundle_v623, "author": {"kind": "GX"}, "verified_metrics": []}, read_v2=True),
        )
        self.assertEqual(hint_gx, "json_index|json_pointer|bytes")

        # 5) RED-LINE GUARD: reading /researcher_statement via json_pointer NEVER establishes full-body coverage!
        arts = ArtifactService(conn)
        raw_bytes = json.dumps(bundle_v623, separators=(",", ":")).encode("utf-8")
        art = arts.publish_bytes(
            namespace=rid, rel_path="reports/rep.json", run_id=rid, kind="module_report_bundle", data=raw_bytes
        )
        proj = evidence_delivery.build_json_read_view(
            bundle_v623, art.artifact_ref, art.sha256, pointer="/researcher_statement", budget=24000
        )
        self.assertEqual(proj["value"], bundle_v623["researcher_statement"])
        summary_receipt = {
            "delivery_kind": "SUMMARY",
            "parser_version": evidence_delivery.JSON_PROJECTION_SCHEMA,
            "range_spec": {"unit": "json_pointer", "pointer": "/researcher_statement", "fragment_sha256": proj["fragment_sha256"]},
        }
        covered, next_off, total_b = derived_handoff.missing_full_body_offset(conn, art.artifact_ref, [summary_receipt])
        self.assertFalse(covered)
        self.assertEqual(next_off, 0)
        self.assertEqual(total_b, len(raw_bytes))

    def test_04_locked_contract_digest_and_schema_budget(self):
        self.assertEqual(
            contracts.contract_digest()["__combined__"],
            "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142",
        )
        lead_brief = {
            "scope": "run",
            "harness_policy": harness_policy.VERSION,
            "evidence_policy": v621_policy.VERSION,
            "research_evidence_version": "6.2",
            "read_view_version": "2",
            "catalog_policy": "gx.catalog/1",
            "catalog_discovery": True,
        }
        mod_brief = {
            **lead_brief,
            "scope": "module:mod_budget_check",
            "allowed_tools": ["gx_task_context", "gx_read_artifact", "gx_query_catalog", "gx_python_transform"],
            "module": {"module_id": "mod_budget_check", "depth": 1, "module_role": "science_analysis"},
        }
        for label, br in (("lead", lead_brief), ("module", mod_brief)):
            specs = v6_native.tool_specs(roots.WORKER_TOOLS, br)
            for name in ("gx_task_context", "gx_read_artifact"):
                spec = next(s for s in specs if s["name"] == name)
                sz = len(json.dumps(spec["inputSchema"], separators=(",", ":")).encode("utf-8"))
                self.assertLess(sz, 5000, f"{label} {name} inputSchema exceeded 5000 B: {sz}")


if __name__ == "__main__":
    unittest.main()
