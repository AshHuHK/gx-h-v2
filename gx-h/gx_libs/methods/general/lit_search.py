"""Zero-boilerplate open-world scholarly literature search over Clash proxy (OpenAlex, PubMed, arXiv, Semantic Scholar).

Pure stdlib Python (zero external deps, strictly routed via mandatory Clash HTTP proxy http://127.0.0.1:7890).
Outputs `papers.csv`, `papers.json`, and `summary.json` with ready-to-fetch `doi:...` / `arxiv:...` / `pdf_url` handles.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import time
from typing import Any
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

GX_METHOD_SPEC = {
    "id": "lit-search@1",
    "tier": "general",
    "description": "Open-world scholarly paper search across OpenAlex, PubMed, arXiv & Semantic Scholar (via Clash proxy) returning DOIs, citations, abstracts & OA PDF URLs.",
    "inputs": [],
    "outputs": [
        {"name": "papers.csv", "object_type": "table"},
        {"name": "papers.json", "object_type": "gx.lit_search/1"},
        {"name": "summary.json", "object_type": "gx.lit_summary/1"},
    ],
    "parameter_defaults": {
        "query": "",
        "sources": "openalex,pubmed,arxiv",
        "limit": 15,
        "year_from": 0,
    },
    "resources": {"cpu_threads": 1, "memory_mib": 512, "wall_seconds": 120},
    "method_card": {
        "family": "public_literature_search",
        "mechanism": "multi_source_scholarly_search_via_clash",
        "applicable_domain": {"inputs": ["literature", "paper", "arxiv", "pubmed", "doi", "citation", "openalex", "biorxiv"]},
    },
    "reusable": False,
}

CLASH_PROXY = "http://127.0.0.1:7890"


class _ClashProxyEnforcer(urllib.request.BaseHandler):
    """Enforce mandatory Clash proxy for all non-loopback HTTP/HTTPS requests & redirects (ignores NO_PROXY/env)."""

    handler_order = 550

    def __init__(self, proxy_url: str = CLASH_PROXY) -> None:
        parsed = urllib.parse.urlsplit(proxy_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"refusing non-local proxy: {proxy_url!r}")
        self._proxy_addr = parsed.netloc

    def _apply(self, req: urllib.request.Request) -> urllib.request.Request:
        parsed = urllib.parse.urlsplit(req.full_url)
        if (parsed.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
            req.add_unredirected_header("Host", parsed.netloc)
            req.set_proxy(self._proxy_addr, parsed.scheme)
        return req

    http_request = _apply
    https_request = _apply


def _http_get(url: str, timeout: float = 20.0) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _ClashProxyEnforcer(CLASH_PROXY))
    req = urllib.request.Request(url, headers={"User-Agent": "GX-v3.5-LitSearch/1.0 (mailto:research@local)"})
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _reconstruct_abstract(inv_idx: dict[str, list[int]] | None) -> str:
    if not isinstance(inv_idx, dict):
        return ""
    pos: list[tuple[int, str]] = []
    for word, idxs in inv_idx.items():
        for i in idxs or ():
            pos.append((int(i), str(word)))
    pos.sort()
    return " ".join(w for _, w in pos)[:600]


def _search_openalex(query: str, limit: int, year_from: int) -> list[dict[str, Any]]:
    params = {"search": query, "per-page": str(limit), "sort": "relevance_score:desc"}
    if year_from > 0:
        params["filter"] = f"from_publication_date:{year_from}-01-01"
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    doc = json.loads(_http_get(url).decode("utf-8", errors="replace"))
    out: list[dict[str, Any]] = []
    for w in doc.get("results") or ():
        doi = str(w.get("doi") or "").replace("https://doi.org/", "").strip()
        oa = w.get("open_access") or {}
        loc = w.get("primary_location") or {}
        pdf_url = str(loc.get("pdf_url") or oa.get("oa_url") or "").strip()
        authors = [a.get("author", {}).get("display_name", "") for a in (w.get("authorships") or ())[:5]]
        out.append({
            "source": "openalex",
            "title": str(w.get("title") or "").strip(),
            "year": w.get("publication_year") or "",
            "authors": "; ".join(a for a in authors if a),
            "doi": doi,
            "fetch_handle": f"doi:{doi}" if doi else pdf_url,
            "pdf_url": pdf_url,
            "citations": int(w.get("cited_by_count") or 0),
            "abstract": _reconstruct_abstract(w.get("abstract_inverted_index")),
        })
    return out


def _search_pubmed(query: str, limit: int, year_from: int) -> list[dict[str, Any]]:
    q = f"({query}) AND ({year_from}:3000[dp])" if year_from > 0 else query
    s_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?" + urllib.parse.urlencode({
        "db": "pubmed", "term": q, "retmax": str(limit), "retmode": "json", "sort": "relevance",
    })
    sdoc = json.loads(_http_get(s_url).decode("utf-8", errors="replace"))
    ids = (sdoc.get("esearchresult") or {}).get("idlist") or []
    if not ids:
        return []
    sum_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?" + urllib.parse.urlencode({
        "db": "pubmed", "id": ",".join(ids), "retmode": "json",
    })
    sumdoc = json.loads(_http_get(sum_url).decode("utf-8", errors="replace")).get("result") or {}
    out: list[dict[str, Any]] = []
    for pmid in ids:
        it = sumdoc.get(str(pmid))
        if not isinstance(it, dict):
            continue
        doi = ""
        for aid in it.get("articleids") or ():
            if isinstance(aid, dict) and aid.get("idtype") == "doi":
                doi = str(aid.get("value") or "").strip()
        pdate = str(it.get("pubdate") or "")
        yr = pdate[:4] if len(pdate) >= 4 and pdate[:4].isdigit() else ""
        authors = [str(a.get("name") or "") for a in (it.get("authors") or ())[:5] if isinstance(a, dict)]
        out.append({
            "source": "pubmed",
            "title": str(it.get("title") or "").strip().rstrip("."),
            "year": yr,
            "authors": "; ".join(a for a in authors if a),
            "doi": doi,
            "fetch_handle": f"doi:{doi}" if doi else f"pmid:{pmid}",
            "pdf_url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            "citations": "",
            "abstract": str(it.get("source") or ""),
        })
    return out


def _search_arxiv(query: str, limit: int, year_from: int) -> list[dict[str, Any]]:
    url = "http://export.arxiv.org/api/query?" + urllib.parse.urlencode({
        "search_query": f"all:{query}", "start": "0", "max_results": str(limit),
    })
    root = ET.fromstring(_http_get(url))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out: list[dict[str, Any]] = []
    for ent in root.findall("a:entry", ns):
        pub = (ent.findtext("a:published", "", ns) or "")[:4]
        if year_from > 0 and pub.isdigit() and int(pub) < year_from:
            continue
        aid_url = (ent.findtext("a:id", "", ns) or "").strip()
        aid = aid_url.rsplit("/abs/", 1)[-1] if "/abs/" in aid_url else aid_url
        authors = [a.findtext("a:name", "", ns) or "" for a in ent.findall("a:author", ns)[:5]]
        out.append({
            "source": "arxiv",
            "title": " ".join((ent.findtext("a:title", "", ns) or "").split()),
            "year": pub,
            "authors": "; ".join(a for a in authors if a),
            "doi": "",
            "fetch_handle": f"arxiv:{aid}",
            "pdf_url": f"https://arxiv.org/pdf/{aid}.pdf",
            "citations": "",
            "abstract": " ".join((ent.findtext("a:summary", "", ns) or "").split())[:600],
        })
    return out


def _search_s2(query: str, limit: int, year_from: int) -> list[dict[str, Any]]:
    params = {"query": query, "limit": str(limit), "fields": "title,year,authors,externalIds,citationCount,openAccessPdf,abstract"}
    if year_from > 0:
        params["year"] = f"{year_from}-"
    url = "https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(params)
    doc = json.loads(_http_get(url).decode("utf-8", errors="replace"))
    out: list[dict[str, Any]] = []
    for p in doc.get("data") or ():
        eids = p.get("externalIds") or {}
        doi = str(eids.get("DOI") or "").strip()
        ax = str(eids.get("ArXiv") or "").strip()
        pdf_url = str((p.get("openAccessPdf") or {}).get("url") or "").strip()
        authors = [str(a.get("name") or "") for a in (p.get("authors") or ())[:5]]
        out.append({
            "source": "s2",
            "title": str(p.get("title") or "").strip(),
            "year": p.get("year") or "",
            "authors": "; ".join(a for a in authors if a),
            "doi": doi,
            "fetch_handle": f"doi:{doi}" if doi else (f"arxiv:{ax}" if ax else pdf_url),
            "pdf_url": pdf_url,
            "citations": int(p.get("citationCount") or 0),
            "abstract": str(p.get("abstract") or "")[:600],
        })
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--query", required=True)
    ap.add_argument("--sources", default="openalex,pubmed,arxiv")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--year-from", type=int, default=0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    if not args.query.strip():
        raise ValueError("Provide a non-empty --query")
    args.out.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()

    dispatch = {"openalex": _search_openalex, "pubmed": _search_pubmed, "arxiv": _search_arxiv, "s2": _search_s2}
    req_srcs = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    if not req_srcs:
        raise ValueError("Provide at least one literature source (openalex, pubmed, arxiv, s2)")
    raw_items: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    succeeded_srcs: list[str] = []
    for src in req_srcs:
        if src not in dispatch:
            errors[src] = f"unsupported source {src!r} (supported: {', '.join(dispatch)})"
            continue
        try:
            raw_items.extend(dispatch[src](args.query.strip(), max(1, min(50, args.limit)), int(args.year_from)))
            succeeded_srcs.append(src)
        except Exception as exc:
            errors[src] = f"{type(exc).__name__}: {exc}"
    if not succeeded_srcs:
        raise RuntimeError(f"All requested literature sources failed: {errors}")
    srcs = succeeded_srcs

    # Deduplicate by normalized DOI or lowercase title
    dedup: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in raw_items:
        key = (f"doi:{it['doi'].lower()}" if it.get("doi") else f"t:{''.join(ch for ch in it.get('title','').lower() if ch.isalnum())[:80]}")
        if key in seen:
            continue
        seen.add(key)
        dedup.append(it)

    cols = ["source", "year", "citations", "title", "authors", "doi", "fetch_handle", "pdf_url", "abstract"]
    with (args.out / "papers.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(dedup)
    (args.out / "papers.json").write_text(json.dumps({"schema": "gx.lit_search/1", "query": args.query, "papers": dedup, "errors": errors}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    summary = {
        "schema": "gx.lit_summary/1", "method": "lit-search@1", "query": args.query, "sources": srcs, "errors": errors,
        "gx_metrics": {"n_papers": len(dedup), "n_with_doi": sum(1 for x in dedup if x.get("doi")), "n_with_pdf": sum(1 for x in dedup if x.get("pdf_url")), "elapsed_s": round(time.monotonic() - t0, 2)},
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
