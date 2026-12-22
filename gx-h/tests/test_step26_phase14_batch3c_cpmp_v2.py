"""Phase 14 Batch 3c (4C) tests: org.gx.eval-permeability-cpmp@1.1.0 (cpmp-permeability-predict@2) CPU-pool plugin."""
from __future__ import annotations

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


class TestPhase14Batch3cCpmpV2(unittest.TestCase):
    def test_01_manifest_cpu_pool_hygiene_and_v1_immutability(self):
        """cpmp-permeability-predict@2 drops exclusive GPU lease, fits live CPU pool, and preserves @1."""
        inst = gx_config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.eval-permeability-cpmp"
        m2 = json.loads((inst / "1.1.0" / "methods" / "cpmp-permeability-predict.json").read_text(encoding="utf-8"))["manifest"]
        m1 = json.loads((inst / "1.0.0" / "methods" / "cpmp-permeability-predict.json").read_text(encoding="utf-8"))["manifest"]

        # 1) No exclusive GPU lease on @2; @1 keeps its historical GPU declaration untouched
        self.assertIsNone(m2["resources"].get("gpu"))
        self.assertEqual(m2["resources"]["cpu_threads"], 4)
        self.assertEqual(m2["parameter_defaults"]["device"], "cpu")
        self.assertEqual(m2["parameter_defaults"]["cpu_threads"], 4)
        self.assertIsNotNone(m1["resources"].get("gpu"))

        # 2) @2 + macrocycle-chem-prepare@1 (2t) + gnina-ligand-dock@2 (6t) = 12t fit concurrently inside default CPU pool
        live_limits = gx_config.limits()
        effective_pool, _ = capacity.effective_cpu_pool_limit(live_limits["cpu"])
        self.assertLessEqual(m2["resources"]["cpu_threads"], effective_pool)
        self.assertEqual(limits.limit_findings(m2["resources"], limits=live_limits), [])

        # 3) Contract, SHA-pinned weights, and summary projection parity with @1
        mc2 = cap_contract.compile_contract(m2)
        self.assertIsNone(mc2.grouped_inputs)
        self.assertEqual(mc2.slot("candidates").object_type, "bio.macrocycle_candidates/1")
        self.assertEqual(mc2.output_object_types().get("permeability-predictions.json"), "bio.macrocycle_candidates/1")
        self.assertEqual(len(m2["weights"]), 4)
        self.assertTrue(all(w["load_mode"] == "WEIGHTS_ONLY" and len(w["sha256"]) == 64 for w in m2["weights"]))
        self.assertIsNotNone(cap_contract.manifest_summary_projection(m2))

        # 4) Version routing promotes @2 while keeping @1 verified & replayable
        vr = json.loads((gx_config.CONFIG_DIR / "version_routing.json").read_text(encoding="utf-8"))
        fam = vr["families"]["cpmp-permeability-predict"]
        self.assertEqual(fam["candidate_newer_version"], "cpmp-permeability-predict@2")
        self.assertEqual(fam["default_when_flag_off"], "cpmp-permeability-predict@2")
        self.assertEqual(fam["verified_versions"][0], "cpmp-permeability-predict@2")
        self.assertIn("cpmp-permeability-predict@1", fam["verified_versions"])

    def test_02_default_site_visibility_and_catalog_invariants(self):
        """Publish-time invariant + default_site=True discovery expose cpmp-permeability-predict@2 as selectable."""
        report = catalog_invariants.release_catalog_report(
            expected_default_methods=["cpmp-permeability-predict@2", "cpmp-permeability-predict@1"],
        )
        self.assertTrue(report["ok"], f"catalog_invariants failed: {report['problems']}")

        with tempfile.TemporaryDirectory() as td:
            cif = Path(td) / "target.cif"
            cif.write_text("data_target\n#\n", encoding="utf-8")
            with ResearchStudy(
                Path(td) / "study_cpmp_v2",
                spec_updates={
                    "research_effort": "medium",
                    "input_files": [{"path": str(cif), "role": "target_structure"}],
                },
            ) as s:
                m2 = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": "cpmp-permeability-predict@2"}, "q-cp2")
                self.assertEqual(m2["status"], "selectable")
                self.assertEqual(m2["provider"], "org.gx.eval-permeability-cpmp@1.1.0")
                self.assertEqual(m2["entry_action"]["action"], "select_then_execute")
                self.assertTrue(m2["entry_action"]["callable"])

    def test_03_real_cpu_only_cpmp_v2_execution(self):
        """End-to-end execution of cpmp-permeability-predict@2 with CUDA_VISIBLE_DEVICES='' scores all 4 assays on CPU."""
        py = _resolve_cycpep_python()
        cpmp_code = gx_config.HARNESS_ROOT / "var" / "science-code" / "cpmp"
        cpmp_weights = gx_config.HARNESS_ROOT / "var" / "science-weights" / "cpmp"
        if py is None or not cpmp_code.is_dir() or not cpmp_weights.is_dir():
            self.skipTest("gx-cycpep-tools python or CPMP assets not present on this host")

        script = (
            gx_config.HARNESS_ROOT
            / "plugins"
            / "installed"
            / "org.gx.eval-permeability-cpmp"
            / "1.1.0"
            / "job-scripts"
            / "cpmp_permeability_predict.py"
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cand = td_path / "candidates.json"
            cand.write_text(
                json.dumps(
                    {
                        "schema": "gx.bio.macrocycle_candidates/1",
                        "candidates": [
                            {
                                "candidate_id": "cyc_ala5",
                                "canonical_smiles": "C[C@@H]1NC(=O)[C@H](C)NC(=O)[C@H](C)NC(=O)[C@H](C)NC(=O)[C@H](C)NC1=O",
                            },
                            {
                                "candidate_id": "cyc_nme_leu",
                                "canonical_smiles": "CC(C)C[C@@H]1NC(=O)[C@H](Cc2ccccc2)N(C)C(=O)[C@H](CC(C)C)NC(=O)[C@H](C)N(C)C(=O)[C@H](CC(C)C)NC1=O",
                            },
                        ],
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
                    "--candidates",
                    str(cand),
                    "--cpmp-code",
                    str(cpmp_code),
                    "--cpmp-weights",
                    str(cpmp_weights),
                    "--device",
                    "cpu",
                    "--cpu-threads",
                    "4",
                    "--out",
                    str(out_dir),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"cpmp v2 failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
            doc = json.loads((out_dir / "permeability-predictions.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["capability"], "cpmp-permeability-predict@2")
            self.assertEqual(doc["device_used"], "cpu")
            self.assertEqual(doc["counts"]["scored"], 2)
            self.assertEqual(doc["counts"]["failed"], 0)
            self.assertEqual(set(doc["assays_run"]), {"pampa", "caco2", "rrck", "mdck"})
            for item in doc["candidates"]:
                perm = item["permeability_cpmp"]
                for assay in ("pampa", "caco2", "rrck", "mdck"):
                    self.assertIsInstance(perm[f"{assay}_log10_cm_s"], float)


if __name__ == "__main__":
    unittest.main()
