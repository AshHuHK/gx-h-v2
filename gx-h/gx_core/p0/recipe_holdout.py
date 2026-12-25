"""Keep evaluation data out of development ports and grade actual target-side exposure."""
import json
import re

from ..errors import SchemaInvalid
from . import manifest, recipe_archive

_UNVERIFIED_EXPOSURE = object()
_BRIEF_LIST_KEYS = (
    "observations",
    "module_reports",
    "module_report_index",
    "research_topic_findings",
    "research_topics",
    "entries",
)
_CONTINUITY_LIST_KEYS = ("open_questions_to_verify", "newly_arrived_answers")
_EXPOSURE_KEYS = (*_BRIEF_LIST_KEYS, "continuity_context")
_LOCATOR_ONLY_FIELDS = frozenset({
    "kind",
    "module_instance_id",
    "module_id",
    "module_version",
    "round",
    "version",
    "goal_version",
    "report_ref",
    "author_kind",
    "evidence_status",
    "gaps_attribution",
    "gaps_count",
    "next_steps_count",
    "status",
    "applicability",
    "truncated",
    "pending_endpoints",
    "endpoint_total",
    "read_guide",
    "artifact_refs",
    "artifact_refs_omitted",
    "delivered_artifacts",
    "has_counterevidence",
    "node_id",
    "job_id",
    "branch_id",
    "flag_ref",
    "origin_kind",
    "fingerprint",
    "event_id",
    "gap_ref",
    "communication",
    "capability",
    "guidance_id",
    "result_ref",
    "source_refs",
    "located_segments",
    "comparison_endpoint_keys",
})
_WS = re.compile(r"\S")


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


def _nonempty_str(val) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _continuity_open_item_refs(item):
    if not isinstance(item, dict):
        yield _UNVERIFIED_EXPOSURE
        return
    if item.get("kind") == "module_report_gap":
        has_prose = _nonempty_str(item.get("description")) or _nonempty_str(item.get("question"))
        if has_prose:
            rref = item.get("report_ref")
            yield rref if _nonempty_str(rref) else _UNVERIFIED_EXPOSURE


def _continuity_answer_item_refs(item):
    if not isinstance(item, dict):
        yield _UNVERIFIED_EXPOSURE
        return
    kind = item.get("kind")
    if kind == "substantive_counterevidence" and _nonempty_str(item.get("summary")):
        emitted = False
        for k in ("report_ref", "flag_ref"):
            if _nonempty_str(item.get(k)):
                yield item[k]
                emitted = True
        srefs = item.get("source_refs")
        if isinstance(srefs, list):
            for sr in srefs:
                if _nonempty_str(sr):
                    yield sr
                    emitted = True
        if not emitted:
            yield _UNVERIFIED_EXPOSURE
    elif kind == "consultation_answer" and _nonempty_str(item.get("answer")):
        emitted = False
        if _nonempty_str(item.get("report_ref")):
            yield item["report_ref"]
            emitted = True
        srefs = item.get("source_refs")
        if isinstance(srefs, list):
            for sr in srefs:
                if _nonempty_str(sr):
                    yield sr
                    emitted = True
        if not emitted:
            yield _UNVERIFIED_EXPOSURE


def _brief_contents(packet):
    """Yield disclosed artifact refs from a packet; malformed exposure structures yield _UNVERIFIED_EXPOSURE."""
    if not isinstance(packet, dict):
        yield _UNVERIFIED_EXPOSURE
        return

    def topic_sources(entries):
        if not isinstance(entries, list):
            yield _UNVERIFIED_EXPOSURE
            return
        for entry in entries:
            if not isinstance(entry, dict):
                yield _UNVERIFIED_EXPOSURE
                continue
            if entry.get("interpretation") or entry.get("question"):
                refs = entry.get("original_source_refs", entry.get("source_refs", ()))
                if not isinstance(refs, (list, tuple)):
                    yield _UNVERIFIED_EXPOSURE
                    continue
                for r in refs:
                    yield r if _nonempty_str(r) else _UNVERIFIED_EXPOSURE

    if "observations" in packet and packet["observations"] is not None:
        obs_list = packet["observations"]
        if not isinstance(obs_list, list):
            yield _UNVERIFIED_EXPOSURE
        else:
            for obs in obs_list:
                if not isinstance(obs, dict):
                    yield _UNVERIFIED_EXPOSURE
                    continue
                if "observation" in obs or obs.get("verified_metrics") or obs.get("endpoint_rows"):
                    aref = obs.get("artifact_ref")
                    yield aref if _nonempty_str(aref) else _UNVERIFIED_EXPOSURE

    if "module_reports" in packet and packet["module_reports"] is not None:
        rep_list = packet["module_reports"]
        if not isinstance(rep_list, list):
            yield _UNVERIFIED_EXPOSURE
        else:
            for report in rep_list:
                if not isinstance(report, dict):
                    yield _UNVERIFIED_EXPOSURE
                    continue
                if any(
                    report.get(k)
                    for k in ("findings", "counterevidence", "researcher_message", "endpoint_rows", "verified_metrics", "short_answer")
                ):
                    rref = report.get("report_ref")
                    yield rref if _nonempty_str(rref) else _UNVERIFIED_EXPOSURE

    if "module_report_index" in packet and packet["module_report_index"] is not None:
        idx_list = packet["module_report_index"]
        if not isinstance(idx_list, list):
            yield _UNVERIFIED_EXPOSURE
        else:
            for entry in idx_list:
                if not isinstance(entry, dict):
                    yield _UNVERIFIED_EXPOSURE
                    continue
                # Pure locator/count entries (report_ref, artifact_refs, gaps_count, read_guide) do not disclose prose.
                if any(entry.get(k) for k in ("counterevidence", "researcher_message", "short_answer")):
                    rref = entry.get("report_ref")
                    yield rref if _nonempty_str(rref) else _UNVERIFIED_EXPOSURE

    if "research_topic_findings" in packet and packet["research_topic_findings"] is not None:
        yield from topic_sources(packet["research_topic_findings"])

    if "research_topics" in packet and packet["research_topics"] is not None:
        pages = packet["research_topics"]
        if not isinstance(pages, list):
            yield _UNVERIFIED_EXPOSURE
        else:
            for page in pages:
                if not isinstance(page, dict) or not isinstance(page.get("entries"), list):
                    yield _UNVERIFIED_EXPOSURE
                    continue
                yield from topic_sources(page["entries"])

    if "topic" in packet and "entries" in packet:
        yield from topic_sources(packet["entries"])

    if "continuity_context" in packet and packet["continuity_context"] is not None:
        cc = packet["continuity_context"]
        if not isinstance(cc, dict):
            yield _UNVERIFIED_EXPOSURE
        else:
            if "open_questions_to_verify" in cc and cc["open_questions_to_verify"] is not None:
                oqs = cc["open_questions_to_verify"]
                if not isinstance(oqs, list):
                    yield _UNVERIFIED_EXPOSURE
                else:
                    for item in oqs:
                        yield from _continuity_open_item_refs(item)
            if "newly_arrived_answers" in cc and cc["newly_arrived_answers"] is not None:
                ans = cc["newly_arrived_answers"]
                if not isinstance(ans, list):
                    yield _UNVERIFIED_EXPOSURE
                else:
                    for item in ans:
                        yield from _continuity_answer_item_refs(item)


def packet_disclosure_summary(doc):
    """Compute immutable `(disclosed_refs | None, brief_key_sha16)` for a confirmed brief packet.

    Returns `(None, key_sha16)` when `_UNVERIFIED_EXPOSURE` is encountered so callers fail conservative.
    """
    from . import v6_native
    if not isinstance(doc, dict):
        return None, {}
    key_sha16 = {k: v6_native._canonical_sha256(v)[:16] for k, v in doc.items()}
    refs = set()
    for item in _brief_contents(doc):
        if item is _UNVERIFIED_EXPOSURE:
            return None, key_sha16
        if _nonempty_str(item):
            refs.add(item)
    return sorted(refs), key_sha16


def _json_list_spans(raw, keys):
    """Yield `(path_key, elem, start_byte, end_byte)` for top-level list keys and nested `continuity_context` lists."""
    text, dec = raw.decode("utf-8"), json.JSONDecoder()
    bpos = (lambda c: c) if len(raw) == len(text) else (lambda c: len(text[:c].encode("utf-8")))
    skip = lambda p: m.start() + 1 if (m := _WS.search(text, p)) and text[m.start()] == "," else p

    def _scan_object_lists(obj_start, allowed_keys, prefix=""):
        i = obj_start + 1
        while (m := _WS.search(text, i)) and text[m.start()] != "}":
            k, i = dec.raw_decode(text, m.start())
            m = _WS.search(text, text.index(":", i) + 1)
            if not m:
                return len(text)
            if k in allowed_keys and text[m.start()] == "[":
                i = m.start() + 1
                while (m := _WS.search(text, i)) and text[m.start()] != "]":
                    elem, i = dec.raw_decode(text, m.start())
                    yield (prefix + k), elem, bpos(m.start()), bpos(i)
                    i = skip(i)
                i = m.start() + 1 if m else len(text)
            elif not prefix and k == "continuity_context" and text[m.start()] == "{":
                i = yield from _scan_object_lists(m.start(), _CONTINUITY_LIST_KEYS, prefix="continuity_context.")
            else:
                _, i = dec.raw_decode(text, m.start())
            i = skip(i)
        return m.start() + 1 if m else len(text)

    if not (m := _WS.search(text)) or text[m.start()] != "{":
        return
    yield from _scan_object_lists(m.start(), keys)


def _json_dict_field_spans(raw_slice: bytes, fields: tuple[str, ...]) -> list[tuple[str, int, int]]:
    """Return `(field_name, start_byte, end_byte)` within a single JSON object byte slice."""
    text, dec = raw_slice.decode("utf-8"), json.JSONDecoder()
    bpos = (lambda c: c) if len(raw_slice) == len(text) else (lambda c: len(text[:c].encode("utf-8")))
    skip = lambda p: m.start() + 1 if (m := _WS.search(text, p)) and text[m.start()] == "," else p
    out = []
    if not (m := _WS.search(text)) or text[m.start()] != "{":
        return out
    i = m.start() + 1
    while (m := _WS.search(text, i)) and text[m.start()] != "}":
        k, i = dec.raw_decode(text, m.start())
        m = _WS.search(text, text.index(":", i) + 1)
        if not m:
            break
        val_start = m.start()
        _, i = dec.raw_decode(text, val_start)
        if k in fields:
            out.append((k, bpos(val_start), bpos(i)))
        i = skip(i)
    return out


def _collect_brief_refs_or_none(items):
    refs = set()
    for item in items:
        if item is _UNVERIFIED_EXPOSURE:
            return None
        if _nonempty_str(item):
            refs.add(item)
    return sorted(refs)


def brief_delivery_refs(conn, ref, sha, body, arguments=None):
    """Disclosed refs for one research_brief delivery; None = unverified (fail-closed)."""
    from ..artifacts import ArtifactService
    from . import evidence_delivery
    if not isinstance(body, dict) or "endpoint_offset" in (arguments or {}):
        return []

    def subpkt(d, k, xs):
        if k == "entries" and "topic" in d:
            return {"topic": d["topic"], "entries": xs}
        if k.startswith("continuity_context."):
            subk = k.removeprefix("continuity_context.")
            return {"continuity_context": {subk: xs}}
        return {k: xs}

    rv = body.get("schema")
    if rv in evidence_delivery.JSON_READ_VIEW_SCHEMAS:
        if rv == evidence_delivery.JSON_INDEX_SCHEMA and body.get("structure_kind") == "fixed_schema":
            return []
        try:
            doc, ptr = ArtifactService(conn).read_json(ref), body.get("json_pointer") or body.get("pointer") or ""
            target = evidence_delivery.resolve_json_pointer(doc, ptr)
            toks = [t.replace("~1", "/").replace("~0", "~") for t in ptr[1:].split("/")] if ptr else []
            if not toks:
                return _collect_brief_refs_or_none(_brief_contents(doc))
            if toks[0] in _BRIEF_LIST_KEYS and isinstance(doc.get(toks[0]), list):
                sec = doc[toks[0]]
                if len(toks) >= 2 and toks[1].isdigit() and int(toks[1]) < len(sec):
                    elem = sec[int(toks[1])]
                    if len(toks) >= 3 and toks[2] in _LOCATOR_ONLY_FIELDS:
                        return []
                    return _collect_brief_refs_or_none(_brief_contents(subpkt(doc, toks[0], [elem])))
                return _collect_brief_refs_or_none(_brief_contents(subpkt(doc, toks[0], sec)))
            if toks[0] == "continuity_context" and isinstance(doc.get("continuity_context"), dict):
                cc = doc["continuity_context"]
                if len(toks) == 1:
                    return _collect_brief_refs_or_none(_brief_contents({"continuity_context": cc}))
                if toks[1] in _CONTINUITY_LIST_KEYS and isinstance(cc.get(toks[1]), list):
                    sec = cc[toks[1]]
                    if len(toks) >= 3 and toks[2].isdigit() and int(toks[2]) < len(sec):
                        elem = sec[int(toks[2])]
                        if len(toks) >= 4 and toks[3] in _LOCATOR_ONLY_FIELDS:
                            return []
                        return _collect_brief_refs_or_none(_brief_contents({"continuity_context": {toks[1]: [elem]}}))
                    return _collect_brief_refs_or_none(_brief_contents({"continuity_context": {toks[1]: sec}}))
                return []
            return _collect_brief_refs_or_none(_brief_contents(target)) if isinstance(target, dict) else []
        except Exception:
            return None
    if ArtifactService.is_byte_page(body, ref, sha):
        start, end = body["metadata"]["offset"], body["metadata"]["offset"] + body["metadata"]["returned_bytes"]
        try:
            try:
                raw = ArtifactService(conn).read_bytes(ref, expected_sha256=sha)
            except Exception:
                raw = body["content"].encode("utf-8") if start == 0 and not body.get("truncated") and isinstance(body.get("content"), str) else None
            doc = json.loads(raw.decode("utf-8"))
            if not isinstance(doc, dict):
                return []
            if start <= 0 and end >= len(raw):
                return _collect_brief_refs_or_none(_brief_contents(doc))
            found = set()
            for k, el, s, e in _json_list_spans(raw, _BRIEF_LIST_KEYS):
                if not (max(start, s) < min(end, e)):
                    continue
                if k.startswith("continuity_context.") and isinstance(el, dict):
                    # Locator-only byte overlaps do not disclose prose; require overlap with prose fields.
                    prose_fields = ("description", "question", "summary", "answer")
                    fspans = _json_dict_field_spans(raw[s:e], prose_fields)
                    if fspans and not any(max(start, s + fs) < min(end, s + fe) for _, fs, fe in fspans):
                        continue
                elif k == "module_report_index" and isinstance(el, dict):
                    prose_fields = ("counterevidence", "researcher_message", "short_answer")
                    fspans = _json_dict_field_spans(raw[s:e], prose_fields)
                    if fspans and not any(max(start, s + fs) < min(end, s + fe) for _, fs, fe in fspans):
                        continue
                for r in _brief_contents(subpkt(doc, k, [el])):
                    if r is _UNVERIFIED_EXPOSURE:
                        return None
                    if _nonempty_str(r):
                        found.add(r)
            return sorted(found)
        except Exception:
            return None
    return _collect_brief_refs_or_none(_brief_contents(body))


def brief_delivery_note(conn, ref, sha, body, arguments=None):
    drefs = brief_delivery_refs(conn, ref, sha, body, arguments)
    return {"unverified_exposure": True} if drefs is None else {"disclosed_refs": drefs}


def _exposure_refs(conn, rid):
    from . import v6_native
    bound, emit = set(), lambda d: (_UNVERIFIED_EXPOSURE,) if d is None else d
    is_fixed = lambda rv, sk: rv == "gx.artifact.json_index/1" and sk == "fixed_schema"
    for actor, payload in conn.execute("SELECT actor,payload_json FROM events WHERE run_id=? AND kind='gx.evidence.delivered' AND (json_type(payload_json,'$.range_spec.disclosed_refs')='array' OR json_extract(payload_json,'$.range_spec.unverified_exposure')=1)", (rid,)):
        p = json.loads(payload)
        rs = p.get("range_spec") or {}
        bound.add((actor, p.get("turn_id"), p.get("call_id")))
        yield from emit(None if rs.get("unverified_exposure") else rs.get("disclosed_refs", ()))
    for th, tu, cid, req_raw, res_raw, a_kind, a_sha in conn.execute("SELECT n.thread_id,n.turn_id,n.call_id,n.request_json,c.result_json,a.kind,a.sha256 FROM p0_roots r JOIN p0_v6_native_calls n USING(thread_id) JOIN p0_root_calls c USING(thread_id,turn_id,call_id) LEFT JOIN artifacts a ON a.run_id=r.run_id AND a.artifact_ref=json_extract(n.request_json,'$.arguments.ref') WHERE r.run_id=? AND (json_extract(n.request_json,'$.tool')='gx_read_artifact' OR (json_extract(n.request_json,'$.tool')='gx_read_source' AND (json_type(c.result_json,'$.receipt_id')='text' OR json_array_length(c.result_json,'$.segments_read')>0)))", (rid,)):
        req = json.loads(req_raw)
        if req["tool"] != "gx_read_artifact":
            yield req["arguments"]["source_ref"]
            continue
        ref, body = req["arguments"]["ref"], json.loads(res_raw)
        if isinstance(body, dict) and is_fixed(body.get("schema"), body.get("structure_kind")): continue
        yield ref
        if a_kind == "research_brief" and (th, tu, cid) not in bound:
            yield from emit(brief_delivery_refs(conn, ref, a_sha, body, req.get("arguments")))
    yield from (r[0] for r in conn.execute("SELECT DISTINCT json_extract(p.value,'$.source_ref') FROM events e,json_each(e.payload_json,'$.endpoints') p WHERE e.run_id=? AND e.kind='v623.endpoints.received'", (rid,)))
    for actor, ref, payload, a_kind in conn.execute("SELECT e.actor,e.subject_id,e.payload_json,a.kind FROM events e LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_ref=e.subject_id WHERE e.run_id=? AND e.kind='v6.child.artifact_read'", (rid,)):
        p = json.loads(payload)
        if is_fixed(p.get("read_view"), p.get("structure_kind")): continue
        yield ref
        if (actor, p.get("turn_id"), p.get("call_id")) in bound: continue
        if p.get("unverified_exposure") or "disclosed_refs" in p:
            yield from emit(None if p.get("unverified_exposure") else p["disclosed_refs"])
        elif a_kind == "research_brief":
            v = {**p, "schema": p["read_view"]} if p.get("read_view") else {"schema": "gx.artifact.json_index/1", "pointer": ""}
            yield from emit(brief_delivery_refs(conn, ref, None, v))
    yield from (r[0] for r in conn.execute("SELECT DISTINCT subject_id FROM events WHERE run_id=? AND kind='v6.child.source_read' AND json_type(payload_json,'$.segment_id')='text' AND (json_type(payload_json,'$.delivered_segments') IS NULL OR json_array_length(payload_json,'$.delivered_segments')>0)", (rid,)))

    # Confirmed scientific brief deliveries across BOTH turn/start and turn/steer (direct or race-downgraded).
    # Invariant: compaction/rollback only cuts off future delta baselines; it NEVER erases historical disclosures!
    brief_deliveries = conn.execute(
        """SELECT d.event_id, d.thread_id, d.turn_id, d.text_sha256, d.method
           FROM p0_root_deliveries d
           WHERE d.run_id=? AND d.state='acknowledged' AND d.method IN ('turn/start', 'turn/steer')
           ORDER BY d.rowid ASC""",
        (rid,),
    ).fetchall()
    for drow in brief_deliveries:
        ev_id, tid, digest = drow["event_id"], drow["thread_id"], drow["text_sha256"]
        assign_row = conn.execute(
            """SELECT payload_json FROM events
               WHERE run_id=? AND kind='gx.native_input.assigned'
                 AND subject_kind='native_input' AND subject_id=?
               ORDER BY event_id ASC LIMIT 1""",
            (rid, ev_id),
        ).fetchone()
        assigned = json.loads(assign_row["payload_json"]) if assign_row is not None else None
        if isinstance(assigned, dict) and assigned.get("is_brief_delivery") is False:
            continue
        tel_row = conn.execute(
            """SELECT payload_json FROM events
               WHERE run_id=? AND kind='gx.native_input.delivery_telemetry'
                 AND subject_kind='native_input' AND subject_id=?
               ORDER BY event_id DESC LIMIT 1""",
            (rid, ev_id),
        ).fetchone()
        tel = json.loads(tel_row["payload_json"]) if tel_row is not None else None
        if (
            isinstance(tel, dict)
            and tel.get("status") == "confirmed"
            and tel.get("text_sha256") == digest
            and (tel.get("unverified_exposure") is True or isinstance(tel.get("disclosed_refs"), list))
        ):
            yield from emit(None if tel.get("unverified_exposure") is True else tel["disclosed_refs"])
            continue
        recovered = v6_native._recover_brief_text_for_sha(conn, rid, tid, digest)
        is_brief_candidate = (
            (isinstance(assigned, dict) and assigned.get("is_brief_delivery") is True)
            or (isinstance(tel, dict) and tel.get("is_brief_delivery") is True)
            or (recovered is not None)
            or (assigned is None and str(ev_id).startswith(("start:", "lead_turn:", "module_turn:", "guidance:")))
        )
        if not is_brief_candidate:
            continue
        if recovered is not None:
            try:
                doc = json.loads(recovered[len(v6_native.PREFIX):])
            except Exception:
                yield _UNVERIFIED_EXPOSURE
                continue
            yield from _brief_contents(doc)
        else:
            # Known brief delivery whose historical bytes were overwritten without immutable disclosed_refs.
            yield _UNVERIFIED_EXPOSURE

    # gx_send_research_hint responses (never delta-compressed).
    for (body,) in conn.execute(
        """SELECT c.result_json FROM p0_roots r
           JOIN p0_v6_native_calls n USING(thread_id)
           JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
           WHERE r.run_id=? AND json_extract(n.request_json,'$.tool')='gx_send_research_hint'""",
        (rid,),
    ):
        try:
            packet = json.loads(body)
        except Exception:
            yield _UNVERIFIED_EXPOSURE
            continue
        if isinstance(packet, dict):
            yield from _brief_contents(packet)

    # gx_task_context responses: replay delta chains forward per thread using shared state machine.
    ctx_threads = [
        r[0]
        for r in conn.execute(
            """SELECT DISTINCT c.thread_id FROM p0_roots r
               JOIN p0_v6_native_calls n USING(thread_id)
               JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
               WHERE r.run_id=? AND json_extract(n.request_json,'$.tool')='gx_task_context'""",
            (rid,),
        ).fetchall()
    ]
    for tid in ctx_threads:
        anchors = v6_native._delivery_anchors_for_thread(conn, rid, tid, need_values=False)
        replay = v6_native.replay_context_delta_chain(
            conn,
            rid,
            tid,
            delivery_anchors=anchors,
            track_values=False,
        )
        handled_rowids = set()
        for rec in replay["records"]:
            handled_rowids.add(rec["rowid"])
            pkt = rec["packet"]
            if not isinstance(pkt, dict):
                yield _UNVERIFIED_EXPOSURE
                continue
            if not rec["is_delta"]:
                yield from _brief_contents(pkt)
                continue
            # Delta packet: only truly delivered non-marker exposure keys add disclosure here;
            # verified unchanged markers were already yielded by their confirmed anchor above.
            for k in _EXPOSURE_KEYS:
                if k not in pkt:
                    continue
                val = pkt[k]
                if v6_native.is_unchanged_marker(val):
                    if rec["valid"] and k in rec["verified_keys"]:
                        continue
                    yield _UNVERIFIED_EXPOSURE
                elif isinstance(val, dict) and val.get("unchanged") is True:
                    yield _UNVERIFIED_EXPOSURE
                else:
                    sub = {"topic": pkt.get("topic"), "entries": val} if k == "entries" else {k: val}
                    yield from _brief_contents(sub)

        # Also inspect topic_page / non-chain gx_task_context responses skipped by replay_context_delta_chain.
        for prow in conn.execute(
            """SELECT c.rowid, c.result_json FROM p0_v6_native_calls n
               JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
               WHERE c.thread_id=? AND json_extract(n.request_json,'$.tool')='gx_task_context'
               ORDER BY c.rowid ASC""",
            (tid,),
        ):
            if prow["rowid"] in handled_rowids:
                continue
            try:
                pkt = json.loads(prow["result_json"])
            except Exception:
                yield _UNVERIFIED_EXPOSURE
                continue
            if isinstance(pkt, dict):
                yield from _brief_contents(pkt)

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


def assessment_with_diagnostics(conn, rid, definition, ref):
    """Run holdout assessment and separately disclose whether `_UNVERIFIED_EXPOSURE` triggered downgrade."""
    from . import recipe_stages
    history = recipe_stages.evaluation_material(conn, definition, ref)
    reasons = []
    if history != "differs_from_source_evaluation":
        reasons.append(history)
    material = Holdout(conn, ref)
    if history == "differs_from_source_evaluation" and material.overlaps(recipe_stages.source_evaluation_ref(conn, definition)):
        reasons.append("shares_source_evaluation_material")
    real_overlap = False
    unverified_triggered = False
    for seen in _exposure_refs(conn, rid):
        if seen is _UNVERIFIED_EXPOSURE:
            unverified_triggered = True
        elif material.overlaps(seen):
            real_overlap = True
    if real_overlap or unverified_triggered:
        reasons.append("prior_target_exposure")
    grade = {
        "material_history": history,
        "classification": "exploratory" if reasons else "confirmatory",
        "reasons": reasons,
    }
    diagnostics = {
        "real_overlap": real_overlap,
        "unverified_exposure_present": unverified_triggered,
        "downgraded_only_by_unverified_exposure": bool(unverified_triggered and not real_overlap and history == "differs_from_source_evaluation"),
    }
    return grade, diagnostics


def assessment(conn, rid, definition, ref):
    grade, _ = assessment_with_diagnostics(conn, rid, definition, ref)
    return grade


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


def active_holdout_refs(conn, rid, *, through_cursor=None):
    """Return all artifact refs currently bound as recipe evaluation holdouts in `rid`."""
    from . import research_joins
    from ..capabilities import contract as capability_contract

    held: list[str] = []
    # 1. Adopted recipe instances registered via research_joins
    for rec in research_joins._records(conn, rid, through=through_cursor).values():
        instance = rec.get("instance") if isinstance(rec, dict) else None
        if not isinstance(instance, dict):
            continue
        rref, rdig = instance.get("recipe"), instance.get("digest")
        inputs_map = instance.get("inputs")
        if not (rref and rdig and isinstance(inputs_map, dict)):
            continue
        row = conn.execute(
            f"SELECT json_extract(definition_json,'$.evaluation.holdout_input') FROM {recipe_archive.RECORDS} "
            "WHERE reference=? AND digest=?",
            (rref, rdig),
        ).fetchone()
        if row and row[0] and isinstance(inputs_map.get(row[0]), str):
            held.append(inputs_map[row[0]])
    # 2. Evaluation nodes explicitly dispatched with recipe_decision in this run
    for def_raw, spec_raw in conn.execute(
        f"SELECT s.definition_json, n.spec_json FROM v6_nodes n JOIN {recipe_archive.RECORDS} s "
        "ON s.reference=json_extract(n.spec_json,'$.recipe_decision.recipe') "
        "AND s.digest=json_extract(n.spec_json,'$.recipe_decision.digest') "
        "WHERE n.run_id=? AND json_type(s.definition_json,'$.evaluation')='object' "
        "AND json_extract(s.definition_json,'$.evaluation.step')=json_extract(n.spec_json,'$.recipe_decision.step')",
        (rid,),
    ).fetchall():
        try:
            definition = json.loads(def_raw)
            spec = json.loads(spec_raw)
            evaluation = definition["evaluation"]
            step = next(s for s in definition["steps"] if s["slot"] == evaluation["step"])
            index = step["inputs"].index({"input": evaluation["holdout_input"]})
            edges = capability_contract.spec_input_edges(spec)
            if 0 <= index < len(edges) and isinstance(edges[index].ref, str):
                held.append(edges[index].ref)
        except Exception:
            continue
    return list(dict.fromkeys(held))


def overlaps_active_holdout(conn, rid, refs, *, through_cursor=None) -> bool:
    """True iff any ref in `refs` shares material ancestry with an active recipe evaluation holdout."""
    ref_list = [r for r in (refs or ()) if isinstance(r, str) and r]
    if not ref_list:
        return False
    for held_ref in active_holdout_refs(conn, rid, through_cursor=through_cursor):
        checker = Holdout(conn, held_ref)
        if any(checker.overlaps(r) for r in ref_list):
            return True
    return False
