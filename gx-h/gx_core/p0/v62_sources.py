"""Offline, versioned source reads and independent reviews for scoped Goal tasks."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
import hashlib
import json
from pathlib import Path
import re

from adapters.scientific import published_documents

from .. import contracts, schema
from ..artifacts import ArtifactService, document_origin
from ..domain import clock, ids
from ..errors import GxError, SchemaInvalid, ScopeDenied, VersionImmutable
from ..persistence import store
from . import harness_policy, upcasters, v621_policy, v6_decisions

READ, EXTRACT, REVIEW = TOOL_NAMES = ('gx_read_source', 'gx_extract_evidence', 'gx_review_evidence')
EXTRACTION = 'v62_source_extraction'
REVIEW_RECORD = 'v62_evidence_review'
PARSER = 'gx.offline.paragraphs.2'
LEGACY_PARSER = 'gx.offline.paragraphs.1'
FORMATS = {'.txt': 'text', '.text': 'text', '.md': 'markdown', '.markdown': 'markdown',
           '.xml': 'jats', '.nxml': 'jats', '.jats': 'jats', '.json': 'json',
           '.pdf': 'pdf', '.htm': 'html', '.html': 'html'}


def read_descriptor(name, *, origin=None, kind=None, readable=True, proof_only=False):
    """Single executable read descriptor derived from registration, format, and authorization."""
    if proof_only or kind == "sci_verification_receipt":
        return {"read_with": "proof_only", "summary_location": "brief.nodes[].verification"}
    if not readable:
        return {"read_with": "not_authorized"}
    fmt = FORMATS.get(Path(str(name or "")).suffix.lower())
    if not fmt or (fmt == "json" and origin != "JOB_OUTPUT"):
        return {"read_with": "gx_read_artifact", "format": fmt or "binary"}
    return {"read_with": "gx_read_source", "format": fmt}


def material_read_tool(name, *, origin=None, kind=None, readable=True, proof_only=False):
    """Return the legal read tool for a registered material (matching source-reader format rules)."""
    return read_descriptor(name, origin=origin, kind=kind, readable=readable, proof_only=proof_only)["read_with"]
MEDIA = {'text':'text/plain', 'markdown':'text/markdown','jats':'application/xml',
         'pdf':'application/pdf', 'html':'text/html', 'json':'application/json'}
PAGE = 12
# Leave room for locators, escape sequences and the receipt in the native tool response.
SEGMENT_BYTES = 2400
WINDOW_BYTES = 8192


def source_read_segments(answer):
    """Single iterator yielding delivered segment receipts from single-segment or window reads."""
    if not isinstance(answer, dict): return []
    if isinstance(answer.get("segments_read"), list):
        return [s for s in answer["segments_read"] if isinstance(s, dict) and s.get("receipt_id") and s.get("segment_id")]
    return [answer] if (answer.get("receipt_id") and answer.get("segment_id")) else []


def _read_view_v2(conn, run_id):
    row = conn.execute("SELECT json_extract(inputs_json,'$.inputs.read_view_version') FROM runs WHERE run_id=?", (run_id,)).fetchone()
    return bool(row and row[0] == "2")


def _validate_source_args(conn, run_id, tool, payload):
    from . import harness_policy, research_handoff
    searchable = isinstance(payload, dict) and 'query' in payload and (research_handoff.active(conn, run_id) or harness_policy.current(conn, run_id))
    windowed = isinstance(payload, dict) and (
        ('max_segments' in payload and _read_view_v2(conn, run_id))
        or ('segment_ids' in payload and (_read_view_v2(conn, run_id) or harness_policy.current(conn, run_id)))
    )
    if errors := schema.validate(payload, source_spec(tool, searchable=searchable, windowed=windowed)['inputSchema']):
        raise SchemaInvalid(', '.join(errors[:4]), details={'reason': 'invalid_parameter'})
    if any(isinstance(v, str) and not v.strip() or type(v) is int and v < 0 for v in payload.values()):
        bad_field = next(
            (k for k, v in payload.items() if (isinstance(v, str) and not v.strip()) or (type(v) is int and v < 0)),
            None,
        )
        raise SchemaInvalid(
            'Source text and references must be nonempty, and indices nonnegative',
            details={'reason': 'invalid_parameter', **({'field': bad_field} if bad_field else {})},
        )
    if isinstance(payload, dict) and 'segment_ids' in payload:
        sids = payload['segment_ids']
        if not isinstance(sids, list) or not sids or any(not isinstance(s, str) or not s.strip() for s in sids):
            raise SchemaInvalid(
                'segment_ids must be a nonempty list of segment_id strings',
                details={'reason': 'invalid_parameter', 'field': 'segment_ids'},
            )
        if len(set(sids)) != len(sids):
            raise SchemaInvalid(
                'segment_ids must not contain duplicates',
                details={'reason': 'invalid_parameter', 'field': 'segment_ids'},
            )


def tool_specs():
    return [contracts.native_goal_tool_spec(name) for name in TOOL_NAMES]


def source_spec(name, *, searchable=False, windowed=False):
    spec = contracts.native_goal_tool_spec(name)
    if name != READ or not (searchable or windowed):
        return spec
    schema, props, desc = spec["inputSchema"], dict(spec["inputSchema"]["properties"]), spec["description"]
    if searchable:
        desc += " For a long original, list matching paragraph locators using query (a literal word or phrase), then read a selected segment_id for its exact words and receipt."
        props["query"] = {"type": "string", "minLength": 1, "maxLength": 160}
    if windowed:
        desc += " Pass max_segments (1-32) with segment_id for a contiguous 8 KiB window, or segment_ids (1-16 distinct IDs) to batch-read non-contiguous paragraphs in one call (each gets its own receipt)."
        props["max_segments"] = {"type": "integer", "minimum": 1, "maximum": 32}
        props["segment_ids"] = {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 64},
            "minItems": 1,
            "maxItems": 16,
            "uniqueItems": True,
        }
    return {**spec, "description": desc, "inputSchema": {**schema, "properties": props}}


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _blocks(raw, fmt, *, metadata=None):
    if fmt == 'jats':
        root = published_documents.jats_article(raw)
        if metadata is not None:
            identifiers = published_documents.article_identifiers(root)
            if identifiers:
                metadata["publication_identifiers"] = sorted(identifiers)
        def name(node):
            return node.tag.rsplit('}', 1)[-1]
        blocks = []
        # Direct ancestry distinguishes an abstract from the body and prevents duplicate
        # extraction of nested inline markup. Locations keep the publisher's IDs.
        stack = [(root, '', '', '')]
        body_paragraph = False
        while stack:
            node, region, section, table = stack.pop()
            tag = name(node)
            if tag in ('front', 'abstract', 'body', 'back'):
                region = tag
            if tag == 'table-wrap':
                table = node.get('id') or 'table'
            if tag == 'sec':
                section = node.get('id') or section
            if tag in ('p', 'article-title', 'title', 'td', 'th', 'mixed-citation'):
                text = ''.join(node.itertext()).strip()
                if text:
                    locator = '/'.join(filter(None, (region, section, table, tag, node.get('id'))))
                    blocks.append((region or 'text', locator[:160], text))
                    body_paragraph |= region == 'body' and tag in ('p', 'td', 'th')
            else:
                children = []
                row = cell = 0
                for child in node:
                    tag_child = name(child)
                    position = table
                    if tag_child in ('thead', 'tbody', 'tfoot'):
                        position = '/'.join(filter(None, (position, tag_child)))
                    elif tag_child == 'tr':
                        row += 1
                        position = f'{position or "table"}/row[{row}]'
                    elif tag_child in ('td', 'th'):
                        cell += 1
                        position = f'{position or "table"}/cell[{cell}]'
                    children.append((child, region, section, position))
                stack.extend(reversed(children))
        regions = {kind for kind, _, _ in blocks}
        coverage = 'FULL_TEXT' if body_paragraph else 'ABSTRACT_ONLY' if 'abstract' in regions else 'PARTIAL_TEXT'
        return coverage, blocks
    try:
        lines = raw.decode('utf-8-sig').splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        raise SchemaInvalid('Offline text and Markdown sources must be UTF-8') from exc
    blocks = []
    start = 0
    for i, line in enumerate([*lines, '\n']):
        heading = fmt == 'markdown' and re.match(r'^ {0,3}#{1,6}\s', line)
        if line.strip() and not heading:
            continue
        if start < i:
            blocks.append(('paragraph', f'lines {start+1}-{i}', ''.join(lines[start:i]).rstrip('\r\n')))
        if heading:
            blocks.append(('heading', f'line {i+1}', line.rstrip('\r\n')))
        start = i + 1
    # For unstructured notes the whole file can be read, but its extent as a
    # publication is unknown. Explicitly abstract-only notes retain that limit.
    headings = [text.strip().strip('#').strip().strip(':').casefold() for kind, _, text in blocks
                if kind == 'heading' or text.strip().casefold() in ('abstract', 'abstract:', '摘要')]
    abstract_only = headings[-1:] in (['abstract'], ['摘要'])
    return 'ABSTRACT_ONLY' if abstract_only else 'PARTIAL_TEXT', blocks


def document_index(raw, fmt):
    if fmt == 'html':
        coverage, blocks, details = published_documents.html_blocks(raw)
    elif fmt == 'pdf':
        coverage, blocks, details = published_documents.pdf_blocks(raw)
    elif fmt == 'json':
        coverage, blocks, details = published_documents.json_blocks(raw)
    else:
        details = ({'scope': 'JATS article text; figures and supplementary files require separate reads.'}
                   if fmt == 'jats' else {})
        coverage, blocks = _blocks(raw, fmt, metadata=details)
    segments = []
    for paragraph, (kind, label, text) in enumerate(blocks, 1):
        start, part = 0, 1
        while start < len(text):
            # Bound the rendered UTF-8 JSON, including escape characters. Binary search
            # only the next native-sized window, even for a single very large paragraph.
            lo, hi = start + 1, min(len(text), start + SEGMENT_BYTES)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(ids.canonical_json(text[start:mid]).encode('utf-8')) - 2 <= SEGMENT_BYTES:
                    lo = mid
                else:
                    hi = mid - 1
            piece = text[start:lo]
            segment_id = f'p{paragraph}'
            location = label
            if start or lo < len(text):
                segment_id += f'.{part}'
                location = f'{label} characters [{start},{lo})'
            segments.append((segment_id, len(segments), kind, location, piece, _sha(piece), len(piece)))
            start, part = lo, part + 1
    if not segments and coverage != 'UNAVAILABLE':
        raise SchemaInvalid('The registered source contains no readable paragraphs')
    if fmt in ("text", "markdown"):
        # UTF-8 text segments are verbatim slices. Pin byte offsets now, while raw is available.
        offsets, cursor = {}, 0
        for ident, _, _, _, text, _, _ in segments:
            data = text.encode("utf-8")
            start = raw.index(data, cursor)
            cursor = start + len(data)
            offsets[ident] = [start, cursor]
        details["segment_bytes"] = offsets
    return coverage, segments, details


def _segments(raw, fmt):
    coverage, segments, _ = document_index(raw, fmt)
    return coverage, segments


def persist_index(conn, run_id, ref, digest, name, fmt, length, provenance, index):
    sid = 'gxs_' + ids.sha256_of_obj([run_id, ref, digest, PARSER])[:32]
    existing = conn.execute("SELECT status FROM sources WHERE source_id=?", (sid,)).fetchone()
    if existing and existing['status'] != 'REGISTERED':
        return sid
    coverage, segments, details = index
    if details:
        provenance = {**provenance, 'parsing': details}
    conn.execute("""INSERT OR IGNORE INTO sources(source_id,namespace,status,kind,title,version,blob_artifact_ref,
        blob_sha256,bytes,media_type,parser,parser_version,text_coverage,segments_count,origin,provenance_json,
        created_at) VALUES(?,?,'PARSED',?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (sid, run_id, fmt, name, digest, ref, digest, length, MEDIA[fmt], PARSER, '2', coverage,
         len(segments), 'JOB_OUTPUT' if provenance.get('job_id') else 'INGEST',
         ids.canonical_json(provenance), clock.now_iso()))
    conn.executemany('INSERT OR IGNORE INTO source_segments(source_id,segment_id,ordinal,kind,label,text,text_sha256,char_count) '
                     'VALUES(?,?,?,?,?,?,?,?)', ((sid, *segment) for segment in segments))
    conn.execute("UPDATE sources SET status='PARSED', segments_count=? WHERE source_id=? AND status='REGISTERED'",
                 (len(segments), sid))
    return sid


def persist_index_chunked(conn, run_id, ref, digest, name, fmt, length, provenance, index, *, chunk_size=5000):
    """Persist a pre-parsed source index outside any long SQLite write transaction.

    Releases the SQLite write lock between bounded segment batches so indexing large fetched
    or registered documents never starves concurrent writers with `database is locked`, and
    never overwrites terminal statuses (e.g. RETRACTED / SUPERSEDED).
    """
    if conn.in_transaction:
        return persist_index(conn, run_id, ref, digest, name, fmt, length, provenance, index)
    sid = 'gxs_' + ids.sha256_of_obj([run_id, ref, digest, PARSER])[:32]
    existing = conn.execute("SELECT status FROM sources WHERE source_id=?", (sid,)).fetchone()
    if existing and existing['status'] != 'REGISTERED':
        return sid
    coverage, segments, details = index
    if details:
        provenance = {**provenance, 'parsing': details}
    origin = 'JOB_OUTPUT' if provenance.get('job_id') else 'INGEST'
    prov_json = ids.canonical_json(provenance)
    now = clock.now_iso()
    if len(segments) <= chunk_size:
        with store.transaction(conn, transaction_owner="SourceIndex", operation="persist_source", run_id=run_id):
            return persist_index(conn, run_id, ref, digest, name, fmt, length, provenance, index)
    with store.transaction(conn, transaction_owner="SourceIndex", operation="begin_source", run_id=run_id):
        cur = conn.execute("SELECT status FROM sources WHERE source_id=?", (sid,)).fetchone()
        if cur and cur['status'] != 'REGISTERED':
            return sid
        conn.execute("""INSERT OR IGNORE INTO sources(source_id,namespace,status,kind,title,version,blob_artifact_ref,
            blob_sha256,bytes,media_type,parser,parser_version,text_coverage,segments_count,origin,provenance_json,
            created_at) VALUES(?,?,'REGISTERED',?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, run_id, fmt, name, digest, ref, digest, length, MEDIA[fmt], PARSER, '2', coverage,
             len(segments), origin, prov_json, now))
    for off in range(0, len(segments), chunk_size):
        batch = segments[off:off + chunk_size]
        with store.transaction(conn, transaction_owner="SourceIndex", operation="persist_segments", run_id=run_id):
            conn.executemany(
                'INSERT OR IGNORE INTO source_segments(source_id,segment_id,ordinal,kind,label,text,text_sha256,char_count) '
                'VALUES(?,?,?,?,?,?,?,?)',
                ((sid, *segment) for segment in batch),
            )
    with store.transaction(conn, transaction_owner="SourceIndex", operation="finalize_source", run_id=run_id):
        conn.execute("UPDATE sources SET status='PARSED', segments_count=? WHERE source_id=? AND status='REGISTERED'",
                     (len(segments), sid))
    return sid


def _lookup_source_material(conn, run_id, ref, *, cursor=None, allow_fetched=False, include_job_outputs=True):
    """Resolve an authorized registered original or same-run recorded_fetch material row."""
    material = conn.execute("""SELECT a.*,json_extract(f.value,'$.role') AS role,
        json_extract(f.value,'$.path') AS input_path FROM runs r JOIN json_each(r.inputs_json,'$.files') f
        JOIN artifacts a ON a.run_id=r.run_id AND a.artifact_ref=json_extract(f.value,'$.artifact_ref')
        AND a.sha256=json_extract(f.value,'$.sha256') WHERE r.run_id=? AND a.artifact_ref=? AND a.published=1""",
        (run_id, ref)).fetchone()
    if not material:
        material = conn.execute('''SELECT a.*, json_extract(e.payload_json,'$.role') AS role,
            json_extract(e.payload_json,'$.name') AS input_path FROM artifacts a JOIN events e USING(run_id)
            WHERE a.run_id=? AND a.artifact_ref=? AND (e.kind IN ('pi.attachment.registered','pi.specification.published') OR
                (e.kind IN ('v621.material.assigned','v621.module.material_granted','pi.branch.material_granted')
                 AND json_extract(e.payload_json,'$.source_kind')='pi_specification'))
            AND (? IS NULL OR e.event_id<=?) AND a.artifact_ref=json_extract(e.payload_json,'$.artifact_ref')
            AND a.sha256=json_extract(e.payload_json,'$.sha256') AND a.published=1 LIMIT 1''',
            (run_id, ref, cursor, cursor)).fetchone()
    if not material and include_job_outputs:
        material = conn.execute("""SELECT a.*,json_extract(e.payload_json,'$.role') AS role,
            json_extract(e.payload_json,'$.name') AS input_path FROM events e
            JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_ref=e.subject_id
            WHERE e.run_id=? AND e.subject_id=? AND e.kind='v621.material.assigned' AND e.actor='gx:job'
            AND a.origin='JOB_OUTPUT' AND a.published=1 AND a.job_id=json_extract(e.payload_json,'$.job_id')
            AND a.sha256=json_extract(e.payload_json,'$.sha256') AND (? IS NULL OR e.event_id<=?)
            ORDER BY e.event_id LIMIT 1""", (run_id, ref, cursor, cursor)).fetchone()
    if not material and allow_fetched:
        material = conn.execute("""SELECT a.*, 'fetched_material' AS role,
            coalesce(json_extract(a.provenance_json, '$.source_rel_path'), a.rel_path) AS input_path
            FROM artifacts a
            WHERE a.run_id=? AND a.artifact_ref=? AND a.origin='INGEST'
              AND a.kind='fetched_material' AND a.published=1
            LIMIT 1""", (run_id, ref)).fetchone()
    return material


def _allow_live_fetched_source(conn, run_id, *, scope='run', module=None, packet=None):
    """Single shared eligibility check for reading same-run published gx_fetch sources."""
    from . import workspace_objects
    if workspace_objects.is_blind_seat(conn=conn, run_id=run_id, scope=scope, packet=packet):
        return False
    if scope == 'run' and not module:
        return True
    if module and workspace_objects.workspace_api_version(conn, run_id) >= 1:
        return 'gx_fetch' in workspace_objects.workspace_tools_for_seat(conn, run_id, packet=packet)
    return False


def prepare_source_index(conn, run_id, ref, *, scope='run', module=None, packet=None):
    """Parse and persist an unindexed source OUTSIDE any SQLite write transaction.

    Reuses `_lookup_source_material` for both registered run/PI inputs and authorized
    same-run `fetched_material` before entering a callback receipt transaction, never
    modifying terminal source states (PARSED/RETRACTED/SUPERSEDED).
    """
    if conn.in_transaction or not isinstance(ref, str) or not ref:
        return None
    allow_fetched = _allow_live_fetched_source(conn, run_id, scope=scope, module=module, packet=packet)
    if module and allow_fetched:
        from . import workspace_objects
        if workspace_objects.is_shareable_scientific_artifact(conn, run_id, ref, src_run_id=run_id) is None:
            allow_fetched = False
    material = _lookup_source_material(conn, run_id, ref, allow_fetched=allow_fetched, include_job_outputs=False)
    if material is None:
        return None
    path = Path(material['input_path'])
    desc = read_descriptor(path.name, origin=material['origin'])
    fmt = FORMATS.get(path.suffix.lower())
    if desc['read_with'] != 'gx_read_source' or not fmt:
        return None
    digest = material['sha256']
    sid = 'gxs_' + ids.sha256_of_obj([run_id, ref, digest, PARSER])[:32]
    old_sid = 'gxs_' + ids.sha256_of_obj([run_id, ref, digest, LEGACY_PARSER])[:32]
    existing = conn.execute(
        "SELECT source_id, status FROM sources WHERE source_id IN (?,?) ORDER BY created_at LIMIT 1",
        (sid, old_sid),
    ).fetchone()
    if existing is not None and existing['status'] != 'REGISTERED':
        return existing['source_id']
    raw = ArtifactService(conn).read_bytes(ref, expected_sha256=digest)
    provenance = {'role': material['role']}
    prov_meta = store.loads(material, 'provenance_json', {})
    message_id = prov_meta.get('source_message_id')
    if message_id:
        provenance.update(source_message_id=message_id, source_kind='pi_material')
    elif material['origin'] == 'INGEST' and material['kind'] == 'fetched_material':
        fetch_info = prov_meta.get('fetch') if isinstance(prov_meta.get('fetch'), dict) else {}
        provenance.update(
            source_kind='recorded_fetch',
            original_url=fetch_info.get('original_url'),
            final_url=fetch_info.get('final_url'),
            fetched_at_utc=fetch_info.get('fetched_at_utc'),
        )
    idx = document_index(raw, fmt)
    return persist_index_chunked(conn, run_id, ref, digest, path.name, fmt, len(raw), provenance, idx)


def publication_citation(conn, run_id, supplied, visible, *, for_read=False):
    """Resolve only exact aliases of parsed, visible originals. Preserve unknown references for normal scope checks."""
    if not isinstance(supplied, str) or supplied in visible or supplied.startswith("gxa_"):
        return supplied
    rows = conn.execute("""SELECT s.source_id,s.blob_artifact_ref,s.blob_sha256,s.provenance_json,s.status,s.retraction_status FROM sources s
        JOIN json_each(?) granted ON granted.value=s.blob_artifact_ref WHERE s.namespace=?
        AND s.kind='jats'""",
        (ids.canonical_json(sorted(visible)), run_id))
    matches, withdrawn = set(), set()
    for row in rows:
        if not _parsed_source(row, allow_retracted=for_read):
            continue
        external = json.loads(row["provenance_json"]).get("external_source") or {}
        if external.get("kind") != "article":
            continue
        accession = external["accession"]
        if (supplied in (row["source_id"], external["url"], external["version"], "EuropePMC:"+accession)
                or supplied.upper() == accession):
            matched_sources = matches if _parsed_source(row) else withdrawn
            matched_sources.add(row["blob_artifact_ref"])
    matches = matches or withdrawn
    if len(matches) > 1:
        raise SchemaInvalid("This publication citation has multiple authorized originals; choose an exact artifact",
                            details={"reason":"ambiguous_publication_citation", "artifacts":sorted(matches)})
    return next(iter(matches), supplied)


@dataclass(frozen=True)
class Assessment:
    status: str
    reason_code: str
    provenance_basis: dict


_evidence_snapshots = ContextVar("gx_evidence_snapshots", default=())


def permits_evidence_io(conn):
    """An existing transaction may read blobs only inside a host-owned SQLite read snapshot."""
    return (not conn.in_transaction or
            conn in _evidence_snapshots.get() and bool(conn.execute("PRAGMA query_only").fetchone()[0]))


@contextmanager
def evidence_read(conn):
    """Pin reads together. A nested query in someone else's transaction never changes its mode."""
    if conn.in_transaction:
        yield
        return
    prior = conn.execute("PRAGMA query_only").fetchone()[0]
    conn.execute("PRAGMA query_only=ON")
    try:
        conn.execute("BEGIN")
        token = _evidence_snapshots.set((*_evidence_snapshots.get(), conn))
        try:
            yield
        finally:
            _evidence_snapshots.reset(token)
            conn.rollback()
    finally:
        if not prior:
            conn.execute("PRAGMA query_only=OFF")


def head_seq(conn, run_id=None):
    if run_id is not None:
        return conn.execute(
            "SELECT coalesce(max(event_id),0) FROM events WHERE run_id=?",
            (run_id,),
        ).fetchone()[0]
    return conn.execute("SELECT coalesce(max(event_id),0) FROM events").fetchone()[0]


def retracted_source_refs(conn, run_id):
    return [r[0] for r in conn.execute("""SELECT DISTINCT s.blob_artifact_ref FROM sources s
        JOIN artifacts a ON a.run_id=s.namespace AND a.artifact_ref=s.blob_artifact_ref AND a.sha256=s.blob_sha256
        WHERE s.namespace=? AND (s.status='RETRACTED' OR s.retraction_status='RETRACTED')
        ORDER BY s.blob_artifact_ref""", (run_id,))]


def workflow_document_origin(conn, run_id, namespace, kind, content):
    """Provenance adapter for the immutable numerical-workflow publisher and its retrospective revisions."""
    if not run_id:
        return None
    prefix = f"{run_id}/science/"
    if not namespace.startswith(prefix):
        return None
    folder = namespace[len(prefix):]
    score_folder = {"score_control": "controls", "score_evaluation": "evaluations"}.get(kind)
    if score_folder and folder != score_folder:
        return None
    if not score_folder and folder != "reassessments" and not (folder.startswith("r") and folder[1:].isdecimal()):
        return None
    run = conn.execute("SELECT workflow_id,workflow_version FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not run or run[0] != "science_grid":
        return None
    try:
        doc = json.loads(content)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(doc, dict):
        return None
    activity = "workflow:" + ids.sha256_of_obj([run_id, *run, folder, kind, doc])
    if kind == "score_control":
        points = doc.get("observations")
        if (isinstance(points, list) and len(points) == 1 and isinstance(points[0], dict)
                and type(points[0].get("score")) in (int, float)):
            return {**document_origin([], activity_id=activity), "source_role": "synthetic_control"}
        return None
    if kind == "score_evaluation":
        parent, digest, attempt = (doc.get(k) for k in ("input_ref", "input_sha256", "attempt_id"))
        if (all(isinstance(v, str) and v for v in (parent, digest, attempt))
                and conn.execute("SELECT 1 FROM artifacts WHERE run_id=? AND artifact_ref=? AND sha256=? AND published=1",
                                 (run_id, parent, digest)).fetchone()):
            return {**document_origin([parent], activity_id=attempt), "source_role": "derived_evaluation"}
        return None
    if kind == "research_proposal":
        paths = doc.get("paths")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, dict) and p.get("input_ref") for p in paths):
            return None
        parents = [p["input_ref"] for p in paths]
        parents.extend(doc[k] for k in ("previous_proposal_ref", "previous_decision_ref") if doc.get(k))
        if all(isinstance(ref, str) for ref in parents):
            return {**document_origin(parents, activity_id=activity), "source_role": kind, "criterion": doc.get("evaluator")}
        return None
    if kind == "research_evidence":
        routes = doc.get("routes")
        if not doc.get("proposal_ref") or not isinstance(routes, list) or not all(isinstance(row, dict) for row in routes):
            return None
        parents = [row[k] for row in routes for k in ("observations_ref", "evaluation_ref") if row.get(k)]
        if parents and all(isinstance(ref, str) for ref in parents) and isinstance(doc["proposal_ref"], str):
            return {**document_origin(parents, activity_id=activity), "source_role": "derived_evaluation",
                    "method_refs": [doc["proposal_ref"]]}
        return None
    if doc.get("synthetic") is True and (doc.get("method_id"), doc.get("method_version")) == ("fixture-grid", "1"):
        return {**document_origin([], activity_id=activity), "source_role": "method_input"}
    return None


def _specification_lineage(lineage):
    """A reformatting of specification documents still carries only documentary evidence."""
    documentary_roles = {"method_specification", "knowledge_specification", "method_input", "research_proposal"}
    roots = [node for node in lineage if node.get("kind") in ("PRIMARY_ACQUIRED", "DERIVED_NEW_EVALUATION")]
    return bool(lineage and (lineage[0].get("source_role") in documentary_roles or
                             (roots and all(node.get("source_role") in documentary_roles for node in roots))))


class EvidenceQuery:
    """Assess one publication instance, its ancestry and delivery at a frozen cursor."""
    def __init__(self, conn, scope_id, as_of_seq, rule_version, recipient_seat):
        self.conn = conn
        self.scope_id = scope_id
        self.as_of_seq = as_of_seq
        self.rule_version = rule_version
        self.recipient_seat = recipient_seat
        self._snapshots = {}
        self._nodes = {}
        self._measurement_rows = None
        self._endpoint_rows = {}
        self._claim_bindings = {}
        self._manifest_cache = {}
        self._declared_output_endpoints = {}
        self._endpoint_dependencies = {}
        self._incompatible_claim_refs = set()
        self._checked_originals = {}
        self.prepare_slice_origins = False

    @classmethod
    def current(cls, conn, scope_id, recipient_seat):
        return cls(conn, scope_id, head_seq(conn), v621_policy.pinned(conn, scope_id), recipient_seat)

    def _snapshot(self, scope):
        if scope not in self._snapshots:
            row = self.conn.execute("""SELECT event_id,json_extract(payload_json,'$.retracted_source_refs')
                FROM events WHERE run_id=? AND kind='v6.run.closed' AND event_id<=?
                ORDER BY event_id DESC LIMIT 1""", (scope, self.as_of_seq)).fetchone()
            self._snapshots[scope] = ((row[0], set(json.loads(row[1])) if row[1] is not None else None)
                                      if row else (None, None))
        return self._snapshots[scope]

    def _settled_origin(self, scope, ref):
        """Only a successful settlement visible at the reader's cursor proves this activity."""
        settlement = self.conn.execute("""SELECT event_id FROM events WHERE run_id=? AND event_id<=?
            AND kind='v6.node.settled' AND subject_kind='node' AND subject_id=json_extract(payload_json,'$.node_id')
            AND json_extract(payload_json,'$.status')='SUCCEEDED' AND json_extract(payload_json,'$.result_ref')=?
            ORDER BY event_id LIMIT 1""", (scope, self.as_of_seq, ref)).fetchone()
        if settlement:
            return {"kind": "DERIVED_NEW_EVALUATION", "activity_id": f"settlement:{settlement[0]}",
                    "history_complete": True}
        return None

    def _observed_origin(self, scope, ref, sha):
        """An existing intake can first acquire an attested measurement identity at observe time."""
        from .v62_outputs import acquisition_activity
        row = self.conn.execute("""SELECT json_extract(payload_json,'$.acquisition') FROM events
            WHERE run_id=? AND event_id<=? AND kind='v6.observation.added' AND subject_kind='source'
            AND json_extract(payload_json,'$.acquisition.artifact_ref')=? AND json_extract(payload_json,'$.acquisition.sha256')=?
            AND json_extract(payload_json,'$.acquisition.schema') IN ('gx.acquisition/1','gx.acquisition/2')
            ORDER BY event_id LIMIT 1""", (scope, self.as_of_seq, ref, sha)).fetchone()
        if row:
            receipt = json.loads(row[0])
            if parents := receipt.get("derived_from"):
                return {"kind": "DERIVED_SAME_SOURCE", "parents": [p["artifact_ref"] for p in parents], "activity_id": ref}
            return {"kind": "PRIMARY_ACQUIRED", "history_complete": True,
                    "activity_id": acquisition_activity(receipt["dependencies"]) or ref}
        return None

    def _transfer_parents(self, scope, ref, blob_sha):
        """The parent a recorded transfer of these bytes names, followed even when undoing it gave the same bytes."""
        transfer = self.conn.execute("""SELECT json_extract(t.value,'$.parent_artifact_ref')
            FROM events e,json_each(e.payload_json,'$.material_transfers') t WHERE e.run_id=?
            AND e.kind='v6.research.successor_opened' AND e.event_id<=?
            AND json_extract(t.value,'$.artifact_ref')=? AND json_extract(t.value,'$.sha256')=?""",
            (scope, self.as_of_seq, ref, blob_sha)).fetchone()
        return [transfer[0]] if transfer else None

    def _gate_sliced(self, scope, ref, parent_sha, parent):
        """Whether the consumption gate published `ref` in this run from exactly this parent cohort."""
        return self.conn.execute("""SELECT 1 FROM artifacts a JOIN artifacts p ON p.run_id=a.run_id
            WHERE a.artifact_ref=? AND a.put_by='gx_consumption_gate' AND a.run_id=?
            AND p.artifact_ref=? AND p.sha256=?""", (ref, scope, parent, parent_sha)).fetchone() is not None

    def _admitted(self, scope, ref, blob_sha):
        """Whether these bytes were admitted among the run's inputs, attachments or assigned materials."""
        return self.conn.execute("""SELECT 1 FROM runs r,json_each(r.inputs_json,'$.files') f
            WHERE r.run_id=? AND json_extract(f.value,'$.artifact_ref')=? AND json_extract(f.value,'$.sha256')=?
            UNION ALL SELECT 1 FROM events WHERE run_id=? AND event_id<=?
            AND kind IN ('pi.attachment.registered','v621.material.assigned')
            AND coalesce(json_extract(payload_json,'$.artifact_ref'),subject_id)=?
            AND json_extract(payload_json,'$.sha256')=? LIMIT 1""",
            (scope, ref, blob_sha, scope, self.as_of_seq, ref, blob_sha)).fetchone() is not None

    def _slice_members(self, scope, ref, blob_sha, seq, provenance):
        """The members of a gate slice, rebuilt from the receipts the gate held when it published the slice."""
        from .consumption_gate import archived_slice_origin
        return archived_slice_origin(self.conn, scope, ref, blob_sha, provenance, seq,
                                     prepare=self.prepare_slice_origins)

    def _node(self, ref):
        if ref not in self._nodes:
            self._nodes[ref] = self._read_node(ref)
        return self._nodes[ref]

    def _read_node(self, ref):
        row = self.conn.execute("""SELECT a.run_id,a.job_id,a.origin,a.sha256,a.provenance_json,a.put_by,e.event_id,
            json_extract(e.payload_json,'$.evidence_origin'),a.kind FROM artifacts a JOIN events e
            ON e.subject_kind='artifact' AND e.subject_id=a.artifact_ref AND e.run_id=a.run_id
            AND e.kind='artifact.published' AND e.event_id<=? WHERE a.artifact_ref=? AND a.published=1
            AND a.sha256=json_extract(e.payload_json,'$.sha256') ORDER BY e.event_id LIMIT 1""",
            (self.as_of_seq, ref)).fetchone()
        if row is None:
            return None
        scope, job, origin, blob_sha, provenance, publisher, seq, recorded, art_kind = row
        snap_seq, snapshot = self._snapshot(scope)
        if recorded:
            fact = json.loads(recorded)
        else:
            details = json.loads(provenance or "{}")
            fact = upcasters.unrecorded_evidence_origin(
                ref, job, origin, details, transferred_from=partial(self._transfer_parents, scope, ref, blob_sha),
                gate_parent_published=partial(self._gate_sliced, scope, ref, details.get("parent_cohort_sha256")),
                admitted=partial(self._admitted, scope, ref, blob_sha), history_complete=snapshot is not None)
        if not fact or fact.get("kind") == "UNKNOWN":
            if origin == "BACKEND":
                attested = self.conn.execute("""SELECT json_extract(payload_json,'$.evidence_origin') FROM events
                    WHERE run_id=? AND subject_id=? AND kind='gx.catalog.publication_attested'
                      AND event_id<=? AND json_extract(payload_json,'$.sha256')=?
                      AND json_extract(payload_json,'$.published_seq')=? ORDER BY event_id LIMIT 1""",
                    (scope, ref, self.as_of_seq, blob_sha, seq)).fetchone()
                fact = json.loads(attested[0]) if attested else self._settled_origin(scope, ref) or fact
                if (not fact or fact.get("kind") == "UNKNOWN") and self.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_edges'"
                ).fetchone() is not None:
                    imp_row = self.conn.execute(
                        """SELECT src_run, src_ref FROM workspace_edges
                           WHERE dst_run=? AND dst_ref=? AND relation='cross_run_import'
                           ORDER BY ordinal ASC LIMIT 1""",
                        (scope, ref),
                    ).fetchone()
                    if imp_row is not None and imp_row[1]:
                        fact = {
                            "kind": "DERIVED_SAME_SOURCE",
                            "parents": [str(imp_row[1])],
                            "activity_id": f"cross_run_import:{imp_row[0]}:{imp_row[1]}",
                        }
            elif origin == "INGEST":
                fact = self._observed_origin(scope, ref, blob_sha) or fact
            elif origin == "HOST_PUT" and provenance:
                # Never promote unattested legacy HOST_PUT blobs to ELIGIBLE / RECORDED_FETCH!
                # Only preserve non-eligible RECORDED_WORKSTATION_EXEC display for historical script outputs.
                try:
                    wdetails = json.loads(provenance)
                except Exception:
                    wdetails = {}
                if isinstance(wdetails, dict) and (
                    art_kind == "workspace_output" or wdetails.get("provenance_level") == "recorded_exec"
                ):
                    eparents: list[str] = []
                    if self.conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_edges'"
                    ).fetchone() is not None:
                        eparents = [
                            str(r[0]) for r in self.conn.execute(
                                "SELECT DISTINCT src_ref FROM workspace_edges WHERE dst_run=? AND dst_ref=? ORDER BY ordinal ASC",
                                (scope, ref),
                            ).fetchall()
                            if r[0]
                        ]
                    fact = {
                        "kind": "RECORDED_WORKSTATION_EXEC",
                        "activity_id": ref,
                        "parents": eparents,
                        "provenance_level": str(wdetails.get("provenance_level") or "recorded_exec"),
                        **({"command_sha256": wdetails["command_sha256"]} if wdetails.get("command_sha256") else {}),
                        **({"exit_code": wdetails["exit_code"]} if "exit_code" in wdetails else {}),
                        **({"isolation_mode": wdetails["isolation_mode"]} if wdetails.get("isolation_mode") else {}),
                        "history_complete": False,
                    }
        # Original receipt groups were already conclusive when every member was bound.
        fact = upcasters.unrecorded_slice_members(fact, publisher, partial(json.loads, provenance or "{}"),
                                                  partial(self._slice_members, scope, ref, blob_sha, seq))
        node = {"artifact_ref": ref, "scope_id": scope, "blob_sha": blob_sha, "published_seq": seq, **fact}
        flags = self.conn.execute("""SELECT s.status,s.retraction_status,e.event_id,e.kind
            FROM sources s LEFT JOIN events e ON e.subject_kind='source' AND e.subject_id=s.source_id
            AND (e.run_id IS NULL OR e.run_id=s.namespace) AND e.new_state='RETRACTED'
            AND e.kind IN ('source.transition','evidence.withdrawal.observed')
            WHERE s.namespace=? AND s.blob_artifact_ref=? AND s.blob_sha256=?""", (scope, ref, blob_sha))
        dated = []
        observed = []
        currently_withdrawn = False
        for state, flag, event, kind in flags:
            currently_withdrawn |= _withdrawn(state, flag)
            if event is not None:
                (dated if kind == "source.transition" else observed).append(event)
        if (snapshot is not None and ref in snapshot) or any(e <= self.as_of_seq for e in dated + observed):
            node["source_state"] = "SOURCE_RETRACTED"
            node["withdrawal_seq"] = min((e for e in dated + observed if e <= self.as_of_seq), default=snap_seq)
        elif currently_withdrawn and not dated:
            if not observed and self.as_of_seq == head_seq(self.conn) and snap_seq != self.as_of_seq:
                node["source_state"] = "SOURCE_RETRACTED"
            else:
                # A dated observation cannot invalidate an intervening live cursor.
                # Old close events without a withdrawal snapshot retain their uncertainty.
                at_close = snap_seq == self.as_of_seq
                known_at_cursor = (snapshot is not None if at_close else
                                   bool(observed and (recorded or node.get("history_complete"))))
                if not known_at_cursor:
                    node["source_state"] = "HISTORY_INCOMPLETE"
        return node

    def _alternative_state(self, group, scope, examining):
        # An unopened or partly withdrawn alternative set cannot identify the original instance.
        for candidate in group:
            if candidate in examining or self._source(candidate, examining, scope=scope).reason_code != "SOURCE_RETRACTED":
                return "ORIGIN_UNPROVEN"
        return "SOURCE_RETRACTED" if group else "ORIGIN_UNPROVEN"

    def _source(self, ref, examining=frozenset(), *, scope=None, finding_refs=()):
        basis = {"scope_id": self.scope_id, "as_of_seq": self.as_of_seq, "rule_version": self.rule_version,
                 "recipient_seat": self.recipient_seat, "artifact_ref": ref, "lineage": []}
        seen, rooted, dependents, gaps = set(), set(), {}, []
        first_gap = None
        first_retracted = None
        parent_of = {}

        def _note_gap(code, *, node_ref, parent_ref=None, detail=None):
            nonlocal first_gap, first_retracted
            gaps.append(code)
            entry = {"artifact_ref": node_ref, "reason_code": code}
            if parent_ref is not None:
                entry["parent_ref"] = parent_ref
            if detail:
                entry["detail"] = detail
            if first_gap is None:
                first_gap = entry
            if code == "SOURCE_RETRACTED" and first_retracted is None:
                first_retracted = entry

        work = [ref]
        while work:
            name = work.pop()
            if name in seen:
                continue
            seen.add(name)
            node = self._node(name)
            if not node or (name == ref and node["scope_id"] != (scope or self.scope_id)):
                _note_gap(
                    "ORIGIN_UNPROVEN",
                    node_ref=parent_of.get(name, name),
                    parent_ref=name if name in parent_of else None,
                    detail="scope_mismatch" if node else "missing_or_unpublished_node",
                )
                continue
            if name == ref and finding_refs and node.get("source_role") == "signed_report":
                # Only a citation set actually registered by the signed finding can narrow its lineage.
                bound = next((f for f in node["findings"] if set(f["parents"]) == set(finding_refs)), None)
                if bound is not None:
                    node = dict(node, parents=bound["parents"], finding_index=bound["index"])
            basis["lineage"].append(node)
            if state := node.get("source_state"):
                _note_gap(state, node_ref=name, detail="source_state")
            if node.get("kind") == "DERIVED_SAME_SOURCE":
                parents = [*node.get("parents", ()), *node.get("member_artifact_refs", ())]
                for group in node.get("member_source_groups", ()):
                    alt_state = self._alternative_state(group, node["scope_id"], examining | {name})
                    _note_gap(alt_state, node_ref=name, detail="alternative_source_group")
                if not parents:
                    _note_gap("ORIGIN_UNPROVEN", node_ref=name, detail="empty_parents")
                for parent in parents:
                    dependents.setdefault(parent, []).append(name)
                    parent_of.setdefault(parent, name)
                work.extend(reversed(parents))
            elif node.get("kind") == "RECORDED_WORKSTATION_EXEC":
                # Follow workstation input edges so retracted parents STILL mark downstream script outputs
                # INELIGIBLE / SOURCE_RETRACTED, while keeping unverified script outputs distinct from VERIFIED_ORIGIN!
                parents = list(node.get("parents", ()))
                for parent in parents:
                    dependents.setdefault(parent, []).append(name)
                    parent_of.setdefault(parent, name)
                work.extend(reversed(parents))
                _note_gap("RECORDED_WORKSTATION_EXEC", node_ref=name, detail="unverified_workstation_exec")
            elif node.get("kind") not in ("PRIMARY_ACQUIRED", "DERIVED_NEW_EVALUATION"):
                _note_gap("ORIGIN_UNPROVEN", node_ref=name, detail=f"origin_kind:{node.get('kind')}")
            elif node.get("history_complete"):
                rooted.add(name)
            else:
                _note_gap("HISTORY_INCOMPLETE", node_ref=name, detail="history_incomplete")

        # A back edge is not a custody break if the entire cycle reaches a known root.
        # Every reachable branch, including leaves outside such cycles, must have one.
        work = list(rooted)
        while work:
            for child in dependents.get(work.pop(), ()):
                if child not in rooted:
                    rooted.add(child)
                    work.append(child)
        if not gaps and seen != rooted:
            unrooted = sorted(seen - rooted)[0]
            _note_gap("UNROOTED_CYCLE", node_ref=unrooted, detail="unrooted_cycle")
        # Codex P1-02: For `script -> plugin -> script` chains, propagate withdrawal from any
        # upstream DERIVED_NEW_EVALUATION producer's sealed operands through outer workstation outputs!
        if "SOURCE_RETRACTED" not in gaps and "RECORDED_WORKSTATION_EXEC" in gaps:
            for enode in basis["lineage"]:
                if enode.get("kind") != "DERIVED_NEW_EVALUATION":
                    continue
                eref = enode["artifact_ref"]
                ekey = ("ws_eval", eref)
                if ekey in examining:
                    continue
                esup = self._untyped_input_support(eref, examining | {ekey}, scope=enode.get("scope_id"))
                retracted_hit = (
                    esup.status == "INELIGIBLE" and esup.reason_code == "SOURCE_RETRACTED"
                ) or any(
                    o.get("status") == "INELIGIBLE" and o.get("reason_code") == "SOURCE_RETRACTED"
                    for o in esup.provenance_basis.get("endpoint_outcomes", ())
                )
                if retracted_hit:
                    _note_gap("SOURCE_RETRACTED", node_ref=eref, detail="upstream_evaluation_operand_retracted")
                    break
        if "SOURCE_RETRACTED" in gaps:
            if first_retracted is not None:
                basis["first_gap"] = first_retracted
            return Assessment("INELIGIBLE", "SOURCE_RETRACTED", basis)
        if gaps:
            if first_gap is not None:
                basis["first_gap"] = first_gap
            return Assessment("UNKNOWN", gaps[0], basis)
        if any(
            n.get("kind") == "PRIMARY_ACQUIRED" and n.get("acquisition_kind") == "recorded_fetch"
            for n in basis["lineage"]
        ) and not any(n.get("kind") == "DERIVED_NEW_EVALUATION" for n in basis["lineage"]):
            return Assessment("ELIGIBLE", "RECORDED_FETCH", basis)
        return Assessment("ELIGIBLE", "VERIFIED_ORIGIN", basis)

    def source(self, artifact_ref):
        with evidence_read(self.conn):
            return self._source(artifact_ref)

    def withdrawal_witnesses(self):
        """Pin the instances visited by a single source query, including nested alternative groups."""
        return tuple((n["scope_id"], n["artifact_ref"], n["blob_sha"], n.get("withdrawal_seq"))
                     for n in self._nodes.values() if n and n.get("source_state") == "SOURCE_RETRACTED")

    def _read_sealed_input(self, pin):
        try:
            return json.loads(ArtifactService(self.conn).read_bytes(
                pin["artifact_ref"], expected_sha256=pin["sha256"]))
        except (ValueError, OSError, GxError):
            return None

    def _job_was_executed(self, job_id):
        """True when `job_id` has an actual execution lifecycle record (distinguishing real jobs whose
        manifest was deleted from legacy synthetic test stubs that only ran `INSERT INTO jobs`)."""
        if (
            self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='v6_nodes'").fetchone() is not None
            and self.conn.execute("SELECT 1 FROM v6_nodes WHERE job_id=? LIMIT 1", (job_id,)).fetchone() is not None
        ):
            return True
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone() is not None:
            if self.conn.execute(
                "SELECT 1 FROM events WHERE subject_id=? AND kind IN ('job.transition','job.created','v6.node.settled') LIMIT 1",
                (job_id,),
            ).fetchone() is not None:
                return True
        return False

    def _producer_manifest(self, ref):
        """Read and cache a job output's prospective execution manifest once, failing closed on missing/corrupt receipts."""
        if ref in self._manifest_cache:
            return self._manifest_cache[ref]
        from . import manifest
        node = self._node(ref) or {}
        eff_scope = node.get("scope_id") or self.scope_id
        pub = self.conn.execute(
            "SELECT job_id FROM artifacts WHERE artifact_ref=? AND run_id=? AND published=1",
            (ref, eff_scope),
        ).fetchone()
        job = (pub and pub[0]) or node.get("producer_job_id")
        if not job:
            res = {"job_id": None, "status": "none", "receipt": None, "output": None, "port": None}
            self._manifest_cache[ref] = res
            return res
        if not self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='p0_execution_manifests'"
        ).fetchone():
            has_job = (
                self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone() is not None
                and self.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (job,)).fetchone() is not None
            )
            res = {
                "job_id": job,
                "status": "unsealed" if has_job else "none",
                "reason": "table_missing" if has_job else None,
                "receipt": None,
                "output": None,
                "port": None,
            }
            self._manifest_cache[ref] = res
            return res
        try:
            receipt = manifest.read_manifest(self.conn, job, missing_ok=True)
        except (GxError, ValueError, TypeError):
            res = {"job_id": job, "status": "unsealed", "reason": "corrupt", "receipt": None, "output": None, "port": None}
            self._manifest_cache[ref] = res
            return res
        if not receipt:
            has_job = (
                self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone() is not None
                and self.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (job,)).fetchone() is not None
            )
            miss_reason = ("missing_executed" if self._job_was_executed(job) else "missing_unexecuted") if has_job else None
            res = {
                "job_id": job,
                "status": "unsealed" if has_job else "none",
                "reason": miss_reason,
                "receipt": None,
                "output": None,
                "port": None,
            }
            self._manifest_cache[ref] = res
            return res
        completion = receipt.get("completion") or {}
        output = next(
            (item for item in completion.get("outputs", ())
             if item.get("artifact_ref") == ref and item.get("sha256") == node.get("blob_sha")),
            None,
        )
        if not output or completion.get("status") != "SUCCEEDED":
            inc_reason = "incomplete_executed" if self._job_was_executed(job) else "incomplete"
            res = {"job_id": job, "status": "unsealed", "reason": inc_reason, "receipt": receipt, "output": None, "port": None}
            self._manifest_cache[ref] = res
            return res
        admission = receipt.get("admission") or {}
        from . import v62_outputs
        adm_schema = admission.get("schema")
        comp_schema = completion.get("schema")
        is_v2 = adm_schema == "gx.execution-manifest.admission/2" or comp_schema == "gx.execution-manifest.completion/2"
        is_versioned = is_v2 or adm_schema == "gx.execution-manifest.admission/1" or comp_schema == "gx.execution-manifest.completion/1"
        # Cross-check completion output against the independent settlement witness in `jobs.outcome_json`
        # whenever recorded (regardless of mutable manifest schema tags), catching coordinated dual-document
        # manifest rewrites including schema-tag removal and uncited upstream ancestors.
        settled_out = None
        if self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone():
            jrow = self.conn.execute("SELECT outcome_json FROM jobs WHERE job_id=?", (job,)).fetchone()
            if jrow and jrow[0]:
                try:
                    outcome_doc = json.loads(jrow[0])
                except (ValueError, TypeError):
                    outcome_doc = None
                if isinstance(outcome_doc, dict) and isinstance(outcome_doc.get("outputs"), list):
                    settled_out = next(
                        (
                            o for o in outcome_doc["outputs"]
                            if isinstance(o, dict) and o.get("artifact_ref") == ref and o.get("sha256") == node.get("blob_sha")
                        ),
                        None,
                    )
                    if settled_out is None or any(
                        output.get(k) != settled_out.get(k)
                        for k in (
                            "output_name", "declaration_name", "kind", "nature",
                            "runner_sha256", "source_inputs", "claim_dependencies", "endpoint_dependencies",
                        )
                    ):
                        res = {"job_id": job, "status": "unsealed", "reason": "outcome_mismatch", "receipt": receipt, "output": None, "port": None}
                        self._manifest_cache[ref] = res
                        return res
        effective_v2 = bool(is_v2 or (settled_out is not None and "declaration_name" in settled_out))
        effective_versioned = bool(is_versioned or effective_v2)
        if effective_v2 or (effective_versioned and "output_declarations" in admission):
            try:
                binding = v62_outputs._binding(admission, output)
            except (GxError, KeyError, TypeError):
                res = {"job_id": job, "status": "unsealed", "reason": "binding_mismatch", "receipt": receipt, "output": None, "port": None}
                self._manifest_cache[ref] = res
                return res
            if (
                output.get("runner_sha256", output.get("sha256")) != output.get("sha256")
                or any(output.get(k) != v for k, v in binding.items())
            ):
                res = {"job_id": job, "status": "unsealed", "reason": "binding_mismatch", "receipt": receipt, "output": None, "port": None}
                self._manifest_cache[ref] = res
                return res
            port = next(
                (d for d in admission.get("output_declarations", ()) if d.get("name") == binding["declaration_name"]),
                {},
            )
        else:
            decl_name = output.get("declaration_name", output.get("output_name"))
            out_name = output.get("output_name") or ""
            port = next(
                (d for d in admission.get("output_declarations", ())
                 if d.get("name") == decl_name
                 or (out_name and d.get("name") and out_name.startswith(f"{d.get('name')}/"))),
                {},
            )
        # Re-verify sealed claim_dependencies & endpoint_dependencies against frozen admission
        # (reusing bind_claim_dependencies + endpoint_dependencies without external IO).
        sc = admission.get("science_contract")
        has_sc = "science_contract" in admission
        has_cd = "claim_dependencies" in output
        has_ed = "endpoint_dependencies" in output
        if has_sc or has_ed or (effective_v2 and has_cd):
            if sc is not None and not isinstance(sc, dict):
                res = {"job_id": job, "status": "unsealed", "reason": "incompatible_sealed_claims", "receipt": receipt, "output": None, "port": None}
                self._manifest_cache[ref] = res
                return res
            cd_map = sc.get("claim_dependencies") if isinstance(sc, dict) else None
            if cd_map is not None and not isinstance(cd_map, dict):
                res = {"job_id": job, "status": "unsealed", "reason": "incompatible_sealed_claims", "receipt": receipt, "output": None, "port": None}
                self._manifest_cache[ref] = res
                return res
            decl_key = (
                port.get("name")
                if (isinstance(cd_map, dict) and port.get("name") in cd_map)
                else output.get("output_name")
            )
            declarations = cd_map.get(decl_key, {}) if isinstance(cd_map, dict) else {}
            if not isinstance(declarations, dict):
                res = {"job_id": job, "status": "unsealed", "reason": "incompatible_sealed_claims", "receipt": receipt, "output": None, "port": None}
                self._manifest_cache[ref] = res
                return res
            try:
                expected_claims = v62_outputs.bind_claim_dependencies(declarations, admission.get("inputs") or ())
                expected_ep = (
                    v62_outputs.endpoint_dependencies(port, admission.get("inputs") or (), expected_claims)
                    if port else {}
                )
            except (GxError, AttributeError, KeyError, TypeError, ValueError):
                res = {"job_id": job, "status": "unsealed", "reason": "incompatible_sealed_claims", "receipt": receipt, "output": None, "port": None}
                self._manifest_cache[ref] = res
                return res
            pinned_claims = output.get("claim_dependencies", {})
            claims_ok = True
            if has_sc:
                if not all(pinned_claims.get(k) == v for k, v in expected_claims.items()):
                    claims_ok = False
                else:
                    extra_keys = set(pinned_claims) - set(expected_claims)
                    if extra_keys and (effective_versioned or (isinstance(sc, dict) and "claim_dependencies" in sc)):
                        # Only legacy pre-endpoint_dependencies completions could mix inferred endpoint
                        # names into claim_dependencies, and every extra key must match expected_ep exactly.
                        if (
                            has_ed
                            or not port
                            or not (extra_keys <= set(expected_ep))
                            or not all(pinned_claims[k] == expected_ep[k] for k in extra_keys)
                        ):
                            claims_ok = False
            elif effective_v2 and has_cd:
                if has_ed or not port or pinned_claims != expected_ep:
                    claims_ok = False
            ep_ok = True
            if has_ed and (not port or output.get("endpoint_dependencies") != expected_ep):
                ep_ok = False
            if not claims_ok or not ep_ok:
                res = {"job_id": job, "status": "unsealed", "reason": "incompatible_sealed_claims", "receipt": receipt, "output": None, "port": None}
                self._manifest_cache[ref] = res
                return res
        res = {"job_id": job, "status": "ok", "receipt": receipt, "output": output, "port": port}
        self._manifest_cache[ref] = res
        return res

    def _output_claims(self, ref):
        from adapters.scientific.method_contracts import compatible_contract, historical_claim_declarations
        from .v62_outputs import bind_claim_dependencies, endpoint_dependencies

        if ref in self._claim_bindings:
            return self._claim_bindings[ref]
        claims = {}
        pm = self._producer_manifest(ref)
        if pm["status"] == "ok":
            receipt = pm["receipt"]
            output = pm["output"]
            admission = receipt["admission"]
            port = pm["port"] or {}
            self._declared_output_endpoints[ref] = set(port.get("metric_specs", {}))
            contract = admission.get("science_contract")
            if contract is None:
                # Explicit retrospective projection only from the pinned method and sealed bindings.
                cap = admission["capability"]
                contract = compatible_contract(f"{cap['id']}@{cap['version']}")
            cd_map = contract.get("claim_dependencies") or {}
            decl_key = port.get("name") if (isinstance(cd_map, dict) and port.get("name") in cd_map) else output["output_name"]
            declarations = cd_map.get(decl_key, {}) if isinstance(cd_map, dict) else {}
            claims = bind_claim_dependencies(declarations, admission["inputs"])
            # Older completions mixed inferred endpoint names into this dictionary.
            # The domain's claim namespace comes from its own frozen declaration.
            pinned = output.get("claim_dependencies", {})
            compatible = "science_contract" not in admission or all(pinned.get(k) == v for k, v in claims.items())
            if not compatible:
                claims = {}
                self._incompatible_claim_refs.add(ref)
            elif contract or "science_contract" not in admission:
                extra = historical_claim_declarations(
                    admission, contract, decl_key, claims.keys(), self._read_sealed_input)
                if extra:
                    claims.update(bind_claim_dependencies(extra, admission["inputs"]))
            # Older workers sealed the output declaration and its actual source
            # roles before support was stored per endpoint. Replay those same pins.
            if port and compatible:
                pins = output.get("endpoint_dependencies")
                self._endpoint_dependencies[ref] = (pins if pins is not None else
                                                    endpoint_dependencies(port, admission["inputs"], claims))
        self._claim_bindings[ref] = claims
        return claims

    def _manifest_source_role_binding(self, ref):
        """Fallback operand binding from sealed `output_declarations[].source_roles` when a plugin
        declares no `claim_dependencies` or `endpoint_dependencies` (e.g. `gx.method_contract/1` plugins)."""
        if ref in self._incompatible_claim_refs:
            return {"inputs": [], "missing_roles": ["incompatible_sealed_claims"], "implicit_roles": False}
        pm = self._producer_manifest(ref)
        if pm["status"] == "none":
            return None
        if pm["status"] != "ok":
            return {"inputs": [], "missing_roles": ["unsealed_producer_manifest"]}
        admission = pm["receipt"].get("admission") or {}
        port = pm["port"] or {}
        # Match v62_outputs._binding: when `source_roles` is omitted (None), ALL admitted inputs are operands;
        # only an explicit empty list `[]` declares zero input operands!
        raw_roles = port.get("source_roles") if isinstance(port, dict) else None
        if raw_roles is None:
            pins = [
                {"role": item["role"], "artifact_ref": item["artifact_ref"], "sha256": item["sha256"]}
                for item in (admission.get("inputs") or ())
                if isinstance(item, dict) and isinstance(item.get("artifact_ref"), str) and isinstance(item.get("sha256"), str)
            ]
            return {"inputs": pins, "missing_roles": [], "implicit_roles": True} if pins else None
        role_set = {str(r) for r in raw_roles if isinstance(r, str) and r}
        if not role_set:
            return None
        pins = [
            {"role": item["role"], "artifact_ref": item["artifact_ref"], "sha256": item["sha256"]}
            for item in (admission.get("inputs") or ())
            if isinstance(item, dict) and item.get("role") in role_set
            and isinstance(item.get("artifact_ref"), str) and isinstance(item.get("sha256"), str)
        ]
        if not pins:
            return {"inputs": [], "missing_roles": sorted(role_set), "implicit_roles": False}
        return {"inputs": pins, "missing_roles": [], "implicit_roles": False}

    def _claim_assessment(self, ref, claim, basis, examining=frozenset(), binding=None):
        bindings = self._output_claims(ref)
        if binding is None:
            binding = bindings.get(claim, {})
        decision = self._input_assessment(ref, claim, basis, examining, binding)
        empty = binding.get("empty_population", {})
        measured = empty.get("source_claim")
        if decision.status == "ELIGIBLE" or measured not in bindings:
            return decision
        population = self._input_assessment(ref, measured, basis, examining)
        if population.status != "ELIGIBLE":
            return decision
        # All populations from which the scoped count can be drawn must be
        # demonstrably empty. A zero count for just one assay stage is insufficient.
        fields = empty.get("count_fields", ())
        pin = basis["lineage"][0]["blob_sha"]
        try:
            report = json.loads(ArtifactService(self.conn).read_bytes(ref, expected_sha256=pin))
        except (OSError, ValueError, GxError):
            return decision
        if fields and isinstance(report, dict) and all(type(report.get(k)) is int and report[k] == 0 for k in fields):
            return Assessment("ELIGIBLE", "PROVEN_EMPTY_POPULATION", {
                **population.provenance_basis, "claim": claim, "empty_counts": {k: 0 for k in fields}})
        return decision

    def endpoint_support(self, ref, endpoint):
        """Evaluate a bound producer endpoint without implying that a seat read it."""
        with evidence_read(self.conn):
            return self._endpoint_support(ref, endpoint, frozenset(), consumed=False)

    def _inherited_eval_support(self, upstream_ref, source, examining, *, endpoint=None, consumed=True):
        """For a DERIVED_SAME_SOURCE transfer/import of a producer DERIVED_NEW_EVALUATION output
        (same Run or cross-Run), recursively assess that producer's sealed manifest operands."""
        eval_nodes = [
            n for n in source.provenance_basis.get("lineage", ())
            if n.get("kind") == "DERIVED_NEW_EVALUATION" and n.get("artifact_ref") != upstream_ref
        ]
        if not eval_nodes:
            return None
        outcomes = []
        for enode in eval_nodes:
            eref = enode["artifact_ref"]
            escope = enode.get("scope_id")
            ekey = ("eval_alias", eref, endpoint)
            if ekey in examining:
                outcomes.append(Assessment("UNKNOWN", "CLAIM_DEPENDENCY_CYCLE", source.provenance_basis))
                continue
            if endpoint is not None:
                res = self._endpoint_support(eref, endpoint, examining | {ekey}, consumed=consumed, scope=escope)
            else:
                res = self._untyped_input_support(eref, examining | {ekey}, scope=escope)
            outcomes.append(res)
        decisive = min(outcomes, key=self._outcome_rank)
        merged_inputs = list(source.provenance_basis.get("inputs", ()))
        ambiguous_eps = []
        endpoint_outcomes = []
        for o in outcomes:
            merged_inputs.extend(o.provenance_basis.get("inputs", ()))
            for ep in o.provenance_basis.get("ambiguous_endpoints", ()):
                if ep not in ambiguous_eps:
                    ambiguous_eps.append(ep)
            endpoint_outcomes.extend(o.provenance_basis.get("endpoint_outcomes", ()))
        basis = {
            **source.provenance_basis,
            "claims": decisive.provenance_basis.get("claims", {}),
            "inputs": merged_inputs,
            **({"ambiguous_endpoints": ambiguous_eps} if ambiguous_eps else {}),
            **({"endpoint_outcomes": endpoint_outcomes} if endpoint_outcomes else {}),
            **({"first_gap": decisive.provenance_basis["first_gap"]} if decisive.provenance_basis.get("first_gap") else {}),
            "delegated_producers": [n["artifact_ref"] for n in eval_nodes],
        }
        return Assessment(decisive.status, decisive.reason_code, basis)

    def _refine_metric_or_manifest_support(self, ref, metric_id, basis, examining):
        """Evaluate endpoint support with fail-closed manifest fallback and implicit multi-input operand propagation."""
        support = self._metric_support(ref, metric_id, basis, examining)
        if support is not None:
            # Codex P0-03: If endpoint_dependencies produced an empty binding for omitted `source_roles`
            # on a multi-input output, still inspect all admitted operands for retraction or workstation exec!
            if (
                support.status == "UNKNOWN"
                and support.reason_code == "CLAIM_DEPENDENCIES_UNPROVEN"
                and not support.provenance_basis.get("inputs")
            ):
                role_binding = self._manifest_source_role_binding(ref)
                if role_binding is not None:
                    ekey = ("source_roles", ref)
                    if ekey not in examining:
                        rb = self._input_assessment(
                            ref, "_source_roles", basis, examining | {ekey}, binding=role_binding,
                        )
                        if rb.status == "INELIGIBLE" or rb.reason_code == "RECORDED_WORKSTATION_EXEC":
                            return rb
            return support
        return None

    def _endpoint_support(self, ref, endpoint, examining, *, consumed, scope=None):
        source = self._source(ref, scope=scope)
        identity = (ref, endpoint)
        if source.status != "ELIGIBLE":
            return source
        if identity in examining:
            return Assessment("UNKNOWN", "CLAIM_DEPENDENCY_CYCLE", source.provenance_basis)
        support = self._refine_metric_or_manifest_support(ref, endpoint, source.provenance_basis, examining | {identity})
        if support:
            return support
        if consumed and ref in self._declared_output_endpoints and endpoint not in self._declared_output_endpoints[ref]:
            return Assessment("UNKNOWN", "ENDPOINT_UNBOUND", source.provenance_basis)
        inherited = self._inherited_eval_support(ref, source, examining | {identity}, endpoint=endpoint, consumed=consumed)
        if inherited is not None:
            return inherited
        # Codex P0-01: Missing/unsealed producer manifest or role-bound operands MUST NEVER fall back to ELIGIBLE!
        role_binding = self._manifest_source_role_binding(ref)
        if role_binding is not None:
            ekey = ("source_roles", ref)
            if ekey in examining:
                return Assessment("UNKNOWN", "CLAIM_DEPENDENCY_CYCLE", source.provenance_basis)
            return self._input_assessment(
                ref, "_source_roles", source.provenance_basis, examining | {ekey}, binding=role_binding,
            )
        return source

    def _untyped_input_support(self, upstream_ref, examining, *, scope=None):
        """An entire-file input has a known basis when its endpoints share frozen dependencies."""
        upstream_claims = self._output_claims(upstream_ref)
        if not upstream_claims and not self._endpoint_dependencies.get(upstream_ref):
            source = self._source(upstream_ref, scope=scope)
            if source.status != "ELIGIBLE":
                return source
            inherited = self._inherited_eval_support(upstream_ref, source, examining, endpoint=None, consumed=True)
            if inherited is not None:
                return inherited
            role_binding = self._manifest_source_role_binding(upstream_ref)
            if role_binding is not None:
                ekey = ("source_roles", upstream_ref)
                if ekey in examining:
                    return Assessment("UNKNOWN", "CLAIM_DEPENDENCY_CYCLE", source.provenance_basis)
                return self._input_assessment(
                    upstream_ref, "_source_roles", source.provenance_basis, examining | {ekey}, binding=role_binding,
                )
            return source
        declared = set(self._declared_output_endpoints.get(upstream_ref, ()))
        claimed = {m for b in upstream_claims.values() for m in b.get("metrics", ())}
        ep_dep_keys = set(self._endpoint_dependencies.get(upstream_ref, ()))
        endpoints = sorted(declared | claimed | ep_dep_keys)
        unmapped_claims = sorted(name for name, b in upstream_claims.items() if not b.get("metrics"))
        if len(endpoints) == 1 and not unmapped_claims:
            return self._endpoint_support(upstream_ref, endpoints[0], examining, consumed=True, scope=scope)
        source = self._source(upstream_ref, scope=scope)
        if source.status != "ELIGIBLE":
            return source
        if not endpoints and len(upstream_claims) == 1:
            sole_claim = next(iter(upstream_claims))
            identity = (upstream_ref, sole_claim)
            if identity in examining:
                return Assessment("UNKNOWN", "CLAIM_DEPENDENCY_CYCLE", source.provenance_basis)
            return self._claim_assessment(upstream_ref, sole_claim, source.provenance_basis, examining | {identity})
        # Compare operand identities across EVERY scalar endpoint AND EVERY unmapped explicit claim (`metrics=[]`)!
        common = set()
        for endpoint in endpoints:
            bindings = self._metric_bindings(upstream_ref, endpoint)
            pins = frozenset((p["artifact_ref"], p["sha256"], p.get("endpoint"), p.get("purpose"))
                             for clause in bindings.values() for p in clause["inputs"])
            if not pins or any(c.get("missing_roles") or c.get("empty_population") for c in bindings.values()):
                break
            common.add(pins)
        else:
            for cname in unmapped_claims:
                clause = upstream_claims[cname]
                pins = frozenset((p["artifact_ref"], p["sha256"], p.get("endpoint"), p.get("purpose"))
                                 for p in clause.get("inputs", ()))
                if not pins or clause.get("missing_roles") or clause.get("empty_population"):
                    break
                common.add(pins)
            else:
                if len(common) == 1:
                    if endpoints:
                        result = self._endpoint_support(upstream_ref, endpoints[0], examining, consumed=True, scope=scope)
                    else:
                        sole = unmapped_claims[0]
                        ident = (upstream_ref, sole)
                        result = (
                            Assessment("UNKNOWN", "CLAIM_DEPENDENCY_CYCLE", source.provenance_basis)
                            if ident in examining
                            else self._claim_assessment(upstream_ref, sole, source.provenance_basis, examining | {ident})
                        )
                    return Assessment(
                        result.status,
                        result.reason_code,
                        {**result.provenance_basis, "shared_endpoints": endpoints + unmapped_claims},
                    )
        per_endpoint = {
            ep: self._endpoint_support(upstream_ref, ep, examining, consumed=True, scope=scope)
            for ep in endpoints
        }
        for cname in unmapped_claims:
            ident = (upstream_ref, cname)
            per_endpoint[f"claim:{cname}"] = (
                Assessment("UNKNOWN", "CLAIM_DEPENDENCY_CYCLE", source.provenance_basis)
                if ident in examining
                else self._claim_assessment(upstream_ref, cname, source.provenance_basis, examining | {ident})
            )
        merged_pins = {
            (pin["role"], pin["artifact_ref"], pin.get("endpoint")): pin
            for outcome in per_endpoint.values()
            for pin in outcome.provenance_basis.get("inputs", ())
        }
        endpoint_outcomes = []
        for ep, outcome in per_endpoint.items():
            nested_list = list(outcome.provenance_basis.get("endpoint_outcomes") or ())
            if outcome.status == "UNKNOWN" and outcome.reason_code == "UPSTREAM_ENDPOINT_AMBIGUOUS" and nested_list:
                for nested in nested_list:
                    if nested not in endpoint_outcomes:
                        endpoint_outcomes.append(nested)
            else:
                entry = {"endpoint": ep, "status": outcome.status, "reason_code": outcome.reason_code}
                if entry not in endpoint_outcomes:
                    endpoint_outcomes.append(entry)
                for nested in nested_list:
                    if nested not in endpoint_outcomes:
                        endpoint_outcomes.append(nested)
        basis = {
            **source.provenance_basis,
            "ambiguous_endpoints": endpoints,
            "endpoint_outcomes": endpoint_outcomes,
            "inputs": list(merged_pins.values()),
        }
        if per_endpoint and all(outcome.status == "INELIGIBLE" for outcome in per_endpoint.values()):
            decisive = next(iter(per_endpoint.values()))
            return Assessment("INELIGIBLE", decisive.reason_code, basis)
        return Assessment("UNKNOWN", "UPSTREAM_ENDPOINT_AMBIGUOUS", basis)

    def _original_integrity(self, pin, origin):
        """Check the exact operand bytes once in this read projection."""
        if origin.get("kind") != "PRIMARY_ACQUIRED" or not permits_evidence_io(self.conn):
            return None
        key = pin["artifact_ref"], pin["sha256"]
        if key not in self._checked_originals:
            failure = None
            try:
                verified = ArtifactService(self.conn).verify(key[0])
                if not verified["ok"] or verified["observed_sha256"] != key[1]:
                    failure = {"reason_code": "ARTIFACT_HASH_MISMATCH", "expected_sha256": key[1],
                               "observed_sha256": verified["observed_sha256"],
                               "reason": verified["reason"] or "binding_pin_mismatch"}
            except OSError as exc:
                failure = {"reason_code": "ORIGINAL_READ_ERROR", "errno": exc.errno, "expected_sha256": key[1]}
            self._checked_originals[key] = failure
        return self._checked_originals[key]

    def _input_assessment(self, ref, claim, basis, examining, binding=None):
        if binding is None:
            binding = self._output_claims(ref).get(claim, {})
        inputs = []
        nested_endpoint_outcomes = []
        for pin in binding.get("inputs", ()):
            pin_scope = (self._node(pin["artifact_ref"]) or {}).get("scope_id")
            source = (self._endpoint_support(pin["artifact_ref"], pin["endpoint"], examining, consumed=True, scope=pin_scope)
                      if "endpoint" in pin else self._untyped_input_support(pin["artifact_ref"], examining, scope=pin_scope))
            src_ep_outcomes = list(source.provenance_basis.get("endpoint_outcomes") or ())
            if src_ep_outcomes:
                nested_endpoint_outcomes.extend(src_ep_outcomes)
            origin = next(iter(source.provenance_basis["lineage"]), {})
            status, reason = (source.status, source.reason_code) if origin.get("blob_sha") == pin["sha256"] else (
                "UNKNOWN", "DEPENDENCY_PIN_UNPROVEN")
            if (status == "ELIGIBLE" and pin.get("purpose") == "REPORT_FORMAL_METRIC"
                    and _specification_lineage(source.provenance_basis["lineage"])):
                status, reason = "INELIGIBLE", "DOCUMENT_NOT_MEASUREMENT"
            # Every acquired original this operand was derived from is checked against its own published digest.
            integrity = next(filter(None, (
                self._original_integrity({"artifact_ref": node["artifact_ref"], "sha256": node["blob_sha"]}, node)
                for node in source.provenance_basis["lineage"])), None) if (
                status == "ELIGIBLE" or (reason == "UPSTREAM_ENDPOINT_AMBIGUOUS" and src_ep_outcomes)
            ) else None
            if integrity:
                status, reason = "UNKNOWN", integrity["reason_code"]
            upstream = source.provenance_basis.get("inputs", ())
            ancestors = {n["artifact_ref"] for n in source.provenance_basis["lineage"]}
            for upstream_pin in upstream:
                ancestors.update((upstream_pin["artifact_ref"], *upstream_pin.get("dependency_refs", ())))
            ancestors.discard(pin["artifact_ref"])
            change = max([0, *(n.get("withdrawal_seq") or 0 for n in source.provenance_basis["lineage"]),
                          *(p.get("changed_seq", 0) for p in upstream)])
            first_gap = source.provenance_basis.get("first_gap")
            inputs.append({**pin, "status": status, "reason_code": reason,
                           **({"endpoint_outcomes": src_ep_outcomes} if src_ep_outcomes else {}),
                           **({"integrity": integrity} if integrity else {}),
                           **({"first_gap": first_gap} if first_gap else {}),
                           **({"dependency_refs": sorted(ancestors)} if ancestors else {}),
                           **({"changed_seq": change} if change else {})})
        basis = {
            **basis,
            "claim": claim,
            "inputs": inputs,
            "missing_roles": binding.get("missing_roles", []),
            **({"implicit_roles": True} if binding.get("implicit_roles") else {}),
            **({"endpoint_outcomes": nested_endpoint_outcomes} if nested_endpoint_outcomes else {}),
        }
        # 1) Direct INELIGIBLE input takes absolute highest priority (independent of input order).
        if failed := next((p for p in inputs if p["status"] == "INELIGIBLE"), None):
            return Assessment("INELIGIBLE", failed["reason_code"], basis)
        # 2) Any real unresolved UNKNOWN failure (e.g. ARTIFACT_HASH_MISMATCH, ORIGIN_UNPROVEN,
        #    RECORDED_WORKSTATION_EXEC, DEPENDENCY_PIN_UNPROVEN) MUST take priority over a sibling
        #    input's resolved UPSTREAM_ENDPOINT_AMBIGUOUS, at every recursion depth and input order!
        def _is_resolved_ambiguity(pin):
            return (
                pin["status"] == "UNKNOWN"
                and pin["reason_code"] == "UPSTREAM_ENDPOINT_AMBIGUOUS"
                and bool(pin.get("endpoint_outcomes"))
            )
        if failed := next((p for p in inputs if p["status"] == "UNKNOWN" and not _is_resolved_ambiguity(p)), None):
            return Assessment("UNKNOWN", failed["reason_code"], basis)
        if (not inputs and not binding.get("activity_output")) or basis["missing_roles"]:
            return Assessment("UNKNOWN", "CLAIM_DEPENDENCIES_UNPROVEN", basis)
        if ambig := next((p for p in inputs if _is_resolved_ambiguity(p)), None):
            return Assessment("UNKNOWN", ambig["reason_code"], basis)
        return Assessment("ELIGIBLE", "VERIFIED_ORIGIN", basis)

    def _metric_bindings(self, ref, metric_id):
        claims = {name: b for name, b in self._output_claims(ref).items() if metric_id in b["metrics"]}
        if not claims and (endpoint := self._endpoint_dependencies.get(ref, {}).get(metric_id)):
            return {metric_id: endpoint}
        return claims

    @staticmethod
    def _outcome_rank(outcome):
        """Order-independent severity rank shared across claim/alias merges:
        INELIGIBLE (0) < unresolved UNKNOWN (1) < resolved UPSTREAM_ENDPOINT_AMBIGUOUS (2) < ELIGIBLE (3)."""
        if outcome.status == "INELIGIBLE":
            return 0
        if outcome.status == "UNKNOWN":
            if (
                outcome.reason_code == "UPSTREAM_ENDPOINT_AMBIGUOUS"
                and outcome.provenance_basis.get("endpoint_outcomes")
            ):
                return 2
            return 1
        return 3

    def _metric_support(self, ref, metric_id, basis, examining=frozenset()):
        """Evaluate the operand clauses actually bound to this endpoint."""
        outcomes = {name: self._claim_assessment(ref, name, basis, examining, binding)
                    for name, binding in self._metric_bindings(ref, metric_id).items()}
        if not outcomes:
            return None
        pins = {(pin["role"], pin["artifact_ref"], pin.get("endpoint")): pin for outcome in outcomes.values()
                for pin in outcome.provenance_basis.get("inputs", ())}
        merged_ep_outcomes = []
        merged_missing = []
        for outcome in outcomes.values():
            for eo in outcome.provenance_basis.get("endpoint_outcomes") or ():
                if eo not in merged_ep_outcomes:
                    merged_ep_outcomes.append(eo)
            for mr in outcome.provenance_basis.get("missing_roles") or ():
                if mr not in merged_missing:
                    merged_missing.append(mr)
        # Strict order-independent priority: INELIGIBLE < unresolved UNKNOWN < resolved UPSTREAM_ENDPOINT_AMBIGUOUS < ELIGIBLE.
        decisive = min(outcomes.values(), key=self._outcome_rank)
        merged_basis = {
            **decisive.provenance_basis,
            "inputs": list(pins.values()),
            "claims": {name: {"status": o.status, "reason_code": o.reason_code} for name, o in outcomes.items()},
        }
        if merged_ep_outcomes:
            merged_basis["endpoint_outcomes"] = merged_ep_outcomes
        if merged_missing:
            merged_basis["missing_roles"] = merged_missing
        return Assessment(decisive.status, decisive.reason_code, merged_basis)

    def index_scientific_rows(self, rows):
        self._measurement_rows = {}
        for row in rows:
            if key := row.get("measurement_key"):
                self._measurement_rows.setdefault(row["source_artifact_ref"], {})[key] = row

    def _scientific_rows(self, ref):
        if self._measurement_rows is None:
            from .evidence_audit_closeout import build_evidence_table
            build_evidence_table(self.conn, self.scope_id, through_event=self.as_of_seq, evidence_query=self)
        return self._measurement_rows.get(ref, {})

    def inherited_measurements(self):
        """A successor received an original, not a new commission to score its bytes."""
        transfers = self.conn.execute("""SELECT e.event_id,e.payload_json FROM events e
            WHERE run_id=? AND kind='v6.research.successor_opened' AND event_id<=? ORDER BY event_id""",
            (self.scope_id, self.as_of_seq))
        for transfer_seq, payload in transfers:
            handoff = json.loads(payload)
            parent = handoff["parent_run_id"]
            close = self.conn.execute("""SELECT event_id FROM events WHERE run_id=? AND kind='v6.run.closed'
                AND event_id<? AND json_extract(payload_json,'$.decision_id')=? ORDER BY event_id DESC LIMIT 1""",
                (parent, transfer_seq, handoff["parent_decision_ref"])).fetchone()
            if not close:
                continue
            donor = EvidenceQuery(self.conn, parent, close[0], v621_policy.pinned(self.conn, parent), self.recipient_seat)
            for item in handoff["material_transfers"]:
                child_ref, parent_ref = item["artifact_ref"], item["parent_artifact_ref"]
                custody = self._source(child_ref)
                lineage = {n["artifact_ref"]: n for n in custody.provenance_basis["lineage"]}
                if (parent_ref not in lineage or lineage[parent_ref]["blob_sha"] != item["sha256"] or
                    not any(n.get("kind") == "DERIVED_NEW_EVALUATION" for n in lineage.values())):
                    continue
                for row in donor._scientific_rows(parent_ref).values():
                    copied = dict(row, source_artifact_ref=child_ref, source_sha256=item["sha256"],
                                  original_measurement_ref=row.get("original_measurement_ref", parent_ref),
                                  role_assessment=row.get("role_assessment") or "REPEATED_PUBLICATION")
                    copied.pop("source_artifact_refs", None)
                    row_custody = (
                        custody if custody.status != "ELIGIBLE"
                        else self._measurement_row_support(child_ref, custody, row)
                    )
                    if row_custody.status != "ELIGIBLE":
                        copied.update(affects_promotion=False, adjudication_exclusion=[row_custody.reason_code])
                    yield copied

    def endpoint_reading(self, ref, metric_ref, event_id, *, decision=None, proof=None):
        """Resolve the exact endpoint actually delivered to the requested seat at this cursor."""
        from . import v623_endpoints
        row = self.conn.execute("""SELECT e.payload_json FROM events e JOIN v6_decision_tasks t
            ON t.run_id=e.run_id AND t.task_id=json_extract(e.payload_json,'$.task_id')
            WHERE e.run_id=? AND e.event_id=? AND e.event_id<=? AND e.kind='v623.endpoints.received'
            AND (e.actor=? OR t.scope=? OR CASE WHEN t.scope='run' THEN 'LEAD' ELSE 'ASSISTANT' END=?)""",
            (self.scope_id, event_id, self.as_of_seq, self.recipient_seat, self.recipient_seat,
             self.recipient_seat)).fetchone()
        if not row:
            return None
        receipt = json.loads(row[0])
        if decision is not None and (any(receipt.get(k) != decision[k] for k in ("task_id", "lease_id"))
                or any(receipt.get(k) != proof.get(k) for k in ("turn_id", "receipt"))):
            return None
        pm = self._producer_manifest(ref)
        if ref not in self._endpoint_rows:
            if pm["status"] == "unsealed":
                metrics = []
            else:
                try:
                    metrics = v623_endpoints.registered(self.conn, self.scope_id, ref)
                except (GxError, KeyError, TypeError):
                    metrics = []
            self._endpoint_rows[ref] = {m["metric_ref"]: (m, c) for m, c in
                                        zip(metrics, v623_endpoints.compact_rows(metrics), strict=True)}
        metric, compact = self._endpoint_rows[ref].get(metric_ref, ({}, None))
        same_src = [d for d in receipt.get("endpoints", ()) if isinstance(d, dict) and d.get("source_ref") == ref]
        for delivered in same_src:
            external = delivered.get("external_endpoint") or {}
            if external.get("metric_ref") == metric_ref:
                found_ext = metric if metric.get("condition_source_pointer") else external
                if pm["status"] == "unsealed":
                    return {**found_ext, "_manifest_unverified": True}
                return found_ext
            if metric and (delivered.get("metric_ref") == metric_ref or
                           v623_endpoints.row_matches(compact, delivered.get("row"))):
                return metric
        # Unverified recovery for an unsealed or drifted producer manifest:
        # Match ONLY by exact identity (explicit full ID, exact `ref#key` / row `cite`, or unique
        # `v623_endpoints.compact_rows` digest-prefix key match attested by persisted `v6_decisions`).
        # Never use positional guessing, arbitrary `#key` suffixes, or borrow another row's identity.
        if pm["status"] != "none" and not metric and isinstance(metric_ref, str) and metric_ref:
            full_ids = {d["metric_ref"] for d in same_src if isinstance(d.get("metric_ref"), str)}
            compact_rows = [d["row"] for d in same_src if isinstance(d.get("row"), dict)]

            def _unique_row_for(mref):
                if mref.startswith("metric_"):
                    digest = mref.removeprefix("metric_")
                    matches = [
                        r for r in compact_rows
                        if isinstance(r.get("key"), str) and r["key"] and digest.startswith(r["key"])
                    ]
                    return matches[0] if len(matches) == 1 else None
                matches = [
                    r for r in compact_rows
                    if isinstance(r.get("key"), str) and r["key"]
                    and (mref == f"{ref}#{r['key']}" or (isinstance(r.get("cite"), str) and mref == r["cite"]))
                ]
                return matches[0] if len(matches) == 1 else None

            def _stub(chosen_row):
                mid = (
                    chosen_row.get("id") or chosen_row.get("metric") or chosen_row.get("metric_id") or metric_ref
                ) if isinstance(chosen_row, dict) else metric_ref
                obs = (chosen_row.get("observable") if isinstance(chosen_row, dict) else None) or mid
                return {
                    "metric_ref": metric_ref,
                    "source_ref": ref,
                    "metric_id": mid,
                    "observable": obs,
                    "_manifest_unverified": True,
                }

            chosen = _unique_row_for(metric_ref)
            if metric_ref in full_ids:
                return _stub(chosen)
            if pm["status"] == "unsealed" and not metric_ref.startswith("metric_") and chosen is not None:
                return _stub(chosen)
            if metric_ref.startswith("metric_") and chosen is not None and self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v6_decisions'"
            ).fetchone():
                dec_ref = decision["decision_ref"] if (decision is not None and "decision_ref" in decision.keys()) else None
                if dec_ref:
                    drows = self.conn.execute(
                        "SELECT receipt_json FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                        (self.scope_id, dec_ref),
                    ).fetchall()
                else:
                    drows = self.conn.execute(
                        "SELECT receipt_json FROM v6_decisions WHERE run_id=?",
                        (self.scope_id,),
                    ).fetchall()
                for drow in drows:
                    try:
                        persisted = json.loads(drow[0]) if drow[0] else {}
                    except (ValueError, TypeError):
                        continue
                    eu = persisted.get("endpoint_use") if isinstance(persisted, dict) else None
                    rec_map = eu.get("receipts") if isinstance(eu, dict) else None
                    p_rec = rec_map.get(metric_ref) if isinstance(rec_map, dict) else None
                    if (
                        isinstance(p_rec, dict)
                        and p_rec.get("source_ref") == ref
                        and p_rec.get("event_id") == event_id
                        and all(p_rec.get(k) == receipt.get(k) for k in ("task_id", "lease_id", "turn_id", "receipt"))
                    ):
                        return _stub(chosen)
        return None

    def _tolerate_unbound_reason(self, reason_code, *, implicit_roles=False, allow_historical=False):
        """Only tolerate `ORIGIN_UNPROVEN` on undeclared/implicit `source_roles=None` fallbacks (never on
        explicitly declared `claim_dependencies`, `endpoint_dependencies`, or `source_roles`!) and
        `HISTORY_INCOMPLETE` on historical pre-v6.2.4 archives."""
        if allow_historical and reason_code == "HISTORY_INCOMPLETE":
            return True
        if implicit_roles and reason_code == "ORIGIN_UNPROVEN":
            return True
        return False

    def _formal_file_custody_gate(
        self,
        artifact_ref,
        result,
        *,
        allow_per_claim_passthrough=False,
        allow_unexecuted_stub=False,
    ):
        """Unified custody gate for untyped REPORT_FORMAL_METRIC / measurement_key / inherited_measurements.

        Evaluates EVERY producer evaluation node across BOTH explicit `claim_dependencies` and uncovered
        `endpoint_dependencies` (or role-bound/untyped inputs), merging outcomes by priority
        (INELIGIBLE < UNKNOWN < ELIGIBLE) independent of parent ordering:
        - Fails closed on ANY unsealed/missing/corrupt/table-missing manifest of executed jobs.
        - Never grants formal eligibility to unbound measurements whose explicitly declared data dependencies
          are `INELIGIBLE` or `UNKNOWN` (including newly submitted `HOST_PUT` `ORIGIN_UNPROVEN` data).
        - Preserves per-claim passthrough on `measurement=None` for `output_claim`-driven projectors
          (`enzyme_report_projection`), legacy undeclared `source_roles=None` cohort fixtures, and historical
          pre-v6.2.4 `HISTORY_INCOMPLETE` archives.
        """
        lineage = result.provenance_basis.get("lineage", ())
        eval_nodes = [n for n in lineage if n.get("kind") == "DERIVED_NEW_EVALUATION"]
        if not eval_nodes:
            return result
        for enode in eval_nodes:
            pm = self._producer_manifest(enode["artifact_ref"])
            if pm["status"] == "unsealed":
                if (allow_per_claim_passthrough or allow_unexecuted_stub) and pm.get("reason") in (
                    "missing_unexecuted", "incomplete",
                ):
                    continue
                return Assessment(
                    "UNKNOWN",
                    "CLAIM_DEPENDENCIES_UNPROVEN",
                    {**result.provenance_basis, "missing_roles": ["unsealed_producer_manifest"]},
                )

        # Evaluate EVERY producer node across ALL explicit claims AND any uncovered endpoint_dependencies!
        producer_outcomes = []
        for enode in eval_nodes:
            eref = enode["artifact_ref"]
            escope = enode.get("scope_id")
            claims = self._output_claims(eref)
            ep_deps = self._endpoint_dependencies.get(eref) or {}
            declared_eps = self._declared_output_endpoints.get(eref) or set()
            if claims or ep_deps:
                if allow_per_claim_passthrough and claims:
                    continue
                covered_metrics = set()
                for cname, binding in claims.items():
                    covered_metrics.update(binding.get("metrics", ()))
                    producer_outcomes.append(
                        self._claim_assessment(eref, cname, result.provenance_basis, frozenset(), binding)
                    )
                for ep in sorted((set(ep_deps) | set(declared_eps)) - covered_metrics):
                    producer_outcomes.append(
                        self._endpoint_support(eref, ep, frozenset(), consumed=True, scope=escope)
                    )
            else:
                producer_outcomes.append(
                    self._untyped_input_support(eref, frozenset(), scope=escope)
                )

        if not producer_outcomes:
            return result

        # Pass 1: ANY INELIGIBLE (direct, nested endpoint_outcomes, or operand input) takes highest priority!
        for o in producer_outcomes:
            if o.status == "INELIGIBLE":
                return o
            ep_outcomes = list(o.provenance_basis.get("endpoint_outcomes") or ())
            if ep_outcomes:
                if allow_per_claim_passthrough:
                    if all(eo["status"] == "INELIGIBLE" for eo in ep_outcomes):
                        return Assessment("INELIGIBLE", ep_outcomes[0]["reason_code"], {**result.provenance_basis, "endpoint_outcomes": ep_outcomes})
                elif any(eo["status"] == "INELIGIBLE" for eo in ep_outcomes):
                    bad = next(eo for eo in ep_outcomes if eo["status"] == "INELIGIBLE")
                    return Assessment("INELIGIBLE", bad["reason_code"], {**result.provenance_basis, "endpoint_outcomes": ep_outcomes})
            inputs = o.provenance_basis.get("inputs") or ()
            if any(p.get("status") == "INELIGIBLE" for p in inputs):
                bad = next(p for p in inputs if p.get("status") == "INELIGIBLE")
                return Assessment("INELIGIBLE", bad["reason_code"], {**result.provenance_basis, "inputs": list(inputs)})

        # Pass 2: ANY UNKNOWN that is NOT tolerated (explicitly bound ORIGIN_UNPROVEN & integrity errors
        # are NEVER masked by nested endpoint_outcomes from another sibling input!).
        allow_hist = bool(allow_per_claim_passthrough or allow_unexecuted_stub)
        for o in producer_outcomes:
            if o.status != "UNKNOWN":
                continue
            imp = bool(o.provenance_basis.get("implicit_roles"))
            ep_outcomes = list(o.provenance_basis.get("endpoint_outcomes") or ())
            # 1) Check nested endpoint_outcomes (if present).
            if ep_outcomes:
                if allow_per_claim_passthrough:
                    if all(eo["status"] == "UNKNOWN" and eo["reason_code"] == "RECORDED_WORKSTATION_EXEC" for eo in ep_outcomes):
                        return Assessment("UNKNOWN", "RECORDED_WORKSTATION_EXEC", {**result.provenance_basis, "endpoint_outcomes": ep_outcomes})
                else:
                    for eo in ep_outcomes:
                        if eo["status"] == "UNKNOWN" and not self._tolerate_unbound_reason(
                            eo["reason_code"], implicit_roles=False, allow_historical=allow_hist,
                        ):
                            return Assessment("UNKNOWN", eo["reason_code"], {**result.provenance_basis, "endpoint_outcomes": ep_outcomes})
            elif o.reason_code == "UPSTREAM_ENDPOINT_AMBIGUOUS" and not allow_per_claim_passthrough:
                return o
            # 2) ALWAYS inspect EVERY direct input on `o`! Only exempt an individual input whose sole
            #    reason is `UPSTREAM_ENDPOINT_AMBIGUOUS` AND which has resolved `endpoint_outcomes` checked above.
            inputs = o.provenance_basis.get("inputs") or ()
            if inputs:
                for p in inputs:
                    if p.get("status") == "ELIGIBLE":
                        continue
                    if p.get("reason_code") == "UPSTREAM_ENDPOINT_AMBIGUOUS" and p.get("endpoint_outcomes"):
                        continue
                    if not self._tolerate_unbound_reason(
                        p.get("reason_code"), implicit_roles=imp, allow_historical=allow_hist,
                    ):
                        return Assessment(p["status"], p["reason_code"], {**result.provenance_basis, "inputs": list(inputs)})
            # 3) Check claim-level missing_roles / non-input UNKNOWN (e.g. CLAIM_DEPENDENCIES_UNPROVEN, CYCLE).
            missing_roles = o.provenance_basis.get("missing_roles") or ()
            if missing_roles:
                if not (allow_hist and "unsealed_producer_manifest" in missing_roles):
                    return o
            elif not inputs and not ep_outcomes:
                if not self._tolerate_unbound_reason(o.reason_code, implicit_roles=imp, allow_historical=allow_hist):
                    return o

        return result

    def _measurement_row_support(self, artifact_ref, result, row=None, *, allow_unexecuted_stub=False):
        """Assess producer operand custody for a measurement_key, evidence-table row, or inherited scientific row."""
        lineage = result.provenance_basis.get("lineage", ())
        if not any(n.get("kind") == "DERIVED_NEW_EVALUATION" for n in lineage):
            return result
        if isinstance(row, dict):
            # When a row identifies its exact producer (e.g., original_measurement_ref inside a signed report or transfer),
            # evaluate ONLY that producer instead of aggregating across unrelated sibling jobs.
            orig_ref = row.get("original_measurement_ref") or row.get("source_artifact_ref")
            if isinstance(orig_ref, str) and orig_ref and orig_ref != artifact_ref:
                orig_node = next(
                    (n for n in lineage if n.get("artifact_ref") == orig_ref and n.get("kind") == "DERIVED_NEW_EVALUATION"),
                    None,
                )
                if orig_node is not None:
                    orig_src = self._source(orig_ref, scope=orig_node.get("scope_id"))
                    if orig_src.status != "ELIGIBLE":
                        return orig_src
                    return self._measurement_row_support(
                        orig_ref, orig_src, row, allow_unexecuted_stub=allow_unexecuted_stub,
                    )
            metric_name = row.get("metric_id") or row.get("dimension")
            if isinstance(metric_name, str) and metric_name:
                # Only use endpoint-specific check when this output actually binds that metric/endpoint!
                eval_refs = [n["artifact_ref"] for n in lineage if n.get("kind") == "DERIVED_NEW_EVALUATION"]
                bound_here = any(
                    self._metric_bindings(er, metric_name) or metric_name in self._declared_output_endpoints.get(er, ())
                    for er in eval_refs
                )
                if bound_here:
                    return self._endpoint_support(artifact_ref, metric_name, frozenset(), consumed=True)
        return self._formal_file_custody_gate(
            artifact_ref, result, allow_per_claim_passthrough=False, allow_unexecuted_stub=allow_unexecuted_stub,
        )

    def assess_scientific_row_custody(self, artifact_ref, row, *, allow_unexecuted_stub=False):
        """Public row-level custody check sharing exact producer-operand logic with measurement_key."""
        with evidence_read(self.conn):
            result = self._source(artifact_ref)
            if result.status != "ELIGIBLE":
                return result
            return self._measurement_row_support(
                artifact_ref, result, row, allow_unexecuted_stub=allow_unexecuted_stub,
            )

    def _whole_artifact_endorsement_support(self, artifact_ref, result):
        """Unify whole-artifact ENDORSE_QUALITATIVE and source_endorsement with sealed producer operand custody."""
        lineage = result.provenance_basis.get("lineage", ())
        if not any(n.get("kind") == "DERIVED_NEW_EVALUATION" for n in lineage):
            return result
        if lineage and lineage[0].get("source_role") == "signed_report":
            # Evaluate ONLY the producer nodes present in this already-narrowed finding/report lineage
            # (never re-expanding the full report and never exempting retracted sole-source conclusions).
            eval_nodes = [n for n in lineage if n.get("kind") == "DERIVED_NEW_EVALUATION"]
            if not eval_nodes:
                return result
            outcomes = []
            for enode in eval_nodes:
                eref = enode["artifact_ref"]
                escope = enode.get("scope_id")
                esrc = self._source(eref, scope=escope)
                outcomes.append(esrc if esrc.status != "ELIGIBLE" else self._whole_artifact_endorsement_support(eref, esrc))
            decisive = min(outcomes, key=self._outcome_rank)
            if decisive.status == "ELIGIBLE":
                return result
            merged_inputs = [p for o in outcomes for p in o.provenance_basis.get("inputs", ())]
            return Assessment(
                decisive.status,
                decisive.reason_code,
                {
                    **result.provenance_basis,
                    **({"inputs": merged_inputs} if merged_inputs else {}),
                    **({"first_gap": decisive.provenance_basis["first_gap"]} if decisive.provenance_basis.get("first_gap") else {}),
                    "delegated_producers": [n["artifact_ref"] for n in eval_nodes],
                },
            )
        sup = self._untyped_input_support(artifact_ref, frozenset())
        if sup.status == "ELIGIBLE":
            return result
        if sup.status != "INELIGIBLE" and sup.provenance_basis.get("endpoint_outcomes"):
            ep_outcomes = list(sup.provenance_basis.get("endpoint_outcomes") or ())
            if any(o["status"] == "INELIGIBLE" for o in ep_outcomes):
                bad = next(o for o in ep_outcomes if o["status"] == "INELIGIBLE")
                return Assessment(
                    "INELIGIBLE",
                    bad["reason_code"],
                    {**result.provenance_basis, "inputs": sup.provenance_basis.get("inputs", ()), "endpoint_outcomes": ep_outcomes},
                )
        if sup.reason_code == "UPSTREAM_ENDPOINT_AMBIGUOUS":
            ep_outcomes = list(sup.provenance_basis.get("endpoint_outcomes") or ())
            if not ep_outcomes:
                ep_outcomes = [
                    {"endpoint": ep, "status": o.status, "reason_code": o.reason_code}
                    for ep in sup.provenance_basis.get("ambiguous_endpoints", ())
                    for o in (self._endpoint_support(artifact_ref, ep, frozenset(), consumed=True),)
                ]
            if not ep_outcomes:
                return sup
            merged_basis = {
                **result.provenance_basis,
                "inputs": sup.provenance_basis.get("inputs", ()),
                "endpoint_outcomes": ep_outcomes,
            }
            if any(o["status"] == "INELIGIBLE" for o in ep_outcomes):
                bad = next(o for o in ep_outcomes if o["status"] == "INELIGIBLE")
                return Assessment("INELIGIBLE", bad["reason_code"], merged_basis)
            if any(o["status"] == "UNKNOWN" and o["reason_code"] == "RECORDED_WORKSTATION_EXEC" for o in ep_outcomes):
                return Assessment("UNKNOWN", "RECORDED_WORKSTATION_EXEC", merged_basis)
            if any(o["status"] == "UNKNOWN" and o["reason_code"] != "UPSTREAM_ENDPOINT_AMBIGUOUS" for o in ep_outcomes):
                bad = next(o for o in ep_outcomes if o["status"] == "UNKNOWN" and o["reason_code"] != "UPSTREAM_ENDPOINT_AMBIGUOUS")
                return Assessment("UNKNOWN", bad["reason_code"], merged_basis)
            if any(o["status"] == "UNKNOWN" for o in ep_outcomes):
                bad = next(o for o in ep_outcomes if o["status"] == "UNKNOWN")
                return Assessment("UNKNOWN", bad["reason_code"], merged_basis)
            for p in sup.provenance_basis.get("inputs", ()):
                if p.get("status") == "INELIGIBLE":
                    return Assessment("INELIGIBLE", p["reason_code"], merged_basis)
                if p.get("status") == "UNKNOWN" and not (
                    p.get("reason_code") == "UPSTREAM_ENDPOINT_AMBIGUOUS" and p.get("endpoint_outcomes")
                ):
                    return Assessment("UNKNOWN", p["reason_code"], merged_basis)
            return result
        return sup

    def assess(self, artifact_ref, purpose, *, measurement=None, finding_refs=()):
        with evidence_read(self.conn):
            result = self._source(artifact_ref, finding_refs=finding_refs)
            basis = {**result.provenance_basis, "purpose": purpose, "source_status": result.status,
                     "source_reason": result.reason_code}
            if purpose == "READ_OR_DIAGNOSE":
                return (Assessment("ELIGIBLE", "ORIGINAL_AVAILABLE", basis) if basis["lineage"] else
                        Assessment(result.status, result.reason_code, basis))
            if purpose not in ("ENDORSE_QUALITATIVE", "REPORT_FORMAL_METRIC"):
                raise ValueError(f"Unknown evidence purpose {purpose!r}")
            # For a specific delivered reading inside a signed report, follow ONLY that reading's
            # verified producer artifact instead of letting an unrelated retracted material in the
            # same report invalidate independent readings (preserves report own retraction/scope/delivery).
            report_node = basis["lineage"][0] if basis["lineage"] else None
            signed_metric = (
                purpose == "REPORT_FORMAL_METRIC"
                and isinstance(measurement, dict)
                and bool(measurement.get("metric_ref"))
                and isinstance(report_node, dict)
                and report_node.get("source_role") == "signed_report"
                and report_node.get("scope_id") == self.scope_id
                and not report_node.get("source_state")
            )
            if result.status != "ELIGIBLE" and not signed_metric:
                return Assessment(result.status, result.reason_code, basis)
            if self.rule_version != v621_policy.pinned(self.conn, self.scope_id):
                return Assessment("UNKNOWN", "RULE_VERSION_MISMATCH", basis)
            if purpose == "ENDORSE_QUALITATIVE":
                endorsed = self._whole_artifact_endorsement_support(artifact_ref, result)
                if endorsed.status != "ELIGIBLE":
                    return Assessment(
                        endorsed.status,
                        endorsed.reason_code,
                        {**basis, **{k: v for k, v in endorsed.provenance_basis.items() if k in ("inputs", "first_gap", "delegated_producers")}},
                    )
            if purpose == "REPORT_FORMAL_METRIC" and _specification_lineage(basis["lineage"]):
                return Assessment("INELIGIBLE", "DOCUMENT_NOT_MEASUREMENT", basis)
            if purpose == "REPORT_FORMAL_METRIC" and not measurement:
                endorsed = self._formal_file_custody_gate(artifact_ref, result, allow_per_claim_passthrough=True)
                if endorsed.status != "ELIGIBLE":
                    return Assessment(
                        endorsed.status,
                        endorsed.reason_code,
                        {**basis, **{k: v for k, v in endorsed.provenance_basis.items() if k in ("inputs", "first_gap", "delegated_producers")}},
                    )
            if purpose == "REPORT_FORMAL_METRIC" and measurement:
                if claim := measurement.get("output_claim"):
                    return self._claim_assessment(artifact_ref, claim, basis)
                if key := measurement.get("measurement_key"):
                    measured = self._scientific_rows(artifact_ref).get(key)
                    if measured is None:
                        return Assessment("UNKNOWN", "MEASUREMENT_UNBOUND", basis)
                    basis.update(measurement_key=key, measurement_status=measured["status"], measurement=measured)
                    row_sup = self._measurement_row_support(artifact_ref, result, measured)
                    if row_sup.status != "ELIGIBLE":
                        return Assessment(
                            row_sup.status,
                            row_sup.reason_code,
                            {**basis, **{k: v for k, v in row_sup.provenance_basis.items() if k in ("inputs", "first_gap", "delegated_producers")}},
                        )
                    if measured.get("role_assessment") in ("CONFLICT", "UNRESOLVED_IDENTITY"):
                        return Assessment("UNKNOWN", "MEASUREMENT_ROLE_UNRESOLVED", basis)
                    if measured["status"] == "UNASSESSED" or measured.get("adjudication_exclusion"):
                        return Assessment("UNKNOWN", "MEASUREMENT_UNASSESSED", basis)
                elif metric_ref := measurement.get("metric_ref"):
                    actual = self.endpoint_reading(artifact_ref, metric_ref, measurement.get("event_id"))
                    if actual is None:
                        return Assessment("UNKNOWN", "ENDPOINT_UNBOUND", basis)
                    basis["reading"] = actual
                    if actual.get("_manifest_unverified"):
                        return Assessment(
                            "UNKNOWN",
                            "CLAIM_DEPENDENCIES_UNPROVEN",
                            {**basis, "claims": {}, "inputs": [], "missing_roles": ["unsealed_producer_manifest"]},
                        )
                    prod_ref = actual.get("artifact_ref")
                    if signed_metric and isinstance(prod_ref, str) and prod_ref and prod_ref != artifact_ref:
                        lineage_by_ref = {n["artifact_ref"]: n for n in basis["lineage"]}
                        prod_node = lineage_by_ref.get(prod_ref)
                        if prod_node is None or (actual.get("sha256") and prod_node.get("blob_sha") != actual["sha256"]):
                            return Assessment(
                                "UNKNOWN",
                                "CLAIM_DEPENDENCIES_UNPROVEN",
                                {**basis, "claims": {}, "inputs": [], "missing_roles": ["unbound_report_producer"]},
                            )
                        prod_src = self._source(prod_ref, scope=prod_node.get("scope_id"))
                        if prod_src.status != "ELIGIBLE":
                            return Assessment(
                                prod_src.status,
                                prod_src.reason_code,
                                {
                                    **basis,
                                    "claims": {},
                                    "inputs": [{
                                        "role": "source",
                                        "artifact_ref": prod_ref,
                                        "sha256": prod_node.get("blob_sha"),
                                        "status": prod_src.status,
                                        "reason_code": prod_src.reason_code,
                                    }],
                                    **({"first_gap": prod_src.provenance_basis["first_gap"]} if prod_src.provenance_basis.get("first_gap") else {}),
                                    "delegated_producers": [prod_ref],
                                },
                            )
                        if actual.get("measurement_spec_sha256"):
                            pin = {"artifact_ref": prod_ref, "sha256": actual["sha256"]}
                            if failed := self._original_integrity(pin, prod_node):
                                return Assessment("UNKNOWN", failed["reason_code"], {**basis, "claims": {},
                                    "inputs": [{**pin, "integrity": failed, "reason_code": failed["reason_code"]}]})
                        prod_sup = self._endpoint_support(
                            prod_ref, actual.get("metric_id"), frozenset(), consumed=True, scope=prod_node.get("scope_id"),
                        )
                        if prod_sup.status != "ELIGIBLE":
                            return Assessment(
                                prod_sup.status,
                                prod_sup.reason_code,
                                {
                                    **basis,
                                    "claims": prod_sup.provenance_basis.get("claims", {}),
                                    "inputs": prod_sup.provenance_basis.get("inputs", []),
                                    **({"first_gap": prod_sup.provenance_basis["first_gap"]} if prod_sup.provenance_basis.get("first_gap") else {}),
                                    "delegated_producers": [prod_ref],
                                },
                            )
                        if "claims" in prod_sup.provenance_basis:
                            basis["claims"] = prod_sup.provenance_basis["claims"]
                        if "inputs" in prod_sup.provenance_basis:
                            basis["inputs"] = prod_sup.provenance_basis["inputs"]
                    else:
                        if result.status != "ELIGIBLE":
                            return Assessment(result.status, result.reason_code, basis)
                        if actual.get("measurement_spec_sha256") and actual.get("artifact_ref") == artifact_ref:
                            pin = {"artifact_ref": artifact_ref, "sha256": actual["sha256"]}
                            if failed := self._original_integrity(pin, basis["lineage"][0]):
                                return Assessment("UNKNOWN", failed["reason_code"], {**basis, "claims": {},
                                    "inputs": [{**pin, "integrity": failed, "reason_code": failed["reason_code"]}]})
                        support = self._refine_metric_or_manifest_support(
                            artifact_ref, actual.get("metric_id"), basis, frozenset(),
                        )
                        if support is not None:
                            return support
                        inherited = self._inherited_eval_support(
                            artifact_ref, result, frozenset(), endpoint=actual.get("metric_id"), consumed=True,
                        )
                        if inherited is not None:
                            return Assessment(
                                inherited.status, inherited.reason_code,
                                {**basis, **{k: v for k, v in inherited.provenance_basis.items() if k in ("claims", "inputs", "first_gap", "delegated_producers")}},
                            )
                        role_binding = self._manifest_source_role_binding(artifact_ref)
                        if role_binding is not None:
                            return self._input_assessment(
                                artifact_ref, "_source_roles", basis, frozenset({("source_roles", artifact_ref)}), binding=role_binding,
                            )
                elif measurement.get("kind") != "source_record_count":
                    return Assessment("UNKNOWN", "MEASUREMENT_UNBOUND", basis)
            # The host can count a cited, admitted original directly. When the
            # citation is a module report, prove delivery of that report instead.
            delivery_ref = (measurement or {}).get("delivery_ref") or artifact_ref
            if purpose == "ENDORSE_QUALITATIVE" or delivery_ref != artifact_ref:
                from .evidence_delivery import receipt_metadata
                basis["receipts"] = receipt_metadata(self.conn, self.scope_id, self.as_of_seq,
                                                       self.recipient_seat, delivery_ref)
                if not basis["receipts"]:
                    return Assessment("INELIGIBLE", "NO_RECIPIENT_RECEIPT", basis)
            reason = "RECORDED_FETCH" if (purpose == "ENDORSE_QUALITATIVE" and result.reason_code == "RECORDED_FETCH") else "VERIFIED_ORIGIN"
            return Assessment("ELIGIBLE", reason, basis)


def source_endorsement(conn, run_id, cursor, ref, *, as_of_seq=None, at_close_query=None, current_query=None):
    """Compatibility projection of the same instance at the requested and current ledger cursors."""
    def label(outcome):
        if outcome.reason_code == "SOURCE_RETRACTED":
            return "RETRACTED"
        if outcome.reason_code == "RECORDED_WORKSTATION_EXEC":
            return "RECORDED_WORKSTATION_EXEC"
        return "NOT_RETRACTED" if outcome.status == "ELIGIBLE" else "UNKNOWN"

    def _eval(q):
        base = q.source(ref)
        if base.status != "ELIGIBLE":
            return base
        return q._whole_artifact_endorsement_support(ref, base)

    with evidence_read(conn):
        version = None
        if at_close_query is None:
            version = v621_policy.pinned(conn, run_id)
            at_close_query = EvidenceQuery(conn, run_id, cursor, version, "LEAD")
        if current_query is None:
            target_seq = head_seq(conn) if as_of_seq is None else as_of_seq
            if target_seq == at_close_query.as_of_seq:
                current_query = at_close_query
            else:
                if version is None:
                    version = v621_policy.pinned(conn, run_id)
                current_query = EvidenceQuery(conn, run_id, target_seq, version, "LEAD")
        at_close = _eval(at_close_query)
        current = at_close if current_query is at_close_query else _eval(current_query)
    return {"source_ref": ref, "at_close": label(at_close), "current": label(current),
            "eligible": at_close.status == "ELIGIBLE", "reason_code": at_close.reason_code}


def _withdrawn(status, retraction_status):
    return "RETRACTED" in (status, retraction_status)


def withdrawn_sources_digest(conn) -> str:
    """Compact deterministic digest of currently withdrawn sources for workspace view-cache invalidation."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'").fetchone() is None:
        return ""
    rows = conn.execute(
        """SELECT namespace, COALESCE(blob_artifact_ref, ''), COALESCE(blob_sha256, ''), source_id, status, retraction_status
           FROM sources ORDER BY namespace, source_id"""
    ).fetchall()
    withdrawn = [(r[0], r[1], r[2], r[3]) for r in rows if _withdrawn(r[4], r[5])]
    return hashlib.sha256(
        json.dumps(withdrawn, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]


def withdrawal_still_recorded(conn, scope, ref, sha, seq):
    """Verify one withdrawal without reopening the evidence graph inside the settlement writer."""
    if seq is None:
        # Legacy live flags, with no dated event, can be cleared.
        return conn.execute("""SELECT 1 FROM sources
            WHERE namespace=? AND blob_artifact_ref=? AND blob_sha256=?
              AND (status='RETRACTED' OR retraction_status='RETRACTED') LIMIT 1""",
            (scope, ref, sha)).fetchone() is not None
    # The append-only close event identifies its frozen snapshot. A source event also needs
    # a live join to the same publication instance, just as in EvidenceQuery._read_node.
    return conn.execute("""SELECT 1 FROM events e WHERE e.event_id=? AND (
        (e.kind='v6.run.closed' AND e.run_id=?) OR
        (e.subject_kind='source' AND e.new_state='RETRACTED'
         AND e.kind IN ('source.transition','evidence.withdrawal.observed')
         AND (e.run_id IS NULL OR e.run_id=?)
         AND EXISTS (SELECT 1 FROM sources s WHERE s.source_id=e.subject_id
                     AND s.namespace=? AND s.blob_artifact_ref=? AND s.blob_sha256=?)))""",
        (seq, scope, scope, scope, ref, sha)).fetchone() is not None


def _parsed_source(src, *, allow_retracted=False):
    if _withdrawn(src['status'], src['retraction_status']):
        return allow_retracted and src['status'] in ('PARSED', 'RETRACTED')
    return src['status'] == 'PARSED'


def _source(conn, run_id, ref, *, verify=False, cursor=None, require_index=False, can_read_artifact=None,
            allow_retracted=False, allow_fetched=True):
    # Only original inputs admitted by the Goal owner (or authorized same-run recorded_fetch
    # downloads when allow_fetched=True) participate.
    material = _lookup_source_material(conn, run_id, ref, cursor=cursor, allow_fetched=allow_fetched, include_job_outputs=True)
    if not material:
        raise ScopeDenied(
            'Source must be an original, registered material of this Goal',
            details={'field': 'source_ref', 'reason': 'source_not_registered'},
        )
    path = Path(material['input_path'])
    desc = read_descriptor(path.name, origin=material['origin'])
    fmt = FORMATS.get(path.suffix.lower())
    if desc['read_with'] != 'gx_read_source' or not fmt:
        reason_code = 'unsupported_source_format' if not fmt else 'json_requires_artifact_reader'
        reason = ('This registered file has no paragraph or record reader' if not fmt
                  else 'JSON record reads require a registered database original')
        if can_read_artifact and can_read_artifact(ref):
            reason += '. Read this attachment with gx_read_artifact(' + ids.canonical_json({'ref': ref}) + ').'
        raise SchemaInvalid(reason, details={'field': 'source_ref', 'reason': reason_code})
    digest = material['sha256']
    sid = 'gxs_' + ids.sha256_of_obj([run_id, ref, digest, PARSER])[:32]
    old_sid = 'gxs_' + ids.sha256_of_obj([run_id, ref, digest, LEGACY_PARSER])[:32]
    row = conn.execute('SELECT * FROM sources WHERE source_id IN (?,?) ORDER BY created_at LIMIT 1',
                       (sid, old_sid)).fetchone()
    if material['origin'] == 'JOB_OUTPUT' and (not row or row['origin'] != 'JOB_OUTPUT'):
        raise ScopeDenied(
            'This acquired output has no verified document registration',
            details={'field': 'source_ref', 'reason': 'source_not_registered'},
        )
    needs_index = row is None or row['status'] == 'REGISTERED'
    if require_index and needs_index:
        raise SchemaInvalid(
            "Use gx_read_source to locate the exact original paragraph or table cell",
            details={'field': 'source_ref', 'reason': 'source_index_required', 'suggested_tool': 'gx_read_source'},
        )
    if needs_index or verify:
        raw = ArtifactService(conn).read_bytes(ref, expected_sha256=digest)
    if needs_index:
        provenance = {'role': material['role']}
        prov_meta = store.loads(material, 'provenance_json', {})
        message_id = prov_meta.get('source_message_id')
        if message_id:
            provenance.update(source_message_id=message_id, source_kind='pi_material')
        elif material['origin'] == 'INGEST' and material['kind'] == 'fetched_material':
            fetch_info = prov_meta.get('fetch') if isinstance(prov_meta.get('fetch'), dict) else {}
            provenance.update(
                source_kind='recorded_fetch',
                original_url=fetch_info.get('original_url'),
                final_url=fetch_info.get('final_url'),
                fetched_at_utc=fetch_info.get('fetched_at_utc'),
            )
        sid = persist_index_chunked(conn, run_id, ref, digest, path.name, fmt, len(raw), provenance, document_index(raw, fmt))
        row = conn.execute('SELECT * FROM sources WHERE source_id=?', (sid,)).fetchone()
    if ((row['namespace'], row['blob_artifact_ref'], row['blob_sha256'], row['version']) != (run_id, ref, digest, digest)
            or not _parsed_source(row, allow_retracted=allow_retracted)):
        raise VersionImmutable('The named version is no longer an available, parsed source')
    return row


def _segment(conn, sid, segment_id):
    seg = conn.execute('SELECT * FROM source_segments WHERE source_id=? AND segment_id=?', (sid, segment_id)).fetchone()
    if not seg:
        raise SchemaInvalid(
            'The source version has no such paragraph locator',
            details={'field': 'segment_id', 'reason': 'unknown_source_segment', 'suggested_tool': 'gx_read_source'},
        )
    if _sha(seg['text']) != seg['text_sha256'] or len(seg['text']) != seg['char_count']:
        raise VersionImmutable('The stored paragraph no longer matches its parsed digest')
    return seg


def located_passage(conn, run_id, ref, segment_id):
    """Resolve an existing locator during decision preparation without writing a new index or read receipt."""
    source = _source(conn, run_id, ref, require_index=True)
    segment = _segment(conn, source["source_id"], segment_id)
    return {"source_ref": ref, "source_sha256": source["blob_sha256"], "segment_id": segment_id,
            "locator": segment["label"], "text_sha256": segment["text_sha256"]}


def _pin(src, *, include_parsing=True):
    provenance = store.loads(src, 'provenance_json', {})
    keep = ('source_kind', 'source_message_id', 'external_source', 'job_id', 'descriptor_ref', 'source_identity_status')
    supplied = {k: provenance[k] for k in ((*keep, 'parsing') if include_parsing else keep) if k in provenance}
    if not include_parsing and isinstance(provenance.get('parsing'), dict) and provenance['parsing'].get('extractor'):
        supplied['parsing'] = {'extractor': provenance['parsing']['extractor']}
    if _withdrawn(src['status'], src['retraction_status']):
        supplied['retraction_status'] = 'RETRACTED'
    return dict(**supplied, run_id=src['namespace'], source_id=src['source_id'], source_ref=src['blob_artifact_ref'], source_sha256=src['blob_sha256'],
                source_version=src['version'], parser=src['parser'], text_coverage=src['text_coverage'])


def _read(conn, src, args, identity):
    sid = src['source_id']
    if 'segment_ids' in args:
        if any(k in args for k in ('query', 'start', 'segment_id', 'max_segments')):
            raise SchemaInvalid(
                'segment_ids cannot be combined with query, start, segment_id, or max_segments',
                details={'field': 'segment_ids', 'reason': 'invalid_parameter'},
            )
        req_ids = [s.strip() for s in args['segment_ids']]
        rows = [_segment(conn, sid, seg_id) for seg_id in req_ids]
        seg_bytes = (store.loads(src, 'provenance_json', {}).get('parsing') or {}).get('segment_bytes')
        header = {
            **_pin(src, include_parsing=False),
            'read_view_version': '2',
            'scope': identity['scope'],
            'task_id': identity['task_id'],
            'lease_id': identity['lease_id'],
            'principal': identity['thread_id'],
        }
        packed, remaining = [], []
        for idx, row in enumerate(rows):
            if _sha(row['text']) != row['text_sha256'] or len(row['text']) != row['char_count']:
                raise VersionImmutable('The stored paragraph no longer matches its parsed digest')
            item = {
                'segment_id': row['segment_id'],
                'label': row['label'],
                'text': row['text'],
                'text_sha256': row['text_sha256'],
                'receipt_id': ids.new_id('receipt'),
                **({'original_bytes': seg_bytes[row['segment_id']]} if isinstance(seg_bytes, dict) and row['segment_id'] in seg_bytes else {}),
            }
            cand_rem = req_ids[idx + 1:]
            probe = {**header, 'segments_read': [*packed, item], **({'remaining_segment_ids': cand_rem} if cand_rem else {})}
            if len(ids.canonical_json(probe).encode('utf-8')) > WINDOW_BYTES:
                remaining = req_ids[idx:]
                break
            packed.append(item)
        if not packed:
            return {
                **header,
                'segments_read': [],
                'window_overflow': True,
                'remaining_segment_ids': req_ids,
                'hint': 'First requested segment exceeds 8 KiB batch window; read directly with gx_read_source(source_ref, segment_id).',
            }
        return {**header, 'segments_read': packed, **({'remaining_segment_ids': remaining} if remaining else {})}
    if 'query' in args:
        if 'segment_id' in args or 'max_segments' in args:
            raise SchemaInvalid(
                'query finds candidate paragraphs; read a named segment separately',
                details={'field': 'query', 'reason': 'invalid_parameter'},
            )
        start = min(args.get('start', 0), src['segments_count'])
        sql = """SELECT segment_id,label,kind,char_count,ordinal FROM source_segments WHERE source_id=?
            AND ordinal>=? AND (instr(lower(label),lower(?))>0 OR instr(lower(text),lower(?))>0)
            ORDER BY ordinal LIMIT ?"""
        needle = args['query'].strip()
        rows = conn.execute(sql, (sid,start,needle,needle,PAGE+1)).fetchall()
        return {**_pin(src), 'query':needle, 'segments':[{k:r[k] for k in ('segment_id','label','kind','char_count','ordinal')}
            for r in rows[:PAGE]], 'segments_count':src['segments_count'],
            'next_start':rows[PAGE]['ordinal'] if len(rows)>PAGE else None}
    if 'segment_id' not in args:
        if 'max_segments' in args:
            raise SchemaInvalid(
                'max_segments requires a starting segment_id',
                details={'field': 'max_segments', 'reason': 'invalid_parameter'},
            )
        start = min(args.get('start', 0), src['segments_count'])
        rows = conn.execute('SELECT segment_id,label,kind,char_count FROM source_segments '
                            'WHERE source_id=? AND ordinal>=? ORDER BY ordinal LIMIT ?', (sid, start, PAGE))
        next_start = start + PAGE
        return {**_pin(src), 'segments':[dict(r) for r in rows], 'segments_count':src['segments_count'],
                'next_start':next_start if next_start < src['segments_count'] else None}
    if 'start' in args:
        raise SchemaInvalid(
            'start applies to a listing, while segment_id reads one original paragraph',
            details={'field': 'start', 'reason': 'invalid_parameter'},
        )
    if 'max_segments' in args:
        limit, first = args['max_segments'], _segment(conn, sid, args['segment_id'])
        rows = conn.execute('SELECT * FROM source_segments WHERE source_id=? AND ordinal>=? ORDER BY ordinal LIMIT ?', (sid, first['ordinal'], limit + 1)).fetchall()
        seg_bytes = (store.loads(src, 'provenance_json', {}).get('parsing') or {}).get('segment_bytes')
        header = {**_pin(src, include_parsing=False), 'read_view_version': '2', 'scope': identity['scope'], 'task_id': identity['task_id'], 'lease_id': identity['lease_id'], 'principal': identity['thread_id']}
        packed, next_sid = [], None
        for idx, row in enumerate(rows[:limit]):
            if _sha(row['text']) != row['text_sha256'] or len(row['text']) != row['char_count']:
                raise VersionImmutable('The stored paragraph no longer matches its parsed digest')
            item = {'segment_id': row['segment_id'], 'label': row['label'], 'text': row['text'], 'text_sha256': row['text_sha256'], 'receipt_id': ids.new_id('receipt'),
                    **({'original_bytes': seg_bytes[row['segment_id']]} if isinstance(seg_bytes, dict) and row['segment_id'] in seg_bytes else {})}
            cand_next = rows[idx + 1]['segment_id'] if idx + 1 < len(rows) else None
            if len(ids.canonical_json({**header, 'segments_read': [*packed, item], 'next_segment_id': cand_next}).encode('utf-8')) > WINDOW_BYTES:
                next_sid = row['segment_id']
                break
            packed.append(item)
            next_sid = cand_next
        if not packed:
            return {**header, 'segments_read': [], 'window_overflow': True, 'next_segment_id': first['segment_id'],
                    'hint': 'First segment exceeds 8 KiB window; read directly with gx_read_source(source_ref, segment_id).'}
        return {**header, 'segments_read': packed, 'next_segment_id': next_sid}
    seg = _segment(conn, sid, args['segment_id'])
    receipt = ids.new_id('receipt')
    return {**_pin(src), 'segment_id':seg['segment_id'], 'label':seg['label'], 'text':seg['text'],
            'text_sha256':seg['text_sha256'], 'receipt_id':receipt, 'scope':identity['scope'],
            'task_id':identity['task_id'], 'lease_id':identity['lease_id'], 'principal':identity['thread_id']}


def _receipt(conn, src, segment_id, receipt_id, identity, *, required=True):
    seg = _segment(conn, src['source_id'], segment_id)
    delivery = conn.execute('SELECT 1 FROM source_reads r JOIN v6_decision_tasks d USING(task_id) '
                            'WHERE r.receipt_id=? AND r.source_id=? AND r.segment_id=? AND r.text_sha256=? '
                            'AND r.task_id=? AND r.lease_id=? AND r.principal=? AND d.run_id=? AND d.scope=?',
                            (receipt_id, src['source_id'], segment_id, seg['text_sha256'], identity['task_id'],
                             identity['lease_id'], identity['thread_id'], identity['run_id'], identity['scope'])).fetchone()
    if not delivery:
        if not required:
            return None
        raise ScopeDenied(
            'A read receipt from this task, principal and lease for this exact source paragraph is required',
            details={
                'field': 'receipt_id',
                'reason': 'source_read_receipt_required',
                'suggested_tool': 'gx_read_source',
                'recovery_hint': 'Read this exact source_ref and segment_id with gx_read_source in this lease and pass the returned receipt_id.',
            },
        )
    return seg


def _save(conn, kind, doc, identity):
    service = ArtifactService(conn)
    digest = ids.sha256_of_obj(doc)
    result = service.publish_bytes(namespace=identity['run_id'] + '/source-evidence', rel_path=digest + '.json',
        kind=kind, data=ids.canonical_json(doc), expected_sha256=digest, media_type='application/json',
        run_id=identity['run_id'], task_id=identity['task_id'], actor=identity['thread_id'], origin='BACKEND',
        evidence_origin=document_origin([doc.get('evidence_ref') or doc['source_ref']],
                                        activity_id=doc.get('review_id') or doc['evidence_id']))
    service.discard_on_rollback(result)
    event_kind = 'v62.source.reviewed' if kind == REVIEW_RECORD else 'v62.source.extracted'
    store.append_event(conn, run_id=identity['run_id'], kind=event_kind, actor=identity['thread_id'],
        subject_kind='artifact', subject_id=result.artifact_ref, payload={
            'scope':identity['scope'], 'artifact_ref':result.artifact_ref, 'sha256':digest,
            'target_claim_ref':doc.get('target_claim_ref'),
            'evidence_id':doc['evidence_id'], 'review_id':doc.get('review_id'),
            **({'review_turn_id': identity['turn_id']} if kind == REVIEW_RECORD else {})},
        evidence_level='EXECUTION_OBSERVED')
    return result.artifact_ref


COMMUNITY_LEAD_KINDS = frozenset({"community_lead", "community_workflow_leads"})
COMMUNITY_LEAD_CAPABILITIES = frozenset({"social-source-intake", "social-workflow-search"})
COMMUNITY_LEAD_SCHEMAS = frozenset({"gx.social_workflow_leads/1", "gx.social_workflow_leads/2", "gx.community-lead/2"})
_COMMUNITY_LEAD_MAX_JSON_BYTES = 512 * 1024


def is_community_lead_metadata(provenance=None, *, kind=None, capability_id=None, payload=None):
    """True when metadata, artifact kind, capability, or JSON body identifies a non-primary community lead."""
    if isinstance(kind, str) and kind.strip().lower() in COMMUNITY_LEAD_KINDS:
        return True
    if isinstance(capability_id, str) and capability_id.strip().lower() in COMMUNITY_LEAD_CAPABILITIES:
        return True
    for doc in (provenance, payload):
        if not isinstance(doc, dict):
            continue
        if (doc.get("evidence_kind") or "").strip().lower() == "community_lead":
            return True
        if (doc.get("record_nature") or "").strip().lower() == "community_lead":
            return True
        if (doc.get("disposition") or "").strip().lower() == "requires_primary_source_followup":
            return True
        if (doc.get("role") or "").strip().lower() == "community_lead":
            return True
        if (doc.get("schema") or "").strip() in COMMUNITY_LEAD_SCHEMAS:
            return True
        ext = doc.get("external_source")
        if isinstance(ext, dict) and (ext.get("evidence_kind") or "").strip().lower() == "community_lead":
            return True
    return False


def is_community_lead_artifact(conn, run_id, artifact_ref, *, provenance=None, kind=None, job_id=None, media_type=None, _seen=None):
    """Check whether an artifact in ``run_id`` is a community lead (never promotable to formal_evidence).

    For trusted extraction/review records (EXTRACTION, REVIEW_RECORD), also follows their
    trusted source_ref / evidence_ref so community_lead restrictions persist through extraction
    and review into derived transforms, while never affecting independent primary acquisitions.
    """
    if is_community_lead_metadata(provenance, kind=kind):
        return True
    if conn is None or not artifact_ref:
        return False
    seen = set(_seen or ())
    if artifact_ref in seen or len(seen) >= 4:
        return False
    seen.add(artifact_ref)
    row = conn.execute(
        "SELECT kind, job_id, media_type, rel_path, bytes, provenance_json FROM artifacts "
        "WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL) LIMIT 1",
        (artifact_ref, run_id),
    ).fetchone()
    if row is None:
        return False
    art_kind = kind or row["kind"]
    art_job = job_id or row["job_id"]
    art_prov = store.loads(row, "provenance_json", {})
    cap_id = None
    if art_job:
        jrow = conn.execute("SELECT capability_id FROM jobs WHERE job_id=? LIMIT 1", (art_job,)).fetchone()
        cap_id = jrow["capability_id"] if jrow else None
    if is_community_lead_metadata(art_prov, kind=art_kind, capability_id=cap_id):
        return True
    body = None
    mt = (media_type or row["media_type"] or "").lower()
    rp = (row["rel_path"] or "").lower()
    size = int(row["bytes"] or 0)
    if (mt.startswith("application/json") or mt.endswith("+json") or rp.endswith(".json")) and 0 < size <= _COMMUNITY_LEAD_MAX_JSON_BYTES:
        try:
            raw = ArtifactService(conn).read_bytes(artifact_ref)
            body = json.loads(raw.decode("utf-8"))
            if is_community_lead_metadata(payload=body):
                return True
        except Exception:
            body = None
    # Follow trusted extraction/review source_ref or evidence_ref so reviewed community leads retain restriction.
    if art_kind in (EXTRACTION, REVIEW_RECORD):
        refs_to_follow = []
        for doc in (art_prov, body):
            if isinstance(doc, dict):
                for key in ("source_ref", "evidence_ref"):
                    val = doc.get(key)
                    if isinstance(val, str) and val.strip() and val not in seen:
                        refs_to_follow.append(val.strip())
                ev_orig = doc.get("evidence_origin")
                if isinstance(ev_orig, dict):
                    for sref in ev_orig.get("source_refs") or ():
                        if isinstance(sref, str) and sref.strip() and sref not in seen:
                            refs_to_follow.append(sref.strip())
                src_id = doc.get("source_id")
                if isinstance(src_id, str) and src_id.strip():
                    srow = conn.execute(
                        "SELECT blob_artifact_ref, provenance_json FROM sources WHERE namespace=? AND source_id=? LIMIT 1",
                        (run_id, src_id.strip()),
                    ).fetchone()
                    if srow is not None:
                        if is_community_lead_metadata(store.loads(srow, "provenance_json", {})):
                            return True
                        if srow["blob_artifact_ref"] and srow["blob_artifact_ref"] not in seen:
                            refs_to_follow.append(srow["blob_artifact_ref"])
        for parent_ref in refs_to_follow:
            if is_community_lead_artifact(conn, run_id, parent_ref, _seen=seen):
                return True
    return False


def _nature(src, *, reviewed, conn=None):
    provenance = store.loads(src, 'provenance_json', {})
    blob_ref = src['blob_artifact_ref'] if (isinstance(src, dict) and 'blob_artifact_ref' in src) or (hasattr(src, 'keys') and 'blob_artifact_ref' in src.keys()) else None
    if is_community_lead_metadata(provenance) or (
        conn is not None
        and blob_ref
        and is_community_lead_artifact(conn, src['namespace'], blob_ref, provenance=provenance)
    ):
        return 'community_lead'
    if provenance.get('source_kind') == 'pi_material':
        return 'supplied_information'
    role = (provenance.get('role') or '').lower()
    if role in ('fixture', 'test_fixture', 'synthetic_fixture') or role.endswith('_fixture'):
        return 'test_fixture'
    if role in ('engineering_failure', 'execution_failure'):
        return 'engineering_failure'
    if role in ('model_prediction', 'prediction'):
        return 'model_prediction'
    if role in ('module_suggestion', 'module_recommendation'):
        return 'module_suggestion'
    return 'formal_evidence' if reviewed else 'module_suggestion'


def _target(conn, target, identity, cursor, permitted):
    from . import v6_claims
    if not target:
        return None
    record = v6_claims.read_revision(conn, identity['run_id'], target)
    if (not record or not {target, record['claim_revision_id']}.intersection(permitted) or not conn.execute(
            "SELECT 1 FROM events WHERE run_id=? AND kind IN ('v6.claim.adopted','v62.claim.reassessed') "
            "AND subject_kind='hypothesis' AND subject_id=? AND event_id<=? "
            "AND json_extract(payload_json,'$.claim_revision_id')=?", (identity['run_id'], record['hypothesis_id'],
             cursor, record['claim_revision_id'])).fetchone()):
        raise ScopeDenied(
            'The target must be an explicitly assigned, published claim revision in this frozen scope',
            details={'field': 'target_claim_ref', 'reason': 'target_claim_not_visible'},
        )
    return {k: record[k] for k in ('claim_revision_id', 'statement', 'scope')}


def _extract(conn, src, args, identity, cursor, permitted_targets):
    seg = _receipt(conn, src, args['segment_id'], args['receipt_id'], identity)
    grain = args.get('claim_grain', 'FINDING')
    abstract = src['text_coverage'] == 'ABSTRACT_ONLY' or seg['kind'] == 'abstract'
    if abstract and (grain == 'METHOD_DETAIL' or args.get('method')):
        raise SchemaInvalid(
            'Abstract-only coverage cannot substantiate a method detail',
            details={
                'field': 'claim_grain',
                'reason': 'abstract_only_method_detail',
                'recovery_hint': 'Use full-text coverage for METHOD_DETAIL/method fields, or record an abstract-level FINDING without method.',
            },
        )
    if re.fullmatch(r'\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?\s*%?\s*', args['confidence_basis'], re.I):
        raise SchemaInvalid(
            'Confidence basis must state scientific grounds for this interpretation',
            details={'field': 'confidence_basis', 'reason': 'invalid_confidence_basis'},
        )
    quote = args['quote']
    text = seg['text']
    if ('char_start' in args) != ('char_end' in args):
        raise SchemaInvalid(
            'A quoted span supplies both character offsets or omits both',
            details={'field': 'char_start', 'reason': 'invalid_quote_offsets'},
        )
    start = args.get('char_start', text.find(quote))
    end = args.get('char_end', start + len(quote))
    matched = 0 <= start < end <= len(text) and text[start:end] == quote
    elsewhere = []
    if not matched:
        elsewhere = [r[0] for r in conn.execute('SELECT segment_id FROM source_segments WHERE source_id=? '
                     'AND segment_id<>? AND instr(text,?)>0 ORDER BY ordinal LIMIT ?',
                     (src['source_id'], seg['segment_id'], quote, PAGE))]
    anchor = 'VERBATIM' if matched else 'ELSEWHERE' if elsewhere else 'NOT_ANCHORED'
    status = 'LOCATOR_VERIFIED' if matched else 'LOCATOR_UNRESOLVED'
    target = _target(conn, args.get('target_claim_ref'), identity, cursor, permitted_targets)
    evid = ids.new_id('evidence')
    locator = {'segment_id':seg['segment_id'], 'label':seg['label'], 'text_sha256':seg['text_sha256'],
               'char_start':start if matched or 'char_start' in args else None,
               'char_end':end if matched or 'char_end' in args else None, 'found_in':elsewhere}
    doc = {**_pin(src), **locator, 'schema':'gx.v62.source_extraction.1', 'evidence_id':evid,
           'source_class':'source_extraction', 'record_nature':_nature(src, reviewed=False, conn=conn), 'status':status,
           'anchor_status':anchor, 'direction':args['direction'], 'claim':args['claim'], 'claim_grain':grain,
           'evidence_type':args.get('evidence_type', 'REVIEW'), 'applicability':args['applicability'],
           'limitations':args.get('limitations'), 'target_claim':target,
           'source_coverage': 'ABSTRACT_ONLY' if abstract else src['text_coverage'],
           'target_claim_ref':target['claim_revision_id'] if target else None, 'method':args.get('method'),
           'data':args.get('data'), 'confidence_basis':args['confidence_basis'], 'quote':quote, 'quote_sha256':_sha(quote),
           'extract_receipt_id':args['receipt_id'], 'extractor':identity}
    ref = _save(conn, EXTRACTION, doc, identity)
    now = clock.now_iso()
    conn.execute('''INSERT INTO evidence(evidence_id,namespace,run_id,status,claim,claim_grain,evidence_type,source_id,
        source_locator_json,quote,quote_sha256,anchor_status,anchored_segment_id,conditions,method,data,limitations,
        review_status,confidence_basis,evidence_level,origin,extracted_task_id,extracted_lease_id,extracted_principal,
        receipt_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (evid, identity['scope'], identity['run_id'], status, doc['claim'], grain, doc['evidence_type'], src['source_id'],
         ids.canonical_json(locator), quote, doc['quote_sha256'], anchor, seg['segment_id'] if matched else None,
         doc['applicability'], doc['method'], doc['data'], doc['limitations'], status, doc['confidence_basis'],
         'SOURCE_VERIFIED' if matched else 'CLIENT_REPORTED', 'GOAL_OFFLINE_SOURCE', identity['task_id'],
         identity['lease_id'], identity['thread_id'], args['receipt_id'], now, now))
    return {'evidence_id':evid, 'artifact_ref':ref, 'evidence_ref':ref, 'accepted':matched, 'status':status,
            'record_nature':doc['record_nature'], 'anchor_status':anchor, 'quote_sha256':doc['quote_sha256'],
            'found_in':elsewhere, 'scope':identity['scope']}


def receipt_turns(conn, run_id, thread, turn):
    """Only acknowledged GX resumptions inherit source receipts on the same native thread."""
    rows = conn.execute("""
        WITH RECURSIVE lineage(turn_id) AS (
            SELECT ?
            UNION
            SELECT prior.turn_id FROM lineage
            JOIN p0_root_deliveries child ON child.run_id=? AND child.thread_id=? AND child.turn_id=lineage.turn_id
            JOIN p0_root_deliveries prior ON prior.run_id=child.run_id AND prior.thread_id=child.thread_id
                AND prior.turn_id=substr(child.event_id,8) AND prior.rowid<child.rowid
            WHERE child.method='turn/start' AND prior.method='turn/start'
                AND child.state='acknowledged' AND prior.state='acknowledged' AND substr(child.event_id,1,7)='resume:'
        ) SELECT turn_id FROM lineage""", (turn,run_id,thread))
    return {row[0] for row in rows}


def decision_citations(conn, task, lease, thread, turn, candidates):
    """Return source records actually delivered by this assignment's native evidence tools."""
    if not candidates:
        return set()
    turns = receipt_turns(conn, task["run_id"], thread, turn)
    turns_json = ids.canonical_json(sorted(turns))
    rows = conn.execute("""SELECT a.artifact_ref FROM p0_root_calls c
        JOIN p0_v6_native_calls n USING(thread_id,call_id,turn_id)
        JOIN p0_roots r ON r.thread_id=c.thread_id
        JOIN artifacts a ON a.artifact_ref=json_extract(c.result_json,'$.artifact_ref')
        WHERE c.thread_id=? AND c.turn_id IN (SELECT value FROM json_each(?)) AND r.run_id=? AND r.task_id=? AND r.lease_id=?
        AND a.run_id=r.run_id AND a.task_id=r.task_id AND a.published=1
        AND json_extract(c.result_json,'$.accepted')=1
        AND json_extract(c.result_json,'$.scope')=?
        AND ((json_extract(n.request_json,'$.tool')=? AND a.kind=?
              AND a.artifact_ref=json_extract(c.result_json,'$.evidence_ref'))
          OR (json_extract(n.request_json,'$.tool')=? AND a.kind=?
              AND a.artifact_ref=json_extract(c.result_json,'$.review_ref')))
        AND a.artifact_ref IN (SELECT value FROM json_each(?))""",
        (thread, turns_json, task["run_id"], task["task_id"], lease, task["scope"],
         EXTRACT, EXTRACTION, REVIEW, REVIEW_RECORD, ids.canonical_json(sorted(candidates))))
    owned = {row[0] for row in rows}
    remaining = candidates - owned
    if remaining:
        from . import derived_handoff, evidence_delivery
        child_rows = conn.execute("""SELECT DISTINCT a.artifact_ref, a.sha256 FROM events e
            JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_ref=e.subject_id
            JOIN p0_roots r ON r.run_id=e.run_id AND r.thread_id=? AND r.task_id=? AND r.lease_id=?
            WHERE e.run_id=? AND e.kind='v6.child.source_extracted' AND e.subject_kind='artifact'
              AND a.task_id=r.task_id AND a.kind=? AND a.published=1
              AND json_extract(e.payload_json,'$.accepted')=1
              AND json_extract(e.payload_json,'$.scope')=?
              AND json_extract(e.payload_json,'$.parent_thread_id')=?
              AND json_extract(e.payload_json,'$.parent_turn_id') IN (SELECT value FROM json_each(?))
              AND json_extract(e.payload_json,'$.task_id')=?
              AND json_extract(e.payload_json,'$.lease_id')=?
              AND a.artifact_ref IN (SELECT value FROM json_each(?))""",
            (thread, task["task_id"], lease, task["run_id"], EXTRACTION, task["scope"], thread,
             turns_json, task["task_id"], lease, ids.canonical_json(sorted(remaining)))).fetchall()
        for crow in child_rows:
            receipts = [
                store.loads(r, "payload_json")
                for r in conn.execute("""SELECT payload_json FROM events
                    WHERE run_id=? AND kind=? AND subject_kind=?
                      AND subject_id=? AND actor=?
                      AND json_extract(payload_json,'$.observed_stage')='TOOL_OUTPUT_CONFIRMED'
                      AND json_extract(payload_json,'$.sha256')=?
                      AND json_extract(payload_json,'$.turn_id') IN (SELECT value FROM json_each(?))""",
                    (task["run_id"], evidence_delivery.EVENT, evidence_delivery.SUBJECT,
                     crow["artifact_ref"], thread, crow["sha256"], turns_json)).fetchall()
            ]
            if receipts and derived_handoff.missing_full_body_offset(conn, crow["artifact_ref"], receipts)[0]:
                owned.add(crow["artifact_ref"])
    from . import v62_catalog
    return owned | v62_catalog._returned_catalog_citations(conn, task, lease, thread, turns, candidates - owned)


def _owned(conn, run_id, ref, *, cursor=None):
    return conn.execute("""SELECT a.kind,a.sha256,e.event_id,e.payload_json FROM events e JOIN artifacts a
        ON a.run_id=e.run_id AND a.artifact_ref=e.subject_id AND a.published=1
        WHERE e.run_id=? AND e.subject_kind='artifact' AND e.subject_id=? AND
        ((e.kind='v62.source.extracted' AND a.kind=?) OR (e.kind='v62.source.reviewed' AND a.kind=?))
        AND (? IS NULL OR e.event_id<=?)""", (run_id, ref, EXTRACTION, REVIEW_RECORD, cursor, cursor)).fetchone()


def _document(conn, ref, owned):
    doc = ArtifactService(conn).read_json(ref)
    ledger = store.loads(owned, 'payload_json')
    if owned['sha256'] != ledger['sha256'] or doc['evidence_id'] != ledger['evidence_id']:
        raise VersionImmutable('Source-evidence artifact differs from its original Goal receipt')
    return doc


def _publication(conn, run_id, ref, owned, cursor):
    if store.loads(owned, 'payload_json')['scope'] == 'run':
        return owned['event_id']
    # A report's acceptance and its release can occur at different cursors. Only exact
    # source refs actually published in a released report are shared with the Lead.
    row = conn.execute("""SELECT min(w.event_id) FROM v62_module_wakes w JOIN events e USING(event_id)
        JOIN json_each(e.payload_json,'$.report_refs') delivered JOIN v62_module_reports r
        ON r.run_id=w.run_id AND r.report_ref=delivered.value JOIN json_each(r.receipt_json,'$.source_refs') cited
        WHERE w.run_id=? AND cited.value=? AND w.event_id<=?""", (run_id, ref, cursor)).fetchone()
    return row[0]


def _scope_grants(conn, run_id, scope, ref, cursor):
    if scope == 'run':
        return True
    if scope.startswith('module:'):
        row = conn.execute("SELECT module_instance_id,grant_json,run_id,goal_version FROM v62_modules WHERE run_id=? AND scope=?",
                           (run_id, scope)).fetchone()
        if row is None:
            return False
        if ref in store.loads(row, 'grant_json')['input_refs']:
            return True
        from . import pi_materials, v621_assignment
        originals = v621_assignment.for_module(conn, row, cursor=cursor)
        specs = pi_materials.specifications(conn, run_id, row["goal_version"], scope, cursor=cursor)
        return any(item["artifact_ref"] == ref for item in (*originals, *specs))
    return conn.execute("""SELECT 1 FROM (
        SELECT d.visible_refs_json FROM v6_decision_tasks d JOIN research_contexts c USING(context_ref)
        WHERE d.run_id=? AND d.scope=? AND c.event_cursor<=? ORDER BY c.event_cursor DESC,d.rowid DESC LIMIT 1
        ) latest JOIN json_each(latest.visible_refs_json) i WHERE i.value=?""", (run_id, scope, cursor, ref)).fetchone() is not None


def _independent(conn, author, reviewer):
    from ..governance import reviews
    if (
        any(author[k] == reviewer[k] for k in ('task_id', 'lease_id', 'thread_id', 'context_ref'))
        or (author.get('parent_thread_id') and author.get('parent_thread_id') == reviewer['thread_id'])
    ):
        raise ScopeDenied(
            'Independent review needs a different task, lease, principal and frozen context',
            details={'field': 'evidence_ref', 'reason': 'independent_review_required'},
        )
    proof = reviews.explain_independence(conn, author_task_id=author['task_id'], author_lease_id=author['lease_id'],
        author_principal=author['thread_id'], reviewer_task_id=reviewer['task_id'], reviewer_lease_id=reviewer['lease_id'])
    if proof['level'] == reviews.CLIENT_REPORTED_ONLY:
        # Goal Roots bind only official, non-forked threads to separate leases. Older
        # governance adapters do not project that P0 host receipt into worker_observations.
        # Require both exact original bindings and acknowledged native turn deliveries.
        for is_author, who in ((True, author), (False, reviewer)):
            row = conn.execute("""SELECT 1 FROM p0_roots r JOIN leases l USING(lease_id,task_id)
                JOIN p0_root_deliveries d ON d.run_id=r.run_id AND d.thread_id=r.thread_id
                WHERE r.run_id=? AND r.task_id=? AND r.lease_id=? AND r.thread_id=? AND r.thread_id=l.principal
                AND d.turn_id=? AND d.method='turn/start' AND d.state='acknowledged'""",
                tuple(who[k] for k in ('run_id','task_id','lease_id','thread_id','turn_id'))).fetchone()
            if (not row and is_author and who.get('actor_kind') == 'native_subagent'
                    and who.get('parent_thread_id') and who.get('parent_turn_id')):
                row = conn.execute("""SELECT 1 FROM p0_native_child_meters m
                    JOIN p0_roots r ON r.run_id=m.run_id AND r.thread_id=m.root_id
                    JOIN tasks t ON t.run_id=m.run_id AND t.task_id=?
                    JOIN leases l ON l.task_id=t.task_id AND l.lease_id=? AND l.principal=m.root_id
                    JOIN p0_root_deliveries d ON d.run_id=m.run_id AND d.thread_id=m.root_id
                    JOIN events e ON e.run_id=d.run_id AND e.subject_kind='native_input'
                      AND e.subject_id=d.event_id AND e.kind='gx.native_input.assigned' AND e.actor=d.thread_id
                    LEFT JOIN p0_native_child_usage u ON u.child_id=m.child_id AND u.turn_id=?
                    WHERE m.run_id=? AND m.child_id=? AND m.root_id=? AND m.parent_id=m.root_id
                    AND m.metadata_verified=1
                    AND COALESCE(u.owner_turn, m.owner_turn)=?
                    AND d.turn_id=? AND d.method IN ('turn/start','turn/steer') AND d.state='acknowledged'
                    AND json_extract(e.payload_json,'$.task_id')=t.task_id""",
                    (who['task_id'], who['lease_id'], who['turn_id'], who['run_id'], who['thread_id'],
                     who['parent_thread_id'], who['parent_turn_id'], who['parent_turn_id'])).fetchone()
            if not row:
                raise ScopeDenied(
                    'Independent review requires the two original native worker bindings',
                    details={'field': 'evidence_ref', 'reason': 'independent_review_required'},
                )
        proof['level'] = reviews.FRESH_CONTEXT_SAME_HOST
        proof['why'] = 'Distinct native Goal Roots, leased tasks and acknowledged turns in independent frozen contexts'
    if proof['level'] not in contracts.sufficient_independence():
        raise ScopeDenied(
            'Source review did not establish an independent worker: ' + proof['why'],
            details={'field': 'evidence_ref', 'reason': 'independent_review_required'},
        )
    return proof


def _review(conn, src, extract, args, identity):
    if extract['status'] != 'LOCATOR_VERIFIED':
        raise SchemaInvalid(
            'A source extraction with an unresolved quote cannot become reviewed evidence',
            details={'field': 'evidence_ref', 'reason': 'unresolved_source_quote'},
        )
    seg = _receipt(conn, src, extract['segment_id'], args['receipt_id'], identity)
    start, end, quote = extract['char_start'], extract['char_end'], extract['quote']
    if (seg['text_sha256'] != extract['text_sha256'] or seg['text'][start:end] != quote
            or _sha(quote) != args['quote_sha256_seen'] or args['quote_sha256_seen'] != extract['quote_sha256']):
        raise SchemaInvalid(
            'The reviewer must identify the exact quote delivered in the original source paragraph',
            details={'field': 'quote_sha256_seen', 'reason': 'quote_mismatch'},
        )
    proof = _independent(conn, extract['extractor'], identity)
    review_id = ids.new_id('review')
    verdict = args['verdict']
    status = 'REVIEWED' if verdict == 'SUPPORTED' else 'DISPUTED'
    doc = {**extract, 'schema':'gx.v62.evidence_review.1', 'source_class':'reviewed_source_evidence',
           'record_nature':_nature(src, reviewed=True, conn=conn), 'evidence_ref':args['evidence_ref'], 'review_id':review_id,
           'status':status, 'verdict':verdict, 'note':args['note'], 'review_receipt_id':args['receipt_id'],
           'reviewer':identity, 'independence':proof}
    ref = _save(conn, REVIEW_RECORD, doc, identity)
    obs = proof['reviewer'].get('observation_ids') or [None]
    now = clock.now_iso()
    conn.execute('''INSERT INTO evidence_reviews(review_id,evidence_id,task_id,lease_id,principal,worker_observation_id,
        independence_level,verdict,receipt_id,quote_sha256_seen,note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
        (review_id, extract['evidence_id'], identity['task_id'], identity['lease_id'], identity['thread_id'], obs[-1],
         proof['level'], verdict, args['receipt_id'], args['quote_sha256_seen'], args['note'], now))
    # Keep each judgment immutable. The compatibility status cannot silently cancel a dispute.
    conn.execute("UPDATE evidence SET status=CASE WHEN status='DISPUTED' THEN status ELSE ? END, "
                 "review_status=CASE WHEN status='DISPUTED' THEN status ELSE ? END, updated_at=? WHERE evidence_id=?",
                 (status, status, now, extract['evidence_id']))
    return {'review_ref':ref, 'artifact_ref':ref, 'evidence_ref':args['evidence_ref'], 'review_id':review_id,
            'accepted':True, 'status':status, 'verdict':verdict, 'direction':doc['direction'],
            'record_nature':doc['record_nature'], 'scope':identity['scope']}


def _record_module_source_op(conn, run_id, module, identity, operation, tool, payload, answer, sref, src, *, extract=None):
    delivered_segs = source_read_segments(answer) if tool == READ else []
    sources = [sref] if tool != READ or delivered_segs else []
    if extract:
        sources.append(payload['evidence_ref'])
    artifacts = [answer['artifact_ref']] if 'artifact_ref' in answer else []
    assets = ArtifactService(conn)
    pins = {ref: assets.describe(ref)['sha256'] for ref in sources + artifacts}
    receipt = {**identity, 'module_instance_id': module['module_instance_id'], 'operation_key': operation,
               'tool': tool, 'arguments_sha256': ids.sha256_of_obj(payload), 'artifact_refs': artifacts,
               'source_refs': sources, 'source_sha256': src['blob_sha256'], 'artifact_sha256': pins,
               'result_sha256': ids.sha256_of_obj(answer)}
    if delivered_segs:
        receipt.update(
            receipt_id=delivered_segs[0]['receipt_id'], segment_id=delivered_segs[0]['segment_id'],
            **({'segment_receipts': [{'segment_id': s['segment_id'], 'receipt_id': s['receipt_id']} for s in delivered_segs]}
               if isinstance(answer.get('segments_read'), list) else {}),
        )
    store.append_event(
        conn, run_id=run_id, kind='v62.module.tool_completed', actor=identity['thread_id'],
        subject_kind='module', subject_id=module['module_instance_id'], payload=receipt,
        evidence_level='EXECUTION_OBSERVED',
    )


def call_tool(conn, tool, payload, *, run_id, task_id, lease_id, thread_id, turn_id, call_id, can_read_artifact=None):
    """Act only for the live, frozen Goal assignment. The transport owns callback identity/replay."""
    from ..errors import OutcomeUnknown
    if tool not in TOOL_NAMES:
        raise SchemaInvalid('Unknown source-evidence tool')
    _validate_source_args(conn, run_id, tool, payload)
    native = dict(run_id=run_id, task_id=task_id, lease_id=lease_id, thread_id=thread_id, turn_id=turn_id)
    with store.transaction(conn, transaction_owner='GoalSourceEvidence', operation='source_tool', run_id=run_id):
        root, task, _, _ = v6_decisions.authority(conn, **native)
        if tool not in json.loads(root['tool_names_json'] or '[]'):
            raise ScopeDenied(
                'This scientific assignment has no grant for the requested source tool',
                details={'reason': 'source_tool_not_granted'},
            )
        scope = task['scope']
        packet = store.loads(task, 'snapshot_json')
        visible = set(json.loads(task['visible_refs_json']))
        permitted_targets = visible
        module = None
        if scope.startswith('module:'):
            # authority already checked the active module, goal and material pins inside this writer.
            module = conn.execute('SELECT module_instance_id,open_key,grant_json FROM v62_modules WHERE run_id=? AND scope=?',
                                  (run_id, scope)).fetchone()
            grant = json.loads(module['grant_json'])
            if tool not in grant['tools'] or tool not in packet['allowed_tools']:
                raise ScopeDenied(
                    'This tool is outside the active module grant',
                    details={'reason': 'source_tool_not_granted'},
                )
            visible &= {m['artifact_ref'] for m in packet['materials']}
            permitted_targets = set(grant.get('target_claim_refs', ()))
        elif (scope != 'run' or tool not in packet.get('source_tools', ())
              or (packet.get('research_effort') != 'deep' and not harness_policy.enabled(packet))):
            raise ScopeDenied(
                'This decision has no delegated source evidence tool',
                details={'reason': 'source_tool_not_granted'},
            )
        extract = None
        if tool == REVIEW:
            eref = payload['evidence_ref']
            owned = _owned(conn, run_id, eref)
            if not owned or owned['kind'] != EXTRACTION:
                raise ScopeDenied(
                    'The referenced extraction is unavailable in this scientific scope',
                    details={'field': 'evidence_ref', 'reason': 'evidence_ref_not_visible'},
                )
            origin_scope = store.loads(owned, 'payload_json')['scope']
            if origin_scope != scope and (eref not in visible or not _publication(conn, run_id, eref, owned, task['event_cursor'])):
                raise ScopeDenied(
                    'Cross-scope review requires an explicitly delegated, released source extraction',
                    details={'field': 'evidence_ref', 'reason': 'evidence_ref_not_visible'},
                )
            extract = _document(conn, eref, owned)
            sref = extract['source_ref']
        else:
            sref = publication_citation(conn, run_id, payload['source_ref'], visible, for_read=tool == READ)
            if sref != payload['source_ref']:
                payload = {**payload, 'source_ref':sref}
        from . import workspace_objects
        # Separate live-turn READ visibility exemption (READ only) from already-visible recorded_fetch
        # original resolution (allowed for READ, EXTRACT, and REVIEW on non-blind Run Lead seats,
        # and for READ of same-run published fetches on non-blind workspace_api=1 module seats).
        allow_fetched_seat = _allow_live_fetched_source(conn, run_id, scope=scope, module=module, packet=packet)
        if sref not in visible:
            # Allow non-blind authorized seats to read same-run gx_fetch downloads (origin='INGEST',
            # kind='fetched_material') acquired during this active turn without waiting for a
            # task refresh or re-downloading identical bytes via a literature Job.
            is_live_fetch = False
            if tool == READ and allow_fetched_seat:
                share_ok = (
                    True
                    if not module
                    else workspace_objects.is_shareable_scientific_artifact(
                        conn, run_id, sref, src_run_id=run_id
                    ) is not None
                )
                if share_ok:
                    f_row = conn.execute(
                        "SELECT 1 FROM artifacts WHERE run_id=? AND artifact_ref=? "
                        "AND origin='INGEST' AND kind='fetched_material' AND published=1 LIMIT 1",
                        (run_id, sref),
                    ).fetchone()
                    if f_row is not None:
                        is_live_fetch = True
            if not is_live_fetch:
                hint = (
                    'Cite a registered artifact_ref (gxa_...) visible in this task scope, or acquire it first via an authorized lookup or fetch tool.'
                    if isinstance(sref, str) and not sref.startswith('gxa_')
                    else 'Cite only a registered source_ref present in this task scope.'
                )
                raise ScopeDenied(
                    'The original source is outside the frozen inputs of this assignment',
                    details={
                        'field': 'source_ref' if tool != REVIEW else 'evidence_ref',
                        'reason': 'source_not_visible',
                        'recovery_hint': hint,
                    },
                )
        if module:
            from . import recipe_holdout
            recipe_holdout.check_adopted_module(conn, run_id, module["open_key"], module["module_instance_id"], [sref])
        identity = dict(**native, call_id=call_id, scope=scope, context_ref=task['context_ref'])
        # Repeated delivery in a later turn of this same lease can use the same receipt.
        # A new lease always receives its own copy and cannot inherit another worker's read.
        operation = ids.sha256_of_obj([run_id, scope, task_id, lease_id, thread_id, tool, payload])
        key = 'v62.source:' + operation
        idem = store.begin_idempotent(conn, key, 'v62.source', {'tool':tool, 'arguments':payload})
        if idem.replay:
            return idem.response
        if not idem.fresh:
            raise OutcomeUnknown('The original scoped evidence operation is awaiting reconciliation')
        src = _source(conn, run_id, sref, cursor=task['event_cursor'], verify=tool == READ and ('segment_id' in payload or 'segment_ids' in payload),
                      can_read_artifact=can_read_artifact if tool == READ else None, allow_retracted=tool == READ,
                      allow_fetched=allow_fetched_seat)
        if tool == READ:
            answer = _read(conn, src, payload, identity)
        elif tool == EXTRACT:
            answer = _extract(conn, src, payload, identity, task['event_cursor'], permitted_targets)
        else:
            answer = _review(conn, src, extract, payload, identity)
        if module:
            _record_module_source_op(conn, run_id, module, identity, operation, tool, payload, answer, sref, src, extract=extract)
        store.complete_idempotent(conn, key, answer)
        return answer


def _subagent_source_context(conn, tool, payload, *, run_id, parent_root):
    """Resolve and enforce parent-seat source authority for a verified direct native subagent."""
    _validate_source_args(conn, run_id, tool, payload)
    if tool not in json.loads(parent_root['tool_names_json'] or '[]'):
        raise ScopeDenied(f'The parent seat has no grant for {tool}', details={'reason': 'source_tool_not_granted'})
    task = conn.execute(
        """SELECT dt.*, t.kind, c.event_cursor, c.snapshot_json
           FROM v6_decision_tasks dt JOIN tasks t USING(task_id)
           JOIN research_contexts c USING(context_ref)
           WHERE dt.task_id=? AND dt.run_id=?""",
        (parent_root['task_id'], run_id),
    ).fetchone()
    if task is None:
        raise ScopeDenied(f'The parent seat has no active decision context for {tool}')
    scope = task['scope']
    packet = store.loads(task, 'snapshot_json')
    visible = set(json.loads(task['visible_refs_json']))
    permitted_targets = visible
    module = None
    if scope.startswith('module:'):
        module = conn.execute(
            'SELECT module_instance_id,open_key,grant_json FROM v62_modules WHERE run_id=? AND scope=?',
            (run_id, scope),
        ).fetchone()
        if module is None:
            raise ScopeDenied('Parent module is no longer active')
        grant = json.loads(module['grant_json'])
        if tool not in grant['tools'] or tool not in packet['allowed_tools']:
            raise ScopeDenied(f'{tool} is outside the parent module grant', details={'reason': 'source_tool_not_granted'})
        visible &= {m['artifact_ref'] for m in packet['materials']}
        if tool == READ:
            visible.update(grant.get('guidance_attachment_refs', ()))
        permitted_targets = set(grant.get('target_claim_refs', ()))
    elif scope != 'run' or tool not in packet.get('source_tools', ()) or (
        tool == EXTRACT and packet.get('research_effort') != 'deep' and not harness_policy.enabled(packet)
    ):
        raise ScopeDenied(f'The parent Lead has no delegated {tool} tool', details={'reason': 'source_tool_not_granted'})
    sref = (
        payload['source_ref']
        if tool == READ
        else publication_citation(conn, run_id, payload['source_ref'], visible, for_read=False)
    )
    if sref not in visible:
        raise ScopeDenied(
            'The requested source is outside the parent seat visibility',
            details={'field': 'source_ref', 'reason': 'source_not_visible'},
        )
    if module is not None:
        from . import recipe_holdout
        recipe_holdout.check_adopted_module(conn, run_id, module['open_key'], module['module_instance_id'], [sref])
    from . import workspace_objects
    allow_fetched = bool(
        scope == 'run'
        and module is None
        and not workspace_objects.is_blind_seat(conn=conn, run_id=run_id, scope=scope, packet=packet)
    )
    return task, scope, sref, permitted_targets, allow_fetched, module


def read_for_subagent(
    conn,
    payload,
    *,
    run_id,
    parent_root,
    parent_turn_id,
    child_thread_id,
    child_turn_id,
    child_call_id,
    can_read_artifact=None,
):
    """Strictly read-only gx_read_source for a verified direct same-pool native subagent."""
    task, scope, sref, _, allow_fetched, _ = _subagent_source_context(conn, READ, payload, run_id=run_id, parent_root=parent_root)
    identity = {
        'run_id': run_id, 'task_id': parent_root['task_id'], 'lease_id': parent_root['lease_id'],
        'thread_id': child_thread_id, 'turn_id': child_turn_id, 'call_id': child_call_id,
        'scope': scope, 'context_ref': task['context_ref'],
    }
    src = _source(conn, run_id, sref, cursor=task['event_cursor'], verify='segment_id' in payload or 'segment_ids' in payload,
                  can_read_artifact=can_read_artifact, allow_retracted=True, allow_fetched=allow_fetched)
    answer = _read(conn, src, payload, identity)
    store.append_event(
        conn, run_id=run_id, kind='v6.child.source_read', actor=child_thread_id,
        subject_kind='artifact', subject_id=sref,
        payload={
            'actor_kind': 'native_subagent', 'thread_id': child_thread_id, 'parent_thread_id': parent_root['thread_id'],
            'turn_id': child_turn_id, 'call_id': child_call_id, 'scope': scope,
            'segment_id': payload.get('segment_id'), 'query': payload.get('query'),
            **({'delivered_segments': [s['segment_id'] for s in source_read_segments(answer)]}
               if ('max_segments' in payload or 'segment_ids' in payload) else {}),
        },
        evidence_level='EXECUTION_OBSERVED',
    )
    return answer


def extract_for_subagent(
    conn,
    payload,
    *,
    run_id,
    parent_root,
    parent_turn_id,
    child_thread_id,
    child_turn_id,
    child_call_id,
):
    """Append-under-parent gx_extract_evidence for a verified direct same-pool native subagent."""
    from ..errors import OutcomeUnknown
    task, scope, sref, permitted_targets, allow_fetched, module = _subagent_source_context(
        conn, EXTRACT, payload, run_id=run_id, parent_root=parent_root
    )
    if sref != payload['source_ref']:
        payload = {**payload, 'source_ref': sref}
    identity = {
        'run_id': run_id, 'task_id': parent_root['task_id'], 'lease_id': parent_root['lease_id'],
        'thread_id': child_thread_id, 'turn_id': child_turn_id, 'call_id': child_call_id,
        'scope': scope, 'context_ref': task['context_ref'],
        'actor_kind': 'native_subagent', 'parent_thread_id': parent_root['thread_id'],
        'parent_turn_id': parent_turn_id,
    }
    operation = ids.sha256_of_obj([run_id, scope, parent_root['task_id'], parent_root['lease_id'], child_thread_id, EXTRACT, payload])
    key = 'v62.source:' + operation
    idem = store.begin_idempotent(conn, key, 'v62.source', {'tool': EXTRACT, 'arguments': payload})
    if idem.replay:
        return idem.response
    if not idem.fresh:
        raise OutcomeUnknown('The original scoped evidence operation is awaiting reconciliation')
    src = _source(conn, run_id, sref, cursor=task['event_cursor'], verify=False, allow_retracted=False, allow_fetched=allow_fetched)
    answer = _extract(conn, src, payload, identity, task['event_cursor'], permitted_targets)
    if module is not None:
        _record_module_source_op(conn, run_id, module, identity, operation, EXTRACT, payload, answer, sref, src)
    store.append_event(
        conn, run_id=run_id, kind='v6.child.source_extracted', actor=child_thread_id,
        subject_kind='artifact', subject_id=answer['artifact_ref'],
        payload={
            'actor_kind': 'native_subagent', 'thread_id': child_thread_id, 'parent_thread_id': parent_root['thread_id'],
            'parent_turn_id': parent_turn_id, 'task_id': parent_root['task_id'], 'lease_id': parent_root['lease_id'],
            'turn_id': child_turn_id, 'call_id': child_call_id, 'scope': scope,
            'source_ref': sref, 'segment_id': payload['segment_id'], 'evidence_id': answer['evidence_id'],
            'accepted': answer['accepted'], 'anchor_status': answer['anchor_status'],
        },
        evidence_level='EXECUTION_OBSERVED',
    )
    store.complete_idempotent(conn, key, answer)
    return answer


def claim_ground(conn, run_id, ref, decision_scope, event_cursor, *, close=None, allow_retracted=False):
    """Resolve a source record as of a frozen cursor, including the original and both signed reads."""
    owned = _owned(conn, run_id, ref, cursor=event_cursor)
    if not owned:
        return None
    ledger = store.loads(owned, 'payload_json')
    publication = _publication(conn, run_id, ref, owned, event_cursor)
    if ledger['scope'] != decision_scope and (not publication or not _scope_grants(conn, run_id, decision_scope, ref, event_cursor)):
        return None
    doc = _document(conn, ref, owned)
    source = conn.execute('SELECT * FROM sources WHERE source_id=? AND namespace=? AND version=? AND blob_sha256=? '
                          'AND blob_artifact_ref=?', (doc['source_id'], run_id, doc['source_version'], doc['source_sha256'],
                          doc['source_ref'])).fetchone()
    if not source or not _parsed_source(source, allow_retracted=close is not None or allow_retracted):
        raise VersionImmutable('The registered evidence source was withdrawn or changed')
    seg = _receipt(conn, source, doc['segment_id'], doc['extract_receipt_id'], doc['extractor'])
    if seg['text_sha256'] != doc['text_sha256'] or _sha(doc['quote']) != doc['quote_sha256']:
        raise VersionImmutable('The immutable evidence locator does not match the registered paragraph')
    if doc['anchor_status'] == 'VERBATIM' and seg['text'][doc['char_start']:doc['char_end']] != doc['quote']:
        raise VersionImmutable('The recorded quotation differs from the registered source span')
    if owned['kind'] == REVIEW_RECORD:
        _receipt(conn, source, doc['segment_id'], doc['review_receipt_id'], doc['reviewer'])
        review = conn.execute('SELECT 1 FROM evidence_reviews WHERE review_id=? AND evidence_id=? AND receipt_id=? '
            'AND verdict=? AND quote_sha256_seen=? AND independence_level=?', (doc['review_id'], doc['evidence_id'],
            doc['review_receipt_id'], doc['verdict'], doc['quote_sha256'], doc['independence']['level'])).fetchone()
        if not review or doc['independence']['level'] not in contracts.sufficient_independence():
            raise VersionImmutable('The evidence review differs from its independent signed judgment')
    return {**doc, **({'source_endorsement': source_endorsement(conn, run_id, event_cursor, doc['source_ref'])} if close else {}),
            'ref':ref, 'artifact_ref':ref, 'kind':owned['kind'], 'sha256':owned['sha256'],
            'event_id':owned['event_id'], 'publication_event_id':publication, 'scope':ledger['scope'],
            'evidence_ref':doc.get('evidence_ref', ref), 'review_ref':ref if owned['kind'] == REVIEW_RECORD else None}


def report_quotation(conn, run_id, scope, finding, reads):
    """Recognize exact source text already delivered to this module and cited in this finding."""
    refs = set(finding['source_refs'])
    text = finding['text']
    extracted = refs.intersection(a for read in reads if read['tool'] in (EXTRACT, REVIEW)
                                 for a in read.get('artifact_refs', ()))
    for op in reads:
        pairs = op.get('segment_receipts') or (
            [{'segment_id': op['segment_id'], 'receipt_id': op['receipt_id']}] if op.get('receipt_id') else ())
        if op['tool'] != READ or not pairs or not refs.intersection(op['source_refs']):
            continue
        original = op['source_refs'][0]
        src = _source(conn, run_id, original)
        for pair in pairs:
            seg = _receipt(conn, src, pair['segment_id'], pair['receipt_id'], op, required=False)
            if seg is None:
                continue
            base = dict(schema='gx.source_quotation/1', **_pin(src), segment_id=seg['segment_id'],
                        text_sha256=seg['text_sha256'], receipt_id=pair['receipt_id'], record_nature=_nature(src, reviewed=False, conn=conn))
            if text == seg['text']:
                return dict(**base, quote_sha256=seg['text_sha256'], source_span=[0,len(text)], finding_span=[0,len(text)])
            for ref in sorted(extracted):
                owned = _owned(conn, run_id, ref)
                if not owned:
                    continue
                doc = _document(conn, ref, owned)
                if (doc['anchor_status'] != 'VERBATIM' or doc['source_ref'] != original
                        or doc['source_version'] != src['version'] or doc['source_sha256'] != src['blob_sha256']
                        or doc['segment_id'] != seg['segment_id'] or doc['text_sha256'] != seg['text_sha256']):
                    continue
                delegated = doc['extract_receipt_id'] != pair['receipt_id']
                if delegated:
                    extractor = doc.get('extractor')
                    if not (isinstance(extractor, dict) and extractor.get('actor_kind') == 'native_subagent'
                            and extractor.get('scope') == scope and extractor.get('parent_thread_id')):
                        continue
                    ext_seg = _receipt(conn, src, doc['segment_id'], doc['extract_receipt_id'], extractor, required=False)
                    if ext_seg is None or ext_seg['text_sha256'] != seg['text_sha256']:
                        continue
                start, end, quote = doc['char_start'], doc['char_end'], doc['quote']
                if seg['text'][start:end] != quote or not quote or _sha(quote) != doc['quote_sha256']:
                    continue
                idx = text.find(quote)
                if idx < 0:
                    continue
                # An inline numeric quote needs explicit attribution. A different literal in its surrounding
                # interpretation remains subject to the usual metric citation requirement.
                if text != quote and not (re.search(
                        r'(?:^|[.!?]\s+)(?:the\s+)?(?:[\w-]+\s+){0,4}'
                        r'(?:note|source|paper|study|record|article|report)\s+(?:reports?|states?|quotes?)\s+["“]?$',
                        text[:idx], flags=re.I) and re.match(r'["”]?(?:[.,;:!?]|$)',text[idx+len(quote):])):
                    continue
                extra = (
                    {'extract_receipt_id': doc['extract_receipt_id'], 'extractor_principal': doc['extractor']['thread_id']}
                    if delegated else {}
                )
                return dict(**base, **extra, evidence_ref=ref, evidence_sha256=owned['sha256'], quote_sha256=doc['quote_sha256'],
                            source_span=[start,end], finding_span=[idx,idx+len(quote)])
    return None


def _published_matches(conn, run_id, scope, cursor, locator, value):
    refs = conn.execute("SELECT subject_id FROM events WHERE run_id=? AND kind='v62.source.reviewed' AND event_id<=? "
        "AND json_extract(payload_json,?)=? ORDER BY event_id", (run_id, cursor, locator, value))
    published = []
    for row in refs:
        fact = claim_ground(conn, run_id, row['subject_id'], scope, cursor)
        if fact and fact['publication_event_id'] is not None:
            published.append(fact)
    return published


def published_reviews(conn, run_id, scope, cursor, target_claim_ref):
    """Return judgments of the exact targeted claim revision released through this cursor."""
    from .v6_claims import read_revision
    prior = read_revision(conn, run_id, target_claim_ref)
    return _published_matches(conn, run_id, scope, cursor, '$.target_claim_ref', prior['claim_revision_id']) if prior else []


def related_reviews(conn, run_id, scope, cursor, evidence_ref):
    """Preserve later published disagreements about the same original extraction."""
    owned = _owned(conn, run_id, evidence_ref, cursor=cursor)
    if not owned or owned['kind'] != EXTRACTION:
        return []
    evid = store.loads(owned, 'payload_json')['evidence_id']
    return _published_matches(conn, run_id, scope, cursor, '$.evidence_id', evid)


def default_evidence_query(conn, run_id, *, through_event=None):
    """Build a cursor-exact Lead EvidenceQuery for upper-layer retraction checks."""
    cursor = head_seq(conn) if through_event is None else through_event
    return EvidenceQuery(conn, run_id, cursor, v621_policy.pinned(conn, run_id), "LEAD")


def instance_retracted(
    conn,
    run_id,
    ref,
    *,
    scope="run",
    eq=None,
    _seen=None,
    _manifest_cache=None,
    _local_retracted_cache=None,
    _table_cache=None,
):
    """Read-only per-instance retraction check shared across discovery, replay, handoff, and binding.

    Returns True iff `ref` itself is retracted (local or via cross-Goal transfer / DERIVED_SAME_SOURCE
    ancestry) OR is a JOB_OUTPUT / transferred parent JOB_OUTPUT (or derived from one) whose sealed
    manifest inputs include a retracted instance. Preserves independent same-SHA copies and zero-parent
    computations, and never mutates caller visibility or _refs.
    """
    if conn is None or not isinstance(ref, str) or not ref or not isinstance(run_id, str) or not run_id:
        return False
    tcache = _table_cache if _table_cache is not None else {}
    if "sources" not in tcache:
        tcache["sources"] = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'").fetchone()
        )
    if not tcache["sources"]:
        return False
    seen = _seen if _seen is not None else set()
    key = (run_id, ref)
    if key in seen:
        return False
    seen.add(key)

    local_cache = _local_retracted_cache if _local_retracted_cache is not None else {}
    if run_id not in local_cache:
        local_cache[run_id] = set(retracted_source_refs(conn, run_id))
    if ref in local_cache[run_id]:
        return True

    query = eq if (eq is not None and eq.scope_id == run_id) else EvidenceQuery.current(conn, run_id, scope)
    assessment = query.source(ref)
    if assessment.reason_code == "SOURCE_RETRACTED":
        return True

    # Walk lineage nodes (including ref itself) to check JOB_OUTPUT admitted inputs & transferred parent Jobs.
    from . import manifest as p0_manifest, successor as p0_successor

    mcache = _manifest_cache if _manifest_cache is not None else {}
    lineage_pairs = [(run_id, ref)]
    for node in assessment.provenance_basis.get("lineage") or ():
        n_rid = node.get("scope_id")
        n_ref = node.get("artifact_ref")
        if isinstance(n_rid, str) and n_rid and isinstance(n_ref, str) and n_ref:
            pair = (n_rid, n_ref)
            if pair not in lineage_pairs:
                lineage_pairs.append(pair)

    if "artifacts" not in tcache:
        tcache["artifacts"] = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifacts'").fetchone()
        )
    if not tcache["artifacts"]:
        return False

    for n_rid, n_ref in lineage_pairs:
        if n_rid not in local_cache:
            local_cache[n_rid] = set(retracted_source_refs(conn, n_rid))
        if n_ref in local_cache[n_rid]:
            return True
        art = conn.execute(
            "SELECT origin, job_id FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
            (n_rid, n_ref),
        ).fetchone()
        if art is None:
            continue
        origin, job_id = art[0], art[1]
        if origin == "JOB_OUTPUT" and job_id:
            if job_id not in mcache:
                try:
                    mcache[job_id] = p0_manifest.read_manifest(conn, job_id, missing_ok=True)
                except Exception:
                    mcache[job_id] = None
            receipt = mcache[job_id]
            admitted = receipt.get("admission") if isinstance(receipt, dict) else None
            if isinstance(admitted, dict) and admitted.get("run_id") == n_rid:
                for inp in admitted.get("inputs") or ():
                    inp_ref = inp.get("artifact_ref") if isinstance(inp, dict) else None
                    if isinstance(inp_ref, str) and inp_ref and instance_retracted(
                        conn,
                        n_rid,
                        inp_ref,
                        scope="run",
                        eq=query if n_rid == run_id else None,
                        _seen=seen,
                        _manifest_cache=mcache,
                        _local_retracted_cache=local_cache,
                        _table_cache=tcache,
                    ):
                        return True
        elif origin == "INGEST":
            try:
                cur = head_seq(conn, n_rid)
                transferred = p0_successor.transferred_output(conn, n_rid, n_ref, cur)
            except Exception:
                transferred = None
            if isinstance(transferred, dict) and transferred.get("record_kind") != "ambiguous_transfer":
                p_rid = transferred.get("run_id")
                p_ref = transferred.get("artifact_ref")
                if isinstance(p_rid, str) and p_rid and isinstance(p_ref, str) and p_ref and instance_retracted(
                    conn,
                    p_rid,
                    p_ref,
                    scope="run",
                    _seen=seen,
                    _manifest_cache=mcache,
                    _local_retracted_cache=local_cache,
                    _table_cache=tcache,
                ):
                    return True
        if "workspace_edges" not in tcache:
            tcache["workspace_edges"] = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_edges'"
                ).fetchone()
            )
        if tcache["workspace_edges"]:
            for w_row in conn.execute(
                "SELECT src_run, src_ref FROM workspace_edges WHERE dst_run=? AND dst_ref=?",
                (n_rid, n_ref),
            ).fetchall():
                w_rid, w_ref = w_row[0], w_row[1]
                if isinstance(w_rid, str) and w_rid and isinstance(w_ref, str) and w_ref and instance_retracted(
                    conn,
                    w_rid,
                    w_ref,
                    scope="run",
                    eq=query if w_rid == run_id else None,
                    _seen=seen,
                    _manifest_cache=mcache,
                    _local_retracted_cache=local_cache,
                    _table_cache=tcache,
                ):
                    return True
    return False


from ..jobs import verification as _jobs_verification

_jobs_verification.set_retraction_query_factory(
    lambda conn, run_id, cur: default_evidence_query(conn, run_id, through_event=cur)
)
