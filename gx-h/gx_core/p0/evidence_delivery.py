"""Received evidence. All locators refer to a sealed instance and a specific recipient.

Read callbacks and acknowledged incoming messages add facts under the existing
subject index in the event log. A child's read and a subsequent transfer are
different events. Receipt queries are side-effect free, including on old stores.
"""
from __future__ import annotations

import codecs
import hashlib
import json
from pathlib import Path
import re

from ..artifacts import ArtifactService
from ..artifacts.service import artifact_text_encoding, parsed_content_type
from ..domain import ids
from ..errors import GxError
from ..persistence import store

EVENT = "gx.evidence.delivered"
SUBJECT = "evidence_delivery"
BYTE_VIEW = "gx.artifact.text/1"


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_advisory(conn, run_id, recipient, artifact_ref):
    """Keep diagnosis outside the returned original, including parsed scalar JSON."""
    from . import v621_policy
    from .v62_sources import EvidenceQuery, evidence_read, head_seq
    with evidence_read(conn):
        use = EvidenceQuery(conn, run_id, head_seq(conn), v621_policy.pinned(conn, run_id), recipient)
        decision = use.assess(artifact_ref, "READ_OR_DIAGNOSE")
        basis = decision.provenance_basis
        status = basis.get("source_status", decision.status)
        if status != "ELIGIBLE":
            return {"artifact_ref": artifact_ref, "purpose": "READ_OR_DIAGNOSE",
                    "source_status": status, "source_reason": basis.get("source_reason", decision.reason_code),
                    "as_of_seq": use.as_of_seq}


def _record(conn, run, ref, sha, reader, recipient, task_id, turn, call, kind, parser, locator,
            *, via=None, text=None):
    task = conn.execute("SELECT scope,goal_version FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
                        (run, task_id)).fetchone()
    if not task:
        return
    root = conn.execute("SELECT thread_id FROM p0_roots WHERE run_id=? AND task_id=? AND thread_id=?",
                        (run, task_id, recipient)).fetchone()
    seat = "LEAD" if task["scope"] == "run" and root else "ASSISTANT"
    reader_seat = seat if reader == recipient else "ASSISTANT"
    fact = dict(scope_id=run, decision_scope=task["scope"], goal_version=task["goal_version"],
                task_id=task_id, reader_id=reader, reader_seat=reader_seat, recipient_id=recipient,
                recipient_seat=seat, turn_id=turn, call_id=call, artifact_ref=ref,
                sha256=sha, delivery_kind=kind, parser_version=parser, range_spec=locator)
    if via:
        fact["via"] = via
    if text is not None:
        fact["text"] = text
    # Recovery and repeated host notifications carry the same delivery identity.
    key = ids.sha256_of_obj(fact)
    exists = conn.execute("""SELECT 1 FROM events WHERE subject_kind=? AND subject_id=? AND run_id=?
        AND kind=? AND actor=? AND json_extract(payload_json,'$.receipt_key')=? LIMIT 1""",
        (SUBJECT, ref, run, EVENT, recipient, key)).fetchone()
    if not exists:
        store.append_event(conn, run_id=run, kind=EVENT, subject_kind=SUBJECT, subject_id=ref,
                           actor=recipient, payload={**fact, "receipt_key": key}, evidence_level="EXECUTION_OBSERVED")


def _source_view(parser, extractor):
    return f"{parser}; {extractor}" if extractor else parser


def record_source_read(conn, identity, answer):
    paragraph = answer.get("segment_id")
    locator = ({"unit": "segment", "id": paragraph, "source_id": answer["source_id"],
                "text_sha256": answer["text_sha256"], "receipt_id": answer["receipt_id"]}
               if paragraph else {"unit": "index", "segments": [s["segment_id"] for s in answer.get("segments", ())]})
    thread = identity["thread_id"]
    _record(conn, identity["run_id"], answer["source_ref"], answer["source_sha256"], thread, thread,
            identity["task_id"], identity.get("turn_id"), identity.get("call_id"),
            "RAW_SPAN" if paragraph else "DOCUMENT", _source_view(answer["parser"], (answer.get("parsing") or {}).get("extractor")), locator)


def record_artifact_read(conn, root, ref, sha, thread, turn, call, body, *, view, page_range=None):
    if not root or not thread:
        return
    locator = {"unit": view, **(page_range or {})}
    kind = "DOCUMENT"
    if view == "bytes" and isinstance(body.get("content"), str):
        meta = body["metadata"]
        locator = dict(unit="bytes", start=meta["offset"], end=meta["offset"] + meta["returned_bytes"],
                       text_sha256=_digest(body["content"]))
        kind = "RAW_SPAN"
    parser = body["schema"] if page_range is not None else "gx.artifact.json/1" if view == "json" else BYTE_VIEW
    _record(conn, root["run_id"], ref, sha, thread, thread, root["task_id"], turn, call, kind, parser, locator)


def _segment(conn, receipt):
    loc = receipt["range_spec"]
    row = conn.execute("""SELECT g.text,s.parser,json_extract(s.provenance_json,'$.parsing.extractor') AS extractor
        FROM source_segments g JOIN sources s USING(source_id)
        WHERE s.namespace=? AND s.blob_artifact_ref=? AND s.blob_sha256=?
        AND g.source_id=? AND g.segment_id=? AND g.text_sha256=?""",
        (receipt["scope_id"], receipt["artifact_ref"], receipt["sha256"], loc["source_id"], loc["id"], loc["text_sha256"])).fetchone()
    if row is not None and _source_view(row["parser"], row["extractor"]) == receipt["parser_version"]:
        text = row[0]
        return text[slice(*loc["characters"])] if "characters" in loc else text


def _receipt_text(conn, receipt):
    loc = receipt["range_spec"]
    if receipt["delivery_kind"] != "RAW_SPAN":
        return receipt.get("text")
    if loc["unit"] == "segment":
        return _segment(conn, receipt)
    if loc["unit"] == "bytes":
        assets = ArtifactService(conn)
        meta = assets.describe(receipt["artifact_ref"])
        if meta["sha256"] == receipt["sha256"]:
            length = loc["end"] - loc["start"]
            page = assets.get(receipt["artifact_ref"], offset=loc["start"], limit=length, max_bytes=length)
            text = page["content"]
            if isinstance(text, str) and _digest(text) == loc["text_sha256"]:
                return text


def _archived_reads(conn, run, cursor, recipient, ref):
    """Replay ordered, signed pre-close callbacks in archives without delivery events.

    Callback row order proves receipt *by* a committed decision. Never assign these old
    rows an earlier cursor, or attribute a child read to the parent task's holder.
    """
    boundary = conn.execute("""SELECT e.event_id,t.goal_version,c.rowid FROM v6_decisions d
        JOIN events e ON e.event_id=json_extract(d.receipt_json,'$.event_id') AND e.subject_id=d.decision_ref
        JOIN v6_decision_tasks t ON t.task_id=d.task_id JOIN p0_roots p ON p.task_id=t.task_id
        JOIN p0_root_calls c ON c.thread_id=p.thread_id AND json_extract(c.result_json,'$.decision_ref')=d.decision_ref
        WHERE d.run_id=? AND e.kind='v6.decision.committed' AND e.event_id<=?
        ORDER BY e.event_id DESC,c.rowid LIMIT 1""", (run,cursor)).fetchone()
    if not boundary:
        return
    seq, version, decision_call = boundary
    for row in conn.execute("""SELECT t.scope,t.task_id,c.thread_id,c.call_id,c.turn_id,c.result_json,
        json_extract(n.request_json,'$.tool') AS tool,a.sha256 FROM artifacts a
        JOIN v6_decision_tasks t ON t.run_id=a.run_id AND t.goal_version=?
        JOIN p0_roots p ON p.task_id=t.task_id JOIN p0_root_calls c ON c.thread_id=p.thread_id AND c.rowid<?
        JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        WHERE a.run_id=? AND a.artifact_ref=? AND (c.thread_id=? OR ?=CASE WHEN t.scope='run'
        THEN 'LEAD' ELSE 'ASSISTANT' END) AND ((json_extract(n.request_json,'$.tool')='gx_read_source'
        AND json_extract(c.result_json,'$.source_ref')=a.artifact_ref) OR
        (json_extract(n.request_json,'$.tool')='gx_read_artifact' AND json_extract(n.request_json,'$.arguments.ref')=a.artifact_ref))
        ORDER BY c.rowid""", (version, decision_call, run,ref,recipient,recipient)):
        result = json.loads(row["result_json"])
        kind, parser, loc = "DOCUMENT", BYTE_VIEW, {"unit":"document"}
        if row["tool"] == "gx_read_source":
            if result.get("source_sha256") != row["sha256"]:
                continue
            parser = _source_view(result["parser"], (result.get("parsing") or {}).get("extractor"))
            if result.get("receipt_id"):
                if result["principal"] != row["thread_id"]:
                    continue
                kind, loc = "RAW_SPAN", dict(unit="segment", source_id=result["source_id"], id=result["segment_id"],
                                             receipt_id=result["receipt_id"], text_sha256=result["text_sha256"])
        elif isinstance(result,dict) and result.get("sha256") == row["sha256"]:
            meta = result.get("metadata") or {}
            if (meta.get("artifact_ref") == ref and isinstance(result.get("content"),str)
                    and type(meta.get("offset")) is int and type(meta.get("returned_bytes")) is int):
                kind, loc = "RAW_SPAN", dict(unit="bytes", start=meta["offset"], end=meta["offset"]+meta["returned_bytes"],
                                             text_sha256=_digest(result["content"]))
        seat = "LEAD" if row["scope"] == "run" else "ASSISTANT"
        yield dict(scope_id=run, decision_scope=row["scope"], goal_version=version, task_id=row["task_id"],
                   reader_id=row["thread_id"],reader_seat=seat,recipient_id=row["thread_id"],recipient_seat=seat,
                   call_id=row["call_id"], turn_id=row["turn_id"], event_seq=seq, sequence_basis="received_by_decision",
                   artifact_ref=ref, sha256=row["sha256"], delivery_kind=kind, parser_version=parser, range_spec=loc)


def recipient_receipts(conn, scope_id, as_of_seq, recipient_seat, artifact_ref):
    """Exact instance/recipient facts visible at the requested log cursor."""
    facts = []
    for seq, payload in conn.execute("""SELECT event_id,payload_json FROM events WHERE subject_kind=?
            AND subject_id=? AND run_id=? AND kind=? AND event_id<=?
            AND (?=json_extract(payload_json,'$.recipient_seat') OR actor=?) ORDER BY event_id""",
            (SUBJECT, artifact_ref, scope_id, EVENT, as_of_seq, recipient_seat, recipient_seat)):
        fact = json.loads(payload)
        fact["event_seq"] = seq
        facts.append(fact)
    # New registered instances have event-native history. Legacy signed callbacks are read-only.
    if conn.execute("""SELECT 1 FROM events WHERE subject_kind='artifact' AND subject_id=?
            AND run_id=? AND kind='artifact.published' AND event_id<=?
            AND json_type(payload_json,'$.evidence_origin') IS NULL""", (artifact_ref,scope_id,as_of_seq)).fetchone():
        known = {(fact["recipient_id"], fact["turn_id"], fact["call_id"]) for fact in facts}
        facts.extend(fact for fact in _archived_reads(conn, scope_id, as_of_seq, recipient_seat, artifact_ref)
                     if (fact["recipient_id"], fact["turn_id"], fact["call_id"]) not in known)
        facts.sort(key=lambda fact: fact["event_seq"])
    result = []
    for fact in facts:
        try:
            content = _receipt_text(conn, fact)
        except (GxError, OSError):
            # A cold archive may have the delivery journal without its original blob.
            content = None
        if fact["delivery_kind"] == "RAW_SPAN" and content is None:
            continue
        if content is not None:
            fact["text"] = content
        result.append(fact)
    return result


def _prose(meta):
    from . import v62_sources
    fmt = {v: k for k, v in v62_sources.MEDIA.items()}.get(parsed_content_type(meta["media_type"]).get_content_type())
    return fmt or v62_sources.FORMATS.get(Path(meta["rel_path"]).suffix.lower())


def _passage(fact, locator, text, spec, *, complete):
    return dict(source_ref=fact["artifact_ref"], source_sha256=fact["sha256"], quote=text, locator=locator,
                parser_version=fact["parser_version"], range_spec=spec, reader_seat=fact["reader_seat"],
                recipient_seat=fact["recipient_seat"], event_seq=fact["event_seq"], complete_paragraph=complete,
                reader_id=fact["reader_id"], recipient_id=fact["recipient_id"])


def _original_bytes(raw, encoding, boundaries):
    """Invert a small set of decoded character boundaries on the original byte stream."""
    decoder = codecs.getincrementaldecoder(encoding)()
    start = previous = 0
    offsets = {0: 0}
    for boundary in sorted(set(boundaries) - {0}):
        distance = boundary - previous
        state = decoder.getstate()

        def advance(length):
            decoder.setstate(state)
            return len(decoder.decode(raw[start:start+length], final=start+length == len(raw)))

        low, high = 0, min(len(raw)-start, distance)
        while high < len(raw)-start and advance(high) < distance:
            high = min(len(raw)-start, 2*high)
        while low < high:
            mid = (low+high)//2
            if advance(mid) < distance:
                low = mid+1
            else:
                high = mid
        if advance(low) == distance:
            start += low
            previous = boundary
            offsets[boundary] = start
        else:
            decoder.setstate(state)
    return offsets


def _text_original(conn, ref, sha):
    from . import v62_sources
    assets = ArtifactService(conn)
    meta = assets.describe(ref)
    fmt = _prose(meta)
    if fmt not in ("text", "markdown"):
        return None
    try:
        raw = assets.read_bytes(ref, expected_sha256=sha)
        encoding = artifact_text_encoding(meta["media_type"])
        document = raw.decode(encoding)
        _, blocks = v62_sources._blocks(document.encode("utf-8"), fmt)
    except (GxError, OSError, LookupError, UnicodeError, ValueError):
        return None
    paragraphs = {}
    offset = 0
    for ordinal, (_, _, text) in enumerate(blocks, 1):
        start = document.index(text, offset)
        offset = start + len(text)
        paragraphs[f"p{ordinal}"] = start, offset
    return raw, encoding, document, paragraphs


def _byte_passages(rows, original):
    if original is None:
        return []
    raw, encoding, document, paragraphs = original
    positions = {n for r in rows for n in (r["range_spec"]["start"], r["range_spec"]["end"])}
    # Use the stream's own byte order and shift state, including a possible BOM.
    decoder = codecs.getincrementaldecoder(encoding)()
    chars = {}
    prev = char = 0
    for pos in sorted(positions):
        char += len(decoder.decode(raw[prev:pos], final=pos == len(raw)))
        chars[pos] = (char, bool(decoder.getstate()[0]))
        prev = pos
    ranges = []
    for row in sorted(rows, key=lambda r: r["range_spec"]["start"]):
        start, end = row["range_spec"]["start"], row["range_spec"]["end"]
        if chars[start][1] or document[chars[start][0]:chars[end][0]] != row["text"]:
            continue
        if ranges and start <= ranges[-1][1]:
            left, right, earlier = ranges[-1]
            ranges[-1] = (left, max(right, end), max((earlier, row), key=lambda r: r["event_seq"]))
        else:
            ranges.append((start, end, row))
    output = []
    for para, (begin, offset) in paragraphs.items():
        for left, right, row in ranges:
            first, last = max(begin, chars[left][0]), min(offset, chars[right][0])
            if first >= last:
                continue
            label = f"{para} · read bytes [{left},{right})"
            spec = dict(unit="bytes", start=left, end=right, paragraph=para)
            output.append((_passage(row, label, document[first:last], spec, complete=(first,last) == (begin,offset)),
                           first, last))
    byte_at = _original_bytes(raw, encoding, [pos for _, a, b in output for pos in (a,b)])
    for item, a, b in output:
        item["range_spec"]["original_bytes"] = [byte_at[a], byte_at[b]]
    return [item for item, _, _ in output]


def source_passages(conn, receipts):
    """Project actual original spans separately from summaries, without interpreting Lead prose."""
    segments, pages, originals = {}, {}, {}
    for fact in receipts:
        if fact["delivery_kind"] != "RAW_SPAN" or not fact.get("text"):
            continue
        loc = fact["range_spec"]
        key = (fact["scope_id"], fact["artifact_ref"], fact["sha256"], fact["goal_version"],
               fact["recipient_id"], fact["reader_id"], fact["parser_version"])
        original_key = key[1:3]
        if original_key not in originals:
            originals[original_key] = _text_original(conn, *original_key)
        if loc["unit"] == "bytes":
            pages.setdefault(key, []).append(fact)
        elif loc["unit"] == "segment":
            segments.setdefault((*key, loc["source_id"], loc["id"].partition(".")[0]), []).append(fact)
    result = []
    for (_, ref, sha, _, _, _, _, sid, para), rows in segments.items():
        lengths = dict(conn.execute("SELECT segment_id,char_count FROM source_segments WHERE source_id=? "
                    "AND (segment_id=? OR segment_id GLOB ?) ORDER BY ordinal", (sid, para, para + ".*")))
        required = list(lengths)
        by_segment = {r["range_spec"]["id"]: r for r in rows if "characters" not in r["range_spec"]}
        items = []
        if required and all(seg in by_segment for seg in required):
            row = max((by_segment[s] for s in required), key=lambda r: r["event_seq"])
            items.append((_passage(row, para, "".join(by_segment[s]["text"] for s in required),
                dict(unit="segment", source_id=sid, segments=required), complete=True), 0))
        else:
            for row in rows:
                spec = dict(row["range_spec"])
                start = sum(lengths[s] for s in required[:required.index(spec["id"])])
                start += spec.get("characters", [0])[0]
                items.append((_passage(row, spec["id"], row["text"], spec, complete=False), start))
        original = originals[ref, sha]
        if original is not None and para in original[3]:
            raw, encoding, document, paragraphs = original
            located = [(i, paragraphs[para][0] + start, paragraphs[para][0] + start + len(i["quote"]))
                       for i, start in items]
            byte_at = _original_bytes(raw, encoding, [pos for _, a, b in located for pos in (a, b)])
            for item, a, b in located:
                if a in byte_at and b in byte_at and document[a:b] == item["quote"]:
                    item["range_spec"]["original_bytes"] = [byte_at[a], byte_at[b]]
        result.extend(item for item, _ in items)
    for (_, ref, sha, _, _, _, _), rows in pages.items():
        result.extend(_byte_passages(rows, originals[ref, sha]))
    # Two reader tools can establish the exact same passage. Keep the originals'
    # receipts in the journal and present one excerpt per recipient, reader and range.
    unique = {}
    for item in result:
        spec = item["range_spec"]
        place = tuple(spec.get("original_bytes", ())) or (item["parser_version"], item["locator"],
                                                           tuple(spec.get("characters", ())))
        unique.setdefault((item["source_ref"], item["reader_id"], item["recipient_id"], place), item)
    return list(unique.values())


def _mentioned_refs(text):
    return set(re.findall(r"\bgxa_[a-zA-Z0-9_-]+", text))


def record_message(conn, root, turn, message_id, reader, text, refs, *, module_report=None):
    """A received author's message establishes a summary. Only transmitted original spans transfer."""
    if not text or not reader or not root["task_id"]:
        return
    run, recipient = root["run_id"], root["thread_id"]
    from .v62_sources import head_seq
    head = head_seq(conn)
    task = conn.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
                        (run, root["task_id"])).fetchone()
    if task is None:
        return
    visible = set(json.loads(task[0]))
    possible = {}
    for ref in sorted(set(refs)):
        meta = conn.execute("SELECT sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?", (run, ref)).fetchone()
        if not meta or not module_report and ref not in visible:
            continue
        reads = recipient_receipts(conn, run, head, reader, ref)
        _record(conn, run, ref, meta[0], reader, recipient, root["task_id"], turn, message_id, "SUMMARY",
                "gx.handoff.message/1", {"unit": "document"}, text=text, via=module_report)
        # The sender's immutable read limits what an incoming verbatim quotation can attest.
        for span in source_passages(conn, reads):
            if span["quote"] in text:
                possible.setdefault(span["quote"], []).append((span, reads))
    for literal, matches in possible.items():
        if len(matches) != 1:
            continue  # The incoming words do not distinguish these different originals or positions.
        (span, reads), = matches
        spec, ref, sha = span["range_spec"], span["source_ref"], span["source_sha256"]
        if spec["unit"] == "segment":
            delivered = set(spec.get("segments") or [spec["id"]])
            for original in reads:
                loc = original["range_spec"]
                if (loc.get("source_id") == spec["source_id"] and loc.get("id") in delivered
                        and loc.get("characters") == spec.get("characters")):
                    _record(conn, run, ref, sha, reader, recipient, root["task_id"], turn, message_id,
                            "RAW_SPAN", original["parser_version"], loc, via=original["event_seq"])
        else:
            begin, end = spec["original_bytes"]
            loc = dict(unit="bytes", start=begin, end=end, text_sha256=_digest(literal))
            _record(conn, run, ref, sha, reader, recipient, root["task_id"], turn, message_id, "RAW_SPAN",
                    BYTE_VIEW, loc, via=span["event_seq"])


def record_report(conn, root, turn, message_id, report):
    """Bind only fields present in the acknowledged packet or returned sealed report."""
    ref = report.get("report_ref")
    owner = conn.execute("""SELECT m.scope,json_extract(r.receipt_json,'$.author.thread_id') FROM v62_module_reports r
        JOIN v62_modules m USING(module_instance_id)
        WHERE r.run_id=? AND r.report_ref=?""", (root["run_id"], ref)).fetchone()
    if not owner:
        return
    # Multiple successive module threads may author a report. The specific quotation's receipt
    # identifies its reader. A summary is attributed to the delivered module report.
    short = report.get("short_answer") or {}
    findings = [*report.get("counterevidence", ()), *report.get("findings", ()),
                *(report.get("qualitative_notes") or {}).get("findings", ())]
    preview = (report.get("researcher_message") or {}).get("finding") or {}
    messages = [(short.get("answer"), short.get("source_refs", ())),
                (preview.get("text"), preview.get("source_refs", ())),
                (report.get("finding_excerpt"), ()), (report.get("summary"), report.get("source_refs", ()))]
    messages.extend((f.get("text"), f.get("source_refs", ())) for f in findings)
    for text, refs in messages:
        if isinstance(text, str):
            record_message(conn, root, turn, message_id, owner[1] or owner[0], text, [ref, *refs], module_report=ref)
    for quote in report.get("source_quotations", ()):
        source = quote.get("source_ref")
        row = conn.execute("""SELECT r.principal,s.parser,s.source_id,g.segment_id,g.text,g.text_sha256,
            json_extract(s.provenance_json,'$.parsing.extractor') AS extractor
            FROM source_reads r JOIN sources s USING(source_id) JOIN source_segments g USING(source_id,segment_id,text_sha256)
            JOIN v6_decision_tasks t ON t.task_id=r.task_id AND t.run_id=s.namespace
            WHERE s.namespace=? AND t.scope=? AND s.blob_artifact_ref=? AND s.blob_sha256=?
            AND r.receipt_id=? AND g.segment_id=?""", (root["run_id"],owner[0],source,quote.get("source_sha256"),
                                                    quote.get("receipt_id"),quote.get("segment_id"))).fetchone()
        if not row:
            continue
        bounds = quote.get("source_span")
        if not (isinstance(bounds, list) and len(bounds)==2 and all(type(v) is int for v in bounds)
                and 0 <= bounds[0] < bounds[1] <= len(row["text"])):
            continue
        literal = row["text"][slice(*bounds)]
        # A bare locator may be delivered without its words in a compacted brief.
        if _digest(literal) != quote.get("quote_sha256") or not any(
                isinstance(text,str) and literal in text for text, _ in messages):
            continue
        loc = dict(unit="segment", source_id=row["source_id"], id=row["segment_id"], text_sha256=row["text_sha256"],
                   receipt_id=quote["receipt_id"])
        if bounds != [0, len(row["text"])]:
            loc["characters"] = bounds
        _record(conn, root["run_id"], source, quote["source_sha256"], row["principal"], root["thread_id"],
                root["task_id"], turn, message_id, "RAW_SPAN", _source_view(row["parser"], row["extractor"]), loc, via=ref)


def record_native_message(conn, root, turn, item):
    """Read incoming transport evidence at the parent thread, never the child's outgoing draft."""
    parent, run = root["thread_id"], root["run_id"]
    if item.get("type") == "collabAgentToolCall":
        if (item.get("senderThreadId") != parent or item.get("status") != "completed" or
                item.get("tool") not in {"wait", "waitAgent", "wait_agent"}):
            return
        messages = [(child, state.get("message")) for child,state in (item.get("agentsStates") or {}).items()
                    if state.get("status") == "completed" and child in item.get("receiverThreadIds", ())]
    elif item.get("type") == "agent_message":
        from .v62_modules import NATIVE_COMMISSION
        author = item.get("author")
        if item.get("recipient") not in (parent, "/root") or not author:
            return
        matches = {r[0] for r in conn.execute("""SELECT json_extract(payload_json,'$.child') FROM events
            WHERE run_id=? AND actor=? AND kind=? AND json_extract(payload_json,'$.task_name')=?""",
            (run, parent, NATIVE_COMMISSION, author.removeprefix("/root/")))}
        child = next(iter(matches)) if len(matches) == 1 else author
        messages = [(child, p.get("text")) for p in item.get("content", ()) if p.get("type") == "input_text"]
    else:
        return
    for child, body in messages:
        if isinstance(body,str) and conn.execute("""SELECT 1 FROM p0_native_child_meters
                WHERE run_id=? AND child_id=? AND parent_id=? AND metadata_verified""", (run,child,parent)).fetchone():
            record_message(conn, root, turn, item.get("id") or _digest(body), child, body, _mentioned_refs(body))
