"""Scoped Lead claims. A native call stages one reading; decision adoption publishes it.

The existing hypothesis revision is the immutable scientific record. Its source
identities and selection criteria survive a later reinterpretation of the same bytes.
"""
from __future__ import annotations

import json
import re

from .. import contracts
from ..artifacts.service import ArtifactService, document_origin
from ..domain import clock, ids
from ..errors import IdempotencyConflict, SchemaInvalid, ScopeDenied, StaleRevision
from ..persistence import store
from . import claim_feedback, manifest, v62_maturity, v621_policy
from .claim_feedback import explain


SCHEMA = 'gx.v6.claim.1'
DRAFT_KIND = 'v6_claim_proposal'
MATERIAL_SCOPE = '{{material_scope}}'

def tool_spec():
    return contracts.native_goal_tool_spec("gx_stage_claim")


LEVELS = tuple(tool_spec()["inputSchema"]["properties"]["level"]["enum"])
REQUIRED = tuple(tool_spec()["inputSchema"]["required"])


EVIDENCE_CHECK = {
    "description": (
        "Optional factual grade (every *_ref must also be in evidence_refs). "
        "body_method_checked: source_ref+receipt_id; "
        "model_executed: source_ref only (requires a qualifying SCIENTIFIC_MODEL prediction, not SCIENTIFIC_TOOL); "
        "model_evaluation_checked: source_ref+evaluation_ref+reference_ref (requires SCIENTIFIC_MODEL). "
        "Direction is graded separately."
    ),
    "type": "object",
    "additionalProperties": False,
    "required": ["grade", "source_ref"],
    "properties": {
        "grade": {"enum": ["body_method_checked", "model_executed", "model_evaluation_checked"]},
        **{key: {"type": "string", "minLength": 1} for key in ("source_ref", "receipt_id", "evaluation_ref", "reference_ref")},
    },
}


def evidence_check_spec(current=False):
    if not current:
        return EVIDENCE_CHECK
    fields = EVIDENCE_CHECK["properties"]
    return {**EVIDENCE_CHECK, "description": EVIDENCE_CHECK["description"] +
            " delivery_completed: source_ref+module_instance_id (+optional output_ref) for module report outputs. "
            "Predictions/evals need their own Job grade.",
            "properties": {**fields, "grade":{"enum":[*fields["grade"]["enum"], "delivery_completed"]},
                           "module_instance_id":fields["source_ref"], "output_ref":fields["source_ref"]}}


def _method_passage(conn, row, receipt):
    location = row["label"].partition(" characters [")[0].split("/")
    if not set(location).intersection(("p", "td", "th")):
        return False
    section = "/".join(location[:2]) if len(location) > 2 else ""
    headings = conn.execute("SELECT text FROM source_segments WHERE source_id=? AND label=?",
                            (row["source_id"], section + "/title"))
    names = [location[1], *(text for (text,) in headings)]
    if any(re.search(r"\b(?:methods?|methodology|experimental procedures)\b|實驗方法|实验方法|材料[和及與与]方法",
                     name, re.IGNORECASE) for name in names):
        return True
    return bool(conn.execute("""SELECT 1 FROM evidence WHERE source_id=? AND anchored_segment_id=?
        AND receipt_id=? AND anchor_status='VERBATIM' AND claim_grain='METHOD_DETAIL'""",
                             (row["source_id"],row["segment_id"],receipt)).fetchone())


def evidence_grade(conn, task, claim, *, binding=None):
    from .. import schema
    from . import harness_policy, v62_outputs

    check = claim["evidence_check"]
    errors = schema.validate(check, evidence_check_spec(harness_policy.current(conn, task["run_id"])))
    if errors:
        raise SchemaInvalid("Invalid evidence check: " + ", ".join(errors))
    label, ref = check["grade"], check["source_ref"]
    required = {
        "body_method_checked": {"receipt_id"}, "model_executed": set(),
        "model_evaluation_checked": {"evaluation_ref", "reference_ref"},
        "delivery_completed": {"module_instance_id"} | ({"output_ref"} if "output_ref" in check else set()),
    }[label]
    if set(check) != {"grade", "source_ref"} | required:
        raise SchemaInvalid(f"{label} requires exactly {sorted(required)} in addition to its source_ref")
    refs = {value for field, value in check.items() if field.endswith("_ref")}
    if not refs.issubset(claim["evidence_refs"]):
        raise SchemaInvalid("Cite each original named in the evidence grade")
    rid = task["run_id"]
    if label == "delivery_completed":
        from . import research_report_facts
        return research_report_facts.completed_delivery(conn, task, check, refs=claim["evidence_refs"])
    if label == "body_method_checked":
        b = binding or dict(task)
        ident = {"run_id": rid, "scope": task["scope"], "task_id": b.get("task_id") or dict(task).get("task_id"),
                 "lease_id": b.get("lease_id"), "thread_id": b.get("thread_id") or b.get("principal")}
        cited_reports = claim["evidence_refs"] if task["scope"] == "run" and harness_policy.current(conn, rid) else []
        row = conn.execute("""SELECT s.blob_sha256,r.segment_id,r.text_sha256,seg.label,s.source_id,t.scope AS reader_scope
            FROM source_reads r JOIN sources s USING(source_id)
            JOIN source_segments seg ON seg.source_id=s.source_id AND seg.segment_id=r.segment_id
              AND seg.text_sha256=r.text_sha256 AND seg.kind='body'
            JOIN v6_decision_tasks t ON t.task_id=r.task_id AND t.run_id=s.namespace
            WHERE ((t.scope=? AND r.task_id=? AND r.lease_id=? AND r.principal=?) OR EXISTS (SELECT 1 FROM v62_module_reports mr
            JOIN v62_modules m USING(run_id,module_instance_id)
            WHERE mr.run_id=t.run_id AND m.scope=t.scope AND mr.report_ref IN (SELECT value FROM json_each(?))
              AND json_extract(mr.receipt_json,'$.author.kind')='MODULE'
              AND EXISTS (SELECT 1 FROM json_each(mr.receipt_json,'$.source_refs') refs WHERE refs.value=s.blob_artifact_ref)))
              AND r.receipt_id=? AND s.namespace=? AND s.blob_artifact_ref=? AND s.text_coverage='FULL_TEXT' AND s.status='PARSED'""",
                           (task["scope"], ident["task_id"], ident["lease_id"], ident["thread_id"], json.dumps(cited_reports), check["receipt_id"], rid, ref)).fetchone()
        from .v62_sources import EvidenceQuery, _receipt
        direct_ok = bool(row and row["reader_scope"] == task["scope"] and _receipt(conn, row, row["segment_id"], check["receipt_id"], ident, required=False))
        if (not (direct_ok or (row and row["reader_scope"] != task["scope"])) or not _method_passage(conn, row, check["receipt_id"])
                or EvidenceQuery.current(conn, rid, task["scope"]).source(ref).status != "ELIGIBLE"):
            raise SchemaInvalid("Body-method grade requires a delivered body passage in a method section "
                                "or its exact anchored method-detail extraction",
                                details={"field":"evidence_check.receipt_id"})
        author = {"reader_scope":row["reader_scope"]} if row["reader_scope"] != task["scope"] else {}
        return {**check, **author, "source_sha256":row["blob_sha256"], "segment_id":row["segment_id"],
                "text_sha256":row["text_sha256"], "locator":row["label"]}
    def classify(artifact):
        return v62_outputs.classify(conn, rid, artifact, scope=task["scope"], through_event=task["event_cursor"])
    prediction = classify(ref)
    if prediction["record_kind"] != "job_output" or prediction["nature"] != "model_prediction":
        raise SchemaInvalid("Model grade requires a real completed prediction Job in this study",
                            details={"field":"evidence_check.source_ref"})
    capability = prediction["capability"]
    if not conn.execute("""SELECT 1 FROM capabilities WHERE capability_id=? AND version=?
            AND manifest_sha256=? AND kind='SCIENTIFIC_MODEL'""",
            (capability["id"], capability["version"], capability["sha256"])).fetchone():
        raise SchemaInvalid("This result was not produced by a pinned scientific model")
    proof = {**check, "prediction_job":prediction["job_id"], "prediction_sha256":prediction["sha256"]}
    if label == "model_executed":
        return proof
    evaluation, reference = classify(check["evaluation_ref"]), classify(check["reference_ref"])
    if (evaluation["record_kind"] != "job_output" or evaluation["nature"] != "analysis" or
            evaluation["job_id"] == prediction["job_id"] or reference["nature"] != "observed" or
            reference["record_kind"] == "test_fixture" or reference["sha256"] == prediction["sha256"]):
        raise SchemaInvalid("An evaluation requires a separate analysis Job and observed reference")
    record = manifest.read_manifest(conn, evaluation["job_id"])
    result = next(item for item in record["completion"]["outputs"] if item["artifact_ref"] == check["evaluation_ref"])
    compared = {(pin["artifact_ref"], pin["sha256"]) for pin in result.get("source_inputs", ())}
    if not {(ref,prediction["sha256"]), (check["reference_ref"],reference["sha256"])} <= compared:
        raise SchemaInvalid("The named score did not compare this prediction and observed reference")
    return {**proof, "evaluation_job":evaluation["job_id"], "evaluation_sha256":evaluation["sha256"],
            "reference_sha256":reference["sha256"]}


def _validate(payload):
    schema = tool_spec()['inputSchema']
    if not isinstance(payload, dict):
        raise explain(SchemaInvalid('claim must be an object'), 'claim_type', 'claim',
                      expected_type='object', actual_type=claim_feedback.json_type(payload))
    missing = [key for key in REQUIRED if key not in payload]
    extras = payload.keys() - schema['properties'].keys()
    if missing or extras:
        raise explain(SchemaInvalid('claim needs the documented statement, scope, criteria, limits, rationale, level and grounds'),
                      'claim_fields', missing[0] if missing else 'claim',
                      missing_fields=missing, unexpected_field_count=len(extras))
    for field, value in payload.items():
        if field == 'prediction':
            try:
                v62_maturity.validate_prediction(value)
            except SchemaInvalid as exc:
                explain(exc, 'claim_prediction', field, expected_type='object', actual_type=claim_feedback.json_type(value))
                raise
        elif field in ('evidence_refs', 'chain_pairs', 'hypothesis_refs'):
            if (not isinstance(value, list) or (field == 'evidence_refs' and not value)
                    or any(not isinstance(v, str) or not v.strip() for v in value)
                    or len(set(value)) != len(value)):
                raise explain(SchemaInvalid(f'{field} must contain distinct nonempty strings'), 'claim_type', field,
                              expected_type='array', actual_type=claim_feedback.json_type(value))
            if field == 'hypothesis_refs':
                from . import object_envelope
                for idx_hr, raw_hr in enumerate(value):
                    object_envelope.parse_hypothesis_ref(raw_hr, field=f'hypothesis_refs[{idx_hr}]')
        elif not isinstance(value, str) or not value.strip():
            raise explain(SchemaInvalid(f'claim {field} must be nonempty text'), 'claim_type', field,
                          expected_type='string', actual_type=claim_feedback.json_type(value))
    if payload['level'] not in LEVELS:
        raise explain(SchemaInvalid('only bounded levels grounded in identified evidence can be staged'),
                      'claim_level', 'level', allowed_levels=LEVELS)


def active_context(conn, run, task, lease, context, thread, turn):
    from .v6_decisions import authority
    _, delegation, _, _ = authority(conn, run_id=run, task_id=task, lease_id=lease, thread_id=thread, turn_id=turn)
    if delegation['context_ref'] != context:
        raise ScopeDenied('scientific tool requires the exact frozen decision context')
    return delegation


def _has_number(value):
    if isinstance(value, dict):
        return any(_has_number(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_number(v) for v in value)
    return type(value) in (int, float)


def _ground(conn, run, ref, observations, context):
    enriched = v62_maturity.enrolled(conn, run)
    if enriched:
        formal = v62_maturity.ground(conn, run, ref, context['scope'], context['event_cursor'])
        if formal:
            return formal
    # A source alias can be reused by different branches. Require the immutable
    # artifact reference when multiple authorized originals have that name.
    matching = [item for item in observations if ref in (item.get('id'), item.get('subject_ref'), item.get('artifact_ref'))]
    known = conn.execute("SELECT event_id,payload_json FROM events WHERE run_id=? AND kind='v6.observation.added' "
                         "AND event_id<=? AND (subject_id=? OR json_extract(payload_json,'$.artifact_ref')=?) "
                         "AND (?='run' OR json_extract(payload_json,'$.scope') IN ('run',?)) ORDER BY event_id DESC",
                         (run, context['event_cursor'], ref, ref, context['scope'], context['scope'].removeprefix('branch:')))
    for event in known:
        matching.append(dict(store.loads(event, 'payload_json'), event_id=event['event_id']))
    originals = {item.get('artifact_ref') for item in matching}
    if len(originals) > 1:
        raise SchemaInvalid(f'{ref} names multiple originals; cite the exact artifact reference')
    observation = matching[0] if matching else {}
    artifact_ref = observation.get('artifact_ref') or ref
    row = conn.execute('SELECT a.*,j.status AS job_status,j.capability_id,j.capability_version FROM artifacts a '
                       'LEFT JOIN jobs j ON j.run_id=a.run_id AND j.job_id=a.job_id '
                       'WHERE a.run_id=? AND a.artifact_ref=? AND a.published=1', (run, artifact_ref)).fetchone()
    if not row or row['kind'] == DRAFT_KIND:
        raise ScopeDenied(f'{ref} does not resolve to a recorded source in this run')
    fact = {'ref': ref, 'artifact_ref': row['artifact_ref'], 'sha256': row['sha256'], 'kind': row['kind']}
    if row['job_id']:
        fact.update(job_id=row['job_id'], job_status=row['job_status'], capability=row['capability_id'],
                    version=row['capability_version'], source_class='execution_record')
        node = conn.execute("SELECT 1 FROM v6_nodes WHERE run_id=? AND job_id=? AND (result_ref=? OR ?) "
                            "AND status IN ('SUCCEEDED','REUSED')", (run, row['job_id'], row['artifact_ref'],
                            enriched and row['kind'] not in ('job_stdout', 'job_stderr'))).fetchone()
        if node and row['job_status'] == 'SUCCEEDED' and row['origin'] == 'JOB_OUTPUT':
            record = manifest.read_manifest(conn, row['job_id'])
            result = record['completion'] or {}
            if (record['admission']['run_id'] != run or result.get('status') != 'SUCCEEDED' or not any(
                    out['artifact_ref'] == row['artifact_ref'] and out['sha256'] == row['sha256']
                    for out in result.get('outputs', []))):
                raise SchemaInvalid('result provenance does not match its native execution manifest')
            fact.update(source_class='computed_result', admission_sha256=record['admission_hash'],
                        completion_sha256=record['manifest_hash'], inputs=record['admission']['inputs'])
    elif (evaluation := conn.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND kind IN "
            "('v6.evaluation.recorded','v6.geometry.reevaluated') "
            "AND json_extract(payload_json,'$.evaluation_ref')=? LIMIT 1", (run, artifact_ref)).fetchone()):
        receipt = store.loads(evaluation, 'payload_json')
        fact.update(source_class='retrospective_evaluation', source_refs=receipt['source_refs'])
        value = ArtifactService(conn).read_json(artifact_ref)
        if isinstance(value, dict):
            for key in ('criteria_ref', 'criteria_sha256', 'evaluator_sha256', 'measurements'):
                if key in value:
                    fact[key] = value[key]
    elif observation:
        body = observation.get('observation')
        if body is None and (not enriched or row['media_type'] == 'application/json'):
            body = ArtifactService(conn).read_json(artifact_ref)
        # A timestamp or identifier in an arbitrary operator note does not make it a measurement.
        measurement = (body if row['kind'] == 'synthetic_observation' else
                       body.get('measurement') if isinstance(body, dict) else None)
        fact['source_class'] = 'supplied_measurement' if _has_number(measurement) else 'supplied_information'
        fact['source_event_id'] = observation.get('event_id')
    else:
        fact['source_class'] = 'input'
    if enriched:
        return v62_maturity.annotate(conn, run, fact, context['scope'], context['event_cursor'])
    return fact


def read_revision(conn, run, claim_ref):
    row = conn.execute("SELECT r.* FROM hypothesis_revisions r JOIN hypotheses h USING(hypothesis_id) "
                       "WHERE h.run_id=? AND json_extract(r.document_json,'$.schema')=? "
                       "AND (r.proposal_id=? OR json_extract(r.document_json,'$.claim_revision_id')=?)",
                       (run, SCHEMA, claim_ref, claim_ref)).fetchone()
    return json.loads(row['document_json']) if row else None


def current(conn, run_id):
    rows = conn.execute("SELECT r.document_json FROM hypotheses h JOIN hypothesis_revisions r "
                        "ON h.hypothesis_id=r.hypothesis_id AND h.head_revision=r.revision WHERE h.run_id=? "
                        "AND json_extract(r.document_json,'$.schema')=? ORDER BY h.hypothesis_id", (run_id, SCHEMA))
    return [json.loads(row[0]) for row in rows]


def lookup_replay(conn, key, request):
    row = conn.execute('SELECT request_sha,response_json,completed_at FROM idempotency WHERE idempotency_key=?',
                       (key,)).fetchone()
    if row:
        if row['request_sha'] != ids.sha256_of_obj(request):
            raise IdempotencyConflict('native scientific tool call was already used with a different request')
        if row['completed_at']:
            return json.loads(row['response_json'])
    return None


def evaluation_refs(conn, run, task, lease, thread, turn):
    rows = conn.execute("SELECT json_extract(payload_json,'$.evaluation_ref') FROM events "
                        "WHERE run_id=? AND kind IN ('v6.geometry.reevaluated','v6.evaluation.recorded') AND subject_id=? "
                        "AND json_extract(payload_json,'$.lease_id')=? AND json_extract(payload_json,'$.thread_id')=? "
                        "AND json_extract(payload_json,'$.turn_id')=?", (run, task, lease, thread, turn))
    return {row[0] for row in rows}


def _material_scope(conn, task, observations, sources, pins, requested):
    """Bind the material population from the same visible acquisitions used by the measurement reader."""
    by_ref = {s['artifact_ref']: s for s in sources}
    scopes = {}
    for pin in pins:
        ref = pin['artifact_ref']
        source = by_ref.get(ref) or _ground(conn, task['run_id'], ref, observations, task)
        fact = source.get('output_provenance', {})
        values = fact.get('applicability_scopes', []) if fact.get('record_kind') == 'supplied_observation' else []
        scopes[ref] = values[0] if len(values) == 1 else None
    available = sorted({s for s in scopes.values() if s is not None})
    if requested == MATERIAL_SCOPE:
        if len(available) != 1 or None in scopes.values():
            raise SchemaInvalid('The selected original materials have no single verified applicability. '
                                'Choose the applicable originals or state an explicit scientific scope.',
                                details={'field': 'scope', 'available_scopes': available})
        requested = available[0]
    matching = [ref for ref, scope in scopes.items() if scope == requested]
    feedback = {'field': 'scope', 'scope': requested, 'matching_refs': matching}
    if len(matching) != len(scopes):
        feedback.update(status='out_of_scientific_scope' if None not in scopes.values() and not matching else 'incomplete_scope',
                        available_scopes=available,
                        guidance='Only matching acquisitions can qualify this prediction. Keep explicit extra '
                                 'eligibility conditions and await matching evidence. If the selected originals '
                                 'and method fully define the scope, omit scope or use {{material_scope}} and '
                                 'describe the analysis in statement or limitations.')
    else:
        feedback['status'] = 'bound'
    return feedback


EXPLORATORY_EVIDENCE_NOTE = (
    "Exploratory analysis recorded; formal direction is not yet verified. "
    "Final published level is assigned at adoption."
)


def is_registered_claim(claim, prior=None) -> bool:
    """Single shared predicate for whether a claim or its prior carries prospective registration."""
    if not isinstance(claim, dict):
        return False
    if 'prediction' in claim:
        return True
    if isinstance(claim.get('maturity'), dict) and claim['maturity'].get('registration'):
        return True
    if isinstance(prior, dict) and isinstance(prior.get('maturity'), dict) and prior['maturity'].get('registration'):
        return True
    return False


def _declared_scopes(source):
    if source.get("source_class") == "reviewed_source_evidence":
        app = source.get("applicability")
        return {app} if isinstance(app, str) and app else set()
    return set(source.get("output_provenance", {}).get("applicability_scopes", ()))


def _exploratory_analysis_ground(sources, claim_scope, *, registered):
    if registered:
        return False
    has_scopeless_analysis = False
    for src in sources:
        scopes = _declared_scopes(src)
        if scopes and scopes != {claim_scope}:
            return False
        if src.get("record_nature") == "analysis" and not scopes:
            has_scopeless_analysis = True
    return has_scopeless_analysis


def stage(conn, run_id, task_id, lease_id, context_ref, payload, *, allowed_refs, thread_id, turn_id, call_id):
    submitted = payload
    prediction = payload.get('prediction') if isinstance(payload, dict) else None
    bind_scope = (isinstance(prediction, dict) and prediction.get('method') is not None
                  and v621_policy.science_execution(conn, run_id))
    if bind_scope and 'scope' not in payload:
        payload = {**payload, 'scope': MATERIAL_SCOPE}
    from . import harness_policy
    explicit_grade = isinstance(payload, dict) and "evidence_check" in payload and harness_policy.active(conn, run_id)
    _validate({k:v for k,v in payload.items() if k != "evidence_check"} if explicit_grade else payload)
    if payload['scope'] == MATERIAL_SCOPE and not bind_scope and v621_policy.science_execution(conn, run_id):
        raise explain(SchemaInvalid('The material scope placeholder requires a predicted method and original data_refs.',
                                    details={'field': 'scope'}), 'claim_scope', 'scope')
    binding = dict(run_id=run_id, task_id=task_id, lease_id=lease_id, context_ref=context_ref,
                   thread_id=thread_id, turn_id=turn_id, call_id=call_id)
    if any(not isinstance(v, str) or not v for v in binding.values()):
        raise ScopeDenied('missing native claim call identity')
    key = 'v6-claim:' + ids.sha256_of_obj([thread_id, call_id])
    request = dict(binding=binding, claim=submitted)
    replay = lookup_replay(conn, key, request)
    if replay:
        return replay
    task = active_context(conn, run_id, task_id, lease_id, context_ref, thread_id, turn_id)
    visible = set(json.loads(task['visible_refs_json'])) & set(allowed_refs)
    visible |= evaluation_refs(conn, run_id, task_id, lease_id, thread_id, turn_id)
    claim_feedback.require_references(conn, binding, task['scope'], payload['evidence_refs'], visible)
    if payload.get('hypothesis_refs'):
        from . import object_envelope
        canonical_hrefs = []
        seen_hrefs = set()
        for idx_hr, raw_hr in enumerate(payload['hypothesis_refs']):
            f_hr = f'hypothesis_refs[{idx_hr}]'
            hid, rev = object_envelope.parse_hypothesis_ref(raw_hr, field=f_hr)
            if (hid, rev) in seen_hrefs:
                continue
            status, _doc = object_envelope.check_hypothesis_revision_visibility(
                conn, run_id, hid, rev, as_of_seq=task['event_cursor'], visible_refs=visible, scope=task['scope']
            )
            if status == 'unknown':
                raise SchemaInvalid(
                    f'Unknown hypothesis reference {hid}@{rev} in this Run',
                    details={'field': f_hr, 'reason': 'unknown_hypothesis_ref', 'hypothesis_ref': f'{hid}@{rev}'},
                )
            if status in ('not_visible_at_cursor', 'scope_denied'):
                raise ScopeDenied(
                    f'Hypothesis revision {hid}@{rev} is not visible in this decision scope',
                    details={'field': f_hr, 'reason': 'hypothesis_revision_not_visible', 'hypothesis_ref': f'{hid}@{rev}'},
                )
            seen_hrefs.add((hid, rev))
            canonical_hrefs.append(f'{hid}@{rev}')
        payload = {**payload, 'hypothesis_refs': canonical_hrefs}
    brief = json.loads(task['snapshot_json'])
    sources = [_ground(conn, run_id, ref, brief.get('observations', []), task) for ref in payload['evidence_refs']]
    check_receipt = check_note = None
    if explicit_grade:
        try:
            check_receipt = evidence_grade(conn, task, payload, binding=binding)
        except (SchemaInvalid, ScopeDenied) as exc:
            req_grade = (payload.get('evidence_check') or {}).get('grade') if isinstance(payload.get('evidence_check'), dict) else None
            if (isinstance(exc, SchemaInvalid) and payload.get('level') in ('open', 'insufficient')
                    and req_grade in ('model_executed', 'model_evaluation_checked', 'delivery_completed')):
                check_note = {'requested_grade': req_grade, 'status': 'UNVERIFIED_DRAFT_ANNOTATION', 'reason': str(exc)}
            else:
                src_facts = [
                    {
                        "artifact_ref": s["artifact_ref"],
                        "source_class": s.get("source_class"),
                        **({"origin": s.get("origin")} if s.get("origin") else {}),
                    }
                    for s in sources
                ]
                explain(
                    exc,
                    'claim_grade',
                    'evidence_check',
                    source_facts=src_facts,
                    admissible_levels=['open', 'insufficient'],
                )
                if (v621_policy.enabled(conn, run_id) and harness_policy.named_method_inputs(brief)
                        and isinstance(exc, SchemaInvalid)):
                    src_refs = [s['artifact_ref'] for s in sources]
                    try:
                        claim_feedback.require_sources(conn, run_id, src_refs, thread_id)
                        from . import v621_metrics
                        grade_text = {k: payload[k] for k in ('statement', 'scope', 'criteria', 'limitations', 'rationale')}
                        prev_doc = None
                        prev_ref = payload.get('previous_claim_ref')
                        if prev_ref and prev_ref in visible:
                            cand_prev = read_revision(conn, run_id, prev_ref)
                            if isinstance(cand_prev, dict) and (task['scope'] == 'run' or cand_prev.get('decision_scope') == task['scope']):
                                prev_doc = cand_prev
                                if prev_doc.get('scope') == grade_text['scope']:
                                    del grade_text['scope']
                                if prev_doc.get('criteria') == grade_text['criteria'] and not payload.get('prediction'):
                                    del grade_text['criteria']
                        grade_registered = is_registered_claim(payload, prev_doc)
                        grade_trusted = {}
                        for fact in sources:
                            if payload['scope'] in fact.get('output_provenance', {}).get('applicability_scopes', ()):
                                grade_trusted['scope'] = payload['scope']
                            if (fact.get('source_class') == 'reviewed_source_evidence' and fact.get('claim') == payload['statement']
                                    and v62_maturity.qualified_ground(fact, payload, require_acquisition=True)):
                                grade_trusted.update(statement=fact['claim'], scope=fact['applicability'])
                        v621_metrics.render_fields(
                            conn, run_id, src_refs, grade_text,
                            allowed_context=grade_trusted,
                            prediction=payload.get('prediction'),
                            structure_notes=v621_policy.live_science(conn, run_id),
                            qualitative_statement=payload['level'] in ('open', 'insufficient') and not (
                                payload.get('prediction') or payload.get('previous_claim_ref')),
                            qualitative_criteria=not grade_registered,
                            batch_feedback=True,
                        )
                    except ScopeDenied:
                        pass
                    except SchemaInvalid as render_exc:
                        rcorr = getattr(render_exc, 'claim_correction', None)
                        gcorr = getattr(exc, 'claim_correction', None)
                        if rcorr is not None and gcorr is not None:
                            r_issues = list(rcorr.context.get('issues') or ())
                            if not r_issues:
                                r_issues = [dict(field=rcorr.field, reason=rcorr.reason)]
                            gcorr.context['issues'] = [dict(field='evidence_check', reason='claim_grade'), *r_issues]
                            if 'available_metrics' in rcorr.context:
                                gcorr.context['available_metrics'] = rcorr.context['available_metrics']
                            claim_feedback.attach_received_metrics(conn, binding, src_refs, gcorr)
                raise
    enriched = v62_maturity.enrolled(conn, run_id)
    pins = method_pin = scope_feedback = None
    if 'prediction' in payload:
        method = prediction.get('method') or {}
        if ('input_bindings' in method or 'coverage' in method) and not v621_policy.science_execution(conn, run_id):
            raise SchemaInvalid('Bound comparisons require the current evidence contract.')
        if 'external_endpoint' in payload['prediction']:
            if not v621_policy.live_science(conn, run_id) or payload['prediction'].get('method'):
                raise SchemaInvalid('External endpoint qualifiers require a current supplied-observation prediction')
            if payload['prediction']['target'] != 'experimental_observation':
                raise SchemaInvalid('External endpoint qualifiers apply to a supplied observation')
        if not enriched:
            raise SchemaInvalid('A prospective prediction requires an enrolled research-evidence Goal')
        pins = v62_maturity.pin_data(conn, run_id, payload['prediction'], visible)
        if bind_scope:
            try:
                scope_feedback = _material_scope(conn, task, brief.get('observations', []), sources, pins, payload['scope'])
            except SchemaInvalid as exc:
                explain(exc, 'claim_scope', 'scope')
                raise
            payload = {**payload, 'scope': scope_feedback['scope']}
        if v621_policy.current(conn, run_id):
            from . import v622_measurement
            method_pin = v622_measurement.pin(conn, run_id, payload['prediction'], applicability=payload['scope'],
                                               visible=visible, scope=task['scope'], through=task['event_cursor'])
        else:
            method_pin = v62_maturity.pin_method(conn, run_id, payload['prediction'])
    previous = payload.get('previous_claim_ref')
    prior = None
    if previous:
        prior = read_revision(conn, run_id, previous)
        if previous not in visible or not prior or (task['scope'] != 'run' and prior['decision_scope'] != task['scope']):
            raise explain(ScopeDenied('previous claim is absent or outside the decision scope'),
                          'claim_previous', 'previous_claim_ref')
    # Preserve superseded evidence for audit. Only this revision's resolved grounds
    # (including any re-cited prior sources) support its new judgment.
    claim_feedback.require_sources(conn, run_id, [s['artifact_ref'] for s in sources], thread_id)
    rendered, metrics = {}, []
    trusted, selected = {}, {}
    directional = payload['level'] in ('limited_support', 'contested', 'mixed', 'refuted')
    governed = v621_policy.enabled(conn, run_id)
    current_policy = v621_policy.current(conn, run_id)
    registered = is_registered_claim(payload, prior)
    if governed:
        from . import v621_metrics
        text_fields = {key: payload[key] for key in ('statement', 'scope', 'criteria', 'limitations', 'rationale')}
        # A condition already frozen before this reading is a criterion, not a newly claimed result.
        # Only reuse prior criteria when no new or changed registration rule is being introduced;
        # first registration or a changed rule must still verify criteria against the structured prediction.
        prior_reg = (prior.get('maturity') or {}).get('registration') if isinstance(prior, dict) else None
        if (prior and prior['criteria'] == text_fields['criteria']
                and (prediction is None or (prior_reg and v62_maturity._equivalent_rule(prior_reg, prediction, pins, method_pin)))):
            del text_fields['criteria']
        if prior and prior['scope'] == text_fields['scope']:
            del text_fields['scope']
        if scope_feedback and scope_feedback['status'] == 'bound':
            trusted['scope'] = payload['scope']
        for fact in sources:
            if payload['scope'] in fact.get('output_provenance', {}).get('applicability_scopes', ()):
                trusted['scope'] = payload['scope']
            if (fact.get('source_class') == 'reviewed_source_evidence' and fact.get('claim') == payload['statement']
                    and v62_maturity.qualified_ground(fact, payload, require_acquisition=True)):
                trusted.update(statement=fact['claim'], scope=fact['applicability'])
        try:
            rendered, metrics = v621_metrics.render_fields(
                conn, run_id, [f['artifact_ref'] for f in sources], text_fields, allowed_context=trusted,
                prediction=prediction, used=selected, structure_notes=v621_policy.live_science(conn, run_id),
                qualitative_statement=payload['level'] in ('open', 'insufficient') and not (prediction or prior),
                qualitative_criteria=not registered,
                batch_feedback=harness_policy.named_method_inputs(brief))
        except SchemaInvalid as exc:
            # Only assess an independent ground here. A review, a changed proposition or an
            # unresolved scope requires the fully rendered claim and its actual lineage.
            correction = getattr(exc, 'claim_correction', None)
            issues = correction.context.get('issues') if correction else None
            if (issues and enriched and directional and not (prior or prediction)
                    and '{{' not in payload['scope'] and all(i['field'] != 'scope' for i in issues)
                    and all(s['source_class'] != 'reviewed_source_evidence' for s in sources)
                    and not any(v62_maturity.qualified_ground(s, payload, require_acquisition=True) for s in sources)
                    and not (current_policy and _exploratory_analysis_ground(sources, payload['scope'], registered=registered))):
                issues.append(dict(field='level', reason='claim_ground'))
            if correction is not None and harness_policy.named_method_inputs(brief):
                claim_feedback.attach_received_metrics(
                    conn, binding, [f['artifact_ref'] for f in sources], correction
                )
            raise
    verified = list(selected.values()) if current_policy else []
    qualitative_notes = (
        {
            'status': 'UNVERIFIED',
            'statement': payload['statement'],
            'rationale': payload['rationale'],
            'limitations': payload['limitations'],
            **({'criteria': payload['criteria']} if not registered else {}),
        }
        if current_policy else None
    )
    statement_role = None
    if current_policy:
        if registered:
            statement_role = 'registered_proposition'
        elif trusted.get('statement') == payload['statement']:
            statement_role = 'reviewed_source'
        elif metrics:
            from . import v621_metrics
            statement_role = 'gx_measurement' if verified else 'unverified_interpretation'
            rendered = {
                **rendered,
                'statement': (
                    v621_metrics.measured_statement(verified) if verified else 'No named measurement selected.'
                ),
            }
        else:
            statement_role = 'lead_proposition'
    unassessed = not enriched and current_policy
    exploratory_ground = False
    if directional and not unassessed:
        if enriched:
            proposed = {**payload, **rendered, 'decision_scope': task['scope']}
            if qualitative_notes is not None:
                proposed['qualitative_notes'] = qualitative_notes
                proposed['statement_role'] = statement_role
            proposed['maturity_lineage'] = v62_maturity.continuing_lineage(proposed, prior, pins, method_pin)
            usable = any(v62_maturity.qualified_ground(s, proposed, require_acquisition=governed)
                         for s in sources)
            if not usable and proposed['maturity_lineage']:
                # The previous assessment already qualified this exact bound model
                # comparison. Its observed comparator and model have distinct origins.
                usable = any(r['artifact_ref'] in payload['evidence_refs'] and r.get('measurement', {}).get('input_bindings')
                             for r in prior['maturity']['results'])
            if not usable and governed and current_policy and _exploratory_analysis_ground(
                sources, proposed['scope'], registered=registered
            ):
                usable = True
                exploratory_ground = True
        else:
            usable = any(s['source_class'] in ('computed_result', 'supplied_measurement', 'retrospective_evaluation')
                         for s in sources)
        if not usable:
            src_facts = [
                {
                    "artifact_ref": s["artifact_ref"],
                    "source_class": s.get("source_class"),
                    **({"origin": s.get("origin")} if s.get("origin") else {}),
                }
                for s in sources
            ]
            error = SchemaInvalid('this level requires applicable evidence or a classified measurement; execution, '
                                'fixtures and unspecified inputs cannot establish the proposed direction',
                                details={'proposed_level': payload['level'], 'admissible_levels': ['open', 'insufficient'],
                                         'scope': payload['scope'], 'evidence_refs': payload['evidence_refs']})
            raise explain(
                error,
                'claim_ground',
                'level',
                source_facts=src_facts,
                admissible_levels=['open', 'insufficient'],
            )
    draft = dict(schema=SCHEMA, **binding, decision_scope=task['scope'], event_cursor=task['event_cursor'],
                 claim=payload, sources=sources)
    if check_receipt is not None:
        draft['evidence_grade_receipt'] = check_receipt
    elif check_note is not None:
        draft['evidence_grade_note'] = check_note
    if metrics or any(payload[key] != value for key, value in rendered.items()):
        draft['rendered_claim_fields'] = rendered
        draft['metrics'] = metrics
    if current_policy:
        draft['qualitative_notes'] = qualitative_notes
        draft['verified_metrics'] = verified
        if v621_policy.live_science(conn, run_id):
            from . import v621_metrics
            counts = v621_metrics.source_record_counts(conn, run_id, [s['artifact_ref'] for s in sources], recipient=thread_id)
            if counts:
                draft['source_record_counts'] = counts
        if metrics:
            draft['metrics'] = verified
        draft['statement_role'] = statement_role
    if pins is not None:
        draft['prediction_data'] = pins
        draft['prediction_method'] = method_pin
    if scope_feedback:
        draft['scope_feedback'] = scope_feedback
    digest = ids.sha256_of_obj(draft)
    # The artifact is inert until an authenticated staging event references it.
    artifact = ArtifactService(conn).publish_bytes(namespace=f'{run_id}/claims', rel_path=f'{digest}.json',
                  data=ids.canonical_json(draft), media_type='application/json', kind=DRAFT_KIND,
                  run_id=run_id, task_id=task_id, actor=thread_id, origin='HOST_PUT',
                  evidence_origin=document_origin(s['artifact_ref'] for s in sources))
    with store.transaction(conn, transaction_owner='v6.claims', operation='stage', run_id=run_id):
        idem = store.begin_idempotent(conn, key, 'v6.stage_claim', request)
        if idem.replay:
            return idem.response
        active_context(conn, run_id, task_id, lease_id, context_ref, thread_id, turn_id)
        store.append_event(conn, run_id=run_id, kind='v6.claim.staged', actor=thread_id, subject_kind='artifact',
                           subject_id=artifact.artifact_ref, payload=draft)
        answer = {'status': 'PROPOSED', 'claim_ref': artifact.artifact_ref, 'sha256': digest}
        if scope_feedback:
            answer['scope_feedback'] = scope_feedback
        if exploratory_ground:
            answer['formal_grounding'] = 'ungrounded_exploratory'
            answer['evidence_note'] = EXPLORATORY_EVIDENCE_NOTE
        if check_note is not None:
            answer['evidence_grade_status'] = 'unverified_draft_annotation'
            answer['evidence_grade_note'] = check_note
        store.complete_idempotent(conn, key, answer)
    return answer


def _drafts(conn, run, task, lease, context, refs):
    if not refs:
        return {}
    rows = conn.execute("SELECT a.artifact_ref,a.sha256,e.payload_json FROM artifacts a JOIN events e "
                        "ON a.run_id=e.run_id AND e.subject_id=a.artifact_ref AND e.kind='v6.claim.staged' "
                        "WHERE a.run_id=? AND a.task_id=? AND a.kind=? AND a.artifact_ref IN "
                        "(SELECT value FROM json_each(?))", (run, task, DRAFT_KIND, ids.canonical_json(list(refs))))
    result = {}
    for row in rows:
        draft = json.loads(row['payload_json'])
        if (draft['lease_id'] == lease and draft['context_ref'] == context
                and ids.sha256_of_obj(draft) == row['sha256']):
            result[row['artifact_ref']] = draft
    return result


def staged_refs(conn, run_id, task_id, lease_id, context_ref, refs):
    return list(_drafts(conn, run_id, task_id, lease_id, context_ref, refs))


def _measurement_verdicts(judgment):
    """Summarize assessed readings with registered coverage at publication."""
    assessed = [(result, "supported" if result["supports"] else "opposed")
                for result in judgment["results"] if "coverage" in result.get("measurement", {})]
    assessed.extend((gap, "insufficient") for gap in judgment["gaps"] if gap["kind"] == "insufficient_coverage")
    return [{"artifact_ref": item["artifact_ref"], "metric_ref": item["measurement"]["metric_ref"],
             "coverage": item["measurement"]["coverage"], "verdict": verdict} for item, verdict in assessed]


def set_publication(claim, *, proposed_level, proposal_ref):
    """Freeze the same scoped conclusion in the adoption receipt, status, brief and export."""
    judgment = claim["maturity"]
    direction = judgment["direction"]
    allowed = ["open", "insufficient"]
    reg = judgment["registration"]
    measured = {digest for result in judgment["results"] for digest in result["matched_data_sha256"]}
    pending = [pin["artifact_ref"] for pin in reg["data"] if pin["sha256"] not in measured] if reg else []
    coverage = judgment.get("material_coverage")
    if coverage is not None:
        pending = [r["artifact_ref"] for r in coverage if r["qualification"] != "prospective"]
    partial_readings = bool(judgment["results"] and pending)
    universal_counterexample = (coverage is not None and direction == "opposed" and
                                any(r["opposing_refs"] and not r["supporting_refs"] for r in coverage))
    if universal_counterexample:
        allowed.extend(["contested", "refuted"])
    elif partial_readings:
        if direction in ("opposed", "mixed"):
            allowed.append("contested")
    elif direction == "supported":
        allowed.append("limited_support")
    elif direction == "opposed":
        allowed.append("contested")
        if judgment["stage"] == "tested" and judgment["registration"] and judgment["results"]:
            # A refutation is confined to the exact registered endpoint and collection.
            allowed.append("refuted")
    elif direction == "mixed":
        allowed.extend(["contested", "mixed"])

    if proposed_level in allowed:
        published = proposed_level
    elif universal_counterexample:
        published = "contested"
    elif partial_readings:
        published = "insufficient"
    else:
        published = {"undetermined": "insufficient", "opposed": "contested",
                     "mixed": "mixed", "supported": "open"}[direction]
    publication = {
        "policy": "gx.claim-publication/1",
        "proposed_level": proposed_level, "proposal_ref": proposal_ref,
        "level": published, "direction": direction, "maturity": judgment["stage"],
        "claim_revision_id": claim["claim_revision_id"], "scope": claim["scope"],
        "assessment_cursor": claim["assessment_cursor"], "admissible_levels": allowed,
        "supporting_refs": judgment["supporting_refs"], "opposing_refs": judgment["opposing_refs"],
        "registration_event_id": reg["event_id"] if reg else None, "unmeasured_data_refs": pending,
        "reasons": list(judgment["reasons"]),
    }
    if verdicts := _measurement_verdicts(judgment):
        publication["measurement_verdicts"] = verdicts
    if coverage is not None:
        publication.update(policy="gx.claim-publication/2", quantifier=reg["quantifier"],
                           proposition_sha256=reg["proposition_sha256"], material_coverage=coverage)
    if reg and reg.get("chronology_scope"):
        publication.update(policy="gx.claim-publication/3", missing_prospective_data_refs=pending)
        for state in ("prospective", "retrospective", "timing_unknown", "measured_unqualified", "unmeasured"):
            publication[state + "_data_refs"] = [row["artifact_ref"] for row in coverage if row["qualification"] == state]
    if partial_readings:
        publication["reasons"].append("The observed direction covers only a subset of the registered materials.")
    if proposed_level != published:
        publication["reasons"].append(
            f"The proposed {proposed_level} exceeds the {direction} evidence for this proposition, "
            "endpoint and population. The Lead may request review or stage a narrower proposition.")
    claim.setdefault("lead_interpretation", {"rationale": claim["rationale"], "proposed_level": proposed_level,
                                             "proposal_ref": proposal_ref})
    claim["publication"] = publication
    claim["level"] = published
    claim["rationale"] = " ".join(publication["reasons"])
    claim["science"] = {**claim["science"], "level": published, "level_source": publication["policy"],
                        "direction": direction, "claim_revision_id": claim["claim_revision_id"]}


def _module_report_counterevidence(conn, run_id, refs, *, visible_refs=None, report_cache=None):
    """Project counterevidence from published module report full findings (not empty receipt_json)."""
    from . import v62_reports
    found_refs = []
    records = []
    if not refs:
        return found_refs, records
    unique_refs = list(dict.fromkeys(r for r in refs if isinstance(r, str) and r))
    if not unique_refs:
        return found_refs, records
    rows = conn.execute(
        """SELECT r.report_ref, r.module_instance_id, r.receipt_json, m.scope, m.goal_version
           FROM v62_module_reports r
           LEFT JOIN v62_modules m ON m.run_id=r.run_id AND m.module_instance_id=r.module_instance_id
           WHERE r.run_id=? AND r.report_ref IN (SELECT value FROM json_each(?))""",
        (run_id, ids.canonical_json(unique_refs)),
    ).fetchall()
    if not rows:
        return found_refs, records
    assets = ArtifactService(conn)
    for row in rows:
        report_ref = row["report_ref"]
        bundle = None
        if report_cache is not None and report_ref in report_cache:
            bundle = report_cache[report_ref]
        else:
            try:
                bundle = assets.read_json(report_ref)
            except Exception:
                bundle = None
            if report_cache is not None:
                report_cache[report_ref] = bundle
        projected = v62_reports.project_counterevidence(
            bundle,
            report_ref=report_ref,
            scope=row["scope"],
            visible_refs=visible_refs,
            include_metadata=True,
        ) if isinstance(bundle, dict) else []
        if not projected:
            # Backward-compatible fallback only for synthetic receipts lacking a bundle artifact.
            try:
                rec = json.loads(row["receipt_json"])
            except Exception:
                rec = {}
            for item in rec.get("counterevidence") or ():
                if isinstance(item, dict):
                    raw_srefs = [s for s in (item.get("source_refs") or ()) if isinstance(s, str) and s]
                    if visible_refs is not None:
                        shown = [s for s in raw_srefs if s in visible_refs]
                        redacted = len(raw_srefs) - len(shown)
                    else:
                        shown, redacted = raw_srefs, 0
                    projected.append({
                        "report_ref": report_ref,
                        "module_instance_id": row["module_instance_id"],
                        "text": item.get("text") or "",
                        "source_refs": shown,
                        **({"evidence_status": item["evidence_status"]} if "evidence_status" in item else {}),
                        "visibility_scope": {"scope": row["scope"], "redacted_out_of_scope_refs": redacted},
                    })
        if projected:
            if visible_refs is None or report_ref in visible_refs:
                found_refs.append(report_ref)
            for item in projected:
                records.append(item)
                for sref in item.get("source_refs") or ():
                    found_refs.append(sref)
    return list(dict.fromkeys(found_refs)), records


def _dedup_counterevidence_records(records):
    seen = set()
    out = []
    for rec in records or ():
        key = ids.sha256_of_obj(rec)
        if key not in seen:
            seen.add(key)
            out.append(rec)
    return out


def _collect_claim_chain(conn, run_id, claim_obj, *, sources=None, seen=None, visible_refs=None, report_cache=None):
    """Walk a staged draft or adopted revision and its previous_claim_ref chain for audit lineage."""
    seen = set() if seen is None else seen
    evidence = []
    counter = []
    counter_records = []
    hyp_ids = set()
    if not isinstance(claim_obj, dict):
        return evidence, counter, counter_records, hyp_ids
    if isinstance(claim_obj.get("hypothesis_id"), str) and claim_obj["hypothesis_id"]:
        hyp_ids.add(claim_obj["hypothesis_id"])
    for ref in claim_obj.get("evidence_refs") or ():
        if isinstance(ref, str) and ref:
            evidence.append(ref)
    for src in (sources or claim_obj.get("source_records") or ()):
        if isinstance(src, dict):
            aref = src.get("artifact_ref")
            if isinstance(aref, str) and aref:
                evidence.append(aref)
    for ref in claim_obj.get("inherited_evidence_refs") or ():
        if isinstance(ref, str) and ref:
            evidence.append(ref)
    for ref in claim_obj.get("inherited_counterevidence_refs") or ():
        if isinstance(ref, str) and ref:
            counter.append(ref)
    for rec in claim_obj.get("inherited_counterevidence") or ():
        if isinstance(rec, dict):
            counter_records.append(rec)
    for block in (claim_obj.get("publication"), claim_obj.get("maturity")):
        if isinstance(block, dict):
            for ref in block.get("opposing_refs") or ():
                if isinstance(ref, str) and ref:
                    counter.append(ref)
            for cov in block.get("material_coverage") or ():
                if isinstance(cov, dict):
                    for ref in cov.get("opposing_refs") or ():
                        if isinstance(ref, str) and ref:
                            counter.append(ref)
    prev_ref = claim_obj.get("previous_claim_ref")
    if isinstance(prev_ref, str) and prev_ref and prev_ref not in seen:
        seen.add(prev_ref)
        prev = read_revision(conn, run_id, prev_ref)
        if prev:
            p_ev, p_cnt, p_recs, p_hids = _collect_claim_chain(
                conn, run_id, prev, seen=seen, visible_refs=visible_refs, report_cache=report_cache
            )
            evidence.extend(p_ev)
            counter.extend(p_cnt)
            counter_records.extend(p_recs)
            hyp_ids.update(p_hids)
    mr_refs, mr_recs = _module_report_counterevidence(
        conn, run_id, evidence, visible_refs=visible_refs, report_cache=report_cache
    )
    counter.extend(mr_refs)
    counter_records.extend(mr_recs)
    return (
        list(dict.fromkeys(evidence)),
        list(dict.fromkeys(counter)),
        _dedup_counterevidence_records(counter_records),
        hyp_ids,
    )


def collect_lineage(conn, run_id, task_id, lease_id, context_ref, decision, *,
                    goal_version=None, include_goal_claims=None, visible_refs=None):
    """Collect independent historical evidence/counterevidence lineage for claims.

    For ordinary dispatches (include_goal_claims=False), process ONLY claims referenced in
    this decision and their necessary previous_claim_ref predecessors.
    For closeout (include_goal_claims=True), also merge goal-version adopted claims & published
    module report counterevidence.
    """
    if include_goal_claims is None:
        include_goal_claims = goal_version is not None
    cited = set(decision.get("evidence_refs") or ())
    requested = cited | {ref for op in decision.get("ops") or () for ref in op.get("claim_refs") or ()}
    drafts = _drafts(conn, run_id, task_id, lease_id, context_ref, requested) if requested else {}
    inherited_ev = []
    inherited_cnt = []
    counter_records = []
    claim_refs = []
    by_claim = {}
    relevant_hyp_ids = set()
    report_cache = {}
    seen_claims = set()
    for ref, draft in drafts.items():
        claim_refs.append(ref)
        seen_claims.add(ref)
        claim = {**draft["claim"], **draft.get("rendered_claim_fields", {})}
        ev, cnt, recs, hids = _collect_claim_chain(
            conn, run_id, claim, sources=draft.get("sources"), seen=set(seen_claims),
            visible_refs=visible_refs, report_cache=report_cache,
        )
        by_claim[ref] = {"evidence": ev, "counterevidence": cnt, "counterevidence_records": recs}
        inherited_ev.extend(ev)
        inherited_cnt.extend(cnt)
        counter_records.extend(recs)
        relevant_hyp_ids.update(hids)
    for ref in sorted(requested - set(drafts)):
        rev = read_revision(conn, run_id, ref)
        if rev:
            claim_refs.append(ref)
            seen_claims.add(ref)
            ev, cnt, recs, hids = _collect_claim_chain(
                conn, run_id, rev, seen=set(seen_claims), visible_refs=visible_refs, report_cache=report_cache,
            )
            by_claim[ref] = {"evidence": ev, "counterevidence": cnt, "counterevidence_records": recs}
            inherited_ev.extend(ev)
            inherited_cnt.extend(cnt)
            counter_records.extend(recs)
            relevant_hyp_ids.update(hids)
    # Also project counterevidence from directly cited module reports even if no claim wraps them.
    direct_mr_refs, direct_mr_recs = _module_report_counterevidence(
        conn, run_id, sorted(cited), visible_refs=visible_refs, report_cache=report_cache
    )
    inherited_cnt.extend(direct_mr_refs)
    counter_records.extend(direct_mr_recs)

    covered = list(dict.fromkeys([*inherited_ev, *inherited_cnt]))
    # Only scan full goal_version claims during closeout (never on ordinary dispatches!).
    if include_goal_claims and goal_version is not None:
        rows = conn.execute(
            """SELECT h.hypothesis_id, r.document_json FROM hypotheses h
               JOIN hypothesis_revisions r ON h.hypothesis_id=r.hypothesis_id AND h.head_revision=r.revision
               LEFT JOIN v6_decisions d ON d.run_id=h.run_id AND d.decision_ref=json_extract(r.document_json,'$.decision_id')
               LEFT JOIN v6_decision_tasks t ON t.task_id=d.task_id AND t.run_id=h.run_id
               WHERE h.run_id=? AND json_extract(r.document_json,'$.schema')=?
                 AND (t.goal_version IS NULL OR t.goal_version=?)""",
            (run_id, SCHEMA, goal_version),
        ).fetchall()
        for row in rows:
            relevant_hyp_ids.add(row["hypothesis_id"])
            try:
                rev = json.loads(row["document_json"])
            except Exception:
                continue
            ev, cnt, recs, hids = _collect_claim_chain(
                conn, run_id, rev, seen=set(), visible_refs=visible_refs, report_cache=report_cache,
            )
            covered.extend(ev)
            covered.extend(cnt)
            inherited_cnt.extend(cnt)
            counter_records.extend(recs)
            relevant_hyp_ids.update(hids)
    return {
        "claim_refs": list(dict.fromkeys(claim_refs)),
        "inherited_evidence_refs": list(dict.fromkeys(inherited_ev)),
        "inherited_counterevidence_refs": list(dict.fromkeys(inherited_cnt)),
        "counterevidence_records": _dedup_counterevidence_records(counter_records),
        "covered_evidence_refs": list(dict.fromkeys(covered)),
        "by_claim": by_claim,
        "relevant_hypothesis_ids": sorted(relevant_hyp_ids),
    }


def _snapshot_hypotheses(conn, run_id, *, goal_version=None, hypothesis_ids=None):
    """Fast indexed snapshot of hypothesis head revisions."""
    if hypothesis_ids is not None:
        ids_list = sorted(set(hypothesis_ids))
        if not ids_list:
            return {}
        rows = conn.execute(
            "SELECT hypothesis_id, head_revision FROM hypotheses "
            "WHERE run_id=? AND hypothesis_id IN (SELECT value FROM json_each(?))",
            (run_id, ids.canonical_json(ids_list)),
        ).fetchall()
        return {r["hypothesis_id"]: int(r["head_revision"]) for r in rows}
    rows = conn.execute(
        """SELECT h.hypothesis_id, h.head_revision FROM hypotheses h
           JOIN hypothesis_revisions r ON h.hypothesis_id=r.hypothesis_id AND h.head_revision=r.revision
           LEFT JOIN v6_decisions d ON d.run_id=h.run_id AND d.decision_ref=json_extract(r.document_json,'$.decision_id')
           LEFT JOIN v6_decision_tasks t ON t.task_id=d.task_id AND t.run_id=h.run_id
           WHERE h.run_id=? AND json_extract(r.document_json,'$.schema')=?
             AND (? IS NULL OR t.goal_version IS NULL OR t.goal_version=?)""",
        (run_id, SCHEMA, goal_version, goal_version),
    ).fetchall()
    return {r["hypothesis_id"]: int(r["head_revision"]) for r in rows}


def _snapshot_reports(conn, run_id, *, goal_version=None, report_refs=None):
    """Fast indexed snapshot of published module reports."""
    if report_refs is not None:
        refs_list = sorted(set(report_refs))
        if not refs_list:
            return {}
        rows = conn.execute(
            "SELECT report_ref, module_instance_id, request_sha256 FROM v62_module_reports "
            "WHERE run_id=? AND report_ref IN (SELECT value FROM json_each(?))",
            (run_id, ids.canonical_json(refs_list)),
        ).fetchall()
        return {r["report_ref"]: (r["module_instance_id"], r["request_sha256"]) for r in rows}
    rows = conn.execute(
        """SELECT r.report_ref, r.module_instance_id, r.request_sha256
           FROM v62_module_reports r
           LEFT JOIN v62_modules m ON m.run_id=r.run_id AND m.module_instance_id=r.module_instance_id
           WHERE r.run_id=? AND (? IS NULL OR m.goal_version IS NULL OR m.goal_version=?)""",
        (run_id, goal_version, goal_version),
    ).fetchall()
    return {r["report_ref"]: (r["module_instance_id"], r["request_sha256"]) for r in rows}


def prepare_lineage(conn, run_id, task_id, lease_id, context_ref, decision, *,
                    goal_version=None, closing=False, visible_refs=None):
    """Precompute claim/counterevidence lineage and its consistency pin inside a read SAVEPOINT."""
    sp = "v6_claim_lineage_snap"
    conn.execute(f"SAVEPOINT {sp}")
    try:
        lineage = collect_lineage(
            conn, run_id, task_id, lease_id, context_ref, decision,
            goal_version=goal_version if closing else None,
            include_goal_claims=bool(closing),
            visible_refs=visible_refs,
        )
        cited_reports = [
            r for r in (
                *decision.get("evidence_refs", ()),
                *lineage["inherited_evidence_refs"],
                *lineage["inherited_counterevidence_refs"],
            )
            if isinstance(r, str) and r
        ]
        if closing:
            hyp_heads = _snapshot_hypotheses(conn, run_id, goal_version=goal_version)
            reports = _snapshot_reports(conn, run_id, goal_version=goal_version)
        else:
            hyp_heads = _snapshot_hypotheses(conn, run_id, hypothesis_ids=lineage["relevant_hypothesis_ids"])
            reports = _snapshot_reports(conn, run_id, report_refs=cited_reports)
        snapshot = {
            "closing": bool(closing),
            "goal_version": goal_version,
            "hypothesis_heads": hyp_heads,
            "reports": reports,
            "counterevidence_refs": set(lineage["inherited_counterevidence_refs"]),
            "visible_refs": set(visible_refs) if visible_refs is not None else None,
        }
        return lineage, snapshot
    finally:
        conn.execute(f"RELEASE {sp}")


def _revision_counterevidence_refs(conn, run_id, hypothesis_id, head_revision):
    """Extract opposing/counterevidence refs from a single newly arrived hypothesis revision."""
    row = conn.execute(
        "SELECT document_json FROM hypothesis_revisions WHERE hypothesis_id=? AND revision=?",
        (hypothesis_id, head_revision),
    ).fetchone()
    if not row:
        return []
    try:
        doc = json.loads(row[0])
    except Exception:
        return []
    found = []
    for ref in doc.get("inherited_counterevidence_refs") or ():
        if isinstance(ref, str) and ref:
            found.append(ref)
    for block in (doc.get("publication"), doc.get("maturity")):
        if isinstance(block, dict):
            for ref in block.get("opposing_refs") or ():
                if isinstance(ref, str) and ref:
                    found.append(ref)
            if block.get("direction") in ("opposed", "mixed") or doc.get("level") == "contested":
                if isinstance(doc.get("claim_ref"), str) and doc["claim_ref"]:
                    found.append(doc["claim_ref"])
    return list(dict.fromkeys(found))


def check_lineage_freshness(conn, run_id, snapshot):
    """Verify inside the short write transaction whether relevant claims/reports changed.

    Returns:
      - {"status": "fresh"} when nothing relevant changed (unrelated DB updates pass cleanly);
      - {"status": "new_counterevidence", ...} when substantive new counterevidence arrived after prepare();
      - {"status": "recompute", ...} when only auto-recomputable non-counterevidence lineage drifted.
    """
    if not snapshot:
        return {"status": "fresh"}
    closing = bool(snapshot.get("closing"))
    goal_version = snapshot.get("goal_version")
    old_hyps = snapshot.get("hypothesis_heads") or {}
    old_reports = snapshot.get("reports") or {}
    known_cnt = set(snapshot.get("counterevidence_refs") or ())
    visible_refs = snapshot.get("visible_refs")

    if closing:
        cur_hyps = _snapshot_hypotheses(conn, run_id, goal_version=goal_version)
        cur_reports = _snapshot_reports(conn, run_id, goal_version=goal_version)
    else:
        cur_hyps = _snapshot_hypotheses(conn, run_id, hypothesis_ids=list(old_hyps))
        cur_reports = _snapshot_reports(conn, run_id, report_refs=list(old_reports))

    if cur_hyps == old_hyps and cur_reports == old_reports:
        return {"status": "fresh"}

    # Inspect ONLY the delta (changed/new reports and changed/new hypotheses) for substantive counterevidence.
    new_cnt_refs = []
    new_cnt_reports = []
    delta_reports = [ref for ref, meta in cur_reports.items() if old_reports.get(ref) != meta]
    if delta_reports:
        mr_refs, mr_recs = _module_report_counterevidence(
            conn, run_id, delta_reports, visible_refs=None
        )
        if mr_recs:
            for rec in mr_recs:
                rref = rec.get("report_ref")
                if rref and rref not in new_cnt_reports:
                    new_cnt_reports.append(rref)
            for ref in mr_refs:
                if ref not in known_cnt:
                    new_cnt_refs.append(ref)
    delta_hyps = [(hid, rev) for hid, rev in cur_hyps.items() if old_hyps.get(hid) != rev]
    for hid, rev in delta_hyps:
        for ref in _revision_counterevidence_refs(conn, run_id, hid, rev):
            if ref not in known_cnt:
                new_cnt_refs.append(ref)

    if new_cnt_refs or new_cnt_reports:
        latest_ev = conn.execute(
            "SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        return {
            "status": "new_counterevidence",
            "event_id": latest_ev,
            "counterevidence_refs": list(dict.fromkeys(new_cnt_refs)),
            "counterevidence_reports": list(dict.fromkeys(new_cnt_reports)),
            "goal_version": goal_version,
        }
    return {
        "status": "recompute",
        "changed_hypotheses": [hid for hid, _ in delta_hyps],
        "changed_reports": delta_reports,
    }


def adopt(conn, run_id, task_id, lease_id, context_ref, decision_ref, decision, *, precomputed_by_claim=None):
    """Called in the same CAS transaction as the accepted decision and outbox."""
    if not conn.in_transaction:
        raise RuntimeError('claim adoption requires the decision adoption transaction')
    cited = set(decision['evidence_refs'])
    requested = cited | {ref for op in decision['ops'] for ref in op.get('claim_refs', ())}
    drafts = _drafts(conn, run_id, task_id, lease_id, context_ref, requested)
    run_class = conn.execute("SELECT json_extract(inputs_json,'$.inputs.study_class') FROM runs WHERE run_id=?",
                             (run_id,)).fetchone()[0]
    receipts = []
    for ref, draft in drafts.items():
        claim = {**draft['claim'], **draft.get('rendered_claim_fields', {})}
        previous = read_revision(conn, run_id, claim['previous_claim_ref']) if 'previous_claim_ref' in claim else None
        # Reuse precomputed historical evidence/counterevidence when available so commit stays short.
        if precomputed_by_claim and ref in precomputed_by_claim:
            entry = precomputed_by_claim[ref]
            inherited_evidence = list(entry.get("evidence") or ())
            inherited_counterevidence = list(entry.get("counterevidence") or ())
            inherited_counter_records = list(entry.get("counterevidence_records") or ())
        else:
            inherited_evidence, inherited_counterevidence, inherited_counter_records, _ = _collect_claim_chain(
                conn, run_id, claim, sources=draft.get('sources')
            )
        principal = draft['thread_id']
        # A source may have been withdrawn after staging. This runs inside adoption's CAS.
        claim_feedback.require_sources(conn, run_id, [s['artifact_ref'] for s in draft['sources']], principal)
        # Adoption's caller verifies the current Goal, graph head, task, scope and lease before this call.
        now = clock.now_iso()
        if previous:
            hid, parent = previous['hypothesis_id'], previous['revision']
            cur = conn.execute('UPDATE hypotheses SET head_revision=head_revision+1 WHERE run_id=? '
                               'AND hypothesis_id=? AND head_revision=?', (run_id, hid, parent))
            if cur.rowcount != 1:
                raise StaleRevision('claim has a newer revision; read its latest recorded interpretation')
        else:
            hid, parent = ids.new_id('hypothesis'), None
            conn.execute('INSERT INTO hypotheses (hypothesis_id,run_id,head_revision,created_by,created_at) '
                         'VALUES(?,?,1,?,?)', (hid, run_id, principal, now))
        revision = (parent or 0) + 1
        science = {'level': claim['level']}
        if 'chain_pairs' in claim:  # Preserve the published optional V6 claim dimension.
            science['chain_pairs'] = claim['chain_pairs']
        receipt = dict(schema=SCHEMA, hypothesis_id=hid, revision=revision, claim_revision_id=f'{hid}@{revision}',
                       claim_ref=ref, decision_id=decision_ref, decision_scope=draft['decision_scope'],
                       context_ref=draft['context_ref'], event_cursor=draft['event_cursor'],
                       criteria_sha256=ids.sha256_of_obj(claim['criteria']), source_records=draft['sources'],
                       inherited_evidence_refs=inherited_evidence,
                       inherited_counterevidence_refs=inherited_counterevidence,
                       **({'inherited_counterevidence': inherited_counter_records} if inherited_counter_records else {}),
                       science=science, **claim)
        if 'evidence_grade_receipt' in draft:
            receipt['evidence_grade_receipt'] = draft['evidence_grade_receipt']
        if 'scope_feedback' in draft:
            receipt['scope_feedback'] = draft['scope_feedback']
        event_id = store.append_event(conn, run_id=run_id, kind='v6.claim.adopted', actor=principal, subject_kind='hypothesis',
                           subject_id=hid, prev_revision=parent, new_revision=revision,
                           payload={'decision_ref': decision_ref, 'claim_revision_id': receipt['claim_revision_id'],
                                    'claim_ref': ref, 'evidence_refs': claim['evidence_refs'],
                                    **({'hypothesis_refs': claim['hypothesis_refs']} if claim.get('hypothesis_refs') else {}),
                                    'inherited_evidence_refs': inherited_evidence,
                                    'inherited_counterevidence_refs': inherited_counterevidence})
        if 'verified_metrics' in draft:
            for field in ('verified_metrics', 'qualitative_notes', 'statement_role'):
                receipt[field] = draft[field]
        if 'source_record_counts' in draft:
            receipt['source_record_counts'] = draft['source_record_counts']
        if 'metrics' in draft:
            receipt['metrics'] = draft['metrics']
            science['metric_refs'] = [metric['metric_ref'] for metric in draft['metrics']]
        if v621_policy.current(conn, run_id):
            from . import v622_propositions
            receipt["decision_delivery"] = v622_propositions.lead_delivery(conn, run_id, draft)
        if v62_maturity.enrolled(conn, run_id):
            receipt['science']['level_source'] = 'lead_proposal'
            v62_maturity.attach(conn, run_id, receipt, previous, draft.get('prediction_data'),
                                draft.get('prediction_method'), event_id)
            if v621_policy.enabled(conn, run_id):
                set_publication(receipt, proposed_level=claim['level'], proposal_ref=ref)
            # Capture any opposing refs newly attached by maturity/publication into audit lineage.
            pub_opposing = list((receipt.get('publication') or {}).get('opposing_refs') or ())
            mat_opposing = list((receipt.get('maturity') or {}).get('opposing_refs') or ())
            if pub_opposing or mat_opposing:
                receipt['inherited_counterevidence_refs'] = list(
                    dict.fromkeys([*receipt['inherited_counterevidence_refs'], *pub_opposing, *mat_opposing])
                )
        elif v621_policy.current(conn, run_id):
            proposed = claim["level"]
            published = proposed if proposed in ("open", "insufficient") else "insufficient"
            reason = "This direct summary has no prospective assessment. The Lead's interpretation is unverified."
            receipt["level"] = published
            receipt["lead_interpretation"] = {"status": "UNVERIFIED", "rationale": claim["rationale"],
                                             "proposed_level": proposed, "proposal_ref": ref}
            receipt["rationale"] = reason
            receipt["publication"] = {"policy": "gx.claim-publication/2", "scope": claim["scope"],
                "claim_revision_id": receipt["claim_revision_id"], "maturity": "unassessed", "direction": "undetermined",
                "level": published, "proposed_level": proposed, "proposal_ref": ref, "admissible_levels": ["open", "insufficient"],
                "supporting_refs": [], "opposing_refs": [], "reasons": [reason]}
            receipt["science"].update(level=published, level_source="gx.claim-publication/2", direction="undetermined")
        if run_class:
            receipt['study_class'] = run_class
        conn.execute('INSERT INTO hypothesis_revisions (hypothesis_id,revision,parent_revision,document_json,sha256,'
                     'author_principal,author_task_id,proposal_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                     (hid, revision, parent, ids.canonical_json(receipt), ids.sha256_of_obj(receipt), principal,
                      task_id, ref, now))
        receipts.append(receipt)
    return receipts
