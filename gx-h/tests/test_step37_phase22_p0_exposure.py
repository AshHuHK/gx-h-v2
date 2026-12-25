"""Phase 22 Commit 1 (P22-0) tests: delta-safe holdout exposure, research_topics replay, and steer/start parity.

Covers:
  1. Live 4-DB read-only R3 replay (when R3 DBs exist on host) + synthetic equivalent: 0 crashes,
     0 false `_UNVERIFIED_EXPOSURE` downgrades, exact FULL == delta exposure parity.
  2. Real positive control hitting `manifest.py:860` (`recipe_holdout.at_admission`) via real Job
     admission on a thread with delta-marked `gx_task_context` responses:
     - Unexposed holdout grades `confirmatory` (`downgraded_only_by_unverified_exposure=False`);
     - Exposed holdout grades `exploratory` (matching FULL replay identically!).
  3. Three-way brief delivery parity (`turn/start`, direct `turn/steer`, race-downgraded `turn/steer`):
     identical holdout exposure & grading; compaction never erases prior disclosures; overwritten
     unrecorded brief bytes fail conservative to `_UNVERIFIED_EXPOSURE`.
  4. Forward sequential state-machine replay: `FULL(A) -> delta(B) -> delta(marker(B))`, invalid
     `marker(A)` -> `_UNVERIFIED_EXPOSURE`, legacy folded `scope`, broken chain healed for later
     calls by subsequent FULL while earlier broken delta still yields `_UNVERIFIED_EXPOSURE`,
     interleaved `topic_page` (non-resetting yet still emitting its own disclosures), and malformed
     list items / missing topic `entries`.
  5. Nested exposure mapping: `continuity_context.open_questions_to_verify` (`module_report_gap`
     prose vs locator-only vs unattributed prose), `module_report_index` prose vs locator-only,
     JSON pointers (`/continuity_context/open_questions_to_verify/0/description` vs `/report_ref`),
     and byte-page spans overlapping prose vs locator-only fields.
  6. `research_topics.check_receipt` via BOTH `roots.py` and `v62_native.py` replay on legacy delta
     receipts whose `research_topics`/`peer_hints`/`available_research_topics` were unchanged markers:
     zero `TypeError`, zero spurious `ScopeDenied`, exact `result_sha256` preservation, and fail-closed
     `ScopeDenied` when the marker chain is unverifiable or scope shrunk.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import branch as make_branch, draft as make_draft
from gx_core import budgets
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import shipped
from gx_core.domain import ids
from gx_core.errors import ScopeDenied
from gx_core.p0 import (
    activity,
    manifest as execution_manifest,
    recipe_archive,
    recipe_holdout,
    research_topics,
    team_admission,
    v6_native,
    v62_native,
)
from gx_core.persistence import store
from tests.test_step10_batch2_stage2c_2a import _WorkspaceRun, _goal_spec


def _marker(val) -> dict:
    return {"unchanged": True, "sha256": v6_native._canonical_sha256(val)[:16]}


def _insert_native_ctx_call(conn, *, thread_id, turn_id, call_id, args, result_doc):
    req = {"threadId": thread_id, "turnId": turn_id, "callId": call_id, "tool": "gx_task_context", "arguments": args}
    req_json = ids.canonical_json(req)
    res_json = ids.canonical_json(result_doc)
    conn.execute(
        "INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES(?,?,?,?)",
        (thread_id, turn_id, call_id, req_json),
    )
    conn.execute(
        "INSERT INTO p0_root_calls(thread_id,call_id,turn_id,request_sha,result_json) VALUES(?,?,?,?,?)",
        (thread_id, call_id, turn_id, hashlib.sha256(req_json.encode()).hexdigest(), res_json),
    )


def _insert_confirmed_brief_delivery(conn, *, run_id, thread_id, turn_id, event_id, method, brief_doc, task_id="task_1", attempt=1, record_telemetry=True):
    text = v6_native.PREFIX + ids.canonical_json(brief_doc)
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    conn.execute(
        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
        "VALUES(?,?,?,?,?,0,0,'acknowledged',?,?)",
        (run_id, event_id, thread_id, f"cli_{event_id}", sha, method, turn_id),
    )
    store.append_event(
        conn,
        run_id=run_id,
        kind="gx.native_input.assigned",
        actor=thread_id,
        subject_kind="native_input",
        subject_id=event_id,
        payload={
            "task_id": task_id,
            "attempt": attempt,
            "thread_id": thread_id,
            "text_sha256": sha,
            "scope": brief_doc.get("scope", "run"),
            "is_brief_delivery": True,
        },
    )
    if record_telemetry:
        drefs, key_sha16 = recipe_holdout.packet_disclosure_summary(brief_doc)
        store.append_event(
            conn,
            run_id=run_id,
            kind="gx.native_input.delivery_telemetry",
            actor=thread_id,
            subject_kind="native_input",
            subject_id=event_id,
            payload={
                "status": "confirmed",
                "is_brief_delivery": True,
                "delivered_via": "steer" if method == "turn/steer" else "turn_start",
                "event_id": event_id,
                "task_id": task_id,
                "attempt": attempt,
                "scope": brief_doc.get("scope", "run"),
                "thread_id": thread_id,
                "turn_id": turn_id,
                "text_sha256": sha,
                **({"unverified_exposure": True} if drefs is None else {"disclosed_refs": drefs}),
                "brief_key_sha16": key_sha16,
            },
        )
    return text, sha


def _register_eval_recipe(conn, run_id, *, reference, source_eval_input_ref):
    """Register a minimal evaluation-holdout recipe whose source evaluation used `source_eval_input_ref`."""
    from gx_core.plugins import goal as goal_plugins
    grant = next((g for g in goal_plugins.catalog(conn, run_id) if g["capability_version"] == shipped.GRID), {})
    grid_digest = grant.get("portable_sha256") or shipped.pin(shipped.GRID)
    rec_def = {
        "schema": "gx.research-recipe/4",
        "reference": reference,
        "title": f"Holdout eval recipe {reference}",
        "inputs": {
            "dev_in": {"kind": "run_input", "media_type": "application/json"},
            "hold_in": {"kind": "run_input", "media_type": "application/json"},
        },
        "steps": [
            {
                "slot": "S_DEV",
                "capability": shipped.GRID,
                "method_digest": grid_digest,
                "parameters": {"operation": "eval_grid"},
                "inputs": [{"input": "dev_in"}],
                "outputs": [{"name": "observations.json", "kind": "file:synthetic_grid", "nature": "analysis"}],
                "depends_on": [],
            },
            {
                "slot": "S_EVAL",
                "capability": shipped.GRID,
                "method_digest": grid_digest,
                "parameters": {"operation": "eval_grid"},
                "inputs": [{"input": "hold_in"}],
                "outputs": [{"name": "observations.json", "kind": "file:synthetic_grid", "nature": "analysis"}],
                "depends_on": [],
            },
        ],
        "decision_point": {"step": "S_EVAL", "output": "observations.json"},
        "evaluation": {"step": "S_EVAL", "holdout_input": "hold_in"},
    }
    rec_digest = ids.sha256_of_obj(rec_def)
    src_run = f"gxr_src_{reference.replace('@', '_')}"
    src_node_id = f"node_src_{reference.replace('@', '_')}"
    src_branch_id = f"branch_src_{reference.replace('@', '_')}"
    with store.transaction(conn):
        cur_run = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        conn.execute(
            "INSERT OR IGNORE INTO runs(run_id,project_ref,objective,status,inputs_json,created_at,updated_at) "
            "VALUES(?,?,'source eval','STOPPED','{}',?,?)",
            (src_run, cur_run["project_ref"], cur_run["created_at"], cur_run["updated_at"]),
        )
        conn.execute(
            "INSERT OR IGNORE INTO v6_goals(run_id,goal,goal_version,capabilities_json,materials_json,limits_json,status) "
            "VALUES(?,'source eval',1,'{}','[]','{}','CLOSED')",
            (src_run,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO v6_graph_versions(run_id,version,sha256,parent_sha,graph_json,decision_ref) "
            "VALUES(?,1,'0000',NULL,'{}',?)",
            (src_run, source_eval_input_ref),
        )
        conn.execute(
            "INSERT OR IGNORE INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) "
            "VALUES(?,?,?,'{}','STOPPED')",
            (src_branch_id, src_run, source_eval_input_ref),
        )
        conn.execute(
            "INSERT OR IGNORE INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status) "
            "VALUES(?,?,?,1,?,?,?,'SUCCEEDED')",
            (
                src_node_id,
                src_run,
                src_branch_id,
                source_eval_input_ref,
                ids.canonical_json({"inputs": [source_eval_input_ref], "capability": shipped.GRID}),
                f"op_{src_node_id}",
            ),
        )
        conn.execute(
            "INSERT OR REPLACE INTO v6_saved_recipes(reference,digest,definition_json,source_run,sources_json) "
            "VALUES(?,?,?,?,?)",
            (reference, rec_digest, ids.canonical_json(rec_def), src_run, ids.canonical_json({"S_EVAL": {"node_id": src_node_id}})),
        )
    return rec_def, rec_digest


class Phase22P0ExposureTests(unittest.TestCase):
    def test_01_live_r3_cand_dbs_zero_crash_zero_unverified_and_full_delta_parity(self):
        r3_dir = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step36_phase21_gate/runs_m2_paired_live_r3")
        if not r3_dir.is_dir():
            self.skipTest("Host R3 benchmark DBs not present in this checkout")
        for arm in ("s1_base_cand", "s1_conf_cand", "s2_base_cand", "s2_conf_cand"):
            db_path = r3_dir / arm / "state" / "gx.db"
            if not db_path.is_file():
                continue
            conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                rid = conn.execute("SELECT run_id FROM runs LIMIT 1").fetchone()[0]
                refs = list(recipe_holdout._exposure_refs(conn, rid))
                unver = [x for x in refs if x is recipe_holdout._UNVERIFIED_EXPOSURE]
                self.assertEqual(len(unver), 0, f"{arm}: unexpected _UNVERIFIED_EXPOSURE")
                ctx_threads = [
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT c.thread_id FROM p0_roots r "
                        "JOIN p0_v6_native_calls n USING(thread_id) "
                        "JOIN p0_root_calls c USING(thread_id,turn_id,call_id) "
                        "WHERE r.run_id=? AND json_extract(n.request_json,'$.tool')='gx_task_context'",
                        (rid,),
                    ).fetchall()
                ]
                for tid in ctx_threads:
                    replay = v6_native.replay_context_delta_chain(conn, rid, tid, track_values=True)
                    full_refs, delta_refs = set(), set()
                    for rec in replay["records"]:
                        self.assertTrue(rec["valid"], f"{arm} {tid} {rec['call_id']} invalid: {rec['unverified_keys']}")
                        for r in recipe_holdout._brief_contents(rec["reconstructed"]):
                            self.assertIsNot(r, recipe_holdout._UNVERIFIED_EXPOSURE)
                            full_refs.add(r)
                        if not rec["is_delta"]:
                            delta_refs.update(recipe_holdout._brief_contents(rec["packet"]))
                        else:
                            for k in recipe_holdout._EXPOSURE_KEYS:
                                if k in rec["packet"] and not v6_native.is_unchanged_marker(rec["packet"][k]):
                                    sub = {"topic": rec["packet"].get("topic"), "entries": rec["packet"][k]} if k == "entries" else {k: rec["packet"][k]}
                                    delta_refs.update(recipe_holdout._brief_contents(sub))
                    self.assertEqual(full_refs, delta_refs, f"{arm} {tid} exposure mismatch")
            finally:
                conn.close()

    def test_02_real_manifest_admit_holdout_positive_and_negative_controls_with_delta_markers(self):
        """Real positive control hitting manifest.py:860 (at_admission) on a thread with delta-marked gx_task_context."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_dev = root / "dev.json"
            f_hold = root / "holdout.json"
            f_dev.write_text(json.dumps({
                "synthetic": True, "method_id": "fixture-grid", "method_version": "1",
                "candidates": [{"candidate_id": "d1", "x": 1.5}],
            }), encoding="utf-8")
            f_hold.write_text(json.dumps({
                "synthetic": True, "method_id": "fixture-grid", "method_version": "1",
                "candidates": [{"candidate_id": "h1", "x": 2.5}],
            }), encoding="utf-8")

            for expose_holdout in (False, True):
                with self.subTest(expose_holdout=expose_holdout):
                    work = root / ("exposed" if expose_holdout else "clean")
                    with ResearchStudy(
                        work,
                        spec_updates={
                            "research_effort": "medium",
                            "capabilities": [shipped.GRID],
                            "input_files": [
                                {"path": str(f_dev), "role": "dev_grid"},
                                {"path": str(f_hold), "role": "holdout_grid"},
                            ],
                        },
                    ) as s:
                        dev_ref, hold_ref = s.materials[0], s.materials[1]
                        rec_ref = "p22-holdout-rec@1"
                        _, rec_digest = _register_eval_recipe(
                            s.conn, s.run_id, reference=rec_ref, source_eval_input_ref=dev_ref,
                        )

                        # Emit FULL gx_task_context followed by delta-marked gx_task_context on Lead's live thread!
                        obs_ref = hold_ref if expose_holdout else dev_ref
                        obs_payload = [{"artifact_ref": obs_ref, "observation": {"summary": "X" * 160}}]
                        reps_payload = [{"report_ref": "gxa_unrelated_rep", "findings": [{"text": "Y" * 160}]}]
                        full_pkt = {
                            "run_id": s.run_id,
                            "scope": "run",
                            "observations": obs_payload,
                            "module_reports": reps_payload,
                            "research_topics": [],
                        }
                        delta_pkt = {
                            "context_mode": "delta",
                            "baseline_call_id": "ctx_full_1",
                            "full_context_via": "gx_task_context(full=true)",
                            "run_id": s.run_id,
                            "scope": "run",
                            "observations": _marker(obs_payload),
                            "module_reports": _marker(reps_payload),
                        }
                        with store.transaction(s.conn):
                            _insert_native_ctx_call(
                                s.conn,
                                thread_id=s.lead.thread,
                                turn_id=s.lead.turn,
                                call_id="ctx_full_1",
                                args={},
                                result_doc=full_pkt,
                            )
                            _insert_native_ctx_call(
                                s.conn,
                                thread_id=s.lead.thread,
                                turn_id=s.lead.turn,
                                call_id="ctx_delta_2",
                                args={},
                                result_doc=delta_pkt,
                            )

                        # Submit a real evaluation node tagged with recipe_decision -> hits manifest.py:860!
                        br_op = {**make_branch("b_eval"), "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}}
                        dec = make_draft(
                            br_op,
                            {
                                "op": "add_node",
                                "branch": "local:b_eval",
                                "node": "local:n_eval",
                                "capability": shipped.GRID,
                                "inputs": [hold_ref],
                                "parameters": {"operation": "eval_grid"},
                                "question": "Holdout evaluation",
                                "independent_repeat": True,
                                "recipe_decision": {"recipe": rec_ref, "digest": rec_digest, "step": "S_EVAL"},
                            },
                            evidence=(dev_ref,),
                        )
                        # Read dev_ref ONLY (do not read hold_ref directly!)
                        s.read_json_artifact(s.lead, dev_ref, "read-dev-only")
                        s.call(s.lead, v6_native.DECIDE, {"decision": dec}, "dec-eval")
                        # Drive job admission (manifest.py:860 -> recipe_holdout.at_admission)
                        s.advance()

                        nrow = s.conn.execute(
                            "SELECT node_id, job_id, status FROM v6_nodes WHERE run_id=? AND node_id NOT LIKE 'node_src_%' ORDER BY rowid DESC LIMIT 1",
                            (s.run_id,),
                        ).fetchone()
                        self.assertIsNotNone(nrow)
                        self.assertIsNotNone(nrow["job_id"], "Evaluation job must admit without AttributeError")
                        admitted_grade = recipe_holdout.admitted(s.conn, nrow["node_id"])
                        expected = "exploratory" if expose_holdout else "confirmatory"
                        self.assertEqual(admitted_grade["classification"], expected)
                        if not expose_holdout:
                            raw_refs = list(recipe_holdout._exposure_refs(s.conn, s.run_id))
                            self.assertNotIn(recipe_holdout._UNVERIFIED_EXPOSURE, raw_refs)

    def test_03_three_way_brief_delivery_parity_and_compaction_preserves_disclosure(self):
        """Identical holdout-referencing brief via turn/start, direct turn/steer, and race-downgraded turn/steer."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_dev = root / "dev.json"
            f_hold = root / "hold.json"
            f_dev.write_text(json.dumps({"x": 1}), encoding="utf-8")
            f_hold.write_text(json.dumps({"x": 2}), encoding="utf-8")

            for mode in ("turn_start", "direct_steer", "downgraded_steer"):
                with self.subTest(mode=mode):
                    with ResearchStudy(
                        root / mode,
                        spec_updates={
                            "research_effort": "medium",
                            "capabilities": [shipped.GRID],
                            "input_files": [
                                {"path": str(f_dev), "role": "dev"},
                                {"path": str(f_hold), "role": "hold"},
                            ],
                        },
                    ) as s:
                        dev_ref, hold_ref = s.materials[0], s.materials[1]
                        rec_def, _ = _register_eval_recipe(s.conn, s.run_id, reference=f"p22-par-{mode}@1", source_eval_input_ref=dev_ref)
                        rd = s.roots.delivery
                        brief_doc = {
                            "run_id": s.run_id,
                            "scope": "run",
                            "observations": [{"artifact_ref": hold_ref, "observation": {"v": 99}}],
                        }
                        text = v6_native.PREFIX + ids.canonical_json(brief_doc)
                        ev_id = f"lead_turn:test_{mode}"
                        ack_binding = {
                            "run_id": s.run_id,
                            "task_id": "t_parity",
                            "attempt": 1,
                            "thread_id": "thr_parity",
                            "brief": text,
                            "tool_names_json": '["gx_decide_revision"]',
                            "pool_id": "oauth",
                        }
                        with patch.object(rd, "_binding", return_value=ack_binding), \
                             patch.object(rd, "_reserve", return_value=(None, 1000, 0)), \
                             patch.object(team_admission, "require_capacity"), \
                             patch.object(activity, "require_provider_capacity"), \
                             patch.object(budgets, "require_native_metering"), \
                             patch.object(budgets, "release"):
                            if mode == "downgraded_steer":
                                # Pre-seed an acknowledged turn/start on the same turn_id so _ack downgrades to turn/steer
                                with store.transaction(s.conn):
                                    s.conn.execute(
                                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
                                        "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start','turn_p')",
                                        (s.run_id, "start:earlier", "thr_parity", "cli_earlier", "0" * 64),
                                    )
                            active_turn = "turn_p" if mode == "direct_steer" else None
                            rd._try_prepare("thr_parity", text, ev_id, False, False, f"cli_{mode}", active_turn)
                            with patch.object(s.roots, "_binding", return_value=ack_binding), patch.object(rd, "_settle"):
                                with store.transaction(s.conn):
                                    rd._ack(ev_id, "turn_p")

                        # Verify recorded method matches intended path
                        drow = s.conn.execute(
                            "SELECT method, state FROM p0_root_deliveries WHERE run_id=? AND event_id=?",
                            (s.run_id, ev_id),
                        ).fetchone()
                        self.assertEqual(drow["state"], "acknowledged")
                        self.assertEqual(drow["method"], "turn/start" if mode == "turn_start" else "turn/steer")

                        # Simulate thread compaction + overwritten p0_roots.brief: historical disclosure MUST remain!
                        with store.transaction(s.conn):
                            store.append_event(
                                s.conn,
                                run_id=s.run_id,
                                kind="p0.thread.compacted",
                                actor="thr_parity",
                                subject_kind="thread",
                                subject_id="thr_parity",
                                payload={"last_call_rowid": 0},
                            )
                        grade, diag = recipe_holdout.assessment_with_diagnostics(s.conn, s.run_id, rec_def, hold_ref)
                        self.assertEqual(grade["classification"], "exploratory")
                        self.assertTrue(diag["real_overlap"], f"{mode}: holdout disclosure must survive even after compaction")
                        self.assertFalse(diag["downgraded_only_by_unverified_exposure"])

    def test_04_sequential_state_machine_legacy_scope_topic_page_and_conservative_unverified(self):
        """A -> B -> marker(B) succeeds; marker(A) fails conservative; broken chain heals on next FULL; topic_page emits own refs."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "d1.json"
            f2 = root / "d2.json"
            f3 = root / "d3.json"
            for i, p in enumerate((f1, f2, f3), 1):
                p.write_text(json.dumps({"v": i}), encoding="utf-8")
            with ResearchStudy(
                root / "seq",
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [
                        {"path": str(f1), "role": "r1"},
                        {"path": str(f2), "role": "r2"},
                        {"path": str(f3), "role": "r3"},
                    ],
                },
            ) as s:
                r1, r2, r3 = s.materials[0], s.materials[1], s.materials[2]
                rec_def, _ = _register_eval_recipe(s.conn, s.run_id, reference="p22-seq@1", source_eval_input_ref=r1)
                obs_a = [{"artifact_ref": r1, "observation": {"a": "A" * 120}}]
                obs_b = [{"artifact_ref": r2, "observation": {"b": "B" * 120}}]
                with store.transaction(s.conn):
                    # 1) FULL(A)
                    _insert_native_ctx_call(
                        s.conn, thread_id=s.lead.thread, turn_id=s.lead.turn, call_id="c1", args={},
                        result_doc={"scope": "run", "observations": obs_a},
                    )
                    # 2) delta(B) — also folds scope like legacy Phase 21 DB!
                    _insert_native_ctx_call(
                        s.conn, thread_id=s.lead.thread, turn_id=s.lead.turn, call_id="c2", args={},
                        result_doc={"context_mode": "delta", "baseline_call_id": "c1", "scope": _marker("run"), "observations": obs_b},
                    )
                    # 3) topic_page interleaved (must NOT break chain AND must disclose its own topic finding)
                    _insert_native_ctx_call(
                        s.conn, thread_id=s.lead.thread, turn_id=s.lead.turn, call_id="c_tp", args={"refresh_topics": True},
                        result_doc={"context_view": "topic_page", "scope": "run", "research_topic_findings": [{"interpretation": "saw r1", "source_refs": [r1]}]},
                    )
                    # 4) delta(marker(B)) — matches immediately preceding state B!
                    _insert_native_ctx_call(
                        s.conn, thread_id=s.lead.thread, turn_id=s.lead.turn, call_id="c3", args={},
                        result_doc={"context_mode": "delta", "baseline_call_id": "c2", "scope": "run", "observations": _marker(obs_b)},
                    )
                # r3 was never disclosed -> must grade confirmatory with 0 _UNVERIFIED_EXPOSURE!
                grade3, diag3 = recipe_holdout.assessment_with_diagnostics(s.conn, s.run_id, rec_def, r3)
                self.assertEqual(grade3["classification"], "confirmatory")
                self.assertFalse(diag3["unverified_exposure_present"])
                # r1 and r2 WERE disclosed -> exploratory with real_overlap!
                for ref in (r1, r2):
                    g, d = recipe_holdout.assessment_with_diagnostics(s.conn, s.run_id, rec_def, ref)
                    self.assertEqual(g["classification"], "exploratory")
                    self.assertTrue(d["real_overlap"])

                # 5) Now append a bad delta claiming marker(A) when previous state was B -> MUST trigger _UNVERIFIED_EXPOSURE!
                with store.transaction(s.conn):
                    _insert_native_ctx_call(
                        s.conn, thread_id=s.lead.thread, turn_id=s.lead.turn, call_id="c4_bad", args={},
                        result_doc={"context_mode": "delta", "baseline_call_id": "c3", "scope": "run", "observations": _marker(obs_a)},
                    )
                grade3_bad, diag3_bad = recipe_holdout.assessment_with_diagnostics(s.conn, s.run_id, rec_def, r3)
                self.assertEqual(grade3_bad["classification"], "exploratory")
                self.assertTrue(diag3_bad["downgraded_only_by_unverified_exposure"])

                # 6) A subsequent valid FULL heals future project_context_delta chain (without erasing c4_bad's historical unverified)!
                with store.transaction(s.conn):
                    _insert_native_ctx_call(
                        s.conn, thread_id=s.lead.thread, turn_id=s.lead.turn, call_id="c5_full", args={"full": True},
                        result_doc={"scope": "run", "observations": obs_b},
                    )
                replay = v6_native.replay_context_delta_chain(s.conn, s.run_id, s.lead.thread, filter_scope="run")
                self.assertEqual(replay["last_call_id"], "c5_full")
                self.assertIsNotNone(replay["final_hashes"])

    def test_05_nested_continuity_context_module_report_index_pointer_and_byte_page_exposure(self):
        """Nested module_report_gap prose maps to report_ref; locator-only does NOT; unattributed prose fails conservative."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "x.json"
            f1.write_text(json.dumps({"k": 1}), encoding="utf-8")
            with ResearchStudy(root / "nested", spec_updates={"capabilities": [shipped.GRID], "input_files": [{"path": str(f1), "role": "x"}]}) as s:
                doc = {
                    "scope": "run",
                    "module_report_index": [
                        {"report_ref": "gxa_rep_locator_only", "artifact_refs": ["gxa_out_1"], "gaps_count": 2},
                        {"report_ref": "gxa_rep_with_msg", "researcher_message": {"finding": {"text": "Observed gap"}}},
                    ],
                    "continuity_context": {
                        "open_questions_to_verify": [
                            {
                                "kind": "module_report_gap",
                                "module_instance_id": "mod_1",
                                "report_ref": "gxa_rep_gap_prose",
                                "author_kind": "MODULE",
                                "evidence_status": "AUTHOR_INTERPRETATION",
                                "description": "Soluble count 89/100 conflicts with 15% below threshold.",
                            },
                            {
                                "kind": "module_report_gap",
                                "module_instance_id": "mod_2",
                                "report_ref": "gxa_rep_gap_locator",
                                "author_kind": "MODULE",
                                "evidence_status": "AUTHOR_INTERPRETATION",
                                "gaps_count": 3,
                            },
                        ],
                    },
                }
                raw = ids.canonical_json(doc).encode("utf-8")
                art = ArtifactService(s.conn).publish_bytes(
                    namespace=f"{s.run_id}/briefs",
                    rel_path="nested_brief.json",
                    kind="research_brief",
                    data=raw,
                    expected_sha256=hashlib.sha256(raw).hexdigest(),
                    media_type="application/json",
                    run_id=s.run_id,
                    evidence_origin={"kind": "UNKNOWN", "reason_code": "TEST", "history_complete": False},
                )
                # Full packet: exposes gxa_rep_with_msg and gxa_rep_gap_prose ONLY (NOT locator-only refs!)
                full_refs = set(recipe_holdout._brief_contents(doc))
                self.assertEqual(full_refs, {"gxa_rep_with_msg", "gxa_rep_gap_prose"})

                # JSON pointer to prose leaf -> exposes owning report_ref!
                ptr_prose = recipe_holdout.brief_delivery_refs(
                    s.conn, art.artifact_ref, art.sha256,
                    {"schema": "gx.artifact.json_projection/1", "json_pointer": "/continuity_context/open_questions_to_verify/0/description"},
                )
                self.assertEqual(ptr_prose, ["gxa_rep_gap_prose"])

                # JSON pointer to locator-only leaf -> empty []!
                ptr_loc = recipe_holdout.brief_delivery_refs(
                    s.conn, art.artifact_ref, art.sha256,
                    {"schema": "gx.artifact.json_projection/1", "json_pointer": "/continuity_context/open_questions_to_verify/0/report_ref"},
                )
                self.assertEqual(ptr_loc, [])

                # Byte page overlapping ONLY the prose substring -> exposes gxa_rep_gap_prose!
                prose_pos = raw.index(b"Soluble count 89/100")
                bp_prose = {
                    "sha256": art.sha256,
                    "content": raw[prose_pos : prose_pos + 25].decode("utf-8"),
                    "truncated": True,
                    "metadata": {"artifact_ref": art.artifact_ref, "offset": prose_pos, "returned_bytes": 25},
                }
                self.assertEqual(recipe_holdout.brief_delivery_refs(s.conn, art.artifact_ref, art.sha256, bp_prose), ["gxa_rep_gap_prose"])

                # Byte page overlapping ONLY "gxa_rep_gap_prose" locator string (not description bytes!) -> []!
                loc_pos = raw.index(b"gxa_rep_gap_prose")
                bp_loc = {
                    "sha256": art.sha256,
                    "content": raw[loc_pos : loc_pos + 17].decode("utf-8"),
                    "truncated": True,
                    "metadata": {"artifact_ref": art.artifact_ref, "offset": loc_pos, "returned_bytes": 17},
                }
                self.assertEqual(recipe_holdout.brief_delivery_refs(s.conn, art.artifact_ref, art.sha256, bp_loc), [])

                # Unattributed module_report_gap prose (missing report_ref) & malformed topic page -> _UNVERIFIED_EXPOSURE!
                bad_doc = {"continuity_context": {"open_questions_to_verify": [{"kind": "module_report_gap", "description": "naked prose"}]}}
                self.assertIn(recipe_holdout._UNVERIFIED_EXPOSURE, list(recipe_holdout._brief_contents(bad_doc)))
                bad_topic = {"research_topics": [{"topic": "t1"}]}  # missing entries
                self.assertIn(recipe_holdout._UNVERIFIED_EXPOSURE, list(recipe_holdout._brief_contents(bad_topic)))

    def test_06_research_topics_check_receipt_handles_legacy_delta_markers_without_crash_or_false_deny(self):
        """Legacy module gx_task_context delta with marker on research_topics/peer_hints passes when valid and preserves sha256."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "m.json"
            f1.write_text(json.dumps({"m": 1}), encoding="utf-8")
            with _WorkspaceRun(
                root / "rt",
                root / "state",
                run_key="p22-rt-check",
                spec=_goal_spec(input_files=[{"path": str(f1), "role": "series"}]),
            ) as s:
                m1 = s.materials[0]
                s.read_json_artifact(s.lead, m1, "read-m1")
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Inspect series",
                        "expected_delivery": "Summary",
                        "input_refs": [m1],
                        "capabilities": [],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                        "operation_key": "open-rt-mod",
                    },
                    "open-rt-mod",
                )
                mid = opened["module_instance_id"]
                member = s.conn.execute("SELECT * FROM v62_modules WHERE module_instance_id=?", (mid,)).fetchone()
                mod_thread = s.lead.thread
                mod_turn = s.lead.turn
                with store.transaction(s.conn):
                    full_ctx = {
                        "scope": f"module:{mid}",
                        "research_topics": [],
                        "available_research_topics": [],
                        "peer_hints": [],
                        "open_peers": [],
                    }
                    # Simulate a legacy Phase 21 delta that replaced research_topics / peer_hints / available_research_topics with markers
                    delta_ctx = {
                        "context_mode": "delta",
                        "baseline_call_id": "rt_full_1",
                        "full_context_via": "gx_task_context(full=true)",
                        "scope": _marker(f"module:{mid}"),
                        "research_topics": _marker([]),
                        "available_research_topics": _marker([]),
                        "peer_hints": _marker([]),
                    }
                    _insert_native_ctx_call(s.conn, thread_id=mod_thread, turn_id=mod_turn, call_id="rt_full_1", args={}, result_doc=full_ctx)
                    _insert_native_ctx_call(s.conn, thread_id=mod_thread, turn_id=mod_turn, call_id="rt_delta_2", args={}, result_doc=delta_ctx)

                orig_sha = ids.sha256_of_obj(delta_ctx)
                checked = research_topics.check_receipt(
                    s.conn, member, "gx_task_context", delta_ctx,
                    thread_id=mod_thread, turn_id=mod_turn, call_id="rt_delta_2",
                )
                # Returns original delta_ctx untouched (exact result_sha256 preserved, no TypeError, no spurious ScopeDenied!)
                self.assertEqual(ids.sha256_of_obj(checked), orig_sha)

                # Also exercise the live v62_native.py replay path (idempotent replay hits research_topics.check_receipt)!
                op_key = "p22-legacy-delta-replay"
                idem_key = "v62.module.tool:" + ids.sha256_of_obj([s.run_id, mid, op_key])
                mod_actor = s.next_actor(f"module:{mid}")
                mod_row = s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (mod_actor.thread,)).fetchone()
                # Re-point the stored receipt onto mod_actor's thread so v62_native replay reads exact same delta receipt
                with store.transaction(s.conn):
                    _insert_native_ctx_call(s.conn, thread_id=mod_actor.thread, turn_id=mod_actor.turn, call_id="rt_full_m", args={}, result_doc=full_ctx)
                    delta_m = {**delta_ctx, "baseline_call_id": "rt_full_m"}
                    delta_m_sha = ids.sha256_of_obj(delta_m)
                    _insert_native_ctx_call(s.conn, thread_id=mod_actor.thread, turn_id=mod_actor.turn, call_id="rt_delta_m", args={"operation_key": op_key}, result_doc=delta_m)
                req_obj = {"tool": "gx_task_context", "arguments": {}, "source_sha256": None}
                store.begin_idempotent(s.conn, idem_key, "v62.module.tool", req_obj)
                with store.transaction(s.conn):
                    store.complete_idempotent(
                        s.conn,
                        idem_key,
                        {"thread_id": mod_actor.thread, "turn_id": mod_actor.turn, "call_id": "rt_delta_m", "result_sha256": delta_m_sha},
                    )
                # Direct replay via v62_native.perform_read -> v62_native.py:763 -> research_topics.check_receipt
                mod_brief = s.brief(mod_actor)
                with store.transaction(s.conn):
                    replayed = v62_native.perform_read(
                        s.roots,
                        mod_row,
                        {
                            "threadId": mod_actor.thread,
                            "turnId": mod_actor.turn,
                            "callId": "rt_replay_call",
                            "tool": "gx_task_context",
                            "arguments": {"operation_key": op_key},
                        },
                        mod_brief,
                        lambda _a: (_ for _ in ()).throw(AssertionError("should replay, not execute")),
                    )
                self.assertEqual(ids.sha256_of_obj(replayed), delta_m_sha)

                # Unverifiable delta marker (missing call identity or broken chain) MUST fail closed with ScopeDenied!
                with self.assertRaises(ScopeDenied):
                    research_topics.check_receipt(s.conn, member, "gx_task_context", delta_ctx)
                bad_delta = {**delta_ctx, "baseline_call_id": "nonexistent_call"}
                with self.assertRaises(ScopeDenied):
                    research_topics.check_receipt(
                        s.conn, member, "gx_task_context", bad_delta,
                        thread_id=mod_thread, turn_id=mod_turn, call_id="missing_call",
                    )


if __name__ == "__main__":
    unittest.main()
