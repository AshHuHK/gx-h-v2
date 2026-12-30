"""Regression tests for GX Track 3 bio upgrades: construct crosswalk, control-first metrics preview, method env_id & compat hints."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.catalog import bio_library_paths, load_python_script_spec
from gx_core.v3.session import ResearchSession


def _make_pdb(chains: dict[str, list[tuple[int, str, str]]]) -> str:
    """Build a minimal valid Gemmi-readable PDB string from {chain: [(resseq, icode, resname), ...]}."""
    lines: list[str] = []
    serial = 1
    for cid, residues in chains.items():
        for idx, (resseq, icode, resname) in enumerate(residues):
            x = float(idx) * 3.8
            for aname, dx, dy in (("N", 0.0, 0.0), ("CA", 1.2, 0.0), ("C", 2.4, 0.5), ("O", 2.4, 1.7)):
                ic = (icode or " ")[:1]
                lines.append(
                    f"ATOM  {serial:5d}  {aname:<3s} {resname:>3s} {cid:1s}{resseq:4d}{ic}   "
                    f"{x + dx:8.3f}{dy:8.3f}{0.0:8.3f}  1.00 20.00           {aname[0]:>2s}"
                )
                serial += 1
        lines.append("TER")
    lines.append("END\n")
    return "\n".join(lines)


def _make_session(root: Path, *, load_installed: bool = False):
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    bud = BudgetLedger(store)
    bud.init_budget("b1", {"job_submissions": 200, "cpu_seconds": 36000, "wall_seconds": 36000, "memory_mib": 1_000_000})
    eng = ComputeEngine(store, arts, bud, root / "jobs")
    run = store.create_run("t3-test")
    sess = ResearchSession(store, arts, bud, eng, run_id=run["run_id"], work_dir=root / "work", budget_ref="b1", load_installed_catalog=load_installed)
    return store, arts, bud, eng, run, sess


class TestTrack3BioUpgrades(unittest.TestCase):
    def test_01_construct_crosswalk_multichain_offset_and_translation(self) -> None:
        """T3-1: Multi-chain ambiguity guard, offset alignment (+3/+26), WT audit, and auth_seq_id/seq_1based translation."""
        for p in bio_library_paths():
            if p not in sys.path:
                sys.path.insert(0, p)
        import construct_crosswalk as cw

        with tempfile.TemporaryDirectory(prefix="gx_t3_cw_") as td:
            root = Path(td)
            # Homodimer with identical chains A & B, shifted +3 in auth_seq_id (resseq 4..8 for seq ACDEF)
            res_list = [(4, "", "ALA"), (5, "", "CYS"), (6, "", "ASP"), (7, "", "GLU"), (8, "", "PHE")]
            pdb_dimer = root / "dimer.pdb"
            pdb_dimer.write_text(_make_pdb({"A": res_list, "B": res_list}), encoding="utf-8")

            info = cw.inspect_structure_chains(pdb_dimer)
            self.assertEqual(info["polymer_chain_ids"], ["A", "B"])
            self.assertTrue(info["multi_polymer_ambiguous"])

            # Without explicit chain_id on identical homodimer -> transparently reports multi-chain ambiguity and picks canonical Chain A!
            xw_auto = cw.build_construct_crosswalk("ACDEF", pdb_dimer)
            self.assertEqual(xw_auto["chain_id"], "A")
            self.assertTrue(xw_auto["multi_chain_match"])
            self.assertEqual(xw_auto["ambiguous_chains"], ["A", "B"])
            self.assertEqual([c["chain_id"] for c in xw_auto["candidate_chains"]], ["A", "B"])

            # With explicit chain_id='B' -> builds exact +3 offset crosswalk & audits/translates mutations!
            xw = cw.build_construct_crosswalk("ACDEF", pdb_dimer, chain_id="B", assay_mutations=["A1G", "D3N+F5Y"])
            self.assertEqual(xw["dominant_offset"], 3)
            self.assertTrue(xw["constant_offset"])
            self.assertTrue(xw["all_mutations_verified"])
            self.assertEqual(xw["enzyme_panel_crosswalk"], {"offset": 3})
            self.assertEqual(cw.translate_mutations(xw, ["A1G", "D3N+F5Y"], target="auth_seq_id", include_chain=True), ["B:A4G", "B:D6N+B:F8Y"])
            self.assertEqual(cw.translate_mutations(xw, ["D3N"], target="seq_1based"), ["D3N"])
            self.assertEqual(cw.translate_mutations(xw, ["D3N"], target="model_index"), ["D2N"])

            # Wrong WT mutation caught cleanly!
            xw_bad = cw.build_construct_crosswalk("ACDEF", pdb_dimer, chain_id="A", assay_mutations=["Y3N"])
            self.assertFalse(xw_bad["all_mutations_verified"])
            self.assertEqual(len(xw_bad["mutation_mismatches"]), 1)
            with self.assertRaises(ValueError):
                cw.translate_mutations(xw_bad, ["Y3N"], target="auth_seq_id")

            # Insertion-code identity preserved naturally (both G3V -> A:G2AV AND G2AV -> A:G2AV / G3V without blocking!)
            ins_pdb = root / "ins.pdb"
            ins_pdb.write_text(_make_pdb({"A": [(1, "", "ALA"), (2, "", "GLY"), (2, "A", "GLY"), (3, "", "PHE")]}), encoding="utf-8")
            xw_ins = cw.build_construct_crosswalk("AGGF", ins_pdb, chain_id="A", assay_mutations=["G2AV"])
            self.assertTrue(xw_ins["has_insertion_codes"])
            self.assertTrue(xw_ins["all_mutations_verified"])
            self.assertEqual(cw.translate_mutations(xw_ins, ["G3V", "G2AV"], target="auth_seq_id", include_chain=True), ["A:G2AV", "A:G2AV"])
            self.assertEqual(cw.translate_mutations(xw_ins, ["G2AV"], target="seq_1based"), ["G3V"])

        # Real Run 3 2JIE.pdb + BglB (+3 offset) verification when present on host
        r3_work = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx_v3_runs/bio_live_03_bglb_tradeoff_docking_design/work")
        if (r3_work / "raw/2JIE.pdb").is_file() and (r3_work / "data/panel/panel.json").is_file():
            panel = json.loads((r3_work / "data/panel/panel.json").read_text(encoding="utf-8"))
            xw_r3 = cw.build_construct_crosswalk(
                panel["parent_sequence"],
                r3_work / "raw/2JIE.pdb",
                chain_id="A",
                assay_mutations=[v["id"] for v in panel["variants"][:25]],
            )
            self.assertEqual(xw_r3["dominant_offset"], 3)
            self.assertTrue(xw_r3["all_mutations_verified"])

    def test_02_control_first_early_metrics_preview_without_gates(self) -> None:
        """T3-2: Job summary, gx_run(wait=True), and async notification surface compact diagnostic scalars (zero gates)."""
        with tempfile.TemporaryDirectory(prefix="gx_t3_mprev_") as td:
            store, _arts, _b, _e, _r, sess = _make_session(Path(td))
            try:
                (sess.work_dir / "dock_wt.py").write_text(
                    "import json, os\nfrom pathlib import Path\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'summary.json').write_text("
                    "json.dumps({'near_catalytic_count': 0, 'total_poses': 72, 'wt_rmsd': 4.82341, 'control_passed': False}))\n",
                    encoding="utf-8",
                )
                res = sess.dispatch("gx_run", {"method": "dock_wt.py", "wait": True})
                self.assertEqual(res["status"], "SUCCEEDED")
                self.assertEqual(res["metrics_preview"]["near_catalytic_count"], 0)
                self.assertEqual(res["metrics_preview"]["total_poses"], 72)
                self.assertEqual(res["metrics_preview"]["wt_rmsd"], 4.8234)
                self.assertFalse(res["metrics_preview"]["control_passed"])
                notif = sess.format_job_notification({"job_id": res["job_id"], "status": "SUCCEEDED"})
                self.assertIn("near_catalytic_count", notif)
                self.assertIn("total_poses", notif)
            finally:
                sess.close()
                store.close()

    def test_03_library_methods_discovery_env_id_and_compat_hints(self) -> None:
        """T3-3 & T3-4: gx_libs/methods discovered via gx_find, GX_METHOD_SPEC env_id resolves conda python, and ref previews show compatible_methods."""
        with tempfile.TemporaryDirectory(prefix="gx_t3_cat_") as td:
            root = Path(td)
            # Test GX_METHOD_SPEC env_id resolution on a brain-authored script
            sc = root / "custom_env.py"
            sc.write_text(
                "GX_METHOD_SPEC = {'id': 'custom-env@1', 'env_id': 'ligandmpnn', 'inputs': ['pdb']}\nprint('ok')\n",
                encoding="utf-8",
            )
            spec = load_python_script_spec(sc)
            self.assertEqual(spec.env_id, "ligandmpnn")
            self.assertIn("ligandmpnn", str(spec.env_python or ""))

            store, _arts, _b, _e, _r, sess = _make_session(root, load_installed=True)
            try:
                for mid in ("enzyme-sa-mpnn-batch@1", "enzyme-mpnn-epistasis-cached@1", "enzyme-catapro-batch@1"):
                    hits = sess.dispatch("gx_find", {"query": mid})["items"]
                    self.assertEqual([h["id"] for h in hits], [mid])
                cw_hits = sess.dispatch("gx_find", {"query": "crosswalk"})["items"]
                self.assertTrue(any(h["id"] == "bio.construct_crosswalk.build_construct_crosswalk" for h in cw_hits))
                # Compatible methods on CSV & PDB previews (both local paths AND sealed job output refs: Seat 2 P1!)
                (sess.work_dir / "tbl.csv").write_text("id,ddg\nA,-1.5\n", encoding="utf-8")
                csv_prev = sess.dispatch("gx_find", {"ref": "tbl.csv"})
                self.assertTrue(any(m["id"] == "post_filter" for m in (csv_prev.get("compatible_methods") or ())))
                (sess.work_dir / "emit_pdb.py").write_text(
                    "import os\nfrom pathlib import Path\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'model.pdb').write_text("
                    "'ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00 20.00           N\\nEND\\n')\n",
                    encoding="utf-8",
                )
                j_pdb = sess.dispatch("gx_run", {"method": "emit_pdb.py", "wait": True})
                ref_prev = sess.dispatch("gx_find", {"ref": j_pdb["outputs"]["model.pdb"]})
                self.assertTrue(ref_prev.get("compatible_methods"))
            finally:
                sess.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
