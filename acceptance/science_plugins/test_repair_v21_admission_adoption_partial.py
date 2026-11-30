"""Comprehensive Repair 3 (v2.1) verification suite:
- Track 3.1: Per-role governed input verification & upstream candidate_cohort lineage in manifest.admit
- Track 3.2: Explicit governing version adoption (adopt_governing_versions) vs comparison citations + conflict rejection
- Track 3.3: PARTIAL rejection escalation sanitization + E2E Lead disposition + v621_metrics IC50/EC50/LD50/KD & bound structural context guards
- Ironclad CONTRACT_SHA pin invariant
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "gx-h") not in sys.path:
    sys.path.insert(0, str(ROOT / "gx-h"))

from acceptance.science_plugins.test_repair_v2_handoff_and_admission import (  # noqa: E402
    _insert_job_and_graph_node,
    _put_json_artifact,
    _seed_base_run,
)
from acceptance.v621.test_verified_metrics import METHOD as METRIC_METHOD, SOURCE_METADATA  # noqa: E402
from acceptance.v62a.interleavings_fixture import Scenario, draft  # noqa: E402
from gx_core import contracts  # noqa: E402
from gx_core.artifacts import ArtifactService  # noqa: E402
from gx_core.domain import ids  # noqa: E402
from gx_core.errors import SchemaInvalid, ScopeDenied  # noqa: E402
from gx_core.hostobs.app_server_client import NO_TOOL_RESPONSE, ReceivedMessage  # noqa: E402
from gx_core.p0 import (  # noqa: E402
    manifest as execution_manifest,
    seat_routing,
    v6_decisions,
    v6_goal,
    v6_graph,
    v6_native,
    v6_routes,
    v62_lead,
    v62_native,
    v62_reports,
    v621_metrics,
    v621_policy,
)
from gx_core.persistence import store  # noqa: E402


def send_report(s, actor, key, args):
    params = {"threadId": actor.thread, "turnId": actor.turn, "callId": key,
              "tool": v62_native.REPORT, "namespace": "gx", "arguments": args}
    response = s.roots._callback(ReceivedMessage(1, {"id": 1, "method": "item/tool/call", "params": params}))
    if response is NO_TOOL_RESPONSE:
        return None
    return json.loads(response["contentItems"][0]["text"])

EXPECTED_CONTRACT_SHA = "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450"
SANITIZED_REJECTION_KEYS = {
    "attempt_no",
    "rejection_category",
    "field_path",
    "rule_code",
    "raw_attempt_receipt_ref",
    "failure_count",
    "max_failures",
    "task_status",
    "recorded_at",
}


def _put_text_artifact(
    conn,
    assets: ArtifactService,
    run_id: str,
    artifact_ref: str,
    kind: str,
    rel_path: str,
    text: str,
    *,
    media_type: str = "text/plain",
    origin: str | None = None,
    job_id: str | None = None,
) -> tuple[str, int]:
    raw = text.encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    target = assets.resolve_path(run_id, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    conn.execute(
        "INSERT INTO artifacts("
        "artifact_ref,run_id,job_id,kind,media_type,namespace,rel_path,sha256,bytes,origin,created_at,provenance_json"
        ") VALUES(?,?,?,?,?,?,?,?,?,?,'2026-11-30T00:00:00Z','{}')",
        (artifact_ref, run_id, job_id, kind, media_type, run_id, rel_path, sha, len(raw), origin),
    )
    return sha, len(raw)


def _seed_completed_upstream_job(
    tx,
    assets: ArtifactService,
    run_id: str,
    *,
    branch_id: str,
    node_id: str,
    job_id: str,
    decision_ref: str,
    output_ref: str,
    output_doc: dict,
    capability_id: str = "macrocycle-boltzgen-generate",
    capability_version: str = "3",
    job_status: str = "SUCCEEDED",
    node_status: str = "SUCCEEDED",
    include_in_manifest_outputs: bool = True,
) -> tuple[str, int]:
    out_sha, out_bytes = _put_json_artifact(
        tx,
        assets,
        run_id,
        output_ref,
        "file:gx_candidate_cohort",
        f"upstream/{job_id}/candidate-cohort.json",
        output_doc,
        origin="JOB_OUTPUT",
        job_id=job_id,
    )
    manifest_ref = f"gxa_im_{job_id}"
    im_sha, _ = _put_json_artifact(
        tx,
        assets,
        run_id,
        manifest_ref,
        "input_manifest",
        f"manifests/{job_id}.json",
        {"inputs": []},
    )
    if not tx.execute("SELECT 1 FROM v6_branches WHERE branch_id=?", (branch_id,)).fetchone():
        tx.execute(
            "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) VALUES(?,?,?,?,'OPEN')",
            (branch_id, run_id, decision_ref, ids.canonical_json({"op": "open_branch", "branch": branch_id})),
        )
    if not tx.execute("SELECT 1 FROM v6_graph_versions WHERE run_id=? AND version=1", (run_id,)).fetchone():
        tx.execute(
            "INSERT INTO v6_graph_versions(run_id,version,sha256,parent_sha,graph_json,decision_ref) "
            "VALUES(?,1,?,NULL,'{}',?)",
            (run_id, ids.sha256_of_obj([run_id, 1]), decision_ref),
        )
    op_key = f"op_{job_id}"
    res_ref = f"res_{job_id}"
    tx.execute(
        "INSERT INTO budget_reservations(reservation_ref,budget_ref,subject_kind,subject_id,amounts_json,status,created_at) "
        "VALUES(?, 'gxb_r2_1', 'job', ?, '{}', 'SETTLED', '2026-11-30T00:00:00Z')",
        (res_ref, job_id),
    )
    tx.execute(
        "INSERT INTO jobs("
        "job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,submit_intent_json,"
        "scheduler_kind,input_manifest_ref,resources_json,preflight_json,side_effect_status,timeout_seconds,"
        "staging_ref,reservation_ref,created_at,finished_at,exit_code,job_attempt"
        ") VALUES(?,?,?,?,'env_test',?,?,'{}','detached_runner',?,'{}','{}','NONE',60,'staging',?,'2026-11-30T00:00:00Z','2026-11-30T00:01:00Z',?,1)",
        (
            job_id,
            run_id,
            capability_id,
            capability_version,
            job_status,
            op_key,
            manifest_ref,
            res_ref,
            0 if job_status == "SUCCEEDED" else 1,
        ),
    )
    tx.execute(
        "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref) "
        "VALUES(?,?,?,1,?,?,?,?,?,?)",
        (
            node_id,
            run_id,
            branch_id,
            decision_ref,
            ids.canonical_json({"op": "add_node", "branch": branch_id, "node": node_id, "capability": f"{capability_id}@{capability_version}"}),
            op_key,
            node_status,
            job_id,
            output_ref,
        ),
    )
    adm = {
        "schema": "gx.execution-manifest.admission/1",
        "job_id": job_id,
        "run_id": run_id,
        "inputs": [],
        "input_manifest": {"artifact_ref": manifest_ref, "sha256": im_sha},
        "capability": {"id": capability_id, "version": capability_version, "sha256": "a" * 64},
    }
    adm_sha = ids.sha256_of_obj(adm)
    comp_outputs = (
        [{"artifact_ref": output_ref, "sha256": out_sha, "kind": "file:gx_candidate_cohort", "output_name": "candidate-cohort.json"}]
        if include_in_manifest_outputs
        else []
    )
    comp = {
        "schema": "gx.execution-manifest.completion/1",
        "admission_sha256": adm_sha,
        "job_id": job_id,
        "status": job_status,
        "outputs": comp_outputs,
    }
    comp_sha = ids.sha256_of_obj(comp)
    tx.execute(
        "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256,completion_json,completion_sha256) "
        "VALUES(?,?,?,?,?)",
        (job_id, ids.canonical_json(adm), adm_sha, ids.canonical_json(comp), comp_sha),
    )
    return out_sha, out_bytes


class ContractPinInvariantTests(unittest.TestCase):
    def test_contract_sha_unchanged_and_dynamic_schema_extension_pure(self):
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_SHA)
        # Raw contract schema MUST NOT be mutated.
        raw_props = contracts.native_goal_tool_spec("gx_decide_revision")["inputSchema"]["properties"]["decision"]["properties"]
        self.assertNotIn("adopt_governing_versions", raw_props)
        self.assertNotIn("adopt_governing_versions", v6_graph.decision_schema()["properties"])

        # Dynamic current wire & routes schemas DO expose adopt_governing_versions.
        ev_tool = v62_native.evidence_tool("gx_decide_revision", v621_policy.VERSION)
        ev_props = ev_tool["inputSchema"]["properties"]["decision"]["properties"]
        self.assertIn("adopt_governing_versions", ev_props)
        self.assertIn("adopt_governing_versions", ev_tool["description"])
        self.assertIn("adopt_governing_versions", v62_native.LEAD_INSTRUCTIONS)

        routed = v6_routes.with_operations(v6_graph.decision_schema())
        self.assertIn("adopt_governing_versions", routed["properties"])


class Track31PerRoleAdmissionAndLineageTests(unittest.TestCase):
    def test_boltz2_cofold_eval_v2_and_v3_fail_closed_when_only_target_spec_adopted(self):
        """RL5 regression: adopting only target_spec on boltz2-cofold-eval@2/@3 MUST fail closed (never verified)."""
        for ver in ("2", "3"):
            with self.subTest(version=ver), tempfile.TemporaryDirectory() as tmp:
                conn = store.open_store(Path(tmp) / f"rl5_v{ver}.db")
                try:
                    assets = ArtifactService(conn)
                    rid = f"gxr_rl5_v{ver}"
                    cap_id = "macrocycle-boltz2-cofold-eval"
                    cap_full = f"{cap_id}@{ver}"
                    with store.transaction(conn) as tx:
                        _seed_base_run(tx, rid, capabilities_json=json.dumps({cap_full: "sha_cap"}))
                        s_sha, s_b = _put_text_artifact(tx, assets, rid, "gxa_struct", "mmcif_structure", "cand.cif", "data_c\n", origin="RUN_INPUT")
                        ts_sha, ts_b = _put_json_artifact(
                            tx, assets, rid, "gxa_ts_1", "gx_target_spec", "ts.json",
                            {"schema": "gx.target_spec/2", "target_id": "T1"},
                        )
                        ec_sha, ec_b = _put_json_artifact(
                            tx, assets, rid, "gxa_ec_1", "gx_evaluation_criteria", "ec.json",
                            {"schema": "gx.evaluation_criteria/1", "min_ipTM": 0.7},
                        )
                        ec_bad_sha, ec_bad_b = _put_json_artifact(
                            tx, assets, rid, "gxa_ec_bad", "gx_evaluation_criteria", "ec_bad.json",
                            {"schema": "gx.evaluation_criteria/1", "min_ipTM": 0.1},
                        )
                        _put_json_artifact(tx, assets, rid, "gxa_dec_1", "research_decision", "dec1.json", {})
                        # Adopt ONLY target_spec (omit evaluation_criteria!).
                        seat_routing.record_branch_adopted_versions(
                            tx, rid, branch_id="br_eval", decision_ref="gxa_dec_1", event_id=10, artifact_refs=["gxa_ts_1"]
                        )

                    inputs_both = [
                        {"role": "structure", "artifact_ref": "gxa_struct", "sha256": s_sha, "bytes": s_b},
                        {"role": "target_spec", "artifact_ref": "gxa_ts_1", "sha256": ts_sha, "bytes": ts_b},
                        {"role": "evaluation_criteria", "artifact_ref": "gxa_ec_1", "sha256": ec_sha, "bytes": ec_b},
                    ]
                    # 1) Missing evaluation_criteria adoption -> FAIL CLOSED!
                    with self.assertRaises(SchemaInvalid) as exc:
                        with store.transaction(conn) as tx:
                            l1, b1, r1, p1 = _insert_job_and_graph_node(
                                tx, assets, rid, branch_id="br_eval", node_id="n_miss_ec", job_id="gxj_miss_ec",
                                decision_ref="gxa_dec_1", graph_version=1, inputs=inputs_both,
                                capability_id=cap_id, capability_version=ver,
                            )
                            execution_manifest.admit(tx, "gxj_miss_ec", launch=l1, bundle=b1, inputs=inputs_both, resources=r1, prepared=p1)
                    self.assertEqual(exc.exception.details["reason"], "missing_required_governing_adoption")
                    self.assertEqual(exc.exception.details["role"], "evaluation_criteria")
                    self.assertIsNone(execution_manifest.read_manifest(conn, "gxj_miss_ec", missing_ok=True))

                    # 2) Adopt evaluation_criteria ONLY on a fresh branch br_ec_only -> missing target_spec -> FAIL CLOSED!
                    with store.transaction(conn) as tx:
                        seat_routing.record_branch_adopted_versions(
                            tx, rid, branch_id="br_ec_only", decision_ref="gxa_dec_1", event_id=11, artifact_refs=["gxa_ec_1"]
                        )
                    with self.assertRaises(SchemaInvalid) as exc_ts:
                        with store.transaction(conn) as tx:
                            l2, b2, r2, p2 = _insert_job_and_graph_node(
                                tx, assets, rid, branch_id="br_ec_only", node_id="n_miss_ts", job_id="gxj_miss_ts",
                                decision_ref="gxa_dec_1", graph_version=2, inputs=inputs_both,
                                capability_id=cap_id, capability_version=ver,
                            )
                            execution_manifest.admit(tx, "gxj_miss_ts", launch=l2, bundle=b2, inputs=inputs_both, resources=r2, prepared=p2)
                    self.assertEqual(exc_ts.exception.details["reason"], "missing_required_governing_adoption")
                    self.assertEqual(exc_ts.exception.details["role"], "target_spec")

                    # 3) Adopt BOTH target_spec AND evaluation_criteria on br_eval -> PASSES with per-role details!
                    with store.transaction(conn) as tx:
                        seat_routing.record_branch_adopted_versions(
                            tx, rid, branch_id="br_eval", decision_ref="gxa_dec_1", event_id=12, artifact_refs=["gxa_ec_1"]
                        )
                        l3, b3, r3, p3 = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_eval", node_id="n_ok", job_id="gxj_ok",
                            decision_ref="gxa_dec_1", graph_version=3, inputs=inputs_both,
                            capability_id=cap_id, capability_version=ver,
                        )
                        execution_manifest.admit(tx, "gxj_ok", launch=l3, bundle=b3, inputs=inputs_both, resources=r3, prepared=p3)

                    bvv = execution_manifest.read_manifest(conn, "gxj_ok")["admission"]["branch_version_verification"]
                    self.assertEqual(bvv["status"], "verified")
                    self.assertEqual(bvv["required_governed_roles"], ["target_spec", "evaluation_criteria"])
                    by_role = {c["role"]: c for c in bvv["checked_roles"]}
                    self.assertEqual(set(by_role.keys()), {"target_spec", "evaluation_criteria"})
                    self.assertEqual(by_role["target_spec"]["status"], "verified")
                    self.assertTrue(by_role["target_spec"]["required"])
                    self.assertEqual(by_role["target_spec"]["expected_sha256"], ts_sha)
                    self.assertEqual(by_role["evaluation_criteria"]["status"], "verified")
                    self.assertTrue(by_role["evaluation_criteria"]["required"])
                    self.assertEqual(by_role["evaluation_criteria"]["expected_sha256"], ec_sha)

                    # 4) Mismatched evaluation_criteria while target_spec matches -> FAIL CLOSED!
                    inputs_mismatch = [
                        {"role": "structure", "artifact_ref": "gxa_struct", "sha256": s_sha, "bytes": s_b},
                        {"role": "target_spec", "artifact_ref": "gxa_ts_1", "sha256": ts_sha, "bytes": ts_b},
                        {"role": "evaluation_criteria", "artifact_ref": "gxa_ec_bad", "sha256": ec_bad_sha, "bytes": ec_bad_b},
                    ]
                    with self.assertRaises(SchemaInvalid) as exc_mm:
                        with store.transaction(conn) as tx:
                            l4, b4, r4, p4 = _insert_job_and_graph_node(
                                tx, assets, rid, branch_id="br_eval", node_id="n_mm", job_id="gxj_mm",
                                decision_ref="gxa_dec_1", graph_version=4, inputs=inputs_mismatch,
                                capability_id=cap_id, capability_version=ver,
                            )
                            execution_manifest.admit(tx, "gxj_mm", launch=l4, bundle=b4, inputs=inputs_mismatch, resources=r4, prepared=p4)
                    self.assertEqual(exc_mm.exception.details["reason"], "branch_adopted_version_mismatch")
                    self.assertEqual(exc_mm.exception.details["role"], "evaluation_criteria")
                finally:
                    conn.close()

    def test_boltz2_two_input_embedded_criteria_fallback_and_standalone_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.open_store(Path(tmp) / "embedded.db")
            try:
                assets = ArtifactService(conn)
                rid = "gxr_embedded"
                with store.transaction(conn) as tx:
                    _seed_base_run(tx, rid, capabilities_json='{"macrocycle-boltz2-cofold-eval@3":"sha"}')
                    s_sha, s_b = _put_text_artifact(tx, assets, rid, "gxa_s", "mmcif_structure", "s.cif", "data_s\n", origin="RUN_INPUT")
                    ts_emb_sha, ts_emb_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_emb", "gx_target_spec", "ts_emb.json",
                        {"schema": "gx.target_spec/2", "evaluation_criteria": {"min_clearance_angstrom": 4.0}},
                    )
                    ts_no_emb_sha, ts_no_emb_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_plain", "gx_target_spec", "ts_plain.json",
                        {"schema": "gx.target_spec/2", "target_id": "plain"},
                    )
                    ec_stand_sha, _ = _put_json_artifact(
                        tx, assets, rid, "gxa_ec_stand", "gx_evaluation_criteria", "ec_stand.json",
                        {"schema": "gx.evaluation_criteria/1", "min_ipTM": 0.75},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_dec", "research_decision", "dec.json", {})
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="br_emb", decision_ref="gxa_dec", event_id=10, artifact_refs=["gxa_ts_emb"]
                    )
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="br_plain", decision_ref="gxa_dec", event_id=10, artifact_refs=["gxa_ts_plain"]
                    )

                # 1) 2-input call with embedded evaluation_criteria on adopted gx.target_spec/2 -> VERIFIED via embedded!
                inp_emb = [
                    {"role": "structure", "artifact_ref": "gxa_s", "sha256": s_sha, "bytes": s_b},
                    {"role": "target_spec", "artifact_ref": "gxa_ts_emb", "sha256": ts_emb_sha, "bytes": ts_emb_b},
                    {"role": "evaluation_criteria", "artifact_ref": "gxa_ts_emb", "sha256": ts_emb_sha, "bytes": ts_emb_b},
                ]
                with store.transaction(conn) as tx:
                    l1, b1, r1, p1 = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="br_emb", node_id="n_emb", job_id="gxj_emb",
                        decision_ref="gxa_dec", graph_version=1, inputs=inp_emb,
                        capability_id="macrocycle-boltz2-cofold-eval", capability_version="3",
                    )
                    execution_manifest.admit(tx, "gxj_emb", launch=l1, bundle=b1, inputs=inp_emb, resources=r1, prepared=p1)
                bvv = execution_manifest.read_manifest(conn, "gxj_emb")["admission"]["branch_version_verification"]
                self.assertEqual(bvv["status"], "verified")
                ec_row = next(c for c in bvv["checked_roles"] if c["role"] == "evaluation_criteria")
                self.assertEqual(ec_row["adopted_via"], "embedded_in_target_spec")

                # 2) 2-input call WITHOUT embedded evaluation_criteria in target_spec -> FAIL CLOSED!
                inp_plain = [
                    {"role": "structure", "artifact_ref": "gxa_s", "sha256": s_sha, "bytes": s_b},
                    {"role": "target_spec", "artifact_ref": "gxa_ts_plain", "sha256": ts_no_emb_sha, "bytes": ts_no_emb_b},
                    {"role": "evaluation_criteria", "artifact_ref": "gxa_ts_plain", "sha256": ts_no_emb_sha, "bytes": ts_no_emb_b},
                ]
                with self.assertRaises(SchemaInvalid) as exc_plain:
                    with store.transaction(conn) as tx:
                        l2, b2, r2, p2 = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_plain", node_id="n_plain", job_id="gxj_plain",
                            decision_ref="gxa_dec", graph_version=2, inputs=inp_plain,
                            capability_id="macrocycle-boltz2-cofold-eval", capability_version="3",
                        )
                        execution_manifest.admit(tx, "gxj_plain", launch=l2, bundle=b2, inputs=inp_plain, resources=r2, prepared=p2)
                self.assertEqual(exc_plain.exception.details["reason"], "missing_required_governing_adoption")

                # 3) Once a standalone evaluation_criteria IS adopted on br_emb, 2-input fallback MUST fail mismatch!
                with store.transaction(conn) as tx:
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="br_emb", decision_ref="gxa_dec", event_id=20, artifact_refs=["gxa_ec_stand"]
                    )
                with self.assertRaises(SchemaInvalid) as exc_override:
                    with store.transaction(conn) as tx:
                        l3, b3, r3, p3 = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_emb", node_id="n_ov", job_id="gxj_ov",
                            decision_ref="gxa_dec", graph_version=3, inputs=inp_emb,
                            capability_id="macrocycle-boltz2-cofold-eval", capability_version="3",
                        )
                        execution_manifest.admit(tx, "gxj_ov", launch=l3, bundle=b3, inputs=inp_emb, resources=r3, prepared=p3)
                self.assertEqual(exc_override.exception.details["reason"], "branch_adopted_version_mismatch")
                self.assertEqual(exc_override.exception.details["expected_artifact_ref"], "gxa_ec_stand")
            finally:
                conn.close()

    def test_target_prep_not_applicable_dynamic_descriptor_and_legacy_mixed_adoption_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.open_store(Path(tmp) / "dyn_roles.db")
            try:
                assets = ArtifactService(conn)
                rid = "gxr_dyn_roles"
                inputs_doc = {
                    "inputs": {
                        "capability_catalog": [
                            {
                                "capability_version": "custom-eval@1",
                                "required_governed_roles": ["target_spec", "evaluation_criteria"],
                            }
                        ]
                    },
                    "files": [],
                }
                with store.transaction(conn) as tx:
                    _seed_base_run(
                        tx,
                        rid,
                        inputs_doc=inputs_doc,
                        capabilities_json='{"macrocycle-target-prep@3":"sha","custom-eval@1":"sha","generic-cap@1":"sha"}',
                    )
                    pdb_sha, pdb_b = _put_text_artifact(tx, assets, rid, "gxa_pdb", "pdb", "6eqe.pdb", "ATOM\n", origin="RUN_INPUT")
                    ts_sha, ts_b = _put_json_artifact(tx, assets, rid, "gxa_ts", "gx_target_spec", "ts.json", {"schema": "gx.target_spec/2"})
                    ec_sha, ec_b = _put_json_artifact(tx, assets, rid, "gxa_ec", "gx_evaluation_criteria", "ec.json", {"schema": "gx.evaluation_criteria/1"})
                    _put_json_artifact(tx, assets, rid, "gxa_dec", "research_decision", "dec.json", {})

                    # 1) macrocycle-target-prep@3 (required_governed_roles == ()) -> status == 'not_applicable'
                    inp_prep = [{"role": "structure", "artifact_ref": "gxa_pdb", "sha256": pdb_sha, "bytes": pdb_b}]
                    l0, b0, r0, p0 = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="br_prep", node_id="n_prep", job_id="gxj_prep",
                        decision_ref="gxa_dec", graph_version=1, inputs=inp_prep,
                        capability_id="macrocycle-target-prep", capability_version="3",
                    )
                    execution_manifest.admit(tx, "gxj_prep", launch=l0, bundle=b0, inputs=inp_prep, resources=r0, prepared=p0)

                    # Adopt only target_spec on br_custom
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="br_custom", decision_ref="gxa_dec", event_id=10, artifact_refs=["gxa_ts"]
                    )

                bvv_prep = execution_manifest.read_manifest(conn, "gxj_prep")["admission"]["branch_version_verification"]
                self.assertEqual(bvv_prep["status"], "not_applicable")
                self.assertTrue(bvv_prep["ok"])
                self.assertEqual(bvv_prep["required_governed_roles"], [])

                # 2) Catalog-declared required_governed_roles enforced fail-closed
                inp_both = [
                    {"role": "target_spec", "artifact_ref": "gxa_ts", "sha256": ts_sha, "bytes": ts_b},
                    {"role": "evaluation_criteria", "artifact_ref": "gxa_ec", "sha256": ec_sha, "bytes": ec_b},
                ]
                with self.assertRaises(SchemaInvalid) as exc_cat:
                    with store.transaction(conn) as tx:
                        l1, b1, r1, p1 = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_custom", node_id="n_cat", job_id="gxj_cat",
                            decision_ref="gxa_dec", graph_version=2, inputs=inp_both,
                            capability_id="custom-eval", capability_version="1",
                        )
                        execution_manifest.admit(tx, "gxj_cat", launch=l1, bundle=b1, inputs=inp_both, resources=r1, prepared=p1)
                self.assertEqual(exc_cat.exception.details["reason"], "missing_required_governing_adoption")
                self.assertEqual(exc_cat.exception.details["role"], "evaluation_criteria")

                # 3) Bundle manifest labels.gx_required_governed_roles also resolves cleanly
                with self.assertRaises(SchemaInvalid) as exc_lbl:
                    with store.transaction(conn) as tx:
                        ll, bl, rl, pl = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_custom", node_id="n_lbl", job_id="gxj_lbl",
                            decision_ref="gxa_dec", graph_version=3, inputs=inp_both,
                            capability_id="generic-cap", capability_version="1",
                        )
                        bl["manifest"]["labels"] = {"gx_required_governed_roles": "target_spec,evaluation_criteria"}
                        execution_manifest.admit(tx, "gxj_lbl", launch=ll, bundle=bl, inputs=inp_both, resources=rl, prepared=pl)
                self.assertEqual(exc_lbl.exception.details["reason"], "missing_required_governing_adoption")
                self.assertEqual(exc_lbl.exception.details["role"], "evaluation_criteria")

                # 4) Legacy/generic capability without required_governed_roles ALSO refuses mixed partial adoption (RL5!)
                with self.assertRaises(SchemaInvalid) as exc_mix:
                    with store.transaction(conn) as tx:
                        l2, b2, r2, p2 = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_custom", node_id="n_mix", job_id="gxj_mix",
                            decision_ref="gxa_dec", graph_version=4, inputs=inp_both,
                            capability_id="generic-cap", capability_version="1",
                        )
                        execution_manifest.admit(tx, "gxj_mix", launch=l2, bundle=b2, inputs=inp_both, resources=r2, prepared=p2)
                self.assertEqual(exc_mix.exception.details["reason"], "incomplete_governing_adoption")
                self.assertEqual(exc_mix.exception.details["missing_roles"], ["evaluation_criteria"])
            finally:
                conn.close()

    def test_candidate_cohort_and_parent_cohort_upstream_lineage_without_re_adoption(self):
        """Inter-stage candidate_cohort/parent_cohort passes via upstream job lineage without Lead re-adoption; forged cohorts fail closed."""
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.open_store(Path(tmp) / "cohort_lineage.db")
            try:
                assets = ArtifactService(conn)
                rid = "gxr_cohort_lin"
                with store.transaction(conn) as tx:
                    _seed_base_run(
                        tx,
                        rid,
                        capabilities_json='{"macrocycle-boltzgen-generate@3":"s","macrocycle-stage1-filter@3":"s"}',
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_dec", "research_decision", "dec.json", {})
                    ts_sha, ts_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts", "gx_target_spec", "ts.json",
                        {"schema": "gx.target_spec/2", "target_id": "T_lin"},
                    )
                    # Adopt ONLY target_spec (deliberately do NOT adopt candidate_cohort!).
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="br_stage", decision_ref="gxa_dec", event_id=10, artifact_refs=["gxa_ts"]
                    )
                    # Valid SUCCEEDED upstream job cohort
                    coh_ok_sha, coh_ok_b = _seed_completed_upstream_job(
                        tx, assets, rid, branch_id="br_stage", node_id="n_gen_ok", job_id="gxj_gen_ok",
                        decision_ref="gxa_dec", output_ref="gxa_coh_ok",
                        output_doc={"schema": "gx.candidate_cohort/2", "candidates": [{"id": "c1"}]},
                    )
                    # Valid RUN_INPUT cohort
                    coh_run_sha, coh_run_b = _put_json_artifact(
                        tx, assets, rid, "gxa_coh_run", "gx_candidate_cohort", "coh_run.json",
                        {"schema": "gx.candidate_cohort/2", "candidates": [{"id": "c_run"}]},
                        origin="RUN_INPUT",
                    )
                    # Forged unadmitted cohort (origin=None, not adopted)
                    coh_forged_sha, coh_forged_b = _put_json_artifact(
                        tx, assets, rid, "gxa_coh_forged", "gx_candidate_cohort", "coh_forged.json",
                        {"schema": "gx.candidate_cohort/2", "candidates": [{"id": "forged"}]},
                        origin=None,
                    )
                    # Failed upstream job cohort
                    coh_fail_sha, coh_fail_b = _seed_completed_upstream_job(
                        tx, assets, rid, branch_id="br_stage", node_id="n_gen_fail", job_id="gxj_gen_fail",
                        decision_ref="gxa_dec", output_ref="gxa_coh_fail",
                        output_doc={"schema": "gx.candidate_cohort/2", "candidates": [{"id": "bad"}]},
                        job_status="FAILED", node_status="FAILED",
                    )
                    # Succeeded job whose sealed manifest omits the claimed output
                    coh_unsealed_sha, coh_unsealed_b = _seed_completed_upstream_job(
                        tx, assets, rid, branch_id="br_stage", node_id="n_gen_uns", job_id="gxj_gen_uns",
                        decision_ref="gxa_dec", output_ref="gxa_coh_uns",
                        output_doc={"schema": "gx.candidate_cohort/2", "candidates": [{"id": "uns"}]},
                        include_in_manifest_outputs=False,
                    )

                # 1) Valid upstream SUCCEEDED job output with both candidate_cohort & parent_cohort input roles -> PASSES!
                for idx, role_name in enumerate(("candidate_cohort", "parent_cohort"), start=1):
                    inp = [
                        {"role": role_name, "artifact_ref": "gxa_coh_ok", "sha256": coh_ok_sha, "bytes": coh_ok_b},
                        {"role": "target_spec", "artifact_ref": "gxa_ts", "sha256": ts_sha, "bytes": ts_b},
                    ]
                    jid = f"gxj_s1_ok_{idx}"
                    with store.transaction(conn) as tx:
                        l1, b1, r1, p1 = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_stage", node_id=f"n_s1_ok_{idx}", job_id=jid,
                            decision_ref="gxa_dec", graph_version=idx + 1, inputs=inp,
                            capability_id="macrocycle-stage1-filter", capability_version="3",
                        )
                        execution_manifest.admit(tx, jid, launch=l1, bundle=b1, inputs=inp, resources=r1, prepared=p1)
                    bvv = execution_manifest.read_manifest(conn, jid)["admission"]["branch_version_verification"]
                    self.assertEqual(bvv["status"], "verified")
                    self.assertEqual(bvv["checked_lineage_inputs"][0]["lineage_status"], "verified_upstream_job_output")
                    self.assertEqual(bvv["checked_lineage_inputs"][0]["producer_job_id"], "gxj_gen_ok")

                # 2) Valid RUN_INPUT cohort -> PASSES with verified_run_input!
                inp_run = [
                    {"role": "candidate_cohort", "artifact_ref": "gxa_coh_run", "sha256": coh_run_sha, "bytes": coh_run_b},
                    {"role": "target_spec", "artifact_ref": "gxa_ts", "sha256": ts_sha, "bytes": ts_b},
                ]
                with store.transaction(conn) as tx:
                    lr, br, rr, pr = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="br_stage", node_id="n_s1_run", job_id="gxj_s1_run",
                        decision_ref="gxa_dec", graph_version=4, inputs=inp_run,
                        capability_id="macrocycle-stage1-filter", capability_version="3",
                    )
                    execution_manifest.admit(tx, "gxj_s1_run", launch=lr, bundle=br, inputs=inp_run, resources=rr, prepared=pr)
                bvv_run = execution_manifest.read_manifest(conn, "gxj_s1_run")["admission"]["branch_version_verification"]
                self.assertEqual(bvv_run["status"], "verified")
                self.assertEqual(bvv_run["checked_lineage_inputs"][0]["lineage_status"], "verified_run_input")

                # 3) Forged, FAILED-job, and unsealed-output cohorts -> ALL FAIL CLOSED!
                for label, ref, sha, size in (
                    ("forged", "gxa_coh_forged", coh_forged_sha, coh_forged_b),
                    ("failed_job", "gxa_coh_fail", coh_fail_sha, coh_fail_b),
                    ("unsealed_manifest", "gxa_coh_uns", coh_unsealed_sha, coh_unsealed_b),
                ):
                    with self.subTest(bad_cohort=label):
                        bad_inp = [
                            {"role": "candidate_cohort", "artifact_ref": ref, "sha256": sha, "bytes": size},
                            {"role": "target_spec", "artifact_ref": "gxa_ts", "sha256": ts_sha, "bytes": ts_b},
                        ]
                        with self.assertRaises(SchemaInvalid) as exc:
                            with store.transaction(conn) as tx:
                                lx, bx, rx, px = _insert_job_and_graph_node(
                                    tx, assets, rid, branch_id="br_stage", node_id=f"n_bad_{label}", job_id=f"gxj_bad_{label}",
                                    decision_ref="gxa_dec", graph_version=5, inputs=bad_inp,
                                    capability_id="macrocycle-stage1-filter", capability_version="3",
                                )
                                execution_manifest.admit(tx, f"gxj_bad_{label}", launch=lx, bundle=bx, inputs=bad_inp, resources=rx, prepared=px)
                        self.assertEqual(exc.exception.details["reason"], "invalid_upstream_cohort_lineage")
            finally:
                conn.close()


class Track32ExplicitGoverningAdoptionTests(unittest.TestCase):
    def _setup_live_lead_study(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        s = self.enterContext(Scenario(tmp / "adopt_study"))
        assets = ArtifactService(s.conn)
        with store.transaction(s.conn) as tx:
            ts1_sha, _ = _put_json_artifact(
                tx, assets, s.run_id, "gxa_ts_v1", "gx_target_spec", "specs/ts_v1.json",
                {"schema": "gx.target_spec/2", "version": 1}, origin="RUN_INPUT",
            )
            ts2_sha, _ = _put_json_artifact(
                tx, assets, s.run_id, "gxa_ts_v2", "gx_target_spec", "specs/ts_v2.json",
                {"schema": "gx.target_spec/2", "version": 2, "evaluation_criteria": {"min_clearance_angstrom": 4.0}},
                origin="RUN_INPUT",
            )
            ec1_sha, _ = _put_json_artifact(
                tx, assets, s.run_id, "gxa_ec_v1", "gx_evaluation_criteria", "specs/ec_v1.json",
                {"schema": "gx.evaluation_criteria/1", "min_ipTM": 0.7}, origin="RUN_INPUT",
            )
            ec0_sha, _ = _put_json_artifact(
                tx, assets, s.run_id, "gxa_ec_v0", "gx_evaluation_criteria", "specs/ec_v0.json",
                {"schema": "gx.evaluation_criteria/1", "min_ipTM": 0.4}, origin="RUN_INPUT",
            )
            coh_sha, _ = _put_json_artifact(
                tx, assets, s.run_id, "gxa_coh_x", "gx_candidate_cohort", "specs/coh.json",
                {"schema": "gx.candidate_cohort/2", "candidates": []}, origin="RUN_INPUT",
            )
            _put_json_artifact(
                tx, assets, s.run_id, "gxa_ts_hidden", "gx_target_spec", "specs/ts_hidden.json",
                {"schema": "gx.target_spec/2", "version": 99}, origin="RUN_INPUT",
            )
            # Grant visibility of the 5 specs (NOT gxa_ts_hidden) to the current Lead task.
            row = tx.execute(
                "SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?", (s.lead.task_id,)
            ).fetchone()
            visible = sorted(set(json.loads(row[0])) | {"gxa_ts_v1", "gxa_ts_v2", "gxa_ec_v1", "gxa_ec_v0", "gxa_coh_x"})
            tx.execute(
                "UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id=?",
                (ids.canonical_json(visible), s.lead.task_id),
            )
        return s, {"ts1": ts1_sha, "ts2": ts2_sha, "ec1": ec1_sha, "ec0": ec0_sha, "coh": coh_sha}

    def test_explicit_adoption_comparison_isolation_and_conflict_refusal(self):
        s, shas = self._setup_live_lead_study()
        lead = s.lead

        # 1) Conflicting governing versions in the SAME decision MUST fail closed before commit!
        conflict_draft = {
            **draft(evidence=["gxa_ts_v2", "gxa_ts_v1"]),
            "adopt_governing_versions": [
                {"role": "target_spec", "artifact_ref": "gxa_ts_v1"},
                {"role": "target_spec", "artifact_ref": "gxa_ts_v2", "branch": "run"},
            ],
        }
        with self.assertRaises(SchemaInvalid) as exc_conf:
            s.call(lead, v6_native.DECIDE, {"decision": conflict_draft}, "call-conflict-run")
        self.assertEqual(exc_conf.exception.details["reason"], "conflicting_governing_version_adoption")
        self.assertEqual(exc_conf.exception.details["branch_id"], "run")
        self.assertEqual(exc_conf.exception.details["role"], "target_spec")
        self.assertEqual(seat_routing.adopted_branch_versions(s.conn, s.run_id, "run"), {})

        # 1b) Conflicting governing versions via 'branch:' prefix normalization AND local: alias also fail closed!
        conflict_norm_draft = {
            **draft(evidence=["gxa_ts_v1", "gxa_ts_v2"]),
            "adopt_governing_versions": [
                {"role": "target_spec", "artifact_ref": "gxa_ts_v1", "branch": "branch:br_same"},
                {"role": "target_spec", "artifact_ref": "gxa_ts_v2", "branch": "br_same"},
            ],
        }
        with self.assertRaises(SchemaInvalid) as exc_norm:
            s.call(lead, v6_native.DECIDE, {"decision": conflict_norm_draft}, "call-conflict-norm")
        self.assertEqual(exc_norm.exception.details["reason"], "conflicting_governing_version_adoption")
        self.assertEqual(exc_norm.exception.details["branch_id"], "br_same")

        # 2) Role mismatch (candidate_cohort declared as target_spec) -> REFUSED!
        mismatch_draft = {
            **draft(evidence=["gxa_coh_x"]),
            "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": "gxa_coh_x"}],
        }
        with self.assertRaises(SchemaInvalid) as exc_role:
            s.call(lead, v6_native.DECIDE, {"decision": mismatch_draft}, "call-role-mismatch")
        self.assertEqual(exc_role.exception.details["reason"], "governing_role_mismatch")

        # 3) Invisible artifact in adopt_governing_versions -> ScopeDenied!
        hidden_draft = {
            **draft(evidence=[]),
            "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": "gxa_ts_hidden"}],
        }
        with self.assertRaises(ScopeDenied):
            s.call(lead, v6_native.DECIDE, {"decision": hidden_draft}, "call-hidden-ref")

        # 4) Explicitly adopt TargetSpec_v2 + EvaluationCriteria_v1 at 'run' AND TargetSpec_v1 on a newly opened local: branch!
        branch_op = {
            "op": "open_branch",
            "branch": "local:alt",
            "hypothesis": "Test alternate TargetSpec_v1",
            "method_family": "coordinate_analysis",
            "alternative": "Default run TargetSpec_v2",
            "discriminating_observation": "Clearance delta",
            "stop_condition": "No improvement",
            "budget_limits": {"job_submissions": 1, "cpu_seconds": 30},
        }
        adopt_draft = {
            **draft(branch_op, evidence=["gxa_ts_v2", "gxa_ec_v1", "gxa_ts_v1"]),
            "adopt_governing_versions": [
                {"role": "target_spec", "artifact_ref": "gxa_ts_v2"},
                {"role": "evaluation_criteria", "artifact_ref": "gxa_ec_v1"},
                {"role": "target_spec", "artifact_ref": "gxa_ts_v1", "branch": "local:alt"},
            ],
        }
        res1 = s.call(lead, v6_native.DECIDE, {"decision": adopt_draft}, "call-adopt-explicit")
        alt_branch = res1["aliases"]["local:alt"]
        self.assertEqual(len(res1["adopted_governing_versions"]), 3)

        # Verify p0_branch_adopted_versions and v6.governing_version.adopted events.
        run_adopted = seat_routing.adopted_branch_versions(s.conn, s.run_id, "run")
        alt_adopted = seat_routing.adopted_branch_versions(s.conn, s.run_id, alt_branch)
        self.assertEqual(run_adopted["target_spec"]["artifact_ref"], "gxa_ts_v2")
        self.assertEqual(run_adopted["target_spec"]["artifact_sha256"], shas["ts2"])
        self.assertEqual(run_adopted["evaluation_criteria"]["artifact_ref"], "gxa_ec_v1")
        self.assertEqual(alt_adopted["target_spec"]["artifact_ref"], "gxa_ts_v1")
        # alt_branch inherits evaluation_criteria from run!
        self.assertEqual(alt_adopted["evaluation_criteria"]["artifact_ref"], "gxa_ec_v1")
        self.assertTrue(alt_adopted["evaluation_criteria"]["inherited_from_run"])

        adopt_events = s.rows("SELECT subject_id, payload_json FROM events WHERE run_id=? AND kind='v6.governing_version.adopted' ORDER BY event_id", s.run_id)
        self.assertEqual(len(adopt_events), 3)
        self.assertTrue(all(json.loads(ev["payload_json"])["adoption_mode"] == "explicit" for ev in adopt_events))

        # 5) Subsequent comparison/discussion decision citing [TargetSpec_v2, TargetSpec_v1, EvaluationCriteria_v0]
        #    in evidence_refs MUST NOT overwrite TargetSpec_v2 or EvaluationCriteria_v1!
        v6_goal.record_observation(s.conn, s.run_id, "gxa_ts_v1", source="comparison-note")
        lead2 = s.next_actor("run")
        with store.transaction(s.conn) as tx:
            row2 = tx.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?", (lead2.task_id,)).fetchone()
            vis2 = sorted(set(json.loads(row2[0])) | {"gxa_ts_v1", "gxa_ts_v2", "gxa_ec_v1", "gxa_ec_v0"})
            tx.execute("UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id=?", (ids.canonical_json(vis2), lead2.task_id))

        compare_draft = draft(evidence=["gxa_ts_v2", "gxa_ts_v1", "gxa_ec_v1", "gxa_ec_v0"])
        compare_draft["rationale"] = "Compared TargetSpec_v2 vs rejected TargetSpec_v1 and EvaluationCriteria_v0; keeping active v2/v1."
        res2 = s.call(lead2, v6_native.DECIDE, {"decision": compare_draft}, "call-compare-only")
        self.assertNotIn("adopted_governing_versions", res2)

        # Active versions untouched and zero new adoption events emitted!
        run_adopted_after = seat_routing.adopted_branch_versions(s.conn, s.run_id, "run")
        self.assertEqual(run_adopted_after["target_spec"]["artifact_ref"], "gxa_ts_v2")
        self.assertEqual(run_adopted_after["target_spec"]["decision_ref"], res1["decision_ref"])
        self.assertEqual(run_adopted_after["evaluation_criteria"]["artifact_ref"], "gxa_ec_v1")
        self.assertEqual(run_adopted_after["evaluation_criteria"]["decision_ref"], res1["decision_ref"])
        adopt_events_after = s.rows("SELECT event_id FROM events WHERE run_id=? AND kind='v6.governing_version.adopted'", s.run_id)
        self.assertEqual(len(adopt_events_after), 3)

    def test_module_scope_cannot_adopt_for_run_or_other_branch(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with Scenario(tmp / "mod_scope", spec_updates={"research_effort": "deep", "research_modules": ["data_inventory@2"],
                                                       "plugins": ["org.gx.protein@0.3.0"], "capabilities": [METRIC_METHOD]}) as s:
            assets = ArtifactService(s.conn)
            with store.transaction(s.conn) as tx:
                _put_json_artifact(tx, assets, s.run_id, "gxa_mod_ts", "gx_target_spec", "mod_ts.json", {"schema": "gx.target_spec/2"}, origin="RUN_INPUT")
                row = tx.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?", (s.lead.task_id,)).fetchone()
                tx.execute("UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id=?", (ids.canonical_json([*json.loads(row[0]), "gxa_mod_ts"]), s.lead.task_id))
            opened = s.call(s.lead, "gx_open_module", {**s.open_args("inv", inputs=[s.materials[0]], caps=[METRIC_METHOD]), "module_version": "2"}, "open-mod")
            worker = s.bind(opened["task_id"])
            with store.transaction(s.conn) as tx:
                wrow = tx.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?", (worker.task_id,)).fetchone()
                tx.execute("UPDATE v6_decision_tasks SET visible_refs_json=? WHERE task_id=?", (ids.canonical_json([*json.loads(wrow[0]), "gxa_mod_ts"]), worker.task_id))
            # Trying to adopt at 'run' scope from a module MUST raise ScopeDenied!
            bad_mod_draft = {
                **draft(evidence=["gxa_mod_ts"]),
                "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": "gxa_mod_ts", "branch": "run"}],
            }
            with self.assertRaises(ScopeDenied):
                s.call(worker, v6_native.DECIDE, {"decision": bad_mod_draft}, "mod-adopt-run-denied")

            # Adopting on its own branch (omitting branch) SUCCEEDS!
            ok_mod_draft = {
                **draft(evidence=["gxa_mod_ts"]),
                "adopt_governing_versions": [{"role": "target_spec", "artifact_ref": "gxa_mod_ts"}],
            }
            rec = s.call(worker, v6_native.DECIDE, {"decision": ok_mod_draft}, "mod-adopt-own-ok")
            mod_branch = s.conn.execute("SELECT branch_id FROM v62_modules WHERE scope=?", (opened["scope"],)).fetchone()[0]
            self.assertEqual(rec["adopted_governing_versions"][0]["branch_id"], mod_branch)
            self.assertEqual(seat_routing.adopted_branch_versions(s.conn, s.run_id, mod_branch)["target_spec"]["artifact_ref"], "gxa_mod_ts")
            self.assertEqual(seat_routing.adopted_branch_versions(s.conn, s.run_id, "run"), {})


class Track33PartialSanitizationAndMetricsGuardsTests(unittest.TestCase):
    def test_partial_rejection_escalation_sanitized_e2e_and_lead_disposition(self):
        """E2E: subagent hits repeated bare-number rejections -> GX PARTIAL strips raw error prose -> Lead disposes cleanly."""
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "partial_e2e"
        with Scenario(
            path,
            spec_updates={
                "research_effort": "deep",
                "research_modules": ["data_inventory@2"],
                "plugins": ["org.gx.protein@0.3.0"],
                "capabilities": [METRIC_METHOD],
            },
        ) as s:
            raw = s.materials[0]
            v6_goal.record_observation(
                s.conn, s.run_id, raw, source="public-archive", acquisition=json.loads(SOURCE_METADATA.read_bytes())
            )
            opened = s.call(
                s.lead,
                "gx_open_module",
                {**s.open_args("inv-sanitize", inputs=[raw], caps=[METRIC_METHOD]), "module_version": "2"},
                "commission",
            )
            worker = s.bind(opened["task_id"])
            s.call(s.lead, v6_native.DECIDE, {"decision": draft()}, "seal-lead")
            created = s.submit_node(
                worker, "coverage", input_ref=raw, capability=METRIC_METHOD, parameters={"mask": "ordered_backbone"}
            )
            measured = s.settle(created["aliases"]["local:coverage"])
            completed_ref = measured["result_ref"]
            scope = opened["scope"]

        # Exhaust all subagent report attempts with prose containing unverified bare numbers (99.7%, 1.23 nM, 42.5).
        poisoned_prose = "Measured binding 99.7% at 1.23 nM with 42.5 kcal/mol."
        bad_report = {
            "operation_key": "bad-bare-numbers",
            "status": "COMPLETE",
            "findings": [{"text": poisoned_prose, "source_refs": [completed_ref]}],
            "artifact_refs": [completed_ref],
            "gaps": [poisoned_prose],
            "next_steps": [],
        }
        with Scenario(path, reopen=True) as s:
            worker = s.next_actor(scope)
            attempts, = s.conn.execute("SELECT max_attempts FROM tasks WHERE task_id=?", (worker.task_id,)).fetchone()
            for n in range(attempts):
                if n:
                    worker = s.next_actor(scope)
                first = send_report(s, worker, f"bad-1-{n}", bad_report)
                self.assertEqual(first.get("failure_count"), 1, first)
                # Confirm the raw repair response itself contains the unverified numbers (which MUST NOT leak to Lead!).
                self.assertTrue("99.7" in first.get("error", "") or "1.23" in first.get("error", ""), first)
                self.assertIsNone(send_report(s, worker, f"bad-2-{n}", bad_report))

        # Advance GX so it synthesizes the PARTIAL handback report and wakes Run Lead.
        with Scenario(path, reopen=True) as s:
            s.advance()
            s.advance()
            row, = s.rows("SELECT report_ref, receipt_json FROM v62_module_reports")
            receipt = json.loads(row["receipt_json"])
            self.assertEqual(receipt["status"], "PARTIAL")
            self.assertIn(completed_ref, receipt["source_refs"])

            # 1) Offline SQLite audit table STILL preserves the raw error text with bare numbers!
            raw_repairs = s.rows("SELECT rowid, thread_id, turn_id, call_id, response_json FROM p0_product_repairs ORDER BY rowid")
            self.assertEqual(len(raw_repairs), 2 * attempts)
            self.assertTrue(any("99.7" in r["response_json"] for r in raw_repairs))

            # 2) PARTIAL report bundle & partial_handoff.rejection_escalation are 100% sanitized!
            bundle = ArtifactService(s.conn).read_json(receipt["report_ref"])
            bundle_json = json.dumps(bundle)
            for forbidden_num in ("99.7", "1.23", "42.5", "Measured binding"):
                self.assertNotIn(forbidden_num, bundle_json)
            esc_in_partial = bundle["partial_handoff"]["rejection_escalation"]
            self.assertTrue(esc_in_partial["rejections"])
            for item in esc_in_partial["rejections"]:
                self.assertEqual(set(item.keys()), SANITIZED_REJECTION_KEYS)
                self.assertNotIn("error", item)
                # Verify raw_attempt_receipt_ref resolves to a real SQLite p0_product_repairs row!
                prefix, rowid_str, thr, trn, cid = item["raw_attempt_receipt_ref"].split(":", 4)
                self.assertEqual(prefix, "p0_product_repairs")
                found = s.conn.execute(
                    "SELECT response_json FROM p0_product_repairs WHERE rowid=? AND thread_id=? AND turn_id=? AND call_id=?",
                    (int(rowid_str), thr, trn, cid),
                ).fetchone()
                self.assertIsNotNone(found)
                self.assertIn("99.7", found["response_json"])

            # 3) subagent_rejection_escalations and Lead brief (both full & paginated) are 100% sanitized!
            escalations = v62_reports.subagent_rejection_escalations(s.conn, s.run_id)
            self.assertEqual(len(escalations), 1)
            for item in escalations[0]["recent_rejections"]:
                self.assertEqual(set(item.keys()), SANITIZED_REJECTION_KEYS)
                self.assertNotIn("error", item)
            esc_json = json.dumps(escalations)
            for forbidden_num in ("99.7", "1.23", "42.5", "Measured binding"):
                self.assertNotIn(forbidden_num, esc_json)

            lead = s.next_actor("run")
            lead_brief = s.brief(lead)
            if not any(r.get("report_ref") == receipt["report_ref"] for r in lead_brief.get("module_reports", ())):
                # The operator's earlier observation may have frozen an interim Lead brief before module completion.
                s.call(lead, v6_native.DECIDE, {"decision": draft()}, "await-partial-report")
                lead = s.next_actor("run")
                lead_brief = s.brief(lead)
            self.assertIn("subagent_rejection_escalations", lead_brief)
            self.assertIn(receipt["report_ref"], lead_brief["evidence_refs"])
            self.assertIn(completed_ref, lead_brief["evidence_refs"])
            lead_brief_json = json.dumps(lead_brief)
            for forbidden_num in ("99.7", "1.23", "42.5", "Measured binding"):
                self.assertNotIn(forbidden_num, lead_brief_json)

            # Also verify paginated packet via v62_lead.deliver keeps sanitization intact!
            _, compact_packet = v62_lead.deliver(s.conn, lead_brief, limit=2048)
            compact_json = json.dumps(compact_packet)
            for forbidden_num in ("99.7", "1.23", "42.5", "Measured binding"):
                self.assertNotIn(forbidden_num, compact_json)

            # 4) Lead submits a valid disposition decision citing the PARTIAL report & completed artifact!
            disposition_decision = draft(evidence=[receipt["report_ref"], completed_ref])
            disposition_decision["rationale"] = (
                "Reviewed sanitized PARTIAL rejection escalation and completed job output; retaining completed coverage evidence."
            )
            dec_receipt = s.call(lead, v6_native.DECIDE, {"decision": disposition_decision}, "lead-dispose-partial")
            self.assertEqual(dec_receipt["task_status"], "ACCEPTED")
            self.assertEqual(dec_receipt["outcome"], "maintained")

    def test_v621_metrics_ic50_ec50_ld50_kd_blocked_and_20_amino_acids_allowed(self):
        # 1) Never exempted as non-metric identifiers by _strip_non_metric_identifiers
        for raw_token in ("IC50", "EC50", "LD50", "KD", "GI50", "KI50", "AC50", "CC50", "IC50-10", "EC50_5", "LD50-20", "KD-5", "KD_5"):
            with self.subTest(not_stripped=raw_token):
                stripped = v621_metrics._strip_non_metric_identifiers(raw_token)
                self.assertIn(raw_token, stripped)

        # 2) All standalone embedded-digit measurement tags and all valued/hyphenated/underscored IC50/EC50/LD50/KD forms MUST raise SchemaInvalid!
        blocked_cases = [
            "IC50",
            "EC50",
            "LD50",
            "GI50",
            "KI50",
            "AC50",
            "CC50",
            "KD50",
            "Measured IC50 in assay.",
            "Observed EC50 shift.",
            "Estimated LD50 toxicity.",
            "IC50=12",
            "IC50 12 nM",
            "IC50-10",
            "IC50_10",
            "EC50=3.2",
            "EC50_5",
            "EC50-5",
            "LD50=50",
            "LD50-20",
            "Observed LD50-100 mg/kg.",
            "KD=0.5",
            "KD 5 nM",
            "KD-5",
            "KD_5",
            "Measured rmsd_2 and plddt_85.",
            "Observed clearance-4 and delta-3.",
        ]
        for text in blocked_cases:
            with self.subTest(blocked=text):
                with self.assertRaises(SchemaInvalid):
                    v621_metrics._render(text, [])

        # Non-standard 3-letter tags (not among the 20 standard amino acids) are NOT stripped by the AA whitelist!
        for non_aa in ("XYZ160", "FOO42", "IC50", "EC50", "LD50"):
            self.assertIn(non_aa, v621_metrics._strip_non_metric_identifiers(non_aa))
        for valid_aa in ("SER160", "ASP206", "HIS237", "Ser-160", "ARG_285"):
            self.assertEqual(v621_metrics._strip_non_metric_identifiers(valid_aa).strip(), "")

        # 3) All 20 standard 3-letter amino acids (both upper and title case) pass cleanly!
        aa_text = (
            "Catalytic residues SER160, ASP206, HIS237; neighbors ALA1, ARG2, ASN3, CYS4, GLN5, GLU6, GLY7, "
            "ILE8, LEU9, LYS10, MET11, PHE12, PRO13, THR14, TRP15, TYR16, VAL17; Ser-160, Arg_285, R285-S290."
        )
        self.assertEqual(v621_metrics._render(aa_text, []), aa_text)

    def test_v621_metrics_bound_structural_context_validates_locators(self):
        # 1) Direct _render with structural_context
        struct_ctx = {
            "chains": {
                "A": {"residues": {160, 206, 237, 285, 290}, "ranges": [(30, 292)]},
                "B": {"residues": set(), "ranges": [(1, 11)]},
            }
        }
        valid_text = "Hotspots A:285-290 (R285-S290), catalytic triad A:160 (SER160, ASP206, HIS237), binder B:1-11."
        self.assertEqual(v621_metrics._render(valid_text, [], structural_context=struct_ctx), valid_text)
        for bogus in (
            "Bogus chain locator Z:99999.",
            "Nonexistent chain Z:160.",
            "Out-of-range residue A:99999.",
            "Out-of-range binder B:50.",
        ):
            with self.subTest(bogus_direct=bogus):
                with self.assertRaises(SchemaInvalid):
                    v621_metrics._render(bogus, [], structural_context=struct_ctx)

        # 2) Full render_report(conn, rid, bundle) with bound gx.target_spec/2 + gx.candidate_cohort/2 + mmCIF!
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.open_store(Path(tmp) / "struct_ctx.db")
            try:
                assets = ArtifactService(conn)
                rid = "gxr_struct_ctx"
                mmcif_sample = "\n".join([
                    "data_test",
                    "loop_",
                    "_atom_site.group_PDB",
                    "_atom_site.auth_asym_id",
                    "_atom_site.auth_seq_id",
                    "_atom_site.label_asym_id",
                    "_atom_site.label_seq_id",
                    "ATOM A 30 A 1",
                    "ATOM A 160 A 131",
                    "ATOM A 290 A 261",
                    "ATOM B 1 B 1",
                    "ATOM B 11 B 11",
                    "#",
                ])
                with store.transaction(conn) as tx:
                    _seed_base_run(tx, rid)
                    cif_sha, _ = _put_text_artifact(
                        tx, assets, rid, "gxa_cif", "mmcif_structure", "target.cif", mmcif_sample, media_type="chemical/x-mmcif"
                    )
                    ts_sha, _ = _put_json_artifact(
                        tx, assets, rid, "gxa_ts", "gx_target_spec", "ts.json",
                        {
                            "schema": "gx.target_spec/2",
                            "entities": [{"chain": "A", "sequence": "A" * 263}],
                            "hotspot_residues": ["A:285-290"],
                            "forbidden_residues": ["A:160", "A:206", "A:237"],
                        },
                    )
                    coh_sha, _ = _put_json_artifact(
                        tx, assets, rid, "gxa_coh", "gx_candidate_cohort", "coh.json",
                        {"schema": "gx.candidate_cohort/2", "candidates": [{"binder_chain": "B", "sequence": "ACDEFGHIKLM"}]},
                    )

                def _make_bundle(finding_text: str):
                    return {
                        "module_instance_id": "mod_sctx",
                        "scope": "module:mod_sctx",
                        "author": {"kind": "MODULE"},
                        "status": "COMPLETE",
                        "sources": [
                            {"artifact_ref": "gxa_cif", "sha256": cif_sha, "kind": "mmcif_structure", "receipts": []},
                            {"artifact_ref": "gxa_ts", "sha256": ts_sha, "kind": "gx_target_spec", "receipts": []},
                            {"artifact_ref": "gxa_coh", "sha256": coh_sha, "kind": "gx_candidate_cohort", "receipts": []},
                        ],
                        "findings": [{"text": finding_text, "source_refs": ["gxa_ts", "gxa_cif"]}],
                        "gaps": [],
                        "next_steps": [],
                    }

                ok_bundle = _make_bundle(
                    "Target hotspots A:285-290 (R285-S290), forbidden A:160 (SER160, ASP206, HIS237), macrocycle B:1-11."
                )
                v621_metrics.render_report(conn, rid, ok_bundle, current=True)
                self.assertEqual(len(ok_bundle["findings"]), 1)

                bad_bundle = _make_bundle("Fabricated interaction at Z:99999.")
                with self.assertRaises(SchemaInvalid):
                    v621_metrics.render_report(conn, rid, bad_bundle, current=True)

                bad_range_bundle = _make_bundle("Out of range residue A:99999.")
                with self.assertRaises(SchemaInvalid):
                    v621_metrics.render_report(conn, rid, bad_range_bundle, current=True)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
