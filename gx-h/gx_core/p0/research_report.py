"""Export the current Goal conclusion and the evidence the deciding Lead actually received."""
import json
import re

def completed_close(db, rid):
    """Read the decision that actually closed this Run, including older misaligned Goal headers."""
    row = db.execute("""
        SELECT t.goal_version, d.decision_ref, g.stop_op_digest AS op_digest,
               op.value AS resolved_op, requested.event_id AS requested_event,
               committed.event_id AS committed_event, closed.event_id AS closed_event,
               closed.ts AS closed_utc
        FROM v6_goals g
        JOIN v6_decisions d ON d.run_id=g.run_id AND d.decision_ref=g.stop_decision_ref
        JOIN v6_decision_tasks t ON t.task_id=d.task_id AND t.run_id=g.run_id
            AND t.scope='run' AND t.goal_version<=g.goal_version
        JOIN json_each(d.receipt_json,'$.resolved_ops') op
            ON json_extract(op.value,'$.spec.op')='close_run'
            AND json_extract(op.value,'$.op_digest')=g.stop_op_digest
        JOIN events requested ON requested.run_id=g.run_id AND requested.subject_id=g.run_id
            AND requested.kind='v6.run.close_requested'
            AND json_extract(requested.payload_json,'$.decision_id')=d.decision_ref
            AND json_extract(requested.payload_json,'$.op_digest')=g.stop_op_digest
        JOIN events committed ON committed.run_id=g.run_id AND committed.subject_id=d.decision_ref
            AND committed.kind='v6.decision.committed'
            AND committed.event_id=json_extract(d.receipt_json,'$.event_id')
        JOIN events closed ON closed.run_id=g.run_id AND closed.subject_id=g.run_id
            AND closed.kind='v6.run.closed'
            AND json_extract(closed.payload_json,'$.decision_id')=d.decision_ref
            AND json_extract(closed.payload_json,'$.op_digest')=g.stop_op_digest
        WHERE g.run_id=? AND g.status='CLOSED'
            AND json_extract(d.receipt_json,'$.goal_version')=t.goal_version
            AND json_extract(d.receipt_json,'$.outcome')='adopted'
            AND requested.event_id < committed.event_id AND committed.event_id < closed.event_id
        ORDER BY closed.event_id DESC LIMIT 1
        """,(rid,)).fetchone()
    if row is None:
        raise ValueError("Missing enacted close for the sealed Goal")
    closure = dict(row)
    closure["operation"] = json.loads(closure.pop("resolved_op"))["spec"]
    return closure


def decision_readings(conn, rid, d, adopted):
    from . import v623_endpoints
    used = adopted.get("endpoint_use", {})
    readings = []
    registered = {}
    for metric_ref in used.get("used_metric_refs", []):
        proof = used["receipts"].get(metric_ref, {})
        source = proof.get("source_ref")
        row = conn.execute("""SELECT payload_json FROM events WHERE run_id=? AND event_id=?
              AND kind='v623.endpoints.received' AND actor=? AND event_id<?""",
              (rid, proof.get("event_id"), d["thread_id"], adopted["event_id"])).fetchone()
        delivery = json.loads(row[0]) if row else {}
        if (delivery.get("task_id") != d["task_id"] or delivery.get("lease_id") != d["lease_id"]
                or delivery.get("turn_id") != proof.get("turn_id") or delivery.get("receipt") != proof.get("receipt")):
            raise ValueError("Decision is missing its recorded endpoint delivery for "+metric_ref)
        if source not in registered:
            metrics = v623_endpoints.registered(conn, rid, source)
            registered[source] = {m["metric_ref"]: (m, r) for m,r in zip(metrics,v623_endpoints.compact_rows(metrics))}
        metric, compact = registered[source].get(metric_ref, ({}, None))
        found = None
        for entry in delivery.get("endpoints", []):
            if entry.get("source_ref") != source:
                continue
            if entry.get("external_endpoint", {}).get("metric_ref") == metric_ref:
                found = entry["external_endpoint"]
                break
            if metric and (entry.get("metric_ref") == metric_ref or v623_endpoints.row_matches(compact, entry.get("row"))):
                found = metric
                break
        if found is None:
            raise ValueError("Decision lacks its cited delivered endpoint "+metric_ref)
        readings.append({"metric_ref":metric_ref, "source_ref":source, "event_id":proof["event_id"], "reading":found})
    return readings


def closing_decision(conn, rid, close):
    d = conn.execute("SELECT * FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                     (rid, close["decision_ref"])).fetchone()
    adopted = json.loads(d["receipt_json"])
    proposal = json.loads(d["request_json"])["decision"]
    readings = decision_readings(conn, rid, d, adopted)
    return {**({"report_presentation":adopted["report_presentation"]} if "report_presentation" in adopted else {}),
            **({"closeout_evidence_record":adopted["closeout_evidence_record"]} if "closeout_evidence_record" in adopted else {}),
            "decision_ref":d["decision_ref"], "task_id":d["task_id"], "thread_id":d["thread_id"],
            "turn_id":d["turn_id"], "rationale":proposal["rationale"], "reason":close["operation"]["reason"],
            "unresolved":close["operation"].get("unresolved", []), "claim_refs":close["operation"].get("claim_refs", []),
            "evidence_refs":adopted.get("evidence_refs", proposal.get("evidence_refs", [])),
            "stop_reason":adopted.get("stop_reason"), "used_endpoints":readings}


def render_decision(conn, rid, cache, ref, text):
    """Use only immutable measurement rows acknowledged and selected by this decision."""
    from . import v621_metrics
    if "{{metric:" not in text:
        return text
    if ref not in cache:
        row = conn.execute("SELECT * FROM v6_decisions WHERE run_id=? AND decision_ref=?", (rid, ref)).fetchone()
        if row is None:
            raise ValueError("Missing adopted decision for the report: "+ref)
        cache[ref] = decision_readings(conn, rid, row, json.loads(row["receipt_json"]))
    measured = [entry["reading"] for entry in cache[ref] if entry["reading"].get("schema") == v621_metrics.SCHEMA]
    return v621_metrics.render_accepted_text(text, measured)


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


def render_close(conn, rid, final, questions):
    ref = final["decision_ref"]
    cache = {ref: final["used_endpoints"]}
    fields = [final["reason"], final["rationale"], *final["unresolved"]]
    questions.update(_gap_questions(conn, rid, ref, fields))
    def display(text):
        rendered = render_decision(conn, rid, cache, ref, text)
        for key, question in questions.items():
            rendered = rendered.replace(key, question)
        return rendered
    return {"reason": display(final["reason"]), "rationale": display(final["rationale"]),
            "unresolved": [display(item) for item in final["unresolved"]]}


def _decisions_after_reading(conn, rid, close, work, cache):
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
        nodes = [dict(n) for n in conn.execute("""SELECT n.node_id,n.job_id,j.capability_id,j.status
                 FROM v6_nodes n LEFT JOIN jobs j ON n.job_id=j.job_id WHERE n.run_id=? AND n.decision_ref=?
                 ORDER BY n.rowid""", (rid, ref))]
        operations = [op["spec"] for op in receipt.get("resolved_ops", [])]
        launched = {n["node_id"] for n in nodes if n["job_id"]}
        objectives = [op.get("question") for op in operations if op.get("node") in launched]
        if not any(objectives):
            objectives = [op.get("question") or op.get("reason") for op in operations]
        actions.append({"decision_ref":ref, "event_id":receipt["event_id"], "scope":row["scope"],
                        "outcome":receipt.get("outcome"), "metric_refs":metrics, "report_events":sorted(reports.get(ref, ())),
                        "report_statuses":reports.get(ref, {}),
                        "operations":operations, "jobs":nodes,
                        "objectives":[render_decision(conn, rid, cache, ref, s) for s in objectives if s],
                        "claim_revisions":receipt.get("claim_revisions", []), "rationale":proposal["rationale"],
                        "rendered_rationale":render_decision(conn, rid, cache, ref, proposal["rationale"])})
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


def _sourced_conclusions(conn, rid, close, final, originals):
    """Attribute only the Lead's selected statements to a read passage or an adopted source judgment."""
    from ..artifacts import ArtifactService
    from ..errors import VersionImmutable
    from . import v62_sources, v6_claims
    from .research_page import _SENTENCE

    def sentences(text):
        return [s.strip() for paragraph in re.split(r"\n\s*\n", text) for s in _SENTENCE.split(paragraph) if s.strip()]

    # Full sentence matches preserve qualifications and negation in the source.
    chosen = {s.rstrip("。."): s for s in sentences(final["rendered"]["reason"])}
    findings = {}

    def record(statement, quote, ref, sha, locator, **binding):
        key = statement.rstrip("。.")
        if key in chosen and key not in findings:
            findings[key] = dict(statement=chosen[key], quote=quote, source_ref=ref, source_sha256=sha, locator=locator, **binding)

    def read_passage(text, start, end, ref, sha, locator):
        # Split the complete original. A page may begin after a qualifier or end before one.
        pos = 0
        for sentence in sentences(text):
            left = text.index(sentence, pos)
            pos = left + len(sentence)
            if start <= left and pos <= end:
                record(sentence, sentence, ref, sha, locator)

    cited = set(final["evidence_refs"])
    for ref in final["claim_refs"]:
        claim = v6_claims.read_revision(conn, rid, ref)
        if claim and claim.get("statement_role") == "reviewed_source":
            cited.update(claim["evidence_refs"])
    direct = set(final["evidence_refs"])
    for ref in sorted(cited):
        try:
            fact = v62_sources.claim_ground(conn, rid, ref, "run", close["closed_event"])
        except VersionImmutable:
            continue  # A withdrawn source cannot attest the conclusion.
        if fact and fact["anchor_status"] == "VERBATIM":
            direct.add(fact["source_ref"])
            if fact.get("verdict") == "SUPPORTED" and fact.get("direction") == "supports":
                # A reviewed interpretation can differ from the words of its source.
                record(fact["claim"], fact["quote"], fact["source_ref"], fact["source_sha256"],
                       fact["segment_id"], review_ref=ref)

    refs = json.dumps(sorted(direct))
    passages = conn.execute("""SELECT s.blob_artifact_ref, s.blob_sha256, s.source_id, g.segment_id, g.text
        FROM source_reads r JOIN sources s USING(source_id) JOIN source_segments g USING(source_id,segment_id,text_sha256)
        JOIN v6_decision_tasks t ON t.task_id=r.task_id AND t.run_id=s.namespace
        WHERE s.namespace=? AND s.status='PARSED' AND s.retraction_status IS NOT 'RETRACTED'
        AND t.scope='run' AND t.goal_version=?
        AND r.delivered_at<=? AND s.blob_artifact_ref IN (SELECT value FROM json_each(?))
        ORDER BY r.rowid""", (rid, close["goal_version"], close["closed_utc"], refs))
    for ref, sha, source_id, segment, text in passages:
        start, end = 0, len(text)
        paragraph, sep, _ = segment.partition(".")
        if sep:
            parts = list(conn.execute("SELECT segment_id,text FROM source_segments WHERE source_id=? "
                                      "AND segment_id GLOB ? ORDER BY ordinal", (source_id, paragraph + ".*")))
            for part_id, part in parts:
                if part_id == segment:
                    break
                start += len(part)
            end = start + len(text)
            text = "".join(part for _, part in parts)
        read_passage(text, start, end, ref, sha, segment)

    # An ordinary text attachment can be read directly, including by byte range.
    pages = conn.execute("""SELECT a.artifact_ref, a.sha256, c.result_json
        FROM p0_root_calls c JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        JOIN p0_roots p USING(thread_id) JOIN v6_decision_tasks t ON t.task_id=p.task_id
        JOIN artifacts a ON a.artifact_ref=json_extract(n.request_json,'$.arguments.ref') AND a.run_id=t.run_id
        WHERE a.run_id=? AND t.scope='run' AND t.goal_version=? AND json_extract(n.request_json,'$.tool')='gx_read_artifact'
        AND a.artifact_ref IN (SELECT value FROM json_each(?))
        AND json_extract(c.result_json,'$.metadata.artifact_ref')=a.artifact_ref
        AND json_extract(c.result_json,'$.sha256')=a.sha256 AND json_type(c.result_json,'$.content')='text'
        AND c.rowid < (SELECT min(rowid) FROM p0_root_calls WHERE thread_id=?
                       AND json_extract(result_json,'$.decision_ref')=?) ORDER BY c.rowid""",
        (rid, close["goal_version"], json.dumps(sorted(set(originals).intersection(cited))), final["thread_id"], final["decision_ref"]))
    for ref, sha, raw in pages:
        body = json.loads(raw)
        text = body["content"]
        start = body["metadata"]["offset"]
        end = start + body["metadata"]["returned_bytes"]
        char_start, char_end = 0, len(text)
        if start or body["truncated"]:
            sealed = ArtifactService(conn).read_bytes(ref, expected_sha256=sha)
            char_start = len(sealed[:start].decode("utf-8", errors="replace"))
            char_end = len(sealed[:end].decode("utf-8", errors="replace"))
            text = sealed.decode("utf-8", errors="replace")
        read_passage(text, char_start, char_end, ref, sha, f"bytes [{start},{end})")
    return [findings[key] for key in chosen if key in findings]


def export(conn, rid, directory, invocation):
    from ..native_release import write_native_bytes
    from .intent import read_item
    from .research_evidence import evidence
    from .research_page import complete_decision, page
    from .research_routes import routes
    conn.execute("SAVEPOINT research_report")
    try:
        close = completed_close(conn, rid)
        final = closing_decision(conn, rid, close)
        goal = read_item(conn, rid, "objective", close["goal_version"])["value"]
        science = evidence(conn, rid, through_event=close["closed_event"])
        work = routes(conn, rid, directory, goal_version=close["goal_version"])
        cache = {final["decision_ref"]: final["used_endpoints"]}
        actions = _decisions_after_reading(conn, rid, close, work, cache)
        texts = [text for item in actions for text in (item["rendered_rationale"], *item["objectives"])]
        questions = _gap_questions(conn, rid, final["decision_ref"], texts)
        final["rendered"] = render_close(conn, rid, final, questions)
        final["gap_questions"] = questions
        rejected = _rejections(conn, rid, close["closed_event"])
    finally:
        conn.execute("RELEASE research_report")
    result = {"schema":"gx.research-result/1", "run_id":rid, "goal":goal, "goal_status":"CLOSED",
              "goal_version":close["goal_version"], "closure":close, "final_decision":final,
              **science, "routes":work, "post_read_actions":actions, "rejected_decisions":rejected, "invocation":invocation}
    if cer := final.get("closeout_evidence_record"):
        result["closeout_evidence_record"] = cer
        if isinstance(cer.get("execution_summary"), dict):
            result["execution_summary"] = cer["execution_summary"]
        if isinstance(cer.get("evidence_support"), dict):
            result["evidence_support"] = cer["evidence_support"]
    from . import research_closeout
    if pi_signature := research_closeout.signoff_status(conn, rid):
        result["pi_signoff"] = pi_signature
    from adapters.scientific import publication_coverage
    coverage = publication_coverage.report(conn, rid)
    if coverage is not None:
        result["publication_coverage"] = coverage
    if preference := final.get("report_presentation"):
        result["presentation"] = preference
    lang_pref = (preference or {}).get("language") if isinstance(preference, dict) else None
    zh = (lang_pref == "zh") if lang_pref else bool(re.search(r"[\u3400-\u9fff]", str(goal or "")))
    if final.get("used_endpoints"):
        from . import v623_endpoint_use
        formal_readings = v623_endpoint_use.build_formal_readings_from_used_endpoints(
            conn, rid, final["used_endpoints"]
        )
        run_metric_details = {}
        run_by_source = {}
        for job in science.get("jobs", ()):
            for out_item in job.get("outputs", ()):
                art = out_item.get("artifact_ref")
                for m in out_item.get("metrics", ()):
                    if isinstance(m, dict) and m.get("metric_ref"):
                        run_metric_details[m["metric_ref"]] = m
                        if art:
                            run_by_source.setdefault(art, set()).add(m["metric_ref"])
        for used_item in final["used_endpoints"]:
            mref = used_item.get("metric_ref")
            src = used_item.get("source_ref")
            if mref and isinstance(used_item.get("reading"), dict):
                run_metric_details.setdefault(mref, used_item["reading"])
                if src:
                    run_by_source.setdefault(src, set()).add(mref)
        formal_audit = v623_endpoint_use.audit_formal_reading_endorsement(
            conn,
            rid,
            texts=[final["rendered"]["reason"], final["rendered"]["rationale"]],
            formal_readings=formal_readings,
            metric_details=run_metric_details,
            by_source=run_by_source,
            extra_artifact_refs=final.get("evidence_refs", ()),
            zh=zh,
        )
        final["formal_readings"] = formal_readings
        result["formal_readings"] = formal_readings
        result["formal_reading_audit"] = formal_audit
    from . import v621_metrics, v621_policy
    if v621_policy.live_science(conn, rid):
        materials = {item["artifact_ref"] for item in science["materials"]}
        cited = set(final["evidence_refs"])
        originals = materials.intersection(cited)
        received = {handoff["report_ref"] for handoff in work["handoffs"]
                    if handoff.get("received_content") and handoff["receiver_scope"] == "run"}
        received.intersection_update(cited)
        for module in work["modules"]:
            receipt = module.get("report") or {}
            if receipt.get("report_ref") in received:
                originals.update(receipt["source_refs"])
        counts = v621_metrics.source_record_counts(conn, rid, originals)
        if counts:
            result["source_record_counts"] = counts
            result["source_inventory_summary"] = " ".join(
                (f"{ref} 含 {count} 条记录。" if zh else f"{ref} contains {count} records.")
                for ref, count in counts.items()
            )
        summary = (result.get("formal_reading_audit") or {}).get("formal_summary")
        final["formal_summary"] = "\n\n".join(filter(None, (summary, result.get("source_inventory_summary"))))
        if not final["formal_summary"]:
            findings = _sourced_conclusions(conn, rid, close, final, materials)
            if findings:
                final["qualitative_findings"] = findings
                final["qualitative_summary"] = "\n\n".join(
                    f"{item['statement']} [{item['source_ref']} · {item['locator']}]" for item in findings)
        final.setdefault("formal_readings", [])
        result.setdefault("formal_readings", [])
    from . import consumption_gate
    corrections = consumption_gate.reported_scope_corrections(conn, rid, close["closed_event"])
    if corrections:
        result["structure_scope_corrections"] = corrections
    from . import enzyme_report_projection
    enzyme_summary = enzyme_report_projection.build_projection(
        conn,
        rid,
        through_event=close["closed_event"],
        draft_reason=final["rendered"]["reason"],
        draft_rationale=final["rendered"]["rationale"],
        zh=zh,
    )
    if enzyme_summary is not None:
        result["enzyme_formal_summary"] = enzyme_summary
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
            conn, rid, through_event=close["closed_event"]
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
        result["molecule_adjudications"] = list(ev_table.get("molecule_adjudications") or ())
        result["promotable_candidates"] = list((ev_table.get("summary_facts") or {}).get("promotable_candidates") or ())
        if grounded.get("non_molecular_native_preserved") and "formal_summary" in final:
            headline = final["formal_summary"] or final.get("qualitative_summary", "")
            grounded.update(summary=headline, core_conclusion=headline,
                            hypotheses_and_next_steps="\n\n".join(dict.fromkeys(
                                t for t in (final["rendered"]["reason"], final["rendered"]["rationale"]) if t)))
        result["grounded_presentation"] = grounded
    elif headline := final.get("qualitative_summary"):
        result["grounded_presentation"] = {"schema": "gx.grounded_presentation/1",
            "summary": headline, "core_conclusion": headline, "grounded_from_evidence_table": False}
    if "formal_summary" in final:
        grounded = result.get("grounded_presentation") or {}
        summaries = (grounded.get("summary") if grounded.get("grounded_from_evidence_table") else None,
                     (enzyme_summary or {}).get("grounded_summary"), final["formal_summary"])
        final["formal_summary"] = "\n\n".join(dict.fromkeys(text for text in summaries if text))
    predecessor = conn.execute("SELECT json_extract(inputs_json,'$.inputs.p0_spec.predecessor') "
                               "FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
    if predecessor:
        prior = json.loads(predecessor)
        result["prior_study"] = {k:prior[k] for k in (
            "parent_run_id", "parent_decision_ref", "parent_goal_version", "request_message_id", "selected_materials")}
    out = directory/"research"/rid
    out.mkdir(parents=True, exist_ok=True)
    files = {"REPORT.md": page(result), "DECISION.md": complete_decision(result), "result.json": json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False)+"\n"}
    readers = []
    for row in conn.execute("""SELECT c.value FROM events e, json_each(e.payload_json,'$.clauses') c
            WHERE e.run_id=? AND e.event_id>? AND e.kind='pi.message.routed'
            AND json_extract(c.value,'$.decision_ref')=? AND json_type(c.value,'$.reader')='object'
            ORDER BY e.event_id,c.key""", (rid, close["closed_event"], final["decision_ref"])):
        clause = json.loads(row[0])
        name = "READER." + clause["report_language"] + "." + clause["clause_id"] + ".md"
        translation = clause["reader"]
        zh = clause["report_language"] == "zh"
        lines = ["# 结题决定译读本" if zh else "# Translated closing decision", "",
                 translation["reason"], "", translation["rationale"], "",
                 *("- " + item for item in translation["unresolved"]), "",
                 f"{final['decision_ref']} · " + ("[封存原报告](REPORT.md) · [原件与决定](result.json)" if zh else
                                                   "[Sealed report](REPORT.md) · [Evidence and decision](result.json)")]
        if final["evidence_refs"]:
            lines.extend(["", "原件与产物引用" if zh else "Evidence references", "",
                          *("- " + ref for ref in final["evidence_refs"])])
        files[name] = "\n".join(lines) + "\n"
        readers.append({"file": str(out/name), "source_message_id": clause["source_message_id"],
                        "language": clause["report_language"], "decision_ref": final["decision_ref"]})
    for name, data in files.items():
        target = out/name
        encoded = data.encode()
        if not target.is_file() or target.read_bytes() != encoded:
            write_native_bytes(target, encoded)
    return {**({"readers": readers} if readers else {}), "report":str(out/"REPORT.md"), "decision":str(out/"DECISION.md"), "result":str(out/"result.json"), "invocation":invocation}
