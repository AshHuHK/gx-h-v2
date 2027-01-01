"""Tests for GX v3.4: Domain-Agnostic Unified Core, 5 General Primitives, Global Cache & Extensibility."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

HARNESS_ROOT = Path(__file__).resolve().parents[2]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from gx_core.errors import SchemaInvalid
from gx_core.v3.catalog import UnifiedCatalog
from gx_core.v3.cli import open_v3_workspace
from gx_core.v3.session import resident_tool_schemas


class TestV34GeneralPrimitives(unittest.TestCase):
    def test_tool_schema_budget_and_render_hint(self) -> None:
        schemas = resident_tool_schemas(blind=False)
        self.assertEqual(len(schemas), 7)
        raw = json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(raw), 4200, f"LEAD_TOOLS exceeded 4200 B: {len(raw)}")
        find_schema = next(s for s in schemas if s["name"] == "gx_find")
        self.assertIn("render=page:", find_schema["description"])
        self.assertEqual(len(resident_tool_schemas(blind=True)), 3)

    def test_recursive_general_primitives_and_domain_agnostic_tier_ranking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cat = UnifiedCatalog(load_installed=True, work_dir=Path(td))
            cat._ensure_library_methods()
            expected = {
                "bio-fold@1",
                "bio-msa@1",
                "bio-score-variants@1",
                "bio-physics-energy@1",
                "bio-design@1",
            }
            for mid in expected:
                self.assertIn(mid, cat._methods, f"missing general primitive {mid}")
                sp = cat._methods[mid]
                self.assertEqual(sp.tier, "general")
                self.assertTrue(sp.reusable)
            # Helper module `_mpnn_gemmi.py` must NOT be registered as a runnable method
            self.assertTrue(all("_mpnn_gemmi" not in mid for mid in cat._methods))

            # Tier="general" surfaces top-5 on real scientific queries without any bio_* prefix hardcoding
            q_ppi = [it["id"] for it in cat.search(query="PPI binding epistasis ddg", limit=8)]
            self.assertTrue(any(m in q_ppi[:5] for m in ("bio-score-variants@1", "bio-physics-energy@1")), f"q_ppi={q_ppi}")

            q_fold = [it["id"] for it in cat.search(query="fold complex ligand affinity", limit=8)]
            self.assertIn("bio-fold@1", q_fold[:5])

            q_msa = [it["id"] for it in cat.search(query="msa alignment conservation", limit=8)]
            self.assertIn("bio-msa@1", q_msa[:5])

            q_des = [it["id"] for it in cat.search(query="inverse folding sequence design", limit=8)]
            self.assertIn("bio-design@1", q_des[:5])

            # Object-compatible suggestions for raw PDB put general primitives right on top!
            comp = [it["id"] for it in cat.compatible_methods_for(filename="1JTG.pdb", media_type="chemical/x-pdb", limit=8)]
            self.assertGreaterEqual(len(expected & set(comp[:6])), 4, f"comp={comp}")

    def test_nested_and_ancestor_script_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            sess, rid1 = open_v3_workspace(root, gpu_slots_db=Path(td) / "gpu.db")
            try:
                (sess.work_dir / "out" / "field_model.cpp").write_text("int main(){return 0;}\n", encoding="utf-8")
                (sess.work_dir / "fit.py").write_text("print('ok')\n", encoding="utf-8")
                found_r1 = sess.gx_find(query="field_model.cpp")
                ids_r1 = [it["id"] for it in found_r1["items"]]
                self.assertIn("out/field_model.cpp", ids_r1)
                # Create linked continuation run r2 with separate work_subdir
                rid2 = sess.store.create_run("gx-v3-research", pins={"continued_from": rid1, "work_subdir": "work_r2"})["run_id"]
            finally:
                sess.close()
                sess.store.close()

            sess2, _ = open_v3_workspace(root, run_id=rid2, gpu_slots_db=Path(td) / "gpu.db")
            try:
                scripts = sess2.gx_find(kind="script")["items"]
                sids = [it["id"] for it in scripts]
                self.assertIn("prev1:out/field_model.cpp", sids)
                self.assertIn("prev1:fit.py", sids)
            finally:
                sess2.close()
                sess2.store.close()

    def test_exec_identical_rewrite_preserves_original_lineage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sess, _ = open_v3_workspace(Path(td) / "proj", gpu_slots_db=Path(td) / "gpu.db")
            try:
                raw_p = sess.work_dir / "raw.csv"
                raw_p.write_text("id,val\na,1\n", encoding="utf-8")
                r1 = sess.gx_exec(
                    "python3 -c \"open('out/clean.csv','w').write('id,val\\na,2\\n')\"",
                    inputs={"clean.csv": [str(raw_p)]},
                )
                ref1 = r1["sealed_outputs"][0]["ref"]
                self.assertTrue(r1["sealed_outputs"][0].get("parent_edges"))

                # Touch/rewrite identical bytes WITHOUT passing `inputs` -> MUST reuse ref1 instead of minting parentless orphan!
                r2 = sess.gx_exec(
                    "python3 -c \"import time; time.sleep(0.02); open('out/clean.csv','w').write('id,val\\na,2\\n')\""
                )
                self.assertEqual(r2["sealed_outputs"][0]["ref"], ref1)
                self.assertTrue(r2["sealed_outputs"][0].get("reused_existing"))
            finally:
                sess.close()
                sess.store.close()

    def test_fetch_scientific_uri_shorthands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sess, _ = open_v3_workspace(Path(td) / "proj", gpu_slots_db=Path(td) / "gpu.db")
            try:
                self.assertEqual(sess._resolve_fetch_url("pdb:1jtg"), "https://files.rcsb.org/download/1JTG.cif")
                self.assertEqual(sess._resolve_fetch_url("pdb:1jtg.pdb"), "https://files.rcsb.org/download/1JTG.pdb")
                self.assertEqual(sess._resolve_fetch_url("uniprot:P62593"), "https://rest.uniprot.org/uniprotkb/P62593.fasta")
                self.assertEqual(
                    sess._resolve_fetch_url("pmid:12345678"),
                    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id=12345678&retmode=xml",
                )
                self.assertEqual(sess._resolve_fetch_url("arxiv:2401.12345"), "https://arxiv.org/pdf/2401.12345.pdf")
            finally:
                sess.close()
                sess.store.close()

    def test_script_opt_in_gpu_and_forward_compatible_gpu_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sess, rid = open_v3_workspace(Path(td) / "proj", gpu_slots_db=Path(td) / "gpu.db")
            try:
                scr = sess.work_dir / "custom_gpu.py"
                scr.write_text("import os; open(os.environ['GX_OUT_DIR'] + '/ok.txt', 'w').write('ok')\n", encoding="utf-8")
                spec = sess.catalog.resolve_method("custom_gpu.py")
                self.assertIsNotNone(spec)

                call1 = spec.to_bound_call(
                    run_id=rid, op_id="op1", edges=(), params={},
                    ops={"gpu_mib": 8192, "gpu_count": 1, "gpu_scope": "custom_test"},
                    artifacts=sess.artifacts, store=sess.store, budget_ref=sess.budget_ref,
                )
                self.assertIsNotNone(call1.resolved.gpu)
                self.assertEqual(call1.resolved.gpu["memory_mib"], 8192)
                self.assertNotIn("count", call1.resolved.gpu)

                call2 = spec.to_bound_call(
                    run_id=rid, op_id="op2", edges=(), params={},
                    ops={"gpu_mib": 8192, "gpu_count": 2},
                    artifacts=sess.artifacts, store=sess.store, budget_ref=sess.budget_ref,
                )
                self.assertIsNotNone(call2.resolved.gpu)
                self.assertEqual(call2.resolved.gpu["count"], 2)
                self.assertEqual(call2.resolved.budget_amounts["gpu_jobs"], 2)
            finally:
                sess.close()
                sess.store.close()

    def test_single_file_reusable_and_global_cache_cross_project(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gcache = root / "station_cache"
            old_gc = os.environ.get("GX_GLOBAL_CACHE")
            os.environ["GX_GLOBAL_CACHE"] = str(gcache)
            try:
                script_src = """
import argparse, json
from pathlib import Path

GX_METHOD_SPEC = {
    "id": "demo-cache-prim@1",
    "tier": "general",
    "description": "Deterministic test primitive",
    "inputs": [{"role": "data", "required": True}],
    "outputs": [{"name": "out.json", "object_type": "demo/1"}],
    "parameter_defaults": {"scale": 2},
    "reusable": True,
}

ap = argparse.ArgumentParser()
ap.add_argument("--data", required=True, type=Path)
ap.add_argument("--scale", type=int, default=2)
ap.add_argument("--out", required=True, type=Path)
a = ap.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
val = int(a.data.read_text().strip()) * a.scale
(a.out / "out.json").write_text(json.dumps({"result": val, "gx_metrics": {"result": val}}))
"""
                prim_file = root / "demo_cache_prim.py"
                prim_file.write_text(script_src, encoding="utf-8")

                s1, rid1 = open_v3_workspace(root / "proj1", gpu_slots_db=root / "gpu1.db")
                try:
                    inp1 = s1.work_dir / "x.txt"
                    inp1.write_text("21", encoding="utf-8")
                    r1 = s1.gx_run(str(prim_file), inputs=[{"role": "data", "path": str(inp1)}], params={"scale": 3})
                    self.assertEqual(r1["status"], "SUCCEEDED")
                    self.assertFalse(r1.get("reused"))
                    self.assertEqual(s1.artifacts.read_json(r1["outputs"]["out.json"], run_id=rid1)["result"], 63)
                finally:
                    s1.close()
                    s1.store.close()

                s2, rid2 = open_v3_workspace(root / "proj2", gpu_slots_db=root / "gpu2.db")
                try:
                    inp2 = s2.work_dir / "x.txt"
                    inp2.write_text("21", encoding="utf-8")
                    r2 = s2.gx_run(
                        str(prim_file),
                        inputs=[{"role": "data", "path": str(inp2)}],
                        params={"scale": 3},
                        ops={"reuse": True},
                        op_id="op_cached_1",
                    )
                    self.assertEqual(r2["status"], "SUCCEEDED")
                    self.assertTrue(r2.get("reused"))
                    self.assertTrue(r2.get("reused_from_global_cache"))
                    self.assertIsNone(r2["job_id"])
                    self.assertEqual(s2.artifacts.read_json(r2["outputs"]["out.json"], run_id=rid2)["result"], 63)

                    r2_rep = s2.gx_run(
                        str(prim_file),
                        inputs=[{"role": "data", "path": str(inp2)}],
                        params={"scale": 3},
                        ops={"reuse": True},
                        op_id="op_cached_1",
                    )
                    self.assertEqual(r2_rep["outputs"]["out.json"], r2["outputs"]["out.json"])

                    # Different param MUST miss global cache cleanly!
                    r3 = s2.gx_run(
                        str(prim_file),
                        inputs=[{"role": "data", "path": str(inp2)}],
                        params={"scale": 4},
                        ops={"reuse": True},
                    )
                    self.assertEqual(r3["status"], "SUCCEEDED")
                    self.assertFalse(r3.get("reused"))
                    self.assertEqual(s2.artifacts.read_json(r3["outputs"]["out.json"], run_id=rid2)["result"], 84)
                finally:
                    s2.close()
                    s2.store.close()

                # Retraction non-resurrection: if proj1 retracts its job output, a sibling run in proj1
                # MUST NOT resurrect that retracted job via global cache fallback!
                s1b, _ = open_v3_workspace(root / "proj1", run_id=rid1, gpu_slots_db=root / "gpu1.db")
                try:
                    with s1b.store.tx():
                        s1b.store.append(rid1, "source.retracted", "lead", {"ref": r1["outputs"]["out.json"], "reason": "bad_run"})
                    rid1_next = s1b.store.create_run("gx-v3-research", pins={"continued_from": rid1})["run_id"]
                finally:
                    s1b.close()
                    s1b.store.close()

                s1c, _ = open_v3_workspace(root / "proj1", run_id=rid1_next, gpu_slots_db=root / "gpu1.db")
                try:
                    inp1c = s1c.work_dir / "x.txt"
                    inp1c.write_text("21", encoding="utf-8")
                    r_no_resurrect = s1c.gx_run(
                        str(prim_file),
                        inputs=[{"role": "data", "path": str(inp1c)}],
                        params={"scale": 3},
                        ops={"reuse": True},
                    )
                    self.assertEqual(r_no_resurrect["status"], "SUCCEEDED")
                    self.assertFalse(r_no_resurrect.get("reused"))
                    self.assertIsNotNone(r_no_resurrect["job_id"])
                finally:
                    s1c.close()
                    s1c.store.close()
            finally:
                if old_gc is None:
                    os.environ.pop("GX_GLOBAL_CACHE", None)
                else:
                    os.environ["GX_GLOBAL_CACHE"] = old_gc


if __name__ == "__main__":
    unittest.main()
