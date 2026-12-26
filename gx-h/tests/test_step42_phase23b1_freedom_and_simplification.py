"""Phase 23B-1 acceptance tests: general platform object/plugin/artifact freedom,
over-defense deletions, catalog object-type discovery, derived handoff decoupling,
verified_jobs slimming, cross-module explicit handoff, and Meter + Literature dual closed loops.
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from gx_core import budgets
from gx_core.artifacts import ArtifactService
from gx_core.artifacts.service import authorized_object_type_records
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.jobs.service import JobService
from gx_core.native_release import native_state
from gx_core.p0 import (
    capability_views,
    claim_feedback,
    derived_handoff,
    harness_policy,
    manifest as p0_manifest,
    object_discovery,
    prerequisites,
    python_transform,
    research_handoff,
    schema,
    successor,
    v62_catalog,
    v62_modules,
    v62_native,
    v62_sources,
    v6_goal,
    v6_jobs,
    v6_method_context,
    v6_native,
)
from gx_core.persistence import records, store
from gx_core.plugins import goal as plugin_goal
from tests.scripted_read_transport import ConfirmedCloseStudy
from tests.test_v62_outputs import start_series_goal


class Phase23B1FreedomAndSimplificationTests(unittest.TestCase):
    def test_01_prerequisites_no_prose_false_positive_and_no_retry_lock(self):
        """Item 1: prose 'cost structure CSV' is never falsely rejected as coordinates;
        explicit declared object_type/media_type enforces cleanly without domain role lists;
        legacy blocked=1 rows never lock decisions.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with native_state(root / "state"), closing(store.open_store(root / "state/gx.db")) as conn:
                with store.transaction(conn):
                    rid = records.create_run(conn, objective="Prereq check", project_ref="p23b1", actor="pi")
                assets = ArtifactService(conn)
                csv_ref = assets.publish_bytes(
                    namespace=rid,
                    rel_path="inputs/costs.csv",
                    kind="operator_input",
                    media_type="text/csv",
                    data=b"item,usd\ncompute,12.5\nstorage,3.2\n",
                    run_id=rid,
                    actor="pi",
                    provenance={},
                ).artifact_ref
                typed_ts_ref = assets.publish_bytes(
                    namespace=rid,
                    rel_path="inputs/ts.json",
                    kind="job_output",
                    media_type="application/json",
                    data=b'{"schema":"meter.ts/1","rows":[]}',
                    run_id=rid,
                    actor="pi",
                    provenance={"object_type": "meter.time_series/1"},
                ).artifact_ref
                wrong_ot_ref = assets.publish_bytes(
                    namespace=rid,
                    rel_path="inputs/spec.json",
                    kind="job_output",
                    media_type="application/json",
                    data=b'{"schema":"meter.spec/1"}',
                    run_id=rid,
                    actor="pi",
                    provenance={"object_type": "meter.spec/1"},
                ).artifact_ref

                # 1) Prose "cost structure CSV" (no declared media_type/object_type) MUST NOT falsely reject CSV!
                cost_method = {
                    "capability_id": "cost-summary",
                    "version": "1",
                    "entry": {"argv_template": ["python3", "run.py", "--in", "{in.table}"]},
                    "inputs": [{"role": "table", "required": True}],
                    "parameters": [],
                    "method_card": {},
                    "input_roles": {"table": {"accepts": "Monthly cost structure CSV table"}},
                }
                prerequisites.validate_port_contracts(conn, rid, "cost-summary@1", cost_method, ["table"], [csv_ref], {})
                bound, _ = v6_jobs.bind_inputs(conn, rid, "cost-summary@1", {"manifest": cost_method}, [csv_ref], {}, writable=False)
                self.assertEqual(bound, {"table": csv_ref})

                # 2) Declared object_type overrides heuristics completely (zero domain role checks) and catches wrong type
                typed_method = {
                    "capability_id": "ts-check",
                    "version": "1",
                    "entry": {"argv_template": ["python3", "run.py", "--ts", "{in.structure}"]},
                    "inputs": [{"role": "structure", "required": True}],
                    "parameters": [],
                    "method_card": {},
                    "applicable_domain": {
                        "gx.method_contract/1": {
                            "input_slots": {"structure": {"object_type": "meter.time_series/1"}},
                        }
                    },
                }
                prof = prerequisites._contract_profile(typed_method, "structure")
                self.assertEqual(prof["declared_object_type"], "meter.time_series/1")
                self.assertFalse(prof["expects_structure"])
                prerequisites.validate_port_contracts(conn, rid, "ts-check@1", typed_method, ["structure"], [typed_ts_ref], {})
                with self.assertRaises(SchemaInvalid) as bad_ot:
                    prerequisites.validate_port_contracts(conn, rid, "ts-check@1", typed_method, ["structure"], [wrong_ot_ref], {})
                self.assertEqual(bad_ot.exception.details.get("reason"), "input_contract_mismatch")

                # 2b) Multi-format media_type declaration (text/csv + application/json) accepts CSV & rejects non-declared media
                multi_fmt_method = {
                    "capability_id": "multi-fmt",
                    "version": "1",
                    "entry": {"argv_template": ["python3", "run.py", "--in", "{in.table}"]},
                    "inputs": [{"role": "table", "required": True}],
                    "parameters": [],
                    "method_card": {},
                    "input_roles": {"table": {"media_types": ["text/csv", "application/json"]}},
                }
                prerequisites.validate_port_contracts(conn, rid, "multi-fmt@1", multi_fmt_method, ["table"], [csv_ref], {})
                prerequisites.validate_port_contracts(conn, rid, "multi-fmt@1", multi_fmt_method, ["table"], [typed_ts_ref], {})
                bad_json_ref = assets.publish_bytes(
                    namespace=rid, rel_path="inputs/bad.json", kind="operator_input",
                    media_type="application/json", data=b"{not valid json", run_id=rid, actor="pi",
                ).artifact_ref
                with self.assertRaises(SchemaInvalid):
                    prerequisites.validate_port_contracts(conn, rid, "multi-fmt@1", multi_fmt_method, ["table"], [bad_json_ref], {})

                # 3) check_existing_block is a no-op (never locks on pre-existing blocked=1 rows)
                self.assertIsNone(
                    prerequisites.check_existing_block(
                        conn, run_id=rid, task={}, goal_row={}, module=None,
                        decision={"ops": []}, visible_refs=set(), scope_info={}, has_python_transform=True,
                    )
                )

    def test_02_derived_handoff_decoupled_from_formal_citation_and_server_attested_discovery(self):
        """Items 3 & 4: unread derived transform succeeds on gx_open_module handoff (marked
        full_body_confirmed=False, 0 read receipts), is STILL rejected at formal citation,
        appears in object_discovery with unforgeable derived/type_source flags, rejects
        tampered records fail-closed, and disappears on indirect parent retraction.
        """
        with tempfile.TemporaryDirectory() as td:
            w = Path(td)
            with native_state(w / "state"), closing(store.open_store(w / "state/gx.db")) as conn:
                rid, src = start_series_goal(
                    self, conn, w, effort="medium",
                    extra_spec=dict(
                        objective="Check derived handoff and discovery",
                        discovery_policy=capability_views.DISCOVERY_POLICY,
                        harness_policy=harness_policy.VERSION,
                    ),
                )
            with ConfirmedCloseStudy(w, reopen=True) as s:
                db = s.conn
                lead = s.next_actor("run")
                pending = s.brief(lead).get("pi_method_scope", {}).get("status") == "pending"
                s.call(lead, "gx_query_catalog", {"kind": "all", **({"pi_method_scope": []} if pending else {})}, "cat")

                typed_x = s.call(
                    lead,
                    python_transform.TOOL_NAME,
                    {
                        "inputs": [src],
                        "output_filename": "summary.json",
                        "output_object_type": "stats.summary_table/1",
                        "code": "import json\nopen(OUTPUT_PATH,'w').write(json.dumps({'rows':[{'k':'a','v':1}]}))\n",
                    },
                    "xform-typed",
                )
                untyped_x = s.call(
                    lead,
                    python_transform.TOOL_NAME,
                    {
                        "inputs": [src],
                        "output_filename": "raw_notes.json",
                        "code": "import json\nopen(OUTPUT_PATH,'w').write(json.dumps({'note':'scratch'}))\n",
                    },
                    "xform-untyped",
                )
                t_ref, u_ref = typed_x["artifact_ref"], untyped_x["artifact_ref"]

                # 1) Unread derived transform handoff via gx_open_module SUCCEEDS and marks full_body_confirmed=False
                opened = s.call(
                    lead,
                    "gx_open_module",
                    {"question": "Inspect table", "expected_output": "Report", "input_refs": [t_ref]},
                    "open-unread-derived",
                )
                self.assertTrue(opened["task_id"])
                snap = json.loads(
                    db.execute(
                        "SELECT snapshot_json FROM v62_modules WHERE module_instance_id=?",
                        (opened["module_instance_id"],),
                    ).fetchone()[0]
                )
                self.assertEqual(snap["materials"][0]["artifact_ref"], t_ref)
                self.assertFalse(snap["materials"][0].get("full_body_confirmed", True))

                # 2) Mandatory Negative Control (Claude M3): formal citation STILL rejects unread derived transform!
                lead_row = dict(db.execute("SELECT * FROM p0_roots WHERE thread_id=?", (lead.thread,)).fetchone())
                vis_lead = set(v6_native.task_refs(db, lead_row))
                with self.assertRaises(ScopeDenied) as cite_err:
                    claim_feedback.require_references(db, lead_row, "run", [t_ref], vis_lead)
                self.assertEqual(cite_err.exception.claim_correction.reply("SCOPE_DENIED")["reason"], "claim_references")
                with self.assertRaisesRegex(ScopeDenied, "gx_read_artifact"):
                    derived_handoff.immediate_refs(
                        db,
                        {"run_id": rid, "task_id": lead.task_id, "lease_id": lead.lease_id, "thread_id": lead.thread},
                        (t_ref,),
                    )

                # 3) Make both derived transforms visible in frozen lead snapshot cursor for object_discovery
                dt = db.execute(
                    "SELECT rc.*, dt.visible_refs_json FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (rid, lead_row["task_id"]),
                ).fetchone()
                cur_seq = v62_sources.head_seq(db, rid)
                new_ctx = f"{dt['context_ref']}_drv"
                new_vis = sorted(set(json.loads(dt["visible_refs_json"])) | {t_ref, u_ref})
                with store.transaction(db):
                    db.execute(
                        "INSERT INTO research_contexts(context_ref,run_id,version,previous_context_ref,"
                        "snapshot_json,sha256,event_cursor,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (new_ctx, rid, int(dt["version"]) + 20, dt["context_ref"],
                         dt["snapshot_json"], dt["sha256"], cur_seq, "test", dt["created_at"]),
                    )
                    db.execute(
                        "UPDATE v6_decision_tasks SET context_ref=?, visible_refs_json=? WHERE run_id=? AND task_id=?",
                        (new_ctx, json.dumps(new_vis), rid, lead_row["task_id"]),
                    )

                # Unfiltered objects query lists BOTH typed and untyped derived transforms with unforgeable server flags
                all_page = object_discovery.query_authorized_objects(db, lead_row, {})
                by_ref = {item["artifact_ref"]: item for item in all_page["items"]}
                self.assertIn(t_ref, by_ref)
                self.assertIn(u_ref, by_ref)
                self.assertTrue(by_ref[t_ref]["derived"])
                self.assertEqual(by_ref[t_ref]["type_source"], "self_declared")
                self.assertEqual(by_ref[t_ref]["object_type"], "stats.summary_table/1")
                self.assertNotIn("whole_job_reusable", by_ref[t_ref]["source_summary"])
                self.assertTrue(by_ref[u_ref]["derived"])
                self.assertEqual(by_ref[u_ref]["type_source"], "undeclared")
                self.assertNotIn("object_type", by_ref[u_ref])

                # Filtered by object_type matches typed derived transform and omits untyped one
                filt_page = object_discovery.query_authorized_objects(db, lead_row, {"object_type": "stats.summary_table/1"})
                self.assertEqual([i["artifact_ref"] for i in filt_page["items"]], [t_ref])
                self.assertTrue(filt_page["items"][0]["derived"])

                # 4) Conflict check: tampering p0_derived_transforms.artifact_sha256 omits the ref fail-closed!
                orig_sha = db.execute(
                    "SELECT artifact_sha256 FROM p0_derived_transforms WHERE artifact_ref=?", (t_ref,)
                ).fetchone()[0]
                with store.transaction(db):
                    db.execute(
                        "UPDATE p0_derived_transforms SET artifact_sha256=? WHERE artifact_ref=?",
                        ("0" * 64, t_ref),
                    )
                self.assertNotIn(t_ref, authorized_object_type_records(db, rid, [t_ref], include_derived=True))
                with store.transaction(db):
                    db.execute(
                        "UPDATE p0_derived_transforms SET artifact_sha256=? WHERE artifact_ref=?",
                        (orig_sha, t_ref),
                    )
                self.assertIn(t_ref, authorized_object_type_records(db, rid, [t_ref], include_derived=True))

                # 4b) Tampering artifacts.provenance_json object_type breaks live replay check_live_receipt fail-closed!
                orig_prov = db.execute("SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (u_ref,)).fetchone()[0]
                with store.transaction(db):
                    db.execute(
                        "UPDATE artifacts SET provenance_json=? WHERE artifact_ref=?",
                        (json.dumps({"object_type": "stats.spoofed/1"}), u_ref),
                    )
                with self.assertRaises(ScopeDenied) as replay_err:
                    object_discovery.check_live_receipt(db, lead_row, all_page)
                self.assertEqual(replay_err.exception.details.get("reason"), "artifact_attestation_invalid")
                with store.transaction(db):
                    db.execute("UPDATE artifacts SET provenance_json=? WHERE artifact_ref=?", (orig_prov, u_ref))

                # 4c) Claude §5.2: stripped 'derived' or 'type_source' on replayed objects_page fails closed!
                stripped_derived = {
                    **all_page,
                    "items": [{k: v for k, v in it.items() if k != "derived"} for it in all_page["items"]],
                }
                with self.assertRaises(ScopeDenied) as strip_d:
                    object_discovery.check_live_receipt(db, lead_row, stripped_derived)
                self.assertEqual(strip_d.exception.details.get("reason"), "artifact_attestation_invalid")
                stripped_ts = {
                    **all_page,
                    "items": [{k: v for k, v in it.items() if k != "type_source"} for it in all_page["items"]],
                }
                with self.assertRaises(ScopeDenied) as strip_t:
                    object_discovery.check_live_receipt(db, lead_row, stripped_ts)
                self.assertEqual(strip_t.exception.details.get("reason"), "artifact_attestation_invalid")
                # Codex R03 §3: non-bool 'derived' ("false"/1) or derived whole_job_reusable fails closed!
                for bad_derived in ("false", 1):
                    bad_d_page = {
                        **all_page,
                        "items": [{**it, "derived": bad_derived} for it in all_page["items"]],
                    }
                    with self.assertRaises(ScopeDenied) as bad_d_err:
                        object_discovery.check_live_receipt(db, lead_row, bad_d_page)
                    self.assertEqual(bad_d_err.exception.details.get("reason"), "artifact_attestation_invalid")
                bad_reusable_page = {
                    **all_page,
                    "items": [
                        ({**it, "source_summary": {**(it.get("source_summary") or {}), "whole_job_reusable": True}}
                         if it.get("derived") else it)
                        for it in all_page["items"]
                    ],
                }
                with self.assertRaises(ScopeDenied) as bad_r_err:
                    object_discovery.check_live_receipt(db, lead_row, bad_reusable_page)
                self.assertEqual(bad_r_err.exception.details.get("reason"), "artifact_attestation_invalid")

                # 4d) Codex P2-5: L1->L2 consultation handoff of unread derived transform marks full_body_confirmed=False!
                l1_open = s.call(
                    lead,
                    "gx_open_module",
                    {"question": "L1 holding src and unread t_ref", "expected_output": "Report", "input_refs": [src, t_ref]},
                    "open-l1-with-src-and-tref",
                )
                l1_actor = s.next_actor(l1_open["scope"])
                l1_row = db.execute("SELECT * FROM p0_roots WHERE thread_id=?", (l1_actor.thread,)).fetchone()
                l2_plan = v62_modules.prepare_open(
                    db,
                    run_id=rid,
                    task_id=l1_row["task_id"],
                    lease_id=l1_row["lease_id"],
                    thread_id=l1_actor.thread,
                    turn_id=l1_actor.turn,
                    call_id="open-l2-unread-derived",
                    payload={
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "L2 consultation unread derived check",
                        "expected_delivery": "Report",
                        "input_refs": [t_ref],
                        "capabilities": [],
                        "consultation_kind": "consultation",
                        "tools": ["gx_read_artifact", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 4, "tokens": 6000, "worker_tasks": 1},
                        "operation_key": "open-l2-unread-derived",
                    },
                )
                l2_xf_mat = next(m for m in l2_plan.snapshot["materials"] if m["artifact_ref"] == t_ref)
                self.assertFalse(l2_xf_mat.get("full_body_confirmed", True))

                # 5) Indirect parent retraction removes derived transform from fresh query AND check_live_receipt replay!
                assets = ArtifactService(db)
                raw_src = assets.read_bytes(src)
                with store.transaction(db):
                    sid = v62_sources.persist_index(
                        db, rid, src, assets.describe(src)["sha256"], "series.json", "text",
                        len(raw_src), {}, v62_sources.document_index(raw_src, "text"),
                    )
                    store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="observer")
                after_retract = object_discovery.query_authorized_objects(db, lead_row, {})
                self.assertNotIn(t_ref, [i["artifact_ref"] for i in after_retract["items"]])
                with self.assertRaises(ScopeDenied):
                    object_discovery.check_live_receipt(db, lead_row, all_page)

    def test_03_verified_jobs_field_slimming_and_explicit_cross_module_handoff(self):
        """Item 5: default module gx_task_context folds heavy verified_jobs[*].outputs while
        full=True restores verbatim; shared predecessor_module_instance_id expands ONLY
        author-explicit artifact_refs without manual Lead ID copying, and isolated blocks handoff.
        """
        from tests import test_wave2_brain_autonomy as w2

        # Part A: _compact_verified_jobs field-level slimming unit + real module delivery check
        heavy_jobs = [
            {
                "node_id": "n1",
                "job_id": "gxj_1",
                "artifact_ref": "gxa_1",
                "output_sha256": "a" * 64,
                "admission_sha256": "b" * 64,
                "completion_sha256": "c" * 64,
                "outputs": [
                    {
                        "output_name": "summary.json",
                        "artifact_ref": "gxa_1",
                        "sha256": "a" * 64,
                        "kind": "file:json_report",
                        "nature": "analysis",
                        "metric_ids": ["m1", "m2", "m3"],
                        "evidence_statistics": {"rows": [{"k": i, "val": i * 1.5} for i in range(60)]},
                    }
                ],
            }
        ]
        compacted = v62_native._compact_verified_jobs(heavy_jobs)
        self.assertTrue(compacted[0]["outputs_folded"])
        self.assertEqual(compacted[0]["outputs"], ["gxa_1"])
        self.assertLess(len(ids.canonical_json(compacted)), len(ids.canonical_json(heavy_jobs)) * 0.4)

        # Part B: real cross-module explicit handoff (shared vs isolated)
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        cif_ref, txt_ref = study.materials[0], study.materials[1]

        # Open shared Module A with both materials; A explicitly selects ONLY cif_ref in artifact_refs
        mod_a = w2._open_adhoc_module(study, "mod-a-shared", inputs=[cif_ref, txt_ref])
        actor_a = study.next_actor(mod_a["scope"])
        study.call(actor_a, "gx_read_artifact", {"ref": cif_ref}, "a-read-cif")
        study.call(actor_a, "gx_read_artifact", {"ref": txt_ref}, "a-read-txt")
        rep_a = study.call(
            actor_a,
            "gx_submit_module_report",
            {
                "operation_key": "a-submit-op",
                "status": "COMPLETE",
                "findings": [{"text": "Selected cif_ref for downstream handoff.", "source_refs": [cif_ref, txt_ref]}],
                "gaps": [],
                "artifact_refs": [cif_ref],
                "next_steps": ["Pass selected structure to Module B"],
            },
            "a-submit",
        )
        self.assertTrue(rep_a["report_ref"])

        # Lead refreshes context so A's released report enters Lead's frozen visible_refs
        study.call(study.lead, v6_native.DECIDE, {"decision": {"rationale": "Ack A", "ops": []}}, "lead-ack-a")
        lead2 = study.next_actor("run")

        # Open shared Module B with ONLY predecessor_module_instance_id (input_refs=[], ZERO manual ID copying!)
        mod_b = study.call(
            lead2,
            v62_native.OPEN,
            {
                "module_id": "ad_hoc",
                "module_version": "1",
                "focus": "Consume Module A explicit selection",
                "expected_delivery": "Report",
                "round": 2,
                "input_refs": [],
                "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-b-from-a",
                "predecessor_module_instance_id": mod_a["module_instance_id"],
            },
            "open-b-shared",
        )
        grant_b = json.loads(
            conn.execute(
                "SELECT grant_json FROM v62_modules WHERE module_instance_id=?",
                (mod_b["module_instance_id"],),
            ).fetchone()[0]
        )
        # B received ONLY A's explicitly selected cif_ref (NOT unselected txt_ref, NOT manual copy!)
        self.assertEqual(grant_b["input_refs"], [cif_ref])

        # Verify real module gx_task_context delivery:
        # 1) Initial brief projected via project_brief_for_delivery folds outputs to artifact_ref list
        #    while snapshot keeps full proofs; matching baseline emits 46-byte unchanged on first default read;
        #    full=True restores full payload verbatim from snapshot!
        actor_b = study.next_actor(mod_b["scope"])
        b_root = conn.execute("SELECT task_id, brief FROM p0_roots WHERE thread_id=?", (actor_b.thread,)).fetchone()
        b_brief = v6_native.brief(b_root)
        b_brief["verified_jobs"] = heavy_jobs
        with store.transaction(conn):
            conn.execute(
                "UPDATE p0_roots SET brief=? WHERE thread_id=?",
                (v6_native.PREFIX + ids.canonical_json(b_brief), actor_b.thread),
            )
        ctx_default = study.call(actor_b, "gx_task_context", {}, "b-ctx-default")
        self.assertTrue(ctx_default["verified_jobs"][0]["outputs_folded"])
        self.assertEqual(ctx_default["verified_jobs"][0]["outputs"], ["gxa_1"])
        ctx_repeat = study.call(actor_b, "gx_task_context", {}, "b-ctx-repeat")
        self.assertEqual(ctx_repeat.get("context_mode"), "delta")
        self.assertEqual(ctx_repeat["verified_jobs"].get("unchanged"), True)
        ctx_full = study.call(actor_b, "gx_task_context", {"full": True}, "b-ctx-full")
        self.assertNotIn("outputs_folded", ctx_full["verified_jobs"][0])
        self.assertIn("evidence_statistics", ctx_full["verified_jobs"][0]["outputs"][0])
        self.assertLess(len(ids.canonical_json(ctx_default)), len(ids.canonical_json(ctx_full)))
        # Also verify project_brief_for_delivery folds initial module briefs consistently
        proj_brief = v6_native.project_brief_for_delivery(
            conn, rid, b_brief, tool_names=["gx_task_context", "gx_read_artifact"],
        )
        self.assertTrue(proj_brief["verified_jobs"][0]["outputs_folded"])
        self.assertEqual(proj_brief["verified_jobs"][0]["outputs"], ["gxa_1"])

        # Architect R02-D: native child subagent _child_task_context(full=True) expands folded verified_jobs from snapshot!
        rc_b = conn.execute(
            "SELECT rc.* FROM v6_decision_tasks dt JOIN research_contexts rc "
            "ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
            "WHERE dt.run_id=? AND dt.task_id=?",
            (rid, b_root["task_id"]),
        ).fetchone()
        snap_b = json.loads(rc_b["snapshot_json"])
        snap_b["verified_jobs"] = heavy_jobs
        snap_b_json = ids.canonical_json(snap_b)
        new_ctx_b = f"{rc_b['context_ref']}_sub_full"
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO research_contexts(context_ref,run_id,version,previous_context_ref,"
                "snapshot_json,sha256,event_cursor,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    new_ctx_b, rid, int(rc_b["version"]) + 20, rc_b["context_ref"],
                    snap_b_json, ids.sha256_of_obj(snap_b),
                    rc_b["event_cursor"], "test", rc_b["created_at"],
                ),
            )
            conn.execute(
                "UPDATE v6_decision_tasks SET context_ref=? WHERE run_id=? AND task_id=?",
                (new_ctx_b, rid, b_root["task_id"]),
            )
            conn.execute(
                "UPDATE p0_roots SET brief=? WHERE thread_id=?",
                (v6_native.PREFIX + ids.canonical_json(proj_brief), actor_b.thread),
            )
        parent_row_b = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (actor_b.thread,)).fetchone())
        child_ctx_def = study.roots._child_task_context(
            "child-tid-1", "turn-c1", "call-c1", {}, None, parent_row_b, None, None,
        )
        self.assertTrue(child_ctx_def["verified_jobs"][0]["outputs_folded"])
        self.assertEqual(child_ctx_def["verified_jobs"][0]["outputs"], ["gxa_1"])
        child_ctx_full = study.roots._child_task_context(
            "child-tid-1", "turn-c1", "call-c2", {"full": True}, None, parent_row_b, None, None,
        )
        self.assertNotIn("outputs_folded", child_ctx_full["verified_jobs"][0])
        self.assertIn("evidence_statistics", child_ctx_full["verified_jobs"][0]["outputs"][0])

        # Red-line Isolation Negative Control 1: isolated Module C citing shared A receives ZERO automatic refs!
        mod_c = study.call(
            lead2,
            v62_native.OPEN,
            {
                "module_id": "ad_hoc",
                "module_version": "1",
                "focus": "Isolated module must not inherit predecessor handoff",
                "expected_delivery": "Report",
                "round": 2,
                "input_refs": [],
                "capabilities": [],
                "communication": "isolated",
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-c-isolated",
                "predecessor_module_instance_id": mod_a["module_instance_id"],
            },
            "open-c-isolated",
        )
        grant_c = json.loads(
            conn.execute(
                "SELECT grant_json FROM v62_modules WHERE module_instance_id=?",
                (mod_c["module_instance_id"],),
            ).fetchone()[0]
        )
        self.assertEqual(grant_c["input_refs"], [])

        # Red-line Isolation Negative Control 2: isolated predecessor A2 -> shared D ALSO receives ZERO automatic refs!
        mod_iso = study.call(
            lead2,
            v62_native.OPEN,
            {
                "module_id": "ad_hoc",
                "module_version": "1",
                "focus": "Isolated predecessor",
                "expected_delivery": "Report",
                "round": 2,
                "input_refs": [cif_ref],
                "capabilities": [],
                "communication": "isolated",
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-iso-pred",
            },
            "open-iso-pred",
        )
        actor_iso = study.next_actor(mod_iso["scope"])
        study.call(actor_iso, "gx_read_artifact", {"ref": cif_ref}, "iso-read-cif")
        study.call(
            actor_iso,
            "gx_submit_module_report",
            {
                "operation_key": "iso-submit-op",
                "status": "COMPLETE",
                "findings": [{"text": "Isolated finding.", "source_refs": [cif_ref]}],
                "gaps": [],
                "artifact_refs": [cif_ref],
                "next_steps": ["Done"],
            },
            "iso-submit",
        )
        study.call(lead2, v6_native.DECIDE, {"decision": {"rationale": "Ack iso", "ops": []}}, "lead-ack-iso")
        lead3 = study.next_actor("run")
        mod_d = study.call(
            lead3,
            v62_native.OPEN,
            {
                "module_id": "ad_hoc",
                "module_version": "1",
                "focus": "Shared successor citing isolated predecessor",
                "expected_delivery": "Report",
                "round": 3,
                "input_refs": [],
                "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-d-from-iso",
                "predecessor_module_instance_id": mod_iso["module_instance_id"],
            },
            "open-d-from-iso",
        )
        grant_d = json.loads(
            conn.execute(
                "SELECT grant_json FROM v62_modules WHERE module_instance_id=?",
                (mod_d["module_instance_id"],),
            ).fetchone()[0]
        )
        self.assertEqual(grant_d["input_refs"], [])

        # Also open two more shared predecessors (mod_a2, mod_a3) citing ONLY cif_ref BEFORE any retractions,
        # so we test ALL THREE Codex P1-2 / Architect C retraction cases cleanly (zero DB un-retract hacks):
        #   (1) cited-only source (txt_ref) retracted
        #   (2) report artifact itself (rep_a2) retracted
        #   (3) selected source (cif_ref) retracted
        mod_a2 = study.call(
            lead3,
            v62_native.OPEN,
            {
                "module_id": "ad_hoc", "module_version": "1", "focus": "Predecessor A2 for report self-retraction",
                "expected_delivery": "Report", "round": 3, "input_refs": [cif_ref], "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2}, "operation_key": "open-a2-rep-retract",
            },
            "open-a2-rep-retract",
        )
        actor_a2 = study.next_actor(mod_a2["scope"])
        study.call(actor_a2, "gx_read_artifact", {"ref": cif_ref}, "a2-read-cif")
        rep_a2 = study.call(
            actor_a2,
            "gx_submit_module_report",
            {
                "operation_key": "a2-submit-op", "status": "COMPLETE",
                "findings": [{"text": "A2 finding citing cif_ref.", "source_refs": [cif_ref]}],
                "gaps": [], "artifact_refs": [cif_ref], "next_steps": ["Done"],
            },
            "a2-submit",
        )
        mod_a3 = study.call(
            lead3,
            v62_native.OPEN,
            {
                "module_id": "ad_hoc", "module_version": "1", "focus": "Predecessor A3 for selected-source retraction",
                "expected_delivery": "Report", "round": 3, "input_refs": [cif_ref], "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2}, "operation_key": "open-a3-src-retract",
            },
            "open-a3-src-retract",
        )
        actor_a3 = study.next_actor(mod_a3["scope"])
        study.call(actor_a3, "gx_read_artifact", {"ref": cif_ref}, "a3-read-cif")
        rep_a3 = study.call(
            actor_a3,
            "gx_submit_module_report",
            {
                "operation_key": "a3-submit-op", "status": "COMPLETE",
                "findings": [{"text": "A3 finding citing cif_ref.", "source_refs": [cif_ref]}],
                "gaps": [], "artifact_refs": [cif_ref], "next_steps": ["Done"],
            },
            "a3-submit",
        )
        study.call(lead3, v6_native.DECIDE, {"decision": {"rationale": "Ack A2 and A3", "ops": []}}, "lead-ack-a23")
        lead4 = study.next_actor("run")
        lead4_row = conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (lead4.thread,)).fetchone()
        from gx_core.errors import StaleRevision

        # Case (1): Prepare -> Retract cited-only source (txt_ref) -> Commit race + explicit report rejection
        plan_txt_race = v62_modules.prepare_open(
            conn, run_id=rid, task_id=lead4_row["task_id"], lease_id=lead4_row["lease_id"],
            thread_id=lead4.thread, turn_id=lead4.turn, call_id="race-open-txt-1",
            payload={
                "module_id": "ad_hoc", "module_version": "1",
                "focus": "Race check before cited-only txt_ref retraction", "expected_delivery": "Report",
                "round": 4, "input_refs": [], "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-race-txt-retract",
                "predecessor_module_instance_id": mod_a["module_instance_id"],
            },
        )
        self.assertEqual(plan_txt_race.grant["input_refs"], [cif_ref])
        self.assertEqual(plan_txt_race.grant["predecessor_handoff"][0]["artifact_refs"], [cif_ref])
        assets = ArtifactService(conn)
        raw_txt = assets.read_bytes(txt_ref)
        with store.transaction(conn):
            sid_txt = v62_sources.persist_index(
                conn, rid, txt_ref, assets.describe(txt_ref)["sha256"], "notes.txt", "text",
                len(raw_txt), {}, v62_sources.document_index(raw_txt, "text"),
            )
            store.transition(conn, machine="source", subject_id=sid_txt, to_state="RETRACTED", actor="observer")
        self.assertEqual(v62_sources.EvidenceQuery.current(conn, rid, "run").source(cif_ref).reason_code, "VERIFIED_ORIGIN")
        self.assertEqual(v62_sources.EvidenceQuery.current(conn, rid, "run").source(rep_a["report_ref"]).reason_code, "SOURCE_RETRACTED")
        with self.assertRaises(StaleRevision):
            v62_modules.commit_open(conn, plan_txt_race)
        self.assertIsNone(
            conn.execute("SELECT 1 FROM v62_modules WHERE run_id=? AND open_key='open-race-txt-retract'", (rid,)).fetchone()
        )
        plan_after_txt = v62_modules.prepare_open(
            conn, run_id=rid, task_id=lead4_row["task_id"], lease_id=lead4_row["lease_id"],
            thread_id=lead4.thread, turn_id=lead4.turn, call_id="race-open-txt-2",
            payload={
                "module_id": "ad_hoc", "module_version": "1",
                "focus": "Fresh check after txt_ref retraction", "expected_delivery": "Report",
                "round": 4, "input_refs": [], "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-after-txt-retract",
                "predecessor_module_instance_id": mod_a["module_instance_id"],
            },
        )
        self.assertEqual(plan_after_txt.grant["input_refs"], [])
        self.assertFalse(plan_after_txt.grant.get("predecessor_handoff"))
        with self.assertRaises(ScopeDenied) as exp_rep_err:
            v62_modules.prepare_open(
                conn, run_id=rid, task_id=lead4_row["task_id"], lease_id=lead4_row["lease_id"],
                thread_id=lead4.thread, turn_id=lead4.turn, call_id="race-open-exp-rep",
                payload={
                    "module_id": "ad_hoc", "module_version": "1",
                    "focus": "Explicit retracted report must fail", "expected_delivery": "Report",
                    "round": 4, "input_refs": [rep_a["report_ref"]], "capabilities": [],
                    "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                    "operation_key": "open-explicit-retracted-report",
                },
            )
        self.assertEqual(exp_rep_err.exception.details.get("reason"), "source_retracted")

        # Case (2): Prepare -> Retract report artifact itself (rep_a2) -> Commit race + explicit report rejection
        plan_rep_race = v62_modules.prepare_open(
            conn, run_id=rid, task_id=lead4_row["task_id"], lease_id=lead4_row["lease_id"],
            thread_id=lead4.thread, turn_id=lead4.turn, call_id="race-open-rep-1",
            payload={
                "module_id": "ad_hoc", "module_version": "1",
                "focus": "Race check before report self-retraction", "expected_delivery": "Report",
                "round": 4, "input_refs": [], "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-race-rep-retract",
                "predecessor_module_instance_id": mod_a2["module_instance_id"],
            },
        )
        self.assertEqual(plan_rep_race.grant["input_refs"], [cif_ref])
        raw_rep2 = assets.read_bytes(rep_a2["report_ref"])
        with store.transaction(conn):
            sid_rep2 = v62_sources.persist_index(
                conn, rid, rep_a2["report_ref"], assets.describe(rep_a2["report_ref"])["sha256"], "rep2.json", "text",
                len(raw_rep2), {}, v62_sources.document_index(raw_rep2, "text"),
            )
            store.transition(conn, machine="source", subject_id=sid_rep2, to_state="RETRACTED", actor="observer")
        with self.assertRaises(StaleRevision):
            v62_modules.commit_open(conn, plan_rep_race)
        self.assertIsNone(
            conn.execute("SELECT 1 FROM v62_modules WHERE run_id=? AND open_key='open-race-rep-retract'", (rid,)).fetchone()
        )
        plan_after_rep2 = v62_modules.prepare_open(
            conn, run_id=rid, task_id=lead4_row["task_id"], lease_id=lead4_row["lease_id"],
            thread_id=lead4.thread, turn_id=lead4.turn, call_id="race-open-rep-2",
            payload={
                "module_id": "ad_hoc", "module_version": "1",
                "focus": "Fresh check after rep_a2 retraction", "expected_delivery": "Report",
                "round": 4, "input_refs": [], "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-after-rep2-retract",
                "predecessor_module_instance_id": mod_a2["module_instance_id"],
            },
        )
        self.assertEqual(plan_after_rep2.grant["input_refs"], [])
        self.assertFalse(plan_after_rep2.grant.get("predecessor_handoff"))

        # Case (3): Prepare -> Retract selected source (cif_ref) -> Commit race
        plan_race = v62_modules.prepare_open(
            conn, run_id=rid, task_id=lead4_row["task_id"], lease_id=lead4_row["lease_id"],
            thread_id=lead4.thread, turn_id=lead4.turn, call_id="race-open-1",
            payload={
                "module_id": "ad_hoc", "module_version": "1",
                "focus": "Race check before cif_ref retraction", "expected_delivery": "Report",
                "round": 4, "input_refs": [], "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-race-retract",
                "predecessor_module_instance_id": mod_a3["module_instance_id"],
            },
        )
        self.assertEqual(plan_race.grant["input_refs"], [cif_ref])
        self.assertEqual(plan_race.grant["predecessor_handoff"][0]["artifact_refs"], [cif_ref])
        raw_cif = assets.read_bytes(cif_ref)
        with store.transaction(conn):
            sid_cif = v62_sources.persist_index(
                conn, rid, cif_ref, assets.describe(cif_ref)["sha256"], "target.cif", "text",
                len(raw_cif), {}, v62_sources.document_index(raw_cif, "text"),
            )
            store.transition(conn, machine="source", subject_id=sid_cif, to_state="RETRACTED", actor="observer")
        with self.assertRaises(StaleRevision):
            v62_modules.commit_open(conn, plan_race)
        self.assertIsNone(
            conn.execute("SELECT 1 FROM v62_modules WHERE run_id=? AND open_key='open-race-retract'", (rid,)).fetchone()
        )
        plan_after = v62_modules.prepare_open(
            conn, run_id=rid, task_id=lead4_row["task_id"], lease_id=lead4_row["lease_id"],
            thread_id=lead4.thread, turn_id=lead4.turn, call_id="race-open-2",
            payload={
                "module_id": "ad_hoc", "module_version": "1",
                "focus": "Fresh check after cif_ref retraction", "expected_delivery": "Report",
                "round": 4, "input_refs": [], "capabilities": [],
                "sub_budget": {"api_calls": 4, "worker_tasks": 2},
                "operation_key": "open-after-retract",
                "predecessor_module_instance_id": mod_a3["module_instance_id"],
            },
        )
        self.assertEqual(plan_after.grant["input_refs"], [])
        self.assertFalse(plan_after.grant.get("predecessor_handoff"))
        self.assertNotIn(cif_ref, json.dumps(plan_after.grant))

    def test_04_catalog_consumes_produces_filter_and_pilot_hook_pruning_m5(self):
        """Items 7 & 8: gx_query_catalog consumes/produces exact match before pagination
        (zero new tools/tables), and pruned pilot hooks (polymer-record-qc, scholarly-sources)
        keep 100% behavioral & error equivalence through real declarative v6_jobs.bind_inputs.
        """
        from gx_core.plugins import loader as plugin_loader
        from tests import test_step35_phase20_20b_hybrid_m3_m4 as s35
        from tests import test_wave2_brain_autonomy as w2

        study = w2._open_wave25_study(self)
        lead = study.lead

        # 1) gx_query_catalog produces & consumes exact matching
        prod_lit = study.call(
            lead, "gx_query_catalog", {"kind": "method", "produces": "literature.candidate_set/2"}, "cat-prod-lit",
        )
        prod_refs = {item["reference"] for item in prod_lit["items"]}
        self.assertIn("arxiv-search@2", prod_refs)
        self.assertIn("literature-query@6", prod_refs)
        for item in prod_lit["items"]:
            self.assertIn("matching_output_slots", item)
            self.assertIn("execution_granted", item)

        cons_lit = study.call(
            lead, "gx_query_catalog", {"kind": "method", "consumes": "literature.candidate_set/2"}, "cat-cons-lit",
        )
        cons_refs = {item["reference"] for item in cons_lit["items"]}
        self.assertIn("literature-original@6", cons_refs)
        orig_card = next(i for i in cons_lit["items"] if i["reference"] == "literature-original@6")
        self.assertEqual(orig_card["matching_input_slots"], ["candidates"])

        # Reference + consumes mismatch fails cleanly; reference + matching consumes attaches slots
        with self.assertRaises(SchemaInvalid) as ref_mis:
            study.call(
                lead, "gx_query_catalog",
                {"kind": "method", "reference": "literature-original@6", "consumes": "meter.time_series/1"},
                "cat-ref-mismatch",
            )
        self.assertEqual(ref_mis.exception.details.get("reason"), "filter_mismatch")
        ref_ok = study.call(
            lead, "gx_query_catalog",
            {"kind": "method", "reference": "literature-original@6", "consumes": "literature.candidate_set/2"},
            "cat-ref-match",
        )
        self.assertEqual(ref_ok["matching_input_slots"], ["candidates"])

        # Taxonomy integrity regression (Codex P1-7 / Architect P1-1): deposited_structure_qc resolves @4 (not @1)!
        tax_qc = study.call(
            lead, "gx_query_catalog",
            {"kind": "method", "taxonomy_task": "deposited_structure_qc", "limit": 20},
            "cat-tax-qc",
        )
        qc_refs = [item["reference"] for item in tax_qc["items"]]
        self.assertIn("deposited-polymer-record-qc@4", qc_refs)
        poly4_card = study.call(
            lead, "gx_query_catalog",
            {"kind": "method", "reference": "deposited-polymer-record-qc@4"},
            "cat-poly4-card",
        )
        self.assertTrue(poly4_card.get("taxonomy_paths"))
        self.assertTrue(poly4_card.get("object_tags"))

        prod_meter = study.call(
            lead, "gx_query_catalog", {"kind": "method", "produces": "meter.time_series/1"}, "cat-prod-meter",
        )
        self.assertIn("meter-telemetry-ingest@3", {i["reference"] for i in prod_meter["items"]})
        cons_meter = study.call(
            lead, "gx_query_catalog", {"kind": "method", "consumes": "meter.time_series/1"}, "cat-cons-meter",
        )
        self.assertIn("meter-energy-balance@3", {i["reference"] for i in cons_meter["items"]})

        # Invalid object_type syntax fails cleanly
        with self.assertRaises(SchemaInvalid) as bad_q:
            study.call(lead, "gx_query_catalog", {"kind": "method", "consumes": "not_valid_type"}, "cat-bad-ot")
        self.assertEqual(bad_q.exception.details.get("reason"), "invalid_object_type")

        # 2) M5 Pilot hook pruning on NEW immutable versions + cold-resume verification of original production pins!
        from gx_core import config as gx_config
        from gx_core.plugins.catalog import Pin
        wp = json.loads((gx_config.CONFIG_DIR / "workflow_packages.json").read_text())
        orig_pins = [
            Pin(p["path"].split("/")[0], p["path"].split("/")[1], p["sha256"])
            for p in wp["plugins"]
            if p["path"] in (
                "org.gx.polymer-record-qc/1.1.0",
                "org.gx.publication-discovery/1.4.0",
                "org.gx.scholarly-sources/1.1.0",
            )
        ]
        self.assertEqual(len(orig_pins), 3)
        cold_reg = plugin_loader.bootstrap(selected=orig_pins, frozen_closure=orig_pins)
        self.assertFalse(cold_reg.failures)

        reg = plugin_loader.bootstrap(selected=[
            ("org.gx.polymer-record-qc", "1.2.0"),
            ("org.gx.scholarly-sources", "1.2.0"),
        ])
        self.assertFalse(reg.failures)
        poly_loaded = reg.get("org.gx.polymer-record-qc", "1.2.0")
        social_loaded = reg.get("org.gx.scholarly-sources", "1.2.0")
        # Both pass-through validate & bind net-deleted on polymer-record-qc@1.2.0!
        self.assertNotIn("deposited-polymer-record-qc@4", poly_loaded.contributions.goal_methods)
        # Pass-through bind deleted on social-source-intake@3; real validate preserved!
        social_hook = social_loaded.contributions.goal_methods["social-source-intake@3"]
        self.assertIsNone(social_hook.bind)
        self.assertIsNotNone(social_hook.validate)

        poly_cap = json.loads(poly_loaded.read_file("methods/polymer-records.json"))
        social_cap = json.loads(social_loaded.read_file("methods/social.json"))

        # Run inside a real study that binds both new immutable capabilities so plugin_goal.method() resolves live!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cif_path = root / "sample.cif"
            cif_path.write_text("data_sample\n_entry.id SAMPLE\n", encoding="utf-8")
            bad_social_path = root / "bad_social.json"
            bad_social_path.write_text('{"not_a_url": true}', encoding="utf-8")
            with s35._ConfirmedWorkspaceRun(
                root / "run_m5",
                root / "state",
                run_key="p23b1-m5-pilot",
                spec={
                    **s35._goal_spec(
                        project="p23b1-m5",
                        input_files=[
                            {"path": str(cif_path), "role": "structure"},
                            {"path": str(bad_social_path), "role": "social_source"},
                        ],
                    ),
                    "run_budget": s35._BIG_BUDGET,
                    "workspace_budget": s35._WS_BUDGET,
                    "capabilities": ["deposited-polymer-record-qc@4", "social-source-intake@3"],
                },
            ) as s_m5:
                cif_ref, bad_social_ref = s_m5.materials[0], s_m5.materials[1]
                self.assertIsNone(plugin_goal.method(s_m5.conn, s_m5.run_id, "deposited-polymer-record-qc@4"))
                live_social = plugin_goal.method(s_m5.conn, s_m5.run_id, "social-source-intake@3")
                self.assertIsNotNone(live_social)
                self.assertIsNone(live_social.bind)
                self.assertIsNotNone(live_social.validate)

                # deposited-polymer-record-qc@4 declarative contract binds 1 input & rejects 0 / 2 / unexpected params / unknown role
                bound_poly, _ = v6_jobs.bind_inputs(
                    s_m5.conn, s_m5.run_id, "deposited-polymer-record-qc@4", poly_cap, [cif_ref], {}, writable=False,
                )
                self.assertEqual(bound_poly, {"structure": cif_ref})
                with self.assertRaises(SchemaInvalid):
                    v6_jobs.bind_inputs(
                        s_m5.conn, s_m5.run_id, "deposited-polymer-record-qc@4", poly_cap, [], {}, writable=False,
                    )
                with self.assertRaises(SchemaInvalid):
                    v6_jobs.bind_inputs(
                        s_m5.conn, s_m5.run_id, "deposited-polymer-record-qc@4", poly_cap, [cif_ref, bad_social_ref], {}, writable=False,
                    )
                with self.assertRaises(SchemaInvalid):
                    v6_jobs.bind_inputs(
                        s_m5.conn, s_m5.run_id, "deposited-polymer-record-qc@4", poly_cap, [cif_ref], {"bogus": 1}, writable=False,
                    )
                with self.assertRaises(SchemaInvalid) as bad_role:
                    v6_jobs.bind_inputs(
                        s_m5.conn, s_m5.run_id, "deposited-polymer-record-qc@4", poly_cap, [cif_ref], {},
                        writable=False, input_role_order=["other"],
                    )
                self.assertEqual(bad_role.exception.details.get("reason"), "unauthorized_slot_binding")
                # Codex R02 P2-3: duplicate input_role_order rejected instead of silently collapsed!
                with self.assertRaises(SchemaInvalid) as dup_role:
                    v6_jobs.bind_inputs(
                        s_m5.conn, s_m5.run_id, "deposited-polymer-record-qc@4", poly_cap, [cif_ref, cif_ref], {},
                        writable=False, input_role_order=["structure", "structure"],
                    )
                self.assertEqual(dup_role.exception.details.get("reason"), "duplicate_input_role")
                # Codex R03 §2: zero-port declarative method rejects named input_role_order!
                zero_port_cap = {
                    "capability_version": "synthetic-zero-port@1",
                    "manifest": {
                        "id": "synthetic-zero-port",
                        "version": 1,
                        "entry": {"argv_template": ["python3", "run.py"]},
                        "method_card": {"input_roles": [], "parameters": {}},
                        "parameters_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                    },
                }
                with self.assertRaises(SchemaInvalid) as zero_err:
                    v6_jobs.bind_inputs(
                        s_m5.conn, s_m5.run_id, "synthetic-zero-port@1", zero_port_cap, [cif_ref], {},
                        writable=False, input_role_order=["table"],
                    )
                self.assertEqual(zero_err.exception.details.get("reason"), "unexpected_inputs")
                # Codex R04 non-blocking: grouped declarative method points error directly at invalid role 'typo'!
                grouped_cap = {
                    "capability_version": "synthetic-grouped@1",
                    "manifest": {
                        "id": "synthetic-grouped",
                        "version": 1,
                        "entry": {"argv_template": ["python3", "run.py", "{inputs.json}"]},
                        "method_card": {"input_roles": [], "parameters": {}},
                        "parameters_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                    },
                }
                with self.assertRaises(SchemaInvalid) as grp_err:
                    v6_jobs.bind_inputs(
                        s_m5.conn, s_m5.run_id, "synthetic-grouped@1", grouped_cap, [cif_ref, bad_social_ref], {},
                        writable=False, input_role_order=["input_A", "typo"],
                    )
                self.assertEqual(grp_err.exception.details.get("reason"), "unauthorized_slot_binding")
                self.assertEqual(grp_err.exception.details.get("role"), "typo")

                # social-source-intake@3 declarative bind_inputs invokes preserved provider.validate (rejects invalid params!)
                with self.assertRaises(SchemaInvalid):
                    v6_jobs.bind_inputs(
                        s_m5.conn, s_m5.run_id, "social-source-intake@3", social_cap, [bad_social_ref], {"platform": "not_real"}, writable=False,
                    )

    def test_05_meter_closed_loop_second_consumer_and_single_source_local_rerun_m1_m4(self):
        """M1 + M4: org.gx.meter-energy-audit@1.2.1 ingests once -> produces method_contract
        meter.time_series/1 discoverable via gx_task_context(objects=...) -> second independent
        consumer binds same artifact_ref (0 producer edits) -> swapping ONLY meter.spec/1
        reuses ingest 100% and re-runs only balance with flipped conservation status.
        """
        from acceptance.v62a.interleavings_fixture import branch as make_branch, draft as make_draft
        from tests import test_step35_phase20_20b_hybrid_m3_m4 as s35

        window = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T02:00:00Z"}
        raw_doc = {
            "site_id": "site_alpha",
            "unit": "kWh",
            "window": window,
            "expected_channels": ["hvac", "lab"],
            "reported_loss_kwh": 0.0,
            "intervals": [
                {"ts": "2026-01-01T00:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
                {"ts": "2026-01-01T01:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
            ],
        }
        # Conservation residual is 200.0 - 196.0 = 4.0 kWh: loose (5.0) passes, tight (1.0) violates!
        spec_loose_doc = {
            "site_id": "site_alpha", "unit": "kWh", "window": window,
            "expected_channels": ["hvac", "lab"], "tolerance_kwh": 5.0,
        }
        spec_tight_doc = {
            "site_id": "site_alpha", "unit": "kWh", "window": window,
            "expected_channels": ["hvac", "lab"], "tolerance_kwh": 1.0,
        }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_path = root / "raw.json"
            spec_loose_path = root / "spec_loose.json"
            spec_tight_path = root / "spec_tight.json"
            raw_path.write_text(json.dumps(raw_doc), encoding="utf-8")
            spec_loose_path.write_text(json.dumps(spec_loose_doc), encoding="utf-8")
            spec_tight_path.write_text(json.dumps(spec_tight_doc), encoding="utf-8")

            with s35._ConfirmedWorkspaceRun(
                root / "run_meter",
                root / "state",
                run_key="p23b1-meter-closed-loop",
                spec={
                    **s35._goal_spec(
                        project="p23b1-meter",
                        input_files=[
                            {"path": str(raw_path), "role": "raw_telemetry", "object_type": "meter.raw_telemetry/1"},
                            {"path": str(spec_loose_path), "role": "meter_spec", "object_type": "meter.spec/1"},
                            {"path": str(spec_tight_path), "role": "meter_spec", "object_type": "meter.spec/1"},
                        ],
                    ),
                    "run_budget": s35._BIG_BUDGET,
                    "workspace_budget": s35._WS_BUDGET,
                    "capabilities": ["meter-telemetry-ingest@3", "meter-energy-balance@3"],
                },
            ) as s:
                raw_ref, spec_loose_ref, spec_tight_ref = s.materials[0], s.materials[1], s.materials[2]
                for ref, tag in ((raw_ref, "r-raw"), (spec_loose_ref, "r-loose"), (spec_tight_ref, "r-tight")):
                    s.read_json_artifact(s.lead, ref, tag)

                # Step 1: Run meter-telemetry-ingest@3 ONCE
                s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": make_draft(
                            {**make_branch("b_meter"), "hypothesis": "Meter conservation", "budget_limits": s35._BRANCH_BUDGET},
                            {
                                "op": "add_node",
                                "node": "local:ingest",
                                "branch": "local:b_meter",
                                "capability": "meter-telemetry-ingest@3",
                                "inputs": [{"role": "raw_telemetry", "ref": raw_ref}],
                                "parameters": {},
                                "depends_on": [],
                                "question": "Normalize raw meter telemetry once",
                            },
                            evidence=[raw_ref],
                            watches=[{"event": "job_settled", "subject_ref": "local:ingest"}],
                        )
                    },
                    "dec-ingest",
                )
                s35._wait_for_jobs(s)

                # Step 2: Discover meter.time_series/1 via gx_task_context(objects=...) and verify type_source='method_contract'
                lead2 = s.next_actor("run")
                obj_page = s.call(lead2, "gx_task_context", {"objects": {"object_type": "meter.time_series/1"}}, "ctx-obj-ts")
                self.assertEqual(len(obj_page["items"]), 1)
                ts_item = obj_page["items"][0]
                ts_ref = ts_item["artifact_ref"]
                self.assertEqual(ts_item["object_type"], "meter.time_series/1")
                self.assertFalse(ts_item["derived"])
                self.assertEqual(ts_item["type_source"], "method_contract")
                self.assertEqual(ts_item["source_summary"]["producer_capability"], "meter-telemetry-ingest@3")
                ts_sha = ArtifactService(s.conn).describe(ts_ref)["sha256"]

                # Step 3: Discover consumer via gx_query_catalog(consumes="meter.time_series/1")
                cat_cons = s.call(lead2, "gx_query_catalog", {"kind": "method", "consumes": "meter.time_series/1"}, "cat-cons-ts")
                bal_card = next(i for i in cat_cons["items"] if i["reference"] == "meter-energy-balance@3")
                self.assertEqual(bal_card["matching_input_slots"], ["telemetry_series"])
                self.assertTrue(bal_card["execution_granted"])

                # Step 4 (Consumer 1): meter-energy-balance@3 with loose spec
                s.read_json_artifact(lead2, ts_ref, "r-ts")
                branch_id = s.conn.execute("SELECT branch_id FROM v6_branches WHERE run_id=? LIMIT 1", (s.run_id,)).fetchone()[0]
                s.call(
                    lead2,
                    v6_native.DECIDE,
                    {
                        "decision": make_draft(
                            {
                                "op": "add_node",
                                "node": "local:bal_loose",
                                "branch": branch_id,
                                "capability": "meter-energy-balance@3",
                                "inputs": [
                                    {"role": "telemetry_series", "ref": ts_ref},
                                    {"role": "meter_spec", "ref": spec_loose_ref},
                                ],
                                "parameters": {},
                                "depends_on": [],
                                "question": "Evaluate conservation under loose tolerance",
                            },
                            evidence=[ts_ref, spec_loose_ref],
                            watches=[{"event": "job_settled", "subject_ref": "local:bal_loose"}],
                        )
                    },
                    "dec-bal-loose",
                )
                s35._wait_for_jobs(s)

                # Step 5 (Consumer 2 — independent second consumer, 0 producer edits!):
                # gx_python_transform consumes the exact same meter.time_series/1 artifact_ref
                lead3 = s.next_actor("run")
                consumer2 = s.call(
                    lead3,
                    "gx_python_transform",
                    {
                        "inputs": [ts_ref],
                        "output_filename": "channel_shares.json",
                        "output_object_type": "meter.channel_shares/1",
                        "code": (
                            "import json\nfrom pathlib import Path\n"
                            "d = json.loads(Path(INPUTS[0]['path']).read_text())\n"
                            "subs = d['submeter_kwh_by_id']\n"
                            "tot = sum(subs.values())\n"
                            "Path(OUTPUT_PATH).write_text(json.dumps({'shares': {k: round(v/tot, 4) for k, v in subs.items()}}))\n"
                        ),
                    },
                    "consumer2-shares",
                )
                shares_doc = ArtifactService(s.conn).read_json(consumer2["artifact_ref"])
                self.assertAlmostEqual(shares_doc["shares"]["hvac"], 120.0 / 196.0, places=3)

                # Step 6 (M4 Single-Source Local Rerun): Swap ONLY meter.spec/1 (loose -> tight);
                # ingest is NOT re-run (count stays 1!), balance binds exact same ts_ref, verdict flips!
                s.call(
                    lead3,
                    v6_native.DECIDE,
                    {
                        "decision": make_draft(
                            {
                                "op": "add_node",
                                "node": "local:bal_tight",
                                "branch": branch_id,
                                "capability": "meter-energy-balance@3",
                                "inputs": [
                                    {"role": "telemetry_series", "ref": ts_ref},
                                    {"role": "meter_spec", "ref": spec_tight_ref},
                                ],
                                "parameters": {},
                                "depends_on": [],
                                "question": "Re-evaluate conservation under tight tolerance reusing ingest",
                            },
                            evidence=[ts_ref, spec_tight_ref],
                            watches=[{"event": "job_settled", "subject_ref": "local:bal_tight"}],
                        )
                    },
                    "dec-bal-tight",
                )
                s35._wait_for_jobs(s)

                ingest_count = s.conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE run_id=? AND capability_id='meter-telemetry-ingest'",
                    (s.run_id,),
                ).fetchone()[0]
                self.assertEqual(ingest_count, 1)  # Unaffected ingest preserved 100%!

                bal_rows = s.conn.execute(
                    "SELECT a.artifact_ref FROM jobs j "
                    "JOIN artifacts a ON a.job_id=j.job_id AND a.run_id=j.run_id "
                    "WHERE j.run_id=? AND j.capability_id='meter-energy-balance' "
                    "AND json_extract(a.provenance_json,'$.output_name')='balance.json' "
                    "ORDER BY j.created_at ASC",
                    (s.run_id,),
                ).fetchall()
                self.assertEqual(len(bal_rows), 2)
                assets = ArtifactService(s.conn)
                bal1_doc = assets.read_json(bal_rows[0]["artifact_ref"])
                bal2_doc = assets.read_json(bal_rows[1]["artifact_ref"])
                self.assertEqual(assets.describe(ts_ref)["sha256"], ts_sha)
                self.assertNotEqual(bal1_doc["status"], bal2_doc["status"])

                # Codex P1-5: verified_object MUST NOT widen MethodContext._refs to hidden producer inputs!
                scoped_ctx = v6_method_context.MethodContext(s.conn, s.run_id, [ts_ref], visible_refs={ts_ref})
                with self.assertRaises(ScopeDenied):
                    scoped_ctx.read_bytes(raw_ref)
                _, meta_vo = scoped_ctx.verified_object(ts_ref, "meter.time_series/1")
                self.assertEqual(meta_vo["capability_version"], "meter-telemetry-ingest@3")
                with self.assertRaises(ScopeDenied):
                    scoped_ctx.read_bytes(raw_ref)

                # Codex P1-3: manifest completion_sha256 tamper fails closed AND pre-SUCCEEDED cursor hides method_contract
                ts_jid = assets.describe(ts_ref)["job_id"]
                pub_seq = s.conn.execute(
                    "SELECT MIN(event_id) FROM events WHERE run_id=? AND kind='artifact.published' AND subject_id=?",
                    (s.run_id, ts_ref),
                ).fetchone()[0]
                succ_seq = s.conn.execute(
                    "SELECT MIN(event_id) FROM events WHERE run_id=? AND subject_kind='job' AND subject_id=? "
                    "AND kind='job.transition' AND new_state='SUCCEEDED'",
                    (s.run_id, ts_jid),
                ).fetchone()[0]
                if pub_seq < succ_seq:
                    pre_rec = authorized_object_type_records(s.conn, s.run_id, [ts_ref], include_derived=True, as_of_seq=pub_seq)
                    self.assertNotEqual(pre_rec[ts_ref]["type_source"], "method_contract")
                orig_csha = s.conn.execute(
                    "SELECT completion_sha256 FROM p0_execution_manifests WHERE job_id=?", (ts_jid,)
                ).fetchone()[0]
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE p0_execution_manifests SET completion_sha256=? WHERE job_id=?", ("0" * 64, ts_jid)
                    )
                tamp_rec = authorized_object_type_records(s.conn, s.run_id, [ts_ref], include_derived=True)
                self.assertNotEqual(tamp_rec[ts_ref]["type_source"], "method_contract")
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE p0_execution_manifests SET completion_sha256=? WHERE job_id=?", (orig_csha, ts_jid)
                    )

                # Real cross-Goal Meter successor transfer + object discovery + cross-Goal parent retraction (Codex P1-1, P2-4)
                from gx_core.p0 import conversation, conversation_delivery, v62_outputs
                lead4 = s.next_actor("run")
                s.call(
                    lead4,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Close parent meter run cleanly",
                            "evidence_refs": [ts_ref, spec_loose_ref],
                            "ops": [{"op": "close_run", "summary": "Meter run closed.", "claim_refs": [], "unresolved": []}],
                        }
                    },
                    "dec-close-meter",
                )
                s.advance()
                rec_ts = next(o for o in v62_outputs.published_outputs(s.conn, s.run_id, ts_jid) if o["artifact_ref"] == ts_ref)
                pin = {
                    "artifact_ref": ts_ref, "job_id": ts_jid, "role": "telemetry_series",
                    "sha256": ts_sha, "output_name": rec_ts["output_name"],
                }
                conversation.send(
                    s.conn, s.run_id, "Inspect transferred meter series", "msg-meter-succ",
                    successor={
                        "parent_outputs": [pin],
                        "parent_material_refs": [spec_loose_ref],
                        "input_files": [
                            {"path": str(spec_tight_path), "role": "new_spec", "object_type": "meter.spec/1"},
                            {"path": str(spec_loose_path), "role": "dup_spec", "object_type": "meter.spec/1"},
                        ],
                    },
                )
                opts = json.loads(
                    s.conn.execute("SELECT successor_json FROM p0_conversation_messages WHERE message_id='msg-meter-succ'").fetchone()[0]
                )
                child_rid = conversation_delivery.start_successor(
                    s.conn, s.state, s.run_id, "msg-meter-succ", "Inspect transferred meter series", opts, native_owner=True,
                )["run_id"]
                child_inputs = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (child_rid,)).fetchone()[0])
                # Codex P2-4: local item in selected_materials preserves object_type!
                sel_by_role = {m["role"]: m for m in child_inputs["inputs"]["p0_spec"]["predecessor"]["selected_materials"]}
                self.assertEqual(sel_by_role["telemetry_series"]["object_type"], "meter.time_series/1")
                self.assertEqual(sel_by_role["new_spec"]["object_type"], "meter.spec/1")
                child_ts_ref = next(f["artifact_ref"] for f in child_inputs["files"] if f["role"] == "telemetry_series")
                child_spec_xfer = next(f["artifact_ref"] for f in child_inputs["files"] if f["role"] == "meter_spec")
                child_spec_dup = next(f["artifact_ref"] for f in child_inputs["files"] if f["role"] == "dup_spec")
                self.assertNotEqual(child_spec_xfer, child_spec_dup)
                self.assertEqual(assets.describe(child_spec_xfer)["sha256"], assets.describe(child_spec_dup)["sha256"])

                # Claude §6.4 + Codex P1-1: Real child Goal object discovery + live replay + cross-Goal retraction
                # keeps independent same-SHA copy while excluding retracted transferred original!
                from gx_core.p0 import object_discovery, roots as p0_roots, v6_goal
                v6_goal.ensure_task(s.conn, child_rid)
                child_task_id = s.conn.execute(
                    "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
                    (child_rid,),
                ).fetchone()[0]
                child_roots = p0_roots.Roots(s.conn, run_id=child_rid, cwd=s.roots.cwd)
                child_lead_row = dict(child_roots._claim(child_task_id))
                child_ts_page = object_discovery.query_authorized_objects(
                    s.conn, child_lead_row, {"object_type": "meter.time_series/1"},
                )
                self.assertEqual([o["artifact_ref"] for o in child_ts_page["items"]], [child_ts_ref])
                child_spec_page = object_discovery.query_authorized_objects(
                    s.conn, child_lead_row, {"object_type": "meter.spec/1"},
                )
                spec_refs_before = {o["artifact_ref"] for o in child_spec_page["items"]}
                self.assertIn(child_spec_xfer, spec_refs_before)
                self.assertIn(child_spec_dup, spec_refs_before)
                object_discovery.check_live_receipt(s.conn, child_lead_row, child_spec_page)

                child_ctx = v6_method_context.MethodContext(s.conn, child_rid, [child_ts_ref])
                _, child_vo = child_ctx.verified_object(child_ts_ref, "meter.time_series/1")
                self.assertEqual(child_vo["source_kind"], "transferred_output")

                # Codex R03 P1: bind child Lead and prepare explicit-input modules BEFORE retractions
                # (split into Case A: spec_loose_ref retracted; Case B: raw_ref retracted; plus dup_spec control)
                from gx_core.errors import StaleRevision
                from gx_core.p0 import v62_modules
                child_thread = child_lead_row["thread_id"] or child_roots._bind(
                    child_lead_row, {"id": "script-child-" + child_lead_row["lease_id"], "cwd": child_lead_row["cwd"], "source": "appServer"}
                )
                child_turn = "turn-child-" + child_lead_row["lease_id"]
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,"
                        "human,interrupt,state,method,turn_id) VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start',?)",
                        (
                            child_rid, child_turn, child_thread, child_lead_row["task_id"],
                            ids.sha256_of_obj(child_lead_row["brief"]), child_turn,
                        ),
                    )
                    store.append_event(
                        s.conn, run_id=child_rid, kind="gx.native_input.assigned",
                        subject_kind="native_input", subject_id=child_turn, actor=child_thread,
                        payload={"task_id": child_lead_row["task_id"], "attempt": child_lead_row["attempt"], "thread_id": child_thread},
                    )
                plan_child_spec = v62_modules.prepare_open(
                    s.conn, run_id=child_rid, task_id=child_lead_row["task_id"], lease_id=child_lead_row["lease_id"],
                    thread_id=child_thread, turn_id=child_turn, call_id="child-open-spec-race",
                    payload={
                        "module_id": "ad_hoc", "module_version": "1", "focus": "Inspect transferred spec",
                        "expected_delivery": "Report", "round": 1, "input_refs": [child_spec_xfer], "capabilities": [],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 2}, "operation_key": "child-open-spec-race",
                    },
                )
                child_roots.active_turns[child_thread] = child_turn
                plan_child_ts = v62_modules.prepare_open(
                    s.conn, run_id=child_rid, task_id=child_lead_row["task_id"], lease_id=child_lead_row["lease_id"],
                    thread_id=child_thread, turn_id=child_turn, call_id="child-open-ts-race",
                    payload={
                        "module_id": "ad_hoc", "module_version": "1", "focus": "Inspect transferred time series",
                        "expected_delivery": "Report", "round": 1, "input_refs": [child_ts_ref], "capabilities": [],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 2}, "operation_key": "child-open-ts-race",
                    },
                )
                # Codex R04 P1: before parent raw_ref retraction, run a real gx_python_transform on
                # child_ts_ref (with op_key) and prepare a second transform plan for commit-race testing.
                xf_code_bytes = (
                    "import json; from pathlib import Path\n"
                    "n = len(Path(INPUTS[0]['path']).read_bytes())\n"
                    "print('checked-bytes', n)\n"
                    "Path(OUTPUT_PATH).write_text(json.dumps({'bytes': n}), encoding='utf-8')\n"
                )
                def _child_xf(call_id: str, args: dict):
                    return child_roots._call({
                        "threadId": child_thread,
                        "turnId": child_turn,
                        "tool": "gx_python_transform",
                        "arguments": args,
                        "callId": call_id,
                    })

                child_xf_res = _child_xf(
                    "child-xf-call-1",
                    {
                        "inputs": [child_ts_ref],
                        "code": xf_code_bytes,
                        "output_filename": "child_ts_bytes.json",
                        "operation_key": "child-xf-op-1",
                    },
                )
                self.assertTrue(child_xf_res["artifact_ref"])
                child_xf_prepared = python_transform.prepare(
                    s.conn,
                    run_id=child_rid,
                    task_id=child_lead_row["task_id"],
                    lease_id=child_lead_row["lease_id"],
                    thread_id=child_thread,
                    turn_id=child_turn,
                    call_id="child-xf-prep-race",
                    args={
                        "inputs": [child_ts_ref],
                        "code": xf_code_bytes,
                        "output_filename": "child_ts_bytes_race.json",
                        "operation_key": "child-xf-op-race",
                    },
                )

                # Case A: Retract parent spec_loose_ref in parent run: child local retracted_source_refs stays empty,
                # yet child object_discovery, check_live_receipt, bind_inputs, AND explicit module open (prepare & commit)
                # MUST reject child_spec_xfer while keeping independent same-SHA child_spec_dup!
                loose_bytes = assets.read_bytes(spec_loose_ref)
                with store.transaction(s.conn):
                    sid_loose = v62_sources.persist_index(
                        s.conn, s.run_id, spec_loose_ref, assets.describe(spec_loose_ref)["sha256"], "spec_loose.json", "text",
                        len(loose_bytes), {}, v62_sources.document_index(loose_bytes, "text"),
                    )
                    store.transition(s.conn, machine="source", subject_id=sid_loose, to_state="RETRACTED", actor="observer")
                self.assertEqual(list(v62_sources.retracted_source_refs(s.conn, child_rid)), [])
                with self.assertRaises(ScopeDenied):
                    object_discovery.check_live_receipt(s.conn, child_lead_row, child_spec_page)
                child_spec_after = object_discovery.query_authorized_objects(
                    s.conn, child_lead_row, {"object_type": "meter.spec/1"},
                )
                spec_refs_after = {o["artifact_ref"] for o in child_spec_after["items"]}
                self.assertNotIn(child_spec_xfer, spec_refs_after)
                self.assertIn(child_spec_dup, spec_refs_after)  # Independent same-SHA copy preserved!
                # Codex R03 P1 Case A (explicit module open on retracted child_spec_xfer):
                with self.assertRaises(StaleRevision):
                    v62_modules.commit_open(s.conn, plan_child_spec)
                self.assertIsNone(
                    s.conn.execute("SELECT 1 FROM v62_modules WHERE run_id=? AND open_key='child-open-spec-race'", (child_rid,)).fetchone()
                )
                with self.assertRaises(ScopeDenied) as prep_spec_ret:
                    v62_modules.prepare_open(
                        s.conn, run_id=child_rid, task_id=child_lead_row["task_id"], lease_id=child_lead_row["lease_id"],
                        thread_id=child_thread, turn_id=child_turn, call_id="child-open-spec-fresh",
                        payload={
                            "module_id": "ad_hoc", "module_version": "1", "focus": "Fresh check on retracted spec",
                            "expected_delivery": "Report", "round": 1, "input_refs": [child_spec_xfer], "capabilities": [],
                            "sub_budget": {"api_calls": 4, "worker_tasks": 2}, "operation_key": "child-open-spec-fresh",
                        },
                    )
                self.assertEqual(prep_spec_ret.exception.details, {"reason": "source_retracted", "artifact_ref": child_spec_xfer})
                # Independent same-SHA copy child_spec_dup MUST succeed opening a module!
                plan_dup_ok = v62_modules.prepare_open(
                    s.conn, run_id=child_rid, task_id=child_lead_row["task_id"], lease_id=child_lead_row["lease_id"],
                    thread_id=child_thread, turn_id=child_turn, call_id="child-open-dup-ok",
                    payload={
                        "module_id": "ad_hoc", "module_version": "1", "focus": "Open module on independent dup_spec",
                        "expected_delivery": "Report", "round": 1, "input_refs": [child_spec_dup], "capabilities": [],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 2}, "operation_key": "child-open-dup-ok",
                    },
                )
                dup_opened = v62_modules.commit_open(s.conn, plan_dup_ok)
                self.assertTrue(dup_opened["module_instance_id"])

                # Codex R02 P1-1: general v6_jobs.bind_inputs MUST reject cross-Goal retracted child_spec_xfer
                # (both writable=False and writable=True) while allowing independent same-SHA child_spec_dup!
                from gx_core.capabilities import registry as cap_reg
                bal_cap = cap_reg.candidate(s.conn, "meter-energy-balance@3")
                for w_flag in (False, True):
                    with self.assertRaises(ScopeDenied) as bind_ret:
                        v6_jobs.bind_inputs(
                            s.conn, child_rid, "meter-energy-balance@3", bal_cap,
                            [child_ts_ref, child_spec_xfer], {}, writable=w_flag,
                        )
                    self.assertEqual(bind_ret.exception.details, {"reason": "source_retracted", "artifact_ref": child_spec_xfer})
                bound_dup, _ = v6_jobs.bind_inputs(
                    s.conn, child_rid, "meter-energy-balance@3", bal_cap,
                    [child_ts_ref, child_spec_dup], {}, writable=False,
                )
                self.assertEqual(bound_dup, {"telemetry_series": child_ts_ref, "meter_spec": child_spec_dup})

                # Case B: Cross-Goal retraction of parent raw_ref MUST reject child verified_object (without
                # leaking hidden raw_ref!), drop child_ts_ref from query_authorized_objects & check_live_receipt,
                # reject bind_inputs, reject explicit module open (prepare & commit), AND reject consumer2 transform!
                raw_bytes = assets.read_bytes(raw_ref)
                with store.transaction(s.conn):
                    sid_raw = v62_sources.persist_index(
                        s.conn, s.run_id, raw_ref, assets.describe(raw_ref)["sha256"], "raw.json", "text",
                        len(raw_bytes), {}, v62_sources.document_index(raw_bytes, "text"),
                    )
                    store.transition(s.conn, machine="source", subject_id=sid_raw, to_state="RETRACTED", actor="observer")
                with self.assertRaises(ScopeDenied) as xret:
                    child_ctx.verified_object(child_ts_ref, "meter.time_series/1")
                self.assertEqual(xret.exception.details, {"reason": "source_retracted", "artifact_ref": child_ts_ref})
                self.assertNotIn(raw_ref, str(xret.exception))
                self.assertEqual(
                    object_discovery.query_authorized_objects(
                        s.conn, child_lead_row, {"object_type": "meter.time_series/1"},
                    )["items"],
                    [],
                )
                with self.assertRaises(ScopeDenied):
                    object_discovery.check_live_receipt(s.conn, child_lead_row, child_ts_page)
                with self.assertRaises(ScopeDenied) as bind_ts_ret:
                    v6_jobs.bind_inputs(
                        s.conn, child_rid, "meter-energy-balance@3", bal_cap,
                        [child_ts_ref, child_spec_dup], {}, writable=False,
                    )
                self.assertEqual(bind_ts_ret.exception.details, {"reason": "source_retracted", "artifact_ref": child_ts_ref})
                # Codex R03 P1 Case B (explicit module open on retracted child_ts_ref):
                with self.assertRaises(StaleRevision):
                    v62_modules.commit_open(s.conn, plan_child_ts)
                self.assertIsNone(
                    s.conn.execute("SELECT 1 FROM v62_modules WHERE run_id=? AND open_key='child-open-ts-race'", (child_rid,)).fetchone()
                )
                with self.assertRaises(ScopeDenied) as prep_ts_ret:
                    v62_modules.prepare_open(
                        s.conn, run_id=child_rid, task_id=child_lead_row["task_id"], lease_id=child_lead_row["lease_id"],
                        thread_id=child_thread, turn_id=child_turn, call_id="child-open-ts-fresh",
                        payload={
                            "module_id": "ad_hoc", "module_version": "1", "focus": "Fresh check on retracted ts",
                            "expected_delivery": "Report", "round": 1, "input_refs": [child_ts_ref], "capabilities": [],
                            "sub_budget": {"api_calls": 4, "worker_tasks": 2}, "operation_key": "child-open-ts-fresh",
                        },
                    )
                self.assertEqual(prep_ts_ret.exception.details, {"reason": "source_retracted", "artifact_ref": child_ts_ref})
                # Codex R03 §1: python_transform.require_no_retracted_transforms catches consumer2 derived from ts_ref!
                with self.assertRaises(ScopeDenied) as c2_ret:
                    python_transform.require_no_retracted_transforms(s.conn, s.run_id, [consumer2["artifact_ref"]])
                self.assertEqual(
                    c2_ret.exception.details,
                    {"reason": "derived_origin_retracted", "artifact_ref": consumer2["artifact_ref"]},
                )
                # Codex R04 P1: ALL FOUR child gx_python_transform paths on cross-Goal retracted child_ts_ref
                # MUST reject with zero new p0_derived_transforms rows, while independent child_spec_dup still works!
                xf_count_before = s.conn.execute(
                    "SELECT COUNT(*) FROM p0_derived_transforms WHERE run_id=?", (child_rid,)
                ).fetchone()[0]
                # (1) Exact same call_id replay via child_roots._call -> rejected by check_live_receipt
                with self.assertRaises(ScopeDenied):
                    _child_xf(
                        "child-xf-call-1",
                        {
                            "inputs": [child_ts_ref],
                            "code": xf_code_bytes,
                            "output_filename": "child_ts_bytes.json",
                            "operation_key": "child-xf-op-1",
                        },
                    )
                # (2) New call_id + same operation_key -> rejected by prepare / _match_idempotent
                with self.assertRaises(ScopeDenied) as xf_idem_err:
                    _child_xf(
                        "child-xf-call-idem",
                        {
                            "inputs": [child_ts_ref],
                            "code": xf_code_bytes,
                            "output_filename": "child_ts_bytes.json",
                            "operation_key": "child-xf-op-1",
                        },
                    )
                self.assertEqual(xf_idem_err.exception.details, {"reason": "source_retracted", "artifact_ref": child_ts_ref})
                # (3) Fresh operation_key call -> rejected by prepare
                with self.assertRaises(ScopeDenied) as xf_new_err:
                    _child_xf(
                        "child-xf-call-fresh",
                        {
                            "inputs": [child_ts_ref],
                            "code": xf_code_bytes,
                            "output_filename": "child_ts_bytes_fresh.json",
                            "operation_key": "child-xf-op-fresh",
                        },
                    )
                self.assertEqual(xf_new_err.exception.details, {"reason": "source_retracted", "artifact_ref": child_ts_ref})
                # (4) Commit of pre-retraction prepared transform plan -> rejected inside commit
                with self.assertRaises(ScopeDenied) as xf_commit_err:
                    with store.transaction(s.conn):
                        python_transform.commit(s.conn, child_xf_prepared)
                self.assertEqual(xf_commit_err.exception.details, {"reason": "source_retracted", "artifact_ref": child_ts_ref})
                # Zero new p0_derived_transforms rows created!
                xf_count_after = s.conn.execute(
                    "SELECT COUNT(*) FROM p0_derived_transforms WHERE run_id=?", (child_rid,)
                ).fetchone()[0]
                self.assertEqual(xf_count_after, xf_count_before)
                # Independent same-SHA child_spec_dup STILL computes cleanly!
                dup_xf_res = _child_xf(
                    "child-xf-dup-ok",
                    {
                        "inputs": [child_spec_dup],
                        "code": xf_code_bytes,
                        "output_filename": "child_dup_bytes.json",
                        "operation_key": "child-xf-op-dup-ok",
                    },
                )
                self.assertTrue(dup_xf_res["artifact_ref"])

                # Codex R05 P1: Disconnect recovery (_send_saved_turn) MUST block retracted transform
                # receipts (parent-retracted, output-only-retracted on inputs=[], and mixed batches)
                # under BOTH terminal=False and terminal=True with ZERO deliver() calls, while clean
                # independent copy & normal gx_read_artifact JSON continue recovering cleanly!
                pure_code = (
                    "import json; from pathlib import Path\n"
                    "print('pure-secret', 42)\n"
                    "Path(OUTPUT_PATH).write_text(json.dumps({'v': 42}), encoding='utf-8')\n"
                )
                pure_res = _child_xf(
                    "child-xf-pure-1",
                    {
                        "inputs": [],
                        "code": pure_code,
                        "output_filename": "child_pure.json",
                        "operation_key": "child-xf-op-pure",
                    },
                )
                pure_out_ref = pure_res["artifact_ref"]
                # Zero-parent pure transform reuse works before retraction
                pure_reuse = _child_xf(
                    "child-xf-pure-reuse-ok",
                    {
                        "inputs": [],
                        "code": pure_code,
                        "output_filename": "child_pure.json",
                        "operation_key": "child-xf-op-pure",
                    },
                )
                self.assertTrue(pure_reuse.get("reused"))
                # Plain gx_read_artifact JSON call (must NOT be misclassified as transform receipt)
                child_roots._call({
                    "threadId": child_thread,
                    "turnId": child_turn,
                    "tool": "gx_read_artifact",
                    "arguments": {"ref": child_spec_dup},
                    "callId": "child-read-dup-1",
                })
                # Retract ONLY the pure transform output artifact (inputs=[] has no parent!)
                pure_bytes = assets.read_bytes(pure_out_ref)
                with store.transaction(s.conn):
                    sid_pure = v62_sources.persist_index(
                        s.conn, child_rid, pure_out_ref, assets.describe(pure_out_ref)["sha256"], "child_pure.json", "text",
                        len(pure_bytes), {}, v62_sources.document_index(pure_bytes, "text"),
                    )
                    store.transition(s.conn, machine="source", subject_id=sid_pure, to_state="RETRACTED", actor="observer")

                delivered_msgs: list[tuple[str, str]] = []

                class _RecDelivery:
                    def __init__(self):
                        self._rows: dict[str, dict] = {}

                    def _get(self, ev):
                        return self._rows.get(ev)

                    def deliver(self, tid, text, *, event_id):
                        delivered_msgs.append((tid, text))
                        row_d = {"event_id": event_id, "thread_id": tid, "state": "pending", "turn_id": "rec-turn-1"}
                        self._rows[event_id] = row_d
                        return row_d

                orig_delivery = child_roots.delivery
                child_roots.delivery = _RecDelivery()
                try:
                    child_binding = child_roots._binding(child_thread)
                    for term_flag in (False, True):
                        # (a) Parent-retracted transform receipt (single & mixed batch) -> ScopeDenied, 0 delivers
                        for call_batch in (["child-xf-call-1"], ["child-xf-dup-ok", "child-xf-call-1"]):
                            with self.assertRaises(ScopeDenied) as rec_parent_err:
                                child_roots._send_saved_turn(child_binding, child_turn, call_batch, terminal=term_flag)
                            self.assertEqual(
                                rec_parent_err.exception.details,
                                {"reason": "source_retracted", "artifact_ref": child_ts_ref},
                            )
                        # (b) Output-only-retracted pure transform receipt (single & mixed batch) -> ScopeDenied, 0 delivers
                        for call_batch in (["child-xf-pure-1"], ["child-xf-dup-ok", "child-xf-pure-1"]):
                            with self.assertRaises(ScopeDenied) as rec_out_err:
                                child_roots._send_saved_turn(child_binding, child_turn, call_batch, terminal=term_flag)
                            self.assertEqual(
                                rec_out_err.exception.details,
                                {"reason": "derived_origin_retracted", "artifact_ref": pure_out_ref},
                            )
                    self.assertEqual(len(delivered_msgs), 0)
                    # (c) Clean independent copy + normal gx_read_artifact JSON recover & deliver cleanly!
                    child_roots._send_saved_turn(
                        child_binding, child_turn, ["child-xf-dup-ok", "child-read-dup-1"], terminal=False,
                    )
                    self.assertEqual(len(delivered_msgs), 1)
                finally:
                    child_roots.delivery = orig_delivery

    def test_06_literature_cross_plugin_arxiv_to_original_and_successor_cross_goal_adoption_m1_m3(self):
        """Items 2 & 4 (M1 + M3): arxiv-search@2 -> literature-original@5 cross-plugin handoff
        works without producer whitelist; duplicate record_key & spoofed/unverified candidates
        are rejected; real successor._output_materials preserves object_type across Goals and
        ctx.verified_object accepts sealed transferred candidate_set/2 while rejecting ambiguous transfers.
        """
        from importlib import import_module
        import sys
        from gx_core.plugins import loader as plugin_loader
        from tests import test_step35_phase20_20b_hybrid_m3_m4 as s35

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seed_file = root / "seed.txt"
            seed_file.write_text("Literature query seed\n", encoding="utf-8")
            with s35._ConfirmedWorkspaceRun(
                root / "run1_lit",
                root / "state",
                run_key="p23b1-lit-run1",
                spec={
                    **s35._goal_spec(
                        project="p23b1-lit",
                        input_files=[{"path": str(seed_file), "role": "notes"}],
                    ),
                    "run_budget": s35._BIG_BUDGET,
                    "workspace_budget": s35._WS_BUDGET,
                    "capabilities": ["arxiv-search@2", "literature-original@6", "meter-telemetry-ingest@3"],
                },
            ) as s1:
                conn, rid1 = s1.conn, s1.run_id
                with store.transaction(conn):
                    rid2 = records.create_run(conn, objective="Run 2 successor", project_ref="p23b1-lit", actor="pi")

                arxiv_manifest_sha = conn.execute(
                    "SELECT manifest_sha256 FROM capabilities WHERE capability_id='arxiv-search' AND version='2'",
                ).fetchone()[0]

                # Create a verified SUCCEEDED arxiv-search@2 job output in Run 1 with 2 distinct candidates
                cand_doc = {
                    "schema": "gx.scholarly-candidates/2",
                    "query": "protein folding benchmark",
                    "candidates": [
                        {
                            "record_key": "arxiv:2401.12345v2",
                            "article_type": "preprint",
                            "version": "v2",
                            "title": "Benchmark Study A",
                            "canonical_ids": {"arxiv_id": "2401.12345v2"},
                            "records": [{"source": "arxiv", "arxiv_id": "2401.12345v2"}],
                        },
                        {
                            "record_key": "arxiv:2402.99999v1",
                            "article_type": "preprint",
                            "version": "v1",
                            "title": "Benchmark Study B",
                            "canonical_ids": {"arxiv_id": "2402.99999v1"},
                            "records": [{"source": "arxiv", "arxiv_id": "2402.99999v1"}],
                        },
                    ],
                }
                dup_cand_doc = {
                    **cand_doc,
                    "candidates": [cand_doc["candidates"][0], {**cand_doc["candidates"][0], "title": "Duplicate Key"}],
                }
                assets = ArtifactService(conn)
                job_id = ids.new_id("job")
                cand_art = assets.publish_bytes(
                    namespace=f"{rid1}/jobs/{job_id}",
                    rel_path="candidates.json",
                    kind="file:scholarly_candidates",
                    media_type="application/json",
                    data=ids.canonical_json(cand_doc).encode("utf-8"),
                    run_id=rid1,
                    job_id=job_id,
                    origin="JOB_OUTPUT",
                    actor="worker",
                    provenance={"output_name": "candidates.json", "job_id": job_id, "object_type": "literature.candidate_set/2"},
                )
                adm = {
                    "job_id": job_id,
                    "run_id": rid1,
                    "owner": {},
                    "capability": {"id": "arxiv-search", "version": "2", "sha256": arxiv_manifest_sha},
                    "inputs": [],
                    "input_manifest": {"artifact_ref": cand_art.artifact_ref, "sha256": cand_art.sha256},
                    "reproducibility": {"level": "external_live"},
                    "provenance_cursor": 1,
                    "source": {"files": {}},
                    "model": {"weights": []},
                }
                adm_sha = ids.sha256_of_obj(adm)
                comp = {
                    "job_id": job_id,
                    "admission_sha256": adm_sha,
                    "status": "SUCCEEDED",
                    "logs": [],
                    "outputs": [{
                        "output_name": "candidates.json",
                        "artifact_ref": cand_art.artifact_ref,
                        "sha256": cand_art.sha256,
                        "runner_sha256": cand_art.sha256,
                        "bytes": cand_art.bytes,
                        "kind": "file:scholarly_candidates",
                        "nature": "observed",
                        "source_inputs": [],
                    }],
                }
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,status,"
                        "idempotency_key,submit_intent_json,input_manifest_ref,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (job_id, rid1, "arxiv-search", "2", "SUCCEEDED",
                         f"idem_{job_id}", "{}", cand_art.artifact_ref, clock.now_iso()),
                    )
                    conn.execute(
                        "INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256,completion_json,completion_sha256) "
                        "VALUES(?,?,?,?,?)",
                        (job_id, ids.canonical_json(adm), adm_sha, ids.canonical_json(comp), ids.sha256_of_obj(comp)),
                    )

                # Verify authorized_object_type_records marks cand_art as type_source='method_contract', derived=False
                rec1 = authorized_object_type_records(conn, rid1, [cand_art.artifact_ref], include_derived=True)
                self.assertEqual(rec1[cand_art.artifact_ref], {
                    "object_type": "literature.candidate_set/2",
                    "derived": False,
                    "type_source": "method_contract",
                })

                pub_prov = plugin_goal.method(conn, rid1, "literature-original@6")
                self.assertIsNotNone(pub_prov)

                # 1) Planning-time cross-plugin check: arxiv-search@2 ACCEPTED, unrelated meter-telemetry-ingest@3 REJECTED!
                ctx_plan = v6_method_context.MethodContext(conn, rid1, ["node_arxiv"])
                pub_prov.validate(
                    ctx_plan, "literature-original@6", ["node_arxiv"],
                    {"record_key": "arxiv:2401.12345v2"}, producers={"node_arxiv": "arxiv-search@2"},
                )
                with self.assertRaises(ValueError):
                    pub_prov.validate(
                        ctx_plan, "literature-original@6", ["node_meter"],
                        {"record_key": "arxiv:2401.12345v2"}, producers={"node_meter": "meter-telemetry-ingest@3"},
                    )

                # 1b) Codex P1-6: named output slot validation at plan time rejects wrong output slot (search-snapshot.json)!
                v6_jobs.validate_node(
                    conn, rid1,
                    {
                        "capability": "literature-original@6",
                        "inputs": ["node_arxiv"],
                        "depends_on": ["node_arxiv"],
                        "input_ports": [{"index": 0, "output": "candidates.json"}],
                        "parameters": {"record_key": "arxiv:2401.12345v2"},
                    },
                    node_ids=[("node_arxiv", "arxiv-search@2")],
                )
                with self.assertRaises(SchemaInvalid) as bad_slot:
                    v6_jobs.validate_node(
                        conn, rid1,
                        {
                            "capability": "literature-original@6",
                            "inputs": ["node_arxiv"],
                            "depends_on": ["node_arxiv"],
                            "input_ports": [{"index": 0, "output": "search-snapshot.json"}],
                            "parameters": {"record_key": "arxiv:2401.12345v2"},
                        },
                        node_ids=[("node_arxiv", "arxiv-search@2")],
                    )
                self.assertEqual(bad_slot.exception.details.get("reason"), "input_contract_mismatch")

                # 2) Completed-job cross-plugin bind: arxiv-search@2 candidates.json ACCEPTED by literature-original@6!
                ctx_run1 = v6_method_context.MethodContext(conn, rid1, [cand_art.artifact_ref])
                bound_orig, norm_params = pub_prov.bind(
                    ctx_run1, "literature-original@6", [cand_art.artifact_ref], {"record_key": "arxiv:2401.12345v2"},
                )
                self.assertEqual(bound_orig, {"candidates": cand_art.artifact_ref})
                self.assertEqual(norm_params["record_key"], "arxiv:2401.12345v2")

                # 3) Negative control: spoofed HOST_PUT claiming literature.candidate_set/2 is REJECTED!
                spoof = assets.publish_bytes(
                    namespace=f"{rid1}/spoof", rel_path="candidates.json", kind="operator_input",
                    media_type="application/json", data=ids.canonical_json(cand_doc).encode("utf-8"),
                    run_id=rid1, origin="HOST_PUT", actor="host",
                    provenance={"object_type": "literature.candidate_set/2"},
                )
                ctx_spoof = v6_method_context.MethodContext(conn, rid1, [spoof.artifact_ref])
                with self.assertRaises(SchemaInvalid):
                    pub_prov.validate(
                        ctx_spoof, "literature-original@6", [spoof.artifact_ref],
                        {"record_key": "arxiv:2401.12345v2"}, producers={},
                    )

                # 4) Duplicate record_key REJECTED (order-independent) + candidate swap flips resolved target!
                import importlib.util
                pub_us_path = (
                    Path(__file__).resolve().parents[1]
                    / "plugins" / "installed" / "org.gx.publication-discovery" / "1.5.0" / "methods" / "unified_scholarly.py"
                )
                us_spec = importlib.util.spec_from_file_location("unified_scholarly_150_step42", pub_us_path)
                us = importlib.util.module_from_spec(us_spec)
                us_spec.loader.exec_module(us)
                with self.assertRaisesRegex(ValueError, "multiple entries"):
                    us.resolve_original_target(candidates_doc=dup_cand_doc, record_key="arxiv:2401.12345v2")
                target_a = us.resolve_original_target(candidates_doc=cand_doc, record_key="arxiv:2401.12345v2")
                target_b = us.resolve_original_target(candidates_doc=cand_doc, record_key="arxiv:2402.99999v1")
                self.assertEqual(target_a["arxiv_id"], "2401.12345v2")
                self.assertEqual(target_b["arxiv_id"], "2402.99999v1")
                self.assertNotEqual(ids.canonical_json(target_a), ids.canonical_json(target_b))

                # 5) Real successor._output_materials preserves object_type on named-output transfer!
                from acceptance.v62a.interleavings_fixture import draft as make_draft
                dec_res = s1.call(s1.lead, v6_native.DECIDE, {"decision": make_draft()}, "dec-close-1")
                dec_ref = dec_res["decision_ref"]
                dec_row = conn.execute(
                    "SELECT t.task_id, t.visible_refs_json FROM v6_decision_tasks t "
                    "JOIN v6_decisions d USING(run_id, task_id) WHERE d.run_id=? AND d.decision_ref=?",
                    (rid1, dec_ref),
                ).fetchone()
                vis1 = sorted(set(json.loads(dec_row["visible_refs_json"])) | {cand_art.artifact_ref})
                with store.transaction(conn):
                    conn.execute(
                        "UPDATE v6_decision_tasks SET visible_refs_json=? WHERE run_id=? AND task_id=?",
                        (json.dumps(vis1), rid1, dec_row["task_id"]),
                    )
                close_info = {"decision_ref": dec_ref, "closed_event": v62_sources.head_seq(conn, rid1)}
                out_mats = successor._output_materials(
                    conn, rid1, close_info,
                    [{
                        "job_id": job_id,
                        "output_name": "candidates.json",
                        "artifact_ref": cand_art.artifact_ref,
                        "sha256": cand_art.sha256,
                        "role": "candidates",
                    }],
                )
                self.assertEqual(len(out_mats), 1)
                self.assertEqual(out_mats[0]["object_type"], "literature.candidate_set/2")
                self.assertEqual(out_mats[0]["source_output"]["object_type"], "literature.candidate_set/2")

                # 6) M3 Cross-goal successor transfer: transferred candidates.json keeps object_type and is accepted in Run 2!
                t_art = assets.publish_bytes(
                    namespace=f"{rid2}/inputs", rel_path="0/candidates.json", kind="operator_input",
                    media_type="application/json", data=ids.canonical_json(cand_doc).encode("utf-8"),
                    run_id=rid2, origin="INGEST", actor="gx-v6",
                    provenance={"object_type": out_mats[0]["object_type"], "role": "candidates"},
                    evidence_origin={"kind": "DERIVED_SAME_SOURCE", "parents": [cand_art.artifact_ref]},
                )
                inputs_r2 = {
                    "files": [{"artifact_ref": t_art.artifact_ref, "sha256": t_art.sha256, "role": "candidates", "object_type": out_mats[0]["object_type"]}],
                    "inputs": {
                        "p0_spec": {
                            "predecessor": {
                                "parent_run_id": rid1,
                                "parent_decision_ref": dec_ref,
                                "parent_goal_version": 1,
                                "request_message_id": "msg_1",
                                "selected_materials": [{
                                    "parent_artifact_ref": cand_art.artifact_ref,
                                    "sha256": cand_art.sha256,
                                    "name": "candidates.json",
                                    "role": "candidates",
                                    "object_type": out_mats[0]["object_type"],
                                    "source_output": out_mats[0]["source_output"],
                                }],
                            }
                        }
                    },
                }
                with store.transaction(conn):
                    conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(inputs_r2), rid2))
                    research_handoff.record_transfer(
                        conn, rid2, inputs_r2["inputs"]["p0_spec"]["predecessor"], inputs_r2["files"],
                    )
                ctx_run2 = v6_method_context.MethodContext(conn, rid2, [t_art.artifact_ref])
                bound_r2, _ = pub_prov.bind(
                    ctx_run2, "literature-original@6", [t_art.artifact_ref], {"record_key": "arxiv:2401.12345v2"},
                )
                self.assertEqual(bound_r2, {"candidates": t_art.artifact_ref})

                # Negative control: ambiguous successor transfer is REJECTED fail-closed!
                inputs_amb = json.loads(ids.canonical_json(inputs_r2))
                inputs_amb["files"].append({"artifact_ref": t_art.artifact_ref, "sha256": t_art.sha256, "role": "other"})
                inputs_amb["inputs"]["p0_spec"]["predecessor"]["selected_materials"].append({
                    "name": "other.json", "role": "other", "sha256": t_art.sha256,
                })
                with store.transaction(conn):
                    conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (ids.canonical_json(inputs_amb), rid2))
                with self.assertRaises(SchemaInvalid) as amb_err:
                    pub_prov.validate(
                        ctx_run2, "literature-original@6", [t_art.artifact_ref],
                        {"record_key": "arxiv:2401.12345v2"}, producers={},
                    )
                self.assertEqual(amb_err.exception.details.get("reason"), "ambiguous_transfer")


if __name__ == "__main__":
    unittest.main()
