"""Checkpoint the Lead's own key evidence choices separately from closing, publishing and PI signing."""
import json

from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied
from ..persistence import store
from . import harness_policy, intent
from .research_questions import Questions, goal_question_id


LINK = "gx_link_core_material"
LINKED = "research.close.material_linked"
PROMPT = "research.close.material_prompt"
SIGNED = "research.close.pi_signed"
REMINDERS = {"core_evidence_available", "pi_commitments_available"}
TEXT = {"type": "string", "minLength": 1}


def extend_decision(schema):
    fields = schema["properties"]
    if "stop_reason" in fields:
        fields["stop_reason"]["description"] = ("For a close caused by insufficient evidence use INSUFFICIENT_DATA, "
            "or UNREAD_EVIDENCE for delivered measurements left unread. Use SCIENTIFIC_COMPLETION when the "
            "scientific question is resolved, including a refuted premise.")
    variant = next(op for op in fields["ops"]["items"]["oneOf"]
                   if op["properties"]["op"]["const"] == "close_run")
    variant["properties"]["core_question"] = dict(TEXT, description=
        "On an insufficient-data close, identify the core question of the nominated records. Defaults to goal.")
    return schema


def validate_terms(terms, files):
    fields = {"signoff", "signer", "core_materials"}
    if not isinstance(terms, dict) or terms.keys() - fields:
        raise SchemaInvalid("closing_terms accepts core_materials, signoff and an optional signer")
    if "signoff" in terms and not _text(terms["signoff"]):
        raise SchemaInvalid("The formal PI signoff agreement needs its exact terms")
    if "signer" in terms and (not _text(terms["signer"]) or "signoff" not in terms):
        raise SchemaInvalid("A named signer requires a PI signoff agreement")
    items = terms.get("core_materials", [])
    roles = {entry.get("role") for entry in files}
    if not isinstance(items, list) or any(
            not isinstance(item, dict) or item.keys() - {"question", "role", "segment_id"}
            or not _text(item.get("role")) or item["role"] not in roles
            or not all(_text(v) for v in item.values()) for item in items):
        raise SchemaInvalid("Each PI core material requires an admitted role and optional question and segment_id")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _inputs(conn, rid):
    return json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])


def _events(conn, rid, kind, *, through_event=None):
    if through_event is not None:
        return conn.execute(
            "SELECT event_id,payload_json FROM events WHERE run_id=? AND kind=? AND event_id<=? ORDER BY event_id",
            (rid, kind, through_event),
        )
    return conn.execute("SELECT event_id,payload_json FROM events WHERE run_id=? AND kind=? ORDER BY event_id",
                        (rid, kind))


def prepare_nomination(conn, task, args):
    """Visibility of a nomination at use is checked again on the deciding Lead's frozen brief."""
    rid, scope = task["run_id"], task["scope"]
    ref = args["ref"]
    module = conn.execute("SELECT scope FROM v62_modules WHERE run_id=? AND module_instance_id=? AND goal_version=?",
                          (rid, ref, task["goal_version"])).fetchone()
    if module:
        if scope not in ("run", module[0]) or set(args) & {"candidate_id", "segment_id", "fetch_job"}:
            raise ScopeDenied("Select a commissioned report within the assigned scope")
    elif ref not in json.loads(task["visible_refs_json"]):
        raise ScopeDenied("Key material must be visible in the nominating task")
    if any(not _text(value) for value in args.values()):
        raise SchemaInvalid("Identify the material and its relevance with nonempty text")
    if "candidate_id" in args:
        from ..artifacts import ArtifactService
        from adapters.scientific.publication_coverage import SCHOLARLY_CANDIDATE_SCHEMAS, _aliases
        source = conn.execute("SELECT kind FROM artifacts WHERE artifact_ref=? AND run_id=? AND published=1",
                              (ref, rid)).fetchone()
        if not source or source[0] != "scholarly_candidates":
            raise SchemaInvalid("A candidate ID requires a published candidate list")
        doc = ArtifactService(conn).read_json(ref)
        if not isinstance(doc, dict) or doc.get("schema") not in SCHOLARLY_CANDIDATE_SCHEMAS:
            raise SchemaInvalid("Select a typed scholarly candidate publication")
        _match_fields = ("doi", "pmcid", "pmid", "arxiv_id", "biorxiv_doi", "medrxiv_doi", "record_key")
        try:
            paper = next((p for p in doc["candidates"] if any(v == args["candidate_id"].casefold()
                         for field, v in _aliases(p) if field in _match_fields)
                         or (isinstance(p.get("record_key"), str) and p["record_key"].casefold() == args["candidate_id"].casefold())), None)
        except (KeyError, AttributeError, TypeError) as error:
            raise SchemaInvalid("Invalid publication identifiers in the candidate artifact") from error
        if not paper:
            raise SchemaInvalid("The supplied publication identifier is absent from this candidate list")
    else:
        paper = None
    question = args.get("question", "goal")
    payload = {**args, "question":question, "scope":scope, "goal_version":task["goal_version"]}
    if harness_policy.current(conn, rid):
        brief = _frozen(conn, task)
        index, _ = _materials_for(conn, task, brief, set(json.loads(task["visible_refs_json"])))
        qid = index.lookup(question, create_for=scope)
        payload.update(question=index.labels[qid] if question == qid else question, question_id=qid)
        if not paper and not module:
            from . import research_report_facts
            if record := research_report_facts.query_record_for_ref(conn, rid, ref):
                payload["query_record"] = record
    if paper:
        _match_fields = ("doi", "pmcid", "pmid", "arxiv_id", "biorxiv_doi", "medrxiv_doi", "record_key")
        payload["upstream_claims_fetchable"] = bool(
            paper.get("fetchable_pmcids") or paper.get("fulltext_availability") in ("open_jats", "open_pdf")
        )
        payload["identifiers"] = sorted({v for field, v in _aliases(paper) if field in _match_fields})
    if "fetch_job" in args and (not paper or args["fetch_job"] not in {
            job for job, status in _fetch_jobs(conn, rid, ref, payload["identifiers"])}):
        raise ScopeDenied("A fetch Job must be bound to this exact candidate and list")
    return payload


def nominate(conn, task, actor, payload):
    rid, ref = task["run_id"], payload["ref"]
    if (payload["goal_version"],payload["scope"]) != (task["goal_version"],task["scope"]):
        raise ScopeDenied("The task changed during nomination")
    key = ids.sha256_of_obj(payload)
    recorded = conn.execute("SELECT event_id FROM events WHERE run_id=? AND kind=? AND subject_id=? LIMIT 1",
                            (rid, LINKED, key)).fetchone()
    answer = {key:payload[key] for key in ("question", "ref")}
    if "question_id" in payload:
        answer.update(material_id="core_" + key, question_id=payload["question_id"], goal_version=payload["goal_version"])
    if recorded:
        return dict(answer, event_id=recorded[0])
    eid = store.append_event(conn, run_id=rid, kind=LINKED, actor=actor, subject_kind="core_material",
                             subject_id=key, payload=payload)
    return dict(answer, event_id=eid)


def _fetch_jobs(conn, rid, candidates_ref, identifiers):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_execution_manifests'").fetchone():
        return ()
    return conn.execute("""SELECT j.job_id,j.status FROM p0_execution_manifests m JOIN jobs j USING(job_id)
        WHERE j.run_id=? AND json_valid(m.admission_json)
          AND EXISTS (SELECT 1 FROM json_each(
            CASE WHEN json_valid(m.admission_json) AND json_type(m.admission_json,'$.output_declarations')='array'
                 THEN m.admission_json ELSE '{"output_declarations":[]}' END, '$.output_declarations') o
            WHERE o.type='object' AND json_type(CASE WHEN o.type='object' THEN o.value ELSE '{}' END,'$.acquired_material')='object')
          AND EXISTS (SELECT 1 FROM json_each(
            CASE WHEN json_valid(m.admission_json) AND json_type(m.admission_json,'$.inputs')='array'
                 THEN m.admission_json ELSE '{"inputs":[]}' END, '$.inputs') i
            WHERE i.type='object' AND json_extract(CASE WHEN i.type='object' THEN i.value ELSE '{}' END,'$.artifact_ref')=?)
          AND EXISTS (SELECT 1 FROM json_each(
            CASE WHEN json_valid(m.admission_json) AND json_type(m.admission_json,'$.parameters')='object'
                 THEN m.admission_json ELSE '{"parameters":{}}' END, '$.parameters') p
            WHERE p.type='text' AND lower(p.value) IN (SELECT value FROM json_each(?)))""",
                        (rid, candidates_ref, json.dumps(identifiers)))


def _pi_materials(rid, files, terms):
    for entry in terms.get("core_materials", ()):
        for file in files:
            if file.get("role") == entry["role"]:
                item = {"question": "goal", **entry, "ref": file["artifact_ref"], "linked_by": "PI"}
                yield {**item, "material_id": "core_" + ids.sha256_of_obj([rid, item])}


def _withdrawals(conn, rid):
    return [item["value"] for item in intent.active_items(conn, rid, "goal_withdrawal").values()]


def validate_withdrawals(conn, rid, edits):
    """Resolve each operator withdrawal to an actual declaration in this Run."""
    changes = [edit["new_value"] for edit in edits
               if edit["item_type"] == "goal_withdrawal" and edit["new_value"] is not None]
    if not changes:
        return
    inputs = _inputs(conn, rid)
    terms = inputs["inputs"]["p0_spec"].get("closing_terms", {})
    materials = {m["material_id"] for m in _pi_materials(rid, inputs["files"], terms)}
    materials.update("core_" + row[0] for row in conn.execute(
        "SELECT subject_id FROM events WHERE run_id=? AND kind=?", (rid, LINKED)))
    for change in changes:
        if "material_id" in change:
            if change["material_id"] not in materials:
                raise SchemaInvalid("Select a core material_id from this Run.")
        else:
            current = conn.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0]
            if not _opening_version(conn, rid, current) <= change["goal_version"] <= current:
                raise SchemaInvalid("Select a PI objective revision from this Run.")
            text = intent.read_item(conn, rid, "objective", change["goal_version"])["value"]
            quote = change["quote"]
            if quote not in text or text.find(quote) != text.rfind(quote):
                raise SchemaInvalid("Quote one unique passage of the specified PI objective.")


def _opening_version(conn, rid, version):
    if version == 1:
        return 1
    # Intent versions may have been inherited from the workspace at admission.
    first = conn.execute("""SELECT json_extract(i.value,'$.version') FROM events e,
        json_each(e.payload_json,'$.items') i WHERE e.run_id=? AND e.kind='v6.intent.changed'
        AND json_extract(i.value,'$.item_id')='objective' ORDER BY e.event_id LIMIT 1""", (rid,)).fetchone()
    return first[0] - 1 if first else version


def _remaining_text(text, quotes):
    """Remove the union of withdrawn passages while preserving the original wording between them."""
    cursor = 0
    remaining = []
    for start, end in sorted((text.index(q), text.index(q) + len(q)) for q in quotes):
        if start > cursor:
            remaining.append(text[cursor:start])
        cursor = max(cursor, end)
    remaining.append(text[cursor:])
    return " […] ".join(piece for piece in remaining if piece.strip())


def _prior_instructions(conn, brief, opening_version, withdrawals):
    """Keep verbatim PI instructions for the Lead; GX does not infer thresholds from numbers in prose."""
    rid, version = brief["run_id"], brief["goal_version"]
    if version <= 1:
        return []
    rows = conn.execute("""SELECT version,value_json FROM p0_intent_versions WHERE run_id=?
        AND item_id='objective' AND version>=? AND version<? ORDER BY version""", (rid, opening_version, version))
    history = []
    for number, value in rows:
        words = json.loads(value)
        revoked = [w["quote"] for w in withdrawals if w.get("goal_version") == number]
        if retained := _remaining_text(words, revoked):
            history.append({"goal_version": number, "text": retained})
    return history


def _designated(conn, rid, version, visible, files, terms, *, through=None, viewer="run", questions=None,
                origin=None, withdrawn=()):
    carry = origin is not None
    if version == 1 or carry:
        for item in _pi_materials(rid, files, terms):
            if item["ref"] not in visible or item["material_id"] in withdrawn:
                continue
            if carry and item["question"].strip() in ("goal", origin.brief["goal"].strip()):
                item.update(question="goal", question_id=questions.root)
            elif carry:
                # A PI subquestion authored at admission cannot acquire a newly
                # commissioned route solely because their display text coincides.
                item = origin.designate(item)
            if carry and origin.brief["goal_version"] < version:
                item["origin_goal_version"] = origin.brief["goal_version"]
            if not carry:
                item.pop("material_id")
            yield item
    for row in conn.execute("SELECT event_id,subject_id,payload_json FROM events WHERE run_id=? AND kind=? "
                            "ORDER BY event_id", (rid, LINKED)):
        if through is not None and row["event_id"] > through:
            break
        item = json.loads(row["payload_json"])
        linked_version = item["goal_version"]
        if linked_version > version or (linked_version != version and not carry):
            continue
        if carry:
            item["material_id"] = "core_" + row["subject_id"]
            if item["material_id"] in withdrawn:
                continue
            if linked_version != version:
                item["origin_goal_version"] = linked_version
                if item.get("question_id") == goal_question_id(rid, linked_version):
                    item.update(question="goal", question_id=questions.root)
        if viewer != "run" and item["scope"] != viewer:
            if (item["scope"] != "run" or item["ref"] not in visible or questions is None
                    or item.get("question_id") not in questions.labels):
                continue
            # The parent explicitly granted this original. Project the shared
            # relationship, without disclosing the parent's private notes or Job.
            item = {k:v for k,v in item.items() if k not in ("reason", "fetch_job")}
            item["question"] = questions.labels[item["question_id"]]
        if item["scope"] not in ("run", viewer):
            own = conn.execute("""SELECT r.report_ref FROM v62_modules m JOIN v62_module_reports r
                USING(run_id,module_instance_id) WHERE m.run_id=? AND m.scope=?""", (rid,item["scope"])).fetchone()
            if not own or own[0] not in visible:
                continue
        if item["ref"] not in visible:
            if viewer != "run":
                continue
            released = conn.execute("SELECT report_ref FROM v62_module_reports WHERE run_id=? AND module_instance_id=?",
                                    (rid,item["ref"])).fetchone()
            if not released or released[0] not in visible:
                continue
            item["ref"] = released[0]
        yield {**item, "linked_by":item["scope"]}


def _frozen(conn, task):
    row = conn.execute("SELECT snapshot_json FROM research_contexts WHERE context_ref=?", (task["context_ref"],)).fetchone()
    return json.loads(row[0])


def _collect(conn, brief, visible, files, grant, *, origin=None, withdrawals=(), through=None):
    index = Questions(brief)
    rid, version = brief["run_id"], brief["goal_version"]
    withdrawn = {w["material_id"] for w in withdrawals if "material_id" in w}
    designated = _designated(conn, rid, version, visible, files, grant.get("closing_terms", {}),
                             through=through, viewer=brief["scope"], questions=index, origin=origin,
                             withdrawn=withdrawn)
    items = []
    for item in designated:
        if "origin_goal_version" in item:
            outstanding = _state(conn, brief, item, visible, as_of_seq=through)
            if not outstanding:
                continue
            item["_outstanding"] = outstanding
        items.append(index.designate(item))
    for join in brief.get("research_joins", ()):
        qid = index.joins[join["key"]]
        for port in (join.get("outcome") or {}).get("ports", ()):
            ref = port.get("counted_artifact_ref")
            if port["required"] and ref in visible:
                items.append({"ref":ref, "question":index.labels[qid], "question_id":qid, "goal_version":version,
                              "linked_by":"join:" + join["key"], "reason":port["slot"]})
    return index, items


def _pi_scope(conn, brief, grant):
    if brief.get("harness_policy") != harness_policy.VERSION:
        return None, ()
    rid = brief["run_id"]
    origin = Questions({"run_id": rid, "goal_version": _opening_version(conn, rid, brief["goal_version"]),
                        "goal": grant["objective"]})
    return origin, _withdrawals(conn, rid)


def _materials_for(conn, task, brief, visible):
    inputs = _inputs(conn, task["run_id"])
    grant = inputs["inputs"]["p0_spec"]
    origin, withdrawals = _pi_scope(conn, brief, grant)
    return _collect(conn, brief, visible, inputs["files"], grant, origin=origin, withdrawals=withdrawals)


def owned_materials(conn, task, visible):
    return _materials_for(conn, task, _frozen(conn, task), visible)[1]


def attach(conn, brief, files, grant, cursor):
    terms = grant.get("closing_terms", {})
    visible = set(brief["evidence_refs"])
    if brief.get("harness_policy") != harness_policy.VERSION:
        items = _designated(conn, brief["run_id"], brief["goal_version"], visible, files, terms, through=cursor)
        core = [{k:item[k] for k in ("question","ref","role","reason","segment_id","candidate_id") if k in item}
                for item in items]
        if core:
            brief["core_materials"] = core
        return
    origin, withdrawals = _pi_scope(conn, brief, grant)
    index, items = _collect(conn, brief, visible, files, grant, origin=origin, withdrawals=withdrawals, through=cursor)
    current_withdrawals = [w["quote"] for w in withdrawals if w.get("goal_version") == brief["goal_version"]]
    if current_withdrawals:
        brief["withdrawn_goal_passages"] = current_withdrawals
    if history := _prior_instructions(conn, brief, origin.brief["goal_version"], withdrawals):
        brief["prior_pi_objectives"] = history
    if commitments := intent.active_items(conn, brief["run_id"], "quantitative_commitment"):
        brief["quantitative_commitments"] = [
            {"item_id": key, "version": item["version"], "text": item["value"]}
            for key, item in commitments.items()]
    for join in brief.get("research_joins", ()):
        join["question_id"] = index.joins[join["key"]]
    for item in items:
        state = item.get("_outstanding") or _material_state(conn, brief, item, visible, as_of_seq=cursor)
        item["state"] = state[0] if state else "inspected"
    if items:
        brief["core_materials"] = [{k:item[k] for k in (
            "question","question_id","goal_version","origin_goal_version","material_id","ref","role","reason","linked_by","segment_id","candidate_id","state","query_record")
            if k in item} for item in items]


def _reads(conn, rid, scope, ref, segment, visible, *, as_of_seq=None):
    """Inspect the delivered ranges for this exact original at the decision cursor."""
    from . import evidence_delivery, v62_sources
    cursor = v62_sources.head_seq(conn) if as_of_seq is None else as_of_seq
    recipient = "LEAD" if scope == "run" else scope
    return evidence_delivery.original_inspected(conn, rid, cursor, recipient, ref, segment)


def _state(conn, task, item, visible, *, as_of_seq=None):
    """Return only the outstanding material state for the one-time closeout reminder."""
    state = _material_state(conn, task, item, visible, as_of_seq=as_of_seq)
    if state and state[0] not in ("inspected", "delegated_summary_received"):
        return state


def _material_state(conn, task, item, visible, *, as_of_seq=None):
    from . import evidence_delivery, v62_sources
    rid, ref = task["run_id"], item["ref"]
    cursor = v62_sources.head_seq(conn) if as_of_seq is None else as_of_seq
    recipient = "LEAD" if task["scope"] == "run" else task["scope"]
    def review(source):
        return evidence_delivery.material_review(conn, rid, cursor, recipient, source, item.get("segment_id"))
    if item.get("identifiers"):
        if ref not in visible:
            return None
        aliases = set(item["identifiers"])
        acquired = []
        for r in conn.execute("SELECT blob_artifact_ref,provenance_json FROM sources WHERE namespace=?", (rid,)):
            if r[0] in visible:
                provenance = json.loads(r[1])
                original_ids = set(provenance.get("parsing", {}).get("publication_identifiers", []))
                if provenance.get("source_identity_status") == "matched_accession":
                    original_ids.add(provenance.get("external_source", {}).get("accession", ""))
                if aliases.intersection(str(x).casefold() for x in original_ids):
                    if status := review(r[0]):
                        return status, r[0]
                    acquired.append(r[0])
        if acquired:
            return ("acquired_unread", acquired[0])
        jobs = list(_fetch_jobs(conn, rid, ref, item["identifiers"]))
        if jobs and all(status in ("FAILED", "CANCELLED", "TIMED_OUT") for _,status in jobs):
            return ("fetch_failed",ref)
        return ("upstream_claims_fetchable" if item.get("upstream_claims_fetchable") else "candidate_listed",ref)
    if not ref or ref not in visible:
        return None
    record = item.get("query_record")
    if record and (record.get("status") == "unavailable" or any(
            window.get("error") or window.get("status") in ("unavailable", "timeout", "failed")
            or window.get("has_more") or (window.get("has_more") is None and window.get("next_cursor"))
            for window in record.get("sources", []))):
        return ("query_incomplete", ref)
    if status := review(ref):
        return status, ref
    is_report = conn.execute("SELECT 1 FROM v62_module_reports WHERE run_id=? AND report_ref=?",
                                        (rid,ref)).fetchone()
    return ("report_delivered_unread" if is_report else "acquired_unread",ref)


def observed_prompt(conn, rid):
    return next(_events(conn, rid, PROMPT), None) is not None


def _advice(payload, event_id):
    materials = payload["materials"]
    commitments = payload.get("quantitative_commitments", [])
    if commitments:
        return {**payload, "outcome": "core_evidence_available" if materials else "pi_commitments_available",
                "materials": materials[:6], "material_count": len(materials), "event_id": event_id,
                "quantitative_commitments": commitments[:6], "commitment_count": len(commitments),
                "next": "Review the missing count and its evidence. Choose further work, or close with the scientific reason and remaining limitations."}
    return {**payload, "outcome":"core_evidence_available", "materials":materials[:6],
            "material_count":len(materials), "event_id":event_id,
            "next":"Inspect a relevant original, use equivalent evidence, or submit your closing decision with the remaining limitation."}


def maybe_prompt(conn, task, decision, *, already_observed=None, quantity_progress=None):
    """Return and persist a non-terminal native answer in the current decision receipt transaction."""
    evidence_stop = decision.get("stop_reason") in ("INSUFFICIENT_DATA", "UNREAD_EVIDENCE")
    if not evidence_stop and quantity_progress is None:
        return None
    rid = task["run_id"]
    existing = next(_events(conn, rid, PROMPT), None)
    if existing:
        if already_observed is False:
            # An overlapping proposal was prepared before this callback committed.
            # Return the same fact so a concurrent retry cannot close over unseen advice.
            return _advice(json.loads(existing["payload_json"]), existing["event_id"])
        return None
    brief = _frozen(conn, task)
    from . import pi_quantities
    commitments = pi_quantities.actionable(conn, task, quantity_progress) if "pi_quantity_scope" in brief else []
    if not evidence_stop and not commitments:
        return None
    question = decision["ops"][0].get("core_question", "goal")
    visible = set(json.loads(task["visible_refs_json"]))
    items = {}
    index, nominations = _materials_for(conn, task, brief, visible)
    current = harness_policy.current(conn, rid)
    qid = index.lookup(question) if current else None
    for item in nominations:
        if current and item["question_id"] != qid:
            continue
        if not current and item["question"] != question and not (
                question == "goal" and item["linked_by"].startswith("join:") and item["question"] == index.brief["goal"]):
            continue
        if result := item.get("_outstanding") or _state(conn, task, item, visible):
            state, ref = result
            identity = (ref, item.get("segment_id"), item.get("candidate_id"))
            items[identity] = {"ref":ref, "state":state, "linked_by":item["linked_by"],
                               **{k:item[k] for k in ("material_id","reason","segment_id","candidate_id","fetch_job","query_record") if k in item}}
    if "pi_quantity_scope" not in brief:
        commitments = brief.get("quantitative_commitments", []) if current and qid == index.root else []
    if not items and not commitments:
        return None
    rank = {"report_delivered_unread":0, "acquired_unread":1, "fetch_failed":2, "query_incomplete":2,
            "upstream_claims_fetchable":3, "candidate_listed":4}
    materials = sorted(items.values(), key=lambda it: (rank[it["state"]], it["ref"]))
    identity = {"question":question}
    if current:
        identity.update(question_id=qid, goal_version=task["goal_version"])
    if commitments:
        identity["quantitative_commitments"] = commitments
    eid = store.append_event(conn, run_id=rid, kind=PROMPT, actor="gx", subject_kind="run", subject_id=rid,
                             payload={**identity, "materials": materials})
    return _advice({**identity, "materials":materials}, eid)


def signoff(conn, rid, decision_ref, principal):
    from .research_report import completed_close
    agreement = _inputs(conn,rid)["inputs"]["p0_spec"].get("closing_terms", {})
    terms = agreement.get("signoff")
    if agreement.get("signer",principal) != principal:
        raise ScopeDenied("The local operator is not the signer named in the PI agreement")
    if not terms:
        raise SchemaInvalid("The PI did not request a formal signoff for this Goal")
    goal = conn.execute("SELECT status,stop_decision_ref FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
    if not goal or goal["status"] != "CLOSED" or goal["stop_decision_ref"] != decision_ref:
        raise ScopeDenied("Signoff requires the exact formally closed decision reference")
    existing = next(_events(conn, rid, SIGNED), None)
    if existing:
        return json.loads(existing["payload_json"])
    closure = completed_close(conn,rid)
    payload = {"status":"SIGNED", "agreement":terms, "decision_ref":decision_ref,
               "signer":principal, "closed_event":closure["closed_event"]}
    store.append_event(conn,run_id=rid,kind=SIGNED,actor=principal,subject_kind="decision",
                       subject_id=decision_ref,payload=payload)
    return payload


def signoff_status(conn, rid, *, as_of_seq=None):
    saved = conn.execute("SELECT json_extract(inputs_json,'$.inputs.p0_spec.closing_terms') FROM runs WHERE run_id=?",
                         (rid,)).fetchone()[0]
    terms = json.loads(saved) if saved else {}
    agreement = terms.get("signoff")
    if not agreement:
        return None
    row = next(_events(conn, rid, SIGNED, through_event=as_of_seq), None)
    return json.loads(row["payload_json"]) if row else {"status":"AWAITING_PI", "agreement":agreement,
        **({"signer":terms["signer"]} if "signer" in terms else {})}
