"""GX Phase 1 Upgrade — Commit 1B Offline Acceptance Suite.

Covers every Commit 1B sign-off requirement offline with 0 production GPU jobs:
1. Real `gx_python_transform` tool invocation (via live `SurveyedStudy`):
   - Imports standalone `gx_struct_math` inside `python3 -I -B` to compute direct
     receptor-aligned ligand RMSD & chirality V on real historical 7ZKR/6BEN coordinates;
   - Proves `import gx_core` fails with `ModuleNotFoundError` inside the runner;
   - Confirms ordinary outputs remain `derived_transform`;
   - Verifies formal-metric submission independent recomputation on commit AND hard
     tamper rejection (`formal_metric_recomputation_mismatch`).
2. Lightweight 5-slot pointer `DesignCharter` & 0-token auto-archival:
   - Reuses frozen `TargetSpec` and `evaluation-criteria.json` by exact SHA pointer;
   - Zero new forms/approvals for exploratory & preset-matched runs; single diff-intent
     confirmation for novel formal comparisons;
   - 0-token programmatic archival on first-run closeout (`promotion_status='archived_candidate'`,
     NEVER auto-promoted to `domain_default`), retrievable by subsequent runs;
   - Promotion requires explicit cross-run attribution proof (`distinct_runs >= 2`).
3. Precise RSI outcome attribution & sibling-node isolation:
   - Two+ sibling nodes in the SAME run and SAME method family (`mpnn-sequence-design@2`):
     verified success vs failed+retried vs scientifically CONTRADICTED `SUCCEEDED` node;
   - Strict `event_id > exposure_event_seq` boundary and zero cross-crediting between siblings;
   - Scientifically CONTRADICTED `SUCCEEDED` node NEVER credited as `final_artifact_accepted=True`;
   - Unobserved legitimate-input control records `legitimate_input_false_blocks=None` (`UNKNOWN`),
     never hardcoded `0`, while observed control records exact count (`OBSERVED`).
4. Independent 3-flag toggling & global redlines (`CONTRACT_DIGEST`, 0 `.pyc`, no `unshare`).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
PORTABLE = GX_H / "tests/fixtures/phase1_portable"
WORKSPACE = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh")


def _pick_path(ssd_path: Path, portable_rel: str) -> Path:
    if os.environ.get("GX_PORTABLE_FIXTURES_ONLY") == "1" or not ssd_path.exists():
        return PORTABLE / portable_rel
    return ssd_path
for p in (str(ROOT), str(GX_H)):
    if p not in sys.path:
        sys.path.insert(0, p)

from acceptance.v622.test_close import SurveyedStudy
import gx_struct_math as sm
from gx_core import contracts
from gx_core.artifacts import ArtifactService
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import (
    consumption_gate,
    cross_run_rsi,
    design_charter,
    evidence_audit_closeout,
    python_transform,
    schema as p0_schema,
    upgrade_flags,
)
from gx_core.persistence import store


def _open_live_study(test_case: unittest.TestCase, *, run_key: str, input_files: list[dict]) -> tuple[SurveyedStudy, Path]:
    work = Path(test_case.enterContext(tempfile.TemporaryDirectory(prefix="gx-1b-")))
    spec = {
        "research_effort": "deep",
        "input_files": input_files,
        "budget_profile": "oauth_research",
        "run_budget": {
            "api_calls": 40, "tokens": 120000, "worker_tasks": 40,
            "cpu_seconds": 12000, "job_submissions": 15, "gpu_jobs": 0,
            "gpu_minutes": 0, "wall_hours": 4,
        },
        "workspace_budget": {
            "api_calls": 80, "tokens": 240000, "worker_tasks": 80,
            "cpu_seconds": 24000, "job_submissions": 30, "gpu_jobs": 0,
            "gpu_minutes": 0, "wall_hours": 8,
        },
        "turn_token_budget": 1000,
    }
    cfg = work / "grant.json"
    cfg.write_text(json.dumps(spec), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
            "--state", str(work / "state"),
            "--run-key", run_key,
            "--goal", "Commit 1B offline verification of gx_python_transform with gx_struct_math.",
            "--goal-config", str(cfg),
            "--timeout", "0.001",
        ],
        env={**os.environ, "GX_CODEX_OFFLINE": "1"},
        capture_output=True, text=True, timeout=45,
    )
    test_case.assertEqual(proc.returncode, 75, proc.stdout + proc.stderr)
    study = test_case.enterContext(SurveyedStudy(work, reopen=True))
    study.next_actor("run")
    return study, work


def _open_standalone_db(db_dir: Path) -> sqlite3.Connection:
    os.environ["GX_STATE_DIR"] = str(db_dir)
    conn = store.connect(db_dir / "gx.db")
    store.migrate(conn)
    p0_schema.install(conn)
    return conn


def _seed_run(conn: sqlite3.Connection, run_id: str) -> None:
    now = clock.now_iso()
    with store.transaction(conn, transaction_owner="Test1B", operation="seed_run", run_id=run_id) as tx:
        tx.execute(
            "INSERT INTO runs(run_id, project_ref, objective, status, workflow_id, workflow_version, inputs_json, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (run_id, "proj_1b", "Commit 1B test", "ACTIVE", "gx.v6.instance", "1", json.dumps({"inputs": {}}), now, now),
        )


class TestCommit1BPythonTransformStructMath(unittest.TestCase):
    def test_real_python_transform_imports_struct_math_blocks_gx_core_and_verifies_formal_metrics(self) -> None:
        zkr_jobs = WORKSPACE / "gx/results/auto-gabarap-macrocycle-20261202/state/artifacts/gxr_01m8vrbdxm8stye7pb/jobs"
        af2_cif = _pick_path(zkr_jobs / "gxj_01m8vwdb90n9sj4pnf/files/refolded-complex.cif", "7zkr/af2_egsl.cif")
        btz_cif = _pick_path(zkr_jobs / "gxj_01m8vwrpkjk7cys856/files/refolded-complex.cif", "7zkr/boltz2_egsl.cif")
        self.assertTrue(af2_cif.is_file() and btz_cif.is_file())

        # Copy to temp dir with distinct basenames so both files are cleanly exposed as inputs
        with tempfile.TemporaryDirectory(prefix="gx-1b-inputs-") as inp_td:
            p_af2 = Path(inp_td) / "af2_egsl.cif"
            p_btz = Path(inp_td) / "boltz2_egsl.cif"
            p_af2.write_bytes(af2_cif.read_bytes())
            p_btz.write_bytes(btz_cif.read_bytes())

            study, _ = _open_live_study(
                self,
                run_key="p1b-xform-math",
                input_files=[
                    {"path": str(p_af2), "role": "structure"},
                    {"path": str(p_btz), "role": "reference_structure"},
                ],
            )
            brief = study.brief(study.lead)
            mats = brief["materials"]
            ref_af2 = next(m["artifact_ref"] for m in mats if m["role"] == "structure")
            ref_btz = next(m["artifact_ref"] for m in mats if m["role"] == "reference_structure")

            # 1. Real gx_python_transform call: imports gx_struct_math, verifies `import gx_core` fails,
            #    computes receptor-aligned ligand RMSD (~10.0304 A) + chirality check, and emits derived_transform!
            code_ok = """
import json
import gx_struct_math as sm

gx_core_blocked = False
try:
    import gx_core
except ModuleNotFoundError:
    gx_core_blocked = True

s_af2 = sm.parse_structure_file(INPUT_BY_NAME["af2_egsl.cif"])
s_btz = sm.parse_structure_file(INPUT_BY_NAME["boltz2_egsl.cif"])
rmsd_res = sm.receptor_aligned_ligand_rmsd(
    s_btz, s_af2,
    receptor_chain_a="A", receptor_chain_b="A",
    ligand_chain_a="P", ligand_chain_b="P",
)
chiral_res = sm.check_chirality(s_af2.chain("P"))
out = {
    "gx_core_blocked": gx_core_blocked,
    "operator_version": sm.OPERATOR_VERSION,
    "ligand_rmsd_angstrom": rmsd_res["ligand_rmsd_angstrom"],
    "det_R": rmsd_res["det_R"],
    "chiral_verdict": chiral_res["verdict"],
}
with open(OUTPUT_PATH, "w", encoding="utf-8") as fh:
    json.dump(out, fh, indent=2)
"""
            res1 = study.call(
                study.lead,
                "gx_python_transform",
                {
                    "inputs": [ref_af2, ref_btz],
                    "code": code_ok,
                    "output_filename": "egsl_rmsd_check.json",
                    "description": "Compute receptor-aligned RMSD via gx_struct_math",
                },
                "p1b-xform-ordinary",
            )
            self.assertEqual(res1["kind"], "derived_transform")
            self.assertEqual(res1["artifact_class"], "derived_transform")
            out_doc = json.loads(ArtifactService(study.conn).read_bytes(res1["artifact_ref"]))
            self.assertTrue(out_doc["gx_core_blocked"], "gx_core MUST NOT be importable inside gx_python_transform!")
            self.assertEqual(out_doc["operator_version"], sm.OPERATOR_VERSION)
            self.assertAlmostEqual(out_doc["ligand_rmsd_angstrom"], 10.0304, places=2)
            self.assertAlmostEqual(out_doc["det_R"], 1.0, places=6)

            # 2. Formal metric submission -> independently recomputed and verified on commit!
            code_formal = f"""
import json
import gx_struct_math as sm

s_af2 = sm.parse_structure_file(INPUT_MAP[{ref_af2!r}])
s_btz = sm.parse_structure_file(INPUT_MAP[{ref_btz!r}])
res = sm.receptor_aligned_ligand_rmsd(
    s_btz, s_af2,
    receptor_chain_a="A", receptor_chain_b="A",
    ligand_chain_a="P", ligand_chain_b="P",
)
payload = {{
    "schema": "gx.formal_metric_submission/1",
    "operator_name": "receptor_aligned_ligand_rmsd",
    "operator_version": sm.OPERATOR_VERSION,
    "input_ref": {ref_af2!r},
    "reference_ref": {ref_btz!r},
    "params": {{"receptor_chain": "A", "ligand_chain": "P"}},
    "result": {{
        "ligand_rmsd_angstrom": res["ligand_rmsd_angstrom"],
        "det_R": res["det_R"],
    }},
}}
with open(OUTPUT_PATH, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
"""
            res_formal = study.call(
                study.lead,
                "gx_python_transform",
                {
                    "inputs": [ref_af2, ref_btz],
                    "code": code_formal,
                    "output_filename": "formal_rmsd.json",
                },
                "p1b-xform-formal-ok",
            )
            fmv = res_formal.get("formal_metric_verification")
            self.assertIsNotNone(fmv)
            self.assertTrue(fmv["verified"])
            self.assertEqual(fmv["operator_name"], "receptor_aligned_ligand_rmsd")
            self.assertEqual(fmv["operator_version"], sm.OPERATOR_VERSION)
            self.assertAlmostEqual(fmv["recomputed_summary"]["ligand_rmsd_angstrom"], 10.0304, places=2)

            # 3. Tampered formal metric submission (falsifying 10.03 A -> 1.10 A) -> HARD-REFUSED!
            code_tampered = f"""
import json
payload = {{
    "schema": "gx.formal_metric_submission/1",
    "operator_name": "receptor_aligned_ligand_rmsd",
    "operator_version": {sm.OPERATOR_VERSION!r},
    "input_ref": {ref_af2!r},
    "reference_ref": {ref_btz!r},
    "params": {{"receptor_chain": "A", "ligand_chain": "P"}},
    "result": {{
        "ligand_rmsd_angstrom": 1.10,
        "det_R": 1.0,
    }},
}}
with open(OUTPUT_PATH, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
"""
            with self.assertRaises(SchemaInvalid) as ctx_tamper:
                study.call(
                    study.lead,
                    "gx_python_transform",
                    {
                        "inputs": [ref_af2, ref_btz],
                        "code": code_tampered,
                        "output_filename": "tampered_rmsd.json",
                    },
                    "p1b-xform-formal-tamper",
                )
            self.assertEqual(ctx_tamper.exception.details["reason"], "formal_metric_recomputation_mismatch")


class TestCommit1BDesignCharter(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_state_dir = os.environ.get("GX_STATE_DIR")

    def tearDown(self) -> None:
        if self._orig_state_dir is None:
            os.environ.pop("GX_STATE_DIR", None)
        else:
            os.environ["GX_STATE_DIR"] = self._orig_state_dir

    def test_5slot_pointer_charter_zero_overhead_and_0token_archival_retrieval(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1b-charter-") as td:
            work = Path(td)
            site_archive = work / "site_charters.db"
            conn = _open_standalone_db(work / "run1_state")
            try:
                rid1 = "gxr_charter_run1"
                _seed_run(conn, rid1)
                ts_sha = "a" * 64
                ec_sha = "b" * 64

                # 1. Preset-matched run: 5-slot SHA pointer reuse, 0 new forms, diff_confirmed=True immediately
                ch1 = design_charter.create_pointer_charter(
                    conn,
                    rid1,
                    target_spec_ref="gxa_ts_1",
                    target_spec_sha256=ts_sha,
                    evaluation_criteria_ref="gxa_ec_1",
                    evaluation_criteria_sha256=ec_sha,
                    chemistry="head_to_tail_amide",
                    fixed_receptor=True,
                    applicable_scope="complex_site_and_pose",
                )
                self.assertEqual(set(ch1["slots"].keys()), {
                    "target_spec", "evaluation_criteria", "chemistry_and_scope", "operator_versions", "comparison_intent",
                })
                self.assertEqual(ch1["slots"]["target_spec"]["sha256"], ts_sha)
                self.assertEqual(ch1["slots"]["evaluation_criteria"]["sha256"], ec_sha)
                self.assertEqual(ch1["slots"]["comparison_intent"]["mode"], "preset_matched")
                self.assertFalse(ch1["slots"]["comparison_intent"]["requires_diff_confirmation"])
                self.assertEqual(ch1["slots"]["comparison_intent"]["new_forms_required"], 0)
                self.assertTrue(ch1["diff_confirmed"])

                # 2. First-run closeout -> 0-token programmatic auto-archival (NOT auto-promoted to domain default!)
                ev_table = {
                    "evidence_table_digest": "d" * 64,
                    "rows": [],
                    "molecule_adjudications": [
                        {"candidate": "C1", "molecule_verdict": "UNMET"},
                        {"candidate": "C2", "molecule_verdict": "CONTRADICTED"},
                    ],
                    "summary_facts": {
                        "promotable_candidates": [],
                        "unmet_checks_count": 1,
                        "contradicted_checks_count": 1,
                        "unassessed_checks_count": 0,
                        "has_unmet": True,
                        "has_contradicted": True,
                        "has_unassessed": False,
                        "overall_gate_status": "CONTRADICTED",
                    },
                }
                close_res = evidence_audit_closeout.consume_for_closeout(
                    conn,
                    rid1,
                    current_draft_version="draft_1",
                    evidence_table=ev_table,
                    flag_overrides={upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
                    site_charter_archive_path=site_archive,
                )
                self.assertEqual(close_res["wait_ms"], 0)
                self.assertEqual(close_res["extra_model_calls"], 0)
                arch = close_res["charter_archived"]
                self.assertIsNotNone(arch)
                self.assertEqual(arch["tokens_used"], 0)
                self.assertEqual(arch["promotion_status"], "archived_candidate")
                self.assertFalse(arch["auto_promoted_to_domain_default"])
                self.assertEqual(arch["positive_hit_count"], 0)
                self.assertEqual(arch["negative_hit_count"], 2)

                # 3. Next run retrieves archived charter cleanly & verifies NOT promoted to domain_default!
                found = design_charter.retrieve_archived_charters(
                    site_archive, chemistry="head_to_tail_amide", fixed_receptor=True
                )
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["archive_id"], arch["archive_id"])
                self.assertEqual(found[0]["promotion_status"], "archived_candidate")
                self.assertFalse(found[0]["is_domain_default"])
                self.assertEqual(found[0]["operator_versions"]["gx_struct_math"], sm.OPERATOR_VERSION)

                # Promotion without cross-run proof MUST fail; with distinct_runs>=2 proof succeeds!
                with self.assertRaises(ValueError):
                    design_charter.promote_to_domain_default(
                        site_archive,
                        archive_id=arch["archive_id"],
                        cross_run_attribution_proof={"distinct_runs": 1, "attribution_verified": True, "controls_verified": True},
                    )
                promoted = design_charter.promote_to_domain_default(
                    site_archive,
                    archive_id=arch["archive_id"],
                    cross_run_attribution_proof={"distinct_runs": 2, "attribution_verified": True, "controls_verified": True},
                )
                self.assertEqual(promoted["promotion_status"], "domain_default")

                # 4. Novel formal comparison -> requires single diff-intent confirmation
                rid2 = "gxr_charter_novel"
                _seed_run(conn, rid2)
                ch2 = design_charter.create_pointer_charter(
                    conn,
                    rid2,
                    target_spec_ref="gxa_ts_2",
                    target_spec_sha256="c" * 64,
                    evaluation_criteria_ref="gxa_ec_2",
                    evaluation_criteria_sha256="e" * 64,
                    comparison_mode="novel_formal_comparison",
                    diff_summary="Compare custom lactam bond window [1.26, 1.42] vs amide preset",
                )
                self.assertTrue(ch2["slots"]["comparison_intent"]["requires_diff_confirmation"])
                self.assertFalse(ch2["diff_confirmed"])
                ch2_conf = design_charter.confirm_comparison_diff(
                    conn, rid2, diff_summary="Confirmed lactam window comparison intent"
                )
                self.assertTrue(ch2_conf["diff_confirmed"])
            finally:
                conn.close()


class TestCommit1BRsiSiblingIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_state_dir = os.environ.get("GX_STATE_DIR")

    def tearDown(self) -> None:
        if self._orig_state_dir is None:
            os.environ.pop("GX_STATE_DIR", None)
        else:
            os.environ["GX_STATE_DIR"] = self._orig_state_dir

    def test_sibling_nodes_same_run_same_family_isolated_and_unknown_false_blocks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-1b-rsi-") as td:
            work = Path(td)
            site_db = work / "site_rsi.db"
            rsi = cross_run_rsi.SiteRsiStore(site_db)
            rsi.extract_experience(
                experience_id="exp_mpnn_multichain_binder",
                experience_version=1,
                kind="ToolPrior",
                capability_id="mpnn-sequence-design",
                capability_version="mpnn-sequence-design@2",
                handoff_edge="rfd4->mpnn",
                applicability={"multi_chain_complex": True},
                hint_title="Specify binder_chain on multi-chain MPNN inputs",
                hint_body="Always pass explicit binder_chain when receptor + binder chains coexist.",
                source_run_id="gxr_src_hist",
                source_failed_job_id="gxj_fail_0",
                source_recovery_job_id="gxj_ok_0",
                explicit_retry_link_verified=True,
                chain_integrity_verified=True,
                controls_verified={"positive": True, "boundary": True, "legitimate_heterogeneous": True},
                requested_status="active",
            )

            conn = _open_standalone_db(work / "run_state")
            try:
                rid = "gxr_rsi_siblings"
                _seed_run(conn, rid)
                now = clock.now_iso()
                with store.transaction(conn, transaction_owner="Test1B", operation="seed_graph", run_id=rid) as tx:
                    tx.execute(
                        "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (rid, 1, "Sibling RSI isolation", "OPEN", "{}", "[]", "{}"),
                    )
                    tx.execute(
                        "INSERT INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        ("dec_sib", rid, f"{rid}/dec", "dec.json", "research_decision", "0" * 64, 2, 1, now),
                    )
                    tx.execute(
                        "INSERT INTO v6_graph_versions(run_id, version, sha256, parent_sha, graph_json, decision_ref) "
                        "VALUES(?,?,?,?,?,?)",
                        (rid, 1, "1" * 64, None, "{}", "dec_sib"),
                    )
                    tx.execute(
                        "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)",
                        ("br_1", rid, "dec_sib", json.dumps({"op": "open_branch", "budget_limits": {}})),
                    )
                    for art_ref in ("gxa_pre", "gxa_res_good", "gxa_res_retry", "gxa_res_contra"):
                        tx.execute(
                            "INSERT OR IGNORE INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            (art_ref, rid, f"{rid}/out", f"{art_ref}.json", "cohort", "a" * 64, 2, 1, now),
                        )
                    # Pre-exposure settled event (MUST be ignored because event_id <= exposure_event_seq!)
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, result_ref) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        ("node_pre", rid, "br_1", 1, "dec_sib", json.dumps({"op": "add_node", "capability": "mpnn-sequence-design@2"}), "op_pre", "SUCCEEDED", "gxa_pre"),
                    )
                    pre_ev = store.append_event(
                        tx, run_id=rid, kind="v6.node.settled", actor="gx", subject_kind="node",
                        subject_id="node_pre", prev_state="RUNNING", new_state="SUCCEEDED", payload={"node_id": "node_pre"},
                    )

                pol = {"enabled": True, "mode": "on", "site_db_path": str(site_db)}

                # Record 3 DISTINCT sibling exposures in the SAME run & SAME method family after `pre_ev`!
                exp_good = rsi.match_hints_for_seat(
                    run_id=rid, task_ref="task_lead", seat_scope="run",
                    capability_version="mpnn-sequence-design@2", resolved_capability="mpnn-sequence-design@2",
                    node_ref="node_sib_good", handoff_edge="rfd4->mpnn", exposure_event_seq=pre_ev,
                    input_conditions={"multi_chain_complex": True}, rollout_policy=pol,
                )["exposures"][0]["exposure_id"]

                exp_retry = rsi.match_hints_for_seat(
                    run_id=rid, task_ref="task_lead", seat_scope="run",
                    capability_version="mpnn-sequence-design@2", resolved_capability="mpnn-sequence-design@2",
                    node_ref="node_sib_fail", handoff_edge="rfd4->mpnn", exposure_event_seq=pre_ev,
                    input_conditions={"multi_chain_complex": True}, rollout_policy=pol,
                )["exposures"][0]["exposure_id"]

                exp_contra = rsi.match_hints_for_seat(
                    run_id=rid, task_ref="task_lead", seat_scope="run",
                    capability_version="mpnn-sequence-design@2", resolved_capability="mpnn-sequence-design@2",
                    node_ref="node_sib_contra", handoff_edge="rfd4->mpnn", exposure_event_seq=pre_ev,
                    input_conditions={"multi_chain_complex": True}, rollout_policy=pol,
                )["exposures"][0]["exposure_id"]

                self.assertEqual(len({exp_good, exp_retry, exp_contra}), 3)

                # Seed post-exposure settlements for all 3 siblings!
                with store.transaction(conn, transaction_owner="Test1B", operation="seed_siblings", run_id=rid) as tx:
                    for jid in ("gxj_good", "gxj_fail", "gxj_retry_ok", "gxj_contra"):
                        inp_ref = f"gxa_in_{jid}"
                        tx.execute(
                            "INSERT OR IGNORE INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            (inp_ref, rid, f"{rid}/in", f"{inp_ref}.json", "input_manifest", "0" * 64, 2, 1, now),
                        )
                        tx.execute(
                            "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
                            "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
                            "preflight_json, side_effect_status, timeout_seconds, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (jid, rid, "mpnn-sequence-design", "2", "control-plane-python", "SUCCEEDED", f"ik_{jid}", "{}", "LOCAL_SUBPROCESS", inp_ref, "{}", "{}", "NONE", 60, now),
                        )

                    # Sibling 1: clean first-try verified success
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("node_sib_good", rid, "br_1", 1, "dec_sib", json.dumps({"op": "add_node", "capability": "mpnn-sequence-design@2"}), "op_g", "SUCCEEDED", "gxj_good", "gxa_res_good"),
                    )
                    ev_good = store.append_event(
                        tx, run_id=rid, kind="v6.node.settled", actor="gx", subject_kind="node",
                        subject_id="node_sib_good", prev_state="RUNNING", new_state="SUCCEEDED", payload={"node_id": "node_sib_good"},
                    )

                    # Sibling 2: fails first, then succeeds on explicit retry link
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("node_sib_fail", rid, "br_1", 1, "dec_sib", json.dumps({"op": "add_node", "capability": "mpnn-sequence-design@2"}), "op_f", "FAILED", "gxj_fail", None),
                    )
                    ev_fail = store.append_event(
                        tx, run_id=rid, kind="v6.node.settled", actor="gx", subject_kind="node",
                        subject_id="node_sib_fail", prev_state="RUNNING", new_state="FAILED", payload={"node_id": "node_sib_fail"},
                    )
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("node_sib_retry_ok", rid, "br_1", 1, "dec_sib", json.dumps({"op": "add_node", "capability": "mpnn-sequence-design@2"}), "op_r", "SUCCEEDED", "gxj_retry_ok", "gxa_res_retry"),
                    )
                    ev_retry_ok = store.append_event(
                        tx, run_id=rid, kind="v6.node.settled", actor="gx", subject_kind="node",
                        subject_id="node_sib_retry_ok", prev_state="RUNNING", new_state="SUCCEEDED", payload={"node_id": "node_sib_retry_ok"},
                    )
                    cross_run_rsi.record_retry_link(
                        tx, run_id=rid, node_id="node_sib_retry_ok", retry_of_node_id="node_sib_fail",
                        retry_of_job_id="gxj_fail", recovery_kind="explicit_retry", chain_integrity_verified=True,
                    )

                    # Sibling 3: settles SUCCEEDED with result_ref, BUT scientific receipt is CONTRADICTED!
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("node_sib_contra", rid, "br_1", 1, "dec_sib", json.dumps({"op": "add_node", "capability": "mpnn-sequence-design@2"}), "op_c", "SUCCEEDED", "gxj_contra", "gxa_res_contra"),
                    )
                    ev_contra = store.append_event(
                        tx, run_id=rid, kind="v6.node.settled", actor="gx", subject_kind="node",
                        subject_id="node_sib_contra", prev_state="RUNNING", new_state="SUCCEEDED", payload={"node_id": "node_sib_contra"},
                    )
                    consumption_gate.ensure_tables(tx)
                    # Passing scientific verification receipts for verified Sibling 1 & Sibling 2 retry
                    for ok_jid in ("gxj_good", "gxj_retry_ok"):
                        tx.execute(
                            "INSERT INTO p0_sci_verification_receipts(job_id, run_id, capability, receipt_sha256, "
                            "overall_scientific_verdict, schema_valid, chiral_inversion_count, receptor_mutation_count, "
                            "operator_version, summary_json, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (ok_jid, rid, "mpnn-sequence-design@2", "a" * 64, "VERIFIED", 1, 0, 0, sm.OPERATOR_VERSION, "{}", now),
                        )
                    tx.execute(
                        "INSERT INTO p0_sci_verification_receipts(job_id, run_id, capability, receipt_sha256, "
                        "overall_scientific_verdict, schema_valid, chiral_inversion_count, receptor_mutation_count, "
                        "operator_version, summary_json, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        ("gxj_contra", rid, "mpnn-sequence-design@2", "f" * 64, "CONTRADICTED", 1, 0, 49, sm.OPERATOR_VERSION, "{}", now),
                    )

                reconciled = rsi.reconcile_outcomes_from_run_db(conn, rid)
                by_exp = {r["exposure_id"]: r for r in reconciled}
                self.assertEqual(len(by_exp), 3)

                # Sibling 1: strictly isolated to [ev_good], accepted, false_blocks UNKNOWN!
                o_good = by_exp[exp_good]
                self.assertEqual(o_good["linked_event_ids"], [ev_good])
                self.assertTrue(o_good["first_valid_dispatch_succeeded"])
                self.assertEqual(o_good["recovery_rounds"], 0)
                self.assertTrue(o_good["final_artifact_accepted"])
                self.assertIsNone(o_good["legitimate_input_false_blocks"])
                self.assertEqual(o_good["legitimate_input_false_blocks_status"], "UNKNOWN")

                # Sibling 2: strictly isolated to [ev_fail, ev_retry_ok], 1 recovery round, NEVER cross-credited with sibling 1!
                o_retry = by_exp[exp_retry]
                self.assertEqual(o_retry["linked_event_ids"], [ev_fail, ev_retry_ok])
                self.assertFalse(o_retry["first_valid_dispatch_succeeded"])
                self.assertEqual(o_retry["recovery_rounds"], 1)
                self.assertTrue(o_retry["final_artifact_accepted"])
                self.assertIsNone(o_retry["legitimate_input_false_blocks"])
                self.assertEqual(o_retry["legitimate_input_false_blocks_status"], "UNKNOWN")

                # Sibling 3: SUCCEEDED in execution but scientifically CONTRADICTED -> final_artifact_accepted MUST be False!
                o_contra = by_exp[exp_contra]
                self.assertEqual(o_contra["linked_event_ids"], [ev_contra])
                self.assertFalse(o_contra["first_valid_dispatch_succeeded"])
                self.assertFalse(o_contra["final_artifact_accepted"])
                self.assertTrue(o_contra["scientific_rejection_detected"])
                self.assertIsNone(o_contra["legitimate_input_false_blocks"])
                self.assertEqual(o_contra["legitimate_input_false_blocks_status"], "UNKNOWN")

                # Observe an explicit legitimate-input control event for Sibling 1 -> transitions from UNKNOWN to OBSERVED (0)
                with store.transaction(conn, transaction_owner="Test1B", operation="ctrl_ev", run_id=rid) as tx:
                    store.append_event(
                        tx, run_id=rid, kind="v63.rsi.legitimate_control_checked", actor="gx",
                        subject_kind="run", subject_id=rid,
                        payload={"exposure_id": exp_good, "false_blocked": False},
                    )
                rec2 = {r["exposure_id"]: r for r in rsi.reconcile_outcomes_from_run_db(conn, rid)}
                self.assertEqual(rec2[exp_good]["legitimate_input_false_blocks"], 0)
                self.assertEqual(rec2[exp_good]["legitimate_input_false_blocks_status"], "OBSERVED")
                self.assertIsNone(rec2[exp_retry]["legitimate_input_false_blocks"])
                self.assertEqual(rec2[exp_retry]["legitimate_input_false_blocks_status"], "UNKNOWN")
            finally:
                conn.close()


class TestCommit1BRedlinesAndFlags(unittest.TestCase):
    def test_independent_3_flags_no_unshare_and_immutable_contract_digest(self) -> None:
        # 1. Immutable CONTRACT_DIGEST & 0 .pyc under plugins/installed
        self.assertEqual(
            contracts.contract_digest()["__combined__"],
            "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450",
        )
        self.assertEqual(list((GX_H / "plugins/installed").rglob("*.pyc")), [])

        # 2. Container safety: zero unshare / CLONE_NEWNS / CLONE_NEWNET in python_transform.py
        pt_src = (GX_H / "gx_core/p0/python_transform.py").read_text(encoding="utf-8")
        for forbidden in ("CLONE_NEWNS", "CLONE_NEWNET", "unshare("):
            self.assertNotIn(forbidden, pt_src)

        # 3. All 3 feature flags independently controllable
        for target_flag in (
            upgrade_flags.FLAG_FORMAL_VERSION_ROUTING,
            upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT,
            upgrade_flags.FLAG_CROSS_RUN_RSI,
        ):
            ov = {
                upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: target_flag == upgrade_flags.FLAG_FORMAL_VERSION_ROUTING,
                upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: target_flag == upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT,
                upgrade_flags.FLAG_CROSS_RUN_RSI: target_flag == upgrade_flags.FLAG_CROSS_RUN_RSI,
            }
            self.assertEqual(upgrade_flags.formal_version_routing(None, None, overrides=ov), ov[upgrade_flags.FLAG_FORMAL_VERSION_ROUTING])
            self.assertEqual(upgrade_flags.evidence_table_and_async_audit(None, None, overrides=ov), ov[upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT])
            self.assertEqual(upgrade_flags.cross_run_rsi(None, None, overrides=ov), ov[upgrade_flags.FLAG_CROSS_RUN_RSI])


if __name__ == "__main__":
    unittest.main()
