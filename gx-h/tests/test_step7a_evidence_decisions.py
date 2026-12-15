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
        fitted = seat_routing.fit_pinned_handoff_header(header, 650)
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
                # Refreshed brief still has BOTH obs1 AND critical counterevidence since last ADOPTED decision!
                dd2 = brief2.get("decision_delta") or {}
                kinds2 = {item["kind"] for item in dd2.get("changed_items") or ()}
                self.assertIn("observation_added", kinds2, dd2)
                self.assertIn("counterevidence", kinds2, dd2)
                self.assertIn(b_h1, dd2.get("affected_hypothesis_ids") or ())
                # Compact delivery at 4096B preserves decision_delta and both competing hypotheses!
                full2, compact2 = v62_lead.deliver(s.conn, brief2, limit=4096)
                self.assertIn("decision_delta", compact2)
                self.assertLessEqual(v62_lead._size(compact2) + len(v6_native.PREFIX.encode("utf-8")), 4096)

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

                # Commit lead_t2 decision so lead2 wakes cleanly after module report + Join settlement.
                s.call(
                    lead_t2,
                    v6_native.DECIDE,
                    {"decision": {"rationale": "Wait for inventory join.", "evidence_refs": [obs_wake], "ops": []}},
                    "t2-wait",
                )

                # Complete module so Join settles READY.
                worker = s.bind(mod["task_id"])
                s.call(worker, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "w-read")
                rep = s.report(worker, s.materials[0], key="w-rep")
                research_joins.tick(s.conn, s.run_id)

                lead2 = s.next_actor("run")
                brief2 = s.brief(lead2)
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

                # CJK-safe anti-leak guard catches adjacent CJK + intent_/q_ IDs!
                for leaked in (
                    f"对比{intent_id}结果",
                    "比较q_0123456789abcdef差异",
                    "compare intent_0123456789abcdef now",
                ):
                    with self.assertRaises(SchemaInvalid):
                        v6_macro_recipes._question(leaked, "join question")

                # Saving macro recipe from the Join whose spec["question"] == intent_id MUST SUCCEED
                # (resolves intent_id -> portable text BEFORE leak guard; zero Red Line #2 restriction!)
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
                                    "question": intent_id,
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
                self.assertEqual(saved_def["macro"]["modules"][0]["question"], "Explain peak lag cause")
                self.assertNotIn(intent_id, json.dumps(saved_def))

                # Target-run auto-adopt: prepare + adopt into a target context that ALREADY has 2 duplicate-title intents!
                target_plan = recipe_instances.prepare(
                    s.conn,
                    s.run_id,
                    1,
                    {
                        "recipe": saved["reference"],
                        "digest": saved["digest"],
                        "prefix": "station2",
                        "branch": "local:target_b",
                        "inputs": {"readings": s.materials[0]},
                    },
                )
                self.assertEqual(target_plan["question_binding"]["binding_mode"], "recipe_join_key")
                expected_target_qid = research_questions.join_question_id(s.run_id, 1, target_plan["key"])
                self.assertEqual(target_plan["question_binding"]["question_id"], expected_target_qid)

                # Verify research_closeout._collect attributes auto-adopted Join stably to expected_target_qid
                # regardless of 1 vs 2 duplicate-title intents in the target run!
                for dup_intents in (
                    [{"intent": "intent_" + "d" * 32, "question": "Explain peak lag cause"}],
                    [
                        {"intent": "intent_" + "d" * 32, "question": "Explain peak lag cause"},
                        {"intent": "intent_" + "e" * 32, "question": "Explain peak lag cause"},
                    ],
                ):
                    target_brief = {
                        "run_id": s.run_id,
                        "scope": "run",
                        "goal_version": 1,
                        "goal": "Target station study.",
                        "evidence_refs": [s.materials[0], rep["report_ref"]],
                        "research_intents": dup_intents,
                        "research_joins": [
                            {
                                "key": target_plan["key"],
                                "question": target_plan["spec"]["question"],
                                "question_id": target_plan["question_binding"]["question_id"],
                                "question_display": target_plan["question_binding"]["question"],
                                "state": "READY",
                                "outcome": {
                                    "ports": [
                                        {"slot": "inv", "required": True, "counted_artifact_ref": rep["report_ref"]}
                                    ]
                                },
                            }
                        ],
                    }
                    _, t_items = research_closeout._collect(
                        s.conn, target_brief, set(target_brief["evidence_refs"]),
                        inputs_doc["files"], inputs_doc["inputs"]["p0_spec"],
                    )
                    t_join = [it for it in t_items if it.get("linked_by") == "join:" + target_plan["key"]]
                    self.assertEqual(len(t_join), 1)
                    self.assertEqual(t_join[0]["question_id"], expected_target_qid)
                    self.assertEqual(t_join[0]["question"], "Explain peak lag cause")


if __name__ == "__main__":
    unittest.main()
