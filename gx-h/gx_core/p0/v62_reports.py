"""Publish one sourced, immutable report per module and release reports to its Lead by round."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..artifacts import ArtifactService, delivery
from ..domain import ids
from ..errors import ArtifactHashMismatch, IdempotencyConflict, SchemaInvalid, ScopeDenied, StaleRevision
from ..persistence import store
from . import manifest as execution
from . import harness_policy, v6_decisions, v6_goal, v6_jobs

SCHEMA = "gx.v62.module_report_bundle.1"
_FIELDS = {"operation_key", "status", "findings", "artifact_refs", "gaps", "next_steps"}


def _strings(items):
    return isinstance(items, list) and all(isinstance(v, str) and v.strip() for v in items)


def _validate(payload, *, current=False):
    extra = {"gap_criteria", "metric_refs", "qualitative_notes"} if current else {"gap_criteria"}
    extra.add("pi_dispositions")
    if not isinstance(payload, dict) or not _FIELDS <= set(payload) <= _FIELDS | extra:
        raise SchemaInvalid("Supply report content, status, artifact references and an operation key")
    if (not isinstance(payload["operation_key"], str) or not payload["operation_key"].strip()
            or payload["status"] not in ("COMPLETE", "PARTIAL") or not isinstance(payload["findings"], list)):
        raise SchemaInvalid("Invalid module report operation key, status or findings")
    if not all(_strings(payload[k]) for k in ("artifact_refs", "gaps", "next_steps")):
        raise SchemaInvalid("Report references, gaps and next steps must be lists of nonempty strings")
    if "pi_dispositions" in payload and not isinstance(payload["pi_dispositions"], list):
        raise SchemaInvalid("Supply PI dispositions as a list")
    selectors, notes = payload.get("metric_refs", []), payload.get("qualitative_notes", [])
    if not isinstance(notes, list) or not isinstance(selectors, list) or any(
            not isinstance(item, dict) or set(item) != {"artifact_ref", "metric_id"} or
            not _strings([item["artifact_ref"], item["metric_id"]]) for item in selectors):
        raise SchemaInvalid("Supply qualitative notes and pairs of named output reference and metric ID")
    for finding in [*payload["findings"], *notes]:
        if (not isinstance(finding, dict) or not {"text", "source_refs"} <= finding.keys()
                or finding.keys() - {"text", "source_refs", "kind"}
                or not isinstance(finding["text"], str) or not finding["text"].strip()
                or not _strings(finding["source_refs"]) or not finding["source_refs"]
                or finding.get("kind", "observation") not in ("observation", "counterevidence", "support")):
            raise SchemaInvalid("Every finding needs its text, cited sources and a supported kind")
    if payload["status"] == "PARTIAL" and not payload["gaps"]:
        raise SchemaInvalid("A partial report must name its unfinished work")
    if payload["status"] == "COMPLETE" and not (payload["findings"] or payload["gaps"] or notes or selectors):
        raise SchemaInvalid("A completed report needs a sourced finding or a documented gap")


def _task_module(conn, rid, tid):
    row = conn.execute(
        "SELECT m.* FROM v62_modules m JOIN v6_decision_tasks d USING(scope,run_id) "
        "WHERE d.run_id=? AND d.task_id=?", (rid, tid)).fetchone()
    if not row:
        raise ScopeDenied("This task does not own a module in this Run")
    return row


def _replay(conn, mid, key, sha, identity):
    row = conn.execute("SELECT * FROM v62_module_reports WHERE module_instance_id=?", (mid,)).fetchone()
    if not row:
        return None
    receipt = store.loads(row, "receipt_json")
    if key != row["operation_key"] or sha != row["request_sha256"]:
        raise IdempotencyConflict("This module has already delivered a different final report")
    if identity is not None and any(receipt["author"].get(k) != identity[k] for k in
                                    ("task_id", "lease_id", "thread_id", "turn_id")):
        raise ScopeDenied("Only the original native binding may replay its submitted report")
    return receipt


def _module_evidence(conn, module):
    """Index confirmed tool reads and Job outputs. A grant by itself is insufficient to cite a source."""
    from .v62_modules import job_outputs
    from .v62_native import operation_receipts
    rid = module["run_id"]
    from . import pi_materials
    proofs, restricted_reads = {}, set()
    private = pi_materials.private_originals(conn, rid)
    for op in operation_receipts(conn, rid, module["module_instance_id"]):
        refs = set(op.get("source_refs", ())) | set(op.get("artifact_refs", ()))
        # Released reports grant their cited sources to peers. Do not release a private
        # PI original or its extracted quotation through that otherwise public path.
        if private.intersection(refs):
            private.update(op.get("artifact_refs", ()))
            restricted_reads.update(refs & private)
            continue
        for ref in refs:
            op_key = op.get("operation_key") or op.get("transform_id") or op.get("call_id") or ""
            res_sha = op.get("result_sha256") or op.get("artifact_sha256", {}).get(ref) or op.get("source_sha256") or ""
            proofs.setdefault(ref, []).append({"tool": op.get("tool", ""), "operation_key": op_key,
                                             "result_sha256": res_sha,
                                             "source_sha256": op.get("artifact_sha256", {}).get(ref, op.get("source_sha256"))})
    jobs = conn.execute(
        "SELECT n.node_id,n.result_ref,n.exec_key,n.job_id FROM v6_nodes n "
        "WHERE n.run_id=? AND n.branch_id=? AND n.status IN ('SUCCEEDED','REUSED') ORDER BY n.node_id",
        (rid, module["branch_id"]))
    for row in jobs:
        manifest = execution.read_manifest(conn, row["job_id"])
        end = manifest["completion"]
        if not end or end["status"] != "SUCCEEDED":
            continue
        identity = v6_jobs.confirmed_result_identity(conn, row["node_id"], manifest)
        for output in job_outputs(conn, rid, row, manifest):
            proofs.setdefault(output["artifact_ref"], []).append(dict(
                node_id=row["node_id"], job_id=row["job_id"], **identity,
                **{k: output[k] for k in ("output_name", "nature") if k in output},
                output_sha256=output["sha256"], admission_sha256=manifest["admission_hash"],
                manifest_sha256=manifest["manifest_hash"]))
    from . import module_hierarchy
    for wake in module_hierarchy.child_wakes_for_parent(conn, rid, module["module_instance_id"]):
        rref = wake.get("report_ref")
        if not rref:
            continue
        rrow = conn.execute(
            "SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND report_ref=?",
            (rid, rref),
        ).fetchone()
        if rrow is None:
            continue
        rec = json.loads(rrow["receipt_json"])
        cid = wake["child_module_instance_id"]
        c_refs = {rref, *(r for r in (rec.get("source_refs") or ()) if isinstance(r, str) and r)}
        if private.intersection(c_refs):
            restricted_reads.update(c_refs & private)
            continue
        proofs.setdefault(rref, []).append({
            "tool": "child_module_report",
            "child_module_instance_id": cid,
            "report_ref": rref,
            "source_sha256": rec.get("report_sha256"),
        })
        for sref in rec.get("source_refs") or ():
            if isinstance(sref, str) and sref and sref != rref:
                proofs.setdefault(sref, []).append({
                    "tool": "child_module_report",
                    "child_module_instance_id": cid,
                    "report_ref": rref,
                })
    return proofs, restricted_reads


def _sources(conn, module, refs, evidence, restricted_reads):
    service = ArtifactService(conn)
    sources = []
    for ref in sorted(refs):
        if ref not in evidence:
            if ref in restricted_reads and harness_policy.active(conn, module["run_id"]):
                raise ScopeDenied(
                    "This module already accessed the branch-private PI source or its extract. A released report "
                    "shares cited sources with other researchers. For a verifiable public finding, ask the PI "
                    "to provide an original authorized for that audience (use pi_questions when available). "
                    "You can also report the publication gap while keeping the restricted data private.",
                    details={"reason": "branch_private_report_source", "artifact_ref": ref},
                )
            raise ScopeDenied("The module must read the cited artifact or complete its producing Job")
        meta = service.describe(ref)
        if meta["run_id"] != module["run_id"]:
            raise ScopeDenied("The cited record belongs to another Run")
        if (not service.verify(ref)["ok"] or
                any((p.get("output_sha256") or p.get("source_sha256") or meta["sha256"]) != meta["sha256"]
                    for p in evidence[ref])):
            raise ArtifactHashMismatch("The module source bytes differ from their registered digest")
        sources.append({"artifact_ref": ref, "sha256": meta["sha256"], "kind": meta["kind"],
                        "receipts": evidence[ref]})
    return sources


@dataclass(frozen=True)
class Report:
    module: dict
    task: dict
    identity: dict | None
    payload: dict
    request_sha: str
    bundle: dict
    manifest: delivery.PreparedManifest


def _stage(conn, module, task, identity, payload, evidence, restricted_reads, *, attempt, partial_handoff=None, diagnostic_summary=None, request_sha=None):
    binds = {"kind": "MODULE" if identity else "GX", "task_id": task["task_id"],
             "context_ref": task["context_ref"], **(identity or {})}
    sources = set(payload["artifact_refs"])
    for finding in [*payload["findings"], *payload.get("qualitative_notes", [])]:
        sources.update(finding["source_refs"])
    sources.update(selector["artifact_ref"] for selector in payload.get("metric_refs", []))
    from . import v621_policy
    auto_endpoints = v621_policy.live_science(conn, module["run_id"])
    if auto_endpoints:
        sources.update(ref for ref, proofs in evidence.items() if any(
            proof.get("job_id") and proof.get("output_name") for proof in proofs))
    checked = _sources(conn, module, sources, evidence, restricted_reads)
    bundle = {**{k: module[k] for k in ("module_instance_id", "module_id", "module_version", "round",
                                         "run_id", "scope", "goal_version", "parent_context_ref")},
              "schema": SCHEMA, "version": 1, "author": binds, "base": json.loads(task["base_json"]),
              "status": payload["status"], "findings": payload["findings"], "sources": checked,
              "gaps": payload["gaps"], "artifact_refs": payload["artifact_refs"], "next_steps": payload["next_steps"]}
    if partial_handoff is not None:
        bundle["partial_handoff"] = partial_handoff
    if diagnostic_summary is not None:
        bundle["diagnostic_summary"] = diagnostic_summary
    from . import research_handoff, v621_metrics, v621_policy
    if research_handoff.active(conn, module["run_id"]):
        bundle["researcher_statement"] = research_handoff.author_statement(payload) if identity else {}
    if v621_policy.enabled(conn, module["run_id"]):
        v621_metrics.render_report(conn, module["run_id"], bundle, current=v621_policy.current(conn, module["run_id"]),
                                   auto_endpoints=auto_endpoints, metric_refs=payload.get("metric_refs", ()),
                                   qualitative_notes=payload.get("qualitative_notes", ()))
    if harness_policy.current(conn, module["run_id"]):
        from . import research_report_facts
        bundle["commission"] = {"module_instance_id":module["module_instance_id"], "scope":module["scope"]}
        query_records = research_report_facts.query_records(conn, module["run_id"], checked)
        if query_records:
            bundle["query_records"] = query_records
    if payload.get("pi_dispositions"):
        bundle["pi_dispositions"] = payload["pi_dispositions"]
    if "gap_criteria" in payload:
        from . import v621_gaps
        bundle.update(v621_gaps.register(conn, module, payload, checked))
    service = ArtifactService(conn)
    params = {"run_id": module["run_id"], "task_id": task["task_id"], "attempt": max(1, attempt)}
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=service.inbox_dir(module["run_id"])) as source:
        source.write(ids.canonical_json(bundle))
        source.flush()
        manifest = delivery.prepare_manifest(service, **params, provenance=binds,
            entries=[{"kind": "module_report_bundle", "media_type": "application/json",
                      "inbox_path": Path(source.name).name}])
        original = delivery.load_manifest(service, manifest, **params)
    return Report(dict(module), dict(task), identity, payload, request_sha or ids.sha256_of_obj(payload), bundle, original)


def _report_authority(conn, identity, module):
    root, task, _, _ = v6_decisions.authority(conn, **identity)
    name = "gx_submit_module_report"
    if (name not in json.loads(root["tool_names_json"] or "[]")
            or name not in store.loads(module, "grant_json")["tools"]
            or name not in store.loads(task, "snapshot_json")["allowed_tools"]):
        raise ScopeDenied("Only an assigned module report tool may publish this product")
    return root, task


def prepare_report(conn, *, run_id, task_id, lease_id, thread_id, turn_id, call_id, payload):
    if conn.in_transaction:
        raise RuntimeError("Prepare report bytes and verify original evidence outside the write transaction")
    from . import fault_triage, v621_policy
    identity = dict(run_id=run_id, task_id=task_id, lease_id=lease_id, thread_id=thread_id, turn_id=turn_id)
    module = None
    minimal_diag = False
    if fault_triage.is_minimal_diagnostic_payload(payload):
        module = _task_module(conn, run_id, task_id)
        m_grant = json.loads(module["grant_json"] or "{}")
        minimal_diag = bool(m_grant.get("diagnostic_readonly"))
    if minimal_diag:
        caller_sha = ids.sha256_of_obj(payload)
        op_key = payload.get("operation_key") if isinstance(payload, dict) else None
        if isinstance(op_key, str) and op_key.strip():
            saved = _replay(conn, module["module_instance_id"], op_key.strip(), caller_sha, identity)
            if saved:
                return saved
        root, task = _report_authority(conn, identity, module)
        evidence, restricted_reads = _module_evidence(conn, module)
        try:
            assembled, diagnostic_summary = fault_triage.assemble_diagnostic_report(module, payload, evidence)
            _validate(assembled, current=v621_policy.current(conn, run_id))
        except SchemaInvalid as exc:
            exc.details["category"] = "module_report_structure"
            raise
        return _stage(
            conn,
            module,
            task,
            dict(identity, call_id=call_id),
            assembled,
            evidence,
            restricted_reads,
            attempt=root["attempt"],
            diagnostic_summary=diagnostic_summary,
            request_sha=caller_sha,
        )
    try:
        _validate(payload, current=v621_policy.current(conn, run_id))
    except SchemaInvalid as exc:
        exc.details["category"] = "module_report_structure"
        raise
    module = module or _task_module(conn, run_id, task_id)
    saved = _replay(conn, module["module_instance_id"], payload["operation_key"], ids.sha256_of_obj(payload), identity)
    if saved:
        return saved
    root, task = _report_authority(conn, identity, module)
    evidence, restricted_reads = _module_evidence(conn, module)
    return _stage(conn, module, task, dict(identity, call_id=call_id), payload, evidence, restricted_reads,
                  attempt=root["attempt"])


def _released(conn, rid, round_number=None, through_cursor=None):
    query = ("SELECT e.payload_json FROM v62_module_wakes w JOIN events e USING(event_id) WHERE w.run_id=?")
    params = [rid]
    if round_number is not None:
        query += " AND w.round=?"
        params.append(round_number)
    if through_cursor is not None:
        query += " AND w.event_id<=?"
        params.append(through_cursor)
    ids_seen = set()
    for row in conn.execute(query, params):
        ids_seen.update(json.loads(row[0])["module_instance_ids"])
    return ids_seen


def _wake(conn, module, key, reason, rows):
    if not rows:
        return None
    rid, number = module["run_id"], module["round"]
    saved = conn.execute("SELECT event_id FROM v62_module_wakes WHERE run_id=? AND wake_key=?", (rid, key)).fetchone()
    if saved:
        return saved[0]
    from . import v621_policy
    origin = {"goal_version": module["goal_version"]} if v621_policy.enabled(conn, rid) else {}
    reports = [r["report_ref"] for r in rows]
    mids = [r["module_instance_id"] for r in rows]
    event = store.append_event(conn, run_id=rid, kind="v62.module.wake", actor="GX",
        subject_kind="run", subject_id=rid, evidence_level="EXECUTION_OBSERVED",
        payload={**origin, "scope": "run", "round": number, "wake_key": key, "reason": reason, "report_refs": reports,
                 "module_instance_ids": mids})
    conn.execute("INSERT INTO v62_module_wakes(run_id,wake_key,round,event_id) VALUES(?,?,?,?)",
                 (rid, key, number, event))
    from . import seat_routing
    seat_routing.update_wake_event(conn, rid, reports, event)
    return event


def release_parent_rounds(conn, run_id, task_id):
    """Accepting or retiring the opening Lead seals membership in its rounds."""
    rounds = conn.execute("SELECT DISTINCT run_id,goal_version,round FROM v62_modules WHERE run_id=? AND parent_task_id=?",
                          (run_id, task_id)).fetchall()
    for member in rounds:
        release_round(conn, member)


def reconcile_rounds(conn, run_id):
    """Recover unpublished reports when a delegating task terminated by another path."""
    from . import harness_policy, module_hierarchy
    if harness_policy.active(conn, run_id):
        # Each completed instance is delivered to the Lead in the publication transaction.
        # This recovery scan also covers previously persisted reports without their wake.
        # Ordinary L2 consultation workers report only to their parent L1 and do NOT wake L0.
        missing = conn.execute("""SELECT m.run_id,m.goal_version,m.round,r.module_instance_id,r.report_ref
            FROM v62_module_reports r JOIN v62_modules m USING(run_id,module_instance_id)
            WHERE m.run_id=? AND NOT EXISTS(SELECT 1 FROM v62_module_wakes w
                WHERE w.run_id=m.run_id AND w.wake_key='module:'||m.module_instance_id)""", (run_id,)).fetchall()
        eligible = []
        for member in missing:
            mid = member["module_instance_id"]
            parent_mid = module_hierarchy.parent_of(conn, mid)
            if parent_mid is not None:
                is_critical = not module_hierarchy.is_ordinary_consultation(conn, mid)
                has_ce = module_hierarchy.report_has_counterevidence(conn, run_id, member["report_ref"])
                if not is_critical:
                    if not has_ce:
                        continue
                    prow = conn.execute(
                        "SELECT status FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (run_id, parent_mid),
                    ).fetchone()
                    if prow is not None and prow["status"] == "OPEN":
                        continue
            eligible.append(member)
        if not eligible:
            return False
        with store.transaction(conn, transaction_owner="ResearchModule", operation="recover_module_delivery", run_id=run_id):
            for member in eligible:
                _wake(conn, member, "module:" + member["module_instance_id"], "report_delivered", [member])
        return True
    active = ",".join("?" for _ in v6_goal.ACTIVE_TASKS)
    from . import v621_policy
    scoped = v621_policy.enabled(conn, run_id)
    l2_filter = (
        " AND NOT EXISTS(SELECT 1 FROM p0_module_hierarchy h WHERE h.module_instance_id=m.module_instance_id AND h.depth>=2)"
        if module_hierarchy.has_tables(conn)
        else ""
    )
    peer_l2_filter = (
        " AND NOT EXISTS(SELECT 1 FROM p0_module_hierarchy hp WHERE hp.module_instance_id=peer.module_instance_id AND hp.depth>=2)"
        if module_hierarchy.has_tables(conn)
        else ""
    )
    rounds = conn.execute(f"""SELECT DISTINCT m.run_id,m.goal_version,m.round FROM v62_module_reports r
        JOIN v62_modules m USING(run_id,module_instance_id) JOIN tasks t ON t.task_id=m.parent_task_id
        WHERE m.run_id=? AND t.status NOT IN ({active}){l2_filter}
        AND NOT EXISTS(SELECT 1 FROM v62_modules peer
                        WHERE peer.run_id=m.run_id AND peer.round=m.round AND peer.status='OPEN'
                          AND (NOT ? OR peer.goal_version=m.goal_version){peer_l2_filter})
        AND NOT EXISTS(SELECT 1 FROM v62_module_wakes w WHERE w.run_id=m.run_id AND
                       (w.wake_key='early:'||m.module_instance_id OR w.wake_key=
                        CASE WHEN ? AND m.goal_version>1 THEN 'goal:'||m.goal_version||':round:'||m.round
                             ELSE 'round:'||m.round END))""", (run_id, *v6_goal.ACTIVE_TASKS, scoped, scoped)).fetchall()
    if not rounds:
        return False
    changed = False
    with store.transaction(conn, transaction_owner="ResearchModule", operation="release_sealed_round", run_id=run_id):
        for member in rounds:
            changed = bool(release_round(conn, member)) or changed
    return changed


def release_round(conn, module, *, publishing=None):
    """Called under the publication/cancellation transaction once a member changes status."""
    if not conn.in_transaction:
        raise RuntimeError("Release the round in the member's state-change transaction")
    from . import harness_policy, module_hierarchy, v621_policy
    rid, number = module["run_id"], module["round"]
    if "module_instance_id" in module.keys() and module_hierarchy.parent_of(conn, module["module_instance_id"]) is not None:
        return None
    if harness_policy.active(conn, rid):
        if publishing:
            return _wake(conn, module, "module:" + publishing["module_instance_id"], "report_delivered", [publishing])
        return None
    version = module["goal_version"] if v621_policy.enabled(conn, rid) else None
    # The Lead may be about to delegate another member of this round. Its durable task
    # yields membership with its decision even across native reconnects or GX restart.
    active = ",".join("?" for _ in v6_goal.ACTIVE_TASKS)
    l2_filter = (
        " AND NOT EXISTS(SELECT 1 FROM p0_module_hierarchy h WHERE h.module_instance_id=m.module_instance_id AND h.depth>=2)"
        if module_hierarchy.has_tables(conn)
        else ""
    )
    if conn.execute(f"""SELECT 1 FROM v62_modules m JOIN tasks t ON t.task_id=m.parent_task_id
                    WHERE m.run_id=? AND m.round=? AND (? IS NULL OR m.goal_version=?)
                      AND (m.status='OPEN' OR t.status IN ({active})){l2_filter} LIMIT 1""",
                    (rid, number, version, version, *v6_goal.ACTIVE_TASKS)).fetchone():
        return None
    released = _released(conn, rid, number)
    rows = conn.execute(f"SELECT r.module_instance_id,r.report_ref FROM v62_module_reports r "
                        f"JOIN v62_modules m USING(module_instance_id,run_id) "
                        f"WHERE m.run_id=? AND m.round=? AND (? IS NULL OR m.goal_version=?){l2_filter} ORDER BY r.rowid",
                        (rid, number, version, version))
    undisclosed = [r for r in rows if r["module_instance_id"] not in released]
    if publishing:
        undisclosed.append(publishing)
    key = f"goal:{version}:round:{number}" if version and version > 1 else f"round:{number}"
    return _wake(conn, module, key, "round_complete", undisclosed)


def _early_reason(module, bundle):
    watches = set(json.loads(module["wake_json"]))
    if "counterevidence" in watches and any(f.get("kind") == "counterevidence" for f in bundle["findings"]):
        return "counterevidence"
    if "gap" in watches and bundle["gaps"]:
        return "gap"
    if "partial" in watches and bundle["status"] == "PARTIAL":
        return "partial"
    if isinstance(bundle.get("partial_handoff"), dict) and bundle["partial_handoff"].get("rejection_escalation"):
        return "subagent_rejection_escalation"
    return None


def _sanitized_rejection_tuple(item):
    """Project only sanitized structured rejection metadata — never raw error prose or unverified numbers."""
    return {
        "attempt_no": item["attempt_no"],
        "rejection_category": item["rejection_category"],
        "field_path": item["field_path"],
        "rule_code": item["rule_code"],
        "raw_attempt_receipt_ref": item["raw_attempt_receipt_ref"],
        "failure_count": item["failure_count"],
        "max_failures": item["max_failures"],
        "task_status": item["task_status"],
        "recorded_at": item["recorded_at"],
    }


def module_rejection_history(conn, run_id, *, task_id=None, module_instance_id=None):
    """Collect sanitized structural rejection metadata from p0_product_repairs for a delegated subagent / module."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"p0_product_repairs", "p0_roots", "v6_decision_tasks", "v62_modules"} <= tables:
        return []
    clauses = ["r.run_id = ?"]
    params = [run_id]
    if task_id is not None:
        clauses.append("r.task_id = ?")
        params.append(task_id)
    if module_instance_id is not None:
        clauses.append("m.module_instance_id = ?")
        params.append(module_instance_id)
    rows = conn.execute(
        f"""SELECT p.rowid AS repair_rowid, m.module_instance_id, m.scope, m.open_key, m.status AS module_status,
                   r.task_id, r.attempt, p.thread_id, p.turn_id, p.call_id,
                   p.category, p.response_json, p.recorded_at
            FROM p0_product_repairs p
            JOIN p0_roots r USING(thread_id)
            JOIN v6_decision_tasks d ON d.run_id = r.run_id AND d.task_id = r.task_id
            JOIN v62_modules m ON m.run_id = d.run_id AND m.scope = d.scope
            WHERE {' AND '.join(clauses)}
            ORDER BY p.rowid ASC""",
        params,
    ).fetchall()
    out = []
    for row in rows:
        try:
            resp = json.loads(row["response_json"]) if row["response_json"] else {}
        except Exception:
            resp = {}
        if not isinstance(resp, dict):
            resp = {}
        field_path = resp.get("pointer")
        if field_path is None:
            field_path = resp.get("field")
        if field_path is not None and not isinstance(field_path, str):
            field_path = None
        rule_code = resp.get("code")
        if rule_code is not None and not isinstance(rule_code, str):
            rule_code = None
        receipt_ref = (
            f"p0_product_repairs:{row['repair_rowid']}:{row['thread_id']}:{row['turn_id']}:{row['call_id']}"
        )
        out.append({
            "rowid": row["repair_rowid"],
            "module_instance_id": row["module_instance_id"],
            "open_key": row["open_key"],
            "module_status": row["module_status"],
            "task_id": row["task_id"],
            "attempt": row["attempt"],
            "attempt_no": row["attempt"],
            "thread_id": row["thread_id"],
            "turn_id": row["turn_id"],
            "call_id": row["call_id"],
            "raw_attempt_receipt_ref": receipt_ref,
            "category": row["category"],
            "rejection_category": row["category"],
            "field_path": field_path,
            "rule_code": rule_code,
            "failure_count": resp.get("failure_count"),
            "max_failures": resp.get("max_failures"),
            "terminal": bool(resp.get("terminal")),
            "task_status": resp.get("task_status"),
            "recorded_at": row["recorded_at"],
        })
    return out


def subagent_rejection_escalations(conn, run_id, *, through_cursor=None):
    """Build sanitized Lead / main-agent visible escalation records for any subagent with repeated rejections."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"p0_product_repairs", "p0_roots", "v6_decision_tasks", "v62_modules"} <= tables:
        return []
    history = module_rejection_history(conn, run_id)
    if not history:
        return []
    by_mod = {}
    for item in history:
        by_mod.setdefault(item["module_instance_id"], []).append(item)
    escalations = []
    for mid, items in by_mod.items():
        # Escalate whenever any attempt hit terminal GX_REPAIR_LIMIT or total rejections >= 2
        terminal_hits = [it for it in items if it.get("terminal")]
        if not terminal_hits and len(items) < 2:
            continue
        mod = conn.execute(
            "SELECT module_instance_id, scope, branch_id, open_key, status FROM v62_modules "
            "WHERE run_id=? AND module_instance_id=?", (run_id, mid)
        ).fetchone()
        if mod is None:
            continue
        rep = conn.execute(
            "SELECT report_ref FROM v62_module_reports WHERE run_id=? AND module_instance_id=?",
            (run_id, mid),
        ).fetchone()
        completed_refs = sorted({
            row["result_ref"]
            for row in conn.execute(
                "SELECT result_ref FROM v6_nodes WHERE run_id=? AND branch_id=? "
                "AND status IN ('SUCCEEDED','REUSED') AND result_ref IS NOT NULL",
                (run_id, mod["branch_id"]),
            ).fetchall()
            if row["result_ref"]
        })
        escalations.append({
            "module_instance_id": mid,
            "open_key": mod["open_key"],
            "module_status": mod["status"],
            "report_ref": rep["report_ref"] if rep else None,
            "escalated_to": "run_lead",
            "decision_required_from": ["run_lead", "main_agent"],
            "categories": sorted({it["rejection_category"] for it in items if it.get("rejection_category")}),
            "total_structural_rejections": len(items),
            "terminal_repair_limits_hit": len(terminal_hits),
            "attempts_with_rejections": sorted({it["attempt_no"] for it in items if it.get("attempt_no") is not None}),
            "completed_result_refs": completed_refs,
            "recent_rejections": [_sanitized_rejection_tuple(it) for it in items[-6:]],
            "verification_actions": [
                "Inspect the structured rejection metadata (raw_attempt_receipt_ref) and completed job outputs directly.",
                "Decide whether to verify/audit completed artifacts, reopen with clarified constraints, or close the Run.",
            ],
        })
    return escalations


def exhausted_report_repairs(conn, task):
    if not task or task["status"] != "BLOCKED":
        return None
    # Only the last, exhausted lease of this task can turn a blocked subagent module into a Lead handback.
    failed = conn.execute(
        """SELECT p.category FROM p0_roots r JOIN p0_root_terminals e USING(thread_id)
           JOIN p0_product_repairs p USING(thread_id,turn_id,call_id)
           WHERE r.task_id=? AND r.attempt=? AND e.reason='GX_REPAIR_LIMIT'
             AND p.category IN ('module_report_structure', 'product_structure')
             AND json_extract(p.response_json,'$.task_status')='BLOCKED'
           ORDER BY p.rowid DESC LIMIT 1""",
        (task["task_id"], task["attempt"])).fetchone()
    if not failed:
        return None
    if failed["category"] == "module_report_structure":
        return "module report structural repair and task attempts exhausted"
    return f"subagent {failed['category']} structural repair and task attempts exhausted"


def _partial_reason(conn, module):
    from . import module_hierarchy, v62_budget, v62_modules
    task = v62_modules._task(conn, module)
    if reason := v62_budget.exhausted(conn, module) or exhausted_report_repairs(conn, task):
        return reason
    if module_hierarchy.open_children(conn, module["run_id"], module["module_instance_id"]):
        return None
    if conn.execute("SELECT 1 FROM budget_reservations WHERE budget_ref=? AND status='HELD' LIMIT 1",
                    (module["budget_ref"],)).fetchone():
        return None
    marks = ",".join("?" for _ in v6_goal.ACTIVE_TASKS)
    active = conn.execute("SELECT 1 FROM v6_decision_tasks d JOIN tasks t USING(task_id) WHERE d.run_id=? "
                          f"AND d.scope=? AND t.status IN ({marks}) LIMIT 1",
                          (module["run_id"], module["scope"], *v6_goal.ACTIVE_TASKS)).fetchone()
    pending = conn.execute("SELECT status FROM v6_nodes WHERE run_id=? AND branch_id=?",
                           (module["run_id"], module["branch_id"]))
    if (not active and all(row[0] in v6_jobs.NODE_TERMINAL for row in pending)
            and v62_modules.worker_slot_exhausted(conn, module, task)):
        return "module worker task allowance exhausted"
    return None


def commit_report(conn, plan):
    from . import v62_budget, v62_modules
    if isinstance(plan, dict):
        return plan
    module, payload, identity = plan.module, plan.payload, plan.identity
    rid, mid = module["run_id"], module["module_instance_id"]
    key = payload["operation_key"]
    with store.transaction(conn, transaction_owner="ResearchModule", operation="publish_report", run_id=rid):
        if not identity:
            # A worker may have published, or the Lead may have cancelled, after GX staged this handback.
            terminal = conn.execute("SELECT status FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                                    (rid, mid)).fetchone()
            if terminal and terminal[0] != "OPEN":
                prior = conn.execute("SELECT receipt_json FROM v62_module_reports WHERE module_instance_id=?",
                                     (mid,)).fetchone()
                return json.loads(prior[0]) if prior else None
        saved = _replay(conn, mid, key, plan.request_sha, identity)
        if saved:
            return saved
        current = v62_modules.require_active(conn, rid, module["scope"])
        root = None
        if identity:
            native = {k: v for k, v in identity.items() if k != "call_id"}
            root, task = _report_authority(conn, native, current)
            if task["context_ref"] != plan.task["context_ref"]:
                raise StaleRevision("The module submitted a different frozen context")
        if (current["grant_json"], current["snapshot_json"]) != (module["grant_json"], module["snapshot_json"]):
            raise StaleRevision("The module's authorized premises changed before publication")
        if not identity and _partial_reason(conn, current) != payload["gaps"][0]:
            return None  # New work, evidence or funding arrived during GX's preparation.
        # Tool receipts and completion manifests are durable. Recheck source and output identities under the fence.
        evidence, _ = _module_evidence(conn, current)
        if not identity and set(evidence) != {source["artifact_ref"] for source in plan.bundle["sources"]}:
            return None
        for source in plan.bundle["sources"]:
            if not all(item in evidence.get(source["artifact_ref"], []) for item in source["receipts"]):
                raise StaleRevision("A source receipt changed before publication")
        ref, = delivery.register_manifest(ArtifactService(conn), plan.manifest,
                                         actor=identity["thread_id"] if identity else "GX")
        conn.execute("UPDATE v62_modules SET status=? WHERE module_instance_id=?", (payload["status"], mid))
        if root:
            v6_decisions.accept_product(conn, root, plan.request_sha, ref)
        else:
            marks = ",".join("?" for _ in v6_goal.ACTIVE_TASKS)
            for row in conn.execute("SELECT t.task_id FROM v6_decision_tasks d JOIN tasks t USING(task_id) "
                                    f"WHERE d.run_id=? AND d.scope=? AND t.status IN ({marks})",
                                    (rid, module["scope"], *v6_goal.ACTIVE_TASKS)).fetchall():
                v6_goal.cancel_decision(conn, rid, row[0], reason="GX delivered a sourced partial report")
        produced_refs = sorted(
            s["artifact_ref"]
            for s in plan.bundle["sources"]
            if any(isinstance(p, dict) and p.get("job_id") for p in s.get("receipts", ()))
        )
        receipt = {k: plan.bundle[k] for k in ("module_instance_id", "module_id", "module_version", "run_id",
                                              "scope", "round", "version", "goal_version", "status", "author", "base")}
        receipt.update(operation_key=key, report_ref=ref, artifact_ref=ref,
                       report_sha256=plan.manifest.entries[0]["sha256"], source_refs=[s["artifact_ref"] for s in plan.bundle["sources"]])
        if produced_refs:
            receipt["produced_artifact_refs"] = produced_refs
        receipt["event_id"] = store.append_event(conn, run_id=rid, kind="v62.module.reported", actor=(
            identity["thread_id"] if identity else "GX"), subject_kind="module", subject_id=mid,
            payload=receipt, evidence_level="EXECUTION_OBSERVED")
        from . import fault_triage, module_hierarchy
        fault_triage.resolve_incidents_on_success(
            conn,
            rid,
            action_keys=("gx_submit_module_report", f"gx_submit_module_report:{module['scope']}", mid),
            event_id=receipt["event_id"],
            branch_id=module["branch_id"],
            scope=module["scope"],
        )
        if identity and payload.get("pi_dispositions"):
            from . import research_dialogue
            receipt["pi_dispositions"] = research_dialogue.dispose(conn, rid, root, identity["turn_id"], task,
                payload["pi_dispositions"], product_ref=ref, product_kind="report", event_id=receipt["event_id"],
                evidence_refs=receipt["source_refs"], effects=[])
        parent_mid = module_hierarchy.parent_of(conn, mid)
        has_counterevidence = any(
            isinstance(f, dict) and f.get("kind") == "counterevidence"
            for f in (plan.bundle.get("findings") or ())
        )
        if parent_mid is not None:
            # L2 consultation worker delivers its concise sourced answer directly to its parent L1.
            # Ordinary completion needs NO Run Lead (L0) countersignature; only critical_dependency
            # or substantive counterevidence whose parent L1 is already closed escalates immediately to L0.
            child_payload = {
                "parent_module_instance_id": parent_mid,
                "parent_scope": f"module:{parent_mid}",
                "scope": f"module:{parent_mid}",
                "child_module_instance_id": mid,
                "child_scope": module["scope"],
                "status": receipt["status"],
                "report_ref": ref,
                "source_refs": list(receipt["source_refs"]),
                "has_counterevidence": has_counterevidence,
                "findings_count": len(plan.bundle.get("findings") or ()),
                "gaps_count": len(plan.bundle.get("gaps") or ()),
            }
            child_ev_id = store.append_event(
                conn,
                run_id=rid,
                kind=module_hierarchy.EVENT_CHILD_REPORTED,
                actor=identity["thread_id"] if identity else "GX",
                subject_kind="module",
                subject_id=parent_mid,
                payload=child_payload,
                evidence_level="EXECUTION_OBSERVED",
            )
            parent_row = conn.execute(
                "SELECT status FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                (rid, parent_mid),
            ).fetchone()
            parent_closed = parent_row is None or parent_row["status"] != "OPEN"
            is_critical = not module_hierarchy.is_ordinary_consultation(conn, mid)
            escalated = False
            wake = None
            if is_critical or (has_counterevidence and parent_closed):
                wake_reason = "counterevidence_from_consultation" if has_counterevidence else "report_delivered"
                wake = _wake(conn, module, "module:" + mid, wake_reason, [receipt])
                escalated = True
            module_hierarchy.record_child_wake(
                conn,
                run_id=rid,
                parent_module_instance_id=parent_mid,
                child_module_instance_id=mid,
                child_status=receipt["status"],
                report_ref=ref,
                event_id=child_ev_id,
                has_counterevidence=has_counterevidence,
                counterevidence_escalated_to_run=escalated,
            )
            receipt["parent_module_instance_id"] = parent_mid
            receipt["child_delivery_event_id"] = child_ev_id
            receipt["has_counterevidence"] = has_counterevidence
            receipt["wake_event_id"] = wake
        else:
            # Current research delivers each L1 report as it arrives. Frozen legacy studies retain their round barrier.
            wake = release_round(conn, module, publishing=receipt)
            reason = _early_reason(module, plan.bundle)
            if wake is None and not reason:
                from . import v62_rounds
                reason = v62_rounds.early_reason(conn, module, plan.bundle)
            if wake is None and reason and mid not in _released(conn, rid, module["round"]):
                wake = _wake(conn, module, "early:" + mid, reason, [receipt])
            receipt["wake_event_id"] = wake
            # If any child L2 worker found substantive counterevidence that L1's report did NOT cite,
            # escalate that child counterevidence directly to L0 so closeout cannot miss it.
            cited_set = set(receipt["source_refs"])
            for cwake in module_hierarchy.child_wakes_for_parent(conn, rid, mid):
                if (
                    int(cwake.get("has_counterevidence") or 0) == 1
                    and int(cwake.get("counterevidence_escalated_to_run") or 0) == 0
                    and cwake.get("report_ref")
                    and cwake["report_ref"] not in cited_set
                ):
                    cmid = cwake["child_module_instance_id"]
                    cmod = conn.execute(
                        "SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (rid, cmid),
                    ).fetchone()
                    crep = conn.execute(
                        "SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND module_instance_id=?",
                        (rid, cmid),
                    ).fetchone()
                    if cmod is not None and crep is not None:
                        _wake(conn, cmod, "module:" + cmid, "counterevidence_from_consultation", [json.loads(crep["receipt_json"])])
                        conn.execute(
                            "UPDATE p0_module_child_wakes SET counterevidence_escalated_to_run=1 "
                            "WHERE run_id=? AND parent_module_instance_id=? AND child_module_instance_id=?",
                            (rid, mid, cmid),
                        )
        if identity and harness_policy.current(conn, rid):
            from . import research_report_facts
            advisory = research_report_facts.module_advisory(conn, plan.task, current, ref)
            if advisory:
                # Only the submitting native binding gets this scoped callback. The
                # report/wake above contain the public product and no private material.
                receipt["delivery_advisory"] = advisory
        conn.execute("INSERT INTO v62_module_reports(module_instance_id,run_id,report_ref,operation_key,"
                     "request_sha256,receipt_json) VALUES(?,?,?,?,?,?)", (mid, rid, ref, key, plan.request_sha, store._j(receipt)))
        from . import fault_triage, seat_routing
        seat_routing.record_report_delivered(
            conn,
            rid,
            current,
            ref,
            receipt["event_id"],
            wake,
            receipt["author"]["kind"],
            report_status=receipt["status"],
        )
        fault_triage.mark_diagnostic_reported(conn, rid, current, ref)
        v62_budget.close_if_settled(conn, current["budget_ref"])
        return receipt


def submit_report(conn, **call):
    plan = prepare_report(conn, **call)
    receipt = commit_report(conn, plan)
    try:
        run_id = call.get("run_id")
        if (
            run_id
            and not conn.in_transaction
            and isinstance(receipt, dict)
            and receipt.get("status") == "COMPLETE"
            and not (isinstance(plan, Report) and isinstance(plan.bundle.get("diagnostic_summary"), dict))
        ):
            from . import evidence_audit_closeout, upgrade_flags
            if upgrade_flags.evidence_table_and_async_audit(conn, run_id):
                payload = call.get("payload") if isinstance(call.get("payload"), dict) else {}
                parts = []
                for f in payload.get("findings") or ():
                    if isinstance(f, dict) and isinstance(f.get("text"), str):
                        parts.append(f["text"])
                for ns in payload.get("next_steps") or ():
                    if isinstance(ns, str):
                        parts.append(ns)
                draft_text = "\n".join(parts).strip()
                if draft_text:
                    ev_table = evidence_audit_closeout.build_evidence_table(
                        conn, run_id, through_event=receipt.get("event_id")
                    )
                    evidence_audit_closeout.trigger_async_closeout_audit(
                        conn,
                        run_id,
                        trigger_kind="module_report_recommendation",
                        trigger_event_id=receipt.get("event_id"),
                        draft_text=draft_text,
                        draft_version=str(receipt.get("report_sha256") or receipt.get("report_ref") or ""),
                        evidence_table=ev_table,
                    )
    except Exception:
        pass
    return receipt


def partial(conn, module, reason):
    """Finish from durable evidence with no model reservation, call or synthetic worker lease."""
    from .v62_modules import require_active
    if conn.in_transaction:
        raise RuntimeError("Prepare a GX partial report outside the writer")
    mid, rid = module["module_instance_id"], module["run_id"]
    saved = conn.execute("SELECT receipt_json FROM v62_module_reports WHERE module_instance_id=?", (mid,)).fetchone()
    if saved:
        return json.loads(saved[0])
    require_active(conn, rid, module["scope"])
    task = conn.execute("SELECT d.*,t.attempt FROM v6_decision_tasks d JOIN tasks t USING(task_id) "
                        "WHERE d.run_id=? AND d.scope=? ORDER BY d.rowid DESC LIMIT 1", (rid, module["scope"])).fetchone()
    if not task:
        raise SchemaInvalid("GX partial must reference the module's frozen decision task")
    progress = {} if harness_policy.current(conn, rid) else None
    evidence, restricted_reads = _module_evidence(conn, module)
    next_steps = []
    rejection_history = module_rejection_history(conn, rid, module_instance_id=mid)
    if progress is not None:
        from .. import budgets
        account = budgets.state(conn, module["budget_ref"])
        token_receipts = conn.execute("SELECT confidence,count(*) AS turns,sum(settled_tokens) AS tokens "
            "FROM p0_meter_native_turns WHERE budget_ref=? GROUP BY confidence ORDER BY confidence", (module["budget_ref"],))
        progress.update(reason=reason, budget={"limits": account["limits"], "charged": account["spent"],
                                               "token_receipts": [dict(line) for line in token_receipts]})
        next_steps.append("If work remains, pass this report_ref and any needed original inputs to gx_open_module "
                          "with a bounded sub_budget. Reuse the saved source locators and completed outputs.")
    if rejection_history:
        if progress is None:
            progress = {"reason": reason}
        produced_refs = sorted(
            ref for ref, proofs in evidence.items()
            if any(isinstance(p, dict) and p.get("job_id") for p in proofs)
        )
        progress["rejection_escalation"] = {
            "escalated_to": "run_lead",
            "decision_required_from": ["run_lead", "main_agent"],
            "escalation_reason": reason,
            "module_instance_id": mid,
            "task_id": task["task_id"],
            "attempts_exhausted": task["attempt"],
            "categories": sorted({it["rejection_category"] for it in rejection_history if it.get("rejection_category")}),
            "total_structural_rejections": len(rejection_history),
            "completed_artifact_refs": produced_refs,
            "rejections": [_sanitized_rejection_tuple(it) for it in rejection_history[-8:]],
            "verification_actions": [
                "Run Lead or main agent should inspect the structured rejection metadata (raw_attempt_receipt_ref) and completed job outputs directly.",
                "Decide whether to audit/adopt completed artifacts, reopen the subagent with clarified constraints, or close the Run.",
            ],
        }
        next_steps.append("Run Lead / main agent verification required: inspect partial_handoff.rejection_escalation "
                          "and completed artifacts before reopening or closing.")
    payload = dict(operation_key="gx.partial:" + mid, status="PARTIAL", findings=[], artifact_refs=sorted(evidence),
                   gaps=[reason], next_steps=next_steps)
    return commit_report(conn, _stage(conn, module, task, None, payload, evidence, restricted_reads,
                                      attempt=task["attempt"], partial_handoff=progress))


def scoped_partial_progress(conn, bundle, visible, *, lead_event=None):
    """Project saved progress only for original sources and Job outputs this recipient can read."""
    from . import v62_native
    sources = [source for source in bundle["sources"] if source["artifact_ref"] in visible]
    if not sources:
        return {}
    progress = {}
    read_keys = set()
    for source in sources:
        for proof in source["receipts"]:
            if proof.get("tool") in ("gx_read_source", "gx_extract_evidence", "gx_review_evidence", "gx_read_artifact") and proof.get("operation_key"):
                read_keys.add(proof["operation_key"])
            if proof.get("output_name") and "completed_output" not in progress:
                progress["completed_output"] = {"artifact_ref": source["artifact_ref"], "job_id": proof["job_id"],
                                                "output_name": proof["output_name"]}
    rid = bundle["run_id"]
    readable = {source["artifact_ref"] for source in sources}
    operations = v62_native.operation_receipts(conn, rid, bundle["module_instance_id"]) if read_keys else ()
    for op in reversed(operations):
        refs = set(op.get("source_refs", ())) | set(op.get("artifact_refs", ()))
        if op.get("operation_key") not in read_keys or not refs <= readable:
            continue
        if op["tool"] == "gx_read_source" and op.get("receipt_id") and "last_source_read" not in progress:
            progress["last_source_read"] = {"source_ref": op["source_refs"][0], "segment_id": op["segment_id"],
                                            "receipt_id": op["receipt_id"]}
        elif op["tool"] in ("gx_extract_evidence", "gx_review_evidence") and "last_evidence" not in progress:
            progress["last_evidence"] = {"artifact_ref": op["artifact_refs"][0], "tool": op["tool"]}
        elif op["tool"] == "gx_read_artifact" and "last_artifact_read" not in progress:
            progress["last_artifact_read"] = {"artifact_ref": op["source_refs"][0]}
    if lead_event is not None:
        from . import research_topics
        hints = research_topics.lead_preview(conn, rid, bundle["goal_version"], readable, before_event=lead_event)
        hint = next((item for item in reversed(hints) if item.get("sender_scope") == bundle["scope"]), None)
        if hint:
            progress["shared_hint"] = {k: hint[k] for k in ("hint_id", "topic")}
    return progress


def _size(value):
    return len(ids.canonical_json(value).encode("utf-8"))


def _fit_string(item, key, text, available):
    """Largest valid Unicode prefix that also fits after JSON string escaping."""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        item[key] = text[:mid]
        if _size(item) <= available:
            lo = mid
        else:
            hi = mid - 1
    item[key] = text[:lo]
    return lo


def _base(bundle, ref):
    return {**{k: bundle[k] for k in ("module_instance_id", "module_id", "module_version", "round", "version", "goal_version", "status")},
            **({"applicability": bundle["applicability"]} if "applicability" in bundle else {}),
            "report_ref": ref}


def _excerpt(text, limit=240):
    raw = text.encode("utf-8")
    return text if len(raw) <= limit else raw[:limit - 3].decode("utf-8", errors="ignore") + "…"


def project_counterevidence(bundle, *, report_ref=None, scope=None, visible_refs=None, include_metadata=False):
    """Project counterevidence findings from a full published module report bundle.

    Preserves original source_refs, evidence_status, and visibility scope while applying
    existing endpoint/unverified text redaction rules.
    """
    if not isinstance(bundle, dict):
        return []
    pending_endpoints = (
        bundle.get("schema") == "gx.v623.module_report_bundle.1"
        and bool(bundle.get("verified_metrics"))
    )
    visible_set = set(visible_refs) if visible_refs is not None else None
    projected = []
    for finding in bundle.get("findings") or ():
        if not isinstance(finding, dict) or finding.get("kind") != "counterevidence":
            continue
        raw_refs = [r for r in (finding.get("source_refs") or ()) if isinstance(r, str) and r]
        text = ("A named measurement was flagged for review." if finding.get("metric_refs")
                else _excerpt(finding.get("text") or ""))
        if pending_endpoints and finding.get("evidence_status") == "UNVERIFIED":
            text = "A qualitative note flags this source for review."
        entry = {"text": text, "source_refs": list(raw_refs)}
        if "evidence_status" in finding:
            entry["evidence_status"] = finding["evidence_status"]
        if include_metadata:
            if visible_set is not None:
                shown_refs = [r for r in raw_refs if r in visible_set]
                redacted = len(raw_refs) - len(shown_refs)
                entry["source_refs"] = shown_refs
                entry["visibility_scope"] = {
                    "scope": scope or bundle.get("scope"),
                    "redacted_out_of_scope_refs": redacted,
                }
            else:
                entry["visibility_scope"] = {
                    "scope": scope or bundle.get("scope"),
                    "redacted_out_of_scope_refs": 0,
                }
            if report_ref:
                entry["report_ref"] = report_ref
            if bundle.get("module_instance_id"):
                entry["module_instance_id"] = bundle["module_instance_id"]
            if finding.get("metric_refs"):
                entry["has_metric_refs"] = True
        projected.append(entry)
    return projected


def _index_entry(bundle, ref):
    # All released counterevidence and its original citation links remain discoverable by
    # the Lead, even when the native packet cannot fit one summary per report.
    from . import research_handoff
    entry = {**_base(bundle, ref)}
    if (authored := research_handoff.message_preview(bundle)) is not None:
        entry["researcher_message"] = authored
    if authored is not None or "commission" in bundle:
        entry["gx_facts"] = research_handoff.execution_facts(bundle)
    if "commission" in bundle:
        facts = entry["gx_facts"]
        facts.update(commission=bundle["commission"], author_kind=bundle["author"]["kind"], status=bundle["status"])
        if bundle.get("query_records"):
            facts["query_records"] = bundle["query_records"]
    if bundle.get("schema") == "gx.v623.module_report_bundle.1":
        entry.update(endpoint_total=len(bundle["verified_metrics"]), pending_endpoints=bool(bundle["verified_metrics"]))
    counters = project_counterevidence(bundle, report_ref=ref, include_metadata=False)
    if counters:
        entry["counterevidence"] = counters
    return entry


def _compact(index):
    entry = {k: index[k] for k in ("module_instance_id", "status", "report_ref", "applicability") if k in index}
    if index.get("counterevidence"):
        first = index["counterevidence"][0]
        entry["counterevidence"] = [{**first, "source_refs": first["source_refs"][:1]}]
    entry["truncated"] = True
    return entry


def _preview(bundle, index, limit):
    base = _base(bundle, index["report_ref"])
    full = {**base, **{k: bundle[k] for k in ("findings", "gaps", "next_steps", "artifact_refs")},
            "truncated": False}
    from . import v623_endpoints as endpoints
    automatic = bundle.get("schema") == endpoints.REPORT
    if automatic:
        rows = endpoints.compact_rows(bundle["verified_metrics"], source_ref=index["report_ref"])
        preferred = set(index.get("comparison_endpoint_keys", ()))
        rows.sort(key=lambda r: r["key"] not in preferred)
        full.update(endpoint_total=len(rows), endpoint_rows=rows, pending_endpoints=False)
    proof_fields = ("verified_metrics", "source_quotations") if "verified_metrics" in bundle else ("metrics", "source_quotations")
    for field in (*proof_fields, "qualitative_notes"):
        if bundle.get(field):
            full[field] = bundle[field]
    if "partial_handoff" in index:
        full["partial_handoff"] = index["partial_handoff"]
    if "researcher_message" in index:
        full["researcher_message"] = index["researcher_message"]
        full["gx_facts"] = index["gx_facts"]
    if index.get("counterevidence"):
        full["counterevidence"] = index["counterevidence"]
    if _size(full) <= limit:
        return full
    preview = _compact(index)
    if automatic and rows:
        # Even a short packet carries either a verified value or a durable pending reference.
        preview = {"report_ref": index["report_ref"], "truncated": True}
        endpoints.fit(preview, rows, len(rows), lambda: _size(preview) <= limit)
        if _size(preview) > limit:
            return None
        for key, value in _compact(index).items():
            if key not in preview:
                preview[key] = value
                if _size(preview) > limit:
                    del preview[key]
    if _size(preview) > limit:
        if "counterevidence" not in preview:
            return None
        counter = preview["counterevidence"][0]
        text = counter["text"]
        room = limit - _size(preview) + _size(counter)
        if not _fit_string(counter, "text", text, room):
            return None
    if "partial_handoff" in index:
        preview["partial_handoff"] = index["partial_handoff"]
        if _size(preview) > limit:
            del preview["partial_handoff"]
    for field in proof_fields:
        if bundle.get(field):
            preview[field] = []
            for proof in bundle[field]:
                preview[field].append(proof)
                if _size(preview) > limit:
                    preview[field].pop()
                    break
            if not preview[field]:
                del preview[field]
    if "researcher_message" in index:
        preview["researcher_message"] = index["researcher_message"]
        if _size(preview) > limit:
            preview["researcher_message"] = {"author_kind": index["researcher_message"]["author_kind"], "read_full_report": True}
            if _size(preview) > limit:
                del preview["researcher_message"]
    for key, value in base.items():
        if key not in preview:
            preview[key] = value
            if _size(preview) > limit:
                del preview[key]
    for field in ("findings", "gaps", "next_steps", "artifact_refs"):
        if not bundle[field] or (preview.get("pending_endpoints") and field in ("gaps","next_steps")):
            continue
        preview[field] = []
        if _size(preview) > limit:
            del preview[field]
            continue
        for value in bundle[field]:
            if field == "findings":
                if preview.get("pending_endpoints") and value.get("evidence_status") == "UNVERIFIED":
                    continue
                if value.get("kind") == "counterevidence":
                    continue  # The priority cue already carries the report link and first citation.
                if value.get("metric_refs") and not set(value["metric_refs"]) <= {
                        m["metric_ref"] for m in preview.get("verified_metrics", ())}:
                    continue  # A clipped or missing proof cannot deliver a verified numerical reading.
                entry = {**value, "source_refs": value["source_refs"][:1], "text": ""}
                preview[field].append(entry)
                room = limit - _size(preview) + _size(entry)
                if not _fit_string(entry, "text", value["text"], room):
                    preview[field].pop()
                    break
            else:
                preview[field].append(value)
                if _size(preview) > limit:
                    preview[field].pop()
                    break
    notes = bundle.get("qualitative_notes")
    if notes and not preview.get("pending_endpoints"):
        preview["qualitative_notes"] = notes
        if _size(preview) > limit:
            del preview["qualitative_notes"]
    return preview


def _released_rows(conn, rid, through_cursor):
    visible = _released(conn, rid, through_cursor=through_cursor)
    from . import v621_goal_scope
    version = v621_goal_scope.active(conn, rid)
    rows = conn.execute("""SELECT r.module_instance_id,r.report_ref,r.receipt_json FROM v62_module_reports r
        JOIN v62_modules m USING(module_instance_id,run_id) WHERE r.run_id=? AND (? IS NULL OR m.goal_version=?)
        ORDER BY r.rowid""", (rid, version, version))
    return [row for row in rows if row["module_instance_id"] in visible]


def released_report_refs(conn, run_id, through_cursor=None):
    return [row["report_ref"] for row in _released_rows(conn, run_id, through_cursor)]


def released_evidence_refs(conn, run_id, through_cursor=None):
    refs = []
    for row in _released_rows(conn, run_id, through_cursor):
        refs.append(row["report_ref"])
        refs.extend(store.loads(row, "receipt_json")["source_refs"])
    return list(dict.fromkeys(refs))


def report_views(conn, run_id, *, per_report_bytes=4096, total_bytes=16384, through_cursor=None, lead_refs=()):
    """A bounded projection plus a complete, source-linked index for the archived Lead context."""
    from .v62_modules import _assert_sources
    service = ArtifactService(conn)
    from . import v621_goal_scope, v621_policy, v623_comparison
    comparisons = ()
    if v621_policy.live_science(conn, run_id):
        comparisons = v623_comparison.bindings(conn, run_id, v621_goal_scope.active(conn, run_id), through_cursor)
    released = []
    for row in _released_rows(conn, run_id, through_cursor):
        ref = row["report_ref"]
        bundle = service.read_json(ref)
        module = conn.execute("SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                              (run_id, row["module_instance_id"])).fetchone()
        try:
            _assert_sources(conn, run_id, module["goal_version"], store.loads(module, "grant_json"),
                            store.loads(module, "snapshot_json"), for_projection=True)
        except StaleRevision:
            bundle["applicability"] = "historical_revalidation_required"
        index = _index_entry(bundle, ref)
        if "partial_handoff" in bundle:
            # The Lead authored the commission. Its wording belongs on this scope's packet only.
            index["partial_handoff"] = {**bundle["partial_handoff"], "expected_delivery": _excerpt(module["expected_delivery"]),
                                       "next_step": bundle["next_steps"][0]}
            released_refs = {s["artifact_ref"] for s in bundle["sources"]}
            index["partial_handoff"].update(scoped_partial_progress(conn, bundle, set(lead_refs) | released_refs,
                lead_event=store.loads(row, "receipt_json")["event_id"]))
            originals = [ref for ref in store.loads(module, "grant_json")["input_refs"]
                         if ref in lead_refs and ref not in released_refs]
            if originals:
                index["partial_handoff"].update(additional_original_inputs=originals[:4], additional_original_count=len(originals))
        if "commission" in bundle:
            # The commissioning Lead owns the instructions. Keep their wording out
            # of the broadly released artifact and other researchers' receipts.
            question_id = json.loads(module["grant_json"]).get("route_intent") or module["module_instance_id"]
            index["gx_facts"]["commission"] = {**bundle["commission"], "question_id":question_id,
                                               "question":module["focus"], "expected_delivery":module["expected_delivery"]}
        if comparisons and bundle.get("verified_metrics"):
            from .v623_endpoints import comparison_keys
            preferred = comparison_keys(conn, bundle["verified_metrics"], comparisons)
            if preferred:
                index["comparison_endpoint_keys"] = sorted(preferred)
        released.append((bundle, index))

    # Decide which entries can fit before adding ordinary prose. Older adverse
    # findings retain priority even when newer routine reports fill the same cursor.
    order = sorted(range(len(released)), key=lambda i: (not released[i][1].get("counterevidence"),
                   not released[i][1].get("comparison_endpoint_keys"), -i))
    previews = {}
    remaining = total_bytes - 2
    for position, i in enumerate(order):
        bundle, index = released[i]
        available = remaining - bool(previews)
        share = available // (len(order) - position)
        limit = min(per_report_bytes, available, max(share, _size(_compact(index))))
        preview = _preview(bundle, index, limit)
        if preview is not None:
            previews[i] = preview
            remaining = available - _size(preview)
    return [previews[i] for i in sorted(previews)], [index for _, index in released]


def report_projection(conn, run_id, **limits):
    summaries, _ = report_views(conn, run_id, **limits)
    return summaries
