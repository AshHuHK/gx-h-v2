"""Upgraded official arXiv Atom API search (pagination, category, date window, sort, offline replay) and versioned PDF fetch (v2).

ALL network calls traverse the mandatory Clash proxy at 127.0.0.1:7890 (fail-closed, zero direct fallback).
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET

CANDIDATES_SCHEMA = "gx.scholarly-candidates/2"
SNAPSHOT_SCHEMA = "gx.scholarly-page-snapshot/3"
API = "https://export.arxiv.org/api/query"
ARCHIVE = "https://arxiv.org"
CLASH_HOST = "127.0.0.1"
CLASH_PORT = 7890
CLASH_PROXY_URL = "http://127.0.0.1:7890"
ATOM = "{http://www.w3.org/2005/Atom}"
TOTAL = "{http://a9.com/-/spec/opensearch/1.1/}totalResults"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"
BASE_ID = r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.\-]*/[0-9]{7})"
VERSIONED = re.compile(BASE_ID + r"v[1-9][0-9]*", re.I)
ANY_ID = re.compile(BASE_ID + r"(?:v[1-9][0-9]*)?", re.I)
MAX_BYTES = 32 * 1024 * 1024


class ProxyUnavailable(ConnectionError):
    """Fail-closed when mandatory Clash proxy 127.0.0.1:7890 is unavailable."""


class UpstreamUnavailable(ValueError):
    """arXiv returned a failure rather than a catalogue result."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def retrieve(url: str, *, timeout: float = 30.0) -> bytes:
    proxy = (os.getenv("https_proxy") or os.getenv("HTTPS_PROXY") or "").strip()
    if proxy != CLASH_PROXY_URL:
        raise ProxyUnavailable(f"Mandatory Clash proxy {CLASH_PROXY_URL} is required (got {proxy!r}); direct fallback is forbidden")
    target = urlsplit(url)
    if target.scheme != "https" or target.netloc not in ("export.arxiv.org", "arxiv.org") or target.username or target.password:
        raise ValueError("Select an official arXiv HTTPS URL")
    conn = http.client.HTTPSConnection(CLASH_HOST, CLASH_PORT, timeout=timeout)
    conn.set_tunnel(target.hostname, 443)
    try:
        conn.request(
            "GET",
            target.path + ("?" + target.query if target.query else ""),
            headers={"User-Agent": "GX-H-arXiv/2", "Accept-Encoding": "identity"},
        )
        response = conn.getresponse()
        if response.status in (301, 302, 303, 307, 308):
            loc = response.getheader("Location") or ""
            response.read(4096)
            if loc.startswith("/"):
                loc = f"https://{target.hostname}{loc}"
            conn.close()
            return retrieve(loc, timeout=timeout)
        if response.status != 200:
            raise UpstreamUnavailable(f"{target.hostname} returned HTTP {response.status}")
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise UpstreamUnavailable("The returned document exceeds 32 MiB")
        return raw
    except ConnectionRefusedError as exc:
        raise ProxyUnavailable("Clash refused 127.0.0.1:7890") from exc
    except (OSError, http.client.HTTPException) as exc:
        if "Connection refused" in str(exc) or "Tunnel connection failed" in str(exc):
            raise ProxyUnavailable(f"Clash tunnel failed: {exc}") from exc
        raise UpstreamUnavailable(f"arXiv transport via Clash failed: {type(exc).__name__}") from exc
    finally:
        conn.close()


def query_text(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 600:
        raise ValueError("Supply an arXiv query between 1 and 600 characters")
    return " ".join(value.split())


def build_search_query(query: str, categories: str = "", date_from: str = "", date_to: str = "") -> str:
    q = query.strip()
    if not any(tok in q for tok in ("ti:", "au:", "abs:", "cat:", "all:", "co:", "jr:", "rn:", "id:")):
        terms = [t for t in re.split(r"\s+", q) if t]
        base = " AND ".join(f"all:{t}" for t in terms[:12]) if len(terms) > 1 else f"all:{q}"
    else:
        base = q
    parts = [f"({base})"]
    if categories and categories.strip():
        cats = [c.strip() for c in categories.split(",") if c.strip()]
        if cats:
            parts.append("(" + " OR ".join(f"cat:{c}" for c in cats) + ")")
    if (date_from and date_from.strip()) or (date_to and date_to.strip()):
        df = re.sub(r"[^0-9]", "", (date_from or "19910101").strip()).ljust(8, "0")[:8] + "0000"
        dt = re.sub(r"[^0-9]", "", (date_to or "20991231").strip()).ljust(8, "9")[:8] + "2359"
        parts.append(f"submittedDate:[{df} TO {dt}]")
    return " AND ".join(parts)


def search_url(query: str, *, categories: str = "", date_from: str = "", date_to: str = "",
               sort_by: str = "relevance", sort_order: str = "descending", start: int = 0, max_results: int = 10) -> str:
    return API + "?" + urlencode({
        "search_query": build_search_query(query, categories, date_from, date_to),
        "start": max(0, int(start)),
        "max_results": max(1, min(25, int(max_results))),
        "sortBy": sort_by,
        "sortOrder": sort_order,
    })


def parse_feed(raw: bytes, *, snapshot_sha: str) -> tuple[list[dict], int]:
    root = ET.fromstring(raw)
    if root.tag != ATOM + "feed":
        raise ValueError("Missing Atom feed")
    total = int(root.findtext(TOTAL) or "0")
    if total < 0:
        raise ValueError("Negative hit count")
    records = []
    for entry in root.findall(ATOM + "entry"):
        address = urlsplit((entry.findtext(ATOM + "id") or "").strip())
        identifier = address.path.removeprefix("/abs/")
        if address.hostname not in ("arxiv.org", "export.arxiv.org") or not address.path.startswith("/abs/") or not ANY_ID.fullmatch(identifier):
            continue
        def field(tag):
            return " ".join((entry.findtext(ATOM + tag) or "").split()) or None
        pdf = ARCHIVE + "/pdf/" + identifier
        has_pdf = any(
            link.get("type") == "application/pdf"
            and (link.get("href") or "").removesuffix(".pdf") in (pdf, pdf.replace("https:", "http:", 1))
            for link in entry.findall(ATOM + "link")
        )
        m_ver = re.search(r"(v[1-9][0-9]*)$", identifier, re.I)
        version = m_ver.group(1).lower() if m_ver else None
        pub_doi = (entry.findtext(ARXIV_NS + "doi") or "").strip().casefold() or None
        cats = [c.get("term") for c in entry.findall(ATOM + "category") if c.get("term")]
        base_id = re.sub(r"v[1-9][0-9]*$", "", identifier, flags=re.I)
        anchors = sorted(filter(None, [f"arxiv_base:{base_id.casefold()}", f"doi:{pub_doi}" if pub_doi else None]))
        wc_id = "wc_" + sha256("|".join(anchors).encode("utf-8")).hexdigest()[:16]
        cids = {"arxiv_id": identifier, **({"published_doi": pub_doi} if pub_doi else {})}
        summary = field("summary")
        avail = "open_pdf" if (has_pdf and version) else ("abstract_only" if summary else "metadata_only")
        records.append({
            "provider": "arxiv",
            "providers": ["arxiv"],
            "record_key": f"arxiv:{identifier}",
            "arxiv_id": identifier,
            "title": field("title"),
            "journal": "arXiv" + (f" ({cats[0]})" if cats else ""),
            "categories": cats,
            "authors": [a.text.strip() for a in entry.findall(ATOM + "author/" + ATOM + "name") if a.text],
            "publication_date": (field("published") or "")[:10] or None,
            "updated": field("updated"),
            "version": version,
            "canonical_ids": cids,
            "identifiers": {"arxiv_id": [identifier], "doi": [pub_doi] if pub_doi else [], "pmcid": [], "pmid": []},
            "fetchable_pmcids": [],
            "article_type": "preprint",
            "peer_review_status": "preprint_unreviewed",
            "work_cluster_id": wc_id,
            "fulltext_availability": avail,
            "abs_url": ARCHIVE + "/abs/" + identifier,
            "pdf_url": pdf if (has_pdf and version) else None,
            "abstract": summary[:1200] if summary else None,
            "abstract_returned": bool(summary),
            "source_snapshot_ref": f"sha256:{snapshot_sha}",
            "next_action": {
                "capability": "arxiv-fetch@2",
                "parameters": {"arxiv_id": identifier},
                "unified_alternative": {"capability": "literature-original@5", "parameters": {"identifier": f"arXiv:{identifier}"}},
            },
            "records": [{"provider": "arxiv", "rank": len(records) + 1, "identifiers": {"arxiv_id": identifier}}],
        })
    return records, total


def discover(
    *,
    query: str = "",
    action: str = "first",
    snapshot: dict | None = None,
    categories: str = "",
    date_from: str = "",
    date_to: str = "",
    sort_by: str = "relevance",
    sort_order: str = "descending",
    start: int = 0,
    max_results: int = 10,
    download=retrieve,
) -> tuple[dict, dict]:
    if action == "first":
        q = query_text(query)
        opts = {
            "categories": categories.strip(),
            "date_from": date_from.strip(),
            "date_to": date_to.strip(),
            "sort_by": sort_by,
            "sort_order": sort_order,
            "max_results": max(1, min(25, int(max_results))),
        }
        offset = max(0, int(start))
        page = 1
        url = search_url(q, start=offset, **opts)
        call = {"provider": "arxiv", "page": page, "offset": offset, "url": url, "retrieved_at": utc_now()}
        try:
            raw = download(url)
        except UpstreamUnavailable as exc:
            call["error"] = str(exc)
        else:
            call.update(raw_b64=base64.b64encode(raw).decode("ascii"), sha256=sha256(raw).hexdigest())
    else:
        if action not in ("next", "replay") or not isinstance(snapshot, dict) or snapshot.get("schema") != SNAPSHOT_SCHEMA:
            raise ValueError(f"action={action!r} requires a {SNAPSHOT_SCHEMA} search-snapshot.json from arxiv-search@2")
        q = query_text(snapshot.get("query", ""))
        opts = dict(snapshot.get("options") or {})
        prev = snapshot["calls"][0]
        if action == "replay":
            call = dict(prev)
            offset = int(call.get("offset", 0))
        else:
            if prev.get("next_cursor") is None:
                raise ValueError("Previous arXiv search page has no next offset; revise the query")
            offset = int(prev["next_cursor"])
            page = int(prev.get("page", 1)) + 1
            url = search_url(q, start=offset, **opts)
            call = {"provider": "arxiv", "page": page, "offset": offset, "url": url, "retrieved_at": utc_now()}
            try:
                raw = download(url)
            except UpstreamUnavailable as exc:
                call["error"] = str(exc)
            else:
                call.update(raw_b64=base64.b64encode(raw).decode("ascii"), sha256=sha256(raw).hexdigest())

    rows, total = [], None
    if "raw_b64" in call:
        raw = base64.b64decode(call["raw_b64"], validate=True)
        if sha256(raw).hexdigest() != call.get("sha256"):
            raise ValueError("arXiv snapshot SHA-256 mismatch")
        try:
            rows, total = parse_feed(raw, snapshot_sha=call["sha256"])
        except (ValueError, ET.ParseError) as exc:
            call["error"] = f"Invalid arXiv Atom response: {exc}"
    elif not call.get("error"):
        raise ValueError("Missing frozen arXiv outcome")

    seen_through = offset + len(rows)
    status = "unavailable" if call.get("error") else ("hits" if rows else "empty")
    if status == "unavailable":
        coverage, has_more, next_cursor = "unknown", None, None
    elif (total == 0 and not rows) or (total is not None and seen_through >= total):
        coverage, has_more, next_cursor = "exhausted", False, None
    elif rows:
        coverage, has_more, next_cursor = "partial", True, str(seen_through)
    else:
        coverage, has_more, next_cursor = "continuation_unknown", None, None

    call.update(seen_through=seen_through, coverage=coverage, next_cursor=next_cursor)
    info = {k: v for k, v in call.items() if k != "raw_b64"}
    info.update(status=status, provider_hits=total, returned=len(rows), has_more=has_more, offset_before=offset)
    work_clusters = {}
    for r in rows:
        work_clusters.setdefault(r["work_cluster_id"], []).append(r["record_key"])
    return (
        {
            "schema": CANDIDATES_SCHEMA,
            "provider": "arxiv",
            "providers_requested": ["arxiv"],
            "query": q,
            "options": opts,
            "source_mode": "snapshot_replay" if action == "replay" else "live_search",
            "returned_before_dedup": len(rows),
            "unique_count": len(rows),
            "distinct_work_clusters": len(work_clusters),
            "work_clusters": work_clusters,
            "sources": [info],
            "candidates": rows,
        },
        {
            "schema": SNAPSHOT_SCHEMA,
            "query": q,
            "providers_requested": ["arxiv"],
            "options": opts,
            "calls": [call],
        },
    )


def fetch_pdf(arxiv_id: str, *, candidates_doc: dict | None = None, download=retrieve) -> tuple[bytes, dict]:
    cleaned = arxiv_id.strip().removeprefix("arXiv:").removeprefix("arxiv:").removesuffix(".pdf")
    if not VERSIONED.fullmatch(cleaned):
        raise ValueError("Supply a versioned arXiv accession including vN (e.g. 2401.12345v2)")
    abs_url = f"{ARCHIVE}/abs/{cleaned}"
    pdf_url = f"{ARCHIVE}/pdf/{cleaned}"
    if candidates_doc is not None:
        if candidates_doc.get("schema") != CANDIDATES_SCHEMA:
            raise ValueError(f"Expected {CANDIDATES_SCHEMA} candidates.json")
        matched = next(
            (r for r in candidates_doc.get("candidates", ()) if (r.get("canonical_ids") or {}).get("arxiv_id") == cleaned),
            None,
        )
        if not matched:
            raise ValueError(f"{cleaned} is not listed in this candidates.json")
    raw = download(pdf_url)
    if not raw.lstrip().startswith(b"%PDF-"):
        raise ValueError("The versioned arXiv endpoint did not return a PDF")
    digest = sha256(raw).hexdigest()
    descriptor = {
        "source": f"arXiv:{cleaned}",
        "sha256": digest,
        "data": f"{pdf_url}#sha256={digest}",
        "publication": abs_url,
        "acquisition": [
            "fulltext_status:FULL_TEXT_PDF",
            "article_type:preprint",
            "peer_review_status:preprint_unreviewed",
        ],
        "applicability": "Versioned arXiv preprint PDF (unreviewed). Embedded text may miss figures, tables, or reading order.",
        "external_source": {
            "kind": "article",
            "accession": cleaned,
            "url": pdf_url,
            "version": "sha256:" + digest,
            "retrieved_at": utc_now(),
        },
    }
    return raw, descriptor


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("op", choices=("search", "fetch"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--candidates", type=Path)
    parser.add_argument("--query", default="")
    parser.add_argument("--action", default="first", choices=("first", "next", "replay"))
    parser.add_argument("--categories", default="")
    parser.add_argument("--date-from", default="")
    parser.add_argument("--date-to", default="")
    parser.add_argument("--sort-by", default="relevance")
    parser.add_argument("--sort-order", default="descending")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--max-results", type=int, default=10)
    parser.add_argument("--arxiv-id", default="")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    if args.op == "search":
        snap_in = json.loads(args.snapshot.read_bytes()) if args.snapshot else None
        cands, snap = discover(
            query=args.query,
            action=args.action,
            snapshot=snap_in,
            categories=args.categories,
            date_from=args.date_from,
            date_to=args.date_to,
            sort_by=args.sort_by,
            sort_order=args.sort_order,
            start=args.start,
            max_results=args.max_results,
        )
        (args.out / "candidates.json").write_text(json.dumps(cands, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (args.out / "search-snapshot.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        cands_in = json.loads(args.candidates.read_bytes()) if args.candidates else None
        raw, desc = fetch_pdf(args.arxiv_id, candidates_doc=cands_in)
        (args.out / "article.pdf").write_bytes(raw)
        (args.out / "acquisition.json").write_text(json.dumps(desc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
