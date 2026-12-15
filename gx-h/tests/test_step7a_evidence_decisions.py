"""Step 7A Acceptance Suite — Evidence-Driven Decisions, Bounded-Slot Priority & Join/Recipe Identity.

Covers GX-STEP7-ARCH v1.0 Slice 7A:
  1. Universal bounded-slot priority (object_envelope + seat_routing): 2 open competing hypotheses
     paired with 0 / 7 / 8 routine claims remain 2 / 2 / 2 (fixing 2 / 1 / 0 eviction), with
     visible omitted counts for routine claims and bounded identity refs for counterevidence.
  2. Filter-visibility-first in python_transform.analysis_methods(_with_omitted): 5 accepted scripts
     where only the oldest has visible parent input returns that oldest script (not []), and omitted
     count tallies ONLY visible scripts.
  3. Unified read-only v62_rounds.decision_delta(visible_snapshot, since_cursor):
     - All-success sufficient -> zero nagging (even with unused focuses);
     - 100%-SUCCESS wave with explicit gap / resolved Join / >=2 competing hypotheses -> restrained
       factual non-blocking generative offer (zero close_run gate);
     - Counterevidence / partial failure -> priority-0/1 pinning + still-valid succeeded count;
     - Strict as-of cold-read invariance (zero DB queries -> zero leakage of post-cursor DB mutations);
     - Compact delivery _trim_decision_delta preserves priority-0 dropped_counterevidence_refs
       (including fingerprint-only entries) and routine omitted_changed_count + full_brief_available.
  4. Real ResearchStudy superseded-brief delta preservation (using _refresh_due critical counterevidence
     reassessment) + post-adoption silence + single pinned_handoff_header construction.
  5. Join stable question identity (zero frozen contracts/ changes): rename immunity, duplicate-title
     immunity, macro recipe save resolving intent_/q_ BEFORE CJK-safe anti-leak guard (Red Line #2),
     and target-run auto-adopt closeout attribution under duplicate-title intents.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import draft
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import (
    object_envelope,
    python_transform,
    recipe_instances,
    research_closeout,
    research_joins,
    research_questions,
    seat_routing,
    v6_goal,
    v6_macro_recipes,
    v6_native,
    v62_lead,
    v62_rounds,
)
from gx_core.persistence import store


class TestStep7AEvidenceDecisions(unittest.TestCase):
    def test_01_competing_hypotheses_never_evicted_by_routine_claims_2_2_2(self):
        """Codex R01/R03 strongest all-success counterexample: 2 open competing hypotheses + 0/7/8 claims -> 2/2/2."""
        for claim_count in (0, 7, 8):
            with self.subTest(claim_count=claim_count):
                claims = [
                    {
                        "claim_revision_id": f"crev_routine_{i}",
                        "hypothesis_id": f"hyp_routine_{i}",
                        "revision": 1,
                        "statement": f"Routine settled observation claim #{i} within expected variance.",
                        "maturity": {"stage": "supported", "direction": "supports"},
                    }
                    for i in range(1, claim_count + 1)
                ]
                branches = [
                    {
                        "branch_id": "branch_clock_offset",
                        "status": "OPEN",
                        "hypothesis": "H1: Peak lag between stations A and B is caused by clock offset.",
                    },
                    {
                        "branch_id": "branch_propagation_delay",
                        "status": "OPEN",
                        "hypothesis": "H2: Peak lag between stations A and B is physical propagation delay.",
                    },
                ]
                brief = {
                    "run_id": "gxr_synth_7a",
                    "goal_version": 1,
                    "goal": "Explain peak lag between monitoring stations A and B.",
                    "claims": claims,
                    "branches": branches,
                }
                sec = object_envelope.project_hypothesis_brief_section(None, None, brief=brief, max_hypotheses=8)
                kept_ids = [h["id"] for h in sec["active_hypotheses"]]
                self.assertIn("branch_clock_offset", kept_ids, sec)
                self.assertIn("branch_propagation_delay", kept_ids, sec)
                self.assertEqual(len(kept_ids), min(8, claim_count + 2))
                if claim_count + 2 > 8:
                    self.assertEqual(sec.get("omitted_hypotheses_count"), claim_count + 2 - 8)
                else:
                    self.assertNotIn("omitted_hypotheses_count", sec)

        # Counterevidence-affected hypothesis always ranks ahead of routine claims and retains bounded ID if squeezed.
        adverse_brief = {
            "run_id": "gxr_synth_7a",
            "goal_version": 1,
            "goal": "Explain peak lag.",
            "substantive_counterevidence": [
                {"affected_object": "crev_refuted_0", "flag_ref": "flag_0", "summary": "Calibration contradicts H0"}
            ],
            "claims": [
                {
                    "claim_revision_id": f"crev_ok_{i}",
                    "hypothesis_id": f"hyp_ok_{i}",
                    "revision": 1,
                    "statement": f"Routine claim #{i} " + ("x" * 90),
                    "maturity": {"stage": "supported", "direction": "supports"},
                }
                for i in range(1, 9)
            ] + [
                {
                    "claim_revision_id": "crev_refuted_0",
                    "hypothesis_id": "hyp_refuted_0",
                    "revision": 1,
                    "statement": "Refuted prior assumption contradicted by calibration pulse.",
                    "maturity": {"stage": "refuted", "direction": "contradicts"},
                }
            ],
            "branches": [
                {"branch_id": "branch_h1", "status": "OPEN", "hypothesis": "H1: Clock offset."},
                {"branch_id": "branch_h2", "status": "OPEN", "hypothesis": "H2: Propagation delay."},
            ],
        }
        sec_adv = object_envelope.project_hypothesis_brief_section(None, None, brief=adverse_brief, max_hypotheses=8)
        self.assertEqual(sec_adv["active_hypotheses"][0]["id"], "crev_refuted_0")
        top3 = {h["id"] for h in sec_adv["active_hypotheses"][:3]}
        self.assertEqual(top3, {"crev_refuted_0", "branch_h1", "branch_h2"})
        self.assertEqual(sec_adv.get("omitted_hypotheses_count"), 3)

        # Tight seat_routing.fit_pinned_handoff_header drops routine tail first and keeps competing hypotheses!
        header = {
            "goal_version": 1,
            "goal_excerpt": "Explain peak lag between stations A and B.",
            "quantitative_commitments": [],
            "active_hypotheses": list(sec_adv["active_hypotheses"]),
            "high_water_topics": [],
            "signed_module_handoffs": [],
            "pinned_evidence_refs": [],
        }
        fitted = seat_routing.fit_pinned_handoff_header(header, 360)
        fitted_ids = [h["id"] for h in fitted["active_hypotheses"]]
        self.assertIn("crev_refuted_0", fitted_ids)
        self.assertIn("branch_h1", fitted_ids)
        self.assertIn("branch_h2", fitted_ids)
        self.assertGreater(fitted.get("omitted_hypotheses_count", 0), 0)

    def test_02_python_transform_filter_visibility_first_before_truncate(self):
        """Codex R03 counterexample: 5 real accepted Lead scripts, only oldest has visible parent input -> must return oldest!"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "xform_filter_first"
            with ResearchStudy(work) as s:
                assets = ArtifactService(s.conn)
                # Seed 4 additional run observations visible to Lead at authoring time, so Lead can
                # author 5 REAL gx_python_transform scripts before accepting T1.
                obs_refs = [s.materials[0]]
                for idx in range(2, 6):
                    art = assets.put(
                        run_id=s.run_id,
                        content=json.dumps({"reading": idx}),
                        kind="observation",
                        media_type="application/json",
                        put_by="test",
                        origin="INGEST",
                    )
                    v6_goal.record_observation(s.conn, s.run_id, art.artifact_ref, source=f"obs-{idx}")
                    obs_refs.append(art.artifact_ref)
                # Accept T1 so T2 brief sees all 5 observations.
                s.call(s.lead, v6_native.DECIDE, {"decision": draft(evidence=[s.materials[0]])}, "accept-t1")
                lead2 = s.next_actor("run")

                out_refs = []
                for idx, parent_ref in enumerate(obs_refs, start=1):
                    res = s.call(
                        lead2,
                        python_transform.TOOL_NAME,
                        {
                            "inputs": [parent_ref],
                            "output_filename": f"out_{idx}.json",
                            "code": (
                                "import json, pathlib\n"
                                f"pathlib.Path(OUTPUT_PATH).write_text(json.dumps({{'idx': {idx}}}), encoding='utf-8')\n"
                            ),
                            "operation_key": f"xform-op-{idx}",
                        },
                        f"xform-call-{idx}",
                    )
                    out_refs.append(res["artifact_ref"])
                # Accept T2 so all 5 real scripts qualify as accepted Lead analysis methods.
                s.call(
                    lead2,
                    v6_native.DECIDE,
                    {"decision": draft(evidence=[*obs_refs, *out_refs])},
                    "accept-t2",
                )

                oldest_parent = obs_refs[0]
                oldest_ref = out_refs[0]
                # All 5 outputs are visible, ONLY oldest's parent input is visible!
                # Old SQL `LIMIT 4` returned [out_5..out_2], dropped all 4, and returned []!
                visible_only_oldest = {oldest_parent, *out_refs}
                kept, omitted = python_transform.analysis_methods_with_omitted(
                    s.conn, s.run_id, 1, visible_only_oldest, limit=4
                )
                self.assertEqual([m["reuse_code_from"] for m in kept], [oldest_ref])
                # Omitted count MUST tally ONLY visible methods (0, NOT 4 invisible ones!).
                self.assertEqual(omitted, 0)
                self.assertEqual(
                    [m["reuse_code_from"] for m in python_transform.analysis_methods(s.conn, s.run_id, 1, visible_only_oldest)],
                    [oldest_ref],
                )

                # When all 5 parent inputs ARE visible -> returns newest 4 and omitted=1!
                visible_all = set(obs_refs) | set(out_refs)
                kept_all, omitted_all = python_transform.analysis_methods_with_omitted(
                    s.conn, s.run_id, 1, visible_all, limit=4
                )
                self.assertEqual(len(kept_all), 4)
                self.assertEqual(omitted_all, 1)
                self.assertEqual([m["reuse_code_from"] for m in kept_all], list(reversed(out_refs[-4:])))

    def test_03_decision_delta_truth_table_as_of_cold_read_and_compact_trimming(self):
        """Tests all 4 decision_delta cases, as-of pure snapshot cold-read invariance, and 2-tier compact trimming."""
        # Case 1: All-success, conclusion sufficient (even with module_catalog_available / unused focuses) -> ZERO nagging!
        snap_sufficient = {
            "run_id": "gxr_dd_1",
            "goal_version": 1,
            "goal": "Check baseline metric.",
            "module_catalog_available": True,
            "evidence_refs": ["gxa_in_1", "gxa_out_1"],
            "trigger": {
                "since_cursor": 10,
                "through_cursor": 20,
                "changes": [
                    {"event_id": 15, "event": "v6.node.settled", "node_id": "node_1", "status": "SUCCEEDED", "result_ref": "gxa_out_1"}
                ],
            },
            "nodes": [{"node_id": "node_1", "status": "SUCCEEDED", "result_ref": "gxa_out_1", "job_id": "gxj_1"}],
            "branches": [{"branch_id": "branch_1", "status": "OPEN", "hypothesis": "Baseline check."}],
            "claims": [],
        }
        d_suff = v62_rounds.decision_delta(snap_sufficient, since_cursor=10)
        self.assertEqual(d_suff["generative_offers"], [])
        self.assertEqual(d_suff["summary"]["settled_succeeded"], 1)
        self.assertEqual(d_suff["summary"]["counterevidence_count"], 0)

        # Case 2: 100%-SUCCESS wave with >=2 open competing hypotheses -> factual non-blocking generative offer!
        snap_competing = {
            **snap_sufficient,
            "branches": [
                {"branch_id": "branch_h1", "status": "OPEN", "hypothesis": "H1: Clock offset."},
                {"branch_id": "branch_h2", "status": "OPEN", "hypothesis": "H2: Physical propagation delay."},
            ],
        }
        d_comp = v62_rounds.decision_delta(snap_competing, since_cursor=10)
        self.assertEqual(len(d_comp["generative_offers"]), 1)
        offer = d_comp["generative_offers"][0]
        self.assertEqual(offer["kind"], "discriminate_or_expand")
        self.assertTrue(offer["non_blocking"])
        self.assertIn("open_comparison_or_hypothesis_module_via_gx_open_module", offer["options"])

        # Case 3: No new changes since last adopted cursor (since == through) -> silence!
        d_silent = v62_rounds.decision_delta(snap_competing, since_cursor=20)
        self.assertEqual(d_silent["changed_items"], [])
        self.assertEqual(d_silent["generative_offers"], [])
        self.assertFalse(d_silent["summary"]["has_actionable_delta"])

        # Case 4: Strict as-of cold-read invariance (pure snapshot, ZERO DB) + 2-tier compact trimming
        # including fingerprint-only counterevidence preservation!
        snap_adverse = {
            **snap_competing,
            "evidence_refs": ["gxa_in_1", "gxa_out_1", "gxa_rep_1", "gxa_flag_1", "gxa_flag_2"],
            "substantive_counterevidence": [
                {
                    "event_id": 18,
                    "flag_ref": "gxa_flag_1",
                    "report_ref": "gxa_rep_1",
                    "affected_object": "branch_h1",
                    "summary": "Synchronous calibration pulse contradicts pure clock offset. " * 6,
                    "source_refs": ["gxa_in_1"],
                },
                {
                    "event_id": 19,
                    "fingerprint": "fp_only_ce_2",
                    "affected_object": "branch_h2",
                    "summary": "Second fingerprint-only adverse check contradicting uniform lag. " * 6,
                    "source_refs": ["gxa_in_1"],
                },
            ],
            "trigger": {
                "since_cursor": 10,
                "through_cursor": 20,
                "changes": [
                    {"event_id": 15, "event": "v6.node.settled", "node_id": "node_1", "status": "SUCCEEDED", "result_ref": "gxa_out_1"},
                    {"event_id": 18, "event": "v62.counterevidence.flagged", "flag_ref": "gxa_flag_1", "affected_object": "branch_h1"},
                    {"event_id": 19, "event": "v62.claim.reassessed", "critical_counterevidence": True, "affected_object": "branch_h2"},
                ],
            },
        }
        d_adv = v62_rounds.decision_delta(snap_adverse, since_cursor=10)
        self.assertEqual(d_adv["changed_items"][0]["priority"], 0)
        self.assertGreaterEqual(d_adv["summary"]["counterevidence_count"], 2)
        self.assertIn("branch_h1", d_adv["affected_hypothesis_ids"])

        # Tight-room _trim_decision_delta: counterevidence NEVER degrades to bare count!
        pkt_partial = {"run_id": "gxr_dd_1", "full_brief_ref": "gxa_full_1", "decision_delta": d_adv}
        v62_lead._trim_decision_delta(pkt_partial, 420)
        self.assertLessEqual(v62_lead._size(pkt_partial), 420)
        dd_t = pkt_partial["decision_delta"]
        self.assertTrue(dd_t.get("truncated"))
        self.assertTrue(dd_t.get("full_brief_available"))
        # Every counterevidence ref is either kept in changed_items OR traced in dropped_counterevidence_refs!
        kept_ce = {
            item.get("flag_ref") or item.get("fingerprint") or item.get("affected_object")
            for item in dd_t.get("changed_items") or ()
            if isinstance(item, dict)
        }
        traced_ce = set(dd_t.get("dropped_counterevidence_refs") or ())
        self.assertIn("gxa_flag_1", kept_ce | traced_ce)
        self.assertIn("fp_only_ce_2", kept_ce | traced_ce)

        # Ultra-tight stub fallback STILL keeps bounded dropped_counterevidence_refs!
        pkt_stub = {"run_id": "gxr_dd_1", "full_brief_ref": "gxa_full_1", "decision_delta": d_adv}
        v62_lead._trim_decision_delta(pkt_stub, 280)
        self.assertLessEqual(v62_lead._size(pkt_stub), 280)
        self.assertTrue(pkt_stub["decision_delta"].get("dropped_counterevidence_refs"))

        # Codex R01 Blocker 1 regressions:
        # 1) Real frozen v6.node.settled uses subject_ref (no top-level node_id/status) -> joins nodes_by_id!
        s_sub = {
            "trigger": {"since_cursor": 9, "through_cursor": 10, "changes": [{"event": "v6.node.settled", "event_id": 10, "subject_ref": "N"}]},
            "nodes": [{"node_id": "N", "status": "SUCCEEDED", "result_ref": "A"}],
            "evidence_refs": ["A"],
        }
        d_sub = v62_rounds.decision_delta(s_sub)
        self.assertEqual([x["kind"] for x in d_sub["changed_items"]], ["node_succeeded"])
        self.assertEqual(d_sub["changed_items"][0]["node_id"], "N")

        # 2) Ordinary v62.claim.reassessed (critical_counterevidence=False) MUST NOT invert to counterevidence!
        s_ord_re = {
            "trigger": {
                "since_cursor": 9, "through_cursor": 10,
                "changes": [{"event": "v62.claim.reassessed", "event_id": 10, "subject_ref": "H", "critical_counterevidence": False}],
            },
            "evidence_refs": ["A"],
        }
        d_ord_re = v62_rounds.decision_delta(s_ord_re)
        self.assertFalse(d_ord_re["summary"]["critical_counterevidence_observed"])
        self.assertEqual(d_ord_re["changed_items"][0]["kind"], "claim_reassessed")
        self.assertEqual(d_ord_re["changed_items"][0]["direction"], "unknown")
        self.assertEqual(d_ord_re["generative_offers"], [])

        # 3) Empty evidence_refs=[] and event_id > through_cursor (even with base_cursor=0) MUST NOT leak!
        d_leak = v62_rounds.decision_delta({
            "trigger": {"through_cursor": 10, "changes": []},
            "evidence_refs": [],
            "substantive_counterevidence": [{"event_id": 11, "flag_ref": "F", "source_refs": ["s"]}],
        })
        self.assertEqual(d_leak["changed_items"], [])

        # 4) substantive_counterevidence (latest_event_id/version) + matching v62.counterevidence.flagged dedupe to 1!
        d_dedupe = v62_rounds.decision_delta({
            "trigger": {
                "since_cursor": 9, "through_cursor": 12,
                "changes": [{"event": "v62.counterevidence.flagged", "event_id": 12, "subject_ref": "gxa_flag_x", "flag_ref": "gxa_flag_x", "fingerprint": "fp_x"}],
            },
            "evidence_refs": ["gxa_s1", "gxa_flag_x"],
            "substantive_counterevidence": [{"latest_event_id": 12, "version": 12, "fingerprint": "fp_x", "flag_ref": "gxa_flag_x", "source_refs": ["gxa_s1"], "summary": "Contradiction"}],
        })
        self.assertEqual(d_dedupe["summary"]["counterevidence_count"], 1)

        # 5) Nested real branch["spec"]["hypothesis"] == flat branch["hypothesis"] -> BOTH count 2 competing!
        nested_br = [{"branch_id": f"b{i}", "status": "OPEN", "spec": {"hypothesis": f"H{i}"}} for i in (1, 2)]
        for rows in (nested_br, [{**x, **x["spec"]} for x in nested_br]):
            d_br = v62_rounds.decision_delta({
                "run_id": "r", "goal_version": 1, "goal": "signal", "evidence_refs": ["A"],
                "trigger": {"since_cursor": 9, "through_cursor": 10, "changes": [{"event": "v6.observation.added", "event_id": 10, "subject_ref": "A"}]},
                "branches": rows,
            })
            self.assertEqual(d_br["summary"]["open_competing_hypotheses"], 2)
            self.assertEqual(len(d_br["generative_offers"]), 1)

        # 6) Real Join terminal states SATISFIED / UNREACHABLE / DEADLINE (Codex R02 Blocker 1!):
        # SATISFIED single explanation stays quiet; UNREACHABLE/DEADLINE surface missing_reasons + offer!
        for st in ("SATISFIED", "UNREACHABLE", "DEADLINE"):
            ports = (
                [{"slot": "p1", "required": True, "state": "SATISFIED", "counted_artifact_ref": "A"}]
                if st == "SATISFIED"
                else [{"slot": "p1", "required": True, "state": "MISSING"}]
            )
            d_join = v62_rounds.decision_delta({
                "run_id": "r", "goal_version": 1, "goal": "signal", "evidence_refs": ["A"],
                "trigger": {"since_cursor": 6, "through_cursor": 10, "changes": [{"event_id": 10, "event": "research.join.ready", "subject_ref": "r"}]},
                "research_joins": [{
                    "key": "j1", "question": "Single check", "registration_event": 5, "outcome_event": 10,
                    "state": st, "outcome": {"state": st, "ports": ports},
                }],
                "branches": [{"branch_id": "b1", "status": "OPEN", "spec": {"hypothesis": "Single explanation"}}],
            })
            self.assertEqual(len(d_join["changed_items"]), 1)
            self.assertEqual(d_join["changed_items"][0]["kind"], "join_ready")
            self.assertEqual(d_join["changed_items"][0]["join_state"], st)
            if st == "SATISFIED":
                self.assertEqual(d_join["generative_offers"], [])
            else:
                self.assertTrue(d_join["changed_items"][0].get("missing_reasons"))
                self.assertEqual(len(d_join["generative_offers"]), 1)

        # 7) Codex R02 Blocker 2: 0 / 7 / 8 ordinary v62.claim.reassessed(critical_counterevidence=False)
        # MUST NEVER promote routine claims into Tier 0 and evict the 2 open competing branches (2/2/2)!
        for n_ord in (0, 7, 8):
            b_ord = {
                "branches": [{"branch_id": f"b{i}", "status": "OPEN", "spec": {"hypothesis": f"H{i}"}} for i in range(2)],
                "claims": [
                    {
                        "claim_revision_id": f"c{i}", "hypothesis_id": f"h{i}", "revision": 2,
                        "statement": "normal", "maturity": {"stage": "tested", "direction": "supported"},
                    }
                    for i in range(n_ord)
                ],
                "evidence_refs": [f"c{i}" for i in range(n_ord)],
                "trigger": {
                    "since_cursor": 0, "through_cursor": 8,
                    "changes": [
                        {
                            "event": "v62.claim.reassessed", "event_id": i + 1, "critical_counterevidence": False,
                            "claim_revision_id": f"c{i}", "subject_ref": f"h{i}", "direction": "supported",
                        }
                        for i in range(n_ord)
                    ],
                },
            }
            raw_h = object_envelope.project_hypothesis_brief_section(None, None, brief=b_ord, max_hypotheses=None)
            d_o = v62_rounds.decision_delta(b_ord, hypothesis_section=raw_h)
            ranked_o = object_envelope.rank_hypothesis_section(raw_h["active_hypotheses"], priority_ids=d_o["affected_hypothesis_ids"])
            kept_o = [x["id"] for x in ranked_o["active_hypotheses"]]
            self.assertEqual(d_o["summary"]["counterevidence_count"], 0)
            self.assertIn("b0", kept_o)
            self.assertIn("b1", kept_o)

        # 8) Explicit allowed_tools ban MUST NOT be overridden by module_catalog_available=True.
        d_ban = v62_rounds.decision_delta({
            "run_id": "r", "goal_version": 1, "goal": "signal", "evidence_refs": ["A"],
            "module_catalog_available": True, "allowed_tools": ["gx_decide_revision"],
            "branches": [{"branch_id": f"b{i}", "status": "OPEN", "spec": {"hypothesis": f"H{i}"}} for i in (1, 2)],
            "trigger": {"since_cursor": 0, "through_cursor": 10, "changes": [{"event": "v6.observation.added", "event_id": 10, "subject_ref": "A"}]},
        })
        self.assertNotIn("open_comparison_or_hypothesis_module_via_gx_open_module", d_ban["generative_offers"][0]["options"])

        # 9) Codex R03 Order-Independence: observation_equivalences pairs are judged independently of order!
        eq_new = {"node_id": "new", "equivalent_to": "b", "current_status": "rejected", "reason": "mismatch"}
        eq_old = {"node_id": "old", "equivalent_to": "a", "current_status": "rejected", "reason": "older"}
        for eq_order in ([eq_new, eq_old], [eq_old, eq_new]):
            d_eq = v62_rounds.decision_delta({
                "evidence_refs": ["A"],
                "nodes": [{"node_id": "new", "status": "SUCCEEDED", "result_ref": "A"}],
                "observation_equivalences": eq_order,
                "trigger": {"since_cursor": 5, "through_cursor": 8, "changes": [{"event": "v6.node.settled", "event_id": 8, "subject_ref": "new"}]},
            })
            refuts = [it["node_id"] for it in d_eq["changed_items"] if it["kind"] == "observation_refutation"]
            self.assertEqual(refuts, ["new"])

        # 10) Codex R03 Blocker: TWO distinct counterevidence findings inside ONE single module report
        # MUST BOTH survive in decision_delta regardless of submission/projection order, AND both distinct
        # fingerprints survive tight _trim_decision_delta!
        from acceptance.v62a.interleavings_fixture import Scenario
        from gx_core.errors import StaleRevision

        finding_a = "Missing calibration reading on station A baseline."
        finding_b = "Contradicts baseline propagation delay by 4.2 seconds."
        order_results = []
        for ordered_texts in ([finding_a, finding_b], [finding_b, finding_a]):
            with tempfile.TemporaryDirectory() as tmp_ce, Scenario(Path(tmp_ce)) as sc:
                src = sc.materials[0]
                writer = sc.bind(sc.open("reader", inputs=[src], wake_on=["counterevidence"])["task_id"])
                sc.call(writer, "gx_read_artifact", {"ref": src}, "read")
                sc.report(
                    writer,
                    src,
                    findings=[{"kind": "counterevidence", "text": txt, "source_refs": [src]} for txt in ordered_texts],
                )
                close_op = {"op": "close_run", "reason": "Attempt close before seeing report.", "claim_refs": [], "unresolved": ["open"]}
                with self.assertRaises(StaleRevision):
                    sc.call(sc.lead, v6_native.DECIDE, {"decision": draft(close_op)}, "stale-close")
                next_lead = sc.next_actor("run")
                ack_packet, _ = v6_native.acknowledged_brief(sc.conn, sc.roots._binding(next_lead.thread), next_lead.turn)
                dd_ack = ack_packet["decision_delta"]
                ce_items = [it for it in dd_ack["changed_items"] if it.get("kind") == "counterevidence"]
                fps = {it["fingerprint"] for it in ce_items}
                self.assertEqual(dd_ack["summary"]["counterevidence_count"], 2, dd_ack)
                self.assertEqual(len(fps), 2, dd_ack)
                order_results.append(fps)
                # Reversing substantive_counterevidence on the same frozen brief yields the exact same 2 fingerprints!
                rev_brief = {**ack_packet, "substantive_counterevidence": list(reversed(ack_packet["substantive_counterevidence"]))}
                dd_rev = v62_rounds.decision_delta(rev_brief)
                self.assertEqual(dd_rev["summary"]["counterevidence_count"], 2)
                self.assertEqual({it["fingerprint"] for it in dd_rev["changed_items"] if it.get("kind") == "counterevidence"}, fps)
                # Tight compact trimming preserves BOTH distinct finding fingerprints (not collapsed by shared report_ref)!
                pkt_2ce = {"run_id": sc.run_id, "full_brief_ref": "gxa_full_2ce", "decision_delta": dd_ack}
                v62_lead._trim_decision_delta(pkt_2ce, 420)
                dd_trimmed = pkt_2ce["decision_delta"]
                self.assertTrue(dd_trimmed.get("truncated"))
                kept_fps = {it.get("fingerprint") for it in (dd_trimmed.get("changed_items") or ()) if isinstance(it, dict)}
                traced_fps = set(dd_trimmed.get("dropped_counterevidence_refs") or ())
                self.assertTrue(fps <= (kept_fps | traced_fps), (fps, dd_trimmed))
        self.assertEqual(order_results[0], order_results[1])

        # 11) Codex R04 Blocker: TWO standalone counterevidence flags ONLY (no ordinary changes, no module report),
        # each with a ~1.4KB CJK summary, forward & reverse order -> 4096B AND 8192B compact packets MUST retain
        # traceable identities for BOTH flags inside decision_delta (NEVER drop to changed_items=[] with no refs)!
        from gx_core.p0 import v62_reports
        cjk_pad = "两站校时结果出现显著偏差，暂不能排除同步漂移。" * 20
        msg_a = "First reading is missing. " + cjk_pad
        msg_b = "Second reading contradicts the baseline. " + cjk_pad
        for flag_order in ([msg_a, msg_b], [msg_b, msg_a]):
            with tempfile.TemporaryDirectory() as tmp_2f, Scenario(Path(tmp_2f)) as sc2:
                src2 = sc2.materials[0]
                sc2.call(sc2.lead, v6_native.DECIDE, {"decision": draft(evidence=[src2])}, "adopt-base")
                root_row = sc2.roots._binding(sc2.lead.thread)
                flagged = []
                with store.transaction(sc2.conn):
                    for idx, summary_txt in enumerate(flag_order, start=1):
                        flagged.append(
                            v62_reports.flag_counterevidence(
                                sc2.conn,
                                run_id=sc2.run_id,
                                actor_thread_id=sc2.lead.thread,
                                actor_kind="root",
                                parent_root=root_row,
                                parent_turn_id=sc2.lead.turn,
                                call_id=f"flag-only-{idx}",
                                args={"summary": summary_txt, "source_refs": [src2]},
                            )
                        )
                next_tid = v6_goal.ensure_task(sc2.conn, sc2.run_id)
                self.assertIsNotNone(next_tid)
                ctx_ref = sc2.conn.execute(
                    "SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (next_tid,)
                ).fetchone()[0]
                raw_brief = json.loads(
                    sc2.conn.execute("SELECT snapshot_json FROM research_contexts WHERE context_ref=?", (ctx_ref,)).fetchone()[0]
                )
                self.assertEqual(raw_brief["decision_delta"]["summary"]["counterevidence_count"], 2)
                for lim in (4096, 8192):
                    _, pkt = v62_lead.deliver(sc2.conn, raw_brief, lim)
                    self.assertLessEqual(v62_lead._size(pkt) + len(v6_native.PREFIX.encode("utf-8")), lim)
                    dd_p = pkt.get("decision_delta") or {}
                    dd_raw = json.dumps(dd_p)
                    for fl in flagged:
                        self.assertTrue(
                            fl["flag_ref"] in dd_raw or fl["fingerprint"] in dd_raw,
                            (lim, fl["flag_ref"], dd_p),
                        )
                # Reversing substantive_counterevidence on the frozen brief ALSO preserves both flags at 4096B!
                rev_raw = {**raw_brief, "substantive_counterevidence": list(reversed(raw_brief["substantive_counterevidence"]))}
                _, pkt_rev = v62_lead.deliver(sc2.conn, rev_raw, 4096)
                dd_rev_raw = json.dumps(pkt_rev.get("decision_delta") or {})
                for fl in flagged:
                    self.assertTrue(fl["flag_ref"] in dd_rev_raw or fl["fingerprint"] in dd_rev_raw, pkt_rev.get("decision_delta"))

        # 12) Codex R04 Note: Real signed module handoff + 2 OPEN branches + long CE at 4096 / 8192 / 16384B
        # MUST keep BOTH OPEN branch identities (2/2/2) alongside signed handoff identity!
        with tempfile.TemporaryDirectory() as tmp_h:
            w_h = Path(tmp_h) / "handoff_and_branches"
            n_h = Path(tmp_h) / "log.md"
            n_h.write_text("# Station Log\nPeak lag 12.4 s.\n", encoding="utf-8")
            with ResearchStudy(
                w_h, spec_updates={"research_effort": "medium", "input_files": [{"path": str(n_h), "role": "material"}]}
            ) as sh:
                rec_h = sh.call(
                    sh.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open two competing hypotheses.",
                            "evidence_refs": [sh.materials[0]],
                            "ops": [
                                {
                                    "op": "open_branch", "branch": "local:ha", "hypothesis": "H1 clock drift.",
                                    "alternative": "H2 delay.", "method_family": "timing",
                                    "discriminating_observation": "Pulse.", "stop_condition": "Done.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 60},
                                },
                                {
                                    "op": "open_branch", "branch": "local:hb", "hypothesis": "H2 physical delay.",
                                    "alternative": "H1 drift.", "method_family": "flow",
                                    "discriminating_observation": "Flow.", "stop_condition": "Done.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 60},
                                },
                            ],
                        }
                    },
                    "open-2b",
                )
                ba, bb = rec_h["aliases"]["local:ha"], rec_h["aliases"]["local:hb"]
                obs_h = ArtifactService(sh.conn).put(
                    run_id=sh.run_id, content='{"ok": 1}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(sh.conn, sh.run_id, obs_h, source="wake-h")
                lh2 = sh.next_actor("run")
                mh = sh.call(
                    lh2, "gx_open_module",
                    {
                        "module_id": "data_inventory", "question": "Inventory station log.",
                        "expected_output": "Summary.", "input_refs": [sh.materials[0]], "operation_key": "inv-h",
                    },
                    "open-inv-h",
                )
                sh.call(lh2, v6_native.DECIDE, {"decision": draft(evidence=[obs_h])}, "wait-inv-h")
                wh = sh.bind(mh["task_id"])
                sh.call(wh, "gx_read_source", {"source_ref": sh.materials[0], "segment_id": "p1"}, "wh-read")
                sh.report(wh, sh.materials[0], findings=[{"kind": "counterevidence", "text": msg_a, "source_refs": [sh.materials[0]]}], key="wh-rep")
                lh3 = sh.next_actor("run")
                bh3 = sh.brief(lh3)
                for lim in (4096, 8192, 16384):
                    _, ph_pkt = v62_lead.deliver(sh.conn, bh3, lim)
                    self.assertLessEqual(v62_lead._size(ph_pkt) + len(v6_native.PREFIX.encode("utf-8")), lim)
                    ph = ph_pkt.get("pinned_handoff_header") or {}
                    self.assertEqual(len(ph.get("active_hypotheses") or ()), 2, (lim, ph))
                    raw_ph = json.dumps(ph)
                    self.assertIn(ba, raw_ph)
                    self.assertIn(bb, raw_ph)
                    self.assertTrue(ph.get("signed_module_handoffs"), (lim, ph))

        # 7) Archived Phase 5D DB replay (17 adopted Run snapshots -> 7/7 settled SUCCEEDED matched!).
        phase5d = Path(
            "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/"
            "runs/phase5d-mdm2-1ycr-macrocycle-medium-oauth/state/gx.db"
        )
        if phase5d.is_file():
            ro = sqlite3.connect(f"file:{phase5d}?mode=ro&immutable=1", uri=True)
            try:
                snaps = ro.execute(
                    "SELECT c.snapshot_json FROM v6_decisions d JOIN v6_decision_tasks t USING(task_id) "
                    "JOIN research_contexts c ON c.context_ref=t.context_ref "
                    "WHERE d.run_id='gxr_01m9v4m4v0ef8vpngv' AND t.scope='run' ORDER BY d.rowid"
                ).fetchall()
            finally:
                ro.close()
            total_succ = sum(
                sum(1 for it in v62_rounds.decision_delta(json.loads(sj))["changed_items"] if it["kind"] == "node_succeeded")
                for (sj,) in snaps
            )
            self.assertEqual(len(snaps), 17)
            self.assertEqual(total_succ, 7)

    def test_04_superseded_brief_preserves_delta_and_as_of_cold_read_no_leak(self):
        """Codex R03 + Claude R03 B: superseded brief replaced via real _refresh_due critical counterevidence
        preserves delta from last ADOPTED decision, keeps 2/2/2 competing hypotheses, stops nagging after adoption,
        and early snapshot decision_delta stays byte-identical after later DB mutations."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "superseded_delta"
            note = Path(tmp) / "station_log.md"
            note.write_text("# Station Log\nStation B peak lags Station A by 12.4 s.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                # T1: Adopted Run decision opens 2 competing hypotheses (H1 & H2).
                rec1 = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open two competing explanations for the station peak lag.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:h1_clock",
                                    "hypothesis": "H1: Lag is caused by clock offset between A and B.",
                                    "alternative": "H2 physical propagation.",
                                    "method_family": "timing",
                                    "discriminating_observation": "Synchronous calibration pulse shift.",
                                    "stop_condition": "Calibration resolves lag.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 60},
                                },
                                {
                                    "op": "open_branch",
                                    "branch": "local:h2_prop",
                                    "hypothesis": "H2: Lag is physical propagation delay along conduit.",
                                    "alternative": "H1 clock offset.",
                                    "method_family": "hydrology",
                                    "discriminating_observation": "Lag scales with flow speed.",
                                    "stop_condition": "Flow speed sweep resolves lag.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 60},
                                },
                            ],
                        }
                    },
                    "t1-open-competing",
                )
                b_h1 = rec1["aliases"]["local:h1_clock"]
                b_h2 = rec1["aliases"]["local:h2_prop"]

                # Record a new observation so pending brief #1 is created (NOT adopted yet!).
                obs1 = ArtifactService(s.conn).put(
                    run_id=s.run_id, content='{"lag_s": 12.4}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(s.conn, s.run_id, obs1, source="station-reading-1")
                pending_task_1_id = v6_goal.ensure_task(s.conn, s.run_id)
                self.assertIsNotNone(pending_task_1_id)
                ctx_1 = s.conn.execute(
                    "SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (pending_task_1_id,)
                ).fetchone()[0]
                snap_1 = json.loads(
                    s.conn.execute("SELECT snapshot_json FROM research_contexts WHERE context_ref=?", (ctx_1,)).fetchone()[0]
                )
                delta_1_before = v62_rounds.decision_delta(snap_1)

                # Now emit a REAL _refresh_due-triggering critical counterevidence reassessment event
                # BEFORE pending_task_1 is adopted, superseding pending_task_1!
                with store.transaction(s.conn):
                    store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="v62.claim.reassessed",
                        actor="gx:verifier",
                        subject_kind="branch",
                        subject_id=b_h1,
                        payload={
                            "scope": "run",
                            "goal_version": 1,
                            "affected_object": b_h1,
                            "critical_counterevidence": True,
                            "reason": "Synchronous calibration pulse shows zero clock offset.",
                        },
                    )
                refreshed_task_id = v6_goal.ensure_task(s.conn, s.run_id)
                self.assertIsNotNone(refreshed_task_id)
                self.assertNotEqual(refreshed_task_id, pending_task_1_id)

                # Claude R03 B as-of probe: early snapshot delta computed cold (after later DB mutation)
                # MUST be byte-identical to before the mutation (zero post-cursor leakage)!
                self.assertEqual(
                    ids.canonical_json(v62_rounds.decision_delta(snap_1)),
                    ids.canonical_json(delta_1_before),
                )

                lead2 = s.bind(refreshed_task_id)
                brief2 = s.brief(lead2)
                # Refreshed brief still has BOTH obs1 AND critical counterevidence since last ADOPTED decision,
                # AND recognizes BOTH real branch.spec.hypothesis competing explanations (2, NOT 0)!
                dd2 = brief2.get("decision_delta") or {}
                kinds2 = {item["kind"] for item in dd2.get("changed_items") or ()}
                self.assertIn("observation_added", kinds2, dd2)
                self.assertIn("counterevidence", kinds2, dd2)
                self.assertIn(b_h1, dd2.get("affected_hypothesis_ids") or ())
                self.assertEqual(dd2["summary"]["open_competing_hypotheses"], 2)
                self.assertIn("pinned_handoff_header", brief2)

                # Compact delivery at BOTH 4096B (10 routine cards — Codex R01 exact probe!) and 16384B
                # (120 routine cards + 8 routine claims forcing real 16KB pagination) preserves decision_delta,
                # pinned_handoff_header, BOTH competing hypothesis identities (H1 & H2), omitted counts, and full_brief_ref!
                for cap_bytes, n_cards, extra_claims in ((4096, 10, 0), (16384, 120, 8)):
                    with self.subTest(compact_limit=cap_bytes):
                        stress_brief = dict(
                            brief2,
                            scientific_assessments=[
                                {"claim_binding_id": f"cb_{i:04}", "status": "VERIFIED", "metric_id": "calibration", "value": str(i)}
                                for i in range(n_cards)
                            ],
                        )
                        if extra_claims:
                            stress_brief = dict(
                                stress_brief,
                                claims=[
                                    {"claim_revision_id": f"crev_routine_{i}", "statement": f"Routine calibration note #{i}.", "level": "preliminary"}
                                    for i in range(extra_claims)
                                ],
                            )
                            stress_brief.pop("pinned_handoff_header", None)
                            v62_lead.attach_pinned_handoff_header(s.conn, stress_brief, stress_brief["trigger"]["through_cursor"])
                        _, compact_c = v62_lead.deliver(s.conn, stress_brief, limit=cap_bytes)
                        self.assertLessEqual(
                            v62_lead._size(compact_c) + len(v6_native.PREFIX.encode("utf-8")), cap_bytes
                        )
                        self.assertIn("full_brief_ref", compact_c)
                        self.assertIn("decision_delta", compact_c)
                        self.assertIn("pinned_handoff_header", compact_c)
                        ph_ids = {
                            h.get("branch_id") or h.get("id")
                            for h in (compact_c["pinned_handoff_header"].get("active_hypotheses") or ())
                            if isinstance(h, dict)
                        }
                        self.assertGreaterEqual(len(ph_ids), 2, compact_c["pinned_handoff_header"])
                        raw_ph = json.dumps(compact_c["pinned_handoff_header"])
                        self.assertIn(b_h1, raw_ph)
                        self.assertIn(b_h2, raw_ph)
                        if extra_claims:
                            self.assertGreater(compact_c["pinned_handoff_header"].get("omitted_hypotheses_count", 0), 0)

                # Adopt T2 -> when no new events arrive afterwards, delta has zero actionable changes!
                s.call(
                    lead2,
                    v6_native.DECIDE,
                    {"decision": {"rationale": "Acknowledge calibration refuting H1.", "evidence_refs": [obs1], "ops": []}},
                    "t2-adopt",
                )
                latest_cursor = s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0]
                quiet_snap = {**brief2, "trigger": {"since_cursor": latest_cursor, "through_cursor": latest_cursor, "changes": []}}
                d_quiet = v62_rounds.decision_delta(quiet_snap, since_cursor=latest_cursor)
                self.assertFalse(d_quiet["summary"]["has_actionable_delta"])
                self.assertEqual(d_quiet["generative_offers"], [])

                # Real event-path ordinary reassessment (critical_counterevidence=False, direction="supported")
                # + real flag_counterevidence dedupe + goal_version=2 reopen isolation!
                with store.transaction(s.conn):
                    store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="v62.claim.reassessed",
                        actor="GX",
                        subject_kind="hypothesis",
                        subject_id=b_h2,
                        payload={
                            "scope": "run",
                            "goal_version": 1,
                            "claim_ref": f"{b_h2}@2",
                            "claim_revision_id": f"{b_h2}@2",
                            "before": "preliminary",
                            "after": "corroborated",
                            "direction": "supported",
                            "critical_counterevidence": False,
                            "evidence_refs": [obs1],
                        },
                    )
                obs_ord = ArtifactService(s.conn).put(
                    run_id=s.run_id, content='{"flow_check": 1}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(s.conn, s.run_id, obs_ord, source="flow-reading-2")
                lead3 = s.next_actor("run")
                brief3 = s.brief(lead3)
                dd3 = brief3.get("decision_delta") or {}
                self.assertFalse(dd3["summary"]["critical_counterevidence_observed"], dd3)
                re_items = [it for it in dd3.get("changed_items") or () if it.get("kind") == "claim_reassessed"]
                self.assertEqual(len(re_items), 1, dd3)
                self.assertEqual(re_items[0]["direction"], "supported")
                self.assertEqual(re_items[0]["evidence_refs"], [obs1])
                # Flagging real counterevidence via v62_reports.flag_counterevidence deduplicates to 1 item!
                s.call(
                    lead3,
                    v6_native.DECIDE,
                    {"decision": {"rationale": "Acknowledge corroborated flow reading.", "evidence_refs": [obs_ord], "ops": []}},
                    "t3-adopt",
                )
                from gx_core.p0 import v62_reports
                parent_root = s.roots._binding(lead3.thread)
                long_cjk_summary = "两站校时结果出现显著偏差，暂不能排除同步漂移。" * 20
                with store.transaction(s.conn):
                    flag_res = v62_reports.flag_counterevidence(
                        s.conn,
                        run_id=s.run_id,
                        actor_thread_id=lead3.thread,
                        actor_kind="root",
                        parent_root=parent_root,
                        parent_turn_id=lead3.turn,
                        call_id="flag-ce-1",
                        args={
                            "summary": long_cjk_summary,
                            "source_refs": [obs_ord],
                            "affected_object": b_h2,
                        },
                    )
                lead4 = s.next_actor("run")
                brief4 = s.brief(lead4)
                self.assertEqual(brief4["decision_delta"]["summary"]["counterevidence_count"], 1)
                # Codex R02 Blocker 2 long-summary 4096B probe: even with a ~1.38KB CJK counterevidence summary,
                # compact 4096B delivery MUST preserve decision_delta (with counterevidence identity + change count),
                # pinned_handoff_header (with BOTH H1 & H2), and full_brief_ref!
                full4_4k, compact4_4k = v62_lead.deliver(s.conn, brief4, limit=4096)
                self.assertLessEqual(
                    v62_lead._size(compact4_4k) + len(v6_native.PREFIX.encode("utf-8")), 4096
                )
                self.assertIn("full_brief_ref", compact4_4k)
                self.assertIn("decision_delta", compact4_4k)
                self.assertIn("pinned_handoff_header", compact4_4k)
                raw_dd4 = json.dumps(compact4_4k["decision_delta"])
                self.assertTrue(
                    flag_res["flag_ref"] in raw_dd4 or flag_res["fingerprint"] in raw_dd4,
                    compact4_4k["decision_delta"],
                )
                raw_ph4 = json.dumps(compact4_4k["pinned_handoff_header"])
                self.assertIn(b_h1, raw_ph4)
                self.assertIn(b_h2, raw_ph4)
                # And when the long correction is UNDELIVERED, deliver(4096) ALSO either delivers it verbatim
                # or records its fingerprint in full["oversized_corrections"] for automatic turn/steer delivery!
                brief4_undeliv = dict(
                    brief4,
                    substantive_counterevidence=[
                        {**brief4["substantive_counterevidence"][0], "fingerprint": "fp_undeliv_long_ce", "version": 999999}
                    ],
                )
                full4_u, compact4_u = v62_lead.deliver(s.conn, brief4_undeliv, limit=4096)
                self.assertTrue(
                    compact4_u.get("substantive_counterevidence")
                    or "fp_undeliv_long_ce" in (full4_u.get("oversized_corrections") or ()),
                    (compact4_u.keys(), full4_u.get("oversized_corrections")),
                )

                # Real Goal reopen (goal_version=2) via GoalVersions().change_goal: old v1 counterevidence
                # MUST NOT bleed into v2's decision_delta!
                from acceptance.v621.test_goal_versions import GoalVersions
                GoalVersions().change_goal(s)
                lead_v2 = s.next_actor("run")
                brief_v2 = s.brief(lead_v2)
                self.assertEqual(brief_v2["goal_version"], 2)
                dd_v2 = brief_v2.get("decision_delta") or {}
                self.assertEqual((dd_v2.get("summary") or {}).get("counterevidence_count", 0), 0)

    def test_05_join_question_id_stability_cjk_safe_recipe_save_and_auto_adopt_closeout(self):
        """Codex R02/R03 + Claude R02/R03: Join stable question_id survives intent rename & duplicate title,
        macro recipe save resolves intent_/q_ BEFORE CJK-safe leak check, and target-run auto-adopt keeps
        stable research_closeout material attribution under duplicate-title intents."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "join_recipe_id"
            note = Path(tmp) / "readings.md"
            note.write_text("# Readings\nPeak lag = 12.4 s across two stations.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                # Open an explicit research_intent and a module feeding a Join.
                d_int = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open research intent for lag cause.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [{"op": "open_intent", "intent": "local:lag_cause", "question": "Explain peak lag cause"}],
                        }
                    },
                    "open-intent-1",
                )
                intent_id = d_int["aliases"]["local:lag_cause"]
                # Wake T2 so Lead owns a fresh decision turn whose frozen brief contains intent_id.
                obs_wake = ArtifactService(s.conn).put(
                    run_id=s.run_id, content='{"status": "ready"}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(s.conn, s.run_id, obs_wake, source="trigger-t2")
                lead_t2 = s.next_actor("run")

                # Open a real catalog module (data_inventory@3) so macro recipe capture can save it cleanly!
                mod = s.call(
                    lead_t2,
                    "gx_open_module",
                    {
                        "module_id": "data_inventory",
                        "question": "Inventory station peak lag data.",
                        "expected_output": "Sourced lag inventory.",
                        "input_refs": [s.materials[0]],
                        "operation_key": "mod-inv-1",
                    },
                    "open-mod-1",
                )
                mid = mod["module_instance_id"]

                # Register Join passing intent_id in the existing frozen `question` slot!
                join_spec = {
                    "key": "lag-join",
                    "question": intent_id,
                    "mode": "all",
                    "ports": [
                        {
                            "slot": "inv",
                            "required": True,
                            "alternatives": [{"module_instance_id": mid, "output_name": "report"}],
                        }
                    ],
                }
                joined = s.call(lead_t2, "gx_watch_join", join_spec, "watch-join-1")
                self.assertEqual(joined["question_binding"]["question_id"], intent_id)
                self.assertEqual(joined["question_binding"]["binding_mode"], "explicit_id")
                self.assertEqual(joined["question_binding"]["question"], "Explain peak lag cause")

                # Idempotent retry on identical spec returns the same revision without emitting a second event.
                reg_count_before = s.conn.execute(
                    "SELECT COUNT(*) FROM events WHERE subject_kind='research_join' AND subject_id=? AND kind=?",
                    (s.run_id, research_joins.REGISTERED),
                ).fetchone()[0]
                joined_retry = research_joins.register(s.conn, s.run_id, join_spec)
                reg_count_after = s.conn.execute(
                    "SELECT COUNT(*) FROM events WHERE subject_kind='research_join' AND subject_id=? AND kind=?",
                    (s.run_id, research_joins.REGISTERED),
                ).fetchone()[0]
                self.assertEqual(reg_count_after, reg_count_before)
                self.assertEqual(joined_retry["question_binding"]["question_id"], intent_id)

                # Explicit revision-2 update re-resolves question_binding cleanly.
                rev2 = research_joins.register(
                    s.conn,
                    s.run_id,
                    {**join_spec, "revision": 2, "question": "Fresh standalone join question"},
                )
                self.assertEqual(rev2["revision"], 2)
                self.assertEqual(rev2["question_binding"]["binding_mode"], "join_key")
                self.assertEqual(rev2["question_binding"]["question"], "Fresh standalone join question")
                self.assertEqual(
                    rev2["question_binding"]["question_id"],
                    research_questions.join_question_id(s.run_id, 1, "lag-join"),
                )
                # Re-register revision-3 back to intent_id so the remainder of the test exercises intent_id binding.
                rev3 = research_joins.register(s.conn, s.run_id, {**join_spec, "revision": 3})
                self.assertEqual(rev3["revision"], 3)
                self.assertEqual(rev3["question_binding"]["question_id"], intent_id)
                self.assertEqual(rev3["question_binding"]["binding_mode"], "explicit_id")

                # Codex R01 Blocker 3A: Passing an existing visible Join's q_<32hex> into another Join
                # MUST pin that exact q_<32hex> with its display title (NOT mint a new q or leak raw ID as title)!
                base_join = s.call(
                    lead_t2,
                    "gx_watch_join",
                    {
                        "key": "base-time",
                        "question": "Source time?",
                        "mode": "all",
                        "ports": [{"slot": "inv", "required": True, "alternatives": [{"module_instance_id": mid, "output_name": "report"}]}],
                    },
                    "watch-base-join",
                )
                base_qid = base_join["question_binding"]["question_id"]
                self.assertEqual(base_join["question_binding"]["question"], "Source time?")
                derived_join = s.call(
                    lead_t2,
                    "gx_watch_join",
                    {
                        "key": "derived-time",
                        "question": base_qid,
                        "mode": "all",
                        "ports": [{"slot": "inv", "required": True, "alternatives": [{"module_instance_id": mid, "output_name": "report"}]}],
                    },
                    "watch-derived-join",
                )
                self.assertEqual(derived_join["question_binding"]["question_id"], base_qid)
                self.assertEqual(derived_join["question_binding"]["question"], "Source time?")
                self.assertEqual(derived_join["question_binding"]["binding_mode"], "explicit_id")

                # Commit lead_t2 decision so lead2 wakes cleanly after module report + Join settlement.
                s.call(
                    lead_t2,
                    v6_native.DECIDE,
                    {"decision": {"rationale": "Wait for inventory join.", "evidence_refs": [obs_wake], "ops": []}},
                    "t2-wait",
                )

                # Complete module so Joins settle SATISFIED via real tick -> attach -> decision_delta!
                worker = s.bind(mod["task_id"])
                s.call(worker, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "w-read")
                rep = s.report(worker, s.materials[0], key="w-rep")
                research_joins.tick(s.conn, s.run_id)

                lead2 = s.next_actor("run")
                brief2 = s.brief(lead2)
                # Codex R02 Blocker 1 real-path assertion: all 3 SATISFIED joins in brief2 MUST appear as
                # join_ready (state='SATISFIED'), NEVER downgraded to join_registered!
                dd_b2_joins = [it for it in brief2["decision_delta"]["changed_items"] if it.get("kind") == "join_ready"]
                self.assertEqual({it["join_key"] for it in dd_b2_joins}, {"lag-join", "base-time", "derived-time"})
                self.assertTrue(all(it["join_state"] == "SATISFIED" for it in dd_b2_joins), dd_b2_joins)
                # Even if a second duplicate-title intent is added OR the intent wording is renamed,
                # Questions + research_closeout._collect MUST keep attributing required port to intent_id!
                mutated_brief = {
                    **brief2,
                    "research_intents": [
                        {"intent": intent_id, "question": "Explain peak lag cause (renamed wording)"},
                        {"intent": "intent_" + "b" * 32, "question": "Explain peak lag cause"},
                        {"intent": "intent_" + "c" * 32, "question": "Explain peak lag cause (renamed wording)"},
                    ],
                }
                q_idx = research_questions.Questions(mutated_brief)
                self.assertEqual(q_idx.joins["lag-join"], intent_id)
                self.assertEqual(q_idx.labels[intent_id], "Explain peak lag cause (renamed wording)")
                inputs_doc = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])
                _, collected = research_closeout._collect(
                    s.conn, mutated_brief, set(mutated_brief["evidence_refs"]),
                    inputs_doc["files"], inputs_doc["inputs"]["p0_spec"],
                )
                join_items = [it for it in collected if it.get("linked_by") == "join:lag-join"]
                self.assertEqual(len(join_items), 1)
                self.assertEqual(join_items[0]["question_id"], intent_id)
                self.assertEqual(join_items[0]["ref"], rep["report_ref"])

                # CJK-safe anti-leak guard catches adjacent CJK + unresolved intent_/q_ IDs,
                # while NEVER rejecting ordinary English tokens like q_calibrationcontrol!
                unresolved_intent = "intent_" + "f" * 32
                for leaked in (
                    f"对比{unresolved_intent}结果",
                    "比较q_0123456789abcdef0123456789abcdef差异",
                    f"compare {unresolved_intent} now",
                ):
                    with self.assertRaises(SchemaInvalid):
                        v6_macro_recipes._question(leaked, "join question")
                self.assertEqual(
                    v6_macro_recipes._question("Compare q_calibrationcontrol baseline", "join question"),
                    "Compare q_calibrationcontrol baseline",
                )
                # Embedded known intent_id inside CJK prose is substituted cleanly BEFORE leak guard!
                self.assertEqual(
                    v6_macro_recipes._question(f"比较{intent_id}的证据", "join question", question_labels={intent_id: "Explain peak lag cause"}),
                    "比较Explain peak lag cause的证据",
                )

                # Saving macro recipe from the Join whose spec["question"] == intent_id AND with an embedded
                # CJK module question f"比较{intent_id}的证据" MUST SUCCEED cleanly (zero Red Line #2 restriction!)
                saved = s.call(
                    lead2,
                    "gx_save_recipe",
                    {
                        "recipe_id": "station-lag-macro",
                        "version": "1",
                        "title": "Station lag inventory macro",
                        "nodes": [],
                        "inputs": [{"name": "readings", "artifact_ref": s.materials[0]}],
                        "id_alignment": "station",
                        "units": "seconds",
                        "missing_values": "unresolved",
                        "macro": {
                            "join_key": "lag-join",
                            "modules": [
                                {
                                    "slot": "inv",
                                    "module_instance_id": mid,
                                    "question": f"比较{intent_id}的证据 (q_calibrationcontrol)",
                                    "expected_delivery": "Sourced lag inventory.",
                                }
                            ],
                        },
                    },
                    "save-macro-1",
                )
                saved_def = json.loads(
                    s.conn.execute(
                        "SELECT definition_json FROM v6_saved_recipes WHERE reference=?",
                        (saved["reference"],),
                    ).fetchone()[0]
                )
                self.assertEqual(saved_def["macro"]["decision_point"]["question"], "Explain peak lag cause")
                self.assertEqual(
                    saved_def["macro"]["modules"][0]["question"],
                    "比较Explain peak lag cause的证据 (q_calibrationcontrol)",
                )
                self.assertNotIn(intent_id, json.dumps(saved_def))

                # Codex R02 Blocker 3: Cross-run target attribution under 0, 1, AND 2 same-title intents!
                # Ported recipe prose MUST NEVER silently hijack a target-run intent by title coincidence —
                # BOTH auto-adopt (`recipe_instances.prepare` / `gx_instantiate_recipe(adopt=True)`) and manual
                # preview (`resolve_join_question_binding` on `recipe-...`) derive deterministic local
                # `join_question_id(target_run_id, gv, key)` across 0/1/2 same-title intents, while an explicit
                # target intent ID STILL binds cleanly (`explicit_id`)!
                from gx_core.p0 import recipe_archive
                exported_manifest = recipe_archive.export(s.conn, saved["reference"])

                for target_same_title_count in (0, 1, 2):
                    with self.subTest(target_same_title_count=target_same_title_count):
                        t_work = Path(tmp) / f"target_run_{target_same_title_count}"
                        with ResearchStudy(
                            t_work,
                            spec_updates={
                                "research_effort": "medium",
                                "input_files": [{"path": str(note), "role": "material"}],
                            },
                        ) as ts:
                            recipe_archive.install(ts.conn, exported_manifest, exported_manifest["sha256"])
                            ops = [
                                {
                                    "op": "open_intent",
                                    "intent": f"local:tgt_{i}",
                                    "question": "Explain peak lag cause",
                                }
                                for i in range(target_same_title_count)
                            ]
                            d_t = ts.call(
                                ts.lead,
                                v6_native.DECIDE,
                                {"decision": {"rationale": "Prepare target turn after recipe install.", "evidence_refs": [ts.materials[0]], "ops": ops}},
                                "open-tgt-intents",
                            )
                            target_intent_ids = [d_t["aliases"][f"local:tgt_{i}"] for i in range(target_same_title_count)]
                            obs_t = ArtifactService(ts.conn).put(
                                run_id=ts.run_id, content='{"ok": true}', kind="observation",
                                media_type="application/json", put_by="test", origin="INGEST",
                            ).artifact_ref
                            v6_goal.record_observation(ts.conn, ts.run_id, obs_t, source="tgt-obs")
                            t_lead = ts.next_actor("run")

                            inst_args = {
                                "recipe": saved["reference"],
                                "digest": saved["digest"],
                                "prefix": "station2",
                                "branch": "local:target_b",
                                "inputs": {"readings": ts.materials[0]},
                                "adopt": True,
                            }
                            adopted_ans = ts.call(t_lead, "gx_instantiate_recipe", inst_args, "adopt-1")
                            adopted_key = adopted_ans["instance_key"]
                            expected_local_qid = research_questions.join_question_id(ts.run_id, 1, adopted_key)

                            # 1) Auto-adopted Join registered in target DB has deterministic local q_id (NEVER unique_title hijack!)
                            reg_row = research_joins.lookup(ts.conn, ts.run_id, adopted_key)
                            self.assertIsNotNone(reg_row)
                            self.assertEqual(reg_row["question_binding"]["question_id"], expected_local_qid)
                            self.assertEqual(reg_row["question_binding"]["binding_mode"], "join_key")
                            self.assertEqual(reg_row["question_binding"]["question"], "Explain peak lag cause")

                            # 2) Manual preview resolver produces the EXACT SAME binding!
                            t_goal = ts.conn.execute("SELECT goal_version,status,goal FROM v6_goals WHERE run_id=?", (ts.run_id,)).fetchone()
                            t_snap = research_joins._registration_snapshot(ts.conn, ts.run_id, t_goal, None)
                            manual_bind = research_questions.resolve_join_question_binding(
                                t_snap, key=adopted_key, label="Explain peak lag cause",
                            )
                            self.assertEqual(manual_bind, reg_row["question_binding"])

                            # 3) Explicit target-run intent ID STILL binds cleanly when caller explicitly chooses it!
                            if target_intent_ids:
                                exp_bind = research_questions.resolve_join_question_binding(
                                    t_snap, key=adopted_key, label=target_intent_ids[0],
                                )
                                self.assertEqual(exp_bind["binding_mode"], "explicit_id")
                                self.assertEqual(exp_bind["question_id"], target_intent_ids[0])

                            # 4) Idempotent retry reuses exact registration without duplicating events.
                            c_before = ts.conn.execute(
                                "SELECT COUNT(*) FROM events WHERE subject_kind='research_join' AND subject_id=? AND kind=?",
                                (ts.run_id, research_joins.REGISTERED),
                            ).fetchone()[0]
                            ts.call(t_lead, "gx_instantiate_recipe", inst_args, "adopt-retry")
                            c_after = ts.conn.execute(
                                "SELECT COUNT(*) FROM events WHERE subject_kind='research_join' AND subject_id=? AND kind=?",
                                (ts.run_id, research_joins.REGISTERED),
                            ).fetchone()[0]
                            self.assertEqual(c_after, c_before)

                            # 5) Real target closeout material attribution under real SATISFIED state!
                            t_inputs_doc = json.loads(ts.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (ts.run_id,)).fetchone()[0])
                            t_brief = {
                                **t_snap,
                                "scope": "run",
                                "evidence_refs": [ts.materials[0]],
                                "research_joins": [
                                    {
                                        "key": adopted_key,
                                        "question": reg_row["spec"]["question"],
                                        "question_id": expected_local_qid,
                                        "question_display": "Explain peak lag cause",
                                        "state": "SATISFIED",
                                        "outcome": {
                                            "state": "SATISFIED",
                                            "ports": [{"slot": "inv", "required": True, "counted_artifact_ref": ts.materials[0]}],
                                        },
                                    }
                                ],
                            }
                            _, t_items = research_closeout._collect(
                                ts.conn, t_brief, set(t_brief["evidence_refs"]),
                                t_inputs_doc["files"], t_inputs_doc["inputs"]["p0_spec"],
                            )
                            t_join = [it for it in t_items if it.get("linked_by") == "join:" + adopted_key]
                            self.assertEqual(len(t_join), 1)
                            self.assertEqual(t_join[0]["question_id"], expected_local_qid)
                            self.assertEqual(t_join[0]["question"], "Explain peak lag cause")


if __name__ == "__main__":
    unittest.main()
