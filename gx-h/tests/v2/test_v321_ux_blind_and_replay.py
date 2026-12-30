"""Regression tests for GX v3.2.1 lightweight fixes: prediction directions, blind lineage, UX discovery, board caching & --data."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from gx_core.errors import SchemaInvalid
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.catalog import UnifiedCatalog, bio_library_paths
from gx_core.v3.cli import main as cli_main
from gx_core.v3.evidence import fold_board_delta, fold_with_provenance
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _make_session(root: Path, *, load_installed: bool = False):
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    bud = BudgetLedger(store)
    bud.init_budget("b1", {"job_submissions": 200, "cpu_seconds": 36000, "wall_seconds": 36000, "memory_mib": 1_000_000})
    eng = ComputeEngine(store, arts, bud, root / "jobs")
    run = store.create_run("v321-test")
    sess = ResearchSession(store, arts, bud, eng, run_id=run["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=load_installed)
    return store, arts, bud, eng, run, sess


class TestGXv321UXBlindAndReplay(unittest.TestCase):
    def test_01_prediction_directions_scope_chronology_and_expA_readonly_replay(self) -> None:
        """Natural & qualitative directions never crash fold(); scope & chronology respected; Exp A E67..E96 replays cleanly."""
        with tempfile.TemporaryDirectory(prefix="gx_v321_t1_") as td:
            store, _arts, _b, _e, _r, sess = _make_session(Path(td))
            try:
                # Earlier observation before later prediction must not retroactively refute!
                r_early = sess.dispatch("gx_send", {
                    "to": "board", "text": "Early baseline", "hypothesis_id": "H_t",
                    "observation": {"observation_id": "obs_early_24h", "metric": "delta", "value": -2.0, "scope": "24h"},
                })
                self.assertIn("observation_id", r_early)
                sess.dispatch("gx_send", {
                    "to": "board", "text": "H_t predicts positive at 24h", "hypothesis_id": "H_t", "relation": "propose",
                    "prediction": {"metric": "delta", "direction": "positive", "threshold": 0.0, "scope": "24h"},
                })
                # Qualitative free-text direction never crashes fold() and never auto-endorses!
                sess.dispatch("gx_send", {
                    "to": "board", "text": "H_qual predicts reversal", "hypothesis_id": "H_qual", "relation": "propose",
                    "prediction": {"metric": "delta", "direction": "toward zero or sign reversal", "threshold": 0.0},
                })
                sess.dispatch("gx_send", {
                    "to": "board", "text": "2h measurement", "hypothesis_id": "H_t",
                    "observation": {"observation_id": "obs_2h", "metric": "delta", "value": -1.5, "scope": "2h"},
                })
                sess.dispatch("gx_send", {
                    "to": "board", "text": "qual measurement", "hypothesis_id": "H_qual",
                    "observation": {"observation_id": "obs_q", "metric": "delta", "value": 0.1},
                })
                b = sess.dispatch("gx_find", {"kind": "board"})["board"]
                self.assertEqual(b["issues"]["default"]["hypotheses"]["H_t"]["refuting_obs"], [])
                self.assertEqual(b["issues"]["default"]["hypotheses"]["H_qual"]["refuting_obs"], [])
                self.assertEqual(b["issues"]["default"]["hypotheses"]["H_qual"]["supporting_obs"], [])
                # Matching 24h scope negative value DOES refute "positive" > 0.0!
                sess.dispatch("gx_send", {
                    "to": "board", "text": "24h measurement fails positive", "hypothesis_id": "H_t",
                    "observation": {"observation_id": "obs_24h", "metric": "delta", "value": -0.5, "scope": "24h"},
                })
                b2 = sess.dispatch("gx_find", {"kind": "board"})["board"]
                self.assertEqual(b2["issues"]["default"]["hypotheses"]["H_t"]["refuting_obs"], ["obs_24h"])
                # Default board omits derived_parents; query="full" includes it!
                self.assertNotIn("derived_parents", b2)
                self.assertIn("derived_edges_count", b2)
                bfull = sess.dispatch("gx_find", {"kind": "board", "query": "full"})["board"]
                self.assertIn("derived_parents", bfull)
            finally:
                sess.close()
                store.close()

        # Real Benchmark 2 Experiment A read-only replay across E67..E96 & since=68/90/94!
        exp_a = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx_v3_runs/bench2_expA_petase_continuation")
        if (exp_a / "project.db").is_file():
            with tempfile.TemporaryDirectory(prefix="gx_v321_expa_") as td:
                db_copy = Path(td) / "project.db"
                shutil.copy2(exp_a / "project.db", db_copy)
                st = open_store(db_copy)
                ar = ArtifactStore(st, exp_a / "objects")
                try:
                    r1_id = "gxr_01mb3d06y9rvtpbrcq"
                    for wm in (68, 75, 90, 94, 96):
                        bw = fold_with_provenance(st, ar, r1_id, watermark_event_id=wm)
                        self.assertEqual(bw["schema"], "gx.v3.board/1")
                    for sc in (68, 90, 94):
                        dl = fold_board_delta(st, ar, r1_id, since_event_id=sc)
                        self.assertEqual(dl["schema"], "gx.v3.board_delta/1")
                finally:
                    st.close()

    def test_02_blind_submission_derived_lineage_retraction(self) -> None:
        """Blind seat submissions auto-link via source.derived to bundle allowed_refs (closes Exp A E149->E202 gap!)."""
        with tempfile.TemporaryDirectory(prefix="gx_v321_t2_") as td:
            store, arts, _b, _e, _r, sess = _make_session(Path(td))
            try:
                raw_art = arts.seal(sess.run_id, b"cond,val\nA,5.2\nB,1.0\n", media_type="text/csv")
                sess.record_source("wetlab_24h", raw_art.ref)
                delg = sess.dispatch("gx_delegate", {"question": "Blind check", "refs": [raw_art.ref], "blind": True})
                bsid = delg["seat_id"]
                sess.gx_exec("printf 'contrast,ratio\\nA_vs_B,5.2\\n' > \"$GX_BLIND_OUT/contrasts.csv\"", seat_id=bsid)
                sent = sess.gx_send("lead", "Blind verification passed", seat_id=bsid)
                self.assertEqual(len(sent["submissions"]), 1)
                sub_ref = sent["submissions"][0]["ref"]
                # Lead cites ONLY the blind submission standalone (without raw_art.ref!)
                sess.dispatch("gx_send", {
                    "to": "board", "text": "Standalone blind citation", "hypothesis_id": "H_rev", "relation": "supports",
                    "refs": [sub_ref], "observation": {"observation_id": "obs_blind_only", "output_ref": sub_ref},
                })
                self.assertTrue(sess.dispatch("gx_publish", {"report": "Valid before retraction", "refs": [sub_ref], "verdict": "SUPPORTED", "claims": ["H_rev"]})["sealed"])
                # Retract raw source -> standalone blind attachment MUST become RETRACTED & block SUPPORTED!
                sess.retract_source("wetlab_24h", ref=raw_art.ref, reason="assay_contaminated")
                b = sess.dispatch("gx_find", {"kind": "board"})["board"]["issues"]["default"]["observations"]
                self.assertEqual(b["obs_blind_only"]["retraction_status"], "RETRACTED")
                self.assertFalse(sess.dispatch("gx_publish", {"report": "Must block after retraction", "refs": [sub_ref], "verdict": "SUPPORTED", "claims": ["H_rev"]})["sealed"])
            finally:
                sess.close()
                store.close()

    def test_03_gx_find_bilingual_skills_dedup_compat_and_folding_builder_example(self) -> None:
        """gx_find supports Chinese/English/stem queries, version dedup, skill discovery, compat hints & folding_builder runs cleanly."""
        schemas = resident_tool_schemas(blind=False)
        self.assertEqual(len(schemas), 7)
        self.assertLessEqual(len(json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2910)

        with tempfile.TemporaryDirectory(prefix="gx_v321_t3_") as td:
            store, _arts, _b, _e, _r, sess = _make_session(Path(td), load_installed=True)
            try:
                # Empty gx_find surfaces skills_available!
                empty = sess.dispatch("gx_find", {})
                self.assertEqual(len(empty.get("skills_available") or ()), 4)
                # Plural kind="skills" & natural skill queries work!
                self.assertEqual(len(sess.dispatch("gx_find", {"kind": "skills"})["items"]), 4)
                self.assertTrue(any(x.get("kind") == "skill" for x in sess.dispatch("gx_find", {"query": "skill"})["items"]))
                self.assertTrue(any(x["id"] == "scientific-critique" for x in sess.dispatch("gx_find", {"query": "blind"})["items"]))
                self.assertTrue(any(x["id"] == "experimental-feedback" for x in sess.dispatch("gx_find", {"query": "continuation"})["items"]))
                # Bilingual + stem queries find real installed tools!
                for q, expect_substr in (
                    ("docking", "dock"),
                    ("thermostability", "mpnn"),
                    ("PETase", "enzyme"),
                    ("酶活性预测", "catapro"),
                    ("抗体", "antibody"),
                ):
                    hits = sess.dispatch("gx_find", {"query": q})["items"]
                    self.assertTrue(any(expect_substr in str(h["id"]).lower() for h in hits), f"query={q!r} missed {expect_substr!r}; got {[h['id'] for h in hits[:5]]}")
                # Version deduplication by default vs exact @version lookup!
                dedup_hits = [h for h in sess.dispatch("gx_find", {"query": "gnina-ligand-dock"})["items"] if h["id"].startswith("gnina-ligand-dock@")]
                self.assertEqual(len(dedup_hits), 1)
                self.assertEqual(dedup_hits[0]["id"], "gnina-ligand-dock@2")
                self.assertIn("gnina-ligand-dock@1", dedup_hits[0].get("versions") or ())
                exact_v1 = sess.dispatch("gx_find", {"query": "gnina-ligand-dock@1"})["items"]
                self.assertEqual([h["id"] for h in exact_v1], ["gnina-ligand-dock@1"])
                # Compatible methods hint on local .pdb and .csv preview!
                (sess.work_dir / "rec.pdb").write_text("ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00 20.00           N\nEND\n", encoding="utf-8")
                prev_pdb = sess.dispatch("gx_find", {"ref": "rec.pdb"})
                self.assertTrue(prev_pdb.get("compatible_methods"))
            finally:
                sess.close()
                store.close()

        # Verify direct_bio_libraries.json folding_builder usage snippet runs with ZERO TypeError!
        for p in bio_library_paths():
            if p not in sys.path:
                sys.path.insert(0, p)
        import views
        import folding_builder
        tv = views.build_target_view({
            "target_id": "t_demo",
            "instances": [{"instance_id": "p1", "chain_id": "A", "entity_kind": "polymer", "polymer_type": "protein", "sequence": "ACDEFGHIK"}],
        }, raw_ref="gxa_demo")
        fv = views.build_features_view({"entries": []}, raw_ref="gxa_feat")
        inp = folding_builder.prepare_prediction_input(tv, features_view=fv, seeds=[42])
        req = folding_builder.render_for_backend(inp, "af3")
        self.assertEqual(req["request"]["modelSeeds"], [42])

    def test_04_exec_local_autoseal_truncation_script_hint_delta_cache_and_cli_data(self) -> None:
        """gx_exec auto-seals untracked local inputs & flags truncation; 0-output script hints $GX_OUT_DIR; delta caches JSON reads; codex-run --data works."""
        with tempfile.TemporaryDirectory(prefix="gx_v321_t4_") as td:
            root = Path(td)
            store, arts, _b, _e, _r, sess = _make_session(root)
            try:
                # Untracked local file auto-seals cleanly in gx_exec(inputs=...) without corrupt warning!
                (sess.work_dir / "local_raw.csv").write_text("id,v\n1,9.5\n", encoding="utf-8")
                r_ex = sess.dispatch("gx_exec", {
                    "command": "python3 -c \"from pathlib import Path; Path('out/res.txt').write_text('ok'); print('X'*9000)\"",
                    "inputs": {"res.txt": ["local_raw.csv"]},
                })
                self.assertFalse(r_ex.get("lineage_warnings"))
                self.assertTrue(r_ex.get("stdout_truncated"))
                self.assertGreater(r_ex.get("stdout_total_chars", 0), 8000)
                pe = r_ex["sealed_outputs"][0]["parent_edges"]
                self.assertFalse(any(e.get("corrupt") for e in pe))
                # 0-output .py script gets concise $GX_OUT_DIR hint!
                (sess.work_dir / "print_only.py").write_text("print('hi')\n", encoding="utf-8")
                r_sc = sess.dispatch("gx_run", {"method": "print_only.py", "wait": True})
                self.assertIn("GX_OUT_DIR", r_sc.get("hint", ""))
                # Seat 1 P0-02: tampered tracked file MUST fail closed in gx_run(post_filter) just like gx_exec!
                tracked_p = sess.work_dir / "tracked.csv"
                tracked_p.write_text("id,v\n1,5\n", encoding="utf-8")
                t_art = arts.seal(sess.run_id, tracked_p.read_bytes(), media_type="text/csv")
                with store.tx():
                    store.append(sess.run_id, "source.acquired", "pi", {"origin_run": sess.run_id, "source_id": f"data:{t_art.ref}", "ref": t_art.ref, "sha256": t_art.sha256, "path": str(tracked_p), "rel_path": "tracked.csv"})
                tracked_p.write_text("id,v\n1,999\n", encoding="utf-8")
                with self.assertRaises(SchemaInvalid):
                    sess.dispatch("gx_run", {"method": "post_filter", "inputs": [{"role": "table", "path": "tracked.csv"}], "params": {"metric": "v", "threshold": 1.0, "direction": "ge"}})
            finally:
                sess.close()
                store.close()

            # codex-run --data seals initial data upfront & rejects missing file before creating workspace!
            ws_d = root / "ws_init_data"
            with self.assertRaises(FileNotFoundError):
                cli_main(["codex-run", "--workspace", str(ws_d), "--prompt", "hi", "--data", str(root / "missing.csv")])
            self.assertFalse((ws_d / "project.db").exists())
            init_csv = root / "init_assay.csv"
            init_csv.write_text("mut,val\nWT,1.0\n", encoding="utf-8")
            cap: dict[str, str] = {}
            def _fake_launch(s, **kw):
                cap["hdr"] = kw.get("extra_header", "")
                s.close(); s.store.close()
                return 0
            with mock.patch("gx_core.v3.cli._launch_codex_brain", side_effect=_fake_launch):
                rc = cli_main(["codex-run", "--workspace", str(ws_d), "--prompt", "Analyze init", "--data", str(init_csv)])
            self.assertEqual(rc, 0)
            self.assertIn("Sealed Initial Data:", cap["hdr"])
            self.assertIn("init_assay.csv", cap["hdr"])

        # Run 3 fold_board_delta single-read JSON cache verification (<= 136 reads instead of 272!)
        run3 = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx_v3_runs/bio_live_03_bglb_tradeoff_docking_design")
        if (run3 / "project.db").is_file():
            with tempfile.TemporaryDirectory(prefix="gx_v321_r3c_") as td:
                db_copy = Path(td) / "project.db"
                shutil.copy2(run3 / "project.db", db_copy)
                st = open_store(db_copy)
                ar = ArtifactStore(st, run3 / "objects")
                calls = {"n": 0}
                orig_rj = ar.read_json
                def _counted(ref, *, run_id=None):
                    calls["n"] += 1
                    return orig_rj(ref, run_id=run_id)
                ar.read_json = _counted  # type: ignore[method-assign]
                try:
                    dl = fold_board_delta(st, ar, "gxr_01mb2wnn0x8krn70yc", since_event_id=751)
                    self.assertEqual(dl["schema"], "gx.v3.board_delta/1")
                    self.assertLessEqual(calls["n"], 136, f"Expected <=136 cached JSON reads, got {calls['n']}")
                finally:
                    st.close()


if __name__ == "__main__":
    unittest.main()
