"""Wave 1 Batch 1C acceptance: Full 14-Job yeast trehalase (Nth1/P32356) reaction-to-five-model
workflow from a fresh ordinary Goal (default_site discovery) + explicit collection discovery +
same-run-key reopen (+0 Job / +0 Turn).
"""
from __future__ import annotations

from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[2]
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")
TRE_LIVE = ROOT / "acceptance/science_plugins/trehalase_design/live"
P26208_LIVE = ROOT / "acceptance/science_plugins/enzyme_activity/live"
P26208_DATA = ROOT / "acceptance/science_plugins/enzyme_activity/p26208"
PLUGINS = ROOT / "gx-h/plugins/installed"

LEGAL_POINT_ESTIMATE_PATTERNS = frozenset({
    "concordant_favorable",
    "concordant_unfavorable",
    "mixed_or_tied",
})


def summarize_activity_review(
    review_doc: dict,
    *,
    endpoint_rows: list[dict] | None = None,
    completed_job_count: int | None = None,
    artifact_ref: str | None = None,
) -> dict:
    """Validate producer point_estimate_pattern enum, read registered metrics by key,
    extract per-endpoint cohorts[].n_paired, and build factual closing wording."""
    rows = review_doc.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Activity review report is missing a non-empty 'rows' list.")
    pattern_counts = {k: 0 for k in sorted(LEGAL_POINT_ESTIMATE_PATTERNS)}
    favorable_ids: list[str] = []
    for idx, row in enumerate(rows):
        vid = row.get("id") if isinstance(row, dict) else f"row[{idx}]"
        if not isinstance(row, dict) or "point_estimate_pattern" not in row or row["point_estimate_pattern"] is None:
            raise ValueError(
                f"Activity review row {idx} (variant={vid!r}) is missing required field 'point_estimate_pattern'."
            )
        pat = row["point_estimate_pattern"]
        if pat not in LEGAL_POINT_ESTIMATE_PATTERNS:
            raise ValueError(
                f"Activity review row {idx} (variant={vid!r}) has illegal point_estimate_pattern={pat!r}; "
                f"expected one of {sorted(LEGAL_POINT_ESTIMATE_PATTERNS)}."
            )
        pattern_counts[pat] += 1
        if pat == "concordant_favorable":
            favorable_ids.append(str(vid))

    if "n_variants" not in review_doc or "n_observed_variants" not in review_doc:
        raise ValueError("Activity review report must declare 'n_variants' and 'n_observed_variants'.")
    n_variants = int(review_doc["n_variants"])
    n_observed_variants = int(review_doc["n_observed_variants"])
    if n_variants != len(rows):
        raise ValueError(f"Activity review n_variants={n_variants} disagrees with len(rows)={len(rows)}.")

    metric_refs: list[str] = []
    registered_values: dict[str, int] = {}
    if endpoint_rows is not None:
        by_id = {row.get("id"): row for row in endpoint_rows if isinstance(row, dict) and row.get("id")}
        for metric_id, expected_val in (
            ("n_variants", n_variants),
            ("n_observed_variants", n_observed_variants),
        ):
            if metric_id not in by_id:
                raise ValueError(
                    f"Registered endpoint metric {metric_id!r} missing from endpoint_rows "
                    f"(available={sorted(by_id)})."
                )
            entry = by_id[metric_id]
            raw_val = entry.get("value")
            parsed = int(str(raw_val).split()[0])
            if parsed != expected_val:
                raise ValueError(
                    f"Registered endpoint {metric_id!r}={parsed} disagrees with report value {expected_val}."
                )
            registered_values[metric_id] = parsed
            if artifact_ref and entry.get("key"):
                metric_refs.append(f"{artifact_ref}#{entry['key']}")

    cohorts = review_doc.get("cohorts")
    if not isinstance(cohorts, list):
        raise ValueError("Activity review report must contain a 'cohorts' list.")
    per_endpoint_paired: dict[str, int] = {}
    for cidx, cohort in enumerate(cohorts):
        if not isinstance(cohort, dict) or "endpoint" not in cohort or "n_paired" not in cohort:
            raise ValueError(f"Activity review cohorts[{cidx}] is missing 'endpoint' or 'n_paired'.")
        per_endpoint_paired[str(cohort["endpoint"])] = int(cohort["n_paired"])

    n_favorable = pattern_counts["concordant_favorable"]
    parent_id = review_doc.get("parent_id", "unknown")
    temp_c = review_doc.get("temperature_c")
    ph = review_doc.get("ph")
    dur = review_doc.get("duration_minutes")
    per_ep_desc = (
        ", ".join(f"{ep}={cnt}" for ep, cnt in sorted(per_endpoint_paired.items()))
        if per_endpoint_paired
        else "none (0 cohorts)"
    )
    job_prefix = f"Completed jobs: {completed_job_count}. " if completed_job_count is not None else ""
    closing_reason = (
        f"{job_prefix}Parent {parent_id}: {n_variants} variants evaluated; "
        f"{n_favorable}/{n_variants} concordant_favorable under formal joint model gate; "
        f"{n_observed_variants}/{n_variants} unique variants with paired experimental observations "
        f"at {temp_c} C / pH {ph} / {dur} min (per-endpoint n_paired: {per_ep_desc})."
    )
    return {
        "parent_id": parent_id,
        "completed_job_count": completed_job_count,
        "n_variants": n_variants,
        "n_observed_variants": n_observed_variants,
        "n_favorable": n_favorable,
        "favorable_ids": favorable_ids,
        "pattern_counts": pattern_counts,
        "per_endpoint_paired": per_endpoint_paired,
        "registered_values": registered_values,
        "metric_refs": metric_refs,
        "closing_reason": closing_reason,
    }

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

            # Verify combined review output via producer point_estimate_pattern enum & registered metrics by key
            review_out = job_map["n14_act_review"]["outputs"]["report.json"]
            review_doc = json.loads(assets.read_bytes(review_out["artifact_ref"], expected_sha256=review_out["sha256"]))
            self.assertEqual(len(review_doc["rows"]), 6)
            self.assertEqual({r["id"] for r in review_doc["rows"]}, {"R375K", "D508N", "A530D", "R610E", "K461E", "F388M"})

            # Close Run and verify same-run-key reopen adds +0 jobs
            v6_goal.ensure_task(db, rid)
            call_close = lead(db, rid, state)
            call_close("gx_read_artifact", {"ref": review_out["artifact_ref"]})
            ep_page = call_close("gx_read_artifact", {"ref": review_out["artifact_ref"], "endpoint_offset": 0})
            summary = summarize_activity_review(
                review_doc,
                endpoint_rows=ep_page.get("endpoint_rows") or [],
                completed_job_count=len(all_jobs),
                artifact_ref=review_out["artifact_ref"],
            )
            self.assertEqual(summary["completed_job_count"], 14)
            self.assertEqual(summary["n_variants"], 6)
            self.assertEqual(summary["n_favorable"], 0)
            self.assertEqual(summary["n_observed_variants"], 0)
            self.assertEqual(summary["per_endpoint_paired"], {})
            self.assertEqual(summary["registered_values"], {"n_variants": 6, "n_observed_variants": 0})
            self.assertEqual(len(summary["metric_refs"]), 2)
            close_decision = {
                "ops": [{
                    "op": "close_run",
                    "reason": summary["closing_reason"],
                    "claim_refs": [],
                    "unresolved": [
                        f"Experimental 60 C / pH 7 / 30 min catalytic observations remain unmeasured "
                        f"({summary['n_observed_variants']}/{summary['n_variants']} variants paired)."
                    ],
                }],
                "evidence_refs": [review_out["artifact_ref"]],
                "metric_refs": summary["metric_refs"],
                "rationale": "Complete 14-Job Wave 1C verification.",
            }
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
                    "review_summary": summary,
                }, indent=2, default=str) + "\n", encoding="utf-8")

    def test_03_archived_nth1_review_patterns_zero_null_km_and_unique_variant_counts(self):
        """Phase A.1 + A.2 CPU offline acceptance reusing real archived 14-job & P26208 artifacts."""
        receipt = json.loads((TRE_LIVE / "receipt.json").read_bytes())
        archived_result = json.loads((TRE_LIVE / "result.json").read_bytes())
        archived_jobs = archived_result.get("jobs") or []
        self.assertEqual(len(archived_jobs), 14)

        archived_review = json.loads((TRE_LIVE / "glycosidase-activity-review-report.json").read_bytes())
        summary = summarize_activity_review(
            archived_review,
            endpoint_rows=[
                {"id": "n_variants", "key": "k_nv", "value": f"{archived_review['n_variants']} variants"},
                {"id": "n_observed_variants", "key": "k_no", "value": f"{archived_review['n_observed_variants']} variants"},
            ],
            completed_job_count=len(archived_jobs),
            artifact_ref="gxa_archived_nth1_review",
        )
        self.assertEqual(summary["completed_job_count"], 14)
        self.assertEqual(summary["n_variants"], 6)
        self.assertEqual(summary["n_favorable"], 0)
        self.assertEqual(summary["n_observed_variants"], 0)
        self.assertEqual(summary["per_endpoint_paired"], {})
        self.assertEqual(summary["registered_values"], {"n_variants": 6, "n_observed_variants": 0})
        self.assertIn("Completed jobs: 14.", summary["closing_reason"])
        self.assertIn("0/6 concordant_favorable", summary["closing_reason"])
        self.assertEqual(
            summary["metric_refs"],
            ["gxa_archived_nth1_review#k_nv", "gxa_archived_nth1_review#k_no"],
        )

        # In-memory flip of ONE row to concordant_favorable must yield count == 1 and updated closing text
        flipped = copy.deepcopy(archived_review)
        flipped["rows"][0]["point_estimate_pattern"] = "concordant_favorable"
        flipped_summary = summarize_activity_review(flipped, completed_job_count=14)
        self.assertEqual(flipped_summary["n_favorable"], 1)
        self.assertEqual(flipped_summary["favorable_ids"], [flipped["rows"][0]["id"]])
        self.assertIn("1/6 concordant_favorable", flipped_summary["closing_reason"])

        # Missing field or illegal enum must raise locatable diagnostic naming the variant & field
        missing_pat = copy.deepcopy(archived_review)
        target_vid = missing_pat["rows"][2]["id"]
        del missing_pat["rows"][2]["point_estimate_pattern"]
        with self.assertRaisesRegex(ValueError, rf"{target_vid}.*point_estimate_pattern"):
            summarize_activity_review(missing_pat)

        illegal_pat = copy.deepcopy(archived_review)
        illegal_pat["rows"][1]["point_estimate_pattern"] = "supported_for_followup"
        with self.assertRaisesRegex(ValueError, r"illegal point_estimate_pattern"):
            summarize_activity_review(illegal_pat)

        # Re-execute real @2 review.py on archived Nth1 5 inputs: verify legal zero rate, null missing,
        # illegal Km==0, and cross-endpoint unique variant counting
        review_mod = runpy.run_path(str(PLUGINS / "org.gx.glycosidase-activity/1.1.0/job-scripts/review.py"))
        spearman = runpy.run_path(str(PLUGINS / "org.gx.glycosidase-stability/1.1.0/job-scripts/compare.py"))["spearman"]
        parents = json.loads((PLUGINS / "org.gx.glycosidase-stability/1.1.0/parents.json").read_bytes())
        substrates = json.loads((PLUGINS / "org.gx.glycosidase-activity/1.1.0/substrates.json").read_bytes())

        reports = [
            json.loads((TRE_LIVE / "catapro-activity-report.json").read_bytes()),
            json.loads((TRE_LIVE / "catpred-activity-report.json").read_bytes()),
            json.loads((TRE_LIVE / "dltkcat-activity-report.json").read_bytes()),
        ]
        stability = json.loads((TRE_LIVE / "glycosidase-stability-compare-report.json").read_bytes())
        base_meas = json.loads((TRE_LIVE / "trehalase-assay-materials-activity-measurements.json").read_bytes())
        base_cond = {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "duration_minutes": 30}

        # Exact archive replay matches 6 variants, 0 favorable, 0 observed
        replayed = review_mod["review"](reports, stability, base_meas, parents, substrates, spearman)
        replayed_summary = summarize_activity_review(replayed)
        self.assertEqual((replayed_summary["n_variants"], replayed_summary["n_favorable"], replayed_summary["n_observed_variants"]), (6, 0, 0))

        # Legal zero rate (kcat=0.0) counts as observed; null counts as missing
        zero_and_null_meas = copy.deepcopy(base_meas)
        zero_and_null_meas["cohorts"] = [{
            "endpoint": "kcat",
            "unit": "s^-1",
            "conditions": base_cond,
            "source": "synthetic:zero-and-null",
            "selection": "unit control",
            "wt": 10.0,
            "variants": {"R375K": 0.0, "D508N": None},
        }]
        zero_res = review_mod["review"](reports, stability, zero_and_null_meas, parents, substrates, spearman)
        self.assertEqual(zero_res["n_observed_variants"], 1)
        self.assertEqual(zero_res["cohorts"][0]["n_paired"], 1)
        self.assertEqual(zero_res["cohorts"][0]["observed_zero_ids"], ["R375K"])
        self.assertIsNone(zero_res["cohorts"][0]["observed_log2_ratio_to_wt"]["R375K"])
        self.assertIn("D508N", zero_res["cohorts"][0]["missing_ids"])
        self.assertEqual(zero_res["cohorts"][0]["by_method"]["catapro-activity@2"]["n_paired"], 1)
        self.assertEqual(zero_res["cohorts"][0]["by_method"]["catapro-activity@2"]["n_log_errors"], 0)

        # Illegal Km == 0 must raise ValueError
        bad_km_meas = copy.deepcopy(base_meas)
        bad_km_meas["cohorts"] = [{
            "endpoint": "Km",
            "unit": "mM",
            "conditions": base_cond,
            "source": "synthetic:bad-km-zero",
            "selection": "unit control",
            "wt": 2.0,
            "variants": {"R375K": 0.0},
        }]
        with self.assertRaisesRegex(ValueError, "Invalid experimental kinetic value"):
            review_mod["review"](reports, stability, bad_km_meas, parents, substrates, spearman)

        # Same variant appearing across all 3 endpoints still counts ONLY ONCE in n_observed_variants
        three_ep_meas = copy.deepcopy(base_meas)
        three_ep_meas["cohorts"] = [
            {"endpoint": "kcat", "unit": "s^-1", "conditions": base_cond, "source": "synthetic:3ep", "selection": "control", "wt": 10.0, "variants": {"R375K": 8.0}},
            {"endpoint": "Km", "unit": "mM", "conditions": base_cond, "source": "synthetic:3ep", "selection": "control", "wt": 2.0, "variants": {"R375K": 2.5}},
            {"endpoint": "kcat_over_Km", "unit": "mM^-1 s^-1", "conditions": base_cond, "source": "synthetic:3ep", "selection": "control", "wt": 5.0, "variants": {"R375K": 3.2}},
        ]
        three_ep_res = review_mod["review"](reports, stability, three_ep_meas, parents, substrates, spearman)
        three_ep_summary = summarize_activity_review(three_ep_res)
        self.assertEqual(three_ep_summary["n_observed_variants"], 1)
        self.assertEqual(three_ep_summary["per_endpoint_paired"], {"Km": 1, "kcat": 1, "kcat_over_Km": 1})

        # Also check real P26208 archived review: 3 variants across 3 endpoints -> unique count == 3, 1 favorable (T105V)
        p26208_review = json.loads((P26208_LIVE / "glycosidase-activity-review-report.json").read_bytes())
        p26208_summary = summarize_activity_review(p26208_review)
        self.assertEqual(p26208_summary["n_variants"], 6)
        self.assertEqual(p26208_summary["n_observed_variants"], 3)
        self.assertEqual(p26208_summary["n_favorable"], 1)
        self.assertEqual(p26208_summary["favorable_ids"], ["T105V"])
        self.assertEqual(p26208_summary["per_endpoint_paired"], {"Km": 3, "kcat": 3, "kcat_over_Km": 3})

    def test_04_parent_selector_reversed_order_sha_mismatch_and_full_fasta(self):
        """Phase A.3: current parent selector returns P32356 even when shortlist/FASTA order opposes EzHit rank,
        rejects sequence SHA mismatch, keeps full FASTA consumable, and confirms 0 blind first-line consumers."""
        shortlist_orig = json.loads((TRE_LIVE / "glycosidase-yeast-shortlist-report.json").read_bytes())
        rerank_orig = json.loads((TRE_LIVE / "enzyme-ezhit-report.json").read_bytes())
        thermal_orig = json.loads((TRE_LIVE / "enzyme-thermal-evidence-report.json").read_bytes())
        conditions_orig = json.loads((TRE_LIVE / "conditions.json").read_bytes())

        # Put P32356 LAST in shortlist/FASTA order (opposite to EzHit rank #1)
        by_acc = {r["accession"]: r for r in shortlist_orig["ranking"]}
        reversed_order = ["P35172", "P48016", "P32356"]
        shortlist_rev = copy.deepcopy(shortlist_orig)
        shortlist_rev["ranking"] = [
            {**by_acc[acc], "rank": idx + 1} for idx, acc in enumerate(reversed_order)
        ]
        rerank_rev = copy.deepcopy(rerank_orig)
        rerank_rev["query"]["accessions"] = list(reversed_order)
        rerank_rev["requested"] = list(reversed_order)
        # EzHit ranking still ranks P32356 #1 (opposite to shortlist/FASTA order!)
        self.assertEqual(rerank_rev["ranking"][0]["accession"], "P32356")

        for pkg_ver in ("1.0.0", "1.1.0"):
            pkg = PLUGINS / f"org.gx.food-trehalase-design/{pkg_ver}"
            spec = json.loads((pkg / "methods/parent.json").read_bytes())
            entry = pkg / spec["entry_script"]
            harness = ROOT / "gx-h"
            literature, parents, structure, contract = (
                Path(p.replace("{harness}", str(harness))) for p in spec["manifest"]["required_data"]
            )
            lit_ref = json.loads(literature.read_bytes())["reference"]
            shortlist_pkg = copy.deepcopy(shortlist_rev)
            shortlist_pkg["reference"] = lit_ref
            rerank_pkg = copy.deepcopy(rerank_rev)
            rerank_pkg["source_pool"] = lit_ref
            with tempfile.TemporaryDirectory(prefix=f"gx-parent-order-{pkg_ver}-") as td:
                work = Path(td)
                s_path = work / "shortlist.json"
                r_path = work / "rerank.json"
                t_path = work / "thermal.json"
                c_path = work / "conditions.json"
                out_ok = work / "out_ok"
                s_path.write_text(json.dumps(shortlist_pkg), encoding="utf-8")
                r_bytes = json.dumps(rerank_pkg).encode("utf-8")
                r_path.write_bytes(r_bytes)
                c_bytes = json.dumps(conditions_orig).encode("utf-8")
                c_path.write_bytes(c_bytes)
                thermal_rev = copy.deepcopy(thermal_orig)
                thermal_rev["candidate_input_sha256"] = hashlib.sha256(r_bytes).hexdigest()
                thermal_rev["conditions_input_sha256"] = hashlib.sha256(c_bytes).hexdigest()
                t_path.write_text(json.dumps(thermal_rev), encoding="utf-8")

                proc = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(entry),
                        "--shortlist", str(s_path), "--rerank", str(r_path),
                        "--thermal", str(t_path), "--conditions", str(c_path),
                        "--literature", str(literature), "--parents", str(parents),
                        "--structure", str(structure), "--contract", str(contract),
                        "--out", str(out_ok),
                    ],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(proc.returncode, 0, (pkg_ver, proc.stderr))
                parent_doc = json.loads((out_ok / "parent.json").read_bytes())
                self.assertEqual(parent_doc["accession"], "P32356")
                self.assertEqual([c["accession"] for c in parent_doc["comparisons"]], reversed_order)

                # Sequence SHA mismatch on P32356 must be rejected (zero parent.json written)
                s_bad = copy.deepcopy(shortlist_pkg)
                r_bad = copy.deepcopy(rerank_pkg)
                t_bad = copy.deepcopy(thermal_rev)
                bad_sha = "0" * 64
                for row in s_bad["ranking"]:
                    if row["accession"] == "P32356":
                        row["sequence_sha256"] = bad_sha
                for row in r_bad["ranking"]:
                    if row["accession"] == "P32356":
                        row["sequence_sha256"] = bad_sha
                for row in t_bad["candidates"]:
                    if row["accession"] == "P32356":
                        row["sequence_sha256"] = bad_sha
                s_bad_p, r_bad_p, t_bad_p = work / "s_bad.json", work / "r_bad.json", work / "t_bad.json"
                out_bad = work / "out_bad"
                s_bad_p.write_text(json.dumps(s_bad), encoding="utf-8")
                rb = json.dumps(r_bad).encode("utf-8")
                r_bad_p.write_bytes(rb)
                t_bad["candidate_input_sha256"] = hashlib.sha256(rb).hexdigest()
                t_bad_p.write_text(json.dumps(t_bad), encoding="utf-8")
                bad_proc = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(entry),
                        "--shortlist", str(s_bad_p), "--rerank", str(r_bad_p),
                        "--thermal", str(t_bad_p), "--conditions", str(c_path),
                        "--literature", str(literature), "--parents", str(parents),
                        "--structure", str(structure), "--contract", str(contract),
                        "--out", str(out_bad),
                    ],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(bad_proc.returncode, 0)
                self.assertIn("sequence differs", bad_proc.stderr)
                self.assertFalse((out_bad / "parent.json").exists())

        # Full multi-entry FASTA remains consumable by accession (with reversed order P35172, P48016, P32356)
        parents_doc = json.loads((PLUGINS / "org.gx.glycosidase-stability/1.1.0/parents.json").read_bytes())
        nth1_seq = parents_doc["parents"]["P32356"]["sequence"]
        with tempfile.TemporaryDirectory(prefix="gx-full-fasta-") as td:
            work = Path(td)
            fasta_path = work / "selected.fasta"
            fasta_path.write_text(
                f">P35172 NTH2\nMAAAA\n>P48016 ATH1\nMCCCC\n>P32356 NTH1\n{nth1_seq}\n",
                encoding="ascii",
            )
            parsed = {}
            cur_acc, cur_chunks = None, []
            for raw_line in fasta_path.read_text(encoding="ascii").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith(">"):
                    if cur_acc is not None:
                        parsed[cur_acc] = "".join(cur_chunks)
                    cur_acc = line[1:].split()[0]
                    cur_chunks = []
                else:
                    cur_chunks.append(line)
            if cur_acc is not None:
                parsed[cur_acc] = "".join(cur_chunks)
            self.assertEqual(list(parsed.keys()), reversed_order)
            self.assertEqual(parsed["P32356"], nth1_seq)
            self.assertEqual(
                hashlib.sha256(parsed["P32356"].encode("ascii")).hexdigest(),
                "2a7c15974d2c490d8e7f2b6c8f03c389a6ab330535f65de5fd1c85336b4a3c9b",
            )
            # Reuse shortlist.py:yeast_sequences sequence-SHA mismatch exclusion with local FASTA reader
            reader_py = work / "fasta_reader.py"
            reader_py.write_text(
                "def fasta(path):\n"
                "    hdr, seq = None, []\n"
                "    with open(path, encoding='ascii') as fh:\n"
                "        for raw in fh:\n"
                "            line = raw.strip()\n"
                "            if not line: continue\n"
                "            if line.startswith('>'):\n"
                "                if hdr is not None: yield hdr, ''.join(seq)\n"
                "                hdr, seq = line[1:], []\n"
                "            else: seq.append(line)\n"
                "    if hdr is not None: yield hdr, ''.join(seq)\n",
                encoding="ascii",
            )
            yeast_fa, author_fa, src_js = work / "yeast.fa", work / "author.fa", work / "src.json"
            yeast_fa.write_text(">A1 SV=2\nACDE\n>B2 SV=1\nFGHI\n", encoding="ascii")
            author_fa.write_text(">A1\nACDF\n>B2\nFGHI\n", encoding="ascii")
            ydig = hashlib.sha256(yeast_fa.read_bytes()).hexdigest()
            adig = hashlib.sha256(author_fa.read_bytes()).hexdigest()
            src_js.write_text(json.dumps({"taxid": 559292, "pool_id": "test-s288c", "pool_sha256": ydig, "pool_count": 2}), encoding="utf-8")
            sargs = SimpleNamespace(fasta_reader=reader_py, yeast_fasta=yeast_fa, author_fasta=author_fa, yeast_source=src_js)
            check_fn = runpy.run_path(str(PLUGINS / "org.gx.food-trehalase-design/1.0.0/job-scripts/shortlist.py"))["yeast_sequences"]
            _, _, ranked_ids, exact, mismatched = check_fn(
                sargs, {"pool_sha256": adig}, {"POOLS": {"s288c": ("test-s288c", ydig), "horizyn_author": ("test-author", adig)}}
            )
            self.assertEqual((ranked_ids, exact, mismatched), ({"A1", "B2"}, {"B2"}, ["A1"]))

        # Confirm zero installed enzyme plugins blindly take line 1 of selected.fasta
        selected_fasta_readers = []
        for py_file in PLUGINS.glob("org.gx.*/*/job-scripts/*.py"):
            txt = py_file.read_text(encoding="utf-8", errors="ignore")
            if "selected.fasta" in txt and "open" in txt and '"w"' not in txt:
                selected_fasta_readers.append(str(py_file))
        self.assertEqual(selected_fasta_readers, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
