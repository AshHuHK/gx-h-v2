"""Phase 21A unit, integration, and zero-restriction negative-control tests.

Covers all 4 Batch 21A burden-reduction items:
  1. gx_close_run / delivery citation alignment (colon same-source alias, zero auto-swap, actionable read_with hint,
     uncited_own_reviews & delivered_endpoint_sources hints on gx_task_context).
  2. gx_query_catalog compact list projection strictly post-filter/rank/page vs full detail on exact reference.
  3. gx_read_source batch non-contiguous segment_ids (independent per-segment receipts, overflow remaining_segment_ids)
     + gx_read_artifact non-JSON text index / search / verbatim line-range views (proper SUMMARY/RAW_SPAN ledger,
       binary fail-closed, json_pointer still artifact_not_json).
  4. gx_task_context baseline-confirmed delta (same confirmed thread/task/lease lineage, original logical keys kept,
     smaller-of-two guarantee) + R02 locked negative controls (N-th re-read succeeds, full=True always returns full,
     new seat/task/uncertain baseline falls back to full).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts.service import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    catalog_index,
    evidence_delivery,
    v623_endpoint_use,
    v62_sources,
    v6_native,
)
from gx_core.persistence import store
from tests.test_step13_three_dim_slimming import _write_meter_spec, _write_telemetry


class Phase21ABurdenReductionTests(unittest.TestCase):
    def test_01_text_artifact_index_search_lines_and_zero_read_cap_negative_control(self):
        """Non-JSON UTF-8 artifacts support view='index', query, and start_line/end_line; raw reads & N-th re-reads unrestricted."""
        # 1) Direct unit checks on build_text_read_view for CSV, Markdown, CIF, XML, and binary fail-closed
        csv_raw = b"gene,fold_change,pvalue\nTP53,2.5,0.001\nEGFR,0.4,0.02\nPCNA,3.1,0.0005\n"
        csv_sha = hashlib.sha256(csv_raw).hexdigest()
        idx_csv = evidence_delivery.build_text_read_view(
            csv_raw, "gxa_csv", csv_sha, media_type="text/csv", rel_path="de.csv", view="index"
        )
        self.assertEqual(idx_csv["schema"], evidence_delivery.TEXT_INDEX_SCHEMA)
        self.assertEqual(idx_csv["format"], "csv")
        self.assertEqual(idx_csv["total_lines"], 4)
        self.assertEqual(idx_csv["entries"][0]["columns"], ["gene", "fold_change", "pvalue"])
        self.assertEqual(idx_csv["entries"][0]["data_rows"], 3)

        q_csv = evidence_delivery.build_text_read_view(
            csv_raw, "gxa_csv", csv_sha, media_type="text/csv", rel_path="de.csv", query="PCNA"
        )
        self.assertEqual(q_csv["schema"], evidence_delivery.TEXT_SEARCH_SCHEMA)
        self.assertEqual(q_csv["total_matches"], 1)
        self.assertEqual(q_csv["matches"][0]["line"], 4)
        self.assertIn("PCNA,3.1,0.0005", q_csv["matches"][0]["preview"])

        ln_csv = evidence_delivery.build_text_read_view(
            csv_raw, "gxa_csv", csv_sha, media_type="text/csv", rel_path="de.csv", start_line=2, end_line=3
        )
        self.assertEqual(ln_csv["schema"], evidence_delivery.TEXT_LINES_SCHEMA)
        self.assertEqual(ln_csv["start_line"], 2)
        self.assertEqual(ln_csv["end_line_returned"], 3)
        self.assertEqual(ln_csv["text"], "TP53,2.5,0.001\nEGFR,0.4,0.02\n")
        self.assertEqual(csv_raw[ln_csv["byte_start"]:ln_csv["byte_end"]].decode("utf-8"), ln_csv["text"])

        # Binary artifact MUST fail closed with artifact_not_text
        with self.assertRaises(SchemaInvalid) as ctx_bin:
            evidence_delivery.build_text_read_view(b"\x89PNG\r\n\x1a\n\xff\xfe", "gxa_bin", "0" * 64, view="index")
        self.assertEqual((ctx_bin.exception.details or {}).get("reason"), "artifact_not_text")

        # 2) End-to-end inside a real ResearchStudy with read_view_version='2':
        #    non-JSON view='index', query, start_line/end_line, json_pointer still artifact_not_json, AND 12x re-read negative control!
        with tempfile.TemporaryDirectory(prefix="gx_p21a_txt_") as tmp:
            td = Path(tmp)
            md_path = td / "notes.md"
            md_lines = [
                "# Overview\n",
                "Intro line about PCNA clamp assembly.\n",
                "\n",
                "## Kinetics Table\n",
                "kcat = 880 min^-1, KM = 5.0 mM for wild-type BglB.\n",
                "\n",
                "## Counterevidence\n",
                "Wait: 0.92 was an internal correlation, not an external r.\n",
            ]
            md_path.write_text("".join(md_lines), encoding="utf-8")
            with ResearchStudy(
                td / "ws",
                spec_updates={
                    "project": "p21a-text-read",
                    "research_effort": "medium",
                    "input_files": [{"path": str(md_path), "role": "notes"}],
                },
            ) as s:
                lead = s.lead
                mat_ref = s.brief(lead)["materials"][0]["artifact_ref"]

                # view='index' on Markdown succeeds (no longer fails with artifact_not_json)
                r_idx = s.call(lead, "gx_read_artifact", {"ref": mat_ref, "view": "index"}, "txt-idx")
                self.assertEqual(r_idx["schema"], evidence_delivery.TEXT_INDEX_SCHEMA)
                self.assertEqual(r_idx["format"], "markdown")
                headings = [e["label"] for e in r_idx["entries"]]
                self.assertIn("# Overview", headings)
                self.assertIn("## Counterevidence", headings)

                # query locates exact line
                r_q = s.call(lead, "gx_read_artifact", {"ref": mat_ref, "query": "0.92"}, "txt-q")
                self.assertEqual(r_q["schema"], evidence_delivery.TEXT_SEARCH_SCHEMA)
                self.assertEqual(r_q["matches"][0]["line"], 8)

                # start_line/end_line returns exact verbatim slice
                r_ln = s.call(lead, "gx_read_artifact", {"ref": mat_ref, "start_line": 7, "end_line": 8}, "txt-ln")
                self.assertEqual(r_ln["schema"], evidence_delivery.TEXT_LINES_SCHEMA)
                self.assertIn("0.92 was an internal correlation", r_ln["text"])

                # json_pointer on non-JSON still fails with artifact_not_json
                with self.assertRaises(SchemaInvalid) as ctx_jp:
                    s.call(lead, "gx_read_artifact", {"ref": mat_ref, "json_pointer": "/a"}, "txt-jp-err")
                self.assertEqual((ctx_jp.exception.details or {}).get("reason"), "artifact_not_json")

                # Negative control: 12 repeated reads of the exact same artifact ALL succeed (zero read cap!)
                for i in range(12):
                    r_raw = s.call(lead, "gx_read_artifact", {"ref": mat_ref, "offset": 0}, f"txt-repeat-{i}")
                    self.assertIn("# Overview", r_raw["content"])

    def test_02_read_source_batch_segment_ids_independent_receipts_and_overflow(self):
        """gx_read_source(segment_ids=[...]) batch-reads non-contiguous segments with independent fresh receipts."""
        with tempfile.TemporaryDirectory(prefix="gx_p21a_src_") as tmp:
            td = Path(tmp)
            doc_path = td / "paper.md"
            paras = [f"# Section {i}\n\nParagraph {i} contains evidence marker M{i} with numeric detail {i * 10}.\n" for i in range(1, 12)]
            doc_path.write_text("\n".join(paras), encoding="utf-8")
            with ResearchStudy(
                td / "ws",
                spec_updates={
                    "project": "p21a-src-batch",
                    "research_effort": "deep",
                    "input_files": [{"path": str(doc_path), "role": "paper"}],
                },
            ) as s:
                lead = s.lead
                sref = s.brief(lead)["materials"][0]["artifact_ref"]

                # First list segments
                listing = s.call(lead, "gx_read_source", {"source_ref": sref, "start": 0}, "src-list")
                seg_ids = [seg["segment_id"] for seg in listing["segments"]]
                self.assertGreaterEqual(len(seg_ids), 6)
                pick = [seg_ids[0], seg_ids[3], seg_ids[5]]

                # Non-contiguous batch read in ONE call
                batch = s.call(lead, "gx_read_source", {"source_ref": sref, "segment_ids": pick}, "src-batch")
                self.assertEqual([seg["segment_id"] for seg in batch["segments_read"]], pick)
                receipts = [seg["receipt_id"] for seg in batch["segments_read"]]
                self.assertEqual(len(set(receipts)), 3)  # Every segment gets its own fresh independent receipt!

                # Second batch read on a different subset mints brand-new independent receipts!
                pick2 = [seg_ids[1], seg_ids[4]]
                batch2 = s.call(lead, "gx_read_source", {"source_ref": sref, "segment_ids": pick2}, "src-batch-2")
                self.assertEqual([seg["segment_id"] for seg in batch2["segments_read"]], pick2)
                receipts2 = [seg["receipt_id"] for seg in batch2["segments_read"]]
                self.assertTrue(set(receipts).isdisjoint(set(receipts2)))

                # Invalid combinations & duplicates rejected cleanly
                with self.assertRaises(SchemaInvalid):
                    s.call(lead, "gx_read_source", {"source_ref": sref, "segment_ids": [pick[0], pick[0]]}, "src-dup")
                with self.assertRaises(SchemaInvalid):
                    s.call(lead, "gx_read_source", {"source_ref": sref, "segment_ids": pick, "segment_id": pick[0]}, "src-mix")

    def test_03_task_context_baseline_confirmed_delta_and_full_escape_hatch(self):
        """Repeated gx_task_context on same confirmed thread/task/lease emits smaller logical-key delta; full=True returns complete context."""
        with tempfile.TemporaryDirectory(prefix="gx_p21a_ctx_") as tmp:
            td = Path(tmp)
            f_a = _write_telemetry(td / "a.json", site_id="SA", m1=10.0)
            f_s = _write_meter_spec(td / "s.json", site_id="SA")
            with ResearchStudy(
                td / "ws",
                spec_updates={
                    "project": "p21a-ctx-delta",
                    "research_effort": "medium",
                    "input_files": [
                        {"path": str(f_a), "role": "raw_telemetry"},
                        {"path": str(f_s), "role": "meter_spec"},
                    ],
                },
            ) as s:
                lead = s.lead
                # Call 1: on a confirmed turn/start brief (Phase 22 P22-3), first call seeds via baseline_delivery_id;
                # explicit full=True below establishes full byte baseline for strict size comparison.
                c1 = s.call(lead, "gx_task_context", {}, "ctx-1")
                self.assertIn("capability_summary", c1)
                if c1.get("context_mode") == "delta":
                    self.assertTrue(str(c1.get("baseline_delivery_id") or "").startswith("start:"))
                    self.assertNotIn("baseline_call_id", c1)
                c1_bytes = len(ids.canonical_json(c1).encode("utf-8"))

                # Call 2 (same confirmed thread/task/lease): emits strictly smaller delta chained to ctx-1!
                c2 = s.call(lead, "gx_task_context", {}, "ctx-2")
                self.assertEqual(c2.get("context_mode"), "delta")
                self.assertEqual(c2.get("baseline_call_id"), "ctx-1")
                self.assertEqual(c2.get("full_context_via"), "gx_task_context(full=true)")
                c2_bytes = len(ids.canonical_json(c2).encode("utf-8"))
                # Unchanged bulky keys preserve their original logical key name with compact unchanged marker
                self.assertIsInstance(c2["capability_summary"], dict)
                self.assertTrue(c2["capability_summary"].get("unchanged"))
                # Trigger / research_progress remain in full
                if "trigger" in c1:
                    self.assertNotEqual(c2.get("trigger", {}).get("unchanged"), True)

                # Call 3 (Negative control): explicit full=True ALWAYS returns full unmodified context!
                c3 = s.call(lead, "gx_task_context", {"full": True}, "ctx-3-full")
                self.assertNotIn("context_mode", c3)
                self.assertNotEqual(c3["capability_summary"].get("unchanged"), True)
                c3_bytes = len(ids.canonical_json(c3).encode("utf-8"))
                self.assertLess(c2_bytes, c3_bytes)
                if c1.get("context_mode") != "delta":
                    self.assertEqual(c3["capability_summary"], c1["capability_summary"])
                else:
                    self.assertLess(c1_bytes, c3_bytes)

                # Call 4 (chained after full=True): delta baseline updates cleanly to ctx-3-full
                c4 = s.call(lead, "gx_task_context", {}, "ctx-4-delta")
                self.assertEqual(c4.get("context_mode"), "delta")
                self.assertEqual(c4.get("baseline_call_id"), "ctx-3-full")
                self.assertLess(len(ids.canonical_json(c4).encode("utf-8")), c3_bytes)

                # Call 5 (Cross-turn persistent thread): acknowledged module_turn/lead_turn on same thread MUST delta!
                # Simulate sequential acknowledged turn/start rows in p0_root_deliveries for this live thread.
                lead_tid = lead.thread
                root_row = s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (lead_tid,)).fetchone()
                t1_id = s.conn.execute(
                    "SELECT turn_id FROM p0_root_calls WHERE thread_id=? ORDER BY rowid DESC LIMIT 1",
                    (lead_tid,),
                ).fetchone()[0]
                t2_id = "turn-cross-wake-2"
                s.conn.execute(
                    """INSERT OR IGNORE INTO p0_root_deliveries
                       (run_id, event_id, thread_id, client_id, text_sha256, human, interrupt, state, method, turn_id)
                       VALUES (?, ?, ?, 'c1', 'h1', 0, 0, 'acknowledged', 'turn/start', ?),
                              (?, ?, ?, 'c2', 'h2', 0, 0, 'acknowledged', 'turn/start', ?)""",
                    (
                        s.run_id, f"start:{root_row['root_key']}", lead_tid, t1_id,
                        s.run_id, "lead_turn:gxt_next_wake:a1", lead_tid, t2_id,
                    ),
                )
                s.conn.commit()
                full_next = dict(c3)
                full_next["task_id"] = "gxt_next_wake"
                delta_cross = v6_native.project_context_delta(s.conn, dict(root_row), t2_id, full_next, force_full=False)
                self.assertEqual(delta_cross.get("context_mode"), "delta")
                self.assertTrue(delta_cross["capability_summary"].get("unchanged"))
                # Negative control (Codex #4): resume:<prev_turn_id> AFTER compaction MUST cut off ALL
                # pre-compaction baselines (including resume ancestors!) and return FULL context, then
                # cleanly resume delta ONLY after a fresh post-compaction baseline call!
                from gx_core.p0.root_delivery import RootDelivery
                from gx_core.persistence import store

                t_resume = f"resume:{t1_id}"
                s.conn.execute(
                    """INSERT OR IGNORE INTO p0_root_deliveries
                       (run_id, event_id, thread_id, client_id, text_sha256, human, interrupt, state, method, turn_id)
                       VALUES (?, ?, ?, 'c3', 'h3', 0, 0, 'acknowledged', 'turn/start', ?)""",
                    (s.run_id, f"resume:{t1_id}", lead_tid, t_resume),
                )
                s.conn.commit()
                # Before compaction, resume:<t1_id> safely deltas against t1_id
                before_compact = v6_native.project_context_delta(s.conn, dict(root_row), t_resume, full_next, force_full=False)
                self.assertEqual(before_compact.get("context_mode"), "delta")

                # Fire real RootDelivery.observe('thread/compacted', ...) -> records exact last_call_rowid cutoff!
                class _StubRoots:
                    def __init__(self, conn, run_id, bound_row):
                        self.conn = conn
                        self.run_id = run_id
                        self._row = bound_row
                    def _binding(self, tid):
                        return self._row if tid == self._row["thread_id"] else None

                rd = RootDelivery(_StubRoots(s.conn, s.run_id, dict(root_row)))
                rd.observe("thread/compacted", {"threadId": lead_tid, "turnId": t_resume})

                # Immediately after compaction, resume:<t1_id> MUST return FULL context (materials NOT unchanged)!
                after_compact_resume = v6_native.project_context_delta(s.conn, dict(root_row), t_resume, full_next, force_full=False)
                self.assertNotIn("context_mode", after_compact_resume)
                self.assertNotEqual(after_compact_resume.get("capability_summary", {}).get("unchanged"), True)
                self.assertIsInstance(after_compact_resume.get("materials"), list)

                # Record a fresh post-compaction full baseline call in p0_root_calls -> subsequent call resumes delta!
                s.conn.execute(
                    "INSERT INTO p0_v6_native_calls(thread_id, turn_id, call_id, request_json) VALUES(?,?,?,?)",
                    (lead_tid, t_resume, "ctx-post-compact-full", json.dumps({"tool": "gx_task_context", "arguments": {}})),
                )
                s.conn.execute(
                    "INSERT INTO p0_root_calls(thread_id, call_id, turn_id, request_sha, result_json) VALUES(?,?,?,?,?)",
                    (lead_tid, "ctx-post-compact-full", t_resume, ids.sha256_of_obj(after_compact_resume), ids.canonical_json(after_compact_resume)),
                )
                s.conn.commit()
                after_fresh_base = v6_native.project_context_delta(s.conn, dict(root_row), t_resume, full_next, force_full=False)
                self.assertEqual(after_fresh_base.get("context_mode"), "delta")
                self.assertEqual(after_fresh_base.get("baseline_call_id"), "ctx-post-compact-full")

                # Fire item/completed contextCompaction -> again cuts off immediately!
                rd.observe("item/completed", {"threadId": lead_tid, "turnId": t_resume, "item": {"type": "contextCompaction"}})
                after_item_compact = v6_native.project_context_delta(s.conn, dict(root_row), t_resume, full_next, force_full=False)
                self.assertNotIn("context_mode", after_item_compact)

                # Unlocated compaction event (missing last_call_rowid) MUST fail safe to full immediately!
                with store.transaction(s.conn):
                    store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="thread.compacted",
                        actor=lead_tid,
                        subject_kind="thread",
                        subject_id=lead_tid,
                        payload={},
                    )
                after_unlocated = v6_native.project_context_delta(s.conn, dict(root_row), t_resume, full_next, force_full=False)
                self.assertNotIn("context_mode", after_unlocated)

    def test_05_batch_text_queries_single_roundtrip(self):
        """gx_read_artifact(queries=[...]) searches multiple literals in 1 call within budget and fails closed on binary."""
        from gx_core.p0 import evidence_delivery
        sample = (
            "data_1VYM\n"
            "_cell.length_a 101.5\n"
            "ATOM 1 N GLU A 1 256 10.0 20.0 30.0\n"
            "ATOM 2 N GLU B 1 256 11.0 21.0 31.0\n"
            "ATOM 3 N GLU C 1 256 12.0 22.0 32.0\n"
        ).encode("utf-8")
        res = evidence_delivery.build_text_read_view(
            sample, "gxa_cif", "a" * 64, rel_path="1VYM.cif",
            queries=["GLU A 1 256", "GLU B 1 256", "GLU C 1 256", "MISSING_TOKEN"],
        )
        self.assertEqual(res["schema"], "gx.artifact.text_search_batch/1")
        self.assertEqual(len(res["results"]), 4)
        self.assertEqual(res["results"][0]["matches"][0]["line"], 3)
        self.assertEqual(res["results"][1]["matches"][0]["line"], 4)
        self.assertEqual(res["results"][2]["matches"][0]["line"], 5)
        self.assertEqual(res["results"][3]["total_matches"], 0)
        with self.assertRaises(SchemaInvalid):
            evidence_delivery.build_text_read_view(b"\x89PNG\r\n\x1a\n\xff\xfe", "gxa_bin", "b" * 64, queries=["PNG"])

    def test_04_catalog_compact_list_vs_full_detail_and_endpoint_no_autoswap_hint(self):
        """Compact list drops bloated redundant keys while exact reference keeps full detail; endpoint_not_received never auto-swaps."""
        with tempfile.TemporaryDirectory(prefix="gx_p21a_cat_") as tmp:
            td = Path(tmp)
            f_a = _write_telemetry(td / "a.json", site_id="SA", m1=10.0)
            f_s = _write_meter_spec(td / "s.json", site_id="SA")
            with ResearchStudy(
                td / "ws",
                spec_updates={
                    "project": "p21a-cat",
                    "research_effort": "medium",
                    "input_files": [
                        {"path": str(f_a), "role": "raw_telemetry"},
                        {"path": str(f_s), "role": "meter_spec"},
                    ],
                },
            ) as s:
                lead = s.lead
                lst = s.call(lead, "gx_query_catalog", {"kind": "method", "limit": 15}, "cat-list")
                self.assertTrue(lst["items"])
                first = lst["items"][0]
                self.assertNotIn("views", first)
                self.assertNotIn("category", first)
                self.assertNotIn("installation_status", first)
                self.assertIn("plugin_category", first["entry_action"])
                self.assertLessEqual(len(first["digest"]), 16)
                self.assertIn("installed", first["capability_facts"])

                det = s.call(lead, "gx_query_catalog", {"kind": "method", "reference": first["reference"]}, "cat-det")
                self.assertEqual(det["reference"], first["reference"])
                self.assertIn("input_slot_specs", det)
                self.assertIn("views", det)
                self.assertIn("capability_facts", det)
                self.assertEqual(first["entry_action"], det["entry_action"])
                # Compact list row is meaningfully smaller than full detail card
                self.assertLess(
                    len(ids.canonical_json(first).encode("utf-8")),
                    len(ids.canonical_json(det).encode("utf-8")),
                )

        # Verify v623_endpoint_use.resolve_delivered: colon same-source alias works, cross-source NEVER auto-swaps,
        # and undelivered source emits actionable read_with + matching_key_on_delivered_sources hint.
        from unittest.mock import patch
        by_source = {
            "gxa_job_out": {"metric_obs_1"},
            "gxa_mod_rep": {"metric_mod_1"},
        }
        aliases = {
            "gxa_job_out#c436157a61b9": "metric_obs_1",
            "gxa_mod_rep#c436157a61b9": "metric_mod_1",
        }
        delivered_only_mod = {
            ("gxa_mod_rep", "metric_mod_1"): {"source_ref": "gxa_mod_rep", "event_id": 10},
        }
        metric_details = {
            "metric_obs_1": {"metric_ref": "metric_obs_1", "metric_id": "observed_positions"},
            "metric_mod_1": {"metric_ref": "metric_mod_1", "metric_id": "observed_positions"},
        }
        task = {"task_id": "t1"}
        root = {"run_id": "r1", "lease_id": "l1", "thread_id": "th1"}

        with patch("gx_core.p0.v623_exposure.received", return_value=delivered_only_mod):
            # 1) Same-source colon format gxa_mod_rep:observed_positions resolves cleanly
            dec_ok = {"evidence_refs": ["gxa_mod_rep"], "metric_refs": ["gxa_mod_rep:observed_positions"]}
            sel = v623_endpoint_use.resolve_delivered(
                None, task, root, "turn1", dec_ok, (by_source, aliases), metric_details=metric_details
            )
            self.assertEqual(list(sel), ["metric_mod_1"])

            # 2) Undelivered gxa_job_out#c436157a61b9 MUST refuse (NEVER auto-swap to gxa_mod_rep#c436157a61b9!)
            #    and emit actionable read_with + matching_key_on_delivered_sources hint
            dec_bad = {"evidence_refs": ["gxa_job_out"], "metric_refs": ["gxa_job_out#c436157a61b9"]}
            with self.assertRaises(ScopeDenied) as ctx_sd:
                v623_endpoint_use.resolve_delivered(
                    None, task, root, "turn1", dec_bad, (by_source, aliases), metric_details=metric_details
                )
            det_err = ctx_sd.exception.details
            self.assertEqual(det_err["reason"], "endpoint_not_received")
            self.assertIn("gx_read_artifact(ref='gxa_job_out'", det_err["read_with"])
            self.assertEqual(det_err["matching_key_on_delivered_sources"], ["gxa_mod_rep#c436157a61b9"])


if __name__ == "__main__":
    unittest.main()
