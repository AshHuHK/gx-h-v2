"""Wave 1 Batch 1B: protein_design collection, immutable @2 generators, quota refusals,
and live cross-Job structures/ handoff (rfd4-binder-design@3 -> mpnn-sequence-design@3
+ rosetta-interface-filter@1) inside ONE ordinary research Goal.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")
TOP7 = ROOT / "acceptance/science_capabilities/structure_controls/materials/1QYS.cif"
BASELINE_RFD4_RECEIPT = ROOT / "acceptance/science_plugins/evidence/rfd4-gpu-job-receipt.json"

PROTEIN_DESIGN_METHODS = {
    "apnovo-motif-scaffold@2",
    "bindcraft-binder-campaign@2",
    "mpnn-sequence-design@3",
    "rfd4-binder-design@3",
    "rosetta-interface-filter@1",
}


def _target_spec(path: Path) -> Path:
    path.write_text(json.dumps({
        "schema": "gx.target_spec/1",
        "target_id": "top7-1qys-wave1-chain",
        "entities": [{"chain": "A", "role": "target", "molecule": "protein"}],
        "hotspot_residues": [
            {"chain": "A", "residue_number": 20},
            {"chain": "A", "residue_number": 24},
        ],
        "design_constraints": {"chemistry": "linear"},
        "screening": {
            "decision": "permitted",
            "owner": "acceptance-operator",
            "basis": "public de novo scaffold Top7 (1QYS); no controlled agent",
        },
    }, indent=2) + "\n", encoding="utf-8")
    return path


def _admit_ordinary_research(state: Path, grant_path: Path, run_key: str, goal: str) -> dict:
    from gx_core.p0 import cli as p0_cli
    import io
    from contextlib import redirect_stdout

    captured = io.StringIO()
    with mock.patch.object(
        p0_cli, "run_until_stopped",
        side_effect=lambda db, _, rid, timeout: p0_cli.snapshot(db, rid),
    ):
        with redirect_stdout(captured):
            rc = p0_cli.main([
                "research",
                "--state", str(state),
                "--run-key", run_key,
                "--goal-config", str(grant_path),
                "--goal", goal,
            ])
    if rc != 0:
        raise RuntimeError(f"gx-p0 research exited {rc}: {captured.getvalue()}")
    return json.loads(captured.getvalue())


def _register_env(state: Path, env_id: str) -> None:
    env = {**os.environ, "GX_ASH_PROJ_ROOT": SITE_ROOT or ""}
    res = subprocess.run(
        [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "science-env", "register",
         "--state", str(state), "--env-id", env_id],
        capture_output=True, text=True, cwd=ROOT, env=env, timeout=180,
    )
    if res.returncode:
        raise RuntimeError(f"science-env register {env_id} failed: {res.stderr[-600:]}")


def _gpu_present(env_id: str) -> tuple[bool, str]:
    from gx_core.capabilities import science_sites
    for spec in science_sites.specs():
        if spec.get("env_id") != env_id:
            continue
        python = Path(spec["python_executable"].replace("{env.prefix}", spec["prefix"]))
        if not python.is_file():
            return False, f"{python} absent"
        probe = subprocess.run(
            [str(python), "-c", "import torch;print(torch.cuda.is_available())"],
            capture_output=True, text=True, timeout=300,
        )
        return (probe.stdout or "").strip().endswith("True"), (probe.stdout or probe.stderr)[-200:]
    return False, f"{env_id} not declared"


class Wave1ProteinDesignStaticTests(unittest.TestCase):
    def test_01_site_and_named_collections_offer_the_current_registrations(self):
        from gx_core.errors import SchemaInvalid
        from gx_core.p0 import capability_views, harness_policy

        default_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
        })
        default_methods = {e["method"] for e in default_scope["capability_options"]}
        self.assertTrue(
            PROTEIN_DESIGN_METHODS.issubset(default_methods),
            f"Missing from default_site: {sorted(PROTEIN_DESIGN_METHODS - default_methods)}",
        )
        # Both forms of collection admission offer the active release.
        for old_m in ("rfd4-binder-design@1", "rfd4-binder-design@2", "mpnn-sequence-design@1",
                      "apnovo-motif-scaffold@1", "bindcraft-binder-campaign@1"):
            self.assertNotIn(old_m, default_methods)

        pd_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
            "capability_collections": ["protein_design"],
        })
        pd_methods = {e["method"] for e in pd_scope["capability_options"]}
        self.assertTrue(PROTEIN_DESIGN_METHODS.issubset(pd_methods), pd_methods)
        self.assertTrue({"rfd4-binder-design@1", "rfd4-binder-design@2", "mpnn-sequence-design@1"}.isdisjoint(pd_methods))
        for ref in ("apnovo-motif-scaffold@1", "rfd4-macrocycle-design@1", "rosetta-macrocycle-bridge@1",
                    "rosetta-interface-filter@2", "rfpeptides-macrocycle-design@1"):
            self.assertIn(ref, pd_methods)

        union_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
            "capability_collections": ["protein_design", "fold_orthogonal"],
        })
        union_methods = {e["method"] for e in union_scope["capability_options"]}
        self.assertTrue(PROTEIN_DESIGN_METHODS.issubset(union_methods))
        fold_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
            "capability_collections": ["fold_orthogonal"],
        })
        fold_methods = {entry["method"] for entry in fold_scope["capability_options"]}
        self.assertEqual(union_methods, pd_methods | fold_methods)

        with self.assertRaises(SchemaInvalid):
            capability_views.freeze_scope({
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "harness_policy": harness_policy.VERSION,
                "capability_collections": ["protein_desgin"],
            })

        wp = json.loads((ROOT / "gx-h/config/workflow_packages.json").read_text(encoding="utf-8"))
        plugins = {entry["path"] for entry in wp["plugins"]}
        archived = {entry["path"] for entry in wp["archived_plugins"]}
        self.assertLessEqual({"org.gx.model-rfd4/1.0.0", "org.gx.model-rfd4/1.1.0"}, archived)
        self.assertIn("org.gx.model-rfd4/1.3.0", plugins)
        for pkg in ("org.gx.model-apnovo", "org.gx.model-bindcraft"):
            self.assertIn(f"{pkg}/1.0.0", plugins, f"{pkg}/1.0.0 must remain immutable and registered")
            self.assertIn(f"{pkg}/1.1.0", plugins, f"{pkg}/1.1.0 must be registered")
            self.assertTrue((ROOT / "gx-h/plugins/installed" / pkg / "1.0.0").is_dir())
            self.assertTrue((ROOT / "gx-h/plugins/installed" / pkg / "1.1.0").is_dir())

    def test_02_gpu_quota_and_scope_refusals(self):
        from gx_core import config
        from gx_core.errors import ApprovalRequired, ResourceDenied
        from gx_core.jobs import limits as job_limits

        doc = config.limits()
        self.assertEqual(doc["gpu"]["max_self_memory_mib"], 65536)
        self.assertEqual(doc["gpu"]["max_wall_minutes"], 30)

        # Within limits: admitted cleanly
        ok = job_limits.limit_findings(
            {"cpu_threads": 4, "wall_seconds": 1800,
             "gpu": {"memory_mib": 63488, "scope": "generative_protein_design"}},
            limits=doc,
        )
        self.assertEqual(ok, [], ok)

        # Over memory cap -> refused
        over_mem = job_limits.limit_findings(
            {"cpu_threads": 4, "wall_seconds": 1200,
             "gpu": {"memory_mib": 65537, "scope": "generative_protein_design"}},
            limits=doc,
        )
        self.assertTrue(
            any(isinstance(f, ResourceDenied) and (f.details or {}).get("rule") == "gpu.max_self_memory_mib"
                for f in over_mem),
            over_mem,
        )

        # Over wall cap -> refused
        over_wall = job_limits.limit_findings(
            {"cpu_threads": 4, "wall_seconds": 1801,
             "gpu": {"memory_mib": 8192, "scope": "generative_protein_design"}},
            limits=doc,
        )
        self.assertTrue(
            any(isinstance(f, ResourceDenied) and (f.details or {}).get("rule") == "gpu.max_wall_minutes"
                for f in over_wall),
            over_wall,
        )

        # Unlisted GPU scope -> refused
        bad_scope = job_limits.limit_findings(
            {"cpu_threads": 4, "wall_seconds": 600,
             "gpu": {"memory_mib": 8192, "scope": "unlisted_experimental_scope"}},
            limits=doc,
        )
        self.assertTrue(
            any(isinstance(f, ApprovalRequired) and (f.details or {}).get("switch") == "gpu_jobs"
                for f in bad_scope),
            bad_scope,
        )

        # Unfunded 0-GPU Run on rfd4-binder-design@3 must be refused at decision
        if SITE_ROOT and TOP7.is_file():
            from acceptance.science_plugins import gpu_job_harness as H
            with tempfile.TemporaryDirectory() as tmp:
                w = Path(tmp)
                unfunded = H.drive(
                    ROOT, w, "unfunded-rfd4-v3",
                    plugin="org.gx.model-rfd4", version="1.3.0",
                    method="rfd4-binder-design@3", env_id="gx-rfd4-proteina",
                    structure=TOP7, target_spec_path=_target_spec(w / "spec.json"),
                    parameters={"binder_length_min": 20, "binder_length_max": 30,
                                "num_designs": 1, "nsteps": 60, "seed": 37},
                    goal="Unfunded negative control for rfd4-binder-design@3.",
                    hypothesis="0-GPU grant must refuse rfd4@3.",
                    alternative="Admitted without GPU budget.",
                    method_family="Diffusion backbone generation",
                    discriminating_observation="Refused at decision with BudgetExceeded.",
                    gpu_minutes=0, gpu_jobs=0,
                )
                self.assertEqual(unfunded.get("refused_at"), "decision", unfunded)
                self.assertEqual(unfunded.get("error"), "BudgetExceeded", unfunded)


class Wave1ProteinDesignLiveChainTests(unittest.TestCase):
    maxDiff = None

    def test_03_live_rfd4_v3_to_mpnn_and_rosetta_in_one_goal(self):
        if not SITE_ROOT:
            self.skipTest("set GX_ASH_PROJ_ROOT so scientific mounts resolve")
        if not TOP7.is_file():
            self.skipTest(f"Top7 control absent: {TOP7}")
        present, why_gpu = _gpu_present("gx-rfd4-proteina")
        if not present:
            self.skipTest(f"no CUDA device for gx-rfd4-proteina: {why_gpu}")

        from acceptance.science_capabilities.recipe_reuse import lead
        from gx_core.native_release import native_state
        from gx_core.p0 import capability_views, manifest, v62_outputs, v6_goal, v6_jobs
        from gx_core.persistence import store

        custom_work = os.environ.get("GX_WAVE1_PD_WORK")
        if custom_work:
            work = Path(custom_work)
            work.mkdir(parents=True, exist_ok=True)
            tmp_ctx = None
        else:
            tmp_ctx = tempfile.TemporaryDirectory()
            work = Path(tmp_ctx.name)

        try:
            state = work / "state"
            spec_path = _target_spec(work / "target_spec.json")
            grant_path = work / "grant.json"
            grant_path.write_text(json.dumps({
                "project": "wave1-protein-design-chain",
                "research_effort": "deep",
                "run_budget": {
                    "job_submissions": 10,
                    "cpu_seconds": 36000,
                    "worker_tasks": 16,
                    "api_calls": 16,
                    "tokens": 1000000,
                    "gpu_jobs": 2,
                    "gpu_minutes": 40,
                },
                "input_files": [
                    {"role": "structure", "path": str(TOP7)},
                    {"role": "target_spec", "path": str(spec_path)},
                ],
            }, indent=2) + "\n", encoding="utf-8")

            for env_id in ("gx-rfd4-proteina", "ligandmpnn", "gx-rosetta-mcp"):
                _register_env(state, env_id)

            goal = (
                "Design a binder backbone against Top7 (1QYS chain A, hotspots 20 and 24), "
                "publish the generated complex structure, redesign sequences with ProteinMPNN, "
                "and score the published complex interface with Rosetta."
            )
            run_key = "wave1-protein-design-chain-v2"
            started = _admit_ordinary_research(state, grant_path, run_key, goal)
            run_id = started["run_id"]

            def _wait_node(db, node_id: str, timeout_s: int = 1800) -> tuple[str, str]:
                deadline = time.monotonic() + timeout_s
                status = job_id = None
                while time.monotonic() < deadline:
                    v6_jobs.advance(db, run_id)
                    status, job_id = db.execute(
                        "SELECT status, job_id FROM v6_nodes WHERE node_id=?", (node_id,),
                    ).fetchone()
                    if status in v6_jobs.NODE_TERMINAL:
                        return status, job_id
                    time.sleep(0.5)
                return str(status), str(job_id)

            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                files = json.loads(db.execute(
                    "SELECT inputs_json FROM runs WHERE run_id=?", (run_id,),
                ).fetchone()[0])
                by_role = {entry["role"]: entry["artifact_ref"] for entry in files["files"]}
                top7_ref = by_role["structure"]
                spec_ref = by_role["target_spec"]

                options = capability_views.goal_options(files["inputs"])
                for m in ("rfd4-binder-design@3", "mpnn-sequence-design@3", "rosetta-interface-filter@1"):
                    self.assertIn(m, options, f"{m} missing from ordinary Goal options")

                v6_goal.ensure_task(db, run_id)
                call = lead(db, run_id, state)
                overview = call("gx_query_catalog", {"kind": "all", "pi_method_scope": []})
                self.assertIn("items", overview)

                rev = 0
                for m in ("rfd4-binder-design@3", "mpnn-sequence-design@3", "rosetta-interface-filter@1"):
                    sel = call("gx_select_capability", {"method": m, "action": "enable", "revision": rev})
                    rev = sel["revision"]

                # Wave 1: Generate complex backbone with rfd4-binder-design@3
                dec1 = call("gx_decide_revision", {
                    "decision": {
                        "ops": [
                            {
                                "op": "open_branch",
                                "branch": "local:design-chain",
                                "hypothesis": "RFD4@2 publishes a real 2-chain mmCIF complex consumable by MPNN and Rosetta.",
                                "alternative": "Published outputs lack structures/ or downstream cannot consume them.",
                                "method_family": "Diffusion backbone generation and downstream triage",
                                "discriminating_observation": "Both MPNN and Rosetta consume exact RFD4 published artifact_ref & SHA-256.",
                                "stop_condition": "All 3 Jobs reach terminal state.",
                                "budget_limits": {
                                    "job_submissions": 5, "cpu_seconds": 24000,
                                    "gpu_jobs": 1, "gpu_minutes": 30,
                                },
                            },
                            {
                                "op": "add_node",
                                "node": "local:rfd4",
                                "branch": "local:design-chain",
                                "capability": "rfd4-binder-design@3",
                                "inputs": [top7_ref, spec_ref],
                                "parameters": {
                                    "binder_length_min": 20, "binder_length_max": 30,
                                    "num_designs": 1, "nsteps": 60, "seed": 37,
                                },
                                "depends_on": [],
                                "question": "Generate binder backbone complex against Top7 hotspots A20/A24.",
                            },
                        ],
                        "rationale": "Stage 1: generate binder complex with rfd4-binder-design@3.",
                    },
                })
                branch_id = dec1["aliases"]["local:design-chain"]
                rfd4_node_id = dec1["aliases"]["local:rfd4"]
                rfd4_status, rfd4_job_id = _wait_node(db, rfd4_node_id)
                self.assertEqual(rfd4_status, "SUCCEEDED", f"rfd4@3 failed: {rfd4_status}, {rfd4_job_id}")

                rfd4_proof = manifest.read_manifest(db, rfd4_job_id)
                rfd4_measured = (rfd4_proof.get("completion") or {}).get("measured") or {}
                rfd4_peak = (rfd4_measured.get("gpu") or {}).get("peak_delta_mib")
                if rfd4_peak is not None:
                    self.assertLessEqual(int(rfd4_peak), 8192, rfd4_measured)

                rfd4_pub = v62_outputs.published_outputs(db, run_id, rfd4_job_id)
                rfd4_pub_by_name = {row["output_name"]: row for row in rfd4_pub}
                self.assertIn("candidate-cohort.json", rfd4_pub_by_name)
                rfd4_cohort_ref = rfd4_pub_by_name["candidate-cohort.json"]["artifact_ref"]

                v6_goal.ensure_task(db, run_id)
                call2 = lead(db, run_id, state)
                rfd4_cohort = call2("gx_read_artifact", {"ref": rfd4_cohort_ref})

                self.assertEqual(rfd4_cohort["produced_by"]["capability"], "rfd4-binder-design@3")
                self.assertEqual(rfd4_cohort["denominators"]["hotspots_conditioned"], 2)
                self.assertEqual(rfd4_cohort["denominators"]["hotspots_not_found"], 0)
                cand0 = rfd4_cohort["candidates"][0]
                struct_rel = cand0["structure"]["path"]
                struct_sha = cand0["structure"]["sha256"]
                self.assertTrue(struct_rel.startswith("structures/"), struct_rel)
                self.assertIn(struct_rel, rfd4_pub_by_name, f"Not published: {struct_rel} vs {sorted(rfd4_pub_by_name)}")
                struct_row = rfd4_pub_by_name[struct_rel]
                struct_ref = struct_row["artifact_ref"]
                self.assertEqual(struct_row["sha256"], struct_sha)

                # Wave 2: Consume exact published structure ref in BOTH MPNN and Rosetta in the SAME Run!
                dec2 = call2("gx_decide_revision", {
                    "decision": {
                        "ops": [
                            {
                                "op": "add_node",
                                "node": "local:mpnn",
                                "branch": branch_id,
                                "capability": "mpnn-sequence-design@3",
                                "inputs": [struct_ref, spec_ref],
                                "parameters": {
                                    "num_sequences": 2, "sampling_temp": 0.1,
                                    "seed": 37, "weights": "vanilla",
                                },
                                "depends_on": [rfd4_node_id],
                                "question": "Redesign sequences on RFD4@2 published complex structure.",
                            },
                            {
                                "op": "add_node",
                                "node": "local:rosetta",
                                "branch": branch_id,
                                "capability": "rosetta-interface-filter@1",
                                "inputs": [struct_ref, spec_ref],
                                "parameters": {"filter_set": "default", "relax_repeats": 1},
                                "depends_on": [rfd4_node_id],
                                "question": "Score RFD4@2 published complex interface with Rosetta.",
                            },
                        ],
                        "rationale": "Stage 2: consume exact published RFD4@2 structure in MPNN and Rosetta.",
                    },
                })
                mpnn_node_id = dec2["aliases"]["local:mpnn"]
                rosetta_node_id = dec2["aliases"]["local:rosetta"]

                mpnn_status, mpnn_job_id = _wait_node(db, mpnn_node_id)
                rosetta_status, rosetta_job_id = _wait_node(db, rosetta_node_id)
                self.assertEqual(mpnn_status, "SUCCEEDED", f"MPNN failed: {mpnn_status}, {mpnn_job_id}")
                self.assertEqual(rosetta_status, "SUCCEEDED", f"Rosetta failed: {rosetta_status}, {rosetta_job_id}")

                # Verify exact cross-Job input digest provenance in both consumers!
                mpnn_proof = manifest.read_manifest(db, mpnn_job_id)
                rosetta_proof = manifest.read_manifest(db, rosetta_job_id)
                mpnn_in_shas = [x["sha256"] for x in mpnn_proof["admission"]["inputs"]]
                rosetta_in_shas = [x["sha256"] for x in rosetta_proof["admission"]["inputs"]]
                self.assertIn(struct_sha, mpnn_in_shas)
                self.assertIn(struct_sha, rosetta_in_shas)

                mpnn_pub = {r["output_name"]: r for r in v62_outputs.published_outputs(db, run_id, mpnn_job_id)}
                rosetta_pub = {r["output_name"]: r for r in v62_outputs.published_outputs(db, run_id, rosetta_job_id)}
                mpnn_cohort_ref = mpnn_pub["candidate-cohort.json"]["artifact_ref"]
                rosetta_cohort_ref = rosetta_pub["candidate-cohort.json"]["artifact_ref"]

                v6_goal.ensure_task(db, run_id)
                call_close = lead(db, run_id, state)
                call_close("gx_read_artifact", {"ref": rfd4_cohort_ref})
                mpnn_cohort = call_close("gx_read_artifact", {"ref": mpnn_cohort_ref})
                rosetta_cohort = call_close("gx_read_artifact", {"ref": rosetta_cohort_ref})

                self.assertEqual(mpnn_cohort["denominators"]["generated"], 2)
                self.assertGreaterEqual(mpnn_cohort["denominators"]["distinct_entities"], 1)

                self.assertEqual(rosetta_cohort["denominators"]["evaluated"], 1)
                self.assertEqual(rosetta_cohort["denominators"]["filters_applied"], 8)
                self.assertEqual(
                    rosetta_cohort["candidates"][0]["structure"]["input_sha256"], struct_sha,
                )

                # Close run cleanly (reading verified endpoint pages for each cited job output)
                ev_refs = [rfd4_cohort_ref, mpnn_cohort_ref, rosetta_cohort_ref]
                metric_refs = []
                for eref in ev_refs:
                    ep = call_close("gx_read_artifact", {"ref": eref, "endpoint_offset": 0})
                    rows = ep.get("endpoint_rows") or []
                    if rows:
                        metric_refs.append(f"{eref}#{rows[0]['key']}")
                close_decision = {
                    "ops": [{
                        "op": "close_run",
                        "reason": "RFD4@2 -> MPNN@1 + Rosetta@1 cross-Job published structure chain verified.",
                        "claim_refs": [],
                        "unresolved": [],
                    }],
                    "evidence_refs": ev_refs,
                    "rationale": "Close Wave 1 protein_design cross-Job verification run.",
                }
                if metric_refs:
                    close_decision["metric_refs"] = metric_refs
                close_res = call_close("gx_decide_revision", {"decision": close_decision})
                self.assertTrue(close_res, close_res)
                v6_jobs.advance(db, run_id)

                jobs_before_reopen = db.execute(
                    "SELECT COUNT(*) FROM jobs WHERE run_id=?", (run_id,),
                ).fetchone()[0]
                self.assertEqual(jobs_before_reopen, 3)

            # Same-key reopen must add +0 Job
            reopened = _admit_ordinary_research(state, grant_path, run_key, goal)
            self.assertEqual(reopened["run_id"], run_id)
            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                jobs_after_reopen = db.execute(
                    "SELECT COUNT(*) FROM jobs WHERE run_id=?", (run_id,),
                ).fetchone()[0]
                self.assertEqual(jobs_after_reopen, 3)

            baseline_summary = None
            if BASELINE_RFD4_RECEIPT.is_file():
                b = json.loads(BASELINE_RFD4_RECEIPT.read_text(encoding="utf-8"))
                bf = b.get("funded") or {}
                baseline_summary = {
                    "baseline_file": str(BASELINE_RFD4_RECEIPT.relative_to(ROOT)),
                    "baseline_capability": (bf.get("capability") or {}),
                    "baseline_peak_delta_mib": ((bf.get("measured") or {}).get("gpu") or {}).get("peak_delta_mib"),
                    "baseline_published_outputs": [o.get("output_name") for o in (bf.get("outputs") or [])],
                    "wave1_v3_published_outputs": sorted(rfd4_pub_by_name),
                }

            receipt = {
                "run_id": run_id,
                "run_key": run_key,
                "jobs_total": 3,
                "same_key_reopen_added_jobs": jobs_after_reopen - jobs_before_reopen,
                "baseline_rfd4_comparison": baseline_summary,
                "rfd4_v3": {
                    "job_id": rfd4_job_id,
                    "status": rfd4_status,
                    "published_outputs": sorted(rfd4_pub_by_name),
                    "published_structure_name": struct_rel,
                    "published_structure_ref": struct_ref,
                    "published_structure_sha256": struct_sha,
                    "designed_chain": cand0["structure"].get("designed_chain"),
                    "denominators": rfd4_cohort["denominators"],
                    "measured": rfd4_measured,
                },
                "mpnn_v3": {
                    "job_id": mpnn_job_id,
                    "status": mpnn_status,
                    "consumed_structure_sha256_verified": struct_sha in mpnn_in_shas,
                    "denominators": mpnn_cohort["denominators"],
                    "measured": (mpnn_proof.get("completion") or {}).get("measured"),
                },
                "rosetta_v1": {
                    "job_id": rosetta_job_id,
                    "status": rosetta_status,
                    "program_succeeded": True,
                    "valid_artifacts": True,
                    "consumed_structure_sha256_verified": struct_sha in rosetta_in_shas,
                    "chain_mapping": (rosetta_cohort.get("scoring_protocol") or {}).get("chain_mapping"),
                    "denominators": rosetta_cohort["denominators"],
                    "scientific_filter_passed": bool(rosetta_cohort["denominators"].get("passed", 0) >= 1),
                    "scores": rosetta_cohort["candidates"][0].get("scores"),
                    "measured": (rosetta_proof.get("completion") or {}).get("measured"),
                },
            }
            target = os.environ.get("GX_WAVE1_PROTEIN_DESIGN_RECEIPT")
            if target:
                out_path = Path(target)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                print(f"receipt: {out_path}")
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
