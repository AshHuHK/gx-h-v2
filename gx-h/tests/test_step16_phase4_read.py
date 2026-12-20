"""Step 16 Phase 4B + 4C-Mid acceptance: read ergonomics, 7-consumer delivery truth table, telemetry, and guardrails."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gx_core import contracts
from gx_core.artifacts.service import ArtifactService
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import (
    evidence_delivery,
    harness_policy,
    pools,
    recipe_holdout,
    response_attribution,
    v621_policy,
    v623_endpoint_use,
    v623_exposure,
    v62_catalog,
    v62_lead,
    v62_native,
    v62_reports,
    v62_sources,
    v6_claims,
    v6_goal,
    v6_native,
)
from gx_core.p0.roots import Roots
from gx_core.persistence import store

HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
STEP16_BASE = "b1860fdf2a57b21f0beaa543d174ed7aae2d3f31"
STEP16_END = "391abc303bba8e6e055463fe0fe87fce3aa29788"
FROZEN_PATHS = (
    "gx-h/contracts/",
    "gx-h/contracts/db_schema.sql",
    "gx-h/gx_libs/gx_plugin_build/draft_promoter.py",
    "gx-h/gx_core/p0/capability_summary.py",
    "gx-h/gx_core/p0/v62_lead.py",
    "gx-h/gx_core/p0/v6_recipes.py",
)


def _seed_row(conn, table, overrides):
    cols = [(r[1], r[2], r[3], r[4]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    vals = {}
    for name, typ, notnull, dflt in cols:
        if name in overrides:
            vals[name] = overrides[name]
        elif notnull and dflt is None:
            vals[name] = "2026-12-19T00:00:00Z" if "at" in name else (0 if "INT" in typ.upper() else "step16")
    conn.execute(f"INSERT INTO {table}({','.join(vals)}) VALUES({','.join('?' for _ in vals)})", list(vals.values()))


def _seed_run(conn, run_id="r1", *, inputs=None):
    _seed_row(conn, "runs", {
        "run_id": run_id, "status": "RUNNING",
        "inputs_json": json.dumps(inputs or {"inputs": {"harness_policy": harness_policy.VERSION, "read_view_version": "2"}, "files": []}),
    })


def _register_file(conn, run_id, res, rel_path, *, origin="INGEST"):
    raw = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])
    raw.setdefault("files", []).append({"artifact_ref": res.artifact_ref, "sha256": res.sha256, "path": rel_path, "origin": origin})
    conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(raw), run_id))


def _seed_task_and_root(conn, run_id="r1", task_id="t1", thread_id="th1", *, scope="run", goal_version=1, lease_id="l1", snapshot=None):
    _seed_row(conn, "v6_goals", {"run_id": run_id, "goal_version": goal_version, "status": "OPEN"})
    _seed_row(conn, "paths", {"path_id": "path1", "run_id": run_id})
    _seed_row(conn, "tasks", {"task_id": task_id, "run_id": run_id, "path_id": "path1", "kind": "decide_revision", "status": "RUNNING", "lease_id": lease_id, "attempt": 1})
    _seed_row(conn, "leases", {"lease_id": lease_id, "task_id": task_id, "run_id": run_id, "principal": thread_id, "attempt": 1, "status": "ACTIVE", "expires_at": "2099-01-01T00:00:00Z"})
    _seed_row(conn, "research_contexts", {
        "context_ref": "ctx1", "run_id": run_id, "event_cursor": 1, "previous_context_ref": None,
        "snapshot_json": json.dumps(snapshot or {"scope": scope, "read_view_version": "2", "source_tools": list(v62_sources.TOOL_NAMES)}),
    })
    _seed_row(conn, "v6_decision_tasks", {
        "task_id": task_id, "run_id": run_id, "scope": scope, "goal_version": goal_version,
        "context_ref": "ctx1", "visible_refs_json": "[]", "event_cursor": 1,
    })
    _seed_row(conn, "p0_roots", {
        "root_key": f"rk_{thread_id}", "run_id": run_id, "task_id": task_id, "lease_id": lease_id, "attempt": 1,
        "thread_id": thread_id, "provider": "codex", "pool_id": "oauth", "brief": "brief", "wait_job_id": None,
        "tool_names_json": json.dumps(["gx_read_artifact", "gx_read_source"]),
    })


class TestStep16Phase4Read(unittest.TestCase):
    def test_01_source_window_packing_slimming_overflow_receipts_and_quotations(self):
        """Contiguous max_segments window omits 2.3KB segment_bytes bloat, packs <= 8 KiB, confirms N receipts atomically, and quotes 1st/mid/last."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "s.db")
            try:
                _seed_run(conn)
                _seed_task_and_root(conn)
                svc = ArtifactService(conn)
                md = "\n\n".join([f"# Section {i}\nParagraph {i} meter offset evidence " + ("alpha " * 30) for i in range(1, 25)]).encode("utf-8")
                res = svc.publish_bytes(namespace="r1", rel_path="REPORT.md", kind="run_input", data=md, media_type="text/markdown", run_id="r1", actor="test", origin="INGEST")
                _register_file(conn, "r1", res, "REPORT.md", origin="INGEST")
                src = v62_sources._source(conn, "r1", res.artifact_ref, cursor=100, verify=True, allow_retracted=True)
                identity = {"run_id": "r1", "task_id": "t1", "lease_id": "l1", "thread_id": "th1", "turn_id": "tu1", "call_id": "c1", "scope": "run"}

                # Single segment keeps legacy shape (still carries parsing)
                single = v62_sources._read(conn, src, {"source_ref": res.artifact_ref, "segment_id": "p1"}, identity)
                self.assertIn("receipt_id", single)
                self.assertIn("parsing", single)

                # Window read strips parsing.segment_bytes, stays <= 8 KiB, includes original_bytes for Markdown
                win = v62_sources._read(conn, src, {"source_ref": res.artifact_ref, "segment_id": "p1", "max_segments": 12}, identity)
                self.assertNotIn("segment_bytes", json.dumps(win))
                self.assertLessEqual(len(ids.canonical_json(win).encode("utf-8")), v62_sources.WINDOW_BYTES)
                segs = win["segments_read"]
                self.assertGreaterEqual(len(segs), 3)
                self.assertTrue(win["next_segment_id"])
                self.assertIn("original_bytes", segs[0])

                # Confirm read via v623_exposure writes N rows to source_reads and N RAW_SPAN events; mismatch/duplicate adds 0
                req = {"threadId": "th1", "turnId": "tu1", "callId": "c1", "tool": "gx_read_source",
                       "arguments": {"source_ref": res.artifact_ref, "segment_id": "p1", "max_segments": 12}}
                root = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone())
                evidence_delivery.read_produced(conn, root, req, win, "oauth")
                # Tampered digest -> 0 receipts
                bad_item = {"type": "dynamicToolCall", "tool": "gx_read_source", "status": "completed", "success": True,
                            "id": "c1", "arguments": req["arguments"], "contentItems": [{"type": "inputText", "text": json.dumps({**win, "next_segment_id": "tampered"})}]}
                v623_exposure.read_completed(conn, root, "tu1", bad_item, pool_id="oauth")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_reads").fetchone()[0], 0)
                # Exact match -> N receipts; duplicate completion -> still N receipts
                good_item = {**bad_item, "contentItems": [{"type": "inputText", "text": ids.canonical_json(win)}]}
                v623_exposure.read_completed(conn, root, "tu1", good_item, pool_id="oauth")
                v623_exposure.read_completed(conn, root, "tu1", good_item, pool_id="oauth")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_reads").fetchone()[0], len(segs))
                raw_spans = conn.execute("SELECT COUNT(*) FROM events WHERE kind=? AND json_extract(payload_json,'$.delivery_kind')='RAW_SPAN'", (evidence_delivery.EVENT,)).fetchone()[0]
                self.assertEqual(raw_spans, len(segs))

                # 1st, middle, AND last segment are all quotable via report_quotation
                op_rec = {"tool": "gx_read_source", "source_refs": [res.artifact_ref], "task_id": "t1", "lease_id": "l1",
                          "thread_id": "th1", "run_id": "r1", "scope": "run",
                          "receipt_id": segs[0]["receipt_id"], "segment_id": segs[0]["segment_id"],
                          "segment_receipts": [{"segment_id": s["segment_id"], "receipt_id": s["receipt_id"]} for s in segs]}
                for idx in (0, len(segs) // 2, len(segs) - 1):
                    q = v62_sources.report_quotation(conn, "r1", "run", {"source_refs": [res.artifact_ref], "text": segs[idx]["text"]}, [op_rec])
                    self.assertIsNotNone(q, f"segment idx={idx} should be quotable")
                    self.assertEqual(q["segment_id"], segs[idx]["segment_id"])

                # First segment > 8 KiB returns window_overflow without empty-loop trap
                big_md = ("# Big\n\n" + ("word " * 2500)).encode("utf-8")
                res2 = svc.publish_bytes(namespace="r1", rel_path="BIG.md", kind="run_input", data=big_md, media_type="text/markdown", run_id="r1", actor="test", origin="INGEST")
                _register_file(conn, "r1", res2, "BIG.md", origin="INGEST")
                src2 = v62_sources._source(conn, "r1", res2.artifact_ref, cursor=100, verify=True, allow_retracted=True)
                # Force a single huge segment in source_segments to test overflow fallback
                huge_txt = "Z" * 9000
                conn.execute("UPDATE source_segments SET text=?, text_sha256=?, char_count=? WHERE source_id=? AND segment_id='p1'",
                             (huge_txt, v62_sources._sha(huge_txt), len(huge_txt), src2["source_id"]))
                ov = v62_sources._read(conn, src2, {"source_ref": res2.artifact_ref, "segment_id": "p1", "max_segments": 4}, identity)
                self.assertTrue(ov.get("window_overflow"))
                self.assertEqual(ov["segments_read"], [])
                self.assertEqual(ov["next_segment_id"], "p1")

                # HTML source (non-text/Markdown) must NOT invent original_bytes from rendered text
                hdoc = b"<html><body><h1>Title</h1><p>First paragraph text here.</p><p>Second paragraph text here.</p></body></html>"
                res3 = svc.publish_bytes(namespace="r1", rel_path="page.html", kind="run_input", data=hdoc, media_type="text/html", run_id="r1", actor="test", origin="INGEST")
                _register_file(conn, "r1", res3, "page.html", origin="INGEST")
                src3 = v62_sources._source(conn, "r1", res3.artifact_ref, cursor=100, verify=True, allow_retracted=True)
                hwin = v62_sources._read(conn, src3, {"source_ref": res3.artifact_ref, "segment_id": "p1", "max_segments": 4}, identity)
                self.assertTrue(hwin["segments_read"])
                self.assertNotIn("original_bytes", hwin["segments_read"][0])
            finally:
                conn.close()

    def test_02_json_index_pointer_strict_rfc6901_fallback_and_targeted_lookup(self):
        """Targeted index + json_pointer lookup on 351 KB & 30 KB JSON completes in <= 2 calls with strict RFC 6901."""
        for pad_size in (350000, 29000):
            doc = {
                "a/b": {"nested~k": "slash_tilde_ok"},
                "big_blob": "X" * pad_size,
                "huge_list": [{"i": i, "v": "Y" * 500} for i in range(40)],
                "target": {"answer": 42.5, "unit": "kWh"},
            }
            sha = ids.sha256_of_obj(doc)
            # Call 1: index
            idx = evidence_delivery.build_json_read_view(doc, "gxa_test", sha, view="index", budget=8192)
            self.assertEqual(idx["schema"], evidence_delivery.JSON_INDEX_SCHEMA)
            self.assertEqual(idx["structure_kind"], "content_derived")
            keys = [e["key"] for e in idx["entries"]]
            self.assertIn("target", keys)
            self.assertNotIn("42.5", json.dumps(idx))  # index never leaks values
            # Call 2: json_pointer
            proj = evidence_delivery.build_json_read_view(doc, "gxa_test", sha, pointer="/target", budget=8192)
            self.assertEqual(proj["schema"], evidence_delivery.JSON_PROJECTION_SCHEMA)
            self.assertEqual(proj["value"], {"answer": 42.5, "unit": "kWh"})
            self.assertEqual(proj["fragment_sha256"], ids.sha256_of_obj({"answer": 42.5, "unit": "kWh"}))

            # RFC 6901 ~1 and ~0 escapes work; ~3 and leading-zero 01 are rejected
            esc = evidence_delivery.build_json_read_view(doc, "gxa_test", sha, pointer="/a~1b/nested~0k", budget=8192)
            self.assertEqual(esc["value"], "slash_tilde_ok")
            for bad_ptr in ("a/b", "/a~3b", "/huge_list/01", "/missing"):
                with self.assertRaises(SchemaInvalid):
                    evidence_delivery.build_json_read_view(doc, "gxa_test", sha, pointer=bad_ptr, budget=8192)

            # Oversized container falls back to sub-index; oversized scalar falls back with byte-paging note
            over_c = evidence_delivery.build_json_read_view(doc, "gxa_test", sha, pointer="/huge_list", budget=8192)
            self.assertEqual(over_c["schema"], evidence_delivery.JSON_INDEX_SCHEMA)
            self.assertEqual(over_c["fallback_reason"], "value_exceeds_budget")
            over_s = evidence_delivery.build_json_read_view(doc, "gxa_test", sha, pointer="/big_blob", budget=8192)
            self.assertEqual(over_s["schema"], evidence_delivery.JSON_INDEX_SCHEMA)
            self.assertEqual(over_s["fallback_reason"], "scalar_exceeds_budget")
            self.assertIn("offset=0", over_s["note"])

    def test_03_fixed_351kb_full_read_50pct_reduction_and_8192_8193_12000_correction_parity(self):
        """351,522 B JSON cuts callbacks & overhead by 50.35% (>=40%); 8,192 / 8,193 / 12,000 B originals share identical correction eligibility."""
        prefix, suffix = '{"meter":"', '"}'
        raw = (prefix + "x" * (351522 - len(prefix) - len(suffix)) + suffix).encode("utf-8")
        self.assertEqual(hashlib.sha256(raw).hexdigest(), "22936d967e993d9c56019f89fee1cde6a2c5dc6adfbfae818dadc42bbcb9fbcf")

        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "p.db")
            try:
                _seed_run(conn)
                _seed_task_and_root(conn)
                svc = ArtifactService(conn)
                res = svc.publish_bytes(namespace="r1", rel_path="f.json", kind="research_brief", data=raw, media_type="application/json", run_id="r1", actor="test", origin="BACKEND")
                stats = {}
                for budget in (4096, 8192):
                    off, calls, total_b, rebuilt = 0, 0, 0, bytearray()
                    while True:
                        page = svc.get(res.artifact_ref, offset=off, max_bytes=budget, max_encoded_bytes=budget)
                        calls += 1
                        total_b += len(ids.canonical_json(page).encode("utf-8"))
                        rebuilt.extend(page["content"].encode("utf-8"))
                        if page["metadata"]["next_offset"] is None:
                            break
                        off = page["metadata"]["next_offset"]
                    self.assertEqual(bytes(rebuilt), raw)
                    stats[budget] = (calls, total_b - len(raw))
                call_drop = 1.0 - stats[8192][0] / stats[4096][0]
                over_drop = 1.0 - stats[8192][1] / stats[4096][1]
                self.assertGreaterEqual(call_drop, 0.40)
                self.assertGreaterEqual(over_drop, 0.40)

                # Decoupling 8,192 / 8,193 / 12,000 B correction receipts across read_completed, _pending_analytical_reads, and recovered_reads
                root = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone())
                for idx, target_len in enumerate((8192, 8193, 12000), 1):
                    turn_id, call_id = f"tu_{idx}", f"c_{idx}"
                    base_obj = {"substantive_counterevidence": [{"flag_ref": f"gxa_ce{idx}"}], "pad": ""}
                    pad_needed = target_len - len(ids.canonical_json(base_obj).encode("utf-8"))
                    base_obj["pad"] = "a" * max(0, pad_needed)
                    text = ids.canonical_json(base_obj)
                    self.assertEqual(len(text.encode("utf-8")), target_len)
                    art = svc.publish_bytes(namespace="r1", rel_path=f"brief_{idx}.json", kind="research_brief", data=text.encode("utf-8"), media_type="application/json", run_id="r1", actor="test", origin="BACKEND")
                    req = {"threadId": "th1", "turnId": turn_id, "callId": call_id, "tool": "gx_read_artifact", "arguments": {"ref": art.artifact_ref}}
                    conn.execute("INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES(?,?,?,?)", ("th1", turn_id, call_id, json.dumps(req)))
                    _seed_row(conn, "p0_root_calls", {"thread_id": "th1", "turn_id": turn_id, "call_id": call_id, "request_sha": ids.sha256_of_obj(req), "result_json": text})
                    # 1) _pending_analytical_reads finds all three sizes equally!
                    self.assertIn(turn_id, v623_exposure._pending_analytical_reads(conn, "r1", "th1"))
                    # 2) read_completed calls record_correction_read for all three sizes equally!
                    item = {"type": "dynamicToolCall", "tool": "gx_read_artifact", "status": "completed", "success": True,
                            "id": call_id, "arguments": req["arguments"], "contentItems": [{"type": "inputText", "text": text}]}
                    with mock.patch.object(v62_reports, "record_correction_read") as m_rec:
                        v623_exposure.read_completed(conn, root, turn_id, item, pool_id="oauth")
                        self.assertEqual(m_rec.call_count, 1, f"target_len={target_len} must call record_correction_read")

                # JSON_INDEX and JSON_PROJECTION MUST NEVER enter _pending_analytical_reads or record_correction_read
                idx_body = evidence_delivery.build_json_read_view({"substantive_counterevidence": [{"flag_ref": "x"}]}, res.artifact_ref, res.sha256, view="index")
                idx_txt = ids.canonical_json(idx_body)
                req_idx = {"threadId": "th1", "turnId": "tu_idx", "callId": "c_idx", "tool": "gx_read_artifact", "arguments": {"ref": res.artifact_ref, "view": "index"}}
                conn.execute("INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES(?,?,?,?)", ("th1", "tu_idx", "c_idx", json.dumps(req_idx)))
                _seed_row(conn, "p0_root_calls", {"thread_id": "th1", "turn_id": "tu_idx", "call_id": "c_idx", "request_sha": ids.sha256_of_obj(req_idx), "result_json": idx_txt})
                self.assertNotIn("tu_idx", v623_exposure._pending_analytical_reads(conn, "r1", "th1"))
                with mock.patch.object(v62_reports, "record_correction_read") as m_rec:
                    v623_exposure.read_completed(conn, root, "tu_idx", {"type": "dynamicToolCall", "tool": "gx_read_artifact", "status": "completed", "success": True, "id": "c_idx", "arguments": req_idx["arguments"], "contentItems": [{"type": "inputText", "text": idx_txt}]}, pool_id="oauth")
                    self.assertEqual(m_rec.call_count, 0)
            finally:
                conn.close()

    def test_04_unified_truth_table_dual_observation_holdout_closeout_and_module_evidence(self):
        """Dual-observation holdout control (target->exploratory, sibling->confirmatory), JSON_INDEX closeout exclusion, & module evidence isolation."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "h.db")
            try:
                _seed_run(conn)
                _seed_task_and_root(conn)
                svc = ArtifactService(conn)
                meter = svc.publish_bytes(namespace="r1", rel_path="meter.json", kind="run_input", data=b'{"kwh":4.0}', media_type="application/json", run_id="r1", actor="test", origin="INGEST")
                other = svc.publish_bytes(namespace="r1", rel_path="other.json", kind="run_input", data=b'{"kwh":9.9}', media_type="application/json", run_id="r1", actor="test", origin="INGEST")
                brief_doc = {"observations": [{"artifact_ref": meter.artifact_ref, "observation": True}, {"artifact_ref": other.artifact_ref, "observation": False}]}
                brief = svc.publish_bytes(namespace="r1", rel_path="brief.json", kind="research_brief", data=ids.canonical_json(brief_doc).encode("utf-8"), media_type="application/json", run_id="r1", actor="test", origin="BACKEND")

                def _eval_holdout_for(req, result_obj, *, child_event=False):
                    conn.execute("DELETE FROM p0_v6_native_calls")
                    conn.execute("DELETE FROM p0_root_calls")
                    conn.execute("DELETE FROM events WHERE kind IN ('v6.child.artifact_read','v6.child.source_read')")
                    if child_event:
                        store.append_event(conn, run_id="r1", kind="v6.child.artifact_read", actor="ch1", subject_kind="artifact", subject_id=brief.artifact_ref,
                                           payload={"read_view": result_obj.get("schema"), "json_pointer": result_obj.get("json_pointer"), "pointer": result_obj.get("pointer"), "structure_kind": result_obj.get("structure_kind")}, evidence_level="EXECUTION_OBSERVED")
                    else:
                        conn.execute("INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES('th1','tu1','c1',?)", (json.dumps(req),))
                        _seed_row(conn, "p0_root_calls", {"thread_id": "th1", "turn_id": "tu1", "call_id": "c1", "request_sha": ids.sha256_of_obj(req), "result_json": ids.canonical_json(result_obj)})
                    with mock.patch("gx_core.p0.recipe_stages.evaluation_material", return_value="differs_from_source_evaluation"), \
                         mock.patch("gx_core.p0.recipe_stages.source_evaluation_ref", return_value=other.artifact_ref):
                        return recipe_holdout.assessment(conn, "r1", {}, meter.artifact_ref)["classification"]

                # 1) Reading target observation /observations/0/observation -> exploratory (Lead AND child!)
                p0 = evidence_delivery.build_json_read_view(brief_doc, brief.artifact_ref, brief.sha256, pointer="/observations/0/observation")
                r0 = {"tool": "gx_read_artifact", "arguments": {"ref": brief.artifact_ref, "json_pointer": "/observations/0/observation"}}
                self.assertEqual(_eval_holdout_for(r0, p0, child_event=False), "exploratory")
                self.assertEqual(_eval_holdout_for(r0, p0, child_event=True), "exploratory")
                # 2) Reading ONLY unrelated sibling /observations/1/observation -> confirmatory (Lead AND child!)
                p1 = evidence_delivery.build_json_read_view(brief_doc, brief.artifact_ref, brief.sha256, pointer="/observations/1/observation")
                r1 = {"tool": "gx_read_artifact", "arguments": {"ref": brief.artifact_ref, "json_pointer": "/observations/1/observation"}}
                self.assertEqual(_eval_holdout_for(r1, p1, child_event=False), "confirmatory")
                self.assertEqual(_eval_holdout_for(r1, p1, child_event=True), "confirmatory")
                # 3) Content-derived index -> exploratory; fixed_schema index -> confirmatory
                idx_cd = evidence_delivery.build_json_read_view(brief_doc, brief.artifact_ref, brief.sha256, view="index")
                r_idx = {"tool": "gx_read_artifact", "arguments": {"ref": brief.artifact_ref, "view": "index"}}
                self.assertEqual(_eval_holdout_for(r_idx, idx_cd), "exploratory")
                self.assertEqual(_eval_holdout_for(r_idx, {**idx_cd, "structure_kind": "fixed_schema"}), "confirmatory")
                # 4) Windowed gx_read_source exposes meter!
                r_src = {"tool": "gx_read_source", "arguments": {"source_ref": meter.artifact_ref, "segment_id": "p1", "max_segments": 4}}
                self.assertEqual(_eval_holdout_for(r_src, {"source_ref": meter.artifact_ref, "segments_read": [{"segment_id": "p1", "receipt_id": "rc1"}]}), "exploratory")

                # 5) JSON_INDEX excluded from process_reference_receipts & _covers_original (closeout control)
                root = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone())
                evidence_delivery.confirm_read(
                    conn, "r1", "k_idx",
                    {"thread_id": "th1", "turn_id": "tu2", "call_id": "c2", "task_id": "t1", "pool_id": "oauth", "artifact_ref": other.artifact_ref, "parent_thread_id": "th1", "tool": "gx_read_artifact"},
                    evidence_delivery.build_json_read_view({"kwh": 9.9}, other.artifact_ref, other.sha256, view="index"),
                    {"ref": other.artifact_ref, "view": "index"},
                )
                self.assertFalse(evidence_delivery.original_inspected(conn, "r1", 99999, "th1", other.artifact_ref))
                self.assertNotIn(other.artifact_ref, evidence_delivery.process_reference_receipts(conn, "r1", 1, [other.artifact_ref]))
                # Codex R04 closeout check: when Lead only viewed JSON_INDEX of B, closeout excludes B from inherited_process_refs
                read_set = evidence_delivery.process_reference_receipts(conn, "r1", 1, [meter.artifact_ref, other.artifact_ref])
                self.assertNotIn(other.artifact_ref, read_set)
                inv = ({meter.artifact_ref: {f"{meter.artifact_ref}#0"}, other.artifact_ref: {f"{other.artifact_ref}#0"}}, {})
                with mock.patch.object(v623_exposure, "received", return_value={f"{meter.artifact_ref}#0": {"source_ref": meter.artifact_ref}}):
                    with self.assertRaises(SchemaInvalid) as cm_ep:
                        v623_endpoint_use.verify(
                            conn, {"task_id": "t1"}, root, "tu2",
                            {"evidence_refs": [meter.artifact_ref, other.artifact_ref], "metric_refs": [f"{meter.artifact_ref}#0"]},
                            inv, closing=True, read_process_refs=read_set,
                        )
                self.assertEqual(cm_ep.exception.details.get("reason"), "endpoint_use_unspecified")
                self.assertEqual(cm_ep.exception.details.get("field"), "evidence_refs[1]")
                # Also JSON_PROJECTION must NOT satisfy original_inspected (_covers_original=False)
                evidence_delivery.confirm_read(
                    conn, "r1", "k_ptr",
                    {"thread_id": "th1", "turn_id": "tu3", "call_id": "c3", "task_id": "t1", "pool_id": "oauth", "artifact_ref": meter.artifact_ref, "parent_thread_id": "th1", "tool": "gx_read_artifact"},
                    evidence_delivery.build_json_read_view({"kwh": 4.0}, meter.artifact_ref, meter.sha256, pointer="/kwh"),
                    {"ref": meter.artifact_ref, "json_pointer": "/kwh"},
                )
                self.assertFalse(evidence_delivery.original_inspected(conn, "r1", 99999, "th1", meter.artifact_ref))

                # 6) Module _module_evidence skips JSON_INDEX and scopes JSON_PROJECTION
                store.append_event(conn, run_id="r1", kind="v62.module.tool_completed", actor="m1", subject_kind="module", subject_id="mod1",
                                   payload={"tool": "gx_read_artifact", "operation_key": "op_idx", "source_refs": [other.artifact_ref], "artifact_refs": [other.artifact_ref],
                                            "read_view": evidence_delivery.JSON_INDEX_SCHEMA, "result_sha256": "s1", "source_sha256": other.sha256}, evidence_level="EXECUTION_OBSERVED")
                store.append_event(conn, run_id="r1", kind="v62.module.tool_completed", actor="m1", subject_kind="module", subject_id="mod1",
                                   payload={"tool": "gx_read_artifact", "operation_key": "op_ptr", "source_refs": [meter.artifact_ref], "artifact_refs": [meter.artifact_ref],
                                            "read_view": evidence_delivery.JSON_PROJECTION_SCHEMA, "json_pointer": "/kwh", "fragment_sha256": "frag1",
                                            "result_sha256": "s2", "source_sha256": meter.sha256}, evidence_level="EXECUTION_OBSERVED")
                proofs, _ = v62_reports._module_evidence(conn, {"run_id": "r1", "module_instance_id": "mod1", "branch_id": "b1"})
                self.assertNotIn(other.artifact_ref, proofs)
                self.assertIn(meter.artifact_ref, proofs)
                self.assertEqual(proofs[meter.artifact_ref][0]["scoped_pointer"], "/kwh")
                self.assertEqual(proofs[meter.artifact_ref][0]["fragment_sha256"], "frag1")
            finally:
                conn.close()

    def test_05_old_new_old_h3_menu_invariance_and_no_cached_spec_mutation(self):
        """Legacy h3 (no read_view_version) preserves exact menu digest across old->new->old; cached contracts never mutate."""
        base_read = [contracts.root_tool_spec("gx_read_artifact"), contracts.root_tool_spec("gx_task_context")]
        base_src = contracts.native_goal_tool_spec("gx_read_source")
        base_art_before = json.dumps(base_read, sort_keys=True)
        base_src_before = json.dumps(base_src, sort_keys=True)

        old_brief = {"scope": "run", "harness_policy": harness_policy.VERSION, "evidence_policy": "gx.evidence/6.2.3",
                     "source_tools": list(v62_sources.TOOL_NAMES), "research_effort": "deep"}
        new_brief = {**old_brief, "read_view_version": "2"}

        def _menu(brief):
            t_art = v6_native.tool_specs(base_read, brief)
            t_src = v62_native.lead_tools(brief)
            return t_art + t_src

        m_old1 = _menu(old_brief)
        m_new = _menu(new_brief)
        m_old2 = _menu(old_brief)

        self.assertEqual(ids.sha256_of_obj(m_old1), ids.sha256_of_obj(m_old2))
        self.assertNotEqual(ids.sha256_of_obj(m_old1), ids.sha256_of_obj(m_new))
        # Verify new has view/json_pointer & max_segments, old does NOT
        old_art_props = next(t for t in m_old1 if t["name"] == "gx_read_artifact")["inputSchema"]["properties"]
        new_art_props = next(t for t in m_new if t["name"] == "gx_read_artifact")["inputSchema"]["properties"]
        old_src_props = next(t for t in m_old1 if t["name"] == "gx_read_source")["inputSchema"]["properties"]
        new_src_props = next(t for t in m_new if t["name"] == "gx_read_source")["inputSchema"]["properties"]
        self.assertNotIn("view", old_art_props)
        self.assertNotIn("json_pointer", old_art_props)
        self.assertNotIn("max_segments", old_src_props)
        self.assertIn("view", new_art_props)
        self.assertIn("json_pointer", new_art_props)
        self.assertIn("max_segments", new_src_props)
        # Cached contracts unchanged
        self.assertEqual(json.dumps(base_read, sort_keys=True), base_art_before)
        self.assertEqual(json.dumps(contracts.native_goal_tool_spec("gx_read_source"), sort_keys=True), base_src_before)

    def test_06_telemetry_read_class_catalog_schema_invalid_and_historical_replay(self):
        """gx_read_source enters READ (fixing 14 UNCLASSIFIED), callback_report keeps 6/32/15 + gx_accepted_with_model_failed, v62_catalog raises SchemaInvalid on unknown keys."""
        self.assertEqual(response_attribution.RULE_VERSION, "gx-response-class/2")
        self.assertIn("gx_read_source", response_attribution.READ)
        self.assertEqual(response_attribution._rejected_shape({"view": "all", "json_pointer": "/a", "max_segments": 8})["unknown_keys"], 0)

        # v62_catalog unknown key -> SchemaInvalid (not ScopeDenied!) with field & allowed_keys
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "cat.db")
            try:
                _seed_run(conn)
                with self.assertRaises(SchemaInvalid) as cm:
                    v62_catalog.query(conn, "r1", {"run_id": "r1", "scope": "run"}, {"kind": "method", "bogus_key": 1})
                self.assertEqual(cm.exception.details.get("field"), "bogus_key")
                self.assertIn("bogus_key", cm.exception.details.get("unknown_keys", ()))
                self.assertIn("kind", cm.exception.details.get("allowed_keys", ()))
            finally:
                conn.close()

        # Verify against real Step 15 live DBs if available (read-only!)
        live_base = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step15_live_runs")
        expected = [
            ("3b1_meter/study1b_h3_state/gx.db", 6, 3),
            ("3b2_bio/shared_state/gx.db", 32, 19),
            ("3b2_bio/study2_2re9_state/gx.db", 15, 10),
        ]
        for rel, exp_attempts, exp_paired in expected:
            dbp = live_base / rel
            if not dbp.is_file():
                continue
            c = sqlite3.connect(f"file:{dbp}?mode=ro&immutable=1", uri=True)
            c.row_factory = sqlite3.Row
            try:
                rid = c.execute("SELECT run_id FROM runs LIMIT 1").fetchone()[0]
                cb = response_attribution.callback_report(c, rid)
                dr = [r for r in cb if r["tool"] == "gx_decide_revision"]
                self.assertEqual(sum(r["attempts"] for r in dr), exp_attempts, rel)
                self.assertEqual(sum(r.get("gx_accepted_with_model_failed", 0) for r in dr), exp_paired, rel)
                if "study1b_h3" in rel:
                    rep = response_attribution.report(c, rid)
                    self.assertEqual(rep["by_class"]["READ"]["responses"], 20)  # 6 + 14 previously UNCLASSIFIED!
                    self.assertEqual(rep["by_class"]["UNCLASSIFIED"]["responses"], 9)  # 23 - 14
            finally:
                c.close()

    def test_07_4b_frozen_paths_and_report_md_window_benchmark(self):
        """Phase 4 frozen paths have 0 bytes diff (b1860fdf..391abc30, all verified to exist) and 122-seg REPORT.md replay cuts Lead calls 44 -> <=15 & bytes >50%."""
        for fpath in FROZEN_PATHS:
            self.assertTrue((REPO_ROOT / fpath).exists(), f"Frozen path missing in working tree: {fpath}")
            for rev in (STEP16_BASE, STEP16_END):
                listed = subprocess.check_output(
                    ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", rev, "--", fpath], text=True
                ).strip()
                self.assertTrue(listed, f"Frozen path missing at {rev}: {fpath}")
        res = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "diff", "--exit-code", f"{STEP16_BASE}..{STEP16_END}", "--", *FROZEN_PATHS],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, f"Phase 4 frozen path modified:\n{res.stdout}")

        # Fixed-intent REPORT.md replay against real study1b_h3 source_segments if present
        dbp = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step15_live_runs/3b1_meter/study1b_h3_state/gx.db")
        if dbp.is_file():
            src_c = sqlite3.connect(f"file:{dbp}?mode=ro&immutable=1", uri=True)
            src_c.row_factory = sqlite3.Row
            try:
                seg_rows = src_c.execute("SELECT segment_id, text FROM source_segments WHERE source_id='gxs_bfeb3bb59231c2b32e778f386322fb21' ORDER BY ordinal").fetchall()
                lead_reads = [r[0] for r in src_c.execute("SELECT segment_id FROM source_reads WHERE principal IN ('01a28d17-45a4-7f01-ab2e-c133345cebe9','01a28d17-d34a-7b71-aa0b-37c85d18d527') ORDER BY rowid")]
            finally:
                src_c.close()
            if seg_rows and lead_reads:
                with tempfile.TemporaryDirectory() as td:
                    conn = store.open_store(Path(td) / "replay.db")
                    try:
                        _seed_run(conn)
                        _seed_task_and_root(conn)
                        svc = ArtifactService(conn)
                        full_md = "\n\n".join(r["text"] for r in seg_rows).encode("utf-8")
                        art = svc.publish_bytes(namespace="r1", rel_path="REPORT.md", kind="run_input", data=full_md, media_type="text/markdown", run_id="r1", actor="test", origin="INGEST")
                        _register_file(conn, "r1", art, "REPORT.md", origin="INGEST")
                        src = v62_sources._source(conn, "r1", art.artifact_ref, cursor=100, verify=True, allow_retracted=True)
                        ident = {"run_id": "r1", "task_id": "t1", "lease_id": "l1", "thread_id": "th1", "turn_id": "tu1", "call_id": "c1", "scope": "run"}
                        seen, calls, total_bytes = set(), 0, 0
                        for sid in lead_reads:
                            if sid in seen:
                                continue
                            win = v62_sources._read(conn, src, {"source_ref": art.artifact_ref, "segment_id": sid, "max_segments": 12}, ident)
                            calls += 1
                            total_bytes += len(ids.canonical_json(win).encode("utf-8"))
                            for s in win["segments_read"]:
                                seen.add(s["segment_id"])
                        self.assertLessEqual(calls, 15, f"Lead window calls {calls} should be <= 15 (baseline 44)")
                        self.assertLessEqual(total_bytes, 80000, f"Lead bytes {total_bytes} should drop >50% from 160,086 B")
                    finally:
                        conn.close()

    def test_08_body_method_checked_window_parent_child_release_and_module_delegation(self):
        """R01 P1 #1: official gx_stage_claim & evidence_grade match v62_sources._receipt across 1st/mid/last, parent<->child, re-lease, and MODULE delegation."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "p1_1.db")
            try:
                _seed_run(conn, inputs={
                    "inputs": {"harness_policy": harness_policy.VERSION, "evidence_policy": v621_policy.VERSION, "read_view_version": "2"},
                    "files": [],
                })
                _seed_task_and_root(conn, lease_id="l1", snapshot={
                    "scope": "run", "harness_policy": harness_policy.VERSION, "evidence_policy": v621_policy.VERSION,
                    "read_view_version": "2", "source_tools": list(v62_sources.TOOL_NAMES), "observations": [],
                })
                _seed_row(conn, "p0_intent_main", {"run_id": "r1"})
                _seed_row(conn, "p0_human_inputs", {"message_id": "m1", "run_id": "r1"})
                _seed_row(conn, "p0_intent_changes", {"change_id": "chg1", "run_id": "r1", "source_message_id": "m1", "status": "committed"})
                _seed_row(conn, "p0_intent_versions", {"run_id": "r1", "item_id": "objective", "version": 1, "status": "active", "change_id": "chg1", "source_message_id": "m1"})
                svc = ArtifactService(conn)
                jats = (
                    b"<article><body><sec id='methods'><title>Methods</title>"
                    b"<p>First method paragraph measuring feeder kWh hourly.</p>"
                    b"<p>Middle method paragraph calibrating meter offset zero.</p>"
                    b"<p>Last method paragraph validating residual balance.</p>"
                    b"</sec></body></article>"
                )
                art = svc.publish_bytes(
                    namespace="r1", rel_path="methods.xml", kind="run_input", data=jats,
                    media_type="application/xml", run_id="r1", actor="test", origin="INGEST",
                    evidence_origin={"kind": "PRIMARY_ACQUIRED", "history_complete": True, "source_refs": []},
                )
                _register_file(conn, "r1", art, "methods.xml", origin="INGEST")
                conn.execute("UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id='t1'", (json.dumps([art.artifact_ref]),))
                _seed_row(conn, "p0_root_deliveries", {
                    "run_id": "r1", "event_id": "ev_tu1", "thread_id": "th1", "client_id": "t1",
                    "text_sha256": "s1", "human": 0, "interrupt": 0, "state": "acknowledged", "method": "turn/start", "turn_id": "tu1",
                })
                src = v62_sources._source(conn, "r1", art.artifact_ref, cursor=999, verify=True, allow_retracted=True)
                self.assertEqual((src["text_coverage"], v62_sources.EvidenceQuery.current(conn, "r1", "run").source(art.artifact_ref).status), ("FULL_TEXT", "ELIGIBLE"))
                root = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone())
                p_segs = [r["segment_id"] for r in conn.execute("SELECT segment_id FROM source_segments WHERE source_id=? AND kind='body' AND label LIKE '%/p%' ORDER BY ordinal", (src["source_id"],))]
                self.assertEqual(len(p_segs), 3)

                def _deliver_window(reader_thread, lease_id, call_id):
                    ident = {"run_id": "r1", "task_id": "t1", "lease_id": lease_id, "thread_id": reader_thread, "turn_id": "tu1", "call_id": call_id, "scope": "run"}
                    win = v62_sources._read(conn, src, {"source_ref": art.artifact_ref, "segment_id": p_segs[0], "max_segments": 3}, ident)
                    req = {"threadId": reader_thread, "turnId": "tu1", "callId": call_id, "tool": "gx_read_source",
                           "arguments": {"source_ref": art.artifact_ref, "segment_id": p_segs[0], "max_segments": 3}}
                    evidence_delivery.read_produced(conn, root, req, win, "oauth")
                    item = {"type": "dynamicToolCall", "tool": "gx_read_source", "status": "completed", "success": True,
                            "id": call_id, "arguments": req["arguments"], "contentItems": [{"type": "inputText", "text": ids.canonical_json(win)}]}
                    v623_exposure.read_completed(conn, root, "tu1", item, thread_id=reader_thread, pool_id="oauth")
                    return win["segments_read"]

                def _claim(receipt_id, extra_refs=()):
                    return {
                        "statement": "Hourly meter calibration is specified in Methods.",
                        "scope": "This study", "criteria": "Method paragraph verified", "limitations": "Single paper",
                        "rationale": "Inspected body method passage.", "level": "insufficient",
                        "evidence_refs": [art.artifact_ref, *extra_refs],
                        "evidence_check": {"grade": "body_method_checked", "source_ref": art.artifact_ref, "receipt_id": receipt_id},
                    }

                # 1) Child ch1/l1 reads p1,p2,p3 window -> ch1/l1 valid; parent th1/l1 and re-leased th1/l2 REJECTED!
                ch_segs = _deliver_window("ch1", "l1", "c_ch1")
                self.assertEqual(len(ch_segs), 3)
                task_row = conn.execute("SELECT * FROM v6_decision_tasks WHERE task_id='t1'").fetchone()
                for idx in (0, 1, 2):
                    seg = ch_segs[idx]
                    ch_ident = {"run_id": "r1", "task_id": "t1", "lease_id": "l1", "thread_id": "ch1", "scope": "run"}
                    par_l1 = {"run_id": "r1", "task_id": "t1", "lease_id": "l1", "thread_id": "th1", "scope": "run"}
                    par_l2 = {"run_id": "r1", "task_id": "t1", "lease_id": "l2", "thread_id": "th1", "scope": "run"}
                    self.assertIsNotNone(v62_sources._receipt(conn, src, seg["segment_id"], seg["receipt_id"], ch_ident, required=False))
                    self.assertEqual(v6_claims.evidence_grade(conn, task_row, _claim(seg["receipt_id"]), binding=ch_ident)["grade"], "body_method_checked")
                    self.assertIsNone(v62_sources._receipt(conn, src, seg["segment_id"], seg["receipt_id"], par_l1, required=False))
                    with self.assertRaises(SchemaInvalid):
                        v6_claims.stage(conn, "r1", "t1", "l1", "ctx1", _claim(seg["receipt_id"]),
                                        allowed_refs=[art.artifact_ref], thread_id="th1", turn_id="tu1", call_id=f"st_par_borrow_{idx}")
                    self.assertIsNone(v62_sources._receipt(conn, src, seg["segment_id"], seg["receipt_id"], par_l2, required=False))
                    with self.assertRaises(SchemaInvalid):
                        v6_claims.evidence_grade(conn, task_row, _claim(seg["receipt_id"]), binding=par_l2)

                # 2) Parent th1/l1 reads p1,p2,p3 window -> official gx_stage_claim ACCEPTS 1st/mid/last; child & re-lease l2 REJECTED!
                par_segs = _deliver_window("th1", "l1", "c_th1")
                for idx in (0, 1, 2):
                    seg = par_segs[idx]
                    staged = v6_claims.stage(conn, "r1", "t1", "l1", "ctx1", _claim(seg["receipt_id"]),
                                             allowed_refs=[art.artifact_ref], thread_id="th1", turn_id="tu1", call_id=f"st_par_own_{idx}")
                    doc = svc.read_json(staged["claim_ref"])
                    self.assertEqual((doc["evidence_grade_receipt"]["grade"], doc["evidence_grade_receipt"]["segment_id"]),
                                     ("body_method_checked", seg["segment_id"]))
                    # Child cannot borrow parent's receipt
                    with self.assertRaises(SchemaInvalid):
                        v6_claims.evidence_grade(conn, task_row, _claim(seg["receipt_id"]),
                                                 binding={"task_id": "t1", "lease_id": "l1", "thread_id": "ch1"})
                # Re-lease parent to l2 -> cannot reuse l1 receipt through official gx_stage_claim!
                _seed_row(conn, "leases", {"lease_id": "l2", "task_id": "t1", "run_id": "r1", "principal": "th1", "attempt": 2, "status": "ACTIVE", "expires_at": "2099-01-01T00:00:00Z"})
                conn.execute("UPDATE tasks SET lease_id='l2', attempt=2 WHERE task_id='t1'")
                conn.execute("UPDATE p0_roots SET lease_id='l2', attempt=2 WHERE thread_id='th1'")
                with self.assertRaises(SchemaInvalid):
                    v6_claims.stage(conn, "r1", "t1", "l2", "ctx1", _claim(par_segs[1]["receipt_id"]),
                                    allowed_refs=[art.artifact_ref], thread_id="th1", turn_id="tu1", call_id="st_release_l2")

                # 3) Explicit authorized MODULE report delegation still works when report_ref is cited (and fails without citing it)
                _seed_row(conn, "tasks", {"task_id": "tm", "run_id": "r1", "path_id": "path1", "kind": "v6_decision", "status": "RUNNING", "lease_id": "lm"})
                _seed_row(conn, "leases", {"lease_id": "lm", "task_id": "tm", "run_id": "r1"})
                _seed_row(conn, "v6_decision_tasks", {"task_id": "tm", "run_id": "r1", "scope": "module:m1", "goal_version": 1, "context_ref": "ctx1", "visible_refs_json": json.dumps([art.artifact_ref]), "event_cursor": 1})
                _seed_row(conn, "p0_roots", {"root_key": "rk_mod", "run_id": "r1", "task_id": "tm", "lease_id": "lm", "thread_id": "th_mod", "cwd": "mod_cwd", "provider": "codex", "pool_id": "oauth", "brief": "b", "tool_names_json": "[]"})
                mod_ident = {"run_id": "r1", "task_id": "tm", "lease_id": "lm", "thread_id": "th_mod", "turn_id": "tu_m", "call_id": "c_m", "scope": "module:m1"}
                mod_read = v62_sources._read(conn, src, {"source_ref": art.artifact_ref, "segment_id": p_segs[1]}, mod_ident)
                mod_root = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th_mod'").fetchone())
                evidence_delivery.read_produced(conn, mod_root, {"threadId": "th_mod", "turnId": "tu_m", "callId": "c_m", "tool": "gx_read_source", "arguments": {"source_ref": art.artifact_ref, "segment_id": p_segs[1]}}, mod_read, "oauth")
                v623_exposure.read_completed(conn, mod_root, "tu_m", {"type": "dynamicToolCall", "tool": "gx_read_source", "status": "completed", "success": True, "id": "c_m", "arguments": {"source_ref": art.artifact_ref, "segment_id": p_segs[1]}, "contentItems": [{"type": "inputText", "text": ids.canonical_json(mod_read)}]}, pool_id="oauth")
                rep_art = svc.publish_bytes(namespace="r1", rel_path="mod_rep.json", kind="module_report_bundle", data=b'{"findings":[]}', media_type="application/json", run_id="r1", actor="th_mod", origin="BACKEND")
                _seed_row(conn, "budgets", {"budget_ref": "b_m1", "scope": "module", "scope_id": "m1"})
                _seed_row(conn, "v62_modules", {"run_id": "r1", "module_instance_id": "m1", "scope": "module:m1", "module_id": "data_inventory", "module_version": "1",
                                                "round": 1, "status": "COMPLETE", "parent_task_id": "t1", "parent_context_ref": "ctx1", "budget_ref": "b_m1", "grant_json": "{}"})
                _seed_row(conn, "v62_module_reports", {"run_id": "r1", "module_instance_id": "m1", "version": 1, "report_ref": rep_art.artifact_ref,
                                                       "receipt_json": json.dumps({"author": {"kind": "MODULE"}, "source_refs": [art.artifact_ref], "report_sha256": rep_art.sha256})})
                conn.execute("UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id='t1'", (json.dumps([art.artifact_ref, rep_art.artifact_ref]),))
                with self.assertRaises(SchemaInvalid):
                    v6_claims.stage(conn, "r1", "t1", "l2", "ctx1", _claim(mod_read["receipt_id"]),
                                    allowed_refs=[art.artifact_ref, rep_art.artifact_ref], thread_id="th1", turn_id="tu1", call_id="st_mod_uncited")
                delegated = v6_claims.stage(conn, "r1", "t1", "l2", "ctx1", _claim(mod_read["receipt_id"], extra_refs=(rep_art.artifact_ref,)),
                                            allowed_refs=[art.artifact_ref, rep_art.artifact_ref], thread_id="th1", turn_id="tu1", call_id="st_mod_cited")
                g_rec = svc.read_json(delegated["claim_ref"])["evidence_grade_receipt"]
                self.assertEqual((g_rec["grade"], g_rec["reader_scope"], g_rec["segment_id"]), ("body_method_checked", "module:m1", p_segs[1]))
            finally:
                conn.close()

    def test_09_holdout_delivery_bound_byte_pages_and_unreadable_original(self):
        """R01 P1 #2: single full byte page, multi-page union, unrelated-only byte fragment, and unreadable original after projection."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "p1_2.db")
            try:
                _seed_run(conn)
                _seed_task_and_root(conn)
                svc = ArtifactService(conn)
                meter = svc.publish_bytes(namespace="r1", rel_path="meter.json", kind="run_input", data=b'{"kwh":4.0}', media_type="application/json", run_id="r1", actor="test", origin="INGEST")
                other = svc.publish_bytes(namespace="r1", rel_path="other.json", kind="run_input", data=b'{"kwh":9.9}', media_type="application/json", run_id="r1", actor="test", origin="INGEST")
                brief_doc = {"header_pad": "H" * 30, "observations": [{"artifact_ref": meter.artifact_ref, "observation": True}, {"artifact_ref": other.artifact_ref, "observation": False}]}
                raw = ids.canonical_json(brief_doc).encode("utf-8")
                brief = svc.publish_bytes(namespace="r1", rel_path="brief.json", kind="research_brief", data=raw, media_type="application/json", run_id="r1", actor="test", origin="BACKEND")
                root = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone())

                def _reset():
                    conn.execute("DELETE FROM p0_v6_native_calls")
                    conn.execute("DELETE FROM p0_root_calls")
                    conn.execute("DELETE FROM events WHERE kind IN ('v6.child.artifact_read','v6.child.source_read','gx.evidence.delivered','gx.evidence.tool_result_produced')")

                def _grade():
                    with mock.patch("gx_core.p0.recipe_stages.evaluation_material", return_value="differs_from_source_evaluation"), \
                         mock.patch("gx_core.p0.recipe_stages.source_evaluation_ref", return_value=other.artifact_ref):
                        return recipe_holdout.assessment(conn, "r1", {}, meter.artifact_ref)["classification"]

                def _record_call(cid, args, body, *, confirm=True):
                    req = {"threadId": "th1", "turnId": "tu1", "callId": cid, "tool": "gx_read_artifact", "arguments": args}
                    txt = ids.canonical_json(body)
                    conn.execute("INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES('th1','tu1',?,?)", (cid, json.dumps(req)))
                    _seed_row(conn, "p0_root_calls", {"thread_id": "th1", "turn_id": "tu1", "call_id": cid, "request_sha": ids.sha256_of_obj(req), "result_json": txt})
                    if confirm:
                        evidence_delivery.read_produced(conn, root, req, body, "oauth")
                        v623_exposure.read_completed(conn, root, "tu1", {"type": "dynamicToolCall", "tool": "gx_read_artifact", "status": "completed", "success": True, "id": cid, "arguments": args, "contentItems": [{"type": "inputText", "text": txt}]}, pool_id="oauth")

                # 1) Single full byte page (offset=0, json.loads(page.content)==brief_doc) -> exploratory (confirmed & unconfirmed)
                full_page = svc.get(brief.artifact_ref, offset=0, max_bytes=8192, max_encoded_bytes=8192)
                self.assertEqual(json.loads(full_page["content"]), brief_doc)
                for confirm in (True, False):
                    _reset()
                    _record_call("c_full", {"ref": brief.artifact_ref, "offset": 0}, full_page, confirm=confirm)
                    self.assertEqual(_grade(), "exploratory", f"single full byte page confirm={confirm}")

                # 2) Multi-page concatenated full read (header-only page 1 + obs0/obs1 page 2) -> exploratory
                obs_idx = raw.index(b'"observations"')
                p1 = svc.get(brief.artifact_ref, offset=0, limit=obs_idx, max_bytes=obs_idx)
                p2 = svc.get(brief.artifact_ref, offset=obs_idx, limit=len(raw) - obs_idx, max_bytes=len(raw))
                _reset()
                _record_call("c_mp1", {"ref": brief.artifact_ref, "offset": 0}, p1, confirm=True)
                self.assertEqual(_grade(), "confirmatory")  # Header-only fragment does not expose meter!
                _record_call("c_mp2", {"ref": brief.artifact_ref, "offset": obs_idx}, p2, confirm=True)
                self.assertEqual(_grade(), "exploratory")

                # 3) Partial byte page covering ONLY unrelated sibling observations[1] -> confirmatory!
                obs1_bytes = ids.canonical_json(brief_doc["observations"][1]).encode("utf-8")
                obs1_off = raw.index(obs1_bytes)
                sib_page = svc.get(brief.artifact_ref, offset=obs1_off, limit=len(obs1_bytes), max_bytes=len(obs1_bytes))
                for confirm in (True, False):
                    _reset()
                    _record_call("c_sib", {"ref": brief.artifact_ref, "offset": obs1_off}, sib_page, confirm=confirm)
                    self.assertEqual(_grade(), "confirmatory", f"unrelated sibling byte fragment confirm={confirm}")

                # 4) Projection /observations/0 delivered, THEN original blob becomes unreadable at assessment() -> exploratory (never confirmatory!)
                proj0 = evidence_delivery.build_json_read_view(brief_doc, brief.artifact_ref, brief.sha256, pointer="/observations/0")
                proj1 = evidence_delivery.build_json_read_view(brief_doc, brief.artifact_ref, brief.sha256, pointer="/observations/1")
                for confirm in (True, False):
                    _reset()
                    _record_call("c_p0", {"ref": brief.artifact_ref, "json_pointer": "/observations/0"}, proj0, confirm=confirm)
                    with mock.patch.object(ArtifactService, "read_json", side_effect=OSError("blob unavailable")), \
                         mock.patch.object(ArtifactService, "read_bytes", side_effect=OSError("blob unavailable")):
                        self.assertEqual(_grade(), "exploratory", f"unreadable original after target projection confirm={confirm}")
                # Confirmed unrelated /observations/1 keeps confirmatory precision even if original later unreadable AND completion replays during outage & after recovery!
                _reset()
                _record_call("c_p1", {"ref": brief.artifact_ref, "json_pointer": "/observations/1"}, proj1, confirm=True)
                p1_args = {"ref": brief.artifact_ref, "json_pointer": "/observations/1"}
                p1_item = {"type": "dynamicToolCall", "tool": "gx_read_artifact", "status": "completed", "success": True,
                           "id": "c_p1", "arguments": p1_args, "contentItems": [{"type": "inputText", "text": ids.canonical_json(proj1)}]}
                p1_via = evidence_delivery.read_identity("oauth", "th1", "tu1", "c_p1")
                def _delivered_count(via):
                    return conn.execute("SELECT COUNT(*) FROM events WHERE run_id='r1' AND kind=? AND json_extract(payload_json,'$.via')=?", (evidence_delivery.EVENT, via)).fetchone()[0]
                self.assertEqual((_delivered_count(p1_via), _grade()), (1, "confirmatory"))
                v623_exposure.read_completed(conn, root, "tu1", p1_item, pool_id="oauth")
                self.assertEqual((_delivered_count(p1_via), _grade()), (1, "confirmatory"))
                with mock.patch.object(ArtifactService, "read_json", side_effect=OSError("blob unavailable")):
                    self.assertEqual(_grade(), "confirmatory")
                    # Replay exact completion during transient read_json OSError -> must stay 1 receipt (other only) & confirmatory!
                    v623_exposure.read_completed(conn, root, "tu1", p1_item, pool_id="oauth")
                    self.assertEqual((_delivered_count(p1_via), _grade()), (1, "confirmatory"))
                # Replay again after original recovers -> still 1 receipt & confirmatory!
                v623_exposure.read_completed(conn, root, "tu1", p1_item, pool_id="oauth")
                self.assertEqual((_delivered_count(p1_via), _grade()), (1, "confirmatory"))
                # Opposite control: c_p0 (/observations/0) replayed during outage & after recovery -> always 1 receipt & exploratory!
                _reset()
                _record_call("c_p0_id", {"ref": brief.artifact_ref, "json_pointer": "/observations/0"}, proj0, confirm=True)
                p0_args = {"ref": brief.artifact_ref, "json_pointer": "/observations/0"}
                p0_item = {"type": "dynamicToolCall", "tool": "gx_read_artifact", "status": "completed", "success": True,
                           "id": "c_p0_id", "arguments": p0_args, "contentItems": [{"type": "inputText", "text": ids.canonical_json(proj0)}]}
                p0_via = evidence_delivery.read_identity("oauth", "th1", "tu1", "c_p0_id")
                with mock.patch.object(ArtifactService, "read_json", side_effect=OSError("blob unavailable")):
                    v623_exposure.read_completed(conn, root, "tu1", p0_item, pool_id="oauth")
                    self.assertEqual((_delivered_count(p0_via), _grade()), (1, "exploratory"))
                v623_exposure.read_completed(conn, root, "tu1", p0_item, pool_id="oauth")
                self.assertEqual((_delivered_count(p0_via), _grade()), (1, "exploratory"))
                # First confirmation during outage stays exploratory (fail-closed) even if later replayed after recovery!
                _reset()
                with mock.patch.object(ArtifactService, "read_json", side_effect=OSError("blob unavailable")):
                    _record_call("c_p1_first_err", p1_args, proj1, confirm=True)
                    p1_err_via = evidence_delivery.read_identity("oauth", "th1", "tu1", "c_p1_first_err")
                    self.assertEqual((_delivered_count(p1_err_via), _grade()), (1, "exploratory"))
                v623_exposure.read_completed(conn, root, "tu1", {**p1_item, "id": "c_p1_first_err"}, pool_id="oauth")
                self.assertEqual((_delivered_count(p1_err_via), _grade()), (1, "exploratory"))
                # Child delivery-time binding via real Roots._child_read_artifact survives unreadable original too!
                _reset()
                roots = Roots(conn, run_id="r1", cwd=Path(td), token_budget=10)
                with mock.patch.object(roots.mode, "decision_root", return_value=True), \
                     mock.patch.object(roots, "_artifact_access", return_value={"artifact_ref": brief.artifact_ref, "sha256": brief.sha256, "kind": "research_brief"}):
                    roots._child_read_artifact("ch1", "tu1", "c_ch_p0", {"ref": brief.artifact_ref, "json_pointer": "/observations/0"}, {}, root, "oauth", set())
                with mock.patch.object(ArtifactService, "read_json", side_effect=OSError("blob unavailable")), \
                     mock.patch.object(ArtifactService, "read_bytes", side_effect=OSError("blob unavailable")):
                    self.assertEqual(_grade(), "exploratory")
                # Child full byte page via real Roots._child_read_artifact -> exploratory!
                _reset()
                with mock.patch.object(roots.mode, "decision_root", return_value=True), \
                     mock.patch.object(roots, "_artifact_access", return_value={"artifact_ref": brief.artifact_ref, "sha256": brief.sha256, "kind": "research_brief", "media_type": "application/json", "bytes": len(raw)}):
                    roots._child_read_artifact("ch1", "tu1", "c_ch_full", {"ref": brief.artifact_ref, "offset": 0}, {}, root, "oauth", set())
                self.assertEqual(_grade(), "exploratory")
            finally:
                conn.close()

    def test_10_live_science_projection_with_verified_metrics_clears_pending_and_zero_endpoints(self):
        """R01 P1 #3: under current gx.evidence/6.2.4, confirmed json_pointer/json_index containing verified_metrics leaves pending_reads empty and 0 endpoint events."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "p1_3.db")
            try:
                _seed_run(conn, inputs={
                    "inputs": {"harness_policy": harness_policy.VERSION, "evidence_policy": v621_policy.VERSION, "read_view_version": "2"},
                    "files": [],
                })
                _seed_task_and_root(conn)
                self.assertTrue(v621_policy.live_science(conn, "r1"))
                svc = ArtifactService(conn)
                brief_doc = {"observations": [{"artifact_ref": "gxa_obs0", "verified_metrics": [{"schema": "gx.verified_metric/1", "metric_ref": "gxa_obs0#0", "value": 4.2}], "endpoint_rows": [{"key": "0", "value": 4.2}]}]}
                brief = svc.publish_bytes(namespace="r1", rel_path="brief_vm.json", kind="research_brief", data=ids.canonical_json(brief_doc).encode("utf-8"), media_type="application/json", run_id="r1", actor="test", origin="BACKEND")
                root = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone())

                for cid, tid, args, body in (
                    ("c_vm_ptr", "tu_vm_ptr", {"ref": brief.artifact_ref, "json_pointer": "/observations/0"},
                     evidence_delivery.build_json_read_view(brief_doc, brief.artifact_ref, brief.sha256, pointer="/observations/0")),
                    ("c_vm_idx", "tu_vm_idx", {"ref": brief.artifact_ref, "view": "index"},
                     evidence_delivery.build_json_read_view(brief_doc, brief.artifact_ref, brief.sha256, view="index")),
                ):
                    req = {"threadId": "th1", "turnId": tid, "callId": cid, "tool": "gx_read_artifact", "arguments": args}
                    txt = ids.canonical_json(body)
                    conn.execute("INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES('th1',?,?,?)", (tid, cid, json.dumps(req)))
                    _seed_row(conn, "p0_root_calls", {"thread_id": "th1", "turn_id": tid, "call_id": cid, "request_sha": ids.sha256_of_obj(req), "result_json": txt})
                    evidence_delivery.read_produced(conn, root, req, body, "oauth")
                    # Unconfirmed transport IS detected by pending_reads
                    self.assertIn(tid, v623_exposure.pending_reads(conn, "r1", "th1", pool_id="oauth"))
                    item = {"type": "dynamicToolCall", "tool": "gx_read_artifact", "status": "completed", "success": True,
                            "id": cid, "arguments": args, "contentItems": [{"type": "inputText", "text": txt}]}
                    v623_exposure.read_completed(conn, root, tid, item, pool_id="oauth")
                    v623_exposure.read_completed(conn, root, tid, item, pool_id="oauth")
                    self.assertNotIn(tid, v623_exposure.pending_reads(conn, "r1", "th1", pool_id="oauth"))
                    self.assertNotIn(tid, v623_exposure._pending_analytical_reads(conn, "r1", "th1"))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind=?", (v623_exposure.EVENT,)).fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE kind=?", (evidence_delivery.EVENT,)).fetchone()[0], 2)
            finally:
                conn.close()

    def test_11_wide_json_index_offset_pagination_discovers_tail_key(self):
        """Non-blocking R01 gap: 1,000-key JSON object paginates via view='index' + offset=next_offset to discover tail key #999."""
        wide = {f"k_{i:04d}": i for i in range(1000)}
        sha = ids.sha256_of_obj(wide)
        seen_keys, off, pages = [], 0, 0
        while True:
            page = evidence_delivery.build_json_read_view(wide, "gxa_wide", sha, view="index", offset=off, budget=8192)
            self.assertLessEqual(len(ids.canonical_json(page).encode("utf-8")), 8192)
            self.assertEqual(page["offset"], off)
            self.assertEqual(page["total_items"], 1000)
            pages += 1
            seen_keys.extend(e["key"] for e in page["entries"])
            if not page["truncated"]:
                self.assertNotIn("next_offset", page)
                break
            self.assertGreater(page["next_offset"], off)
            off = page["next_offset"]
        self.assertGreater(pages, 1)
        self.assertEqual(seen_keys, [f"k_{i:04d}" for i in range(1000)])
        self.assertEqual(evidence_delivery.build_json_read_view(wide, "gxa_wide", sha, pointer="/k_0999", budget=8192)["value"], 999)

        # End-to-end via Roots._read_artifact: offset allowed on view='index', rejected on json_pointer-only or negative
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "wide.db")
            try:
                _seed_run(conn)
                _seed_task_and_root(conn)
                svc = ArtifactService(conn)
                art = svc.publish_bytes(namespace="r1", rel_path="wide.json", kind="run_input", data=ids.canonical_json(wide).encode("utf-8"), media_type="application/json", run_id="r1", actor="test", origin="INGEST")
                conn.execute("UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id='t1'", (json.dumps([art.artifact_ref]),))
                roots = Roots(conn, run_id="r1", cwd=Path(td), token_budget=10)
                binding = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone())
                with mock.patch.object(roots, "_artifact_access", return_value={"artifact_ref": art.artifact_ref, "sha256": art.sha256, "kind": "run_input"}):
                    p0 = roots._read_artifact(binding, {"ref": art.artifact_ref, "view": "index"})
                    self.assertTrue(p0["truncated"])
                    p1 = roots._read_artifact(binding, {"ref": art.artifact_ref, "view": "index", "offset": p0["next_offset"]})
                    self.assertEqual(p1["offset"], p0["next_offset"])
                    with self.assertRaises(SchemaInvalid):
                        roots._read_artifact(binding, {"ref": art.artifact_ref, "view": "index", "offset": -1})
                    with self.assertRaises(SchemaInvalid):
                        roots._read_artifact(binding, {"ref": art.artifact_ref, "json_pointer": "/k_0000", "offset": 1})
            finally:
                conn.close()

    def test_12_folded_brief_preserves_read_view_version_both_pools_and_positive_already_read(self):
        """Phase 7 Track 7A-2.1: folded Lead briefs (-1/0/+1 B around 65,536 B & 4,096 B floor) preserve read_view_version across both pools, fresh/resume/legacy, AND positive content-reach already_read."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "fold7a21.db")
            try:
                _seed_run(conn)
                _seed_task_and_root(conn)
                limit_default = harness_policy.MODULE_POLICY_DEFAULTS["brief_bytes"]
                limit_floor = harness_policy.MODULE_POLICY_MINIMUMS["brief_bytes"]
                self.assertEqual((limit_default, limit_floor), (65536, 4096))
                prefix_len = len(v6_native.PREFIX.encode("utf-8"))

                def _make_brief(target_bytes: int, *, include_rv: bool = True) -> dict:
                    base = {
                        "run_id": "r1", "scope": "run", "goal_version": 1, "head": 1, "research_effort": "medium",
                        "harness_policy": harness_policy.VERSION, "evidence_policy": v621_policy.VERSION,
                        "goal": "Evaluate conservation residuals across intervals.",
                        "budget": {"limits": {"tokens": 100000}}, "evidence_refs": [],
                        "trigger": {"since_cursor": 0, "through_cursor": 1, "changes": []},
                        "source_tools": list(v62_sources.TOOL_NAMES),
                        "materials": [], "capabilities": [], "branches": [], "nodes": [],
                        "claims": [], "observations": [], "intent": {}, "module_reports": [], "module_catalog": [],
                        **({"read_view_version": "2"} if include_rv else {}),
                        "pad": "",
                    }
                    cur = len(ids.canonical_json(base).encode("utf-8"))
                    if target_bytes > cur:
                        base["pad"] = "x" * (target_bytes - cur)
                    self.assertEqual(len(ids.canonical_json(base).encode("utf-8")), target_bytes)
                    return base

                # 1. Exact -1 / 0 / +1 B boundary around 65,536 B default AND 4,096 B floor
                base_read = [contracts.root_tool_spec("gx_read_artifact"), contracts.root_tool_spec("gx_task_context")]

                def _menu(p):
                    return v6_native.tool_specs(base_read, p) + v62_native.lead_tools(p)

                for lim in (limit_default, limit_floor):
                    room = lim - prefix_len
                    for delta in (-1, 0, 1):
                        b_doc = _make_brief(room + delta, include_rv=True)
                        _, pkt = v62_lead.deliver(conn, b_doc, lim)
                        folded = "full_brief_ref" in pkt
                        self.assertEqual(folded, delta > 0, (lim, delta))
                        self.assertEqual(pkt.get("read_view_version"), "2", (lim, delta))
                        self.assertLessEqual(len(ids.canonical_json(pkt).encode("utf-8")), room)
                        # Both pools keep v2 structured read schemas (view/json_pointer/offset & max_segments)
                        tools = _menu(pkt)
                        for pid in ("oauth", "kimi"):
                            norm = {t["name"]: t["inputSchema"]["properties"] for t in pools.normalize_dynamic_tools_for_pool(tools, pid)}
                            for key in ("view", "json_pointer", "offset"):
                                self.assertIn(key, norm["gx_read_artifact"], (lim, delta, pid, key))
                            self.assertIn("max_segments", norm["gx_read_source"], (lim, delta, pid))

                # 2. Fresh launch vs post-fix resume vs legacy resume (NEVER fabricate read_view_version on legacy brief!)
                legacy_big = _make_brief((limit_default - prefix_len) + 512, include_rv=False)
                _, legacy_pkt = v62_lead.deliver(conn, legacy_big, limit_default)
                self.assertIn("full_brief_ref", legacy_pkt)
                self.assertNotIn("read_view_version", legacy_pkt)
                legacy_tools = {t["name"]: t["inputSchema"]["properties"] for t in _menu(legacy_pkt)}
                self.assertNotIn("json_pointer", legacy_tools["gx_read_artifact"])
                self.assertNotIn("max_segments", legacy_tools["gx_read_source"])

                # Post-fix resume from persisted folded packet in p0_roots.brief retains read_view_version='2'
                _, post_pkt = v62_lead.deliver(conn, _make_brief((limit_default - prefix_len) + 512, include_rv=True), limit_default)
                conn.execute("UPDATE p0_roots SET brief=? WHERE thread_id='th1'", (v6_native.PREFIX + ids.canonical_json(post_pkt),))
                resumed_brief = v6_native.brief(dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone()))
                self.assertEqual(resumed_brief.get("read_view_version"), "2")
                resumed_tools = {t["name"]: t["inputSchema"]["properties"] for t in _menu(resumed_brief)}
                self.assertIn("json_pointer", resumed_tools["gx_read_artifact"])
                self.assertIn("max_segments", resumed_tools["gx_read_source"])

                # 3. Positive content-reach already_read truth table (all units, scalars 0/false/null, index-after-content, >24 cap, child reader)
                refs = [f"gxa_ref_{i:02d}" for i in range(35)]
                for r in refs:
                    _seed_row(conn, "artifacts", {"artifact_ref": r, "run_id": "r1", "kind": "run_input", "namespace": "r1", "rel_path": f"{r}.json", "sha256": "0" * 64, "bytes": 16})
                for r in refs[:30]:
                    conn.execute("INSERT INTO p0_root_artifact_reads(root_key,artifact_ref) VALUES('rk_th1',?)", (r,))

                def _emit_deliv(ref, *, actor="th1", reader="th1", stage="TOOL_OUTPUT_CONFIRMED", unit="bytes", extra=None):
                    loc = {"unit": unit, **(extra or {})}
                    store.append_event(
                        conn, run_id="r1", kind="gx.evidence.delivered", subject_kind="evidence_delivery",
                        subject_id=ref, actor=actor,
                        payload={"observed_stage": stage, "reader_id": reader, "recipient_id": actor,
                                 "artifact_ref": ref, "range_spec": loc},
                    )

                # Non-content / non-confirmed / wrong-reader events -> MUST STAY UNREAD:
                _emit_deliv(refs[0], unit="json_index", extra={"pointer": ""})
                _emit_deliv(refs[1], unit="index", extra={"segments": ["p1"]})
                _emit_deliv(refs[2], stage="PARENT_RECEIVED", unit="document")
                _emit_deliv(refs[3], actor="th1", reader="ch1", unit="bytes", extra={"start": 0, "end": 120})  # cross-seat relay!
                _emit_deliv(refs[4], unit="bytes", extra={"start": 0, "end": 0})  # 0-byte read!
                _emit_deliv(refs[5], unit="endpoint", extra={"returned_rows": 0})  # 0-row endpoint page!
                _emit_deliv(refs[6], unit="json_pointer", extra={"pointer": "/x"})  # missing fragment_sha256!

                # Positive content-reach events -> MUST COUNT AS READ (7 refs: refs[10..16]):
                _emit_deliv(refs[10], unit="bytes", extra={"start": 0, "end": 42})
                _emit_deliv(refs[11], unit="endpoint", extra={"returned_rows": 3})
                _emit_deliv(refs[12], unit="segment", extra={"id": "p1", "receipt_id": "sr_1"})
                _emit_deliv(refs[13], unit="json")  # full json (incl. 0/false/null)
                _emit_deliv(refs[14], unit="json_pointer", extra={"pointer": "/zero", "fragment_sha256": ids.sha256_of_obj(0)})
                _emit_deliv(refs[15], unit="json_pointer", extra={"pointer": "/flag", "fragment_sha256": ids.sha256_of_obj(False)})
                _emit_deliv(refs[16], unit="json_pointer", extra={"pointer": "/none", "fragment_sha256": ids.sha256_of_obj(None)})
                # Index AFTER content read on refs[10] MUST NEVER un-mark refs[10]!
                _emit_deliv(refs[10], unit="json_index", extra={"pointer": ""})
                _emit_deliv(refs[12], unit="index", extra={"segments": ["p1"]})

                # Child's OWN confirmed content read on refs[20] (and relay on refs[3])
                _emit_deliv(refs[20], actor="ch1", reader="ch1", unit="json_pointer", extra={"pointer": "/k", "fragment_sha256": ids.sha256_of_obj(1)})

                from gx_core import budgets
                bref = budgets.create_root(conn, run_id="r1", actor="test")
                conn.execute("UPDATE runs SET budget_ref=? WHERE run_id='r1'", (bref["budget_ref"] if isinstance(bref, dict) else bref,))
                root_row = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='th1'").fetchone())
                ctx_lead = v6_native.current_context(conn, root_row)
                loc_lead = ctx_lead["authorized_read_locators"]
                self.assertEqual(loc_lead["authorized_count"], 30)
                self.assertEqual(loc_lead["already_read_count"], 7)  # ONLY refs[10..16]
                self.assertEqual(len(loc_lead["unread_refs"]), 23)   # 30 - 7 = 23 <= 24
                for unread_r in refs[:7]:
                    self.assertIn(unread_r, loc_lead["unread_refs"])
                for read_r in refs[10:17]:
                    self.assertNotIn(read_r, loc_lead["unread_refs"])

                # Add 5 more authorized refs so unread = 28 > 24 cap -> cap stays 24 while already_read_count stays exact 7!
                for extra_r in refs[30:35]:
                    conn.execute("INSERT INTO p0_root_artifact_reads(root_key,artifact_ref) VALUES('rk_th1',?)", (extra_r,))
                loc_capped = v6_native.current_context(conn, root_row)["authorized_read_locators"]
                self.assertEqual(loc_capped["authorized_count"], 35)
                self.assertEqual(loc_capped["already_read_count"], 7)
                self.assertEqual(len(loc_capped["unread_refs"]), 24)

                # Child reader evaluates child's OWN reader_id='ch1' against parent's authorized_refs:
                # ch1 has refs[3] (bytes>0) + refs[20] (json_pointer) = 2 read out of 35!
                loc_child = v6_native.current_context(conn, root_row, reader_id="ch1")["authorized_read_locators"]
                self.assertEqual(loc_child["authorized_count"], 35)
                self.assertEqual(loc_child["already_read_count"], 2)
                self.assertNotIn(refs[20], loc_child["unread_refs"])
                self.assertNotIn(refs[3], loc_child["unread_refs"])

                # 4. Real live-discovered regression: v62_sources.call_tool under research_effort='medium' (harness_policy imported!)
                self.assertTrue(hasattr(v62_sources, "harness_policy"))
                self.assertTrue(v62_sources.harness_policy.enabled({"harness_policy": harness_policy.VERSION}))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
