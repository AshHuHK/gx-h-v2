"""Wave 1 Batch 1C acceptance: Full 14-Job yeast trehalase (Nth1/P32356) reaction-to-five-model
workflow from a fresh ordinary Goal (default_site discovery) + explicit collection discovery +
same-run-key reopen (+0 Job / +0 Turn).
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")
TRE_LIVE = ROOT / "acceptance/science_plugins/trehalase_design/live"

EXPECTED_14_LOGICAL_JOBS = [
    ("n01_horizyn", "horizyn1-author-search@1"),
    ("n02_shortlist", "glycosidase-yeast-shortlist@1"),
    ("n03_ezhit", "enzyme-ezhit@1"),
    ("n04_thermal", "enzyme-thermal-evidence@1"),
    ("n05_parent", "trehalase-parent-prepare@1"),
    ("n06_propose", "trehalase-variant-proposal@1"),
    ("n07_assay", "trehalase-assay-materials@1"),
    ("n08_sampnn", "sa-mpnn-stability@2"),
    ("n09_thermompnn", "thermompnn-stability@2"),
    ("n10_catapro", "catapro-activity@2"),
    ("n11_catpred", "catpred-activity@2"),
    ("n12_dltkcat", "dltkcat-activity@2"),
    ("n13_stab_compare", "glycosidase-stability-compare@2"),
    ("n14_act_review", "glycosidase-activity-review@2"),
]

REQUIRED_ENVS = [
    "enzyme-ezhit-cpu",
    "enzyme-horizyn-cpu",
    "ligandmpnn",
    "glycosidase-sa-mpnn",
    "glycosidase-thermompnn",
    "glycosidase-catapro",
    "glycosidase-catpred",
]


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


class Wave1Trehalase14JobTests(unittest.TestCase):
    maxDiff = None

    def test_01_dual_path_discovery_default_site_and_trehalase_collections(self):
        from gx_core.p0 import capability_views, harness_policy

        needed = {m for _, m in EXPECTED_14_LOGICAL_JOBS}
        default_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
        })
        default_by_method = {row["method"]: row for row in default_scope["capability_options"]}
        self.assertTrue(needed <= set(default_by_method),
                        f"Missing from default_site: {sorted(needed - set(default_by_method))}")

        explicit_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
            "capability_collections": ["enzyme_mining", "enzyme_stability", "enzyme_activity", "trehalase_design"],
        })
        explicit_by_method = {row["method"]: row for row in explicit_scope["capability_options"]}
        self.assertTrue(needed <= set(explicit_by_method),
                        f"Missing from explicit collections: {sorted(needed - set(explicit_by_method))}")
        for m in needed:
            self.assertEqual(default_by_method[m]["provider"], explicit_by_method[m]["provider"])
            self.assertEqual(default_by_method[m]["digest"], explicit_by_method[m]["digest"])
            self.assertEqual(default_by_method[m]["provider_digest"], explicit_by_method[m]["provider_digest"])

    @unittest.skipUnless(SITE_ROOT, "Set GX_ASH_PROJ_ROOT so station enzyme assets resolve")
    def test_02_full_14_job_trehalase_workflow_from_ordinary_goal(self):
        from acceptance.science_capabilities.recipe_reuse import lead
        from gx_core.artifacts import ArtifactService
        from gx_core.native_release import native_state
        from gx_core.p0 import capability_views, manifest, v6_goal, v6_jobs
        from gx_core.persistence import store

        keep_dir = os.environ.get("GX_WAVE1_TREHALASE_WORK")
        if keep_dir:
            work = Path(keep_dir)
            work.mkdir(parents=True, exist_ok=True)
            cleanup = None
        else:
            td = tempfile.TemporaryDirectory(prefix="gx-w1-1c-")
            work = Path(td.name)
            cleanup = td
        if cleanup is not None:
            self.addCleanup(cleanup.cleanup)

        state = work / "state"
        for env_id in REQUIRED_ENVS:
            out = cli(ROOT, "science-env", "register", "--state", str(state), "--env-id", env_id)
            self.assertIn("HEALTHY", str(out), (env_id, out))

        query_path = TRE_LIVE / "query.json"
        cond_path = TRE_LIVE / "conditions.json"
        grant = work / "grant.json"
        # Ordinary Goal: NO capability_collections, NO plugins, NO capabilities -> default_site discovery!
        grant.write_text(json.dumps({
            "project": "wave1-trehalase-14job",
            "research_effort": "deep",
            "evidence_policy": "gx.evidence/6.2.4",
            "research_modules": [],
            "run_budget": {
                "job_submissions": 24,
                "cpu_seconds": 36000,
                "worker_tasks": 24,
                "api_calls": 40,
                "tokens": 1000000,
                "gpu_jobs": 0,
                "gpu_minutes": 0,
            },
            "input_files": [
                {"role": "query", "path": str(query_path)},
                {"role": "conditions", "path": str(cond_path)},
            ],
        }, indent=2))
        question = (
            "From alpha,alpha-trehalose hydrolysis (RHEA:32676), identify a neutral soluble S. cerevisiae S288C "
            "parent enzyme, propose variants, and evaluate them across SA-MPNN, ThermoMPNN, CataPro, CatPred, "
            "and DLTKcat for 60 C / pH 7 / 30 min retention."
        )
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from gx_core.p0 import cli as p0_cli

        def admit_research():
            buf = io.StringIO()
            with patch.object(p0_cli, "run_until_stopped", side_effect=lambda db, _, rid, timeout: p0_cli.snapshot(db, rid)), \
                    redirect_stdout(buf):
                rc = p0_cli.main([
                    "research", "--state", str(state), "--run-key", "wave1-1c-trehalase",
                    "--goal-config", str(grant), "--goal", question,
                ])
            self.assertEqual(rc, 0, buf.getvalue())
            return json.loads(buf.getvalue())

        started = admit_research()
        rid = started["run_id"]

        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
            options = capability_views.goal_options(run_inputs["inputs"])
            for _, method in EXPECTED_14_LOGICAL_JOBS:
                self.assertIn(method, options, f"Ordinary Goal missing {method}")
            by_role = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
            q_ref, c_ref = by_role["query"], by_role["conditions"]

            v6_goal.ensure_task(db, rid)
            call = lead(db, rid, state)
            call("gx_query_catalog", {"kind": "all", "pi_method_scope": []})
            rev = 0
            for _, method in EXPECTED_14_LOGICAL_JOBS:
                sel = call("gx_select_capability", {"method": method, "action": "enable", "revision": rev})
                rev = sel["revision"]

            from gx_core.p0 import v62_outputs

            def run_wave(wave_ops: list[dict], rationale: str, expect_keys: list[str], existing_branch: str | None = None, existing_call=None):
                if existing_call is not None:
                    wcall = existing_call
                else:
                    v6_goal.ensure_task(db, rid)
                    wcall = lead(db, rid, state)
                wdec = wcall("gx_decide_revision", {"decision": {"ops": wave_ops, "rationale": rationale}})
                b_id = existing_branch or wdec["aliases"]["local:trehalase-14job"]
                nids = {k: wdec["aliases"][f"local:{k}"] for k in expect_keys}
                deadline = time.monotonic() + 1800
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
                    if all(rows[nid]["status"] in v6_jobs.NODE_TERMINAL for nid in nids.values()):
                        break
                    if time.monotonic() >= deadline:
                        raise AssertionError(f"Timeout waiting for wave {expect_keys}: {rows}")
                    time.sleep(0.5)
                out = {}
                for k, nid in nids.items():
                    row = rows[nid]
                    self.assertEqual(row["status"], "SUCCEEDED", (k, row))
                    proof = manifest.read_manifest(db, row["job_id"])
                    pub = {o["output_name"]: o for o in v62_outputs.published_outputs(db, rid, row["job_id"])}
                    outs = {o["output_name"]: o for o in proof["completion"]["outputs"]}
                    out[k] = {
                        "logical_key": k,
                        "node_id": nid,
                        "job_id": row["job_id"],
                        "method": row["cap"],
                        "status": row["status"],
                        "inputs": proof["admission"]["inputs"],
                        "outputs": outs,
                        "published": pub,
                    }
                return b_id, out

            branch_op = {
                "op": "open_branch",
                "branch": "local:trehalase-14job",
                "hypothesis": "Reaction-led mining selects S288C Nth1 (P32356) and evaluates 6 variants across 5 models.",
                "alternative": "Upstream handoff fails or variants fail the strict joint model threshold.",
                "method_family": "Reaction-to-five-model enzyme engineering",
                "discriminating_observation": "All 14 Jobs succeed on identical parent/panel/structure/assay hashes.",
                "stop_condition": "All 14 Jobs complete and review report is published.",
                "budget_limits": {"job_submissions": 14, "cpu_seconds": 36000, "gpu_jobs": 0, "gpu_minutes": 0},
            }

            job_map = {}
            # Wave 1: n01_horizyn
            bid, w1 = run_wave([
                branch_op,
                {"op": "add_node", "branch": "local:trehalase-14job", "node": "local:n01_horizyn",
                 "capability": "horizyn1-author-search@1", "inputs": [q_ref], "parameters": {}, "depends_on": [],
                 "question": "Rank author protein pool for RHEA:32676."},
            ], "Wave 1: Horizyn author search.", ["n01_horizyn"], existing_call=call)
            job_map.update(w1)

            # Wave 2: n02_shortlist (distinct published artifact_refs: ranked.tsv + report.json)
            _, w2 = run_wave([
                {"op": "add_node", "branch": bid, "node": "local:n02_shortlist",
                 "capability": "glycosidase-yeast-shortlist@1",
                 "inputs": [
                     job_map["n01_horizyn"]["published"]["ranked.tsv"]["artifact_ref"],
                     job_map["n01_horizyn"]["published"]["report.json"]["artifact_ref"],
                 ],
                 "parameters": {}, "depends_on": [job_map["n01_horizyn"]["node_id"]],
                 "question": "Shortlist top-3 exact S288C matches."},
            ], "Wave 2: S288C shortlist.", ["n02_shortlist"], bid)
            job_map.update(w2)

            # Wave 3: n03_ezhit
            _, w3 = run_wave([
                {"op": "add_node", "branch": bid, "node": "local:n03_ezhit",
                 "capability": "enzyme-ezhit@1",
                 "inputs": [job_map["n02_shortlist"]["published"]["query.json"]["artifact_ref"]],
                 "parameters": {}, "depends_on": [job_map["n02_shortlist"]["node_id"]],
                 "question": "Rerank S288C shortlist with EzHit."},
            ], "Wave 3: EzHit rerank.", ["n03_ezhit"], bid)
            job_map.update(w3)

            # Wave 4: n04_thermal
            _, w4 = run_wave([
                {"op": "add_node", "branch": bid, "node": "local:n04_thermal",
                 "capability": "enzyme-thermal-evidence@1",
                 "inputs": [job_map["n03_ezhit"]["published"]["report.json"]["artifact_ref"], c_ref],
                 "parameters": {}, "depends_on": [job_map["n03_ezhit"]["node_id"]],
                 "question": "Retrieve thermal evidence for top-3 S288C candidates."},
            ], "Wave 4: Thermal evidence.", ["n04_thermal"], bid)
            job_map.update(w4)

            # Wave 5: n05_parent
            _, w5 = run_wave([
                {"op": "add_node", "branch": bid, "node": "local:n05_parent",
                 "capability": "trehalase-parent-prepare@1",
                 "inputs": [
                     job_map["n02_shortlist"]["published"]["report.json"]["artifact_ref"],
                     job_map["n03_ezhit"]["published"]["report.json"]["artifact_ref"],
                     job_map["n04_thermal"]["published"]["report.json"]["artifact_ref"],
                     c_ref,
                 ],
                 "parameters": {},
                 "depends_on": [job_map["n02_shortlist"]["node_id"], job_map["n03_ezhit"]["node_id"], job_map["n04_thermal"]["node_id"]],
                 "question": "Select neutral soluble S288C parent and emit mapped coordinates."},
            ], "Wave 5: Parent preparation.", ["n05_parent"], bid)
            job_map.update(w5)

            # Wave 6: n06_propose (distinct published artifact_refs: parent.json + structure.pdb)
            parent_ref = job_map["n05_parent"]["published"]["parent.json"]["artifact_ref"]
            struct_ref = job_map["n05_parent"]["published"]["structure.pdb"]["artifact_ref"]
            _, w6 = run_wave([
                {"op": "add_node", "branch": bid, "node": "local:n06_propose",
                 "capability": "trehalase-variant-proposal@1",
                 "inputs": [parent_ref, struct_ref],
                 "parameters": {}, "depends_on": [job_map["n05_parent"]["node_id"]],
                 "question": "Propose 6 single-point variants via homolog consensus and ProteinMPNN."},
            ], "Wave 6: Variant proposal.", ["n06_propose"], bid)
            job_map.update(w6)

            # Wave 7 (parallel): n07_assay + n08_sampnn + n09_thermompnn
            panel_ref = job_map["n06_propose"]["published"]["panel.json"]["artifact_ref"]
            _, w7 = run_wave([
                {"op": "add_node", "branch": bid, "node": "local:n07_assay",
                 "capability": "trehalase-assay-materials@1",
                 "inputs": [parent_ref, panel_ref],
                 "parameters": {}, "depends_on": [job_map["n05_parent"]["node_id"], job_map["n06_propose"]["node_id"]],
                 "question": "Build shared trehalose assay and empty measurement manifests."},
                {"op": "add_node", "branch": bid, "node": "local:n08_sampnn",
                 "capability": "sa-mpnn-stability@2",
                 "inputs": [panel_ref, struct_ref],
                 "parameters": {}, "depends_on": [job_map["n06_propose"]["node_id"], job_map["n05_parent"]["node_id"]],
                 "question": "Score folding ddG with SA-MPNN."},
                {"op": "add_node", "branch": bid, "node": "local:n09_thermompnn",
                 "capability": "thermompnn-stability@2",
                 "inputs": [panel_ref, struct_ref],
                 "parameters": {}, "depends_on": [job_map["n06_propose"]["node_id"], job_map["n05_parent"]["node_id"]],
                 "question": "Score folding ddG with ThermoMPNN."},
            ], "Wave 7: Assay materials + paired folding stability models.", ["n07_assay", "n08_sampnn", "n09_thermompnn"], bid)
            job_map.update(w7)

            # Wave 8 (parallel): n10_catapro + n11_catpred + n12_dltkcat + n13_stab_compare
            assay_ref = job_map["n07_assay"]["published"]["assay.json"]["artifact_ref"]
            stab_meas_ref = job_map["n07_assay"]["published"]["stability-measurements.json"]["artifact_ref"]
            act_meas_ref = job_map["n07_assay"]["published"]["activity-measurements.json"]["artifact_ref"]
            _, w8 = run_wave([
                {"op": "add_node", "branch": bid, "node": "local:n10_catapro",
                 "capability": "catapro-activity@2",
                 "inputs": [panel_ref, assay_ref],
                 "parameters": {}, "depends_on": [job_map["n06_propose"]["node_id"], job_map["n07_assay"]["node_id"]],
                 "question": "Predict kcat and kcat/Km with CataPro."},
                {"op": "add_node", "branch": bid, "node": "local:n11_catpred",
                 "capability": "catpred-activity@2",
                 "inputs": [panel_ref, assay_ref],
                 "parameters": {}, "depends_on": [job_map["n06_propose"]["node_id"], job_map["n07_assay"]["node_id"]],
                 "question": "Predict kcat and Km with CatPred."},
                {"op": "add_node", "branch": bid, "node": "local:n12_dltkcat",
                 "capability": "dltkcat-activity@2",
                 "inputs": [panel_ref, assay_ref],
                 "parameters": {}, "depends_on": [job_map["n06_propose"]["node_id"], job_map["n07_assay"]["node_id"]],
                 "question": "Predict temperature-aware kcat at 60 C with DLTKcat."},
                {"op": "add_node", "branch": bid, "node": "local:n13_stab_compare",
                 "capability": "glycosidase-stability-compare@2",
                 "inputs": [
                     job_map["n08_sampnn"]["published"]["report.json"]["artifact_ref"],
                     job_map["n09_thermompnn"]["published"]["report.json"]["artifact_ref"],
                     stab_meas_ref,
                 ],
                 "parameters": {},
                 "depends_on": [job_map["n08_sampnn"]["node_id"], job_map["n09_thermompnn"]["node_id"], job_map["n07_assay"]["node_id"]],
                 "question": "Compare SA-MPNN and ThermoMPNN rankings on unified numbering/units."},
            ], "Wave 8: Three kinetics models + stability compare.", ["n10_catapro", "n11_catpred", "n12_dltkcat", "n13_stab_compare"], bid)
            job_map.update(w8)

            # Wave 9: n14_act_review
            _, w9 = run_wave([
                {"op": "add_node", "branch": bid, "node": "local:n14_act_review",
                 "capability": "glycosidase-activity-review@2",
                 "inputs": [
                     job_map["n10_catapro"]["published"]["report.json"]["artifact_ref"],
                     job_map["n11_catpred"]["published"]["report.json"]["artifact_ref"],
                     job_map["n12_dltkcat"]["published"]["report.json"]["artifact_ref"],
                     job_map["n13_stab_compare"]["published"]["report.json"]["artifact_ref"],
                     act_meas_ref,
                 ],
                 "parameters": {},
                 "depends_on": [
                     job_map["n10_catapro"]["node_id"], job_map["n11_catpred"]["node_id"],
                     job_map["n12_dltkcat"]["node_id"], job_map["n13_stab_compare"]["node_id"],
                     job_map["n07_assay"]["node_id"],
                 ],
                 "question": "Combine all 5 model reports with explicit missing-measurement separation."},
            ], "Wave 9: Joint five-model activity review.", ["n14_act_review"], bid)
            job_map.update(w9)

            assets = ArtifactService(db)
            all_jobs = [dict(r) for r in db.execute("SELECT job_id, status FROM jobs WHERE run_id=?", (rid,)).fetchall()]
            self.assertEqual(len(all_jobs), 14, all_jobs)

            # Verify identical parent, panel, structure, assay digests as original prod-mw reference
            parent_doc = json.loads(assets.read_bytes(
                job_map["n05_parent"]["outputs"]["parent.json"]["artifact_ref"],
                expected_sha256=job_map["n05_parent"]["outputs"]["parent.json"]["sha256"],
            ))
            self.assertEqual(parent_doc["accession"], "P32356")
            panel_sha = job_map["n06_propose"]["outputs"]["panel.json"]["sha256"]
            struct_sha = job_map["n05_parent"]["outputs"]["structure.pdb"]["sha256"]
            assay_sha = job_map["n07_assay"]["outputs"]["assay.json"]["sha256"]
            self.assertEqual(panel_sha, "e1fbee54bad01c63c6f3bccaded908d3b5c7287347a87dccfca1fc33ca216949")
            self.assertEqual(struct_sha, "cb55430378a4ec529d2006965cd53e8afea6f3b4242abfeacb341290ce31fb00")
            self.assertEqual(assay_sha, "f6333eb22b18705879812ace43b202104efaf049370ff011b9293dd007e06d07")

            # Verify all 5 scoring models consumed the exact same panel + structure/assay hashes
            for stab_k in ("n08_sampnn", "n09_thermompnn"):
                in_by_role = {i["role"]: i["sha256"] for i in job_map[stab_k]["inputs"]}
                self.assertEqual(in_by_role["panel"], panel_sha)
                self.assertEqual(in_by_role["structure"], struct_sha)
            for act_k in ("n10_catapro", "n11_catpred", "n12_dltkcat"):
                in_by_role = {i["role"]: i["sha256"] for i in job_map[act_k]["inputs"]}
                self.assertEqual(in_by_role["panel"], panel_sha)
                self.assertEqual(in_by_role["assay"], assay_sha)

            # Verify combined review output matches original scientific observations (0/6 strict pass, 0 paired observed)
            review_out = job_map["n14_act_review"]["outputs"]["report.json"]
            review_doc = json.loads(assets.read_bytes(review_out["artifact_ref"], expected_sha256=review_out["sha256"]))
            self.assertEqual(len(review_doc["rows"]), 6)
            self.assertEqual({r["id"] for r in review_doc["rows"]}, {"R375K", "D508N", "A530D", "R610E", "K461E", "F388M"})
            self.assertEqual(sum(1 for r in review_doc["rows"] if r.get("combined_verdict") == "supported_for_followup"), 0)

            # Close Run and verify same-run-key reopen adds +0 jobs
            v6_goal.ensure_task(db, rid)
            call_close = lead(db, rid, state)
            call_close("gx_read_artifact", {"ref": review_out["artifact_ref"]})
            ep_page = call_close("gx_read_artifact", {"ref": review_out["artifact_ref"], "endpoint_offset": 0})
            metric_refs = [
                f"{review_out['artifact_ref']}#{row['key']}"
                for row in (ep_page.get("endpoint_rows") or [])[:1]
            ]
            close_decision = {
                "ops": [{
                    "op": "close_run",
                    "reason": "All 14 trehalase jobs succeeded on Nth1 (P32356); 0/6 passed strict joint model gate; 0/6 have paired 60C/30min experimental retention measurements.",
                    "claim_refs": [],
                    "unresolved": ["Experimental 60 C / pH 7 / 30 min residual activity for all 6 Nth1 variants remains unmeasured."],
                }],
                "evidence_refs": [review_out["artifact_ref"]],
                "rationale": "Complete 14-Job Wave 1C verification.",
            }
            if metric_refs:
                close_decision["metric_refs"] = metric_refs
            call_close("gx_decide_revision", {"decision": close_decision})
            v6_jobs.advance(db, rid)

        reopened = admit_research()
        self.assertEqual(reopened["run_id"], rid)
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            jobs_after = db.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0]
            self.assertEqual(jobs_after, 14)

            receipt_out = os.environ.get("GX_WAVE1_TREHALASE_RECEIPT")
            if receipt_out:
                Path(receipt_out).parent.mkdir(parents=True, exist_ok=True)
                Path(receipt_out).write_text(json.dumps({
                    "run_id": rid,
                    "logical_jobs_expected": 14,
                    "jobs_succeeded": len(all_jobs),
                    "retries": 0,
                    "reused": 0,
                    "skipped": 0,
                    "reopen_added_jobs": jobs_after - 14,
                    "shared_hashes": {
                        "panel_sha256": panel_sha,
                        "structure_sha256": struct_sha,
                        "assay_sha256": assay_sha,
                    },
                    "jobs": job_map,
                    "review_report": review_doc,
                }, indent=2, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    unittest.main(verbosity=2)
