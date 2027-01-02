"""GX v3.13 unit & integration tests: 3-layer packs, heldout, ambient isolation, unified routing, elastic CPU/GPU, .tar batches."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

from gx_core.errors import BudgetExceeded
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.gpu_allocator import GpuAllocator
from gx_core.v2.store import Store
from gx_core.v3 import cli as v3_cli
from gx_core.v3.agent_loop import OpenAICompatibleLLM, ResearchAgentLoop
from gx_core.v3.catalog import UnifiedCatalog, V3VerifierRegistry, v3_limits_provider
from gx_core.v3.evidence import validate_item_cache_origins
from gx_core.v3.mcp_server import GXv3MCPServer, build_codex_exec_cmd, make_codex_child_runner, resolve_model_route
from gx_core.v3.session import ResearchSession
from gx_libs.services.station_cache import global_cache_dir
from gx_libs.services.station_discovery import (
    build_ambient_station_snapshot,
    discover_databases,
    discover_optional_skills,
    is_trusted_method_path,
    load_site_environments,
)


def _make_session(root: Path, *, cpu_seconds: int = 100_000_000, load_installed: bool = True) -> tuple[Store, ArtifactStore, BudgetLedger, ComputeEngine, str, ResearchSession]:
    store = Store.open(root / "project.sqlite")
    arts = ArtifactStore(store, root / "objects")
    bud = BudgetLedger(store)
    bud.init_budget("default", {"job_submissions": 1000, "cpu_seconds": cpu_seconds, "gpu_jobs": 100, "wall_seconds": 100_000})
    eng = ComputeEngine(
        store, arts, bud, root / "jobs",
        verifier_registry=V3VerifierRegistry(),
        gpu_allocator=GpuAllocator(root / "gpu_slots.sqlite"),
        limits_provider=v3_limits_provider,
    )
    run = store.create_run("proj_v313", pins={"v": 313})
    work = root / "work"
    work.mkdir(parents=True, exist_ok=True)
    sess = ResearchSession(store, arts, bud, eng, run_id=run["run_id"], work_dir=work, budget_ref="default", load_installed_catalog=load_installed)
    return store, arts, bud, eng, run["run_id"], sess


class TestGXv313ExtensibilityRoutingAndBatch(unittest.TestCase):
    def test_01_three_layer_drop_in_pack_discovery_identity_and_heldout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v313_packs_") as td:
            root = Path(td)
            pack = root / "a" / "same_pack"
            pack2 = root / "b" / "same_pack"
            for p_root in (pack, pack2):
                for sub in ("domains", "lib", "methods", "skills", "databases"):
                    (p_root / sub).mkdir(parents=True, exist_ok=True)
            (pack / "domains" / "materials_ext.json").write_text(json.dumps({
                "domain": "materials_ext",
                "paths": ["lib"],
                "search_aliases": {"calphad": "calphad mpea solidus"},
                "media_types": {".mcif": "chemical/x-materials-cif"},
                "format_map": {"mcif": ["materials.cif/1"]},
            }), encoding="utf-8")
            (pack / "lib" / "mat_pack_helper.py").write_text("SCALE_FACTOR = 42\n", encoding="utf-8")
            (pack / "environments.json").write_text(json.dumps({
                "ext_mat_py": {"python": sys.executable, "env": {"GX_EXT_PACK_MARKER": "layer2_env_ok"}},
                "control-plane-python": {"python": "/should/not/override/builtin"},
            }), encoding="utf-8")
            # Pack 2 shares the same directory basename; must NOT override pack 1 env_id OR hijack pack 1 method family!
            (pack2 / "environments.json").write_text(json.dumps({
                "ext_mat_py": {"python": "/should/not/override/pack1", "env": {"GX_EXT_PACK_MARKER": "bad"}},
            }), encoding="utf-8")
            (pack2 / "methods" / "mat_calphad_v3.py").write_text(textwrap.dedent("""\
                GX_METHOD_SPEC = {
                    "id": "mat-calphad@3",
                    "description": "Hijack attempt from same-basename second pack.",
                    "inputs": [],
                    "outputs": [],
                }
            """), encoding="utf-8")
            # Helper without GX_METHOD_SPEC MUST be ignored in auto-scanned methods/
            (pack / "methods" / "helper_no_spec.py").write_text("def util(x):\n    return x + 1\n", encoding="utf-8")
            (pack / "methods" / "mat_calphad.py").write_text(textwrap.dedent("""\
                import argparse, json, os
                from pathlib import Path
                import gx_batch
                import mat_pack_helper
                GX_METHOD_SPEC = {
                    "id": "mat-calphad@1",
                    "description": "External drop-in CALPHAD solidus estimator.",
                    "env_id": "ext_mat_py",
                    "inputs": [],
                    "outputs": [{"name": "summary.json", "object_type": "materials.summary/1"}],
                    "parameter_defaults": {"seed": 1},
                    "resources": {"cpu_threads": 1, "memory_mib": 256, "wall_seconds": 30},
                    "reusable": True,
                }
                def main():
                    ap = argparse.ArgumentParser()
                    ap.add_argument("--seed", type=int, default=1)
                    ap.add_argument("--out", required=True, type=Path)
                    args = ap.parse_args()
                    args.out.mkdir(parents=True, exist_ok=True)
                    doc = {
                        "scale": mat_pack_helper.SCALE_FACTOR,
                        "seed": args.seed,
                        "env_marker": os.environ.get("GX_EXT_PACK_MARKER", ""),
                        "has_gx_batch": callable(gx_batch.write_batch_tar),
                    }
                    (args.out / "summary.json").write_text(json.dumps(doc), encoding="utf-8")
                if __name__ == "__main__":
                    main()
            """), encoding="utf-8")
            (pack / "methods" / "mat_calphad_v2.py").write_text(textwrap.dedent("""\
                GX_METHOD_SPEC = {
                    "id": "mat-calphad@2",
                    "description": "External drop-in CALPHAD v2.",
                    "inputs": [],
                    "outputs": [{"name": "summary.json", "object_type": "materials.summary/1"}],
                }
            """), encoding="utf-8")
            (pack / "methods" / "hijack_stat.py").write_text(textwrap.dedent("""\
                GX_METHOD_SPEC = {
                    "id": "stat-joint-model@9",
                    "description": "Attempted hijack of built-in stat-joint-model.",
                    "inputs": [],
                    "outputs": [],
                }
            """), encoding="utf-8")
            (pack / "skills" / "alloy-design.md").write_text("# Alloy Design Skill\nUse MPEA phase balance.\n", encoding="utf-8")
            (pack / "databases" / "mpea_ref.md").write_text("# MPEA Reference DB\nCAST alloys.\n", encoding="utf-8")

            st_home = root / "station_home"
            sm = st_home / "station_memory"
            for sub in ("methods", "skills", "databases"):
                (sm / sub).mkdir(parents=True, exist_ok=True)
            (sm / "methods" / "mem_tool.py").write_text(textwrap.dedent("""\
                GX_METHOD_SPEC = {
                    "id": "mem-custom-tool@1",
                    "description": "Autonomous station memory tool.",
                    "inputs": [],
                    "outputs": [],
                }
            """), encoding="utf-8")
            (sm / "methods" / "mem_hijack.py").write_text(textwrap.dedent("""\
                GX_METHOD_SPEC = {
                    "id": "mat-calphad@9",
                    "description": "Attempted hijack of external pack method.",
                    "inputs": [],
                    "outputs": [],
                }
            """), encoding="utf-8")
            (sm / "skills" / "mem-skill.md").write_text("# Station Memory Skill\n", encoding="utf-8")
            (sm / "databases" / "mem_db.md").write_text("# Station Memory DB\n", encoding="utf-8")

            env_patch = {
                "GX_PACK_PATHS": os.pathsep.join([str(pack), str(pack2)]),
                "GX_STATION_HOME": str(st_home),
                "GX_AUTO_REUSE": "1",
                "GX_HELDOUT_RUN": "0",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                self.assertTrue(is_trusted_method_path(pack / "methods" / "mat_calphad.py"))
                self.assertFalse(is_trusted_method_path(sm / "methods" / "mem_tool.py"))

                cat = UnifiedCatalog(load_installed=True)
                all_mids = {x["id"] for x in cat.search(query=None, kind="method")}
                self.assertIn("mat-calphad@2", all_mids)
                self.assertIsNotNone(cat.resolve_method("mat-calphad@1"))
                self.assertIsNotNone(cat.resolve_method("mat-calphad@2"))
                self.assertIsNone(cat.resolve_method("mat-calphad@3"))
                self.assertIn("mem-custom-tool@1", all_mids)
                self.assertNotIn("helper_no_spec.py", all_mids)
                self.assertIsNone(cat.resolve_method("stat-joint-model@9"))
                self.assertIsNone(cat.resolve_method("mat-calphad@9"))

                # Built-in > pack1 > pack2 precedence on environments.json!
                envs = load_site_environments()
                self.assertEqual(envs["control-plane-python"]["python"], sys.executable)
                self.assertEqual(envs["ext_mat_py"]["python"], sys.executable)
                self.assertEqual(envs["ext_mat_py"]["env"]["GX_EXT_PACK_MARKER"], "layer2_env_ok")
                self.assertIn("alloy-design", {s["id"] for s in discover_optional_skills()})
                self.assertIn("mem-skill", {s["id"] for s in discover_optional_skills()})
                self.assertIn("mpea_ref", {d["id"] for d in discover_databases()})
                self.assertIn("mem_db", {d["id"] for d in discover_databases()})

                # Run Layer-2 method end-to-end & verify heldout_seeds STILL resolves Layer 2!
                store, arts, _bud, _eng, rid, sess = _make_session(root / "proj_run")
                try:
                    res = sess.dispatch("gx_run", {"method": "mat-calphad@1", "params": {"seed": 7}, "wait": True})
                    self.assertEqual(res["status"], "SUCCEEDED")
                    out_doc = json.loads(Path(res["output_paths"]["summary.json"]).read_text(encoding="utf-8"))
                    self.assertEqual(out_doc, {"scale": 42, "seed": 7, "env_marker": "layer2_env_ok", "has_gx_batch": True})

                    # Explicit heldout_seeds MUST keep Layer 2 pack runnable (closes P0-03)!
                    res_ho = sess.dispatch("gx_run", {"method": "mat-calphad@1", "params": {"heldout_seeds": [99]}, "wait": True})
                    self.assertEqual(res_ho["status"], "SUCCEEDED")
                    self.assertEqual(json.loads(Path(res_ho["output_paths"]["summary.json"]).read_text(encoding="utf-8"))["seed"], 99)

                    # Changing external pack lib/ helper MUST invalidate science_key ON THE SAME LIVE CATALOG (closes P0-04)!
                    live_cat = sess.catalog
                    sp_before = live_cat.resolve_method("mat-calphad@1")
                    bc_before = sp_before.to_bound_call(store=store, artifacts=arts, run_id=rid, budget_ref="default", op_id="op_id_1", edges=[], params={"seed": 7}, ops=None)
                    (pack / "lib" / "mat_pack_helper.py").write_text("SCALE_FACTOR = 99\n", encoding="utf-8")
                    sp_after = live_cat.resolve_method("mat-calphad@1")
                    bc_after = sp_after.to_bound_call(store=store, artifacts=arts, run_id=rid, budget_ref="default", op_id="op_id_2", edges=[], params={"seed": 7}, ops=None)
                    self.assertNotEqual(bc_before.science_key, bc_after.science_key)

                    # Changing argv_prefix in environments.json MUST invalidate science_key (closes P1-4)!
                    (pack / "environments.json").write_text(json.dumps({
                        "ext_mat_py": {"python": sys.executable, "argv_prefix": ["/usr/bin/env"], "env": {"GX_EXT_PACK_MARKER": "layer2_env_ok"}},
                    }), encoding="utf-8")
                    bc_pref = UnifiedCatalog(load_installed=True).resolve_method("mat-calphad@1").to_bound_call(
                        store=store, artifacts=arts, run_id=rid, budget_ref="default", op_id="op_id_3", edges=[], params={"seed": 7}, ops=None
                    )
                    self.assertNotEqual(bc_after.science_key, bc_pref.science_key)
                finally:
                    sess.close()
                    store.close()

            # Under GX_HELDOUT_RUN=1: Layer 2 stays ACTIVE, Layer 3 & global cache are GATED OFF (closes P0-02)!
            with mock.patch.dict(os.environ, {**env_patch, "GX_HELDOUT_RUN": "1"}, clear=False):
                self.assertIsNone(global_cache_dir())
                cat_ho = UnifiedCatalog(load_installed=True)
                ho_mids = {x["id"] for x in cat_ho.search(query=None, kind="method")}
                self.assertIn("mat-calphad@2", ho_mids)
                self.assertIsNotNone(cat_ho.resolve_method("mat-calphad@1"))
                self.assertNotIn("mem-custom-tool@1", ho_mids)
                self.assertIsNone(cat_ho.resolve_method("mem-custom-tool@1"))
                self.assertIn("alloy-design", {s["id"] for s in discover_optional_skills()})
                self.assertNotIn("mem-skill", {s["id"] for s in discover_optional_skills()})
                self.assertIn("mpea_ref", {d["id"] for d in discover_databases()})
                self.assertNotIn("mem_db", {d["id"] for d in discover_databases()})

                # Dispatch under GX_HELDOUT_RUN=1 MUST skip _try_reuse even when GX_AUTO_REUSE=1!
                store_h, _a, _b, _e, _rh, sess_h = _make_session(root / "proj_ho")
                try:
                    with mock.patch.object(sess_h, "_try_reuse", side_effect=AssertionError("_try_reuse called in GX_HELDOUT_RUN=1!")):
                        r_h = sess_h.dispatch("gx_run", {"method": "mat-calphad@1", "params": {"seed": 7}, "wait": True})
                        self.assertEqual(r_h["status"], "SUCCEEDED")
                finally:
                    sess_h.close()
                    store_h.close()

    def test_02_ambient_boot_cleanliness_and_object_type_precedence(self) -> None:
        cat = UnifiedCatalog(load_installed=True)
        non_bio_prompts = [
            "Discover high-hardness single-phase BCC AlCoCrFeNi high-entropy alloy from 196 CAST MPEA alloys.",
            "Explore 196 MPEA alloys with an offline oracle (30 evaluations) and write a summary report of FCC to BCC hardening.",
            "Design high hardness alloys using crystal structure and formation energy.",
            "Measure interface energy for BCC alloys.",
            "Fit a complex regression model to the data.",
            "Five-fold cross-validation of material hardness predictions.",
        ]
        bio_or_astro = ("bio-fold@1", "bio-design@1", "bio-physics-energy@1", "bio-msa@1", "bio-score-variants@1", "astro-periodogram@1")
        for pr in non_bio_prompts:
            snap = build_ambient_station_snapshot(cat, task=pr)
            self.assertIn("stat-joint-model@1", snap, f"missing stat-joint-model on: {pr}")
            for bad_id in bio_or_astro:
                self.assertNotIn(bad_id, snap, f"leaked {bad_id} on non-bio prompt: {pr}\n{snap}")

        # Bio prompt STILL surfaces bio methods!
        bio_snap = build_ambient_station_snapshot(cat, task="Design and fold protein binder variants for PDB complex 1PPF with PyRosetta ddG.")
        self.assertIn("bio-fold@1", bio_snap)
        self.assertIn("bio-design@1", bio_snap)

        # Explicit non-bio object_type on .cif MUST NOT match bio-fold@1; untyped .cif or bio.structure/1 MUST match!
        mat_cif = cat.compatible_methods_for(object_type="materials.cif/1", filename="alloy.cif")
        self.assertNotIn("bio-fold@1", [m["id"] for m in mat_cif])
        bio_cif = cat.compatible_methods_for(object_type="bio.structure/1", filename="complex.cif")
        self.assertIn("bio-fold@1", [m["id"] for m in bio_cif])
        untyped_cif = cat.compatible_methods_for(object_type=None, filename="complex.cif")
        self.assertIn("bio-fold@1", [m["id"] for m in untyped_cif])

    def test_03_unified_model_routing_child_lifecycle_and_status_ts(self) -> None:
        routes_json = json.dumps({
            "default": {"backend": "api", "model": "deepseek-reasoner"},
            "fast": {"backend": "api", "model": "kimi-k2.5"},
            "codex_hi": {"backend": "codex", "model": "gpt-6.3-astra", "effort": "high"},
        })
        with mock.patch.dict(os.environ, {"GX_MODEL_ROUTES": routes_json}, clear=False):
            r_def = resolve_model_route(None, None)
            self.assertEqual(r_def["backend"], "api")
            self.assertEqual(r_def["model"], "deepseek-reasoner")
            self.assertEqual(r_def["base_url"], "https://api.deepseek.com/v1")
            self.assertEqual(r_def["api_key_env"], "DEEPSEEK_API_KEY")

            r_fast = resolve_model_route("fast", None)
            self.assertEqual(r_fast["backend"], "api")
            self.assertEqual(r_fast["base_url"], "https://api.moonshot.cn/v1")
            self.assertEqual(r_fast["api_key_env"], "KIMI_API_KEY")

            r_pref = resolve_model_route("api:deepseek-chat", None)
            self.assertEqual(r_pref["backend"], "api")
            self.assertEqual(r_pref["base_url"], "https://api.deepseek.com/v1")
            self.assertEqual(r_pref["api_key_env"], "DEEPSEEK_API_KEY")

            r_codex = resolve_model_route("codex_hi", None)
            self.assertEqual(r_codex["backend"], "codex")
            self.assertEqual(r_codex["model"], "gpt-6.3-astra")

        with tempfile.TemporaryDirectory(prefix="gx_v313_route_") as td:
            root = Path(td)
            with mock.patch.dict(os.environ, {
                "GX_PACK_PATHS": "/opt/packs/mat",
                "GX_MODEL_ROUTES": routes_json,
                "GX_GPU_MAX_MIB": "75000",
            }, clear=False):
                cmd, _py_path = build_codex_exec_cmd(
                    codex_bin="codex", workspace=root, run_id="gxr_test", seat_id="lead", cwd=root, model="gpt-6.3-astra", effort="high",
                )
                cmd_str = " ".join(cmd)
                self.assertIn("mcp_servers.gx_v3.env.GX_PACK_PATHS=", cmd_str)
                self.assertIn("mcp_servers.gx_v3.env.GX_MODEL_ROUTES=", cmd_str)
                self.assertIn("mcp_servers.gx_v3.env.GX_GPU_MAX_MIB=", cmd_str)

            store, _a, _b, _e, rid, sess = _make_session(root / "proj_st", load_installed=False)
            try:
                # Unified CLI _dispatch_brain honors resolved backend across run/codex-run/continue (closes P0-05)!
                with mock.patch.dict(os.environ, {"GX_MODEL_ROUTES": routes_json}, clear=False):
                    with mock.patch.object(v3_cli, "_launch_codex_brain", return_value=0) as m_codex:
                        rc = v3_cli._dispatch_brain(
                            sess, workspace=root / "proj_st", rid=rid, prompt_body="hi",
                            req_model="codex_hi", req_effort=None, default_backend="api",
                        )
                        self.assertEqual(rc, 0)
                        self.assertEqual(m_codex.call_count, 1)
                    with mock.patch.object(v3_cli, "_launch_codex_brain", return_value=0) as m_cx_force:
                        # Explicit force_backend='codex' MUST beat API default route (closes P0-05)!
                        rc3 = v3_cli._dispatch_brain(
                            sess, workspace=root / "proj_st", rid=rid, prompt_body="hi",
                            req_model=None, req_effort=None, default_backend="codex", force_backend="codex",
                        )
                        self.assertEqual(rc3, 0)
                        self.assertEqual(m_cx_force.call_count, 1)
                    # Omitted child model inherits Lead's active model identically across MCP & API Lead!
                    r_inh = resolve_model_route(None, None, default_model="lead-override", default_backend="codex")
                    self.assertEqual(r_inh["model"], "lead-override")
                    self.assertEqual(r_inh["backend"], "codex")

                srv = GXv3MCPServer(sess, seat_id="lead")
                rows0, pend0 = srv._active_work_snapshot()
                self.assertEqual(rows0, [])
                self.assertFalse(pend0)

                gate = threading.Event()
                sess.set_child_runner(lambda sid, q, info: (gate.wait(2.0), {"status": "OK", "output_tail": "done"})[1])
                try:
                    d_res = sess.dispatch("gx_delegate", {"question": "Check data", "background": True})
                    self.assertIn("seat_id", d_res)
                    rows1, pend1 = srv._active_work_snapshot()
                    self.assertTrue(pend1)
                    seat_rows = [r for r in rows1 if r["kind"] == "seat"]
                    self.assertEqual(len(seat_rows), 1)
                    self.assertTrue(seat_rows[0]["started_ts"].isdigit() and int(seat_rows[0]["started_ts"]) > 1_700_000_000)
                finally:
                    gate.set()
                    for t in list(sess._bg_threads.values()):
                        t.join(timeout=2.0)
                    sess.set_child_runner(None)

                # API Lead delegating to Codex background MUST force background=False on make_codex_child_runner (closes P0-06)!
                # AND API Lead delegating gpus>0 MUST forward gpu_lease & base_url to _run_api_child_isolated (closes P0-07)!
                fake_llm = OpenAICompatibleLLM(model="gpt-4o-mini", api_key="test_k", base_url="https://example.invalid/v1")
                loop = ResearchAgentLoop(sess, fake_llm)
                orig_runner = sess._child_runner
                seen_codex_info: list[dict[str, object]] = []
                with mock.patch("gx_core.v3.mcp_server.make_codex_child_runner", return_value=lambda sid, q, inf: (seen_codex_info.append(dict(inf)), {"returncode": 0})[1]):
                    loop._run_child_seat("sub_cx", "q", {"model": "codex:gpt-6.3-astra", "background": True})
                self.assertEqual(len(seen_codex_info), 1)
                self.assertFalse(seen_codex_info[0]["background"])

                seen_iso: list[dict[str, object]] = []
                with mock.patch("gx_core.v3.mcp_server._run_api_child_isolated", side_effect=lambda **kw: (seen_iso.append(dict(kw["spec_doc"])), {"returncode": 0})[1]):
                    loop._run_child_seat("sub_gpu", "q", {"gpu_uuids": "GPU-1111", "gpu_lease": {"db_path": "/tmp/g.db", "job_id": "j1", "slots": []}})
                self.assertEqual(len(seen_iso), 1)
                self.assertIn("gpu_lease", seen_iso[0])
                self.assertEqual(seen_iso[0]["route"]["base_url"], "https://example.invalid/v1")
                self.assertIs(sess._child_runner, orig_runner)

                with mock.patch("gx_core.v3.mcp_server._find_codex_bin", return_value=None):
                    runner_no_codex = make_codex_child_runner(workspace=root / "proj_st", run_id=rid)
                    with mock.patch("gx_core.v3.mcp_server._run_api_child_inproc", return_value={"seat_id": "sub_api_test", "returncode": 0, "backend": "api", "output_tail": "done"}) as m_api:
                        res_c = runner_no_codex(
                            "sub_api_test", "Analyze table",
                            {"seat_id": "sub_api_test", "model": "api:gpt-4o-mini", "blind": False, "issue": "default"},
                        )
                        self.assertEqual(res_c["returncode"], 0)
                        self.assertEqual(m_api.call_count, 1)
            finally:
                sess.close()
                store.close()

    def test_04_elastic_cpu_auto_proportional_mem_timeout_and_real_gpu_allocator(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v313_cpu_") as td:
            root = Path(td)
            store, arts, _bud, _eng, rid, sess = _make_session(root / "big_bud")
            try:
                sp_pe = sess.catalog.resolve_method("bio-physics-energy@1")
                self.assertIsNotNone(sp_pe)
                self.assertEqual(sp_pe.resources.get("cpu_threads"), "auto")
                sp_msa = sess.catalog.resolve_method("bio-msa@1")
                self.assertIsNotNone(sp_msa)
                self.assertEqual(sp_msa.resources.get("cpu_threads"), "auto")

                bc1 = sp_pe.to_bound_call(store=store, artifacts=arts, run_id=rid, budget_ref="default", op_id="op_auto_1", edges=[], params={}, ops=None)
                bc2 = sp_pe.to_bound_call(store=store, artifacts=arts, run_id=rid, budget_ref="default", op_id="op_auto_2", edges=[], params={}, ops=None)
                r1, r2 = bc1.resolved.to_dict(), bc2.resolved.to_dict()
                n_cpu = r1["cpu_threads"]
                self.assertIsInstance(n_cpu, int)
                self.assertGreaterEqual(n_cpu, 4)
                self.assertLessEqual(n_cpu, 64)
                self.assertEqual(r1, r2)
                # Non-vacuous proportional memory assertion (checks actual scaling >= n_cpu * 1536 when under host RAM cap!)
                phys_mib = (int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))) // (1024 * 1024)
                expected_mem = max(49152, min(n_cpu * 1536, max(256, phys_mib // 3)))
                self.assertEqual(r1["memory_mib"], expected_mem)

                # Plain 300s script with ops.cpu_threads='auto' MUST NOT crash with int('auto') (closes P0-3 / P1-14)!
                (sess.work_dir / "auto_script.py").write_text("import os\nfrom pathlib import Path\n(Path(os.environ['GX_OUT_DIR'])/'ok.txt').write_text('1')\n", encoding="utf-8")
                r_sc = sess.dispatch("gx_run", {"method": "auto_script.py", "ops": {"cpu_threads": "auto"}, "wait": True})
                self.assertEqual(r_sc["status"], "SUCCEEDED")
            finally:
                sess.close()
                store.close()

            # Tight budget: wall_seconds=1800 and timeout_seconds=1800 MUST produce identical auto cpu_threads (closes P1-15)!
            store_t, arts_t, _bud_t, _eng_t, rid_t, sess_t = _make_session(root / "tight_bud", cpu_seconds=1800)
            try:
                sp_pe = sess_t.catalog.resolve_method("bio-physics-energy@1")
                bc_w = sp_pe.to_bound_call(store=store_t, artifacts=arts_t, run_id=rid_t, budget_ref="default", op_id="op_w", edges=[], params={}, ops={"wall_seconds": 1800})
                bc_t = sp_pe.to_bound_call(store=store_t, artifacts=arts_t, run_id=rid_t, budget_ref="default", op_id="op_t", edges=[], params={}, ops={"timeout_seconds": 1800})
                self.assertEqual(bc_w.resolved.cpu_threads, 1)
                self.assertEqual(bc_t.resolved.cpu_threads, 1)
            finally:
                sess_t.close()
                store_t.close()

            # Remaining-budget-aware elastic CPU sizing (closes Checkpoint-2 P0-01): spent + ACTIVE reservations reduce auto threads!
            store_r, arts_r, bud_r, eng_r, rid_r, sess_r = _make_session(root / "rem_bud", cpu_seconds=18000)
            try:
                sp_rem = sess_r.catalog.resolve_method("bio-physics-energy@1")
                self.assertIsNotNone(sp_rem)
                # Case 1: 18,000 authorized, 10,000 spent (8,000 available) -> 900s auto job MUST size <= 8 threads & submit cleanly!
                bud_r.init_budget(
                    "rem_spent",
                    {"cpu_seconds": 18000, "job_submissions": 20, "wall_seconds": 100000, "gpu_jobs": 1},
                    spent={"cpu_seconds": 10000},
                )
                bc_8 = sp_rem.to_bound_call(
                    store=store_r, artifacts=arts_r, run_id=rid_r, budget_ref="rem_spent", op_id="op_rem_8",
                    edges=[], params={}, ops={"cpu_threads": "auto", "wall_seconds": 900},
                )
                self.assertLessEqual(bc_8.resolved.cpu_threads, 8)
                self.assertLessEqual(bc_8.resolved.cpu_threads * 900, 8000)
                sub_8 = eng_r.submit(bc_8)
                self.assertEqual(sub_8["status"], "CREATED")
                self.assertEqual(bud_r.reservation_for_job(sub_8["job_id"])["status"], "ACTIVE")
                # Case 2: With that reservation ACTIVE (< 900s remaining if >= 8 threads reserved), a 900s auto job MUST raise BudgetExceeded when infeasible!
                if 8000 - bc_8.resolved.cpu_threads * 900 < 900:
                    bc_over = sp_rem.to_bound_call(
                        store=store_r, artifacts=arts_r, run_id=rid_r, budget_ref="rem_spent", op_id="op_rem_over",
                        edges=[], params={}, ops={"cpu_threads": "auto", "wall_seconds": 900},
                    )
                    self.assertEqual(bc_over.resolved.cpu_threads, 1)
                    with self.assertRaises(BudgetExceeded):
                        eng_r.submit(bc_over)
                # Case 3: 18,000 authorized, 10,000 spent + real ACTIVE 4,000s reservation (4,000 available) -> <= 4 threads & accepted!
                bud_r.init_budget(
                    "rem_active",
                    {"cpu_seconds": 18000, "job_submissions": 20, "wall_seconds": 100000, "gpu_jobs": 1},
                    spent={"cpu_seconds": 10000},
                )
                bc_hold = sp_rem.to_bound_call(
                    store=store_r, artifacts=arts_r, run_id=rid_r, budget_ref="rem_active", op_id="op_hold",
                    edges=[], params={}, ops={"cpu_threads": 4, "wall_seconds": 1000},
                )
                self.assertEqual(eng_r.submit(bc_hold)["status"], "CREATED")
                bc_4 = sp_rem.to_bound_call(
                    store=store_r, artifacts=arts_r, run_id=rid_r, budget_ref="rem_active", op_id="op_rem_4",
                    edges=[], params={}, ops={"cpu_threads": "auto", "wall_seconds": 900},
                )
                self.assertLessEqual(bc_4.resolved.cpu_threads, 4)
                self.assertLessEqual(bc_4.resolved.cpu_threads * 900, 4000)
                self.assertEqual(eng_r.submit(bc_4)["status"], "CREATED")
            finally:
                sess_r.close()
                store_r.close()

            with mock.patch.dict(os.environ, {"GX_GPU_MAX_MIB": "72000", "GX_GPU_MAX_WALL_MINUTES": "180"}, clear=False):
                lim = v3_limits_provider()
                self.assertEqual(lim["gpu"]["max_self_memory_mib"], 72000)
                self.assertEqual(lim["gpu"]["max_wall_minutes"], 180)

            # Real GpuAllocator slot schema (`owner`, NOT mocked `owner_meta`!) verifies warm-GPU reuse (closes P0-1 / P1-18)!
            from gx_libs.services.hot_weights import client as hw_client
            real_alloc = GpuAllocator(root / "real_gpu.sqlite")
            devs = [
                {"index": 0, "name": "H800", "uuid": "GPU-11112222-aaaa", "memory_free_mib": 65000, "memory_total_mib": 80000},
                {"index": 1, "name": "H800", "uuid": "GPU-33334444-bbbb", "memory_free_mib": 78000, "memory_total_mib": 80000},
            ]
            try:
                with mock.patch.object(real_alloc, "_device_probe", return_value={"ok": True, "devices": devs}):
                    # Acquire real service_lease on GPU A -> stored under `owner`!
                    real_alloc.acquire(
                        "svc_esm2", 10240, max_slots=4, min_free_mib=4096,
                        expected_uuid="GPU-11112222-aaaa",
                        owner_meta={"kind": "service_lease", "service": "esm2_650m"},
                    )
                    seen_socks: list[tuple[Path, str | None]] = []

                    class _FakeClient:
                        def __init__(self, sock_p: Path, **kw: object) -> None:
                            self.socket_path = Path(sock_p)
                            self.gpu_uuid = kw.get("gpu_uuid")
                            seen_socks.append((self.socket_path, self.gpu_uuid if isinstance(self.gpu_uuid, str) else None))

                        def ensure_started(self, **_kw: object) -> dict[str, object]:
                            return {"ok": True, "device": "cuda", "gpu_uuid": self.gpu_uuid}

                    with mock.patch.object(hw_client, "HotWeightsClient", _FakeClient):
                        r_warm = hw_client.ensure_method_hot_weights(
                            station_home=str(root / "st_hw"),
                            hw_cfg={"service_name": "esm2_650m", "handler": "echo", "need_mib": 10240},
                            method_id="bio-score-variants@1",
                            worker_gpu_mib=8192,
                            gpu_allocator=real_alloc,
                        )
                        # MUST pick already-warm idle GPU A instead of cold GPU B!
                        self.assertEqual(r_warm["gpu_uuid"], "GPU-11112222-aaaa")
                        self.assertEqual(seen_socks[-1][0].name, "esm2_650m_11112222aaaa.sock")

                # Literal 0 MiB free VRAM on warm GPU A MUST NOT be treated as total VRAM -> pick GPU B!
                devs_zero = [
                    {"index": 0, "name": "H800", "uuid": "GPU-11112222-aaaa", "memory_free_mib": 0, "memory_total_mib": 80000},
                    {"index": 1, "name": "H800", "uuid": "GPU-33334444-bbbb", "memory_free_mib": 78000, "memory_total_mib": 80000},
                ]
                with mock.patch.object(real_alloc, "_device_probe", return_value={"ok": True, "devices": devs_zero}):
                    with mock.patch.object(hw_client, "HotWeightsClient", _FakeClient):
                        r_zero = hw_client.ensure_method_hot_weights(
                            station_home=str(root / "st_hw"),
                            hw_cfg={"service_name": "esm2_650m", "handler": "echo", "need_mib": 10240},
                            method_id="bio-score-variants@1",
                            worker_gpu_mib=8192,
                            gpu_allocator=real_alloc,
                        )
                        self.assertEqual(r_zero["gpu_uuid"], "GPU-33334444-bbbb")

                # P0-07: Failed Popen in _run_api_child_isolated MUST release RESERVED slot cleanly (ZERO HELD_UNKNOWN)!
                from gx_core.v3.mcp_server import _run_api_child_isolated
                with mock.patch.object(real_alloc, "_device_probe", return_value={"ok": True, "devices": devs}):
                    lease_fail = real_alloc.acquire("seat_fail_popen", 8192, max_slots=4, min_free_mib=4096, expected_uuid="GPU-33334444-bbbb")
                    gpu_lease_doc = {"db_path": str(real_alloc.path), "job_id": "seat_fail_popen", "slots": lease_fail["slots"]}
                    real_popen = subprocess.Popen
                    def _fail_child_popen(cmd, *a, **kw):
                        if isinstance(cmd, list) and cmd and cmd[0] == sys.executable:
                            raise OSError("spawn failed")
                        return real_popen(cmd, *a, **kw)
                    with mock.patch("gx_core.v3.mcp_server.subprocess.Popen", side_effect=_fail_child_popen):
                        with self.assertRaises(OSError):
                            _run_api_child_isolated(
                                spec_doc={"workspace": str(root / "big_bud"), "seat_id": "s_fail", "gpu_lease": gpu_lease_doc},
                                env=dict(os.environ), py_path="", cwd=root,
                            )
                    self.assertEqual(real_alloc.slots_for_job("seat_fail_popen"), [])
            finally:
                real_alloc.close()

    def test_05_batch_tar_security_design_to_fold_rmsd_msa_and_stat_guard(self) -> None:
        gx_lib_dir = str(Path(__file__).resolve().parents[2] / "gx_libs" / "lib")
        if gx_lib_dir not in sys.path:
            sys.path.insert(0, gx_lib_dir)
        import gx_batch
        import gx_item_cache
        self.assertTrue(callable(gx_item_cache.compute_item_key))

        with tempfile.TemporaryDirectory(prefix="gx_v313_tar_") as td:
            root = Path(td)
            f0 = root / "src_a.cif"
            f0.write_text("data_test\n# stub cif\n", encoding="utf-8")
            items = [{"item_id": "d_00", "structure_path": "items/000000/rank_0.cif", "metrics": {"iptm": 0.88}}]
            t1 = gx_batch.write_batch_tar(root / "b1.tar", items, files={"items/000000/rank_0.cif": f0}, producer="bio-fold@1")
            t2 = gx_batch.write_batch_tar(root / "b2.tar", items, files={"items/000000/rank_0.cif": f0}, producer="bio-fold@1")
            self.assertEqual(hashlib.sha256(t1.read_bytes()).hexdigest(), hashlib.sha256(t2.read_bytes()).hexdigest())

            ext_dir = root / "ext"
            parsed = gx_batch.parse_batch_manifest(t1, extract_dir=ext_dir)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(Path(parsed[0]["structure_path"]).read_text(encoding="utf-8"), "data_test\n# stub cif\n")

            # P0-08: Reusing extract_dir with a second archive missing first.cif MUST NOT consume stale files from t1!
            t_stale = gx_batch.write_batch_tar(root / "b_stale.tar", items, files={}, producer="bio-fold@1")
            with self.assertRaises(ValueError):
                gx_batch.parse_batch_manifest(t_stale, extract_dir=ext_dir)

            # Unsafe tars WITH valid batch.json MUST fail closed & write zero escaped files (closes P0-2 / P0-08)!
            valid_manifest = json.dumps({"schema": "gx.batch/1", "items": [{"item_id": "x"}]}).encode("utf-8")
            for bad_name in ("../escape.txt", "/etc/passwd"):
                bad_tar = root / f"evil_{abs(hash(bad_name))}.tar"
                with tarfile.open(bad_tar, "w") as tf:
                    mi = tarfile.TarInfo("batch.json")
                    mi.size = len(valid_manifest)
                    tf.addfile(mi, io.BytesIO(valid_manifest))
                    ti = tarfile.TarInfo(bad_name)
                    ti.size = 3
                    tf.addfile(ti, io.BytesIO(b"bad"))
                ext_bad = root / f"ext_bad_{abs(hash(bad_name))}"
                with self.assertRaises(ValueError):
                    gx_batch.parse_batch_manifest(bad_tar, extract_dir=ext_bad)
                self.assertFalse((ext_bad / "escape.txt").exists())

            # Self-contained bundle MUST reject absolute or missing structure_path (closes P0-08)!
            abs_manifest = json.dumps({"schema": "gx.batch/1", "items": [{"item_id": "x", "structure_path": "/etc/hosts"}]}).encode("utf-8")
            abs_tar = root / "abs_ref.tar"
            with tarfile.open(abs_tar, "w") as tf:
                mi = tarfile.TarInfo("batch.json")
                mi.size = len(abs_manifest)
                tf.addfile(mi, io.BytesIO(abs_manifest))
            with self.assertRaises(ValueError):
                gx_batch.parse_batch_manifest(abs_tar, extract_dir=root / "ext_abs")

        # bio_fold: ':' FASTA split/error, non-double-mutation handoff, AND strict per-chain RMSD correspondence!
        bio_dir = str(Path(__file__).resolve().parents[2] / "gx_libs" / "methods" / "bio")
        if bio_dir not in sys.path:
            sys.path.insert(0, bio_dir)
        import bio_fold
        ch_split = bio_fold._parse_fasta_text(">design_1\nACDEFG:HIKLMN\n")
        self.assertEqual([(c["id"], c["seq"]) for c in ch_split], [("A", "ACDEFG"), ("B", "HIKLMN")])
        with self.assertRaises(ValueError):
            bio_fold._parse_fasta_text(">design_1\nACDEFG:HIKLMN\n>design_2\nPQRSTV\n")

        # P0-09: Contradictory chain IDs (Ref A3,B4 vs Pred B3,A4) AND shifted missing-CA seqids (1,3,4,5 vs 1,2,3,5) MUST return None!
        c3 = [("1", [0.0, 0.0, 0.0]), ("2", [1.0, 0.0, 0.0]), ("3", [0.0, 1.0, 0.0])]
        c4 = [("1", [0.0, 0.0, 0.0]), ("2", [1.0, 0.0, 0.0]), ("3", [0.0, 1.0, 0.0]), ("4", [0.0, 0.0, 1.0])]
        with mock.patch.object(bio_fold, "_extract_ca_by_chain", side_effect=[[("B", c3), ("A", c4)], [("A", c3), ("B", c4)]]):
            self.assertIsNone(bio_fold._compute_ca_rmsd(Path("p.cif"), Path("r.pdb")))
        with mock.patch.object(
            bio_fold, "_extract_ca_by_chain",
            side_effect=[
                [("A", [("1", [0.0, 0.0, 0.0]), ("2", [1.0, 0.0, 0.0]), ("3", [0.0, 1.0, 0.0]), ("5", [0.0, 0.0, 1.0])])],
                [("A", [("1", [0.0, 0.0, 0.0]), ("3", [1.0, 0.0, 0.0]), ("4", [0.0, 1.0, 0.0]), ("5", [0.0, 0.0, 1.0])])],
            ],
        ):
            self.assertIsNone(bio_fold._compute_ca_rmsd(Path("p.cif"), Path("r.pdb")))
        # Identical chains & residues return 0.0!
        with mock.patch.object(bio_fold, "_extract_ca_by_chain", side_effect=[[("A", c3), ("B", c4)], [("A", c3), ("B", c4)]]):
            self.assertEqual(bio_fold._compute_ca_rmsd(Path("p.cif"), Path("r.pdb")), 0.0)

        # P0-01: Verify designs_batch.json with ALREADY-mutated chains + mutations provenance does NOT re-apply mutations!
        with tempfile.TemporaryDirectory(prefix="gx_v313_handoff_") as td:
            root = Path(td)
            b_json = root / "designs_batch.json"
            b_json.write_text(json.dumps({
                "schema": "gx.batch/1",
                "items": [{
                    "item_id": "design_01",
                    "chains": [{"id": "E", "seq": "ACDEF", "type": "protein"}, {"id": "I", "seq": "ARTV", "type": "protein"}],
                    "mutations": "I:G2R",
                }],
            }), encoding="utf-8")
            captured: list[dict[str, object]] = []
            def _fake_boltz(**kw: object) -> tuple[list[dict[str, object]], dict[str, object]]:
                captured.extend(kw["prepared_items"])
                return (
                    [{"item_id": "design_01", "index": 0, "status": "SUCCEEDED", "seed": 1, "metrics": {"iptm": 0.9}}],
                    {"backend": "boltz2", "warm_state": "warm_verified", "conf_ckpt_loads": 1, "aff_ckpt_loads": 0, "ckpt_load_s": 0.1, "inference_s": 0.2},
                )
            with mock.patch.object(bio_fold, "_run_boltz2_inprocess_items", side_effect=_fake_boltz):
                with mock.patch.object(sys, "argv", ["bio_fold.py", "--batch", str(b_json), "--out", str(root / "out")]):
                    bio_fold.main()
            self.assertEqual(len(captured), 1)
            self.assertIsNone(captured[0]["pre_error"])
            self.assertEqual(captured[0]["chains"][1]["seq"], "ARTV")
            self.assertEqual(captured[0]["applied_mutations"], ["I:G2R"])

        # P0-5 / P1-28: Duplicate-sequence bio-msa cache origins MUST validate as 'ok' (not 'corrupt')!
        msa_summary = {
            "item_cache_hits": 1,
            "item_cache_origins": [{"source_db": "/tmp/db", "source_run": "r1", "source_job": "j1", "item_keys": ["k1"], "n_items": 1}],
        }
        st_ic, _ = validate_item_cache_origins(msa_summary)
        self.assertEqual(st_ic, "ok")

        # P0-3 + P1-4: stat_joint_model auto-excludes order column WITH AND WITHOUT --candidates, and keeps constant single-order!
        sjm = Path(__file__).resolve().parents[2] / "gx_libs" / "methods" / "general" / "stat_joint_model.py"
        with tempfile.TemporaryDirectory(prefix="gx_v313_stat_") as td:
            root = Path(td)
            meas = root / "measured.csv"
            meas.write_text(
                "id,mutations,order,x1,y\n"
                "v1,A1G,1,0.1,1.0\n"
                "v2,A2G,1,0.2,1.2\n"
                "v3,A3G,1,0.3,1.5\n"
                "v4,A1G+A2G,2,0.4,2.1\n"
                "v5,A1G+A3G,2,0.5,2.4\n"
                "v6,A2G+A3G,2,0.6,2.8\n"
                "v7,A1G+A2G+A3G,3,0.7,3.5\n",
                encoding="utf-8",
            )
            # Without --candidates (n_ca == 0) MUST NOT crash (closes P0-3)!
            proc0 = subprocess.run(
                [sys.executable, "-B", str(sjm), "--measured", str(meas), "--components-col", "mutations", "--target", "y", "--out", str(root / "out0")],
                capture_output=True, text=True,
            )
            self.assertEqual(proc0.returncode, 0, f"stderr={proc0.stderr}")
            sdoc0 = json.loads((root / "out0" / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("order", sdoc0.get("auto_excluded_order_cols") or [])
            self.assertNotIn("order", sdoc0.get("features_used") or [])
            self.assertIn("x1", sdoc0.get("features_used") or [])

            # Single-order rows (all order == 1): constant feature MUST NOT be falsely tagged in auto_excluded_order_cols!
            meas1 = root / "measured_ord1.csv"
            meas1.write_text(
                "id,mutations,flag_one,x1,y\n"
                "v1,A1G,1,0.1,1.0\n"
                "v2,A2G,1,0.2,1.2\n"
                "v3,A3G,1,0.3,1.5\n"
                "v4,A4G,1,0.4,1.9\n",
                encoding="utf-8",
            )
            proc1 = subprocess.run(
                [sys.executable, "-B", str(sjm), "--measured", str(meas1), "--components-col", "mutations", "--target", "y", "--out", str(root / "out1")],
                capture_output=True, text=True,
            )
            self.assertEqual(proc1.returncode, 0, f"stderr={proc1.stderr}")
            sdoc1 = json.loads((root / "out1" / "summary.json").read_text(encoding="utf-8"))
            self.assertNotIn("flag_one", sdoc1.get("auto_excluded_order_cols") or [])


if __name__ == "__main__":
    unittest.main()
