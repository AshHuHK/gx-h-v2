"""Phase 15 Batch 2 tests: 0 B gx_core antibody_design plugins, catalog discovery, routing, and GPU scheduling."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from gx_core.jobs import limits as job_limits
from gx_core.plugins import catalog_invariants, loader as plugin_loader

GX_H_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = GX_H_ROOT.parent
EXPECTED_CAPS = (
    "antibody-prep-developability@1",
    "abflow-cdr-redesign@1",
    "iggm-antibody-design@1",
    "opendde-v2-generate@1",
    "opendde-v2-cofold-eval@1",
)


class Phase15Batch2AntibodyPluginsTests(unittest.TestCase):
    def test_01_verify_catalog_and_default_site_visibility(self):
        """All 5 antibody_design capabilities + playbook pass verify-catalog with zero site restrictions."""
        report = catalog_invariants.release_catalog_report(
            expected_default_methods=EXPECTED_CAPS,
        )
        self.assertTrue(report["ok"], f"Catalog problems: {report['problems']}")
        vis = report["checked"]["default_site_visibility"]
        self.assertEqual(vis["site_restricted"], [])
        self.assertGreaterEqual(vis["auto_enforced_routed_heads_count"], 53)
        # Playbook has zero governed @N execution-pin advisories
        for adv in report.get("advisories", ()):
            self.assertNotIn("antibody-design-playbook", adv)

    def test_02_antibody_design_collection_and_routing_heads(self):
        """antibody_design collection is active in workflow_packages.json, science_site_access.json, and version_routing.json."""
        cfg = GX_H_ROOT / "config"
        wp = json.loads((cfg / "workflow_packages.json").read_text(encoding="utf-8"))
        sa = json.loads((cfg / "science_site_access.json").read_text(encoding="utf-8"))
        vr = json.loads((cfg / "version_routing.json").read_text(encoding="utf-8"))

        self.assertIn("antibody_design", sa["default_collections"])
        ab_col = wp["research_method_collections"]["antibody_design"]
        flat_caps = {cap for caps in ab_col.values() for cap in caps}
        expected_heads = {
            "antibody-prep-developability": "antibody-prep-developability@2",
            "abflow-cdr-redesign": "abflow-cdr-redesign@1",
            "iggm-antibody-design": "iggm-antibody-design@2",
            "opendde-v2-generate": "opendde-v2-generate@2",
            "opendde-v2-cofold-eval": "opendde-v2-cofold-eval@2",
        }
        for cap in EXPECTED_CAPS:
            self.assertIn(cap, flat_caps)
            fam = cap.split("@", 1)[0]
            self.assertIn(expected_heads[fam], flat_caps)
            self.assertEqual(vr["families"][fam]["candidate_newer_version"], expected_heads[fam])
            self.assertEqual(vr["families"][fam]["default_when_flag_off"], cap)

    def test_03_resource_profiles_match_cpu_shareable_vs_exclusive_gpu_scheduling(self):
        """CPU prep needs 0 GPU; AbFlow & IgGM are multi-slot shareable; OpenDDE-v2 generate is auto-exclusive."""
        manifests = {}
        for mpath in (GX_H_ROOT / "plugins/installed").glob("org.gx.*/*/methods/*.json"):
            m = json.loads(mpath.read_text(encoding="utf-8")).get("manifest") or {}
            if "capability_id" in m and "version" in m:
                manifests[f"{m['capability_id']}@{m['version']}"] = m

        prep_res = manifests["antibody-prep-developability@1"]["resources"]
        self.assertNotIn("gpu", prep_res)

        abflow_mem = manifests["abflow-cdr-redesign@1"]["resources"]["gpu"]["memory_mib"]
        iggm_mem = manifests["iggm-antibody-design@1"]["resources"]["gpu"]["memory_mib"]
        od_gen_mem = manifests["opendde-v2-generate@1"]["resources"]["gpu"]["memory_mib"]
        od_cf_mem = manifests["opendde-v2-cofold-eval@1"]["resources"]["gpu"]["memory_mib"]

        # H800 usable = 81559 - 8192 = 73367 -> exclusive threshold = 36683
        # Two shareable GPU jobs (AbFlow 8192 + IgGM 16384) have 0s wait across 3 slots
        self.assertEqual(
            job_limits.gpu_queue_seconds_ahead(
                [{"wall_seconds": 900, "memory_mib": abflow_mem}, {"wall_seconds": 1200, "memory_mib": iggm_mem}],
                max_concurrent=3,
                exclusive_threshold_mib=36683,
            ),
            0,
        )
        # OpenDDE-v2 cofold (24576 <= 36683) fits alongside 1 shareable job with 0s wait
        self.assertEqual(
            job_limits.gpu_queue_seconds_ahead(
                [{"wall_seconds": 900, "memory_mib": abflow_mem}, {"wall_seconds": 1800, "memory_mib": od_cf_mem}],
                max_concurrent=3,
                exclusive_threshold_mib=36683,
            ),
            0,
        )
        # Two OpenDDE-v2 generate jobs (40960 > 36683) auto-serialize (4800s > 3600s)
        self.assertEqual(
            job_limits.gpu_queue_seconds_ahead(
                [{"wall_seconds": 2400, "memory_mib": od_gen_mem}, {"wall_seconds": 2400, "memory_mib": od_gen_mem}],
                max_concurrent=3,
                exclusive_threshold_mib=36683,
            ),
            4800,
        )

        # Every antibody GPU capability's declared scope must be permitted by config/limits.json#gpu_jobs
        limits_doc = json.loads((GX_H_ROOT / "config/limits.json").read_text(encoding="utf-8"))
        for cap in ("abflow-cdr-redesign@1", "iggm-antibody-design@1", "opendde-v2-generate@1", "opendde-v2-cofold-eval@1"):
            scope = manifests[cap]["resources"]["gpu"]["scope"]
            self.assertIsNone(
                job_limits.switch_finding(limits_doc, "gpu_jobs", scope),
                f"{cap} GPU scope {scope!r} is refused by config/limits.json",
            )

    def test_04_cpu_antibody_prep_real_execution_on_1vfb_if_present(self):
        """Real offline CPU run of antibody-prep-developability@1 on 1vfb Fab-Lysozyme complex + cohort-only mode."""
        ab_py = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/envs/gx-abflow/bin/python")
        pdb = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/science-root/code/IgGM/examples/humanization/pdb.files.native/1vfb_B_A_C.pdb")
        if not ab_py.is_file() or not pdb.is_file():
            self.skipTest("Local gx-abflow env or 1vfb PDB not present")
        script = GX_H_ROOT / "plugins/installed/org.gx.antibody-prep/1.1.0/job-scripts/antibody_prep_developability.py"
        with tempfile.TemporaryDirectory() as td:
            res = subprocess.run(
                [str(ab_py), "-I", "-B", str(script), f"--structure={pdb}", "--scheme", "imgt", "--target-cdr", "H3", "--out", td],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            rep = json.loads((Path(td) / "antibody-prep-report.json").read_text(encoding="utf-8"))
            tspec = json.loads((Path(td) / "target-spec.json").read_text(encoding="utf-8"))
            fa = (Path(td) / "masked-design.fasta").read_text(encoding="utf-8")
            self.assertEqual(rep["detected_chains"]["heavy_chain"], "H")
            self.assertEqual(rep["detected_chains"]["light_chain"], "L")
            self.assertEqual(rep["detected_chains"]["antigen_chains"], ["A"])
            self.assertGreater(rep["epitope"]["residue_count"], 5)
            self.assertGreater(rep["primary_antibody"]["cdr_h3_length"], 4)
            # target-spec.json MUST strictly satisfy Draft 2020-12 gx.target_spec/2 (science_io.schema.json)
            from gx_core.p0 import sci_verification
            v_errors = list(sci_verification._draft202012_validator().iter_errors(tspec))
            self.assertEqual(v_errors, [], f"target-spec.json schema errors: {[e.message for e in v_errors]}")
            binder_chains = [e["chain"] for e in tspec["entities"] if e["role"] == "binder"]
            target_chains = [e["chain"] for e in tspec["entities"] if e["role"] == "target"]
            self.assertEqual(binder_chains, ["H", "L"])
            self.assertEqual(target_chains, ["A"])
            self.assertEqual(tspec["hotspot_origin"], "auto_surface_heuristic")
            self.assertTrue(all(isinstance(h, dict) and "chain" in h and "number" in h for h in tspec.get("hotspot_residues", [])))
            self.assertIn("all_liabilities_zero", rep["counts"])
            self.assertTrue(rep["counts"]["liability_free_excludes_oxidation"])
            self.assertIn(">H\n", fa)
            self.assertIn("XXX", fa)

            # Single-input post-design cohort mode (--sequences-input without --structure) must succeed cleanly
            cohort_in = Path(td) / "cohort_in.json"
            cohort_in.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "candidates": [{
                    "candidate_id": "test_cand_1",
                    "heavy_sequence": rep["candidates"][0]["heavy_sequence"],
                    "light_sequence": rep["candidates"][0]["light_sequence"],
                }],
            }), encoding="utf-8")
            out2 = Path(td) / "out_seq_only"
            out2.mkdir()
            res2 = subprocess.run(
                [
                    str(ab_py), "-I", "-B", str(script),
                    f"--sequences-input={cohort_in}", "--heavy-chain=H", "--light-chain=L",
                    "--antigen-chains=A", "--scheme", "imgt", "--target-cdr", "H3", "--out", str(out2),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            rep2 = json.loads((out2 / "antibody-prep-report.json").read_text(encoding="utf-8"))
            tspec2 = json.loads((out2 / "target-spec.json").read_text(encoding="utf-8"))
            v_errors2 = list(sci_verification._draft202012_validator().iter_errors(tspec2))
            self.assertEqual(v_errors2, [], f"sequence-only target-spec.json schema errors: {[e.message for e in v_errors2]}")
            self.assertNotIn("structure", tspec2)
            self.assertEqual(rep2["counts"]["candidates"], 1)
            self.assertEqual(rep2["candidates"][0]["candidate_id"], "test_cand_1")


if __name__ == "__main__":
    unittest.main()
