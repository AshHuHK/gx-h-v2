"""Comprehensive unit & integration tests for GX v3.11 Option A (Pillars 1, 2, 3, 4)."""
from __future__ import annotations

import ast
import csv
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.catalog import UnifiedCatalog, V3VerifierRegistry, build_ambient_station_snapshot, v3_limits_provider
from gx_core.v3.cli import DEFAULT_UNLIMITED_BUDGET, _capture_turn_deliverables
from gx_core.v3.session import ResearchSession, resident_tool_schemas
from gx_libs.services.hot_weights import (
    HotWeightsClient,
    HotWeightsServer,
    connect_station_hot_weights,
    ensure_method_hot_weights,
)
from gx_libs.services.study_memory import MAX_CARD_BYTES, query_study_memory, verify_study_card_live, write_study_card

HROOT = Path(__file__).resolve().parents[2]
BIO_DIR = HROOT / "gx_libs" / "methods" / "bio"


def _mk_session(root: Path, *, load_installed: bool = False, pins: dict | None = None):
    st = open_store(root / "project.db")
    arts = ArtifactStore(st, root / "objects")
    b = BudgetLedger(st)
    with st.tx():
        b.init_budget("default", DEFAULT_UNLIMITED_BUDGET)
    eng = ComputeEngine(
        st, arts, b, root / "jobs",
        verifier_registry=V3VerifierRegistry(),
        limits_provider=v3_limits_provider,
    )
    rid = st.create_run("proj_test", pins=pins or {})["run_id"]
    sess = ResearchSession(
        st, arts, b, eng,
        run_id=rid, work_dir=root / "work", budget_ref="default",
        load_installed_catalog=load_installed,
    )
    return sess, st


class TestV311NextGenCapabilities(unittest.TestCase):
    def test_01_static_core_gates_and_snapshot_discovery(self) -> None:
        v3_files = sorted((HROOT / "gx_core" / "v3").glob("*.py"))
        v3_bytes = sum(p.stat().st_size for p in v3_files)
        self.assertLessEqual(v3_bytes, 570_000, f"gx_core/v3 exceeded 570 KB: {v3_bytes}")

        lead_tools = resident_tool_schemas(blind=False)
        blind_tools = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead_tools), 7)
        self.assertEqual(len(blind_tools), 3)
        lead_b = len(json.dumps(lead_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(lead_b, 4200, f"RESIDENT_TOOLS exceeded 4200 B: {lead_b}")
        by_n = {t["name"]: t["description"] for t in lead_tools}
        self.assertIn("memory", by_n["gx_find"])
        self.assertIn("seat_ids", by_n["gx_run"])

        # Zero single-line compound statements across v3 and new v3.11 files
        check_files = [
            *v3_files,
            HROOT / "gx_libs" / "services" / "study_memory.py",
            HROOT / "gx_libs" / "methods" / "general" / "stat_joint_model.py",
            HROOT / "gx_libs" / "methods" / "bio" / "bio_physics_energy.py",
            HROOT / "gx_libs" / "methods" / "bio" / "bio_score_variants.py",
            HROOT / "gx_libs" / "services" / "hot_weights" / "server.py",
            HROOT / "gx_libs" / "services" / "hot_weights" / "client.py",
            HROOT / "gx_libs" / "services" / "hot_weights" / "bio_scorer_handler.py",
        ]
        for p in check_files:
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
            for node in ast.walk(tree):
                if isinstance(node, (ast.If, ast.For, ast.While, ast.With, ast.Try, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    body = getattr(node, "body", [])
                    if body:
                        self.assertNotEqual(
                            getattr(node, "lineno", None),
                            getattr(body[0], "lineno", None),
                            f"Single-line compound statement in {p.name}:{getattr(node, 'lineno', None)}",
                        )

        # Boot snapshot includes bio-msa@1 on PPI/binding tasks and stays <=1100 B & <=9 lines
        with tempfile.TemporaryDirectory(prefix="gx_v311_snap_") as td:
            sess, st = _mk_session(Path(td), load_installed=True)
            try:
                for task_q, must_have in (
                    ("Predict protein-protein binding interface ddG and multi-mutant epistasis on H800", ["bio-score-variants@1", "bio-physics-energy@1", "bio-msa@1"]),
                    ("", []),
                    ("Compute Lomb-Scargle periodogram on FITS lightcurve", ["astro-periodogram@1"]),
                ):
                    snap = build_ambient_station_snapshot(sess.catalog, task=task_q)
                    self.assertLessEqual(len(snap.encode("utf-8")), 1100)
                    self.assertLessEqual(len(snap.splitlines()), 9)
                    for mid in must_have:
                        self.assertIn(mid, snap)
                # stat-joint-model@1 discoverable via gx_find without crowding bio boot snapshot!
                found = sess.gx_find(query="joint statistical regression identifiability divergence")
                self.assertIn("stat-joint-model@1", [it["id"] for it in found["items"]])
            finally:
                sess.close()
                st.close()

    def test_02_hot_weights_fp_restart_vram_cotenancy_and_connect_helper(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v311_hw_") as td:
            root = Path(td)
            sock_p = root / "hot_weights" / "fp_svc.sock"

            class _FakeAlloc:
                def __init__(self, total_mib: int) -> None:
                    self.path = root / "gpu.db"
                    self._total = total_mib

                def _device_probe(self, _timeout: float) -> dict:
                    return {"ok": True, "devices": [{"uuid": "GPU-FAKE", "memory_total_mib": self._total}]}

            # 24 GiB GPU skips HotWeights spawn cleanly (prevents self-preemption!)
            res_24 = ensure_method_hot_weights(
                station_home=str(root),
                hw_cfg={"service_name": "fp_svc", "handler": "echo", "need_mib": 10240},
                method_id="bio-score-variants@1",
                worker_gpu_mib=10240,
                gpu_allocator=_FakeAlloc(24576),
            )
            self.assertIsNone(res_24)

            # Live server exposes handler_fp and cleans stale .meta.json on startup
            sock_p.parent.mkdir(parents=True, exist_ok=True)
            Path(f"{sock_p}.meta.json").write_text('{"ok": true, "pid": 99999999, "device": "cuda"}\n', encoding="utf-8")

            class _FpHandler:
                def __init__(self, fp: str) -> None:
                    self._fp = fp

                def fingerprint(self) -> str:
                    return self._fp

                def __call__(self, payload: dict) -> dict:
                    return {"echo": payload, "fp": self._fp}

            srv = HotWeightsServer(sock_p, service_name="fp_svc", handler=_FpHandler("fp_v1"), idle_seconds=30.0, use_gpu=False)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            cli = HotWeightsClient(sock_p, service_name="fp_svc", handler="echo", idle_seconds=30.0, use_gpu=False, auto_start=False)
            try:
                dl = time.monotonic() + 5.0
                while not cli.is_alive() and time.monotonic() < dl:
                    time.sleep(0.05)
                self.assertTrue(cli.is_alive())
                st_live = cli.status()
                self.assertEqual(st_live.get("handler_fp"), "fp_v1")
                c2 = connect_station_hot_weights("fp_svc", station_home=root, auto_start=False)
                self.assertIsNotNone(c2)
                # Mismatched expected_fingerprint cleanly shuts down stale daemon & rejects mismatched restarted daemon!
                cli_restart = HotWeightsClient(sock_p, service_name="fp_svc", handler="echo", idle_seconds=10.0, use_gpu=False)
                st_mismatch = cli_restart.ensure_started(startup_timeout=8.0, expected_fingerprint="fp_v2")
                self.assertFalse(st_mismatch.get("ok"))
                self.assertEqual(st_mismatch.get("error"), "restarted_daemon_fingerprint_mismatch")
                # Without mismatched fp requirement, clean restart succeeds
                st_new = cli_restart.ensure_started(startup_timeout=8.0)
                self.assertTrue(st_new.get("ok"))
                self.assertIsNone(st_new.get("handler_fp"))
                cli_restart.shutdown()
            finally:
                srv._stop = True
                th.join(timeout=3.0)

    def test_03_physics_per_rep_subset_reuse_crn_sd_and_partner_validation(self) -> None:
        if str(BIO_DIR) not in sys.path:
            sys.path.insert(0, str(BIO_DIR))
        import bio_physics_energy as bpe

        with tempfile.TemporaryDirectory(prefix="gx_v311_phys_") as td:
            root = Path(td)
            st_home = root / "station_home"
            pdb_p = root / "cx.pdb"
            pdb_p.write_text(
                "ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00 20.00           C\n"
                "ATOM      2  CA  GLY B   1       5.000   0.000   0.000  1.00 20.00           C\n"
                "END\n",
                encoding="utf-8",
            )
            # Strict partner chain validation catches overlapping & missing chains
            bad_args = bpe.argparse.Namespace(
                structure=pdb_p, variants=None, batch=None, protocol="pyrosetta_ddg",
                scorefxn="ref2015", premin_wt=False, pack_separated=False,
                partner_chains="A_A", variant_list="A:A1G", repack_radius=8.0,
                replicates=1, workers=1, seed=42, out=root / "bad_out",
            )
            with self.assertRaises(ValueError):
                bpe._run_pyrosetta_protocol(bad_args)

            # Verify CRN matched seed_key + per-replicate 3 -> 2 subset reuse + omitted SD for n=1 vs Bessel SD for n=3!
            calls: list[dict] = []

            def _fake_worker(task: dict) -> dict:
                calls.append(dict(task))
                r = int(task.get("rep_idx", 0))
                is_mut = bool(task.get("pts"))
                base_e = -50.0 + (r * 0.5)
                delta = 2.0 + (r * 0.3) if is_mut else 0.0
                return {
                    "variant_id": task["variant_id"],
                    "rep_idx": r,
                    "status": "SUCCEEDED",
                    "n_mutations": len(task.get("pts") or ()),
                    "total_score": -100.0 + delta,
                    "dg_frozen": base_e + delta,
                    "dg_separated": base_e + delta,
                    "e_fa_atr": -10.0 + delta,
                    "e_fa_rep": 1.0,
                    "e_fa_sol": 2.0,
                    "e_fa_elec": -1.0,
                    "e_hbond_sc": -0.5,
                    "e_hbond_bb_sc": -0.2,
                    "dg_intrapartner": 0.0,
                }

            orig_w = bpe._eval_pyrosetta_worker
            # Setup valid fake producer job DB so _item_cache.lookup_items validates P1 origin!
            s1, st1 = _mk_session(root / "p1")
            try:
                in_art = s1.artifacts.seal(s1.run_id, pdb_p.read_bytes(), media_type="text/plain", object_type="bio.structure/1", origin_ref="cx.pdb")
                out_art = s1.artifacts.seal(s1.run_id, b'{"ok":true}\n', media_type="application/json", object_type="bio.physics_summary/1", origin_ref="gxj_p1")
                adm_art = s1.artifacts.seal(s1.run_id, json.dumps({"inputs": [{"role": "structure", "artifact_ref": in_art.ref, "sha256": in_art.sha256}]}).encode(), media_type="application/json", object_type="gx.admission/1", origin_ref="gxj_p1")
                comp_art = s1.artifacts.seal(s1.run_id, json.dumps({"status": "SUCCEEDED", "outputs": {"summary.json": {"artifact_ref": out_art.ref, "sha256": out_art.sha256}}}).encode(), media_type="application/json", object_type="gx.completion/1", origin_ref="gxj_p1")
                with st1.tx():
                    st1.conn.execute(
                        "INSERT INTO idempotency(run_id, op_id, request_sha, response_json) VALUES (?,?,?,?)",
                        (s1.run_id, "op1", "req1", "{}"),
                    )
                    st1.conn.execute(
                        "INSERT INTO jobs(job_id, run_id, op_id, attempt_id, status, science_key, ops_sha, resources_json, exec_json, admission_ref, completion_ref) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        ("gxj_p1", s1.run_id, "op1", 1, "SUCCEEDED", "sk1", "ops1", '{"capability_version":"bio-physics-energy@1"}', "{}", adm_art.ref, comp_art.ref),
                    )
                bpe._eval_pyrosetta_worker = _fake_worker
                env_bak = {k: os.environ.get(k) for k in ("GX_STATION_HOME", "GX_AUTO_REUSE", "GX_ITEM_CACHE", "GX_SOURCE_DB", "GX_SOURCE_RUN", "GX_SOURCE_JOB")}
                try:
                    os.environ["GX_STATION_HOME"] = str(st_home)
                    os.environ["GX_AUTO_REUSE"] = "1"
                    os.environ["GX_ITEM_CACHE"] = "1"
                    os.environ["GX_SOURCE_DB"] = str(st1.path.resolve())
                    os.environ["GX_SOURCE_RUN"] = s1.run_id
                    os.environ["GX_SOURCE_JOB"] = "gxj_p1"
                    out1 = root / "out1"
                    out1.mkdir()
                    a1 = bpe.argparse.Namespace(
                        structure=pdb_p, variants=None, batch=None, protocol="pyrosetta_ddg",
                        scorefxn="ref2015", premin_wt=False, pack_separated=False,
                        partner_chains="A_B", variant_list="A:A1G", repack_radius=8.0,
                        replicates=3, workers=1, seed=42, out=out1,
                    )
                    res1 = bpe._run_pyrosetta_protocol(a1)
                    self.assertEqual(res1["status"], "SUCCEEDED")
                    # Verify CRN exact same seed_key on mutant & matched WT!
                    mut_calls = [c for c in calls if c.get("pts")]
                    wt_m_calls = [c for c in calls if c.get("_is_matched_wt")]
                    self.assertEqual(len(mut_calls), 3)
                    self.assertEqual(len(wt_m_calls), 3)
                    self.assertEqual({c["seed_key"] for c in mut_calls}, {"A:1"})
                    self.assertEqual({c["seed_key"] for c in wt_m_calls}, {"A:1"})
                    # Verify Bessel SD on n=3 (deltas = 2.0, 2.3, 2.6 -> sd = 0.3)
                    with (out1 / "energies.csv").open(encoding="utf-8") as fh1:
                        rows1 = list(csv.DictReader(fh1))
                    m_row1 = next(r for r in rows1 if r["variant_id"] == "A:A1G")
                    self.assertAlmostEqual(float(m_row1["ddg_bind_frozen_reu"]), 2.3, places=4)
                    self.assertAlmostEqual(float(m_row1["ddg_bind_frozen_sd"]), 0.3, places=4)

                    # P2 requests strict subset replicates=2 -> 100% cache hit (0 worker calls!)
                    calls.clear()
                    os.environ["GX_SOURCE_JOB"] = "gxj_p2"
                    out2 = root / "out2"
                    out2.mkdir()
                    a2 = bpe.argparse.Namespace(
                        structure=pdb_p, variants=None, batch=None, protocol="pyrosetta_ddg",
                        scorefxn="ref2015", premin_wt=False, pack_separated=False,
                        partner_chains="A_B", variant_list="A:A1G", repack_radius=8.0,
                        replicates=2, workers=1, seed=42, out=out2,
                    )
                    res2 = bpe._run_pyrosetta_protocol(a2)
                    self.assertEqual(len(calls), 0, "Subset replicates=2 must reuse 100% of P1 replicates=3!")
                    self.assertEqual(res2["item_cache_hits"], 6)  # 2 base WT + 2 mut + 2 matched WT

                    # Single replicate omits SD (does not falsely report 0.0)
                    out3 = root / "out3"
                    out3.mkdir()
                    a3 = bpe.argparse.Namespace(
                        structure=pdb_p, variants=None, batch=None, protocol="pyrosetta_ddg",
                        scorefxn="ref2015", premin_wt=False, pack_separated=False,
                        partner_chains="A_B", variant_list="A:A1G", repack_radius=8.0,
                        replicates=1, workers=1, seed=42, out=out3,
                    )
                    bpe._run_pyrosetta_protocol(a3)
                    with (out3 / "energies.csv").open(encoding="utf-8") as fh3:
                        rows3 = list(csv.DictReader(fh3))
                    self.assertNotIn("ddg_bind_frozen_sd", rows3[0])
                finally:
                    bpe._eval_pyrosetta_worker = orig_w
                    for k, v in env_bak.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v
            finally:
                s1.close()
                st1.close()

    def test_04_stat_joint_model_identifiability_anova2_gp_and_divergence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v311_stat_") as td:
            root = Path(td)
            sess, st = _mk_session(root, load_installed=True)
            try:
                # Synthetic sparse combinatorial dataset: singles + doubles + 1 missing single back-inferred from double!
                # True effects: M1=+2.0, M2=-1.5, M3=+3.5 (missing as single!), M4=-1.0; pair (M1,M2) epistasis = -1.2
                meas_p = sess.work_dir / "measured.csv"
                meas_p.write_text(
                    "id,comps,feat_a,feat_b,y\n"
                    "M1,M1,2.0,0.1,2.0\n"
                    "M2,M2,-1.5,0.2,-1.5\n"
                    "M4,M4,-1.0,-0.2,-1.0\n"
                    "M5,M5,0.5,0.5,0.5\n"
                    "M1+M2,M1+M2,0.5,0.3,-0.7\n"
                    "M1+M4,M1+M4,1.0,-0.1,1.0\n"
                    "M2+M4,M2+M4,-2.5,0.0,-2.5\n"
                    "M1+M3,M1+M3,5.5,0.2,5.5\n"
                    "M2+M3,M2+M3,2.0,0.3,2.0\n",
                    encoding="utf-8",
                )
                cand_p = sess.work_dir / "candidates.csv"
                cand_p.write_text(
                    "id,comps,feat_a,feat_b\n"
                    "M3,M3,3.5,0.1\n"
                    "M1+M2+M4,M1+M2+M4,-0.5,0.1\n"
                    "M6_unseen,M6,-2.0,0.0\n",
                    encoding="utf-8",
                )
                ext_p = sess.work_dir / "ext.csv"
                ext_p.write_text(
                    "id,custom_lin\n"
                    "M1,1.9\nM2,-1.4\nM4,-1.1\nM5,0.6\nM1+M2,0.5\nM1+M4,0.9\nM2+M4,-2.4\nM1+M3,5.2\nM2+M3,1.8\n"
                    "M3,3.1\nM1+M2+M4,-0.4\nM6_unseen,-2.2\n",
                    encoding="utf-8",
                )
                res = sess.gx_run(
                    "stat-joint-model@1",
                    inputs=[
                        {"role": "measured", "path": str(meas_p)},
                        {"role": "candidates", "path": str(cand_p)},
                        {"role": "external_preds", "path": str(ext_p)},
                    ],
                    params={
                        "id_col": "id", "target": "y", "components_col": "comps",
                        "sign_priors": json.dumps({"feat_a": 1}),
                        "external_provenance": "descriptive_unknown",
                        "direction": "min",
                    },
                )
                self.assertEqual(res["status"], "SUCCEEDED")
                rdir = sess.work_dir / res["results_dir"]
                sdoc = json.loads((rdir / "summary.json").read_text(encoding="utf-8"))
                # Identifiability: M3 & M1+M2+M4 identifiable (rank=5), M6_unseen NOT identifiable!
                self.assertEqual(sdoc["identifiability"]["design_rank"], 5)
                self.assertEqual(sdoc["identifiability"]["n_identifiable_candidates"], 2)
                # Observed cycle residuals catch M1+M2 = -1.2 non-additivity!
                cyc_by_id = {c["id"]: c["cycle_residual"] for c in sdoc["identifiability"]["observed_cycles"]}
                self.assertIn("M1+M2", cyc_by_id)
                self.assertAlmostEqual(cyc_by_id["M1+M2"], -1.2, places=4)
                # External provenance caveat preserved honestly
                self.assertEqual(sdoc["external_preds_eval"]["custom_lin"]["leakage_caveat"], "descriptive_only_training_provenance_unknown")
                # Sign prior matches positive feat_a
                self.assertTrue(sdoc["sign_prior_check"]["feat_a"]["matches_prior"])
                # Joint GP beats mean baseline on LOO AND back-infers missing M3 near +3.5!
                self.assertLess(sdoc["cv"]["loo"]["joint_anova2_gp"]["rmse"], sdoc["cv"]["loo"]["mean_baseline"]["rmse"])
                with (rdir / "predictions.csv").open(encoding="utf-8") as fhp:
                    preds = {r["id"]: r for r in csv.DictReader(fhp)}
                self.assertGreater(float(preds["M3"]["pred_gp"]), 2.5)
                self.assertEqual(preds["M3"]["is_identifiable"], "True")
                self.assertEqual(preds["M6_unseen"]["is_identifiable"], "False")
                with (rdir / "divergence.csv").open(encoding="utf-8") as fhd:
                    divs = {r["id"]: r for r in csv.DictReader(fhd)}
                for vid, row in divs.items():
                    decomp = float(row["mu_base"]) + float(row["mu_add"]) + float(row["mu_int"]) + float(row["mu_feat"])
                    self.assertAlmostEqual(decomp, float(row["pred_gp"]), places=3)
            finally:
                sess.close()
                st.close()

    def test_05_study_memory_r15_descendant_retraction_and_trust_boundary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v311_mem_") as td:
            root = Path(td)
            st_home = root / "station_home"
            env_bak = {k: os.environ.get(k) for k in ("GX_STATION_HOME", "GX_AUTO_REUSE", "GX_STUDY_MEMORY", "GX_HELDOUT_RUN")}
            try:
                os.environ["GX_STATION_HOME"] = str(st_home)
                os.environ["GX_AUTO_REUSE"] = "1"
                os.environ.pop("GX_STUDY_MEMORY", None)
                os.environ.pop("GX_HELDOUT_RUN", None)

                # Project 1: acquire input, capture turn deliverables -> unverified_prior_note, then gx_publish -> published_milestone
                p1_root = root / "proj1"
                s1, st1 = _mk_session(p1_root)
                rid1 = s1.run_id
                raw_data = b"ATOM      1  CA  ALA A   1       0.000   0.000   0.000\nEND\n"
                art_in = s1.artifacts.seal(rid1, raw_data, media_type="text/plain", object_type="bio.structure/1", origin_ref="complex.pdb")
                s1.record_source("data:complex.pdb", art_in.ref)
                (s1.work_dir / "out").mkdir(parents=True, exist_ok=True)
                (s1.work_dir / "out" / "p1_summary.json").write_text(
                    json.dumps({"key_findings": ["ESM-2 inverted on hypervariable loops"], "warnings": ["B:Y50A clash relief"]}),
                    encoding="utf-8",
                )
                s1.close()
                st1.close()

                _capture_turn_deliverables(p1_root, rid1, p1_root / "work", None)
                card_p = st_home / "station_memory" / "studies" / f"{rid1}.json"
                self.assertTrue(card_p.is_file())
                self.assertLessEqual(card_p.stat().st_size, MAX_CARD_BYTES)
                self.assertEqual(stat.S_IMODE(card_p.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(card_p.stat().st_mode), 0o600)
                c1 = json.loads(card_p.read_text(encoding="utf-8"))
                self.assertEqual(c1["verification_status"], "unverified_prior_note")

                # Project 2 queries gx_find(kind="memory") with same input sha -> recalls P1 cleanly without host paths!
                p2_root = root / "proj2"
                s2, st2 = _mk_session(p2_root)
                art_in2 = s2.artifacts.seal(s2.run_id, raw_data, media_type="text/plain", object_type="bio.structure/1", origin_ref="complex.pdb")
                s2.record_source("data:complex.pdb", art_in2.ref)
                mem = s2.gx_find(kind="memory")
                self.assertEqual(len(mem["studies"]), 1)
                self.assertEqual(mem["studies"][0]["source_run"], rid1)
                self.assertIn("ESM-2 inverted", mem["studies"][0]["notes"])
                self.assertNotIn("source_db", mem["studies"][0])
                self.assertEqual(mem["studies"][0]["verification_status"], "unverified_prior_note")

                # Project 1 publishes milestone -> upgrades to published_milestone; subsequent _capture_turn_deliverables MUST NOT downgrade it!
                st1b = open_store(p1_root / "project.db")
                a1b = ArtifactStore(st1b, p1_root / "objects")
                b1b = BudgetLedger(st1b)
                e1b = ComputeEngine(st1b, a1b, b1b, p1_root / "jobs", verifier_registry=V3VerifierRegistry(), limits_provider=v3_limits_provider)
                s1b = ResearchSession(st1b, a1b, b1b, e1b, run_id=rid1, work_dir=p1_root / "work", budget_ref="default")
                s1b.gx_publish("Verified P1 finding: contact loss dominates.", refs=[art_in.ref], verdict="INCONCLUSIVE")
                s1b.close()
                st1b.close()
                _capture_turn_deliverables(p1_root, rid1, p1_root / "work", None)
                c1_ms = json.loads(card_p.read_text(encoding="utf-8"))
                self.assertEqual(c1_ms["verification_status"], "published_milestone")

                # Wave 2 continuation run (`continued_from: rid1`) retracts Wave 1's input -> Wave 1 Study Card MUST become RETRACTED!
                st1c = open_store(p1_root / "project.db")
                rid2 = st1c.create_run("proj_test", pins={"continued_from": rid1})["run_id"]
                with st1c.tx():
                    st1c.append(rid2, "source.retracted", "pi", {"origin_run": rid1, "ref": art_in.ref, "reason": "wave2_assay_correction"})
                st1c.close()

                vst, _reasons, _ = verify_study_card_live(c1_ms)
                self.assertEqual(vst, "RETRACTED", "Descendant Wave-2 retraction MUST invalidate Wave-1 Study Card!")
                mem_after = s2.gx_find(kind="memory")
                self.assertEqual(len(mem_after["studies"]), 0)
                self.assertEqual(mem_after["suppressed_retracted"], 1)

                # GX_AUTO_REUSE=0 disables memory recall completely
                os.environ["GX_AUTO_REUSE"] = "0"
                self.assertEqual(s2.gx_find(kind="memory")["studies"], [])

                s2.close()
                st2.close()
            finally:
                for k, v in env_bak.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_06_unified_async_wait_durable_bg_seats_and_branch_diff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v311_wait_") as td:
            root = Path(td)
            sess, st = _mk_session(root)
            try:
                (sess.work_dir / "seed.txt").write_text("base\n", encoding="utf-8")

                # 1. Undispatched interactive seat (child_runner=None) MUST NOT block bare gx_run("wait")!
                sess.gx_delegate("interactive seat", background=True)
                w_empty = sess.gx_run("wait", params={"mode": "all", "timeout_seconds": 2.0})
                self.assertEqual(w_empty["woke_reason"], "nothing_pending")
                self.assertEqual(w_empty["seats"], {})

                # 2. Dispatched background CoW branch seat IS durably persisted as background=True and auto-joined across session reload!
                gate = threading.Event()

                def _bg_child(sid: str, q: str, info: dict) -> dict:
                    gate.wait(timeout=5.0)
                    wdir = Path(info["work_dir"])
                    (wdir / "branch_model.py").write_text("print('branch_ok')\n", encoding="utf-8")
                    return {"returncode": 0, "final_message": "Branch done"}

                sess.set_child_runner(_bg_child)
                d = sess.gx_delegate("Explore rival model", base=".", background=True)
                sid = d["seat_id"]

                # Re-open a fresh session instance on same DB -> must still discover the pending background seat!
                sess2 = ResearchSession(st, sess.artifacts, sess.budgets, sess.engine, run_id=sess.run_id, work_dir=sess.work_dir, budget_ref=sess.budget_ref)
                gate.set()
                w_all = sess2.gx_run("wait", params={"mode": "all", "timeout_seconds": 5.0})
                self.assertEqual(w_all["woke_reason"], "completed")
                self.assertIn(sid, w_all["seats"])
                s_entry = w_all["seats"][sid]
                self.assertTrue(s_entry["completed"])
                self.assertEqual(s_entry["returncode"], 0)
                self.assertTrue(s_entry.get("exit_checkpoint"))
                self.assertIn("branch_model.py", s_entry.get("changed_files") or [])

                # Child seat calling wait does not wait on itself or parent's seats
                w_child = sess2.gx_run("wait", params={"mode": "all", "timeout_seconds": 2.0}, seat_id=sid)
                self.assertEqual(w_child["woke_reason"], "nothing_pending")
                sess2.close()
            finally:
                sess.close()
                st.close()

    def test_07_study_memory_adversarial_r15_heldout_and_milestone_integrity(self) -> None:
        """Closes Checkpoint 2 Brain 1 + Brain 2 P0/P1 findings on Study Memory & multi-hop external R15."""
        import hashlib
        from gx_core.v3.evidence import verify_external_origin_live
        from gx_core.v3.mcp_server import build_codex_exec_cmd

        with tempfile.TemporaryDirectory(prefix="gx_v311_adv_mem_") as td:
            root = Path(td)
            st_home = root / "station"
            env_bak = {k: os.environ.get(k) for k in ("GX_STATION_HOME", "GX_AUTO_REUSE", "GX_STUDY_MEMORY", "GX_HELDOUT_RUN")}
            try:
                os.environ["GX_STATION_HOME"] = str(st_home)
                os.environ["GX_AUTO_REUSE"] = "1"
                os.environ.pop("GX_STUDY_MEMORY", None)
                os.environ.pop("GX_HELDOUT_RUN", None)

                # 1. MCP env forwarding MUST propagate GX_STUDY_MEMORY & GX_HELDOUT_RUN!
                os.environ["GX_STUDY_MEMORY"] = "0"
                os.environ["GX_HELDOUT_RUN"] = "1"
                cmd_mcp, _ = build_codex_exec_cmd(
                    codex_bin="codex", workspace=root / "ws_m", run_id="r_m", seat_id="lead",
                    cwd=root / "ws_m", model="gpt-5", effort="high",
                )
                joined_cmd = " ".join(cmd_mcp)
                self.assertIn("mcp_servers.gx_v3.env.GX_STUDY_MEMORY", joined_cmd)
                self.assertIn("mcp_servers.gx_v3.env.GX_HELDOUT_RUN", joined_cmd)
                os.environ.pop("GX_STUDY_MEMORY", None)
                os.environ.pop("GX_HELDOUT_RUN", None)

                # 2. Project A -> Project B (item_cache reuse) -> Project C (item_cache reuse)
                #    Retracting A's input in Wave-2 continuation A2 MUST invalidate B & C live!
                def _make_job_proj(pdir: Path, in_bytes: bytes, upstream_origin: dict | None = None):
                    s, st = _mk_session(pdir)
                    art_in = s.artifacts.seal(s.run_id, in_bytes, media_type="text/plain", object_type="gx.local_input/1", origin_ref="local:in.csv")
                    s.record_source("src_in", art_in.ref)
                    jid = f"gxj_{pdir.name}"
                    adm = s.artifacts.seal(s.run_id, json.dumps({"inputs": [{"role": "data", "artifact_ref": art_in.ref, "sha256": art_in.sha256, "origin_run": s.run_id}]}).encode(), media_type="application/json", object_type="gx.job_admission/1", origin_ref=f"job:{jid}:adm")
                    sdoc = {"schema": "t/1", "item_cache_hits": 1 if upstream_origin else 0, **({"item_cache_origins": [upstream_origin]} if upstream_origin else {})}
                    out_art = s.artifacts.seal(s.run_id, json.dumps(sdoc).encode(), media_type="application/json", object_type="gx.output/1", origin_ref=f"job:{jid}:summary.json")
                    comp = s.artifacts.seal(s.run_id, json.dumps({"status": "SUCCEEDED", "outputs": {"summary.json": {"artifact_ref": out_art.ref, "sha256": out_art.sha256}}}).encode(), media_type="application/json", object_type="gx.job_completion/1", origin_ref=f"job:{jid}:comp")
                    with st.tx():
                        st.conn.execute("INSERT INTO idempotency (run_id, op_id, request_sha, response_json) VALUES (?, ?, ?, '{}')", (s.run_id, f"op_{jid}", "a" * 64))
                        st.conn.execute(
                            "INSERT INTO jobs (job_id, run_id, op_id, attempt_id, science_key, ops_sha, status, admission_ref, completion_ref, resources_json, exec_json) VALUES (?, ?, ?, 1, ?, ?, 'SUCCEEDED', ?, ?, ?, '{}')",
                            (jid, s.run_id, f"op_{jid}", f"sk_{jid}", "0" * 64, adm.ref, comp.ref, json.dumps({"capability_version": "bio-score-variants@1"})),
                        )
                    if upstream_origin:
                        s._attach_item_cache_origins(jid)
                    return s, st, art_in, jid

                sA, stA, artA, jidA = _make_job_proj(root / "projA", b"mut,y\nA1G,1.0\n")
                origA = {"source_db": str((root / "projA" / "project.db").resolve()), "source_run": sA.run_id, "source_job": jidA, "item_keys": ["k1"]}
                sB, stB, _artB, jidB = _make_job_proj(root / "projB", b"mut,y\nB2V,2.0\n", upstream_origin=origA)
                origB = {"source_db": str((root / "projB" / "project.db").resolve()), "source_run": sB.run_id, "source_job": jidB, "item_keys": ["k1"]}
                sC, stC, artC, jidC = _make_job_proj(root / "projC", b"mut,y\nC3L,3.0\n", upstream_origin=origB)

                # Publish valid milestone in C with private path in report -> sanitized, preserved across blocked publish & turn capture!
                p_ok = sC.gx_publish("Good P-C insight at /secret/private/dir/file.csv verified.", refs=[artC.ref], verdict="INCONCLUSIVE")
                self.assertTrue(p_ok.get("sealed"))
                cardC_path = st_home / "station_memory" / "studies" / f"{sC.run_id}.json"
                self.assertTrue(cardC_path.is_file())
                c_doc = json.loads(cardC_path.read_text(encoding="utf-8"))
                self.assertNotIn("/secret/private/dir", c_doc.get("notes", ""))
                self.assertIn("Good P-C insight", c_doc.get("notes", ""))

                # Blocked gx_publish (require_verified=True without blind audit -> BLOCKED) MUST NOT corrupt notes!
                p_blk = sC.gx_publish("BLOCKED REJECTED TEXT SHOULD NEVER APPEAR", refs=[artC.ref], verdict="SUPPORTED", require_verified=True)
                self.assertFalse(p_blk.get("sealed"))
                c_after_blk = json.loads(cardC_path.read_text(encoding="utf-8"))
                self.assertNotIn("BLOCKED REJECTED", c_after_blk.get("notes", ""))
                self.assertIn("Good P-C insight", c_after_blk.get("notes", ""))

                # Ordinary _capture_turn_deliverables MUST NOT overwrite published milestone notes!
                (sC.work_dir / "out").mkdir(parents=True, exist_ok=True)
                (sC.work_dir / "out" / "turn_summary.json").write_text(json.dumps({"summary": "ephemeral turn text"}), encoding="utf-8")
                _capture_turn_deliverables(root / "projC", sC.run_id, sC.work_dir, None)
                c_after_turn = json.loads(cardC_path.read_text(encoding="utf-8"))
                self.assertIn("Good P-C insight", c_after_turn.get("notes", ""))

                # Initially Project C Study Card is VALID and recallable by Project D
                sD, stD = _mk_session(root / "projD")
                mem_ok = sD.gx_find(kind="memory")
                self.assertTrue(any(st["source_run"] == sC.run_id for st in mem_ok["studies"]))

                # GX_HELDOUT_RUN=1 MUST block Study Memory READ as well as WRITE!
                os.environ["GX_HELDOUT_RUN"] = "1"
                self.assertEqual(sD.gx_find(kind="memory")["studies"], [])
                os.environ.pop("GX_HELDOUT_RUN", None)

                # Forged static card verdict + recomputed sha MUST be overridden by live SQLite event!
                forged = dict(c_after_turn)
                forged["milestone"] = {**forged["milestone"], "claim_verdict": "SUPPORTED"}
                forged.pop("card_sha256", None)
                raw_f = json.dumps(forged, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                forged["card_sha256"] = hashlib.sha256(raw_f).hexdigest()
                st_f, _, ms_f = verify_study_card_live(forged)
                self.assertEqual(st_f, "VALID")
                self.assertEqual(ms_f["claim_verdict"], "INCONCLUSIVE", "Live SQLite verdict MUST override forged card JSON!")

                # NOW retract Project A's input inside Project A's Wave-2 continuation (`continued_from: sA.run_id`)!
                ridA2 = stA.create_run("proj_test", pins={"continued_from": sA.run_id})["run_id"]
                with stA.tx():
                    stA.append(ridA2, "source.retracted", "pi", {"origin_run": sA.run_id, "ref": artA.ref, "reason": "wave2_upstream_retraction"})

                # Both verify_external_origin_live AND Project C Study Card MUST turn RETRACTED across 3 projects!
                ext_st, _, _ = verify_external_origin_live({**origB, "source_kind": "item_cache"})
                self.assertEqual(ext_st, "RETRACTED")
                st_c_now, _, _ = verify_study_card_live(c_after_turn)
                self.assertEqual(st_c_now, "RETRACTED", "3-project transitive descendant retraction MUST fail closed!")
                mem_after = sD.gx_find(kind="memory")
                self.assertFalse(any(st["source_run"] == sC.run_id for st in mem_after["studies"]))

                # Also verify Wave-2 continuation card preserving ancestor origin_run validates cleanly!
                sW1, stW1 = _mk_session(root / "projW")
                aW1 = sW1.artifacts.seal(sW1.run_id, b"w1data", media_type="text/plain", object_type="gx.local_input/1", origin_ref="local:w1.csv")
                ridW2 = stW1.create_run("proj_test", pins={"continued_from": sW1.run_id})["run_id"]
                with stW1.tx():
                    stW1.append(ridW2, "source.materialized", "host", {"origin_run": sW1.run_id, "ref": aW1.ref, "sha256": aW1.sha256, "name": "w1.csv"}, subject_id=aW1.ref)
                cp_w2 = write_study_card(stW1, sW1.artifacts, ridW2)
                self.assertIsNotNone(cp_w2)
                w2_card = json.loads(cp_w2.read_text(encoding="utf-8"))
                self.assertEqual(verify_study_card_live(w2_card)[0], "VALID")
                with stW1.tx():
                    stW1.append(ridW2, "source.retracted", "pi", {"origin_run": sW1.run_id, "ref": aW1.ref, "reason": "bad_w1"})
                self.assertEqual(verify_study_card_live(w2_card)[0], "RETRACTED")

                for s_x, st_x in ((sA, stA), (sB, stB), (sC, stC), (sD, stD), (sW1, stW1)):
                    s_x.close()
                    st_x.close()
            finally:
                for k, v in env_bak.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_08_stat_joint_model_adversarial_leakage_cycles_scaling_and_lgo(self) -> None:
        """Closes Checkpoint 2 Brain 1 + Brain 3 P0/P1 math & statistical rigor findings."""
        mod_path = HROOT / "gx_libs" / "methods" / "general" / "stat_joint_model.py"
        with tempfile.TemporaryDirectory(prefix="gx_v311_sjm_adv_") as td:
            d = Path(td)
            # 1. Target leakage via explicit --features y MUST fail!
            m_leak = d / "leak.csv"
            m_leak.write_text("id,day,target,x1\n1,1,10.0,1.0\n2,2,20.0,2.0\n3,3,30.0,3.0\n4,4,40.0,4.0\n", encoding="utf-8")
            p_leak = subprocess.run([sys.executable, "-B", str(mod_path), "--measured", str(m_leak), "--target", "target", "--features", "target", "--out", str(d / "o_leak")], capture_output=True, text=True)
            self.assertNotEqual(p_leak.returncode, 0, "Explicit target in --features MUST be rejected!")

            # 2. Default target heuristic MUST choose 'target' (NOT 'day' which contains substring 'y'!)
            p_heur = subprocess.run([sys.executable, "-B", str(mod_path), "--measured", str(m_leak), "--out", str(d / "o_heur")], capture_output=True, text=True)
            self.assertEqual(p_heur.returncode, 0, p_heur.stderr)
            s_heur = json.loads((d / "o_heur" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(s_heur["target_col"], "target")

            # 3. External preds containing target column MUST be rejected!
            ext_bad = d / "ext_bad.csv"
            ext_bad.write_text("id,target\n1,10.0\n2,20.0\n3,30.0\n4,40.0\n", encoding="utf-8")
            p_eb = subprocess.run([sys.executable, "-B", str(mod_path), "--measured", str(m_leak), "--target", "target", "--external-preds", str(ext_bad), "--external-provenance", "oof", "--out", str(d / "o_eb")], capture_output=True, text=True)
            self.assertNotEqual(p_eb.returncode, 0, "External preds containing measured target MUST be rejected!")

            # 4. Non-zero baseline additive cycle (`control=10, A=11, B=12, AB=13`) MUST give cycle_residual=0.0 AND centered Ridge RMSE ~0!
            m_cyc = d / "cyc.csv"
            m_cyc.write_text("id,comps,y\nwt,WT,10.0\na,A,11.0\nb,B,12.0\nab,A+B,13.0\nc,C,15.0\nac,A+C,16.0\nbc,B+C,17.0\n", encoding="utf-8")
            p_cyc = subprocess.run([sys.executable, "-B", str(mod_path), "--measured", str(m_cyc), "--components-col", "comps", "--out", str(d / "o_cyc")], capture_output=True, text=True)
            self.assertEqual(p_cyc.returncode, 0, p_cyc.stderr)
            s_cyc = json.loads((d / "o_cyc" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(s_cyc["identifiability"]["baseline_assumption"], "intercept_from_order0_rows")
            for cyc in s_cyc["identifiability"]["observed_cycles"]:
                self.assertAlmostEqual(cyc["cycle_residual"], 0.0, places=4)
            self.assertLess(s_cyc["cv"]["loo"]["additive_only"]["rmse"], 0.05)

            # 5. leave_group_out MUST be 100% invariant to component renaming (`A` -> `Z`)!
            m_g1 = d / "g1.csv"
            m_g2 = d / "g2.csv"
            m_g1.write_text("id,comps,y\n1,A,1.0\n2,B,2.0\n3,C,5.0\n4,A+B,3.5\n5,B+C,8.0\n6,A+C,5.5\n", encoding="utf-8")
            m_g2.write_text("id,comps,y\n1,Z,1.0\n2,B,2.0\n3,C,5.0\n4,Z+B,3.5\n5,B+C,8.0\n6,Z+C,5.5\n", encoding="utf-8")
            subprocess.run([sys.executable, "-B", str(mod_path), "--measured", str(m_g1), "--components-col", "comps", "--out", str(d / "o_g1")], check=True)
            subprocess.run([sys.executable, "-B", str(mod_path), "--measured", str(m_g2), "--components-col", "comps", "--out", str(d / "o_g2")], check=True)
            lgo1 = json.loads((d / "o_g1" / "summary.json").read_text())["cv"]["leave_group_out"]
            lgo2 = json.loads((d / "o_g2" / "summary.json").read_text())["cv"]["leave_group_out"]
            for mk in ("mean_baseline", "additive_only", "additive_ridge", "joint_anova2_gp"):
                self.assertAlmostEqual(lgo1[mk]["rmse"], lgo2[mk]["rmse"], places=4)
                self.assertEqual(lgo1[mk]["n"], lgo2[mk]["n"])

            # 6. Scale-invariance (1e-3 vs 1e3) + huge component weights (1e5) + tie-aware Spearman + n_tr=3!
            import importlib.util
            spec = importlib.util.spec_from_file_location("sjm_mod", mod_path)
            sjm = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sjm)
            import numpy as np
            yt_tie = np.array([1.0, 1.0, 1.0, 2.0])
            yp_tie = np.array([3.0, 2.0, 1.0, 2.0])
            self.assertAlmostEqual(sjm._metrics(yt_tie, yp_tie)["spearman"], 0.0, places=5)
            # Large finite component weights MUST NOT trigger Cholesky LinAlgError!
            A_big = np.array([[1e5, 0.0], [0.0, 1e5], [1e5, 1e5], [2e5, 1e5]])
            y_big = np.array([1e-3, 2e-3, 3.5e-3, 4.5e-3])
            gp_b = sjm._fit_predict_joint_gp(A_big, np.zeros((4, 0)), np.zeros((4, 0)), y_big, A_big, np.zeros((4, 0)), np.zeros((4, 0)))
            self.assertTrue(np.all(np.isfinite(gp_b["mu"])))
            # Minimal n_tr == 3 MUST evaluate 3 LOO folds!
            m_3 = d / "n3.csv"
            m_3.write_text("id,x,y\na,1,2\nb,2,4\nc,3,6\n", encoding="utf-8")
            subprocess.run([sys.executable, "-B", str(mod_path), "--measured", str(m_3), "--out", str(d / "o_n3")], check=True)
            self.assertEqual(json.loads((d / "o_n3" / "summary.json").read_text())["cv"]["loo"]["mean_baseline"]["n"], 3)

    def test_09_bio_scorer_csv_precedence_and_hot_weights_meta_hardening(self) -> None:
        """Closes Brain 3 P1-1 (CSV mut_col precedence) & Brain 1 P1-07 (HotWeightsClient pid/fp checks)."""
        import importlib.util
        bsv_p = BIO_DIR / "bio_score_variants.py"
        spec = importlib.util.spec_from_file_location("bsv_mod_chk", bsv_p)
        bsv = importlib.util.module_from_spec(spec)
        if str(BIO_DIR) not in sys.path:
            sys.path.insert(0, str(BIO_DIR))
        spec.loader.exec_module(bsv)

        with tempfile.TemporaryDirectory(prefix="gx_v311_bsv_") as td:
            d = Path(td)
            vcsv = d / "vars.csv"
            vcsv.write_text("variant_id,mutations\nvar_01,A:Y159A\nvar_02,WT\n", encoding="utf-8")
            parsed = bsv._parse_variant_spec(vcsv, "")
            self.assertEqual(parsed[0][0], "var_01")
            self.assertEqual(len(parsed[0][1]), 1)
            self.assertEqual(parsed[0][1][0]["pos"], 159)
            self.assertEqual(parsed[1][0], "var_02")
            self.assertEqual(parsed[1][1], [])

            # HotWeightsClient._read_meta MUST reject missing/boolean pid
            cli = HotWeightsClient(d / "hw.sock", use_gpu=False, auto_start=False)
            cli.meta_path.write_text(json.dumps({"ok": True, "device": "cuda"}), encoding="utf-8")
            self.assertEqual(cli._read_meta(), {})
            cli.meta_path.write_text(json.dumps({"ok": True, "pid": True}), encoding="utf-8")
            self.assertEqual(cli._read_meta(), {})

    def test_10_wait_isolation_unknown_orphaned_and_limit10_fix(self) -> None:
        """Closes Brain 1 P1-05/P1-06 + Brain 2 P1-4/P1-5 on _wait_for_targets."""
        with tempfile.TemporaryDirectory(prefix="gx_v311_wiso_") as td:
            root = Path(td)
            sess, st = _mk_session(root)
            try:
                # 1. Unknown seat & unknown job fail fast (< 1s, NEVER burn 120s!)
                t0 = time.monotonic()
                w_unk = sess.gx_run("wait", params={"job_ids": ["gxj_nonexistent"], "seat_ids": ["sub_nonexistent"], "mode": "all", "timeout_seconds": 30.0})
                self.assertLess(time.monotonic() - t0, 2.0)
                self.assertEqual(w_unk["jobs"]["gxj_nonexistent"]["status"], "UNKNOWN")
                self.assertEqual(w_unk["seats"]["sub_nonexistent"]["error"], "unknown_seat")

                # 2. Explicit undispatched seat + self-wait fail fast
                d_undisp = sess.gx_delegate("interactive", background=True)
                sid_u = d_undisp["seat_id"]
                w_u = sess.gx_run("wait", params={"seat_ids": [sid_u], "mode": "all", "timeout_seconds": 30.0})
                self.assertEqual(w_u["seats"][sid_u]["error"], "seat_not_dispatched")
                w_self = sess.gx_run("wait", params={"seat_ids": [sid_u], "mode": "all", "timeout_seconds": 30.0}, seat_id=sid_u)
                self.assertEqual(w_self["seats"][sid_u]["error"], "cannot_wait_self")

                # 3. Child bare wait does NOT stall on Lead's running job!
                adm_l = sess.artifacts.seal(sess.run_id, b"{}", media_type="application/json", object_type="gx.job_admission/1", origin_ref="job:gxj_lead_running:adm")
                with st.tx():
                    st.conn.execute("INSERT INTO idempotency (run_id, op_id, request_sha, response_json) VALUES (?, 'op_lead_j', ?, '{}')", (sess.run_id, "b" * 64))
                    st.conn.execute("INSERT INTO jobs (job_id, run_id, op_id, attempt_id, science_key, ops_sha, status, resources_json, exec_json, admission_ref) VALUES ('gxj_lead_running', ?, 'op_lead_j', 1, 'sk_l', ?, 'RUNNING', '{}', '{}', ?)", (sess.run_id, "0" * 64, adm_l.ref))
                w_ch_bare = sess.gx_run("wait", params={"mode": "all", "timeout_seconds": 30.0}, seat_id=sid_u)
                self.assertEqual(w_ch_bare["woke_reason"], "nothing_pending")
                self.assertEqual(w_ch_bare["jobs"], {})

                # 4. Orphaned thread seat (different owner_pid) fails fast with background_thread_lost!
                with st.tx():
                    st.append(sess.run_id, "subagent.spawned", "lead", {"seat_id": "sub_orphan", "parent": "lead", "blind": False, "background": True, "bg_mode": "thread", "owner_pid": 99999999, "question": "lost", "refs": []}, subject_id="sub_orphan")
                w_orph = sess.gx_run("wait", params={"seat_ids": ["sub_orphan"], "mode": "all", "timeout_seconds": 30.0})
                self.assertEqual(w_orph["seats"]["sub_orphan"]["error"], "background_thread_lost")

                # 5. > 10 newer subagent.completed events MUST NOT displace frozen opened_event_id!
                with st.tx():
                    oe_target = st.append(sess.run_id, "subagent.spawned", "lead", {"seat_id": "sub_many", "parent": "lead", "blind": False, "background": True, "bg_mode": "detached", "question": "q1", "refs": []}, subject_id="sub_many")
                    st.append(sess.run_id, "subagent.completed", "sub_many", {"seat_id": "sub_many", "opened_event_id": oe_target, "returncode": 0}, subject_id="sub_many")
                    for k_i in range(12):
                        st.append(sess.run_id, "subagent.completed", "sub_many", {"seat_id": "sub_many", "opened_event_id": oe_target + 100 + k_i, "returncode": 1}, subject_id="sub_many")
                w_many = sess.gx_run("wait", params={"seat_ids": ["sub_many"], "mode": "all", "timeout_seconds": 5.0})
                self.assertTrue(w_many["seats"]["sub_many"]["completed"])
                self.assertEqual(w_many["seats"]["sub_many"]["returncode"], 0)
            finally:
                sess.close()
                st.close()


if __name__ == "__main__":
    unittest.main()
