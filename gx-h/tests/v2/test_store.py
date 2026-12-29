"""Stage 0 store, DDL invariants, leases, unknown artifacts, multi-output edges & idempotency."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from gx_core.domain import clock
from gx_core.errors import (
    ArtifactHashMismatch,
    IdempotencyConflict,
    LeaseExpired,
    LeaseHeld,
    SchemaInvalid,
    ScopeDenied,
    StaleRevision,
)
from gx_core.v2.artifacts import ArtifactStore, NamedInputEdge
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import BoundCall, ComputeEngine
from gx_core.v2.ops_policy import compute_science_key, resolve_policy
from gx_core.v2.store import open_store


class TestStage0Store(unittest.TestCase):
    def setUp(self) -> None:
        clock.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        clock.reset()
        self.tmp.cleanup()

    def test_wal_reopen_11_tables_fk_and_append_only_events(self) -> None:
        db = self.root / "proj.db"
        with open_store(db) as store:
            tables = sorted(r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
            self.assertEqual(len(tables), 11)
            self.assertEqual(store.conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(store.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(store.conn.execute("PRAGMA recursive_triggers").fetchone()[0], 1)
            run = store.create_run("proj-1")
            e1 = store.append(run["run_id"], "note", "lead", {"m": 1})
            e2 = store.append(run["run_id"], "note", "lead", {"m": 2})
            self.assertEqual((e1, e2), (1, 2))
            # Block UPDATE, DELETE, REPLACE, and backfill event_id <= max.
            with self.assertRaises(sqlite3.IntegrityError):
                store.conn.execute("UPDATE events SET kind='mut' WHERE event_id=1")
            with self.assertRaises(sqlite3.IntegrityError):
                store.conn.execute("DELETE FROM events WHERE event_id=1")
            with self.assertRaises(sqlite3.IntegrityError):
                store.conn.execute(
                    "INSERT OR REPLACE INTO events(event_id,run_id,ts,kind,actor,subject_id,payload_json) "
                    "VALUES (1, ?, 1, 'x', 'a', NULL, '{}')", (run["run_id"],)
                )
            with self.assertRaises(sqlite3.IntegrityError):
                store.conn.execute(
                    "INSERT INTO events(event_id,run_id,ts,kind,actor,subject_id,payload_json) "
                    "VALUES (2, ?, 1, 'x', 'a', NULL, '{}')", (run["run_id"],)
                )
            # control_epoch advances on PAUSED/CANCELLED transitions.
            self.assertEqual(run["control_epoch"], 0)
            self.assertEqual(store.set_run_status(run["run_id"], "PAUSED")["control_epoch"], 1)
            self.assertEqual(store.set_run_status(run["run_id"], "ACTIVE")["control_epoch"], 2)
            self.assertEqual(store.set_run_status(run["run_id"], "CANCELLED")["control_epoch"], 3)

        # Reopen from disk and verify persistence + FK cleanliness.
        with open_store(db) as reopened:
            self.assertEqual(reopened.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            scanned = reopened.scan(run["run_id"], after_event_id=0, limit=10)
            self.assertEqual([e["event_id"] for e in scanned], [1, 2])
            self.assertEqual(reopened.get_run(run["run_id"])["control_epoch"], 3)

    def test_leases_epoch_fencing_and_idempotency(self) -> None:
        with open_store(self.root / "lease.db") as store:
            run = store.create_run("proj-lease")
            l1 = store.claim_coordinator_lease(run["run_id"], "owner-A", ttl_seconds=10.0)
            self.assertEqual(l1["epoch"], 1)
            with self.assertRaises(LeaseHeld):
                store.claim_coordinator_lease(run["run_id"], "owner-B", ttl_seconds=10.0)
            clock.advance(11.0)
            with self.assertRaises(LeaseExpired):
                store.assert_coordinator_lease(run["run_id"], "owner-A", l1["epoch"])
            l2 = store.claim_coordinator_lease(run["run_id"], "owner-B", ttl_seconds=10.0)
            self.assertEqual(l2["epoch"], 2)
            with self.assertRaises(StaleRevision):
                store.assert_coordinator_lease(run["run_id"], "owner-A", l1["epoch"])

            # Idempotency conflict on different request_sha.
            is_new, _ = store.begin_idempotent(run["run_id"], "op-x", "sha-1")
            self.assertTrue(is_new)
            store.complete_idempotent(run["run_id"], "op-x", {"ok": True})
            is_new2, resp = store.begin_idempotent(run["run_id"], "op-x", "sha-1")
            self.assertFalse(is_new2)
            self.assertEqual(resp, {"ok": True})
            with self.assertRaises(IdempotencyConflict):
                store.begin_idempotent(run["run_id"], "op-x", "sha-2")

    def test_unknown_artifacts_same_sha_distinct_refs_and_multi_output_edges(self) -> None:
        with open_store(self.root / "art.db") as store:
            arts = ArtifactStore(store, self.root / "blobs")
            r1 = store.create_run("proj-a")
            r2 = store.create_run("proj-b")
            # Unknown binary formats (.h5ad / .mrc / custom) round-trip byte-for-byte with zero registration.
            raw = b"\x89HDF\r\n\x1a\n" + bytes(range(256))
            ref_a = arts.seal(r1["run_id"], raw, media_type="application/x-h5ad", object_type="lab.singlecell/1", origin_ref="source:A")
            ref_b = arts.seal(r1["run_id"], raw, media_type="application/x-h5ad", object_type="lab.singlecell/1", origin_ref="source:B")
            self.assertNotEqual(ref_a.ref, ref_b.ref)
            self.assertEqual(ref_a.sha256, ref_b.sha256)
            self.assertEqual(arts.read_bytes(ref_a.ref, run_id=r1["run_id"]), raw)
            self.assertEqual(arts.describe(ref_a.ref).origin_ref, "source:A")
            self.assertEqual(arts.describe(ref_b.ref).origin_ref, "source:B")
            # Cross-run smuggling blocked.
            with self.assertRaises(ScopeDenied):
                arts.read_bytes(ref_a.ref, run_id=r2["run_id"])
            # Same-length byte corruption detected.
            p = arts.blob_path(ref_a.ref)
            p.write_bytes(b"\x00" + raw[1:])
            with self.assertRaises(ArtifactHashMismatch):
                arts.verify(ref_a.ref, run_id=r1["run_id"])
            p.write_bytes(raw)

            # Multi-output from same upstream job preserved in both forward and reversed order.
            mean_ref = arts.seal_json(r1["run_id"], {"v": 10}, origin_ref="job:upstream")
            next_ref = arts.seal_json(r1["run_id"], {"v": 6}, origin_ref="job:upstream")
            fwd = arts.stage([
                NamedInputEdge("left", mean_ref.ref, output="mean.json", seq=0, source_ref="job:upstream"),
                NamedInputEdge("right", next_ref.ref, output="next.json", seq=1, source_ref="job:upstream"),
            ], self.root / "stage_fwd", run_id=r1["run_id"])
            rev = arts.stage([
                NamedInputEdge("right", next_ref.ref, output="next.json", seq=1, source_ref="job:upstream"),
                NamedInputEdge("left", mean_ref.ref, output="mean.json", seq=0, source_ref="job:upstream"),
            ], self.root / "stage_rev", run_id=r1["run_id"])
            self.assertEqual({x["role"]: x["output"] for x in fwd}, {"left": "mean.json", "right": "next.json"})
            self.assertEqual({x["role"]: x["output"] for x in rev}, {"left": "mean.json", "right": "next.json"})
            with self.assertRaises(SchemaInvalid):
                arts.stage([NamedInputEdge("dup", mean_ref.ref, seq=0), NamedInputEdge("dup", next_ref.ref, seq=0)], self.root / "stage_dup", run_id=r1["run_id"])

    def test_rollback_commit_replay_counts_000_111_111(self) -> None:
        with open_store(self.root / "counts.db") as store:
            arts = ArtifactStore(store, self.root / "arts")
            budgets = BudgetLedger(store)
            engine = ComputeEngine(store, arts, budgets, self.root / "jobs")
            run = store.create_run("proj-counts")
            budgets.init_budget("b", {"job_submissions": 5, "cpu_seconds": 500})
            in_ref = arts.seal(run["run_id"], b"42")
            res = resolve_policy("tiny@1", base_resources={"cpu_threads": 1, "wall_seconds": 10, "memory_mib": 128})
            call = BoundCall(
                run_id=run["run_id"], op_id="op-c", capability_version="tiny@1",
                argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'r.txt').write_text('ok')", "{out.dir}"],
                inputs=[NamedInputEdge("inp", in_ref.ref, seq=0)],
                resolved=res, science_key=compute_science_key("tiny@1", code_closure="c", inputs=[]), budget_ref="b",
            )
            job = engine.submit(call)

            def counts() -> tuple[int, int, int]:
                ev = store.conn.execute("SELECT count(*) FROM events WHERE kind='job.terminal' AND subject_id=?", (job["job_id"],)).fetchone()[0]
                ob = store.conn.execute("SELECT count(*) FROM outbox WHERE idempotency_key=?", (f"job.terminal:{job['job_id']}",)).fetchone()[0]
                st = store.conn.execute("SELECT count(*) FROM budget_reservations WHERE job_id=? AND status='SETTLED'", (job["job_id"],)).fetchone()[0]
                return (ev, ob, st)

            # Simulated rolled-back tx leaves (0,0,0).
            try:
                with store.tx():
                    eid = store.append(run["run_id"], "job.terminal", "host", {"job_id": job["job_id"]}, subject_id=job["job_id"])
                    store.enqueue_outbox(f"job.terminal:{job['job_id']}", eid)
                    raise RuntimeError("injected rollback")
            except RuntimeError:
                pass
            self.assertEqual(counts(), (0, 0, 0))

            # Real commit produces (1,1,1); replay/reconcile stays (1,1,1).
            engine.launch(job["job_id"])
            done = engine.wait(job["job_id"], timeout_seconds=15.0)
            self.assertEqual(done["status"], "SUCCEEDED")
            self.assertEqual(counts(), (1, 1, 1))
            engine.reconcile(run["run_id"])
            self.assertEqual(counts(), (1, 1, 1))
            # Replay submit returns same job_id without duplicating anything.
            same = engine.submit(call)
            self.assertEqual(same["job_id"], job["job_id"])
            self.assertEqual(counts(), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
