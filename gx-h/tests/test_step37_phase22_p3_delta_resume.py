"""Phase 22 Commit 4 (P22-3) tests: verified first-call turn/start-only delta seeding,
monotonic event_id compaction cutoff, safe pre-claim short-window resume yield, and
publication_coverage.py:93 related_work_dois semantic regression.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from adapters.scientific import publication_coverage
from gx_core import budgets
from gx_core.capabilities import shipped
from gx_core.domain import ids
from gx_core.errors import HoldActive
from gx_core.p0 import activity, metering, recipe_holdout, team_admission, v6_native
from gx_core.persistence import store
from gx_core.scheduling import dispatch as scheduler


class _FakeTerminalProducts:
    def __init__(self, due=(), fresh=()):
        self.due = set(due)
        self.fresh = set(fresh)

    def retire_settled(self, tid, turn_id):
        self.due.discard((tid, turn_id))
        self.fresh.discard((tid, turn_id))


class Phase22P3DeltaResumeTests(unittest.TestCase):
    def test_01_first_call_turn_start_only_seeding_vs_steer_resume_wake_human_sending(self):
        """Only unique confirmed turn/start brief seeds baseline_delivery_id; steer/resume/wake/human/sending emit FULL."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "d1.json"
            f1.write_text(json.dumps({"v": 1}), encoding="utf-8")

            big_materials = [{"artifact_ref": f"gxa_mat_{i}", "summary": "M" * 160} for i in range(6)]
            big_claims = [{"claim_id": "c1", "statement": "Claims MUST remain untouched " * 8}]
            brief_doc = {
                "run_id": "",
                "scope": "run",
                "harness_policy": "gx.harness/3",
                "materials": big_materials,
                "claims": big_claims,
                "observations": [{"artifact_ref": "gxa_obs_1", "observation": {"summary": "O" * 200}}],
                "research_topics": [],
                "peer_hints": [],
                "available_research_topics": [],
            }

            for mode in ("turn_start", "direct_steer", "downgraded_steer", "resume_prefix", "wake_prefix", "human_prefix", "sending_state"):
                with self.subTest(mode=mode):
                    with ResearchStudy(
                        root / mode,
                        spec_updates={"capabilities": [shipped.GRID], "input_files": [{"path": str(f1), "role": "d1"}]},
                    ) as s:
                        doc = {**brief_doc, "run_id": s.run_id}
                        text = v6_native.PREFIX + ids.canonical_json(doc)
                        tid = s.lead.thread
                        turn_id = f"turn_seed_{mode}"
                        row = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (tid,)).fetchone())
                        with store.transaction(s.conn):
                            s.conn.execute("UPDATE p0_roots SET brief=? WHERE root_key=?", (text, row["root_key"]))
                        row["brief"] = text

                        rd = s.roots.delivery
                        ev_map = {
                            "turn_start": f"lead_turn:{row['task_id']}:a{row['attempt']}",
                            "direct_steer": f"lead_turn:{row['task_id']}:a{row['attempt']}:steer",
                            "downgraded_steer": f"lead_turn:{row['task_id']}:a{row['attempt']}:down",
                            "resume_prefix": f"resume:{row['task_id']}:a{row['attempt']}",
                            "wake_prefix": f"wake:{row['task_id']}:a{row['attempt']}",
                            "human_prefix": f"human:{row['task_id']}:a{row['attempt']}",
                            "sending_state": f"lead_turn:{row['task_id']}:a{row['attempt']}:send",
                        }
                        ev_id = ev_map[mode]
                        ack_binding = {
                            "run_id": s.run_id,
                            "task_id": row["task_id"],
                            "attempt": row["attempt"],
                            "thread_id": tid,
                            "brief": text,
                            "tool_names_json": row["tool_names_json"],
                            "pool_id": row.get("pool_id") or "oauth",
                        }
                        with patch.object(rd, "_binding", return_value=ack_binding), \
                             patch.object(rd, "_reserve", return_value=(None, 1000, 0)), \
                             patch.object(team_admission, "require_capacity"), \
                             patch.object(activity, "require_provider_capacity"), \
                             patch.object(budgets, "require_native_metering"), \
                             patch.object(budgets, "release"):
                            if mode == "downgraded_steer":
                                with store.transaction(s.conn):
                                    s.conn.execute(
                                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
                                        "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start',?)",
                                        (s.run_id, "start:earlier", tid, "cli_earlier", "0" * 64, turn_id),
                                    )
                            active_turn = turn_id if mode == "direct_steer" else None
                            rd._try_prepare(tid, text, ev_id, mode == "human_prefix", False, f"cli_{mode}", active_turn)
                            if mode != "sending_state":
                                with patch.object(s.roots, "_binding", return_value=ack_binding), patch.object(rd, "_settle"):
                                    with store.transaction(s.conn):
                                        rd._ack(ev_id, turn_id)
                            else:
                                with store.transaction(s.conn):
                                    s.conn.execute(
                                        "UPDATE p0_root_deliveries SET state='sending', turn_id=? WHERE run_id=? AND event_id=?",
                                        (turn_id, s.run_id, ev_id),
                                    )

                        full_out = {**doc, "trigger": {"reason": "first_ctx_call"}}
                        projected = v6_native.project_context_delta(s.conn, row, turn_id, full_out)
                        if mode == "turn_start":
                            self.assertEqual(projected.get("context_mode"), "delta")
                            self.assertEqual(projected.get("baseline_delivery_id"), ev_id)
                            self.assertNotIn("baseline_call_id", projected)
                            self.assertTrue(v6_native.is_unchanged_marker(projected["materials"]))
                            self.assertTrue(v6_native.is_unchanged_marker(projected["observations"]))
                            # Always-full keys remain full
                            self.assertEqual(projected["scope"], "run")
                            self.assertEqual(projected["research_topics"], [])
                            self.assertEqual(projected["peer_hints"], [])
                            # Strictly smaller than full_out
                            self.assertLess(
                                len(ids.canonical_json(projected).encode("utf-8")),
                                len(ids.canonical_json(full_out).encode("utf-8")),
                            )
                            # Record Call 1 (seeded by baseline_delivery_id) and chain Call 2 -> baseline_call_id!
                            req1 = {"threadId": tid, "turnId": turn_id, "callId": "ctx_1", "tool": "gx_task_context", "arguments": {}}
                            with store.transaction(s.conn):
                                s.conn.execute("INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES(?,?,?,?)",
                                               (tid, turn_id, "ctx_1", ids.canonical_json(req1)))
                                s.conn.execute("INSERT INTO p0_root_calls(thread_id,call_id,turn_id,request_sha,result_json) VALUES(?,?,?,?,?)",
                                               (tid, "ctx_1", turn_id, hashlib.sha256(ids.canonical_json(req1).encode()).hexdigest(), ids.canonical_json(projected)))
                            # Call 2 reconstructs cleanly via baseline_call_id == "ctx_1"!
                            full_out2 = {**full_out, "trigger": {"reason": "second_ctx_call"}}
                            projected2 = v6_native.project_context_delta(s.conn, row, turn_id, full_out2)
                            self.assertEqual(projected2.get("context_mode"), "delta")
                            self.assertEqual(projected2.get("baseline_call_id"), "ctx_1")
                            self.assertNotIn("baseline_delivery_id", projected2)
                            # Reconstruct Call 1 and verify exposure refs have ZERO _UNVERIFIED_EXPOSURE!
                            recon1 = v6_native.reconstruct_context_packet(s.conn, s.run_id, tid, "ctx_1")
                            self.assertIsNotNone(recon1)
                            self.assertEqual(recon1["observations"], doc["observations"])
                            exp_refs = list(recipe_holdout._exposure_refs(s.conn, s.run_id))
                            self.assertNotIn(recipe_holdout._UNVERIFIED_EXPOSURE, exp_refs)
                            self.assertIn("gxa_obs_1", exp_refs)
                        else:
                            self.assertNotEqual(projected.get("context_mode"), "delta", f"{mode} must NOT seed first-call delta")
                            self.assertEqual(projected, full_out)

    def test_02_paginated_full_brief_ref_placeholder_safety_and_compaction_event_id_cutoff(self):
        """Paginated empty placeholder lists emit FULL; last_call_rowid==0 and mid-delivery compaction cut off seeding."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "p.json"
            f1.write_text(json.dumps({"v": 1}), encoding="utf-8")
            with ResearchStudy(
                root / "pag",
                spec_updates={"capabilities": [shipped.GRID], "input_files": [{"path": str(f1), "role": "p"}]},
            ) as s:
                tid = s.lead.thread
                turn_id = "turn_pag_1"
                row = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (tid,)).fetchone())
                # Paginated brief has full_brief_ref & truncated/empty placeholder `observations: []`
                # while `materials` is full & bulky.
                big_mats = [{"artifact_ref": f"gxa_m_{i}", "summary": "M" * 180} for i in range(5)]
                pag_brief = {
                    "run_id": s.run_id,
                    "scope": "run",
                    "harness_policy": "gx.harness/3",
                    "full_brief_ref": "gxa_full_brief_1",
                    "materials": big_mats,
                    "observations": [],  # Placeholder empty list in paginated brief!
                }
                text = v6_native.PREFIX + ids.canonical_json(pag_brief)
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                ev_id = f"lead_turn:{row['task_id']}:a{row['attempt']}"
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE p0_roots SET brief=? WHERE root_key=?", (text, row["root_key"]))
                    s.conn.execute(
                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
                        "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start',?)",
                        (s.run_id, ev_id, tid, "cli_pag", sha, turn_id),
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.native_input.assigned", actor=tid,
                        subject_kind="native_input", subject_id=ev_id,
                        payload={"task_id": row["task_id"], "attempt": row["attempt"], "thread_id": tid,
                                 "text_sha256": sha, "scope": "run", "is_brief_delivery": True},
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.native_input.delivery_telemetry", actor=tid,
                        subject_kind="native_input", subject_id=ev_id,
                        payload={"status": "confirmed", "is_brief_delivery": True, "delivered_via": "turn_start",
                                 "task_id": row["task_id"], "attempt": row["attempt"], "thread_id": tid,
                                 "turn_id": turn_id, "text_sha256": sha, "scope": "run"},
                    )
                row["brief"] = text

                # Populated full_out has real observations -> MUST emit FULL observations while folding unchanged materials!
                real_obs = [{"artifact_ref": "gxa_obs_real", "observation": {"score": 42}}]
                full_out = {**pag_brief, "observations": real_obs}
                proj = v6_native.project_context_delta(s.conn, row, turn_id, full_out)
                self.assertEqual(proj.get("context_mode"), "delta")
                self.assertEqual(proj.get("baseline_delivery_id"), ev_id)
                self.assertTrue(v6_native.is_unchanged_marker(proj["materials"]))
                self.assertEqual(proj["observations"], real_obs)

                # Now append a compaction event with last_call_rowid == 0 AFTER delivery -> MUST cut off seeding!
                with store.transaction(s.conn):
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="p0.thread.compacted", actor=tid,
                        subject_kind="thread", subject_id=tid, payload={"last_call_rowid": 0},
                    )
                proj_after_comp = v6_native.project_context_delta(s.conn, row, turn_id, full_out)
                self.assertNotEqual(proj_after_comp.get("context_mode"), "delta")
                self.assertEqual(proj_after_comp, full_out)

                # Mid-delivery compaction: assigned BEFORE compaction, telemetry AFTER compaction -> STILL cut off!
                turn_mid = "turn_pag_mid"
                ev_mid = f"lead_turn:{row['task_id']}:a{row['attempt']}:mid"
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
                        "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start',?)",
                        (s.run_id, ev_mid, tid, "cli_mid", sha, turn_mid),
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.native_input.assigned", actor=tid,
                        subject_kind="native_input", subject_id=ev_mid,
                        payload={"task_id": row["task_id"], "attempt": row["attempt"], "thread_id": tid,
                                 "text_sha256": sha, "scope": "run", "is_brief_delivery": True},
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="p0.thread.compacted", actor=tid,
                        subject_kind="thread", subject_id=tid, payload={"last_call_rowid": 0},
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="gx.native_input.delivery_telemetry", actor=tid,
                        subject_kind="native_input", subject_id=ev_mid,
                        payload={"status": "confirmed", "is_brief_delivery": True, "delivered_via": "turn_start",
                                 "task_id": row["task_id"], "attempt": row["attempt"], "thread_id": tid,
                                 "turn_id": turn_mid, "text_sha256": sha, "scope": "run"},
                    )
                proj_mid = v6_native.project_context_delta(s.conn, row, turn_mid, full_out)
                self.assertNotEqual(proj_mid.get("context_mode"), "delta")
                self.assertEqual(proj_mid, full_out)

    def test_03_pre_claim_resume_yield_single_held_settlement_menu_upgrade_expiry_and_antistarvation(self):
        """Pre-claim HoldActive outside tx for identical-menu single-HELD GX_ACCEPTED; instant bypass on menu upgrade, 15s cap, or last-slot contention."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "r.json"
            f1.write_text(json.dumps({"v": 1}), encoding="utf-8")
            with ResearchStudy(
                root / "res",
                spec_updates={"capabilities": [shipped.GRID], "input_files": [{"path": str(f1), "role": "r"}]},
            ) as s:
                m1 = s.materials[0]
                s.read_json_artifact(s.lead, m1, "r-m1")
                orig_tid = s.lead.thread
                orig_turn = s.lead.turn
                orig_task_id = s.lead.task_id
                # Close turn 1 cleanly so a successor Lead task (task 2) becomes READY!
                s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "mode": "amend",
                            "rationale": "Finish turn 1 to test successor resume.",
                            "evidence_refs": [m1],
                            "ops": [],
                            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}],
                        }
                    },
                    "dec-1",
                )
                # Trigger successor READY task via an observation or ensure_task
                with store.transaction(s.conn):
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="v6.observation.added", actor="tester",
                        subject_kind="run", subject_id=s.run_id,
                        payload={"artifact_ref": m1, "scope": "run"},
                    )
                s.advance()
                t2_row = s.conn.execute(
                    "SELECT t.* FROM v6_decision_tasks d JOIN tasks t USING(task_id) "
                    "WHERE d.run_id=? AND d.scope='run' AND t.status='READY' AND t.task_id<>? ORDER BY d.rowid DESC LIMIT 1",
                    (s.run_id, orig_task_id),
                ).fetchone()
                self.assertIsNotNone(t2_row)
                t2_id = t2_row["task_id"]

                # Release turn 1 lease, simulate clean GX_ACCEPTED terminal awaiting ONLY its single HELD reservation
                # and missing terminal_status (the exact s2_conf 264-437ms settlement race!).
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                bud_ref = s.conn.execute("SELECT budget_ref FROM budgets WHERE run_id=? LIMIT 1", (s.run_id,)).fetchone()[0]
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE leases SET released_at=? WHERE task_id=?", (now_iso, orig_task_id))
                    s.roots.active_turns.pop(orig_tid, None)
                    s.conn.execute(
                        "INSERT OR REPLACE INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at,goal_checked_at) "
                        "VALUES(?,?,'dec-1','GX_ACCEPTED',?,?)",
                        (orig_tid, orig_turn, now_iso, now_iso),
                    )
                    s.conn.execute(
                        "INSERT INTO budget_reservations(reservation_ref,budget_ref,subject_kind,subject_id,amounts_json,status,created_at) "
                        "VALUES('rsv_p22_held',?,'native_turn',?,'{\"tokens\":1000}','HELD',?)",
                        (bud_ref, orig_turn, now_iso),
                    )
                    s.conn.execute(
                        "UPDATE p0_root_deliveries SET reservation_ref='rsv_p22_held' WHERE thread_id=? AND turn_id=?",
                        (orig_tid, orig_turn),
                    )
                    # Ensure p0_roots.tool_names_json matches task 2's dynamic menu cleanly
                    t2_brief = json.loads(t2_row["input_json"])["brief"]
                    from gx_core.p0 import roots as roots_mod
                    t2_tools = [t["name"] for t in v6_native.tool_specs(roots_mod.WORKER_TOOLS, t2_brief, conn=s.conn, run_id=s.run_id)]
                    s.conn.execute("UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?", (ids.canonical_json(t2_tools), orig_tid))

                s.roots.terminal_products = _FakeTerminalProducts()

                # 1) Pre-claim HoldActive outside tx when single HELD reservation is settling!
                with patch.object(metering, "maintain") as mock_maintain:
                    with self.assertRaises(HoldActive) as ctx_exc:
                        s.roots._claim(t2_id, wait_for_settle=True)
                    self.assertEqual(ctx_exc.exception.details.get("reason"), "lead_resume_settling")
                    self.assertEqual(ctx_exc.exception.details.get("thread_id"), orig_tid)
                    mock_maintain.assert_called_once()
                # Strictly outside DB tx, zero lease issued, task still READY at attempt 0!
                self.assertFalse(s.conn.in_transaction)
                t2_after = s.conn.execute("SELECT status, attempt, lease_id FROM tasks WHERE task_id=?", (t2_id,)).fetchone()
                self.assertEqual(t2_after["status"], "READY")
                self.assertEqual(t2_after["attempt"], 0)
                self.assertIsNone(t2_after["lease_id"])

                # 2) Tool-menu upgrade -> immediate non-wait (returns None!)
                orig_tools_saved = s.conn.execute("SELECT tool_names_json FROM p0_roots WHERE thread_id=?", (orig_tid,)).fetchone()[0]
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE p0_roots SET tool_names_json='[\"gx_decide_revision\"]' WHERE thread_id=?", (orig_tid,))
                seat = s.conn.execute("SELECT * FROM tasks WHERE task_id=?", (t2_id,)).fetchone()
                from gx_core.p0 import seat_routing
                seat_spec = seat_routing.seat_for_task(s.conn, s.roots.run, seat)
                self.assertIsNone(s.roots._predecessor_thread_settling(seat, seat_spec))
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?", (orig_tools_saved, orig_tid))

                # 3) Last-slot anti-starvation guard: slots==1 + competing READY task -> immediate non-wait!
                #    When headroom exists (slots==2) -> yields cleanly while competing task stays unblocked!
                cols = [c for c in t2_row.keys() if c != "task_id"]
                with store.transaction(s.conn):
                    s.conn.execute(
                        f"INSERT INTO tasks(task_id,{','.join(cols)}) VALUES({','.join('?' for _ in range(len(cols) + 1))})",
                        ("gxt_competing", *[t2_row[c] for c in cols]),
                    )
                try:
                    with patch.object(
                        scheduler, "admit_claim",
                        return_value=scheduler.Admission(
                            task_id=t2_id, admitted=True, code=None, reason="ok",
                            capacity=scheduler.Capacity(max_parallel=1, limit=None, in_flight=0, slots=1, offered=0),
                            capacity_ok=True, rules=(),
                        ),
                    ):
                        self.assertIsNone(s.roots._predecessor_thread_settling(seat, seat_spec))
                    with patch.object(
                        scheduler, "admit_claim",
                        return_value=scheduler.Admission(
                            task_id=t2_id, admitted=True, code=None, reason="ok",
                            capacity=scheduler.Capacity(max_parallel=2, limit=None, in_flight=0, slots=2, offered=0),
                            capacity_ok=True, rules=(),
                        ),
                    ):
                        self.assertEqual(s.roots._predecessor_thread_settling(seat, seat_spec), orig_tid)
                finally:
                    with store.transaction(s.conn):
                        s.conn.execute("DELETE FROM tasks WHERE task_id='gxt_competing'")

                # 4) 15s hard cap fail-open from original recorded_at: returns None AND never mutates HELD reservation!
                old_iso = (datetime.now(timezone.utc) - timedelta(seconds=16)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE p0_root_terminals SET recorded_at=? WHERE thread_id=?", (old_iso, orig_tid))
                self.assertIsNone(s.roots._predecessor_thread_settling(seat, seat_spec))
                rsv_status = s.conn.execute("SELECT status FROM budget_reservations WHERE reservation_ref='rsv_p22_held'").fetchone()[0]
                self.assertEqual(rsv_status, "HELD", "Expiry must NEVER forge settlement or release unconfirmed budget!")

                # 5) Restore fresh timestamp, then settle the single HELD reservation & terminal_status ->
                #    immediate same-thread resume on orig_tid!
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE p0_root_terminals SET recorded_at=? WHERE thread_id=?", (now_iso, orig_tid))
                    s.conn.execute("UPDATE budget_reservations SET status='SETTLED' WHERE reservation_ref='rsv_p22_held'")
                    s.conn.execute(
                        "INSERT OR REPLACE INTO p0_root_turn_usage(thread_id,turn_id,terminal_status) "
                        "VALUES(?,?,'completed')",
                        (orig_tid, orig_turn),
                    )
                with patch.object(metering, "maintain"):
                    claimed = s.roots._claim(t2_id, wait_for_settle=True)
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed["thread_id"], orig_tid, "Settled predecessor MUST resume same thread!")

    def test_04_publication_coverage_related_work_dois_regression(self):
        """publication_coverage.py:93 clusters related_work_dois alongside legacy fields without conflating per-edition _keys."""
        preprint = {
            "identifiers": {"doi": "10.1101/2025.01.01.000001"},
            "canonical_ids": {
                "doi": "10.1101/2025.01.01.000001",
                "related_work_dois": ["10.1038/s41586-025-00001-1"],
            },
        }
        journal = {
            "identifiers": {"doi": "10.1038/s41586-025-00001-1"},
            "canonical_ids": {
                "doi": "10.1038/s41586-025-00001-1",
                "related_preprint_dois": ["10.1101/2025.01.01.000001"],
            },
        }
        pages = [{"candidates": [preprint, journal]}]
        # Per-edition identity (_keys): preprint and journal remain DISTINCT editions!
        ed_map = publication_coverage._keys(pages)
        self.assertNotEqual(ed_map[("doi", "10.1101/2025.01.01.000001")], ed_map[("doi", "10.1038/s41586-025-00001-1")])
        # Study-level cluster (_cluster_aliases): linked as ONE study via related_work_dois + related_preprint_dois!
        cl_map = publication_coverage._union_find(pages, publication_coverage._cluster_aliases)
        self.assertEqual(cl_map[("doi", "10.1101/2025.01.01.000001")], cl_map[("doi", "10.1038/s41586-025-00001-1")])


if __name__ == "__main__":
    unittest.main()
