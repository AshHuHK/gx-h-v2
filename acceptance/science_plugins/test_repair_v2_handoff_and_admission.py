"""Offline counterexample suite for Repair 2:
4-fact cross-brain report handoff accounting + Job admission branch-adopted version verification.

Covers every required counterexample and concurrency/restart invariant:
  1. Automatic migration on both fresh and upgraded DBs.
  2. Red Light 2 -> GREEN: shared source_id across Reports A & B never pollutes un-cited Report B.
  3. Summary-only decision preserves summary_delivered=True, decision_cited=True, explicit_body_read=False
     (no forced read, no backfilled LEAD_READ).
  4. Native subagent body read is attributed strictly to actor_kind='native_subagent' (child_id),
     never credited to Lead (lead_explicit_body_read=False, subagent_explicit_body_read=True).
  5. Partial byte/endpoint page reads vs full JSON/EOF reads recorded accurately.
  6. Duplicate delivery / re-delivery deduplicated cleanly (zero duplicate fact rows).
  7. Job admission rejects stale/draft TargetSpec/CandidateCohort/EvaluationCriteria mismatching
     branch's governing adopted version, writes branch_version_verification receipt on match, and
     records action_materialized (job_admitted) without polluting sibling reports.
  8. Parallel branches holding distinct adopted TargetSpec versions admit jobs concurrently
     without interference, while un-overridden branches inherit run-level adoption.
  9. Already-admitted in-flight job retains its frozen admission version after later revisions
     and simulated restart/recovery.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "gx-h") not in sys.path:
    sys.path.insert(0, str(ROOT / "gx-h"))

from gx_core.artifacts import ArtifactService  # noqa: E402
from gx_core.domain import ids  # noqa: E402
from gx_core.errors import SchemaInvalid  # noqa: E402
from gx_core.persistence import store  # noqa: E402
from gx_core.p0 import (  # noqa: E402
    manifest as execution_manifest,
    research_routes,
    root_delivery,
    roots as p0_roots,
    schema as p0_schema,
    seat_routing,
    v6_decisions,
    v6_goal,
    v6_native,
)


def _put_json_artifact(
    conn,
    assets: ArtifactService,
    run_id: str,
    artifact_ref: str,
    kind: str,
    rel_path: str,
    doc: dict,
    *,
    origin: str | None = None,
    job_id: str | None = None,
) -> tuple[str, int]:
    raw = ids.canonical_json(doc).encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    target = assets.resolve_path(run_id, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    conn.execute(
        "INSERT INTO artifacts("
        "artifact_ref,run_id,job_id,kind,media_type,namespace,rel_path,sha256,bytes,origin,created_at,provenance_json"
        ") VALUES(?,?,?,?,'application/json',?,?,?,?,?,'2026-11-29T00:00:00Z','{}')",
        (artifact_ref, run_id, job_id, kind, run_id, rel_path, sha, len(raw), origin),
    )
    return sha, len(raw)


def _seed_base_run(
    tx,
    run_id: str,
    *,
    budget_ref: str = "gxb_r2_1",
    inputs_doc: dict | None = None,
    capabilities_json: str = '{"test-cap@1":"sha_cap"}',
) -> tuple[str, str]:
    tx.execute(
        "INSERT INTO budgets(budget_ref,parent_ref,run_id,limits_json,spent_json,reserved_json,created_at,updated_at) "
        "VALUES(?,NULL,?,'{\"tokens\":1000000,\"api_calls\":50}','{}','{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
        (budget_ref, run_id),
    )
    tx.execute(
        "INSERT INTO runs(run_id,project_ref,objective,status,budget_ref,inputs_json,host_json,created_at,updated_at) "
        "VALUES(?,'proj','Repair 2 verification study','ACTIVE',?,?,'{}','2026-11-29T00:00:00Z','2026-11-29T00:00:00Z')",
        (run_id, budget_ref, ids.canonical_json(inputs_doc or {"inputs": {}, "files": []})),
    )
    tx.execute(
        "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,materials_json,limits_json) "
        "VALUES(?,'Repair 2 verification study',1,?,'[]','{}')",
        (run_id, capabilities_json),
    )
    lead_seat = seat_routing.persist_scope_seat(
        tx,
        run_id,
        "run",
        {
            "pool_id": "kimi",
            "model_provider": "kimi",
            "model": "k3.1-pro",
            "reasoning_effort": "high",
            "seat_category": "run_lead",
            "role": "planner",
            "multi_agent": True,
        },
    )
    lead_tid = v6_goal.persist_brief(
        tx,
        run_id,
        "run",
        {"run_id": run_id, "scope": "run", "goal": "Repair 2 verification study", "evidence_refs": []},
        None,
        1,
        f"evt_lead_{run_id}",
        1,
        budget_ref,
        seat_spec=lead_seat,
    )
    lead_ctx = tx.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (lead_tid,)).fetchone()[0]
    return lead_tid, lead_ctx


def _seed_module_report(
    tx,
    assets: ArtifactService,
    run_id: str,
    *,
    mid: str,
    branch_id: str,
    report_ref: str,
    parent_tid: str,
    parent_ctx: str,
    budget_ref: str,
    source_refs: list[str],
    produced_refs: list[str] = (),
    published_event_id: int = 10,
    wake_event_id: int = 11,
    extra_findings_text: str = "Module finding.",
    bundle_sources: list[dict] | None = None,
) -> tuple[str, int]:
    scope = f"module:{mid}"
    seat_routing.persist_scope_seat(
        tx,
        run_id,
        scope,
        {
            "pool_id": "oauth",
            "model_provider": "openai",
            "model": "gpt-6.2-astra",
            "reasoning_effort": "max",
            "seat_category": "science_analysis",
            "role": "researcher",
            "multi_agent": False,
        },
    )
    tx.execute(
        "INSERT INTO v62_modules("
        "module_instance_id,run_id,scope,branch_id,module_id,module_version,goal_version,round,"
        "focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,request_sha256,"
        "receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json"
        ") VALUES(?,?,?,?,?,'1',1,1,'analysis','report','COMPLETE',?,?,?,'rsha','{}','{}',?,'{}','{}','[]')",
        (mid, run_id, scope, branch_id, "structure_qc_review", parent_tid, parent_ctx, f"open_{mid}", budget_ref),
    )
    sources_entries = (
        bundle_sources
        if bundle_sources is not None
        else [
            {
                "artifact_ref": s,
                "receipts": [{"job_id": f"gxj_{mid}"} if s in produced_refs else {"tool": "gx_read_artifact"}],
            }
            for s in source_refs
        ]
    )
    bundle = {
        "schema": "gx.v62.module_report_bundle.1",
        "module_instance_id": mid,
        "status": "COMPLETE",
        "findings": [{"text": extra_findings_text, "source_refs": list(source_refs)}],
        "sources": sources_entries,
        "artifact_refs": list(source_refs),
        "gaps": [],
        "next_steps": [],
    }
    sha, size = _put_json_artifact(tx, assets, run_id, report_ref, "module_report_bundle", f"{mid}/report.json", bundle)
    receipt = {
        "module_instance_id": mid,
        "report_ref": report_ref,
        "report_sha256": sha,
        "source_refs": list(source_refs),
        "event_id": published_event_id,
        "status": "COMPLETE",
        "author": {"kind": "MODULE"},
    }
    if produced_refs:
        receipt["produced_artifact_refs"] = list(produced_refs)
    tx.execute(
        "INSERT INTO v62_module_reports(module_instance_id,run_id,report_ref,operation_key,request_sha256,receipt_json) "
        "VALUES(?,?,?,?,?,?)",
        (mid, run_id, report_ref, f"op_{mid}", f"sha_{mid}", ids.canonical_json(receipt)),
    )
    mod_row = tx.execute("SELECT * FROM v62_modules WHERE module_instance_id=?", (mid,)).fetchone()
    seat_routing.record_report_delivered(
        tx,
        run_id,
        mod_row,
        report_ref,
        published_event_id=published_event_id,
        wake_event_id=wake_event_id,
        author_kind="MODULE",
        report_status="COMPLETE",
    )
    return sha, size


def _insert_job_and_graph_node(
    tx,
    assets: ArtifactService,
    run_id: str,
    *,
    branch_id: str,
    node_id: str,
    job_id: str,
    decision_ref: str,
    graph_version: int,
    inputs: list[dict],
    capability_id: str = "test-cap",
    capability_version: str = "1",
    budget_ref: str = "gxb_r2_1",
) -> tuple[dict, dict, dict, dict]:
    cap_full = f"{capability_id}@{capability_version}"
    manifest_ref = f"gxa_im_{job_id}"
    im_sha, _ = _put_json_artifact(
        tx,
        assets,
        run_id,
        manifest_ref,
        "input_manifest",
        f"manifests/{job_id}.json",
        {"inputs": inputs},
    )
    if not tx.execute("SELECT 1 FROM v6_branches WHERE branch_id=?", (branch_id,)).fetchone():
        tx.execute(
            "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) VALUES(?,?,?,?,'OPEN')",
            (branch_id, run_id, decision_ref, ids.canonical_json({"op": "open_branch", "branch": branch_id})),
        )
    if not tx.execute("SELECT 1 FROM v6_graph_versions WHERE run_id=? AND version=?", (run_id, graph_version)).fetchone():
        tx.execute(
            "INSERT INTO v6_graph_versions(run_id,version,sha256,parent_sha,graph_json,decision_ref) "
            "VALUES(?,?,?,NULL,'{}',?)",
            (run_id, graph_version, ids.sha256_of_obj([run_id, graph_version]), decision_ref),
        )
    op_key = f"op_{job_id}"
    res_ref = f"res_{job_id}"
    tx.execute(
        "INSERT INTO budget_reservations(reservation_ref,budget_ref,subject_kind,subject_id,amounts_json,status,created_at) "
        "VALUES(?,?,'job',?,'{}','HELD','2026-11-29T00:00:00Z')",
        (res_ref, budget_ref, job_id),
    )
    tx.execute(
        "INSERT INTO jobs("
        "job_id,run_id,capability_id,capability_version,env_id,status,idempotency_key,submit_intent_json,"
        "scheduler_kind,input_manifest_ref,resources_json,preflight_json,side_effect_status,timeout_seconds,"
        "staging_ref,reservation_ref,created_at,job_attempt"
        ") VALUES(?,?,?,?,'env_test','CREATED',?,'{}','detached_runner',?,'{}','{}','NONE',60,'staging',?,'2026-11-29T00:00:00Z',1)",
        (job_id, run_id, capability_id, capability_version, op_key, manifest_ref, res_ref),
    )
    tx.execute(
        "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id) "
        "VALUES(?,?,?,?,?,?,?,'RUNNING',?)",
        (node_id, run_id, branch_id, graph_version, decision_ref, ids.canonical_json({"op": "add_node", "branch": branch_id, "node": node_id, "capability": cap_full}), op_key, job_id),
    )
    tx.execute(
        "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,request_json,request_sha256) "
        "VALUES(?,?,?,?,?,'{}','{}',?)",
        (node_id, run_id, op_key, f"pk_{job_id}", f"ek_{job_id}", ids.sha256_of_obj(job_id)),
    )
    launch = {
        "capability_version": cap_full,
        "purpose": "probe",
        "request": {"run_id": run_id, "capability_version": cap_full, "binding": {"v6_node_id": node_id}},
        "request_sha256": ids.sha256_of_obj([job_id, inputs]),
        "input_manifest_ref": manifest_ref,
        "input_manifest_sha256": im_sha,
        "manifest_sha256": "c" * 64,
        "parameters": {},
        "argv": ["python3", "worker.py"],
        "weights": [],
    }
    bundle = {
        "manifest": {
            "required_data": [],
            "outputs": [],
            "source": {"sha256": "d" * 64},
        }
    }
    resources = {"cpu_threads": 1, "wall_seconds": 60, "gpu": None}
    prepared = {
        "source": {"scope": "test", "files": {}, "tree_sha256": "e" * 64, "method_source": {}},
        "runtime": {"env_id": "env_test", "kind": "local"},
        "pinned_method": False,
    }
    return launch, bundle, resources, prepared


class RepairV2HandoffAndAdmissionTests(unittest.TestCase):
    def test_migration_auto_installs_on_new_and_upgraded_dbs(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "upgrade.db"
            conn = store.open_store(db_path)
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn("p0_report_handoff_facts", tables)
                self.assertIn("p0_branch_adopted_versions", tables)
                meta = store.read_meta(conn)
                self.assertIn("p0.migration.zzzzzzzzzzzz_repair_v2_handoffs.sql", meta)

                # Simulate an older pre-Repair-2 store and reopen via store.open_store.
                with store.transaction(conn) as tx:
                    tx.execute("DROP TABLE p0_report_handoff_facts")
                    tx.execute("DROP TABLE p0_branch_adopted_versions")
                    tx.execute("DELETE FROM schema_meta WHERE key='p0.migration.zzzzzzzzzzzz_repair_v2_handoffs.sql'")
            finally:
                conn.close()

            reopened = store.open_store(db_path)
            try:
                tables2 = {r[0] for r in reopened.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn("p0_report_handoff_facts", tables2)
                self.assertIn("p0_branch_adopted_versions", tables2)
                self.assertIn("p0.migration.zzzzzzzzzzzz_repair_v2_handoffs.sql", store.read_meta(reopened))
            finally:
                reopened.close()

    def test_red_light_2_shared_source_id_never_pollutes_sibling_report(self):
        """Red Light 2 -> GREEN: Reports A & B share source_id; Lead reads & cites ONLY A + shared source_id."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rl2.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_rl2_shared_src"
                with store.transaction(conn) as tx:
                    lead_tid, lead_ctx = _seed_base_run(
                        tx,
                        rid,
                        inputs_doc={"inputs": {}, "files": [{"artifact_ref": "gxa_run_orig"}]},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_run_orig", "pdb_metadata", "orig.json", {"pdb": "2RE9"}, origin="RUN_INPUT")
                    _put_json_artifact(tx, assets, rid, "gxa_shared_src", "literature", "shared.json", {"doi": "10.1000/shared"})
                    _put_json_artifact(tx, assets, rid, "gxa_a_only_ts", "gx_target_spec", "a_ts.json", {"schema": "gx.target_spec/2", "target": "TL1A"})
                    _put_json_artifact(tx, assets, rid, "gxa_b_only_note", "analysis", "b_note.json", {"note": "B only"})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_1", "research_decision", "dec1.json", {"op": "adopt"})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_2", "research_decision", "dec2.json", {"op": "adopt2"})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_3", "research_decision", "dec3.json", {"op": "adopt3"})

                    # Link source_id 'src_shared_1' -> 'gxa_shared_src' via observation event
                    store.append_event(
                        tx,
                        run_id=rid,
                        kind="v6.observation.added",
                        actor="backend",
                        subject_kind="source",
                        subject_id="src_shared_1",
                        payload={"artifact_ref": "gxa_shared_src"},
                    )

                    _seed_module_report(
                        tx,
                        assets,
                        rid,
                        mid="mod_A",
                        branch_id="br_mod_A",
                        report_ref="gxa_rep_A",
                        parent_tid=lead_tid,
                        parent_ctx=lead_ctx,
                        budget_ref="gxb_r2_1",
                        source_refs=["gxa_shared_src", "gxa_run_orig", "gxa_a_only_ts"],
                        produced_refs=["gxa_a_only_ts"],
                        published_event_id=10,
                        wake_event_id=11,
                        extra_findings_text="Report A produced TargetSpec.",
                    )
                    _seed_module_report(
                        tx,
                        assets,
                        rid,
                        mid="mod_B",
                        branch_id="br_mod_B",
                        report_ref="gxa_rep_B",
                        parent_tid=lead_tid,
                        parent_ctx=lead_ctx,
                        budget_ref="gxb_r2_1",
                        source_refs=["src_shared_1", "gxa_run_orig", "gxa_b_only_note"],
                        produced_refs=[],
                        published_event_id=12,
                        wake_event_id=13,
                        extra_findings_text="Report B sibling analysis.",
                    )

                    # Citing ONLY shared source_id or run original MUST NOT match A or B.
                    matched_shared_only = seat_routing.record_decision_cited(
                        tx,
                        rid,
                        ["src_shared_1", "gxa_shared_src", "gxa_run_orig"],
                        decision_ref="gxa_dec_1",
                        event_id=20,
                        thread_id="thr_lead",
                        turn_id="turn_0",
                        task_id=lead_tid,
                    )
                    self.assertEqual(matched_shared_only, [])

                    # Lead explicitly reads ONLY A, then cites A + shared source_id + materializes action on A.
                    seat_routing.record_explicit_body_read(
                        tx,
                        rid,
                        "gxa_rep_A",
                        actor_kind="lead",
                        actor_id="thr_lead",
                        pool_id="kimi",
                        task_id=lead_tid,
                        thread_id="thr_lead",
                        turn_id="turn_1",
                        call_id="call_read_A",
                        read_scope="full",
                        page_range={"offset": 0, "bytes": 256, "eof": True},
                    )
                    adopted = seat_routing.record_lead_adopted(
                        tx,
                        rid,
                        ["gxa_rep_A", "src_shared_1", "gxa_shared_src"],
                        decision_ref="gxa_dec_2",
                        event_id=21,
                        thread_id="thr_lead",
                        turn_id="turn_1",
                        task_id=lead_tid,
                        call_id="call_dec_2",
                    )
                    self.assertEqual(adopted, ["gxa_rep_A"])
                    seat_routing.record_action_materialized(
                        tx,
                        rid,
                        adopted,
                        decision_ref="gxa_dec_2",
                        action_kind="branch_revision",
                        action_ref="br_design_1",
                        event_ref=21,
                        thread_id="thr_lead",
                        turn_id="turn_1",
                        task_id=lead_tid,
                    )

                    # Also verify citing ONLY Report A's exclusively produced artifact matches ONLY A, NOT B.
                    adopted_excl = seat_routing.record_decision_cited(
                        tx,
                        rid,
                        ["gxa_a_only_ts", "gxa_shared_src"],
                        decision_ref="gxa_dec_3",
                        event_id=22,
                        thread_id="thr_lead",
                        turn_id="turn_2",
                        task_id=lead_tid,
                    )
                    self.assertEqual(adopted_excl, ["gxa_rep_A"])

                handoffs = {h["report_ref"]: h for h in seat_routing.report_handoffs(conn, rid)}
                rep_a = handoffs["gxa_rep_A"]
                rep_b = handoffs["gxa_rep_B"]

                # Report A assertions
                self.assertEqual(rep_a["handoff_state"], "LEAD_ADOPTED")
                self.assertTrue(rep_a["facts"]["fact_flags"]["explicit_body_read"])
                self.assertTrue(rep_a["facts"]["fact_flags"]["lead_explicit_body_read"])
                self.assertFalse(rep_a["facts"]["fact_flags"]["subagent_explicit_body_read"])
                self.assertTrue(rep_a["facts"]["fact_flags"]["decision_cited"])
                self.assertTrue(rep_a["facts"]["fact_flags"]["action_materialized"])
                self.assertEqual(len(rep_a["facts"]["decision_cited"]), 2)
                self.assertIn(
                    "src_shared_1",
                    rep_a["facts"]["decision_cited"][0]["detail"]["shared_source_refs_not_attributed"],
                )

                # Report B assertions: ZERO collateral pollution!
                self.assertEqual(rep_b["handoff_state"], "REPORT_DELIVERED")
                self.assertNotEqual(rep_b["handoff_state"], "LEAD_ADOPTED")
                self.assertNotEqual(rep_b["handoff_state"], "LEAD_READ")
                self.assertIsNone(rep_b["read_at"])
                self.assertIsNone(rep_b["adopted_decision_ref"])
                self.assertEqual([t["state"] for t in rep_b["transitions"]], ["REPORT_DELIVERED"])
                self.assertFalse(rep_b["facts"]["fact_flags"]["explicit_body_read"])
                self.assertFalse(rep_b["facts"]["fact_flags"]["lead_explicit_body_read"])
                self.assertFalse(rep_b["facts"]["fact_flags"]["decision_cited"])
                self.assertFalse(rep_b["facts"]["fact_flags"]["action_materialized"])
                self.assertEqual(rep_b["facts"]["decision_cited"], [])
                self.assertEqual(rep_b["facts"]["action_materialized"], [])

                # Check research_routes._handoffs exposes exact orthogonal flags cleanly
                modules_view = [
                    {
                        "module_instance_id": "mod_A",
                        "scope": "module:mod_A",
                        "branch_id": "br_mod_A",
                        "report": {"report_ref": "gxa_rep_A", "event_id": 10, "released_event": 11, "author": {}},
                        "report_materials": {},
                        "delegated_reports": [],
                    },
                    {
                        "module_instance_id": "mod_B",
                        "scope": "module:mod_B",
                        "branch_id": "br_mod_B",
                        "report": {"report_ref": "gxa_rep_B", "event_id": 12, "released_event": 13, "author": {}},
                        "report_materials": {},
                        "delegated_reports": [],
                    },
                ]
                route_handoffs = {
                    h["report_ref"]: h
                    for h in research_routes._handoffs(conn, rid, modules_view, [], {}, {}, tmp)
                }
                self.assertTrue(route_handoffs["gxa_rep_A"]["explicit_body_read"])
                self.assertTrue(route_handoffs["gxa_rep_A"]["decision_cited"])
                self.assertTrue(route_handoffs["gxa_rep_A"]["action_materialized"])
                self.assertFalse(route_handoffs["gxa_rep_B"]["explicit_body_read"])
                self.assertFalse(route_handoffs["gxa_rep_B"]["decision_cited"])
                self.assertFalse(route_handoffs["gxa_rep_B"]["action_materialized"])
            finally:
                conn.close()

    def test_summary_only_decision_and_root_delivery_ack_do_not_backfill_read(self):
        """Brief ack records summary_delivered (NOT explicit_body_read/LEAD_READ); citing keeps explicit_body_read=False."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "summary_only.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_summary_only"
                with store.transaction(conn) as tx:
                    lead_tid, lead_ctx = _seed_base_run(
                        tx,
                        rid,
                        inputs_doc={"inputs": {"evidence_policy": "gx.evidence/6.2.4"}, "files": []},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_dec_sum", "research_decision", "dec_sum.json", {"mode": "amend"})
                    _seed_module_report(
                        tx,
                        assets,
                        rid,
                        mid="mod_sum",
                        branch_id="br_sum",
                        report_ref="gxa_rep_sum",
                        parent_tid=lead_tid,
                        parent_ctx=lead_ctx,
                        budget_ref="gxb_r2_1",
                        source_refs=[],
                    )
                    brief_packet = {
                        "run_id": rid,
                        "scope": "run",
                        "goal": "Repair 2 verification study",
                        "goal_version": 1,
                        "pinned_handoff_header": {
                            "signed_module_handoffs": [{"module_instance_id": "mod_sum", "report_ref": "gxa_rep_sum"}],
                            "pinned_evidence_refs": ["gxa_rep_sum"],
                        },
                        "module_reports": [{"report_ref": "gxa_rep_sum", "findings": [{"text": "summary suffices"}]}],
                        "evidence_refs": ["gxa_rep_sum"],
                    }
                    brief_text = v6_native.PREFIX + ids.canonical_json(brief_packet)
                    brief_sha = hashlib.sha256(brief_text.encode("utf-8")).hexdigest()
                    tx.execute(
                        "INSERT INTO p0_roots(root_key,run_id,task_id,cwd,role,model,effort,brief,state,thread_id,provider,pool_id,seat_category) "
                        "VALUES('rk_sum',?,?,'/tmp/s','planner','k3.1-pro','high',?,'bound','thr_lead_sum','kimi','kimi','run_lead')",
                        (rid, lead_tid, brief_text),
                    )
                    tx.execute(
                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,method,state) "
                        "VALUES(?,'ev_brief_1','thr_lead_sum','cli_1',?,0,0,'turn/start','sending')",
                        (rid, brief_sha),
                    )

                binding_dict = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='thr_lead_sum'").fetchone())
                fake_roots = SimpleNamespace(
                    conn=conn,
                    run_id=rid,
                    _binding=lambda tid: binding_dict if tid == "thr_lead_sum" else None,
                    _request=lambda *a, **k: {},
                )
                delivery = root_delivery.RootDelivery(fake_roots)
                delivery._settle = lambda *a, **k: None
                with store.transaction(conn):
                    delivery._ack("ev_brief_1", "turn_lead_1")

                h_after_ack = seat_routing.report_handoffs(conn, rid)[0]
                self.assertEqual(h_after_ack["handoff_state"], "REPORT_DELIVERED")
                self.assertEqual([t["state"] for t in h_after_ack["transitions"]], ["REPORT_DELIVERED"])
                self.assertIsNone(h_after_ack["read_at"])
                self.assertTrue(h_after_ack["facts"]["fact_flags"]["summary_delivered"])
                self.assertFalse(h_after_ack["facts"]["fact_flags"]["explicit_body_read"])
                self.assertFalse(h_after_ack["facts"]["fact_flags"]["lead_explicit_body_read"])
                self.assertEqual(h_after_ack["facts"]["summary_delivered"][0]["pool_id"], "kimi")
                self.assertEqual(h_after_ack["facts"]["summary_delivered"][0]["turn_id"], "turn_lead_1")
                self.assertEqual(h_after_ack["facts"]["summary_delivered"][0]["read_scope"], "summary")

                # Now Lead makes a decision citing gxa_rep_sum purely from the summary (no gx_read_artifact).
                with store.transaction(conn) as tx:
                    adopted = seat_routing.record_lead_adopted(
                        tx,
                        rid,
                        ["gxa_rep_sum"],
                        decision_ref="gxa_dec_sum",
                        event_id=30,
                        thread_id="thr_lead_sum",
                        turn_id="turn_lead_1",
                        task_id=lead_tid,
                    )
                    self.assertEqual(adopted, ["gxa_rep_sum"])

                h_after_adopt = seat_routing.report_handoffs(conn, rid)[0]
                self.assertEqual(h_after_adopt["handoff_state"], "LEAD_ADOPTED")
                # Legally NO fabricated LEAD_READ transition and NO backfilled read_at!
                self.assertEqual([t["state"] for t in h_after_adopt["transitions"]], ["REPORT_DELIVERED", "LEAD_ADOPTED"])
                self.assertIsNone(h_after_adopt["read_at"])
                self.assertTrue(h_after_adopt["facts"]["fact_flags"]["summary_delivered"])
                self.assertTrue(h_after_adopt["facts"]["fact_flags"]["decision_cited"])
                self.assertFalse(h_after_adopt["facts"]["fact_flags"]["explicit_body_read"])
                self.assertFalse(h_after_adopt["facts"]["fact_flags"]["lead_explicit_body_read"])
            finally:
                conn.close()

    def test_native_subagent_body_read_strictly_attributed_never_credited_to_lead(self):
        """Native subagent reading report body via roots.handle_call attributes strictly to native_subagent (child_id)."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "subagent.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_subagent_read"
                with store.transaction(conn) as tx:
                    lead_tid, lead_ctx = _seed_base_run(
                        tx,
                        rid,
                        inputs_doc={"inputs": {"evidence_policy": "gx.evidence/6.2.4"}, "files": []},
                    )
                    _seed_module_report(
                        tx,
                        assets,
                        rid,
                        mid="mod_sub",
                        branch_id="br_sub",
                        report_ref="gxa_rep_sub",
                        parent_tid=lead_tid,
                        parent_ctx=lead_ctx,
                        budget_ref="gxb_r2_1",
                        source_refs=[],
                    )
                    lead_brief = v6_native.PREFIX + ids.canonical_json({"run_id": rid, "scope": "run", "goal": "study", "goal_version": 1})
                    tx.execute(
                        "INSERT INTO leases(lease_id,task_id,owner,principal,worker_role,issued_at,expires_at,attempt) "
                        "VALUES('lease_lead_1',?,'thr_lead_p','thr_lead_p','planner','2026-11-29T00:00:00Z','2099-01-01T00:00:00Z',1)",
                        (lead_tid,),
                    )
                    tx.execute(
                        "UPDATE tasks SET status='CLAIMED',attempt=1,lease_id='lease_lead_1',owner='thr_lead_p' WHERE task_id=?",
                        (lead_tid,),
                    )
                    tx.execute(
                        "INSERT INTO p0_roots("
                        "root_key,run_id,task_id,attempt,lease_id,cwd,role,model,effort,brief,state,thread_id,provider,pool_id,seat_category,tool_names_json"
                        ") VALUES('rk_lead_p',?,?,1,'lease_lead_1','/tmp/p','planner','k3.1-pro','high',?,'bound','thr_lead_p','kimi','kimi','run_lead','[\"gx_read_artifact\"]')",
                        (rid, lead_tid, lead_brief),
                    )
                    tx.execute(
                        "INSERT INTO p0_root_artifact_reads(root_key,artifact_ref) VALUES('rk_lead_p','gxa_rep_sub')"
                    )
                    tx.execute(
                        "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified) "
                        "VALUES('thr_child_sub_1',?,'thr_lead_p','thr_lead_p','turn_lead_1',1)",
                        (rid,),
                    )

                # Build a minimal NativeRoots harness invoking the real handle_call child path.
                nr = p0_roots.Roots.__new__(p0_roots.Roots)
                nr.conn = conn
                nr.run_id = rid
                nr.mode = SimpleNamespace(
                    decision_tools=set(),
                    callback=lambda *a, **k: None,
                    decision_root=lambda row: bool(row and row.get("task_id")),
                )
                nr.terminal_products = None
                nr.worker_prepare = None
                nr._extension_tools = set()
                nr._plugin_tools = set()
                nr._ordinary_forks = set()
                nr._pending_child_reads = {}
                nr._child_turns = {"thr_child_sub_1": "turn_child_1"}
                nr.active_turns = {"thr_lead_p": "turn_lead_1"}
                nr._tools_for = lambda row: [{"name": "gx_read_artifact"}]
                nr._pool_for_row = lambda row: row.get("pool_id")

                result = nr._call(
                    {
                        "threadId": "thr_child_sub_1",
                        "turnId": "turn_child_1",
                        "callId": "call_child_read_1",
                        "tool": "gx_read_artifact",
                        "arguments": {"ref": "gxa_rep_sub"},
                    },
                    pool_id="kimi",
                )
                self.assertEqual(result["module_instance_id"], "mod_sub")

                h = seat_routing.report_handoffs(conn, rid)[0]
                # Native subagent read MUST NOT advance Lead's handoff_state or credit Lead!
                self.assertEqual(h["handoff_state"], "REPORT_DELIVERED")
                self.assertIsNone(h["read_at"])
                self.assertEqual([t["state"] for t in h["transitions"]], ["REPORT_DELIVERED"])
                flags = h["facts"]["fact_flags"]
                self.assertTrue(flags["explicit_body_read"])
                self.assertFalse(flags["lead_explicit_body_read"])
                self.assertTrue(flags["subagent_explicit_body_read"])
                reads = h["facts"]["explicit_body_read"]
                self.assertEqual(len(reads), 1)
                self.assertEqual(reads[0]["actor_kind"], "native_subagent")
                self.assertEqual(reads[0]["actor_id"], "thr_child_sub_1")
                self.assertEqual(reads[0]["thread_id"], "thr_child_sub_1")
                self.assertEqual(reads[0]["turn_id"], "turn_child_1")
                self.assertEqual(reads[0]["call_id"], "call_child_read_1")
                self.assertEqual(reads[0]["read_scope"], "full")
                self.assertEqual(reads[0]["detail"]["parent_thread_id"], "thr_lead_p")

                # If Lead later explicitly reads the report, both reads are preserved with distinct actor attribution.
                nr.heartbeats = SimpleNamespace(observed=lambda *a, **k: None)
                lead_binding = p0_roots.require_binding(conn, rid, "thr_lead_p")
                with store.transaction(conn):
                    nr._read_artifact(
                        lead_binding,
                        {"ref": "gxa_rep_sub"},
                        thread_id="thr_lead_p",
                        turn_id="turn_lead_1",
                        call_id="call_lead_read_1",
                        pool_id="kimi",
                    )
                h2 = seat_routing.report_handoffs(conn, rid)[0]
                self.assertEqual(h2["handoff_state"], "LEAD_READ")
                self.assertTrue(h2["facts"]["fact_flags"]["lead_explicit_body_read"])
                self.assertTrue(h2["facts"]["fact_flags"]["subagent_explicit_body_read"])
                self.assertEqual(
                    [(r["actor_kind"], r["actor_id"]) for r in h2["facts"]["explicit_body_read"]],
                    [("native_subagent", "thr_child_sub_1"), ("lead", "thr_lead_p")],
                )
            finally:
                conn.close()

    def test_partial_page_read_vs_full_read_recorded_accurately(self):
        """Partial byte offset read, truncated page read, and full JSON read record exact read_scope & page_range."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paging.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_paging"
                with store.transaction(conn) as tx:
                    lead_tid, lead_ctx = _seed_base_run(
                        tx,
                        rid,
                        inputs_doc={"inputs": {"evidence_policy": "gx.evidence/6.2.4"}, "files": []},
                    )
                    # Large report (> 64 KB) so offset=0 triggers byte truncation
                    large_text = "Residue-analysis-segment-" * 3500
                    rep_sha, rep_bytes = _seed_module_report(
                        tx,
                        assets,
                        rid,
                        mid="mod_big",
                        branch_id="br_big",
                        report_ref="gxa_rep_big",
                        parent_tid=lead_tid,
                        parent_ctx=lead_ctx,
                        budget_ref="gxb_r2_1",
                        source_refs=[],
                        extra_findings_text=large_text,
                    )
                    self.assertGreater(rep_bytes, 65536)
                    small_sha, small_bytes = _seed_module_report(
                        tx, assets, rid, mid="mod_small", branch_id="br_small", report_ref="gxa_rep_small",
                        parent_tid=lead_tid, parent_ctx=lead_ctx, budget_ref="gxb_r2_1", source_refs=[],
                    )
                    tx.execute(
                        "INSERT INTO p0_roots("
                        "root_key,run_id,task_id,cwd,role,model,effort,brief,state,thread_id,provider,pool_id,seat_category"
                        ") VALUES('rk_pg',?,?,'/tmp/pg','planner','k3.1-pro','high','brief','bound','thr_lead_pg','kimi','kimi','run_lead')",
                        (rid, lead_tid),
                    )
                    tx.execute(
                        "INSERT INTO p0_root_artifact_reads(root_key,artifact_ref) VALUES('rk_pg','gxa_rep_big'),('rk_pg','gxa_rep_small')"
                    )

                nr = p0_roots.Roots.__new__(p0_roots.Roots)
                nr.conn = conn
                nr.run_id = rid
                nr.mode = SimpleNamespace(decision_root=lambda row: True)
                nr.terminal_products = None
                nr.active_turns = {"thr_lead_pg": "turn_pg_1"}
                nr._child_turns = {}
                nr._pool_for_row = lambda row: row.get("pool_id")
                binding = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id='thr_lead_pg'").fetchone())

                from gx_core.p0 import evidence_delivery, v623_exposure

                def delivered(call_id, args):
                    body = nr._read_artifact(binding, args)
                    request = dict(tool="gx_read_artifact", arguments=args, threadId=binding["thread_id"],
                                   turnId="turn_pg_1", callId=call_id)
                    with store.transaction(conn):
                        evidence_delivery.read_produced(conn, binding, request, body, "kimi")
                    item = dict(type="dynamicToolCall", tool=request["tool"], id=call_id, arguments=args,
                                status="completed", success=True,
                                contentItems=[dict(type="inputText", text=ids.canonical_json(body))])
                    v623_exposure.read_completed(conn, binding, request["turnId"], item, pool_id="kimi")
                    return body

                first = delivered("call_pg_0", {"ref": "gxa_rep_big", "offset": 0})
                self.assertTrue(first["truncated"])
                delivered("call_pg_1", {"ref": "gxa_rep_big", "offset": 1024})
                self.assertEqual(delivered("call_pg_ep", {"ref": "gxa_rep_big", "endpoint_offset": 0})["endpoint_offset"], 0)
                self.assertEqual(delivered("call_pg_default", {"ref": "gxa_rep_big"}), first)
                self.assertEqual(delivered("call_pg_full", {"ref": "gxa_rep_small"})["module_instance_id"], "mod_small")

                by_call = {r["call_id"]: r for h in seat_routing.report_handoffs(conn, rid)
                           for r in h["facts"]["explicit_body_read"]}
                self.assertEqual(len(by_call), 5)
                self.assertEqual(by_call["call_pg_default"]["read_scope"], "partial")
                self.assertEqual(by_call["call_pg_default"]["page_range"], by_call["call_pg_0"]["page_range"])
                self.assertEqual(by_call["call_pg_0"]["read_scope"], "partial")
                self.assertEqual(by_call["call_pg_0"]["page_range"]["offset"], 0)
                self.assertFalse(by_call["call_pg_0"]["page_range"]["eof"])
                self.assertEqual(by_call["call_pg_0"]["artifact_sha256"], rep_sha)

                self.assertEqual(by_call["call_pg_1"]["read_scope"], "partial")
                self.assertEqual(by_call["call_pg_1"]["page_range"]["offset"], 1024)

                self.assertEqual(by_call["call_pg_ep"]["read_scope"], "partial")
                self.assertEqual(by_call["call_pg_ep"]["page_range"]["endpoint_offset"], 0)
                self.assertEqual(by_call["call_pg_ep"]["artifact_sha256"], rep_sha)

                self.assertEqual(by_call["call_pg_full"]["read_scope"], "full")
                self.assertEqual(by_call["call_pg_full"]["page_range"]["offset"], 0)
                self.assertEqual(by_call["call_pg_full"]["page_range"]["bytes"], small_bytes)
                self.assertEqual(by_call["call_pg_full"]["artifact_sha256"], small_sha)
                self.assertTrue(by_call["call_pg_full"]["page_range"]["eof"])
            finally:
                conn.close()

    def test_duplicate_delivery_and_replay_deduplicated_cleanly(self):
        """Duplicate deliveries / re-deliveries and replayed facts produce zero duplicate rows."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dedup.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_dedup"
                with store.transaction(conn) as tx:
                    lead_tid, lead_ctx = _seed_base_run(
                        tx,
                        rid,
                        inputs_doc={"inputs": {"evidence_policy": "gx.evidence/6.2.4"}, "files": []},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_dec_d", "research_decision", "dec_d.json", {"mode": "amend"})
                    _seed_module_report(
                        tx,
                        assets,
                        rid,
                        mid="mod_dedup",
                        branch_id="br_dedup",
                        report_ref="gxa_rep_dedup",
                        parent_tid=lead_tid,
                        parent_ctx=lead_ctx,
                        budget_ref="gxb_r2_1",
                        source_refs=[],
                    )
                    # Duplicate summary deliveries (exact replay + retry with new event_ref on same turn/brief)
                    seat_routing.record_summary_delivered(
                        tx, rid, ["gxa_rep_dedup"],
                        task_id=lead_tid, thread_id="thr_d", turn_id="turn_1",
                        event_ref="ev_1", seat_pool="kimi", brief_sha256="sha_brief_1",
                    )
                    seat_routing.record_summary_delivered(
                        tx, rid, ["gxa_rep_dedup"],
                        task_id=lead_tid, thread_id="thr_d", turn_id="turn_1",
                        event_ref="ev_1", seat_pool="kimi", brief_sha256="sha_brief_1",
                    )
                    seat_routing.record_summary_delivered(
                        tx, rid, ["gxa_rep_dedup"],
                        task_id=lead_tid, thread_id="thr_d", turn_id="turn_1",
                        event_ref="ev_retry_2", seat_pool="kimi", brief_sha256="sha_brief_1",
                    )
                    # Duplicate read replay
                    for _ in range(2):
                        seat_routing.record_explicit_body_read(
                            tx, rid, "gxa_rep_dedup",
                            actor_kind="lead", actor_id="thr_d", thread_id="thr_d",
                            turn_id="turn_1", call_id="call_r1", read_scope="full",
                        )
                    # Duplicate citation replay
                    for _ in range(2):
                        seat_routing.record_decision_cited(
                            tx, rid, ["gxa_rep_dedup"],
                            decision_ref="gxa_dec_d", event_id=50, thread_id="thr_d", turn_id="turn_1",
                        )
                    # Duplicate action replay + a second distinct action
                    for _ in range(2):
                        seat_routing.record_action_materialized(
                            tx, rid, ["gxa_rep_dedup"],
                            decision_ref="gxa_dec_d", action_kind="job_admitted", action_ref="gxj_1",
                        )
                    seat_routing.record_action_materialized(
                        tx, rid, ["gxa_rep_dedup"],
                        decision_ref="gxa_dec_d", action_kind="branch_revision", action_ref="br_2",
                    )

                facts = seat_routing.report_handoffs(conn, rid)[0]["facts"]
                self.assertEqual(len(facts["summary_delivered"]), 1)
                self.assertEqual(len(facts["explicit_body_read"]), 1)
                self.assertEqual(len(facts["decision_cited"]), 1)
                self.assertEqual(len(facts["action_materialized"]), 2)
                self.assertEqual(
                    {a["action_kind"] for a in facts["action_materialized"]},
                    {"job_admitted", "branch_revision"},
                )
            finally:
                conn.close()

    def test_job_admission_rejects_stale_draft_and_writes_verification_receipt_on_match(self):
        """Job admission refuses stale draft TargetSpec/CandidateCohort/EvaluationCriteria and verifies exact match."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "admit_gate.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_admit_gate"
                with store.transaction(conn) as tx:
                    lead_tid, lead_ctx = _seed_base_run(
                        tx,
                        rid,
                        inputs_doc={"inputs": {"evidence_policy": "gx.evidence/6.2.4"}, "files": []},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_shared_pdb", "pdb", "shared.pdb.json", {"pdb": "2RE9"})
                    ts_draft_sha, ts_draft_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_draft", "json", "ts_draft.json",
                        {"schema": "gx.target_spec/2", "version": "draft", "forbidden_residues": []},
                    )
                    ts_final_sha, ts_final_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_final", "json", "ts_final.json",
                        {"schema": "gx.target_spec/2", "version": "final", "forbidden_residues": ["A:160", "A:206", "A:237"]},
                    )
                    coh_v1_sha, coh_v1_b = _put_json_artifact(
                        tx, assets, rid, "gxa_cohort_v1", "json", "coh_v1.json",
                        {"schema": "gx.candidate_cohort/2", "candidates": ["c1"]},
                    )
                    coh_v2_sha, coh_v2_b = _put_json_artifact(
                        tx, assets, rid, "gxa_cohort_v2", "json", "coh_v2.json",
                        {"schema": "gx.candidate_cohort/2", "candidates": ["c1", "c2"]},
                    )
                    eval_v1_sha, eval_v1_b = _put_json_artifact(
                        tx, assets, rid, "gxa_eval_v1", "json", "eval_v1.json",
                        {"schema": "gx.evaluation_criteria/1", "min_ipTM": 0.7},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_dec_init", "research_decision", "dec_init.json", {"mode": "amend"})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_adopt", "research_decision", "dec_adopt.json", {"mode": "amend"})

                    # Two reports sharing gxa_shared_pdb; only Report A produced gxa_ts_final.
                    _seed_module_report(
                        tx, assets, rid,
                        mid="mod_prep_A", branch_id="br_prep_A", report_ref="gxa_rep_A",
                        parent_tid=lead_tid, parent_ctx=lead_ctx, budget_ref="gxb_r2_1",
                        source_refs=["gxa_shared_pdb", "gxa_ts_final"],
                        produced_refs=["gxa_ts_final"],
                        published_event_id=10, wake_event_id=11,
                    )
                    _seed_module_report(
                        tx, assets, rid,
                        mid="mod_sib_B", branch_id="br_sib_B", report_ref="gxa_rep_B",
                        parent_tid=lead_tid, parent_ctx=lead_ctx, budget_ref="gxb_r2_1",
                        source_refs=["gxa_shared_pdb"],
                        produced_refs=[],
                        published_event_id=12, wake_event_id=13,
                    )

                    # 1) Before any governing adoption, admission succeeds with status='no_governing_adoption'.
                    pre_inputs = [{"role": "target_spec", "artifact_ref": "gxa_ts_draft", "sha256": ts_draft_sha, "bytes": ts_draft_b}]
                    l0, b0, r0, p0 = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="br_main", node_id="node_pre", job_id="gxj_pre",
                        decision_ref="gxa_dec_init", graph_version=1, inputs=pre_inputs,
                    )
                    execution_manifest.admit(tx, "gxj_pre", launch=l0, bundle=b0, inputs=pre_inputs, resources=r0, prepared=p0)
                    pre_manifest = execution_manifest.read_manifest(tx, "gxj_pre")
                    self.assertEqual(pre_manifest["admission"]["branch_version_verification"]["status"], "no_governing_adoption")

                    # 2) Adopt final versions for br_main and cite Report A.
                    seat_routing.record_lead_adopted(
                        tx, rid, ["gxa_rep_A", "gxa_shared_pdb"], decision_ref="gxa_dec_adopt", event_id=40
                    )
                    adopted = seat_routing.record_branch_adopted_versions(
                        tx,
                        rid,
                        branch_id="br_main",
                        decision_ref="gxa_dec_adopt",
                        event_id=40,
                        artifact_refs=["gxa_ts_final", "gxa_cohort_v2", "gxa_eval_v1"],
                    )
                    self.assertEqual(set(adopted.keys()), {"target_spec", "candidate_cohort", "evaluation_criteria"})

                # 3) Stale draft TargetSpec (even with generic role 'spec') MUST BE REFUSED.
                stale_inputs = [{"role": "spec", "artifact_ref": "gxa_ts_draft", "sha256": ts_draft_sha, "bytes": ts_draft_b}]
                with self.assertRaises(SchemaInvalid) as ctx_stale:
                    with store.transaction(conn) as tx:
                        ls, bs, rs, ps = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_main", node_id="node_stale", job_id="gxj_stale",
                            decision_ref="gxa_dec_adopt", graph_version=2, inputs=stale_inputs,
                        )
                        execution_manifest.admit(tx, "gxj_stale", launch=ls, bundle=bs, inputs=stale_inputs, resources=rs, prepared=ps)
                self.assertEqual(ctx_stale.exception.details["reason"], "branch_adopted_version_mismatch")
                self.assertEqual(ctx_stale.exception.details["role"], "target_spec")
                self.assertEqual(ctx_stale.exception.details["supplied_artifact_ref"], "gxa_ts_draft")
                self.assertEqual(ctx_stale.exception.details["expected_artifact_ref"], "gxa_ts_final")
                self.assertEqual(ctx_stale.exception.details["branch_id"], "br_main")
                self.assertEqual(ctx_stale.exception.details["governing_decision_ref"], "gxa_dec_adopt")
                self.assertIsNone(execution_manifest.read_manifest(conn, "gxj_stale", missing_ok=True))

                # 4) Stale CandidateCohort MUST BE REFUSED.
                stale_coh = [
                    {"role": "target_spec", "artifact_ref": "gxa_ts_final", "sha256": ts_final_sha, "bytes": ts_final_b},
                    {"role": "input", "artifact_ref": "gxa_cohort_v1", "sha256": coh_v1_sha, "bytes": coh_v1_b},
                ]
                with self.assertRaises(SchemaInvalid) as ctx_coh:
                    with store.transaction(conn) as tx:
                        lc, bc, rc, pc = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_main", node_id="node_stale_coh", job_id="gxj_stale_coh",
                            decision_ref="gxa_dec_adopt", graph_version=2, inputs=stale_coh,
                        )
                        execution_manifest.admit(tx, "gxj_stale_coh", launch=lc, bundle=bc, inputs=stale_coh, resources=rc, prepared=pc)
                self.assertEqual(ctx_coh.exception.details["reason"], "branch_adopted_version_mismatch")
                self.assertEqual(ctx_coh.exception.details["role"], "candidate_cohort")

                # 5) Tampered sha256 on matching artifact_ref MUST BE REFUSED.
                tampered_inputs = [{"role": "target_spec", "artifact_ref": "gxa_ts_final", "sha256": "0" * 64, "bytes": ts_final_b}]
                with self.assertRaises(SchemaInvalid) as ctx_sha:
                    with store.transaction(conn) as tx:
                        lt, bt, rt, pt = _insert_job_and_graph_node(
                            tx, assets, rid, branch_id="br_main", node_id="node_tamp", job_id="gxj_tamp",
                            decision_ref="gxa_dec_adopt", graph_version=2, inputs=tampered_inputs,
                        )
                        execution_manifest.admit(tx, "gxj_tamp", launch=lt, bundle=bt, inputs=tampered_inputs, resources=rt, prepared=pt)
                self.assertEqual(ctx_sha.exception.details["reason"], "branch_adopted_version_mismatch")

                # 6) Matching adopted versions SUCCEED, write branch_version_verification receipt,
                #    and record job_admitted action ONLY on Report A (never sibling Report B).
                good_inputs = [
                    {"role": "target_spec", "artifact_ref": "gxa_ts_final", "sha256": ts_final_sha, "bytes": ts_final_b},
                    {"role": "candidate_cohort", "artifact_ref": "gxa_cohort_v2", "sha256": coh_v2_sha, "bytes": coh_v2_b},
                    {"role": "evaluation_criteria", "artifact_ref": "gxa_eval_v1", "sha256": eval_v1_sha, "bytes": eval_v1_b},
                ]
                with store.transaction(conn) as tx:
                    lg, bg, rg, pg = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="br_main", node_id="node_good", job_id="gxj_good",
                        decision_ref="gxa_dec_adopt", graph_version=2, inputs=good_inputs,
                    )
                    execution_manifest.admit(tx, "gxj_good", launch=lg, bundle=bg, inputs=good_inputs, resources=rg, prepared=pg)

                m_good = execution_manifest.read_manifest(conn, "gxj_good")
                bvv = m_good["admission"]["branch_version_verification"]
                self.assertEqual(bvv["status"], "verified")
                self.assertEqual(bvv["branch_id"], "br_main")
                self.assertEqual(bvv["governing_decision_ref"], "gxa_dec_adopt")
                self.assertEqual({c["role"] for c in bvv["checked_roles"]}, {"target_spec", "candidate_cohort", "evaluation_criteria"})
                self.assertTrue(all(c["status"] == "verified" for c in bvv["checked_roles"]))

                handoffs = {h["report_ref"]: h for h in seat_routing.report_handoffs(conn, rid)}
                self.assertTrue(handoffs["gxa_rep_A"]["facts"]["fact_flags"]["action_materialized"])
                self.assertEqual(
                    [(a["action_kind"], a["action_ref"]) for a in handoffs["gxa_rep_A"]["facts"]["action_materialized"]],
                    [("job_admitted", "gxj_good")],
                )
                self.assertFalse(handoffs["gxa_rep_B"]["facts"]["fact_flags"]["action_materialized"])
            finally:
                conn.close()

    def test_parallel_branches_concurrent_distinct_target_specs_and_run_fallback(self):
        """Two parallel branches holding distinct adopted TargetSpecs admit concurrently without interference."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "parallel_branches.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_parallel_br"
                with store.transaction(conn) as tx:
                    _seed_base_run(tx, rid)
                    ts_run_sha, ts_run_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_run", "gx_target_spec", "ts_run.json",
                        {"schema": "gx.target_spec/1", "branch": "run_default"},
                    )
                    ts_a_sha, ts_a_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_A", "gx_target_spec", "ts_A.json",
                        {"schema": "gx.target_spec/2", "branch": "branch_A", "epitope": "distal_groove"},
                    )
                    ts_b_sha, ts_b_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_B", "gx_target_spec", "ts_B.json",
                        {"schema": "gx.target_spec/2", "branch": "branch_B", "epitope": "cleft_loop"},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_dec_run", "research_decision", "dec_run.json", {})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_A", "research_decision", "dec_A.json", {})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_B", "research_decision", "dec_B.json", {})

                    # Run-level baseline + distinct branch-level overrides (including 'branch:' prefix normalization).
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="run", decision_ref="gxa_dec_run", event_id=10, artifact_refs=["gxa_ts_run"]
                    )
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="branch:branch_A", decision_ref="gxa_dec_A", event_id=11, artifact_refs=["gxa_ts_A"]
                    )
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="branch_B", decision_ref="gxa_dec_B", event_id=12, artifact_refs=["gxa_ts_B"]
                    )

                    # Concurrent / interleaved admission on branch_A (ts_A), branch_B (ts_B), and branch_C (inherits run -> ts_run).
                    inp_a = [{"role": "target_spec", "artifact_ref": "gxa_ts_A", "sha256": ts_a_sha, "bytes": ts_a_b}]
                    inp_b = [{"role": "target_spec", "artifact_ref": "gxa_ts_B", "sha256": ts_b_sha, "bytes": ts_b_b}]
                    inp_c = [{"role": "target_spec", "artifact_ref": "gxa_ts_run", "sha256": ts_run_sha, "bytes": ts_run_b}]

                    la, ba, ra, pa = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="branch_A", node_id="n_A", job_id="gxj_A",
                        decision_ref="gxa_dec_A", graph_version=1, inputs=inp_a,
                    )
                    lb, bb, rb, pb = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="branch_B", node_id="n_B", job_id="gxj_B",
                        decision_ref="gxa_dec_B", graph_version=1, inputs=inp_b,
                    )
                    lc, bc, rc, pc = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="branch_C", node_id="n_C", job_id="gxj_C",
                        decision_ref="gxa_dec_run", graph_version=1, inputs=inp_c,
                    )
                    execution_manifest.admit(tx, "gxj_A", launch=la, bundle=ba, inputs=inp_a, resources=ra, prepared=pa)
                    execution_manifest.admit(tx, "gxj_B", launch=lb, bundle=bb, inputs=inp_b, resources=rb, prepared=pb)
                    execution_manifest.admit(tx, "gxj_C", launch=lc, bundle=bc, inputs=inp_c, resources=rc, prepared=pc)

                ma = execution_manifest.read_manifest(conn, "gxj_A")["admission"]["branch_version_verification"]
                mb = execution_manifest.read_manifest(conn, "gxj_B")["admission"]["branch_version_verification"]
                mc = execution_manifest.read_manifest(conn, "gxj_C")["admission"]["branch_version_verification"]
                self.assertEqual((ma["status"], ma["branch_id"], ma["governing_decision_ref"]), ("verified", "branch_A", "gxa_dec_A"))
                self.assertEqual((mb["status"], mb["branch_id"], mb["governing_decision_ref"]), ("verified", "branch_B", "gxa_dec_B"))
                self.assertEqual((mc["status"], mc["branch_id"], mc["governing_decision_ref"]), ("verified", "branch_C", "gxa_dec_run"))
                self.assertEqual(mc["checked_roles"][0]["adopted_scope"], "run")

                # Cross-branch mismatches are refused for both A<-B and B<-A and C<-A.
                for target_br, bad_inp, expected_ref in (
                    ("branch_A", inp_b, "gxa_ts_A"),
                    ("branch_B", inp_a, "gxa_ts_B"),
                    ("branch_C", inp_a, "gxa_ts_run"),
                ):
                    with self.assertRaises(SchemaInvalid) as exc_ctx:
                        with store.transaction(conn) as tx:
                            lx, bx, rx, px = _insert_job_and_graph_node(
                                tx, assets, rid, branch_id=target_br, node_id=f"n_bad_{target_br}", job_id=f"gxj_bad_{target_br}",
                                decision_ref="gxa_dec_run", graph_version=2, inputs=bad_inp,
                            )
                            execution_manifest.admit(tx, f"gxj_bad_{target_br}", launch=lx, bundle=bx, inputs=bad_inp, resources=rx, prepared=px)
                    self.assertEqual(exc_ctx.exception.details["reason"], "branch_adopted_version_mismatch")
                    self.assertEqual(exc_ctx.exception.details["expected_artifact_ref"], expected_ref)
            finally:
                conn.close()

    def test_in_flight_job_retains_frozen_admission_across_revision_and_restart(self):
        """Already-admitted in-flight job retains frozen admission version after later revisions & restart/recovery."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "inflight_restart.db"
            conn = store.open_store(db_path)
            rid = "gxr_inflight_rev"
            try:
                assets = ArtifactService(conn)
                with store.transaction(conn) as tx:
                    _seed_base_run(tx, rid)
                    ts_v1_sha, ts_v1_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_v1", "gx_target_spec", "ts_v1.json",
                        {"schema": "gx.target_spec/2", "rev": 1},
                    )
                    ts_v2_sha, ts_v2_b = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_v2", "gx_target_spec", "ts_v2.json",
                        {"schema": "gx.target_spec/2", "rev": 2},
                    )
                    ts_other_sha, _ = _put_json_artifact(
                        tx, assets, rid, "gxa_ts_other", "gx_target_spec", "ts_other.json",
                        {"schema": "gx.target_spec/2", "rev": "other"},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_dec_v1", "research_decision", "dec_v1.json", {})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_other", "research_decision", "dec_other.json", {})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_v2", "research_decision", "dec_v2.json", {})

                    # Adopt ts_v1 on branch_A and admit in-flight job_1.
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="branch_A", decision_ref="gxa_dec_v1", event_id=10, artifact_refs=["gxa_ts_v1"]
                    )
                    inp_v1 = [{"role": "target_spec", "artifact_ref": "gxa_ts_v1", "sha256": ts_v1_sha, "bytes": ts_v1_b}]
                    l1, b1, r1, p1 = _insert_job_and_graph_node(
                        tx, assets, rid, branch_id="branch_A", node_id="n_inflight", job_id="gxj_inflight",
                        decision_ref="gxa_dec_v1", graph_version=1, inputs=inp_v1,
                    )
                    execution_manifest.admit(tx, "gxj_inflight", launch=l1, bundle=b1, inputs=inp_v1, resources=r1, prepared=p1)
                    orig_hash = execution_manifest.read_manifest(tx, "gxj_inflight")["admission_hash"]

                    # Another branch adopts ts_other, AND branch_A later revises its own adopted TargetSpec to ts_v2!
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="branch_B", decision_ref="gxa_dec_other", event_id=20, artifact_refs=["gxa_ts_other"]
                    )
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="branch_A", decision_ref="gxa_dec_v2", event_id=30, artifact_refs=["gxa_ts_v2"]
                    )
                    # Out-of-order older event_id=15 MUST NOT roll back event_id=30!
                    seat_routing.record_branch_adopted_versions(
                        tx, rid, branch_id="branch_A", decision_ref="gxa_dec_v1", event_id=15, artifact_refs=["gxa_ts_v1"]
                    )
            finally:
                conn.close()

            # Simulate cold restart / store recovery!
            reopened = store.open_store(db_path)
            try:
                # 1) Already-admitted in-flight job retains its frozen admission_json (ts_v1) and launches/completes cleanly.
                prepared_adm = execution_manifest.prepare_launch(reopened, "gxj_inflight")
                self.assertIsNotNone(prepared_adm)
                execution_manifest.check_launch(reopened, "gxj_inflight", prepared_adm)
                manifest_after = execution_manifest.read_manifest(reopened, "gxj_inflight")
                self.assertEqual(manifest_after["admission_hash"], orig_hash)
                self.assertEqual(manifest_after["admission"]["inputs"][0]["artifact_ref"], "gxa_ts_v1")
                self.assertEqual(
                    manifest_after["admission"]["branch_version_verification"]["checked_roles"][0]["artifact_ref"],
                    "gxa_ts_v1",
                )
                self.assertEqual(
                    manifest_after["admission"]["branch_version_verification"]["governing_decision_ref"],
                    "gxa_dec_v1",
                )
                with store.transaction(reopened) as tx:
                    tx.execute("UPDATE jobs SET status='SUCCEEDED', exit_code=0, finished_at='2026-11-29T00:05:00Z' WHERE job_id='gxj_inflight'")
                    execution_manifest.complete(tx, "gxj_inflight")
                completed = execution_manifest.read_manifest(reopened, "gxj_inflight")
                self.assertEqual(completed["completion"]["admission_sha256"], orig_hash)
                self.assertEqual(completed["completion"]["status"], "SUCCEEDED")

                # 2) Current branch_A adopted version is ts_v2 (out-of-order event 15 was ignored).
                adopted_now = seat_routing.adopted_branch_versions(reopened, rid, "branch_A")
                self.assertEqual(adopted_now["target_spec"]["artifact_ref"], "gxa_ts_v2")
                self.assertEqual(adopted_now["target_spec"]["event_id"], 30)

                # 3) A NEW job on branch_A trying to bind old ts_v1 is REFUSED, while ts_v2 is ADMITTED.
                assets2 = ArtifactService(reopened)
                with self.assertRaises(SchemaInvalid) as ctx_old:
                    with store.transaction(reopened) as tx:
                        l_old, b_old, r_old, p_old = _insert_job_and_graph_node(
                            tx, assets2, rid, branch_id="branch_A", node_id="n_new_stale", job_id="gxj_new_stale",
                            decision_ref="gxa_dec_v2", graph_version=2, inputs=inp_v1,
                        )
                        execution_manifest.admit(tx, "gxj_new_stale", launch=l_old, bundle=b_old, inputs=inp_v1, resources=r_old, prepared=p_old)
                self.assertEqual(ctx_old.exception.details["reason"], "branch_adopted_version_mismatch")
                self.assertEqual(ctx_old.exception.details["expected_artifact_ref"], "gxa_ts_v2")

                inp_v2 = [{"role": "target_spec", "artifact_ref": "gxa_ts_v2", "sha256": ts_v2_sha, "bytes": ts_v2_b}]
                with store.transaction(reopened) as tx:
                    l_new, b_new, r_new, p_new = _insert_job_and_graph_node(
                        tx, assets2, rid, branch_id="branch_A", node_id="n_new_v2", job_id="gxj_new_v2",
                        decision_ref="gxa_dec_v2", graph_version=2, inputs=inp_v2,
                    )
                    execution_manifest.admit(tx, "gxj_new_v2", launch=l_new, bundle=b_new, inputs=inp_v2, resources=r_new, prepared=p_new)
                m_v2 = execution_manifest.read_manifest(reopened, "gxj_new_v2")
                self.assertEqual(m_v2["admission"]["branch_version_verification"]["status"], "verified")
                self.assertEqual(m_v2["admission"]["branch_version_verification"]["governing_decision_ref"], "gxa_dec_v2")
            finally:
                reopened.close()

    def test_v6_decisions_hook_records_citation_materialized_actions_and_branch_versions(self):
        """End-to-end check of v6_decisions._record_decision_handoffs_and_versions across multi-branch ops."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dec_hook.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_dec_hook"
                with store.transaction(conn) as tx:
                    lead_tid, lead_ctx = _seed_base_run(
                        tx,
                        rid,
                        inputs_doc={"inputs": {"evidence_policy": "gx.evidence/6.2.4"}, "files": []},
                    )
                    _put_json_artifact(tx, assets, rid, "gxa_shared_lit", "literature", "lit.json", {"id": "shared"})
                    _put_json_artifact(tx, assets, rid, "gxa_ts_br1", "gx_target_spec", "ts1.json", {"schema": "gx.target_spec/1", "b": 1})
                    _put_json_artifact(tx, assets, rid, "gxa_ts_br2", "gx_target_spec", "ts2.json", {"schema": "gx.target_spec/2", "b": 2})
                    _put_json_artifact(tx, assets, rid, "gxa_dec_h", "research_decision", "dec_h.json", {})
                    _seed_module_report(
                        tx, assets, rid,
                        mid="mod_h1", branch_id="br_m1", report_ref="gxa_rep_h1",
                        parent_tid=lead_tid, parent_ctx=lead_ctx, budget_ref="gxb_r2_1",
                        source_refs=["gxa_shared_lit", "gxa_ts_br1"], produced_refs=["gxa_ts_br1"],
                        published_event_id=10, wake_event_id=11,
                    )
                    _seed_module_report(
                        tx, assets, rid,
                        mid="mod_h2", branch_id="br_m2", report_ref="gxa_rep_h2",
                        parent_tid=lead_tid, parent_ctx=lead_ctx, budget_ref="gxb_r2_1",
                        source_refs=["gxa_shared_lit"], produced_refs=[],
                        published_event_id=12, wake_event_id=13,
                    )
                    fake_plan = SimpleNamespace(
                        thread_id="thr_lead_h",
                        turn_id="turn_h1",
                        call_id="call_h1",
                        resolved_ops=[
                            {"spec": {"op": "open_branch", "branch": "br_1"}},
                            {"spec": {"op": "add_node", "branch": "br_1", "node": "n_1", "capability": "test-cap@1", "inputs": ["gxa_ts_br1"]}},
                            {"spec": {"op": "open_branch", "branch": "br_2"}},
                            {"spec": {"op": "add_node", "branch": "br_2", "node": "n_2", "capability": "test-cap@1", "inputs": ["gxa_ts_br2"]}},
                            {"spec": {"op": "stop_branch", "branch": "br_old", "reason": "superseded"}},
                        ],
                    )
                    v6_decisions._record_decision_handoffs_and_versions(
                        tx,
                        run_id=rid,
                        task={"task_id": lead_tid, "scope": "run"},
                        module=None,
                        plan=fake_plan,
                        decision={
                            "mode": "amend",
                            "evidence_refs": ["gxa_rep_h1", "gxa_shared_lit"],
                            "rationale": "Split routes",
                            "adopt_governing_versions": [
                                {"role": "target_spec", "artifact_ref": "gxa_ts_br1", "branch": "br_1"},
                                {"role": "target_spec", "artifact_ref": "gxa_ts_br2", "branch": "br_2"},
                            ],
                        },
                        decision_ref="gxa_dec_h",
                        event_id=60,
                        claims=[],
                    )

                # Separate branch versions recorded without cross-branch interference.
                self.assertEqual(seat_routing.adopted_branch_versions(conn, rid, "br_1")["target_spec"]["artifact_ref"], "gxa_ts_br1")
                self.assertEqual(seat_routing.adopted_branch_versions(conn, rid, "br_2")["target_spec"]["artifact_ref"], "gxa_ts_br2")

                # Report h1 got decision_cited + materialized actions (branch_revision, decision_stop), NO backfilled read;
                # Report h2 got ZERO pollution!
                handoffs = {h["report_ref"]: h for h in seat_routing.report_handoffs(conn, rid)}
                f1 = handoffs["gxa_rep_h1"]["facts"]
                f2 = handoffs["gxa_rep_h2"]["facts"]
                self.assertTrue(f1["fact_flags"]["decision_cited"])
                self.assertTrue(f1["fact_flags"]["action_materialized"])
                self.assertFalse(f1["fact_flags"]["explicit_body_read"])
                self.assertIn("branch_revision", {a["action_kind"] for a in f1["action_materialized"]})
                self.assertIn("decision_stop", {a["action_kind"] for a in f1["action_materialized"]})

                self.assertEqual(handoffs["gxa_rep_h2"]["handoff_state"], "REPORT_DELIVERED")
                self.assertFalse(f2["fact_flags"]["decision_cited"])
                self.assertFalse(f2["fact_flags"]["action_materialized"])
                self.assertFalse(f2["fact_flags"]["explicit_body_read"])
            finally:
                conn.close()


class NonMetricIdentifierWhitelistTests(unittest.TestCase):
    """Verify expanded non-metric identifier whitelist while strictly blocking ungrounded scientific numbers."""

    def test_non_metric_identifiers_allowed_without_relaxing_scientific_numbers(self):
        from gx_core.errors import SchemaInvalid
        from gx_core.p0 import v621_metrics

        registered_methods = {
            "macrocycle-boltzgen-generate@2",
            "org.gx.macrocycle-cofold-eval@1.1.0",
        }
        allowed_prose = [
            "Candidate boltzgen-001 and boltz2-000 were evaluated in Stage 1 and Stage-2 using Boltz-2.",
            "Invoked macrocycle-boltzgen-generate@2 and org.gx.macrocycle-cofold-eval@1.1.0 under gx.candidate_cohort/2.",
            "Target IsPETase (UniProt A0A0K8P6T7, PDB 6EQE.cif): hotspots A:285-290 (R285-S290), forbidden SER160, ASP206, HIS237 (A:160).",
            "Artifact gxa_01m8mzh1344wvgc0xw from job gxj_01m8mzesd39ry3awdr audited at Gate 11 in Round 1 on 2026-11-30.",
            "Dual-pool routing used k3.1-pro and gpt-6.2-astra for model_0 (cand_001, v1.1.0, Attempt 2, Repair 2).",
            "Archive 2RE9 from 2007, named record-2.cif.",
            "The PDB entry 2E19 was deposited in 2007.",
        ]
        for text in allowed_prose:
            with self.subTest(allowed=text):
                self.assertEqual(v621_metrics._render(text, [], methods=registered_methods), text)

        rejected_prose = [
            "Shortlist deposited-chain-geometry@99.",
            "Clearance was 3.06 Å from the catalytic triad.",
            "Complex binder pose RMSD reached 32.77 Å.",
            "Predicted ipTM was 0.688 with 0/6 hotspot hits.",
            "Measured 2E19 residues.",
            "Coverage from 2007 residues.",
            "Result: 149/164.",
            "The measured ratio is 2007/2024.",
            "For 101–120 at 2RE9: observed angle shifted.",
            "Computed rmsd-2 and delta-3 with score-1.",
            "Observed clearance-4 below threshold.",
            "Shifted X-3 Å away from patch.",
        ]
        for text in rejected_prose:
            with self.subTest(rejected=text):
                with self.assertRaises(SchemaInvalid):
                    v621_metrics._render(text, [], methods=registered_methods)


class GenericSubagentRejectionEscalationTests(unittest.TestCase):
    """Verify ANY delegated subagent hitting repeated structural rejections escalates to Lead / main agent."""

    def test_repeated_rejections_across_categories_escalate_to_lead_and_partial_handoff(self):
        from gx_core.p0 import v62_lead, v62_reports
        from gx_core.p0 import terminal_products as tp

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "escalate.db"
            conn = store.open_store(db_path)
            try:
                assets = ArtifactService(conn)
                rid = "gxr_escalate"
                with store.transaction(conn) as tx:
                    lead_tid, lead_ctx = _seed_base_run(
                        tx,
                        rid,
                        inputs_doc={"inputs": {"evidence_policy": "gx.evidence/6.2.4"}, "files": []},
                    )
                    _put_json_artifact(
                        tx, assets, rid, "gxa_sub_out1", "gx_candidate_cohort", "cohort.json", {"ok": True}
                    )
                    out_ref = "gxa_sub_out1"
                    _put_json_artifact(
                        tx, assets, rid, "gxa_dec_sub", "research_decision", "dec_sub.json", {"mode": "amend"}
                    )
                    tx.execute(
                        "INSERT INTO v6_graph_versions(run_id,version,sha256,parent_sha,graph_json,decision_ref) "
                        "VALUES(?,1,'sha_gv1',NULL,'{}','gxa_dec_sub')",
                        (rid,),
                    )
                    for idx, (mid, branch_id, tid, category) in enumerate(
                        [
                            ("mod_rep_esc", "br_rep_esc", "gxt_sub_rep", "module_report_structure"),
                            ("mod_prod_esc", "br_prod_esc", "gxt_sub_prod", "product_structure"),
                        ],
                        start=1,
                    ):
                        bref = "gxb_r2_1"
                        tx.execute(
                            "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) "
                            "VALUES(?,?,'gxa_dec_sub','{}','OPEN')",
                            (branch_id, rid),
                        )
                        tx.execute(
                            "INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                            "VALUES(?,?,?,?,'ad_hoc','1',1,1,'focus','delivery','OPEN',?,?,?,?,'{}','{\"tools\":[\"gx_submit_module_report\"]}',?,'{}','{}','[]')",
                            (mid, rid, f"module:{mid}", branch_id, lead_tid, lead_ctx, f"open-{mid}", f"req_{mid}", bref),
                        )
                        tx.execute(
                            "INSERT INTO tasks(task_id,run_id,kind,role,status,attempt,max_attempts,created_at,updated_at) "
                            "VALUES(?,?,'decide_revision','executor','BLOCKED',3,3,'2026-11-30T00:00:00Z','2026-11-30T00:00:00Z')",
                            (tid, rid),
                        )
                        tx.execute(
                            "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,base_json,visible_refs_json,event_key) "
                            "VALUES(?,?,?,?,1,'{}','[]',?)",
                            (tid, rid, f"module:{mid}", lead_ctx, f"evk_{mid}"),
                        )
                        tx.execute(
                            "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) "
                            "VALUES(?,?,?,1,'gxa_dec_sub','{}',?,'SUCCEEDED',NULL,?,?)",
                            (f"node_{idx}", rid, branch_id, f"op_{idx}", out_ref, f"ex_{idx}"),
                        )
                        thr = f"thr_{mid}"
                        tx.execute(
                            "INSERT INTO p0_roots(root_key,run_id,task_id,attempt,cwd,role,model,effort,brief,state,thread_id,provider,pool_id,seat_category) "
                            "VALUES(?,?,?,3,?,'executor','k3.1-pro','max','brief','bound',?,'kimi','kimi','compute_design')",
                            (f"rk_{mid}", rid, tid, f"/tmp/sub/{mid}", thr),
                        )
                        tx.execute(
                            "INSERT INTO p0_root_terminals(thread_id,turn_id,call_id,reason,recorded_at) "
                            "VALUES(?,'turn_1','call_2','GX_REPAIR_LIMIT','2026-11-30T00:01:00Z')",
                            (thr,),
                        )
                        for fail_n in (1, 2):
                            resp = {
                                "error": f"Schema error {fail_n} on {category}",
                                "code": "SCHEMA_INVALID",
                                "category": category,
                                "pointer": "/findings/0/text" if category == "module_report_structure" else "/ops/0",
                                "failure_count": fail_n,
                                "max_failures": 2,
                                "terminal": fail_n == 2,
                                **({"task_status": "BLOCKED"} if fail_n == 2 else {}),
                            }
                            tx.execute(
                                "INSERT INTO p0_product_repairs(thread_id,call_id,turn_id,request_sha,category,contract_digest,response_json,recorded_at) "
                                "VALUES(?,?,'turn_1',?,?,'dig',?,'2026-11-30T00:01:00Z')",
                                (thr, f"call_{fail_n}", f"sha_{mid}_{fail_n}", category, json.dumps(resp)),
                            )

                # 1) exhausted_report_repairs fires for BOTH module_report_structure and product_structure
                t_rep = dict(conn.execute("SELECT * FROM tasks WHERE task_id='gxt_sub_rep'").fetchone())
                t_prod = dict(conn.execute("SELECT * FROM tasks WHERE task_id='gxt_sub_prod'").fetchone())
                r_rep = v62_reports.exhausted_report_repairs(conn, t_rep)
                r_prod = v62_reports.exhausted_report_repairs(conn, t_prod)
                self.assertIn("report", (r_rep or "").lower())
                self.assertIn("product_structure", (r_prod or "").lower())

                # 2) subagent_rejection_escalations exposes BOTH modules to Lead & main agent
                escalations = v62_reports.subagent_rejection_escalations(conn, rid)
                self.assertEqual(len(escalations), 2)
                by_mid = {e["module_instance_id"]: e for e in escalations}
                self.assertEqual(by_mid["mod_rep_esc"]["categories"], ["module_report_structure"])
                self.assertEqual(by_mid["mod_prod_esc"]["categories"], ["product_structure"])
                self.assertEqual(by_mid["mod_prod_esc"]["completed_result_refs"], [out_ref])
                self.assertEqual(by_mid["mod_prod_esc"]["escalated_to"], "run_lead")

                # 3) _early_reason wakes Lead even when wake_json is empty if rejection_escalation is present
                mod_prod = dict(conn.execute("SELECT * FROM v62_modules WHERE module_instance_id='mod_prod_esc'").fetchone())
                wake_reason = v62_reports._early_reason(
                    mod_prod,
                    {"status": "PARTIAL", "findings": [], "gaps": [], "partial_handoff": {"rejection_escalation": {"escalated_to": "run_lead"}}},
                )
                self.assertEqual(wake_reason, "subagent_rejection_escalation")

                # 4) Lead brief receives subagent_rejection_escalations cleanly
                brief = {"run_id": rid, "scope": "run", "evidence_refs": []}
                v62_lead.attach_reports(conn, brief, cursor=100, policy={"report_bytes": 4096, "brief_bytes": 16384})
                self.assertIn("subagent_rejection_escalations", brief)
                self.assertEqual(len(brief["subagent_rejection_escalations"]), 2)
                self.assertIsNotNone(tp.TerminalProducts)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
