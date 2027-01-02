"""Mock-free contract invariant tests for GX v4-Lean (zero p0, P0 correctness, context diet, pack ROI)."""
from __future__ import annotations

import http.server
import io
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock

HROOT = Path(__file__).resolve().parents[2]
if str(HROOT) not in sys.path:
    sys.path.insert(0, str(HROOT))
LIB_DIR = HROOT / "gx_libs" / "lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from gx_core.errors import SchemaInvalid
from gx_core.jobs.cpu_cap import effective_cpu_cap
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.ops_policy import _effective_cpu_cap as ops_effective_cpu_cap
from gx_core.v2.store import open_store
from gx_core.v3.agent_loop import OpenAICompatibleLLM, SYSTEM_PROMPT_LEAD
from gx_core.v3.catalog import UnifiedCatalog, build_ambient_station_snapshot, load_python_script_spec, v3_limits_provider
from gx_core.v3.cli import DEFAULT_UNLIMITED_BUDGET, _pump_codex_stream
from gx_core.v3.session import ResearchSession, resident_tool_schemas
import gx_batch
import gx_item_cache
import rank_divergence
from gx_libs.services.station_discovery import resolve_reuse_policy
from gx_libs.services import study_memory


def _mk_session(root: Path, *, load_installed: bool = False) -> tuple[ResearchSession, Any]:
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    bud = BudgetLedger(store)
    with store.tx():
        bud.init_budget("default", DEFAULT_UNLIMITED_BUDGET)
    eng = ComputeEngine(store, arts, bud, root / "jobs", limits_provider=v3_limits_provider)
    run = store.create_run(project_ref="v4_lean_test", pins={"v4": True})
    sess = ResearchSession(
        store, arts, bud, eng,
        run_id=run["run_id"], work_dir=root / "work", budget_ref="default",
        load_installed_catalog=load_installed,
    )
    return sess, store


class TestGXv4LeanInvariants(unittest.TestCase):
    def test_01_p0_free_cpu_cap_context_diet_and_zero_bio_in_core(self) -> None:
        # 1. Zero p0 directory on disk and zero gx_core.p0 in sys.modules
        self.assertFalse((HROOT / "gx_core" / "p0").exists(), "gx_core/p0 must be physically deleted")
        self.assertFalse(any(m == "gx_core.p0" or m.startswith("gx_core.p0.") for m in sys.modules))

        # 2. Unified cgroup-aware effective_cpu_cap across jobs/v2/v3
        cap, src = effective_cpu_cap({})
        self.assertGreaterEqual(cap, 1)
        self.assertEqual((cap, src), ops_effective_cpu_cap({}))

        # Verify cgroup v2 quota parsing with a real temp file (no mocks of effective_cpu_cap itself)
        with tempfile.TemporaryDirectory(prefix="gx_cg_") as td:
            cg_dir = Path(td)
            (cg_dir / "cpu.max").write_text("400000 100000\n", encoding="utf-8")
            with mock.patch("gx_core.jobs.cpu_cap.CGROUP", cg_dir), mock.patch("os.cpu_count", return_value=64), mock.patch("gx_core.config.deterministic_test_resources", return_value=False):
                cg_cap, _ = effective_cpu_cap({"max_quota_fraction": 1.0})
                self.assertLessEqual(cg_cap, 4)
                self.assertGreaterEqual(cg_cap, 1)

        # 3. Tool count + fixed context-tax diet check
        lead_tools = resident_tool_schemas(blind=False)
        blind_tools = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead_tools), 7)
        self.assertEqual(len(blind_tools), 3)
        lead_bytes = len(json.dumps(lead_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        prompt_bytes = len(SYSTEM_PROMPT_LEAD.encode("utf-8"))
        self.assertLessEqual(lead_bytes, 3220, f"RESIDENT_TOOLS bloated: {lead_bytes} B")
        self.assertLessEqual(prompt_bytes, 420, f"SYSTEM_PROMPT_LEAD bloated: {prompt_bytes} B")
        self.assertNotIn("base='.', blind=True", SYSTEM_PROMPT_LEAD)
        self.assertIn("Use native shell and editing freely", SYSTEM_PROMPT_LEAD)

        # 4. ZERO bio-specific hardcoding anywhere under gx_core/
        bio_needles = ("bio-fold", "bio-msa", "pyrosetta", "boltz2", "colabfold", "protenix", "skempi", "elisa")
        for pyf in sorted((HROOT / "gx_core").rglob("*.py")):
            low = pyf.read_text(encoding="utf-8", errors="ignore").lower()
            for needle in bio_needles:
                self.assertNotIn(needle, low, f"Bio domain token {needle!r} leaked into core file {pyf}")

    def test_02_strict_unknown_params_rejection_and_local_script_freedom(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v4_params_") as td:
            root = Path(td)
            sess, store = _mk_session(root, load_installed=True)
            try:
                # 1. Exact Campaign 2B replay: bio-design@1 MUST reject unknown params BEFORE job/budget creation!
                pdb_p = sess.work_dir / "tiny.pdb"
                pdb_p.write_text("ATOM      1  CA  ALA I   1       0.000   0.000   0.000  1.00 20.00           C\nEND\n", encoding="utf-8")
                with self.assertRaises(SchemaInvalid) as cm:
                    sess.gx_run(
                        "bio-design@1",
                        inputs=[{"role": "structure", "path": str(pdb_p)}],
                        params={"design_chains": "I", "num_seqs": 4},
                    )
                msg = str(cm.exception)
                self.assertIn("design_chains", msg)
                self.assertIn("num_seqs", msg)
                self.assertIn("chains_to_design", msg)
                self.assertIn("n_designs", msg)
                # Zero jobs admitted and zero budget spent!
                n_jobs = store.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (sess.run_id,)).fetchone()[0]
                self.assertEqual(n_jobs, 0)

                # 2. Declared local GX_METHOD_SPEC script: unknown param rejected, valid param runs & receives value
                decl_py = sess.work_dir / "decl_method.py"
                decl_py.write_text(
                    'GX_METHOD_SPEC = {\n'
                    '    "id": "decl-demo@1",\n'
                    '    "outputs": ["out.json"],\n'
                    '    "parameter_defaults": {"alpha": 1.5},\n'
                    '}\n'
                    'import argparse, json, os\n'
                    'from pathlib import Path\n'
                    'ap = argparse.ArgumentParser()\n'
                    'ap.add_argument("--alpha", type=float, default=1.5)\n'
                    'ap.add_argument("--out", required=True)\n'
                    'args = ap.parse_args()\n'
                    '(Path(args.out) / "out.json").write_text(json.dumps({"alpha": args.alpha}))\n',
                    encoding="utf-8",
                )
                with self.assertRaises(SchemaInvalid) as cm2:
                    sess.gx_run(str(decl_py), params={"bogus_flag": 99})
                self.assertIn("bogus_flag", str(cm2.exception))
                self.assertIn("alpha", str(cm2.exception))

                ok_res = sess.gx_run(str(decl_py), params={"alpha": 3.25})
                self.assertEqual(ok_res["status"], "SUCCEEDED")
                out_doc = sess.artifacts.read_json(ok_res["outputs"]["out.json"], run_id=sess.run_id)
                self.assertAlmostEqual(out_doc["alpha"], 3.25)

                # 2b. Unconsumed parameter in parameter_defaults (when explicit args omits {param.alpha}) MUST fail closed!
                uncons_py = sess.work_dir / "uncons_method.py"
                uncons_py.write_text(
                    'GX_METHOD_SPEC = {\n'
                    '    "id": "uncons-demo@1",\n'
                    '    "outputs": ["out.json"],\n'
                    '    "parameter_defaults": {"alpha": 1},\n'
                    '    "args": ["--out", "{out.dir}"],\n'
                    '}\n'
                    'import argparse, json\nfrom pathlib import Path\n'
                    'ap = argparse.ArgumentParser(); ap.add_argument("--out", required=True)\n'
                    '(Path(ap.parse_args().out) / "out.json").write_text("{}")\n',
                    encoding="utf-8",
                )
                with self.assertRaises(SchemaInvalid) as cm_u:
                    sess.gx_run(str(uncons_py), params={"alpha": 99})
                self.assertIn("alpha", str(cm_u.exception))

                # 3. Plain local .py script WITHOUT GX_METHOD_SPEC keeps 100% free params
                plain_py = sess.work_dir / "plain_free.py"
                plain_py.write_text(
                    'import argparse, json, os\n'
                    'from pathlib import Path\n'
                    'ap = argparse.ArgumentParser()\n'
                    'ap.add_argument("--custom-x", type=int, required=True)\n'
                    'ap.add_argument("--out", required=True)\n'
                    'args = ap.parse_args()\n'
                    '(Path(args.out) / "free.json").write_text(json.dumps({"x": args.custom_x}))\n',
                    encoding="utf-8",
                )
                free_res = sess.gx_run(str(plain_py), params={"custom_x": 7})
                self.assertEqual(free_res["status"], "SUCCEEDED")
                self.assertEqual(sess.artifacts.read_json(free_res["outputs"]["free.json"], run_id=sess.run_id)["x"], 7)
            finally:
                sess.close()
                store.close()

    def test_03_cancelled_job_status_vs_missing_expected_outputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v4_cancel_") as td:
            root = Path(td)
            sess, store = _mk_session(root, load_installed=False)
            try:
                # 1. Clean cancellation of a job with expected_outputs settles as CANCELLED (not missing_expected_outputs!)
                sleeper = sess.work_dir / "slow_expected.py"
                sleeper.write_text(
                    'GX_METHOD_SPEC = {\n'
                    '    "id": "slow-expected@1",\n'
                    '    "outputs": ["result.json"],\n'
                    '    "resources": {"cpu_threads": 1, "wall_seconds": 60, "memory_mib": None},\n'
                    '}\n'
                    'import os, time\nfrom pathlib import Path\n'
                    '(Path(os.environ["GX_OUT_DIR"]) / "_started").write_text("1")\n'
                    'time.sleep(30)\n'
                    '(Path(os.environ["GX_OUT_DIR"]) / "result.json").write_text("{}")\n',
                    encoding="utf-8",
                )
                j = sess.gx_run(str(sleeper), wait=False)
                jid = j["job_id"]
                # Wait briefly for process to enter sleep
                time.sleep(0.5)
                cres = sess.gx_run("cancel", params={"job_id": jid})
                self.assertEqual(cres["status"], "CANCELLED", cres)
                row = store.conn.execute("SELECT status, completion_ref FROM jobs WHERE job_id=?", (jid,)).fetchone()
                self.assertEqual(row["status"], "CANCELLED")
                comp = sess.artifacts.read_json(str(row["completion_ref"]), run_id=sess.run_id)
                self.assertEqual(comp["status"], "CANCELLED")
                self.assertEqual(comp["outputs"], {})
                self.assertNotIn("missing_expected_outputs", str(comp.get("error") or ""))

                # 2. Normal exit missing expected_outputs STILL fails closed as FAILED: missing_expected_outputs
                missing_py = sess.work_dir / "miss_expected.py"
                missing_py.write_text(
                    'GX_METHOD_SPEC = {"id": "miss-expected@1", "outputs": ["result.json"]}\n'
                    'print("forgot to write result.json")\n',
                    encoding="utf-8",
                )
                mres = sess.gx_run(str(missing_py), wait=True)
                self.assertEqual(mres["status"], "FAILED")
                mcomp = sess.artifacts.read_json(str(mres["completion_ref"]), run_id=sess.run_id)
                self.assertIn("missing_expected_outputs", json.dumps(mcomp))
            finally:
                sess.close()
                store.close()

    def test_04_payload_only_item_seed_and_transitive_ext_deps(self) -> None:
        # 1. Payload-only derive_item_seed is label-invariant across item_ids and changes on payload edits
        pay_a = {"chains": [{"id": "I", "seq": "ACDEFGHIK"}], "samples": 1}
        pay_b = {"chains": [{"id": "I", "seq": "ACDEFGHIL"}], "samples": 1}
        s1 = gx_batch.derive_item_seed(42, "GX_02_R2_002", pay_a)
        s2 = gx_batch.derive_item_seed(42, "A0_04_r2_05", pay_a)
        s3 = gx_batch.derive_item_seed(42, "GX_02_R2_002", pay_b)
        self.assertEqual(s1, s2, "Payload-only item seed must be invariant to arm-specific item_id labels")
        self.assertNotEqual(s1, s3, "Changing payload must change derived item seed")
        # Opt-in include_item_id=True still differentiates when requested
        self.assertNotEqual(
            gx_batch.derive_item_seed(42, "GX_02_R2_002", pay_a, include_item_id=True),
            gx_batch.derive_item_seed(42, "A0_04_r2_05", pay_a, include_item_id=True),
        )

        # 2. Compatibility shims re-export canonical gx_libs/lib functions (not duplicate copies)
        bio_dir = str(HROOT / "gx_libs" / "methods" / "bio")
        if bio_dir not in sys.path:
            sys.path.insert(0, bio_dir)
        import _batch_utils  # type: ignore[import-not-found]
        import _item_cache  # type: ignore[import-not-found]
        self.assertIs(_batch_utils.derive_item_seed, gx_batch.derive_item_seed)
        self.assertIs(_item_cache.lookup_items, gx_item_cache.lookup_items)

        # 3. Transitive ext_deps hashing for external pack importing gx_batch & custom pack lib
        with tempfile.TemporaryDirectory(prefix="gx_v4_extdep_") as td:
            pack_root = Path(td) / "demo_pack"
            (pack_root / "lib").mkdir(parents=True)
            (pack_root / "methods").mkdir(parents=True)
            helper_py = pack_root / "lib" / "pack_helper.py"
            helper_py.write_text("FACTOR = 1\n", encoding="utf-8")
            method_py = pack_root / "methods" / "pack_tool.py"
            local_helper = pack_root / "methods" / "local_bridge.py"
            local_helper.write_text("import pack_helper\nVAL = pack_helper.FACTOR\n", encoding="utf-8")
            method_py.write_text(
                'GX_METHOD_SPEC = {"id": "pack-tool@1", "tier": "general", "description": "Demo"}\n'
                'from gx_batch import derive_item_seed\n'
                'import local_bridge\n'
                'print(derive_item_seed(1, "x", {"f": local_bridge.VAL}))\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GX_PACK_PATHS": str(pack_root)}):
                sp1 = load_python_script_spec(method_py)
                assert sp1 is not None
                self.assertIn(str((LIB_DIR / "gx_batch.py").resolve()), sp1.ext_deps)
                self.assertIn(str(helper_py.resolve()), sp1.ext_deps)
                helper_py.write_text("FACTOR = 2\n", encoding="utf-8")
                sp2 = load_python_script_spec(method_py)
                assert sp2 is not None
                self.assertNotEqual(sp1.code_closure, sp2.code_closure)
                self.assertNotEqual(sp1.package_sha, sp2.package_sha)

    def test_05_orthogonal_reuse_controls_and_scoped_discovery(self) -> None:
        # 1. Orthogonal reuse policy matrix
        with mock.patch.dict(os.environ, {"GX_ITEM_CACHE": "1", "GX_JOB_CACHE": "0", "GX_STATION_MEMORY": "0"}, clear=False):
            os.environ.pop("GX_HELDOUT_RUN", None)
            pol = resolve_reuse_policy(ops_reuse=False)
            self.assertFalse(pol["job_cache"])
            self.assertTrue(pol["item_cache"])
            self.assertFalse(pol["station_memory"])
        with mock.patch.dict(os.environ, {"GX_HELDOUT_RUN": "1", "GX_ITEM_CACHE": "1", "GX_JOB_CACHE": "1", "GX_STATION_MEMORY": "1"}):
            pol_ho = resolve_reuse_policy(ops_reuse=True)
            self.assertFalse(pol_ho["job_cache"])
            self.assertFalse(pol_ho["item_cache"])
            self.assertFalse(pol_ho["station_memory"])
            self.assertEqual(pol_ho["reason"], "heldout_run")

        # 1b. GX_STATION_MEMORY=0 blocks study_memory even if GX_AUTO_REUSE=1!
        with tempfile.TemporaryDirectory(prefix="gx_v4_smem_") as td_sm:
            st_h = Path(td_sm) / "st_home"
            (st_h / "station_memory" / "studies").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_h), "GX_AUTO_REUSE": "1", "GX_STATION_MEMORY": "0"}):
                os.environ.pop("GX_HELDOUT_RUN", None)
                self.assertIsNone(study_memory._studies_dir())

        # 2. Domain-scoped search_aliases prevent bio leak on HER electrocatalysis while preserving bio & general search
        with tempfile.TemporaryDirectory(prefix="gx_v4_scope_") as td:
            pack_root = Path(td) / "echem_pack"
            (pack_root / "domains").mkdir(parents=True)
            (pack_root / "methods").mkdir(parents=True)
            (pack_root / "domains" / "echem.json").write_text(
                json.dumps({
                    "domain": "echem",
                    "search_aliases": {"her": "hydrogen evolution tafel overpotential catalyst"},
                }),
                encoding="utf-8",
            )
            (pack_root / "methods" / "echem_tafel.py").write_text(
                'GX_METHOD_SPEC = {\n'
                '    "id": "echem-tafel@1",\n'
                '    "tier": "general",\n'
                '    "description": "HER electrocatalyst Tafel slope and overpotential analyzer.",\n'
                '    "method_card": {\n'
                '        "family": "electrochemistry",\n'
                '        "applicable_domain": {"inputs": ["her", "tafel", "overpotential", "electrocatalyst"]},\n'
                '        "verified": {"tested_on": "HER benchmark 2026", "mae_mV": 8.2},\n'
                '    },\n'
                '}\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"GX_PACK_PATHS": str(pack_root), "GX_HELDOUT_RUN": "1"}):
                cat = UnifiedCatalog(load_installed=True)
                # Layer-2 packs stay discoverable even under GX_HELDOUT_RUN=1!
                her_hits = cat.search(
                    query="HER Hydrogen Evolution Reaction catalyst overpotential Tafel slope",
                    kind="method",
                    ambient=True,
                )
                her_ids = [h["id"] for h in her_hits]
                self.assertIn("echem-tafel@1", her_ids)
                self.assertFalse(any(mid.startswith("bio-") for mid in her_ids), f"Bio leak on HER query: {her_ids}")

                snap_her = build_ambient_station_snapshot(
                    cat, task="Predict HER Hydrogen Evolution Reaction overpotential and Tafel slope for transition-metal catalysts"
                )
                self.assertIn("echem-tafel@1", snap_her)
                self.assertNotIn("bio-msa@1", snap_her)
                self.assertLessEqual(len(snap_her.encode("utf-8")), 550, f"Non-bio snapshot too big: {len(snap_her.encode('utf-8'))} B")

                # Optional verified receipt surfaces in summary/compact summary without burdening others
                spec_e = cat.resolve_method("echem-tafel@1")
                assert spec_e is not None
                self.assertEqual(spec_e.to_summary().get("verified"), {"tested_on": "HER benchmark 2026", "mae_mV": 8.2})
                self.assertTrue(spec_e.to_compact_summary().get("verified"))
                spec_a = cat.resolve_method("astro-periodogram@1")
                assert spec_a is not None
                self.assertNotIn("verified", spec_a.to_summary())

                # Bio and general queries still work seamlessly
                bio_hits = [h["id"] for h in cat.search(query="蛋白质 MSA conservation", kind="method")]
                self.assertIn("bio-msa@1", bio_hits)

    def test_06_msa_tar_mutant_alignment_warnings_rank_divergence_and_llm_tokens(self) -> None:
        bio_dir = str(HROOT / "gx_libs" / "methods" / "bio")
        if bio_dir not in sys.path:
            sys.path.insert(0, bio_dir)
        import bio_fold  # type: ignore[import-not-found]

        # 1. msa_bundle.tar -> bio-fold@1 mutant query alignment + max_msa_seqs + length-mismatch fail-closed
        with tempfile.TemporaryDirectory(prefix="gx_v4_msa_") as td:
            td_p = Path(td)
            e_a3m = td_p / "E.a3m"
            i_a3m = td_p / "I.a3m"
            e_a3m.write_text(">E\nMKTLL\n>h1\nMKTIL\n", encoding="utf-8")
            i_a3m.write_text(">I\nACDEFG\n>s1\nACDELG\n>s2\nACDEYG\n>s3\nACDEWG\n>s4\nACDEIG\n", encoding="utf-8")
            tar_p = td_p / "msa_bundle.tar"
            gx_batch.write_files_tar(tar_p, {"E.a3m": e_a3m, "I.a3m": i_a3m})

            yaml_ok = td_p / "ok.yaml"
            meta = bio_fold._write_boltz_yaml(
                yaml_ok,
                chains=[{"id": "E", "seq": "MKTLL"}, {"id": "I", "seq": "ACDKFG"}],
                ligands=[],
                msa_path=tar_p,
                predict_affinity=False,
                max_msa_seqs=3,
                msa_work_dir=td_p / "w_ok",
            )
            self.assertEqual(meta["adapted_chains"], ["I"])
            self.assertEqual(sorted(meta["bound_msas"].keys()), ["E", "I"])
            aligned_i = (td_p / "w_ok" / "msa_aligned" / "I.a3m").read_text(encoding="utf-8").splitlines()
            self.assertEqual(aligned_i[0], ">I")
            self.assertEqual(aligned_i[1], "ACDKFG")
            self.assertEqual(sum(1 for ln in aligned_i if ln.startswith(">")), 3)

            with self.assertRaises(ValueError) as cm_len:
                bio_fold._write_boltz_yaml(
                    td_p / "bad.yaml",
                    chains=[{"id": "I", "seq": "ACDKF"}],  # 5 aa vs 6 aa in I.a3m!
                    ligands=[],
                    msa_path=tar_p,
                    predict_affinity=False,
                    msa_work_dir=td_p / "w_bad",
                )
            self.assertIn("length mismatch", str(cm_len.exception).lower())

            # Missing explicit msa_path & unmatched MSA both fail closed
            with self.assertRaises(FileNotFoundError):
                bio_fold._write_boltz_yaml(
                    td_p / "miss.yaml",
                    chains=[{"id": "E", "seq": "MKTLL"}],
                    ligands=[],
                    msa_path=td_p / "does_not_exist.a3m",
                    predict_affinity=False,
                    msa_work_dir=td_p / "w_miss",
                )
            with self.assertRaises(ValueError):
                bio_fold._write_boltz_yaml(
                    td_p / "unmatch.yaml",
                    chains=[{"id": "X", "seq": "GGGGGG"}, {"id": "Y", "seq": "AAAAAA"}],
                    ligands=[],
                    msa_path=tar_p,
                    predict_affinity=False,
                    msa_work_dir=td_p / "w_unmatch",
                )
            # Dirty ColabFold `#...` comment + `\x00` bytes + homodimer shared MSA + FASTA header mismatch
            dirty_a3m = td_p / "receptor.a3m"
            dirty_a3m.write_bytes(b"#200\t1\n>receptor\x00\nMKTLL\x00\n#extra\n>h1\nMKTIL\n")
            dirty_tar = td_p / "dirty.tar"
            gx_batch.write_files_tar(dirty_tar, {"receptor.a3m": dirty_a3m})
            hom_yaml = td_p / "hom.yaml"
            hom_meta = bio_fold._write_boltz_yaml(
                hom_yaml,
                chains=[{"id": "A", "seq": "MKTLL"}, {"id": "B", "seq": "MKTLL"}],
                ligands=[],
                msa_path=dirty_tar,
                predict_affinity=False,
                msa_work_dir=td_p / "w_hom",
            )
            self.assertEqual(sorted(hom_meta["bound_msas"].keys()), ["A", "B"])
            msa_lines = [ln.strip() for ln in hom_yaml.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("msa:")]
            self.assertEqual(len(msa_lines), 2)
            self.assertEqual(msa_lines[0], msa_lines[1], "Homodimer chains with identical sequence must share one MSA path")
            clean_a3m_p = Path(msa_lines[0].split("msa:", 1)[1].strip())
            clean_raw = clean_a3m_p.read_bytes()
            self.assertNotIn(b"\x00", clean_raw)
            self.assertNotIn(b"#", clean_raw)

        # 2. Generic session.py warnings[:3] passthrough (domain-agnostic)
        with tempfile.TemporaryDirectory(prefix="gx_v4_warn_") as td:
            sess, store = _mk_session(Path(td), load_installed=False)
            try:
                wpy = sess.work_dir / "warn_demo.py"
                wpy.write_text(
                    'GX_METHOD_SPEC = {"id": "warn-demo@1", "outputs": ["summary.json"]}\n'
                    'import json, os\nfrom pathlib import Path\n'
                    '(Path(os.environ["GX_OUT_DIR"]) / "summary.json").write_text(json.dumps({\n'
                    '    "gx_metrics": {"score": 1.23},\n'
                    '    "warnings": ["w1", "w2", "w3", "w4"],\n'
                    '}))\n',
                    encoding="utf-8",
                )
                wres = sess.gx_run(str(wpy))
                self.assertEqual(wres["status"], "SUCCEEDED")
                self.assertEqual(wres["metrics_preview"]["warnings"], ["w1", "w2", "w3"])
            finally:
                sess.close()
                store.close()

        # 3. rank_divergence catches Campaign 2A-style cross-axis inversions
        inv = rank_divergence.compare_rankings(
            [
                {"id": "R1_009", "boltz_iptm": 0.91, "rosetta_dg": -5.0},
                {"id": "R2_064", "boltz_iptm": 0.88, "rosetta_dg": -6.0},
                {"id": "C3", "boltz_iptm": 0.50, "rosetta_dg": -35.0},
                {"id": "C4", "boltz_iptm": 0.40, "rosetta_dg": -40.0},
                {"id": "C5", "boltz_iptm": 0.30, "rosetta_dg": -45.0},
            ],
            id_col="id",
            score_cols=["boltz_iptm", "rosetta_dg"],
            lower_is_better={"boltz_iptm": False, "rosetta_dg": True},
        )
        self.assertTrue(inv["rank_inversions"], inv)
        self.assertLess(inv["spearman"]["boltz_iptm__vs__rosetta_dg"], 0.0)
        self.assertTrue(any("R1_009" in w or "R2_064" in w for w in inv["warnings"]), inv)

        conc = rank_divergence.compare_rankings(
            [
                {"id": "A", "boltz_iptm": 0.9, "rosetta_dg": -40.0},
                {"id": "B", "boltz_iptm": 0.7, "rosetta_dg": -30.0},
                {"id": "C", "boltz_iptm": 0.5, "rosetta_dg": -20.0},
                {"id": "D", "boltz_iptm": 0.2, "rosetta_dg": -10.0},
            ],
            id_col="id",
            score_cols=["boltz_iptm", "rosetta_dg"],
            lower_is_better={"boltz_iptm": False, "rosetta_dg": True},
        )
        self.assertEqual(conc["rank_inversions"], [])
        self.assertAlmostEqual(conc["spearman"]["boltz_iptm__vs__rosetta_dg"], 1.0)

        # 4. OpenAICompatibleLLM reasoning_effort + HTTP 400 fallback + usage capture (loopback server, 0 external network)
        seen_bodies: list[dict[str, Any]] = []

        class _MockHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                seen_bodies.append(body)
                if "reasoning_effort" in body and len(seen_bodies) == 1:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"unsupported reasoning_effort"}')
                    return
                resp = {
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
                }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        with socketserver.TCPServer(("127.0.0.1", 0), _MockHandler) as httpd:
            port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            try:
                llm = OpenAICompatibleLLM(model="demo-model", api_key="k", base_url=f"http://127.0.0.1:{port}/v1", effort="high")
                out = llm([{"role": "user", "content": "hi"}], [], seat_id="lead")
                self.assertEqual(len(seen_bodies), 2)
                self.assertEqual(seen_bodies[0].get("reasoning_effort"), "high")
                self.assertNotIn("reasoning_effort", seen_bodies[1])
                self.assertEqual(out["usage"]["total_tokens"], 18)
            finally:
                httpd.shutdown()

        # 5. Production cli._pump_codex_stream keeps "tokens used\n<N>" atomic under concurrent stdout bursts
        buf = io.StringIO()
        io_lock = threading.Lock()
        tid_box: list[str | None] = [None]
        src_err = io.StringIO("session id: 01234567-89ab-cdef-0123-456789abcdef\ntokens used\n12,345\ndone\n")
        src_out = io.StringIO("".join(f"out_line_{i}\n" for i in range(40)))
        t1 = threading.Thread(target=_pump_codex_stream, args=(src_out, buf, io_lock, tid_box), kwargs={"is_err": False})
        t2 = threading.Thread(target=_pump_codex_stream, args=(src_err, buf, io_lock, tid_box), kwargs={"is_err": True})
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertIn("tokens used\n12,345\n", buf.getvalue())
        self.assertEqual(tid_box[0], "01234567-89ab-cdef-0123-456789abcdef")


if __name__ == "__main__":
    unittest.main()
