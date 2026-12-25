"""Publish one sourced, immutable report per module and release reports to its Lead by round."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from ..artifacts import ArtifactService, delivery, document_origin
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
    extra.update(("pi_dispositions", "actionable_comment"))
    if not isinstance(payload, dict) or not _FIELDS <= set(payload) <= _FIELDS | extra:
        raise SchemaInvalid("Supply report content, status, artifact references and an operation key")
    if (not isinstance(payload["operation_key"], str) or not payload["operation_key"].strip()
            or payload["status"] not in ("COMPLETE", "PARTIAL") or not isinstance(payload["findings"], list)):
        raise SchemaInvalid("Invalid module report operation key, status or findings")
    if not all(_strings(payload[k]) for k in ("artifact_refs", "gaps", "next_steps")):
        raise SchemaInvalid("Report references, gaps and next steps must be lists of nonempty strings")
    if "pi_dispositions" in payload and not isinstance(payload["pi_dispositions"], list):
        raise SchemaInvalid("Supply PI dispositions as a list")
    if "actionable_comment" in payload and payload["actionable_comment"] is not None:
        from . import evidence_audit_closeout
        if (not isinstance(payload["actionable_comment"], dict)
                or evidence_audit_closeout.validate_verifier_comment(payload["actionable_comment"]) is None):
            raise SchemaInvalid(
                "actionable_comment must provide nonempty sentence, source_ref, and narrowed_wording",
                details={"field": "actionable_comment"},
            )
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
        if op.get("read_view") == "gx.artifact.json_index/1":
            continue
        refs = set(op.get("source_refs", ())) | set(op.get("artifact_refs", ()))
        # Released reports grant their cited sources to peers. Do not release a private
        # PI original or its extracted quotation through that otherwise public path.
        if private.intersection(refs):
            private.update(op.get("artifact_refs", ()))
            restricted_reads.update(refs & private)
            continue
        scoped = ({"scoped_pointer": op["json_pointer"], "fragment_sha256": op.get("fragment_sha256")}
                  if op.get("read_view") == "gx.artifact.json_projection/1" else {})
        for ref in refs:
            op_key = op.get("operation_key") or op.get("transform_id") or op.get("call_id") or ""
            res_sha = op.get("result_sha256") or op.get("artifact_sha256", {}).get(ref) or op.get("source_sha256") or ""
            proofs.setdefault(ref, []).append({"tool": op.get("tool", ""), "operation_key": op_key,
                                             "result_sha256": res_sha, **scoped,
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


def _publication_citations(conn, run_id, payload, evidence):
    from . import v62_sources
    def resolve(ref):
        return v62_sources.publication_citation(conn, run_id, ref, evidence)
    def finding(item):
        if not isinstance(item, dict):
            return item
        refs = item.get("source_refs")
        if refs is None or refs == []:
            # Text can supply an exact identifier. Guessing from a seat's only other
            # artifact would erroneously attach unrelated evidence to a statement.
            ids_in_text = set(re.findall(r"\bPMC[1-9][0-9]{0,11}\b", str(item.get("text", "")), re.I))
            if len(ids_in_text) == 1:
                alias, = ids_in_text
                explicit = resolve(alias)
                if explicit in evidence:
                    return {**item, "source_refs":[explicit]}
        if not _strings(refs):
            return item
        return {**item, "source_refs":[resolve(ref) for ref in refs]}
    if not isinstance(payload, dict):
        return payload
    result = dict(payload)
    if _strings(result.get("artifact_refs")):
        result["artifact_refs"] = [resolve(ref) for ref in result["artifact_refs"]]
    for key in ("findings", "qualitative_notes"):
        if isinstance(result.get(key), list):
            result[key] = [finding(item) for item in result[key]]
    return result


def _stage(conn, module, task, identity, payload, evidence, restricted_reads, *, attempt, partial_handoff=None, diagnostic_summary=None, short_answer=None, request_sha=None):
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
    if short_answer is not None:
        bundle["short_answer"] = short_answer
    from . import research_handoff, v621_metrics, v621_policy
    bundle["render_version"] = v621_metrics.writing_renderer(v621_policy.pinned(conn, module["run_id"]))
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
    if payload.get("actionable_comment") is not None:
        from . import evidence_audit_closeout
        validated_comment = evidence_audit_closeout.validate_verifier_comment(payload["actionable_comment"])
        if validated_comment is not None:
            bundle["actionable_comment"] = validated_comment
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


def is_short_answer_payload(payload):
    """Detect lightweight short-answer shortcut `{operation_key, answer, source_refs?, counterevidence?}`."""
    return (
        isinstance(payload, dict)
        and "answer" in payload
        and "status" not in payload
        and "findings" not in payload
    )


def assemble_short_answer_report(module, payload, evidence):
    """Assemble a valid report bundle from a consultation worker's lightweight `{answer, source_refs}` payload."""
    allowed = {"operation_key", "answer", "source_refs", "counterevidence"}
    if not isinstance(payload, dict) or (set(payload) - allowed):
        raise SchemaInvalid("Short-answer consultation report accepts operation_key, answer, source_refs, and optional counterevidence")
    op_key = payload.get("operation_key")
    answer = payload.get("answer")
    if not isinstance(op_key, str) or not op_key.strip():
        raise SchemaInvalid("operation_key must be a nonempty string")
    if not isinstance(answer, str) or not answer.strip():
        raise SchemaInvalid("answer must be a nonempty string")
    raw_refs = payload.get("source_refs")
    if raw_refs is None:
        resolved_refs = sorted(evidence.keys())
    else:
        if not _strings(raw_refs):
            raise SchemaInvalid("source_refs must be a list of nonempty strings")
        resolved_refs = list(dict.fromkeys(r.strip() for r in raw_refs))
    if not resolved_refs:
        raise SchemaInvalid("Read at least one authorized source or supply verified source_refs for the short answer")
    findings = [{"text": answer.strip(), "source_refs": resolved_refs, "kind": "observation"}]
    ce_list = payload.get("counterevidence") or []
    if not isinstance(ce_list, list):
        raise SchemaInvalid("counterevidence must be a list of {text, source_refs} objects")
    ce_refs = []
    ce_summaries = []
    for item in ce_list:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("text"), str)
            or not item["text"].strip()
            or not _strings(item.get("source_refs"))
            or not item["source_refs"]
        ):
            raise SchemaInvalid("Each counterevidence item requires nonempty text and source_refs")
        irefs = list(dict.fromkeys(r.strip() for r in item["source_refs"]))
        findings.append({"text": item["text"].strip(), "source_refs": irefs, "kind": "counterevidence"})
        ce_refs.extend(irefs)
        ce_summaries.append({"text": item["text"].strip(), "source_refs": irefs})
    all_refs = sorted(set(resolved_refs) | set(ce_refs))
    assembled = {
        "operation_key": op_key.strip(),
        "status": "COMPLETE",
        "findings": findings,
        "artifact_refs": all_refs,
        "gaps": [],
        "next_steps": [],
    }
    short_answer = {
        "question": module["focus"],
        "answer": answer.strip(),
        "source_refs": resolved_refs,
        "has_counterevidence": bool(ce_summaries),
        **({"counterevidence": ce_summaries} if ce_summaries else {}),
    }
    return assembled, short_answer


def prepare_report(conn, *, run_id, task_id, lease_id, thread_id, turn_id, call_id, payload):
    if conn.in_transaction:
        raise RuntimeError("Prepare report bytes and verify original evidence outside the write transaction")
    from . import fault_triage, module_hierarchy, v621_policy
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
    if is_short_answer_payload(payload):
        module = module or _task_module(conn, run_id, task_id)
        if module_hierarchy.is_consultation_worker(conn, module["module_instance_id"]):
            caller_sha = ids.sha256_of_obj(payload)
            op_key = payload.get("operation_key") if isinstance(payload, dict) else None
            if isinstance(op_key, str) and op_key.strip():
                saved = _replay(conn, module["module_instance_id"], op_key.strip(), caller_sha, identity)
                if saved:
                    return saved
            root, task = _report_authority(conn, identity, module)
            evidence, restricted_reads = _module_evidence(conn, module)
            try:
                from . import v62_sources
                if isinstance(payload.get("source_refs"), list):
                    payload = {**payload, "source_refs":[v62_sources.publication_citation(conn, run_id, ref, evidence)
                                                        for ref in payload["source_refs"]]}
                assembled, short_answer = assemble_short_answer_report(module, payload, evidence)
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
                short_answer=short_answer,
                request_sha=caller_sha,
            )
    module = module or _task_module(conn, run_id, task_id)
    caller_sha = ids.sha256_of_obj(payload)
    if isinstance(payload, dict) and isinstance(payload.get("operation_key"), str):
        saved = _replay(conn, module["module_instance_id"], payload["operation_key"], caller_sha, identity)
        if saved:
            return saved
    root, task = _report_authority(conn, identity, module)
    evidence, restricted_reads = _module_evidence(conn, module)
    try:
        payload = _publication_citations(conn, run_id, payload, evidence)
        _validate(payload, current=v621_policy.current(conn, run_id))
    except SchemaInvalid as exc:
        exc.details["category"] = "module_report_structure"
        raise
    return _stage(conn, module, task, dict(identity, call_id=call_id), payload, evidence, restricted_reads,
                  attempt=root["attempt"], request_sha=caller_sha)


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


def _run_has_inflight_work(conn, run_id, *, exclude_module_id=None):
    """True if Run Lead already has an active task, non-module running/pending jobs, or open stage modules."""
    from . import module_hierarchy, v62_lead
    if v6_goal._open(conn, run_id) is not None:
        return True
    mod_branches = v62_lead.branch_ids(conn, run_id)
    for row in conn.execute(
        "SELECT branch_id FROM v6_nodes WHERE run_id=? AND status IN ('PENDING','RUNNING','CANCEL_REQUESTED')",
        (run_id,),
    ).fetchall():
        if row["branch_id"] not in mod_branches:
            return True
    for row in conn.execute(
        "SELECT module_instance_id, grant_json FROM v62_modules WHERE run_id=? AND status='OPEN'",
        (run_id,),
    ).fetchall():
        if exclude_module_id and row["module_instance_id"] == exclude_module_id:
            continue
        if not module_hierarchy.is_ordinary_consultation(conn, row["module_instance_id"]):
            return True
    return False


def reconcile_rounds(conn, run_id):
    """Recover unpublished reports when a delegating task terminated by another path."""
    from . import harness_policy, module_hierarchy
    if harness_policy.active(conn, run_id):
        # Each completed instance is delivered to the Lead in the publication transaction.
        # This recovery scan also covers previously persisted reports without their wake.
        # Ordinary L2 consultation workers report only to their parent L1 and do NOT wake L0.
        # Ordinary L0 consultation workers without counterevidence ride inline into the next
        # natural brief while independent work is in flight, and wake L0 once idle.
        missing = conn.execute("""SELECT m.run_id,m.goal_version,m.round,r.module_instance_id,r.report_ref
            FROM v62_module_reports r JOIN v62_modules m USING(run_id,module_instance_id)
            WHERE m.run_id=? AND NOT EXISTS(SELECT 1 FROM v62_module_wakes w
                WHERE w.run_id=m.run_id AND w.wake_key='module:'||m.module_instance_id)""", (run_id,)).fetchall()
        eligible = []
        for member in missing:
            mid = member["module_instance_id"]
            parent_mid = module_hierarchy.parent_of(conn, mid)
            is_ordinary = module_hierarchy.is_ordinary_consultation(conn, mid)
            has_ce = module_hierarchy.report_has_counterevidence(conn, run_id, member["report_ref"])
            if parent_mid is not None:
                if is_ordinary:
                    if not has_ce:
                        continue
                    prow = conn.execute(
                        "SELECT status FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (run_id, parent_mid),
                    ).fetchone()
                    if prow is not None and prow["status"] == "OPEN":
                        continue
            elif is_ordinary and not has_ce:
                if _run_has_inflight_work(conn, run_id, exclude_module_id=mid):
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


def subagent_rejection_escalations(conn, run_id):
    """Build sanitized Lead / main-agent visible escalation records from live runtime diagnostics at brief-freeze time.

    Unlike cursor-bounded report and evidence helpers, rejection diagnostics summarize live runtime
    state when a brief is frozen; unapproved diagnostic refs are never added to visible_refs, and
    later rejections never mutate an already persisted brief.
    """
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


def _report_origin(bundle):
    """A finding depends on its actual citations; other attached sources are background."""
    required = set()
    findings = []
    for index, finding in enumerate(bundle["findings"]):
        refs = list(dict.fromkeys(finding["source_refs"]))
        findings.append({"index":index, "parents":refs})
        required.update(refs)
    required.update(metric["artifact_ref"] for metric in bundle.get("verified_metrics", ()) if metric.get("artifact_ref"))
    background = sorted(s["artifact_ref"] for s in bundle["sources"] if s["artifact_ref"] not in required)
    return {**document_origin(sorted(required)), "source_role":"signed_report", "findings":findings,
            "background_refs":background}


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
        ref, = delivery.register_manifest(
            ArtifactService(conn), plan.manifest, actor=identity["thread_id"] if identity else "GX",
            evidence_origin=_report_origin(plan.bundle))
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
        if "render_version" in plan.bundle:
            receipt["render_version"] = plan.bundle["render_version"]
        receipt.update(operation_key=key, report_ref=ref, artifact_ref=ref,
                       report_sha256=plan.manifest.entries[0]["sha256"], source_refs=[s["artifact_ref"] for s in plan.bundle["sources"]])
        if produced_refs:
            receipt["produced_artifact_refs"] = produced_refs
        frozen_task = plan.task
        receipt.update(
            v6_decisions.task_snapshot_audit(
                conn,
                rid,
                frozen_task["task_id"],
                frozen_task["context_ref"],
                root=root,
                scope=module["scope"],
            )
        )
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
            # Ordinary zero-nesting L0 consultation workers without counterevidence do not burn a standalone wake
            # when other Run Lead tasks, jobs, or stage modules are already in flight (answer rides inline).
            is_l0_ordinary = module_hierarchy.is_ordinary_consultation(conn, mid)
            if is_l0_ordinary and not has_counterevidence and _run_has_inflight_work(conn, rid, exclude_module_id=mid):
                wake = None
                receipt["deferred_inline_delivery"] = True
            else:
                wake = release_round(conn, module, publishing=receipt)
                reason = _early_reason(module, plan.bundle)
                if wake is None and not reason:
                    from . import v62_rounds
                    reason = v62_rounds.early_reason(conn, module, plan.bundle)
                if wake is None and reason and mid not in _released(conn, rid, module["round"]):
                    wake = _wake(conn, module, "early:" + mid, reason, [receipt])
            receipt["wake_event_id"] = wake
            receipt["has_counterevidence"] = has_counterevidence
            if isinstance(plan.bundle.get("short_answer"), dict):
                receipt["short_answer"] = plan.bundle["short_answer"]
            # If any child L2 worker found substantive counterevidence that L1 did NOT itself carry forward
            # as substantive counterevidence (e.g., L1 omitted it OR merely wrote "已阅"/"acknowledged" while
            # listing the child ref), escalate the child's original counterevidence directly to L0 so closeout
            # and deciding Leads always receive the verbatim finding and original citations.
            cited_set = set(receipt["source_refs"])
            for cwake in module_hierarchy.child_wakes_for_parent(conn, rid, mid):
                if (
                    int(cwake.get("has_counterevidence") or 0) == 1
                    and int(cwake.get("counterevidence_escalated_to_run") or 0) == 0
                    and cwake.get("report_ref")
                    and not (has_counterevidence and cwake["report_ref"] in cited_set)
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
        ticket = json.loads(current["grant_json"]).get("closeout_audit")
        if ticket:
            from . import evidence_audit_closeout
            actionable = (
                plan.bundle.get("actionable_comment")
                if isinstance(plan.bundle, dict) and isinstance(plan.bundle.get("actionable_comment"), dict)
                else None
            )
            evidence_audit_closeout.complete_async_closeout_audit(
                conn, rid, **ticket, actionable_comment=actionable, timed_out=receipt["status"] != "COMPLETE")
        fault_triage.mark_diagnostic_reported(conn, rid, current, ref)
        v62_budget.close_if_settled(conn, current["budget_ref"])
        return receipt


def submit_report(conn, **call):
    plan = prepare_report(conn, **call)
    return commit_report(conn, plan)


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
        if op["tool"] == "gx_read_source" and (op.get("receipt_id") or op.get("segment_receipts")) and "last_source_read" not in progress:
            last_seg = (op["segment_receipts"][-1] if op.get("segment_receipts")
                        else {"segment_id": op["segment_id"], "receipt_id": op["receipt_id"]})
            progress["last_source_read"] = {"source_ref": op["source_refs"][0], **last_seg}
        elif op["tool"] in ("gx_extract_evidence", "gx_review_evidence") and "last_evidence" not in progress:
            progress["last_evidence"] = {"artifact_ref": op["artifact_refs"][0], "tool": op["tool"]}
        elif op["tool"] == "gx_read_artifact" and "last_artifact_read" not in progress:
            progress["last_artifact_read"] = {"artifact_ref": op["source_refs"][0]}
    if lead_event is not None:
        from . import research_topics
        hints = research_topics.lead_preview(
            conn, rid, bundle["goal_version"], readable, snapshot_head_seq=max(0, lead_event - 1)
        )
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
        raw_text = _excerpt(finding.get("text") or "", limit=400).strip()
        text = raw_text or (
            "A named measurement was flagged for review." if finding.get("metric_refs")
            else "Counterevidence flagged for review."
        )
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


def report_read_guide(bundle, *, read_v2=True, allow_compact_endpoints=True):
    """Purpose-driven reading parameters for large module_report_bundle artifacts.

    Guides readers to exact existing gx_read_artifact views without changing storage
    or treating pointer/endpoint views as full-body coverage.
    """
    guide = {}
    author_kind = (bundle.get("author") or {}).get("kind")
    if read_v2 and isinstance(bundle.get("researcher_statement"), dict) and author_kind != "GX":
        guide["author_reasoning"] = {
            "json_pointer": "/researcher_statement",
            "status": "AUTHOR_INTERPRETATION_ONLY",
        }
    if bundle.get("schema") == "gx.v623.module_report_bundle.1" and bundle.get("verified_metrics"):
        ep = {"endpoint_offset": 0}
        if allow_compact_endpoints:
            ep["endpoint_view"] = "compact"
        guide["verified_readings"] = ep
    if guide:
        guide["raw_original"] = {
            "offset": 0,
            "note": "Follow next_offset only if raw bytes or full evidence are needed.",
        }
    return guide


def compact_report_handoff(bundle, *, authorized_refs=None, max_refs=8):
    """Shared authorized compact handoff projection for both v62_reports and v62_lead.deliver().

    Projects ONLY:
    - `artifact_refs` (author-explicit `bundle["artifact_refs"]` ∩ provenance-verified `bundle["sources"]`
      ∩ reader's `authorized_refs`), bounded to `max_refs`, plus `artifact_refs_omitted` when truncated;
    - `gaps_count` (reusing exact v62_reports.py:956 count semantics) when non-zero;
    - `next_steps_count` when non-zero.
    Zero unverified prose, zero unauthorized ref expansion.
    """
    if not isinstance(bundle, dict):
        return {}
    verified_sources = {
        s["artifact_ref"]
        for s in (bundle.get("sources") or ())
        if isinstance(s, dict) and isinstance(s.get("artifact_ref"), str) and s["artifact_ref"]
    }
    allowed = verified_sources if authorized_refs is None else (verified_sources & set(authorized_refs))
    raw_refs = [r for r in (bundle.get("artifact_refs") or ()) if isinstance(r, str) and r]
    kept = list(dict.fromkeys(r for r in raw_refs if r in allowed))
    out = {}
    if kept:
        out["artifact_refs"] = kept[:max_refs]
        if len(kept) > max_refs:
            out["artifact_refs_omitted"] = len(kept) - max_refs
    gaps_count = sum(1 for g in (bundle.get("gaps") or ()) if isinstance(g, str) and g.strip())
    if gaps_count:
        out["gaps_count"] = gaps_count
    next_steps_count = sum(1 for n in (bundle.get("next_steps") or ()) if isinstance(n, str) and n.strip())
    if next_steps_count:
        out["next_steps_count"] = next_steps_count
    return out


def _index_entry(bundle, ref, *, read_v2=True, authorized_refs=None):
    # All released counterevidence and its original citation links remain discoverable by
    # the Lead, even when the native packet cannot fit one summary per report.
    from . import research_handoff
    entry = {**_base(bundle, ref)}
    handoff = compact_report_handoff(bundle, authorized_refs=authorized_refs)
    for k, v in handoff.items():
        entry[k] = v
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
    if isinstance(bundle.get("short_answer"), dict):
        entry["short_answer"] = bundle["short_answer"]
    if guide := report_read_guide(bundle, read_v2=read_v2):
        entry["read_guide"] = guide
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


def _fit_compact_handoff(target, index, fits_fn):
    """Attach authorized compact artifact_refs (+ omitted count) and gaps/next_steps counts within budget."""
    for count_key in ("gaps_count", "next_steps_count"):
        if count_key in index and count_key not in target:
            target[count_key] = index[count_key]
            if not fits_fn():
                del target[count_key]
    if index.get("artifact_refs") and "artifact_refs" not in target:
        all_refs = list(index["artifact_refs"])
        base_omitted = int(index.get("artifact_refs_omitted") or 0)
        for k in range(len(all_refs), 0, -1):
            target["artifact_refs"] = all_refs[:k]
            omitted = base_omitted + (len(all_refs) - k)
            if omitted:
                target["artifact_refs_omitted"] = omitted
            else:
                target.pop("artifact_refs_omitted", None)
            if fits_fn():
                return
        target.pop("artifact_refs", None)
        target.pop("artifact_refs_omitted", None)


def _preview(bundle, index, limit):
    base = _base(bundle, index["report_ref"])
    narrative_fields = ("findings", "next_steps") if "gaps_attribution" in bundle else (
        "findings", "gaps", "next_steps")
    full = {**base, **{k: bundle[k] for k in narrative_fields},
            "artifact_refs": list(index.get("artifact_refs") or ()),
            "truncated": False}
    if "artifact_refs_omitted" in index:
        full["artifact_refs_omitted"] = index["artifact_refs_omitted"]
    for k in ("gaps_count", "next_steps_count"):
        if k in index:
            full[k] = index[k]
    from . import v623_endpoints as endpoints
    from . import evidence_statistics
    if stats := evidence_statistics.project(bundle, index["report_ref"]):
        full["evidence_summary"] = stats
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
    if "short_answer" in index:
        full["short_answer"] = index["short_answer"]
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
    # Priority: counterevidence/verified endpoints -> compact artifact_refs + gaps_count -> partial/proofs -> researcher_message/read_guide -> prose
    _fit_compact_handoff(preview, index, lambda: _size(preview) <= limit)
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
    if "read_guide" in index and (
        preview.get("truncated")
        or preview.get("pending_endpoints")
        or (isinstance(preview.get("researcher_message"), dict) and preview["researcher_message"].get("read_full_report"))
    ):
        preview["read_guide"] = index["read_guide"]
        if _size(preview) > limit:
            del preview["read_guide"]
    for key, value in base.items():
        if key not in preview:
            preview[key] = value
            if _size(preview) > limit:
                del preview[key]
    for field in narrative_fields:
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
    evidence_statistics.fit(preview, full.get("evidence_summary"), lambda: _size(preview) <= limit)
    return preview


def _released_rows(conn, rid, through_cursor):
    from . import module_hierarchy, v621_goal_scope
    visible = _released(conn, rid, through_cursor=through_cursor)
    version = v621_goal_scope.active(conn, rid)
    rows = conn.execute("""SELECT r.module_instance_id,r.report_ref,r.receipt_json FROM v62_module_reports r
        JOIN v62_modules m USING(module_instance_id,run_id) WHERE r.run_id=? AND (? IS NULL OR m.goal_version=?)
        ORDER BY r.rowid""", (rid, version, version)).fetchall()
    out = []
    for row in rows:
        mid = row["module_instance_id"]
        if mid in visible:
            out.append(row)
            continue
        # Zero-nesting L0 ordinary consultation workers may complete without emitting a standalone wake
        # while independent work is in flight; deliver them inline as soon as their report event <= cursor.
        if module_hierarchy.parent_of(conn, mid) is None and module_hierarchy.is_ordinary_consultation(conn, mid):
            rec = store.loads(row, "receipt_json")
            ev_id = int(rec.get("event_id") or 0)
            if through_cursor is None or (ev_id > 0 and ev_id <= through_cursor):
                out.append(row)
    return out


def released_rows(conn, run_id, through_cursor=None):
    """Return module report rows released to Run Lead at or before through_cursor."""
    return _released_rows(conn, run_id, through_cursor)


def consultation_short_answers(conn, run_id, *, through_cursor=None, after_event_id=None):
    """Return inline `{question, answer, source_refs, report_ref}` summaries for L0 consultation workers."""
    from . import module_hierarchy
    assets = ArtifactService(conn)
    out = []
    for row in _released_rows(conn, run_id, through_cursor):
        mid = row["module_instance_id"]
        if not module_hierarchy.is_consultation_worker(conn, mid):
            continue
        rec = store.loads(row, "receipt_json")
        ev_id = int(rec.get("event_id") or 0)
        if after_event_id is not None and ev_id <= int(after_event_id):
            continue
        mrow = conn.execute(
            "SELECT focus, status FROM v62_modules WHERE run_id=? AND module_instance_id=?",
            (run_id, mid),
        ).fetchone()
        sa = rec.get("short_answer") if isinstance(rec.get("short_answer"), dict) else None
        answer_text = sa.get("answer") if sa else None
        src_refs = list(sa.get("source_refs") or ()) if sa else list(rec.get("source_refs") or ())
        if not answer_text:
            try:
                bundle = assets.read_json(row["report_ref"])
                if isinstance(bundle, dict):
                    bsa = bundle.get("short_answer") if isinstance(bundle.get("short_answer"), dict) else None
                    if bsa and bsa.get("answer"):
                        answer_text = bsa["answer"]
                        src_refs = list(bsa.get("source_refs") or src_refs)
                    elif bundle.get("findings"):
                        answer_text = " ".join(
                            str(f["text"]).strip() for f in bundle["findings"]
                            if isinstance(f, dict) and isinstance(f.get("text"), str) and f["text"].strip()
                        )
            except Exception:
                pass
        if answer_text:
            out.append({
                "module_instance_id": mid,
                "question": mrow["focus"] if mrow else "",
                "answer": answer_text,
                "source_refs": list(dict.fromkeys(src_refs)),
                "report_ref": row["report_ref"],
                "event_id": ev_id,
                "has_counterevidence": bool(rec.get("has_counterevidence")),
            })
    return out


FLAG_COUNTEREVIDENCE_TOOL = "gx_flag_counterevidence"


def flag_counterevidence_tool_spec():
    return {
        "type": "function",
        "name": FLAG_COUNTEREVIDENCE_TOOL,
        "description": (
            "Lightweight counterevidence registration ONLY when inspecting originals or calibration tables "
            "reveals substantive counterevidence (e.g., sample/label swap, coordinate mismatch, failed control) "
            "that could alter scientific conclusions. Do NOT call this for routine consultations (plain-text "
            "answer + citation ends ordinary lookups with zero forms). Delivers verbatim meaning and original "
            "source citations directly to decision-making Lead(s) with zero approval gates."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["summary", "source_refs"],
            "additionalProperties": False,
            "properties": {
                "summary": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Verbatim summary of the substantive counterevidence that may change scientific conclusions.",
                },
                "source_refs": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string", "minLength": 1},
                    "description": "Original artifact/source references substantiating this counterevidence.",
                },
                "affected_object": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Optional human-readable affected sample, candidate, site, or table description.",
                },
                "hypothesis_ref": {
                    "oneOf": [
                        {"type": "string", "minLength": 1},
                        {
                            "type": "object",
                            "required": ["hypothesis_id", "revision"],
                            "additionalProperties": False,
                            "properties": {
                                "hypothesis_id": {"type": "string", "minLength": 1},
                                "revision": {"type": "integer", "minimum": 1},
                            },
                        },
                    ],
                    "description": "Optional registered hypothesis version '<hypothesis_id>@<revision>' affected by this counterevidence.",
                },
                "hypothesis_refs": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "oneOf": [
                            {"type": "string", "minLength": 1},
                            {
                                "type": "object",
                                "required": ["hypothesis_id", "revision"],
                                "additionalProperties": False,
                                "properties": {
                                    "hypothesis_id": {"type": "string", "minLength": 1},
                                    "revision": {"type": "integer", "minimum": 1},
                                },
                            },
                        ]
                    },
                    "description": "Optional list of registered hypothesis versions affected by this counterevidence.",
                },
                "operation_key": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Optional idempotency key.",
                },
            },
        },
    }


def flag_counterevidence(
    conn,
    *,
    run_id,
    actor_thread_id,
    actor_kind,
    parent_root,
    parent_turn_id,
    call_id,
    args,
):
    """Verify cited originals and deliver substantive counterevidence directly to deciding Lead(s)."""
    from . import module_hierarchy

    if not conn.in_transaction:
        raise RuntimeError("Counterevidence registration requires an active transaction")
    allowed = {"summary", "source_refs", "affected_object", "hypothesis_ref", "hypothesis_refs", "operation_key"}
    if not isinstance(args, dict) or (set(args) - allowed):
        raise SchemaInvalid(
            "gx_flag_counterevidence accepts summary, source_refs, optional affected_object, "
            "hypothesis_ref(s) and operation_key"
        )
    summary = args.get("summary")
    source_refs = args.get("source_refs")
    affected_object = args.get("affected_object")
    operation_key = args.get("operation_key")
    raw_hyp_refs = []
    if args.get("hypothesis_ref") is not None:
        raw_hyp_refs.append(("hypothesis_ref", args["hypothesis_ref"]))
    if args.get("hypothesis_refs") is not None:
        if not isinstance(args["hypothesis_refs"], list) or not args["hypothesis_refs"]:
            raise SchemaInvalid("hypothesis_refs must be a nonempty list when provided")
        raw_hyp_refs.extend(("hypothesis_refs", item) for item in args["hypothesis_refs"])
    if not isinstance(summary, str) or not summary.strip():
        raise SchemaInvalid("summary must be a nonempty string")
    if not _strings(source_refs) or not source_refs:
        raise SchemaInvalid("source_refs must be a nonempty list of artifact references")
    if affected_object is not None and (not isinstance(affected_object, str) or not affected_object.strip()):
        raise SchemaInvalid("affected_object must be a nonempty string when provided")
    if operation_key is not None and (not isinstance(operation_key, str) or not operation_key.strip()):
        raise SchemaInvalid("operation_key must be a nonempty string when provided")
    summary = summary.strip()
    affected_object = affected_object.strip() if isinstance(affected_object, str) else None
    operation_key = operation_key.strip() if isinstance(operation_key, str) else None
    unique_refs = list(dict.fromkeys(r.strip() for r in source_refs))

    linked_hyp_refs = []
    if raw_hyp_refs:
        from . import object_envelope
        seen_hr = set()
        for field_name, raw_hr in raw_hyp_refs:
            hid, rev = object_envelope.parse_hypothesis_ref(raw_hr, field=field_name)
            exists = conn.execute(
                "SELECT 1 FROM hypotheses h JOIN hypothesis_revisions r USING(hypothesis_id) "
                "WHERE h.run_id=? AND h.hypothesis_id=? AND r.revision=?",
                (run_id, hid, rev),
            ).fetchone()
            if exists is None:
                raise ScopeDenied(
                    f"Referenced hypothesis version {hid}@{rev} does not exist in this run",
                    details={"field": field_name, "reason": "unknown_hypothesis_ref", "hypothesis_ref": f"{hid}@{rev}"},
                )
            if (hid, rev) not in seen_hr:
                seen_hr.add((hid, rev))
                linked_hyp_refs.append({"hypothesis_id": hid, "revision": rev})

    assets = ArtifactService(conn)
    source_shas = {}
    for ref in unique_refs:
        allowed_row = conn.execute(
            "SELECT a.sha256, a.run_id FROM p0_root_artifact_reads r JOIN artifacts a USING(artifact_ref) "
            "WHERE r.root_key=? AND r.artifact_ref=? AND (a.run_id=? OR a.run_id IS NULL)",
            (parent_root["root_key"], ref, run_id),
        ).fetchone()
        if allowed_row is None:
            raise ScopeDenied(
                "Counterevidence source_ref is outside the parent root's authorized visible references",
                details={"artifact_ref": ref},
            )
        checked = assets.verify(ref)
        if not checked["ok"]:
            raise ArtifactHashMismatch("Cited counterevidence source bytes differ from registered digest")
        source_shas[ref] = allowed_row["sha256"]

    task_row = conn.execute(
        "SELECT scope, goal_version FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
        (run_id, parent_root["task_id"]),
    ).fetchone()
    parent_scope = str(task_row["scope"]) if task_row else "run"
    goal_version = int(task_row["goal_version"]) if task_row else 1
    parent_mid = module_hierarchy.module_instance_from_scope(parent_scope)
    target_scopes = [parent_scope, "run"] if parent_scope != "run" else ["run"]

    norm_summary = " ".join(summary.split()).lower()
    norm_obj = (affected_object or "").strip().lower()
    fingerprint = ids.sha256_of_obj([sorted(source_shas.values()), norm_obj, norm_summary])

    # Idempotent reuse: the same assistant retrying the same business finding (same operation_key or
    # same content fingerprint under a different transport call_id) reuses the original artifact & event
    # rather than publishing duplicates or inflating independent_source_count.
    existing_rows = conn.execute(
        "SELECT event_id, subject_id, payload_json FROM events "
        "WHERE run_id=? AND kind=? AND actor=? ORDER BY event_id",
        (run_id, module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED, actor_thread_id),
    ).fetchall()
    for erow in existing_rows:
        ep = json.loads(erow["payload_json"] or "{}")
        if ep.get("goal_version") not in (None, goal_version) or ep.get("parent_scope") != parent_scope:
            continue
        same_op = bool(operation_key and ep.get("operation_key") == operation_key)
        same_fp = ep.get("fingerprint") == fingerprint
        if same_op and not same_fp:
            raise IdempotencyConflict(
                "operation_key was already used for a different counterevidence finding by this assistant"
            )
        if same_op or same_fp:
            existing_ref = ep.get("flag_ref") or erow["subject_id"]
            return {
                "flagged": True,
                "reused": True,
                "flag_ref": existing_ref,
                "event_id": int(erow["event_id"]),
                "fingerprint": ep.get("fingerprint") or fingerprint,
                "summary": ep.get("summary") or summary,
                "source_refs": list(ep.get("source_refs") or unique_refs),
                **({"affected_object": ep["affected_object"]} if ep.get("affected_object") else {}),
                **({"operation_key": ep["operation_key"]} if ep.get("operation_key") else {}),
                "target_scopes": list(ep.get("target_scopes") or target_scopes),
                "direct_to_lead": True,
            }

    doc = {
        "schema": "gx.counterevidence_flag/1",
        "run_id": run_id,
        "goal_version": goal_version,
        "fingerprint": fingerprint,
        "summary": summary,
        "source_refs": unique_refs,
        "source_shas": source_shas,
        **({"affected_object": affected_object} if affected_object else {}),
        **({"hypothesis_refs": linked_hyp_refs} if linked_hyp_refs else {}),
        **({"operation_key": operation_key} if operation_key else {}),
        "origin_kind": actor_kind,
        "actor_thread_id": actor_thread_id,
        "parent_thread_id": parent_root["thread_id"],
        "parent_turn_id": parent_turn_id,
        "parent_scope": parent_scope,
        **({"parent_module_instance_id": parent_mid} if parent_mid else {}),
        "target_scopes": target_scopes,
        "call_id": call_id,
    }
    raw = ids.canonical_json(doc)
    sha = ids.sha256_of_obj(doc)
    artifact = assets.publish_bytes(
        namespace=run_id + "/counterevidence",
        rel_path=sha + ".json",
        kind="counterevidence_flag",
        data=raw,
        expected_sha256=sha,
        media_type="application/json",
        run_id=run_id,
        actor=actor_thread_id,
        provenance={"origin_kind": actor_kind, "parent_scope": parent_scope, "fingerprint": fingerprint},
        evidence_origin=document_origin(unique_refs),
    )
    flag_ref = artifact.artifact_ref
    payload = {**doc, "flag_ref": flag_ref}
    event_id = store.append_event(
        conn,
        run_id=run_id,
        kind=module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED,
        actor=actor_thread_id,
        subject_kind="artifact",
        subject_id=flag_ref,
        payload=payload,
        evidence_level="EXECUTION_OBSERVED",
    )
    return {
        "flagged": True,
        "flag_ref": flag_ref,
        "event_id": event_id,
        "fingerprint": fingerprint,
        "summary": summary,
        "source_refs": unique_refs,
        **({"affected_object": affected_object} if affected_object else {}),
        **({"hypothesis_refs": linked_hyp_refs} if linked_hyp_refs else {}),
        "target_scopes": target_scopes,
        "direct_to_lead": True,
    }


COUNTEREVIDENCE_RECEIVED = "v62.counterevidence.received"
COUNTEREVIDENCE_PAGE = "v62.counterevidence.page_received"
CORRECTION_ARTIFACTS = ("counterevidence_flag", "research_brief", "module_report_bundle")


def _correction_key(item):
    return (item.get("fingerprint"), item.get("affected_object"), item.get("summary"))


def delivered_corrections(conn, run_id, scope, goal_version):
    """Reconstruct exposure at this decision authority from exact native packets and tool receipts."""
    delivered = {}
    for row in conn.execute("""SELECT payload_json FROM events WHERE run_id=? AND kind=?
        AND json_extract(payload_json,'$.scope')=? AND json_extract(payload_json,'$.goal_version')=?""",
        (run_id,COUNTEREVIDENCE_RECEIVED,scope,goal_version)):
        for item in store.loads(row, "payload_json")["corrections"]:
            key = _correction_key(item)
            delivered[key] = max(delivered.get(key, -1), item["version"])
    return delivered


def undelivered_corrections(conn, run_id, scope, goal_version, items):
    if not items:
        return []
    delivered = delivered_corrections(conn, run_id, scope, goal_version)
    return [item for item in items if delivered.get(_correction_key(item), -1) < item["version"]]


def _correction_page(conn, root, turn, receipt, task, args, kind, page):
    """Only native-acknowledged byte intervals of one authorized immutable version can combine."""
    meta, text = page.get("metadata", {}), page.get("content")
    ref, start, sha = args["ref"], args.get("offset", 0), page.get("sha256")
    if (not isinstance(meta, dict) or meta.get("verified") is not True or not isinstance(text, str)
            or (meta.get("artifact_ref"), meta.get("run_id"), meta.get("offset")) != (ref, root["run_id"], start)
            or type(start) is not int or start < 0 or not text):
        return None
    length = len(text.encode())
    total = meta.get("bytes")
    if meta.get("returned_bytes") != length or type(total) is not int or start + length > total:
        return None
    pin = conn.execute("SELECT sha256,bytes FROM artifacts WHERE artifact_ref=? AND run_id=?",
                       (ref, root["run_id"])).fetchone()
    if not pin or tuple(pin) != (sha, total):
        return None
    subject = ids.sha256_of_obj([task["scope"],task["goal_version"],ref,sha])
    query = "SELECT payload_json FROM events WHERE run_id=? AND kind=? AND subject_id=?"
    params = (root["run_id"], COUNTEREVIDENCE_PAGE, subject)
    previous = [json.loads(row[0]) for row in conn.execute(query,params)]
    if any(row["receipt"] == receipt and row["thread_id"] == root["thread_id"] for row in previous):
        return None
    end = start + length
    store.append_event(conn,run_id=root["run_id"],kind=COUNTEREVIDENCE_PAGE,actor=root["thread_id"],
                       subject_kind="correction_delivery",subject_id=subject,
                       payload=dict(scope=task["scope"],goal_version=task["goal_version"],artifact_ref=ref,sha256=sha,
                                    start=start,end=end,receipt=receipt,thread_id=root["thread_id"],turn_id=turn))
    ranges = sorted([(row["start"], row["end"]) for row in previous] + [(start, end)])
    merged = []
    for left, right in ranges:
        if merged and merged[-1][1] >= left:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left,right])
    # The artifact service verified these same bytes when producing each native page.
    # Inspect just this selected original to locate the decisive fields in its actual encoding.
    raw = ArtifactService(conn).read_bytes(ref, expected_sha256=sha)
    document = json.loads(raw)
    if merged == [[0,total]]:
        return document

    def saw(encoded):
        at = raw.find(encoded)
        while at >= 0:
            if any(left <= at and at + len(encoded) <= right for left,right in merged):
                return True
            at = raw.find(encoded, at+1)
        return False

    if kind == "counterevidence_flag":
        keys = ["summary","source_refs"] + (["affected_object"] if document.get("affected_object") else [])
        if all(saw(ids.canonical_json({key: document[key]}).encode()[1:-1]) for key in keys):
            return document
    elif kind == "module_report_bundle":
        findings = [finding for finding in document.get("findings", ()) if finding.get("kind") == "counterevidence"
                    and saw(ids.canonical_json(finding).encode())]
        return {"findings":findings}
    elif kind == "research_brief":
        items = [item for item in document.get("substantive_counterevidence", ())
                 if saw(ids.canonical_json(item).encode())]
        return {key: document[key] for key in ("scope","goal_version","trigger")} | {"substantive_counterevidence":items}
    return None


def record_correction_read(conn, root, turn, call_id, args, owned, body, *, stage):
    """Called only for bytes confirmed in an official read result or an acknowledged recovery input."""
    owned_kind = owned["kind"]
    if "endpoint_offset" in args or owned_kind not in CORRECTION_ARTIFACTS:
        return
    task = conn.execute("SELECT scope,goal_version FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
                        (root["run_id"],root["task_id"])).fetchone()
    if not task:
        return
    if ArtifactService.is_byte_page(body, args["ref"], owned["sha256"]):
        from . import v6_native
        if "brief" not in root.keys() or not v6_native.acknowledged_brief(conn, root, turn):
            return
        body = _correction_page(conn, root, turn, call_id, task, args, owned_kind, body)
        if not body:
            return
    scope, version = task["scope"], task["goal_version"]
    ref = args["ref"]
    if owned_kind == "counterevidence_flag":
        from . import module_hierarchy
        row = conn.execute("SELECT event_id,payload_json FROM events WHERE run_id=? AND kind=? AND subject_id=?",
                           (root["run_id"],module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED,ref)).fetchone()
        if not row:
            return
        flag = store.loads(row,"payload_json")
        if flag.get("goal_version") != version or scope not in flag.get("target_scopes", ()):
            return
        if _correction_key(body) != _correction_key(flag):
            return
        items = [dict(body, version=row["event_id"])]
    elif owned_kind == "research_brief":
        if body.get("scope") != scope or body.get("goal_version") != version:
            return
        if not conn.execute("""SELECT 1 FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref)
            WHERE t.run_id=? AND t.scope=? AND t.goal_version=?
            AND json_extract(c.snapshot_json,'$.full_brief_ref')=? LIMIT 1""",
            (root["run_id"], scope, version, ref)).fetchone():
            return
        record_brief_corrections(conn, root, turn, call_id, body, ref=ref, stage=stage)
        return
    else:
        if not any(f.get("kind") == "counterevidence" for f in body.get("findings", ()) if isinstance(f,dict)):
            return
        findings = {(f["text"], frozenset(f.get("source_refs", ()))) for f in body["findings"]
                    if isinstance(f, dict) and f.get("kind") == "counterevidence"}
        items = [dict(item, version=source["event_id"])
                 for item in substantive_counterevidence(conn, root["run_id"], scope=scope, goal_version=version)
                 if (item["summary"],frozenset(item["source_refs"])) in findings
                 for source in item["independent_sources"] if source.get("report_ref") == ref]
    record_correction_receipt(conn, root, turn, call_id, scope, version, items, ref=ref, stage=stage)


def correction_messages(item, limit):
    """A directly readable correction, split only at UTF-8 boundaries if necessary."""
    body = {key:item[key] for key in ("fingerprint","version","affected_object","summary","source_refs",
                                      "report_ref","flag_ref") if key in item}
    raw = ids.canonical_json(body).encode()
    digest = ids.sha256_of_obj(body)
    offset = 0
    while offset < len(raw):
        header = ids.canonical_json({"type":"gx.counterevidence.segment","sha256":digest,
                                    "offset":offset,"total_bytes":len(raw)}) + "\n"
        capacity = limit - len(header.encode())
        fragment = raw[offset:offset+max(0, capacity)].decode("utf-8", errors="ignore")
        if not fragment:
            raise SchemaInvalid("The correction segment cannot fit the configured brief")
        yield header + fragment
        offset += len(fragment.encode())


def record_brief_corrections(conn, root, turn, receipt, packet, *, stage, ref=None):
    """Match content in an acknowledged packet, including older immutable report previews."""
    scope, version = packet["scope"], packet["goal_version"]
    proofs = list(packet.get("substantive_counterevidence", ()))
    if any(not item.get("independent_sources") for item in proofs):
        expected = substantive_counterevidence(conn, root["run_id"], scope=scope, goal_version=version,
                                               through_cursor=packet["trigger"]["through_cursor"])
        signatures = {(_correction_key(item), item["version"], frozenset(item["source_refs"])) for item in expected}
        proofs = [item for item in proofs if item.get("independent_sources") or
                  (_correction_key(item), item["version"], frozenset(item.get("source_refs", ()))) in signatures]
    findings = set()
    for report in (*packet.get("module_reports", ()), *packet.get("module_report_index", ())):
        report_ref = report.get("report_ref")
        projections = list(report.get("counterevidence", ()))
        for section in (report, report.get("qualitative_notes") or {}):
            projections.extend(finding for finding in section.get("findings", ()) if finding.get("kind") == "counterevidence")
        for finding in projections:
            if report_ref and finding.get("text") and finding.get("source_refs"):
                findings.add((report_ref, finding["text"], finding.get("affected_object"), frozenset(finding["source_refs"])))
    for item in proofs:
        for source in item.get("independent_sources", ()):
            findings.discard((source.get("report_ref"), item["summary"], item.get("affected_object"),
                              frozenset(item.get("source_refs", ()))))
    if findings:
        expected = substantive_counterevidence(conn, root["run_id"], scope=scope, goal_version=version,
                                               through_cursor=packet["trigger"]["through_cursor"])
        for item in expected:
            for source in item["independent_sources"]:
                key = (source.get("report_ref"), item["summary"], item.get("affected_object"), frozenset(item["source_refs"]))
                if key in findings:
                    proofs.append(dict(item, version=source["event_id"]))
    record_correction_receipt(conn, root, turn, receipt, scope, version, proofs, ref=ref, stage=stage)


def record_correction_receipt(conn, root, turn, receipt, scope, version, items, *, stage, ref=None):
    proofs = [{k: i[k] for k in ("summary", "affected_object", "fingerprint", "version") if k in i}
              for i in items if isinstance(i, dict) and i.get("summary") and i.get("fingerprint") and i.get("version")]
    if not proofs:
        return
    key = ids.sha256_of_obj([root["thread_id"], turn, receipt, ref])
    if conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind=? AND subject_id=?",
                    (root["run_id"], COUNTEREVIDENCE_RECEIVED, key)).fetchone():
        return
    store.append_event(conn, run_id=root["run_id"], kind=COUNTEREVIDENCE_RECEIVED, actor=root["thread_id"],
                       subject_kind="correction_delivery", subject_id=key,
                       payload=dict(scope=scope, goal_version=version, receipt=receipt, turn_id=turn,
                                    artifact_ref=ref, corrections=proofs, observed_stage=stage, model_input_status="UNOBSERVED"))


def counterevidence_reached_decision_seat(conn, run_id, *, event_id, flag_ref, thread_id):
    from . import module_hierarchy
    row = conn.execute("SELECT payload_json FROM events WHERE run_id=? AND event_id=? AND kind=? AND subject_id=?",
                       (run_id,event_id,module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED,flag_ref)).fetchone()
    task = conn.execute("""SELECT t.scope,t.goal_version FROM p0_roots r JOIN v6_decision_tasks t USING(task_id)
        WHERE r.run_id=? AND r.thread_id=?""", (run_id,thread_id)).fetchone()
    if not row or not task:
        return False
    flag = dict(store.loads(row,"payload_json"), version=event_id)
    return not undelivered_corrections(conn,run_id,task["scope"],task["goal_version"],[flag])


def received_counterevidence_citations(conn, task, thread_id, turns, candidates):
    """Return counterevidence_flag refs confirmed delivered to this decision seat (decision evidence_refs ONLY)."""
    if not candidates or not thread_id or not turns:
        return set()
    from . import module_hierarchy
    run_id, scope, goal_version = task["run_id"], task["scope"], task["goal_version"]
    cand_json = ids.canonical_json(sorted(candidates))
    turns_json = ids.canonical_json(sorted(turns))
    flags = {}
    for row in conn.execute(
        """SELECT e.event_id, e.subject_id, e.payload_json
           FROM events e
           JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_ref=e.subject_id AND a.published=1
           WHERE e.run_id=? AND e.kind=? AND a.kind='counterevidence_flag'
             AND e.subject_id IN (SELECT value FROM json_each(?))
           ORDER BY e.event_id DESC""",
        (run_id, module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED, cand_json),
    ):
        ref = row["subject_id"]
        if ref not in flags:
            pl = store.loads(row, "payload_json")
            if isinstance(pl, dict):
                flags[ref] = (int(row["event_id"]), _correction_key(pl))
    if not flags:
        return set()
    flag_json = ids.canonical_json(sorted(flags))
    matched = set()
    for row in conn.execute(
        """SELECT payload_json FROM events
           WHERE run_id=? AND kind=? AND actor=?
             AND json_extract(payload_json,'$.scope')=?
             AND json_extract(payload_json,'$.goal_version')=?
             AND json_extract(payload_json,'$.observed_stage')='TOOL_OUTPUT_CONFIRMED'
             AND json_extract(payload_json,'$.turn_id') IN (SELECT value FROM json_each(?))
             AND json_extract(payload_json,'$.artifact_ref') IN (SELECT value FROM json_each(?))""",
        (run_id, COUNTEREVIDENCE_RECEIVED, thread_id, scope, goal_version, turns_json, flag_json),
    ):
        pl = store.loads(row, "payload_json")
        ref = pl.get("artifact_ref") if isinstance(pl, dict) else None
        if ref not in flags:
            continue
        ev_id, fkey = flags[ref]
        for item in pl.get("corrections") or ():
            if isinstance(item, dict) and _correction_key(item) == fkey and item.get("version") == ev_id:
                matched.add(ref)
                break
    return matched


def flagged_counterevidence_refs(conn, run_id, *, scope=None, goal_version=None, through_cursor=None):
    """Return artifact refs of flagged counterevidence events visible to `scope`."""
    from . import module_hierarchy
    params = [run_id, module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED]
    sql = "SELECT subject_id, payload_json FROM events WHERE run_id=? AND kind=?"
    if through_cursor is not None:
        sql += " AND event_id<=?"
        params.append(int(through_cursor))
    sql += " ORDER BY event_id"
    refs = []
    for row in conn.execute(sql, params).fetchall():
        p = json.loads(row["payload_json"] or "{}")
        if goal_version is not None and p.get("goal_version") not in (None, int(goal_version)):
            continue
        targets = p.get("target_scopes") or ["run"]
        if scope is not None and scope != "run" and scope not in targets and p.get("parent_scope") != scope:
            continue
        if row["subject_id"]:
            refs.append(row["subject_id"])
        for sref in p.get("source_refs") or ():
            if isinstance(sref, str) and sref:
                refs.append(sref)
    return list(dict.fromkeys(refs))


def review_provenance_counts(items):
    """Count identified reviewers and cited original artifacts, without inferring experiments."""
    reviewers, references = set(), set()
    for item in items:
        reviewers.update(entry.get("actor_id") for entry in item.get("independent_sources") or [{}])
        references.update(item.get("source_refs") or [None])
    return {"reviewer_count": len(reviewers) if reviewers and None not in reviewers else None,
            "original_document_count": len(references) if references and None not in references else None,
            "independent_experiment_count": None}


def substantive_counterevidence(conn, run_id, *, scope="run", goal_version=None, through_cursor=None):
    """Direct substantive counterevidence view for decision-making Leads (L0 or L1).

    - Preserves verbatim meaning and original source citations from both native-assistant flags
      (`v62.counterevidence.flagged`) and module reports (`kind == 'counterevidence'`).
    - Coalesces duplicate reports of the same `(source_shas, affected_object, summary)` while preserving every
      reporting actor and receipt (the legacy `independent_sources` fields identify reporters).
    - Intermediate 'ack/read' never erases substantive counterevidence before decision authority.
    """
    from . import module_hierarchy

    merged = {}
    order = []

    def _add_item(
        dedup_key, *, summary, source_refs, affected_object, origin_kind, source_entry, event_id, hypothesis_refs=None
    ):
        def _source_identity(entry):
            if entry.get("actor_id"):
                return (entry.get("origin_kind"), entry.get("actor_id"))
            return (entry.get("origin_kind"), entry.get("flag_ref"), entry.get("report_ref"))

        norm_hrefs = [
            {"hypothesis_id": str(h["hypothesis_id"]), "revision": int(h["revision"])}
            for h in (hypothesis_refs or ())
            if isinstance(h, dict) and h.get("hypothesis_id") and type(h.get("revision")) is int
        ]

        if dedup_key not in merged:
            merged[dedup_key] = {
                "summary": summary,
                "source_refs": list(dict.fromkeys(source_refs)),
                **({"affected_object": affected_object} if affected_object else {}),
                **({"hypothesis_refs": norm_hrefs} if norm_hrefs else {}),
                "origin_kind": origin_kind,
                "independent_sources": [source_entry],
                "independent_source_count": 1,
                "latest_event_id": int(event_id or 0),
                "version": int(event_id or 0),
                "fingerprint": dedup_key,
                **({"flag_ref": source_entry["flag_ref"]} if source_entry.get("flag_ref") else {}),
                **({"report_ref": source_entry["report_ref"]} if source_entry.get("report_ref") else {}),
            }
            order.append(dedup_key)
        else:
            bucket = merged[dedup_key]
            bucket["source_refs"] = list(dict.fromkeys([*bucket["source_refs"], *source_refs]))
            if affected_object and not bucket.get("affected_object"):
                bucket["affected_object"] = affected_object
            if norm_hrefs:
                existing_hr = list(bucket.get("hypothesis_refs") or ())
                seen_hr = {(h["hypothesis_id"], h["revision"]) for h in existing_hr}
                for h in norm_hrefs:
                    key_hr = (h["hypothesis_id"], h["revision"])
                    if key_hr not in seen_hr:
                        seen_hr.add(key_hr)
                        existing_hr.append(h)
                bucket["hypothesis_refs"] = existing_hr
            existing_ids = {_source_identity(s) for s in bucket["independent_sources"]}
            sig = _source_identity(source_entry)
            if sig not in existing_ids:
                bucket["independent_sources"].append(source_entry)
                bucket["independent_source_count"] = len(bucket["independent_sources"])
            if int(event_id or 0) > bucket["latest_event_id"]:
                bucket["latest_event_id"] = int(event_id or 0)
                bucket["version"] = int(event_id or 0)

    # 1. Native-assistant / Lead lightweight counterevidence flags (`v62.counterevidence.flagged`)
    params = [run_id, module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED]
    sql = "SELECT event_id, subject_id, payload_json FROM events WHERE run_id=? AND kind=?"
    if through_cursor is not None:
        sql += " AND event_id<=?"
        params.append(int(through_cursor))
    sql += " ORDER BY event_id"
    for row in conn.execute(sql, params).fetchall():
        p = json.loads(row["payload_json"] or "{}")
        if goal_version is not None and p.get("goal_version") not in (None, int(goal_version)):
            continue
        targets = p.get("target_scopes") or ["run"]
        if scope != "run" and scope not in targets and p.get("parent_scope") != scope:
            continue
        summary = str(p.get("summary") or "").strip()
        srefs = [r for r in (p.get("source_refs") or ()) if isinstance(r, str) and r]
        if not summary or not srefs:
            continue
        sshas = p.get("source_shas") if isinstance(p.get("source_shas"), dict) else {}
        key_shas = sorted(sshas.get(r, r) for r in srefs)
        fp = ids.sha256_of_obj([key_shas, (p.get("affected_object") or "").strip().lower(),
                                " ".join(summary.split()).lower()])
        _add_item(
            fp,
            summary=summary,
            source_refs=srefs,
            affected_object=p.get("affected_object"),
            hypothesis_refs=p.get("hypothesis_refs"),
            origin_kind=p.get("origin_kind") or "native_subagent",
            source_entry={
                "origin_kind": p.get("origin_kind") or "native_subagent",
                "actor_id": p.get("actor_thread_id"),
                "parent_scope": p.get("parent_scope"),
                "flag_ref": p.get("flag_ref") or row["subject_id"],
                "event_id": row["event_id"],
            },
            event_id=row["event_id"],
        )

    # 2. Published module report counterevidence visible to this scope (including direct L2 child
    #    counterevidence on Run scope so an intermediate L1 writing only "已阅" can never erase it).
    assets = ArtifactService(conn)
    if scope == "run":
        report_rows = list(_released_rows(conn, run_id, through_cursor))
        seen_rrefs = {r["report_ref"] for r in report_rows}
        c_sql = (
            "SELECT r.module_instance_id, r.report_ref, r.receipt_json "
            "FROM p0_module_child_wakes w "
            "JOIN v62_module_reports r ON r.run_id=w.run_id AND r.report_ref=w.report_ref "
            "JOIN v62_modules m ON m.run_id=r.run_id AND m.module_instance_id=r.module_instance_id "
            "WHERE w.run_id=? AND w.has_counterevidence=1"
        )
        c_params = [run_id]
        if goal_version is not None:
            c_sql += " AND m.goal_version=?"
            c_params.append(int(goal_version))
        if through_cursor is not None:
            c_sql += " AND w.event_id<=?"
            c_params.append(int(through_cursor))
        c_sql += " ORDER BY w.event_id"
        for crow in conn.execute(c_sql, c_params).fetchall():
            if crow["report_ref"] not in seen_rrefs:
                seen_rrefs.add(crow["report_ref"])
                report_rows.append(crow)
    else:
        mid = module_hierarchy.module_instance_from_scope(scope)
        report_rows = []
        if mid:
            for wake in module_hierarchy.child_wakes_for_parent(conn, run_id, mid):
                if through_cursor is not None and int(wake.get("event_id") or 0) > int(through_cursor):
                    continue
                if wake.get("report_ref"):
                    rrow = conn.execute(
                        "SELECT module_instance_id, report_ref, receipt_json FROM v62_module_reports "
                        "WHERE run_id=? AND report_ref=?",
                        (run_id, wake["report_ref"]),
                    ).fetchone()
                    if rrow is not None:
                        report_rows.append(rrow)
    for rrow in report_rows:
        rref = rrow["report_ref"]
        rec = store.loads(rrow, "receipt_json")
        if rec.get("has_counterevidence") is False:
            continue
        ev_id = int(rec.get("event_id") or 0)
        try:
            bundle = assets.read_json(rref)
        except Exception:
            continue
        if not isinstance(bundle, dict):
            continue
        sha_map = {
            s["artifact_ref"]: s["sha256"]
            for s in (bundle.get("sources") or ())
            if isinstance(s, dict) and s.get("artifact_ref") and s.get("sha256")
        }
        for finding in bundle.get("findings") or ():
            if not isinstance(finding, dict) or finding.get("kind") != "counterevidence":
                continue
            text = str(finding.get("text") or "").strip()
            frefs = [r for r in (finding.get("source_refs") or ()) if isinstance(r, str) and r]
            if not text or not frefs:
                continue
            key_shas = sorted(sha_map.get(r, r) for r in frefs)
            fp = ids.sha256_of_obj([key_shas, "", " ".join(text.split()).lower()])
            _add_item(
                fp,
                summary=text,
                source_refs=frefs,
                affected_object=None,
                origin_kind="module_report",
                source_entry={
                    "origin_kind": "module_report",
                    "actor_id": rrow["module_instance_id"],
                    "module_instance_id": rrow["module_instance_id"],
                    "report_ref": rref,
                    "event_id": ev_id,
                },
                event_id=ev_id,
            )

    return [merged[k] for k in order]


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
    rv_row = conn.execute(
        "SELECT json_extract(inputs_json,'$.inputs.read_view_version') FROM runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    read_v2 = bool(rv_row and rv_row[0] == "2")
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
        released_refs = {s["artifact_ref"] for s in bundle["sources"]}
        auth_for_report = (set(lead_refs) | released_refs) if lead_refs else None
        index = _index_entry(bundle, ref, read_v2=read_v2, authorized_refs=auth_for_report)
        if "partial_handoff" in bundle:
            # The Lead authored the commission. Its wording belongs on this scope's packet only.
            index["partial_handoff"] = {**bundle["partial_handoff"], "expected_delivery": _excerpt(module["expected_delivery"]),
                                       "next_step": bundle["next_steps"][0]}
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
