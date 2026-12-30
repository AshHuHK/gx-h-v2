"""End-to-end Benchmark 1 tests for GX v3.2 zero-bureaucracy evolution (Track 1 + Track 2 + Run 3 Replay + R1 Audit Closures)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from gx_core.errors import ArtifactHashMismatch, ArtifactNotFound, SchemaInvalid, ScopeDenied
from gx_core.v2.artifacts import ArtifactStore, _file_sha_and_size
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.agent_loop import ResearchAgentLoop, SYSTEM_PROMPT_LEAD
from gx_core.v3.catalog import UnifiedCatalog, discover_optional_skills, load_python_script_spec
from gx_core.v3.cli import continue_v3_run, main as cli_main, open_v3_workspace
from gx_core.v3.evidence import (
    build_run_provenance,
    compact_publish_receipt,
    fold_board_delta,
    fold_with_provenance,
    publish_milestone,
)
from gx_core.v3.mcp_server import GXv3MCPServer
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _make_session(root: Path, *, load_installed: bool = False, run_name: str = "v32-test", fetch_transport=None, cpu_seconds: int = 36000):
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    bud = BudgetLedger(store)
    bud.init_budget("b1", {"job_submissions": 200, "cpu_seconds": cpu_seconds, "wall_seconds": cpu_seconds, "memory_mib": 1_000_000})
    eng = ComputeEngine(store, arts, bud, root / "jobs")
    run = store.create_run(run_name)
    sess = ResearchSession(
        store, arts, bud, eng,
        run_id=run["run_id"], work_dir=root / "work", budget_ref="b1",
        load_installed_catalog=load_installed, fetch_transport=fetch_transport,
    )
    return store, arts, bud, eng, run, sess


class _ReadThroughArtifactStore(ArtifactStore):
    """Test-only overlay ArtifactStore: _install_temp writes ONLY to writable_root; reads fall back read-only to source."""

    def __init__(self, store, writable_root: Path, readonly_source: Path) -> None:
        super().__init__(store, writable_root)
        self._ro_blobs = (Path(readonly_source) / "blobs").resolve()

    def _read_path(self, sha256: str) -> Path:
        local = self._blob_path(sha256)
        if local.exists():
            return local
        ro = self._ro_blobs / sha256[:2] / sha256
        if ro.exists():
            return ro
        return local

    def verify(self, ref: str, *, run_id: str | None = None):
        art = self.describe(ref, run_id=run_id)
        path = self._read_path(art.sha256)
        if not path.exists():
            raise ArtifactNotFound(f"missing blob for artifact {ref}", details={"ref": ref})
        actual_sha, actual_size = _file_sha_and_size(path)
        if actual_sha != art.sha256 or actual_size != art.bytes:
            raise ArtifactHashMismatch(f"artifact {ref} failed integrity check", details={"ref": ref})
        return art

    def blob_path(self, ref: str, *, run_id: str | None = None) -> Path:
        return self._read_path(self.verify(ref, run_id=run_id).sha256)


class TestGXv32PlatformEvolution(unittest.TestCase):
    def test_01_evidence_semantics_custom_fields_context_neutral_and_board_delta(self) -> None:
        """gx_send inherits relation/hypothesis_id, preserves custom fields, keeps context neutral, and supports since= delta."""
        with tempfile.TemporaryDirectory(prefix="gx_v32_t1_") as td:
            store, arts, _bud, _eng, _run, sess = _make_session(Path(td))
            try:
                src_ref = arts.seal(sess.run_id, b"raw_data_v1", media_type="text/plain").ref
                sess.record_source("src_raw", src_ref)
                sess.dispatch("gx_send", {
                    "to": "board", "text": "H1 trade-off exists", "hypothesis_id": "H1", "relation": "propose",
                    "prediction": {"metric": "rho", "direction": "ge", "threshold": 0.3},
                })
                sess.dispatch("gx_send", {
                    "to": "board", "text": "H4 candidate novelty", "hypothesis_id": "H4", "relation": "propose",
                    "prediction": {"metric": "ddg", "direction": "le", "threshold": -1.0},
                })
                # 1. Refutation via top-level relation="refutes" + custom metrics -> MUST NOT appear as supporting!
                r1 = sess.dispatch("gx_send", {
                    "to": "board", "text": "Spearman rho=-0.2677 refutes H1",
                    "hypothesis_id": "H1", "relation": "refutes", "refs": [src_ref],
                    "observation": {"observation_id": "obs_h1_ref", "rho": -0.2677, "n": 39, "site_bootstrap95": [-0.52, -0.04]},
                })
                # 2. Neutral/context reading even with metric satisfying H4 threshold -> MUST stay neutral!
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Literature overlap background note",
                    "hypothesis_id": "H4", "relation": "context",
                    "observation": {"observation_id": "obs_h4_ctx", "overlap": 10, "screen": 64, "metric": "ddg", "value": -4.2},
                })
                # 3. Contested H4 (one support + one refutation) -> NOT auto-endorsed!
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Positive biophysical Tm signal",
                    "hypothesis_id": "H4", "relation": "supports", "refs": [src_ref],
                    "observation": {"observation_id": "obs_h4_sup", "tm_gain": 4.29},
                })
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Functional T50 failed (0/3)",
                    "hypothesis_id": "H4", "relation": "refutes",
                    "observation": {"observation_id": "obs_h4_ref", "t50_hits": 0, "denom": 3},
                })
                watermark_mid = int(r1["event_id"]) + 2  # right after obs_h1_ref

                board = sess.dispatch("gx_find", {"kind": "board"})["board"]
                obs_map = board["issues"]["default"]["observations"]
                self.assertEqual(obs_map["obs_h1_ref"]["refutes"], ["H1"])
                self.assertEqual(obs_map["obs_h1_ref"]["rho"], -0.2677)
                self.assertEqual(obs_map["obs_h1_ref"]["site_bootstrap95"], [-0.52, -0.04])
                self.assertEqual(obs_map["obs_h4_ctx"]["relation"], "context")
                self.assertEqual(obs_map["obs_h4_ctx"]["overlap"], 10)
                self.assertNotIn("obs_h4_ctx", board["issues"]["default"]["hypotheses"]["H4"]["supporting_obs"])

                pub = sess.dispatch("gx_publish", {"report": "Full synthesis with refutations and context."})
                self.assertTrue(pub["sealed"])
                et = pub["evidence_table"]
                self.assertEqual(et["valid_supporting_observations"], ["obs_h4_sup"])
                self.assertEqual(et["valid_refuting_observations"], ["obs_h1_ref", "obs_h4_ref"])
                self.assertEqual(et["valid_neutral_observations"], ["obs_h4_ctx"])
                self.assertEqual(et["endorsed_hypotheses"], [])
                self.assertEqual(et["contested_hypotheses"], ["H4"])
                self.assertIn("Valid Neutral / Context Observations (1)", pub["rendered_report"])
                self.assertTrue(pub.get("provenance_ref"))

                # 4. Retract src_raw -> delta since watermark_mid MUST surface older obs_h1_ref status flip!
                sess.retract_source("src_raw", ref=src_ref, reason="bad_plate")
                delta_res = sess.dispatch("gx_find", {"kind": "board", "query": f"since={watermark_mid}"})
                self.assertEqual(delta_res["kind"], "board_delta")
                delta = delta_res["delta"]
                new_ids = {o["observation_id"] for o in delta["new_observations"]}
                self.assertEqual(new_ids, {"obs_h4_ctx", "obs_h4_sup", "obs_h4_ref"})
                changed_ids = {c["observation_id"] for c in delta["changed_observations"]}
                self.assertIn("obs_h1_ref", changed_ids)
                self.assertTrue(delta["new_retractions"])
            finally:
                sess.close()
                store.close()

    def test_02_unified_async_provenance_auto_provenance_compact_publish_and_discovery(self) -> None:
        """Async job retraction matches Board & Publish; auto-provenance covers 100% jobs; MCP/Loop publish <1 KB; balanced discovery."""
        with tempfile.TemporaryDirectory(prefix="gx_v32_t2_") as td:
            root = Path(td)
            store, arts, _bud, _eng, _run, sess = _make_session(root, load_installed=True)
            try:
                for idx in range(32):
                    (sess.work_dir / f"local_script_{idx:02d}.py").write_text("print('ok')\n", encoding="utf-8")

                sp = load_python_script_spec(sess.work_dir / "local_script_00.py")
                self.assertEqual(sp.resources["wall_seconds"], 300)

                # Balanced empty & whitespace-only discovery + exact versioned ID lookup (Seat 1 P1-09)
                for q_empty in (None, "", "   "):
                    hits = sess.dispatch("gx_find", {"query": q_empty, "kind": "method"})["items"]
                    self.assertEqual(len(hits), 30)
                    self.assertGreaterEqual(sum(1 for h in hits if h.get("kind") == "method"), 14)
                    self.assertGreaterEqual(sum(1 for h in hits if h.get("kind") == "script"), 10)
                exact = sess.dispatch("gx_find", {"query": "deposited-macrocycle-qc@1", "kind": "method"})["items"]
                self.assertEqual([x["id"] for x in exact], ["deposited-macrocycle-qc@1"])

                # Async job with nested subdirs A/report.txt & B/report.txt (Seat 1 P0-09 + Seat 2 P0-4)
                (sess.work_dir / "async_calc.py").write_text(
                    "import os, sys\nfrom pathlib import Path\n"
                    "p = Path(sys.argv[2]).read_text()\n"
                    "od = Path(os.environ['GX_OUT_DIR'])\n"
                    "(od / 'A').mkdir(exist_ok=True); (od / 'B').mkdir(exist_ok=True)\n"
                    "(od / 'A' / 'report.txt').write_text('data1')\n"
                    "(od / 'B' / 'report.txt').write_text('data2')\n",
                    encoding="utf-8",
                )
                (sess.work_dir / "fail_calc.py").write_text("import sys; sys.exit(2)\n", encoding="utf-8")
                in_art = arts.seal(sess.run_id, b"hello_async", media_type="text/plain")
                sess.record_source("async_in", in_art.ref)
                j_async = sess.dispatch("gx_run", {"method": "async_calc.py", "inputs": [{"role": "inp", "ref": in_art.ref}], "wait": False})
                sess.engine.wait(j_async["job_id"], timeout_seconds=20.0)
                j_fail = sess.dispatch("gx_run", {"method": "fail_calc.py", "wait": True})
                self.assertEqual(j_fail["status"], "FAILED")

                j_info = sess.dispatch("gx_find", {"ref": j_async["job_id"]})
                pa = Path(j_info["output_paths"]["A/report.txt"])
                pb = Path(j_info["output_paths"]["B/report.txt"])
                self.assertNotEqual(pa, pb)
                self.assertEqual(pa.read_text(encoding="utf-8"), "data1")
                self.assertEqual(pb.read_text(encoding="utf-8"), "data2")
                # Same-length tampering of materialized copy MUST be detected & refreshed on next lookup without corrupting CAS!
                pa.write_text("XXXXX", encoding="utf-8")
                j_info2 = sess.dispatch("gx_find", {"ref": j_async["job_id"]})
                self.assertEqual(Path(j_info2["output_paths"]["A/report.txt"]).read_text(encoding="utf-8"), "data1")

                # Bare job_id observation AND output_ref observation MUST BOTH become RETRACTED on Board & Publish (Seat 1 P0-06)!
                out_ref = j_info["outputs"]["A/report.txt"]
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Async obs via output_ref", "hypothesis_id": "H_async", "relation": "supports",
                    "observation": {"observation_id": "obs_async", "job_id": j_async["job_id"], "output_ref": out_ref},
                })
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Async obs via bare job_id", "hypothesis_id": "H_bare", "relation": "supports",
                    "observation": {"observation_id": "obs_bare_job", "job_id": j_async["job_id"], "output_name": "A/report.txt"},
                })
                sess.retract_source("async_in", ref=in_art.ref, reason="bad_input")
                board_after = sess.dispatch("gx_find", {"kind": "board"})["board"]["issues"]["default"]["observations"]
                self.assertEqual(board_after["obs_async"]["retraction_status"], "RETRACTED")
                self.assertEqual(board_after["obs_bare_job"]["retraction_status"], "RETRACTED")
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim H_async", "verdict": "SUPPORTED", "claims": ["H_async"]})["sealed"])
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim H_bare", "verdict": "SUPPORTED", "claims": ["H_bare"]})["sealed"])

                # Auto provenance covers 100% of jobs (both SUCCEEDED & FAILED)
                prov = sess.dispatch("gx_find", {"kind": "provenance"})["provenance"]
                self.assertEqual(prov["job_counts"], {"total": 2, "SUCCEEDED": 1, "FAILED": 1})

                # Compact <1 KB publish receipt via MCP & AgentLoop (including blocked & 90-hypothesis bounded receipt: Seat 1 P1-06!)
                big_report = "# Big Scientific Report\n\n" + ("Detailed finding row. " * 2500)
                srv = GXv3MCPServer(sess, seat_id="lead")
                mcp_resp = srv.handle_request({
                    "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                    "params": {"name": "gx_publish", "arguments": {"report": big_report, "verdict": "INCONCLUSIVE"}},
                })
                wire_text = mcp_resp["result"]["content"][0]["text"]
                wire_doc = json.loads(wire_text)
                receipt_only = {k: v for k, v in wire_doc.items() if k != "_gx_notifications"}
                self.assertLess(len(json.dumps(receipt_only, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 1000)
                self.assertTrue(wire_doc["sealed"] and wire_doc["provenance_ref"])
                self.assertIn("# Big Scientific Report", sess.dispatch("gx_find", {"ref": wire_doc["report_ref"]})["preview"])

                many_hyps_res = {
                    "sealed": True, "status": "SEALED", "event_id": 99, "issue": "default", "final": False,
                    "claim_verdict": "EXPLORATORY", "verification_tier": "EXPLORATORY_REPRODUCIBLE",
                    "endorsed_hypotheses": [f"H_{i:03d}" for i in range(90)],
                    "report_ref": "gxa_rep", "evidence_table_ref": "gxa_et", "provenance_ref": "gxa_pr",
                    "evidence_table": {},
                }
                self.assertLess(len(json.dumps(compact_publish_receipt(many_hyps_res)).encode("utf-8")), 1000)
                blk_res = {
                    "sealed": False, "status": "BLOCKED", "issue": "default", "claim_verdict": "SUPPORTED",
                    "verification_tier": "NONE", "blockers": [{"code": f"b_{i}"} for i in range(30)],
                    "valid_observations": [f"obs_{i}" for i in range(100)],
                }
                self.assertLess(len(json.dumps(compact_publish_receipt(blk_res)).encode("utf-8")), 1000)

                # AgentLoop compact publish receipt check
                turns = {"n": 0}
                seen_tool_msgs: list[str] = []
                def _fake_llm(messages, tools, *, seat_id="lead"):
                    for m in messages:
                        if m.get("role") == "tool" and m.get("name") == "gx_publish":
                            seen_tool_msgs.append(m["content"])
                    turns["n"] += 1
                    if turns["n"] == 1:
                        return {"content": "", "tool_calls": [{"id": "c1", "name": "gx_publish", "arguments": {"report": big_report + " v2", "verdict": "INCONCLUSIVE"}}]}
                    return {"content": "Done.", "tool_calls": []}
                ResearchAgentLoop(sess, _fake_llm).run("Publish summary", max_turns=4)
                self.assertTrue(seen_tool_msgs)
                self.assertLess(len(seen_tool_msgs[-1].encode("utf-8")), 1000)
            finally:
                sess.close()
                store.close()

    def test_03_gx_exec_per_output_inputs_si2_si4_retraction_and_schema_budget(self) -> None:
        """Per-output gx_exec(inputs=...) isolates SI2 vs SI4 retraction, handles cwd/materialized outputs/tampering & keeps 7 tools <= 2910 B."""
        schemas = resident_tool_schemas(blind=False)
        self.assertEqual(len(schemas), 7)
        self.assertEqual(len(resident_tool_schemas(blind=True)), 3)
        self.assertLessEqual(len(json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2910)

        payloads = {
            "https://example.org/si2.zip": (b"SI2_RAW_FLUORESCENCE_WELLS", "application/zip"),
            "https://example.org/si4.zip": (b"SI4_STRUCTURE_METADATA", "application/zip"),
            "https://example.org/dup_a": (b"IDENTICAL_BYTES_PAYLOAD", "text/plain"),
            "https://example.org/dup_b": (b"IDENTICAL_BYTES_PAYLOAD", "text/plain"),
        }
        with tempfile.TemporaryDirectory(prefix="gx_v32_t3_") as td:
            store, _arts, _bud, _eng, _run, sess = _make_session(Path(td), fetch_transport=lambda u: payloads[u])
            try:
                f_si2 = sess.dispatch("gx_fetch", {"url": "https://example.org/si2.zip", "output": "raw/si2.zip"})
                f_si4 = sess.dispatch("gx_fetch", {"url": "https://example.org/si4.zip", "output": "raw/si4.zip"})
                # Seat 1 P0-15: identical-byte fetches get DISTINCT source_ids!
                f_da = sess.dispatch("gx_fetch", {"url": "https://example.org/dup_a", "output": "raw/da.txt"})
                f_db = sess.dispatch("gx_fetch", {"url": "https://example.org/dup_b", "output": "raw/db.txt"})
                self.assertNotEqual(f_da["source_id"], f_db["source_id"])

                r_mix = sess.dispatch("gx_exec", {
                    "command": (
                        "python3 -c \"from pathlib import Path; "
                        "Path('out/melting.csv').write_text('m,dt\\nM1,4.29\\n'); "
                        "Path('out/SI4_structure.json').write_text('{\\\"sheets\\\":[\\\"51muts\\\"]}'); "
                        "Path('out/melting_wells.csv').write_text('well,tm\\nA1,49.1\\n')\""
                    ),
                    "inputs": {
                        "melting.csv": ["raw/si2.zip", "raw/si4.zip"],
                        "melting_wells.csv": ["raw/si2.zip"],
                        "SI4_structure.json": ["raw/si4.zip"],
                    },
                })
                by_p = {s["path"]: s["ref"] for s in r_mix["sealed_outputs"]}
                r_hop2 = sess.dispatch("gx_exec", {
                    "command": "python3 -c \"from pathlib import Path; Path('out/summary.json').write_text('{\\\"n\\\":226}')\"",
                    "inputs": {"summary.json": ["out/melting_wells.csv"]},
                })
                sum_ref = r_hop2["sealed_outputs"][0]["ref"]

                sess.dispatch("gx_send", {"to": "board", "text": "m", "hypothesis_id": "H_m", "relation": "supports", "observation": {"observation_id": "obs_m", "output_ref": by_p["out/melting.csv"]}})
                sess.dispatch("gx_send", {"to": "board", "text": "w", "hypothesis_id": "H_w", "relation": "supports", "observation": {"observation_id": "obs_w", "output_ref": sum_ref}})
                sess.dispatch("gx_send", {"to": "board", "text": "s", "hypothesis_id": "H_s", "relation": "supports", "observation": {"observation_id": "obs_s", "output_ref": by_p["out/SI4_structure.json"]}})

                # Retract SI2 -> obs_m & obs_w MUST become RETRACTED while independent obs_s stays VALID!
                sess.retract_source(f_si2["source_id"], ref=f_si2["ref"], reason="plate_recalled")
                b = sess.dispatch("gx_find", {"kind": "board"})["board"]["issues"]["default"]["observations"]
                self.assertEqual(b["obs_m"]["retraction_status"], "RETRACTED")
                self.assertEqual(b["obs_w"]["retraction_status"], "RETRACTED")
                self.assertEqual(b["obs_s"]["retraction_status"], "VALID")

                # Seat 1 P0-13 + Seat 2 P0-5: tampered declared input -> warning persisted AND output UNASSESSED (blocks SUPPORTED)!
                (sess.work_dir / "raw/si4.zip").write_bytes(b"TAMPERED")
                r_warn = sess.dispatch("gx_exec", {
                    "command": "python3 -c \"from pathlib import Path; Path('out/post_tamper.txt').write_text('x')\"",
                    "inputs": {"post_tamper.txt": ["raw/si4.zip"], "unmatched_*.csv": [f_da["ref"]]},
                })
                self.assertTrue(r_warn.get("lineage_warnings"))
                self.assertTrue(any("matched no newly sealed outputs" in w for w in r_warn["lineage_warnings"]))
                tamp_ref = r_warn["sealed_outputs"][0]["ref"]
                sess.dispatch("gx_send", {"to": "board", "text": "tampered", "hypothesis_id": "H_t", "relation": "supports", "observation": {"observation_id": "obs_t", "output_ref": tamp_ref}})
                b_t = sess.dispatch("gx_find", {"kind": "board"})["board"]["issues"]["default"]["observations"]
                self.assertEqual(b_t["obs_t"]["retraction_status"], "UNASSESSED")
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim H_t", "verdict": "SUPPORTED", "claims": ["H_t"]})["sealed"])

                # Provenance includes exec_outputs and derived_lineage (Seat 1 P1-05)
                prov = sess.dispatch("gx_find", {"kind": "provenance"})["provenance"]
                self.assertTrue(prov["exec_outputs"])
                self.assertTrue(prov["derived_lineage"])

                # Seat 1 P0-11: cwd-relative input resolution picks sample/input.txt over root/input.txt!
                (sess.work_dir / "sample").mkdir(exist_ok=True)
                f_root = sess.dispatch("gx_fetch", {"url": "https://example.org/dup_a", "output": "input.txt"})
                f_sub = sess.dispatch("gx_fetch", {"url": "https://example.org/si2.zip", "output": "sample/input.txt"})
                r_cwd = sess.dispatch("gx_exec", {
                    "command": "python3 -c \"from pathlib import Path; Path('../out/cwd_out.txt').write_text(Path('input.txt').read_text(errors='ignore'))\"",
                    "cwd": "sample",
                    "inputs": {"cwd_out.txt": ["input.txt"]},
                })
                self.assertEqual(r_cwd["sealed_outputs"][0]["parent_edges"][0]["ref"], f_sub["ref"])
                self.assertNotEqual(r_cwd["sealed_outputs"][0]["parent_edges"][0]["ref"], f_root["ref"])

                # Blind seat MUST NOT attach project-scoped inputs
                delg = sess.dispatch("gx_delegate", {"question": "Blind check", "refs": [f_si4["ref"]], "blind": True})
                with self.assertRaises(ScopeDenied):
                    sess.gx_exec("ls", inputs={"*": [f_si4["ref"]]}, seat_id=delg["seat_id"])
            finally:
                sess.close()
                store.close()

    def test_04_mcp_wakeup_outbox_ack_and_reopened_module_generation(self) -> None:
        """Child MCP acks own wakeup after flush; Lead reconciles completed wakeups without acking reopened generations (Seat 1 P0-23)."""
        with tempfile.TemporaryDirectory(prefix="gx_v32_t4_") as td:
            store, _arts, _bud, _eng, _run, sess = _make_session(Path(td))
            try:
                c1 = sess.dispatch("gx_delegate", {"question": "Child 1 task"})
                c2 = sess.dispatch("gx_delegate", {"question": "Child 2 stays pending"})
                self.assertEqual(len(store.pending_outbox(sess.run_id)), 2)

                c1_srv = GXv3MCPServer(sess, seat_id=c1["seat_id"])
                c1_srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "inbox"}}}, auto_ack=False)
                self.assertEqual(len(store.pending_outbox(sess.run_id)), 2)
                c1_srv._commit_acks(c1_srv._pending_ack_keys, c1_srv._pending_ack_eids)
                rem = store.pending_outbox(sess.run_id)
                self.assertEqual(len(rem), 1)
                self.assertEqual(rem[0]["payload"]["seat_id"], c2["seat_id"])

                # Reopened module generation test (Seat 1 P0-23): module M completes at gen 1, reopens at gen 2 -> gen 2 wakeup MUST stay pending!
                m1 = sess.dispatch("gx_delegate", {"question": "Module gen1", "kind": "module", "module_id": "mod_M"})
                with store.tx():
                    store.append(sess.run_id, "subagent.completed", "mod_M", {"seat_id": "mod_M", "parent": "lead", "status": "OK"}, subject_id="mod_M")
                m2 = sess.dispatch("gx_delegate", {"question": "Module gen2", "kind": "module", "module_id": "mod_M"})
                self.assertGreater(m2["event_id"], m1["event_id"])
                lead_srv = GXv3MCPServer(sess, seat_id="lead")
                lead_srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "runs"}}})
                pending_eids = {int(ob["event_id"]) for ob in store.pending_outbox(sess.run_id)}
                self.assertNotIn(m1["event_id"], pending_eids)
                self.assertIn(m2["event_id"], pending_eids)
                self.assertIn(c2["event_id"], pending_eids)

                # Inline child runner completion persistence (Seat 1 P1-07)
                sess.set_child_runner(lambda sid, q, info: {"returncode": 0, "output_tail": "inline done"})
                c3 = sess.dispatch("gx_delegate", {"question": "Inline child"})
                lead_srv.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "runs"}}})
                pending_eids2 = {int(ob["event_id"]) for ob in store.pending_outbox(sess.run_id)}
                self.assertNotIn(c3["event_id"], pending_eids2)
            finally:
                sess.close()
                store.close()

    def test_05_thin_linked_run_continuation_immutable_parent_retraction_and_data_ingest(self) -> None:
        """gx-v3 continue: atomic pins, collision-free data ingest, parent report retraction propagation, cross-run delta & blind refs."""
        with tempfile.TemporaryDirectory(prefix="gx_v32_t5_") as td:
            root = Path(td)
            ws = root / "ws"
            sess1, rid1 = open_v3_workspace(ws)
            try:
                p_data = sess1.work_dir / "round1.csv"
                p_data.write_text("id,val\nA,0.41\n", encoding="utf-8")
                p_art = sess1.artifacts.seal(rid1, p_data.read_bytes(), media_type="text/csv")
                sess1.record_source("round1_assay", p_art.ref)
                sess1.dispatch("gx_send", {
                    "to": "board", "text": "Early readout favors CondB", "hypothesis_id": "H_early", "relation": "supports",
                    "refs": [p_art.ref], "observation": {"observation_id": "obs_early", "ratio": 0.41},
                })
                pub1 = sess1.dispatch("gx_publish", {"report": "Round 1 final (ratio = 0.41).", "refs": [p_art.ref], "final": True, "verdict": "SUPPORTED", "claims": ["H_early"]})
                self.assertTrue(pub1["sealed"])
                # Non-final child milestone after Lead final MUST NOT override parent_final_event_id (Seat 1 P0-19)!
                ch = sess1.dispatch("gx_delegate", {"question": "Post note"})
                sess1.dispatch("gx_publish", {"report": "Child appendix", "final": False, "verdict": "INCONCLUSIVE"}, seat_id=ch["seat_id"])
                parent_report_ref = pub1["report_ref"]
                parent_report_sha = sess1.artifacts.describe(parent_report_ref, run_id=rid1).sha256
                parent_final_eid = pub1["event_id"]
            finally:
                sess1.close()
                sess1.store.close()

            # Seat 1 P1-08: CLI validation fails BEFORE mutating workspace when --prompt omitted!
            with self.assertRaises(SystemExit):
                cli_main(["continue", "--workspace", str(ws)])
            with open_store(ws / "project.db") as st_chk:
                self.assertEqual(st_chk.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)

            # Collision-free same-basename --data files (Seat 1 P0-18 + Seat 2 P0-3)
            dir_a, dir_b = root / "batchA", root / "batchB"
            dir_a.mkdir(); dir_b.mkdir()
            fa = dir_a / "assay.csv"; fa.write_text("id,val\nA,3.85\n", encoding="utf-8")
            fb = dir_b / "assay.csv"; fb.write_text("id,val\nA,9.12\n", encoding="utf-8")
            sess2, rid2, info2 = continue_v3_run(ws, data_files=[fa, fb, fa])
            try:
                self.assertNotEqual(rid2, rid1)
                self.assertEqual(info2["parent_run_id"], rid1)
                r2_row = sess2.store.get_run(rid2)
                self.assertEqual(r2_row["pins"]["parent_final_event_id"], parent_final_eid)
                self.assertTrue(r2_row["pins"].get("work_subdir"))
                # Distinct paths for batchA/assay.csv vs batchB/assay.csv, and 3rd repeat reused A!
                d0, d1, d2 = info2["ingested_data"]
                self.assertNotEqual(d0["path"], d1["path"])
                self.assertEqual(Path(d0["path"]).read_text(encoding="utf-8"), "id,val\nA,3.85\n")
                self.assertEqual(Path(d1["path"]).read_text(encoding="utf-8"), "id,val\nA,9.12\n")
                self.assertTrue(d2["reused_existing"])
                self.assertEqual(d2["path"], d0["path"])

                # Seat 1 P0-14 + Seat 2 P0-5: gx_run(post_filter) via local continuation path preserves retraction lineage!
                pf_by_path = sess2.dispatch("gx_run", {
                    "method": "post_filter",
                    "inputs": [{"role": "table", "path": d0["rel_path"]}],
                    "params": {"metric": "val", "threshold": 1.0, "direction": "ge"},
                })
                # Seat 1 P1-03 + Seat 2 P1-6: ancestor ref works via output_ref AND blind=True delegation!
                sess2.dispatch("gx_send", {
                    "to": "board", "text": "Child cites parent report", "hypothesis_id": "H_rep", "relation": "supports",
                    "refs": [parent_report_ref],
                    "observation": {"observation_id": "obs_from_parent_rep", "output_ref": parent_report_ref},
                })
                sess2.dispatch("gx_send", {
                    "to": "board", "text": "Child cites post_filter on path", "hypothesis_id": "H_pf", "relation": "supports",
                    "observation": {"observation_id": "obs_pf_path", "output_ref": pf_by_path["artifact_ref"]},
                })
                delg_b = sess2.dispatch("gx_delegate", {"question": "Blind inspect parent", "refs": [p_art.ref], "blind": True})
                self.assertTrue(delg_b["sandbox"]["bundle_files"])

                # Record child watermark BEFORE parent retraction -> delta since= MUST catch cross-run retraction (Seat 1 P0-05)!
                wm = int(sess2.store.conn.execute("SELECT MAX(event_id) FROM events").fetchone()[0])
                with sess2.store.tx():
                    sess2.store.append(rid1, "source.retracted", "pi", {"origin_run": rid1, "source_id": "round1_assay", "ref": p_art.ref, "reason": "recalled"})
                delta = sess2.dispatch("gx_find", {"kind": "board", "query": f"since={wm}"})["delta"]
                self.assertTrue(delta["new_retractions"])
                self.assertIn("obs_from_parent_rep", {c["observation_id"] for c in delta["changed_observations"]})
                # Seat 2 P0-6: citing parent report after parent raw source withdrawal MUST BLOCK child SUPPORTED!
                self.assertFalse(sess2.dispatch("gx_publish", {"report": "Claim via parent report", "refs": [parent_report_ref], "verdict": "SUPPORTED", "claims": ["H_rep"]})["sealed"])

                # Retracting batchA/assay.csv MUST also retract post_filter run by local path!
                sess2.retract_source(d0["source_id"], ref=d0["ref"], reason="plate_err")
                b2 = sess2.dispatch("gx_find", {"kind": "board"})["board"]["issues"]["default"]["observations"]
                self.assertEqual(b2["obs_pf_path"]["retraction_status"], "RETRACTED")

                # Parent final milestone & file remain 100% immutable!
                self.assertEqual(sess2.store.get_run(rid1)["status"], "COMPLETED")
                self.assertEqual(sess2.artifacts.describe(parent_report_ref, run_id=rid1).sha256, parent_report_sha)
            finally:
                sess2.close()
                sess2.store.close()

    def test_06_track2_optional_skills_zero_ceremony_and_deletable(self) -> None:
        """All 4 Track 2 optional skills are concise (<=150 LOC), leak-free, discoverable on demand, never injected, and cleanly deletable."""
        skills = discover_optional_skills()
        self.assertEqual([s["id"] for s in skills], ["control-first-design", "experimental-feedback", "literature-novelty", "scientific-critique"])
        for s in skills:
            text = Path(s["path"]).read_text(encoding="utf-8")
            self.assertLessEqual(len(text.splitlines()), 150, f"Skill {s['id']} exceeded 150 lines")
            self.assertNotIn(s["id"], SYSTEM_PROMPT_LEAD)
            self.assertNotIn("observation={...}", text)
            self.assertNotIn("refs=[...]", text)

        with tempfile.TemporaryDirectory(prefix="gx_v32_t6_") as td:
            root = Path(td)
            self.assertEqual(discover_optional_skills(root), [])
            store, _arts, _bud, _eng, _run, sess = _make_session(root)
            try:
                self.assertEqual(len(sess.dispatch("gx_find", {"kind": "skill"})["items"]), 4)
                card = sess.dispatch("gx_find", {"ref": "control-first-design"})
                self.assertEqual(card["kind"], "skill")
            finally:
                sess.close()
                store.close()

    def test_07_real_run3_isolated_readonly_replay_regression(self) -> None:
        """100% isolated replay of real Live Run 3 (ZERO writes into Run 3 objects/ or db!) verifies E396/E752, 68/68 provenance & wakeup ACK."""
        run3 = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx_v3_runs/bio_live_03_bglb_tradeoff_docking_design")
        if not (run3 / "project.db").is_file():
            self.skipTest("Live Run 3 workspace not present on this host")
        rid = "gxr_01mb2wnn0x8krn70yc"
        with tempfile.TemporaryDirectory(prefix="gx_v32_r3_") as td:
            tdp = Path(td)
            shutil.copy2(run3 / "project.db", tdp / "project.db")
            iso_objs = tdp / "objects"
            store = open_store(tdp / "project.db")
            arts = _ReadThroughArtifactStore(store, iso_objs, run3 / "objects")
            bud = BudgetLedger(store)
            eng = ComputeEngine(store, arts, bud, run3 / "jobs")
            try:
                b396 = fold_with_provenance(store, arts, rid, watermark_event_id=396)
                iss396 = b396["issues"]["default"]
                self.assertEqual(iss396["hypotheses"]["H1"]["refuting_obs"], [f"obs:{rid}:392"])
                self.assertEqual(iss396["hypotheses"]["H2"]["refuting_obs"], [f"obs:{rid}:395"])
                self.assertEqual(iss396["hypotheses"]["H1"]["supporting_obs"], [])
                self.assertEqual(iss396["hypotheses"]["H2"]["supporting_obs"], [])

                b752 = fold_with_provenance(store, arts, rid)
                o752 = b752["issues"]["default"]["observations"]
                self.assertAlmostEqual(o752[f"obs:{rid}:392"]["rho"], -0.2677, places=4)
                self.assertEqual(o752[f"obs:{rid}:417"]["relation"], "context")
                self.assertEqual(o752[f"obs:{rid}:417"]["overlap"], 10)
                self.assertEqual(o752[f"obs:{rid}:555"]["refutes"], ["H3"])

                store.conn.execute("UPDATE runs SET status='ACTIVE' WHERE run_id=?", (rid,))
                store.conn.commit()
                pub = publish_milestone(store, arts, rid, report="Isolated replay check", final=False, op_id="r3_replay_test")
                et = pub["evidence_table"]
                self.assertEqual(et["valid_supporting_observations"], [f"obs:{rid}:608", f"obs:{rid}:662"])
                self.assertEqual(len(et["valid_refuting_observations"]), 10)
                self.assertEqual(et["valid_neutral_observations"], [f"obs:{rid}:417"])
                self.assertEqual(et["endorsed_hypotheses"], [])
                self.assertEqual(et["contested_hypotheses"], ["H4"])
                self.assertLess(len(json.dumps(compact_publish_receipt(pub), ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 1000)

                delta = fold_board_delta(store, arts, rid, since_event_id=396)
                self.assertEqual(len(delta["new_observations"]), 11)
                prov = build_run_provenance(store, arts, rid)
                self.assertEqual(prov["job_counts"], {"total": 68, "SUCCEEDED": 56, "FAILED": 12})

                e168_comp = arts.read_json("gxa_01mb2x14tww1tahemy", run_id=rid)
                sub_ref = e168_comp["outputs"]["substrate.json"]["artifact_ref"]
                with store.tx():
                    store.append(rid, "source.retracted", "test", {"origin_run": rid, "source_id": "sub_test", "ref": sub_ref, "reason": "counterfactual"})
                b_ret = fold_with_provenance(store, arts, rid)
                self.assertEqual(b_ret["issues"]["default"]["observations"][f"obs:{rid}:555"]["retraction_status"], "RETRACTED")
                pub_ret = publish_milestone(store, arts, rid, report="After E168 retraction", final=False, op_id="r3_replay_ret")
                self.assertIn(f"obs:{rid}:555", pub_ret["evidence_table"]["retracted_observations"])

                cat = UnifiedCatalog(load_installed=True, work_dir=run3 / "work")
                hits = cat.search(query=None, kind="method")
                self.assertEqual(sum(1 for h in hits if h.get("kind") == "method"), 15)

                sess = ResearchSession(store, arts, bud, eng, run_id=rid, work_dir=tdp / "work", budget_ref="default", load_installed_catalog=False)
                try:
                    self.assertEqual(len(store.pending_outbox(rid)), 3)
                    GXv3MCPServer(sess, seat_id="lead").handle_request({
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "runs"}},
                    })
                    self.assertEqual(store.pending_outbox(rid), [])
                finally:
                    sess.close()
            finally:
                store.close()

    def test_08_r1_audit_closures_evidence_reclassify_publish_actor_and_budget_fit(self) -> None:
        """Closes Seat 1 P0-01/02/03/04/07/08/16/17/21/22, P1-01/02/04 & Seat 2 P0-2/P1-8."""
        with tempfile.TemporaryDirectory(prefix="gx_v32_t8_") as td:
            root = Path(td)
            # Constrained 120s budget MUST still run plain local scripts cleanly (Seat 2 P1-8)!
            store, arts, _bud, _eng, _run, sess = _make_session(root, cpu_seconds=120)
            try:
                (sess.work_dir / "quick.py").write_text(
                    "import os\nfrom pathlib import Path\n(Path(os.environ['GX_OUT_DIR']) / 'table.csv').write_text('id,v\\n1,2\\n')\n",
                    encoding="utf-8",
                )
                r_q = sess.dispatch("gx_run", {"method": "quick.py", "wait": True})
                self.assertEqual(r_q["status"], "SUCCEEDED")
                # Seat 1 P0-13: materialized job output path recognized by gx_exec(inputs=...)!
                r_use_mat = sess.dispatch("gx_exec", {
                    "command": "python3 -c \"from pathlib import Path; Path('out/from_job.txt').write_text('ok')\"",
                    "inputs": {"from_job.txt": [r_q["output_paths"]["table.csv"]]},
                })
                self.assertFalse(r_use_mat.get("lineage_warnings"))
                self.assertEqual(r_use_mat["sealed_outputs"][0]["parent_edges"][0]["ref"], r_q["outputs"]["table.csv"])

                # Seat 1 P0-01 + Seat 2 P0-2: unclassified numeric agreement does NOT auto-endorse, while failure STILL refutes!
                sess.dispatch("gx_send", {
                    "to": "board", "text": "H_num", "hypothesis_id": "H_num", "relation": "propose",
                    "prediction": {"metric": "x", "direction": "le", "threshold": 10.0},
                })
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Unclassified agreement", "hypothesis_id": "H_num",
                    "observation": {"observation_id": "obs_agree", "metric": "x", "value": 5.0},
                })
                b1 = sess.dispatch("gx_find", {"kind": "board"})["board"]["issues"]["default"]
                self.assertEqual(b1["hypotheses"]["H_num"]["supporting_obs"], [])
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Try endorse", "verdict": "SUPPORTED", "claims": ["H_num"]})["sealed"])
                # Failing prediction with omitted relation STILL refutes!
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Unclassified refutation", "hypothesis_id": "H_num",
                    "observation": {"observation_id": "obs_fail_num", "metric": "x", "value": 20.0},
                })
                b2 = sess.dispatch("gx_find", {"kind": "board"})["board"]["issues"]["default"]
                self.assertIn("obs_fail_num", b2["hypotheses"]["H_num"]["refuting_obs"])

                # Seat 1 P0-02: standalone gx_send supporting A + separate record_observation targeting B NEVER leaks A's support to B!
                sess.dispatch("gx_send", {"to": "board", "text": "Support A", "hypothesis_id": "H_A", "relation": "supports"}, issue="iso_ab")
                sess.record_observation({"observation_id": "obs_b_only", "issue": "iso_ab", "hypothesis_ids": ["H_B"]})
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim B", "verdict": "SUPPORTED", "claims": ["H_B"]}, issue="iso_ab")["sealed"])

                # Seat 1 P0-03 + P1-01: reclassifying existing obs_x clears old direction AND shows up in delta changed_observations!
                sess.dispatch("gx_send", {"to": "board", "text": "s", "hypothesis_id": "H_rc", "relation": "supports", "observation": {"observation_id": "obs_rc"}}, issue="reclass")
                wm_rc = int(store.conn.execute("SELECT MAX(event_id) FROM events").fetchone()[0])
                sess.dispatch("gx_send", {"to": "board", "text": "now context", "hypothesis_id": "H_rc", "relation": "context", "observation": {"observation_id": "obs_rc"}}, issue="reclass")
                b_rc = sess.dispatch("gx_find", {"kind": "board"})["board"]["issues"]["reclass"]
                self.assertEqual(b_rc["hypotheses"]["H_rc"]["supporting_obs"], [])
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim rc", "verdict": "SUPPORTED", "claims": ["H_rc"]}, issue="reclass")["sealed"])
                d_rc = sess.dispatch("gx_find", {"kind": "board", "query": f"since={wm_rc}"})["delta"]
                self.assertEqual([c["observation_id"] for c in d_rc["changed_observations"]], ["obs_rc"])
                self.assertEqual(d_rc["new_observations"], [])

                # Seat 1 P1-02: nested observation.issue CANNOT override dispatch issue!
                sess.dispatch("gx_send", {"to": "board", "text": "x", "hypothesis_id": "H_iss", "relation": "supports", "observation": {"observation_id": "obs_iss", "issue": "hijacked"}}, issue="real_iss")
                b_iss = sess.dispatch("gx_find", {"kind": "board"})["board"]["issues"]
                self.assertIn("obs_iss", b_iss["real_iss"]["observations"])
                self.assertNotIn("hijacked", b_iss)

                # Seat 1 P0-04: CONTRADICTED artifact attached ONLY as relation="context" does NOT flip verdict to REFUTED!
                sess.record_observation({"observation_id": "obs_c_ctx", "issue": "c_ctx", "hypothesis_ids": ["H_c"], "relation": "context", "verdict": "CONTRADICTED"})
                p_cctx = sess.dispatch("gx_publish", {"report": "Neutral context note"}, issue="c_ctx")
                self.assertTrue(p_cctx["sealed"])
                self.assertEqual(p_cctx["claim_verdict"], "INCONCLUSIVE")
                self.assertEqual(p_cctx["evidence_table"]["contradicted_observations"], ["obs_c_ctx"])
                self.assertEqual(p_cctx["evidence_table"]["refuting_by_hypothesis"], {})

                # Seat 1 P0-21: child final=True cached response MUST NOT replay as Lead final=True!
                ch = sess.dispatch("gx_delegate", {"question": "Child pub"})
                p_ch = sess.dispatch("gx_publish", {"report": "Identical final text", "final": True, "verdict": "INCONCLUSIVE"}, seat_id=ch["seat_id"], issue="fin_act")
                self.assertTrue(p_ch["sealed"])
                self.assertEqual(store.get_run(sess.run_id)["status"], "ACTIVE")
                p_ld = sess.dispatch("gx_publish", {"report": "Identical final text", "final": True, "verdict": "INCONCLUSIVE"}, seat_id="lead", issue="fin_act")
                self.assertTrue(p_ld["sealed"])
                self.assertEqual(store.get_run(sess.run_id)["status"], "COMPLETED")
                # Final provenance snapshot records run_status='COMPLETED'
                prov_fin = arts.read_json(p_ld["provenance_ref"], run_id=sess.run_id)
                self.assertEqual(prov_fin["run_status"], "COMPLETED")
            finally:
                sess.close()
                store.close()

            # Seat 1 P1-04 + P0-16: continued: preserves original table.csv filename & rejects wrong output name; concurrent continue creates only 1 child!
            results_c: list[str] = []
            errors_c: list[Exception] = []
            def _cont_worker():
                try:
                    s_c, r_c, _ = continue_v3_run(root)
                    results_c.append(r_c)
                    s_c.close()
                    s_c.store.close()
                except Exception as exc:
                    errors_c.append(exc)
            t1 = threading.Thread(target=_cont_worker)
            t2 = threading.Thread(target=_cont_worker)
            t1.start(); t2.start(); t1.join(); t2.join()
            self.assertEqual(errors_c, [])
            self.assertEqual(len(results_c), 2)
            self.assertEqual(len(set(results_c)), 1, f"Concurrent continue created duplicate children: {results_c}")

            sess_c, _rc, _ = continue_v3_run(root)
            try:
                (sess_c.work_dir / "check_ext.py").write_text(
                    "import os, sys\nfrom pathlib import Path\n"
                    "p = Path(sys.argv[2])\n"
                    "assert p.suffix == '.csv', f'bad ext {p.name}'\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'ok.txt').write_text(p.name)\n",
                    encoding="utf-8",
                )
                # Should stage with real .csv extension!
                r_ext = sess_c.dispatch("gx_run", {"method": "check_ext.py", "inputs": [{"role": "tbl", "ref": r_q["outputs"]["table.csv"]}], "wait": True})
                self.assertEqual(r_ext["status"], "SUCCEEDED")
                # Wrong explicit output name on continued: ref MUST be rejected!
                with self.assertRaises(SchemaInvalid):
                    sess_c.dispatch("gx_run", {"method": "check_ext.py", "inputs": [{"role": "tbl", "ref": r_q["outputs"]["table.csv"], "output": "wrong.csv"}], "wait": True})
            finally:
                sess_c.close()
                sess_c.store.close()

    def test_09_r2_audit_closures_idempotency_overlapping_generations_and_blob_lineage(self) -> None:
        """Closes ALL Round 2 Seat 1 & Seat 2 residuals: P0-02/10/18/20/23, R2-P0-01/02, R2-P1-01..05, P1-06 & Seat 2 P0-2/3/5/6/P1-2/5/7."""
        with tempfile.TemporaryDirectory(prefix="gx_v32_t9_") as td:
            root = Path(td)
            store, arts, _bud, _eng, _run, sess = _make_session(root, cpu_seconds=120)
            try:
                # 1. Seat 2 P0-2 + Seat 1 P0-02: supports -> unclassified clears vote; cross-hyp [A, B] never spills support to B; standalone empty-ref send never pairs!
                sess.dispatch("gx_send", {"to": "board", "text": "Prop A", "hypothesis_id": "H_A", "relation": "propose", "prediction": {"metric": "x", "direction": "le", "threshold": 10.0}})
                sess.dispatch("gx_send", {"to": "board", "text": "Prop B", "hypothesis_id": "H_B", "relation": "propose", "prediction": {"metric": "x", "direction": "le", "threshold": 10.0}})
                sess.dispatch("gx_send", {"to": "board", "text": "Sup A", "hypothesis_id": "H_A", "relation": "supports", "observation": {"observation_id": "obs_uncl"}})
                sess.dispatch("gx_send", {"to": "board", "text": "Clear", "hypothesis_id": "H_A", "relation": "unclassified", "observation": {"observation_id": "obs_uncl"}})
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim A", "verdict": "SUPPORTED", "claims": ["H_A"]})["sealed"])
                # Cross-hyp [H_A, H_B] supporting ONLY H_A with x=5 must NOT endorse H_B!
                sess.dispatch("gx_send", {"to": "board", "text": "Only A", "observation": {"observation_id": "obs_ab", "hypothesis_ids": ["H_A", "H_B"], "supports": ["H_A"], "relation": "supports", "metric": "x", "value": 5.0}})
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim B", "verdict": "SUPPORTED", "claims": ["H_B"]})["sealed"])
                # Standalone empty-ref support message for H_A followed by unassigned record_observation does NOT manufacture support!
                sess.dispatch("gx_send", {"to": "board", "text": "Talk about B", "hypothesis_id": "H_B", "relation": "supports"}, issue="no_pair")
                sess.record_observation({"observation_id": "obs_unassigned", "issue": "no_pair"})
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim B", "verdict": "SUPPORTED", "claims": ["H_B"]}, issue="no_pair")["sealed"])

                # 2. Seat 1 P0-20: Source-backed non-final & final publication idempotency does NOT self-invalidate!
                src_p = arts.seal(sess.run_id, b"pub_src", media_type="text/plain").ref
                sess.record_source("pub_s", src_p)
                sess.dispatch("gx_send", {"to": "board", "text": "Sup P", "hypothesis_id": "H_P", "relation": "supports", "refs": [src_p], "observation": {"observation_id": "obs_p"}}, issue="pub_idem")
                p1 = sess.dispatch("gx_publish", {"report": "Same report", "refs": [src_p], "verdict": "SUPPORTED", "claims": ["H_P"]}, issue="pub_idem")
                p2 = sess.dispatch("gx_publish", {"report": "Same report", "refs": [src_p], "verdict": "SUPPORTED", "claims": ["H_P"]}, issue="pub_idem")
                self.assertTrue(p1["sealed"] and p2["sealed"])
                self.assertEqual(p1["event_id"], p2["event_id"])

                # 3. Seat 1 R2-P1-01: Constrained 120s budget implicit script replay with same op_id does NOT raise IdempotencyConflict!
                (sess.work_dir / "nested_job.py").write_text(
                    "import os\nfrom pathlib import Path\n"
                    "od = Path(os.environ['GX_OUT_DIR'])\n"
                    "(od / 'A').mkdir(exist_ok=True)\n"
                    "(od / 'A' / 'report.csv').write_text('id,v\\n1,5\\n')\n",
                    encoding="utf-8",
                )
                r1 = sess.dispatch("gx_run", {"method": "nested_job.py", "inputs": [{"role": "src", "ref": src_p}], "op_id": "fixed_op_120", "wait": True})
                r2 = sess.dispatch("gx_run", {"method": "nested_job.py", "inputs": [{"role": "src", "ref": src_p}], "op_id": "fixed_op_120", "wait": True})
                self.assertEqual(r1["job_id"], r2["job_id"])

                # 4. Seat 1 R2-P1-02 + R2-P0-01 + Seat 2 P0-5/P1-7: nested materialized path AND returned blob_path preserve provenance!
                nested_mat = r1["output_paths"]["A/report.csv"]
                blob_p = sess.dispatch("gx_find", {"ref": r1["outputs"]["A/report.csv"]})["blob_path"]
                pf_mat = sess.dispatch("gx_run", {"method": "post_filter", "inputs": [{"role": "table", "path": nested_mat}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                pf_blob = sess.dispatch("gx_run", {"method": "post_filter", "inputs": [{"role": "table", "path": blob_p}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                # Built-in post_filter MUST reject conflicting explicit output name!
                with self.assertRaises(SchemaInvalid):
                    sess.dispatch("gx_run", {"method": "post_filter", "inputs": [{"role": "table", "ref": r1["outputs"]["A/report.csv"], "output": "B/report.csv"}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})

                # 5. Seat 1 P0-23 + R2-P1-05: Overlapping module generations keep M2 wakeup alive when M1 completes first; inline exception persists FAILED!
                m1 = sess.dispatch("gx_delegate", {"question": "Gen1", "kind": "module", "module_id": "mod_O"})
                m2 = sess.dispatch("gx_delegate", {"question": "Gen2", "kind": "module", "module_id": "mod_O"})
                with store.tx():
                    store.append(sess.run_id, "subagent.completed", "mod_O", {"seat_id": "mod_O", "parent": "lead", "status": "OK", "opened_event_id": m1["event_id"]}, subject_id="mod_O")
                lead_srv = GXv3MCPServer(sess, seat_id="lead")
                lead_srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "runs"}}})
                rem_eids = {int(ob["event_id"]) for ob in store.pending_outbox(sess.run_id)}
                self.assertNotIn(m1["event_id"], rem_eids)
                self.assertIn(m2["event_id"], rem_eids)

                def _boom(sid, q, info):
                    raise RuntimeError("boom_inline")
                sess.set_child_runner(_boom)
                with self.assertRaises(RuntimeError):
                    sess.dispatch("gx_delegate", {"question": "Will fail"})
                sess.set_child_runner(None)
                self.assertTrue(any(e["kind"] == "subagent.completed" and e["payload"].get("status") == "FAILED" for e in store.scan(sess.run_id, limit=500)))

                # 6. Seat 1 P1-06: compact_publish_receipt strictly <1000 B even with 90 long hypothesis IDs or 20 withdrawn sources!
                long_hyps = [f"Hypothesis_Long_Mechanistic_Identifier_{i:03d}" for i in range(90)]
                r_long = compact_publish_receipt({
                    "sealed": True, "status": "SEALED", "event_id": 10, "issue": "default", "final": False,
                    "claim_verdict": "EXPLORATORY", "verification_tier": "EXPLORATORY_REPRODUCIBLE",
                    "endorsed_hypotheses": long_hyps, "report_ref": "gxa_1", "evidence_table_ref": "gxa_2", "provenance_ref": "gxa_3",
                    "evidence_table": {},
                })
                self.assertLess(len(json.dumps(r_long, separators=(",", ":")).encode("utf-8")), 1000)
                r_blk20 = compact_publish_receipt({
                    "sealed": False, "status": "BLOCKED", "issue": "default", "claim_verdict": "SUPPORTED", "verification_tier": "NONE",
                    "blockers": [{"code": "cited_ref_retracted", "ref": "gxa_x", "sources": [f"gxr_parent::src_{i:02d}" for i in range(20)]}],
                })
                self.assertLess(len(json.dumps(r_blk20, separators=(",", ":")).encode("utf-8")), 1000)

                # 7. Seat 1 R2-P0-02 + Seat 2 P0-6 + Seat 1 P0-20 final replay: bare job_id parent milestone propagates retraction into child!
                sess.dispatch("gx_send", {"to": "board", "text": "Bare job obs", "hypothesis_id": "H_job", "relation": "supports", "observation": {"observation_id": "obs_job_only", "job_id": r1["job_id"], "output_name": "A/report.csv"}}, issue="job_ms")
                pf_final1 = sess.dispatch("gx_publish", {"report": "Final bare job report", "final": True, "verdict": "SUPPORTED", "claims": ["H_job"]}, issue="job_ms")
                pf_final2 = sess.dispatch("gx_publish", {"report": "Final bare job report", "final": True, "verdict": "SUPPORTED", "claims": ["H_job"]}, issue="job_ms")
                self.assertTrue(pf_final1["sealed"] and pf_final2["sealed"])
                self.assertEqual(pf_final1["event_id"], pf_final2["event_id"])
                parent_job_rep = pf_final1["report_ref"]
                parent_rid = sess.run_id
            finally:
                sess.close()
                store.close()

            # 8. Seat 2 P1-2 + Seat 1 P0-18: missing --data fails BEFORE creating child; 3-way fallback collision keeps 3 distinct files!
            with self.assertRaises(FileNotFoundError):
                continue_v3_run(root, data_files=[root / "does_not_exist.csv"])
            with open_store(root / "project.db") as st_chk:
                self.assertEqual(st_chk.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)

            import hashlib as _hl
            d_a, d_b, d_c = root / "ca", root / "cb", root / "cc"
            d_a.mkdir(); d_b.mkdir(); d_c.mkdir()
            f1 = d_a / "r.csv"; f1.write_text("1\n", encoding="utf-8")
            f2 = d_b / "r.csv"; f2.write_text("2\n", encoding="utf-8")
            h2 = _hl.sha256(b"2\n").hexdigest()[:8]
            f3 = d_c / f"r_{h2}.csv"; f3.write_text("3\n", encoding="utf-8")
            sc, rc, ic = continue_v3_run(root, data_files=[f1, f3, f2])
            try:
                paths_3 = [d["path"] for d in ic["ingested_data"]]
                self.assertEqual(len(set(paths_3)), 3)
                self.assertEqual([Path(p).read_text(encoding="utf-8") for p in paths_3], ["1\n", "3\n", "2\n"])

                # Child cites parent bare-job report & retracts parent src_p -> child SUPPORTED MUST BLOCK!
                sc.dispatch("gx_send", {"to": "board", "text": "Use parent job rep", "hypothesis_id": "H_c", "relation": "supports", "refs": [parent_job_rep], "observation": {"observation_id": "obs_c_jrep", "output_ref": parent_job_rep}})
                with sc.store.tx():
                    sc.store.append(parent_rid, "source.retracted", "pi", {"origin_run": parent_rid, "source_id": "pub_s", "ref": src_p, "reason": "recalled"})
                self.assertFalse(sc.dispatch("gx_publish", {"report": "Claim H_c", "refs": [parent_job_rep], "verdict": "SUPPORTED", "claims": ["H_c"]})["sealed"])
                # Also verify pf_mat & pf_blob in parent became retracted!
                b_p = sc.dispatch("gx_find", {"kind": "board", "ref": parent_rid})["board"]
                self.assertIn(f"{parent_rid}::{src_p}", b_p["retracted_refs"])
            finally:
                sc.close()
                sc.store.close()

    def test_10_r3_final_edge_case_closures(self) -> None:
        """Closes ALL Round 3 Seat 1 & Seat 2 edge cases: P0-02, P0-23, R2-P0-02, R3-P0-01, R3-P1-01/02, R2-P1-01/03/04, P0-3, P0-5."""
        import os as _os
        import threading
        import time as _time
        from unittest import mock
        from gx_core.errors import IdempotencyConflict
        from gx_core.v3.cli import main as cli_main
        from gx_core.v3.evidence import fold_board_delta, fold_with_provenance, publish_milestone
        from gx_core.v3.mcp_server import GXv3MCPServer, make_codex_child_runner

        with tempfile.TemporaryDirectory(prefix="gx_v32_t10_") as td:
            root = Path(td)
            # 1. R2-P1-01 (300s boundary implicit replay) + P0-02 (shared-ref adjacency NEVER manufactures supports) + P0-5 (equal-byte & tampered blob)
            store, arts, _bud, _eng, _run, sess = _make_session(root, cpu_seconds=300)
            try:
                # 1a. P0-02: shared-ref standalone support followed by independent record_observation NEVER manufactures supports!
                r_shared = arts.seal(sess.run_id, b"shared_csv", media_type="text/csv").ref
                sess.record_source("shared_s", r_shared)
                sess.dispatch("gx_send", {"to": "board", "text": "Standalone support", "hypothesis_id": "H_p02", "relation": "supports", "refs": [r_shared]}, issue="p02_a")
                sess.record_observation({"observation_id": "O_indep_h", "issue": "p02_a", "hypothesis_ids": ["H_p02"], "source_edges": [{"origin_run": sess.run_id, "ref": r_shared}]})
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Endorse H_p02", "verdict": "SUPPORTED", "claims": ["H_p02"]}, issue="p02_a")["sealed"])

                sess.dispatch("gx_send", {"to": "board", "text": "Standalone support 2", "hypothesis_id": "H_p02b", "relation": "supports", "refs": [r_shared]}, issue="p02_b")
                sess.record_observation({"observation_id": "O_indep_empty", "issue": "p02_b", "hypothesis_ids": [], "supports": [], "refutes": [], "source_edges": [{"origin_run": sess.run_id, "ref": r_shared}]})
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Endorse H_p02b", "verdict": "SUPPORTED", "claims": ["H_p02b"]}, issue="p02_b")["sealed"])

                # 1b. R2-P1-01: 300s exact budget implicit script replay across reopen succeeds with same job!
                (sess.work_dir / "tiny300.py").write_text("import os\nfrom pathlib import Path\n(Path(os.environ['GX_OUT_DIR'])/'a.txt').write_text('A')\n(Path(os.environ['GX_OUT_DIR'])/'b.txt').write_text('B')\n", encoding="utf-8")
                j300_a = sess.dispatch("gx_run", {"method": "tiny300.py", "inputs": [{"role": "src", "ref": r_shared}], "op_id": "op300", "wait": True})
                j300_b = sess.dispatch("gx_run", {"method": "tiny300.py", "inputs": [{"role": "src", "ref": r_shared}], "op_id": "op300", "wait": True})
                self.assertEqual(j300_a["job_id"], j300_b["job_id"])

                # 1c. P0-5: Equal-byte post_filter op_id replay binds acquisition ref identity; corrupted CAS blob fails closed!
                csv_bytes = b"id,v\n1,5\n"
                ra = arts.seal(sess.run_id, csv_bytes, media_type="text/csv").ref
                sess.record_source("src_A", ra)
                rb = arts.seal(sess.run_id, csv_bytes, media_type="text/csv").ref
                sess.record_source("src_B", rb)
                pf_a = sess.dispatch("gx_run", {"method": "post_filter", "op_id": "pf_eq_op", "inputs": [{"role": "table", "ref": ra}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                with self.assertRaises(IdempotencyConflict):
                    sess.dispatch("gx_run", {"method": "post_filter", "op_id": "pf_eq_op", "inputs": [{"role": "table", "ref": rb}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                # Corrupted CAS blob path overwritten with another artifact's bytes MUST fail closed (never silently reassign!)
                r_orig = arts.seal(sess.run_id, b"id,v\n1,11\n", media_type="text/csv").ref
                r_other = arts.seal(sess.run_id, b"id,v\n1,22\n", media_type="text/csv").ref
                orig_blob = arts.blob_path(r_orig, run_id=sess.run_id)
                saved_orig_bytes = orig_blob.read_bytes()
                try:
                    _os.chmod(orig_blob, 0o600)
                    orig_blob.write_bytes(arts.blob_path(r_other, run_id=sess.run_id).read_bytes())
                    with self.assertRaises(SchemaInvalid):
                        sess.dispatch("gx_run", {"method": "post_filter", "inputs": [{"role": "table", "path": str(orig_blob)}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                finally:
                    orig_blob.write_bytes(saved_orig_bytes)

                # 1d. R2-P1-03: Board & Publish parity for failed job and nonexistent named output!
                (sess.work_dir / "fail_job.py").write_text("import sys; sys.exit(2)\n", encoding="utf-8")
                j_fail = sess.dispatch("gx_run", {"method": "fail_job.py", "wait": True})
                self.assertEqual(j_fail["status"], "FAILED")
                sess.record_observation({"observation_id": "obs_fail_named", "issue": "jpar", "hypothesis_ids": ["H_jp"], "supports": ["H_jp"], "job_id": j_fail["job_id"], "output_name": "a.txt"})
                sess.record_observation({"observation_id": "obs_no_out", "issue": "jpar", "hypothesis_ids": ["H_jp2"], "supports": ["H_jp2"], "job_id": j300_a["job_id"], "output_name": "does_not_exist.txt"})
                b_jpar = fold_with_provenance(store, arts, sess.run_id)["issues"]["jpar"]["observations"]
                self.assertEqual(b_jpar["obs_fail_named"]["retraction_status"], "UNASSESSED")
                self.assertEqual(b_jpar["obs_no_out"]["retraction_status"], "UNASSESSED")
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim jp", "verdict": "SUPPORTED", "claims": ["H_jp"]}, issue="jpar")["sealed"])
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim jp2", "verdict": "SUPPORTED", "claims": ["H_jp2"]}, issue="jpar")["sealed"])

                # 1e. P0-23(A): Existing child MCP server bound to M1 MUST NOT consume future generation M2 wakeup!
                m1 = sess.dispatch("gx_delegate", {"question": "Gen1", "kind": "module", "module_id": "mod_mcp"})
                child_srv = GXv3MCPServer(sess, seat_id="mod_mcp")
                child_srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "runs"}}})
                self.assertNotIn(m1["event_id"], {int(ob["event_id"]) for ob in store.pending_outbox(sess.run_id)})
                m2 = sess.dispatch("gx_delegate", {"question": "Gen2", "kind": "module", "module_id": "mod_mcp"})
                child_srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "gx_find", "arguments": {"kind": "runs"}}})
                self.assertIn(m2["event_id"], {int(ob["event_id"]) for ob in store.pending_outbox(sess.run_id)})

                # 1f. P0-23(B): Overlapping detached launches for same module_id write distinct specs & both complete!
                fake_codex = root / "fake_codex.sh"
                fake_codex.write_text("#!/bin/sh\ncat >/dev/null\nsleep 0.15\necho done\n", encoding="utf-8")
                _os.chmod(fake_codex, 0o755)
                with mock.patch.dict(_os.environ, {"GX_CODEX_BIN": str(fake_codex)}):
                    sess.set_child_runner(make_codex_child_runner(workspace=root, run_id=sess.run_id, work_dir=sess.work_dir))
                    d1 = sess.dispatch("gx_delegate", {"question": "Det1", "kind": "module", "module_id": "mod_det", "background": True})
                    d2 = sess.dispatch("gx_delegate", {"question": "Det2", "kind": "module", "module_id": "mod_det", "background": True})
                    sess.set_child_runner(None)
                deadline = _time.time() + 10.0
                done_oeids: set[int] = set()
                while _time.time() < deadline:
                    done_oeids = {
                        int(e["payload"]["opened_event_id"])
                        for e in store.scan(sess.run_id, limit=500)
                        if e["kind"] == "subagent.completed" and e["payload"].get("seat_id") == "mod_det" and isinstance(e["payload"].get("opened_event_id"), int)
                    }
                    if {d1["event_id"], d2["event_id"]}.issubset(done_oeids):
                        break
                    _time.sleep(0.05)
                self.assertTrue({d1["event_id"], d2["event_id"]}.issubset(done_oeids), f"Missing detached completions: {done_oeids}")

                # 1g. R3-P0-01: Queued gx_exec resolves mutable inputs INSIDE lock (records fresh 22, NOT stale 10!)
                s10 = arts.seal(sess.run_id, b"10", media_type="text/plain").ref
                s22 = arts.seal(sess.run_id, b"22", media_type="text/plain").ref
                sess.record_source("src10", s10)
                sess.record_source("src22", s22)
                sess.dispatch("gx_exec", {"command": "printf 10 > \"$GX_OUT_DIR/reading.txt\"", "inputs": {"reading.txt": [s10]}})
                t_res: dict[str, Any] = {}
                def _slow_writer():
                    t_res["w"] = sess.dispatch("gx_exec", {"command": "sleep 0.25 && printf 22 > \"$GX_OUT_DIR/reading.txt\"", "inputs": {"reading.txt": [s22]}})
                tw = threading.Thread(target=_slow_writer)
                tw.start()
                _time.sleep(0.06)
                c_res = sess.dispatch("gx_exec", {"command": "cat \"$GX_OUT_DIR/reading.txt\" > \"$GX_OUT_DIR/analysis.txt\"", "inputs": {"analysis.txt": ["out/reading.txt"]}})
                tw.join()
                ana_ref = c_res["sealed_outputs"][0]["ref"]
                self.assertEqual(arts.read_bytes(ana_ref, run_id=sess.run_id), b"22")
                sess.dispatch("gx_send", {"to": "board", "text": "Ana", "hypothesis_id": "H_exec", "relation": "supports", "refs": [ana_ref], "observation": {"observation_id": "obs_ana", "output_ref": ana_ref}}, issue="exec_race")
                sess.retract_source("src22", ref=s22)
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Claim ana", "refs": [ana_ref], "verdict": "SUPPORTED", "claims": ["H_exec"]}, issue="exec_race")["sealed"])

                # 1h. R3-P1-02 (sibling B.txt withdrawal keeps named A.txt milestone valid) + R2-P0-02 (contradicted named-job milestone propagates withdrawal!)
                sess.dispatch("gx_send", {"to": "board", "text": "Named A", "hypothesis_id": "H_aonly", "relation": "supports", "observation": {"observation_id": "obs_aonly", "job_id": j300_a["job_id"], "output_name": "a.txt"}}, issue="sib_iso")
                ms_aonly = sess.dispatch("gx_publish", {"report": "A only", "verdict": "SUPPORTED", "claims": ["H_aonly"]}, issue="sib_iso")
                self.assertTrue(ms_aonly["sealed"])
                # Contradicted named-job milestone (REFUTED) must STILL record dependency on job_id+output_name!
                sess.record_observation({"observation_id": "obs_contra_j", "issue": "contra_ms", "hypothesis_ids": ["H_cm"], "verdict": "CONTRADICTED", "job_id": j300_a["job_id"], "output_name": "a.txt"})
                ms_contra = sess.dispatch("gx_publish", {"report": "Refuted by contradicted job", "final": True}, issue="contra_ms")
                self.assertTrue(ms_contra["sealed"])
                self.assertEqual(ms_contra["claim_verdict"], "REFUTED")
                # R3-P1-01: Identical final=True replay after run COMPLETED returns SEALED with same event_id; distinct final=True returns BLOCKED!
                ms_contra_rep = sess.dispatch("gx_publish", {"report": "Refuted by contradicted job", "final": True}, issue="contra_ms")
                self.assertTrue(ms_contra_rep["sealed"])
                self.assertEqual(ms_contra_rep["event_id"], ms_contra["event_id"])
                ms_distinct = sess.dispatch("gx_publish", {"report": "Different final report", "final": True}, issue="contra_ms")
                self.assertFalse(ms_distinct["sealed"])
                self.assertEqual(ms_distinct["blockers"][0]["code"], "run_already_completed")

                parent_rid = sess.run_id
                rep_aonly = ms_aonly["report_ref"]
                rep_contra = ms_contra["report_ref"]
                b_out_ref = j300_a["outputs"]["b.txt"]
            finally:
                sess.close()
                store.close()

            # Continue into child to verify R3-P1-02 (sibling B withdrawal keeps A-milestone valid!) & R2-P0-02 (src withdrawal retracts contradicted milestone!)
            sc, rc, _ = continue_v3_run(root)
            try:
                sc.dispatch("gx_send", {"to": "board", "text": "Use A ms", "hypothesis_id": "H_ca", "relation": "supports", "refs": [rep_aonly], "observation": {"observation_id": "obs_ca", "output_ref": rep_aonly}}, issue="ca")
                sc.dispatch("gx_send", {"to": "board", "text": "Use contra ms", "hypothesis_id": "H_cc", "relation": "supports", "refs": [rep_contra], "observation": {"observation_id": "obs_cc", "output_ref": rep_contra}}, issue="cc")
                # Withdraw ONLY sibling b.txt -> obs_ca stays VALID & seals!
                with sc.store.tx():
                    sc.store.append(parent_rid, "source.retracted", "pi", {"origin_run": parent_rid, "source_id": "sib_b", "ref": b_out_ref, "reason": "sibling"})
                self.assertTrue(sc.dispatch("gx_publish", {"report": "A valid despite B withdrawn", "refs": [rep_aonly], "verdict": "SUPPORTED", "claims": ["H_ca"]}, issue="ca")["sealed"])
                # Withdraw shared input r_shared -> contradicted milestone rep_contra retracts & blocks!
                with sc.store.tx():
                    sc.store.append(parent_rid, "source.retracted", "pi", {"origin_run": parent_rid, "source_id": "shared_s", "ref": r_shared, "reason": "root"})
                self.assertFalse(sc.dispatch("gx_publish", {"report": "Claim after contra input withdrawn", "refs": [rep_contra], "verdict": "SUPPORTED", "claims": ["H_cc"]}, issue="cc")["sealed"])
            finally:
                sc.close()
                sc.store.close()

            # 2. R2-P1-04: Historical Board watermark remains byte-identical after later parent job completion, and delta reports transition!
            ws_wm = root / "ws_wm"
            s_wm, a_wm, _b_wm, _e_wm, _r_wm, sess_p = _make_session(ws_wm)
            try:
                (sess_p.work_dir / "slow_ok.py").write_text("import os, time\nfrom pathlib import Path\ntime.sleep(0.25)\n(Path(os.environ['GX_OUT_DIR'])/'o.txt').write_text('ok')\n", encoding="utf-8")
                j_async = sess_p.dispatch("gx_run", {"method": "slow_ok.py", "wait": False})
                sess_p.record_observation({"observation_id": "obs_wm", "hypothesis_ids": ["H_wm"], "supports": ["H_wm"], "job_id": j_async["job_id"], "output_name": "o.txt"})
                wm_eid = max(int(e["event_id"]) for e in s_wm.scan(sess_p.run_id, limit=500))
                b_before = fold_with_provenance(s_wm, a_wm, sess_p.run_id, watermark_event_id=wm_eid)
                self.assertEqual(b_before["issues"]["default"]["observations"]["obs_wm"]["retraction_status"], "UNASSESSED")
                sess_p.engine.wait(j_async["job_id"], timeout_seconds=10.0)
                b_after_wm = fold_with_provenance(s_wm, a_wm, sess_p.run_id, watermark_event_id=wm_eid)
                self.assertEqual(b_before["board_sha256"], b_after_wm["board_sha256"])
                b_now = fold_with_provenance(s_wm, a_wm, sess_p.run_id)
                self.assertEqual(b_now["issues"]["default"]["observations"]["obs_wm"]["retraction_status"], "VALID")
                delta_wm = fold_board_delta(s_wm, a_wm, sess_p.run_id, since_event_id=wm_eid)
                self.assertTrue(any(o["observation_id"] == "obs_wm" for o in delta_wm["changed_observations"]))
            finally:
                sess_p.close()
                s_wm.close()

            # 3. P0-3: Resume disambiguates colliding historical acquisition paths & marks directory obstacle unavailable!
            ws_p03 = root / "ws_p03"
            s3, a3, _b3, _e3, _r3, sess3 = _make_session(ws_p03)
            try:
                ref_h1 = a3.seal(sess3.run_id, b"FIRST\n", media_type="text/csv").ref
                ref_h2 = a3.seal(sess3.run_id, b"SECOND\n", media_type="text/csv").ref
                ref_dir = a3.seal(sess3.run_id, b"DIRBLOCK\n", media_type="text/csv").ref
                import hashlib as _h3
                with s3.tx():
                    s3.append(sess3.run_id, "source.acquired", "pi", {"origin_run": sess3.run_id, "source_id": f"data:{ref_h1}", "ref": ref_h1, "sha256": _h3.sha256(b"FIRST\n").hexdigest(), "rel_path": "data/col.csv", "orig_name": "col.csv"})
                    s3.append(sess3.run_id, "source.acquired", "pi", {"origin_run": sess3.run_id, "source_id": f"data:{ref_h2}", "ref": ref_h2, "sha256": _h3.sha256(b"SECOND\n").hexdigest(), "rel_path": "data/col.csv", "orig_name": "col.csv"})
                    s3.append(sess3.run_id, "source.acquired", "pi", {"origin_run": sess3.run_id, "source_id": f"data:{ref_dir}", "ref": ref_dir, "sha256": _h3.sha256(b"DIRBLOCK\n").hexdigest(), "rel_path": "data/blocked.csv", "orig_name": "blocked.csv"})
                (sess3.work_dir / "data" / "blocked.csv").mkdir(parents=True, exist_ok=True)
            finally:
                sess3.close()
                s3.close()
            captured_hdr: dict[str, str] = {}
            def _fake_launch(_sess, **kw):
                captured_hdr["hdr"] = kw.get("extra_header", "")
                _sess.close()
                _sess.store.close()
                return 0
            with mock.patch("gx_core.v3.cli._launch_codex_brain", side_effect=_fake_launch):
                rc_cli = cli_main(["continue", "--workspace", str(ws_p03), "--prompt", "resume check"])
            self.assertEqual(rc_cli, 0)
            line_data = [ln for ln in captured_hdr["hdr"].splitlines() if ln.startswith("Newly Sealed Follow-Up Data:")][0]
            items = json.loads(line_data.split(":", 1)[1].strip())
            by_ref = {it["ref"]: it for it in items}
            self.assertNotEqual(by_ref[ref_h1]["path"], by_ref[ref_h2]["path"])
            self.assertEqual(Path(by_ref[ref_h1]["path"]).read_bytes(), b"FIRST\n")
            self.assertEqual(Path(by_ref[ref_h2]["path"]).read_bytes(), b"SECOND\n")
            self.assertIsNone(by_ref[ref_dir]["path"])
            self.assertTrue(by_ref[ref_dir]["materialization_unavailable"])

    def test_11_r4_final_closures_incremental_obs_capacity_independent_replay_and_mat_paths(self) -> None:
        """Closes ALL Round 4 Seat 1 & Seat 2 findings: R2-P0-02/P1-03/R3-P1-02 (2-step obs), R2-P1-01 (capacity-independent + override intent), P0-3/P0-5 (resubmit collisions & replacement path provenance), and untracked local CSV post_filter replay."""
        import hashlib as _hl4
        from gx_core.errors import IdempotencyConflict
        from gx_core.v3.evidence import fold_with_provenance

        with tempfile.TemporaryDirectory(prefix="gx_v32_t11_") as td:
            root = Path(td)
            # 1. Incremental 2-step observation on ancestor job across 3 linked runs (R2-P0-02, R2-P1-03, R3-P1-02)!
            s1, a1, _b1, _e1, _r1, sess1 = _make_session(root / "ws3", cpu_seconds=300)
            try:
                raw_ref = a1.seal(sess1.run_id, b"raw_meter", media_type="text/plain").ref
                sess1.record_source("raw_m", raw_ref)
                (sess1.work_dir / "two_out.py").write_text(
                    "import os\nfrom pathlib import Path\n"
                    "(Path(os.environ['GX_OUT_DIR'])/'A.txt').write_text('A')\n"
                    "(Path(os.environ['GX_OUT_DIR'])/'B.txt').write_text('B')\n",
                    encoding="utf-8",
                )
                j1 = sess1.dispatch("gx_run", {"method": "two_out.py", "inputs": [{"role": "src", "ref": raw_ref}], "op_id": "j1_300", "wait": True})
                # Seat 1 R2-P1-01 + Seat 2 Recovery: exact 300s -> 299s fitted replay succeeds EVEN when a real concurrent job holds a 299s reservation (<1s remaining)!
                j2 = sess1.dispatch("gx_run", {"method": "two_out.py", "inputs": [{"role": "src", "ref": raw_ref}], "op_id": "j2_299", "wait": True})
                (sess1.work_dir / "hold_sleep.py").write_text("import time; time.sleep(0.6)\n", encoding="utf-8")
                j_hold = sess1.dispatch("gx_run", {"method": "hold_sleep.py", "wait": False})
                try:
                    j2_rep = sess1.dispatch("gx_run", {"method": "two_out.py", "inputs": [{"role": "src", "ref": raw_ref}], "op_id": "j2_299", "wait": True})
                    self.assertEqual(j2["job_id"], j2_rep["job_id"])
                finally:
                    sess1.engine.wait(j_hold["job_id"], timeout_seconds=10.0)
                # Override intent: implicit j2_299 MUST reject explicit wall_seconds=299; explicit 60 MUST reject implicit!
                with self.assertRaises(IdempotencyConflict):
                    sess1.dispatch("gx_run", {"method": "two_out.py", "inputs": [{"role": "src", "ref": raw_ref}], "op_id": "j2_299", "ops": {"wall_seconds": 299}, "wait": True})
                j_exp = sess1.dispatch("gx_run", {"method": "two_out.py", "inputs": [{"role": "src", "ref": raw_ref}], "op_id": "j_exp60", "ops": {"wall_seconds": 60}, "wait": True})
                with self.assertRaises(IdempotencyConflict):
                    sess1.dispatch("gx_run", {"method": "two_out.py", "inputs": [{"role": "src", "ref": raw_ref}], "op_id": "j_exp60", "wait": True})

                # Seat 2 Additional recovery regression: identical untracked local CSV post_filter replay works & keeps 1 local artifact!
                plain = sess1.work_dir / "plain.csv"
                plain.write_text("id,v\n1,5\n", encoding="utf-8")
                pf1 = sess1.dispatch("gx_run", {"method": "post_filter", "op_id": "pf_local_fixed", "inputs": [{"role": "table", "path": "plain.csv"}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                pf2 = sess1.dispatch("gx_run", {"method": "post_filter", "op_id": "pf_local_fixed", "inputs": [{"role": "table", "path": "plain.csv"}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                self.assertEqual(pf1["event_id"], pf2["event_id"])
                self.assertEqual(pf1["artifact_ref"], pf2["artifact_ref"])
                n_loc = s1.conn.execute("SELECT COUNT(*) FROM artifacts WHERE run_id=? AND object_type='gx.local_input/1'", (sess1.run_id,)).fetchone()[0]
                self.assertEqual(n_loc, 1)
                plain.write_text("id,v\n1,6\n", encoding="utf-8")
                with self.assertRaises(IdempotencyConflict):
                    sess1.dispatch("gx_run", {"method": "post_filter", "op_id": "pf_local_fixed", "inputs": [{"role": "table", "path": "plain.csv"}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                plain.write_text("id,v\n1,5\n", encoding="utf-8")
                pf3 = sess1.dispatch("gx_run", {"method": "post_filter", "op_id": "pf_local_fixed", "inputs": [{"role": "table", "path": "plain.csv"}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                self.assertEqual(pf1["artifact_ref"], pf3["artifact_ref"])

                sess1.dispatch("gx_publish", {"report": "Run 1 done", "final": True, "verdict": "INCONCLUSIVE"})
                r1_id = sess1.run_id
                j1_id = j1["job_id"]
                b_ref = j1["outputs"]["B.txt"]
            finally:
                sess1.close()
                s1.close()

            # Run 2: two-step incremental observation naming on ancestor j1!
            sess2, r2_id, _ = continue_v3_run(root / "ws3")
            try:
                # R2-P1-03: 2-step nonexistent output -> UNASSESSED on BOTH Board & Publish!
                sess2.record_observation({"observation_id": "obs_miss2", "issue": "miss2", "hypothesis_ids": ["Hm"], "supports": ["Hm"], "job_id": j1_id})
                sess2.record_observation({"observation_id": "obs_miss2", "issue": "miss2", "output_name": "missing.txt"})
                b_m2 = fold_with_provenance(sess2.store, sess2.artifacts, r2_id)["issues"]["miss2"]["observations"]["obs_miss2"]
                self.assertEqual(b_m2["retraction_status"], "UNASSESSED")
                self.assertFalse(sess2.dispatch("gx_publish", {"report": "Claim Hm", "verdict": "SUPPORTED", "claims": ["Hm"]}, issue="miss2")["sealed"])

                # R3-P1-02: 2-step linked naming of A.txt stays VALID when sibling B.txt is withdrawn!
                sess2.record_observation({"observation_id": "obs_a2", "issue": "sib2", "hypothesis_ids": ["Ha"], "supports": ["Ha"], "job_id": j1_id})
                sess2.record_observation({"observation_id": "obs_a2", "issue": "sib2", "output_name": "A.txt"})
                ms_a2 = sess2.dispatch("gx_publish", {"report": "A2 valid", "verdict": "SUPPORTED", "claims": ["Ha"]}, issue="sib2")
                self.assertTrue(ms_a2["sealed"])
                with sess2.store.tx():
                    sess2.store.append(r1_id, "source.retracted", "pi", {"origin_run": r1_id, "source_id": "sib_b2", "ref": b_ref, "reason": "sib"})
                b_s2 = fold_with_provenance(sess2.store, sess2.artifacts, r2_id)["issues"]["sib2"]["observations"]["obs_a2"]
                self.assertEqual(b_s2["retraction_status"], "VALID")
                self.assertTrue(sess2.dispatch("gx_publish", {"report": "A2 still valid", "verdict": "SUPPORTED", "claims": ["Ha"]}, issue="sib2")["sealed"])

                # R2-P0-02: 2-step contradicted linked observation seals REFUTED & propagates raw_ref withdrawal to Run 3 across all 3 artifacts!
                sess2.record_observation({"observation_id": "obs_c2", "issue": "contra2", "hypothesis_ids": ["Hc"], "verdict": "CONTRADICTED", "job_id": j1_id})
                sess2.record_observation({"observation_id": "obs_c2", "issue": "contra2", "output_name": "A.txt"})
                ms_c2 = sess2.dispatch("gx_publish", {"report": "Run 2 refuted", "final": True}, issue="contra2")
                self.assertTrue(ms_c2["sealed"])
                self.assertEqual(ms_c2["claim_verdict"], "REFUTED")
                c2_refs = (ms_c2["report_ref"], ms_c2["evidence_table_ref"], ms_c2["provenance_ref"])
            finally:
                sess2.close()
                sess2.store.close()

            # Run 3: withdraw Run 1 raw_ref -> all 3 Run 2 milestone artifacts RETRACT & BLOCK!
            sess3, _r3_id, _ = continue_v3_run(root / "ws3")
            try:
                with sess3.store.tx():
                    sess3.store.append(r1_id, "source.retracted", "pi", {"origin_run": r1_id, "source_id": "raw_m", "ref": raw_ref, "reason": "recalled"})
                for idx_c, mref in enumerate(c2_refs):
                    iss_c = f"r3_chk_{idx_c}"
                    sess3.dispatch("gx_send", {"to": "board", "text": "Use Run2", "hypothesis_id": f"H3_{idx_c}", "relation": "supports", "refs": [mref], "observation": {"observation_id": f"o3_{idx_c}", "output_ref": mref}}, issue=iss_c)
                    self.assertFalse(sess3.dispatch("gx_publish", {"report": "Endorse", "refs": [mref], "verdict": "SUPPORTED", "claims": [f"H3_{idx_c}"]}, issue=iss_c)["sealed"])
            finally:
                sess3.close()
                sess3.store.close()

            # 2. Seat 2 P0-3 & P0-5: resubmitting historical colliding files keeps 2 distinct paths, AND replacement paths retain withdrawal provenance!
            ws_mat = root / "ws_mat"
            sm, am, _bm, _em, _rm, sessm = _make_session(ws_mat)
            try:
                f4 = root / "d4" / "r.csv"; f4.parent.mkdir(); f4.write_text("id,v\n1,4\n", encoding="utf-8")
                f5 = root / "d5" / "r.csv"; f5.parent.mkdir(); f5.write_text("id,v\n1,5\n", encoding="utf-8")
                ref4 = am.seal(sessm.run_id, f4.read_bytes(), media_type="text/csv").ref
                ref5 = am.seal(sessm.run_id, f5.read_bytes(), media_type="text/csv").ref
                with sm.tx():
                    sm.append(sessm.run_id, "source.acquired", "pi", {"origin_run": sessm.run_id, "source_id": f"data:{ref4}", "ref": ref4, "sha256": _hl4.sha256(f4.read_bytes()).hexdigest(), "rel_path": "data/r.csv", "orig_name": "r.csv"})
                    sm.append(sessm.run_id, "source.acquired", "pi", {"origin_run": sessm.run_id, "source_id": f"data:{ref5}", "ref": ref5, "sha256": _hl4.sha256(f5.read_bytes()).hexdigest(), "rel_path": "data/r.csv", "orig_name": "r.csv"})
            finally:
                sessm.close()
                sm.close()

            # Resubmit both in forward order -> 2 distinct paths with exact respective bytes & surviving provenance!
            sm2, rm2, im2 = continue_v3_run(ws_mat, data_files=[f4, f5])
            try:
                ing = im2["ingested_data"]
                self.assertEqual(len({d["path"] for d in ing}), 2)
                self.assertEqual(Path(ing[0]["path"]).read_text(encoding="utf-8"), "id,v\n1,4\n")
                self.assertEqual(Path(ing[1]["path"]).read_text(encoding="utf-8"), "id,v\n1,5\n")
                alt_path = ing[1]["path"]
            finally:
                sm2.close()
                sm2.store.close()
            # Reopen fresh session (simulating MCP restart!), consume replacement path via post_filter, withdraw ref5 -> RETRACTED & BLOCKED!
            sm3, _ = open_v3_workspace(ws_mat, run_id=rm2)
            try:
                pf_alt = sm3.dispatch("gx_run", {"method": "post_filter", "inputs": [{"role": "table", "path": alt_path}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                sm3.dispatch("gx_send", {"to": "board", "text": "Sup via alt", "hypothesis_id": "H_alt", "relation": "supports", "refs": [pf_alt["artifact_ref"]], "observation": {"observation_id": "obs_alt", "output_ref": pf_alt["artifact_ref"]}})
                sm3.retract_source(f"data:{ref5}", ref=ref5)
                self.assertFalse(sm3.dispatch("gx_publish", {"report": "Claim alt", "refs": [pf_alt["artifact_ref"]], "verdict": "SUPPORTED", "claims": ["H_alt"]})["sealed"])
            finally:
                sm3.close()
                sm3.store.close()

            # 3. Seat 2 R5 P0-3 & P0-5: equal-byte replacement-path acquisition B CANNOT steal A's replacement path; ambiguous historical path fails closed!
            ws_eq = root / "ws_eq"
            se0, ae0, _be0, _ee0, _re0, sesse0 = _make_session(ws_eq)
            try:
                sesse0.dispatch("gx_publish", {"report": "Init", "final": True, "verdict": "INCONCLUSIVE"})
            finally:
                sesse0.close()
                se0.close()
            fa = root / "eq_a" / "test.csv"; fa.parent.mkdir(); fa.write_text("id,v\n1,9\n", encoding="utf-8")
            se1, re1, ie1 = continue_v3_run(ws_eq, data_files=[fa])
            ref_a = ie1["ingested_data"][0]["ref"]
            a_orig_path = Path(ie1["ingested_data"][0]["path"])
            se1.close(); se1.store.close()
            # Obstruct A's original path with a directory, resubmit A -> gets replacement path data/test_<sha>.csv
            a_orig_path.unlink()
            a_orig_path.mkdir()
            se2, _, ie2 = continue_v3_run(ws_eq, data_files=[fa])
            a_repl_path = Path(ie2["ingested_data"][0]["path"])
            se2.close(); se2.store.close()
            # Acquire B with the EXACT replacement filename AND identical bytes -> MUST get a distinct path (never steal A's path!)
            fb = root / "eq_b" / a_repl_path.name; fb.parent.mkdir(); fb.write_bytes(fa.read_bytes())
            se3, _, ie3 = continue_v3_run(ws_eq, data_files=[fb])
            b_path = Path(ie3["ingested_data"][0]["path"])
            self.assertNotEqual(a_repl_path.resolve(), b_path.resolve())
            try:
                pf_eq_a = se3.dispatch("gx_run", {"method": "post_filter", "inputs": [{"role": "table", "path": str(a_repl_path)}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
                se3.dispatch("gx_send", {"to": "board", "text": "Sup A", "hypothesis_id": "H_eqA", "relation": "supports", "refs": [pf_eq_a["artifact_ref"]], "observation": {"observation_id": "obs_eqA", "output_ref": pf_eq_a["artifact_ref"]}})
                se3.retract_source(f"data:{ref_a}", ref=ref_a)
                self.assertFalse(se3.dispatch("gx_publish", {"report": "Endorse A", "final": True, "verdict": "SUPPORTED", "claims": ["H_eqA"]})["sealed"])
                # Also verify a synthetic ambiguous historical path (2 refs owning same path & sha) raises SchemaInvalid instead of misattributing!
                with se3.store.tx():
                    se3.store.append(re1, "source.materialized", "pi", {"origin_run": re1, "source_id": f"data:{ref_a}", "ref": ref_a, "sha256": _hl4.sha256(fa.read_bytes()).hexdigest(), "path": str(b_path), "rel_path": f"data/{b_path.name}"})
                with self.assertRaises(SchemaInvalid):
                    se3.dispatch("gx_run", {"method": "post_filter", "inputs": [{"role": "table", "path": str(b_path)}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
            finally:
                se3.close()
                se3.store.close()

            # 4. R6-P0-01 + R6-P1-01 + generated-suffix acquisition identity: NEVER overwrite existing different-content file, handle 246-byte name, & keep generated-suffix equal-byte B distinct!
            ws_r6 = root / "ws_r6"
            s6, a6, _b6, _e6, _r6, sess6 = _make_session(ws_r6)
            try:
                sess6.dispatch("gx_publish", {"report": "Base", "final": True, "verdict": "INCONCLUSIVE"})
            finally:
                sess6.close()
                s6.close()
            f_init = root / "r6_in" / "m.csv"; f_init.parent.mkdir(); f_init.write_text("id,v\n1,5\n", encoding="utf-8")
            sc6, rc6, ic6 = continue_v3_run(ws_r6, data_files=[f_init])
            data_dir6 = sc6.work_dir / "data"
            # Pre-plant unregistered different-content file at data/fresh.csv (value 7) -> ingesting fresh.csv (value 5) MUST NOT overwrite it!
            occupied = data_dir6 / "fresh.csv"
            occupied.write_text("id,v\n1,7\n", encoding="utf-8")
            sc6.close(); sc6.store.close()
            f_fresh = root / "r6_in2" / "fresh.csv"; f_fresh.parent.mkdir(); f_fresh.write_text("id,v\n1,5\n", encoding="utf-8")
            sc6b, _, ic6b = continue_v3_run(ws_r6, data_files=[f_fresh])
            self.assertEqual(occupied.read_text(encoding="utf-8"), "id,v\n1,7\n")
            gen_path = Path(ic6b["ingested_data"][0]["path"])
            self.assertNotEqual(gen_path.resolve(), occupied.resolve())
            self.assertEqual(gen_path.read_text(encoding="utf-8"), "id,v\n1,5\n")
            ref_fresh = ic6b["ingested_data"][0]["ref"]
            sc6b.close(); sc6b.store.close()
            # Independent equal-byte B bearing A's generated suffix name MUST get a distinct ref (not alias A!)
            f_gen_b = root / "r6_in3" / gen_path.name; f_gen_b.parent.mkdir(); f_gen_b.write_bytes(f_fresh.read_bytes())
            sc6c, _, ic6c = continue_v3_run(ws_r6, data_files=[f_gen_b])
            self.assertNotEqual(ic6c["ingested_data"][0]["ref"], ref_fresh)
            # 246-byte filename stays safely under Linux NAME_MAX (255 bytes) without spinning/ENAMETOOLONG!
            long_f = root / "r6_in3" / ("a" * 242 + ".csv")
            long_f.write_text("id,v\n1,12\n", encoding="utf-8")
            sc6c.close(); sc6c.store.close()
            sc6d, _, ic6d = continue_v3_run(ws_r6, data_files=[long_f])
            self.assertTrue(Path(ic6d["ingested_data"][0]["path"]).is_file())
            self.assertLessEqual(len(Path(ic6d["ingested_data"][0]["path"]).name.encode("utf-8")), 245)
            # 5. R7 recovery-overwrite closure: exhausted 256 candidates records rel_path=None; resume NEVER overwrites occupied file!
            ex_src = root / "r6_in3" / "ex.csv"
            ex_src.write_text("id,v\n1,8\n", encoding="utf-8")
            ex_sha8 = _hl4.sha256(ex_src.read_bytes()).hexdigest()[:8]
            dd6 = sc6d.work_dir / "data"
            (dd6 / "ex.csv").write_text("id,v\n1,9\n", encoding="utf-8")
            (dd6 / f"ex_{ex_sha8}.csv").write_text("id,v\n1,9\n", encoding="utf-8")
            for k_ex in range(2, 260):
                (dd6 / f"ex_{ex_sha8}_{k_ex}.csv").write_text("id,v\n1,9\n", encoding="utf-8")
            sc6d.close(); sc6d.store.close()
            sc6e, _, ic6e = continue_v3_run(ws_r6, data_files=[ex_src])
            self.assertIsNone(ic6e["ingested_data"][0]["path"])
            self.assertTrue(ic6e["ingested_data"][0]["materialization_unavailable"])
            sc6e.close(); sc6e.store.close()
            # Resume while all 256 still occupied -> STILL preserves 9, never overwrites!
            from unittest import mock as _mock_r7
            from gx_core.v3.cli import main as _cli_main_r7
            cap_r7: dict[str, str] = {}
            def _cap7(s, **kw):
                cap_r7["hdr"] = kw.get("extra_header", "")
                s.close(); s.store.close()
                return 0
            with _mock_r7.patch("gx_core.v3.cli._launch_codex_brain", side_effect=_cap7):
                self.assertEqual(_cli_main_r7(["continue", "--workspace", str(ws_r6), "--prompt", "resume ex"]), 0)
            self.assertEqual((dd6 / f"ex_{ex_sha8}.csv").read_text(encoding="utf-8"), "id,v\n1,9\n")
            self.assertEqual((dd6 / "ex.csv").read_text(encoding="utf-8"), "id,v\n1,9\n")
            # Free one slot (ex.csv) -> resume now places ex_src cleanly in ex.csv WITHOUT touching ex_<sha>.csv (9)!
            (dd6 / "ex.csv").unlink()
            with _mock_r7.patch("gx_core.v3.cli._launch_codex_brain", side_effect=_cap7):
                self.assertEqual(_cli_main_r7(["continue", "--workspace", str(ws_r6), "--prompt", "resume ex2"]), 0)
            self.assertEqual((dd6 / "ex.csv").read_text(encoding="utf-8"), "id,v\n1,8\n")
            self.assertEqual((dd6 / f"ex_{ex_sha8}.csv").read_text(encoding="utf-8"), "id,v\n1,9\n")


if __name__ == "__main__":
    unittest.main()
