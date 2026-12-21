"""Focused behavioral tests for Phase 9 Track 9C-2 same-thread resume brief slimming."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from gx_core.domain import ids
from gx_core.p0 import roots as roots_mod
from gx_core.p0 import v6_native

HISTORICAL_DBS = {
    "A1": Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step20_phase8_surfrad/track8c_runs/workspaces/a1/state/gx.db"),
    "A2": Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step20_phase8_surfrad/track8c_runs/workspaces/a2/state/gx.db"),
    "b02": Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step19_7c_bio_live/workspaces/b02/state/gx.db"),
}


def _make_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(
        """
        CREATE TABLE research_contexts (context_ref TEXT, run_id TEXT, event_cursor INTEGER, snapshot_json TEXT);
        CREATE TABLE v6_decision_tasks (task_id TEXT, run_id TEXT, scope TEXT, context_ref TEXT);
        CREATE TABLE events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, kind TEXT, subject_id TEXT, payload_json TEXT);
        CREATE TABLE p0_root_deliveries (run_id TEXT, thread_id TEXT, event_id TEXT, turn_id TEXT, state TEXT, method TEXT, text_sha256 TEXT);
        CREATE TABLE p0_root_artifact_reads (root_key TEXT, artifact_ref TEXT);
        CREATE TABLE p0_roots (root_key TEXT PRIMARY KEY, run_id TEXT, task_id TEXT, attempt INTEGER, lease_id TEXT, thread_id TEXT,
            cwd TEXT, brief TEXT, tool_names_json TEXT, state TEXT, goal_desired TEXT, pool_id TEXT);
        CREATE TABLE tasks (task_id TEXT PRIMARY KEY, run_id TEXT, status TEXT, input_json TEXT);
        CREATE TABLE leases (lease_id TEXT PRIMARY KEY, task_id TEXT, principal TEXT, released_at TEXT);
        CREATE TABLE p0_root_terminals (thread_id TEXT);
        CREATE TABLE p0_module_guidance (guidance_id TEXT PRIMARY KEY, previous_root_json TEXT);
        """
    )
    return con


def _read_op(call_id: str, ref: str, sha: str, *, thread_id: str = "th-1", turn_id: str = "tu-1") -> dict:
    return {
        "tool": "gx_read_artifact",
        "call_id": call_id,
        "thread_id": thread_id,
        "turn_id": turn_id,
        "source_refs": [ref],
        "artifact_refs": [ref],
        "source_sha256": sha,
        "arguments": {"ref": ref},
        "result_sha256": "r" * 64,
        "operation_key": f"op-{call_id}",
        "module_instance_id": "mod_1",
        "scope": "module:mod_1",
        "task_id": "t-prev",
        "lease_id": "l-prev",
    }


def _insert_delivered(con: sqlite3.Connection, run_id: str, call_id: str, ref: str, sha: str, range_spec: dict, *,
                      thread_id: str = "th-1", turn_id: str = "tu-1", stage: str = "TOOL_OUTPUT_CONFIRMED") -> None:
    pl = {"reader_id": thread_id, "turn_id": turn_id, "call_id": call_id, "sha256": sha,
          "observed_stage": stage, "range_spec": range_spec}
    con.execute("INSERT INTO events(run_id, kind, subject_id, payload_json) VALUES (?,?,?,?)",
                (run_id, "gx.evidence.delivered", ref, json.dumps(pl)))


def _seed_context(con: sqlite3.Connection, run_id: str, task_id: str, scope: str, packet: dict, cursor: int) -> None:
    con.execute("INSERT INTO research_contexts VALUES (?,?,?,?)", ("ctx-1", run_id, cursor, json.dumps(packet)))
    con.execute("INSERT INTO v6_decision_tasks VALUES (?,?,?,?)", (task_id, run_id, scope, "ctx-1"))


class TestStep21ResumeBriefSlimming(unittest.TestCase):
    def test_01_gap_preservation_unconfirmed_degenerate_and_future_cursor(self) -> None:
        con = _make_db()
        run_id, task_id, scope, sha = "r1", "t1", "module:mod_1", "a" * 64
        ops = [
            {"tool": "gx_python_transform", "call_id": "py1", "artifact_refs": ["gxa_out"]},
            _read_op("c1", "gxa_a", sha),
            _read_op("c2", "gxa_a", sha),
            _read_op("c3", "gxa_a", sha),
            _read_op("c4", "gxa_b", sha),
            _read_op("c5", "gxa_b", sha),
            _read_op("c6", "gxa_c", sha),
        ]
        _insert_delivered(con, run_id, "c1", "gxa_a", sha, {"unit": "bytes", "start": 0, "end": 100})
        _insert_delivered(con, run_id, "c2", "gxa_a", sha, {"unit": "bytes", "start": 100, "end": 250})
        _insert_delivered(con, run_id, "c3", "gxa_a", sha, {"unit": "bytes", "start": 500, "end": 700})
        _insert_delivered(con, run_id, "c4", "gxa_b", sha, {"unit": "bytes"})  # degenerate: missing start/end
        _insert_delivered(con, run_id, "c5", "gxa_b", sha, {"unit": "json"})
        cursor = con.execute("SELECT max(event_id) FROM events").fetchone()[0]
        # Future delivery AFTER cursor must NOT be used to claim coverage for c6
        _insert_delivered(con, run_id, "c6", "gxa_c", sha, {"unit": "bytes", "start": 0, "end": 999})
        packet = {"scope": scope, "operations": ops, "evidence_refs": ["gxa_a", "gxa_b", "gxa_c"]}
        _seed_context(con, run_id, task_id, scope, packet, cursor)

        folded = v6_native.fold_same_thread_read_operations(con, run_id, task_id, packet)
        self.assertEqual(folded["operations"], [ops[0]])
        summary = folded["folded_read_operations"]
        self.assertEqual(summary["folded_count"], 6)
        self.assertEqual(summary["full_history_via"], "gx_task_context")
        by_ref = {a["artifact_ref"]: a for a in summary["artifacts"]}
        self.assertEqual(by_ref["gxa_a"]["read_byte_spans"], [[0, 250], [500, 700]])  # gap 250..500 preserved!
        self.assertNotIn("read_byte_spans", by_ref["gxa_b"])
        self.assertEqual(by_ref["gxa_b"]["other_read_modes"], {"bytes": 1, "json": 1})
        self.assertEqual(by_ref["gxa_c"]["unconfirmed_count"], 1)
        self.assertNotIn("read_byte_spans", by_ref["gxa_c"])

    def test_02_2048b_cap_fallback_and_net_savings_guard(self) -> None:
        con = _make_db()
        run_id, scope, sha = "r1", "module:mod_1", "b" * 64
        # Large multi-artifact list forcing > 2048 B summary -> bounded fallback
        ops = [_read_op(f"c{i}", f"gxa_ref_{i:03d}_long_identifier", sha) for i in range(40)]
        for i in range(40):
            _insert_delivered(con, run_id, f"c{i}", f"gxa_ref_{i:03d}_long_identifier", sha,
                              {"unit": "bytes", "start": i * 100, "end": i * 100 + 50})
        cursor = con.execute("SELECT max(event_id) FROM events").fetchone()[0]
        packet = {"scope": scope, "operations": ops}
        _seed_context(con, run_id, "t-cap", scope, packet, cursor)
        folded = v6_native.fold_same_thread_read_operations(con, run_id, "t-cap", packet)
        summary = folded["folded_read_operations"]
        self.assertTrue(summary["truncated_by_budget"])
        self.assertEqual(summary["folded_count"], 40)
        self.assertEqual(summary["artifact_count"], 40)
        self.assertEqual(len(summary["artifact_refs"]), 16)
        self.assertLessEqual(len(ids.canonical_json(summary).encode("utf-8")), 2048)

        # Tiny 2-op packet where folding adds net bytes -> net-savings guard returns original unchanged
        tiny_ops = [{"tool": "gx_read_artifact", "source_refs": ["a"]}, {"tool": "gx_read_artifact", "source_refs": ["b"]}]
        tiny_pkt = {"scope": scope, "operations": tiny_ops}
        _seed_context(con, run_id, "t-tiny", scope, tiny_pkt, cursor)
        unchanged = v6_native.fold_same_thread_read_operations(con, run_id, "t-tiny", tiny_pkt)
        self.assertIs(unchanged, tiny_pkt)
        self.assertNotIn("folded_read_operations", unchanged)

    def test_03_rebind_both_paths_narrowed_grant_attempt_hydration_and_ack(self) -> None:
        for path_kind in ("module", "guidance"):
            for has_ctx_tool, attempt, expect_fold in ((True, 1, True), (False, 1, False), (True, 2, False)):
                with self.subTest(path=path_kind, has_ctx_tool=has_ctx_tool, attempt=attempt):
                    con = _make_db()
                    run_id, task_id, scope, sha = "r1", "t-rebind", "module:mod_1", "c" * 64
                    ops = [_read_op(f"c{i}", "gxa_x", sha) for i in range(4)]
                    for i in range(4):
                        _insert_delivered(con, run_id, f"c{i}", "gxa_x", sha, {"unit": "bytes", "start": i * 100, "end": (i + 1) * 100})
                    cursor = con.execute("SELECT max(event_id) FROM events").fetchone()[0]
                    frozen = {"scope": scope, "operations": ops, "evidence_refs": ["gxa_x"], "goal_version": 1}
                    _seed_context(con, run_id, task_id, scope, frozen, cursor)
                    con.execute("INSERT INTO p0_roots VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                ("rk-1", run_id, "t-old", 1, "l-old", "th-1", "/tmp", "old", "[]", "bound", None, "pool-1"))
                    con.execute("INSERT INTO leases VALUES (?,?,?,NULL)", ("l-new", task_id, None))
                    con.execute("INSERT INTO p0_module_guidance VALUES (?,?)", ("g-1", None))
                    t_input = {"brief": frozen, "scope": scope}
                    con.execute("INSERT INTO tasks VALUES (?,?,?,?)", (task_id, run_id, "CLAIMED", json.dumps(t_input)))
                    task_row = con.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()

                    stub = object.__new__(roots_mod.Roots)
                    stub.conn = con
                    stub.run_id = run_id
                    stub._binding = lambda tid: dict(con.execute("SELECT * FROM p0_roots WHERE thread_id=?", (tid,)).fetchone())
                    stub._row = lambda rk: dict(con.execute("SELECT * FROM p0_roots WHERE root_key=?", (rk,)).fetchone())
                    stub._pool_for_row = lambda row: row.get("pool_id")
                    stub._allow_refs = lambda rk, refs: None
                    stub._clear_settled_terminal_for_resume = lambda tid: (True, None)
                    menu = ([{"name": "gx_task_context"}] if has_ctx_tool else []) + [{"name": "gx_read_artifact"}, {"name": "gx_submit_module_report"}]

                    with patch("gx_core.p0.v62_modules.delivery_context", side_effect=lambda c, r, pkt, att: pkt), \
                         patch("gx_core.p0.v6_native.tool_specs", return_value=menu), \
                         patch("gx_core.p0.module_hierarchy.save_previous_root_snapshot", return_value=None), \
                         patch("gx_core.p0.module_hierarchy.record_thread_binding", return_value=None):
                        if path_kind == "module":
                            res_row = stub._rebind_for_module(task_row, "l-new", attempt, {"module_instance_id": "mod_1", "resume_thread_id": "th-1", "resume_pool_id": "pool-1"})
                        else:
                            res_row = stub._rebind_for_guidance(task_row, "l-new", attempt, {"guidance_id": "g-1", "resume_thread_id": "th-1", "resume_pool_id": "pool-1"})

                    wire_pkt = v6_native.brief(res_row)
                    # Tasks input_json["brief"] always preserves full unfolded operations for fallback!
                    stored_task = json.loads(con.execute("SELECT input_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()["input_json"])
                    self.assertEqual(stored_task["brief"]["operations"], ops)
                    self.assertNotIn("folded_read_operations", stored_task["brief"])
                    if not expect_fold:
                        self.assertEqual(wire_pkt["operations"], ops)
                        self.assertNotIn("folded_read_operations", wire_pkt)
                        continue
                    self.assertEqual(wire_pkt["operations"], [])
                    self.assertEqual(wire_pkt["folded_read_operations"]["artifacts"][0]["read_byte_spans"], [[0, 400]])
                    # acknowledged_brief SHA-256 matches wire brief identically
                    digest = hashlib.sha256(res_row["brief"].encode("utf-8")).hexdigest()
                    con.execute("INSERT INTO p0_root_deliveries VALUES (?,?,?,?,?,?,?)",
                                (run_id, "th-1", "ev-1", "tu-2", "acknowledged", "turn/start", digest))
                    ack_pkt, _ = v6_native.acknowledged_brief(con, res_row, "tu-2")
                    self.assertEqual(ack_pkt, wire_pkt)
                    # Zero-arg current_context hydrates full frozen operations & ignores later live events
                    con.execute("INSERT INTO events(run_id, kind, subject_id, payload_json) VALUES (?,?,?,?)",
                                (run_id, "v62.module.tool_completed", "mod_1", json.dumps({"tool": "gx_read_artifact", "call_id": "future"})))
                    with patch("gx_core.p0.pi_materials.specification_context", side_effect=lambda c, r, p: p), \
                         patch("gx_core.p0.v62_budget.view_for_scope", return_value={"limits": {}, "spent": {}, "reserved": {}, "available": {}}):
                        hydrated = v6_native.current_context(con, res_row)
                    self.assertEqual(hydrated["operations"], ops)
                    self.assertNotIn("folded_read_operations", hydrated)

    def test_04_historical_replay_a1_a2_b02(self) -> None:
        for label, dbp in HISTORICAL_DBS.items():
            if not dbp.exists():
                continue
            con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            try:
                rows = con.execute(
                    """SELECT r.run_id, r.task_id, r.seat_category, rc.snapshot_json
                       FROM p0_roots r
                       JOIN v6_decision_tasks dt ON dt.task_id = r.task_id AND dt.run_id = r.run_id
                       JOIN research_contexts rc ON rc.context_ref = dt.context_ref AND rc.run_id = dt.run_id
                       WHERE r.seat_category = 'evidence_audit' LIMIT 1"""
                ).fetchall()
                for row in rows:
                    pkt = json.loads(row["snapshot_json"])
                    folded = v6_native.fold_same_thread_read_operations(con, row["run_id"], row["task_id"], pkt)
                    orig_b = len(ids.canonical_json(pkt).encode("utf-8"))
                    fold_b = len(ids.canonical_json(folded).encode("utf-8"))
                    self.assertLess(fold_b, orig_b)
                    self.assertLessEqual(len(ids.canonical_json(folded["folded_read_operations"]).encode("utf-8")), 2048)
                    if label == "A1":
                        segs = {a["artifact_ref"]: len(a.get("read_byte_spans", [])) for a in folded["folded_read_operations"]["artifacts"]}
                        self.assertEqual(sorted(v for v in segs.values() if v > 0), [5, 6, 6])
                    elif label == "A2":
                        segs = {a["artifact_ref"]: len(a.get("read_byte_spans", [])) for a in folded["folded_read_operations"]["artifacts"]}
                        self.assertEqual(sorted(v for v in segs.values() if v > 0), [1, 1, 1])
                        self.assertGreater((orig_b - fold_b) / orig_b, 0.90)
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
