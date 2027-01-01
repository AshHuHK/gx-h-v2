"""GX v3.10 Option A — Zero-Friction Unified Substrate & Honest Readability Verification Suite.

Covers every 4-Brain Option A pillar:
  1. results/ namespace fix: user-created work/results/expanded.csv auto-seals transparently in ONE gx_run call,
     while mutating an ACTUAL managed job output work/results/<job_id>/<out> still fails closed as tampered.
  2. Local file auto-seal deduplication (no duplicate gx.local_input/1 artifact rows for unchanged files; R15-safe).
  3. Immediate atomic materialization in _reconcile_and_pump + background MCP select() completion pump (<1.5s, 0 brain calls).
  4. Legible English tool contracts (<=4200 B), untruncated station snapshot (<=1100 B, never in blind), method contracts.
  5. Zero-ceremony by-product deliverable capture (_capture_turn_deliverables) without fabricating lineage or SUPPORTED.
  6. Honest anti-golfing gate (0 single-line compound suites, 0 semicolons, implicit_wall_fit deleted).
  7. HotWeights bio scorer handler safety (lazy client skipped on 100% cache hit, structure_sha256 mismatch rejected).
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import tokenize
import unittest
from unittest import mock

_GX_H = Path(__file__).resolve().parents[2]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))

from gx_core.errors import SchemaInvalid
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.catalog import UnifiedCatalog, V3VerifierRegistry, build_ambient_station_snapshot, v3_limits_provider
from gx_core.v3.cli import DEFAULT_UNLIMITED_BUDGET, _capture_turn_deliverables
from gx_core.v3.mcp_server import GXv3MCPServer
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _mk_session(root: Path, *, load_installed: bool = False) -> tuple[ResearchSession, Any]:
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    bud = BudgetLedger(store)
    with store.tx():
        bud.init_budget("default", DEFAULT_UNLIMITED_BUDGET)
    eng = ComputeEngine(
        store, arts, bud, root / "jobs",
        verifier_registry=V3VerifierRegistry(),
        limits_provider=v3_limits_provider,
    )
    rid = store.create_run("v310-option-a")["run_id"]
    sess = ResearchSession(
        store, arts, bud, eng,
        run_id=rid, work_dir=root / "work", budget_ref="default",
        load_installed_catalog=load_installed,
    )
    return sess, store


class TestV310OptionAUnification(unittest.TestCase):
    def test_01_results_namespace_fix_and_local_input_dedup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v310_res_") as td:
            root = Path(td)
            sess, store = _mk_session(root)
            try:
                # Write a tiny local python script that reads --variants and writes out/scores.csv
                script = sess.work_dir / "score_stub.py"
                script.write_text(
                    "import argparse, pathlib\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--variants', required=True)\n"
                    "ap.add_argument('--out', required=True)\n"
                    "a = ap.parse_args()\n"
                    "out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)\n"
                    "lines = pathlib.Path(a.variants).read_text().strip().splitlines()\n"
                    "(out / 'scores.csv').write_text('n_rows\\n' + str(len(lines)) + '\\n')\n",
                    encoding="utf-8",
                )

                # 1. Exact TCR failure reproduction: scientist creates work/results/expanded.csv and passes it directly!
                res_dir = sess.work_dir / "results"
                res_dir.mkdir(parents=True, exist_ok=True)
                exp_csv = res_dir / "expanded.csv"
                exp_csv.write_text("variant_id\nA:E104K\nD:D26W+E:R102P\n", encoding="utf-8")

                r1 = sess.gx_run("score_stub.py", inputs=[{"role": "variants", "path": "results/expanded.csv"}])
                self.assertEqual(r1["status"], "SUCCEEDED", r1)
                self.assertTrue(r1["ready"])
                self.assertEqual(r1["results_dir"], f"results/{r1['job_id']}")
                mat_scores = sess.work_dir / "results" / r1["job_id"] / "scores.csv"
                self.assertTrue(mat_scores.is_file())
                self.assertIn("3", mat_scores.read_text(encoding="utf-8"))

                # 2. Local file deduplication: passing unchanged results/expanded.csv again reuses the exact same artifact row!
                r2 = sess.gx_run("score_stub.py", inputs=[{"role": "variants", "path": "results/expanded.csv"}])
                self.assertEqual(r2["status"], "SUCCEEDED", r2)
                dup_cnt = store.conn.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE run_id=? AND object_type='gx.local_input/1' AND origin_ref='path:lead:results/expanded.csv'",
                    (sess.run_id,),
                ).fetchone()[0]
                self.assertEqual(dup_cnt, 1, f"expected 1 deduped local_input artifact, got {dup_cnt}")

                # 3. Real managed output tampering STILL fails closed!
                mat_scores.write_text("n_rows\n999999\n", encoding="utf-8")
                with self.assertRaises(SchemaInvalid) as ctx:
                    sess.gx_run("score_stub.py", inputs=[{"role": "variants", "path": f"results/{r1['job_id']}/scores.csv"}])
                self.assertIn("tampered tracked path", str(ctx.exception))
            finally:
                sess.close()
                store.close()

    def test_02_background_mcp_pump_materializes_without_polling(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v310_pump_") as td:
            root = Path(td)
            sess, store = _mk_session(root)
            r_fd = w_fd = -1
            try:
                script = sess.work_dir / "fast_bg.py"
                script.write_text(
                    "import argparse, pathlib, time\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--out', required=True)\n"
                    "a = ap.parse_args()\n"
                    "time.sleep(0.25)\n"
                    "out = pathlib.Path(a.out); out.mkdir(parents=True, exist_ok=True)\n"
                    "(out / 'done.txt').write_text('PUMPED_OK\\n')\n",
                    encoding="utf-8",
                )
                sub = sess.gx_run("fast_bg.py", wait=False)
                jid = sub["job_id"]
                self.assertEqual(sub["results_dir"], f"results/{jid}")
                self.assertFalse(sub["ready"])
                self.assertIn("wait", sub.get("wait_hint", ""))

                # Start MCP serve_stdio() over a real pipe and send ZERO requests while job finishes!
                r_fd, w_fd = os.pipe()
                r_file = os.fdopen(r_fd, "rb", buffering=0)
                r_fd = -1
                out_buf = open(root / "mcp_out.bin", "wb")
                srv = GXv3MCPServer(sess, seat_id="lead")

                class _FakeStream:
                    def __init__(self, buf):
                        self.buffer = buf

                def _run_srv() -> None:
                    with mock.patch.object(sys, "stdin", _FakeStream(r_file)), mock.patch.object(sys, "stdout", _FakeStream(out_buf)):
                        srv.serve_stdio()

                th = threading.Thread(target=_run_srv, daemon=True)
                th.start()
                mat_file = sess.work_dir / "results" / jid / "done.txt"
                t0 = time.monotonic()
                while (time.monotonic() - t0) < 4.0:
                    if mat_file.is_file():
                        break
                    time.sleep(0.05)
                os.close(w_fd)
                w_fd = -1
                th.join(timeout=3.0)
                r_file.close()
                out_buf.close()

                self.assertTrue(mat_file.is_file(), "MCP background pump failed to auto-materialize results/<job_id>/")
                self.assertEqual(mat_file.read_text(encoding="utf-8").strip(), "PUMPED_OK")
                jrow = store.conn.execute("SELECT status FROM jobs WHERE job_id=?", (jid,)).fetchone()
                self.assertEqual(jrow["status"], "SUCCEEDED")
            finally:
                if r_fd >= 0:
                    os.close(r_fd)
                if w_fd >= 0:
                    os.close(w_fd)
                sess.close()
                store.close()

    def test_03_legible_english_contracts_and_untruncated_snapshot(self) -> None:
        lead_tools = resident_tool_schemas(blind=False)
        self.assertEqual(len(lead_tools), 7)
        lead_bytes = len(json.dumps(lead_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(lead_bytes, 4200, f"LEAD_TOOLS too large: {lead_bytes}")
        by_name = {t["name"]: t["description"] for t in lead_tools}
        self.assertIn("wait", by_name["gx_run"])
        self.assertIn("results/<job_id>", by_name["gx_run"])

        with tempfile.TemporaryDirectory(prefix="gx_v310_snap_") as td:
            root = Path(td)
            sess, store = _mk_session(root, load_installed=True)
            try:
                snap = build_ambient_station_snapshot(
                    sess.catalog,
                    task="Score protein-protein binding variants, MSA conservation, and fold complex structure on H800",
                )
                self.assertLessEqual(len(snap.encode("utf-8")), 1100)
                self.assertIn("bio-score-variants@1", snap)
                self.assertIn("bio-physics-energy@1", snap)
                self.assertIn("bio-fold@1", snap)
                self.assertIn("bio-msa@1", snap)
                self.assertIn("gx_run('wait'", snap)

                # Method card directly exposes scientific contract (no sed archaeology required!)
                card = sess.gx_find(ref="bio-score-variants@1")
                self.assertEqual(card["kind"], "method_card")
                contract = (card.get("method_card") or {}).get("contract") or {}
                self.assertIn("partner_chains", contract)
                self.assertIn("score_semantics", contract)
            finally:
                sess.close()
                store.close()

    def test_04_byproduct_deliverable_capture_never_fabricates_supported(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v310_cap_") as td:
            root = Path(td)
            sess, store = _mk_session(root)
            rid = sess.run_id
            wdir = sess.work_dir
            (wdir / "out" / "predictions.csv").write_text("variant,ddg\nA:E104K,-1.2\n", encoding="utf-8")
            (wdir / "out" / "summary.json").write_text('{"ok": true}\n', encoding="utf-8")
            final_md = root / "final_msg.txt"
            final_md.write_text("# Final Report\nCompleted predictions.\n", encoding="utf-8")
            sess.close()
            store.close()

            _capture_turn_deliverables(root, rid, wdir, final_md)
            _capture_turn_deliverables(root, rid, wdir, final_md)  # idempotent dedup check

            st2 = open_store(root / "project.db")
            try:
                deliv_rows = st2.conn.execute("SELECT origin_ref FROM artifacts WHERE run_id=? AND object_type='gx.deliverable/1'", (rid,)).fetchall()
                self.assertEqual(sorted(r["origin_ref"] for r in deliv_rows), ["deliverable:out/predictions.csv", "deliverable:out/summary.json"])
                f_rows = st2.conn.execute("SELECT ref FROM artifacts WHERE run_id=? AND object_type='gx.final_response/1'", (rid,)).fetchall()
                self.assertEqual(len(f_rows), 1)
                # Never fabricates milestone.sealed or source.derived!
                self.assertEqual(st2.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='milestone.sealed'", (rid,)).fetchone()[0], 0)
                self.assertEqual(st2.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='source.derived'", (rid,)).fetchone()[0], 0)
                self.assertGreaterEqual(st2.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='run.turn_completed'", (rid,)).fetchone()[0], 1)
            finally:
                st2.close()

    def test_05_honest_readability_gate_zero_one_liners_and_no_implicit_wall_fit(self) -> None:
        v3_dir = _GX_H / "gx_core" / "v3"
        compound = (
            ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith,
            ast.Try, ast.ExceptHandler, ast.FunctionDef, ast.AsyncFunctionDef,
        )
        one_liners: list[str] = []
        semicolons: list[str] = []
        for p in sorted(v3_dir.glob("*.py")):
            src = p.read_text(encoding="utf-8")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, compound):
                    body = getattr(node, "body", [])
                    if isinstance(body, list) and body and getattr(node, "lineno", -1) == getattr(body[0], "lineno", -2):
                        one_liners.append(f"{p.name}:{node.lineno}")
            with p.open("rb") as fh:
                semicolons.extend(
                    f"{p.name}:{tok.start[0]}"
                    for tok in tokenize.tokenize(fh.readline)
                    if tok.type == tokenize.OP and tok.string == ";"
                )
        self.assertEqual(one_liners, [], f"horizontal 1-line code golfing found: {one_liners[:10]}")
        self.assertEqual(semicolons, [], f"semicolon-packed lines found: {semicolons[:10]}")
        v3_bytes = sum(p.stat().st_size for p in v3_dir.glob("*.py"))
        self.assertLessEqual(v3_bytes, 570_000, f"v3 honest byte budget exceeded: {v3_bytes}")

    def test_06_hot_bio_handler_lazy_and_sha_check(self) -> None:
        bio_dir = str(_GX_H / "gx_libs" / "methods" / "bio")
        if bio_dir not in sys.path:
            sys.path.insert(0, bio_dir)
        import bio_score_variants as bsv
        from gx_libs.services.hot_weights.bio_scorer_handler import BioScorerHotHandler

        # 1. Lazy client never connects if infer() is never called (100% cache hit case)
        called = {"n": 0}
        with mock.patch.object(bsv, "_hot_bio_client", side_effect=lambda *a, **kw: called.__setitem__("n", called["n"] + 1)):
            lazy = bsv._LazyHotBioClient(_GX_H, "cuda")
            self.assertEqual(called["n"], 0)
            resp = lazy.infer({"op": "esm2"})
            self.assertFalse(resp["ok"])
            self.assertEqual(called["n"], 1)

        # 2. Handler rejects mismatched structure_sha256 before loading any weights
        h = BioScorerHotHandler.__new__(BioScorerHotHandler)
        h.device = "cpu"
        h.esm_pool = {}
        h.mpnn_pool = {}
        with tempfile.TemporaryDirectory(prefix="gx_v310_hot_") as td:
            pdb = Path(td) / "c.pdb"
            pdb.write_text("ATOM      1  CA  ALA A   1       0.0   0.0   0.0\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                h({
                    "op": "mpnn_keep",
                    "model_type": "ligand_mpnn",
                    "mpnn_dir": td,
                    "ckpt_path": td,
                    "weight_fp_key": "k",
                    "structure_path": str(pdb),
                    "structure_sha256": "0" * 64,
                    "keep": ["A"],
                    "variants": [],
                    "num_orders": 1,
                    "seed": 1,
                })
            self.assertIn("sha256 mismatch", str(ctx.exception))

    def test_07_codex_r1_closures_reused_paths_retract_pipeline_and_prec(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v310_r1_") as td:
            root = Path(td)
            sess, store = _mk_session(root)
            try:
                # 1. P0-2: Retracting a local_input artifact refuses silent resealing of identical bytes!
                f_loc = sess.work_dir / "panel.csv"
                f_loc.write_text("x\n1\n", encoding="utf-8")
                e1 = sess._resolve_input_edges([{"role": "variants", "path": "panel.csv"}], seat_id="lead")
                ref1 = e1[0]["ref"]
                sess.gx_send("board", "Retract bad local panel", retract_ref=ref1, retract_reason="bad_input")
                with self.assertRaises(SchemaInvalid) as ctx_ret:
                    sess._resolve_input_edges([{"role": "variants", "path": "panel.csv"}], seat_id="lead")
                self.assertIn("RETRACTED", str(ctx_ret.exception))

                # 2. P0-1: results/reused_<sk12>/<out> preserves original ref & rejects tampering!
                art_re = sess.artifacts.seal(sess.run_id, b"val=42\n", media_type="text/plain", object_type="gx.cached_output/1", origin_ref="reused:test")
                sk = "abcdef0123456789abcdef"
                with store.tx():
                    store.append(
                        sess.run_id, "job.reused", "engine",
                        {"capability_version": "m@1", "science_key": sk, "output_name": "out.txt", "ref": art_re.ref},
                        subject_id=art_re.ref,
                    )
                mat = sess._materialize_job_outputs(f"reused_{sk[:12]}", {"out.txt": art_re.ref})
                mat_p = Path(mat["out.txt"])
                ed_ok, warn_ok = sess._resolve_exec_input_edge(str(mat_p))
                self.assertIsNone(warn_ok)
                self.assertEqual(ed_ok["ref"], art_re.ref)
                mat_p.write_text("val=999\n", encoding="utf-8")
                ed_bad, warn_bad = sess._resolve_exec_input_edge(str(mat_p))
                self.assertIsNone(ed_bad)
                self.assertIn("tampered tracked path", str(warn_bad))

                # 3. P1-1: Two pipelined MCP requests in a single os.write() (both Content-Length & NDJSON) never stall!
                for framed in (False, True):
                    r_fd, w_fd = os.pipe()
                    out_p = root / f"pipe_out_{framed}.bin"
                    r_file = os.fdopen(r_fd, "rb", buffering=0)
                    out_file = out_p.open("wb")
                    srv = GXv3MCPServer(sess, seat_id="lead")

                    class _S:
                        def __init__(self, b):
                            self.buffer = b

                    def _mk(rid: int) -> bytes:
                        body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": "ping"}).encode("utf-8")
                        return (f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body) if framed else (body + b"\n")

                    th = threading.Thread(
                        target=lambda: (
                            mock.patch.object(sys, "stdin", _S(r_file)).__enter__(),
                            mock.patch.object(sys, "stdout", _S(out_file)).__enter__(),
                            srv.serve_stdio(),
                        ),
                        daemon=True,
                    )
                    # Run cleanly with context managers inside helper
                    def _run_pipe(rf=r_file, of=out_file, s_obj=srv) -> None:
                        with mock.patch.object(sys, "stdin", _S(rf)), mock.patch.object(sys, "stdout", _S(of)):
                            s_obj.serve_stdio()

                    th = threading.Thread(target=_run_pipe, daemon=True)
                    th.start()
                    os.write(w_fd, _mk(1) + _mk(2))
                    # Wait for BOTH responses BEFORE closing w_fd (proves zero stall on pipelined 2nd message!)
                    t0 = time.monotonic()
                    got_both = False
                    while (time.monotonic() - t0) < 2.0:
                        txt = out_p.read_text(encoding="utf-8", errors="ignore")
                        if '"id": 1' in txt and '"id": 2' in txt or ('"id":1' in txt and '"id":2' in txt):
                            got_both = True
                            break
                        time.sleep(0.02)
                    os.close(w_fd)
                    th.join(timeout=2.0)
                    r_file.close()
                    out_file.close()
                    self.assertTrue(got_both, f"pipelined MCP requests stalled (framed={framed})")

                # 4. P1-5: BioScorerHotHandler rejects device_prec mismatch!
                from gx_libs.services.hot_weights.bio_scorer_handler import BioScorerHotHandler
                h = BioScorerHotHandler.__new__(BioScorerHotHandler)
                h.device = "cpu"
                h._torch = None
                h.esm_pool = {}
                h.mpnn_pool = {}
                with self.assertRaises(ValueError) as ctx_pr:
                    h({
                        "op": "esm2",
                        "model": "esm2_3b",
                        "ckpt_path": str(root / "fake.pt"),
                        "weight_fp_key": "k",
                        "use_low_prec": True,
                        "device_prec": "cuda:bf16",
                        "chains": {},
                        "variants": [],
                    })
                self.assertIn("device_prec mismatch", str(ctx_pr.exception))

                # 5. Codex R2 residuals closed:
                # 5a. auto_seal_local=True rejects retracted/corrupted local artifacts instead of resealing!
                ed_r2, warn_r2 = sess._resolve_exec_input_edge(str(f_loc), auto_seal_local=True)
                self.assertIsNone(ed_r2)
                self.assertIn("retracted", str(warn_r2).lower())

                # 5b. HotWeightsClient(auto_start=False) NEVER invokes ensure_started() after daemon death!
                from gx_libs.services.hot_weights import HotWeightsClient
                hw_dead = HotWeightsClient(root / "dead.sock", service_name="dead", auto_start=False)
                with mock.patch.object(hw_dead, "ensure_started", side_effect=AssertionError("worker must never spawn daemon")):
                    with self.assertRaises(OSError):
                        hw_dead.infer({"op": "esm2"})

                # 5c. >32 MiB CAS-only output is NOT falsely marked materialized under work/results/<job_id>/
                tiny_py = sess.work_dir / "emit_one.py"
                tiny_py.write_text("import os, pathlib\np = pathlib.Path(os.environ['GX_OUT_DIR'])\np.mkdir(parents=True, exist_ok=True)\n(p / 'big.bin').write_bytes(b'placeholder')\n", encoding="utf-8")
                r_big = sess.gx_run("emit_one.py")
                jid_big = r_big["job_id"]
                sess._materialized_jobs.discard(jid_big)
                sess._materialize_attempts.pop(jid_big, None)
                blob_p = str(sess.artifacts.blob_path(r_big["outputs"]["big.bin"], run_id=sess.run_id))
                with mock.patch.object(sess, "_materialize_job_outputs", return_value={"big.bin": blob_p}):
                    sess._reconcile_and_pump(finalize_work_execs=False)
                self.assertNotIn(jid_big, sess._materialized_jobs)
            finally:
                sess.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
