"""Phase 14 Batch 3b (4C) tests: org.gx.docking-gnina@1.1.0 (gnina-ligand-dock@2) CPU-pool plugin."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import config as gx_config
from gx_core.capabilities import contract as cap_contract
from gx_core.jobs import capacity, limits
from gx_core.p0 import v62_native
from gx_core.plugins import catalog_invariants


_MINI_RECEPTOR_PDB = """\
ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00 20.00           N
ATOM      2  CA  ALA A   1       1.458   0.000   0.000  1.00 20.00           C
ATOM      3  C   ALA A   1       2.009   1.420   0.000  1.00 20.00           C
ATOM      4  O   ALA A   1       1.251   2.390   0.000  1.00 20.00           O
ATOM      5  CB  ALA A   1       1.986  -0.760  -1.216  1.00 20.00           C
ATOM      6  N   GLY A   2       3.332   1.520   0.000  1.00 20.00           N
ATOM      7  CA  GLY A   2       3.996   2.815   0.000  1.00 20.00           C
ATOM      8  C   GLY A   2       5.507   2.675   0.000  1.00 20.00           C
ATOM      9  O   GLY A   2       6.038   1.564   0.000  1.00 20.00           O
ATOM     10  N   LEU A   3       6.185   3.816   0.000  1.00 20.00           N
ATOM     11  CA  LEU A   3       7.638   3.854   0.000  1.00 20.00           C
ATOM     12  C   LEU A   3       8.181   5.278   0.000  1.00 20.00           C
ATOM     13  O   LEU A   3       7.432   6.254   0.000  1.00 20.00           O
ATOM     14  CB  LEU A   3       8.187   3.063   1.186  1.00 20.00           C
END
"""


def _resolve_cycpep_python() -> Path | None:
    for candidate in (
        Path(os.environ.get("GX_CONDA_ROOT", "")) / "gx-cycpep-tools" / "bin" / "python"
        if os.environ.get("GX_CONDA_ROOT") else None,
        Path(os.environ.get("GX_ASH_PROJ_ROOT", "")) / "conda" / "envs" / "gx-cycpep-tools" / "bin" / "python"
        if os.environ.get("GX_ASH_PROJ_ROOT") else None,
        Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/science-root/conda/envs/gx-cycpep-tools/bin/python"),
        Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/ash_proj/conda/envs/gx-cycpep-tools/bin/python"),
        Path("/inspire/ssd/project/sais-lifescience/public/ash_proj/conda/envs/gx-cycpep-tools/bin/python"),
    ):
        if candidate is not None and candidate.is_file():
            return candidate
    return None


class TestPhase14Batch3bGninaV2(unittest.TestCase):
    def test_01_manifest_cpu_pool_hygiene_and_v1_immutability(self):
        """gnina-ligand-dock@2 drops exclusive GPU lease, fits live effective CPU limit, and preserves @1."""
        inst = gx_config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.docking-gnina"
        m2 = json.loads((inst / "1.1.0" / "methods" / "gnina-ligand-dock.json").read_text(encoding="utf-8"))["manifest"]
        m1 = json.loads((inst / "1.0.0" / "methods" / "gnina-ligand-dock.json").read_text(encoding="utf-8"))["manifest"]

        # 1) No exclusive GPU lease on @2; @1 keeps its historical GPU declaration untouched
        self.assertIsNone(m2["resources"].get("gpu"))
        self.assertEqual(m2["resources"]["cpu_threads"], 6)
        self.assertEqual(m2["parameter_defaults"]["no_gpu"], "true")
        self.assertEqual(m2["parameter_defaults"]["cpu_threads"], 6)
        self.assertIsNotNone(m1["resources"].get("gpu"))
        self.assertEqual(m1["resources"]["cpu_threads"], 4)

        # 2) @2 resource declaration passes live limit_findings cleanly with default limits.json
        live_limits = gx_config.limits()
        effective_pool, _ = capacity.effective_cpu_pool_limit(live_limits["cpu"])
        self.assertLessEqual(m2["resources"]["cpu_threads"], effective_pool)
        findings = limits.limit_findings(m2["resources"], limits=live_limits)
        self.assertEqual(findings, [], f"gnina@2 must fit live CPU pool without findings, got {findings}")

        # 3) Contract & summary projection parity with @1
        mc2 = cap_contract.compile_contract(m2)
        self.assertIsNone(mc2.grouped_inputs)
        self.assertEqual(mc2.required_roles, ("receptor", "ligand"))
        self.assertEqual(mc2.optional_roles, frozenset({"autobox_ligand", "target_spec"}))
        self.assertIsNotNone(cap_contract.manifest_summary_projection(m2))

        # 4) No top-level torch import in v2 script (avoids ~300 MB / ~2 s overhead on CPU runs)
        src = (inst / "1.1.0" / "job-scripts" / "gnina_ligand_dock.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        top_imports = {
            alias.name
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module
        }
        self.assertNotIn("torch", top_imports)

        # 5) Version routing promotes @2 while keeping @1 verified & replayable
        vr = json.loads((gx_config.CONFIG_DIR / "version_routing.json").read_text(encoding="utf-8"))
        fam = vr["families"]["gnina-ligand-dock"]
        self.assertEqual(fam["candidate_newer_version"], "gnina-ligand-dock@2")
        self.assertEqual(fam["default_when_flag_off"], "gnina-ligand-dock@2")
        self.assertIn("gnina-ligand-dock@2", fam["verified_versions"])
        self.assertIn("gnina-ligand-dock@1", fam["verified_versions"])

    def test_02_default_site_visibility_and_catalog_invariants(self):
        """Publish-time invariant + default_site=True discovery both expose gnina-ligand-dock@2 as selectable."""
        report = catalog_invariants.release_catalog_report(
            expected_default_methods=["gnina-ligand-dock@2", "gnina-ligand-dock@1"],
        )
        self.assertTrue(report["ok"], f"catalog_invariants failed: {report['problems']}")

        with tempfile.TemporaryDirectory() as td:
            cif = Path(td) / "target.cif"
            cif.write_text("data_target\n#\n", encoding="utf-8")
            with ResearchStudy(
                Path(td) / "study_gnina_v2",
                spec_updates={
                    "research_effort": "medium",
                    "input_files": [{"path": str(cif), "role": "target_structure"}],
                },
            ) as s:
                m2 = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": "gnina-ligand-dock@2"}, "q-gn2")
                self.assertEqual(m2["status"], "selectable")
                self.assertEqual(m2["provider"], "org.gx.docking-gnina@1.1.0")
                self.assertEqual(m2["entry_action"]["action"], "select_then_execute")
                self.assertTrue(m2["entry_action"]["callable"])

    def test_03_real_cpu_only_gnina_v2_execution(self):
        """End-to-end execution of gnina-ligand-dock@2 with CUDA_VISIBLE_DEVICES='' produces CNN scores on CPU."""
        py = _resolve_cycpep_python()
        gnina_dir = gx_config.HARNESS_ROOT / "var" / "science-code" / "gnina-bin"
        if py is None or not (gnina_dir / "gnina").is_file():
            self.skipTest("gx-cycpep-tools python or gnina binary not present on this host")

        script = (
            gx_config.HARNESS_ROOT
            / "plugins"
            / "installed"
            / "org.gx.docking-gnina"
            / "1.1.0"
            / "job-scripts"
            / "gnina_ligand_dock.py"
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            rec = td_path / "receptor.pdb"
            rec.write_text(_MINI_RECEPTOR_PDB, encoding="utf-8")
            lig = td_path / "candidates.json"
            lig.write_text(
                json.dumps(
                    {
                        "schema": "bio.macrocycle_candidates/1",
                        "candidates": [{"candidate_id": "benz_test", "canonical_smiles": "c1ccccc1"}],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = td_path / "out"
            env = dict(os.environ)
            env["CUDA_VISIBLE_DEVICES"] = ""
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [
                    str(py),
                    "-I",
                    "-B",
                    str(script),
                    "--receptor",
                    str(rec),
                    "--ligand",
                    str(lig),
                    "--gnina-dir",
                    str(gnina_dir),
                    "--exhaustiveness",
                    "2",
                    "--num-modes",
                    "3",
                    "--cnn-scoring",
                    "rescore",
                    "--seed",
                    "42",
                    "--cpu-threads",
                    "6",
                    "--no-gpu",
                    "true",
                    "--out",
                    str(out_dir),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"gnina v2 failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            doc = json.loads((out_dir / "docking-results.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["capability"], "gnina-ligand-dock@2")
            self.assertEqual(doc["device_used"], "cpu")
            self.assertEqual(doc["cnn_scoring"], "rescore")
            self.assertEqual(doc["counts"]["ligands_docked"], 1)
            self.assertGreaterEqual(doc["counts"]["total_poses"], 1)
            self.assertIsNotNone(doc["best_minimized_affinity_kcal_mol"])
            self.assertIsNotNone(doc["best_cnn_pose_score"])
            self.assertIsNotNone(doc["best_cnn_affinity_pkd"])
            self.assertGreaterEqual(doc["cpu_threads_used"], 1)
            self.assertLessEqual(doc["cpu_threads_used"], 6)
            self.assertTrue((out_dir / "docked-poses.sdf").stat().st_size > 0)
            self.assertTrue((out_dir / "upstream-run.log").stat().st_size > 0)


if __name__ == "__main__":
    unittest.main()
