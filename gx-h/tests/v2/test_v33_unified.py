"""End-to-end regression tests for GX v3.3 unified perception, bio object bus, single evidence model, and autonomous compute."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from gx_core.errors import SchemaInvalid
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.gpu_allocator import GpuAllocator
from gx_core.v2.store import open_store
from gx_core.v3.agent_loop import ResearchAgentLoop
from gx_core.v3.catalog import UnifiedCatalog, bio_library_paths, load_python_script_spec, v3_limits_provider
from gx_core.v3.cli import DEFAULT_UNLIMITED_BUDGET, open_v3_workspace
from gx_core.v3.evidence import fold, fold_with_provenance, publish_milestone, scan_all_events
from gx_core.v3.materials import preview_material
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _make_pdb(chains: dict[str, list[tuple[int, str, str]]]) -> str:
    lines: list[str] = []
    serial = 1
    for cid, residues in chains.items():
        for resseq, icode, resname in residues:
            ic = (icode or " ")[:1]
            for aname, xoff in (("N", 0.0), ("CA", 1.2), ("C", 2.4), ("O", 3.2)):
                lines.append(
                    f"ATOM  {serial:5d}  {aname:<3s} {resname:>3s} {cid:1s}{resseq:4d}{ic:1s}   "
                    f"{resseq * 3.8 + xoff:8.3f}{0.0:8.3f}{0.0:8.3f}  1.00 20.00           {aname[0]:>2s}"
                )
                serial += 1
        lines.append("TER")
    lines.append("END")
    return "\n".join(lines) + "\n"


class V33UnifiedTests(unittest.TestCase):
    def test_01_raw_input_cannot_seal_supported_and_no_duplicate_job_edges(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v33_ev_") as td:
            root = Path(td)
            sess, rid = open_v3_workspace(root)
            try:
                # Raw untouched input FASTA sealed via local_input/1
                fasta = sess.work_dir / "wt.fasta"
                fasta.write_text(">WT\nACDEFGHIKLMNPQRSTVWY\n", encoding="utf-8")
                raw_art = sess.artifacts.seal(rid, fasta.read_bytes(), media_type="text/plain", object_type="gx.local_input/1", origin_ref="data:wt.fasta")
                with sess.store.tx():
                    sess.store.append(rid, "source.acquired", "lead", {"origin_run": rid, "source_id": "data:wt", "ref": raw_art.ref, "sha256": raw_art.sha256}, subject_id=raw_art.ref)

                # With 0 observations and ONLY raw input ref -> MUST NOT seal SUPPORTED!
                blk = publish_milestone(sess.store, sess.artifacts, rid, report="Unsupported claim on raw input only.", refs=[raw_art.ref], claim_verdict="SUPPORTED")
                self.assertFalse(blk["sealed"])
                self.assertTrue(any(b["code"] == "no_valid_supporting_evidence" for b in blk["blockers"]))

                # Run a real script job consuming raw_art -> produces derived output with 0 duplicate source.derived events!
                script = sess.work_dir / "calc.py"
                script.write_text(
                    "import argparse, json\nfrom pathlib import Path\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--seq'); ap.add_argument('--out')\n"
                    "a = ap.parse_args()\n"
                    "(Path(a.out) / 'result.json').write_text(json.dumps({'gx_metrics': {'pass_count': 0, 'ok': False, 'score': 0.91}}))\n",
                    encoding="utf-8",
                )
                jr = sess.dispatch("gx_run", {"method": "calc.py", "inputs": [{"role": "seq", "ref": raw_art.ref}], "wait": True})
                self.assertEqual(jr["status"], "SUCCEEDED")
                # Nested gx_metrics preserves 0 and False!
                self.assertEqual(jr["metrics_preview"]["pass_count"], 0)
                self.assertIs(jr["metrics_preview"]["ok"], False)
                self.assertEqual(jr["metrics_preview"]["score"], 0.91)
                out_ref = jr["outputs"]["result.json"]
                # No redundant persisted source.derived for compute job output!
                persisted_sd = [ev for ev in scan_all_events(sess.store, rid) if ev["kind"] == "source.derived" and ev["payload"].get("ref") == out_ref]
                self.assertEqual(persisted_sd, [])

                # Derived job output CAN seal SUPPORTED, AND retracting raw_art retracts derived output cleanly!
                ok_pub = publish_milestone(sess.store, sess.artifacts, rid, report="Derived analysis supports claim.", refs=[out_ref], claim_verdict="SUPPORTED")
                self.assertTrue(ok_pub["sealed"])
                with sess.store.tx():
                    sess.store.append(rid, "source.retracted", "lead", {"origin_run": rid, "ref": raw_art.ref, "source_id": "data:wt"})
                after_ret = publish_milestone(sess.store, sess.artifacts, rid, report="Re-attempt after retraction.", refs=[out_ref], claim_verdict="SUPPORTED")
                self.assertFalse(after_ret["sealed"])
                self.assertTrue(any(b["code"] == "cited_ref_retracted" for b in after_ret["blockers"]))

                # Payload event_id inside prediction MUST NOT overwrite authoritative event_id or crash fold()!
                evs = [
                    {"event_id": 1, "run_id": rid, "kind": "hypothesis.noted", "actor": "lead", "payload": {"id": "H1", "prediction": {"event_id": "bad_str", "metric": "ddg", "threshold": -1.0, "direction": "le"}}},
                    {"event_id": 2, "run_id": rid, "kind": "observation.recorded", "actor": "lead", "payload": {"observation_id": "O1", "hypothesis_ids": ["H1"], "metric": "ddg", "value": -2.0}},
                ]
                bd = fold(evs, primary_run_id=rid)
                self.assertEqual(bd["issues"]["default"]["hypotheses"]["H1"]["predictions"][0]["event_id"], 1)
            finally:
                sess.close()

    def test_02_blind_python_path_and_submission_dedup(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("requires root for UID drop")
        with tempfile.TemporaryDirectory(prefix="gx_v33_blind_") as td:
            root = Path(td)
            sess, rid = open_v3_workspace(root)
            try:
                art = sess.artifacts.seal(rid, b"x,y\n1,2\n2,4\n", media_type="text/csv", object_type="gx.local_input/1", origin_ref="data:xy.csv")
                d = sess.dispatch("gx_delegate", {"question": "Check xy.csv", "refs": [art.ref], "blind": True})
                bseat = d["seat_id"]
                # Blind seat runs `python` directly on turn 1 with numpy/scipy/gemmi/Bio available!
                ex = sess.dispatch(
                    "gx_exec",
                    {"command": "python -B -c \"import numpy, scipy, gemmi, Bio; open('check.txt','w').write('ok')\""},
                    seat_id=bseat,
                )
                self.assertEqual(ex["returncode"], 0, ex.get("stderr"))
                # Two gx_send turns with unchanged check.txt -> sealed ONCE, not duplicated!
                s1 = sess.dispatch("gx_send", {"to": "lead", "text": "Part 1"}, seat_id=bseat)
                self.assertEqual(len(s1["submissions"]), 1)
                s2 = sess.dispatch("gx_send", {"to": "lead", "text": "Part 2"}, seat_id=bseat)
                self.assertEqual(len(s2["submissions"]), 0)
                # Modify check.txt -> sealed cleanly as new artifact!
                sess.dispatch("gx_exec", {"command": "python -B -c \"open('check.txt','w').write('ok_v2')\""}, seat_id=bseat)
                s3 = sess.dispatch("gx_send", {"to": "lead", "text": "Part 3"}, seat_id=bseat)
                self.assertEqual(len(s3["submissions"]), 1)
                self.assertNotEqual(s3["submissions"][0]["sha256"], s1["submissions"][0]["sha256"])
            finally:
                sess.close()

    def test_03_full_page_pdf_render_char_pagination_and_agent_loop_image(self) -> None:
        bp_pdf = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/笔记 2026年11月25日.pdf")
        if bp_pdf.is_file():
            hashes: set[str] = set()
            for pno in (1, 2, 3, 4):
                pm = preview_material(bp_pdf, query=f"render=page:{pno};dpi=96")
                self.assertEqual(pm["format"], "pdf_page_render")
                self.assertIn("_mcp_image", pm)
                raw_png = base64.b64decode(pm["_mcp_image"]["data"])
                self.assertTrue(raw_png.startswith(b"\x89PNG\r\n\x1a\n"))
                hashes.add(hashlib.sha256(raw_png).hexdigest())
            # All 4 handwritten blueprint pages MUST produce 4 distinct rendered PNGs!
            self.assertEqual(len(hashes), 4)
            # `image=page:2` without :idx also renders full page!
            pm_img = preview_material(bp_pdf, query="image=page:2;dpi=96")
            self.assertEqual(pm_img["format"], "pdf_page_render")
            self.assertIn("_mcp_image", pm_img)

        # Character-offset pagination on large single-line JSON + AgentLoop multimodal delivery
        with tempfile.TemporaryDirectory(prefix="gx_v33_mat_") as td:
            root = Path(td)
            big_json = root / "single_line.json"
            big_json.write_text(json.dumps({"payload": "A" * 5000, "tail": "END_MARKER"}), encoding="utf-8")
            p1 = preview_material(big_json, query="offset=0;chars=100")
            self.assertTrue(p1["has_more"])
            self.assertEqual(len(p1["preview"]), 100)
            p2 = preview_material(big_json, query=f"offset={big_json.stat().st_size - 40};chars=100")
            self.assertFalse(p2["has_more"])
            self.assertIn("END_MARKER", p2["preview"])

            if bp_pdf.is_file():
                sess, rid = open_v3_workspace(root / "ws")
                try:
                    seen_msgs: list[list[dict]] = []

                    def fake_llm(messages, tools, *, seat_id):
                        seen_msgs.append(list(messages))
                        if len(seen_msgs) == 1:
                            return {"content": "", "tool_calls": [{"id": "c1", "name": "gx_find", "arguments": {"ref": str(bp_pdf), "query": "render=page:1;dpi=72"}}]}
                        return {"content": "Saw blueprint page 1.", "tool_calls": []}

                    loop = ResearchAgentLoop(sess, fake_llm)
                    res = loop.run("Inspect page 1")
                    self.assertEqual(res["turns"], 2)
                    # Turn 2 messages must include the multimodal image_url user message AFTER the tool message!
                    self.assertEqual(seen_msgs[1][-2]["role"], "tool")
                    self.assertEqual(seen_msgs[1][-1]["role"], "user")
                    self.assertTrue(any(pt.get("type") == "image_url" for pt in seen_msgs[1][-1]["content"]))
                finally:
                    sess.close()

    def test_04_crosswalk_gemmi_mutations_chain_prefix_and_panel_build_v3(self) -> None:
        for p in bio_library_paths():
            if p not in sys.path:
                sys.path.insert(0, p)
        import construct_crosswalk as cw

        with tempfile.TemporaryDirectory(prefix="gx_v33_bio_") as td:
            root = Path(td)
            # 1. Realistic 60-residue homotetramer where Chain D has 1 extra C-term residue (1.6% diff) & crystal has point mutation S2A
            aa_map = {"A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE", "G": "GLY", "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU", "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN", "R": "ARG", "S": "SER", "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR"}
            q_seq = "MSDEFGHIKLMNPQRSTVWYACDEFGHIKLMNPQRSTVWYACDEFGHIKLMNPQRSTVWY"
            # Crystal has S2A point mutation; Chains A/B/C model residues 1..59, Chain D models 1..60
            cryst_seq = "MADEFGHIKLMNPQRSTVWYACDEFGHIKLMNPQRSTVWYACDEFGHIKLMNPQRSTVWY"
            chain_a = [(i + 1, "", aa_map[ch]) for i, ch in enumerate(cryst_seq[:-1])]
            chain_d = [(i + 1, "", aa_map[ch]) for i, ch in enumerate(cryst_seq)]
            pdb_tet = root / "tet.pdb"
            pdb_tet.write_text(_make_pdb({"A": chain_a, "B": chain_a, "C": chain_a, "D": chain_d}), encoding="utf-8")

            xw = cw.build_construct_crosswalk(q_seq, pdb_tet, assay_mutations=["A:D3N+A:F5Y", "S2G"])
            # Near-tie prefers canonical Chain A over Chain D while transparently listing all 4 chains!
            self.assertEqual(xw["chain_id"], "A")
            self.assertTrue(xw["multi_chain_match"])
            self.assertIn("D", [c["chain_id"] for c in xw["candidate_chains"]])
            # Gemmi alignment keeps mutated residue pos 2 aligned (NOT dropped as unmodeled)!
            self.assertIn(2, xw["query_to_struct"])
            self.assertEqual(xw["query_to_struct"][2]["query_aa"], "S")
            self.assertEqual(xw["query_to_struct"][2]["aa"], "A")
            # Chain-prefixed mutation `A:D3N+A:F5Y` parses & round-trips cleanly!
            tr = cw.translate_mutations(xw, ["A:D3N+A:F5Y"], target="auth_seq_id", include_chain=True)
            self.assertEqual(tr, ["A:D3N+A:F5Y"])
            self.assertEqual(len(cw.parse_mutation_string(tr[0])), 2)

            # Real Run 4 EcAP 3TG0.pdb homotetramer: picks canonical Chain A (not D!) and reports D transparently!
            ecap_pdb = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx_v3_runs/bio_live_04_ecap_epistasis_feedback/work/data/gxa_01mb3nvcekr9jxv6aj/3TG0.pdb")
            ecap_fa = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx_v3_runs/bio_live_04_ecap_epistasis_feedback/work/data/gxa_01mb3nvce0f9w9w34s/ecap_mature_wt.fasta")
            if ecap_pdb.is_file() and ecap_fa.is_file():
                ecap_seq = "".join(ln.strip() for ln in ecap_fa.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith(">"))
                xw_ecap = cw.build_construct_crosswalk(ecap_seq, ecap_pdb, assay_mutations=["A:D101A+A:E322Y"])
                self.assertEqual(xw_ecap["chain_id"], "A")
                self.assertTrue(xw_ecap["multi_chain_match"])
                self.assertEqual(xw_ecap["ambiguous_chains"], ["A", "B", "C", "D"])
                self.assertTrue(xw_ecap["all_mutations_verified"])

            # 2. enzyme-panel-build@3 builds a panel with duration_minutes=None + preserved assay note AND gx_find recommends fast methods!
            short_a = [(1, "", "MET"), (2, "", "ALA"), (3, "", "ASP"), (4, "", "GLU"), (5, "", "PHE"), (6, "", "GLY")]
            sess, rid = open_v3_workspace(root / "ws")
            try:
                (sess.work_dir / "parent.json").write_text(json.dumps({"parent_id": "test_enz", "sequence": "MADEFG"}), encoding="utf-8")
                (sess.work_dir / "struct.pdb").write_text(_make_pdb({"A": short_a}), encoding="utf-8")
                (sess.work_dir / "muts.json").write_text(json.dumps({"parent_id": "test_enz", "variants": [{"id": "WT", "mutations": []}, {"id": "D3N", "mutations": ["D3N"]}]}), encoding="utf-8")
                (sess.work_dir / "assay.json").write_text(json.dumps({
                    "schema": "gx.enzyme_assay/2", "parent_id": "test_enz", "substrate_id": "pNPP",
                    "substrate_smiles": "O=[N+]([O-])c1ccc(OP(=O)(O)O)cc1", "temperature_c": 25.0, "ph": 8.0,
                    "duration_minutes": None, "note": "steady-state initial velocity; duration unknown",
                }), encoding="utf-8")
                r = sess.dispatch("gx_run", {
                    "method": "enzyme-panel-build",
                    "inputs": [
                        {"role": "parent_spec", "path": "parent.json"},
                        {"role": "structure", "path": "struct.pdb"},
                        {"role": "mutations_spec", "path": "muts.json"},
                        {"role": "assay", "path": "assay.json"},
                    ],
                    "wait": True,
                })
                self.assertEqual(r["status"], "SUCCEEDED", r.get("stderr_tail"))
                self.assertEqual(r["method"], "enzyme-panel-build@3")
                assay_out = sess.artifacts.read_json(r["outputs"]["assay.json"], run_id=rid)
                self.assertIsNone(assay_out["duration_minutes"])
                self.assertEqual(assay_out["note"], "steady-state initial velocity; duration unknown")

                # Unified schema discovery surfaces ALL fast enzyme methods on real panel.json!
                found = sess.dispatch("gx_find", {"ref": r["outputs"]["panel.json"], "query": "compatible=all"})
                cids = {m["id"] for m in found.get("compatible_methods") or ()}
                for expected in ("enzyme-sa-mpnn-batch@1", "enzyme-mpnn-epistasis-cached@1", "enzyme-catapro-batch@1", "enzyme-catpred@5", "enzyme-thermompnn@3"):
                    self.assertIn(expected, cids, f"missing {expected} from {cids}")
            finally:
                sess.close()

    def test_05_gpu_policy_cancel_and_unknown_env_honesty(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v33_comp_") as td:
            root = Path(td)
            # 1. Tool schema still strictly <= 2,910 B and 7 tools!
            schemas = resident_tool_schemas(blind=False)
            self.assertEqual(len(schemas), 7)
            self.assertLessEqual(len(json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2910)

            # 2. v3_limits_provider widens GPU scope to unrestricted (None) while preserving hardware ceilings!
            lim = v3_limits_provider()
            self.assertTrue(lim["switches"]["gpu_jobs"]["value"])
            self.assertIsNone(lim["switches"]["gpu_jobs"]["scope"])
            self.assertGreater(lim["gpu"]["max_self_memory_mib"], 0)

            # 3. Unknown explicit env_id raises SchemaInvalid loudly!
            bad_script = root / "bad_env.py"
            bad_script.write_text("GX_METHOD_SPEC = {'id': 'bad-env@1', 'env_id': 'nonexistent-env-xyz'}\nprint('hi')\n", encoding="utf-8")
            with self.assertRaises(SchemaInvalid):
                load_python_script_spec(bad_script)

            # 4. Real gx_run(method='cancel') cancels an in-flight background job cleanly!
            sess, rid = open_v3_workspace(root / "ws")
            try:
                (sess.work_dir / "sleeper.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
                sub = sess.dispatch("gx_run", {"method": "sleeper.py", "wait": False})
                jid = sub["job_id"]
                c_res = sess.dispatch("gx_run", {"method": "cancel", "params": {"job_id": jid, "reason": "control_failed_0_of_72"}})
                self.assertEqual(c_res["kind"], "cancel")
                self.assertEqual(c_res["status"], "CANCELLED")

                # 5. Hybrid CPU/GPU GX_METHOD_SPEC resolves pure CPU by default AND real GPU resource when params.device='cuda'!
                hybrid_py = sess.work_dir / "hybrid_gpu.py"
                hybrid_py.write_text(
                    "GX_METHOD_SPEC = {\n"
                    "    'id': 'hybrid-gpu@1',\n"
                    "    'parameter_defaults': {'device': 'cpu'},\n"
                    "    'resources': {'cpu_threads': 2, 'memory_mib': 4096, 'wall_seconds': 120},\n"
                    "    'gpu_resources': {'gpu': {'memory_mib': 12288, 'scope': 'custom_science'}, 'wall_seconds': 300},\n"
                    "}\nprint('ok')\n",
                    encoding="utf-8",
                )
                spec = load_python_script_spec(hybrid_py)
                self.assertEqual(spec.parameter_defaults["device"], "cpu")
                self.assertTrue(bool(spec.gpu_resources))
                bc_cpu = spec.to_bound_call(run_id=rid, op_id="op_cpu", edges=[], params=None, ops=None, artifacts=sess.artifacts, store=sess.store, budget_ref="default")
                self.assertIsNone(bc_cpu.resolved.gpu)
                bc_gpu = spec.to_bound_call(run_id=rid, op_id="op_gpu", edges=[], params={"device": "cuda"}, ops=None, artifacts=sess.artifacts, store=sess.store, budget_ref="default")
                self.assertIsNotNone(bc_gpu.resolved.gpu)
                self.assertEqual(bc_gpu.resolved.gpu["memory_mib"], 12288)
                # And enzyme-catapro-batch@1 honestly defaults to CPU in its CPU-only env!
                cat_spec = sess.catalog.resolve_method("enzyme-catapro-batch")
                self.assertIsNotNone(cat_spec)
                self.assertEqual(cat_spec.parameter_defaults["device"], "cpu")
                self.assertFalse(bool(cat_spec.gpu_resources))
            finally:
                sess.close()


if __name__ == "__main__":
    unittest.main()
