"""Bind a Lead decision's stated use of concrete endpoints to what reached that actor."""
import json
import re

from ..artifacts.service import ArtifactService
from ..errors import SchemaInvalid, ScopeDenied


FIELDS = ("comparison_plan", "comparison_id", "disposition", "metric_refs", "affected_scope", "stop_reason")
INCOMPLETE_STOPS = {"UNREAD_EVIDENCE", "INSUFFICIENT_DATA", "BUDGET", "TIME_LIMIT", "OPERATOR"}
MAX_MISSING_FIELDS = 16

_SUBJECT_SCOPE_KEYS = (
    "sequence",
    "binder_sequence",
    "candidate",
    "candidate_id",
    "member_id",
    "specimen",
    "variant",
    "design_id",
    "pdb_id",
    "accession",
    "input_id",
    "structure_id",
    "name",
)
_GENERIC_SUBJECT_TOKENS = frozenset({
    "TARGET", "COHORT", "DESIGN", "MODEL", "DEFAULT", "CANDIDATE", "NONE", "NULL",
    "TRUE", "FALSE", "UNKNOWN", "RUN", "JOB", "OUTPUT", "RESULT", "SUMMARY",
})
_METRIC_PLACEHOLDER_RE = re.compile(r"\{\{metric:([^:}]+):([^}]+)\}\}")
_ROW_CITATION_RE = re.compile(r"\b(gxa_[A-Za-z0-9_-]+)#([A-Za-z0-9_.-]+)\b")
_CLAUSE_SPLIT_RE = re.compile(r"[。！？.!?\n;；]+")
_QUANT_VALUE_RE = re.compile(
    r"(?:"
    r"\b\d+\.\d+\s*(?:Å|angstrom|nm|kcal|kJ|%|eV|ms|μM|uM|nM|mM|pM)\b"
    r"|\d+(?:\.\d+)?\s*(?:Å|埃)"
    r"|\b\d+/\d+\b"
    r"|(?:RMSD|pLDDT|ipTM|pTM|PAE|gPDE|ddG|ΔΔG|IC50|Kd|Ki|Tm|coverage|clash|closure|bond|距离|偏差|键长|覆盖|得分|接触数)\s*[:=：为是约\s]{0,6}\d+(?:\.\d+)?"
    r")",
    re.IGNORECASE,
)
_CAND_POINTER_RE = re.compile(r"^/(?:candidates|entries|members)/(\d+)(?:/|$)")


def prepare(conn, task, *, metric_details=None):
    """Read immutable published outputs outside the writer, within the frozen task's scope."""
    from . import v623_endpoints

    rid, visible = task["run_id"], task["visible_refs_json"]
    rows = conn.execute("""
        WITH visible(ref) AS (SELECT value FROM json_each(?))
        SELECT m.report_ref AS ref FROM visible
          JOIN v62_module_reports m ON m.report_ref=visible.ref
          JOIN v62_modules owner USING(module_instance_id)
          WHERE m.run_id=? AND owner.goal_version=?
        UNION ALL
        SELECT a.artifact_ref FROM visible JOIN artifacts a ON a.artifact_ref=visible.ref
          WHERE a.run_id=? AND a.origin='JOB_OUTPUT' AND a.published=1
        ORDER BY ref""", (visible, rid, task["goal_version"], rid)).fetchall()
    by_source, aliases = {}, {}
    for row in rows:
        source = row["ref"]
        metrics = v623_endpoints.registered(conn, rid, source)
        if not metrics:
            continue
        by_source[source] = {metric["metric_ref"] for metric in metrics}
        if metric_details is not None:
            metric_details.update((m["metric_ref"], m) for m in metrics)
        compact = v623_endpoints.compact_rows(metrics, source_ref=source)
        for metric, short in zip(metrics, compact, strict=True):
            aliases[source + "#" + short["key"]] = metric["metric_ref"]
    return by_source, aliases


def resolve_delivered(conn, task, root, turn, decision, inventory, *, received_metrics=None, metric_details=None):
    """Resolve each selected wire key or unique delivered source#metric_id against its delivered source."""
    from . import v623_endpoints, v623_exposure

    by_source, aliases = inventory
    proofs = v623_exposure.received(conn, run_id=root["run_id"], task_id=task["task_id"],
                                    lease_id=root["lease_id"], thread_id=root["thread_id"], turn_id=turn,
                                    aliases=aliases, by_source=True)
    delivered = {key: proof for key, proof in proofs.items() if key[1] in by_source.get(key[0], ())}
    if received_metrics is not None:
        received_metrics.update((ref, proof) for (_, ref), proof in delivered.items())

    # Lazily resolve metric_id ONLY for sources that already have delivered rows.
    source_metric_ids = {}

    def _metric_id_for(source, ref):
        if metric_details and ref in metric_details:
            return metric_details[ref].get("metric_id")
        if source not in source_metric_ids:
            registered = v623_endpoints.registered(conn, root["run_id"], source)
            source_metric_ids[source] = {m["metric_ref"]: m.get("metric_id") for m in registered}
        return source_metric_ids[source].get(ref)

    sources = set(decision.get("evidence_refs", ()))
    selected = {}
    for citation in decision.get("metric_refs", ()):
        matches = [(source, ref) for source, ref in delivered
                   if citation == ref or aliases.get(source + "#" + citation) == ref or
                   (citation.startswith(source + "#") and aliases.get(citation) == ref)]
        if len(matches) > 1 and sources:
            scoped = [key for key in matches if key[0] in sources]
            if scoped:
                matches = scoped
        # Auto-bind unique human-readable source#<metric_id> strictly within that source's delivered rows.
        if not matches and isinstance(citation, str) and "#" in citation:
            src_part, suffix = citation.rsplit("#", 1)
            if src_part and suffix:
                id_matches = [
                    (source, ref) for source, ref in delivered
                    if source == src_part and _metric_id_for(source, ref) == suffix
                ]
                if len(id_matches) == 1:
                    matches = id_matches
                elif len(id_matches) > 1:
                    choices = {
                        alias for alias, ref in aliases.items()
                        if (alias.rsplit("#", 1)[0], ref) in id_matches
                    }
                    raise SchemaInvalid(
                        "Multiple delivered rows on this source share that metric name; choose a delivered cite (source#key)",
                        details={"reason": "endpoint_ambiguous", "field": "metric_refs",
                                 "options": sorted(choices)},
                    )
        if not matches:
            raise ScopeDenied("Select a row delivered to this Lead, or read the source's endpoint page first",
                              details={"reason": "endpoint_not_received", "field": "metric_refs",
                                       "citation": citation})
        if len(matches) > 1:
            choices = {key for key, ref in aliases.items() if (key.rsplit("#", 1)[0], ref) in matches}
            raise SchemaInvalid("Choose the intended delivered source and row",
                                details={"reason": "endpoint_ambiguous", "field": "metric_refs",
                                         "options": sorted(choices)})
        key, = matches
        source, ref = key
        if ref in selected:
            raise SchemaInvalid("Select each concrete endpoint once",
                                details={"reason": "duplicate_endpoint", "field": "metric_refs"})
        selected[ref] = delivered[key]
    if "metric_refs" in decision:
        decision["metric_refs"] = list(selected)
        decision["evidence_refs"] = list(dict.fromkeys([*decision["evidence_refs"],
                                                       *(p["source_ref"] for p in selected.values())]))
    return selected


def _normalize_subject_token(value):
    if not isinstance(value, str):
        return None
    tok = value.strip().upper()
    if len(tok) < 3 or tok.isdigit() or tok in _GENERIC_SUBJECT_TOKENS:
        return None
    return tok


def _extract_subject_index(conn, run_id, metric_details, by_source):
    """Map visible metrics and sources to their unambiguous candidate/specimen object identities."""
    assets = ArtifactService(conn)
    artifact_docs = {}

    def _load_doc(art_ref):
        if art_ref in artifact_docs:
            return artifact_docs[art_ref]
        doc = None
        try:
            meta = assets.describe(art_ref)
            if meta.get("run_id") == run_id and int(meta.get("bytes") or 0) <= 2 * 1024 * 1024:
                raw = assets.read_bytes(art_ref)
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    doc = parsed
        except Exception:
            doc = None
        artifact_docs[art_ref] = doc
        return doc

    metric_to_objs = {}
    obj_tokens = {}  # obj_key -> set of raw tokens

    for metric_ref, metric in (metric_details or {}).items():
        if not isinstance(metric, dict):
            continue
        objs_for_metric = set()
        art_ref = metric.get("artifact_ref")
        doc = _load_doc(art_ref) if art_ref else None
        cands = None
        if isinstance(doc, dict):
            for key in ("candidates", "entries", "members"):
                if isinstance(doc.get(key), list) and doc[key] and all(isinstance(x, dict) for x in doc[key]):
                    cands = doc[key]
                    break
        if cands:
            selected_cands = None
            for sel_val in (metric.get("selectors") or {}).values():
                if isinstance(sel_val, str):
                    m = _CAND_POINTER_RE.match(sel_val)
                    if m:
                        idx = int(m.group(1))
                        if 0 <= idx < len(cands):
                            selected_cands = [cands[idx]]
                            break
            if selected_cands is None:
                selected_cands = cands if len(cands) > 1 else [cands[0]]
            for cand in selected_cands:
                seq = _normalize_subject_token(cand.get("sequence") or cand.get("binder_sequence"))
                cid = _normalize_subject_token(cand.get("candidate_id") or cand.get("design_id") or cand.get("id"))
                name = _normalize_subject_token(cand.get("name") or cand.get("label") or cand.get("variant"))
                primary = seq or cid or name
                if primary:
                    objs_for_metric.add(primary)
                    toks = obj_tokens.setdefault(primary, set())
                    for t in (seq, cid, name):
                        if t:
                            toks.add(t)
        if not objs_for_metric:
            scope = metric.get("scope") or {}
            if isinstance(scope, dict):
                raw_scope_tokens = []
                for key in _SUBJECT_SCOPE_KEYS:
                    tok = _normalize_subject_token(scope.get(key))
                    if tok:
                        raw_scope_tokens.append(tok)
                if raw_scope_tokens:
                    primary = raw_scope_tokens[0]
                    objs_for_metric.add(primary)
                    obj_tokens.setdefault(primary, set()).update(raw_scope_tokens)
        if objs_for_metric:
            metric_to_objs[metric_ref] = frozenset(objs_for_metric)

    # Retain only tokens that unambiguously identify a single candidate/specimen object in this Run.
    token_owners = {}
    for obj_key, toks in obj_tokens.items():
        for tok in toks:
            token_owners.setdefault(tok, set()).add(obj_key)
    token_to_obj = {tok: next(iter(owners)) for tok, owners in token_owners.items() if len(owners) == 1}

    source_to_objs = {}
    for source, mrefs in (by_source or {}).items():
        objs = set()
        for mref in mrefs:
            objs.update(metric_to_objs.get(mref, ()))
        if objs:
            source_to_objs[source] = frozenset(objs)
    return metric_to_objs, source_to_objs, token_to_obj, set(obj_tokens)


def _mentioned_objects(text, token_to_obj):
    if not text or not token_to_obj:
        return set()
    found = set()
    for tok, obj in token_to_obj.items():
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", text, re.IGNORECASE):
            found.add(obj)
    return found


def _clause_has_quantitative_claim(clause, selected_displays):
    if not clause:
        return False
    if _METRIC_PLACEHOLDER_RE.search(clause) or _ROW_CITATION_RE.search(clause):
        return True
    if _QUANT_VALUE_RE.search(clause):
        return True
    for disp in selected_displays:
        if disp and len(disp) >= 3 and disp in clause:
            return True
    return False


def verify_cross_candidate_attribution(conn, run_id, decision, selected, metric_details, inventory):
    """Prevent citing Candidate A's delivered measurement to prove Candidate B's quantitative closeout claim."""
    if not selected or decision.get("stop_reason") in INCOMPLETE_STOPS:
        return
    if not any(op.get("op") == "close_run" for op in decision.get("ops", ())):
        return
    by_source, _ = inventory
    metric_to_objs, source_to_objs, token_to_obj, all_objs = _extract_subject_index(
        conn, run_id, metric_details, by_source
    )
    if len(all_objs) < 2 or not token_to_obj:
        return
    selected_objs = set().union(*(metric_to_objs.get(ref, ()) for ref in selected))
    if not selected_objs:
        return
    selected_displays = set()
    for ref in selected:
        detail = (metric_details or {}).get(ref) or {}
        disp = detail.get("display")
        if isinstance(disp, str) and disp.strip():
            selected_displays.add(disp.strip())
            num_head = disp.strip().split()[0]
            if len(num_head) >= 3 and any(ch.isdigit() for ch in num_head):
                selected_displays.add(num_head)

    texts = []
    for raw in (
        decision.get("rationale"),
        *(op.get("reason") for op in decision.get("ops", ()) if op.get("op") == "close_run"),
    ):
        if isinstance(raw, str) and raw.strip() and raw.strip() not in texts:
            texts.append(raw.strip())
    if not texts:
        return

    def _reject():
        raise SchemaInvalid(
            "A direct quantitative conclusion for a candidate or specimen must select a delivered metric "
            "belonging to that same object rather than borrowing another candidate's measurement.",
            details={"reason": "cross_candidate_metric_mismatch", "field": "metric_refs"},
        )

    any_quant = False
    all_quant_objs = set()
    for text in texts:
        for clause in _CLAUSE_SPLIT_RE.split(text):
            clause = clause.strip()
            if not clause:
                continue
            clause_objs = _mentioned_objects(clause, token_to_obj)
            # 1) Explicit {{metric:<src>:<metric_id>}} attached to a different candidate in the same clause.
            for m in _METRIC_PLACEHOLDER_RE.finditer(clause):
                src = m.group(1).strip()
                mid = m.group(2).strip()
                ref_objs = set()
                for mref in by_source.get(src, ()):
                    det = (metric_details or {}).get(mref) or {}
                    if det.get("metric_id") == mid:
                        ref_objs.update(metric_to_objs.get(mref, ()))
                if not ref_objs:
                    ref_objs = set(source_to_objs.get(src, ()))
                if ref_objs and clause_objs and not (clause_objs & ref_objs):
                    _reject()
            # 2) Explicit source#key row citation attached to a different candidate in the same clause.
            for m in _ROW_CITATION_RE.finditer(clause):
                src = m.group(1).strip()
                ref_objs = set(source_to_objs.get(src, ()))
                if ref_objs and clause_objs and not (clause_objs & ref_objs):
                    _reject()
            # 3) Direct quantitative claim in a clause naming only candidate(s) with no selected metric_refs.
            if _clause_has_quantitative_claim(clause, selected_displays):
                any_quant = True
                if clause_objs:
                    all_quant_objs.update(clause_objs)
                    if not (clause_objs & selected_objs):
                        _reject()
    if any_quant:
        if all_quant_objs and not (all_quant_objs & selected_objs):
            _reject()
        all_mentioned = _mentioned_objects("\n".join(texts), token_to_obj)
        if all_mentioned and not (all_mentioned & selected_objs):
            _reject()


def lead_read_sources(conn, task, root):
    """Return sources previously delivered or read by a Run Lead under the same Goal version."""
    from . import v623_exposure

    run_id = root["run_id"] if hasattr(root, "keys") and "run_id" in root.keys() else None
    goal_version = task["goal_version"] if hasattr(task, "keys") and "goal_version" in task.keys() else None
    if not run_id:
        return set()
    read_refs = set()
    # 1) Any endpoint delivery event on a Run-scope Lead task of the same Goal version with acknowledged turn.
    if goal_version is not None:
        rows = conn.execute(
            """SELECT e.payload_json FROM events e
               JOIN v6_decision_tasks t ON t.run_id=e.run_id
                 AND t.task_id=json_extract(e.payload_json,'$.task_id')
               WHERE e.run_id=? AND e.kind=? AND t.scope='run' AND t.goal_version=?
                 AND EXISTS (SELECT 1 FROM p0_root_deliveries d
                             WHERE d.run_id=e.run_id AND d.thread_id=e.actor
                               AND d.turn_id=json_extract(e.payload_json,'$.turn_id')
                               AND d.method='turn/start' AND d.state='acknowledged')""",
            (run_id, v623_exposure.EVENT, goal_version),
        ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row[0])
            except Exception:
                continue
            for ep in payload.get("endpoints") or ():
                src = ep.get("source_ref")
                if isinstance(src, str) and src:
                    read_refs.add(src)
        # 2) Any completed gx_read_artifact call by a Run-scope Lead under the same Goal version.
        call_rows = conn.execute(
            """SELECT json_extract(n.request_json,'$.arguments.ref') AS ref, c.result_json
               FROM p0_v6_native_calls n
               JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
               JOIN p0_roots r ON r.thread_id=n.thread_id AND r.run_id=?
               JOIN v6_decision_tasks t ON t.task_id=r.task_id AND t.run_id=r.run_id
               WHERE t.scope='run' AND t.goal_version=?
                 AND json_extract(n.request_json,'$.tool')='gx_read_artifact'
                 AND json_extract(n.request_json,'$.arguments.ref') IS NOT NULL""",
            (run_id, goal_version),
        ).fetchall()
        for row in call_rows:
            ref = row[0]
            if not isinstance(ref, str) or not ref:
                continue
            try:
                body = json.loads(row[1]) if row[1] else None
            except Exception:
                body = None
            if isinstance(body, dict) and not body.get("error") and not body.get("decision_refusal"):
                read_refs.add(ref)
    return read_refs


def _has_direct_quantitative_assertion(decision, source_ref):
    """True when the closing text makes a direct quantitative reference to source_ref."""
    texts = [
        decision.get("rationale") or "",
        *(op.get("reason") or "" for op in decision.get("ops", ()) if op.get("op") == "close_run"),
    ]
    combined = "\n".join(t for t in texts if isinstance(t, str))
    if not combined:
        return False
    if f"{{{{metric:{source_ref}:" in combined or f"{source_ref}#" in combined:
        return True
    if source_ref in combined:
        for clause in _CLAUSE_SPLIT_RE.split(combined):
            if source_ref in clause and _QUANT_VALUE_RE.search(clause):
                return True
    return False


def verify(conn, task, root, turn, decision, inventory, *, closing, selected=None,
           claim_covered_refs=None, read_process_refs=None):
    """Fence actor receipts and resolve explicit citations inside the adoption transaction."""
    from . import v623_exposure

    by_source, aliases = inventory
    all_refs = set().union(*by_source.values())
    deliveries = v623_exposure.received(conn, run_id=root["run_id"], task_id=task["task_id"],
                                        lease_id=root["lease_id"], thread_id=root["thread_id"], turn_id=turn,
                                        aliases=aliases, by_source=selected is not None)
    if selected is None:
        exposures = deliveries
    else:
        exposures = {ref: proof for (source, ref), proof in deliveries.items() if ref in by_source.get(source, ())}
        # Keep the exact source/official delivery selected in prepare. A second delivery
        # of the same immutable endpoint via another report cannot substitute for it.
        for ref, proof in selected.items():
            current = deliveries.get((proof["source_ref"], ref))
            if current is None or current["event_id"] < proof["event_id"]:
                raise ScopeDenied("The selected endpoint delivery is no longer in the deciding Lead's scope",
                                  details={"reason": "endpoint_not_received", "field": "metric_refs"})
        exposures.update(selected)
    received = {ref for ref, proof in exposures.items() if ref in by_source.get(proof["source_ref"], ())}
    used = set()
    for citation in decision.get("metric_refs", []):
        ref = aliases.get(citation, citation)
        if ref not in all_refs:
            raise ScopeDenied("The decision cites an endpoint outside this Goal's frozen Lead scope")
        if ref not in received:
            raise ScopeDenied("The cited endpoint must reach this Lead in a brief or successful endpoint read",
                              details={"metric_ref": ref, "reason": "endpoint_not_received"})
        if ref in used:
            raise SchemaInvalid("Multiple citations resolve to the same concrete endpoint")
        used.add(ref)
    stop_reason = decision.get("stop_reason")
    if stop_reason is not None and not closing:
        raise SchemaInvalid("A stop reason belongs to a decision that closes the Run")
    unread = all_refs - received
    cited_sources = by_source.keys() & set(decision["evidence_refs"])
    missing = {ref for ref in cited_sources if not used.intersection(by_source[ref])}
    inherited_process_refs = set()
    if closing and missing and stop_reason not in INCOMPLETE_STOPS and claim_covered_refs:
        covered = set(claim_covered_refs)
        known_read = set(read_process_refs or ())
        for ref in list(missing):
            if ref not in covered:
                continue
            was_read = bool(received.intersection(by_source[ref])) or (ref in known_read)
            if was_read and not _has_direct_quantitative_assertion(decision, ref):
                missing.remove(ref)
                inherited_process_refs.add(ref)
    if closing and missing and stop_reason not in INCOMPLETE_STOPS:
        positions = [i for i, ref in enumerate(decision["evidence_refs"]) if ref in missing]
        fields = [f"evidence_refs[{i}]" for i in positions[:MAX_MISSING_FIELDS]]
        details = {"reason": "endpoint_use_unspecified", "source_refs": sorted(missing),
                   "field": fields[0], "missing_fields": fields}
        if len(positions) > len(fields):
            details["more_missing_fields"] = len(positions) - len(fields)
        raise SchemaInvalid("For each listed source you used, keep it in evidence_refs and add a received "
                            "endpoint (source#row) from it to metric_refs. Drop unused sources from evidence_refs. "
                            "For an incomplete close, give the applicable stop_reason.", details=details)
    if closing and stop_reason == "UNREAD_EVIDENCE" and not unread:
        raise SchemaInvalid("An unread-evidence stop requires a published endpoint this Lead has not received")
    result = {"received_metric_refs": sorted(received), "used_metric_refs": sorted(used),
              "unread_metric_refs": sorted(unread),
              "receipts": {ref: exposures[ref] for ref in sorted(received)},
              **({"stop_reason": stop_reason} if stop_reason else {})}
    if inherited_process_refs:
        result["inherited_process_refs"] = sorted(inherited_process_refs)
    return result
