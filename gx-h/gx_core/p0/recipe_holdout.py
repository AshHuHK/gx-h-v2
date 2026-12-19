"""Keep evaluation data out of development ports and grade actual target-side exposure."""
import json

from ..errors import SchemaInvalid
from . import manifest, recipe_archive


class Holdout:
    """Compare recorded material ancestry (including report handoffs) without reading its contents."""
    def __init__(self, conn, ref):
        self.conn = conn
        self.cache = {}
        self.held = self.ancestry(ref)

    def ancestry(self, ref):
        if not ref:
            return set()
        if ref in self.cache:
            return self.cache[ref]
        pending, seen, digests = [ref], set(), set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            if current in self.cache:
                digests.update(self.cache[current])
                continue
            row = self.conn.execute("SELECT run_id,sha256,job_id,kind FROM artifacts WHERE artifact_ref=?", (current,)).fetchone()
            if row is None:
                continue
            rid, sha, job, kind = row
            digests.add(sha)
            # A copied input can have another artifact ID while retaining its producer's bytes.
            pending.extend(r[0] for r in self.conn.execute(
                "SELECT artifact_ref FROM artifacts WHERE run_id=? AND sha256=? AND artifact_ref<>?", (rid, sha, current)))
            if job:
                record = manifest.read_manifest(self.conn, job, missing_ok=True)
                if record:
                    output = next((o for o in (record["completion"] or {}).get("outputs", ())
                                   if o["artifact_ref"] == current), {})
                    parents = output.get("source_inputs", record["admission"]["inputs"])
                    pending.extend(p["artifact_ref"] for p in parents)
            for receipt, in self.conn.execute("""SELECT json_extract(payload_json,'$.acquisition') FROM events
                    WHERE run_id=? AND kind='v6.observation.added' AND json_extract(payload_json,'$.artifact_ref')=?
                    AND json_type(payload_json,'$.acquisition')='object'""", (rid,current)):
                acquisition = json.loads(receipt)
                pending.extend(p["artifact_ref"] for key in ("data_refs","derived_from") for p in acquisition.get(key, ()))
            for parent, in self.conn.execute("""SELECT json_extract(p.value,'$.source_output.artifact_ref')
                    FROM events e,json_each(e.payload_json,'$.material_transfers') p
                    WHERE e.run_id=? AND e.kind='v6.research.successor_opened'
                      AND json_extract(p.value,'$.artifact_ref')=? AND json_type(p.value,'$.source_output.artifact_ref')='text'""", (rid,current)):
                pending.append(parent)
            if kind in ("v62_source_extraction", "v62_evidence_review"):
                pending.extend(r[0] for r in self.conn.execute("""SELECT s.blob_artifact_ref
                        FROM events e JOIN evidence v ON v.evidence_id=json_extract(e.payload_json,'$.evidence_id')
                        JOIN sources s ON s.source_id=v.source_id WHERE e.run_id=? AND e.subject_id=?
                        AND e.kind IN ('v62.source.extracted','v62.source.reviewed')""", (rid,current)))
            if kind == "derived_transform":
                if self.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'"
                ).fetchone():
                    for parents_raw, in self.conn.execute(
                        "SELECT parent_refs_json FROM p0_derived_transforms WHERE run_id=? AND artifact_ref=?",
                        (rid, current),
                    ):
                        pending.extend(json.loads(parents_raw))
            if kind == "module_report_bundle":
                report = self.conn.execute("""SELECT r.receipt_json,m.grant_json,m.module_instance_id
                        FROM v62_module_reports r JOIN v62_modules m USING(module_instance_id)
                        WHERE r.report_ref=?""", (current,)).fetchone()
                if report:
                    receipt, grant = (json.loads(v) for v in report[:2])
                    pending.extend(receipt["source_refs"])
                    pending.extend(grant["input_refs"])
                    # Uncited reads may still influence an author's interpretation.
                    pending.extend(r[0] for r in self.conn.execute("""SELECT s.value FROM events e,
                        json_each(e.payload_json,'$.source_refs') s WHERE e.run_id=? AND e.subject_id=?
                        AND e.kind='v62.module.tool_completed' AND e.event_id<?""",
                        (rid, report[2], receipt["event_id"])))
        self.cache[ref] = digests
        return digests

    def overlaps(self, ref):
        return not self.held.isdisjoint(self.ancestry(ref))

    def require_development(self, refs):
        if any(self.overlaps(ref) for ref in refs):
            raise SchemaInvalid("The evaluation holdout requires distinct bytes and independent sources. "
                                "Remove its original, derivative or report from development inputs.")


def check_ports(definition, evaluation):
    held, target = evaluation["holdout_input"], evaluation["step"]
    steps = {step["slot"]: step for step in definition["steps"]}
    if (target not in steps or held not in definition["inputs"] or len(definition["inputs"]) < 2
            or {"input": held} not in steps[target]["inputs"]):
        raise SchemaInvalid("Keep the named holdout exclusive to its separate evaluation step")
    # The final Lead decision or Join can inspect evaluation results. Every other
    # executable slot is a development stage, including ordinary research modules.
    for producer in [*steps.values(), *definition.get("macro", {}).get("modules", ())]:
        if producer["slot"] == target:
            continue
        if (target in producer.get("depends_on", ()) or any(
                port.get("input") == held or port.get("step") == target for port in producer["inputs"])):
            raise SchemaInvalid("A development step or module cannot receive the holdout or its evaluation output. "
                                "Send evaluation evidence to the final decision or Join.")


def _brief_contents(packet):
    def topic_sources(entries):
        for entry in entries:
            if entry.get("interpretation") or entry.get("question"):
                yield from entry.get("original_source_refs", entry.get("source_refs", ()))

    for obs in packet.get("observations", ()):
        if "observation" in obs or obs.get("verified_metrics") or obs.get("endpoint_rows"):
            yield obs.get("artifact_ref")
    for report in packet.get("module_reports", ()):
        if any(report.get(k) for k in ("findings", "counterevidence", "researcher_message", "endpoint_rows", "verified_metrics")):
            yield report.get("report_ref")
    yield from topic_sources(packet.get("research_topic_findings", ()))
    for page in packet.get("research_topics", ()):
        yield from topic_sources(page["entries"])
    if "topic" in packet:
        yield from topic_sources(packet.get("entries", ()))


def _view_exposures(conn, rid, ref, rv_schema, s_kind, ptr):
    if rv_schema == "gx.artifact.json_index/1" and s_kind == "fixed_schema":
        return
    yield ref
    if rv_schema not in ("gx.artifact.json_projection/1", "gx.artifact.json_index/1"):
        return
    row = conn.execute("SELECT kind FROM artifacts WHERE run_id=? AND artifact_ref=?", (rid, ref)).fetchone()
    if not row or row[0] != "research_brief":
        return
    from ..artifacts import ArtifactService
    from . import evidence_delivery
    try:
        doc = ArtifactService(conn).read_json(ref)
        target = evidence_delivery.resolve_json_pointer(doc, ptr or "")
    except Exception:
        return
    toks = [t.replace("~1", "/").replace("~0", "~") for t in ptr[1:].split("/")] if ptr else []
    if not toks:
        yield from _brief_contents(doc)
    elif toks[0] in ("observations", "module_reports", "research_topic_findings", "research_topics") and isinstance(doc.get(toks[0]), list):
        sec = doc[toks[0]]
        yield from _brief_contents({toks[0]: [sec[int(toks[1])]] if len(toks) >= 2 and toks[1].isdigit() and int(toks[1]) < len(sec) else sec})
    elif isinstance(target, dict):
        yield from _brief_contents(target)


def _brief_exposures(conn, rid):
    from hashlib import sha256
    from . import v6_native
    for body, digest in conn.execute("""SELECT DISTINCT r.brief,d.text_sha256 FROM p0_roots r
             JOIN p0_root_deliveries d USING(run_id,thread_id) WHERE r.run_id=? AND d.state='acknowledged'
               AND d.method='turn/start'""", (rid,)):
        if body.startswith(v6_native.PREFIX) and sha256(body.encode()).hexdigest() == digest:
            yield from _brief_contents(json.loads(body[len(v6_native.PREFIX):]))
    for body, in conn.execute("""SELECT c.result_json FROM p0_roots r JOIN p0_v6_native_calls n USING(thread_id)
            JOIN p0_root_calls c USING(thread_id,turn_id,call_id) LEFT JOIN artifacts a ON
               a.artifact_ref=json_extract(n.request_json,'$.arguments.ref') AND a.run_id=r.run_id
            WHERE r.run_id=? AND (json_extract(n.request_json,'$.tool') IN ('gx_task_context','gx_send_research_hint') OR
               (json_extract(n.request_json,'$.tool')='gx_read_artifact' AND a.kind='research_brief'
                AND json_type(n.request_json,'$.arguments.offset') IS NULL
                AND coalesce(json_extract(c.result_json,'$.schema'),'') NOT IN ('gx.artifact.json_index/1','gx.artifact.json_projection/1')))""", (rid,)):
        packet = json.loads(body)
        if isinstance(packet, dict):
            yield from _brief_contents(packet)


def _exposure_refs(conn, rid):
    for tool, ref, rv_schema, s_kind, ptr in conn.execute("""SELECT DISTINCT json_extract(n.request_json,'$.tool'),
           CASE json_extract(n.request_json,'$.tool')
             WHEN 'gx_read_artifact' THEN json_extract(n.request_json,'$.arguments.ref')
             ELSE json_extract(n.request_json,'$.arguments.source_ref') END,
           json_extract(c.result_json,'$.schema'), json_extract(c.result_json,'$.structure_kind'),
           coalesce(json_extract(c.result_json,'$.json_pointer'), json_extract(c.result_json,'$.pointer'))
           FROM p0_roots r JOIN p0_v6_native_calls n USING(thread_id) JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
           WHERE r.run_id=? AND (json_extract(n.request_json,'$.tool')='gx_read_artifact'
             OR (json_extract(n.request_json,'$.tool')='gx_read_source'
                 AND (json_type(c.result_json,'$.receipt_id')='text' OR json_array_length(c.result_json,'$.segments_read')>0)))""", (rid,)):
        yield from (_view_exposures(conn, rid, ref, rv_schema, s_kind, ptr) if tool == "gx_read_artifact" else (ref,))
    yield from (r[0] for r in conn.execute("""SELECT DISTINCT json_extract(p.value,'$.source_ref')
           FROM events e,json_each(e.payload_json,'$.endpoints') p WHERE e.run_id=? AND e.kind='v623.endpoints.received'""", (rid,)))
    for ref, rv_schema, s_kind, ptr in conn.execute("""SELECT subject_id, json_extract(payload_json,'$.read_view'),
           json_extract(payload_json,'$.structure_kind'),
           coalesce(json_extract(payload_json,'$.json_pointer'), json_extract(payload_json,'$.pointer'))
           FROM events WHERE run_id=? AND kind='v6.child.artifact_read'""", (rid,)):
        yield from _view_exposures(conn, rid, ref, rv_schema, s_kind, ptr)
    yield from (r[0] for r in conn.execute("""SELECT DISTINCT subject_id FROM events WHERE run_id=?
           AND kind='v6.child.source_read' AND json_type(payload_json,'$.segment_id')='text'
           AND (json_type(payload_json,'$.delivered_segments') IS NULL OR json_array_length(payload_json,'$.delivered_segments')>0)""", (rid,)))
    yield from _brief_exposures(conn, rid)
    # A prior computation on these data also precludes a first independent evaluation,
    # including a completed evaluation which the current actor has not opened.
    yield from (r[0] for r in conn.execute("""SELECT DISTINCT json_extract(i.value,'$.artifact_ref')
           FROM jobs j JOIN p0_execution_manifests m USING(job_id),json_each(m.admission_json,'$.inputs') i
           WHERE j.run_id=?""", (rid,)))
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'"
    ).fetchone():
        yield from (r[0] for r in conn.execute("""SELECT DISTINCT p.value
               FROM p0_derived_transforms t, json_each(t.parent_refs_json) p
               WHERE t.run_id=?""", (rid,)))


def assessment(conn, rid, definition, ref):
    from . import recipe_stages
    history = recipe_stages.evaluation_material(conn, definition, ref)
    reasons = []
    if history != "differs_from_source_evaluation":
        reasons.append(history)
    material = Holdout(conn, ref)
    if history == "differs_from_source_evaluation" and material.overlaps(recipe_stages.source_evaluation_ref(conn, definition)):
        reasons.append("shares_source_evaluation_material")
    if any(material.overlaps(seen) for seen in _exposure_refs(conn, rid)):
        reasons.append("prior_target_exposure")
    return {"material_history": history, "classification": "exploratory" if reasons else "confirmatory", "reasons": reasons}


def at_admission(conn, rid, node_id):
    """Freeze after all dependencies and reviews, just before the independent Job can see the data."""
    row = conn.execute(f"""SELECT s.definition_json,n.spec_json FROM v6_nodes n JOIN {recipe_archive.RECORDS} s
            ON s.reference=json_extract(n.spec_json,'$.recipe_decision.recipe')
            AND s.digest=json_extract(n.spec_json,'$.recipe_decision.digest')
            WHERE n.node_id=? AND n.run_id=? AND json_type(s.definition_json,'$.evaluation')='object'
              AND json_extract(s.definition_json,'$.evaluation.step')=json_extract(n.spec_json,'$.recipe_decision.step')""",
            (node_id,rid)).fetchone()
    if not row:
        return None
    from ..capabilities import contract as capability_contract
    definition, spec = map(json.loads, row)
    evaluation = definition["evaluation"]
    step = next(s for s in definition["steps"] if s["slot"] == evaluation["step"])
    index = step["inputs"].index({"input": evaluation["holdout_input"]})
    edges = capability_contract.spec_input_edges(spec)
    return {**evaluation, **assessment(conn, rid, definition, edges[index].ref)}


def admitted(conn, node_id):
    row = conn.execute("""SELECT json_extract(m.admission_json,'$.recipe_evaluation') FROM v6_nodes n
            JOIN p0_execution_manifests m USING(job_id) WHERE n.node_id=?""", (node_id,)).fetchone()
    if not row:
        return None
    if row[0]:
        return json.loads(row[0])
    return {"classification": "unrecorded", "reasons": ["historical_admission_without_holdout_grade"]}


def check_adopted_module(conn, rid, key, module_id, refs):
    """Protect a logical development slot before commissioning its actual expanded report inputs."""
    from . import research_joins
    if not key.startswith("recipe-"):
        return
    instance_key, _, slot = key.removeprefix("recipe-").partition("-")
    record = research_joins.lookup(conn, rid, "recipe-" + instance_key, 1)
    instance = (record or {}).get("instance")
    if not instance or instance["modules"].get(slot) != module_id:
        return
    row = conn.execute(f"""SELECT json_extract(definition_json,'$.evaluation.holdout_input') FROM {recipe_archive.RECORDS}
            WHERE reference=? AND digest=?""", (instance["recipe"], instance["digest"])).fetchone()
    if row and row[0]:
        Holdout(conn, instance["inputs"][row[0]]).require_development(refs)
