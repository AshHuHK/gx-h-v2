"""Peripheral scholarly literature evidence aggregator (0 core LOC, excluded from boot snapshot).

Queries open scholarly APIs strictly via configured HTTP/HTTPS proxy (Clash `http://127.0.0.1:7890`; NEVER direct):
  - OpenAlex (`/works`)
  - Europe PMC (`/europepmc/webservices/rest/search`)
  - arXiv (`export.arxiv.org/api/query`)
  - Semantic Scholar (`/graph/v1/paper/search`)

Outputs `evidence.json` and `evidence.md` with metadata, abstracts, DOI / arXiv / PMCID / OA PDF URLs and
`gx_fetch_uri` handles so downstream `gx_fetch` + R15 `ref:page` provenance and retraction work out of the box.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Callable, Mapping

GX_METHOD_SPEC = {
    "id": "lit-evidence@1",
    "tier": "peripheral",  # Strictly excluded from boot ambient snapshot (zero tool anchoring!)
    "description": "Proxy-routed multi-source scholarly evidence search (OpenAlex, Europe PMC, arXiv, Semantic Scholar) with OA PDF & gx_fetch R15 provenance.",
    "inputs": [],
    "outputs": [
        {"name": "evidence.json", "object_type": "gx.lit_evidence/1"},
        {"name": "evidence.md", "object_type": "text/markdown"},
    ],
    "parameter_defaults": {
        "query": "",
        "sources": "openalex,europepmc,arxiv,s2",
        "limit": 8,
        "year_from": 0,
        "timeout_seconds": 15.0,
    },
    "resources": {"cpu_threads": 1, "memory_mib": 512, "wall_seconds": 120},
    "method_card": {
        "family": "literature_evidence",
        "mechanism": "multi_source_proxy_scholarly_search_and_oa_provenance",
        "applicable_domain": {"inputs": ["literature", "paper", "doi", "arxiv", "pubmed", "openalex", "europepmc", "citation", "evidence"]},
    },
    "reusable": False,
}


def _resolve_proxy_url() -> str:
    proxy = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or ""
    ).strip()
    if not proxy:
        raise RuntimeError("lit-evidence requires an explicit HTTP/HTTPS proxy (e.g., HTTP_PROXY=http://127.0.0.1:7890); direct internet access is disabled")
    return proxy


def proxy_http_get(url: str, *, timeout_seconds: float = 15.0, headers: Mapping[str, str] | None = None) -> bytes:
    """Strict proxy-only HTTP GET (never falls back to direct connection)."""
    proxy = _resolve_proxy_url()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    req_headers = {"User-Agent": "GX-LitEvidence/1.0 (mailto:research@local)"}
    if headers:
        req_headers.update({str(k): str(v) for k, v in headers.items()})
    req = urllib.request.Request(url, headers=req_headers)
    with opener.open(req, timeout=float(timeout_seconds)) as resp:
        return resp.read()


def _reconstruct_openalex_abstract(inv_idx: Mapping[str, Any] | None) -> str:
    if not isinstance(inv_idx, Mapping):
        return ""
    pos_words: list[tuple[int, str]] = []
    for word, positions in inv_idx.items():
        if isinstance(positions, list):
            for p in positions:
                if isinstance(p, int):
                    pos_words.append((p, str(word)))
    pos_words.sort(key=lambda x: x[0])
    return " ".join(w for _, w in pos_words)[:1200]


def _str_opt(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = re.sub(r"\s+", " ", val).strip()
    return s or None


def _norm_doi(raw: Any) -> str | None:
    s = _str_opt(raw)
    if not s:
        return None
    s = re.sub(r"^https?://(dx\.)?doi\.org/", "", s, flags=re.IGNORECASE).strip()
    return s or None


def _norm_record(rec: Mapping[str, Any]) -> dict[str, Any]:
    doi = _norm_doi(rec.get("doi"))
    arxiv_id = _str_opt(rec.get("arxiv_id"))
    pmcid = _str_opt(rec.get("pmcid"))
    pmid = _str_opt(rec.get("pmid"))
    pdf_url = _str_opt(rec.get("pdf_url"))
    url = _str_opt(rec.get("url"))
    title = _str_opt(rec.get("title")) or ""
    gx_fetch_uri = (
        f"arxiv:{arxiv_id}" if arxiv_id else (
            f"doi:{doi}" if doi else (pdf_url or url)
        )
    )
    raw_yr = rec.get("year")
    yr = int(raw_yr) if (isinstance(raw_yr, int) and not isinstance(raw_yr, bool)) or (isinstance(raw_yr, str) and raw_yr.isdigit()) else None
    raw_cb = rec.get("cited_by")
    cb = int(raw_cb) if isinstance(raw_cb, int) and not isinstance(raw_cb, bool) else None
    return {
        "source": _str_opt(rec.get("source")) or "unknown",
        "title": title,
        "authors": [a for a in (rec.get("authors") or ())[:6] if isinstance(a, str) and a.strip()],
        "year": yr,
        "venue": _str_opt(rec.get("venue")),
        "doi": doi,
        "arxiv_id": arxiv_id,
        "pmcid": pmcid,
        "pmid": pmid,
        "url": url,
        "pdf_url": pdf_url,
        "gx_fetch_uri": gx_fetch_uri,
        "cited_by": cb,
        "abstract": (_str_opt(rec.get("abstract")) or "")[:1200],
    }


def _validate_nonempty_records(source: str, raw_count: int, recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reject nonempty upstream collections whose elements are exclusively malformed (preserves legitimate empty [])."""
    valid = [r for r in recs if r.get("title") or r.get("doi") or r.get("arxiv_id")]
    if raw_count > 0 and not valid:
        raise ValueError(f"invalid {source} response: {raw_count} raw item(s) produced zero valid records")
    return valid


def query_openalex(query: str, *, limit: int, year_from: int, fetch: Callable[[str], bytes]) -> list[dict[str, Any]]:
    params = {"search": query, "per-page": str(max(1, min(limit, 25)))}
    if year_from > 0:
        params["filter"] = f"from_publication_date:{year_from}-01-01"
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    doc = json.loads(fetch(url).decode("utf-8"))
    if not isinstance(doc, Mapping) or not isinstance(doc.get("results"), list):
        raise ValueError("invalid OpenAlex response: missing results list")
    raw_items = doc["results"][:limit]
    out: list[dict[str, Any]] = []
    for w in raw_items:
        if not isinstance(w, Mapping):
            continue
        oa = w.get("open_access") or {}
        prim = w.get("primary_location") or {}
        src = (prim.get("source") or {}) if isinstance(prim, Mapping) else {}
        authors = [str((a.get("author") or {}).get("display_name") or "") for a in (w.get("authorships") or ())[:6] if isinstance(a, Mapping)]
        out.append(_norm_record({
            "source": "openalex",
            "title": w.get("title") or w.get("display_name"),
            "authors": [a for a in authors if a],
            "year": w.get("publication_year"),
            "venue": src.get("display_name"),
            "doi": w.get("doi"),
            "url": prim.get("landing_page_url") or w.get("id"),
            "pdf_url": prim.get("pdf_url") or oa.get("oa_url"),
            "cited_by": w.get("cited_by_count"),
            "abstract": _reconstruct_openalex_abstract(w.get("abstract_inverted_index")),
        }))
    return _validate_nonempty_records("OpenAlex", len(raw_items), out)


def query_europepmc(query: str, *, limit: int, year_from: int, fetch: Callable[[str], bytes]) -> list[dict[str, Any]]:
    q_eff = f"({query}) AND PUB_YEAR:[{year_from} TO 2100]" if year_from > 0 else query
    params = {"query": q_eff, "format": "json", "resultType": "core", "pageSize": str(max(1, min(limit, 25)))}
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + urllib.parse.urlencode(params)
    doc = json.loads(fetch(url).decode("utf-8"))
    rlist = doc.get("resultList") if isinstance(doc, Mapping) else None
    if not isinstance(rlist, Mapping) or not isinstance(rlist.get("result"), list):
        raise ValueError("invalid EuropePMC response: missing resultList.result list")
    raw_items = rlist["result"][:limit]
    out: list[dict[str, Any]] = []
    for r in raw_items:
        if not isinstance(r, Mapping):
            continue
        pmcid = r.get("pmcid")
        pdf_url = None
        for ft in ((r.get("fullTextUrlList") or {}).get("fullTextUrl") or ()):
            if isinstance(ft, Mapping) and str(ft.get("documentStyle") or "").lower() == "pdf" and ft.get("url"):
                pdf_url = str(ft["url"])
                break
        if not pdf_url and pmcid:
            pdf_url = f"https://europepmc.org/articles/{pmcid}?pdf=render"
        alist = [str(a.get("fullName") or "") for a in ((r.get("authorList") or {}).get("author") or ())[:6] if isinstance(a, Mapping)]
        out.append(_norm_record({
            "source": "europepmc",
            "title": r.get("title"),
            "authors": [a for a in alist if a],
            "year": r.get("pubYear"),
            "venue": r.get("journalTitle"),
            "doi": r.get("doi"),
            "pmcid": pmcid,
            "pmid": r.get("pmid"),
            "url": f"https://europepmc.org/article/MED/{r['pmid']}" if r.get("pmid") else None,
            "pdf_url": pdf_url,
            "cited_by": r.get("citedByCount"),
            "abstract": r.get("abstractText") or "",
        }))
    return _validate_nonempty_records("EuropePMC", len(raw_items), out)


def query_arxiv(query: str, *, limit: int, year_from: int, fetch: Callable[[str], bytes]) -> list[dict[str, Any]]:
    params = {"search_query": f"all:{query}", "start": "0", "max_results": str(max(1, min(limit, 25)))}
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(params)
    root = ET.fromstring(fetch(url))
    ns = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError(f"invalid arXiv response root tag: {root.tag}")
    entries = root.findall("a:entry", ns)
    if len(entries) == 1 and "/api/errors#" in (entries[0].findtext("a:id", default="", namespaces=ns) or ""):
        raise ValueError(f"arXiv API error: {(entries[0].findtext('a:summary', default='', namespaces=ns) or '').strip()[:120]}")
    raw_items = entries[:limit]
    out: list[dict[str, Any]] = []
    skipped_year = 0
    for ent in raw_items:
        raw_id = (ent.findtext("a:id", default="", namespaces=ns) or "").strip()
        m_aid = re.search(r"/abs/([^/\s]+)$", raw_id)
        aid = m_aid.group(1) if m_aid else None
        pub = (ent.findtext("a:published", default="", namespaces=ns) or "").strip()
        yr = int(pub[:4]) if len(pub) >= 4 and pub[:4].isdigit() else None
        if year_from > 0 and yr is not None and yr < year_from:
            skipped_year += 1
            continue
        authors = [(a.findtext("a:name", default="", namespaces=ns) or "").strip() for a in ent.findall("a:author", ns)[:6]]
        doi = (ent.findtext("x:doi", default="", namespaces=ns) or "").strip() or None
        out.append(_norm_record({
            "source": "arxiv",
            "title": ent.findtext("a:title", default="", namespaces=ns),
            "authors": [a for a in authors if a],
            "year": yr,
            "venue": "arXiv",
            "doi": doi,
            "arxiv_id": aid,
            "url": raw_id or None,
            "pdf_url": f"https://arxiv.org/pdf/{aid}.pdf" if aid else None,
            "abstract": ent.findtext("a:summary", default="", namespaces=ns),
        }))
    return _validate_nonempty_records("arXiv", len(raw_items) - skipped_year, out)


def query_semantic_scholar(query: str, *, limit: int, year_from: int, fetch: Callable[[str], bytes]) -> list[dict[str, Any]]:
    params = {
        "query": query,
        "limit": str(max(1, min(limit, 25))),
        "fields": "title,authors,year,venue,externalIds,openAccessPdf,url,citationCount,abstract",
    }
    if year_from > 0:
        params["year"] = f"{year_from}-"
    url = "https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(params)
    doc = json.loads(fetch(url).decode("utf-8"))
    if not isinstance(doc, Mapping) or not isinstance(doc.get("data"), list):
        raise ValueError("invalid Semantic Scholar response: missing data list")
    raw_items = doc["data"][:limit]
    out: list[dict[str, Any]] = []
    for p in raw_items:
        if not isinstance(p, Mapping):
            continue
        ext = p.get("externalIds") or {}
        oa = p.get("openAccessPdf") or {}
        authors = [str(a.get("name") or "") for a in (p.get("authors") or ())[:6] if isinstance(a, Mapping)]
        out.append(_norm_record({
            "source": "s2",
            "title": p.get("title"),
            "authors": [a for a in authors if a],
            "year": p.get("year"),
            "venue": p.get("venue"),
            "doi": ext.get("DOI"),
            "arxiv_id": ext.get("ArXiv"),
            "pmcid": ext.get("PMCID"),
            "pmid": ext.get("PubMed"),
            "url": p.get("url"),
            "pdf_url": oa.get("url") if isinstance(oa, Mapping) else None,
            "cited_by": p.get("citationCount"),
            "abstract": p.get("abstract") or "",
        }))
    return _validate_nonempty_records("SemanticScholar", len(raw_items), out)


_SOURCE_FN = {
    "openalex": query_openalex,
    "europepmc": query_europepmc,
    "arxiv": query_arxiv,
    "s2": query_semantic_scholar,
}


def search_literature(
    query: str, *, sources: tuple[str, ...] = ("openalex", "europepmc", "arxiv", "s2"),
    limit: int = 8, year_from: int = 0, timeout_seconds: float = 15.0,
    fetch_fn: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    q = str(query or "").strip()
    if not q:
        raise ValueError("query must be non-empty")
    fetcher = fetch_fn or (lambda u: proxy_http_get(u, timeout_seconds=timeout_seconds))
    if fetch_fn is None:
        _resolve_proxy_url()
    t0 = time.monotonic()
    raw_records: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    used_sources: list[str] = []
    succeeded_sources: list[str] = []
    for src in sources:
        sk = src.strip().lower()
        fn = _SOURCE_FN.get(sk)
        if fn is None:
            errors[sk] = "unknown_source"
            continue
        used_sources.append(sk)
        try:
            raw_records.extend(fn(q, limit=limit, year_from=year_from, fetch=fetcher))
            succeeded_sources.append(sk)
        except Exception as exc:
            errors[sk] = f"{type(exc).__name__}: {str(exc)[:160]}"
    if not succeeded_sources:
        raise RuntimeError(f"all literature sources failed ({', '.join(used_sources or list(sources))}): {errors}")

    # Deduplicate by normalized DOI -> arXiv ID -> normalized title, preserving richest provenance!
    merged: dict[str, dict[str, Any]] = {}
    for rec in raw_records:
        key = (
            f"doi:{rec['doi'].lower()}" if rec.get("doi") else (
                f"arxiv:{rec['arxiv_id'].lower()}" if rec.get("arxiv_id") else (
                    "title:" + re.sub(r"[^a-z0-9]+", "", rec["title"].lower())[:96]
                )
            )
        )
        if not key or key == "title:":
            continue
        if key not in merged:
            merged[key] = {**rec, "sources": [rec["source"]]}
        else:
            cur = merged[key]
            if rec["source"] not in cur["sources"]:
                cur["sources"].append(rec["source"])
            for fld in ("doi", "arxiv_id", "pmcid", "pmid", "pdf_url", "url", "venue", "year", "gx_fetch_uri"):
                if not cur.get(fld) and rec.get(fld):
                    cur[fld] = rec[fld]
            if len(str(rec.get("abstract") or "")) > len(str(cur.get("abstract") or "")):
                cur["abstract"] = rec["abstract"]
            if (rec.get("cited_by") or -1) > (cur.get("cited_by") or -1):
                cur["cited_by"] = rec["cited_by"]

    papers = sorted(
        merged.values(),
        key=lambda r: (1 if r.get("pdf_url") else 0, len(r.get("sources") or ()), r.get("cited_by") or 0, r.get("year") or 0),
        reverse=True,
    )[: max(1, limit * 2)]
    return {
        "schema": "gx.lit_evidence/1",
        "query": q,
        "sources_requested": used_sources,
        "source_errors": errors,
        "n_papers": len(papers),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "papers": papers,
    }


def render_markdown(bundle: Mapping[str, Any]) -> str:
    lines = [
        f"# Literature Evidence Bundle: `{bundle['query']}`",
        f"- **Papers**: {bundle['n_papers']} | **Sources**: {', '.join(bundle['sources_requested'])} | **Elapsed**: {bundle['elapsed_seconds']}s",
    ]
    if bundle.get("source_errors"):
        lines.append(f"- **Source Warnings**: `{json.dumps(bundle['source_errors'], ensure_ascii=False)}`")
    lines.append("")
    for idx, p in enumerate(bundle.get("papers") or (), 1):
        id_bits = [b for b in (
            f"DOI:{p['doi']}" if p.get("doi") else None,
            f"arXiv:{p['arxiv_id']}" if p.get("arxiv_id") else None,
            f"PMCID:{p['pmcid']}" if p.get("pmcid") else None,
        ) if b]
        lines.append(f"## {idx}. {p['title']} ({p.get('year') or '?'})")
        lines.append(f"- **Provenance**: {', '.join(id_bits) or 'URL-only'} | **Sources**: `{','.join(p.get('sources') or ())}` | **gx_fetch**: `{p.get('gx_fetch_uri') or ''}`")
        if p.get("pdf_url"):
            lines.append(f"- **OA PDF**: {p['pdf_url']}")
        if p.get("abstract"):
            lines.append(f"- **Abstract**: {p['abstract'][:500]}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--query", required=True)
    ap.add_argument("--sources", default="openalex,europepmc,arxiv,s2")
    ap.add_argument("--limit", type=int, default=8)
    ap.add_argument("--year-from", type=int, default=0)
    ap.add_argument("--timeout-seconds", type=float, default=15.0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)

    srcs = tuple(s.strip() for s in str(args.sources).split(",") if s.strip())
    bundle = search_literature(args.query, sources=srcs, limit=int(args.limit), year_from=int(args.year_from), timeout_seconds=float(args.timeout_seconds))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "evidence.json").write_text(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (args.out / "evidence.md").write_text(render_markdown(bundle), encoding="utf-8")
    print(json.dumps({"n_papers": bundle["n_papers"], "source_errors": bundle["source_errors"], "out": str(args.out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
