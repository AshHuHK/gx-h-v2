"""Join public search windows, verified JATS transfers and received original paragraphs at report time."""
from collections import defaultdict
import json

from gx_core.artifacts import ArtifactService
from gx_core.errors import GxError
from gx_core.p0 import manifest


SCHOLARLY_CANDIDATE_SCHEMAS = frozenset({"gx.scholarly-candidates/1", "gx.scholarly-candidates/2"})
_OWN_ALIAS_FIELDS = ("doi", "pmcid", "pmid", "arxiv_id", "biorxiv_doi", "medrxiv_doi")


def _edition_version_tag(paper):
    ver = paper.get("version")
    if isinstance(ver, str) and ver.strip():
        v = ver.strip().casefold()
        if v not in ("published", "unknown"):
            return v if v.startswith("v") else f"v{v}"
    return None


def _aliases(paper):
    """Return ONLY this edition's own identifiers (strictly excluding work_cluster_id and published_doi).

    When a preprint carries an explicit version tag (e.g. v1 vs v2), edition keys stay strictly
    version-scoped (doi@ver) and exclude bare DOI so v1 receipts NEVER credit an unread v2 edition;
    bare DOI belongs strictly in _cluster_aliases for study-level deduplication.
    """
    aliases = []
    ver_tag = _edition_version_tag(paper)
    is_preprint = paper.get("article_type") == "preprint"
    version_scoped_preprint = bool(is_preprint and ver_tag)
    legacy_ids = paper.get("identifiers")
    if isinstance(legacy_ids, dict):
        for field, values in legacy_ids.items():
            if field in _OWN_ALIAS_FIELDS:
                seq = values if isinstance(values, (list, tuple)) else ([values] if isinstance(values, str) else [])
                for value in seq:
                    if isinstance(value, str) and value.strip():
                        norm = value.strip().casefold()
                        if version_scoped_preprint and field in ("doi", "biorxiv_doi", "medrxiv_doi", "pmcid", "pmid"):
                            aliases.append((f"{field}@ver", f"{norm}@{ver_tag}"))
                        else:
                            aliases.append((field, norm))
    canonical_ids = paper.get("canonical_ids")
    if isinstance(canonical_ids, dict):
        for field in _OWN_ALIAS_FIELDS:
            val = canonical_ids.get(field)
            seq = val if isinstance(val, (list, tuple)) else ([val] if isinstance(val, str) else [])
            for value in seq:
                if isinstance(value, str) and value.strip():
                    norm = value.strip().casefold()
                    target_field = "doi" if field in ("biorxiv_doi", "medrxiv_doi") else field
                    if version_scoped_preprint and field in ("doi", "biorxiv_doi", "medrxiv_doi", "pmcid", "pmid"):
                        aliases.append((f"{target_field}@ver", f"{norm}@{ver_tag}"))
                        if target_field != field:
                            aliases.append((f"{field}@ver", f"{norm}@{ver_tag}"))
                    else:
                        aliases.append((target_field, norm))
                        if target_field != field:
                            aliases.append((field, norm))
    rec_key = paper.get("record_key")
    if isinstance(rec_key, str) and rec_key.strip():
        aliases.append(("record_key", rec_key.strip().casefold()))
    if not version_scoped_preprint:
        for row in paper.get("records") or ():
            if not isinstance(row, dict):
                continue
            ids = row.get("identifiers", {})
            if isinstance(ids, dict) and ids.get("source") and ids.get("id"):
                aliases.append(("source:" + str(ids["source"]).casefold(), str(ids["id"])))
    return list(dict.fromkeys(aliases))


def _cluster_aliases(paper):
    """Return study-level clustering anchors (links preprint versions + published journal edition as ONE study)."""
    anchors = list(_aliases(paper))
    cluster = paper.get("work_cluster_id")
    if isinstance(cluster, str) and cluster.strip():
        anchors.append(("work_cluster", cluster.strip().casefold()))
    cid_sources = []
    if isinstance(paper.get("canonical_ids"), dict):
        cid_sources.append(paper["canonical_ids"])
    for rec in paper.get("records") or ():
        if isinstance(rec, dict) and isinstance(rec.get("canonical_ids"), dict):
            cid_sources.append(rec["canonical_ids"])
    for cids in cid_sources:
        for field in ("doi", "biorxiv_doi", "medrxiv_doi", "published_doi", "related_preprint_doi"):
            dval = cids.get(field)
            if isinstance(dval, str) and dval.strip():
                anchors.append(("doi", dval.strip().casefold()))
        for list_field in ("related_work_dois", "related_preprint_dois", "published_dois"):
            vals = cids.get(list_field)
            if isinstance(vals, (list, tuple)):
                for dval in vals:
                    if isinstance(dval, str) and dval.strip():
                        anchors.append(("doi", dval.strip().casefold()))
        ax = cids.get("arxiv_id")
        if isinstance(ax, str) and ax.strip():
            base = ax.strip().casefold().split("v", 1)[0]
            if base:
                anchors.append(("arxiv_base", base))
    return list(dict.fromkeys(anchors))


def _union_find(pages, alias_fn):
    parent = {}

    def root(key):
        parent.setdefault(key, key)
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for page in pages:
        for paper in page["candidates"]:
            aliases = alias_fn(paper)
            if aliases:
                first = root(aliases[0])
                for alias in aliases[1:]:
                    parent[root(alias)] = first
    return {key: root(key) for key in parent}


def _keys(pages):
    """Per-edition identity map: merges same-edition duplicates without conflating preprint vs journal."""
    return _union_find(pages, _aliases)


def _cluster_keys(pages):
    """Study-level identity map: deduplicates preprint + journal editions for independent study counts."""
    return _union_find(pages, _cluster_aliases)


def query_record(document):
    """Expose the exact observed search scope, including unsuccessful pages and continuation."""
    if not isinstance(document, dict) or document.get("schema") not in SCHOLARLY_CANDIDATE_SCHEMAS:
        raise ValueError("Unknown search record")
    if (not isinstance(document.get("query"), str) or not document["query"].strip()
            or not isinstance(document.get("sources"), list) or not document["sources"]):
        raise ValueError("Missing query or provider windows")
    sources = []
    for window in document["sources"]:
        if (not isinstance(window, dict) or not isinstance(window.get("provider"), str)
                or window.get("status") not in ("hits","empty","unavailable","not_queried")):
            raise ValueError("Missing provider or recorded status")
        sources.append({key:window[key] for key in (
            "provider","page","status","coverage","offset_before","returned","provider_hits","has_more",
            "next_cursor","error","retrieved_at","sha256") if key in window})
    return {"query":document["query"], "source_mode":document.get("source_mode"), "sources":sources}


def _is_verified_full_text_original(original):
    """True only for verified full-text originals (excludes snapshot_only, PARTIAL, ABSTRACT_ONLY, METADATA_ONLY)."""
    if original.get("source_identity_status") == "snapshot_only":
        return False
    cov = original.get("text_coverage")
    if cov is None:
        return True
    return str(cov).upper() == "FULL_TEXT"


def _is_partial_text_original(original):
    if original.get("source_identity_status") == "snapshot_only":
        return False
    return str(original.get("text_coverage") or "").upper() == "PARTIAL"


def _is_snapshot_only_original(original):
    return original.get("source_identity_status") == "snapshot_only"


def _is_abstract_only_original(original):
    return str(original.get("text_coverage") or "").upper() == "ABSTRACT_ONLY"


def summarize(pages, originals):
    edition_keys = _keys(pages)
    cluster_keys = _cluster_keys(pages)
    edition_to_cluster = {}
    for page in pages:
        for paper in page["candidates"]:
            ea = _aliases(paper)
            ca = _cluster_aliases(paper)
            if ea and ca:
                edition_to_cluster[edition_keys[ea[0]]] = cluster_keys[ca[0]]

    linked = defaultdict(list)
    selected_from = defaultdict(list)
    for original in originals:
        acc_low = str(original["accession"]).casefold().strip()
        pver = str(original.get("preprint_version") or "").strip().casefold()
        if pver and not pver.startswith("v"):
            pver = f"v{pver}"
        explicit_ver = None
        base_doi = acc_low.removeprefix("doi:")
        if "@v" in base_doi:
            base_part, ver_part = base_doi.split("@v", 1)
            base_doi = base_part
            explicit_ver = f"v{ver_part}"
        elif pver:
            explicit_ver = pver
        if explicit_ver:
            # Versioned original: match strictly by exact version tag (never fall back to bare DOI across versions!).
            ver_acc = f"{base_doi}@{explicit_ver}"
            candidates_acc = [
                ("doi@ver", ver_acc),
                ("biorxiv_doi@ver", ver_acc),
                ("medrxiv_doi@ver", ver_acc),
                ("record_key", acc_low),
            ]
        else:
            candidates_acc = [
                ("pmcid", acc_low),
                ("doi", base_doi),
                ("arxiv_id", acc_low.removeprefix("arxiv:")),
                ("biorxiv_doi", base_doi),
                ("medrxiv_doi", base_doi),
                ("record_key", acc_low),
            ]
        matched_root = next((edition_keys[c] for c in candidates_acc if c in edition_keys), None)
        if matched_root is not None:
            linked[matched_root].append(original)
        for ref in original["input_candidates"]:
            selected_from[ref].append(original["job_id"])

    def access(keys_seen, opened, abstracts, *, by_cluster=False):
        if by_cluster:
            group_of = lambda k: edition_to_cluster.get(k, k)
            seen_groups = {group_of(k) for k in keys_seen}
            opened_groups = {group_of(k) for k in opened}
            abstracts_groups = {group_of(k) for k in abstracts}
            grouped_linked = defaultdict(list)
            for ek in keys_seen:
                if ek in linked:
                    grouped_linked[group_of(ek)].extend(linked[ek])
        else:
            seen_groups = set(keys_seen)
            opened_groups = set(opened)
            abstracts_groups = set(abstracts)
            grouped_linked = {ek: list(linked[ek]) for ek in keys_seen if ek in linked}

        full = {g for g in seen_groups.intersection(grouped_linked)
                if any(_is_verified_full_text_original(o) for o in grouped_linked[g])}
        partial = {g for g in seen_groups.intersection(grouped_linked) - full
                   if any(_is_partial_text_original(o) for o in grouped_linked[g])}
        snap_only = {g for g in seen_groups.intersection(grouped_linked) - full - partial
                     if any(_is_snapshot_only_original(o) for o in grouped_linked[g])}
        abstract_linked = {g for g in seen_groups.intersection(grouped_linked) - full - partial - snap_only
                           if any(_is_abstract_only_original(o) for o in grouped_linked[g])}
        abstract_set = (abstracts_groups | abstract_linked) - full - partial - snap_only

        full_copies = [o for g in full for o in grouped_linked[g] if _is_verified_full_text_original(o)]
        locations = {(copy["sha256"], segment) for copy in full_copies for segment in copy["segment_ids"]}
        out = {
            "count": len(seen_groups),
            "marked_open_access": len(opened_groups),
            "verified_full_text": len(full),
            "partial_text": len(partial),
            "snapshot_only": len(snap_only),
            "abstract_only": len(abstract_set),
            "unknown_or_metadata_only": len(seen_groups - full - partial - snap_only - abstract_set),
            "located_full_text": sum(
                any(o["read_receipts"] for o in grouped_linked[g] if _is_verified_full_text_original(o))
                for g in full
            ),
            "located_read_receipts": sum(copy["read_receipts"] for copy in full_copies),
            "distinct_original_locations": len(locations),
        }
        if by_cluster:
            out["distinct_editions"] = len(keys_seen)
        return out

    all_keys, all_open, all_abstract = set(), set(), set()
    views = []
    for page in pages:
        by_source = defaultdict(lambda: (set(), set(), set()))
        for paper in page["candidates"]:
            aliases = _aliases(paper)
            if not aliases:
                continue
            key = edition_keys[aliases[0]]
            all_keys.add(key)
            rows = paper.get("records")
            if isinstance(rows, list) and rows:
                for row in rows:
                    seen, opened, abstracts = by_source[row["provider"]]
                    seen.add(key)
                    if row.get("marked_open_access") or row.get("open_jats_candidate") or row.get("fulltext_availability") in ("open_jats", "open_pdf"):
                        opened.add(key)
                        all_open.add(key)
                    if row.get("abstract_returned") or paper.get("abstract_returned"):
                        abstracts.add(key)
                        all_abstract.add(key)
            elif isinstance(paper.get("provider"), str):
                seen, opened, abstracts = by_source[paper["provider"]]
                seen.add(key)
                if paper.get("fulltext_availability") in ("open_jats", "open_pdf") or paper.get("fetchable_pmcids"):
                    opened.add(key)
                    all_open.add(key)
                if paper.get("abstract_returned") or paper.get("abstract"):
                    abstracts.add(key)
                    all_abstract.add(key)
        windows = [{**source, "scientific_access": access(*by_source[source["provider"]], by_cluster=False)}
                   for source in page["sources"]]
        views.append({
            "job_id": page["job_id"],
            "candidates_ref": page["artifact_ref"],
            "query": page["query"],
            "mode": page["source_mode"],
            "sources": windows,
            "merged_page_history": page.get("merged"),
            "original_job_ids_from_this_output": selected_from[page["artifact_ref"]],
        })
    return {
        "schema": "gx.publication-coverage/1",
        "windows": views,
        "originals": originals,
        "unique_publications": access(all_keys, all_open, all_abstract, by_cluster=True),
        "live_search_jobs": sum(p["source_mode"] == "live_search" for p in pages),
        "replay_jobs": sum(p["source_mode"] == "snapshot_replay" for p in pages),
        "interpretation": (
            "Window counts describe each edition strictly by its own canonical identifiers so reading a preprint "
            "never credits verified_full_text or located_full_text to its published journal edition. "
            "unique_publications clusters preprint and published editions via work_cluster_id / published_doi "
            "to prevent double-counting independent studies, while distinguishing verified full text, partial text, "
            "snapshot-only, and abstract-only coverage."
        ),
    }


def report(conn, run_id):
    candidates = conn.execute("""SELECT a.artifact_ref,a.job_id,a.sha256
        FROM artifacts a JOIN jobs j ON j.job_id=a.job_id AND j.run_id=a.run_id
        WHERE a.run_id=? AND a.kind='scholarly_candidates' AND a.origin='JOB_OUTPUT'
        AND a.published=1 AND j.status='SUCCEEDED' ORDER BY a.rowid""", (run_id,)).fetchall()
    if not candidates:
        return None
    assets = ArtifactService(conn)
    pages, gaps = [], []
    for ref, job, digest in candidates:
        try:
            doc = json.loads(assets.read_bytes(ref, expected_sha256=digest))
            if doc.get("schema") not in SCHOLARLY_CANDIDATE_SCHEMAS:
                raise ValueError("Unrecognized scholarly candidate schema")
            # Only parse the report's public projection. Other domain plugins can publish this file kind.
            page = {key: doc[key] for key in ("query", "sources", "candidates", "source_mode")}
            for source in page["sources"]:
                if not isinstance(source["provider"], str):
                    raise ValueError("Missing provider name")
            for paper in page["candidates"]:
                _aliases(paper)
                recs = paper.get("records")
                if recs is not None and any(not isinstance(row["provider"], str) for row in recs):
                    raise ValueError("Missing candidate provider")
                if recs is None and not isinstance(paper.get("provider"), str):
                    raise ValueError("Missing candidate provider")
            pages.append({**page, "merged": doc.get("merged"), "job_id": job, "artifact_ref": ref})
        except (OSError, GxError, ValueError, KeyError, TypeError, AttributeError) as error:
            gaps.append({"job_id": job, "artifact_ref": ref, "reason": str(error)})
    originals = []
    received = defaultdict(list)
    from gx_core.p0 import v62_sources
    for row in conn.execute("""SELECT root.thread_id, c.result_json
        FROM p0_roots root
        JOIN p0_root_calls c ON c.thread_id=root.thread_id
        JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        WHERE root.run_id=? AND json_extract(n.request_json,'$.tool')='gx_read_source'
        ORDER BY c.rowid""", (run_id,)):
        thread_id, raw_res = row
        try:
            res_doc = json.loads(raw_res or "{}")
        except Exception:
            continue
        if not isinstance(res_doc, dict):
            continue
        src_ref_top = res_doc.get("source_ref")
        for seg in v62_sources.source_read_segments(res_doc):
            src_ref = seg.get("source_ref") or src_ref_top
            rid = seg.get("receipt_id")
            seg_id = seg.get("segment_id")
            txt_sha = seg.get("text_sha256")
            if not (src_ref and rid and seg_id and txt_sha):
                continue
            hit = conn.execute(
                """SELECT r.source_id, r.segment_id
                   FROM source_reads r
                   JOIN sources s ON s.source_id=r.source_id AND s.namespace=?
                   WHERE r.receipt_id=? AND r.principal=? AND s.blob_artifact_ref=?
                     AND r.segment_id=? AND r.text_sha256=?""",
                (run_id, rid, thread_id, src_ref, seg_id, txt_sha),
            ).fetchone()
            if hit:
                received[hit[0]].append(hit[1])
    for source in conn.execute("""SELECT source_id,blob_artifact_ref,blob_sha256,provenance_json,text_coverage
        FROM sources WHERE namespace=? AND json_extract(provenance_json,'$.source_kind')='job_acquired'
        AND json_extract(provenance_json,'$.external_source.kind')='article'
        AND json_extract(provenance_json,'$.source_identity_status') IN ('matched_accession','snapshot_only') ORDER BY rowid""", (run_id,)):
        source_id, ref, digest, raw, text_coverage = source
        provenance = json.loads(raw)
        job = provenance["job_id"]
        try:
            receipt = manifest.read_manifest(conn, job)
            if receipt["admission"]["run_id"] != run_id or receipt["manifest_hash"] != provenance["completion_sha256"]:
                raise ValueError("Acquisition manifest differs from the registered original")
        except (GxError, ValueError) as error:
            gaps.append({"job_id": job, "artifact_ref": ref, "reason": str(error)})
            continue
        inputs = [p["artifact_ref"] for p in receipt["admission"]["inputs"]]
        segments = received[source_id]
        unique = sorted(set(segments))
        preprint_ver = None
        desc_ref = provenance.get("descriptor_ref")
        if isinstance(desc_ref, str) and desc_ref:
            try:
                ddoc = assets.read_json(desc_ref)
                for tag in (ddoc.get("acquisition") or ()):
                    if isinstance(tag, str) and tag.startswith("preprint_version:"):
                        preprint_ver = tag.split(":", 1)[1].strip()
                        break
            except Exception:
                pass
        originals.append({
            "accession": provenance["external_source"]["accession"],
            "sha256": digest,
            "job_id": job,
            "artifact_ref": ref,
            "input_candidates": inputs,
            "read_receipts": len(segments),
            "distinct_locations": len(unique),
            "segment_ids": unique,
            "text_coverage": text_coverage,
            "source_identity_status": provenance.get("source_identity_status"),
            **({"preprint_version": preprint_ver} if preprint_ver else {}),
        })
    result = summarize(pages, originals)
    result["unavailable"] = gaps
    return result
