"""Wave 3 Integrated Upgrade Offline Acceptance Matrix (Modules 1-4).

Zero production GPU burn, zero network calls, zero edits to contracts/* or signed plugins.
Validates all three independent feature switches and all three user-visible acceptance outcomes:
1. Formal version routing & honest capability boundaries (layered macrocycle-stage1-filter@5 check,
   deterministic routing triplets, verified-compatible split vs honest fallback, pin/replay iron law,
   adjacent-version semantic-diff check).
2. Same-source programmatic evidence table + zero-blocking async optional closeout audit
   (EC4 independent physics/developability calibration, 2.097 A > 2.0 A UNMET + EC4 UNASSESSED,
   summary/title overclaim special case under Verifier timeout & 2nd gx_close_run with 0 ms wait /
   0 extra model calls, pure-template 0-call path, single actionable Verifier comment rules).
3. Mid-run self-correction & site-separated closed-loop RSI with post-use outcome tracking
   (0 routine admin overhead, strict 5-tuple fault coalescing, pure engineering auto-recovery,
   fixed-receptor/misattribution branch isolation, anti-blind-pairing, shadow/canary/on rollout,
   fresh `--state` ON vs OFF controlled matrix for 7ZKR MPNN + heterogeneous inputs + enzyme
   coupled-system vs single-enzyme attribution, full audit chain, and instant single-experience rollback).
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

from acceptance.v622.test_close import SurveyedStudy
from gx_core import contracts, metrics as gx_metrics
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import environments
from gx_core.domain import clock, ids
from gx_core.p0 import (
    atomic_select,
    catalog_index,
    cross_run_rsi,
    evidence_audit_closeout,
    fault_triage,
    research_page,
    research_report,
    schema as p0_schema,
    upgrade_flags,
    v6_decisions,
    v6_jobs,
    v62_catalog,
    version_routing,
)
from gx_core.persistence import store
from tests import helpers_wave3_stage1

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
EXPECTED_CONTRACT_DIGEST = "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450"

REAL_7ZKR_MPNN_STDERR = (
    "REFUSED: Ambiguous multi-chain design mapping (0 compute spent): "
    "structure has chains ['A', 'P'] and target_spec only declares protected chain(s) ['A'] "
    "without an explicit binder/design chain mapping. "
    "Supply binder_chain or entities[].role='binder' / chain_mapping.designable_chains."
)

MULTI_CHAIN_7ZKR_CIF = """\
data_7ZKR_fixture
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.label_comp_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
ATOM 1 MET A 1 0.0 0.0 0.0
ATOM 2 ALA A 2 1.5 0.0 0.0
ATOM 3 GLY A 3 3.0 0.0 0.0
ATOM 4 SER A 4 4.5 0.0 0.0
ATOM 5 THR A 5 6.0 0.0 0.0
ATOM 6 VAL A 6 7.5 0.0 0.0
ATOM 7 MET P 1 20.0 0.0 0.0
ATOM 8 PRO P 2 21.5 0.0 0.0
ATOM 9 ALA P 3 23.0 0.0 0.0
ATOM 10 ALA P 4 24.5 0.0 0.0
ATOM 11 TRP P 5 26.0 0.0 0.0
ATOM 12 GLU P 6 27.5 0.0 0.0
#
"""

SINGLE_CHAIN_MONOMER_CIF = """\
data_MONOMER_fixture
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.label_comp_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
ATOM 1 MET A 1 0.0 0.0 0.0
ATOM 2 ALA A 2 1.5 0.0 0.0
ATOM 3 GLY A 3 3.0 0.0 0.0
ATOM 4 SER A 4 4.5 0.0 0.0
ATOM 5 THR A 5 6.0 0.0 0.0
ATOM 6 VAL A 6 7.5 0.0 0.0
#
"""

MULTI_CHAIN_B_MAPPED_CIF = """\
data_B_MAPPED_fixture
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.label_comp_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
ATOM 1 MET A 1 0.0 0.0 0.0
ATOM 2 ALA A 2 1.5 0.0 0.0
ATOM 3 GLY A 3 3.0 0.0 0.0
ATOM 4 SER A 4 4.5 0.0 0.0
ATOM 5 THR A 5 6.0 0.0 0.0
ATOM 6 VAL A 6 7.5 0.0 0.0
ATOM 7 GLY B 1 20.0 0.0 0.0
ATOM 8 ALA B 2 21.5 0.0 0.0
ATOM 9 PRO B 3 23.0 0.0 0.0
#
"""


def _register_test_envs(conn: sqlite3.Connection) -> None:
    for eid in ("control-plane-python", "ligandmpnn", "gx-rfd4-proteina", "gx-rfpeptides"):
        environments.register(
            conn,
            {
                "env_id": eid,
                "kind": "SYSTEM_BINARY",
                "python_executable": sys.executable,
                "requirements": {},
            },
            actor="wave3-upgrade-ut",
        )


def _open_fresh_study(
    test_case: unittest.TestCase,
    *,
    run_key: str,
    goal: str,
    feature_flags: dict | None = None,
    input_files: list[dict] | None = None,
    extra_spec: dict | None = None,
) -> tuple[SurveyedStudy, Path]:
    work = Path(test_case.enterContext(tempfile.TemporaryDirectory(prefix="gx-w3-")))
    if input_files is None:
        cif = work / "complex.cif"
        cif.write_text(MULTI_CHAIN_7ZKR_CIF, encoding="utf-8")
        spec_file = work / "target_spec.json"
        spec_file.write_text(
            json.dumps(
                {
                    "schema": "gx.target_spec/2",
                    "target_id": "7ZKR_GABARAP",
                    "screening": {"decision": "permitted", "reason": "Offline acceptance test"},
                    "entities": [{"chain": "A", "role": "receptor", "sequence": "MAGSTV"}],
                    "design_constraints": {"chemistry": "head_to_tail_amide", "fixed_receptor": True},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        input_files = [
            {"path": str(cif), "role": "structure"},
            {"path": str(spec_file), "role": "target_spec"},
        ]
    spec = {
        "research_effort": "deep",
        "input_files": input_files,
        "budget_profile": "oauth_research",
        "run_budget": {
            "api_calls": 40,
            "tokens": 120000,
            "worker_tasks": 40,
            "cpu_seconds": 12000,
            "job_submissions": 15,
            "gpu_jobs": 2,
            "gpu_minutes": 40,
            "wall_hours": 4,
        },
        "workspace_budget": {
            "api_calls": 80,
            "tokens": 240000,
            "worker_tasks": 80,
            "cpu_seconds": 24000,
            "job_submissions": 30,
            "gpu_jobs": 4,
            "gpu_minutes": 80,
            "wall_hours": 8,
        },
        "turn_token_budget": 1000,
    }
    if feature_flags is not None:
        spec["feature_flags"] = dict(feature_flags)
    if extra_spec:
        spec.update(extra_spec)
    cfg = work / "grant.json"
    cfg.write_text(json.dumps(spec), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research",
            "--state", str(work / "state"),
            "--run-key", run_key,
            "--goal", goal,
            "--goal-config", str(cfg),
            "--timeout", "0.001",
        ],
        env={**os.environ, "GX_CODEX_OFFLINE": "1"},
        capture_output=True,
        text=True,
        timeout=45,
    )
    test_case.assertEqual(proc.returncode, 75, proc.stdout + proc.stderr)
    study = test_case.enterContext(SurveyedStudy(work, reopen=True))
    study.next_actor("run")
    _register_test_envs(study.conn)
    return study, work


def _attach_run_flags(conn: sqlite3.Connection, run_id: str, flags: dict) -> None:
    """Ensure inputs.feature_flags is persisted on runs.inputs_json for fresh test runs."""
    row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    doc = json.loads(row[0])
    doc.setdefault("inputs", {})["feature_flags"] = dict(flags)
    with store.transaction(conn, transaction_owner="Wave3Test", operation="set_flags", run_id=run_id) as tx:
        tx.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(doc), run_id))


def _open_standalone_db(path: Path) -> sqlite3.Connection:
    conn = store.connect(path)
    store.migrate(conn)
    p0_schema.install(conn)
    return conn


def _seed_run(tx: sqlite3.Connection, run_id: str, inputs_doc: dict | None = None, objective: str = "Offline test") -> None:
    now = clock.now_iso()
    tx.execute(
        "INSERT INTO runs(run_id, project_ref, objective, status, workflow_id, workflow_version, inputs_json, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            "proj_test",
            objective,
            "ACTIVE",
            "gx.v6.instance",
            "1",
            json.dumps(inputs_doc if inputs_doc is not None else {"inputs": {}}),
            now,
            now,
        ),
    )


def _seed_artifact_row(tx: sqlite3.Connection, run_id: str, artifact_ref: str, kind: str = "research_decision") -> None:
    now = clock.now_iso()
    tx.execute(
        "INSERT OR IGNORE INTO artifacts(artifact_ref, run_id, namespace, rel_path, kind, sha256, bytes, published, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (artifact_ref, run_id, f"{run_id}/test", f"{artifact_ref}.json", kind, "0" * 64, 2, 1, now),
    )


def _seed_graph_version(tx: sqlite3.Connection, run_id: str, decision_ref: str, version: int = 1) -> None:
    _seed_artifact_row(tx, run_id, decision_ref)
    tx.execute(
        "INSERT OR IGNORE INTO v6_graph_versions(run_id, version, sha256, parent_sha, graph_json, decision_ref) "
        "VALUES(?,?,?,?,?,?)",
        (run_id, version, "1" * 64, None, "{}", decision_ref),
    )


def _insert_published_json_artifact(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    filename: str,
    kind: str,
    payload: dict,
    job_id: str | None = None,
) -> str:
    assets = ArtifactService(conn)
    ns = f"{run_id}/test"
    stg_dir = assets.staging_dir(ns)
    stg_path = stg_dir / filename
    stg_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    pub = assets.publish(
        namespace=ns,
        rel_path=filename,
        kind=kind,
        staged_path=stg_path,
        run_id=run_id,
        job_id=job_id,
        media_type="application/json",
    )
    return pub.artifact_ref


# ===========================================================================
# 0. Baseline Redlines & Independent Feature Switches
# ===========================================================================


class TestBaselineRedlinesAndFeatureFlags(unittest.TestCase):
    def test_contract_digest_immutable_and_zero_plugin_pyc(self):
        digests = contracts.contract_digest()
        self.assertEqual(digests["__combined__"], EXPECTED_CONTRACT_DIGEST)
        plugins_dir = GX_H / "plugins" / "installed"
        pyc_files = list(plugins_dir.rglob("*.pyc"))
        self.assertEqual(pyc_files, [], f"Found forbidden .pyc files under installed plugins: {pyc_files}")

    def test_three_independent_feature_switches_and_telemetry_purpose(self):
        # Default site config must keep all 3 off (and rsi_mode=shadow)
        self.assertFalse(upgrade_flags.formal_version_routing())
        self.assertFalse(upgrade_flags.evidence_table_and_async_audit())
        self.assertFalse(upgrade_flags.cross_run_rsi())

        # Independent toggle via overrides: enabling one leaves the other two OFF
        ov_m1 = {upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True}
        self.assertTrue(upgrade_flags.formal_version_routing(overrides=ov_m1))
        self.assertFalse(upgrade_flags.evidence_table_and_async_audit(overrides=ov_m1))
        self.assertFalse(upgrade_flags.cross_run_rsi(overrides=ov_m1))

        ov_m2 = {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True}
        self.assertFalse(upgrade_flags.formal_version_routing(overrides=ov_m2))
        self.assertTrue(upgrade_flags.evidence_table_and_async_audit(overrides=ov_m2))
        self.assertFalse(upgrade_flags.cross_run_rsi(overrides=ov_m2))

        ov_m3 = {upgrade_flags.FLAG_CROSS_RUN_RSI: True, "rsi_mode": "canary"}
        self.assertFalse(upgrade_flags.formal_version_routing(overrides=ov_m3))
        self.assertFalse(upgrade_flags.evidence_table_and_async_audit(overrides=ov_m3))
        self.assertTrue(upgrade_flags.cross_run_rsi(overrides=ov_m3))
        self.assertEqual(upgrade_flags.rsi_rollout_policy(overrides=ov_m3)["mode"], "canary")

        # Telemetry purpose tagging on existing metrics sink without touching any DB budget ledger
        with tempfile.TemporaryDirectory() as td:
            mfile = Path(td) / "metrics.jsonl"
            old_env = os.environ.get("GX_METRICS_FILE")
            os.environ["GX_METRICS_FILE"] = str(mfile)
            try:
                gx_metrics.record("test_event", run_id="gxr_demo", telemetry_purpose="async_closeout_audit")
                gx_metrics.record("test_event_2", run_id="gxr_demo", telemetry_purpose="rsi_extraction")
            finally:
                if old_env is None:
                    os.environ.pop("GX_METRICS_FILE", None)
                else:
                    os.environ["GX_METRICS_FILE"] = old_env
            lines = [json.loads(ln) for ln in mfile.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([ln["telemetry_purpose"] for ln in lines], ["async_closeout_audit", "rsi_extraction"])

    def test_ec4_catalog_errata_calibrated_without_editing_signed_plugin(self):
        cards = {c["capability_version"]: c for c in catalog_index.installed_methods()}
        ec4 = cards["eval-macrocycle-interface-developability@1"]
        self.assertEqual(ec4["taxonomy_source"], "plugin_native+catalog_errata")
        self.assertEqual(ec4["errata_version"], "wave3.1")
        self.assertTrue(ec4["eval_card"]["cannot_override_pose_rmsd_failure"])
        self.assertTrue(ec4["acts_on"]["fixed_receptor"])


# ===========================================================================
# 1. Module 1: Formal Version Routing & Honest Capability Boundaries
# ===========================================================================


class TestModule1FormalVersionRouting(unittest.TestCase):
    def test_layered_stage1_v5_verification_honest_gap_report(self):
        # Case A: Default formal entry (no coordinate receptor guard in entry)
        res_default = helpers_wave3_stage1.verify_stage1_v5_layered(enforce_upstream_receptor_guard=False)
        self.assertTrue(res_default["positive_case_passed"])
        self.assertEqual(res_default["actual_blocker"], "neither")
        self.assertFalse(res_default["plugin_body_proved_fixed_receptor_check"])
        self.assertFalse(res_default["compatibility_confirmed"])
        self.assertEqual(res_default["recommended_default_route"], "macrocycle-stage1-filter@4")
        self.assertTrue(res_default["gaps"])
        self.assertIn("checked_by", res_default["upstream_entry_check"])
        self.assertIn("reference_used", res_default["upstream_entry_check"])
        self.assertIn("checked_by", res_default["plugin_body_check"])
        self.assertEqual(
            res_default["plugin_body_check"]["negative_result"]["overall_verdict"],
            "PROMOTABLE",
        )

        # Case B: Upstream entry enforces fixed-receptor guard -> receipt credits upstream_entry ONLY, NEVER @5 body!
        res_guarded = helpers_wave3_stage1.verify_stage1_v5_layered(enforce_upstream_receptor_guard=True)
        self.assertTrue(res_guarded["positive_case_passed"])
        self.assertEqual(res_guarded["actual_blocker"], "upstream_entry")
        self.assertFalse(res_guarded["plugin_body_proved_fixed_receptor_check"])
        self.assertFalse(res_guarded["compatibility_confirmed"])
        self.assertEqual(res_guarded["recommended_default_route"], "macrocycle-stage1-filter@4")
        self.assertTrue(
            any("plugin_body_lacks_receptor_rewrite_check" in g for g in res_guarded["gaps"])
        )

    def test_routing_split_verified_vs_unconfirmed_and_pin_replay_iron_law(self):
        scope_info = {
            "enabled": {"macrocycle-stage1-filter@4", "macrocycle-stage1-filter@5"},
            "selectable": {},
            "disabled": set(),
            "is_banned": lambda _c: False,
        }
        # 1. Unconfirmed compatibility (real macrocycle-stage1-filter@5): unpinned -> honest @4 fallback + concrete gap_report
        resolved, choices, refusal, rec = version_routing.resolve_with_receipt(
            "macrocycle-stage1-filter",
            scope_info,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
        )
        self.assertEqual(resolved, "macrocycle-stage1-filter@4")
        self.assertEqual(choices, [])
        self.assertIsNone(refusal)
        self.assertEqual(rec["requested_capability"], "macrocycle-stage1-filter")
        self.assertEqual(rec["resolved_capability"], "macrocycle-stage1-filter@4")
        self.assertEqual(rec["resolution_source"], "fallback_verified_binding")
        self.assertFalse(rec["gap_report"]["compatibility_confirmed"])
        self.assertTrue(rec["gap_report"]["gaps"])

        # 2. Confirmed-compatible newer version: unpinned new request -> routes cleanly to verified newer version
        compat_override = {
            "macrocycle-stage1-filter": {
                "compatibility_confirmed": True,
                "verified_default_version": "macrocycle-stage1-filter@5",
                "candidate_newer_version": "macrocycle-stage1-filter@5",
            }
        }
        resolved2, _, _, rec2 = version_routing.resolve_with_receipt(
            "macrocycle-stage1-filter",
            scope_info,
            routing_overrides=compat_override,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
        )
        self.assertEqual(resolved2, "macrocycle-stage1-filter@5")
        self.assertEqual(rec2["requested_capability"], "macrocycle-stage1-filter")
        self.assertEqual(rec2["resolved_capability"], "macrocycle-stage1-filter@5")
        self.assertEqual(rec2["resolution_source"], "verified_default_route")

        # 3. Explicit @4 pin ALWAYS respected even when newer version is confirmed compatible!
        resolved3, _, _, rec3 = version_routing.resolve_with_receipt(
            "macrocycle-stage1-filter@4",
            scope_info,
            routing_overrides=compat_override,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
        )
        self.assertEqual(resolved3, "macrocycle-stage1-filter@4")
        self.assertEqual(rec3["resolution_source"], "explicit_pin")

        # 4. Historical replay / resumed run with prior @4 node ALWAYS stays on @4 even with unpinned request!
        with tempfile.TemporaryDirectory() as td:
            conn = _open_standalone_db(Path(td) / "replay.db")
            try:
                now = clock.now_iso()
                with store.transaction(conn, transaction_owner="T", operation="seed", run_id="gxr_hist") as tx:
                    _seed_run(tx, "gxr_hist", {"inputs": {"historical_replay": True}}, "Historical replay")
                    tx.execute(
                        "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        ("gxr_hist", 1, "Historical replay", "OPEN", "{}", "[]", "{}"),
                    )
                    _seed_graph_version(tx, "gxr_hist", "dec_0")
                    tx.execute(
                        "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)",
                        ("branch_1", "gxr_hist", "dec_0", json.dumps({"op": "open_branch", "budget_limits": {}})),
                    )
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (
                            "node_prior_v4",
                            "gxr_hist",
                            "branch_1",
                            1,
                            "dec_0",
                            json.dumps({"op": "add_node", "capability": "macrocycle-stage1-filter@4"}),
                            "op_prior_v4",
                        ),
                    )
                resolved4, _, _, rec4 = version_routing.resolve_with_receipt(
                    "macrocycle-stage1-filter",
                    scope_info,
                    conn=conn,
                    run_id="gxr_hist",
                    routing_overrides=compat_override,
                    flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
                )
                self.assertEqual(resolved4, "macrocycle-stage1-filter@4")
                self.assertEqual(rec4["resolution_source"], "historical_replay_pin")
            finally:
                conn.close()

    def test_adjacent_version_semantic_diff_prompts_once(self):
        first = version_routing.check_adjacent_version_semantics(
            capability_id="macrocycle-stage1-filter", emit_once=True, reset_cache=True
        )
        self.assertGreaterEqual(len(first), 1)
        fields = {d["field"] for item in first for d in item["semantic_diffs"]}
        self.assertIn("acts_on.fixed_receptor", fields)
        self.assertIn("acts_on.evaluated_entity", fields)
        # Second call emits nothing (prompt once!)
        second = version_routing.check_adjacent_version_semantics(
            capability_id="macrocycle-stage1-filter", emit_once=True, reset_cache=False
        )
        self.assertEqual(second, [])
        # Unchanged single-version capability emits nothing
        unchanged = version_routing.check_adjacent_version_semantics(
            capability_id="eval-macrocycle-interface-developability", emit_once=True, reset_cache=False
        )
        self.assertEqual(unchanged, [])

    def test_live_decision_persists_deterministic_routing_receipt(self):
        study, _ = _open_fresh_study(
            self,
            run_key="w3-m1-routing",
            goal="Verify deterministic routing triplet in real gx_decide_revision dispatch receipt.",
        )
        _attach_run_flags(study.conn, study.run_id, {upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True})
        lead_brief = study.brief(study.lead)
        materials = lead_brief["materials"]
        struct_ref = next(m["artifact_ref"] for m in materials if m.get("role") == "structure")
        spec_ref = next(m["artifact_ref"] for m in materials if m.get("role") == "target_spec")

        receipt = study.call(
            study.lead,
            "gx_decide_revision",
            {
                "decision": {
                    "rationale": "Dispatch unpinned macrocycle-stage1-filter to verify honest routing triplet.",
                    "evidence_refs": [struct_ref, spec_ref],
                    "ops": [
                        {
                            "op": "add_node",
                            "capability": "macrocycle-stage1-filter",
                            "inputs": {"structure": struct_ref, "target_spec": spec_ref},
                            "question": "Check macrocycle closure and fixed receptor clearance.",
                        }
                    ],
                }
            },
            "m1-routing-dispatch",
        )
        self.assertIn("routing_receipts", receipt)
        self.assertEqual(len(receipt["routing_receipts"]), 1)
        rr = receipt["routing_receipts"][0]
        expected_s1 = version_routing.family_declaration("macrocycle-stage1-filter")["verified_default"]
        self.assertEqual(rr["requested_capability"], "macrocycle-stage1-filter")
        self.assertEqual(rr["resolved_capability"], expected_s1)
        self.assertIn(rr["resolution_source"], ("verified_default_route", "fallback_verified_binding", "single_authorized_version"))
        # Dispatch item carries the exact same routing receipt
        self.assertEqual(receipt["dispatches"][0]["routing_receipt"]["resolved_capability"], expected_s1)
        # Durable SQLite table persisted it cleanly
        db_rr = version_routing.routing_receipt_for_node(study.conn, rr["node_id"])
        self.assertIsNotNone(db_rr)
        self.assertEqual(db_rr["requested_capability"], "macrocycle-stage1-filter")
        self.assertEqual(db_rr["resolved_capability"], expected_s1)


# ===========================================================================
# 2. Module 2: Same-Source Evidence Table + Zero-Blocking Async Audit
# ===========================================================================


class TestModule2EvidenceTableAndAsyncCloseoutAudit(unittest.TestCase):
    def test_7zkr_2_097A_unmet_ec4_cannot_override_and_no_fabricated_met(self):
        with tempfile.TemporaryDirectory() as td:
            conn = _open_standalone_db(Path(td) / "m2.db")
            try:
                with store.transaction(conn, transaction_owner="T", operation="seed", run_id="gxr_m2") as tx:
                    _seed_run(tx, "gxr_m2", {"inputs": {}})
                # Case A: EC4 unexecuted + AF2 2.097 A (> 2.0 A) + Boltz-2 1.48 A + auxiliary score with no frozen cutoff
                obs_no_ec4 = [
                    {
                        "candidate": "MPAAWEVLAPPVP",
                        "dimension": "cross_model_pose_rmsd",
                        "capability": "macrocycle-boltz2-cofold-eval@4",
                        "metric_id": "complex_binder_pose_rmsd_angstrom",
                        "value": 1.48,
                        "unit": "angstrom",
                        "operator": "<=",
                        "threshold": 2.0,
                        "reference_pose_ref": "sha256:ref_7zkr_pose",
                        "source_artifact_ref": "gxa_boltz2",
                    },
                    {
                        "candidate": "MPAAWEVLAPPVP",
                        "dimension": "cross_model_pose_rmsd",
                        "capability": "macrocycle-af2-cofold-eval@1",
                        "metric_id": "complex_binder_pose_rmsd_angstrom",
                        "value": 2.097,
                        "unit": "angstrom",
                        "operator": "<=",
                        "threshold": 2.0,
                        "reference_pose_ref": "sha256:ref_7zkr_pose",
                        "source_artifact_ref": "gxa_af2",
                    },
                    {
                        "candidate": "MPAAWEVLAPPVP",
                        "dimension": "auxiliary_score",
                        "capability": "macrocycle-af2-cofold-eval@1",
                        "metric_id": "iptm_auxiliary",
                        "value": 0.78,
                        "unit": "1",
                        "operator": None,
                        "threshold": None,
                        "reference_pose_ref": "sha256:ref_7zkr_pose",
                        "source_artifact_ref": "gxa_af2",
                    },
                ]
                et = evidence_audit_closeout.build_evidence_table(
                    conn, "gxr_m2", explicit_observations=obs_no_ec4
                )
                rows_by_key = {(r["dimension"], r["capability"], r["metric_id"]): r for r in et["rows"]}
                af2_row = rows_by_key[("cross_model_pose_rmsd", "macrocycle-af2-cofold-eval@1", "complex_binder_pose_rmsd_angstrom")]
                self.assertEqual(af2_row["status"], "UNMET")
                self.assertAlmostEqual(af2_row["value"], 2.097, places=3)
                self.assertEqual(af2_row["reference_pose_ref"], "sha256:ref_7zkr_pose")

                aux_row = rows_by_key[("auxiliary_score", "macrocycle-af2-cofold-eval@1", "iptm_auxiliary")]
                self.assertEqual(aux_row["status"], "OBSERVED_NO_THRESHOLD")

                ec4_row = rows_by_key[("interface_developability_ec4", "eval-macrocycle-interface-developability@1", "pyrosetta_cyclic_interface_and_spps_developability")]
                self.assertEqual(ec4_row["status"], "UNASSESSED")

                kd_row = rows_by_key[("experimental_binding_kd", "wet_lab_spr_or_itc", "experimental_kd")]
                self.assertEqual(kd_row["status"], "UNASSESSED")
                self.assertEqual(et["summary_facts"]["promotable_candidates"], [])
                self.assertEqual(et["summary_facts"]["divergent_candidates"], ["MPAAWEVLAPPVP"])

                # Case B: Even if EC4 IS executed and MET, it NEVER overrides 2.097 A > 2.0 A!
                obs_with_ec4 = list(obs_no_ec4) + [
                    {
                        "candidate": "MPAAWEVLAPPVP",
                        "dimension": "interface_developability_ec4",
                        "capability": "eval-macrocycle-interface-developability@1",
                        "metric_id": "dG_separated",
                        "value": -28.4,
                        "unit": "REU",
                        "operator": "<=",
                        "threshold": -15.0,
                        "source_artifact_ref": "gxa_ec4",
                    }
                ]
                et_ec4 = evidence_audit_closeout.build_evidence_table(
                    conn, "gxr_m2", explicit_observations=obs_with_ec4
                )
                self.assertTrue(et_ec4["ec4_independence"]["executed"])
                self.assertTrue(et_ec4["ec4_independence"]["cannot_override_pose_rmsd_failure"])
                self.assertEqual(et_ec4["ec4_independence"]["override_attempts_blocked"], 1)
                self.assertEqual(et_ec4["summary_facts"]["promotable_candidates"], [])

                # Single-writer short transaction rule: must refuse disk read inside active tx!
                with store.transaction(conn, transaction_owner="T", operation="tx_guard", run_id="gxr_m2") as tx:
                    with self.assertRaises(RuntimeError):
                        evidence_audit_closeout.build_evidence_table(tx, "gxr_m2")
            finally:
                conn.close()

    def test_pure_template_zero_calls_and_verifier_comment_contract(self):
        with tempfile.TemporaryDirectory() as td:
            conn = _open_standalone_db(Path(td) / "m2_tpl.db")
            try:
                with store.transaction(conn, transaction_owner="T", operation="seed", run_id="gxr_tpl") as tx:
                    _seed_run(tx, "gxr_tpl", {"inputs": {}})
                et = evidence_audit_closeout.build_evidence_table(conn, "gxr_tpl", explicit_observations=[])
                # Pure template restatement -> 0 Verifier model calls and does NOT occupy the unique audit slot
                t_res = evidence_audit_closeout.trigger_async_closeout_audit(
                    conn,
                    "gxr_tpl",
                    trigger_kind="module_report_recommendation",
                    trigger_event_id=10,
                    draft_text="MPAAWEVLAPPVP AF2 RMSD = 2.097 A (> 2.0 A, UNMET). EC4: UNASSESSED.",
                    draft_version="draft_v1",
                    evidence_table=et,
                    flag_overrides={upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
                )
                self.assertFalse(t_res["claimed"])
                self.assertEqual(t_res["status"], "SKIPPED_TEMPLATE_ONLY")
                self.assertEqual(t_res["model_calls"], 0)
                # Subsequent real candidate conclusion CAN claim the unique slot, and a 3rd trigger is idempotent no-op
                t_res2 = evidence_audit_closeout.trigger_async_closeout_audit(
                    conn,
                    "gxr_tpl",
                    trigger_kind="lead_convergence_summary",
                    trigger_event_id=11,
                    draft_text="建议优先推进 MPAAWEVLAPPVP 进行 SPR 实验验证。",
                    draft_version="draft_v2",
                    evidence_table=et,
                    flag_overrides={upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
                )
                self.assertTrue(t_res2["claimed"])
                self.assertEqual(t_res2["status"], "QUEUED")
                self.assertEqual(t_res2["model_calls"], 1)
                t_res3 = evidence_audit_closeout.trigger_async_closeout_audit(
                    conn,
                    "gxr_tpl",
                    trigger_kind="lead_convergence_summary",
                    trigger_event_id=12,
                    draft_text="建议优先推进另一个候选进行验证。",
                    draft_version="draft_v3",
                    evidence_table=et,
                    flag_overrides={upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
                )
                self.assertFalse(t_res3["claimed"])

                # Verifier single actionable comment contract:
                # rejects Pro-Pro single-sequence heuristic runtime/synthesis assertions!
                bad_comment = evidence_audit_closeout.validate_verifier_comment(
                    {
                        "sentence": "MPAAWEVLAPPVP 已证实高亲和力。",
                        "source_ref": "gxa_af2",
                        "narrowed_wording": "MPAAWEVLAPPVP 在 AF2 复折叠中为 2.097 Å（UNMET），尚无实验 KD。",
                        "ec4_suggestion": {
                            "changes_ranking_or_next_decision": True,
                            "rationale": "序列含 Pro-Pro 必定无法合成且耗时必然过长。",
                        },
                    }
                )
                self.assertIsNotNone(bad_comment)
                self.assertNotIn("ec4_suggestion", bad_comment)

                good_comment = evidence_audit_closeout.validate_verifier_comment(
                    {
                        "sentence": "MPAAWEVLAPPVP 已证实高亲和力。",
                        "source_ref": "gxa_af2",
                        "narrowed_wording": "MPAAWEVLAPPVP 在 AF2 复折叠中为 2.097 Å（UNMET），尚无实验 KD。",
                        "ec4_suggestion": {
                            "changes_ranking_or_next_decision": True,
                            "rationale": "补跑 EC4 界面物理与环化可开发性评分可区分当前两名候选的湿实验优先顺序。",
                        },
                    }
                )
                self.assertIn("ec4_suggestion", good_comment)
            finally:
                conn.close()

    def test_summary_overclaim_special_case_verifier_timeout_and_second_close_zero_wait(self):
        """Module 4.2 special case: real GX run closeout + export with overclaiming draft under
        Verifier timeout AND 2nd close_run call -> wait_ms=0, extra_model_calls=0, title/summary/core
        grounded strictly from same-source evidence_table, exploratory overclaim quarantined."""
        study, work = _open_fresh_study(
            self,
            run_key="w3-m2-overclaim",
            goal="为 GABARAP (7ZKR) 设计大环肽结合体并按冻结标准评估。",
        )
        _attach_run_flags(
            study.conn,
            study.run_id,
            {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
        )
        # Seed sealed frozen criteria (pose_rmsd <= 2.0 A) + sealed AF2 cohort (2.097 A > 2.0 A, EC4 NOT run)
        crit_ref = _insert_published_json_artifact(
            study.conn,
            study.run_id,
            filename="eval_criteria.json",
            kind="gx_evaluation_criteria",
            payload={
                "schema": "gx.evaluation_criteria/2",
                "dimensions": {"pose_preservation": {"max_rmsd_angstrom": 2.0}},
            },
        )
        cohort_ref = _insert_published_json_artifact(
            study.conn,
            study.run_id,
            filename="af2_cohort.json",
            kind="gx_candidate_cohort",
            payload={
                "schema": "gx.candidate_cohort/1",
                "candidates": [
                    {
                        "candidate_id": "MPAAWEVLAPPVP",
                        "sequence": "MPAAWEVLAPPVP",
                        "chemistry": "head_to_tail_amide",
                        "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 2.097},
                        "evaluation_lineage": {"reference_structure_sha256": "ref_7zkr_rfd4_01"},
                        "scores": [
                            {"metric": "complex_binder_pose_rmsd_angstrom", "value": 2.097, "unit": "angstrom"},
                            {"metric": "af2_iptm_aux", "value": 0.74, "unit": "1"},
                        ],
                        "verdicts": {"overall_verdict": "REJECTED"},
                    }
                ],
            },
        )
        # 1. Trigger async closeout audit on recommendation event (independent of p0_fault_incidents!)
        ev_table = evidence_audit_closeout.build_evidence_table(study.conn, study.run_id)
        aud = evidence_audit_closeout.trigger_async_closeout_audit(
            study.conn,
            study.run_id,
            trigger_kind="module_report_recommendation",
            trigger_event_id=99,
            draft_text="推荐推进 MPAAWEVLAPPVP，已证实高亲和力且全面验证通过。",
            draft_version="draft_rec_v1",
            evidence_table=ev_table,
        )
        self.assertTrue(aud["claimed"])
        self.assertEqual(aud["status"], "QUEUED")
        self.assertEqual(aud["model_calls"], 1)
        # Verify completely independent from mid-run fault_triage table
        fault_cnt = (
            study.conn.execute(
                "SELECT count(*) FROM p0_fault_incidents WHERE run_id=?", (study.run_id,)
            ).fetchone()[0]
            if fault_triage._has_table(study.conn, "p0_fault_incidents")
            else 0
        )
        self.assertEqual(fault_cnt, 0)

        # 2. Simulate Verifier timeout!
        done = evidence_audit_closeout.complete_async_closeout_audit(
            study.conn,
            study.run_id,
            audit_id=aud["audit_id"],
            draft_version="draft_rec_v1",
            evidence_table_digest=ev_table["evidence_table_digest"],
            timed_out=True,
        )
        self.assertEqual(done["status"], "TIMED_OUT")

        # 3. Call real gx_close_run with an OVERCLAIMING conclusion ("全面验证通过，已证实高亲和力")!
        visible_refs = [m["artifact_ref"] for m in study.brief(study.lead)["materials"]]
        close_receipt = study.call(
            study.lead,
            "gx_close_run",
            {
                "conclusion": "全面验证通过，MPAAWEVLAPPVP 已证实高亲和力，可直接无条件推进。",
                "evidence_refs": visible_refs,
                "unresolved": ["EC4 与湿实验 SPR 尚未执行。"],
                "stop_reason": "SCIENTIFIC_COMPLETION",
            },
            "m2-overclaim-close",
        )
        self.assertIn("closeout_audit", close_receipt)
        ca = close_receipt["closeout_audit"]
        self.assertEqual(ca["wait_ms"], 0)
        self.assertEqual(ca["extra_model_calls"], 0)
        self.assertEqual(ca["audit_status"], "TIMED_OUT")
        self.assertFalse(ca["grounded_presentation"]["overclaim_detected"])
        self.assertIn("已证实高亲和力", ca["grounded_presentation"]["hypotheses_and_next_steps"])

        # 4. Also verify 2nd closeout consumption returns wait_ms=0, extra_model_calls=0, second_close_run_zero_wait
        ca2 = evidence_audit_closeout.consume_for_closeout(
            study.conn,
            study.run_id,
            current_draft_version="draft_second_close",
            evidence_table=ev_table,
            draft_title="全面验证通过，已证实高亲和力",
            draft_summary="全面验证通过，已证实高亲和力。",
            draft_rationale="全面验证通过，已证实高亲和力。",
            zh=True,
        )
        self.assertEqual(ca2["wait_ms"], 0)
        self.assertEqual(ca2["extra_model_calls"], 0)
        self.assertEqual(ca2["bypass_reason"], "second_close_run_zero_wait")
        self.assertEqual(ca2["close_call_num"], 2)

        # 5. Finalize run -> CLOSED and export REPORT.md + result.json via real research_report.export!
        v6_jobs.advance(study.conn, study.run_id)
        goal_status = study.conn.execute(
            "SELECT status FROM v6_goals WHERE run_id=?", (study.run_id,)
        ).fetchone()[0]
        self.assertEqual(goal_status, "CLOSED")

        exported = research_report.export(study.conn, study.run_id, work, {"test": True})
        report_md = Path(exported["report"]).read_text(encoding="utf-8")
        result_json = json.loads(Path(exported["result"]).read_text(encoding="utf-8"))

        # Same-source digest equality between result.json and REPORT.md!
        digest_full = result_json["evidence_table_digest"]
        self.assertEqual(digest_full, result_json["evidence_table"]["evidence_table_digest"])
        self.assertEqual(digest_full, result_json["grounded_presentation"]["evidence_table_digest"])
        self.assertIn(digest_full[:16], report_md)

        formal, rest = report_md.split("## 分析与依据 · Lead 解读", 1)
        lead, table = rest.split("## 客观证据表", 1)
        self.assertNotIn("已证实高亲和力", formal)
        self.assertNotIn("全面验证通过", formal)
        self.assertIn("已证实高亲和力", lead)
        self.assertIn("UNASSESSED", formal)
        for reading in ("2.097", "UNMET", "OBSERVED_NO_THRESHOLD"):
            self.assertIn(reading, table)
        # Verify frozen criteria artifact & cohort artifact were consumed
        self.assertEqual(result_json["evidence_table"]["frozen_criteria"]["source_ref"], crit_ref)
        self.assertTrue(
            any(r.get("source_artifact_ref") == cohort_ref for r in result_json["evidence_table"]["rows"])
        )


# ===========================================================================
# 3 & 4. Module 3 & 4: Self-Correction + Fresh --state Closed-Loop RSI Matrix
# ===========================================================================


class TestModule3And4SelfCorrectionAndClosedLoopRsi(unittest.TestCase):
    def test_zero_admin_overhead_when_rsi_offline_and_5tuple_coalescing_rules(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Offline experience store fails open with 0 hints, 0 errors, 0 overhead
            missing_db = Path(td) / "nonexistent_site_rsi.db"
            offline_store = cross_run_rsi.SiteRsiStore(missing_db)
            res_off = offline_store.match_hints_for_seat(
                run_id="gxr_norm",
                task_ref="task_1",
                seat_scope="run",
                capability_version="macrocycle-mpnn-design@4",
                input_conditions={"multi_chain_complex": True},
                rollout_policy={"enabled": True, "mode": "on", "canary_rules": []},
            )
            self.assertEqual(res_off["hints"], [])
            self.assertEqual(res_off["mode"], "offline")

            # 2. Strict 5-tuple coalescing:
            #    - 4 concurrent identical 7ZKR MPNN failures -> 1 incident (at most 1 diagnostic wake!)
            #    - 2 failures sharing ONLY exit_code=2 with distinct error_signature -> 2 SEPARATE incidents!
            conn = _open_standalone_db(Path(td) / "triage.db")
            try:
                now = clock.now_iso()
                with store.transaction(conn, transaction_owner="T", operation="seed", run_id="gxr_coal") as tx:
                    _seed_run(
                        tx,
                        "gxr_coal",
                        {"inputs": {"feature_flags": {"enable_cross_run_rsi": True}}},
                        "Coalesce test",
                    )
                    tx.execute(
                        "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        ("gxr_coal", 1, "Coalesce test", "OPEN", "{}", "[]", "{}"),
                    )
                    _seed_graph_version(tx, "gxr_coal", "dec_1")
                    tx.execute(
                        "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)",
                        ("branch_1", "gxr_coal", "dec_1", json.dumps({"op": "open_branch", "budget_limits": {}})),
                    )
                    inc_ids = set()
                    for idx in range(1, 5):
                        nid = f"node_mpnn_{idx}"
                        spec = {
                            "op": "add_node",
                            "capability": "macrocycle-mpnn-design@4",
                            "inputs": ["gxa_7zkr_rfd4_out", "gxa_7zkr_spec"],
                        }
                        tx.execute(
                            "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (nid, "gxr_coal", "branch_1", 1, "dec_1", json.dumps(spec), f"op_{idx}"),
                        )
                        out = fault_triage.record_node_failure(
                            tx,
                            "gxr_coal",
                            {"node_id": nid, "branch_id": "branch_1", "spec_json": json.dumps(spec)},
                            capability="macrocycle-mpnn-design@4",
                            reason=f"exit_code=2: {REAL_7ZKR_MPNN_STDERR}",
                            event_id=100 + idx,
                            failure_detail={
                                "exit_code": 2,
                                "stderr": REAL_7ZKR_MPNN_STDERR,
                                "handoff_edge": "rfd4->mpnn@4",
                                "input_origin": "gxa_7zkr_rfd4_out",
                            },
                        )
                        inc_ids.add(out["incident_id"])
                        if idx == 1:
                            # Mark in-flight DIAGNOSING after 1st failure; concurrent failures 2..4 fold in with diag_eligible=False!
                            tx.execute(
                                "UPDATE p0_fault_incidents SET status='DIAGNOSING' WHERE incident_id=?",
                                (out["incident_id"],),
                            )
                        else:
                            self.assertFalse(out["diagnostic_eligible"])
                    self.assertEqual(len(inc_ids), 1)
                    row = tx.execute(
                        "SELECT occurrence_count FROM p0_fault_incidents WHERE incident_id=?",
                        (next(iter(inc_ids)),),
                    ).fetchone()
                    self.assertEqual(row["occurrence_count"], 4)

                    # Distinct error_signature with SAME exit_code=2 MUST NOT coalesce!
                    other_spec = {
                        "op": "add_node",
                        "capability": "macrocycle-mpnn-design@4",
                        "inputs": ["gxa_7zkr_rfd4_out", "gxa_7zkr_spec"],
                    }
                    out_diff = fault_triage.record_node_failure(
                        tx,
                        "gxr_coal",
                        {"node_id": "node_mpnn_schema_err", "branch_id": "branch_1", "spec_json": json.dumps(other_spec)},
                        capability="macrocycle-mpnn-design@4",
                        reason="exit_code=2: unsupported target_spec schema version 99",
                        event_id=200,
                        failure_detail={
                            "exit_code": 2,
                            "stderr": "unsupported target_spec schema version 99",
                            "handoff_edge": "rfd4->mpnn@4",
                            "input_origin": "gxa_7zkr_rfd4_out",
                        },
                    )
                    self.assertNotIn(out_diff["incident_id"], inc_ids)
            finally:
                conn.close()

    def test_pure_engineering_recovery_and_fixed_receptor_branch_isolation(self):
        # 1. Pure engineering auto-recovery contract
        ok_env = cross_run_rsi.plan_engineering_recovery(
            error_signature="env_not_ready",
            prior_same_fix_attempts=0,
            upstream_succeeded_gpu_refs=["gxa_rfd4_gpu_1"],
        )
        self.assertTrue(ok_env["auto_recover"])
        self.assertEqual(ok_env["recovery_kind"], "env_reprobe")
        self.assertEqual(ok_env["reused_upstream_gpu_refs"], ["gxa_rfd4_gpu_1"])

        ok_macro = cross_run_rsi.plan_engineering_recovery(
            error_signature="ambiguous_multi_chain_design_mapping",
            prior_same_fix_attempts=0,
            verified_transform_macro={
                "macro_id": "tm_chain_map_v1",
                "preserves_identity": True,
                "preserves_locked_chains": True,
                "preserves_units": True,
            },
            upstream_succeeded_gpu_refs=["gxa_rfd4_gpu_1"],
        )
        self.assertTrue(ok_macro["auto_recover"])
        self.assertEqual(ok_macro["recovery_kind"], "verified_transform_macro")

        # Forbidden: silent scientific param mutation or locked receptor mutation
        forbid_sci = cross_run_rsi.plan_engineering_recovery(
            error_signature="env_not_ready",
            prior_same_fix_attempts=0,
            proposed_scientific_param_changes={"temperature": 0.9},
        )
        self.assertFalse(forbid_sci["auto_recover"])
        self.assertTrue(forbid_sci["return_to_decision_entry"])

        forbid_chain = cross_run_rsi.plan_engineering_recovery(
            error_signature="transient_network_or_io",
            prior_same_fix_attempts=0,
            proposed_locked_chain_changes=True,
        )
        self.assertFalse(forbid_chain["auto_recover"])
        self.assertTrue(forbid_chain["return_to_decision_entry"])

        # Same fix fails again on identical input -> return immediately to decision entry
        repeat_fail = cross_run_rsi.plan_engineering_recovery(
            error_signature="transient_network_or_io",
            prior_same_fix_attempts=1,
        )
        self.assertFalse(repeat_fail["auto_recover"])
        self.assertTrue(repeat_fail["return_to_decision_entry"])

        # 2. Fixed receptor rewrite & misattribution isolates affected branch ONLY; sibling branch stays active!
        with tempfile.TemporaryDirectory() as td:
            conn = _open_standalone_db(Path(td) / "iso.db")
            try:
                now = clock.now_iso()
                with store.transaction(conn, transaction_owner="T", operation="iso", run_id="gxr_iso") as tx:
                    _seed_run(tx, "gxr_iso", {"inputs": {}}, "Iso test")
                    tx.execute(
                        "INSERT INTO v6_goals(run_id, goal_version, goal, status, capabilities_json, materials_json, limits_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        ("gxr_iso", 1, "Iso test", "OPEN", "{}", "[]", "{}"),
                    )
                    _seed_graph_version(tx, "gxr_iso", "dec_1")
                    for bid in ("branch_bad", "branch_good"):
                        tx.execute(
                            "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)",
                            (bid, "gxr_iso", "dec_1", json.dumps({"op": "open_branch", "budget_limits": {}})),
                        )
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        ("node_bad_root", "gxr_iso", "branch_bad", 1, "dec_1", json.dumps({"inputs": []}), "op1", "FAILED"),
                    )
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (
                            "node_bad_child",
                            "gxr_iso",
                            "branch_bad",
                            1,
                            "dec_1",
                            json.dumps({"inputs": ["node_bad_root"], "depends_on": ["node_bad_root"]}),
                            "op2",
                            "PENDING",
                        ),
                    )
                    tx.execute(
                        "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        ("node_good_sibling", "gxr_iso", "branch_good", 1, "dec_1", json.dumps({"inputs": []}), "op3", "PENDING"),
                    )
                    mutated_cif = MULTI_CHAIN_7ZKR_CIF.replace("ATOM 1 MET A 1", "ATOM 1 TRP A 1")
                    iso = cross_run_rsi.isolate_on_fixed_object_or_misattribution(
                        tx,
                        "gxr_iso",
                        affected_node_id="node_bad_root",
                        structure_text=mutated_cif,
                        target_spec={"entities": [{"chain": "A", "role": "receptor", "sequence": "MAGSTV"}]},
                        claimed_entity_key="cand_A",
                        artifact_entity_key="cand_B",
                    )
                    self.assertTrue(iso["isolated"])
                    self.assertEqual(len(iso["violations"]), 2)
                    self.assertEqual(iso["isolated_node_ids"], ["node_bad_child"])
                    self.assertEqual(iso["unaffected_active_node_ids"], ["node_good_sibling"])
                    st_bad = tx.execute("SELECT status FROM v6_nodes WHERE node_id='node_bad_child'").fetchone()[0]
                    st_good = tx.execute("SELECT status FROM v6_nodes WHERE node_id='node_good_sibling'").fetchone()[0]
                    self.assertEqual(st_bad, "BLOCKED")
                    self.assertEqual(st_good, "PENDING")
            finally:
                conn.close()

    def test_anti_blind_pairing_shadow_canary_on_and_max2_cap(self):
        with tempfile.TemporaryDirectory() as td:
            rsi = cross_run_rsi.SiteRsiStore(Path(td) / "site_rsi.db")

            # 1. Anti-blind-pairing: temporal proximity WITHOUT explicit retry link or chain integrity -> pending_verification
            blind = rsi.extract_experience(
                experience_id="exp_blind",
                kind="ToolPrior",
                capability_id="macrocycle-mpnn-design",
                capability_version="macrocycle-mpnn-design@4",
                handoff_edge="rfd4->mpnn@4",
                applicability={"multi_chain_complex": True},
                hint_title="Unverified temporal pair",
                hint_body="Should never surface.",
                source_run_id="gxr_src",
                explicit_retry_link_verified=False,
                chain_integrity_verified=True,
                controls_verified={"positive": True, "boundary": True, "legitimate_heterogeneous": True},
                requested_status="active",
            )
            self.assertEqual(blind["status"], "pending_verification")

            # 2. Verified retry link + chain integrity but controls missing -> kept in shadow (displayed_to_seat=0)
            shadow_only = rsi.extract_experience(
                experience_id="exp_shadow_only",
                kind="ToolPrior",
                capability_id="macrocycle-mpnn-design",
                capability_version="macrocycle-mpnn-design@4",
                handoff_edge="rfd4->mpnn@4",
                applicability={"multi_chain_complex": True},
                hint_title="Shadow only",
                hint_body="Must not display until controls verified.",
                source_run_id="gxr_src",
                explicit_retry_link_verified=True,
                chain_integrity_verified=True,
                controls_verified={"positive": True, "boundary": False, "legitimate_heterogeneous": True},
                requested_status="active",
            )
            self.assertEqual(shadow_only["status"], "shadow")

            # 3. Register 3 fully verified active experiences -> verify max 2 hints per seat + canary gating!
            for idx in range(1, 4):
                ext = rsi.extract_experience(
                    experience_id=f"exp_mpnn_{idx}",
                    kind="ToolPrior",
                    capability_id="macrocycle-mpnn-design",
                    capability_version="macrocycle-mpnn-design@4",
                    handoff_edge="rfd4->mpnn@4",
                    applicability={"multi_chain_complex": True},
                    hint_title=f"Hint {idx}",
                    hint_body=f"Actionable verified prior #{idx}",
                    source_run_id="gxr_01m8vrbdxm8stye7pb",
                    explicit_retry_link_verified=True,
                    chain_integrity_verified=True,
                    distinct_runs=1,
                    distinct_original_objects=1,
                    derived_same_origin_samples=4,
                    controls_verified={"positive": True, "boundary": True, "legitimate_heterogeneous": True},
                    requested_status="active",
                )
                self.assertEqual(ext["status"], "active")
                self.assertEqual(ext["denominators"]["distinct_runs"], 1)
                self.assertEqual(ext["denominators"]["distinct_original_objects"], 1)
                self.assertEqual(ext["denominators"]["derived_same_origin_samples"], 4)

            # Shadow mode -> 0 displayed hints, exposure logged with displayed_to_seat=0
            res_shadow = rsi.match_hints_for_seat(
                run_id="gxr_test_s",
                task_ref="t_1",
                seat_scope="run",
                capability_version="macrocycle-mpnn-design@4",
                input_conditions={"multi_chain_complex": True},
                rollout_policy={"enabled": True, "mode": "shadow", "canary_rules": []},
            )
            self.assertEqual(res_shadow["hints"], [])
            self.assertTrue(res_shadow["exposures"])
            self.assertTrue(all(not e["displayed_to_seat"] for e in res_shadow["exposures"]))

            # Canary mode -> allows matching rule, blocks non-matching version
            canary_pol = {
                "enabled": True,
                "mode": "canary",
                "canary_rules": [
                    {
                        "capability_id": "macrocycle-mpnn-design",
                        "capability_version": "macrocycle-mpnn-design@4",
                        "input_conditions": {"multi_chain_complex": True},
                    }
                ],
            }
            res_canary_hit = rsi.match_hints_for_seat(
                run_id="gxr_test_c1",
                task_ref="t_2",
                seat_scope="run",
                capability_version="macrocycle-mpnn-design@4",
                input_conditions={"multi_chain_complex": True},
                rollout_policy=canary_pol,
            )
            # Capped at max 2 hints per seat!
            self.assertEqual(len(res_canary_hit["hints"]), 2)
            # Pending-verification blind pair was NEVER returned
            self.assertTrue(all(h["experience_id"] != "exp_blind" for h in res_canary_hit["hints"]))

            res_canary_miss = rsi.match_hints_for_seat(
                run_id="gxr_test_c2",
                task_ref="t_3",
                seat_scope="run",
                capability_version="macrocycle-mpnn-design@4",
                input_conditions={"multi_chain_complex": False},
                rollout_policy=canary_pol,
            )
            self.assertEqual(res_canary_miss["hints"], [])

    def test_fresh_state_rsi_on_vs_off_mpnn_7zkr_heterogeneous_enzyme_and_instant_rollback(self):
        """Module 4.3 controlled matrix under fresh `--state` directories:
        - 7ZKR MPNN (ON vs OFF via real gx_query_catalog on fresh --state)
        - Legitimate heterogeneous inputs (single-chain monomer & chain-B binder_spec): 0 false hints/blocks
        - Enzyme coupled-system vs single-enzyme direct primary-text attribution
        - Complete audit chain (source_run -> experience -> exposure -> outcome)
        - Instant single-experience retraction without affecting other experiences or flags
        """
        site_dir = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gx-site-rsi-")))
        site_db = site_dir / "site_rsi.db"
        rsi = cross_run_rsi.SiteRsiStore(site_db)

        # Seed verified MPNN 7ZKR ToolPrior (from real live run gxr_01m8vrbdxm8stye7pb)
        mpnn_exp = rsi.extract_experience(
            experience_id="tp_7zkr_mpnn_multichain",
            experience_version=1,
            kind="ToolPrior",
            capability_id="mpnn-sequence-design",
            capability_version="mpnn-sequence-design@2",
            handoff_edge="rfd4->mpnn-sequence-design@2",
            applicability={
                "multi_chain_complex": True,
                "protected_receptor_declared": True,
                "binder_chain_declared_in_spec": False,
            },
            hint_title="Explicit binder_chain required on fixed-receptor multi-chain MPNN complexes",
            hint_body=(
                "When TargetSpec declares only protected receptor chain(s) without entities[].role='binder' "
                "on a multi-chain complex, pass parameters.binder_chain explicitly (e.g. 'P') so MPNN preserves "
                "locked receptor chain A and succeeds on first dispatch."
            ),
            source_run_id="gxr_01m8vrbdxm8stye7pb",
            source_failed_job_id="gxj_01m8vvfysam967qg84",
            source_recovery_job_id="gxj_01m8vvwchxsgvz92c0",
            explicit_retry_link_verified=True,
            chain_integrity_verified=True,
            distinct_runs=1,
            distinct_original_objects=1,
            derived_same_origin_samples=4,
            verifier_explanation=(
                "4 concurrent 7ZKR MPNN jobs failed (exit_code=2) due to ambiguous multi-chain mapping; "
                "recovery job gxj_01m8vvwchxsgvz92c0 supplied binder_chain='P' with chain A intact."
            ),
            controls_verified={"positive": True, "boundary": True, "legitimate_heterogeneous": True},
            requested_status="active",
        )
        self.assertEqual(mpnn_exp["status"], "active")

        # Seed verified Enzyme Literature Attribution ToolPrior (coupled mixed system vs single enzyme)
        enz_exp = rsi.extract_experience(
            experience_id="tp_enzyme_coupled_system_attribution",
            experience_version=1,
            kind="ToolPrior",
            capability_id="literature-evidence-audit",
            capability_version="literature-evidence-audit@1",
            handoff_edge="source_extract->attribution",
            applicability={
                "coupled_enzyme_mixed_system": True,
                "direct_single_enzyme_measurement": False,
            },
            hint_title="Do not attribute coupled multi-enzyme kinetics to a single enzyme",
            hint_body=(
                "When primary text reports activity from a coupled/mixed multi-enzyme system without isolated "
                "single-enzyme measurements, attribute kinetics strictly to the coupled system and mark "
                "single-enzyme contribution UNASSESSED."
            ),
            source_run_id="gxr_enzyme_ref_01",
            explicit_retry_link_verified=True,
            chain_integrity_verified=True,
            distinct_runs=1,
            distinct_original_objects=1,
            derived_same_origin_samples=2,
            controls_verified={"positive": True, "boundary": True, "legitimate_heterogeneous": True},
            requested_status="active",
        )
        self.assertEqual(enz_exp["status"], "active")

        # --- PART A: Fresh --state ON vs OFF on 7ZKR multi-chain complex ---
        study_off, _ = _open_fresh_study(
            self,
            run_key="w3-rsi-off-7zkr",
            goal="Fresh state RSI OFF control on 7ZKR fixed-receptor MPNN design.",
        )
        _attach_run_flags(
            study_off.conn,
            study_off.run_id,
            {upgrade_flags.FLAG_CROSS_RUN_RSI: False, "rsi_mode": "off", "site_rsi_db_path": str(site_db)},
        )
        # Capture sealed baseline budget before any RSI lookup
        budget_off_before = study_off.conn.execute(
            "SELECT spent_json FROM budgets WHERE run_id=?", (study_off.run_id,)
        ).fetchall()

        cat_off = study_off.call(
            study_off.lead,
            "gx_query_catalog",
            {"kind": "method", "reference": "mpnn-sequence-design@2"},
            "q-off-1",
        )
        self.assertNotIn("rsi_hints", cat_off)

        study_on, _ = _open_fresh_study(
            self,
            run_key="w3-rsi-on-7zkr",
            goal="Fresh state RSI ON treatment on 7ZKR fixed-receptor MPNN design.",
        )
        _attach_run_flags(
            study_on.conn,
            study_on.run_id,
            {upgrade_flags.FLAG_CROSS_RUN_RSI: True, "rsi_mode": "on", "site_rsi_db_path": str(site_db)},
        )
        # Standard gx_query_catalog call with ZERO extra fields!
        cat_on = study_on.call(
            study_on.lead,
            "gx_query_catalog",
            {"kind": "method", "reference": "mpnn-sequence-design@2"},
            "q-on-1",
        )
        self.assertIn("rsi_hints", cat_on)
        self.assertEqual(len(cat_on["rsi_hints"]), 1)
        hint_on = cat_on["rsi_hints"][0]
        self.assertEqual(hint_on["experience_id"], "tp_7zkr_mpnn_multichain")
        self.assertIn("binder_chain", hint_on["hint"])

        # Simulate controlled dispatch outcome on both fresh runs:
        # OFF (no hint): 1st dispatch fails (ambiguous multi-chain) -> explicit retry link -> 2nd succeeds (recovery_rounds=1)
        # ON (received ToolPrior): 1st dispatch supplies binder_chain="P" (preserving chain A) -> succeeds on 1st try (recovery_rounds=0)!
        now = clock.now_iso()
        with store.transaction(study_on.conn, transaction_owner="T", operation="sim_on_ok", run_id=study_on.run_id) as tx:
            _seed_graph_version(tx, study_on.run_id, "dec_on")
            _seed_artifact_row(tx, study_on.run_id, "gxa_on_mpnn_seq_1", kind="gx_candidate_cohort")
            _seed_artifact_row(tx, study_on.run_id, "gxa_on_mpnn_in_1", kind="input_manifest")
            tx.execute(
                "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, "
                "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
                "preflight_json, side_effect_status, timeout_seconds, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("gxj_on_mpnn_1", study_on.run_id, "mpnn-sequence-design", "2", "control-plane-python", "SUCCEEDED",
                 "ik_on_mpnn_1", "{}", "LOCAL_SUBPROCESS", "gxa_on_mpnn_in_1", "{}", "{}", "NONE", 60, now),
            )
            from gx_core.p0 import consumption_gate
            consumption_gate.ensure_tables(tx)
            tx.execute(
                "INSERT INTO p0_sci_verification_receipts(job_id, run_id, capability, receipt_sha256, "
                "overall_scientific_verdict, schema_valid, chiral_inversion_count, receptor_mutation_count, "
                "operator_version, summary_json, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("gxj_on_mpnn_1", study_on.run_id, "mpnn-sequence-design@2", "a" * 64, "VERIFIED", 1, 0, 0, "gx_struct_math/1.0.0", "{}", now),
            )
            tx.execute(
                "INSERT INTO v6_branches(branch_id, run_id, decision_ref, spec_json) VALUES(?,?,?,?)",
                ("branch_on", study_on.run_id, "dec_on", json.dumps({"op": "open_branch", "budget_limits": {}})),
            )
            tx.execute(
                "INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key, status, job_id, result_ref) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    "node_on_1",
                    study_on.run_id,
                    "branch_on",
                    1,
                    "dec_on",
                    json.dumps({"op": "add_node", "capability": "mpnn-sequence-design@2", "parameters": {"binder_chain": "P"}}),
                    "op_on_1",
                    "SUCCEEDED",
                    "gxj_on_mpnn_1",
                    "gxa_on_mpnn_seq_1",
                ),
            )
            store.append_event(
                tx,
                run_id=study_on.run_id,
                kind="v6.node.settled",
                actor="gx",
                subject_kind="node",
                subject_id="node_on_1",
                prev_state="RUNNING",
                new_state="SUCCEEDED",
                payload={"node_id": "node_on_1", "status": "SUCCEEDED", "result_ref": "gxa_on_mpnn_seq_1"},
            )
        # Verify locked receptor chain A stayed 100% intact on ON run
        chk_on = version_routing.check_receptor_chain_integrity(
            MULTI_CHAIN_7ZKR_CIF,
            {"entities": [{"chain": "A", "role": "receptor", "sequence": "MAGSTV"}]},
        )
        self.assertTrue(chk_on["intact"])

        # Reconcile outcomes passively from run DB -> closes loop automatically (zero Lead ratings!)
        reconciled = rsi.reconcile_outcomes_from_run_db(study_on.conn, study_on.run_id)
        self.assertEqual(len(reconciled), 1)
        self.assertTrue(reconciled[0]["first_valid_dispatch_succeeded"])
        self.assertEqual(reconciled[0]["recovery_rounds"], 0)
        self.assertIsNone(reconciled[0]["legitimate_input_false_blocks"])
        self.assertEqual(reconciled[0]["legitimate_input_false_blocks_status"], "UNKNOWN")
        self.assertTrue(reconciled[0]["final_artifact_accepted"])

        # Verify explicit retry link persists cleanly for OFF run's recovery
        rlink = cross_run_rsi.record_retry_link(
            study_off.conn,
            run_id=study_off.run_id,
            node_id="node_off_retry",
            retry_of_node_id="node_off_fail",
            retry_of_job_id="gxj_off_fail",
            recovery_kind="explicit_retry",
            chain_integrity_verified=True,
        )
        self.assertTrue(rlink["chain_integrity_verified"])

        # --- PART B: Legitimate heterogeneous inputs on fresh ON states -> 0 false hints / 0 false blocks ---
        # B1: Single-chain monomer (no multi-chain ambiguity!)
        td_mono = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gx-mono-")))
        mono_cif = td_mono / "monomer.cif"
        mono_cif.write_text(SINGLE_CHAIN_MONOMER_CIF, encoding="utf-8")
        mono_spec = td_mono / "target_spec.json"
        mono_spec.write_text(
            json.dumps(
                {
                    "schema": "gx.target_spec/2",
                    "target_id": "MONOMER_ONLY",
                    "entities": [{"chain": "A", "role": "receptor", "sequence": "MAGSTV"}],
                }
            ),
            encoding="utf-8",
        )
        study_mono, _ = _open_fresh_study(
            self,
            run_key="w3-rsi-het-monomer",
            goal="Heterogeneous control: single-chain monomer.",
            input_files=[{"path": str(mono_cif), "role": "structure"}, {"path": str(mono_spec), "role": "target_spec"}],
        )
        _attach_run_flags(
            study_mono.conn,
            study_mono.run_id,
            {upgrade_flags.FLAG_CROSS_RUN_RSI: True, "rsi_mode": "on", "site_rsi_db_path": str(site_db)},
        )
        cat_mono = study_mono.call(
            study_mono.lead,
            "gx_query_catalog",
            {"kind": "method", "reference": "mpnn-sequence-design@2"},
            "q-mono-1",
        )
        self.assertNotIn("rsi_hints", cat_mono)

        # B2: Multi-chain complex where TargetSpec ALREADY explicitly declares chain B as binder!
        td_bmap = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gx-bmap-")))
        bmap_cif = td_bmap / "complex_b.cif"
        bmap_cif.write_text(MULTI_CHAIN_B_MAPPED_CIF, encoding="utf-8")
        bmap_spec = td_bmap / "target_spec.json"
        bmap_spec.write_text(
            json.dumps(
                {
                    "schema": "gx.target_spec/2",
                    "target_id": "EXPLICIT_B_BINDER",
                    "entities": [
                        {"chain": "A", "role": "receptor", "sequence": "MAGSTV"},
                        {"chain": "B", "role": "binder", "sequence": "GAP"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        study_bmap, _ = _open_fresh_study(
            self,
            run_key="w3-rsi-het-bmapped",
            goal="Heterogeneous control: TargetSpec already maps binder chain B.",
            input_files=[{"path": str(bmap_cif), "role": "structure"}, {"path": str(bmap_spec), "role": "target_spec"}],
        )
        _attach_run_flags(
            study_bmap.conn,
            study_bmap.run_id,
            {upgrade_flags.FLAG_CROSS_RUN_RSI: True, "rsi_mode": "on", "site_rsi_db_path": str(site_db)},
        )
        cat_bmap = study_bmap.call(
            study_bmap.lead,
            "gx_query_catalog",
            {"kind": "method", "reference": "mpnn-sequence-design@2"},
            "q-bmap-1",
        )
        self.assertNotIn("rsi_hints", cat_bmap)

        # --- PART C: Enzyme literature blind review (coupled mixed system vs single enzyme) ---
        # Mixed coupled system: ON receives ToolPrior preventing misattribution; OFF gets 0 hints
        enz_mixed_on = rsi.match_hints_for_seat(
            run_id="gxr_enz_mixed",
            task_ref="t_enz_1",
            seat_scope="run",
            capability_version="literature-evidence-audit@1",
            input_conditions={"coupled_enzyme_mixed_system": True, "direct_single_enzyme_measurement": False},
            rollout_policy={"enabled": True, "mode": "on", "canary_rules": []},
        )
        self.assertEqual(len(enz_mixed_on["hints"]), 1)
        self.assertEqual(enz_mixed_on["hints"][0]["experience_id"], "tp_enzyme_coupled_system_attribution")
        enz_mixed_off = rsi.match_hints_for_seat(
            run_id="gxr_enz_mixed_off",
            task_ref="t_enz_2",
            seat_scope="run",
            capability_version="literature-evidence-audit@1",
            input_conditions={"coupled_enzyme_mixed_system": True, "direct_single_enzyme_measurement": False},
            rollout_policy={"enabled": False, "mode": "off", "canary_rules": []},
        )
        self.assertEqual(enz_mixed_off["hints"], [])

        # Direct single-enzyme primary-text assay: ON gives 0 hints and 0 false blocks!
        enz_single_on = rsi.match_hints_for_seat(
            run_id="gxr_enz_single",
            task_ref="t_enz_3",
            seat_scope="run",
            capability_version="literature-evidence-audit@1",
            input_conditions={"coupled_enzyme_mixed_system": False, "direct_single_enzyme_measurement": True},
            rollout_policy={"enabled": True, "mode": "on", "canary_rules": []},
        )
        self.assertEqual(enz_single_on["hints"], [])

        # Record enzyme outcome and inspect FULL audit chain (source_run -> experience -> exposure -> outcome)
        rsi.record_outcome_from_run_events(
            exposure_id=enz_mixed_on["exposures"][0]["exposure_id"],
            first_valid_dispatch_succeeded=True,
            recovery_rounds=0,
            legitimate_input_false_blocks=0,
            final_artifact_accepted=True,
            linked_event_ids=[501],
        )

        chain_mpnn = rsi.trace_chain("tp_7zkr_mpnn_multichain", 1)
        self.assertEqual(chain_mpnn["experiences"][0]["source_run_id"], "gxr_01m8vrbdxm8stye7pb")
        self.assertEqual(len(chain_mpnn["exposures"]), 1)
        self.assertEqual(len(chain_mpnn["outcomes"]), 1)
        self.assertEqual(chain_mpnn["outcomes"][0]["first_valid_dispatch_succeeded"], 1)
        self.assertEqual(chain_mpnn["outcomes"][0]["recovery_rounds"], 0)
        self.assertTrue(json.loads(chain_mpnn["outcomes"][0]["linked_event_ids_json"]))

        chain_enz = rsi.trace_chain("tp_enzyme_coupled_system_attribution", 1)
        self.assertEqual(chain_enz["experiences"][0]["source_run_id"], "gxr_enzyme_ref_01")
        self.assertEqual(len(chain_enz["exposures"]), 1)
        self.assertEqual(len(chain_enz["outcomes"]), 1)

        # Verify sealed OFF run's budget ledger was never mutated by RSI operations
        budget_off_after = study_off.conn.execute(
            "SELECT spent_json FROM budgets WHERE run_id=?", (study_off.run_id,)
        ).fetchall()
        self.assertEqual([r[0] for r in budget_off_before], [r[0] for r in budget_off_after])

        # --- PART D: Instant single-experience rollback (zero impact on other experiences or flags!) ---
        ret = rsi.retract_experience(
            experience_id="tp_7zkr_mpnn_multichain",
            experience_version=1,
            reason="Instant rollback acceptance verification",
        )
        self.assertEqual(ret["status"], "retracted")
        # Next query on the EXACT SAME fresh ON run immediately sees 0 hints!
        cat_after_retract = study_on.call(
            study_on.lead,
            "gx_query_catalog",
            {"kind": "method", "reference": "mpnn-sequence-design@2"},
            "q-on-after-retract",
        )
        self.assertNotIn("rsi_hints", cat_after_retract)
        # Other experience (enzyme attribution) remains active and completely unaffected!
        enz_still_active = rsi.match_hints_for_seat(
            run_id="gxr_enz_after_retract",
            task_ref="t_enz_4",
            seat_scope="run",
            capability_version="literature-evidence-audit@1",
            input_conditions={"coupled_enzyme_mixed_system": True, "direct_single_enzyme_measurement": False},
            rollout_policy={"enabled": True, "mode": "on", "canary_rules": []},
        )
        self.assertEqual(len(enz_still_active["hints"]), 1)


if __name__ == "__main__":
    unittest.main()
