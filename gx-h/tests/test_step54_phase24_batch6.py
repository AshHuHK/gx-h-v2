"""Phase 24 Batch 6 regression & acceptance tests:
  - 6A: Tool description compaction without hiding tools or altering JSON Schema structure
  - 6B-1: Native subagent gx_extract_evidence with child receipt, verbatim anchor, blind/isolated guards,
          and independent reviewer handoff (while gx_review_evidence/gx_stage_claim/gx_close_run stay seat_only)
  - 6B-2: Unregistered claim criteria allowed in qualitative lane without elevating to verified_metrics,
          while registered & inherited-registered criteria, {{metric:...}} tags, and statement stay strict
  - 6C: method_selection_guard structured-only contract (zero prose keyword rules)
  - 6D: Canonical effort_guidance_for medium/deep hypothesis & recycle cue with dedup parity
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    catalog_index,
    harness_policy,
    method_selection_guard,
    roots,
    v621_policy,
    v623_exposure,
    v62_native,
    v6_claims,
    v6_goal,
    v6_native,
)
from gx_core.persistence import store
from tests.test_science_claim_recovery import ClaimStudy


def _strip_desc(obj):
    if isinstance(obj, dict):
        return {k: _strip_desc(v) for k, v in obj.items() if k != "description"}
    if isinstance(obj, list):
        return [_strip_desc(x) for x in obj]
    return obj


class TestBatch6ToolSurfaceAndGuidance(unittest.TestCase):
    def test_6a_tool_description_compaction_keeps_all_tools_and_parity(self):
        brief = {
            "scope": "run",
            "harness_policy": harness_policy.VERSION,
            "evidence_policy": v621_policy.VERSION,
            "research_evidence_version": "6.2",
            "working_plan_policy": "gx.working_plan/1",
            "catalog_policy": "gx.catalog/1",
            "catalog_discovery": True,
            "research_effort": "medium",
            "module_catalog_available": True,
            "ad_hoc_delegation": True,
            "explicit_module_calls": True,
            "pi_method_scope": {"policy": "gx.working_plan/1"},
            "pi_quantity_scope": True,
            "workspace_api": 1,
            "module_templates": ["data_inventory@1", "hypothesis_space@1", "discriminating_experiment@1"],
            "source_tools": list(v62_native.SOURCE_TOOLS),
        }
        specs = v6_native.tool_specs(roots.WORKER_TOOLS, brief)
        names = [t["name"] for t in specs]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), set(v6_native.lead_tool_names(brief)))
        self.assertEqual(len(specs), 21)
        # All key workstation, recipe, source, and decision tools remain callable on turn 1.
        for required_tool in (
            "gx_decide_revision", "gx_stage_claim", "gx_close_run", "gx_open_module",
            "gx_query_catalog", "gx_save_recipe", "gx_watch_join", "gx_python_transform",
            "gx_read_source", "gx_extract_evidence", "gx_review_evidence",
            "gx_exec", "gx_run_step", "gx_fetch",
        ):
            self.assertIn(required_tool, names)
        raw_bytes = len(json.dumps(specs, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        # Baseline 00a82e9f was 44,392 B; Batch 6 compacts descriptions below 37,500 B (>7 KB saved).
        self.assertLess(raw_bytes, 37_500, f"Expected compacted Lead tool menu <37.5 KB, got {raw_bytes} B")
        by_name = {t["name"]: t for t in specs}
        self.assertIn("adopt_governing_versions", by_name["gx_decide_revision"]["description"])
        self.assertIn("local:<slug>", by_name["gx_decide_revision"]["description"])
        self.assertIn('"inputs":[{"role":', by_name["gx_decide_revision"]["description"])
        self.assertIn("Omit eligible sub_budget compute keys to pool", by_name["gx_open_module"]["inputSchema"]["properties"]["budget_estimates"]["description"])
        self.assertIn("Explicit 0 caps usage at zero", by_name["gx_open_module"]["inputSchema"]["properties"]["budget_estimates"]["description"])
        self.assertIn("unregistered criteria", by_name["gx_stage_claim"]["description"])
        # P3: python_transform dynamically documents available code sources.
        from gx_core.p0 import python_transform
        self.assertNotIn("XOR", python_transform.tool_spec()["description"])
        self.assertIn("Use code XOR reuse_code_from.", python_transform.tool_spec(allow_reuse=True)["description"])
        self.assertIn("Use code XOR draft_ref.", python_transform.tool_spec(allow_draft_ref=True)["description"])
        self.assertIn(
            "Use code XOR reuse_code_from XOR draft_ref.",
            python_transform.tool_spec(allow_reuse=True, allow_draft_ref=True)["description"],
        )

    def test_6c_method_selection_guard_structured_only_no_prose_blocks(self):
        cards = catalog_index.installed_methods()
        by_cap = {c["capability_version"]: c for c in cards}
        apnovo = by_cap["apnovo-motif-scaffold@4"]
        bindcraft = by_cap["bindcraft-binder-campaign@2"]

        # 1) Prose-only cyclic wording without cyclic TargetSpec MUST NOT report conflict.
        for cap, card in (("apnovo-motif-scaffold@4", apnovo), ("bindcraft-binder-campaign@2", bindcraft)):
            res = method_selection_guard.assess_node_selection(
                capability=cap,
                card_meta=card,
                question="从头设计大环环肽 (de novo cyclic peptide binder) 锚定到靶点表面",
                target_spec_doc={"entities": [{"chain": "A", "role": "target"}]},
                installed_cards=cards,
            )
            self.assertEqual(res["verdict"], "match", (cap, res))
            self.assertNotIn("conflict_basis", res)

        # 2) Explicit cyclic TargetSpec MUST conflict for both incompatible classes & respect authorized_caps.
        strict_linear_card = {
            "capability_version": "linear-only-strict@1",
            "produces": {"entity_type": "linear_peptide_binder", "strict_cyclic_conflict": True},
            "acts_on": {"designed_entity": "peptide_binder"},
        }
        cyclic_ts = {"design_constraints": {"chemistry": "head_to_tail_amide"}}
        for cap, card in (("apnovo-motif-scaffold@4", apnovo), ("linear-only-strict@1", strict_linear_card)):
            res = method_selection_guard.assess_node_selection(
                capability=cap,
                card_meta=card,
                question="Generate protein candidates",
                target_spec_doc=cyclic_ts,
                installed_cards=cards,
                authorized_caps=set(),
            )
            self.assertEqual(res["verdict"], "conflict", (cap, res))
            self.assertEqual(res["conflict_basis"], "structured_contract")
            self.assertEqual(res["suggested_alternatives"], [])

        # 3) Explicit linear TargetSpec stays compatible even when cyclization words appear elsewhere.
        linear_ts = {"design_constraints": {"chemistry": "linear"}}
        res_lin = method_selection_guard.assess_node_selection(
            capability="bindcraft-binder-campaign@2",
            card_meta=bindcraft,
            question="Compare linear control against cyclic peptide baseline",
            target_spec_doc=linear_ts,
            installed_cards=cards,
        )
        self.assertEqual(res_lin["verdict"], "match", res_lin)

        # 4) Missing card metadata stays uncertain (never blocked).
        res_unc = method_selection_guard.assess_node_selection(
            capability="custom-unclassified@1",
            card_meta={},
            target_spec_doc=cyclic_ts,
            installed_cards=cards,
        )
        self.assertEqual(res_unc["verdict"], "uncertain")

    def test_6d_effort_guidance_canonical_hypothesis_and_recycle_cue(self):
        cue = (
            "Consider competing explanations when they would change the decision. "
            "Choose the next measurement that best distinguishes them. "
            "Reuse valid results and refine the approach when new evidence warrants it."
        )
        for effort in ("medium", "deep"):
            text = v6_goal.effort_guidance_for(effort)
            self.assertEqual(text, harness_policy.EFFORT_PROFILES[effort].guidance)
            self.assertIn(cue, text)
        # Quick stays lean without forced extra prose.
        self.assertNotIn(cue, v6_goal.effort_guidance_for("quick"))
        # Lead instruction dedup still recognizes canonical effort_guidance as complete.
        pkt = {
            "scope": "run",
            "harness_policy": harness_policy.VERSION,
            "evidence_policy": v621_policy.VERSION,
            "research_effort": "deep",
            "effort_guidance": v6_goal.effort_guidance_for("deep"),
            "pi_method_scope": {"policy": "gx.working_plan/1"},
        }
        ins = v6_native.decision_instructions(
            pkt, granted_tools=["gx_decide_revision", "gx_close_run"], tools=[],
            use_v2=True, pool_id="oauth", seat_category=None,
        )
        self.assertNotIn(v6_native._STRUCTURE_GUIDANCE, ins)


class TestBatch6NativeChildExtractEvidence(unittest.TestCase):
    def _seed_child(self, s: ResearchStudy, parent_actor, child_tid: str, child_turn: str) -> None:
        with store.transaction(s.conn, transaction_owner="Test", operation="seed_child", run_id=s.run_id):
            s.conn.execute(
                "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified,awaiting_turn) "
                "VALUES(?,?,?,?,?,1,0)",
                (child_tid, s.run_id, parent_actor.thread, parent_actor.thread, parent_actor.turn),
            )
        s.roots._child_turns[child_tid] = child_turn

    def _confirm_read(self, s: ResearchStudy, parent_thread: str, actor_thread: str, turn_id: str, call_id: str, tool: str, args: dict, body: dict):
        parent_row = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (parent_thread,)).fetchone())
        with store.transaction(s.conn, transaction_owner="Test", operation="confirm_read", run_id=s.run_id):
            v623_exposure.read_completed(
                s.conn,
                parent_row,
                turn_id,
                {
                    "type": "dynamicToolCall",
                    "tool": tool,
                    "status": "completed",
                    "success": True,
                    "id": call_id,
                    "arguments": args,
                    "contentItems": [{"type": "inputText", "text": ids.canonical_json(body)}],
                },
                pool_id=parent_row.get("pool_id") or "oauth",
                thread_id=actor_thread,
            )

    def _confirm_source_read(self, s: ResearchStudy, parent_thread: str, actor_thread: str, turn_id: str, call_id: str, args: dict, body: dict):
        self._confirm_read(s, parent_thread, actor_thread, turn_id, call_id, "gx_read_source", args, body)

    def test_6b1_native_child_extract_evidence_positive_negative_and_independent_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp)
            obs_file = root_dir / "obs.json"
            obs_file.write_text(json.dumps({"label": "obs"}))
            note = root_dir / "source.txt"
            note.write_text("The north gauge rose during the second visit.")
            settings = {
                "research_effort": "deep",
                "plugins": [],
                "capabilities": [],
                "input_files": [
                    {"path": str(obs_file), "role": "material"},
                    {"path": str(note), "role": "literature"},
                ],
                "research_modules": ["ad_hoc@1", "hypothesis_space@1", "offline_literature_mechanism@1"],
            }
            with ResearchStudy(root_dir / "child_extract", spec_updates=settings) as s:
                source = s.materials[1]
                segment = {"source_ref": source, "segment_id": "p1"}

                # Policy check: gx_extract_evidence is append_under_parent; review/stage/close stay seat_only.
                self.assertEqual(roots.Roots.subagent_tool_policy("gx_extract_evidence")["access"], "append_under_parent")
                for seat_only in ("gx_review_evidence", "gx_stage_claim", "gx_close_run"):
                    self.assertEqual(roots.Roots.subagent_tool_policy(seat_only)["access"], "seat_only")

                # Parent reads p1 (confirmed under parent's principal).
                parent_read = s.call(s.lead, "gx_read_source", segment, "parent-read")
                self._confirm_source_read(s.lead_scenario if hasattr(s, "lead_scenario") else s, s.lead.thread, s.lead.thread, s.lead.turn, "parent-read", segment, parent_read)

                # Spawn verified native child under Lead.
                child_tid, child_turn = "native-child-b6-1", "child-turn-1"
                self._seed_child(s, s.lead, child_tid, child_turn)

                # Negative control 1: child CANNOT use parent's gx_read_source receipt_id!
                with self.assertRaises(ScopeDenied) as err_borrow:
                    s.roots._call({
                        "threadId": child_tid, "turnId": child_turn, "callId": "ch-ext-borrow",
                        "tool": "gx_extract_evidence",
                        "arguments": {
                            **segment,
                            "receipt_id": parent_read["receipt_id"],
                            "claim": parent_read["text"],
                            "quote": parent_read["text"],
                            "direction": "supports",
                            "applicability": "Second visit to the north gauge.",
                            "confidence_basis": "Direct note reading.",
                        },
                    })
                self.assertEqual(err_borrow.exception.details.get("reason"), "source_read_receipt_required")

                # Child reads p1 itself and confirms delivery under child's principal.
                child_read = s.roots._call({
                    "threadId": child_tid, "turnId": child_turn, "callId": "ch-read-1",
                    "tool": "gx_read_source", "arguments": segment,
                })
                self.assertNotEqual(child_read["receipt_id"], parent_read["receipt_id"])
                self._confirm_source_read(s, s.lead.thread, child_tid, child_turn, "ch-read-1", segment, child_read)

                # Positive control: child extracts verbatim evidence with its own confirmed receipt.
                ext_args = {
                    **segment,
                    "receipt_id": child_read["receipt_id"],
                    "claim": child_read["text"],
                    "quote": child_read["text"],
                    "direction": "supports",
                    "applicability": "Second visit to the north gauge.",
                    "confidence_basis": "Exact registered note identifies the gauge and visit.",
                }
                found = s.roots._call({
                    "threadId": child_tid, "turnId": child_turn, "callId": "ch-ext-1",
                    "tool": "gx_extract_evidence", "arguments": ext_args,
                })
                self.assertTrue(found["accepted"])
                self.assertEqual(found["anchor_status"], "VERBATIM")
                self.assertEqual(found["status"], "LOCATOR_VERIFIED")

                # Extraction artifact records actual child principal (never spoofing parent as extractor).
                doc = ArtifactService(s.conn).read_json(found["evidence_ref"])
                self.assertEqual(doc["extractor"]["thread_id"], child_tid)
                self.assertEqual(doc["extractor"]["actor_kind"], "native_subagent")
                self.assertEqual(doc["extractor"]["parent_thread_id"], s.lead.thread)
                ev_row = s.conn.execute(
                    "SELECT extracted_principal, receipt_id FROM evidence WHERE evidence_id=?",
                    (found["evidence_id"],),
                ).fetchone()
                self.assertEqual(ev_row["extracted_principal"], child_tid)
                self.assertEqual(ev_row["receipt_id"], child_read["receipt_id"])

                # Parent CANNOT cite unread child extraction in same-turn gx_decide_revision (must confirm delivery first).
                with self.assertRaises(ScopeDenied):
                    s.call(s.lead, "gx_decide_revision", {
                        "decision": {"rationale": "Cite unread child extraction.", "evidence_refs": [found["evidence_ref"]], "ops": []}
                    }, "lead-cite-unread-denied")

                # Parent reads child's extraction artifact directly (confirming delivery), still CANNOT self-review it,
                # AND CAN cite it in gx_decide_revision in the SAME turn (P1-2: zero extra turn required)!
                read_back = s.call(s.lead, "gx_read_artifact", {"ref": found["evidence_ref"]}, "lead-read-child-ext")
                self.assertEqual(read_back["evidence_id"], found["evidence_id"])
                self._confirm_read(s, s.lead.thread, s.lead.thread, s.lead.turn, "lead-read-child-ext", "gx_read_artifact", {"ref": found["evidence_ref"]}, read_back)
                with self.assertRaises(ScopeDenied) as err_self_rev:
                    s.call(s.lead, "gx_review_evidence", {
                        "evidence_ref": found["evidence_ref"],
                        "receipt_id": parent_read["receipt_id"],
                        "quote_sha256_seen": found["quote_sha256"],
                        "verdict": "SUPPORTED",
                        "note": "Parent attempting self-review.",
                    }, "lead-self-rev")
                self.assertEqual(err_self_rev.exception.details.get("reason"), "independent_review_required")

                # Negative control 2: child CANNOT call gx_review_evidence, gx_stage_claim, or gx_close_run.
                from gx_core.p0 import terminal_products
                for forbidden in ("gx_review_evidence", "gx_stage_claim", "gx_close_run"):
                    ns = (
                        {"namespace": terminal_products.NAMESPACE}
                        if s.roots.terminal_products and forbidden in s.roots.mode.decision_tools
                        else {}
                    )
                    with self.assertRaises(ScopeDenied) as err_forb:
                        s.roots._call({
                            "threadId": child_tid, "turnId": child_turn, "callId": f"ch-forb-{forbidden}",
                            "tool": forbidden, "arguments": {}, **ns,
                        })
                    self.assertEqual(err_forb.exception.details.get("reason"), "subagent_tool_not_allowed")

                # Negative control 3: child of an isolated module WITHOUT gx_extract_evidence grant is denied.
                opened_no_ext = s.call(s.lead, "gx_open_module", {
                    "module_id": "ad_hoc", "module_version": "1",
                    "question": "Isolated check without source extraction grant",
                    "expected_output": "Notes only",
                    "input_refs": [source],
                    "capabilities": [],
                    "tools": ["gx_task_context", "gx_read_artifact", "gx_submit_module_report"],
                    "communication": "isolated",
                    "operation_key": "open-isolated-noext",
                }, "open-hyp-only")
                mod_actor = s.bind(opened_no_ext["task_id"])
                mod_child_tid, mod_child_turn = "native-child-mod-noext", "mc-turn-1"
                self._seed_child(s, mod_actor, mod_child_tid, mod_child_turn)
                with self.assertRaises(ScopeDenied):
                    s.roots._call({
                        "threadId": mod_child_tid, "turnId": mod_child_turn, "callId": "mc-ext-denied",
                        "tool": "gx_extract_evidence", "arguments": ext_args,
                    })

                # Positive P1-2 control: Run Lead cites confirmed-delivered child extraction in the SAME turn!
                dec_same_turn = s.call(s.lead, "gx_decide_revision", {
                    "decision": {"rationale": "Wait while citing confirmed child extraction in same turn.", "evidence_refs": [found["evidence_ref"]], "ops": []}
                }, "wait-handoff")
                self.assertIn("decision_ref", dec_same_turn)

                # Positive P2-1 control: true same-parent-thread continuation (updating m.owner_turn to a follow-up turn
                # on the SAME parent thread while p0_native_child_usage retains original (child_tid, child_turn, orig_lead_turn)).
                orig_lead_thread, orig_lead_turn = s.lead.thread, s.lead.turn
                followup_turn = f"{orig_lead_turn}-followup"
                v6_goal.record_observation(s.conn, s.run_id, s.materials[0], source="new-reading")
                next_lead = s.next_actor("run")
                with store.transaction(s.conn, transaction_owner="Test", operation="child_reuse_same_thread", run_id=s.run_id):
                    # Record a real follow-up acknowledged turn on the SAME original Lead thread!
                    s.conn.execute(
                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
                        "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start',?)",
                        (s.run_id, f"resume:{orig_lead_turn}", orig_lead_thread, f"cli:{followup_turn}", "f" * 64, followup_turn),
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.native_input.assigned", actor=orig_lead_thread,
                        subject_kind="native_input", subject_id=f"resume:{orig_lead_turn}",
                        payload={"task_id": next_lead.task_id, "thread_id": orig_lead_thread, "scope": "run"},
                    )
                    s.conn.execute(
                        "INSERT INTO p0_native_child_usage(child_id,turn_id,owner_turn,prior_tokens,terminal) VALUES(?,?,?,0,1)",
                        (child_tid, child_turn, orig_lead_turn),
                    )
                    s.conn.execute(
                        "UPDATE p0_native_child_meters SET owner_turn=? WHERE child_id=?",
                        (followup_turn, child_tid),
                    )
                    s.conn.execute(
                        "INSERT INTO p0_native_child_usage(child_id,turn_id,owner_turn,prior_tokens,terminal) VALUES(?,?,?,10,0)",
                        (child_tid, "child-turn-2", followup_turn),
                    )

                rev_open = s.call(next_lead, "gx_open_module", {
                    **s.open_args("indep-rev", inputs=[source, found["evidence_ref"]], caps=[]),
                    "module_id": "offline_literature_mechanism", "focus": "independent review",
                }, "open-indep-rev")
                reviewer = s.bind(rev_open["task_id"])
                rev_read = s.call(reviewer, "gx_read_source", segment, "rev-read")
                self._confirm_source_read(s, reviewer.thread, reviewer.thread, reviewer.turn, "rev-read", segment, rev_read)

                # Negative P2-1 control: if original parent turn delivery is unacknowledged, later m.owner_turn MUST NOT spoof proof!
                with store.transaction(s.conn, transaction_owner="Test", operation="unack_orig", run_id=s.run_id):
                    s.conn.execute(
                        "UPDATE p0_root_deliveries SET state='sending' WHERE run_id=? AND thread_id=? AND turn_id=?",
                        (s.run_id, orig_lead_thread, orig_lead_turn),
                    )
                with self.assertRaises(ScopeDenied) as err_unack:
                    s.call(reviewer, "gx_review_evidence", {
                        "evidence_ref": found["evidence_ref"],
                        "receipt_id": rev_read["receipt_id"],
                        "quote_sha256_seen": found["quote_sha256"],
                        "verdict": "SUPPORTED",
                        "note": "Should fail when original parent turn is unacknowledged.",
                    }, "indep-review-unack")
                self.assertEqual(err_unack.exception.details.get("reason"), "independent_review_required")
                with store.transaction(s.conn, transaction_owner="Test", operation="reack_orig", run_id=s.run_id):
                    s.conn.execute(
                        "UPDATE p0_root_deliveries SET state='acknowledged' WHERE run_id=? AND thread_id=? AND turn_id=?",
                        (s.run_id, orig_lead_thread, orig_lead_turn),
                    )

                # Restoring original parent turn acknowledgment succeeds even though m.owner_turn still points to next_lead.turn!
                judged = s.call(reviewer, "gx_review_evidence", {
                    "evidence_ref": found["evidence_ref"],
                    "receipt_id": rev_read["receipt_id"],
                    "quote_sha256_seen": found["quote_sha256"],
                    "verdict": "SUPPORTED",
                    "note": "Independently verified verbatim quote against original segment.",
                }, "indep-review")
                self.assertTrue(judged["accepted"])
                self.assertEqual(judged["status"], "REVIEWED")


    def test_6b1_module_consumes_child_extraction_report_and_independent_review(self):
        """P1-1 regression: authorized module child extraction -> visible_refs -> parent read -> report -> independent review."""
        from gx_core.p0 import v62_modules
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp)
            obs_file = root_dir / "obs.json"
            obs_file.write_text(json.dumps({"label": "obs"}))
            note = root_dir / "source.txt"
            note.write_text("The north gauge rose during the second visit.")
            settings = {
                "research_effort": "deep",
                "plugins": [],
                "capabilities": [],
                "input_files": [
                    {"path": str(obs_file), "role": "material"},
                    {"path": str(note), "role": "literature"},
                ],
                "research_modules": ["ad_hoc@1", "offline_literature_mechanism@1"],
            }
            with ResearchStudy(root_dir / "mod_child_extract", spec_updates=settings) as s:
                source = s.materials[1]
                segment = {"source_ref": source, "segment_id": "p1"}
                opened = s.call(s.lead, "gx_open_module", {
                    "module_id": "ad_hoc", "module_version": "1",
                    "question": "Extract gauge note via native subagent",
                    "expected_output": "Grounded report citing child extraction",
                    "input_refs": [source],
                    "capabilities": [],
                    "tools": [
                        "gx_task_context", "gx_read_artifact", "gx_read_source",
                        "gx_extract_evidence", "gx_submit_module_report",
                    ],
                    "communication": "shared",
                    "operation_key": "open-shared-lit-adhoc",
                }, "open-lit")
                mod_actor = s.bind(opened["task_id"])
                mod_row = v62_modules.require_active(s.conn, s.run_id, mod_actor.scope)

                # Spawn native child under module, child reads source & extracts verbatim evidence.
                mch_tid, mch_turn = "mod-child-b6-1", "mch-turn-1"
                self._seed_child(s, mod_actor, mch_tid, mch_turn)
                ch_read = s.roots._call({
                    "threadId": mch_tid, "turnId": mch_turn, "callId": "mch-r1",
                    "tool": "gx_read_source", "arguments": segment,
                })
                self._confirm_source_read(s, mod_actor.thread, mch_tid, mch_turn, "mch-r1", segment, ch_read)
                ch_ext = s.roots._call({
                    "threadId": mch_tid, "turnId": mch_turn, "callId": "mch-e1",
                    "tool": "gx_extract_evidence",
                    "arguments": {
                        **segment,
                        "receipt_id": ch_read["receipt_id"],
                        "claim": ch_read["text"],
                        "quote": ch_read["text"],
                        "direction": "supports",
                        "applicability": "Second visit to the north gauge.",
                        "confidence_basis": "Verbatim registered source text.",
                    },
                })
                self.assertTrue(ch_ext["accepted"])
                ext_ref = ch_ext["evidence_ref"]

                # 1) Module visibility includes child extraction immediately.
                self.assertIn(ext_ref, v62_modules.visible_refs(s.conn, mod_row))

                # 2) Parent module reads child's extraction artifact directly -> accepted.
                ext_doc = s.call(mod_actor, "gx_read_artifact", {"ref": ext_ref}, "mod-read-child-ext")
                self.assertEqual(ext_doc["extractor"]["thread_id"], mch_tid)
                self.assertEqual(ext_doc["extractor"]["parent_turn_id"], mod_actor.turn)

                # 3) Parent module cannot cite raw original source without reading it itself,
                #    but after reading source itself can submit report citing [source, ext_ref].
                with self.assertRaises(ScopeDenied):
                    s.report(mod_actor, source, key="mod-rep-no-src-read", findings=[
                        {"text": "Child extracted the north gauge observation.", "source_refs": [source, ext_ref]},
                    ])
                mod_read = s.call(mod_actor, "gx_read_source", segment, "mod-own-src-read")
                self._confirm_source_read(s, mod_actor.thread, mod_actor.thread, mod_actor.turn, "mod-own-src-read", segment, mod_read)
                s.call(s.lead, "gx_decide_revision", {
                    "decision": {"rationale": "Wait for literature module report.", "evidence_refs": [source], "ops": []}
                }, "lead-wait-mod")
                rep = s.report(mod_actor, source, key="mod-rep-ok", findings=[
                    {"text": "Verified north gauge observation from child extraction.", "source_refs": [source, ext_ref]},
                ])
                self.assertIn("report_ref", rep)

                # 4) After report release to Lead, an independent reviewer module reads source and reviews child extraction -> REVIEWED!
                lead2 = s.next_actor("run")
                rev_open = s.call(lead2, "gx_open_module", {
                    **s.open_args("indep-rev-mod", inputs=[source, ext_ref], caps=[], round=2),
                    "module_id": "offline_literature_mechanism", "focus": "independent review of module child extraction",
                }, "open-indep-rev-mod")
                reviewer = s.bind(rev_open["task_id"])
                rev_read = s.call(reviewer, "gx_read_source", segment, "rev-mod-read")
                self._confirm_source_read(s, reviewer.thread, reviewer.thread, reviewer.turn, "rev-mod-read", segment, rev_read)
                judged = s.call(reviewer, "gx_review_evidence", {
                    "evidence_ref": ext_ref,
                    "receipt_id": rev_read["receipt_id"],
                    "quote_sha256_seen": ch_ext["quote_sha256"],
                    "verdict": "SUPPORTED",
                    "note": "Independently verified child extraction released via module report.",
                }, "rev-mod-judge")
                self.assertTrue(judged["accepted"])
                self.assertEqual(judged["status"], "REVIEWED")

    def test_6b1_paired_direct_vs_delegated_verbatim_quotation_and_raw_span_delivery(self):
        """R3 P1-1 paired regression: direct vs child-delegated exact quotation preserves sealed
        source_quotations, verified finding status, and confirmed Lead RAW_SPAN delivery (both standalone
        and explicitly attributed inline), while rejecting missing parent read, wrong segment, and altered text.
        Also covers child gx_python_transform requiring independent parent read before citing raw input."""
        quote = "12.54 percent change"
        p1_text = f"The assay measured {quote} relative to control."
        p2_text = "Second paragraph discusses unrelated buffer temperature stability."
        expected_span = [p1_text.index(quote), p1_text.index(quote) + len(quote)]

        def _run_pair(mode: str, *, finding_text: str, parent_read_seg: str | None = "p1"):
            with tempfile.TemporaryDirectory() as tmp:
                root_dir = Path(tmp)
                obs_file = root_dir / "obs.json"
                obs_file.write_text(json.dumps({"label": "obs", "readings": [1, 2, 3]}))
                note = root_dir / "source.txt"
                note.write_text(p1_text + "\n\n" + p2_text)
                settings = {
                    "research_effort": "deep",
                    "plugins": [],
                    "capabilities": [],
                    "input_files": [
                        {"path": str(obs_file), "role": "material"},
                        {"path": str(note), "role": "literature"},
                    ],
                    "research_modules": ["ad_hoc@1", "offline_literature_mechanism@1"],
                }
                with ResearchStudy(root_dir / f"pair_{mode}", spec_updates=settings) as s:
                    source = s.materials[1]
                    seg_p1 = {"source_ref": source, "segment_id": "p1"}
                    opened = s.call(s.lead, "gx_open_module", {
                        "module_id": "ad_hoc", "module_version": "1",
                        "question": "Extract exact quantitative quotation from p1",
                        "expected_output": "Grounded finding with verbatim quotation",
                        "input_refs": [source],
                        "capabilities": [],
                        "tools": [
                            "gx_task_context", "gx_read_artifact", "gx_read_source",
                            "gx_extract_evidence", "gx_submit_module_report",
                        ],
                        "communication": "shared",
                        "operation_key": f"open-pair-{mode}",
                    }, f"open-pair-{mode}")
                    mod_actor = s.bind(opened["task_id"])

                    if mode == "direct":
                        mread = s.call(mod_actor, "gx_read_source", seg_p1, "dir-read-p1")
                        self._confirm_source_read(s, mod_actor.thread, mod_actor.thread, mod_actor.turn, "dir-read-p1", seg_p1, mread)
                        ext = s.call(mod_actor, "gx_extract_evidence", {
                            **seg_p1, "receipt_id": mread["receipt_id"], "claim": quote, "quote": quote,
                            "direction": "supports", "applicability": "Primary assay.", "confidence_basis": "Verbatim span.",
                        }, "dir-ext")
                        extractor_principal = mod_actor.thread
                    else:
                        ch_tid, ch_turn = f"ch-pair-{mode}", "cht-1"
                        self._seed_child(s, mod_actor, ch_tid, ch_turn)
                        cread = s.roots._call({
                            "threadId": ch_tid, "turnId": ch_turn, "callId": "ch-r1",
                            "tool": "gx_read_source", "arguments": seg_p1,
                        })
                        self._confirm_source_read(s, mod_actor.thread, ch_tid, ch_turn, "ch-r1", seg_p1, cread)
                        ext = s.roots._call({
                            "threadId": ch_tid, "turnId": ch_turn, "callId": "ch-e1",
                            "tool": "gx_extract_evidence",
                            "arguments": {
                                **seg_p1, "receipt_id": cread["receipt_id"], "claim": quote, "quote": quote,
                                "direction": "supports", "applicability": "Primary assay.", "confidence_basis": "Verbatim span.",
                            },
                        })
                        extractor_principal = ch_tid
                        self.assertTrue(ext["accepted"])
                        ext_body = s.call(mod_actor, "gx_read_artifact", {"ref": ext["evidence_ref"]}, "mod-read-ext")
                        self._confirm_read(s, mod_actor.thread, mod_actor.thread, mod_actor.turn, "mod-read-ext", "gx_read_artifact", {"ref": ext["evidence_ref"]}, ext_body)
                        if parent_read_seg is not None:
                            seg_parent = {"source_ref": source, "segment_id": parent_read_seg}
                            pread = s.call(mod_actor, "gx_read_source", seg_parent, f"par-read-{parent_read_seg}")
                            self._confirm_source_read(s, mod_actor.thread, mod_actor.thread, mod_actor.turn, f"par-read-{parent_read_seg}", seg_parent, pread)

                    s.call(s.lead, "gx_decide_revision", {
                        "decision": {"rationale": "Wait for module report.", "evidence_refs": [source], "ops": []}
                    }, "lead-wait")
                    if parent_read_seg is None:
                        with self.assertRaises(ScopeDenied):
                            s.report(mod_actor, source, key="rep-no-parent-read", findings=[
                                {"text": finding_text, "source_refs": [source, ext["evidence_ref"]]},
                            ])
                        return None
                    rep = s.report(mod_actor, source, key="rep-ok", findings=[
                        {"text": finding_text, "source_refs": [source, ext["evidence_ref"]]},
                    ])
                    bundle = ArtifactService(s.conn).read_json(rep["report_ref"])
                    lead2 = s.next_actor("run")
                    rep_read = s.call(lead2, "gx_read_artifact", {"ref": rep["report_ref"]}, "lead-read-rep")
                    self._confirm_read(s, lead2.thread, lead2.thread, lead2.turn, "lead-read-rep", "gx_read_artifact", {"ref": rep["report_ref"]}, rep_read)
                    raw_spans = [
                        json.loads(r[0])
                        for r in s.conn.execute(
                            "SELECT payload_json FROM events WHERE run_id=? AND kind='gx.evidence.delivered' "
                            "AND subject_id=? AND actor=? AND json_extract(payload_json,'$.delivery_kind')='RAW_SPAN'",
                            (s.run_id, source, lead2.thread),
                        ).fetchall()
                    ]
                    return bundle, raw_spans, ext["evidence_ref"], extractor_principal

        # 1) Paired positive controls: standalone AND attributed inline quotations match across direct & child!
        for label, ftext in (
            ("standalone", quote),
            ("inline", f'The source note reports "{quote}".'),
        ):
            with self.subTest(case=label):
                dir_bundle, dir_spans, _, _ = _run_pair("direct", finding_text=ftext)
                ch_bundle, ch_spans, ch_ext_ref, ch_principal = _run_pair("child", finding_text=ftext)
                self.assertEqual(len(dir_bundle.get("source_quotations") or ()), 1)
                self.assertEqual(len(ch_bundle.get("source_quotations") or ()), 1)
                cq = ch_bundle["source_quotations"][0]
                self.assertEqual(cq["source_span"], expected_span)
                self.assertEqual(cq["evidence_ref"], ch_ext_ref)
                self.assertEqual(cq["extractor_principal"], ch_principal)
                self.assertNotEqual(cq["receipt_id"], cq["extract_receipt_id"])
                self.assertNotEqual(dir_bundle["findings"][0].get("evidence_status"), "UNVERIFIED")
                self.assertNotEqual(ch_bundle["findings"][0].get("evidence_status"), "UNVERIFIED")
                self.assertTrue(any(sp.get("range_spec", {}).get("characters") == expected_span for sp in dir_spans))
                self.assertTrue(any(sp.get("range_spec", {}).get("characters") == expected_span for sp in ch_spans))

        # 2) Negative controls: missing parent read -> ScopeDenied; wrong segment -> 0 quotations / UNVERIFIED / 0 RAW_SPAN;
        #    altered numeric wording -> 0 quotations / UNVERIFIED / 0 RAW_SPAN!
        self.assertIsNone(_run_pair("child", finding_text=quote, parent_read_seg=None))
        wrong_bundle, wrong_spans, _, _ = _run_pair("child", finding_text=quote, parent_read_seg="p2")
        self.assertEqual(wrong_bundle.get("source_quotations"), None)
        self.assertEqual(wrong_bundle["findings"][0].get("evidence_status"), "UNVERIFIED")
        self.assertEqual(wrong_spans, [])
        alt_bundle, alt_spans, _, _ = _run_pair("child", finding_text='The source note reports "12.55 percent change".')
        self.assertEqual(alt_bundle.get("source_quotations"), None)
        self.assertEqual(alt_bundle["findings"][0].get("evidence_status"), "UNVERIFIED")
        self.assertEqual(alt_spans, [])

        # 3) Explicit child gx_python_transform evidence boundary (v62_reports.py:105):
        #    child transform output is citeable by parent module, while unread raw input requires independent parent read.
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp)
            raw_json = root_dir / "raw.json"
            raw_json.write_text(json.dumps({"readings": [10, 20, 30]}))
            settings = {
                "research_effort": "deep", "plugins": [], "capabilities": [],
                "input_files": [{"path": str(raw_json), "role": "material"}],
                "research_modules": ["ad_hoc@1"],
            }
            with ResearchStudy(root_dir / "child_xform_boundary", spec_updates=settings) as s:
                raw_ref = s.materials[0]
                opened = s.call(s.lead, "gx_open_module", {
                    "module_id": "ad_hoc", "module_version": "1",
                    "question": "Run child python transform", "expected_output": "Derived summary",
                    "input_refs": [raw_ref], "capabilities": [],
                    "tools": ["gx_task_context", "gx_read_artifact", "gx_python_transform", "gx_submit_module_report"],
                    "communication": "shared", "operation_key": "open-xform-mod",
                }, "open-xform-mod")
                mod_actor = s.bind(opened["task_id"])
                ch_tid, ch_turn = "ch-xform-1", "cht-xf-1"
                self._seed_child(s, mod_actor, ch_tid, ch_turn)
                xf = s.roots._call({
                    "threadId": ch_tid, "turnId": ch_turn, "callId": "ch-xf-1",
                    "tool": "gx_python_transform",
                    "arguments": {
                        "inputs": [raw_ref],
                        "code": "import json\nfrom pathlib import Path\nPath(OUTPUT_PATH).write_text(json.dumps({'ok': True}))\n",
                        "output_filename": "derived.json",
                    },
                })
                # Parent module did NOT read raw_ref -> citing raw_ref directly MUST be rejected!
                with self.assertRaises(ScopeDenied):
                    s.report(mod_actor, raw_ref, key="xf-no-parent-read", findings=[
                        {"text": "Observed derived summary from raw input.", "source_refs": [raw_ref, xf["artifact_ref"]]},
                    ])
                # After independent parent read of raw_ref, citing [raw_ref, xf["artifact_ref"]] succeeds!
                s.call(mod_actor, "gx_read_artifact", {"ref": raw_ref}, "mod-read-raw")
                s.call(s.lead, "gx_decide_revision", {
                    "decision": {"rationale": "Wait for transform report.", "evidence_refs": [raw_ref], "ops": []}
                }, "lead-wait-xf")
                rep_xf = s.report(mod_actor, raw_ref, key="xf-with-parent-read", findings=[
                    {"text": "Observed derived summary from raw input.", "source_refs": [raw_ref, xf["artifact_ref"]]},
                ])
                self.assertIn("report_ref", rep_xf)


class TestBatch6UnregisteredCriteria(ClaimStudy):
    def test_6b2_unregistered_criteria_allowed_as_interpretive_while_registered_and_statement_stay_strict(self):
        # 1) Unregistered claim with numeric thresholds in criteria succeeds, stays interpretive in qualitative_notes,
        #    and does NOT elevate uncited numbers into verified_metrics.
        unreg_body = dict(
            self.base,
            level="open",
            criteria="Promote only if RMSD < 2.0 A and pLDDT >= 80 across 3 seeds.",
            rationale="Initial screening threshold.",
            limitations="Single baseline input.",
        )
        res = self.submit("unreg-criteria-ok", unreg_body)
        self.assertEqual(res["status"], "PROPOSED")
        draft = ArtifactService(self.db).read_json(res["claim_ref"])
        self.assertEqual(draft["verified_metrics"], [])
        self.assertEqual(draft["qualitative_notes"]["status"], "UNVERIFIED")
        self.assertEqual(draft["qualitative_notes"]["criteria"], unreg_body["criteria"])

        # 2) Unregistered criteria STILL rejects missing {{metric:...}} tags and {{criterion}} without prediction!
        self.submit(
            "unreg-criteria-bad-metric",
            dict(self.base, level="open", criteria="Threshold {{metric:nonexistent_metric}} >= 5."),
            rejected=("claim_metric", "criteria"),
        )
        self.submit(
            "unreg-criteria-bad-criterion-tag",
            dict(self.base, level="open", criteria="Must satisfy {{criterion}}."),
            rejected=("claim_criterion", "criteria"),
        )

        # 3) Statement with uncited number on directional claim STILL rejected with claim_number!
        info = self.submit(
            "stmt-still-strict",
            dict(self.base, level="limited_support", statement="Observed affinity was 4.2 nM.", criteria="Cutoff < 10 nM."),
            rejected=("claim_number", "statement"),
        )
        self.assertEqual(
            info.get("issues"),
            [dict(field="statement", reason="claim_number"), dict(field="level", reason="claim_ground")],
        )

        # 4) Inherited registered claim (prediction=None, prior has maturity.registration) changing criteria
        #    to uncited numbers MUST STILL be rejected as claim_number (registered = is_registered_claim(payload, prior))!
        from tests import test_v62_outputs as fixture
        pred = dict(
            target="analysis",
            data_refs=[self.source],
            observable="/metrics/reading",
            operator="gt",
            threshold=2,
            method=dict(
                capability=fixture.METHOD,
                output="mean.json",
                metric_id="reading",
                input_role="readings",
                parameters={"selection": "all"},
                unit="1",
            ),
        )
        reg_res = self.submit(
            "reg-claim",
            dict(
                self.base,
                level="open",
                statement="The mean will exceed the reference.",
                criteria="Compare the mean with the declared threshold.",
                prediction=pred,
            ),
        )
        self.assertEqual(reg_res["status"], "PROPOSED")
        reg_draft = ArtifactService(self.db).read_json(reg_res["claim_ref"])
        # Registered claim does NOT place criteria in qualitative_notes.
        self.assertNotIn("criteria", reg_draft["qualitative_notes"])
        # Adopt the registered claim, advance to next turn via measure(), then revise criteria without prediction.
        from tests.test_science_claim_recovery import ClaimRecovery
        mean_ref = ClaimRecovery.measure(self, "all", reg_res["claim_ref"])
        self.s.read_json_artifact(self.lead, mean_ref, "read-mean-for-criteria")
        # 3b) Unregistered criteria containing an explicit valid {{metric:reading}} resolves & records that metric.
        tagged_res = self.submit(
            "unreg-criteria-valid-metric",
            dict(
                self.base,
                level="open",
                evidence_refs=[self.source, mean_ref],
                criteria="Keep candidates above observed baseline {{metric:reading}} with cutoff >= 2.5.",
            ),
        )
        self.assertEqual(tagged_res["status"], "PROPOSED")
        tagged_draft = ArtifactService(self.db).read_json(tagged_res["claim_ref"])
        self.assertEqual(len(tagged_draft["verified_metrics"]), 1)
        self.assertEqual(tagged_draft["verified_metrics"][0]["metric_id"], "reading")
        self.assertIn("3.00", tagged_draft["rendered_claim_fields"]["criteria"])
        self.assertEqual(tagged_draft["qualitative_notes"]["criteria"], "Keep candidates above observed baseline {{metric:reading}} with cutoff >= 2.5.")

        head = self.s.brief(self.lead)["claims"][0]
        prev_claim_ref = head["claim_revision_id"]
        adopted_doc = v6_claims.read_revision(self.db, self.run_id, prev_claim_ref)
        self.assertTrue(v6_claims.is_registered_claim({}, adopted_doc))
        info_inh = self.submit(
            "inh-reg-criteria-reject",
            dict(
                self.base,
                level="open",
                previous_claim_ref=prev_claim_ref,
                criteria="Changed unregistered threshold to 99.5 without registration.",
            ),
            rejected=("claim_number", "criteria"),
        )
        self.assertEqual(info_inh["reason"], "claim_number")
        self.assertEqual(info_inh["field"], "criteria")


if __name__ == "__main__":
    unittest.main()
