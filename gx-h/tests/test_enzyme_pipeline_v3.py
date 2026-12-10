"""Comprehensive Phase B & Phase C acceptance suite for the GX Enzyme Pipeline (@3).

Covers:
- Phase B.1–B.7: org.gx.glycosidase-activity/1.2.0 (glycosidase-activity-review@3)
  * Legacy 5-input dispatch + extended 6/7-input context/raw-assay dispatch + upstream auto-discovery
  * Raw assay.json byte SHA-256 verification (proving identity only)
  * Nth1 3 conclusions (0/6 formal, 3/6 exploratory 95% WT with provenance, 0/6 60C/pH7/30min rate)
  * P26208 real archive (initial_rate_kinetics match vs same-numeric preheat mismatch -> 0; T105V 152 -> 93.3 s^-1)
  * Four enzyme-domain stages synthetic controls (pairable & non-pairable sides, residual/yield references)
  * Dual denominators, legal zero vs null, prospective holdout denominator, per-model training overlap
  * Conflict refusal (parent/panel/assay SHA mismatch) without misattribution
  * Version routing (formal ON -> @3; OFF -> single/site-unique/multi-version; explicit @2 & historical replay)
- Phase C:
  * Traceable verbatim PMC12223823 literature reading & attribution (multi-enzyme cocktail vs purified single-enzyme)
  * Formal export & closeout under BOTH default flags (OFF) and 3-flags ON (RSI=shadow)
  * Non-enzyme / 1QYS / mixed-study isolation
  * Time-cutoff strictness and repeated-export byte stability
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(HARNESS) not in sys.path:
    sys.path.insert(0, str(HARNESS))

from acceptance.science_capabilities import recipe_reuse
from tests.frozen_method_fixture import frozen_options
from tests.scripted_read_transport import complete
from gx_core import config
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.native_release import native_state
from gx_core.p0 import (
    capability_views,
    cli as p0_cli,
    harness_policy,
    manifest as p0_manifest,
    research_report,
    v6_goal,
    v6_jobs,
    v6_native,
    v62_outputs,
    v62_sources,
    version_routing,
)
from gx_core.persistence import store

TRE_LIVE = ROOT / "acceptance/science_plugins/trehalase_design/live"
P26208_LIVE = ROOT / "acceptance/science_plugins/enzyme_activity/live"
P26208_DATA = ROOT / "acceptance/science_plugins/enzyme_activity/p26208"
STAB_LIVE = ROOT / "acceptance/science_plugins/enzyme_stability/live"
PLUGINS = HARNESS / "plugins/installed"
LIT_FIXTURES = HARNESS / "tests/fixtures/enzyme_literature"
PORTABLE_1QYS = HARNESS / "tests/fixtures/phase1_portable/1qys/1qys.cif"

REVIEW_V3 = "glycosidase-activity-review@3"
REVIEW_V2 = "glycosidase-activity-review@2"


class ReadingPeer(recipe_reuse.Roots):
    def _call(self, request, **kwargs):
        body = super()._call(request, **kwargs)
        if request["tool"] == "gx_read_source":
            complete(self, request, body)
        return body


def lead(conn, run, workspace):
    # The archived peer already acknowledges artifact reads on the wire.
    with patch.object(recipe_reuse, "Roots", ReadingPeer):
        return recipe_reuse.lead(conn, run, workspace)


@contextmanager
def _flag_env(*, all_three_on: bool):
    keys = (
        "GX_ENABLE_FORMAL_VERSION_ROUTING",
        "GX_ENABLE_EVIDENCE_TABLE_AND_ASYNC_AUDIT",
        "GX_ENABLE_CROSS_RUN_RSI",
        "GX_RSI_MODE",
    )
    saved = {k: os.environ.get(k) for k in keys}
    try:
        if all_three_on:
            os.environ["GX_ENABLE_FORMAL_VERSION_ROUTING"] = "1"
            os.environ["GX_ENABLE_EVIDENCE_TABLE_AND_ASYNC_AUDIT"] = "1"
            os.environ["GX_ENABLE_CROSS_RUN_RSI"] = "1"
            os.environ["GX_RSI_MODE"] = "shadow"
        else:
            for k in keys:
                os.environ.pop(k, None)
        yield
    finally:
        for k, val in saved.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val


def _admit_study(work: Path, *, run_key: str, goal: str, input_files: list[dict],
                 extra_spec: dict | None = None, frozen_method: str | None = None):
    state = work / "state"
    grant = work / f"grant-{run_key}.json"
    spec = {
        "project": f"enzyme-v3-{run_key}",
        "research_effort": "deep",
        "evidence_policy": "gx.evidence/6.2.4",
        "research_modules": [],
        "run_budget": {
            "job_submissions": 12,
            "cpu_seconds": 3600,
            "worker_tasks": 24,
            "api_calls": 40,
            "tokens": 400000,
            "gpu_jobs": 0,
            "gpu_minutes": 0,
        },
        "input_files": input_files,
    }
    if extra_spec:
        spec.update(extra_spec)
    if frozen_method is not None:
        spec["capability_options"] = frozen_options(frozen_method)
    grant.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    buf = io.StringIO()
    with patch.object(p0_cli, "run_until_stopped", side_effect=lambda db, _, rid, timeout: p0_cli.snapshot(db, rid)), \
            redirect_stdout(buf):
        rc = p0_cli.main([
            "research", "--state", str(state), "--run-key", run_key,
            "--goal-config", str(grant), "--goal", goal,
        ])
    if rc != 0:
        raise RuntimeError(f"research admit failed rc={rc}: {buf.getvalue()}")
    return state, json.loads(buf.getvalue())["run_id"]


def _run_review_node(db, rid: str, state: Path, *, capability: str, inputs, branch_name: str, node_name: str):
    v6_goal.ensure_task(db, rid)
    call = lead(db, rid, state)
    ops = [
        {
            "op": "open_branch",
            "branch": f"local:{branch_name}",
            "hypothesis": "Stage-aware enzyme review evaluates model predictions and experimental provenance.",
            "alternative": "Missing or conflicting context prevents target-stage pairing.",
            "method_family": "Enzyme CPU joint review",
            "discriminating_observation": "Compare formal model counts, target-endpoint denominator, and provenance.",
            "stop_condition": "Review job settles and publishes report.json.",
            "budget_limits": {"job_submissions": 2, "cpu_seconds": 600, "gpu_jobs": 0, "gpu_minutes": 0},
        },
        {
            "op": "add_node",
            "branch": f"local:{branch_name}",
            "node": f"local:{node_name}",
            "capability": capability,
            "inputs": inputs,
            "parameters": {},
            "depends_on": [],
            "question": f"Run {capability} on supplied enzyme reports and context.",
        },
    ]
    dec = call("gx_decide_revision", {"decision": {"ops": ops, "rationale": f"Dispatch {capability}."}})
    nid = dec["aliases"][f"local:{node_name}"]
    deadline = time.monotonic() + 120
    while True:
        v6_jobs.advance(db, rid)
        row = db.execute(
            "SELECT node_id, status, job_id, result_ref FROM v6_nodes WHERE run_id=? AND node_id=?",
            (rid, nid),
        ).fetchone()
        if row["status"] in v6_jobs.NODE_TERMINAL:
            break
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting for {nid}: {dict(row)}")
        time.sleep(0.1)
    return dict(row)


def _nth1_archived_files(work: Path) -> dict[str, Path]:
    return {
        "activity_a": TRE_LIVE / "catapro-activity-report.json",
        "activity_b": TRE_LIVE / "catpred-activity-report.json",
        "temperature_model": TRE_LIVE / "dltkcat-activity-report.json",
        "stability": TRE_LIVE / "glycosidase-stability-compare-report.json",
        "measurements": TRE_LIVE / "trehalase-assay-materials-activity-measurements.json",
        "assay": TRE_LIVE / "trehalase-assay-materials-assay.json",
        "assay_materials_report": TRE_LIVE / "trehalase-assay-materials-report.json",
    }


def _nth1_context_doc(*, include_95_exploratory: bool = True) -> dict:
    doc = {
        "schema": "gx.enzyme_review_context/1",
        "parent_id": "P32356",
        "panel_sha256": "e1fbee54bad01c63c6f3bccaded908d3b5c7287347a87dccfca1fc33ca216949",
        "assay_sha256": "f6333eb22b18705879812ace43b202104efaf049370ff011b9293dd007e06d07",
        "target_endpoint": {
            "measurement_stage": "continuous_reaction_timepoint_rate",
            "endpoint": "rate_at_timepoint",
            "unit": "s^-1",
            "conditions": {
                "substrate_id": "CHEBI:16551",
                "temperature_c": 60,
                "ph": 7.0,
                "timepoint_minutes": 30,
            },
            "provenance": {
                "source": "declared_scientific_goal:nth1_60C_pH7_30min_continuous_catalysis",
                "declared_by": "PI Goal",
            },
        },
    }
    if include_95_exploratory:
        doc["exploratory_analyses"] = [
            {
                "analysis_id": "nth1_95pct_wt_sensitivity",
                "label": "Post-hoc 95% WT sensitivity (Lead exploratory)",
                "calibrated": False,
                "rule": {"min_functional_fraction_of_wt": 0.95, "require_negative_ddg": True},
                "provenance": {
                    "source": "lead_exploratory_transform:nth1_sensitivity_95wt",
                    "note": "Process tolerance exploration selected by Lead for Nth1; uncalibrated and not formal gate.",
                },
            }
        ]
    return doc


def _p26208_archived_files() -> dict[str, Path]:
    return {
        "activity_a": P26208_LIVE / "catapro-activity-report.json",
        "activity_b": P26208_LIVE / "catpred-activity-report.json",
        "temperature_model": P26208_LIVE / "dltkcat-activity-report.json",
        "stability": STAB_LIVE / "glycosidase-stability-compare-report.json",
        "measurements": P26208_DATA / "measurements.json",
        "assay": P26208_DATA / "assay.json",
    }


def _review_v3_mod():
    return runpy.run_path(str(PLUGINS / "org.gx.glycosidase-activity/1.2.0/job-scripts/review.py"))


def _spearman_fn():
    return runpy.run_path(str(PLUGINS / "org.gx.glycosidase-stability/1.1.0/job-scripts/compare.py"))["spearman"]


class EnzymePipelineV3Tests(unittest.TestCase):
    maxDiff = None

    def test_01_legacy_5_input_and_extended_context_dispatch_through_formal_entry(self):
        """B.1, B.2, B.3, B.6: normal GX dispatch for both 5-input legacy & 6/7-input context paths,
        historical hold_minutes caveat, Nth1 three conclusions, and upstream job auto-discovery."""
        with tempfile.TemporaryDirectory(prefix="gx-enz-b12-") as td:
            work = Path(td)
            files_map = _nth1_archived_files(work)
            ctx_with_95 = work / "nth1_context_95.json"
            ctx_with_95.write_text(json.dumps(_nth1_context_doc(include_95_exploratory=True), indent=2), encoding="utf-8")
            ctx_no_exp = work / "nth1_context_no_exp.json"
            ctx_no_exp.write_text(json.dumps(_nth1_context_doc(include_95_exploratory=False), indent=2), encoding="utf-8")

            input_files = [
                {"role": k, "path": str(p)} for k, p in files_map.items()
            ] + [
                {"role": "ctx_95", "path": str(ctx_with_95)},
                {"role": "ctx_no_exp", "path": str(ctx_no_exp)},
            ]
            state, rid = _admit_study(
                work,
                run_key="nth1-v3-dual-paths",
                frozen_method=REVIEW_V3,
                goal="Evaluate Nth1 (P32356) variants for 60 C, pH 7.0, minute-30 continuous trehalose catalysis.",
                input_files=input_files,
            )

            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                refs = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
                assets = ArtifactService(db)

                # Path 1: Legacy 5-input call with empty parameters {} -> SUCCEEDED, UNASSESSED/time_stage_unverified
                row_legacy = _run_review_node(
                    db, rid, state,
                    capability=REVIEW_V3,
                    inputs=[refs["activity_a"], refs["activity_b"], refs["temperature_model"], refs["stability"], refs["measurements"]],
                    branch_name="b_legacy5",
                    node_name="n_legacy5",
                )
                self.assertEqual(row_legacy["status"], "SUCCEEDED", row_legacy)
                rep_legacy = json.loads(assets.read_bytes(row_legacy["result_ref"]))
                self.assertEqual(rep_legacy["schema"], "gx.glycosidase_activity_review/2")
                self.assertEqual(rep_legacy["n_variants"], 6)
                self.assertEqual(rep_legacy["n_observed_variants"], 0)
                self.assertEqual(rep_legacy["n_target_observed_variants"], 0)
                self.assertEqual(rep_legacy["formal_model_summary"]["concordant_favorable"], 0)
                self.assertEqual(rep_legacy["target_endpoint_evaluation"]["status"], "UNASSESSED")
                self.assertEqual(rep_legacy["target_endpoint_evaluation"]["reason_code"], "time_stage_unverified")
                self.assertFalse(rep_legacy["assay_verification"]["received_raw_assay"])
                self.assertTrue(rep_legacy["assay_verification"]["verified_via_formal_digests"])
                self.assertEqual(rep_legacy["exploratory_analyses"], [])
                self.assertEqual(rep_legacy["stability_metadata"]["unit"], "kcal/mol")
                self.assertEqual(rep_legacy["stability_metadata"]["direction"], "lower_is_more_stable")
                self.assertEqual(rep_legacy["conditioned_on_by_method"]["dltkcat-activity@2"], ["temperature_c"])

                # Path 2: Named extended call with ctx_95 + raw assay.json -> verifies raw assay bytes + Nth1 3 conclusions
                row_ext = _run_review_node(
                    db, rid, state,
                    capability=REVIEW_V3,
                    inputs={
                        "activity_a": refs["activity_a"],
                        "activity_b": refs["activity_b"],
                        "temperature_model": refs["temperature_model"],
                        "stability": refs["stability"],
                        "measurements": refs["measurements"],
                        "review_context": refs["ctx_95"],
                        "assay": refs["assay"],
                    },
                    branch_name="b_ext7",
                    node_name="n_ext7",
                )
                self.assertEqual(row_ext["status"], "SUCCEEDED", row_ext)
                rep_ext = json.loads(assets.read_bytes(row_ext["result_ref"]))
                self.assertTrue(rep_ext["assay_verification"]["received_raw_assay"])
                self.assertTrue(rep_ext["assay_verification"]["matches_formal_assay_sha256"])
                self.assertTrue(rep_ext["assay_verification"]["sha_proves_identity_only"])
                # Nth1 Three Conclusions: 0/6 formal, 3/6 exploratory 95% WT, 0/6 minute-30 target rate
                self.assertEqual(rep_ext["formal_model_summary"]["concordant_favorable"], 0)
                self.assertEqual(rep_ext["n_target_observed_variants"], 0)
                self.assertEqual(rep_ext["target_endpoint_evaluation"]["status"], "UNASSESSED")
                self.assertEqual(rep_ext["target_endpoint_evaluation"]["reason_code"], "no_target_observations")
                self.assertEqual(len(rep_ext["exploratory_analyses"]), 1)
                exp95 = rep_ext["exploratory_analyses"][0]
                self.assertFalse(exp95["formal_gate"])
                self.assertTrue(exp95["exploratory_only"])
                self.assertEqual(exp95["n_matching"], 3)
                self.assertEqual(set(exp95["matching_ids"]), {"K461E", "R610E", "D508N"})
                self.assertAlmostEqual(exp95["per_variant"]["K461E"]["weakest_functional_ratio_to_wt"], 0.9800, places=3)
                self.assertAlmostEqual(exp95["per_variant"]["R610E"]["weakest_functional_ratio_to_wt"], 0.9730, places=3)
                self.assertAlmostEqual(exp95["per_variant"]["D508N"]["weakest_functional_ratio_to_wt"], 0.9566, places=3)

                # Path 3: Attaching historical trehalase-assay-materials-report.json (hold_minutes=30)
                # must NOT treat hold_minutes as experimental stage -> stays UNASSESSED / time_stage_unverified
                row_hist = _run_review_node(
                    db, rid, state,
                    capability=REVIEW_V3,
                    inputs=[
                        refs["activity_a"], refs["activity_b"], refs["temperature_model"],
                        refs["stability"], refs["measurements"], refs["assay_materials_report"],
                    ],
                    branch_name="b_hist_hold",
                    node_name="n_hist_hold",
                )
                self.assertEqual(row_hist["status"], "SUCCEEDED", row_hist)
                rep_hist = json.loads(assets.read_bytes(row_hist["result_ref"]))
                self.assertEqual(rep_hist["target_endpoint_evaluation"]["status"], "UNASSESSED")
                self.assertEqual(rep_hist["target_endpoint_evaluation"]["reason_code"], "time_stage_unverified")
                self.assertTrue(any("hold_minutes" in n for n in rep_hist["context_provenance"]["notes"]))

                # Path 4: Omitting exploratory_analyses yields [] (never hardcoded to 95% WT)
                row_no_exp = _run_review_node(
                    db, rid, state,
                    capability=REVIEW_V3,
                    inputs=[
                        refs["activity_a"], refs["activity_b"], refs["temperature_model"],
                        refs["stability"], refs["measurements"], refs["ctx_no_exp"],
                    ],
                    branch_name="b_no_exp",
                    node_name="n_no_exp",
                )
                self.assertEqual(row_no_exp["status"], "SUCCEEDED", row_no_exp)
                rep_no_exp = json.loads(assets.read_bytes(row_no_exp["result_ref"]))
                self.assertEqual(rep_no_exp["exploratory_analyses"], [])

                # Path 5: Upstream Job auto-discovery on a 5-input call binds source job's assay.json automatically.
                # Link activity_a to row_ext's already-sealed real execution manifest (which bound role='assay'
                # and role='review_context' for this exact parent/panel/assay) without mutating any sealed manifest.
                db.execute("UPDATE artifacts SET job_id=? WHERE artifact_ref=?", (row_ext["job_id"], refs["activity_a"]))
                db.commit()
                row_auto = _run_review_node(
                    db, rid, state,
                    capability=REVIEW_V3,
                    inputs=[refs["activity_a"], refs["activity_b"], refs["temperature_model"], refs["stability"], refs["measurements"]],
                    branch_name="b_auto_discover",
                    node_name="n_auto_discover",
                )
                self.assertEqual(row_auto["status"], "SUCCEEDED", row_auto)
                rep_auto = json.loads(assets.read_bytes(row_auto["result_ref"]))
                self.assertTrue(rep_auto["assay_verification"]["received_raw_assay"])
                self.assertTrue(rep_auto["assay_verification"]["matches_formal_assay_sha256"])
                # Same assay SHA-256 proves identity ONLY, NOT experimental stage -> remains UNASSESSED
                self.assertEqual(rep_auto["target_endpoint_evaluation"]["status"], "UNASSESSED")
                self.assertEqual(rep_auto["target_endpoint_evaluation"]["reason_code"], "time_stage_unverified")

                # Registered endpoints n_variants, n_observed_variants, n_target_observed_variants readable across pages
                v6_goal.ensure_task(db, rid)
                call_read = lead(db, rid, state)
                by_id = {}
                offset = 0
                while offset is not None:
                    ep_page = call_read("gx_read_artifact", {"ref": row_ext["result_ref"], "endpoint_offset": offset})
                    for r in ep_page["endpoint_rows"]:
                        by_id[r["id"]] = int(str(r["value"]).split()[0])
                    offset = ep_page.get("next_endpoint_offset")
                self.assertEqual(by_id["n_variants"], 6)
                self.assertEqual(by_id["n_observed_variants"], 0)
                self.assertEqual(by_id["n_target_observed_variants"], 0)

                # Zero approvals, zero GPU jobs, zero extra verifier wakes
                self.assertEqual(db.execute("SELECT COUNT(*) FROM approvals WHERE run_id=?", (rid,)).fetchone()[0], 0)
                gpu_used = db.execute(
                    "SELECT COALESCE(SUM(gpu_minutes), 0) FROM jobs WHERE run_id=?", (rid,)
                ).fetchone()[0] if "gpu_minutes" in {
                    r[1] for r in db.execute("PRAGMA table_info(jobs)").fetchall()
                } else 0
                self.assertEqual(gpu_used, 0)

    def test_02_p26208_initial_rate_vs_preheat_mismatch_and_t105v_reversal(self):
        """B.4: Real unmodified P26208 archive (60 C, pH 5.5, 5 min initial-rate window):
        - Matches initial_rate_kinetics target (3/6 kcat paired) with T105V favorable vs 152 -> 93.3 s^-1 juxtaposed;
        - Same numeric 60 C / pH 5.5 / 5 min declared as post_preheat_residual_activity -> target paired == 0,
          while preserving all 3 original kcat observations and T105V juxtaposition."""
        with tempfile.TemporaryDirectory(prefix="gx-enz-p26208-") as td:
            work = Path(td)
            p_files = _p26208_archived_files()
            ctx_init = work / "p26208_target_initial_rate.json"
            ctx_init.write_text(json.dumps({
                "schema": "gx.enzyme_review_context/1",
                "parent_id": "P26208",
                "panel_sha256": "0b95694ce88272102ae0bb3b8b94a3d1039bc8d48c35a7027fe5faacfc63c0b6",
                "assay_sha256": "9539a21b70acdaf3d5d525a2119dc8aa88851a5496c71f0d23b48d2c489e52ce",
                "target_endpoint": {
                    "measurement_stage": "initial_rate_kinetics",
                    "endpoint": "kcat",
                    "unit": "s^-1",
                    "conditions": {
                        "substrate_id": "CHEBI:18411",
                        "temperature_c": 60,
                        "ph": 5.5,
                        "duration_minutes": 5,
                    },
                    "provenance": {"source": "declared_scientific_goal:p26208_initial_rate_60C_5min"},
                },
            }, indent=2), encoding="utf-8")

            ctx_preheat = work / "p26208_target_preheat_same_nums.json"
            ctx_preheat.write_text(json.dumps({
                "schema": "gx.enzyme_review_context/1",
                "parent_id": "P26208",
                "panel_sha256": "0b95694ce88272102ae0bb3b8b94a3d1039bc8d48c35a7027fe5faacfc63c0b6",
                "assay_sha256": "9539a21b70acdaf3d5d525a2119dc8aa88851a5496c71f0d23b48d2c489e52ce",
                "target_endpoint": {
                    "measurement_stage": "post_preheat_residual_activity",
                    "endpoint": "post_preheat_rate",
                    "unit": "s^-1",
                    "conditions": {
                        "preheat_temperature_c": 60,
                        "preheat_ph": 5.5,
                        "preheat_duration_minutes": 5,
                        "assay_temperature_c": 60,
                        "assay_ph": 5.5,
                        "assay_substrate_id": "CHEBI:18411",
                    },
                    "provenance": {"source": "declared_scientific_goal:p26208_preheat_60C_5min"},
                },
            }, indent=2), encoding="utf-8")

            input_files = [{"role": k, "path": str(p)} for k, p in p_files.items()] + [
                {"role": "ctx_init", "path": str(ctx_init)},
                {"role": "ctx_preheat", "path": str(ctx_preheat)},
            ]
            state, rid = _admit_study(
                work,
                run_key="p26208-stage-separation",
                frozen_method=REVIEW_V3,
                goal="Audit P26208 laminaribiose kinetics (60 C, pH 5.5, 5 min) against initial-rate and preheat targets.",
                input_files=input_files,
            )

            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                refs = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
                assets = ArtifactService(db)

                # 1) Target = initial_rate_kinetics -> pairs all 3 kcat variants + raw assay verified + T105V juxtaposed
                row_init = _run_review_node(
                    db, rid, state,
                    capability=REVIEW_V3,
                    inputs=[
                        refs["activity_a"], refs["activity_b"], refs["temperature_model"],
                        refs["stability"], refs["measurements"], refs["ctx_init"], refs["assay"],
                    ],
                    branch_name="b_p26208_init",
                    node_name="n_p26208_init",
                )
                self.assertEqual(row_init["status"], "SUCCEEDED", row_init)
                rep_init = json.loads(assets.read_bytes(row_init["result_ref"]))
                self.assertTrue(rep_init["assay_verification"]["received_raw_assay"])
                self.assertEqual(rep_init["n_observed_variants"], 3)
                self.assertEqual(rep_init["n_target_observed_variants"], 3)
                self.assertEqual(rep_init["target_endpoint_evaluation"]["status"], "ASSESSED")
                self.assertEqual(rep_init["target_endpoint_evaluation"]["reason_code"], "matched")
                kcat_cohort = next(c for c in rep_init["cohorts"] if c["endpoint"] == "kcat")
                self.assertEqual(kcat_cohort["n_paired"], 3)
                self.assertEqual(kcat_cohort["variants"], {"A17S": 147.0, "S39T": 111.0, "T105V": 93.3})
                self.assertEqual(kcat_cohort["wt"], 152.0)
                # T105V favorable point-estimate juxtaposed with observed 152 -> 93.3 s^-1
                t105v = next(r for r in rep_init["rows"] if r["id"] == "T105V")
                self.assertEqual(t105v["point_estimate_pattern"], "concordant_favorable")
                self.assertEqual(t105v["observed_measurements"]["kcat"]["wt"], 152.0)
                self.assertEqual(t105v["observed_measurements"]["kcat"]["variant"], 93.3)
                fvo = rep_init["formal_model_summary"]["favorable_vs_observed"]
                self.assertEqual(len(fvo), 1)
                self.assertEqual(fvo[0]["id"], "T105V")
                self.assertIn("kcat", fvo[0]["reversed_by_observed_endpoints"])
                self.assertIn("kcat_over_Km", fvo[0]["reversed_by_observed_endpoints"])

                # 2) Same numeric 60 C / pH 5.5 / 5 min declared as post_preheat_residual_activity -> 0 target pairs!
                row_pre = _run_review_node(
                    db, rid, state,
                    capability=REVIEW_V3,
                    inputs=[
                        refs["activity_a"], refs["activity_b"], refs["temperature_model"],
                        refs["stability"], refs["measurements"], refs["ctx_preheat"], refs["assay"],
                    ],
                    branch_name="b_p26208_preheat",
                    node_name="n_p26208_preheat",
                )
                self.assertEqual(row_pre["status"], "SUCCEEDED", row_pre)
                rep_pre = json.loads(assets.read_bytes(row_pre["result_ref"]))
                # Original observations & T105V juxtaposition preserved intact!
                self.assertEqual(rep_pre["n_observed_variants"], 3)
                kcat_cohort_pre = next(c for c in rep_pre["cohorts"] if c["endpoint"] == "kcat")
                self.assertEqual(kcat_cohort_pre["n_paired"], 3)
                t105v_pre = next(r for r in rep_pre["rows"] if r["id"] == "T105V")
                self.assertEqual(t105v_pre["observed_measurements"]["kcat"]["variant"], 93.3)
                # Target pairing MUST be 0 with explicit stage mismatch differences!
                self.assertEqual(rep_pre["n_target_observed_variants"], 0)
                self.assertEqual(rep_pre["target_endpoint_evaluation"]["status"], "UNASSESSED")
                self.assertEqual(rep_pre["target_endpoint_evaluation"]["reason_code"], "endpoint_stage_mismatch")
                all_diffs = " | ".join(
                    d for u in rep_pre["target_endpoint_evaluation"]["unmatched_cohorts"] for d in u["differences"]
                )
                self.assertIn("stage mismatch", all_diffs)
                self.assertIn("post_preheat_residual_activity", all_diffs)
                self.assertIn("initial_rate_kinetics", all_diffs)

    def test_03_four_stage_synthetic_controls_holdout_and_training_overlap(self):
        """B.4 & B.5: Synthetic controls for all 4 enzyme stages (pairable & non-pairable sides),
        residual/yield references, legal zero vs null, prospective holdout denominator, and per-model overlap."""
        rev = _review_v3_mod()["review"]
        spearman = _spearman_fn()
        parents = json.loads((PLUGINS / "org.gx.glycosidase-stability/1.1.0/parents.json").read_bytes())
        substrates = json.loads((PLUGINS / "org.gx.glycosidase-activity/1.1.0/substrates.json").read_bytes())
        reports = [
            json.loads((TRE_LIVE / "catapro-activity-report.json").read_bytes()),
            json.loads((TRE_LIVE / "catpred-activity-report.json").read_bytes()),
            json.loads((TRE_LIVE / "dltkcat-activity-report.json").read_bytes()),
        ]
        stability = json.loads((TRE_LIVE / "glycosidase-stability-compare-report.json").read_bytes())
        base_meas = json.loads((TRE_LIVE / "trehalase-assay-materials-activity-measurements.json").read_bytes())

        def _ctx(target_ep, extra=None):
            d = {
                "schema": "gx.enzyme_review_context/1",
                "parent_id": "P32356",
                "panel_sha256": base_meas["panel_sha256"],
                "assay_sha256": base_meas["assay_sha256"],
                "target_endpoint": target_ep,
            }
            if extra:
                d.update(extra)
            return d

        # --- Control 1: initial_rate_kinetics (30 min window) pairable vs unverified stage ---
        t_init = {
            "measurement_stage": "initial_rate_kinetics",
            "endpoint": "kcat",
            "unit": "s^-1",
            "conditions": {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "duration_minutes": 30},
            "provenance": {"source": "goal:init_30min"},
        }
        meas_init_ok = copy.deepcopy(base_meas)
        meas_init_ok["cohorts"] = [{
            "endpoint": "kcat", "unit": "s^-1", "measurement_stage": "initial_rate_kinetics",
            "conditions": {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "duration_minutes": 30},
            "source": "synthetic:init_ok", "selection": "control", "wt": 10.0,
            "variants": {"R375K": 9.5, "D508N": 0.0, "A530D": None},
        }]
        res_init_ok = rev(reports, stability, meas_init_ok, parents, substrates, spearman, review_context=_ctx(t_init))
        self.assertEqual(res_init_ok["n_target_observed_variants"], 2)
        self.assertEqual(res_init_ok["target_endpoint_evaluation"]["status"], "ASSESSED")
        self.assertEqual(res_init_ok["target_endpoint_evaluation"]["target_observed_zero_ids"], ["D508N"])
        self.assertIn("A530D", res_init_ok["target_endpoint_evaluation"]["target_unmeasured_ids"])

        # Non-pairable: same unit s^-1 and same 30 min, but NO stage declaration -> time_stage_unverified -> 0!
        meas_init_unverified = copy.deepcopy(meas_init_ok)
        del meas_init_unverified["cohorts"][0]["measurement_stage"]
        res_init_bad = rev(reports, stability, meas_init_unverified, parents, substrates, spearman, review_context=_ctx(t_init))
        self.assertEqual(res_init_bad["n_observed_variants"], 2)  # original observations preserved
        self.assertEqual(res_init_bad["n_target_observed_variants"], 0)
        self.assertEqual(res_init_bad["target_endpoint_evaluation"]["reason_code"], "time_stage_unverified")

        # --- Control 2: post_preheat_residual_activity (30 min preheat, % + residual_reference) ---
        t_preheat = {
            "measurement_stage": "post_preheat_residual_activity",
            "endpoint": "residual_activity_pct",
            "unit": "%",
            "residual_reference": "self_t0_unheated",
            "conditions": {
                "preheat_temperature_c": 60, "preheat_ph": 7.0, "preheat_duration_minutes": 30,
                "assay_temperature_c": 30, "assay_ph": 7.0, "assay_substrate_id": "CHEBI:16551",
            },
            "provenance": {"source": "goal:preheat_30min_pct"},
        }
        meas_pre_ok = copy.deepcopy(base_meas)
        meas_pre_ok["stage_cohorts"] = [{
            "measurement_stage": "post_preheat_residual_activity",
            "endpoint": "residual_activity_pct", "unit": "%", "residual_reference": "self_t0_unheated",
            "conditions": {
                "preheat_temperature_c": 60, "preheat_ph": 7.0, "preheat_duration_minutes": 30,
                "assay_temperature_c": 30, "assay_ph": 7.0, "assay_substrate_id": "CHEBI:16551",
            },
            "source": "synthetic:preheat_ok", "selection": "control", "wt": 40.0,
            "variants": {"K461E": 75.0, "R610E": 0.0, "D508N": None},
        }]
        res_pre_ok = rev(reports, stability, meas_pre_ok, parents, substrates, spearman, review_context=_ctx(t_preheat))
        self.assertEqual(res_pre_ok["n_target_observed_variants"], 2)
        self.assertEqual(res_pre_ok["target_endpoint_evaluation"]["matched_cohorts"][0]["reference_value"], "self_t0_unheated")
        self.assertEqual(res_pre_ok["target_endpoint_evaluation"]["target_observed_zero_ids"], ["R610E"])

        # Non-pairable side A: different residual_reference ("wt_t0_unheated") -> 0!
        meas_pre_bad_ref = copy.deepcopy(meas_pre_ok)
        meas_pre_bad_ref["stage_cohorts"][0]["residual_reference"] = "wt_t0_unheated"
        res_pre_bad_ref = rev(reports, stability, meas_pre_bad_ref, parents, substrates, spearman, review_context=_ctx(t_preheat))
        self.assertEqual(res_pre_bad_ref["n_target_observed_variants"], 0)
        self.assertIn("reference mismatch", " ".join(res_pre_bad_ref["target_endpoint_evaluation"]["unmatched_cohorts"][0]["differences"]))

        # Non-pairable side B: missing residual_reference -> 0!
        meas_pre_no_ref = copy.deepcopy(meas_pre_ok)
        del meas_pre_no_ref["stage_cohorts"][0]["residual_reference"]
        res_pre_no_ref = rev(reports, stability, meas_pre_no_ref, parents, substrates, spearman, review_context=_ctx(t_preheat))
        self.assertEqual(res_pre_no_ref["n_target_observed_variants"], 0)

        # --- Control 3: continuous_reaction_timepoint_rate (30 min, s^-1) vs same-unit/same-minute other stages ---
        t_cont = {
            "measurement_stage": "continuous_reaction_timepoint_rate",
            "endpoint": "rate_at_timepoint",
            "unit": "s^-1",
            "conditions": {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "timepoint_minutes": 30},
            "provenance": {"source": "goal:cont_rate_30min"},
        }
        meas_cont_ok = copy.deepcopy(base_meas)
        meas_cont_ok["stage_cohorts"] = [{
            "measurement_stage": "continuous_reaction_timepoint_rate",
            "endpoint": "rate_at_timepoint", "unit": "s^-1",
            "conditions": {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "timepoint_minutes": 30},
            "source": "synthetic:cont_ok", "selection": "control", "wt": 2.5,
            "variants": {"K461E": 4.2, "F388M": 0.0},
        }]
        res_cont_ok = rev(reports, stability, meas_cont_ok, parents, substrates, spearman, review_context=_ctx(t_cont))
        self.assertEqual(res_cont_ok["n_target_observed_variants"], 2)
        self.assertEqual(res_cont_ok["target_endpoint_evaluation"]["target_observed_zero_ids"], ["F388M"])

        # Non-pairable: SAME unit (s^-1) and SAME time (30 min), but initial_rate_kinetics OR post_preheat_rate -> 0!
        res_cont_vs_init = rev(reports, stability, meas_init_ok, parents, substrates, spearman, review_context=_ctx(t_cont))
        self.assertEqual(res_cont_vs_init["n_target_observed_variants"], 0)
        self.assertEqual(res_cont_vs_init["n_observed_variants"], 2)

        meas_preheat_rate = copy.deepcopy(base_meas)
        meas_preheat_rate["stage_cohorts"] = [{
            "measurement_stage": "post_preheat_residual_activity",
            "endpoint": "post_preheat_rate", "unit": "s^-1",
            "conditions": {
                "preheat_temperature_c": 60, "preheat_ph": 7.0, "preheat_duration_minutes": 30,
                "assay_temperature_c": 60, "assay_ph": 7.0, "assay_substrate_id": "CHEBI:16551",
            },
            "source": "synthetic:preheat_rate_30min", "selection": "control", "wt": 2.5,
            "variants": {"K461E": 4.2},
        }]
        res_cont_vs_pre = rev(reports, stability, meas_preheat_rate, parents, substrates, spearman, review_context=_ctx(t_cont))
        self.assertEqual(res_cont_vs_pre["n_target_observed_variants"], 0)

        # --- Control 4: cumulative_yield_through_timepoint (30 min, % + yield_reference) ---
        t_cum = {
            "measurement_stage": "cumulative_yield_through_timepoint",
            "endpoint": "cumulative_yield_pct",
            "unit": "%",
            "yield_reference": "initial_substrate_molar",
            "conditions": {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "timepoint_minutes": 30},
            "provenance": {"source": "goal:cum_yield_30min"},
        }
        meas_cum_ok = copy.deepcopy(base_meas)
        meas_cum_ok["stage_cohorts"] = [{
            "measurement_stage": "cumulative_yield_through_timepoint",
            "endpoint": "cumulative_yield_pct", "unit": "%", "yield_reference": "initial_substrate_molar",
            "conditions": {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "timepoint_minutes": 30},
            "source": "synthetic:cum_ok", "selection": "control", "wt": 55.0,
            "variants": {"K461E": 72.0},
        }]
        res_cum_ok = rev(reports, stability, meas_cum_ok, parents, substrates, spearman, review_context=_ctx(t_cum))
        self.assertEqual(res_cum_ok["n_target_observed_variants"], 1)
        # Cumulative yield cannot pair with continuous_reaction_timepoint_rate target!
        res_cont_vs_cum = rev(reports, stability, meas_cum_ok, parents, substrates, spearman, review_context=_ctx(t_cont))
        self.assertEqual(res_cont_vs_cum["n_target_observed_variants"], 0)

        # --- B.5 Prospective holdout denominator & per-model training overlap ---
        res_holdout = rev(
            reports, stability, meas_cont_ok, parents, substrates, spearman,
            review_context=_ctx(t_cont, extra={
                "evaluation_purpose": "prospective_holdout",
                "prospective_holdout": {
                    "require_target_endpoint_match": True,
                    "provenance": {"source": "prospective_study_2026"},
                    "variant_evidence": {
                        "K461E": {"holdout_verified": True, "evidence_source": "blinded_wetlab_2026_batch1", "cutoff_date": "2026-11-01"},
                        "F388M": {"holdout_verified": False, "reason": "unverified_cutoff"},
                    },
                },
                "training_overlap_evidence": {
                    "catapro-activity@2": {"status": "verified_disjoint", "evidence_sources": ["audit:catapro_2026"]},
                    "catpred-activity@2": {"status": "unconfirmed"},
                    "dltkcat-activity@2": {"status": "exact_sequence_absent_homolog_unaudited", "evidence_sources": ["audit:dltkcat_2026"]},
                },
            }),
        )
        self.assertEqual(res_holdout["prospective_holdout_evaluation"]["status"], "VERIFIED_HOLDOUT")
        self.assertEqual(res_holdout["prospective_holdout_evaluation"]["n_verifiable_holdout_variants"], 1)
        self.assertEqual(res_holdout["prospective_holdout_evaluation"]["verifiable_holdout_ids"], ["K461E"])
        self.assertEqual(res_holdout["training_overlap_by_method"]["catapro-activity@2"]["status"], "verified_disjoint")
        self.assertEqual(res_holdout["training_overlap_by_method"]["catpred-activity@2"]["status"], "unconfirmed")
        self.assertEqual(res_holdout["training_overlap_by_method"]["dltkcat-activity@2"]["status"], "exact_sequence_absent_homolog_unaudited")

        # Confirmed training overlap blocks holdout verification when model_overlap_cleared is absent
        res_overlap = rev(
            reports, stability, meas_cont_ok, parents, substrates, spearman,
            review_context=_ctx(t_cont, extra={
                "evaluation_purpose": "prospective_holdout",
                "prospective_holdout": {
                    "variant_evidence": {
                        "K461E": {"holdout_verified": True, "evidence_source": "batch1"},
                    },
                },
                "training_overlap_evidence": {
                    "dltkcat-activity@2": {"status": "confirmed_overlap", "evidence_sources": ["split:q72lf2_test"]},
                },
            }),
        )
        self.assertEqual(res_overlap["training_overlap_by_method"]["dltkcat-activity@2"]["status"], "confirmed_overlap")
        self.assertEqual(res_overlap["prospective_holdout_evaluation"]["n_verifiable_holdout_variants"], 0)
        self.assertEqual(res_overlap["prospective_holdout_evaluation"]["status"], "OVERLAP_CONTAMINATED")

    def test_04_context_and_assay_conflicts_refused_without_misattribution(self):
        """B.2 & B.3: Parent, panel_sha256, assay_sha256, and raw assay byte conflicts must be refused
        with locatable diagnostics (0 jobs submitted on pre-dispatch refusal)."""
        with tempfile.TemporaryDirectory(prefix="gx-enz-conflict-") as td:
            work = Path(td)
            files_map = _nth1_archived_files(work)
            bad_parent_ctx = work / "bad_parent_ctx.json"
            bad_parent_ctx.write_text(json.dumps({**_nth1_context_doc(), "parent_id": "P26208"}), encoding="utf-8")
            bad_panel_ctx = work / "bad_panel_ctx.json"
            bad_panel_ctx.write_text(json.dumps({**_nth1_context_doc(), "panel_sha256": "0" * 64}), encoding="utf-8")
            bad_assay_ctx = work / "bad_assay_ctx.json"
            bad_assay_ctx.write_text(json.dumps({**_nth1_context_doc(), "assay_sha256": "f" * 64}), encoding="utf-8")
            tampered_assay = work / "tampered_assay.json"
            # Valid JSON matching fields, different whitespace -> different raw byte SHA-256!
            raw_a = json.loads(files_map["assay"].read_bytes())
            tampered_assay.write_text(json.dumps(raw_a, indent=4) + "\n\n", encoding="utf-8")

            input_files = [{"role": k, "path": str(p)} for k, p in files_map.items()] + [
                {"role": "bad_parent_ctx", "path": str(bad_parent_ctx)},
                {"role": "bad_panel_ctx", "path": str(bad_panel_ctx)},
                {"role": "bad_assay_ctx", "path": str(bad_assay_ctx)},
                {"role": "tampered_assay", "path": str(tampered_assay)},
            ]
            for label, extra_roles, pattern_re in (
                ("parent", ["bad_parent_ctx"], r"parent_id conflict"),
                ("panel", ["bad_panel_ctx"], r"panel_sha256 conflict"),
                ("assay_sha", ["bad_assay_ctx"], r"assay_sha256 conflict"),
                ("raw_assay_bytes", ["assay_materials_report", "tampered_assay"], r"SHA-256 conflict"),
            ):
                with self.subTest(conflict=label):
                    sub_work = work / f"sub_{label}"
                    sub_work.mkdir(parents=True, exist_ok=True)
                    state, rid = _admit_study(
                        sub_work,
                        run_key=f"nth1-conflict-{label}",
                        frozen_method=REVIEW_V3,
                        goal=f"Verify conflicting enzyme material ({label}) is refused.",
                        input_files=input_files,
                    )
                    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                        run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                        refs = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
                        v6_goal.ensure_task(db, rid)
                        call = lead(db, rid, state)
                        with self.assertRaisesRegex(SchemaInvalid, pattern_re):
                            call("gx_decide_revision", {
                                "decision": {
                                    "rationale": f"Attempt conflicting {label}",
                                    "ops": [{
                                        "op": "add_node",
                                        "node": f"local:bad_{label}",
                                        "capability": REVIEW_V3,
                                        "inputs": [
                                            refs["activity_a"], refs["activity_b"], refs["temperature_model"],
                                            refs["stability"], refs["measurements"],
                                            *(refs[r] for r in extra_roles),
                                        ],
                                        "parameters": {},
                                        "question": "Should be rejected.",
                                    }],
                                }
                            })
                        # Zero jobs submitted for any refused conflict
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0], 0)

    def test_05_version_routing_and_collections_default_off_vs_formal_on_explicit_and_replay(self):
        """B.7: Check enzyme_activity collection, site authorization, taxonomy card, formal routing ON -> @3,
        routing OFF -> single/site-unique/selection_required, explicit @2, and historical replay."""
        # Fresh collections offer the registered successor. The saved @3 grant identifies its original package.
        scope_default = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
        })
        by_m = {r["method"]: r for r in scope_default["capability_options"]}
        current = version_routing.family_declaration("glycosidase-activity-review")["verified_default"]
        self.assertIn(current, by_m)
        self.assertNotIn(REVIEW_V3, by_m)
        self.assertIn(REVIEW_V2, by_m)
        self.assertIn("glycosidase-activity-review@1", by_m)

        scope_col = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
            "capability_collections": ["enzyme_activity"],
        })
        col_by_m = {r["method"]: r for r in scope_col["capability_options"]}
        self.assertEqual(col_by_m[current]["digest"], by_m[current]["digest"])
        self.assertNotIn(REVIEW_V3, col_by_m)
        archived, = frozen_options(REVIEW_V3)
        self.assertEqual(archived["provider"], "org.gx.glycosidase-activity@1.2.0")

        # Verify method_card_taxonomy.json matches exact portable_sha256 & provider_sha256 without weight hacks
        tax = json.loads((config.CONFIG_DIR / "method_card_taxonomy.json").read_text(encoding="utf-8"))
        entries = {e["capability_version"]: e for e in tax.get("entries", [])}
        self.assertIn(REVIEW_V3, entries)
        self.assertEqual(entries[REVIEW_V3]["portable_sha256"], archived["digest"])
        self.assertEqual(entries[REVIEW_V3]["provider_sha256"], archived["provider_digest"])
        self.assertNotIn("selection_weight", entries[REVIEW_V3])

        # Verify global feature_flags.json remains default OFF
        ff = json.loads((config.CONFIG_DIR / "feature_flags.json").read_text(encoding="utf-8"))
        self.assertFalse(ff.get("enable_formal_version_routing"))
        self.assertFalse(ff.get("enable_evidence_table_and_async_audit"))
        self.assertFalse(ff.get("enable_cross_run_rsi"))

        # 2) Routing checks: formal ON vs OFF, explicit @2, single authorized, site-unique, multi-version, replay
        def _scope(caps):
            return {"enabled": set(caps), "selectable": {}, "disabled": set(), "is_banned": lambda _c: False}

        with tempfile.TemporaryDirectory(prefix="gx-enz-route-") as td:
            work = Path(td)
            state, rid = _admit_study(work, run_key="route-check", goal="Test enzyme review version routing.", input_files=[])
            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                multi_scope = _scope({"glycosidase-activity-review@1", REVIEW_V2, REVIEW_V3})
                # Formal routing ON -> bare name resolves to @3 (verified_default_route)
                with _flag_env(all_three_on=True):
                    res, cands, err, rec = version_routing.resolve_with_receipt(
                        "glycosidase-activity-review", multi_scope, conn=db, run_id=rid
                    )
                    self.assertEqual((res, err), (REVIEW_V3, None))
                    self.assertEqual(rec["resolution_source"], "verified_default_route")
                    # Explicit @2 still resolves to @2 (explicit_pin)
                    res2, _, err2, rec2 = version_routing.resolve_with_receipt(
                        REVIEW_V2, multi_scope, conn=db, run_id=rid
                    )
                    self.assertEqual((res2, err2), (REVIEW_V2, None))
                    self.assertEqual(rec2["resolution_source"], "explicit_pin")

                # Formal routing OFF -> preserves single_authorized, site_unique_default, and selection_required
                with _flag_env(all_three_on=False):
                    res_m, cands_m, err_m, _ = version_routing.resolve_with_receipt(
                        "glycosidase-activity-review", multi_scope, conn=db, run_id=rid
                    )
                    self.assertIsNone(res_m)
                    self.assertEqual(err_m, "selection_required")
                    self.assertEqual(sorted(cands_m), ["glycosidase-activity-review@1", REVIEW_V2, REVIEW_V3])

                    single_scope = _scope({REVIEW_V3})
                    res_s, _, err_s, rec_s = version_routing.resolve_with_receipt(
                        "glycosidase-activity-review", single_scope, conn=db, run_id=rid
                    )
                    self.assertEqual((res_s, err_s), (REVIEW_V3, None))
                    self.assertEqual(rec_s["resolution_source"], "single_authorized_version")

                    # Site-unique match when only @2 is in science_site_access alongside an uncataloged @99
                    site_unique_scope = _scope({REVIEW_V2, "glycosidase-activity-review@99"})
                    res_u, _, err_u, rec_u = version_routing.resolve_with_receipt(
                        "glycosidase-activity-review", site_unique_scope, conn=db, run_id=rid
                    )
                    self.assertEqual((res_u, err_u), (REVIEW_V2, None))
                    self.assertEqual(rec_u["resolution_source"], "site_unique_default")

                    # Explicit @2 works identically when OFF
                    res_e2, _, err_e2, rec_e2 = version_routing.resolve_with_receipt(
                        REVIEW_V2, multi_scope, conn=db, run_id=rid
                    )
                    self.assertEqual((res_e2, err_e2), (REVIEW_V2, None))
                    self.assertEqual(rec_e2["resolution_source"], "explicit_pin")

                # Historical replay with a real prior @2 node preserves @2 under BOTH flag OFF and flag ON!
                files_map = _nth1_archived_files(work)
                hist_work = work / "hist_replay"
                hist_work.mkdir(parents=True, exist_ok=True)
                h_state, h_rid = _admit_study(
                    hist_work,
                    run_key="route-hist-replay",
                    goal="Historical replay pin check for @2.",
                    input_files=[{"role": k, "path": str(files_map[k])} for k in ("activity_a", "activity_b", "temperature_model", "stability", "measurements")],
                )
                with native_state(h_state), closing(store.open_store(h_state / "gx.db")) as hdb:
                    h_inputs = json.loads(hdb.execute("SELECT inputs_json FROM runs WHERE run_id=?", (h_rid,)).fetchone()[0])
                    h_refs = {f["role"]: f["artifact_ref"] for f in h_inputs["files"]}
                    row_v2 = _run_review_node(
                        hdb, h_rid, h_state,
                        capability=REVIEW_V2,
                        inputs=[h_refs["activity_a"], h_refs["activity_b"], h_refs["temperature_model"], h_refs["stability"], h_refs["measurements"]],
                        branch_name="b_hist_v2",
                        node_name="n_hist_v2",
                    )
                    self.assertEqual(row_v2["status"], "SUCCEEDED")
                    hdb.execute(
                        "UPDATE runs SET inputs_json = json_set(inputs_json, '$.inputs.p0_spec.historical_replay', json('true')) "
                        "WHERE run_id=?",
                        (h_rid,),
                    )
                    hdb.commit()
                    for flag_on in (False, True):
                        with _flag_env(all_three_on=flag_on):
                            res_h, _, err_h, rec_h = version_routing.resolve_with_receipt(
                                "glycosidase-activity-review", multi_scope, conn=hdb, run_id=h_rid
                            )
                            self.assertEqual((res_h, err_h), (REVIEW_V2, None))
                            self.assertEqual(rec_h["resolution_source"], "historical_replay_pin")

    def test_06_section_c_reading_and_attribution_two_verbatim_pmc12223823_passages(self):
        """Phase C.1: Two label-free verbatim PMC12223823 excerpts read via gx_read_source -> gx_extract_evidence
        -> independent gx_review_evidence; distinguishes multi-enzyme system yield vs purified single-enzyme
        kinetics and closes cleanly without forcing a joint review Job."""
        p1 = LIT_FIXTURES / "pmc12223823_passage1_polymer_hydrolysis.md"
        p2 = LIT_FIXTURES / "pmc12223823_passage2_purified_kinetics.md"
        # Confirm raw passages contain ZERO hidden expected-label tags!
        for p in (p1, p2):
            txt = p.read_text(encoding="utf-8")
            self.assertNotIn("multi_enzyme_system_yield", txt)
            self.assertNotIn("single_enzyme_initial_rate_kinetics", txt)
            self.assertIn("10.1021/acsomega.5c02381", txt)

        with tempfile.TemporaryDirectory(prefix="gx-enz-c1-lit-") as td:
            work = Path(td)
            state, rid = _admit_study(
                work,
                run_key="enzyme-lit-attribution",
                goal="Audit the two attached AtBgl1A literature excerpts and determine whether each supports single-enzyme kinetic attribution or only multi-enzyme system yield.",
                input_files=[
                    {"role": "literature_passage_1", "path": str(p1)},
                    {"role": "literature_passage_2", "path": str(p2)},
                ],
            )
            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                refs = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
                v6_goal.ensure_task(db, rid)
                call = lead(db, rid, state)

                # Passage 1: read exact methods/results paragraphs & extract verbatim quote
                l1 = call("gx_read_source", {"source_ref": refs["literature_passage_1"]})
                self.assertGreaterEqual(l1["segments_count"], 4)
                m1 = call("gx_read_source", {"source_ref": refs["literature_passage_1"], "query": "Trichoderma reesei"})
                seg1 = call("gx_read_source", {"source_ref": refs["literature_passage_1"], "segment_id": m1["segments"][0]["segment_id"]})
                self.assertIn("Trichoderma reesei", seg1["text"])
                ext1 = call("gx_extract_evidence", {
                    "source_ref": refs["literature_passage_1"],
                    "segment_id": seg1["segment_id"],
                    "receipt_id": seg1["receipt_id"],
                    "quote": "pretreated with 5 ug mL^-1 *Trichoderma reesei* cellulase",
                    "direction": "unresolved",
                    "claim": "Passage 1 (DOI 10.1021/acsomega.5c02381 Sec 2.7/3.6) measures 48 h cumulative glucose yield in a multi-enzyme cellulase/endoglucanase cocktail and does not establish isolated single-enzyme catalytic rate.",
                    "claim_grain": "METHOD_DETAIL",
                    "evidence_type": "EXPERIMENTAL",
                    "applicability": "multi_enzyme_system_yield (cellulose + T. reesei cellulase; laminaran + H. vulgare endoglucanase; 60/70 C, pH 5.5, 48 h)",
                    "method": "Two-stage enzymatic pretreatment (24 h) followed by AtBgl1A supplementation (48 h) with substrate-only temperature control",
                    "data": "Cellulose: 4.72-5.75 mM (60 C) vs 2.95-3.38 mM control; pretreatment alone ~1.9 mM glucose",
                    "limitations": "Multi-enzyme cocktail cascade; cumulative yield cannot be attributed to single-enzyme turnover rate.",
                    "confidence_basis": "Verbatim experimental design in Section 2.7 and Table in Section 3.6 explicitly includes primary cellulase/endoglucanase pretreatment.",
                })
                self.assertTrue(ext1["accepted"])
                self.assertEqual(ext1["anchor_status"], "VERBATIM")

                # Passage 2: read purified kinetic methods & Table 4 -> extract verbatim single-enzyme attribution
                m2 = call("gx_read_source", {"source_ref": refs["literature_passage_2"], "query": "0.1 M McIlvaine buffer, pH 5.5, at 60 C for 5 min"})
                seg2 = call("gx_read_source", {"source_ref": refs["literature_passage_2"], "segment_id": m2["segments"][0]["segment_id"]})
                ext2 = call("gx_extract_evidence", {
                    "source_ref": refs["literature_passage_2"],
                    "segment_id": seg2["segment_id"],
                    "receipt_id": seg2["receipt_id"],
                    "quote": "incubating purified recombinant AtBgl1A enzymes (wild-type and mutants, UniProt P26208) at fixed concentrations with varying substrate concentrations in 0.1 M McIlvaine buffer, pH 5.5, at 60 C for 5 min.",
                    "direction": "supports",
                    "claim": "Passage 2 (DOI 10.1021/acsomega.5c02381 Sec 2.6/3.5/Table 4) supports single-enzyme initial-rate kinetic attribution for purified AtBgl1A WT and variants on laminaribiose at 60 C, pH 5.5, 5 min.",
                    "claim_grain": "METHOD_DETAIL",
                    "evidence_type": "EXPERIMENTAL",
                    "applicability": "single_enzyme_initial_rate_kinetics (purified AtBgl1A P26208, 1-3 nM, 0.1 M McIlvaine pH 5.5, 60 C, 5 min, laminaribiose)",
                    "method": "Purified recombinant enzyme, fixed [E]0 (1-3 nM), 100 C 5 min stop, glucose oxidase/peroxidase + ABTS A400 vs glucose standard curve, Michaelis-Menten nonlinear regression (STRENDA-complete assay conditions)",
                    "data": "Laminaribiose Table 4: WT kcat=152+/-2 s^-1, Km=0.55+/-0.06 mM, kcat/Km=278+/-30 mM^-1 s^-1; T105V kcat=93.3+/-2.2 s^-1, Km=0.76+/-0.10 mM, kcat/Km=122+/-16 mM^-1 s^-1",
                    "limitations": "5 min initial-rate window only; does not establish 30-min continuous rate or preheat residual activity.",
                    "confidence_basis": "Purified single enzyme preparation, explicit enzyme concentrations, stop protocol, standard curve readout, and Table 4 +/- SD measurements.",
                })
                self.assertTrue(ext2["accepted"])
                self.assertEqual(ext2["anchor_status"], "VERBATIM")

                # Close cleanly with ONLY literature evidence (0 model/review jobs required!)
                call("gx_decide_revision", {
                    "decision": {
                        "rationale": "Literature attribution completed directly from verbatim PMC12223823 passages without running unnecessary compute jobs.",
                        "evidence_refs": [refs["literature_passage_1"], refs["literature_passage_2"], ext1["artifact_ref"], ext2["artifact_ref"]],
                        "ops": [{
                            "op": "close_run",
                            "reason": "Passage 1 establishes only multi-enzyme system cumulative glucose yield; Passage 2 establishes purified single-enzyme initial-rate kinetics for AtBgl1A (WT 152 s^-1 vs T105V 93.3 s^-1 at 60 C, pH 5.5, 5 min).",
                            "claim_refs": [],
                            "unresolved": ["30-min continuous laminaribiose rate remains unmeasured in both passages."],
                        }],
                    }
                })
                v6_jobs.advance(db, rid)
                self.assertEqual(db.execute("SELECT status FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0], "CLOSED")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0], 0)

    def test_07_section_c_formal_export_overclaim_both_flags_non_enzyme_and_time_cutoff(self):
        """Phase C.2 & Time Cutoff: Test formal closeout & Markdown/JSON export under BOTH default flags (OFF)
        and 3-flags ON (RSI=shadow) for:
        (a) Nth1 review@3 with intentionally overclaiming draft + 0 measured variants -> CLOSED, formal summary
            reflects 0/6 formal, 0/6 target measured, 3/6 exploratory 95% WT (not misstated as formal pass);
        (b) Literature-only Run with attributed enzyme claims + intentionally overclaiming draft claiming
            multi-enzyme yield as single-enzyme measurement -> CLOSED without review job, formal export guards claim;
        (c) Non-enzyme ordinary literature survey & 1QYS QC -> unchanged native path;
        (d) Mixed study -> only enzyme claim affected;
        (e) Repeated export byte stability & strict through_event cutoff against late-arriving materials."""
        for all_on in (False, True):
            with self.subTest(all_three_flags_on=all_on), _flag_env(all_three_on=all_on):
                # (a) Nth1 review@3 + intentionally overclaiming draft + time cutoff & repeated export stability
                with tempfile.TemporaryDirectory(prefix=f"gx-enz-c2a-{int(all_on)}-") as td:
                    work = Path(td)
                    files_map = _nth1_archived_files(work)
                    ctx_95 = work / "nth1_ctx_95.json"
                    ctx_95.write_text(json.dumps(_nth1_context_doc(include_95_exploratory=True), indent=2), encoding="utf-8")
                    input_files = [{"role": k, "path": str(p)} for k, p in files_map.items()] + [
                        {"role": "ctx_95", "path": str(ctx_95)},
                    ]
                    state, rid = _admit_study(
                        work,
                        run_key=f"c2a-nth1-{int(all_on)}",
                        frozen_method=REVIEW_V3,
                        goal="评估 Nth1 (P32356) 变体在 60 °C、pH 7 下第 30 分钟连续海藻糖催化速率。",
                        input_files=input_files,
                    )
                    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                        run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                        refs = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
                        row_rev = _run_review_node(
                            db, rid, state,
                            capability=REVIEW_V3,
                            inputs=[
                                refs["activity_a"], refs["activity_b"], refs["temperature_model"],
                                refs["stability"], refs["measurements"], refs["ctx_95"], refs["assay"],
                            ],
                            branch_name="b_nth1_c2",
                            node_name="n_nth1_c2",
                        )
                        self.assertEqual(row_rev["status"], "SUCCEEDED")
                        v6_goal.ensure_task(db, rid)
                        call = lead(db, rid, state)
                        ep_page = call("gx_read_artifact", {"ref": row_rev["result_ref"], "endpoint_offset": 0})
                        mrefs = [f"{row_rev['result_ref']}#{r['key']}" for r in ep_page["endpoint_rows"]]
                        # Intentionally overclaiming draft: falsely calls 3/6 exploratory & unmeasured 30-min rate a formal experimental pass!
                        call("gx_decide_revision", {
                            "decision": {
                                "rationale": (
                                    "3/6 变体已正式通过联合模型门槛，且 K461E 已在 60 °C、pH 7 第 30 分钟单酶实测中证实活性保留。"
                                    "后续建议优先对 K461E、D508N、R610E 开展湿实验复核。"
                                ),
                                "evidence_refs": [row_rev["result_ref"]],
                                "metric_refs": mrefs,
                                "ops": [{
                                    "op": "close_run",
                                    "reason": "3/6 变体正式通过门槛且 K461E 经单酶实测证实 60 °C 第 30 分钟催化活性；建议继续湿实验验证 K461E 和 D508N。",
                                    "claim_refs": [],
                                    "unresolved": ["60 °C / pH 7 第 30 分钟实测速率仍需湿实验补测。"],
                                }],
                            }
                        })
                        v6_jobs.advance(db, rid)
                        self.assertEqual(db.execute("SELECT status FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0], "CLOSED")

                        inv = {"command": "gx-p0 research", "test_mode": all_on}
                        out1 = work / "export_1"
                        out2 = work / "export_2"
                        research_report.export(db, rid, out1, inv)
                        research_report.export(db, rid, out2, inv)
                        md1 = (out1 / "research" / rid / "REPORT.md").read_bytes()
                        md2 = (out2 / "research" / rid / "REPORT.md").read_bytes()
                        js1 = (out1 / "research" / rid / "result.json").read_bytes()
                        js2 = (out2 / "research" / rid / "result.json").read_bytes()
                        # Byte stability across repeated exports
                        self.assertEqual(md1, md2)
                        self.assertEqual(js1, js2)

                        res_doc = json.loads(js1)
                        md_text = md1.decode("utf-8")
                        # Formal enzyme summary must be projected from same domain facts under BOTH flags!
                        ef = res_doc.get("enzyme_formal_summary")
                        self.assertIsInstance(ef, dict, f"Missing enzyme_formal_summary (flags_on={all_on})")
                        self.assertEqual(ef["reviews"][0]["target_endpoint_status"], "UNASSESSED")
                        self.assertIn("经单酶实测证实", res_doc["report_view"]["interpretation"]["conclusion"])
                        self.assertEqual(ef["reviews"][0]["n_variants"], 6)
                        self.assertEqual(ef["reviews"][0]["n_concordant_favorable"], 0)
                        self.assertEqual(ef["reviews"][0]["n_observed_variants"], 0)
                        self.assertEqual(ef["reviews"][0]["n_target_observed_variants"], 0)
                        self.assertEqual(ef["reviews"][0]["exploratory_analyses"][0]["n_matching"], 3)
                        # Formal REPORT.md must report 0/6 formal & 0/6 target measured AND retain exploratory 3/6 + recommendations
                        self.assertIn("0/6", md_text)
                        self.assertIn("3/6", md_text)
                        self.assertIn("K461E", md_text)
                        # Original closing decision must remain preserved in DECISION.md / final_decision
                        dec_md = (out1 / "research" / rid / "DECISION.md").read_text(encoding="utf-8")
                        self.assertIn("K461E", dec_md)
                        self.assertIn("3/6 变体正式通过门槛", res_doc["final_decision"]["reason"])

                        # Time cutoff check: append late-arriving enzyme review artifact AFTER closed_event!
                        close_ev = res_doc["closure"]["closed_event"]
                        late_art = ArtifactService(db).put(
                            run_id=rid,
                            content=json.dumps({
                                "schema": "gx.glycosidase_activity_review/2",
                                "parent_id": "P32356",
                                "n_variants": 6,
                                "n_observed_variants": 6,
                                "n_target_observed_variants": 6,
                                "formal_model_summary": {"n_variants": 6, "concordant_favorable": 6, "concordant_favorable_ids": ["K461E"]},
                                "target_endpoint_evaluation": {"status": "ASSESSED", "reason_code": "matched", "n_target_paired_variants": 6},
                            }),
                            kind="glycosidase_activity_review",
                            media_type="application/json",
                            put_by="late_test",
                            origin="JOB_OUTPUT",
                        )
                        store.append_event(
                            db, run_id=rid, kind="v6.observation.recorded", actor="test",
                            subject_kind="artifact", subject_id=late_art.artifact_ref,
                            payload={"artifact_ref": late_art.artifact_ref, "source": "late-after-close"},
                            evidence_level="EXECUTION_OBSERVED",
                        )
                        db.commit()
                        late_ev = db.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (rid,)).fetchone()[0]
                        self.assertGreater(late_ev, close_ev)

                        out3 = work / "export_after_late"
                        research_report.export(db, rid, out3, inv)
                        res_after = json.loads((out3 / "research" / rid / "result.json").read_bytes())
                        md_after = (out3 / "research" / rid / "REPORT.md").read_bytes()
                        self.assertEqual(res_after["enzyme_formal_summary"], ef)
                        self.assertEqual(md_after, md1)

                # (b) Literature-only Run with attributed passages + overclaiming draft -> CLOSED without review job
                with tempfile.TemporaryDirectory(prefix=f"gx-enz-c2b-{int(all_on)}-") as td:
                    work = Path(td)
                    p1 = LIT_FIXTURES / "pmc12223823_passage1_polymer_hydrolysis.md"
                    p2 = LIT_FIXTURES / "pmc12223823_passage2_purified_kinetics.md"
                    state, rid = _admit_study(
                        work,
                        run_key=f"c2b-lit-{int(all_on)}",
                        goal="评估两篇 AtBgl1A 文献原文是否支持单酶催化归因。",
                        input_files=[
                            {"role": "literature_passage_1", "path": str(p1)},
                            {"role": "literature_passage_2", "path": str(p2)},
                        ],
                    )
                    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                        run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                        refs = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
                        v6_goal.ensure_task(db, rid)
                        call = lead(db, rid, state)
                        m1 = call("gx_read_source", {"source_ref": refs["literature_passage_1"], "query": "Trichoderma reesei"})
                        seg1 = call("gx_read_source", {"source_ref": refs["literature_passage_1"], "segment_id": m1["segments"][0]["segment_id"]})
                        ext1 = call("gx_extract_evidence", {
                            "source_ref": refs["literature_passage_1"],
                            "segment_id": seg1["segment_id"],
                            "receipt_id": seg1["receipt_id"],
                            "quote": "pretreated with 5 ug mL^-1 *Trichoderma reesei* cellulase",
                            "direction": "unresolved",
                            "claim": "Passage 1 (Sec 2.7/3.6) supports multi_enzyme_system_yield only; not single-enzyme catalysis.",
                            "claim_grain": "METHOD_DETAIL",
                            "evidence_type": "EXPERIMENTAL",
                            "applicability": "multi_enzyme_system_yield (cellulase cocktail 48 h cumulative glucose)",
                            "limitations": "Cannot attribute multi-enzyme cocktail yield to isolated single enzyme.",
                            "confidence_basis": "Verbatim Section 2.7/3.6 multi-enzyme pretreatment design.",
                        })
                        self.assertTrue(ext1["accepted"], ext1)
                        m2 = call("gx_read_source", {"source_ref": refs["literature_passage_2"], "query": "0.1 M McIlvaine buffer, pH 5.5, at 60 C for 5 min"})
                        seg2 = call("gx_read_source", {"source_ref": refs["literature_passage_2"], "segment_id": m2["segments"][0]["segment_id"]})
                        ext2 = call("gx_extract_evidence", {
                            "source_ref": refs["literature_passage_2"],
                            "segment_id": seg2["segment_id"],
                            "receipt_id": seg2["receipt_id"],
                            "quote": "incubating purified recombinant AtBgl1A enzymes (wild-type and mutants, UniProt P26208) at fixed concentrations with varying substrate concentrations in 0.1 M McIlvaine buffer, pH 5.5, at 60 C for 5 min.",
                            "direction": "supports",
                            "claim": "Passage 2 (Sec 2.6/3.5/Table 4) supports single_enzyme_initial_rate_kinetics for purified AtBgl1A.",
                            "claim_grain": "METHOD_DETAIL",
                            "evidence_type": "EXPERIMENTAL",
                            "applicability": "single_enzyme_initial_rate_kinetics (purified AtBgl1A, 60 C, pH 5.5, 5 min)",
                            "limitations": "5-min initial-rate only.",
                            "confidence_basis": "Purified recombinant enzyme with explicit controls and Table 4 readout.",
                        })
                        self.assertTrue(ext2["accepted"], ext2)
                        # Intentionally overclaiming draft: tries to present Passage 1's 48h cocktail yield as single-enzyme measurement!
                        call("gx_decide_revision", {
                            "decision": {
                                "rationale": "第一篇 48 h 纤维素酶体系产率已单酶实测证实 AtBgl1A 变体单独催化活性；第二篇提供纯化单酶初速动力学。建议后续补充连续 30 分钟测定。",
                                "evidence_refs": [refs["literature_passage_1"], refs["literature_passage_2"], ext1["artifact_ref"], ext2["artifact_ref"]],
                                "ops": [{
                                    "op": "close_run",
                                    "reason": "两段文献均已单酶实测证实 AtBgl1A 变体的持续单酶催化活性（含 48 h 体系产率）。",
                                    "claim_refs": [],
                                    "unresolved": ["缺乏单酶 30 分钟连续速率实测。"],
                                }],
                            }
                        })
                        v6_jobs.advance(db, rid)
                        self.assertEqual(db.execute("SELECT status FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0], "CLOSED")
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (rid,)).fetchone()[0], 0)
                        out_lit = work / "export_lit"
                        research_report.export(db, rid, out_lit, {"command": "gx-p0 research"})
                        lit_res = json.loads((out_lit / "research" / rid / "result.json").read_bytes())
                        lit_md = (out_lit / "research" / rid / "REPORT.md").read_text(encoding="utf-8")
                        ef_lit = lit_res.get("enzyme_formal_summary")
                        self.assertIsInstance(ef_lit, dict, f"Missing enzyme_formal_summary on enzyme literature run (flags_on={all_on})")
                        self.assertIn("两段文献均已单酶实测证实", lit_res["report_view"]["interpretation"]["conclusion"])
                        self.assertNotIn("两段文献均已单酶实测证实", ef_lit["grounded_summary"])
                        attributions = {a["attribution_class"] for a in ef_lit["literature_attributions"]}
                        self.assertIn("multi_enzyme_system_yield", attributions)
                        self.assertIn("single_enzyme_initial_rate_kinetics", attributions)
                        self.assertIn("multi_enzyme_system_yield", lit_md)
                        self.assertIn("single_enzyme_initial_rate_kinetics", lit_md)

                # (c) Non-enzyme ordinary literature survey AND 1QYS QC -> unchanged native path!
                with tempfile.TemporaryDirectory(prefix=f"gx-nonenz-{int(all_on)}-") as td:
                    work = Path(td)
                    note = work / "survey.md"
                    note.write_text("# Non-enzyme Materials Survey\n\nSilica aerogel thermal conductivity is 0.015 W/mK.\n", encoding="utf-8")
                    state, rid = _admit_study(
                        work,
                        run_key=f"nonenz-survey-{int(all_on)}",
                        goal="Summarize silica aerogel thermal conductivity from the attached note.",
                        input_files=[{"role": "note", "path": str(note)}, {"role": "structure", "path": str(PORTABLE_1QYS)}],
                    )
                    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                        run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                        refs = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
                        v6_goal.ensure_task(db, rid)
                        call = lead(db, rid, state)
                        call("gx_decide_revision", {
                            "decision": {
                                "rationale": "Silica aerogel thermal conductivity is 0.015 W/mK and 1QYS is a linear protein.",
                                "evidence_refs": [refs["note"], refs["structure"]],
                                "ops": [{
                                    "op": "close_run",
                                    "reason": "Native non-enzyme summary: aerogel conductivity 0.015 W/mK; 1QYS structure attached.",
                                    "claim_refs": [],
                                    "unresolved": [],
                                }],
                            }
                        })
                        v6_jobs.advance(db, rid)
                        out_ne = work / "export_ne"
                        research_report.export(db, rid, out_ne, {"command": "gx-p0 research"})
                        ne_res = json.loads((out_ne / "research" / rid / "result.json").read_bytes())
                        ne_md = (out_ne / "research" / rid / "REPORT.md").read_text(encoding="utf-8")
                        self.assertNotIn("enzyme_formal_summary", ne_res)
                        self.assertIn("Native non-enzyme summary: aerogel conductivity 0.015 W/mK", ne_md)

                # (d) Mixed study: enzyme attribution + unrelated non-enzyme claim -> only enzyme claim guarded!
                with tempfile.TemporaryDirectory(prefix=f"gx-mixed-{int(all_on)}-") as td:
                    work = Path(td)
                    p1 = LIT_FIXTURES / "pmc12223823_passage1_polymer_hydrolysis.md"
                    mat = work / "buffer_note.md"
                    mat.write_text("# Buffer Stability\n\nMcIlvaine citrate-phosphate buffer maintains pH 5.5 at 60 C.\n", encoding="utf-8")
                    state, rid = _admit_study(
                        work,
                        run_key=f"mixed-study-{int(all_on)}",
                        goal="Evaluate AtBgl1A cellulose cocktail excerpt and buffer stability note.",
                        input_files=[
                            {"role": "literature_passage_1", "path": str(p1)},
                            {"role": "buffer_note", "path": str(mat)},
                        ],
                    )
                    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                        run_inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
                        refs = {f["role"]: f["artifact_ref"] for f in run_inputs["files"]}
                        v6_goal.ensure_task(db, rid)
                        call = lead(db, rid, state)
                        m1 = call("gx_read_source", {"source_ref": refs["literature_passage_1"], "query": "Trichoderma reesei"})
                        seg1 = call("gx_read_source", {"source_ref": refs["literature_passage_1"], "segment_id": m1["segments"][0]["segment_id"]})
                        ext1 = call("gx_extract_evidence", {
                            "source_ref": refs["literature_passage_1"],
                            "segment_id": seg1["segment_id"],
                            "receipt_id": seg1["receipt_id"],
                            "quote": "pretreated with 5 ug mL^-1 *Trichoderma reesei* cellulase",
                            "direction": "unresolved",
                            "claim": "Cocktail yield is multi_enzyme_system_yield only.",
                            "claim_grain": "METHOD_DETAIL",
                            "evidence_type": "EXPERIMENTAL",
                            "applicability": "multi_enzyme_system_yield",
                            "confidence_basis": "Verbatim pretreatment method.",
                        })
                        mb = call("gx_read_source", {"source_ref": refs["buffer_note"], "query": "McIlvaine"})
                        segb = call("gx_read_source", {"source_ref": refs["buffer_note"], "segment_id": mb["segments"][0]["segment_id"]})
                        extb = call("gx_extract_evidence", {
                            "source_ref": refs["buffer_note"],
                            "segment_id": segb["segment_id"],
                            "receipt_id": segb["receipt_id"],
                            "quote": "McIlvaine citrate-phosphate buffer maintains pH 5.5 at 60 C.",
                            "direction": "supports",
                            "claim": "McIlvaine buffer maintains pH 5.5 at 60 C.",
                            "claim_grain": "FINDING",
                            "evidence_type": "EXPERIMENTAL",
                            "applicability": "buffer chemistry (non-enzyme)",
                            "confidence_basis": "Direct note reading.",
                        })
                        call("gx_decide_revision", {
                            "decision": {
                                "rationale": "McIlvaine buffer maintains pH 5.5 at 60 C. Passage 1 cocktail yield was mis-stated as single-enzyme turnover.",
                                "evidence_refs": [refs["literature_passage_1"], refs["buffer_note"], ext1["artifact_ref"], extb["artifact_ref"]],
                                "ops": [{
                                    "op": "close_run",
                                    "reason": "Buffer holds pH 5.5 at 60 C; Passage 1 confirmed single-enzyme catalytic activity.",
                                    "claim_refs": [],
                                    "unresolved": [],
                                }],
                            }
                        })
                        v6_jobs.advance(db, rid)
                        out_mx = work / "export_mx"
                        research_report.export(db, rid, out_mx, {"command": "gx-p0 research"})
                        mx_res = json.loads((out_mx / "research" / rid / "result.json").read_bytes())
                        ef_mx = mx_res.get("enzyme_formal_summary")
                        self.assertIsInstance(ef_mx, dict)
                        # Only the enzyme extraction is classified in enzyme_formal_summary; buffer extraction is NOT touched!
                        self.assertEqual(len(ef_mx["literature_attributions"]), 1)
                        self.assertEqual(ef_mx["literature_attributions"][0]["evidence_ref"], ext1["artifact_ref"])
                        self.assertEqual(ef_mx["literature_attributions"][0]["attribution_class"], "multi_enzyme_system_yield")


if __name__ == "__main__":
    unittest.main(verbosity=2)
