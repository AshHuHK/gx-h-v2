"""Phase 20 Batch 20B unit, integration, and S3-Core deterministic CPU gate tests.

Covers:
  1. Inline start-time project_draft_sharing (`export_draft -> admit_grants`) + 3-layer anti-smuggling
     (UI field allowlist, Layer 2 AST/canonical-slot portability audit, cross-project & post-start revocation isolation,
     answer-flip negative control).
  2. Single-call hybrid_workflow_view on recipe detail & slice_steps (zero v6_recipes step-format change,
     zero module-private leakage, Run Lead-only project_drafts), M4 object_envelope.project_affected_branches
     (data edges + pure-wait depends_on + retraction + untouched valid sibling preservation), and Phase 21
     python_transform.reconnection_friction_metrics (zero new tables).
  3. M5 Merge #2: v6_macro_recipes.apply_bound_ops equivalence for recipe_stages.bound_ops (evidence_gate
     producer_node/producer_version rewrite) and v6_macro_recipes.expand (single-branch enforcement).
  4. S3-Core deterministic CPU bidirectional transform <-> formal GX Job M3/M4 platform gate explicitly hitting
     ALL THREE new Batch 20A paths (same-task immediate reuse + Counterexample A role rebind, module input_roles
     allowlist/wildcard fit, named-module same-turn handoff parity without ad_hoc special case).
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import branch as make_branch, draft as make_draft
from gx_core.capabilities import shipped
from gx_core.errors import SchemaInvalid, ScopeDenied, VersionImmutable
from gx_core.p0 import (
    capability_summary,
    catalog_index,
    coordinator,
    harness_policy,
    object_envelope,
    project_drafts,
    python_transform,
    recipe_stages,
    v6_goal,
    v6_jobs,
    v6_macro_recipes,
    v6_native,
    v6_recipes,
    v62_native,
    v62_sources,
)
from gx_core.persistence import store
from tests.scripted_read_transport import ConfirmedReads
from tests.test_step10_batch2_stage2c_2a import _WorkspaceRun, _goal_spec, _seal_run


PORTABLE_DELTA_SCRIPT = """import json
from pathlib import Path
data = json.loads(Path(INPUTS[0]['path']).read_text(encoding='utf-8'))
vals = data['readings']
deltas = [b - a for a, b in zip(vals, vals[1:])]
Path(OUTPUT_PATH).write_text(json.dumps({
    'deltas': deltas,
    'direction': 'increase' if sum(deltas) > 0 else 'decrease',
    'mean_delta': sum(deltas) / len(deltas),
}), encoding='utf-8')
"""

SMUGGLED_CONSTANT_SCRIPT = """import json
from pathlib import Path
# Ignores INPUTS entirely and hardcodes a prior conclusion!
Path(OUTPUT_PATH).write_text(json.dumps({'verdict': 'HARDCODED_INCREASE_999'}), encoding='utf-8')
"""

METER_CAP = "meter-telemetry-ingest@3"

METER_PREP_SCRIPT = """import json
from pathlib import Path
src = json.loads(Path(INPUTS[0]['path']).read_text(encoding='utf-8'))
scale = float(src.get('scale', 1.0))
out = {
    'site_id': src['site_id'],
    'unit': 'kWh',
    'intervals': [
        {
            'ts': row['ts'],
            'main_kwh': round(float(row['main_kwh']) * scale, 6),
            'submeters': {k: round(float(v) * scale, 6) for k, v in row['submeters'].items()},
        }
        for row in src['intervals']
    ],
}
Path(OUTPUT_PATH).write_text(json.dumps(out), encoding='utf-8')
"""

_BIG_BUDGET = {
    "job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200,
    "api_calls": 60, "tokens": 180000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2,
}
_WS_BUDGET = {k: v * 4 for k, v in _BIG_BUDGET.items()}

_BRANCH_BUDGET = {"job_submissions": 6, "cpu_seconds": 360}

POST_JOB_SUMMARY_SCRIPT = """import json
from pathlib import Path
from scipy import stats
obj = json.loads(Path(INPUTS[0]['path']).read_text(encoding='utf-8'))
subs = list((obj.get('submeter_kwh_by_id') or {}).values())
mean_sub = float(stats.tmean(subs)) if subs else 0.0
Path(OUTPUT_PATH).write_text(json.dumps({
    'site_id': obj.get('site_id'),
    'main_meter_kwh': obj.get('main_meter_kwh'),
    'mean_submeter_kwh': round(mean_sub, 6),
    'interval_count': obj.get('interval_count'),
}), encoding='utf-8')
"""


class _ConfirmedWorkspaceRun(ConfirmedReads, _WorkspaceRun):
    pass


def _wait_for_jobs(study, *, timeout: float = 20.0) -> None:
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        study.advance()
        active = study.conn.execute(
            "SELECT COUNT(*) FROM v6_nodes WHERE run_id=? AND status IN ('PENDING','RUNNING')",
            (study.run_id,),
        ).fetchone()[0]
        if active == 0:
            study.advance()
            return
        time.sleep(0.1)
    raise AssertionError("Timed out waiting for deterministic CPU jobs to settle")


class Phase20Batch20BTests(unittest.TestCase):
    def test_01_inline_project_draft_sharing_and_three_layer_anti_smuggling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            f_run1 = root / "run1_series.json"
            f_run1.write_text(json.dumps({"readings": [2, 5, 10]}), encoding="utf-8")
            f_run2 = root / "run2_reversed.json"
            f_run2.write_text(json.dumps({"readings": [20, 12, 5]}), encoding="utf-8")

            # Run 1 in project "phase20-m3": author 4 transforms (portable leaky-named, constant smuggling,
            # hardcoded prior-ref smuggling, and portable-then-revoked)
            with _WorkspaceRun(
                root / "run1",
                state_dir,
                run_key="p20b-run1",
                spec=_goal_spec(
                    project="phase20-m3",
                    input_files=[{"path": str(f_run1), "role": "series"}],
                ),
            ) as s1:
                m1 = s1.materials[0]
                s1.read_json_artifact(s1.lead, m1, "r1-read-m1")

                # A) Portable transform with intentionally leaky filename + free-text description
                xf_portable = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {
                        "inputs": [m1],
                        "code": PORTABLE_DELTA_SCRIPT,
                        "output_filename": "LEAK_VERDICT_INCREASE_999.json",
                        "description": "Prior Run 1 concluded strong increase on cohort alpha.",
                    },
                    "r1-xf-portable",
                )["artifact_ref"]
                # B) Non-portable constant-output smuggling script (never reads INPUTS)
                xf_const = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {
                        "inputs": [m1],
                        "code": SMUGGLED_CONSTANT_SCRIPT,
                        "output_filename": "smuggled_const.json",
                    },
                    "r1-xf-const",
                )["artifact_ref"]
                # C) Hardcoded prior artifact ref smuggling script
                xf_hardref = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {
                        "inputs": [m1],
                        "code": (
                            "import json\nfrom pathlib import Path\n"
                            f"PRIOR = {m1!r}\n"
                            "x = json.loads(Path(INPUTS[0]['path']).read_text())\n"
                            "Path(OUTPUT_PATH).write_text(json.dumps({'prior': PRIOR, 'n': len(x)}))\n"
                        ),
                        "output_filename": "smuggled_ref.json",
                    },
                    "r1-xf-hardref",
                )["artifact_ref"]
                # D) Second portable transform that will be revoked before Run 2 starts
                xf_revoked = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {
                        "inputs": [m1],
                        "code": (
                            "import json\nfrom pathlib import Path\n"
                            "d = json.loads(Path(INPUTS[0]['path']).read_text())\n"
                            "Path(OUTPUT_PATH).write_text(json.dumps({'total': sum(d['readings'])}))\n"
                        ),
                        "output_filename": "to_be_revoked.json",
                    },
                    "r1-xf-revoked",
                )["artifact_ref"]

                for ref, key in (
                    (xf_portable, "r1-read-p"),
                    (xf_const, "r1-read-c"),
                    (xf_hardref, "r1-read-h"),
                    (xf_revoked, "r1-read-r"),
                ):
                    s1.read_json_artifact(s1.lead, ref, key)
                _seal_run(s1, [m1, xf_portable, xf_const, xf_hardref, xf_revoked], "r1-close")

                # Revoke D before Run 2 starts
                d_rev = project_drafts.export_draft(s1.conn, s1.run_id, xf_revoked)
                project_drafts.revoke(s1.conn, d_rev["source_identity_sha256"], reason="stale_method")
                run1_id = s1.run_id

                # Unit checks on Layer 2 portability audit directly
                self.assertEqual(
                    project_drafts.audit_script_portability(SMUGGLED_CONSTANT_SCRIPT, {"source_run_id": run1_id, "source_artifact_ref": xf_const})[0],
                    False,
                )
                self.assertEqual(
                    project_drafts.audit_script_portability(
                        f"from pathlib import Path\n_ = INPUTS[0]\nPath(OUTPUT_PATH).write_text({m1!r})\n",
                        {"source_run_id": run1_id, "source_artifact_ref": xf_hardref},
                    ),
                    (False, "hardcoded_prior_artifact_ref"),
                )

            # Run 2 in SAME project with explicit project_draft_sharing (ZERO manual JSON export/copy!)
            sharing_spec = {
                **_goal_spec(
                    project="phase20-m3",
                    input_files=[{"path": str(f_run2), "role": "series"}],
                ),
                "project_draft_sharing": {"mode": "closed_project_runs", "max_drafts": 8},
            }
            with _WorkspaceRun(root / "run2", state_dir, run_key="p20b-run2", spec=sharing_spec) as s2:
                # Idempotent restart with identical sharing policy succeeds; mutating sharing policy raises VersionImmutable!
                snap_again = v6_goal.start(s2.conn, sharing_spec, run_key="p20b-run2", current=s2.conn.execute("SELECT * FROM runs WHERE run_id=?", (s2.run_id,)).fetchone())
                self.assertEqual(snap_again["run_id"], s2.run_id)
                # CLI research --run-key resume check (_same_goal) accepts original CLI spec without resolved auto-drafts,
                # and still rejects mutated project_draft_sharing policy!
                from gx_core.p0 import research as _research_mod
                saved_p0_spec = json.loads(s2.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s2.run_id,)).fetchone()["inputs_json"])["inputs"]["p0_spec"]
                cli_replay_spec = {k: v for k, v in saved_p0_spec.items() if k != "project_drafts"}
                self.assertTrue(_research_mod._same_goal(saved_p0_spec, cli_replay_spec))
                self.assertFalse(_research_mod._same_goal(saved_p0_spec, {**cli_replay_spec, "project_draft_sharing": {"mode": "closed_project_runs", "max_drafts": 3}}))
                with self.assertRaises(VersionImmutable):
                    v6_goal.start(
                        s2.conn,
                        {**sharing_spec, "project_draft_sharing": {"mode": "closed_project_runs", "max_drafts": 4}},
                        run_key="p20b-run2",
                        current=s2.conn.execute("SELECT * FROM runs WHERE run_id=?", (s2.run_id,)).fetchone(),
                    )

                ctx2 = s2.call(s2.lead, "gx_task_context", {}, "r2-ctx")
                drafts2 = ctx2.get("project_drafts") or []
                # ONLY Transform A survived (B constant, C hardcoded ref, D revoked all excluded!)
                self.assertEqual(len(drafts2), 1)
                d2 = drafts2[0]
                self.assertTrue(d2["draft_id"].startswith("proj_draft_"))
                self.assertEqual(d2["sharing_mode"], "project_authorized")
                self.assertTrue(d2["portable_verified"])

                # Layer 1 UI anti-smuggling: ZERO filename/description/prior-run leakage in summary or detail!
                raw_summary = json.dumps(d2)
                for forbidden_tok in ("LEAK_VERDICT_INCREASE_999", "Prior Run 1 concluded", run1_id, xf_portable, "run1_series.json"):
                    self.assertNotIn(forbidden_tok, raw_summary)
                self.assertNotIn("output_filename", d2)
                self.assertNotIn("description", d2)
                self.assertNotIn("script", d2)

                det2 = s2.call(s2.lead, "gx_task_context", {"draft_ref": d2["draft_id"]}, "r2-det")
                raw_det = json.dumps(det2)
                for forbidden_tok in ("LEAK_VERDICT_INCREASE_999", "Prior Run 1 concluded", run1_id, "run1_series.json"):
                    self.assertNotIn(forbidden_tok, raw_det)
                self.assertNotIn("script", det2["project_draft_detail"])

                # Rebind & execute on reversed-direction fresh Run 2 data -> opposite conclusion ('decrease', [-8, -7])!
                m2 = s2.materials[0]
                s2.read_json_artifact(s2.lead, m2, "r2-read-m2")
                r2_xf = s2.call(
                    s2.lead,
                    "gx_python_transform",
                    {"inputs": [m2], "draft_ref": d2["draft_id"], "output_filename": "run2_delta.json"},
                    "r2-apply-draft",
                )
                r2_out = s2.read_json_artifact(s2.lead, r2_xf["artifact_ref"], "r2-read-out")
                self.assertEqual(r2_out["deltas"], [-8, -7])
                self.assertEqual(r2_out["direction"], "decrease")

                # Cross-project isolation: admit_grants for a different project on the SAME DB returns []!
                other_grants = project_drafts.admit_grants(
                    s2.conn,
                    {
                        "project": "other-isolated-proj",
                        "harness_policy": harness_policy.VERSION,
                        "project_draft_sharing": {"mode": "closed_project_runs"},
                    },
                    verify_live=True,
                )
                self.assertEqual(other_grants, [])
                # And verify_grant refuses cross-project grant usage!
                raw_grant = project_drafts.run_grants(s2.conn, s2.run_id)[1][0]
                with self.assertRaises(ScopeDenied) as proj_cm:
                    project_drafts.verify_grant(s2.conn, raw_grant, target_project="other-isolated-proj")
                self.assertEqual(proj_cm.exception.details.get("reason"), "draft_project_mismatch")

                # Post-start revocation immediately invalidates live replay & subsequent reads!
                project_drafts.revoke(s2.conn, d2["source_identity_sha256"], target_run_id=s2.run_id, reason="post_start_revoke")
                with self.assertRaises(ScopeDenied) as rev_cm:
                    project_drafts.check_live_receipt(s2.conn, s2.run_id, "gx_task_context", ctx2)
                self.assertEqual(rev_cm.exception.details.get("reason"), "project_draft_revoked")
                with self.assertRaises(ScopeDenied):
                    project_drafts.check_live_receipt(s2.conn, s2.run_id, "gx_read_artifact", None, artifact_ref=r2_xf["artifact_ref"])

    def test_02_hybrid_workflow_single_call_detail_m4_affected_branches_and_friction_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            f_meter_a = root / "meter_a.json"
            f_meter_a.write_text(json.dumps({
                "site_id": "site_alpha", "unit": "kWh", "scale": 2.0,
                "intervals": [
                    {"ts": "2026-01-01T00:00:00Z", "main_kwh": 10.0, "submeters": {"hvac": 6.0, "lab": 4.0}},
                    {"ts": "2026-01-01T01:00:00Z", "main_kwh": 12.0, "submeters": {"hvac": 7.0, "lab": 5.0}},
                ],
            }), encoding="utf-8")
            f_meter_b = root / "meter_b.json"
            f_meter_b.write_text(json.dumps({
                "site_id": "site_beta", "unit": "kWh", "scale": 1.0,
                "intervals": [
                    {"ts": "2026-01-01T00:00:00Z", "main_kwh": 20.0, "submeters": {"hvac": 12.0, "lab": 8.0}},
                    {"ts": "2026-01-01T01:00:00Z", "main_kwh": 24.0, "submeters": {"hvac": 14.0, "lab": 10.0}},
                ],
            }), encoding="utf-8")

            # Run 1: real deterministic CPU meter-telemetry-ingest@3 job + portable transform draft + saved recipe
            with _ConfirmedWorkspaceRun(
                root / "run1_recipe",
                state_dir,
                run_key="p20b-hybrid-run1",
                spec={
                    **_goal_spec(
                        project="phase20-hybrid",
                        input_files=[
                            {"path": str(f_meter_a), "role": "raw_sensor_a"},
                            {"path": str(f_meter_b), "role": "raw_telemetry", "object_type": "meter.raw_telemetry/1"},
                        ],
                    ),
                    "run_budget": _BIG_BUDGET,
                    "workspace_budget": _WS_BUDGET,
                    "capabilities": [METER_CAP],
                },
            ) as s1:
                ma, mb = s1.materials[0], s1.materials[1]
                s1.read_json_artifact(s1.lead, ma, "r1-read-a")
                s1.read_json_artifact(s1.lead, mb, "r1-read-b")

                # Author a portable typed prep transform (produces meter.raw_telemetry/1 -> auto-shared in Run 2!)
                xf_prep = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {
                        "inputs": [ma],
                        "code": METER_PREP_SCRIPT,
                        "output_filename": "prep_a.json",
                        "output_object_type": "meter.raw_telemetry/1",
                    },
                    "r1-prep",
                )["artifact_ref"]
                s1.read_json_artifact(s1.lead, xf_prep, "r1-read-prep")

                # Submit two meter-telemetry-ingest@3 jobs on Branch A & Branch B + pure-wait depends_on node wait_a
                dec = s1.call(
                    s1.lead,
                    v6_native.DECIDE,
                    {
                        "decision": make_draft(
                            {**make_branch("ba"), "hypothesis": "Meter site alpha", "budget_limits": _BRANCH_BUDGET},
                            {**make_branch("bb"), "hypothesis": "Meter site beta", "budget_limits": _BRANCH_BUDGET},
                            {
                                "op": "add_node",
                                "node": "local:job_a",
                                "branch": "local:ba",
                                "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": xf_prep}],
                                "parameters": {},
                                "depends_on": [],
                                "question": "Ingest prepared site alpha",
                            },
                            {
                                "op": "add_node",
                                "node": "local:wait_a",
                                "branch": "local:ba",
                                "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": mb}],
                                "parameters": {},
                                "depends_on": ["local:job_a"],
                                "question": "Pure wait on job_a while ingesting site beta",
                            },
                            {
                                "op": "add_node",
                                "node": "local:job_b",
                                "branch": "local:bb",
                                "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": mb}],
                                "parameters": {},
                                "depends_on": [],
                                "question": "Independent sibling branch B",
                            },
                            evidence=[ma, mb, xf_prep],
                            watches=[
                                {"event": "job_settled", "subject_ref": "local:job_a"},
                                {"event": "job_settled", "subject_ref": "local:wait_a"},
                                {"event": "job_settled", "subject_ref": "local:job_b"},
                            ],
                        )
                    },
                    "r1-submit-jobs",
                )
                self.assertEqual(dec["task_status"], "ACCEPTED")
                _wait_for_jobs(s1)
                s1.lead = s1.next_actor("run")

                nodes = {
                    r["label"]: r["node_id"]
                    for r in s1.conn.execute(
                        "SELECT node_id, json_extract(spec_json,'$.question') AS label FROM v6_nodes WHERE run_id=?",
                        (s1.run_id,),
                    ).fetchall()
                }
                nid_a = nodes["Ingest prepared site alpha"]
                nid_wait = nodes["Pure wait on job_a while ingesting site beta"]
                nid_b = nodes["Independent sibling branch B"]
                out_a = s1.conn.execute(
                    "SELECT a.artifact_ref FROM artifacts a JOIN jobs j ON j.job_id=a.job_id "
                    "JOIN v6_nodes n ON n.job_id=j.job_id WHERE n.node_id=? AND a.published=1 AND a.kind='job_output' LIMIT 1",
                    (nid_a,),
                ).fetchone()["artifact_ref"]
                s1.read_json_artifact(s1.lead, out_a, "r1-read-out-a")

                # Downstream scipy-powered transform consuming formal meter-telemetry-ingest@3 output!
                xf_post_a = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {"inputs": [out_a], "code": POST_JOB_SUMMARY_SCRIPT, "output_filename": "post_a.json"},
                    "r1-post-a",
                )["artifact_ref"]
                post_a_body = s1.read_json_artifact(s1.lead, xf_post_a, "r1-read-post-a")
                self.assertEqual(post_a_body["site_id"], "site_alpha")
                self.assertEqual(post_a_body["main_meter_kwh"], 44.0)

                # Verify M4 affected-branch projection: changing `ma` affects xf_prep, job_a, wait_a (pure-wait!),
                # and xf_post_a, while PRESERVING independent sibling job_b as unaffected_valid_nodes!
                vis_all = {
                    r["artifact_ref"]
                    for r in s1.conn.execute("SELECT artifact_ref FROM artifacts WHERE run_id=? AND published=1", (s1.run_id,))
                }
                m4 = object_envelope.project_affected_branches(s1.conn, s1.run_id, [ma], visible_refs=vis_all)
                aff_nids = {n["node_id"]: n["reason"] for n in m4["affected_nodes"]}
                self.assertEqual(aff_nids.get(nid_a), "data_dependency")
                self.assertEqual(aff_nids.get(nid_wait), "pure_wait_depends_on")
                self.assertNotIn(nid_b, aff_nids)
                unaff_nids = {n["node_id"] for n in m4["unaffected_valid_nodes"]}
                self.assertIn(nid_b, unaff_nids)
                aff_trefs = {t["artifact_ref"] for t in m4["affected_transforms"]}
                self.assertEqual(aff_trefs, {xf_prep, xf_post_a})

                # Save a formal recipe from [nid_b] (expects meter.raw_telemetry/1) for Run 2 hybrid detail check!
                rec_saved = s1.call(
                    s1.lead,
                    "gx_save_recipe",
                    {
                        "recipe_id": "phase20-meter-ingest",
                        "version": "1",
                        "title": "Ingest canonical meter telemetry series",
                        "nodes": [{"slot": "ingest", "node_id": nid_b}],
                        "inputs": [{"name": "raw_telemetry", "artifact_ref": mb}],
                    },
                    "r1-save-rec",
                )
                rec_ref = rec_saved["reference"]

                # Reconnection friction telemetry check (zero new tables!)
                s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {"inputs": [mb], "code": METER_PREP_SCRIPT, "output_filename": "prep_b_repost.json"},
                    "r1-repost",
                )
                fm = python_transform.reconnection_friction_metrics(s1.conn, s1.run_id)
                self.assertEqual(fm["direct_code_calls"], 3)
                self.assertEqual(fm["verbatim_script_reposts"], 1)
                self.assertEqual(fm["reuse_code_calls"], 0)

                _seal_run(s1, [ma, mb, xf_prep, out_a, xf_post_a], "r1-close-hybrid")

            # Run 2: starts with UNTYPED raw_sensor_a + project_draft_sharing + saved recipe visible!
            # Recipe expects meter.raw_telemetry/1 (UNSATISFIED!), and Run 1's prep draft outputs meter.raw_telemetry/1!
            with _ConfirmedWorkspaceRun(
                root / "run2_hybrid",
                state_dir,
                run_key="p20b-hybrid-run2",
                spec={
                    **_goal_spec(
                        project="phase20-hybrid",
                        input_files=[{"path": str(f_meter_a), "role": "raw_sensor_a"}],
                    ),
                    "run_budget": _BIG_BUDGET,
                    "workspace_budget": _WS_BUDGET,
                    "capabilities": [METER_CAP],
                    "project_draft_sharing": {"mode": "closed_project_runs"},
                },
            ) as s2:
                m2a = s2.materials[0]
                s2.read_json_artifact(s2.lead, m2a, "r2-read-a")
                # Single-call recipe detail includes hybrid_workflow_view WITH unsatisfied slot + matching bridge draft!
                det = s2.call(s2.lead, "gx_query_catalog", {"kind": "recipe", "reference": rec_ref}, "r2-rec-det")
                self.assertIn("recipe_graph", det)
                self.assertIn("hybrid_workflow_view", det)
                hv = det["hybrid_workflow_view"]
                self.assertTrue(hv["unsatisfied_input_slots"])
                self.assertTrue(hv.get("matching_project_drafts"))
                self.assertTrue(any(d.get("bridge_fit") == "fills_unsatisfied_slot" for d in hv["matching_project_drafts"]))
                for md in hv["matching_project_drafts"]:
                    # Layer 1 allowlist holds inside catalog hybrid_workflow_view too!
                    self.assertNotIn("output_filename", md)
                    self.assertNotIn("description", md)
                    self.assertTrue(md["draft_id"].startswith("proj_draft_"))

                # Single-call slice_steps ALSO includes hybrid_workflow_view!
                step_slot = det["recipe_graph"]["steps"][0]["slot"]
                slc = s2.call(
                    s2.lead,
                    "gx_query_catalog",
                    {"kind": "recipe", "reference": rec_ref, "slice_steps": [step_slot]},
                    "r2-rec-slice",
                )
                self.assertEqual(slc["kind"], "recipe_slice")
                self.assertIn("hybrid_workflow_view", slc)

                # Open a Module Lead (investigation@1) and verify Module Lead NEVER receives matching_project_drafts!
                opened = s2.call(
                    s2.lead,
                    v62_native.OPEN,
                    {
                        "module_id": "investigation",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Inspect recipe",
                        "expected_delivery": "Report",
                        "input_refs": [m2a],
                        "capabilities": [],
                        "operation_key": "r2-open-inv",
                        "sub_budget": {"api_calls": 6, "tokens": 12000, "worker_tasks": 2},
                    },
                    "r2-open-inv",
                )
                mod_root = s2.bind(opened["task_id"])
                mod_det = s2.call(mod_root, "gx_query_catalog", {"kind": "recipe", "reference": rec_ref}, "mod-rec-det")
                mod_hv = mod_det.get("hybrid_workflow_view") or {}
                self.assertNotIn("matching_project_drafts", mod_hv)

                # Post-start revocation invalidates cached gx_query_catalog receipt carrying matching_project_drafts!
                sid0 = hv["matching_project_drafts"][0]["source_identity_sha256"]
                project_drafts.revoke(s2.conn, sid0, target_run_id=s2.run_id, reason="revoke_catalog_cache")
                with self.assertRaises(ScopeDenied) as rev_cat:
                    project_drafts.check_live_receipt(s2.conn, s2.run_id, "gx_query_catalog", det)
                self.assertEqual(rev_cat.exception.details.get("reason"), "project_draft_revoked")

    def test_03_m5_merge_2_apply_bound_ops_preserves_gate_and_single_branch(self):
        # Directly test v6_macro_recipes.apply_bound_ops shared helper on an in-memory SQLite fixture
        import sqlite3
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE v6_nodes (node_id TEXT, branch_id TEXT, version INTEGER)")
        conn.execute("INSERT INTO v6_nodes VALUES ('n_prod', 'br_1', 7)")
        conn.execute("INSERT INTO v6_nodes VALUES ('n_other', 'br_2', 3)")

        definition = {"reference": "r@1", "steps": [{"slot": "s1"}, {"slot": "s2"}]}
        args = {"prefix": "p", "branch": "local:b", "inputs": {}}

        from unittest.mock import patch

        # 1) Single-branch bound node rewrites branch, inputs, depends_on, AND evidence_gate producer_version!
        ans = {
            "ops": [
                {"node": "local:p-s1", "branch": "local:b", "inputs": [], "depends_on": []},
                {
                    "node": "local:p-s2",
                    "branch": "local:b",
                    "inputs": ["local:p-s1"],
                    "depends_on": ["local:p-s1"],
                    "evidence_gate": {"producer_node": "local:p-s1", "producer_version": 1},
                },
            ],
            "submission": {"tool": "gx_decide_revision"},
        }
        with patch.object(v6_macro_recipes, "_bound_nodes", return_value={"s1": "n_prod"}):
            recipe_stages.bound_ops(conn, "run_1", definition, "dig", args, ans)
        self.assertEqual(len(ans["ops"]), 1)
        op2 = ans["ops"][0]
        self.assertEqual(op2["branch"], "br_1")
        self.assertEqual(op2["inputs"], ["n_prod"])
        self.assertEqual(op2["depends_on"], ["n_prod"])
        self.assertEqual(op2["evidence_gate"]["producer_node"], "n_prod")
        self.assertEqual(op2["evidence_gate"]["producer_version"], 7)
        self.assertEqual(ans["bound_steps"], {"s1": "n_prod"})
        self.assertNotIn("submission", ans)

        # 2) Macro require_single_branch=True refuses multi-branch bound nodes!
        ans2 = {"ops": [{"node": "local:p-s2", "branch": "local:b", "inputs": [], "depends_on": []}]}
        with patch.object(v6_macro_recipes, "_bound_nodes", return_value={"s1": "n_prod", "s2": "n_other"}):
            with self.assertRaises(SchemaInvalid):
                v6_macro_recipes.apply_bound_ops(conn, "run_1", definition, "dig", args, ans2, require_single_branch=True)

    def test_04_s3_core_deterministic_cpu_bidirectional_transform_job_gate(self):
        """S3-Core Mandatory Release Gate: deterministic CPU meter-telemetry-ingest@3 <-> scipy transform bidirectional M3/M4
        explicitly hitting ALL THREE new Batch 20A code paths (Claude R03 §1 condition)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            f1 = root / "batch1.json"
            f1.write_text(json.dumps({
                "site_id": "s3_site_1", "unit": "kWh", "scale": 2.0,
                "intervals": [
                    {"ts": "2026-02-01T00:00:00Z", "main_kwh": 5.0, "submeters": {"hvac": 3.0, "lab": 2.0}},
                    {"ts": "2026-02-01T01:00:00Z", "main_kwh": 7.0, "submeters": {"hvac": 4.0, "lab": 3.0}},
                ],
            }), encoding="utf-8")
            f2 = root / "batch2.json"
            f2.write_text(json.dumps({
                "site_id": "s3_site_2", "unit": "kWh", "scale": 3.0,
                "intervals": [
                    {"ts": "2026-02-01T00:00:00Z", "main_kwh": 10.0, "submeters": {"hvac": 6.0, "lab": 4.0}},
                    {"ts": "2026-02-01T01:00:00Z", "main_kwh": 10.0, "submeters": {"hvac": 6.0, "lab": 4.0}},
                ],
            }), encoding="utf-8")
            f3_new = root / "batch3_run2.json"
            f3_new.write_text(json.dumps({
                "site_id": "s3_site_run2", "unit": "kWh", "scale": 5.0,
                "intervals": [
                    {"ts": "2026-03-01T00:00:00Z", "main_kwh": 4.0, "submeters": {"hvac": 2.5, "lab": 1.5}},
                    {"ts": "2026-03-01T01:00:00Z", "main_kwh": 6.0, "submeters": {"hvac": 3.5, "lab": 2.5}},
                ],
            }), encoding="utf-8")

            hit_paths = {"20A_1_same_task_reuse": False, "20A_2_module_input_roles_allowlist": False, "20A_3_named_module_handoff": False}

            with _ConfirmedWorkspaceRun(
                root / "s3_run1",
                state_dir,
                run_key="s3-core-run1",
                spec={
                    **_goal_spec(
                        project="s3-core-gate",
                        input_files=[{"path": str(f1), "role": "observation"}, {"path": str(f2), "role": "observation"}],
                    ),
                    "run_budget": _BIG_BUDGET,
                    "workspace_budget": _WS_BUDGET,
                    "capabilities": [METER_CAP],
                },
            ) as s1:
                m1, m2 = s1.materials[0], s1.materials[1]
                s1.read_json_artifact(s1.lead, m1, "s3-read-m1")
                s1.read_json_artifact(s1.lead, m2, "s3-read-m2")

                # [20A Path #1]: Direct author immediate same-task reuse BEFORE task acceptance!
                prep1 = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {
                        "inputs": [m1],
                        "code": METER_PREP_SCRIPT,
                        "output_filename": "prep1.json",
                        "output_object_type": "meter.raw_telemetry/1",
                    },
                    "s3-prep1",
                )
                prep2 = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {
                        "inputs": [m2],
                        "reuse_code_from": prep1["artifact_ref"],
                        "output_filename": "prep2.json",
                        "output_object_type": "meter.raw_telemetry/1",
                    },
                    "s3-prep2",
                )
                self.assertEqual(prep2["reuse_code_from"], prep1["artifact_ref"])
                self.assertEqual(prep2["script_sha256"], prep1["script_sha256"])
                p1_ref, p2_ref = prep1["artifact_ref"], prep2["artifact_ref"]
                p1_data = s1.read_json_artifact(s1.lead, p1_ref, "s3-read-p1")
                p2_data = s1.read_json_artifact(s1.lead, p2_ref, "s3-read-p2")
                self.assertEqual([i["main_kwh"] for i in p1_data["intervals"]], [10.0, 14.0])
                self.assertEqual([i["main_kwh"] for i in p2_data["intervals"]], [30.0, 30.0])
                hit_paths["20A_1_same_task_reuse"] = True

                # [20A Path #2]: Verify module input_roles allowlist/wildcard semantics on visible materials!
                vis_mats = [{"role": "observation", "published": True}, {"role": "derived_transform", "published": True}]
                fit_inv = capability_summary.evaluate_material_fit(
                    {"kind": "module", "input_roles": ["*"], "published_inputs_only": False}, vis_mats
                )
                fit_lit = capability_summary.evaluate_material_fit(
                    {"kind": "module", "input_roles": ["literature", "published_paper"], "published_inputs_only": True}, vis_mats
                )
                self.assertEqual(fit_inv["state"], "matched")
                self.assertEqual(fit_lit["state"], "needs_binding")
                hit_paths["20A_2_module_input_roles_allowlist"] = True

                # [20A Path #3]: Named module (investigation@1, NOT ad_hoc) same-turn handoff of p1_ref after full-body read!
                opened_inv = s1.call(
                    s1.lead,
                    v62_native.OPEN,
                    {
                        "module_id": "investigation",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Inspect prepared site 1 telemetry before formal ingest job",
                        "expected_delivery": "Report",
                        "input_refs": [p1_ref, m1],
                        "capabilities": [],
                        "operation_key": "s3-open-inv",
                        "sub_budget": {"api_calls": 6, "tokens": 12000, "worker_tasks": 2},
                    },
                    "s3-open-inv",
                )
                self.assertIn("task_id", opened_inv)
                # Have investigation@1 read the handed-off same-turn transform p1_ref and submit its formal report!
                inv_root = s1.bind(opened_inv["task_id"])
                inv_p1 = s1.read_json_artifact(inv_root, p1_ref, "inv-read-p1")
                self.assertEqual([i["main_kwh"] for i in inv_p1["intervals"]], [10.0, 14.0])
                inv_rep = s1.call(
                    inv_root,
                    "gx_submit_module_report",
                    {
                        "operation_key": "s3-inv-final",
                        "status": "COMPLETE",
                        "gaps": [],
                        "next_steps": [],
                        "artifact_refs": [p1_ref],
                        "findings": [{"text": "Prepared site 1 intervals sum to 24.0 kWh.", "source_refs": [p1_ref]}],
                    },
                    "inv-submit-rep",
                )
                self.assertIn("report_ref", inv_rep)
                hit_paths["20A_3_named_module_handoff"] = True

                # Bidirectional transform -> formal GX Job (meter-telemetry-ingest@3 on A & B) -> scipy downstream transform
                dec = s1.call(
                    s1.lead,
                    v6_native.DECIDE,
                    {
                        "decision": make_draft(
                            {**make_branch("ba"), "hypothesis": "Batch 1 meter", "budget_limits": _BRANCH_BUDGET},
                            {**make_branch("bb"), "hypothesis": "Batch 2 meter", "budget_limits": _BRANCH_BUDGET},
                            {
                                "op": "add_node",
                                "node": "local:meter_1",
                                "branch": "local:ba",
                                "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": p1_ref}],
                                "parameters": {},
                                "depends_on": [],
                                "question": "S3 Meter 1",
                            },
                            {
                                "op": "add_node",
                                "node": "local:meter_2",
                                "branch": "local:bb",
                                "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": p2_ref}],
                                "parameters": {},
                                "depends_on": [],
                                "question": "S3 Meter 2",
                            },
                            evidence=[m1, m2, p1_ref, p2_ref],
                            watches=[
                                {"event": "job_settled", "subject_ref": "local:meter_1"},
                                {"event": "job_settled", "subject_ref": "local:meter_2"},
                            ],
                        )
                    },
                    "s3-decide-jobs",
                )
                self.assertEqual(dec["task_status"], "ACCEPTED")
                _wait_for_jobs(s1)
                s1.lead = s1.next_actor("run")

                nodes = {
                    r["q"]: r["node_id"]
                    for r in s1.conn.execute(
                        "SELECT node_id, json_extract(spec_json,'$.question') AS q FROM v6_nodes WHERE run_id=?",
                        (s1.run_id,),
                    ).fetchall()
                }
                out1 = s1.conn.execute(
                    "SELECT a.artifact_ref FROM artifacts a JOIN jobs j ON j.job_id=a.job_id "
                    "JOIN v6_nodes n ON n.job_id=j.job_id WHERE n.node_id=? AND a.published=1 AND a.kind='job_output' LIMIT 1",
                    (nodes["S3 Meter 1"],),
                ).fetchone()["artifact_ref"]
                out2 = s1.conn.execute(
                    "SELECT a.artifact_ref FROM artifacts a JOIN jobs j ON j.job_id=a.job_id "
                    "JOIN v6_nodes n ON n.job_id=j.job_id WHERE n.node_id=? AND a.published=1 AND a.kind='job_output' LIMIT 1",
                    (nodes["S3 Meter 2"],),
                ).fetchone()["artifact_ref"]
                s1.read_json_artifact(s1.lead, out1, "s3-read-out1")
                s1.read_json_artifact(s1.lead, out2, "s3-read-out2")

                post1 = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {"inputs": [out1], "code": POST_JOB_SUMMARY_SCRIPT, "output_filename": "post1.json"},
                    "s3-post1",
                )["artifact_ref"]
                post1_body = s1.read_json_artifact(s1.lead, post1, "s3-read-post1")
                self.assertEqual(post1_body["main_meter_kwh"], 24.0)
                self.assertEqual(post1_body["mean_submeter_kwh"], 12.0)

                # M4 local update check: replacing m1 affects ONLY meter_1 + p1_ref + post1; sibling meter_2 + p2_ref STAY VALID!
                vis = {
                    r["artifact_ref"]
                    for r in s1.conn.execute("SELECT artifact_ref FROM artifacts WHERE run_id=? AND published=1", (s1.run_id,))
                }
                m4 = object_envelope.project_affected_branches(s1.conn, s1.run_id, [m1], visible_refs=vis)
                self.assertEqual([n["node_id"] for n in m4["affected_nodes"]], [nodes["S3 Meter 1"]])
                self.assertEqual([n["node_id"] for n in m4["unaffected_valid_nodes"]], [nodes["S3 Meter 2"]])
                self.assertEqual({t["artifact_ref"] for t in m4["affected_transforms"]}, {p1_ref, post1})
                self.assertEqual([t["artifact_ref"] for t in m4["unaffected_valid_transforms"]], [p2_ref])

                s1.read_json_artifact(s1.lead, inv_rep["report_ref"], "s3-read-inv-rep")
                _seal_run(s1, [m1, m2, p1_ref, p2_ref, out1, out2, post1, inv_rep["report_ref"]], "s3-close-run1")

            # M3 Cross-run rebind: Run 2 reuses Run 1's auto-shared prep draft on fresh f3_new -> feeds Run 2 GX Job!
            with _ConfirmedWorkspaceRun(
                root / "s3_run2",
                state_dir,
                run_key="s3-core-run2",
                spec={
                    **_goal_spec(
                        project="s3-core-gate",
                        input_files=[{"path": str(f3_new), "role": "observation"}],
                    ),
                    "run_budget": _BIG_BUDGET,
                    "workspace_budget": _WS_BUDGET,
                    "capabilities": [METER_CAP],
                    "project_draft_sharing": {"mode": "closed_project_runs"},
                },
            ) as s2:
                m3 = s2.materials[0]
                s2.read_json_artifact(s2.lead, m3, "s3-r2-read-m3")
                ctx_r2 = s2.call(s2.lead, "gx_task_context", {}, "s3-r2-ctx")
                rebound_ref = None
                for cand in (ctx_r2.get("project_drafts") or ()):
                    if cand.get("output_object_type") != "meter.raw_telemetry/1":
                        continue
                    res = s2.call(
                        s2.lead,
                        "gx_python_transform",
                        {
                            "inputs": [m3],
                            "draft_ref": cand["draft_id"],
                            "output_filename": f"rebound_{cand['draft_id']}.json",
                            "output_object_type": "meter.raw_telemetry/1",
                        },
                        f"s3-r2-try-{cand['draft_id']}",
                    )
                    body = s2.read_json_artifact(s2.lead, res["artifact_ref"], f"s3-r2-read-{cand['draft_id']}")
                    if body.get("site_id") == "s3_site_run2" and [i["main_kwh"] for i in body["intervals"]] == [20.0, 30.0]:
                        rebound_ref = res["artifact_ref"]
                        break
                self.assertIsNotNone(rebound_ref, "Run 2 must rebind Run 1's portable prep draft onto fresh f3_new")

                # Feed rebound transform output directly into Run 2's formal meter-telemetry-ingest@3 GX Job!
                dec2 = s2.call(
                    s2.lead,
                    v6_native.DECIDE,
                    {
                        "decision": make_draft(
                            {**make_branch("b3"), "hypothesis": "Run 2 rebound meter", "budget_limits": _BRANCH_BUDGET},
                            {
                                "op": "add_node",
                                "node": "local:meter_r2",
                                "branch": "local:b3",
                                "capability": METER_CAP,
                                "inputs": [{"role": "raw_telemetry", "ref": rebound_ref}],
                                "parameters": {},
                                "depends_on": [],
                                "question": "S3 Run 2 Rebound Meter",
                            },
                            evidence=[m3, rebound_ref],
                            watches=[{"event": "job_settled", "subject_ref": "local:meter_r2"}],
                        )
                    },
                    "s3-r2-decide",
                )
                self.assertEqual(dec2["task_status"], "ACCEPTED")
                _wait_for_jobs(s2)
                jrow = s2.conn.execute("SELECT job_id, status FROM jobs WHERE run_id=? LIMIT 1", (s2.run_id,)).fetchone()
                self.assertEqual(jrow["status"], "SUCCEEDED")
                out_r2 = s2.conn.execute(
                    "SELECT artifact_ref FROM artifacts WHERE run_id=? AND job_id=? AND published=1 AND kind='job_output' LIMIT 1",
                    (s2.run_id, jrow["job_id"]),
                ).fetchone()["artifact_ref"]
                s2.lead = s2.next_actor("run")
                r2_series = s2.read_json_artifact(s2.lead, out_r2, "s3-r2-read-out")
                self.assertEqual(r2_series["site_id"], "s3_site_run2")
                self.assertEqual(r2_series["main_meter_kwh"], 50.0)

            # Assert ALL THREE new Batch 20A paths were explicitly executed in S3-Core!
            self.assertTrue(all(hit_paths.values()), f"Missing 20A paths in S3-Core: {hit_paths}")


if __name__ == "__main__":
    unittest.main()
