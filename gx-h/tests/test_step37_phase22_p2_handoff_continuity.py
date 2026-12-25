"""Phase 22 Commit 3 (P22-2) tests: lossless-pointer handoff, attributed gaps continuity,
atomic trim, pending_endpoints anti-laundering, same-cursor released refs, and packet-local
superset-equivalence deduplication of `authorized_read_hints`.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.capabilities import shipped
from gx_core.p0 import module_hierarchy, v6_native, v62_lead, v62_reports


class Phase22P2HandoffContinuityTests(unittest.TestCase):
    def test_01_compact_report_handoff_priority_order_and_authorization_filtering(self):
        """Compact artifact_refs (+ omitted count) & gaps_count survive 4 KB truncation in both v62_reports and v62_lead.deliver()."""
        refs = [f"gxa_out_{i:02d}" for i in range(10)]
        unverified_ref = "gxa_unverified_not_in_sources"
        unauth_ref = "gxa_unauthorized_for_reader"
        bundle = {
            "schema": "gx.v62.module_report_bundle.1",
            "module_instance_id": "mod_1",
            "module_id": "ad_hoc",
            "module_version": "1",
            "round": 1,
            "version": 1,
            "goal_version": 1,
            "status": "COMPLETE",
            "author": {"kind": "MODULE", "task_id": "gxt_mod_1"},
            "sources": [{"artifact_ref": r, "receipts": [{"job_id": "gxj_1"}]} for r in [*refs, unauth_ref]],
            "artifact_refs": [*refs, unverified_ref, unauth_ref],
            "findings": [{"text": "Very long narrative finding " * 300, "source_refs": [refs[0]]}],
            "gaps": ["Missing experimental validation for variant K123A.", "Temperature sensitivity untested."],
            "next_steps": ["Run orthogonal refolding."],
            "researcher_statement": {
                "findings": [{"text": "Author summary " * 120, "source_refs": [refs[0]]}],
                "qualitative_notes": [],
                "gaps": [],
                "next_steps": [],
            },
        }
        auth = set(refs)  # excludes unauth_ref; unverified_ref is not in bundle["sources"]!
        handoff = v62_reports.compact_report_handoff(bundle, authorized_refs=auth, max_refs=8)
        self.assertEqual(handoff["artifact_refs"], refs[:8])
        self.assertEqual(handoff["artifact_refs_omitted"], 2)
        self.assertEqual(handoff["gaps_count"], 2)
        self.assertEqual(handoff["next_steps_count"], 1)
        self.assertNotIn(unverified_ref, handoff["artifact_refs"])
        self.assertNotIn(unauth_ref, handoff["artifact_refs"])

        # _index_entry carries compact handoff pointers outside 4 KB preview budget
        index = v62_reports._index_entry(bundle, "gxa_rep_01", authorized_refs=auth)
        self.assertEqual(index["artifact_refs"], refs[:8])
        self.assertEqual(index["artifact_refs_omitted"], 2)
        self.assertEqual(index["gaps_count"], 2)

        # _preview under tight limit keeps artifact_refs + gaps_count even when prose & researcher_message are truncated!
        preview = v62_reports._preview(bundle, index, limit=900)
        self.assertIsNotNone(preview)
        self.assertTrue(preview["truncated"])
        self.assertEqual(preview["gaps_count"], 2)
        self.assertTrue(preview.get("artifact_refs"))
        self.assertTrue(set(preview["artifact_refs"]).issubset(auth))
        self.assertEqual(len(preview["artifact_refs"]), len(set(preview["artifact_refs"])))
        self.assertEqual(len(preview["artifact_refs"]) + preview.get("artifact_refs_omitted", 0), len(refs))

        # Codex R01 #2 regression: full, tight-truncated (900 B / 450 B), repeated-head, and unauthorized-first
        # previews MUST share the SAME authorized deduplicated list and compute exact omitted counts!
        compact_bundle = {
            **bundle,
            "findings": [{"text": "Short finding", "source_refs": [refs[0]]}],
            "next_steps": ["CC" * 700],
            "researcher_statement": {"findings": [], "qualitative_notes": [], "gaps": [], "next_steps": []},
        }
        idx_c = v62_reports._index_entry(compact_bundle, "gxa_rep_c", authorized_refs=auth)
        self.assertEqual(idx_c["artifact_refs"], refs[:8])
        self.assertEqual(idx_c["artifact_refs_omitted"], 2)
        for lim in (20000, 900, 450):
            pv = v62_reports._preview(compact_bundle, idx_c, limit=lim)
            self.assertIsNotNone(pv)
            self.assertTrue(set(pv["artifact_refs"]).issubset(auth))
            self.assertEqual(len(pv["artifact_refs"]), len(set(pv["artifact_refs"])))
            self.assertEqual(len(pv["artifact_refs"]) + pv.get("artifact_refs_omitted", 0), 10)

        # Repeated first item (10x refs[0] + refs[1..9]) under 450 B MUST deliver multiple distinct refs, never 1!
        rep_bundle = {**compact_bundle, "artifact_refs": [refs[0]] * 10 + refs[1:]}
        idx_rep = v62_reports._index_entry(rep_bundle, "gxa_rep_dup", authorized_refs=auth)
        pv_rep = v62_reports._preview(rep_bundle, idx_rep, limit=450)
        self.assertIsNotNone(pv_rep)
        self.assertGreater(len(pv_rep["artifact_refs"]), 1)
        self.assertEqual(len(pv_rep["artifact_refs"]), len(set(pv_rep["artifact_refs"])))
        self.assertEqual(len(pv_rep["artifact_refs"]) + pv_rep.get("artifact_refs_omitted", 0), 10)

        # Unauthorized items placed FIRST MUST be filtered out in BOTH full and truncated previews!
        unauth_first_bundle = {
            **compact_bundle,
            "artifact_refs": [unauth_ref, unverified_ref, unauth_ref, *refs[:5]],
        }
        idx_uf = v62_reports._index_entry(unauth_first_bundle, "gxa_rep_uf", authorized_refs=auth)
        for lim in (20000, 450):
            pv_uf = v62_reports._preview(unauth_first_bundle, idx_uf, limit=lim)
            self.assertIsNotNone(pv_uf)
            self.assertNotIn(unauth_ref, pv_uf["artifact_refs"])
            self.assertNotIn(unverified_ref, pv_uf["artifact_refs"])
            self.assertEqual(len(pv_uf["artifact_refs"]) + pv_uf.get("artifact_refs_omitted", 0), 5)

        # v62_lead.deliver() tight-packet path preserves compact artifact_refs + gaps_count BEFORE researcher_message!
        with tempfile.TemporaryDirectory() as td:
            f0 = Path(td) / "s.json"
            f0.write_text(json.dumps({"k": 1}), encoding="utf-8")
            with ResearchStudy(Path(td) / "deliv", spec_updates={"capabilities": [shipped.GRID], "input_files": [{"path": str(f0), "role": "s"}]}) as s:
                base_b = dict(s.brief(s.lead))
                big_brief = {
                    **base_b,
                    "evidence_refs": list(dict.fromkeys([*base_b.get("evidence_refs", ()), "gxa_rep_01", *refs])),
                    "module_reports": [preview],
                    "module_report_index": [index],
                    "extra_padding": "P" * 5000,
                }
                _, delivered = v62_lead.deliver(s.conn, big_brief, limit=max(2800, v62_lead._size(base_b) + 1200))
                self.assertEqual(len(delivered["module_reports"]), 1)
                rep_row = delivered["module_reports"][0]
                self.assertEqual(rep_row["gaps_count"], 2)
                self.assertTrue(rep_row.get("artifact_refs"))
                self.assertTrue(set(rep_row["artifact_refs"]).issubset(auth))

    def test_02_atomic_trim_of_module_report_gap_and_pending_endpoints_protection(self):
        """_trim_continuity_context NEVER strips attribution while keeping prose; pending_endpoints emits locator-only."""
        gap_item = {
            "kind": "module_report_gap",
            "module_instance_id": "mod_gap_1",
            "report_ref": "gxa_rep_gap_1",
            "author_kind": "MODULE",
            "evidence_status": "AUTHOR_INTERPRETATION",
            "gaps_attribution": "AUTHOR_INTERPRETATION",
            "description": "Long numeric gap prose claiming IC50=12.4 nM is missing replicate 3 " * 4,
        }
        unattributed_bad = {
            "kind": "module_report_gap",
            "module_instance_id": "mod_bad",
            "description": "Naked unattributed gap prose that must be dropped",
        }
        # 1) Stage 3a (compact) keeps attribution atomically with excerpted description; drops unattributed_bad
        pkt_a = {
            "scope": "run",
            "continuity_context": {
                "scope": "run",
                "open_questions_to_verify": [dict(gap_item), dict(unattributed_bad)],
            },
        }
        room_a = v62_lead._size(pkt_a) - 100
        v62_lead._trim_continuity_context(pkt_a, room_a)
        oq_a = pkt_a["continuity_context"]["open_questions_to_verify"]
        self.assertEqual(len(oq_a), 1)
        self.assertEqual(oq_a[0]["report_ref"], "gxa_rep_gap_1")
        self.assertEqual(oq_a[0]["author_kind"], "MODULE")
        self.assertEqual(oq_a[0]["evidence_status"], "AUTHOR_INTERPRETATION")
        self.assertIn("description", oq_a[0])

        # 2) Stage 3b (tighter room -> id_only) degrades to attributed locator/count with ZERO description prose!
        pkt_b = {
            "scope": "run",
            "continuity_context": {
                "scope": "run",
                "open_questions_to_verify": [dict(gap_item)],
            },
        }
        # Room small enough to fail Stage 3a (with 96-char description) yet large enough for Stage 3b locator-only
        room_b = v62_lead._size({
            "scope": "run",
            "continuity_context": {
                "scope": "run",
                "truncated": True,
                "full_brief_available": True,
                "open_questions_to_verify": [{
                    "kind": "module_report_gap",
                    "module_instance_id": "mod_gap_1",
                    "report_ref": "gxa_rep_gap_1",
                    "author_kind": "MODULE",
                    "evidence_status": "AUTHOR_INTERPRETATION",
                    "gaps_attribution": "AUTHOR_INTERPRETATION",
                    "gaps_count": 1,
                }],
            },
        }) + 8
        v62_lead._trim_continuity_context(pkt_b, room_b)
        oq_b = pkt_b["continuity_context"]["open_questions_to_verify"]
        self.assertEqual(len(oq_b), 1)
        self.assertNotIn("description", oq_b[0])
        self.assertEqual(oq_b[0]["report_ref"], "gxa_rep_gap_1")
        self.assertEqual(oq_b[0]["author_kind"], "MODULE")
        self.assertEqual(oq_b[0]["evidence_status"], "AUTHOR_INTERPRETATION")
        self.assertEqual(oq_b[0]["gaps_count"], 1)

        # 3) deliver() degrades module_report_gap to locator-only whenever report has pending_endpoints=True
        with tempfile.TemporaryDirectory() as td:
            f0 = Path(td) / "p.json"
            f0.write_text(json.dumps({"k": 1}), encoding="utf-8")
            with ResearchStudy(Path(td) / "pend", spec_updates={"capabilities": [shipped.GRID], "input_files": [{"path": str(f0), "role": "p"}]}) as s:
                base_p = dict(s.brief(s.lead))
                brief_pending = {
                    **base_p,
                    "evidence_refs": list(dict.fromkeys([*base_p.get("evidence_refs", ()), "gxa_rep_pend"])),
                    "module_reports": [],
                    "module_report_index": [{
                        "module_instance_id": "mod_p",
                        "status": "COMPLETE",
                        "report_ref": "gxa_rep_pend",
                        "endpoint_total": 4,
                        "pending_endpoints": True,
                        "gaps_count": 2,
                    }],
                    "continuity_context": {
                        "scope": "run",
                        "open_questions_to_verify": [{
                            "kind": "module_report_gap",
                            "module_instance_id": "mod_p",
                            "report_ref": "gxa_rep_pend",
                            "author_kind": "MODULE",
                            "evidence_status": "AUTHOR_INTERPRETATION",
                            "gaps_attribution": "AUTHOR_INTERPRETATION",
                            "description": "Raw unverified numeric gap 98.7% must NOT leak while pending_endpoints=True",
                        }],
                    },
                    "extra_padding": "Z" * 5000,
                }
                _, delivered_p = v62_lead.deliver(s.conn, brief_pending, limit=max(2600, v62_lead._size(base_p) + 1200))
                oq_p = delivered_p["continuity_context"]["open_questions_to_verify"]
                self.assertEqual(len(oq_p), 1)
                self.assertNotIn("description", oq_p[0])
                self.assertTrue(oq_p[0]["pending_endpoints"])
                self.assertEqual(oq_p[0]["gaps_count"], 2)
                self.assertEqual(oq_p[0]["evidence_status"], "AUTHOR_INTERPRETATION")

    def test_03_real_module_report_surfaces_same_cursor_artifact_refs_and_attributed_gaps_to_lead(self):
        """End-to-end: module submits report with artifact_refs + gaps -> Lead's next brief carries both without re-reading."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "series.json"
            f1.write_text(json.dumps({"values": [1, 2, 3]}), encoding="utf-8")
            with ResearchStudy(
                root / "e2e",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(f1), "role": "series"}],
                },
            ) as s:
                m1 = s.materials[0]
                s.read_json_artifact(s.lead, m1, "lead-read-m1")
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Analyze series and produce derived summary table",
                        "expected_delivery": "Derived table artifact and open gaps",
                        "input_refs": [m1],
                        "capabilities": [],
                        "sub_budget": {"api_calls": 8, "worker_tasks": 4},
                        "operation_key": "open-p22-handoff",
                    },
                    "open-p22-handoff",
                )
                mid = opened["module_instance_id"]
                # Lead commits its turn watching the module report so the next Lead brief freezes AFTER module report release!
                s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "mode": "amend",
                            "rationale": "Wait for module report delivery.",
                            "evidence_refs": [m1],
                            "ops": [],
                            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}],
                        }
                    },
                    "lead-wait-mod",
                )
                mod = s.next_actor(f"module:{mid}")
                s.read_json_artifact(mod, m1, "mod-read-m1")
                # Module produces a real derived_transform output!
                tf = s.call(
                    mod,
                    "gx_python_transform",
                    {
                        "inputs": [m1],
                        "output_filename": "summary_table.json",
                        "description": "Compute summary stats from series.",
                        "code": (
                            "import json; from pathlib import Path\n"
                            "d = json.loads(Path(INPUTS[0]['path']).read_text())\n"
                            "Path(OUTPUT_PATH).write_text(json.dumps({'n': len(d['values']), 'sum': sum(d['values'])}))\n"
                        ),
                        "operation_key": "mod-tf-summary",
                    },
                    "mod-tf-summary",
                )
                out_ref = tf["artifact_ref"]
                # Module submits report citing out_ref in artifact_refs AND reporting a real gap
                rep = s.call(
                    mod,
                    "gx_submit_module_report",
                    {
                        "status": "COMPLETE",
                        "findings": [{"text": "Computed summary table with n=3, sum=6. " + ("Narrative detail. " * 250), "source_refs": [out_ref]}],
                        "gaps": ["Variance across replicate batches not yet measured."],
                        "artifact_refs": [out_ref],
                        "next_steps": ["Collect batch 2 measurements."],
                        "operation_key": "mod-rep-handoff",
                    },
                    "mod-rep-handoff",
                )
                rep_ref = rep["report_ref"]
                s.advance()

                # Lead's next frozen brief (same cursor as release!) MUST contain:
                # 1) out_ref in module_report_index[0].artifact_refs AND module_reports[0].artifact_refs (same-cursor fix!)
                # 2) gaps_count == 1
                # 3) module_report_gap in continuity_context.open_questions_to_verify with mandatory attribution!
                lead2 = s.next_actor("run")
                brief2 = s.brief(lead2)
                self.assertIn(out_ref, brief2["evidence_refs"])
                idx_entry = next(e for e in brief2["module_report_index"] if e["report_ref"] == rep_ref)
                self.assertEqual(idx_entry["artifact_refs"], [out_ref])
                self.assertEqual(idx_entry["gaps_count"], 1)
                self.assertEqual(idx_entry["next_steps_count"], 1)

                rep_view = next(r for r in brief2["module_reports"] if r["report_ref"] == rep_ref)
                self.assertIn(out_ref, rep_view.get("artifact_refs") or [])
                self.assertEqual(rep_view.get("gaps_count"), 1)

                cc = brief2.get("continuity_context") or {}
                gap_items = [
                    item for item in (cc.get("open_questions_to_verify") or [])
                    if isinstance(item, dict) and item.get("kind") == "module_report_gap" and item.get("report_ref") == rep_ref
                ]
                self.assertEqual(len(gap_items), 1)
                self.assertEqual(gap_items[0]["author_kind"], "MODULE")
                self.assertEqual(gap_items[0]["evidence_status"], "AUTHOR_INTERPRETATION")
                self.assertIn("Variance across replicate batches", gap_items[0].get("description", ""))

                # Negative visibility check: project_continuity_readability strips module_report_gap if report_ref is not readable
                filtered_cc = module_hierarchy.project_continuity_readability(
                    s.conn, s.run_id, cc, authorized_refs={m1}, can_read_artifacts=True,
                )
                self.assertEqual(
                    [i for i in filtered_cc.get("open_questions_to_verify") or [] if i.get("kind") == "module_report_gap"],
                    [],
                )

    def test_04_packet_local_superset_dedup_of_authorized_read_hints(self):
        """Drop hint ONLY when same-packet readable_handles covers a superset of its read_views; preserve narrower or absent."""
        # Case A: superset covered -> deduplicated cleanly
        pkt_super = {
            "continuity_context": {
                "scope": "run",
                "authorized_read_hints": [
                    {"ref": "gxa_json_small", "media_type": "application/json", "read_views": ["raw", "json_index", "json_pointer"]},
                    {"ref": "gxa_txt", "media_type": "text/plain", "read_views": ["raw"]},
                    {"ref": "gxa_json_narrow", "media_type": "application/json", "read_views": ["raw", "json_index", "json_pointer"]},
                    {"ref": "gxa_not_in_handles", "media_type": "text/plain", "read_views": ["raw"]},
                    {"ref": "gxa_extra_meta", "media_type": "text/plain", "read_views": ["raw"], "next_offset": 4096},
                ],
            },
            "authorized_read_locators": {
                "readable_handles": [
                    {"ref": "gxa_json_small", "read_with": "json"},
                    {"ref": "gxa_txt", "read_with": "bytes"},
                    # Narrower handle (`bytes` only, missing json_index/json_pointer!) -> MUST preserve hint!
                    {"ref": "gxa_json_narrow", "read_with": "bytes"},
                    {"ref": "gxa_extra_meta", "read_with": "bytes"},
                ],
            },
        }
        orig_cc = pkt_super["continuity_context"]
        v6_native._dedup_continuity_read_hints(pkt_super)
        # Never mutates original dict in place
        self.assertEqual(len(orig_cc["authorized_read_hints"]), 5)
        kept_refs = [h["ref"] for h in pkt_super["continuity_context"]["authorized_read_hints"]]
        self.assertEqual(kept_refs, ["gxa_json_narrow", "gxa_not_in_handles", "gxa_extra_meta"])

        # Case B: when ALL hints are strictly covered, authorized_read_hints key is omitted cleanly
        pkt_all = {
            "continuity_context": {
                "scope": "run",
                "authorized_read_hints": [
                    {"ref": "gxa_j", "media_type": "application/json", "read_views": ["raw", "json_index", "json_pointer"]},
                ],
            },
            "authorized_read_locators": {
                "readable_handles": [
                    {"ref": "gxa_j", "read_with": "json_index|json_pointer|bytes"},
                ],
            },
        }
        v6_native._dedup_continuity_read_hints(pkt_all)
        self.assertNotIn("authorized_read_hints", pkt_all["continuity_context"])

        # Case C: when readable_handles is absent, authorized_read_hints stays completely untouched!
        pkt_no_handles = {
            "continuity_context": {
                "scope": "run",
                "authorized_read_hints": [{"ref": "gxa_1", "media_type": "text/plain", "read_views": ["raw"]}],
            },
            "authorized_read_locators": {"unread_refs": ["gxa_1"]},
        }
        v6_native._dedup_continuity_read_hints(pkt_no_handles)
        self.assertEqual(len(pkt_no_handles["continuity_context"]["authorized_read_hints"]), 1)


if __name__ == "__main__":
    unittest.main()
