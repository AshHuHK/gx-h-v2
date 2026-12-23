"""Phase 16 De-Bureaucracy Batch 3 regression tests (#7 evidence handoff/read-ceremony + #8 provenance & presentation)."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService, document_origin
from gx_core.domain import ids
from gx_core.errors import ScopeDenied
from gx_core.governance import approvals
from gx_core.p0 import v62_lead, v62_sources, v623_endpoint_use
from gx_core.persistence import records, store


def _init_db(tmp: Path):
    conn = store.open_store(tmp / "state" / "gx.db")
    with store.transaction(conn):
        rid = records.create_run(conn, objective="test", project_ref="proj_test", actor="test")
    return conn, rid


class Batch3EvidenceAndProvenanceTests(unittest.TestCase):
    def test_rebind_task_allowed_refs_grants_full_visible_refs_not_just_slimmed_brief(self):
        from gx_core.p0.roots import Roots

        with tempfile.TemporaryDirectory() as td:
            conn, rid = _init_db(Path(td))
            try:
                assets = ArtifactService(conn)
                rep = assets.publish_bytes(
                    namespace=f"{rid}/reports",
                    rel_path="rep.json",
                    kind="module_report_bundle",
                    data=b'{"ok":true}',
                    media_type="application/json",
                    run_id=rid,
                    evidence_origin=document_origin([]),
                )
                att = assets.publish_bytes(
                    namespace=f"{rid}/transforms",
                    rel_path="att.fasta",
                    kind="derived_transform",
                    data=b">seq1\nAAAA\n",
                    media_type="text/plain",
                    run_id=rid,
                    evidence_origin=document_origin([rep.artifact_ref]),
                )
                priv = assets.publish_bytes(
                    namespace=f"{rid}/private",
                    rel_path="secret.txt",
                    kind="input_file",
                    data=b"secret",
                    media_type="text/plain",
                    run_id=rid,
                    provenance={"pi_private_branch": "br_secret"},
                    evidence_origin=document_origin([]),
                )
                tid = ids.new_id("task")
                ctx_ref = ids.new_id("research_context")
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO v6_goals(run_id, goal, goal_version, capabilities_json, materials_json, limits_json, status) "
                        "VALUES(?, 'test', 1, '[]', '[]', '{}', 'OPEN')",
                        (rid,),
                    )
                    conn.execute(
                        "INSERT INTO tasks(task_id, run_id, kind, role, status, input_json, created_at, updated_at) "
                        "VALUES(?, ?, 'decide_revision', 'planner', 'READY', '{}', '2026-12-23T00:00:00Z', '2026-12-23T00:00:00Z')",
                        (tid, rid),
                    )
                    conn.execute(
                        "INSERT INTO research_contexts(context_ref, run_id, version, snapshot_json, sha256, event_cursor, created_by, created_at) "
                        "VALUES(?, ?, 1, '{}', '0', 0, 'test', '2026-12-23T00:00:00Z')",
                        (ctx_ref, rid),
                    )
                    conn.execute(
                        "INSERT INTO v6_decision_tasks(task_id, run_id, scope, context_ref, goal_version, base_json, visible_refs_json, event_key) "
                        "VALUES(?, ?, 'run', ?, 1, '{}', ?, 'ev1')",
                        (tid, rid, ctx_ref, json.dumps([rep.artifact_ref, att.artifact_ref, priv.artifact_ref])),
                    )
                    conn.execute(
                        "INSERT INTO p0_roots(root_key, run_id, task_id, attempt, lease_id, cwd, role, model, effort, brief, state) "
                        "VALUES('rk1', ?, ?, 1, NULL, ?, 'planner', 'm', 'low', '', 'bound')",
                        (rid, tid, td),
                    )
                roots = Roots(conn, run_id=rid, cwd=Path(td))
                task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
                # Slimmed delivery_brief omits att.artifact_ref (just like live WB v70 had 3/1727 refs).
                slimmed_brief = {"evidence_refs": [rep.artifact_ref]}
                allowed = roots._task_allowed_refs(task, slimmed_brief)
                self.assertIn(rep.artifact_ref, allowed)
                self.assertIn(att.artifact_ref, allowed)
                with store.transaction(conn):
                    roots._allow_refs("rk1", allowed)
                binding = dict(conn.execute("SELECT * FROM p0_roots WHERE root_key='rk1'").fetchone())
                # Both report and its released attachment are authorized on the rebound Lead root.
                self.assertEqual(roots._artifact_access(binding, rep.artifact_ref)["kind"], "module_report_bundle")
                self.assertEqual(roots._artifact_access(binding, att.artifact_ref)["kind"], "derived_transform")
                # Private branch artifact remains strictly blocked for Run Lead!
                with self.assertRaises(ScopeDenied) as ctx:
                    roots._artifact_access(binding, priv.artifact_ref)
                self.assertEqual(ctx.exception.details.get("reason"), "artifact_not_authorized")
                self.assertEqual(ctx.exception.details.get("internal_reason"), "private_branch_isolated")
            finally:
                conn.close()

    def test_citation_help_and_endpoint_not_received_exposes_delivered_cites(self):
        self.assertNotIn("this turn's", v623_endpoint_use.CITATION_HELP.lower())
        self.assertIn("prior turns", v623_endpoint_use.CITATION_HELP.lower())

        from unittest import mock

        by_source = {"gxa_src1": {"gxm_1", "gxm_2"}}
        aliases = {"gxa_src1#k1": "gxm_1", "gxa_src1#k2": "gxm_2"}
        fake_proofs = {("gxa_src1", "gxm_1"): {"source_ref": "gxa_src1", "event_id": 10}}
        fake_task = {"task_id": "t1"}
        fake_root = {"run_id": "r1", "lease_id": "l1", "thread_id": "th1"}
        with mock.patch("gx_core.p0.v623_exposure.received", return_value=fake_proofs):
            with self.assertRaises(ScopeDenied) as ctx:
                v623_endpoint_use.resolve_delivered(
                    None,
                    fake_task,
                    fake_root,
                    "turn2",
                    {"metric_refs": ["gxa_src1#k2"], "evidence_refs": ["gxa_src1"]},
                    (by_source, aliases),
                    metric_details={"gxm_1": {"metric_id": "m1"}, "gxm_2": {"metric_id": "m2"}},
                )
        self.assertEqual(ctx.exception.details.get("reason"), "endpoint_not_received")
        self.assertEqual(ctx.exception.details.get("missing_scope"), "not_delivered_to_this_task_or_lease")
        self.assertEqual(ctx.exception.details.get("delivered_cites"), ["gxa_src1#k1"])

    def test_brief_origin_and_first_gap_diagnosis_preserve_custody(self):
        """Codex Final R01 BLOCK #1 controls:
        1) Same-run registered observation alias (`EuropePMC:...#a`) -> resolves to `[a]`, ELIGIBLE/VERIFIED_ORIGIN.
        2) Cross-run mismatch (`record_observation(A, a, source="note#" + b)` where `b` is in Run B)
           -> NEVER pulls `b` into Run A lineage, returns UNKNOWN/ORIGIN_UNPROVEN!
        3) Same-run mismatch (`record_observation(A, a, source="note#" + a2)` or unregistered `"fake#" + a`)
           -> NEVER forges `a2` into parents, returns UNKNOWN/ORIGIN_UNPROVEN!
        4) Claim-only IDs -> UNKNOWN/ORIGIN_UNPROVEN (never promoted to PRIMARY_ACQUIRED)."""
        from gx_core.p0 import v6_goal

        with tempfile.TemporaryDirectory() as td:
            conn, rid = _init_db(Path(td))
            try:
                with store.transaction(conn):
                    rid_b = records.create_run(conn, objective="other run", project_ref="proj_b", actor="test")
                assets = ArtifactService(conn)
                primary = assets.publish_bytes(
                    namespace=f"{rid}/inputs",
                    rel_path="raw.json",
                    kind="input_file",
                    data=b'{"x":1}',
                    media_type="application/json",
                    run_id=rid,
                    evidence_origin=document_origin([]),
                )
                other_same_run = assets.publish_bytes(
                    namespace=f"{rid}/inputs",
                    rel_path="raw2.json",
                    kind="input_file",
                    data=b'{"x":2}',
                    media_type="application/json",
                    run_id=rid,
                    evidence_origin=document_origin([]),
                )
                other_run_art = assets.publish_bytes(
                    namespace=f"{rid_b}/inputs",
                    rel_path="foreign.json",
                    kind="input_file",
                    data=b'{"foreign":1}',
                    media_type="application/json",
                    run_id=rid_b,
                    evidence_origin=document_origin([]),
                )
                # Register genuine observation alias in Run A bound to `primary`.
                valid_alias = f"EuropePMC:PMC4726124#{primary.artifact_ref}"
                v6_goal.record_observation(conn, rid, primary.artifact_ref, source=valid_alias)
                # Register cross-run mismatch alias in Run A (bound to `primary`, suffix names Run B's `other_run_art`).
                cross_alias = f"note#{other_run_art.artifact_ref}"
                v6_goal.record_observation(conn, rid, primary.artifact_ref, source=cross_alias)
                # Register same-run mismatch alias in Run A (bound to `primary`, suffix names `other_same_run`).
                same_mismatch_alias = f"note#{other_same_run.artifact_ref}"
                v6_goal.record_observation(conn, rid, primary.artifact_ref, source=same_mismatch_alias)
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO hypotheses(hypothesis_id, run_id, head_revision, created_by, created_at) "
                        "VALUES('gxh_01claimvalid', ?, 1, 'test', '2026-12-23T00:00:00Z')",
                        (rid,),
                    )

                # Control 1: Genuine registered same-run alias + registered claim ID -> ELIGIBLE / VERIFIED_ORIGIN.
                origin = v62_lead._brief_origin(
                    conn, rid, [primary.artifact_ref, valid_alias, "gxh_01claimvalid@1"]
                )
                self.assertEqual(origin, {"kind": "DERIVED_SAME_SOURCE", "parents": [primary.artifact_ref]})
                brief_art = assets.publish_bytes(
                    namespace=f"{rid}/briefs",
                    rel_path="brief_clean.json",
                    kind="research_brief",
                    data=b'{"brief":1}',
                    media_type="application/json",
                    run_id=rid,
                    evidence_origin=origin,
                )
                child = assets.publish_bytes(
                    namespace=f"{rid}/transforms",
                    rel_path="summary.tsv",
                    kind="derived_transform",
                    data=b"a\t1\n",
                    media_type="text/tab-separated-values",
                    run_id=rid,
                    evidence_origin=document_origin([brief_art.artifact_ref], activity_id="xform_clean"),
                )
                eq = v62_sources.EvidenceQuery.current(conn, rid, "LEAD")
                clean_res = eq.source(child.artifact_ref)
                self.assertEqual((clean_res.status, clean_res.reason_code), ("ELIGIBLE", "VERIFIED_ORIGIN"))
                self.assertNotIn("first_gap", clean_res.provenance_basis)

                # Control 2 (Codex cross-run mismatch): `note#<run_b_art>` MUST NOT pull Run B artifact into lineage!
                cross_origin = v62_lead._brief_origin(conn, rid, [cross_alias, primary.artifact_ref])
                self.assertNotIn(other_run_art.artifact_ref, cross_origin["parents"])
                self.assertIn(cross_alias, cross_origin["parents"])
                cross_brief = assets.publish_bytes(
                    namespace=f"{rid}/briefs",
                    rel_path="brief_cross.json",
                    kind="research_brief",
                    data=b'{"brief":"cross"}',
                    media_type="application/json",
                    run_id=rid,
                    evidence_origin=cross_origin,
                )
                cross_res = v62_sources.EvidenceQuery.current(conn, rid, "LEAD").source(cross_brief.artifact_ref)
                self.assertEqual((cross_res.status, cross_res.reason_code), ("UNKNOWN", "ORIGIN_UNPROVEN"))
                self.assertNotIn(
                    other_run_art.artifact_ref,
                    {n["artifact_ref"] for n in cross_res.provenance_basis["lineage"]},
                )

                # Control 3 (Codex same-run mismatch + unregistered alias): fail closed, no forged edge!
                same_origin = v62_lead._brief_origin(conn, rid, [same_mismatch_alias, primary.artifact_ref])
                self.assertNotIn(other_same_run.artifact_ref, same_origin["parents"])
                self.assertIn(same_mismatch_alias, same_origin["parents"])
                same_brief = assets.publish_bytes(
                    namespace=f"{rid}/briefs",
                    rel_path="brief_same_mismatch.json",
                    kind="research_brief",
                    data=b'{"brief":"same_mismatch"}',
                    media_type="application/json",
                    run_id=rid,
                    evidence_origin=same_origin,
                )
                same_res = v62_sources.EvidenceQuery.current(conn, rid, "LEAD").source(same_brief.artifact_ref)
                self.assertEqual((same_res.status, same_res.reason_code), ("UNKNOWN", "ORIGIN_UNPROVEN"))

                unreg_alias = f"unregistered#{primary.artifact_ref}"
                unreg_origin = v62_lead._brief_origin(conn, rid, [unreg_alias, primary.artifact_ref])
                self.assertIn(unreg_alias, unreg_origin["parents"])

                # Control 4: Claim-only IDs NEVER promote to PRIMARY_ACQUIRED!
                claim_only = v62_lead._brief_origin(conn, rid, ["gxh_01claimvalid@1"])
                self.assertEqual(claim_only["kind"], "UNKNOWN")
                self.assertEqual(claim_only["reason_code"], "ORIGIN_UNPROVEN")

                # Control 5: Missing gxa_ & unregistered gxh_ stay fail-closed and report first_gap!
                broken_origin = v62_lead._brief_origin(
                    conn, rid, [primary.artifact_ref, "gxa_missing_ghost_001", "gxh_unregistered@1"]
                )
                self.assertIn("gxa_missing_ghost_001", broken_origin["parents"])
                self.assertIn("gxh_unregistered@1", broken_origin["parents"])
                broken_brief = assets.publish_bytes(
                    namespace=f"{rid}/briefs",
                    rel_path="brief_broken.json",
                    kind="research_brief",
                    data=b'{"brief":2}',
                    media_type="application/json",
                    run_id=rid,
                    evidence_origin=broken_origin,
                )
                broken_child = assets.publish_bytes(
                    namespace=f"{rid}/transforms",
                    rel_path="broken.tsv",
                    kind="derived_transform",
                    data=b"b\t2\n",
                    media_type="text/tab-separated-values",
                    run_id=rid,
                    evidence_origin=document_origin([broken_brief.artifact_ref], activity_id="xform_broken"),
                )
                eq2 = v62_sources.EvidenceQuery.current(conn, rid, "LEAD")
                broken_res = eq2.source(broken_child.artifact_ref)
                self.assertEqual((broken_res.status, broken_res.reason_code), ("UNKNOWN", "ORIGIN_UNPROVEN"))
                fg = broken_res.provenance_basis.get("first_gap")
                self.assertIsNotNone(fg)
                self.assertEqual(fg["artifact_ref"], broken_brief.artifact_ref)
                self.assertEqual(fg["parent_ref"], "gxa_missing_ghost_001")
                self.assertEqual(fg["reason_code"], "ORIGIN_UNPROVEN")
                self.assertEqual(fg["detail"], "missing_or_unpublished_node")

                # Control 6 (Codex & Architect R02 BLOCK): real artifact identity takes precedence over
                # a colliding observation source alias (`record_observation(rid, A, source=B)` where B
                # is itself an independent artifact in `refs`). Retracting B MUST retract the brief & child!
                v6_goal.record_observation(conn, rid, primary.artifact_ref, source=other_same_run.artifact_ref)
                colliding_origin = v62_lead._brief_origin(
                    conn, rid, [primary.artifact_ref, other_same_run.artifact_ref]
                )
                self.assertEqual(
                    colliding_origin,
                    {"kind": "DERIVED_SAME_SOURCE", "parents": [primary.artifact_ref, other_same_run.artifact_ref]},
                )
                colliding_brief = assets.publish_bytes(
                    namespace=f"{rid}/briefs",
                    rel_path="brief_colliding.json",
                    kind="research_brief",
                    data=b'{"brief":"colliding"}',
                    media_type="application/json",
                    run_id=rid,
                    evidence_origin=colliding_origin,
                )
                colliding_child = assets.publish_bytes(
                    namespace=f"{rid}/transforms",
                    rel_path="colliding.tsv",
                    kind="derived_transform",
                    data=b"c\t3\n",
                    media_type="text/tab-separated-values",
                    run_id=rid,
                    evidence_origin=document_origin([colliding_brief.artifact_ref], activity_id="xform_colliding"),
                )
                self.assertEqual(
                    v62_sources.EvidenceQuery.current(conn, rid, "LEAD").source(colliding_brief.artifact_ref).status,
                    "ELIGIBLE",
                )
                raw_b = assets.read_bytes(other_same_run.artifact_ref)
                with store.transaction(conn):
                    sid_b = v62_sources.persist_index(
                        conn,
                        rid,
                        other_same_run.artifact_ref,
                        other_same_run.sha256,
                        "raw2.json",
                        "text",
                        len(raw_b),
                        {},
                        v62_sources.document_index(raw_b, "text"),
                    )
                    store.transition(
                        conn, machine="source", subject_id=sid_b, to_state="RETRACTED", actor="observer"
                    )
                eq_ret = v62_sources.EvidenceQuery.current(conn, rid, "LEAD")
                self.assertEqual(
                    (eq_ret.source(other_same_run.artifact_ref).status, eq_ret.source(other_same_run.artifact_ref).reason_code),
                    ("INELIGIBLE", "SOURCE_RETRACTED"),
                )
                self.assertEqual(
                    (eq_ret.source(colliding_brief.artifact_ref).status, eq_ret.source(colliding_brief.artifact_ref).reason_code),
                    ("INELIGIBLE", "SOURCE_RETRACTED"),
                )
                self.assertEqual(
                    (eq_ret.source(colliding_child.artifact_ref).status, eq_ret.source(colliding_child.artifact_ref).reason_code),
                    ("INELIGIBLE", "SOURCE_RETRACTED"),
                )

                # Control 7 (Claude R02 BLOCK): conn=None in DB-less formatting helpers never crashes.
                self.assertEqual(
                    v62_lead._brief_origin(None, rid, [primary.artifact_ref]),
                    {"kind": "DERIVED_SAME_SOURCE", "parents": [primary.artifact_ref]},
                )
            finally:
                conn.close()

    def test_approvals_summarize_for_run_folds_standing_policy_and_expands_exceptions(self):
        with tempfile.TemporaryDirectory() as td:
            conn, rid = _init_db(Path(td))
            try:
                rows = [
                    ("gxap_1", rid, "gpu_job", "job", "j1", "a" * 64, "{}", "GRANTED", "backend", "2026-12-23T01:00:00Z", "2026-12-23T01:00:01Z", "policy:abc", "config/approvals.json#gpu@abc", "ok1"),
                    ("gxap_2", rid, "gpu_job", "job", "j2", "b" * 64, "{}", "GRANTED", "backend", "2026-12-23T01:05:00Z", "2026-12-23T01:05:01Z", "policy:abc", "config/approvals.json#gpu@abc", "ok2"),
                    ("gxap_3", rid, "budget_increase", "budget", "b1", "c" * 64, "{}", "GRANTED", "backend", "2026-12-23T01:06:00Z", "2026-12-23T01:06:01Z", "policy:abc", "config/approvals.json#bud@abc", "ok3"),
                    ("gxap_4", rid, "model_switch", "submission", "s1", "d" * 64, "{}", "PENDING", "backend", "2026-12-23T01:07:00Z", None, None, None, None),
                    ("gxap_5", rid, "gpu_job", "job", "j3", "e" * 64, "{}", "DENIED", "backend", "2026-12-23T01:08:00Z", "2026-12-23T01:08:02Z", "person:alice", None, "no"),
                    ("gxap_6", rid, "budget_increase", "task", "t1", "f" * 64, "{}", "GRANTED", "backend", "2026-12-23T01:09:00Z", "2026-12-23T01:09:02Z", "person:alice", None, "manual ok"),
                ]
                with store.transaction(conn):
                    conn.executemany(
                        "INSERT INTO approvals(approval_id, run_id, action_kind, subject_kind, subject_id, subject_sha256, "
                        "request_json, status, requested_by, requested_at, decided_at, decided_by, policy_ref, decision_note) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        rows,
                    )
                summary = approvals.summarize_for_run(conn, rid)
                self.assertEqual(summary["total_approvals"], 6)
                self.assertEqual(len(summary["standing_policy_grants"]), 2)
                by_kind = {g["action_kind"]: g for g in summary["standing_policy_grants"]}
                self.assertEqual(by_kind["gpu_job"]["count"], 2)
                self.assertEqual(by_kind["gpu_job"]["latest_at"], "2026-12-23T01:05:01Z")
                self.assertEqual(by_kind["budget_increase"]["count"], 1)
                exc_ids = [e["approval_id"] for e in summary["exceptions"]]
                self.assertEqual(exc_ids, ["gxap_4", "gxap_5", "gxap_6"])
                # Ledger rows remain completely untouched.
                self.assertEqual(conn.execute("SELECT count(*) FROM approvals WHERE run_id=?", (rid,)).fetchone()[0], 6)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
