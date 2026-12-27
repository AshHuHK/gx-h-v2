"""Export the current Goal conclusion and the evidence the deciding Lead actually received."""
import json
import re
from dataclasses import dataclass
from functools import cache


def goal_closure_at(db, rid, cursor):
    """Replay the Goal's closing transitions independently of the mutable Run header."""
    row = db.execute("""SELECT new_state, json_extract(payload_json,'$.decision_id') AS decision_ref
        FROM events WHERE run_id=? AND subject_id=? AND event_id<=?
        AND kind IN ('v6.run.close_requested','v6.run.closed') ORDER BY event_id DESC LIMIT 1""",
        (rid, rid, cursor)).fetchone()
    return tuple(row) if row else ("OPEN", None)


def completed_close(db, rid, *, as_of_seq=None):
    """Join the requested, committed and closed events; an earlier cursor has no sealed report."""
    row = db.execute("""
        SELECT t.goal_version, d.decision_ref, json_extract(op.value,'$.op_digest') AS op_digest,
               op.value AS resolved_op, requested.event_id AS requested_event,
               committed.event_id AS committed_event, closed.event_id AS closed_event,
               closed.ts AS closed_utc
        FROM v6_decisions d
        JOIN v6_decision_tasks t ON t.task_id=d.task_id AND t.run_id=d.run_id AND t.scope='run'
        JOIN json_each(d.receipt_json,'$.resolved_ops') op
            ON json_extract(op.value,'$.spec.op')='close_run'
        JOIN events requested ON requested.run_id=d.run_id AND requested.subject_id=d.run_id
            AND requested.kind='v6.run.close_requested'
            AND json_extract(requested.payload_json,'$.decision_id')=d.decision_ref
            AND json_extract(requested.payload_json,'$.op_digest')=json_extract(op.value,'$.op_digest')
        JOIN events committed ON committed.run_id=d.run_id AND committed.subject_id=d.decision_ref
            AND committed.kind='v6.decision.committed'
            AND committed.event_id=json_extract(d.receipt_json,'$.event_id')
        JOIN events closed ON closed.run_id=d.run_id AND closed.subject_id=d.run_id
            AND closed.kind='v6.run.closed'
            AND json_extract(closed.payload_json,'$.decision_id')=d.decision_ref
            AND json_extract(closed.payload_json,'$.op_digest')=json_extract(op.value,'$.op_digest')
        WHERE d.run_id=? AND (? IS NULL OR closed.event_id<=?)
            AND json_extract(d.receipt_json,'$.goal_version')=t.goal_version
            AND json_extract(d.receipt_json,'$.outcome')='adopted'
            AND requested.event_id < committed.event_id AND committed.event_id < closed.event_id
        ORDER BY closed.event_id DESC LIMIT 1
        """,(rid, as_of_seq, as_of_seq)).fetchone()
    if row is None:
        if as_of_seq is not None:
            return None
        raise ValueError("Missing enacted close for the sealed Goal")
    closure = dict(row)
    closure["operation"] = json.loads(closure.pop("resolved_op"))["spec"]
    return closure


def decision_readings(conn, rid, d, adopted):
    from . import v62_sources, v621_policy
    used = adopted.get("endpoint_use", {})
    if not used.get("used_metric_refs"):
        return []
    readings = []
    query = v62_sources.EvidenceQuery(conn, rid, adopted["event_id"] - 1, v621_policy.pinned(conn, rid), d["thread_id"])
    for metric_ref in used.get("used_metric_refs", []):
        proof = used["receipts"].get(metric_ref, {})
        source = proof.get("source_ref")
        found = query.endpoint_reading(source, metric_ref, proof.get("event_id"), decision=d, proof=proof)
        if found is None:
            raise ValueError("Decision lacks its cited delivered endpoint " + metric_ref)
        readings.append({"metric_ref": metric_ref, "source_ref": source, "event_id": proof["event_id"], "reading": found})
    return readings


def closing_decision(conn, rid, close):
    d = conn.execute("SELECT * FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                     (rid, close["decision_ref"])).fetchone()
    adopted = json.loads(d["receipt_json"])
    proposal = json.loads(d["request_json"])["decision"]
    return adopted_close(conn, rid, d, adopted, proposal, close["operation"])


def adopted_close(conn, rid, d, adopted, proposal, operation):
    readings = decision_readings(conn, rid, d, adopted)
    return {"render_version": adopted.get("render_version"),
            **({"report_presentation":adopted["report_presentation"]} if "report_presentation" in adopted else {}),
            **({"closeout_evidence_record":adopted["closeout_evidence_record"]} if "closeout_evidence_record" in adopted else {}),
            "decision_ref":d["decision_ref"], "task_id":d["task_id"], "thread_id":d["thread_id"],
            "turn_id":d["turn_id"], "rationale":proposal["rationale"], "reason":operation["reason"],
            "unresolved":operation.get("unresolved", []), "claim_refs":operation.get("claim_refs", []),
            "evidence_refs":adopted.get("evidence_refs", proposal.get("evidence_refs", [])),
            "stop_reason":adopted.get("stop_reason"), "used_endpoints":readings}


def _sealed_report(conn, rid, directory, close, as_of_seq):
    """Prefer the exact edition; a verified closing edition can still supply original wording."""
    from ..persistence import store
    from . import v621_policy
    policy = v621_policy.pinned(conn, rid)
    original = {}
    seen = set()
    for root in dict.fromkeys((store.data_root(conn), directory)):
        catalog = root / "research"
        for folder in (catalog / rid, catalog / "latest" / rid):
            file = (folder / "result.json").resolve()
            if file in seen:
                continue
            seen.add(file)
            try:
                document = json.loads(file.read_bytes())
            except (OSError, ValueError):
                continue
            if not isinstance(document, dict) or document.get("closure") != close:
                continue
            view = document.get("report_view", {})
            if (view.get("scope_id") != rid or document.get("run_id") != rid or view.get("rule_version") != policy
                    or document.get("final_decision", {}).get("decision_ref") != close["decision_ref"]):
                continue
            if view.get("as_of_seq") == as_of_seq:
                return document
            if view.get("as_of_seq") == close["closed_event"] and not original:
                original = document
    return original


def archived_decisions(conn, rid, close, cursor, directory=None):
    """Look up the sealed wording for an unversioned decision at the selected cursor."""
    from ..persistence import store

    @cache
    def by_ref():
        doc = _sealed_report(conn, rid, directory or store.data_root(conn), close, cursor)
        return {**{a["decision_ref"]: a for a in doc.get("post_read_actions", ())},
                close["decision_ref"]: doc.get("final_decision", {})}

    closed_at_cursor = close is not None and close["closed_event"] <= cursor

    def lookup(receipt, ref):
        return by_ref().get(ref, {}) if closed_at_cursor and receipt.get("render_version") is None else {}

    return lookup


def _receipt_renderer(policy, receipt):
    from . import v621_metrics, v621_policy
    if receipt.get("render_version") is not None:
        return receipt["render_version"]
    if policy != v621_policy.VERSION:
        return v621_metrics.writing_renderer(policy)
    # Two hosts wrote .4 receipts before the rendering dialect was recorded.
    return None


_HISTORICAL_WORDING = "Historical wording cannot be reconstructed exactly / 历史措辞无法精确还原。"


@dataclass(frozen=True)
class DecisionProjection:
    """One adopted decision, interpreted with its delivered readings and rendering dialect."""

    rationale: str
    related_texts: tuple[str, ...]
    used_readings: tuple[dict, ...]
    render_version: str | None
    render_note: str | None

    def reading_fields(self):
        return {"used_readings": list(self.used_readings), "render_version": self.render_version,
                "render_note": self.render_note}

    def closing_text(self):
        reason, *unresolved = self.related_texts
        return {"reason": reason, "rationale": self.rationale, "unresolved": unresolved}


def _project_words(texts, readings, version, *, sealed=None, questions=None):
    """Use the receipt's dialect, or establish it from the complete sealed decision."""
    from . import v621_metrics
    metrics = [entry["reading"] for entry in readings if entry["reading"].get("schema") == v621_metrics.SCHEMA]

    def render(dialect):
        words = []
        for text in texts:
            if dialect:
                text = v621_metrics.render_accepted_text(text, metrics, render_version=dialect)
            for key, question in (questions or {}).items():
                text = text.replace(key, question)
            words.append(text)
        return words

    dialects = (v621_metrics.ATOMIC_TEMPLATE, v621_metrics.SUFFIX_TEMPLATE)
    note = None
    if version in dialects or not any("{{metric:" in text for text in texts):
        words = render(version)
    else:
        matches = [d for d in dialects if render(d) == sealed] if version is None and sealed else []
        words = sealed if matches else render(None)
        version = matches[0] if len(matches) == 1 else version
        note = None if matches else _HISTORICAL_WORDING
    return DecisionProjection(words[0], tuple(words[1:]), tuple(readings), version, note)


def render_decision(conn, rid, cache, ref, text):
    """Render a standalone statement from a decision for older receipt consumers."""
    from . import v621_policy
    if "{{metric:" not in text:
        return text
    key = (ref, text)
    if key not in cache:
        row = conn.execute("SELECT * FROM v6_decisions WHERE run_id=? AND decision_ref=?", (rid, ref)).fetchone()
        if row is None:
            raise ValueError("Missing adopted decision for the report: "+ref)
        receipt = json.loads(row["receipt_json"])
        cache[key] = _project_words([text], decision_readings(conn, rid, row, receipt),
                                    _receipt_renderer(v621_policy.pinned(conn, rid), receipt))
    return cache[key].rationale


def _gap_questions(conn, rid, decision_ref, texts):
    refs = set(re.findall(r"gap:[0-9a-f]{64}", "\n".join(texts)))
    if not refs:
        return {}
    questions = {r["gap_id"]: r["question"] for r in conn.execute(
        "SELECT gap_id,question FROM gaps WHERE run_id=? AND namespace=?", (rid, rid)) if r["gap_id"] in refs}
    for r in conn.execute("""SELECT json_extract(g.value,'$.gap_ref'),json_extract(g.value,'$.question')
            FROM v6_decisions d JOIN research_contexts c USING(run_id,context_ref),
            json_each(c.snapshot_json,'$.research_progress.open_gaps') g
            WHERE d.run_id=? AND d.decision_ref=?""", (rid, decision_ref)):
        if r[0] in refs and r[1]:
            questions[r[0]] = r[1]
    return questions


def closing_projection(conn, rid, final, questions, prior):
    from . import v621_metrics, v621_policy
    ref = final["decision_ref"]
    policy = v621_policy.pinned(conn, rid)
    # Direct previews of a draft use the writing dialect; stored decisions always
    # carry the receipt key here, including None for unversioned historical rows.
    version = (_receipt_renderer(policy, final) if "render_version" in final
               else v621_metrics.writing_renderer(policy))
    fields = [final["rationale"], final["reason"], *final["unresolved"]]
    questions.update(_gap_questions(conn, rid, ref, fields))
    saved = None
    if all(prior.get(k) == final[k] for k in ("decision_ref", "reason", "rationale", "unresolved", "used_endpoints")):
        rendered = prior.get("rendered", {})
        saved = [rendered.get("rationale"), rendered.get("reason"), *rendered.get("unresolved", [])]
    return _project_words(fields, final["used_endpoints"], version, sealed=saved, questions=questions)


def render_close(conn, rid, final, questions, *, sealed=None):
    prior = (sealed or {}).get("final_decision", {})
    if sealed is None and "render_version" in final and final["render_version"] is None:
        close = completed_close(conn, rid)
        prior = archived_decisions(conn, rid, close, close["closed_event"])(final, final["decision_ref"])
    projection = closing_projection(conn, rid, final, questions, prior)
    if projection.render_note:
        final["render_note"] = projection.render_note
    return projection.closing_text()


def _decision_jobs(conn, rid, ref):
    return [dict(n) for n in conn.execute("""SELECT n.node_id,n.job_id,j.capability_id,j.status
             FROM v6_nodes n LEFT JOIN jobs j ON n.job_id=j.job_id WHERE n.run_id=? AND n.decision_ref=?
             ORDER BY n.rowid""", (rid, ref))]


def action_projection(conn, rid, row, receipt, proposal, operations, prior, *, jobs=None):
    from . import v621_policy
    if jobs is None:
        jobs = _decision_jobs(conn, rid, row["decision_ref"])
    launched = {n["node_id"] for n in jobs if n["job_id"]}
    objectives = [op.get("question") for op in operations if op.get("node") in launched]
    if not any(objectives):
        objectives = [op.get("question") or op.get("reason") for op in operations]
    texts = [proposal["rationale"], *(s for s in objectives if s)]
    saved = None
    if prior.get("rationale") == proposal["rationale"] and prior.get("operations") == operations:
        saved = [prior.get("rendered_rationale"), *prior.get("objectives", [])]
    return _project_words(texts, decision_readings(conn, rid, row, receipt),
                          _receipt_renderer(v621_policy.pinned(conn, rid), receipt), sealed=saved)


def _decisions_after_reading(conn, rid, close, work, archived):
    reports = {}
    for handoff in work["handoffs"]:
        if handoff.get("decision_ref") and handoff.get("received_content"):
            reports.setdefault(handoff["decision_ref"], {})[handoff["published_event"]] = handoff["status"]
    actions = []
    for row in conn.execute("""SELECT d.*,t.scope FROM v6_decisions d
            JOIN v6_decision_tasks t USING(run_id,task_id) WHERE d.run_id=? AND t.goal_version=?
            ORDER BY json_extract(d.receipt_json,'$.event_id')""", (rid, close["goal_version"])):
        ref = row["decision_ref"]
        receipt = json.loads(row["receipt_json"])
        if receipt["event_id"] >= close["committed_event"]:
            continue
        metrics = (receipt.get("endpoint_use") or {}).get("used_metric_refs", [])
        if not metrics and ref not in reports:
            continue
        proposal = json.loads(row["request_json"])["decision"]
        nodes = _decision_jobs(conn, rid, ref)
        operations = [op["spec"] for op in receipt.get("resolved_ops", [])]
        projection = action_projection(conn, rid, row, receipt, proposal, operations, archived(receipt, ref), jobs=nodes)
        actions.append({"decision_ref":ref, "event_id":receipt["event_id"], "scope":row["scope"],
                        "outcome":receipt.get("outcome"), "metric_refs":metrics, "report_events":sorted(reports.get(ref, ())),
                        "report_statuses":{str(event): status for event, status in reports.get(ref, {}).items()},
                        "operations":operations, "jobs":nodes,
                        "objectives":list(projection.related_texts),
                        "claim_revisions":receipt.get("claim_revisions", []), "rationale":proposal["rationale"],
                        "rendered_rationale":projection.rationale, **projection.reading_fields()})
    return actions


def _rejections(conn, rid, closed_event):
    corrected, rejected = {}, []
    for row in conn.execute("""SELECT event_id,kind,subject_id,payload_json FROM events WHERE run_id=?
            AND kind IN ('v624.decision.rejected','v624.decision.corrected') AND event_id<=?
            ORDER BY event_id DESC""", (rid, closed_event)):
        body = json.loads(row["payload_json"])
        if row["kind"] == "v624.decision.corrected":
            corrected[row["subject_id"]] = body.get("decision_event")
        else:
            rejected.append({**body, "event_id":row["event_id"],
                             "corrected_decision_event":corrected.get(row["subject_id"])})
    return list(reversed(rejected))


def _cited_sources(conn, rid, close, final):
    """Resolve explicit claim bindings independently of the author's choice of words."""
    from ..errors import VersionImmutable
    from . import v62_sources, v6_claims
    refs = set(final["evidence_refs"])
    for ref in final["claim_refs"]:
        claim = v6_claims.read_revision(conn, rid, ref)
        if claim:
            refs.update(claim.get("evidence_refs", ()))
    originals, links = set(), []
    for ref in sorted(refs):
        try:
            fact = v62_sources.claim_ground(conn, rid, ref, "run", close["closed_event"], close=close)
        except VersionImmutable:
            continue
        if fact:
            originals.add(fact["source_ref"])
            if fact.get("anchor_status") == "VERBATIM":
                links.append(fact)
        else:
            originals.add(ref)
    return originals, links


def _render_delivered_summary(conn, rid, text, *, metrics=(), render_version=None):
    """Expand {{metric:...}} citations in delivered summaries via the unified metric renderer."""
    if not isinstance(text, str) or "{{metric:" not in text:
        return text
    from . import v621_metrics, v623_endpoints
    by_ref = {
        m["metric_ref"]: m
        for m in metrics
        if isinstance(m, dict) and m.get("schema") == v621_metrics.SCHEMA and m.get("metric_ref")
    }
    tag_refs = sorted(set(re.findall(r"\{\{metric:(gxa_[^:}|\s]+):", text)))
    for src_ref in tag_refs:
        try:
            for item in v623_endpoints.registered(conn, rid, src_ref):
                if item.get("schema") == v621_metrics.SCHEMA and item.get("metric_ref"):
                    by_ref.setdefault(item["metric_ref"], item)
        except Exception:
            continue
    return v621_metrics.render_accepted_text(text, list(by_ref.values()), render_version=render_version)


def _reference_sections(query, originals, facts, *, summary_metrics=(), render_version=None):
    from . import evidence_delivery
    from .report_view import ClaimLink, Reference
    references, links = [], []
    for ref in sorted(originals):
        use = query.assess(ref, "ENDORSE_QUALITATIVE")
        receipt_rows = evidence_delivery.recipient_receipts(query.conn, query.scope_id, query.as_of_seq,
            query.recipient_seat, ref, metadata=use.provenance_basis.get("receipts"))
        passages = evidence_delivery.source_passages(query.conn, receipt_rows)
        for passage in passages:
            references.append(Reference(source_ref=ref, source_sha256=passage["source_sha256"],
                delivery_kind="RAW_SPAN", status=use.status, reason_code=use.reason_code,
                reader_seat=passage["reader_seat"], recipient_seat=passage["recipient_seat"],
                complete_paragraph=passage["complete_paragraph"], event_seq=passage["event_seq"], parser_version=passage["parser_version"],
                range_spec=passage["range_spec"], original_bytes=passage["range_spec"].get("original_bytes"), locator=passage["locator"], quote=passage["quote"]))
        for r in receipt_rows:
            # A tabular page or binary attachment has a delivered range/reference but no prose paragraph.
            if r["delivery_kind"] != "RAW_SPAN" or not passages:
                locator = r["range_spec"]
                finding = (query.assess(locator["report_ref"], "ENDORSE_QUALITATIVE", finding_refs=locator["finding_refs"])
                           if locator.get("report_ref") and locator.get("finding_refs") else use)
                raw_summary = r.get("text") if r["delivery_kind"] == "SUMMARY" else None
                rendered_summary = _render_delivered_summary(
                    query.conn, query.scope_id, raw_summary,
                    metrics=summary_metrics, render_version=render_version,
                )
                references.append(Reference(source_ref=ref, source_sha256=r["sha256"],
                    delivery_kind=r["delivery_kind"], status=finding.status, reason_code=finding.reason_code,
                    reader_seat=r["reader_seat"], recipient_seat=r["recipient_seat"], event_seq=r["event_seq"],
                    parser_version=r["parser_version"], range_spec=r["range_spec"],
                    summary=rendered_summary))
    for fact in facts:
        source = fact["source_ref"]
        if (query.assess(source, "ENDORSE_QUALITATIVE").status == "ELIGIBLE"
                and query.source(fact["ref"]).status == "ELIGIBLE"):
            links.append(ClaimLink(claim=fact["claim"], source_ref=source, source_sha256=fact["source_sha256"],
                record_ref=fact["ref"], locator=fact["segment_id"], direction=fact["direction"],
                verdict=fact.get("verdict")))
    return references, links


REPORT_EXPORT_POLICY_V2 = "gx.report_export/2"


def export_policy_for_run(conn, rid):
    row = conn.execute(
        "SELECT json_extract(inputs_json, '$.inputs.report_export_policy') FROM runs WHERE run_id=?",
        (rid,),
    ).fetchone()
    val = row[0] if row else None
    return str(val) if isinstance(val, str) and val else None


def _tool_call_diagnostics(conn, rid, *, as_of_seq=None):
    """Summarize failed GX dynamic tool callbacks reusing response_attribution's contract.

    `p0_response_tools` carries no per-call event cursor; when `as_of_seq` precedes later
    dispatched turns/decisions in `events`, report `cursor_bounded=False` with null counts
    rather than leaking future-turn failures into a historical cursor export.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_response_tools'").fetchone():
        return {"cursor_bounded": True, "scope": "run_total", "total_errors": 0, "stage_claim_failures": 0, "read_source_errors": 0, "by_tool": {}}
    if as_of_seq is not None and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        last_ev = conn.execute(
            """SELECT MAX(event_id) FROM events WHERE run_id=?
               AND kind IN ('gx.native_input.assigned', 'v6.decision.committed', 'v62.module.opened', 'v624.decision.rejected')""",
            (rid,),
        ).fetchone()[0]
        if last_ev is not None and int(as_of_seq) < int(last_ev):
            return {
                "cursor_bounded": False,
                "scope": "unavailable_at_historical_cursor",
                "reason": "p0_response_tools_has_no_event_cursor",
                "total_errors": None,
                "stage_claim_failures": None,
                "read_source_errors": None,
                "by_tool": {},
            }
    columns = {r[1] for r in conn.execute("PRAGMA table_info(p0_response_tools)")}
    diagnostic_col = "diagnostic_json" if "diagnostic_json" in columns else "NULL"
    source_filter = "AND source IN ('GX', 'GX_UNLINKED')" if "source" in columns else ""
    key_cols = "thread_id, turn_id, call_id," if {"thread_id", "turn_id", "call_id"} <= columns else "NULL, NULL, rowid,"
    by_tool = {}
    total_errors = 0
    stage_claim_failures = 0
    read_source_errors = 0
    seen = set()
    for row in conn.execute(
        f"SELECT {key_cols} tool, outcome, {diagnostic_col} FROM p0_response_tools "
        f"WHERE run_id=? {source_filter} ORDER BY rowid",
        (rid,),
    ):
        key_id = (row[0], row[1], row[2])
        if key_id in seen:
            continue
        seen.add(key_id)
        tool = str(row[3] or "unknown")
        outcome = str(row[4] or "")
        raw_diag = row[5]
        try:
            diag = json.loads(raw_diag) if raw_diag else {}
        except Exception:
            diag = {}
        code = str(diag.get("code") or outcome)
        if not code or code in ("SUCCESS", "ACCEPTED", "OK"):
            continue
        field = diag.get("field")
        reason = diag.get("reason")
        key = "|".join(str(x or "") for x in (code, field, reason))
        bucket = by_tool.setdefault(tool, {"total": 0, "details": {}})
        bucket["total"] += 1
        bucket["details"][key] = bucket["details"].get(key, 0) + 1
        total_errors += 1
        if tool == "gx_stage_claim":
            stage_claim_failures += 1
        elif tool == "gx_read_source":
            read_source_errors += 1
    return {
        "cursor_bounded": True,
        "scope": "run_total",
        "total_errors": total_errors,
        "stage_claim_failures": stage_claim_failures,
        "read_source_errors": read_source_errors,
        "by_tool": by_tool,
    }


def _build_view(conn, rid, directory, invocation, close, query, *, signoff_cursor=None, export_policy=None):
    from .intent import read_item
    from .research_evidence import evidence
    from .research_routes import routes
    from .report_view import EvidenceSections, Interpretation, RENDERER_VERSION, ReportView
    from . import v621_metrics, v62_sources
    final = closing_decision(conn, rid, close)
    goal = read_item(conn, rid, "objective", close["goal_version"])["value"]
    science = evidence(conn, rid, through_event=close["closed_event"])
    work = routes(conn, rid, directory, goal_version=close["goal_version"], as_of_seq=query.as_of_seq)
    archived = archived_decisions(conn, rid, close, query.as_of_seq, directory)
    actions = _decisions_after_reading(conn, rid, close, work, archived)
    texts = [text for item in actions for text in (item["rendered_rationale"], *item["objectives"])]
    questions = _gap_questions(conn, rid, final["decision_ref"], texts)
    projection = closing_projection(conn, rid, final, questions, archived(final, final["decision_ref"]))
    final.update(projection.reading_fields(), rendered=projection.closing_text())
    final["gap_questions"] = questions
    rejected = _rejections(conn, rid, close["closed_event"])
    result = {"schema":"gx.research-result/1", "run_id":rid, "goal":goal, "goal_status":"CLOSED",
              "goal_version":close["goal_version"], "renderer_version":RENDERER_VERSION,
              "closure":close, "final_decision":final,
              **science, "routes":work, "post_read_actions":actions, "rejected_decisions":rejected, "invocation":invocation}
    v2_export = (export_policy == REPORT_EXPORT_POLICY_V2)
    receipt_review_refs = set()
    if v2_export:
        result["export_policy"] = REPORT_EXPORT_POLICY_V2
        from . import object_envelope, v62_rounds
        run_facts = object_envelope.load_run_fact_pack(conn, rid, as_of_seq=query.as_of_seq)
        v_states = run_facts.verification_states
        for job_entry in result.get("jobs") or ():
            if not isinstance(job_entry, dict) or not job_entry.get("job_id"):
                continue
            jid = str(job_entry["job_id"])
            jinfo = run_facts.jobs_by_id.get(jid)
            if jinfo and jinfo.get("node_id") and not job_entry.get("node_id"):
                job_entry["node_id"] = jinfo["node_id"]
            if (st := v_states.get(jid)) is not None:
                job_entry.update(st.to_sealed_job_fields())
                if st.applicable and st.receipt_artifact_ref:
                    receipt_review_refs.add(st.receipt_artifact_ref)
        result["hypotheses"] = object_envelope.project_hypotheses_for_export(
            conn, rid, as_of_seq=query.as_of_seq, run_facts=run_facts,
        )
        result["decision_delta_summary"] = v62_rounds.summarize_delta_telemetry(conn, rid, as_of_seq=query.as_of_seq)
        result["tool_call_diagnostics"] = _tool_call_diagnostics(conn, rid, as_of_seq=query.as_of_seq)
    if cer := final.get("closeout_evidence_record"):
        result["closeout_evidence_record"] = cer
        if isinstance(cer.get("execution_summary"), dict):
            result["execution_summary"] = cer["execution_summary"]
        if isinstance(cer.get("evidence_support"), dict):
            result["evidence_support"] = cer["evidence_support"]
    from . import research_closeout
    effective_signoff_cursor = query.as_of_seq if signoff_cursor is None else signoff_cursor
    if pi_signature := research_closeout.signoff_status(conn, rid, as_of_seq=effective_signoff_cursor):
        result["pi_signoff"] = pi_signature
    from adapters.scientific import publication_coverage
    coverage = publication_coverage.report(conn, rid)
    if coverage is not None:
        result["publication_coverage"] = coverage
    if preference := final.get("report_presentation"):
        result["presentation"] = preference
    lang_pref = (preference or {}).get("language") if isinstance(preference, dict) else None
    zh = (lang_pref == "zh") if lang_pref else bool(re.search(r"[\u3400-\u9fff]", str(goal or "")))
    originals, bound = _cited_sources(conn, rid, close, final)
    materials = {item["artifact_ref"] for item in science["materials"]}
    received = {h["report_ref"] for h in work["handoffs"] if h.get("received_content") and h["receiver_scope"] == "run"}
    count_refs = {ref: ref for ref in materials.intersection(originals)}
    for module in work["modules"]:
        handoff = module.get("report") or {}
        if handoff.get("report_ref") in received.intersection(originals):
            for ref in handoff["source_refs"]:
                count_refs.setdefault(ref, handoff["report_ref"])
                originals.add(ref)
    summary_metrics = [
        entry["reading"] for entry in final.get("used_endpoints", ())
        if isinstance(entry, dict) and isinstance(entry.get("reading"), dict)
        and entry["reading"].get("schema") == v621_metrics.SCHEMA
    ]
    summary_render_version = final.get("render_version") or v621_metrics.writing_renderer(query.rule_version)
    references, claims = _reference_sections(
        query, originals, bound,
        summary_metrics=summary_metrics, render_version=summary_render_version,
    )
    close_query = (query if query.as_of_seq == close["closed_event"]
                   else v62_sources.EvidenceQuery(conn, rid, close["closed_event"], query.rule_version, "LEAD"))
    reviews = [v62_sources.source_endorsement(conn, rid, close["closed_event"], ref, as_of_seq=query.as_of_seq,
                                              at_close_query=close_query, current_query=query)
               for ref in sorted(originals)]
    review = [item for item in reviews if item["at_close"] != "NOT_RETRACTED" or item["current"] != "NOT_RETRACTED"]
    if review:
        job_output_refs = {
            out.get("artifact_ref")
            for job in result.get("jobs") or ()
            if isinstance(job, dict)
            for out in job.get("outputs") or ()
            if isinstance(out, dict) and isinstance(out.get("artifact_ref"), str)
        }
        for item in review:
            if item["at_close"] == "RECORDED_WORKSTATION_EXEC" or item["current"] == "RECORDED_WORKSTATION_EXEC":
                sref = item["source_ref"]
                if sref in job_output_refs:
                    item["producer_origin"] = "job_output"
                else:
                    arow = conn.execute(
                        "SELECT origin FROM artifacts WHERE run_id=? AND artifact_ref=? LIMIT 1",
                        (rid, sref),
                    ).fetchone()
                    if arow is not None and arow["origin"] == "job_output":
                        item["producer_origin"] = "job_output"
        final["source_retraction_review"] = review

    from . import v623_endpoint_use
    metric_support = {}
    readings = v623_endpoint_use.build_formal_readings_from_used_endpoints(
        conn, rid, final["used_endpoints"], evidence_query=query, assessments=metric_support)
    withheld = [{"metric_id": (outcome.provenance_basis["reading"].get("metric_id") or
                               outcome.provenance_basis["reading"].get("observable")), "metric_ref": metric,
                 "source_ref": source, "status": "UNASSESSED", "reason_code": outcome.reason_code,
                 "claims": outcome.provenance_basis["claims"], "inputs": outcome.provenance_basis["inputs"]}
                for (source, metric), outcome in metric_support.items() if outcome.status != "ELIGIBLE"]
    if withheld:
        final["withheld_readings"] = withheld
    if readings:
        audit = v623_endpoint_use.formal_reading_summary(readings, zh=zh)
        result["formal_reading_audit"] = audit
    final["formal_readings"] = result["formal_readings"] = readings
    counts = v621_metrics.source_record_counts(conn, rid, count_refs, query=query)
    if counts:
        result["source_record_counts"] = counts
        result["source_inventory_summary"] = " ".join(
            f"{ref} 含 {n} 条记录。" if zh else f"{ref} contains {n} records." for ref, n in counts.items())
    formal = (result.get("formal_reading_audit") or {}).get("formal_summary")
    final["formal_summary"] = "\n\n".join(filter(None, (formal, result.get("source_inventory_summary"))))
    from . import consumption_gate
    corrections = consumption_gate.reported_scope_corrections(conn, rid, close["closed_event"])
    if corrections:
        result["structure_scope_corrections"] = corrections
    from . import enzyme_report_projection
    enzyme_summary = enzyme_report_projection.build_projection(
        conn,
        rid,
        through_event=close["closed_event"],
        evidence_query=query,
        draft_reason=final["rendered"]["reason"],
        draft_rationale=final["rendered"]["rationale"],
        zh=zh,
    )
    job_metric_inputs = []
    for job in result["jobs"]:
        for output in job["outputs"]:
            ref = output["artifact_ref"]
            active_metrics = []
            withheld_metrics = list(output.get("withheld_metrics") or ())
            for metric in output.get("metrics", ()):
                if metric.get("schema") == v621_metrics.SCHEMA:
                    outcome = query.endpoint_support(ref, metric["metric_id"])
                    job_metric_inputs.extend(outcome.provenance_basis.get("inputs", ()))
                    if outcome.status != "ELIGIBLE":
                        withheld_metrics.append({
                            "metric_id": metric["metric_id"],
                            "metric_ref": metric.get("metric_ref"),
                            "status": "UNASSESSED",
                            "reason_code": outcome.reason_code,
                        })
                        continue
                active_metrics.append(metric)
            output["metrics"] = active_metrics
            if withheld_metrics:
                output["withheld_metrics"] = withheld_metrics
            if output.get("evidence_summary") and query.source(ref).status != "ELIGIBLE":
                output.pop("evidence_summary", None)
    if enzyme_summary is not None:
        result["enzyme_formal_summary"] = enzyme_summary
        enzyme_report_projection.project_publications(
            [*enzyme_summary.get("reviews", ()), *enzyme_summary.get("epistasis_reviews", ())],
            (output for job in result["jobs"] for output in job["outputs"]),
        )
    from . import v62_reports
    sub_ce = v62_reports.substantive_counterevidence(
        conn, rid, scope="run", goal_version=close["goal_version"], through_cursor=close["closed_event"]
    )
    if sub_ce:
        result["substantive_counterevidence"] = sub_ce
        result["counterevidence_provenance"] = v62_reports.review_provenance_counts(sub_ce)
    from . import evidence_audit_closeout, upgrade_flags
    if upgrade_flags.evidence_table_and_async_audit(conn, rid):
        ev_table = evidence_audit_closeout.build_evidence_table(
            conn, rid, through_event=query.as_of_seq, evidence_query=query
        )
        grounded = evidence_audit_closeout.enforce_evidence_grounded_presentation(
            draft_title=None,
            draft_summary=final["rendered"]["reason"],
            draft_rationale=final["rendered"]["rationale"],
            evidence_table=ev_table,
            zh=zh,
        )
        result["evidence_table"] = ev_table
        result["evidence_table_digest"] = ev_table["evidence_table_digest"]
        if closure_assessments := ev_table.get("closure_assessments"):
            from .macrocycle_assessment import revision
            result["frozen_closure_revision"] = revision(closure_assessments, final["decision_ref"])
        result["molecule_adjudications"] = list(ev_table.get("molecule_adjudications") or ())
        facts = ev_table["summary_facts"]
        result["promotable_candidates"] = list(facts["promotable_candidates"])
        result["promotable_candidates_scope_required"] = facts.get("promotable_candidates_scope_required", False)
        if grounded.get("non_molecular_native_preserved") and "formal_summary" in final:
            headline = final["formal_summary"]
            grounded.update(summary=headline, core_conclusion=headline,
                            hypotheses_and_next_steps="\n\n".join(dict.fromkeys(
                                t for t in (final["rendered"]["reason"], final["rendered"]["rationale"]) if t)))
        result["grounded_presentation"] = grounded
    grounded = result.get("grounded_presentation") or {}
    summaries = ((enzyme_summary or {}).get("grounded_summary"),
                 grounded.get("summary") if grounded.get("grounded_from_evidence_table") else None, formal)
    formal_headline = "\n\n".join(dict.fromkeys(text for text in summaries if text))
    final["formal_summary"] = "\n\n".join(filter(None, (formal_headline, result.get("source_inventory_summary"))))

    # Compatibility fields carry delivered passages; only an established link can supply a claim.
    findings = []
    for entry in references:
        if entry.quote is not None and entry.status == "ELIGIBLE":
            finding = dict(source_ref=entry.source_ref, source_sha256=entry.source_sha256,
                           locator=entry.locator, quote=entry.quote, attribution="delivered_original")
            findings.append(finding)
    if findings:
        final["qualitative_findings"] = findings
        label = "原件段落" if zh else "Original passage"
        final["qualitative_summary"] = "\n\n".join(f"{label} [{r['source_ref']} · {r['locator']}]\n{r['quote']}" for r in findings)
    headline = "\n\n".join(filter(None, (final["formal_summary"], final.get("qualitative_summary"))))
    final["homepage_summary"] = headline
    if not grounded.get("grounded_from_evidence_table") and headline:
        grounded.update(schema="gx.grounded_presentation/1", summary=headline, core_conclusion=headline, grounded_from_evidence_table=False)
        result["grounded_presentation"] = grounded
    if upgrade_flags.evidence_table_and_async_audit(conn, rid):
        displayed_conclusion = str(
            grounded.get("core_conclusion")
            or grounded.get("summary")
            or final.get("formal_summary")
            or final["rendered"].get("reason")
            or ""
        )
        result["audit_coverage"] = evidence_audit_closeout.assess_audit_coverage(
            conn,
            rid,
            displayed_text=displayed_conclusion,
            evidence_table_digest=str(result.get("evidence_table_digest") or ""),
            current_draft_version=str(final.get("decision_ref") or ""),
        )
    predecessor = conn.execute("SELECT json_extract(inputs_json,'$.inputs.p0_spec.predecessor') "
                               "FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
    if predecessor:
        prior = json.loads(predecessor)
        result["prior_study"] = {k:prior[k] for k in (
            "parent_run_id", "parent_decision_ref", "parent_goal_version", "request_message_id", "selected_materials")}
    rendered = final["rendered"]
    sections = EvidenceSections(scope_id=rid, as_of_seq=query.as_of_seq, rule_version=query.rule_version,
        interpretation=Interpretation(decision_ref=final["decision_ref"], conclusion=rendered["reason"],
                                     rationale=rendered["rationale"], limitations=rendered["unresolved"]),
        references=references, claims=claims, formal_summary=formal_headline, metrics=readings,
        material_counts=counts, inventory_summary=result.get("source_inventory_summary", ""),
        measurements=(result.get("evidence_table") or {}).get("rows", []))
    review_refs = set(originals)
    review_refs.update(receipt_review_refs)
    review_refs.update(fact["ref"] for fact in bound)
    for entry in (enzyme_summary or {}).get("literature_attributions", ()):
        review_refs.update((entry["source_ref"], entry["extraction_ref"], entry["evidence_ref"]))
    metric_inputs = [
        *(pin for outcome in metric_support.values() for pin in outcome.provenance_basis["inputs"]),
        *job_metric_inputs,
    ]
    for family in ("reviews", "epistasis_reviews"):
        for review in (enzyme_summary or {}).get(family, ()):
            for claim in review.get("claim_support", {}).values():
                metric_inputs.extend(claim["inputs"])
    for pin in metric_inputs:
        review_refs.update((pin["artifact_ref"], *pin.get("dependency_refs", ())))
    table = result.get("evidence_table") or {}
    for assessment in table.get("closure_assessments", ()):
        review_refs.update(assessment["dependency_refs"])
    for row in table.get("rows", ()):
        if row.get("required_claim"):
            review_refs.update(row.get("dependency_refs", ()))
            if source := row.get("source_artifact_ref"):
                review_refs.add(source)
    return ReportView(sections=sections, record=result), review_refs


def _decision_snapshot(conn, rid, directory, cursor, invocation):
    """An adopted decision can be inspected before a closing report exists."""
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from ..artifacts.delivery import publish_directory
    from ..domain import ids
    from ..native_release import write_native_bytes
    from . import conversation_science
    from .research_page import complete_decision

    status, ref = goal_closure_at(conn, rid, cursor)
    if not ref or not conn.execute("""SELECT 1 FROM events WHERE run_id=? AND subject_id=?
            AND kind='v6.decision.committed' AND event_id<=?""", (rid, ref, cursor)).fetchone():
        raise ValueError("The closing decision was not published at the selected event cursor")
    basis = conversation_science.project(conn, rid, decision_ref=ref, before_event=cursor)
    final, = basis["lead_decisions"]
    final["used_endpoints"] = final["used_readings"]
    record = {"schema": "gx.decision-snapshot/1", "run_id": rid, "goal": basis["goal"] or "",
              "goal_status": status, "formal_report": None, "final_decision": final,
              "report_view": {"scope_id": rid, "as_of_seq": cursor}}
    catalog = directory / "decision-snapshots" / rid
    catalog.mkdir(parents=True, exist_ok=True)
    folder = catalog / ids.sha256_of_obj(record)
    if not folder.exists():
        with TemporaryDirectory(dir=catalog) as tmp:
            stage = Path(tmp) / "edition"
            stage.mkdir()
            write_native_bytes(stage / "basis.json", (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode())
            write_native_bytes(stage / "DECISION.md", complete_decision(record).encode())
            publish_directory(stage, folder, base=catalog)
    decision_file = str(folder / "DECISION.md")
    return {"decision": decision_file, "report": decision_file, "result": str(folder / "basis.json"),
            "formal_report": None, "goal_status": status, "invocation": invocation}


def export(conn, rid, directory, invocation, *, as_of_seq=None, report_name: str = "REPORT.md", export_policy=None):
    """Export a sealed report or, during closing, the adopted decision at the specified cursor."""
    from ..domain import ids
    import os
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from urllib.parse import quote
    from ..native_release import write_native_bytes
    from ..artifacts.delivery import publish_directory
    from ..artifacts.service import sync_directory_chain
    from . import v621_policy
    from .v62_sources import EvidenceQuery, evidence_read, head_seq, source_endorsement
    from .research_page import complete_decision, page
    from .report_view import verify_export

    out = directory/"research"/rid
    with evidence_read(conn):
        close = completed_close(conn, rid, as_of_seq=as_of_seq)
        if close is None:
            return _decision_snapshot(conn, rid, directory, as_of_seq, invocation)
        effective_export_policy = export_policy_for_run(conn, rid) if export_policy is None else export_policy
        version = v621_policy.pinned(conn, rid)
        head = EvidenceQuery(conn, rid, head_seq(conn), version, "LEAD")
        query = EvidenceQuery(conn, rid, close["closed_event"] if as_of_seq is None else as_of_seq, version, "LEAD")
        signoff_cursor = head.as_of_seq if as_of_seq is None else as_of_seq
        view, original_refs = _build_view(
            conn, rid, directory, invocation, close, query,
            signoff_cursor=signoff_cursor, export_policy=effective_export_policy,
        )
        review_requested = False
        if as_of_seq is None and head.as_of_seq != query.as_of_seq:
            reviews = (source_endorsement(conn, rid, close["closed_event"], ref, as_of_seq=head.as_of_seq,
                                          at_close_query=query, current_query=head)
                       for ref in original_refs)
            review_requested = any(item["current"] != item["at_close"] for item in reviews)
            if review_requested:
                view, _ = _build_view(
                    conn, rid, directory, invocation, close, head,
                    signoff_cursor=head.as_of_seq, export_policy=effective_export_policy,
                )
        final = view.record["final_decision"]
        translations = [json.loads(row[0]) for row in conn.execute("""SELECT c.value FROM events e,
            json_each(e.payload_json,'$.clauses') c WHERE e.run_id=? AND e.event_id>?
            AND (? IS NULL OR e.event_id<=?) AND e.kind='pi.message.routed' AND json_extract(c.value,'$.decision_ref')=?
            AND json_type(c.value,'$.reader')='object' ORDER BY e.event_id,c.key""",
            (rid, close["closed_event"], as_of_seq, as_of_seq, final["decision_ref"]))]
    document = view.document()
    # Every historical document remains sealed. A rebuilt view gets its own reproducible path.
    regions = {}
    files = {"DECISION.md": complete_decision(view.record),
             "result.json": json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False)+"\n"}
    if not report_name or Path(report_name).name != report_name or report_name in ("..", "source-review"):
        raise ValueError("Use a filename within the report edition")
    report_link = quote(report_name, safe="")
    readers = []
    for clause in translations:
        name = "READER." + clause["report_language"] + "." + clause["clause_id"] + ".md"
        translation = clause["reader"]
        zh = clause["report_language"] == "zh"
        lines = ["# 结题决定译读本" if zh else "# Translated closing decision", "",
                 translation["reason"], "", translation["rationale"], "",
                 *("- " + item for item in translation["unresolved"]), "",
                 f"{final['decision_ref']} · " + (f"[封存原报告]({report_link}) · [原件与决定](result.json)" if zh else
                                                   f"[Sealed report]({report_link}) · [Evidence and decision](result.json)")]
        if final["evidence_refs"]:
            lines.extend(["", "原件与产物引用" if zh else "Evidence references", "",
                          *("- " + ref for ref in final["evidence_refs"])])
        files[name] = "\n".join(lines) + "\n"
        readers.append({"file": name, "source_message_id": clause["source_message_id"],
                        "language": clause["report_language"], "decision_ref": final["decision_ref"]})
    if report_name in files:
        raise ValueError(f"The edition already contains a companion named {report_name}")
    files[report_name] = page(view, regions=regions)

    def matches(folder):
        return ({p.name for p in folder.iterdir() if p.is_file()} == files.keys() and
                all((folder / name).read_bytes() == data.encode("utf-8") for name, data in files.items()))

    # Use content-stable editions. A racing publisher either sees the complete
    # winning group or proceeds to the next edition; no reader observes a file-by-file install.
    from itertools import chain, count
    run_dir = out
    catalog = run_dir.parent
    catalog.mkdir(parents=True, exist_ok=True)
    version = ids.sha256_of_obj(document)
    reviews = run_dir / "source-review"
    revisions = (reviews / (version if i == 1 else f"{version}.{i}") for i in count(1))
    editions = revisions if review_requested else chain((run_dir,), revisions)
    with TemporaryDirectory(prefix=".gx-report-", dir=catalog) as temporary:
        workspace = Path(temporary)
        staged = workspace / "edition"
        staged.mkdir()
        for name, data in files.items():
            write_native_bytes(staged / name, data.encode("utf-8"))
        verify_export(view, staged / "result.json", staged / report_name, regions=regions, files=files)
        for out in editions:
            if publish_directory(staged, out, base=catalog) or matches(out):
                break
        latest = catalog / "latest" / rid
        if as_of_seq is None:
            # The archive path continues to identify its immutable edition; clients
            # following the latest export can resolve the directory pointer once.
            latest.parent.mkdir(exist_ok=True)
            pointer = workspace / "latest"
            pointer.symlink_to(os.path.relpath(out, latest.parent), target_is_directory=True)
            os.replace(pointer, latest)
            sync_directory_chain(latest.parent, catalog)
    for reader in readers:
        reader["file"] = str(out/reader["file"])
    return {**({"readers": readers} if readers else {}), **({"latest_dir": str(latest)} if as_of_seq is None else {}), "report":str(out/report_name), "decision":str(out/"DECISION.md"), "result":str(out/"result.json"), "invocation":invocation}
