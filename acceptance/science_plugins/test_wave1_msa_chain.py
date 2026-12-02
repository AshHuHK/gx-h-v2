"""Wave 1 Batch 1A acceptance: 9-DB AF3 MSA search -> AF3 fold & Protenix v2 fold in one normal Goal,
plus negative controls, dual-path discovery, and cross-Goal successor.parent_outputs reuse.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")
AF3_SCRIPTS = ROOT / "gx-h/plugins/installed/org.gx.model-af3/1.0.0/job-scripts"
PROTENIX_SCRIPTS = ROOT / "gx-h/plugins/installed/org.gx.model-protenix/1.0.0/job-scripts"

# GABARAP (PDB 7ZKR chain A, 117 aa) — natural human protein positive control from MSA_INTEGRATION_REPORT.md
GABARAP_SEQUENCE = (
    "MKFVYKEEHPFEKRRSEGEKIRKKYPDRVPVIVEKAPKARIGDLDKKKYLVPSDLTVGQFYFLIRKRIHLRAEDALFFF"
    "VNNVIPPTSATMGQLYQEHHEEDFFLYIAYSDESVYGL"
)
# Top7 (PDB 1QYS chain A, 91 aa) — de novo negative/low-homology control
TOP7_CIF = ROOT / "acceptance/science_capabilities/structure_controls/materials/1QYS.cif"

FOLD_ORTHOGONAL_EXPECTED = {
    "af3-msa-template-search@1",
    "af3-fold@1",
    "protenix-v2-fold@1",
    "protenix-20250630-fold@1",
    "protenix-v2-fold-msa@1",
    "archived-fold-calibration@1",
    "mapped-structure-agreement@1",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_script_copy(script: Path):
    """Import a plugin job script from a temp copy so zero __pycache__/.pyc touches plugins/installed."""
    staging = tempfile.mkdtemp(prefix="gx-script-copy-")
    target = Path(staging) / f"{script.stem}_copy.py"
    shutil.copyfile(script, target)
    spec = importlib.util.spec_from_file_location(target.stem, target)
    mod = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(mod)
    return mod, staging


def cli(deployment: Path, *args: str, timeout: int = 2400):
    env = {**os.environ, "GX_ASH_PROJ_ROOT": SITE_ROOT or ""}
    res = subprocess.run(
        [sys.executable, "-I", "-B", str(deployment / "bin/gx-p0"), *map(str, args)],
        capture_output=True, text=True, cwd=deployment, timeout=timeout, env=env,
    )
    if res.returncode:
        raise RuntimeError(f"gx-p0 {args[0]} exited {res.returncode}: {res.stderr[-1200:]} {res.stdout[-400:]}")
    out = res.stdout.strip()
    return json.loads(out) if out.startswith(("{", "[")) else out


def write_af3_request(path: Path, name: str, sequence: str, chain_id: str = "A") -> Path:
    path.write_text(json.dumps({
        "dialect": "alphafold3",
        "version": 4,
        "name": name,
        "modelSeeds": [1],
        "sequences": [{"protein": {"id": chain_id, "sequence": sequence}}],
    }, indent=2) + "\n", encoding="utf-8")
    return path


def write_protenix_request(path: Path, name: str, sequence: str) -> Path:
    path.write_text(json.dumps([{
        "name": name,
        "sequences": [{"proteinChain": {"sequence": sequence, "count": 1}}],
    }], indent=2) + "\n", encoding="utf-8")
    return path


class Wave1MsaChainStaticAndNegativeTests(unittest.TestCase):
    maxDiff = None

    def test_01_dual_path_discovery_default_site_and_fold_orthogonal_collection(self):
        from gx_core.errors import SchemaInvalid
        from gx_core.p0 import capability_views, harness_policy

        # Path A: ordinary Goal (default_site -> config/science_site_access.json)
        default_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
        })
        default_by_method = {row["method"]: row for row in default_scope["capability_options"]}
        self.assertTrue(
            FOLD_ORTHOGONAL_EXPECTED <= set(default_by_method),
            f"Missing from default_site: {sorted(FOLD_ORTHOGONAL_EXPECTED - set(default_by_method))}",
        )
        self.assertEqual(default_by_method["af3-msa-template-search@1"]["provider"], "org.gx.model-af3@1.0.0")
        self.assertEqual(default_by_method["af3-fold@1"]["provider"], "org.gx.model-af3@1.0.0")
        self.assertEqual(default_by_method["protenix-v2-fold-msa@1"]["provider"], "org.gx.model-protenix@1.0.0")

        # Path B: explicit capability_collections -> config/workflow_packages.json
        explicit_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
            "capability_collections": ["fold_orthogonal"],
        })
        explicit_by_method = {row["method"]: row for row in explicit_scope["capability_options"]}
        wave2_fold_orthogonal = {
            "af3-msa-template-search@2",
            "af3-macrocycle-cofold-eval@1",
            "protenix-macrocycle-cofold-eval@1",
        }
        self.assertTrue(FOLD_ORTHOGONAL_EXPECTED <= set(explicit_by_method))
        self.assertEqual(set(explicit_by_method) - FOLD_ORTHOGONAL_EXPECTED, wave2_fold_orthogonal)
        for m in FOLD_ORTHOGONAL_EXPECTED:
            self.assertEqual(explicit_by_method[m]["provider"], default_by_method[m]["provider"])
            self.assertEqual(explicit_by_method[m]["digest"], default_by_method[m]["digest"])
            self.assertEqual(explicit_by_method[m]["provider_digest"], default_by_method[m]["provider_digest"])

        # Negative control: unknown collection refused
        with self.assertRaises(SchemaInvalid):
            capability_views.freeze_scope({
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "capability_collections": ["fold_orthognal_typo"],
            })

    def test_02_negative_msa_mismatch_and_malformed_a3m_refused(self):
        af3_mod, s1 = load_script_copy(AF3_SCRIPTS / "af3_fold.py")
        ptx_mod, s2 = load_script_copy(PROTENIX_SCRIPTS / "protenix_fold.py")
        self.addCleanup(shutil.rmtree, s1, True)
        self.addCleanup(shutil.rmtree, s2, True)

        # 1) AF3 mismatch: chain sequence != unpairedMsa query sequence
        bad_af3_doc = {
            "dialect": "alphafold3", "version": 4, "name": "mismatch", "modelSeeds": [1],
            "sequences": [{"protein": {
                "id": "A",
                "sequence": GABARAP_SEQUENCE,
                "unpairedMsa": ">wrong_protein\nMKTAYIAKQRQISFVKSHFSRQ\n",
            }}],
        }
        issues = af3_mod.validate_request_msas(bad_af3_doc)
        self.assertTrue(issues and "mismatch" in issues[0].lower(), issues)

        # 2) AF3 malformed A3M (missing '>' header)
        malformed_af3_doc = {
            "dialect": "alphafold3", "version": 4, "name": "malformed", "modelSeeds": [1],
            "sequences": [{"protein": {
                "id": "A",
                "sequence": GABARAP_SEQUENCE,
                "unpairedMsa": "NOT_AN_A3M_FILE_NO_HEADER\n",
            }}],
        }
        issues_m = af3_mod.validate_request_msas(malformed_af3_doc)
        self.assertTrue(issues_m and "malformed" in issues_m[0].lower(), issues_m)

        # 3) AF3 matching query passes cleanly
        good_af3_doc = {
            "dialect": "alphafold3", "version": 4, "name": "ok", "modelSeeds": [1],
            "sequences": [{"protein": {
                "id": "A",
                "sequence": GABARAP_SEQUENCE,
                "unpairedMsa": f">query\n{GABARAP_SEQUENCE}\n>hit1\n{GABARAP_SEQUENCE}\n",
            }}],
        }
        self.assertEqual(af3_mod.validate_request_msas(good_af3_doc), [])

        # 4) Protenix CLI script rejects mismatched A3M, malformed A3M, and use_msa=false with A3M
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            req = write_protenix_request(t / "req.json", "gabarap", GABARAP_SEQUENCE)
            bad_a3m = t / "wrong.a3m"
            bad_a3m.write_text(">wrong\nMKTAYIAKQRQISFVKSHFSRQ\n", encoding="utf-8")
            empty_a3m = t / "bad.a3m"
            empty_a3m.write_text("NO_HEADER_HERE\n", encoding="utf-8")
            fake_weights = t / "protenix-v2.pt"
            fake_weights.write_bytes(b"x")
            common = t / "common"
            common.mkdir()

            # Check parse_a3m_query directly on copy
            self.assertEqual(ptx_mod.parse_a3m_query(empty_a3m.read_text()), (None, None))
            hdr, qseq = ptx_mod.parse_a3m_query(bad_a3m.read_text())
            self.assertEqual((hdr, qseq), ("wrong", "MKTAYIAKQRQISFVKSHFSRQ"))
            self.assertNotEqual(qseq, GABARAP_SEQUENCE)

            # Subprocess check on copy (never writes pycache into plugin dir) for --use-msa false + --msa-a3m
            script_copy = t / "protenix_fold_cli.py"
            shutil.copyfile(PROTENIX_SCRIPTS / "protenix_fold.py", script_copy)
            res = subprocess.run(
                [sys.executable, "-I", "-B", str(script_copy),
                 "--request", str(req), "--msa-a3m", str(bad_a3m),
                 "--model-name", "protenix-v2", "--weights", str(fake_weights),
                 "--common", str(common), "--out", str(t / "out"),
                 "--seeds", "101", "--cycle", "4", "--step", "20", "--samples", "1",
                 "--use-msa", "false", "--use-rna-msa", "false", "--use-template", "false"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(res.returncode, 0)

        # Ensure zero bytecode leaked into plugin dirs
        self.assertFalse((AF3_SCRIPTS / "__pycache__").exists())
        self.assertFalse((PROTENIX_SCRIPTS / "__pycache__").exists())

    def test_03_negative_missing_output_port_and_corrupted_digest_refused(self):
        from gx_core.artifacts import ArtifactService
        from gx_core.errors import ArtifactHashMismatch, DependencyUnmet
        from gx_core.native_release import native_state
        from gx_core.p0 import v6_jobs
        from gx_core.persistence import store

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            req = write_af3_request(Path(tmp) / "req.json", "neg-test", GABARAP_SEQUENCE)
            grant = Path(tmp) / "grant.json"
            grant.write_text(json.dumps({
                "project": "wave1-msa-neg",
                "research_effort": "deep",
                "input_files": [{"role": "request", "path": str(req)}],
                "run_budget": {"job_submissions": 4, "cpu_seconds": 600, "worker_tasks": 4,
                               "api_calls": 4, "tokens": 100000, "gpu_jobs": 0, "gpu_minutes": 0},
            }))
            started = cli(ROOT, "start", "--state", str(state), "--run-key", "neg-msa-port",
                          "--goal-config", str(grant), "--goal", "Verify negative output-port and digest failures.")
            rid = started["run_id"]
            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                # Tamper artifact bytes on disk and assert ArtifactService refuses read/verify
                files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                ref = files["files"][0]["artifact_ref"]
                assets = ArtifactService(db)
                meta = assets.describe(ref)
                disk_path = assets.resolve_path(meta["namespace"], meta["rel_path"])
                orig = disk_path.read_bytes()
                try:
                    disk_path.write_bytes(orig + b"\nCORRUPTED")
                    verified = assets.verify(ref)
                    self.assertFalse(verified["ok"])
                    with self.assertRaises(ArtifactHashMismatch):
                        assets.read_bytes(ref, expected_sha256=meta["sha256"])
                finally:
                    disk_path.write_bytes(orig)

                # Verify _dependencies refuses missing upstream named output cleanly
                with self.assertRaises(DependencyUnmet):
                    v6_jobs._dependencies(
                        db,
                        {"run_id": rid, "node_id": "gxn_consumer"},
                        {
                            "depends_on": [],
                            "inputs": [ref],
                            "input_ports": [{"index": 0, "output": "msa/NONEXISTENT.a3m"}],
                        },
                    )

    def test_04_multichain_expansion_and_template_mapping(self):
        search_mod, s1 = load_script_copy(AF3_SCRIPTS / "af3_search.py")
        fold_mod, s2 = load_script_copy(AF3_SCRIPTS / "af3_fold.py")
        self.addCleanup(shutil.rmtree, s1, True)
        self.addCleanup(shutil.rmtree, s2, True)

        hetero_and_homo = {
            "dialect": "alphafold3", "version": 4, "name": "multi-chain", "modelSeeds": [1],
            "sequences": [
                {"protein": {
                    "id": ["A", "B"],
                    "sequence": GABARAP_SEQUENCE,
                    "unpairedMsa": f">q\n{GABARAP_SEQUENCE}\n",
                    "pairedMsa": "",
                    "templates": [{"mmcif": "data_7ZKR\n_entry.id 7ZKR\n"}],
                }},
                {"protein": {
                    "id": "C",
                    "sequence": "MKTAYIAKQRQISFVKSHFSRQ",
                    "unpairedMsa": ">c\nMKTAYIAKQRQISFVKSHFSRQ\n",
                    "pairedMsa": "",
                    "templates": [{"mmcif": "data_1QYS\n_entry.id 1QYS\n"}],
                }},
            ],
        }
        self.assertEqual(search_mod.chain_count(hetero_and_homo), 3)
        self.assertEqual(search_mod.template_ids_of(hetero_and_homo["sequences"][0]["protein"]["templates"]), ["7ZKR"])
        self.assertEqual(search_mod.template_ids_of(hetero_and_homo["sequences"][1]["protein"]["templates"]), ["1QYS"])
        rows = fold_mod.chain_features(hetero_and_homo)
        self.assertEqual([r["id"] for r in rows], ["A", "B", "C"])
        self.assertEqual(rows[0]["unpaired_msa_sha256"], rows[1]["unpaired_msa_sha256"])
        self.assertNotEqual(rows[0]["unpaired_msa_sha256"], rows[2]["unpaired_msa_sha256"])
        self.assertEqual(fold_mod.validate_request_msas(hetero_and_homo), [])


class Wave1MsaChainLiveTests(unittest.TestCase):
    maxDiff = None

    @unittest.skipUnless(SITE_ROOT, "Set GX_ASH_PROJ_ROOT so station mounts and GPU resolve")
    def test_05_live_same_run_msa_to_af3_and_protenix_plus_successor(self):
        """Main Wave 1 1A deliverable:
        - ONE normal Goal (default_site, no capability_collections)
        - ONE run_id
        - 1 physical CPU af3-msa-template-search@1 Job (own_peak_mib == 0)
        - 2 physical GPU fold Jobs (af3-fold@1 reading data.json, protenix-v2-fold-msa@1 reading msa/A.a3m)
        - Proven identical chain-A alignment bytes, real published .cif structures, zero downloads/re-search
        - Plus cross-Goal successor.parent_outputs extension reusing search outputs with 0 new search Jobs.
        """
        from acceptance.science_capabilities.recipe_reuse import lead
        from gx_core.artifacts import ArtifactService
        from gx_core.native_release import native_state
        from gx_core.p0 import (
            capability_views, manifest, research_report, successor, v62_outputs, v6_goal, v6_jobs,
        )
        from gx_core.persistence import store

        keep_dir = os.environ.get("GX_WAVE1_MSA_WORK")
        if keep_dir:
            work = Path(keep_dir)
            work.mkdir(parents=True, exist_ok=True)
            cleanup = None
        else:
            td = tempfile.TemporaryDirectory(prefix="gx-w1-1a-")
            work = Path(td.name)
            cleanup = td
        if cleanup is not None:
            self.addCleanup(cleanup.cleanup)

        state = work / "state"
        af3_req = write_af3_request(work / "gabarap_af3_request.json", "gabarap-7zkr-a", GABARAP_SEQUENCE, "A")
        ptx_req = write_protenix_request(work / "gabarap_protenix_request.json", "gabarap-7zkr-a", GABARAP_SEQUENCE)

        # Register Protenix GPU environment on this deployment state
        reg_out = cli(ROOT, "science-env", "register", "--state", str(state), "--env-id", "gx-protenix")
        self.assertIn("HEALTHY", str(reg_out), reg_out)

        # Ordinary Goal (NO plugins, NO capabilities, NO capability_collections -> walks science_site_access.json!)
        grant = work / "grant.json"
        grant.write_text(json.dumps({
            "project": "wave1-msa-to-af3-protenix",
            "research_effort": "deep",
            "research_modules": [],
            "run_budget": {
                "job_submissions": 10,
                "cpu_seconds": 36000,
                "worker_tasks": 12,
                "api_calls": 24,
                "tokens": 1000000,
                "gpu_jobs": 4,
                "gpu_minutes": 90,
            },
            "input_files": [
                {"role": "request", "path": str(af3_req)},
                {"role": "protenix_request", "path": str(ptx_req)},
            ],
        }, indent=2))
        question = (
            "Search the 9 local AlphaFold 3 databases once on CPU for GABARAP (7ZKR chain A), "
            "then fold the same searched alignment with both AlphaFold 3 and Protenix v2 in one Run."
        )
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from gx_core.p0 import cli as p0_cli

        buf = io.StringIO()
        with patch.object(p0_cli, "run_until_stopped", side_effect=lambda db, _, rid, timeout: p0_cli.snapshot(db, rid)), \
                redirect_stdout(buf):
            rc = p0_cli.main([
                "research", "--state", str(state), "--run-key", "wave1-1a-gabarap",
                "--goal-config", str(grant), "--goal", question,
            ])
        self.assertEqual(rc, 0, buf.getvalue())
        started = json.loads(buf.getvalue())
        parent_run_id = started["run_id"]

        def wait_for_nodes(db, rid: str, node_ids: list[str], deadline_s: int = 3600) -> dict[str, dict]:
            deadline = time.monotonic() + deadline_s
            while True:
                v6_jobs.advance(db, rid)
                rows = {
                    r["node_id"]: dict(r)
                    for r in db.execute(
                        "SELECT node_id, status, job_id, result_ref, json_extract(spec_json,'$.capability') AS cap "
                        "FROM v6_nodes WHERE run_id=?",
                        (rid,),
                    ).fetchall()
                }
                if all(nid in rows and rows[nid]["status"] in v6_jobs.NODE_TERMINAL for nid in node_ids):
                    return rows
                if time.monotonic() >= deadline:
                    raise AssertionError(f"Timeout waiting for {node_ids}: {rows}")
                time.sleep(1.0)

        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (parent_run_id,)).fetchone()[0])
            options = capability_views.goal_options(run_inputs["inputs"])
            for req_method in ("af3-msa-template-search@1", "af3-fold@1", "protenix-v2-fold-msa@1"):
                self.assertIn(req_method, options, f"Ordinary Goal failed to discover {req_method}")
            self.assertEqual(capability_views.current(db, parent_run_id)["active"], {})

            # Match initial materials by role
            by_role = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
            af3_req_ref = by_role["request"]
            ptx_req_ref = by_role["protenix_request"]

            v6_goal.ensure_task(db, parent_run_id)
            call = lead(db, parent_run_id, state)

            # Opening catalog overview freezes PI method scope so Lead can select from discovered default_site methods
            overview = call("gx_query_catalog", {"kind": "all", "pi_method_scope": []})
            self.assertIn("items", overview)

            # Activate the 3 discovered methods through Lead gx_select_capability
            rev = 0
            selected_receipts = {}
            for m in ("af3-msa-template-search@1", "af3-fold@1", "protenix-v2-fold-msa@1"):
                sel = call("gx_select_capability", {"method": m, "action": "enable", "revision": rev})
                rev = sel["revision"]
                selected_receipts[m] = sel

            # Step 1: Submit search node + AF3 fold (pre-wired to static file output data.json via input_ports)
            branch_op = {
                "op": "open_branch",
                "branch": "local:msa-orthogonal-fold",
                "hypothesis": "One CPU 9-DB MSA search feeds both AlphaFold 3 and Protenix v2 in one Run.",
                "alternative": "Either consumer drops the alignment or fails to consume the named output.",
                "method_family": "Orthogonal MSA-guided structure prediction",
                "discriminating_observation": "Both models report matching chain-A MSA depth and publish coordinates.",
                "stop_condition": "All 3 Jobs succeed and publish verified coordinates and provenance.",
                "budget_limits": {
                    "job_submissions": 3,
                    "cpu_seconds": 30000,
                    "gpu_jobs": 2,
                    "gpu_minutes": 60,
                },
            }
            search_node = {
                "op": "add_node",
                "node": "local:msa-search",
                "branch": "local:msa-orthogonal-fold",
                "capability": "af3-msa-template-search@1",
                "inputs": [af3_req_ref],
                "parameters": {"max_template_date": "2021-09-30", "threads": 8, "templates": "true"},
                "depends_on": [],
                "question": "Search the 9 local AlphaFold 3 databases on CPU for GABARAP chain A.",
            }
            af3_node = {
                "op": "add_node",
                "node": "local:af3-fold",
                "branch": "local:msa-orthogonal-fold",
                "capability": "af3-fold@1",
                "inputs": ["local:msa-search"],
                "input_ports": [{"index": 0, "output": "data.json"}],
                "parameters": {"seed": 1, "diffusion_samples": 1, "recycles": 10, "buckets": "256,512,768,1024"},
                "depends_on": ["local:msa-search"],
                "question": "Fold GABARAP with AlphaFold 3 using data.json from local:msa-search.",
            }
            dec1 = call("gx_decide_revision", {
                "decision": {
                    "ops": [branch_op, search_node, af3_node],
                    "rationale": "Run 1 CPU MSA search and pre-wire AF3 fold to its named data.json output.",
                }
            })
            branch_id = dec1["aliases"]["local:msa-orthogonal-fold"]
            nid_search = dec1["aliases"]["local:msa-search"]
            nid_af3 = dec1["aliases"]["local:af3-fold"]

            # Wait for search to complete, inspect its published per-chain dir output msa/A.a3m,
            # then dispatch Protenix v2 binding that exact published msa/A.a3m artifact_ref!
            settled_s = wait_for_nodes(db, parent_run_id, [nid_search], deadline_s=3000)
            self.assertEqual(settled_s[nid_search]["status"], "SUCCEEDED", settled_s)
            search_jid = settled_s[nid_search]["job_id"]
            pub_search = {o["output_name"]: o for o in v62_outputs.published_outputs(db, parent_run_id, search_jid)}
            self.assertIn("msa/A.a3m", pub_search, f"msa/A.a3m not published: {sorted(pub_search)}")
            self.assertIn("data.json", pub_search, f"data.json not published: {sorted(pub_search)}")

            v6_goal.ensure_task(db, parent_run_id)
            call2 = lead(db, parent_run_id, state)
            ptx_node = {
                "op": "add_node",
                "node": "local:protenix-fold",
                "branch": branch_id,
                "capability": "protenix-v2-fold-msa@1",
                "inputs": [ptx_req_ref, pub_search["msa/A.a3m"]["artifact_ref"]],
                "parameters": {
                    "seeds": "101", "cycle": 4, "step": 20, "samples": 1,
                    "use_msa": "true", "use_rna_msa": "false", "use_template": "false",
                },
                "depends_on": [nid_search],
                "question": "Fold GABARAP with Protenix v2 using published msa/A.a3m from local:msa-search.",
            }
            dec2 = call2("gx_decide_revision", {
                "decision": {
                    "ops": [ptx_node],
                    "rationale": "Feed the exact published per-chain msa/A.a3m artifact from local:msa-search to Protenix v2.",
                }
            })
            nid_ptx = dec2["aliases"]["local:protenix-fold"]

            settled = wait_for_nodes(db, parent_run_id, [nid_search, nid_af3, nid_ptx], deadline_s=3600)
            for label, nid in (("search", nid_search), ("af3", nid_af3), ("protenix", nid_ptx)):
                row = settled[nid]
                self.assertEqual(row["status"], "SUCCEEDED", f"{label} did not succeed: {row}")
                self.assertTrue(row["job_id"], row)

            # Assert EXACT physical job count in parent Run = 3 (1 search + 2 folds)
            all_jobs = [dict(r) for r in db.execute("SELECT job_id, status FROM jobs WHERE run_id=?", (parent_run_id,)).fetchall()]
            self.assertEqual(len(all_jobs), 3, all_jobs)

            assets = ArtifactService(db)
            search_jid = settled[nid_search]["job_id"]
            af3_jid = settled[nid_af3]["job_id"]
            ptx_jid = settled[nid_ptx]["job_id"]

            search_proof = manifest.read_manifest(db, search_jid)
            af3_proof = manifest.read_manifest(db, af3_jid)
            ptx_proof = manifest.read_manifest(db, ptx_jid)

            search_outs = {o["output_name"]: o for o in search_proof["completion"]["outputs"]}
            af3_outs = {o["output_name"]: o for o in af3_proof["completion"]["outputs"]}
            ptx_outs = {o["output_name"]: o for o in ptx_proof["completion"]["outputs"]}

            # 1) Search assertions
            self.assertTrue({"search.json", "data.json", "unpaired_msa.a3m", "msa/A.a3m"} <= set(search_outs), search_outs.keys())
            search_doc = json.loads(assets.read_bytes(search_outs["search.json"]["artifact_ref"], expected_sha256=search_outs["search.json"]["sha256"]))
            self.assertEqual(search_doc["device"]["jax_platforms"], "cpu")
            self.assertEqual(search_doc["device"]["own_peak_mib"], 0, search_doc["device"])
            self.assertEqual(search_doc["problems"], [])
            chain_a = search_doc["chains"][0]
            self.assertEqual(chain_a["id"], "A")
            self.assertGreater(chain_a["unpaired_msa_depth"], 100)
            self.assertGreater(chain_a["template_count"], 0)
            self.assertEqual(search_outs["msa/A.a3m"]["sha256"], search_outs["unpaired_msa.a3m"]["sha256"])
            self.assertEqual(chain_a["unpaired_msa_sha256"], search_outs["msa/A.a3m"]["sha256"])

            # 2) AF3 fold assertions: consumed search's exact data.json, matching MSA content SHA, published structures/*.cif
            af3_in_refs = {i["role"]: i for i in af3_proof["admission"]["inputs"]}
            self.assertEqual(af3_in_refs["request"]["artifact_ref"], search_outs["data.json"]["artifact_ref"])
            self.assertEqual(af3_in_refs["request"]["sha256"], search_outs["data.json"]["sha256"])
            af3_doc = json.loads(assets.read_bytes(af3_outs["inference.json"]["artifact_ref"], expected_sha256=af3_outs["inference.json"]["sha256"]))
            self.assertNotEqual(af3_doc["msa"], "empty")
            self.assertEqual(af3_doc["denominators"]["total_unpaired_msa_depth"], chain_a["unpaired_msa_depth"])
            self.assertEqual(af3_doc["chains_supplied"][0]["unpaired_msa_sha256"], chain_a["unpaired_msa_sha256"])
            self.assertEqual(af3_doc["output_terms"], "TERMS_OF_USE.md")
            af3_struct_outs = [k for k in af3_outs if k.startswith("structures/") and k.endswith(".cif")]
            self.assertTrue(af3_struct_outs, f"AF3 published no structures/*.cif: {sorted(af3_outs)}")
            self.assertIn("TERMS_OF_USE.md", af3_outs)
            af3_peak = ((af3_proof["completion"].get("measured") or {}).get("gpu") or {}).get("peak_delta_mib")
            if af3_peak is not None:
                self.assertLessEqual(int(af3_peak), 16384)

            # 3) Protenix fold assertions: consumed search's exact msa/A.a3m, matching MSA content SHA, published structures/*.cif
            ptx_in_refs = {i["role"]: i for i in ptx_proof["admission"]["inputs"]}
            self.assertEqual(ptx_in_refs["msa_a3m"]["artifact_ref"], search_outs["msa/A.a3m"]["artifact_ref"])
            self.assertEqual(ptx_in_refs["msa_a3m"]["sha256"], search_outs["msa/A.a3m"]["sha256"])
            ptx_doc = json.loads(assets.read_bytes(ptx_outs["inference.json"]["artifact_ref"], expected_sha256=ptx_outs["inference.json"]["sha256"]))
            self.assertEqual(ptx_doc["msa"], "on")
            self.assertEqual(ptx_doc["offline"]["downloads_attempted"], 0)
            self.assertTrue(any(n > 1 for n in (ptx_doc.get("n_msa_reported") or [])), ptx_doc)
            self.assertEqual(ptx_doc["msa_supplied"][0]["a3m_sha256"], chain_a["unpaired_msa_sha256"])
            self.assertEqual(ptx_doc["msa_supplied"][0]["normalized_msa_sha256"], af3_doc["chains_supplied"][0]["unpaired_msa_sha256"])
            self.assertTrue(ptx_doc["msa_supplied"][0]["query_matches_request"])
            ptx_struct_outs = [k for k in ptx_outs if k.startswith("structures/") and k.endswith(".cif")]
            self.assertTrue(ptx_struct_outs, f"Protenix published no structures/*.cif: {sorted(ptx_outs)}")
            ptx_peak = ((ptx_proof["completion"].get("measured") or {}).get("gpu") or {}).get("peak_delta_mib")
            if ptx_peak is not None:
                self.assertLessEqual(int(ptx_peak), 8192)

            # 4) Close parent Run so search outputs are Lead-visible for successor.parent_outputs
            v6_goal.ensure_task(db, parent_run_id)
            call_close = lead(db, parent_run_id, state)
            ev_refs = [
                search_outs["search.json"]["artifact_ref"],
                af3_outs["inference.json"]["artifact_ref"],
                ptx_outs["inference.json"]["artifact_ref"],
            ]
            metric_refs = []
            for eref in ev_refs:
                call_close("gx_read_artifact", {"ref": eref})
                ep = call_close("gx_read_artifact", {"ref": eref, "endpoint_offset": 0})
                rows = ep.get("endpoint_rows") or []
                if rows:
                    metric_refs.append(f"{eref}#{rows[0]['key']}")
            close_decision = {
                "ops": [{
                    "op": "close_run",
                    "reason": "Single CPU 9-DB MSA search fed both AlphaFold 3 and Protenix v2 in one Run.",
                    "claim_refs": [],
                    "unresolved": ["Multi-chain deep per-chain alignment memory remains outside this monomer receipt."],
                }],
                "evidence_refs": ev_refs,
                "rationale": "All 3 Jobs succeeded with identical chain-A MSA digest and published structures.",
            }
            if metric_refs:
                close_decision["metric_refs"] = metric_refs
            close_dec = call_close("gx_decide_revision", {"decision": close_decision})
            v6_jobs.advance(db, parent_run_id)
            sealed_close = research_report.completed_close(db, parent_run_id)
            self.assertIsNotNone(sealed_close, "Parent Run did not seal cleanly for successor reuse")

            # 5) Cross-Goal extension via conversation.send + conversation_delivery.start_successor (0 new search Jobs!)
            from gx_core.domain import ids as gx_ids
            from gx_core.p0 import conversation, conversation_delivery

            pin_data = {
                "job_id": search_jid,
                "output_name": "data.json",
                "artifact_ref": search_outs["data.json"]["artifact_ref"],
                "sha256": search_outs["data.json"]["sha256"],
                "role": "af3_data",
            }
            pin_a3m = {
                "job_id": search_jid,
                "output_name": "msa/A.a3m",
                "artifact_ref": search_outs["msa/A.a3m"]["artifact_ref"],
                "sha256": search_outs["msa/A.a3m"]["sha256"],
                "role": "msa_a3m",
            }
            succ_text = (
                "Reuse the parent Run's searched GABARAP alignment in a successor Goal "
                "with Protenix v2 (seed 202) and 0 new search Jobs."
            )
            succ_msg = gx_ids.new_id("request")
            conversation.send(
                db, parent_run_id, succ_text, succ_msg,
                successor={
                    "parent_outputs": [pin_data, pin_a3m],
                    "parent_material_refs": [ptx_req_ref],
                    "parent_method_options": ["protenix-v2-fold-msa@1"],
                },
            )
            recorded_opts = json.loads(db.execute(
                "SELECT successor_json FROM p0_conversation_messages WHERE message_id=?",
                (succ_msg,),
            ).fetchone()[0])
            succ_res = conversation_delivery.start_successor(
                db, state, parent_run_id, succ_msg, succ_text, recorded_opts, native_owner=True,
            )
            child_run_id = succ_res["run_id"]
            child_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (child_run_id,)).fetchone()[0])
            child_by_role = {f["role"]: f for f in child_inputs["files"]}
            self.assertIn("msa_a3m", child_by_role)
            self.assertIn("af3_data", child_by_role)
            sel_by_role = {
                m["role"]: m
                for m in child_inputs["inputs"]["p0_spec"]["predecessor"]["selected_materials"]
            }
            self.assertEqual(sel_by_role["msa_a3m"]["source_output"]["run_id"], parent_run_id)
            self.assertEqual(sel_by_role["msa_a3m"]["source_output"]["job_id"], search_jid)
            self.assertEqual(sel_by_role["msa_a3m"]["source_output"]["output_name"], "msa/A.a3m")
            self.assertEqual(sel_by_role["msa_a3m"]["source_output"]["sha256"], search_outs["msa/A.a3m"]["sha256"])
            last_child_ev = db.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (child_run_id,)).fetchone()[0]
            transferred = successor.transferred_output(db, child_run_id, child_by_role["msa_a3m"]["artifact_ref"], last_child_ev)
            self.assertEqual(transferred["job_id"], search_jid)
            self.assertEqual(transferred["output_name"], "msa/A.a3m")
            self.assertEqual(transferred["sha256"], search_outs["msa/A.a3m"]["sha256"])

            v6_goal.ensure_task(db, child_run_id)
            call_child = lead(db, child_run_id, state)
            call_child("gx_query_catalog", {"kind": "all", "pi_method_scope": []})
            child_sel = call_child("gx_select_capability", {"method": "protenix-v2-fold-msa@1", "action": "enable", "revision": 0})
            self.assertEqual(child_sel["revision"], 1)
            child_dec = call_child("gx_decide_revision", {
                "decision": {
                    "ops": [
                        {
                            "op": "open_branch",
                            "branch": "local:successor-protenix",
                            "hypothesis": "Successor Goal reuses parent MSA with 0 new search Jobs.",
                            "alternative": "Lineage or bytes fail validation.",
                            "method_family": "Successor MSA reuse",
                            "discriminating_observation": "Protenix succeeds on imported msa/A.a3m with 0 new search Jobs.",
                            "stop_condition": "Successor fold succeeds.",
                            "budget_limits": {"job_submissions": 1, "cpu_seconds": 10000, "gpu_jobs": 1, "gpu_minutes": 30},
                        },
                        {
                            "op": "add_node",
                            "node": "local:succ-ptx",
                            "branch": "local:successor-protenix",
                            "capability": "protenix-v2-fold-msa@1",
                            "inputs": [child_by_role["protenix_request"]["artifact_ref"], child_by_role["msa_a3m"]["artifact_ref"]],
                            "parameters": {
                                "seeds": "202", "cycle": 4, "step": 20, "samples": 1,
                                "use_msa": "true", "use_rna_msa": "false", "use_template": "false",
                            },
                            "depends_on": [],
                            "question": "Fold imported parent MSA with Protenix v2 at seed 202.",
                        },
                    ],
                    "rationale": "Verify cross-Goal successor.parent_outputs reuse with 0 new search Jobs.",
                }
            })
            nid_succ = child_dec["aliases"]["local:succ-ptx"]
            succ_settled = wait_for_nodes(db, child_run_id, [nid_succ], deadline_s=1800)
            self.assertEqual(succ_settled[nid_succ]["status"], "SUCCEEDED", succ_settled)
            child_jobs = [dict(r) for r in db.execute("SELECT job_id, status FROM jobs WHERE run_id=?", (child_run_id,)).fetchall()]
            self.assertEqual(len(child_jobs), 1, child_jobs)
            succ_proof = manifest.read_manifest(db, succ_settled[nid_succ]["job_id"])
            succ_outs = {o["output_name"]: o for o in succ_proof["completion"]["outputs"]}
            succ_doc = json.loads(assets.read_bytes(succ_outs["inference.json"]["artifact_ref"], expected_sha256=succ_outs["inference.json"]["sha256"]))
            self.assertEqual(succ_doc["msa_supplied"][0]["a3m_sha256"], search_outs["msa/A.a3m"]["sha256"])
            self.assertTrue(any(n > 1 for n in (succ_doc.get("n_msa_reported") or [])), succ_doc)

            receipt_out = os.environ.get("GX_WAVE1_MSA_RECEIPT")
            if receipt_out:
                Path(receipt_out).parent.mkdir(parents=True, exist_ok=True)
                Path(receipt_out).write_text(json.dumps({
                    "parent_run_id": parent_run_id,
                    "parent_job_count": len(all_jobs),
                    "search_job_id": search_jid,
                    "af3_job_id": af3_jid,
                    "protenix_job_id": ptx_jid,
                    "search_record": search_doc,
                    "search_outputs": search_outs,
                    "search_measured": search_proof["completion"].get("measured"),
                    "af3_record": af3_doc,
                    "af3_outputs": af3_outs,
                    "af3_measured": af3_proof["completion"].get("measured"),
                    "protenix_record": ptx_doc,
                    "protenix_outputs": ptx_outs,
                    "protenix_measured": ptx_proof["completion"].get("measured"),
                    "same_alignment_sha256": {
                        "search_chain_a_unpaired_msa_sha256": chain_a["unpaired_msa_sha256"],
                        "search_msa_a_a3m_sha256": search_outs["msa/A.a3m"]["sha256"],
                        "search_data_json_sha256": search_outs["data.json"]["sha256"],
                        "af3_chain_a_unpaired_msa_sha256": af3_doc["chains_supplied"][0]["unpaired_msa_sha256"],
                        "protenix_a3m_sha256": ptx_doc["msa_supplied"][0]["a3m_sha256"],
                    },
                    "successor_run_id": child_run_id,
                    "successor_job_count": len(child_jobs),
                    "successor_new_search_jobs": 0,
                    "successor_protenix_job_id": succ_settled[nid_succ]["job_id"],
                    "successor_source_output": sel_by_role["msa_a3m"]["source_output"],
                    "successor_protenix_record": succ_doc,
                }, indent=2, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    unittest.main(verbosity=2)
