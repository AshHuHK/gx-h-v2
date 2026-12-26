"""Unified public scholarly discovery, deterministic replay, and multi-source acquisition (v5).

Supports:
- Nature Portfolio (strict curated versioned ISSN allowlist via Europe PMC; NEVER trusts 10.1038/ prefix)
- bioRxiv & medRxiv (Europe PMC SRC:PPR + api.biorxiv.org, supporting both 10.1101/ and 10.64898/ DOIs)
- arXiv (official Atom API with pagination, category/date/sort filtering, and versioned vN locking)
- Europe PMC & Crossref (cursor-paginated bibliographic search)

Security & scientific integrity invariants:
- ALL outbound HTTPS calls traverse the explicit Clash CONNECT proxy at 127.0.0.1:7890.
  Missing/misconfigured proxy env or refused proxy connection raises ProxyUnavailable (fail-closed, zero direct fallback).
- Preprints are explicitly labeled article_type='preprint', peer_review_status='preprint_unreviewed'.
- Preprints and their published journal editions are retained as distinct candidate records with separate
  provenance while sharing a single work_cluster_id so independent evidence counts never double-count.
- Nature News/Editorial/Commentary articles are separated from primary_research.
- Paywalled articles NEVER bypass paywalls; acquisition honestly emits ABSTRACT_ONLY / METADATA_ONLY markdown record.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
from hashlib import sha256
import html
import http.client
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

CANDIDATES_SCHEMA = "gx.scholarly-candidates/2"
SNAPSHOT_SCHEMA = "gx.scholarly-page-snapshot/3"
CLASH_HOST = "127.0.0.1"
CLASH_PORT = 7890
CLASH_PROXY_URL = "http://127.0.0.1:7890"
MAX_DOC_BYTES = 32 * 1024 * 1024
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 25
MAX_QUERY_LEN = 600

EPMC_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
CROSSREF_BASE = "https://api.crossref.org/works"
BIORXIV_API_BASE = "https://api.biorxiv.org/details"
ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_ARCHIVE = "https://arxiv.org"

ATOM_NS = "{http://www.w3.org/2005/Atom}"
OPENSEARCH_TOTAL = "{http://a9.com/-/spec/opensearch/1.1/}totalResults"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"

ARXIV_BASE_RE = r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.\-]*/[0-9]{7})"
ARXIV_VERSIONED_RE = re.compile(ARXIV_BASE_RE + r"v[1-9][0-9]*", re.I)
ARXIV_ANY_RE = re.compile(ARXIV_BASE_RE + r"(?:v[1-9][0-9]*)?", re.I)
PMCID_RE = re.compile(r"PMC[1-9][0-9]{0,11}", re.I)
DOI_RE = re.compile(r"10\.[0-9]{4,9}/[-._;()/:A-Za-z0-9]+")
BIORXIV_PREFIX_RE = re.compile(r"^10\.(?:1101|64898)/", re.I)

ALLOWED_HOSTS = frozenset({
    "www.ebi.ac.uk",
    "api.crossref.org",
    "api.biorxiv.org",
    "export.arxiv.org",
    "arxiv.org",
    "www.biorxiv.org",
    "www.medrxiv.org",
})

SUPPORTED_PROVIDERS = ("nature_portfolio", "biorxiv", "medrxiv", "arxiv", "europepmc", "crossref")
DEFAULT_PROVIDERS = ("europepmc", "crossref", "nature_portfolio", "biorxiv", "arxiv")

# Curated, versioned Nature Portfolio ISSN allowlist (print + electronic ISSNs).
# Deliberately excludes non-Nature-Portfolio Springer/10.1038 journals (e.g., Scientific Reports 2045-2322,
# British Dental Journal 0007-0610, Lab Investigation, etc.). NEVER infer membership from 10.1038/ DOI prefix.
NATURE_PORTFOLIO_LIST_VERSION = "2026.1"
NATURE_PORTFOLIO_ISSNS: dict[str, str] = {
    # Flagship & research journals
    "0028-0836": "Nature",
    "1476-4687": "Nature",
    "1087-0156": "Nature Biotechnology",
    "1546-1696": "Nature Biotechnology",
    "1548-7091": "Nature Methods",
    "1548-7105": "Nature Methods",
    "2041-1723": "Nature Communications",
    "1078-8956": "Nature Medicine",
    "1546-170X": "Nature Medicine",
    "1552-4450": "Nature Chemical Biology",
    "1552-4469": "Nature Chemical Biology",
    "1545-9993": "Nature Structural & Molecular Biology",
    "1545-9985": "Nature Structural & Molecular Biology",
    "2522-5839": "Nature Machine Intelligence",
    "2662-8457": "Nature Computational Science",
    "1061-4036": "Nature Genetics",
    "1546-1718": "Nature Genetics",
    "1465-7392": "Nature Cell Biology",
    "1476-4679": "Nature Cell Biology",
    "1529-2908": "Nature Immunology",
    "1529-2916": "Nature Immunology",
    "1097-6256": "Nature Neuroscience",
    "1546-1726": "Nature Neuroscience",
    "1755-4330": "Nature Chemistry",
    "1755-4349": "Nature Chemistry",
    "1476-1122": "Nature Materials",
    "1476-4660": "Nature Materials",
    "2157-846X": "Nature Biomedical Engineering",
    "2520-1158": "Nature Catalysis",
    "2522-5812": "Nature Metabolism",
    "2662-1347": "Nature Cancer",
    "2662-8465": "Nature Aging",
    "2058-5276": "Nature Microbiology",
    "2055-0278": "Nature Plants",
    "2397-334X": "Nature Ecology & Evolution",
    "2397-3374": "Nature Human Behaviour",
    "2398-9629": "Nature Sustainability",
    "2058-7546": "Nature Energy",
    "1748-3387": "Nature Nanotechnology",
    "1748-3395": "Nature Nanotechnology",
    "1749-4885": "Nature Photonics",
    "1749-4893": "Nature Photonics",
    "1745-2473": "Nature Physics",
    "1745-2481": "Nature Physics",
    "1752-0894": "Nature Geoscience",
    "1752-0908": "Nature Geoscience",
    "1758-678X": "Nature Climate Change",
    "1758-6798": "Nature Climate Change",
    "2520-1131": "Nature Electronics",
    "2731-0582": "Nature Synthesis",
    "2948-1198": "Nature Chemical Engineering",
    # Protocols & Reviews
    "1754-2189": "Nature Protocols",
    "1750-2799": "Nature Protocols",
    "1474-1776": "Nature Reviews Drug Discovery",
    "1474-1784": "Nature Reviews Drug Discovery",
    "1471-0072": "Nature Reviews Molecular Cell Biology",
    "1471-0080": "Nature Reviews Molecular Cell Biology",
    "1471-0056": "Nature Reviews Genetics",
    "1471-0064": "Nature Reviews Genetics",
    "1474-1733": "Nature Reviews Immunology",
    "1474-1741": "Nature Reviews Immunology",
    "1474-175X": "Nature Reviews Cancer",
    "1474-1768": "Nature Reviews Cancer",
    "1740-1526": "Nature Reviews Microbiology",
    "1740-1534": "Nature Reviews Microbiology",
    "2662-8449": "Nature Reviews Methods Primers",
    # Communications, npj & Scientific Data (Nature Portfolio OA research journals)
    "2399-3642": "Communications Biology",
    "2399-3669": "Communications Chemistry",
    "2730-664X": "Communications Medicine",
    "2056-7189": "npj Systems Biology and Applications",
    "2398-6352": "npj Digital Medicine",
    "2397-768X": "npj Precision Oncology",
    "2057-3960": "npj Computational Materials",
    "2052-4463": "Scientific Data",
}

# Primary ISSNs used in the Europe PMC query clause (kept compact so URL stays well within server limits).
NATURE_PORTFOLIO_QUERY_ISSNS: tuple[str, ...] = (
    "0028-0836", "1476-4687", "1087-0156", "1548-7091", "2041-1723",
    "1078-8956", "1552-4450", "1545-9993", "2522-5839", "2662-8457",
    "1061-4036", "1465-7392", "1529-2908", "1097-6256", "1755-4330",
    "1476-1122", "2157-846X", "2520-1158", "2522-5812", "2662-1347",
    "2058-5276", "1754-2189", "1474-1776", "1471-0072", "1471-0056",
    "2662-8449", "2399-3642", "2399-3669", "2730-664X", "2056-7189",
    "2398-6352", "2052-4463",
)

NEWS_COMMENTARY_MARKERS = frozenset({
    "news", "comment", "editorial", "letter", "correspondence", "news & views",
    "news and views", "world view", "books & arts", "books and arts", "career",
    "career feature", "career news", "q&a", "opinion", "perspective", "commentary",
    "erratum", "published erratum", "correction", "author correction", "publisher correction",
    "retracted publication", "retraction of publication", "expression of concern",
    "newspaper article", "interview", "biography", "obituary",
})

REVIEW_MARKERS = frozenset({
    "review", "systematic review", "meta-analysis", "minireview", "literature review",
    "review-article", "primer",
})

PRIMARY_RESEARCH_MARKERS = frozenset({
    "research-article", "journal article", "article", "protocol", "data-paper",
    "brief communication", "resource", "clinical trial", "comparative study",
    "evaluation study", "multicenter study", "validation study", "original research",
})


class ProxyUnavailable(ConnectionError):
    """Fail-closed error when the mandatory Clash proxy (127.0.0.1:7890) is missing or unreachable."""


class UpstreamUnavailable(ValueError):
    """Provider failure, kept distinct from a verified empty result."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_issn(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"[^0-9Xx]", "", value.strip()).upper()
    if len(cleaned) == 8 and re.fullmatch(r"[0-9]{7}[0-9X]", cleaned):
        return f"{cleaned[:4]}-{cleaned[4:]}"
    return None


def is_nature_portfolio(issns: list[str] | tuple[str, ...] | set[str]) -> tuple[bool, str | None, str | None]:
    """Check Nature Portfolio membership strictly via curated ISSN allowlist (never DOI prefix)."""
    for raw in issns or ():
        norm = normalize_issn(raw)
        if norm and norm in NATURE_PORTFOLIO_ISSNS:
            return True, norm, NATURE_PORTFOLIO_ISSNS[norm]
    return False, None, None


def normalize_doi(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi:", "DOI:"):
        if v.lower().startswith(prefix.lower()):
            v = v[len(prefix):].strip()
    v = v.rstrip(".;,) ")
    if DOI_RE.fullmatch(v):
        return v.casefold()
    return None


def normalize_pmcid(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip().upper()
    if v.isdecimal() and int(v) > 0:
        v = "PMC" + v
    return v if PMCID_RE.fullmatch(v) else None


def normalize_arxiv_id(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    for prefix in ("https://arxiv.org/abs/", "http://arxiv.org/abs/", "https://arxiv.org/pdf/", "http://arxiv.org/pdf/", "arxiv:"):
        if v.lower().startswith(prefix.lower()):
            v = v[len(prefix):].strip()
    v = v.removesuffix(".pdf").strip()
    if ARXIV_ANY_RE.fullmatch(v):
        return v
    return None


def strip_arxiv_version(arxiv_id: str | None) -> str | None:
    if not arxiv_id:
        return None
    return re.sub(r"v[1-9][0-9]*$", "", arxiv_id, flags=re.I)


def classify_article_type(
    *,
    provider: str,
    catalogue_types: list[str] | tuple[str, ...],
    journal: str | None = None,
    title: str | None = None,
    source_code: str | None = None,
) -> tuple[str, str]:
    """Return (article_type, peer_review_status).

    article_type in {'primary_research', 'preprint', 'review', 'news_commentary', 'unknown'}
    peer_review_status in {'peer_reviewed_journal', 'preprint_unreviewed', 'editorial_or_news', 'unknown'}
    """
    types_low = {str(t).strip().casefold() for t in (catalogue_types or ()) if str(t).strip()}
    j_low = (journal or "").strip().casefold()
    t_low = (title or "").strip().casefold()

    if provider in ("biorxiv", "medrxiv", "arxiv") or (source_code or "").upper() == "PPR" or "preprint" in types_low:
        return "preprint", "preprint_unreviewed"

    # Explicit news/editorial/commentary/correction/retraction markers take precedence over generic 'journal article'.
    if types_low.intersection(NEWS_COMMENTARY_MARKERS) or any(
        any(m in tok for m in ("news", "editorial", "comment", "correspondence", "erratum", "retract", "correction"))
        for tok in types_low
    ):
        return "news_commentary", "editorial_or_news"
    if any(t_low.startswith(prefix) for prefix in ("news & views:", "world view:", "editorial:", "correspondence:", "author correction:", "publisher correction:")):
        return "news_commentary", "editorial_or_news"

    if types_low.intersection(REVIEW_MARKERS) or "nature reviews" in j_low:
        return "review", "peer_reviewed_journal"

    if types_low.intersection(PRIMARY_RESEARCH_MARKERS):
        return "primary_research", "peer_reviewed_journal"

    return "unknown", "unknown"


def _strip_html(text: str | None, max_chars: int = 1200) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    cleaned = html.unescape(re.sub(r"<[^>]+>", " ", text))
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return None
    return cleaned[:max_chars]


def _check_clash_proxy_env() -> None:
    proxy = (os.getenv("https_proxy") or os.getenv("HTTPS_PROXY") or "").strip()
    if proxy != CLASH_PROXY_URL:
        raise ProxyUnavailable(
            f"Mandatory Clash proxy {CLASH_PROXY_URL} is required (got HTTPS_PROXY={proxy!r}); direct fallback is forbidden"
        )


def retrieve(url: str, *, timeout: float = 25.0, max_bytes: int = MAX_DOC_BYTES, accept: str | None = None) -> bytes:
    """Fetch an official allowlisted HTTPS URL strictly through the Clash CONNECT tunnel at 127.0.0.1:7890."""
    _check_clash_proxy_env()
    target = urlsplit(url)
    if target.scheme != "https" or target.hostname not in ALLOWED_HOSTS or target.port or target.username or target.password:
        raise ValueError(f"Disallowed scholarly URL host/scheme: {target.scheme}://{target.netloc}")
    conn = http.client.HTTPSConnection(CLASH_HOST, CLASH_PORT, timeout=timeout)
    conn.set_tunnel(target.hostname, 443)
    try:
        path = target.path + ("?" + target.query if target.query else "")
        headers = {
            "User-Agent": "GX-H-UnifiedScholarly/5 (mailto:gx-research@localhost)",
            "Accept-Encoding": "identity",
        }
        if accept:
            headers["Accept"] = accept
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        # Handle single official redirect within ALLOWED_HOSTS (e.g. arxiv /pdf/ -> /pdf/*.pdf)
        if resp.status in (301, 302, 303, 307, 308):
            loc = resp.getheader("Location") or ""
            resp.read(4096)
            if not loc:
                raise UpstreamUnavailable(f"{target.hostname} returned redirect HTTP {resp.status} without Location")
            if loc.startswith("/"):
                loc = f"https://{target.hostname}{loc}"
            redir = urlsplit(loc)
            if redir.scheme != "https" or redir.hostname not in ALLOWED_HOSTS:
                raise UpstreamUnavailable(f"Redirect to non-allowlisted host refused: {redir.hostname}")
            conn.close()
            return retrieve(loc, timeout=timeout, max_bytes=max_bytes, accept=accept)
        if resp.status != 200:
            raise UpstreamUnavailable(f"{target.hostname} returned HTTP {resp.status}")
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise UpstreamUnavailable(f"Response exceeds {max_bytes} byte limit")
        return raw
    except ConnectionRefusedError as exc:
        raise ProxyUnavailable(f"Clash proxy refused connection on {CLASH_HOST}:{CLASH_PORT}") from exc
    except (OSError, http.client.HTTPException) as exc:
        if "Connection refused" in str(exc) or "Tunnel connection failed" in str(exc):
            raise ProxyUnavailable(f"Clash proxy tunnel failed on {CLASH_HOST}:{CLASH_PORT}: {exc}") from exc
        raise UpstreamUnavailable(f"Upstream request through Clash failed: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def validate_query_text(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_QUERY_LEN:
        raise ValueError(f"Supply a non-empty scholarly query of at most {MAX_QUERY_LEN} characters")
    return " ".join(value.split())


def normalize_providers(raw: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_PROVIDERS
    if isinstance(raw, str):
        items = [x.strip().lower() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip().lower() for x in raw if str(x).strip()]
    else:
        raise ValueError("providers must be a comma-separated string or list")
    if items == ["all"]:
        return SUPPORTED_PROVIDERS
    unknown = [p for p in items if p not in SUPPORTED_PROVIDERS]
    if unknown or not items:
        raise ValueError(f"Unsupported provider(s) {unknown}; supported: {', '.join(SUPPORTED_PROVIDERS)}")
    return tuple(dict.fromkeys(items))


def _epmc_date_clause(date_from: str | None, date_to: str | None) -> str:
    df = (date_from or "").strip()
    dt = (date_to or "").strip()
    if not df and not dt:
        return ""
    start = df or "1900-01-01"
    end = dt or "2099-12-31"
    return f" AND (FIRST_PDATE:[{start} TO {end}])"


def _arxiv_query_string(query: str, categories: str | None, date_from: str | None, date_to: str | None) -> str:
    q = query.strip()
    if not any(tok in q for tok in ("ti:", "au:", "abs:", "cat:", "all:", "co:", "jr:", "rn:", "id:")):
        # Wrap plain natural-language query into all: clause cleanly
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


def provider_search_url(
    provider: str,
    query: str,
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
    cursor: str = "*",
    offset: int = 0,
    categories: str = "",
    date_from: str = "",
    date_to: str = "",
    sort_by: str = "relevance",
    sort_order: str = "descending",
) -> str:
    date_clause = _epmc_date_clause(date_from, date_to)
    if provider == "europepmc":
        epmc_q = f"({query}){date_clause}"
        params = {"query": epmc_q, "format": "json", "pageSize": page_size, "resultType": "core", "cursorMark": cursor}
        if sort_by == "date":
            params["sort"] = "P_PDATE_D desc" if sort_order != "ascending" else "P_PDATE_D asc"
        return EPMC_BASE + "/search?" + urlencode(params)
    if provider == "nature_portfolio":
        issn_or = " OR ".join(f'ISSN:"{i}"' for i in NATURE_PORTFOLIO_QUERY_ISSNS)
        epmc_q = f"({query}) AND ({issn_or}){date_clause}"
        params = {"query": epmc_q, "format": "json", "pageSize": page_size, "resultType": "core", "cursorMark": cursor}
        if sort_by == "date":
            params["sort"] = "P_PDATE_D desc" if sort_order != "ascending" else "P_PDATE_D asc"
        return EPMC_BASE + "/search?" + urlencode(params)
    if provider in ("biorxiv", "medrxiv"):
        pub = "bioRxiv" if provider == "biorxiv" else "medRxiv"
        epmc_q = f'({query}) AND SRC:PPR AND PUBLISHER:"{pub}"{date_clause}'
        params = {"query": epmc_q, "format": "json", "pageSize": page_size, "resultType": "core", "cursorMark": cursor}
        if sort_by == "date":
            params["sort"] = "P_PDATE_D desc" if sort_order != "ascending" else "P_PDATE_D asc"
        return EPMC_BASE + "/search?" + urlencode(params)
    if provider == "crossref":
        params = {
            "query.bibliographic": query,
            "rows": page_size,
            "cursor": cursor,
            "select": "DOI,title,type,issued,ISSN,container-title,abstract,relation,updated-by",
        }
        filters = []
        if date_from and date_from.strip():
            filters.append(f"from-pub-date:{date_from.strip()}")
        if date_to and date_to.strip():
            filters.append(f"until-pub-date:{date_to.strip()}")
        if filters:
            params["filter"] = ",".join(filters)
        if sort_by == "date":
            params["sort"] = "published"
            params["order"] = "asc" if sort_order == "ascending" else "desc"
        return CROSSREF_BASE + "?" + urlencode(params)
    if provider == "arxiv":
        arxiv_sort = {"relevance": "relevance", "date": "submittedDate", "submittedDate": "submittedDate", "lastUpdatedDate": "lastUpdatedDate"}.get(sort_by, "relevance")
        arxiv_order = "ascending" if sort_order == "ascending" else "descending"
        params = {
            "search_query": _arxiv_query_string(query, categories, date_from, date_to),
            "start": max(0, int(offset)),
            "max_results": page_size,
            "sortBy": arxiv_sort,
            "sortOrder": arxiv_order,
        }
        return ARXIV_API + "?" + urlencode(params)
    raise ValueError(f"Unsupported provider {provider!r}")


def _extract_epmc_issns(rec: dict) -> list[str]:
    found = []
    ji = rec.get("journalInfo")
    if isinstance(ji, dict):
        j = ji.get("journal")
        if isinstance(j, dict):
            for k in ("issn", "essn"):
                if norm := normalize_issn(j.get(k)):
                    found.append(norm)
    for k in ("journalIssn", "issn"):
        val = rec.get(k)
        if isinstance(val, str):
            for part in re.split(r"[;,/\s]+", val):
                if norm := normalize_issn(part):
                    found.append(norm)
    return list(dict.fromkeys(found))


def _parse_epmc_rows(provider: str, raw: bytes, *, snapshot_sha: str, biorxiv_enrich: dict[str, dict] | None = None) -> tuple[list[dict], int | None, str | None]:
    payload = json.loads(raw.decode("utf-8"))
    rlist = payload.get("resultList") or {}
    records = rlist.get("result")
    total_val = payload.get("hitCount")
    next_cursor = payload.get("nextCursorMark")
    if records is None and str(total_val) == "0":
        records = []
    if not isinstance(records, list):
        raise ValueError("Invalid Europe PMC resultList")
    total = None if total_val is None else int(total_val)
    rows = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        issns = _extract_epmc_issns(rec)
        is_np, matched_issn, np_journal = is_nature_portfolio(issns)
        # Strict ISSN gate for nature_portfolio provider (rejects non-Nature-Portfolio 10.1038/ items!).
        if provider == "nature_portfolio" and not is_np:
            continue
        doi = normalize_doi(rec.get("doi"))
        pmcid = normalize_pmcid(rec.get("pmcid"))
        pmid = str(rec["pmid"]).strip() if rec.get("pmid") else None
        epmc_id = str(rec["id"]).strip() if rec.get("id") else None
        epmc_src = str(rec["source"]).strip() if rec.get("source") else None
        journal = np_journal or ((rec.get("journalInfo") or {}).get("journal") or {}).get("title") or rec.get("journalTitle") or rec.get("bookOrReportDetails", {}).get("publisher")
        title = " ".join(str(rec.get("title") or "").split()) or None
        pub_types = (rec.get("pubTypeList") or {}).get("pubType") or []
        if isinstance(pub_types, str):
            pub_types = [pub_types]
        pub_date = rec.get("firstPublicationDate") or rec.get("pubYear")
        epmc_abstract = _strip_html(rec.get("abstractText"))
        abstract = epmc_abstract
        abstract_version_verified = bool(epmc_abstract)
        search_snippet: str | None = None
        open_jats = bool(pmcid and rec.get("isOpenAccess") == "Y" and rec.get("inEPMC") == "Y")
        article_type, peer_review = classify_article_type(
            provider=provider,
            catalogue_types=pub_types,
            journal=journal,
            title=title,
            source_code=epmc_src,
        )
        canonical_ids: dict[str, str] = {}
        if doi:
            canonical_ids["doi"] = doi
        if pmcid:
            canonical_ids["pmcid"] = pmcid
        if pmid:
            canonical_ids["pmid"] = pmid
        version = None
        jats_url = None
        if provider in ("biorxiv", "medrxiv") or (epmc_src == "PPR" and doi and BIORXIV_PREFIX_RE.match(doi)):
            server = "medrxiv" if (provider == "medrxiv" or "medrxiv" in str(journal or "").casefold()) else "biorxiv"
            if doi:
                canonical_ids[f"{server}_doi"] = doi
            if biorxiv_enrich and doi and doi in biorxiv_enrich:
                ed = biorxiv_enrich[doi]
                # Project version, title, date, published_doi, jatsxml, and abstract CONSISTENTLY
                # from the exact same-DOI, version-selected bioRxiv/medRxiv record. Never stamp an
                # unversioned Europe PMC abstract onto a versioned preprint record!
                if ed.get("version"):
                    version = f"v{ed['version']}" if not str(ed["version"]).startswith("v") else str(ed["version"])
                if ed.get("title"):
                    title = ed["title"]
                if ed.get("date"):
                    pub_date = ed["date"]
                if ed.get("published_doi"):
                    canonical_ids["published_doi"] = ed["published_doi"]
                if ed.get("jatsxml"):
                    jats_url = ed["jatsxml"]
                ed_abs = _strip_html(ed.get("abstract"))
                if ed_abs:
                    abstract = ed_abs
                    abstract_version_verified = True
                    if epmc_abstract and epmc_abstract != ed_abs:
                        search_snippet = epmc_abstract
                else:
                    abstract = None
                    abstract_version_verified = False
                    search_snippet = epmc_abstract
            else:
                # Without a verified same-DOI detail record, keep unversioned EPMC text strictly as
                # an exploratory search_snippet — never as a version-verified abstract.
                abstract = None
                abstract_version_verified = False
                search_snippet = epmc_abstract
        elif article_type != "preprint":
            version = "published"
        if open_jats:
            fulltext_avail = "open_jats"
        elif jats_url:
            fulltext_avail = "open_jats"
        elif abstract:
            fulltext_avail = "abstract_only"
        else:
            fulltext_avail = "metadata_only"

        if not canonical_ids and not (epmc_src and epmc_id):
            continue
        if provider in ("biorxiv", "medrxiv") and doi:
            record_key = f"{provider}:{doi}" + (f"@{version}" if version else "")
        elif pmcid:
            record_key = f"{provider}:{pmcid}"
        elif doi:
            record_key = f"{provider}:{doi}"
        else:
            record_key = f"{provider}:{epmc_src}:{epmc_id}"

        retracted = any("retract" in str(pt).casefold() for pt in pub_types)
        rows.append({
            "provider": provider,
            "record_key": record_key,
            "title": title,
            "journal": journal,
            "issns": issns,
            "publication_date": str(pub_date) if pub_date else None,
            "version": version,
            "canonical_ids": canonical_ids,
            "identifiers": {k: v for k, v in (("doi", doi), ("pmcid", pmcid), ("pmid", pmid), ("source", epmc_src), ("id", epmc_id)) if v},
            "catalogue_types": list(pub_types),
            "article_type": article_type,
            "peer_review_status": peer_review,
            "retraction_flag": retracted,
            "nature_portfolio": {
                "member": is_np,
                "journal": np_journal,
                "matched_issn": matched_issn,
                "allowlist_version": NATURE_PORTFOLIO_LIST_VERSION,
            },
            "marked_open_access": bool(rec.get("isOpenAccess") == "Y" or open_jats or jats_url),
            "open_jats_candidate": open_jats,
            "biorxiv_jatsxml_url": jats_url,
            "abstract": abstract,
            "abstract_version_verified": abstract_version_verified,
            **({"search_snippet": search_snippet} if search_snippet else {}),
            "abstract_returned": bool(abstract),
            "fulltext_availability": fulltext_avail,
            "source_snapshot_ref": f"sha256:{snapshot_sha}",
        })
    return rows, total, next_cursor


def _parse_crossref_rows(raw: bytes, *, snapshot_sha: str) -> tuple[list[dict], int | None, str | None]:
    payload = json.loads(raw.decode("utf-8"))
    msg = payload.get("message") or {}
    items = msg.get("items")
    total_val = msg.get("total-results")
    next_cursor = msg.get("next-cursor")
    if not isinstance(items, list):
        raise ValueError("Invalid Crossref items list")
    total = None if total_val is None else int(total_val)
    rows = []
    for rec in items:
        if not isinstance(rec, dict):
            continue
        doi = normalize_doi(rec.get("DOI"))
        if not doi:
            continue
        issns = [n for x in (rec.get("ISSN") or ()) if (n := normalize_issn(x))]
        is_np, matched_issn, np_journal = is_nature_portfolio(issns)
        title = " ".join(str(t) for t in (rec.get("title") or ())).strip() or None
        journal = np_journal or (" ".join(str(t) for t in (rec.get("container-title") or ())).strip() or None)
        ctype = rec.get("type")
        pub_types = [ctype] if ctype else []
        dates = ((rec.get("issued") or {}).get("date-parts") or [[]])[0]
        pub_date = "-".join(str(n) for n in dates) if dates else None
        abstract = _strip_html(rec.get("abstract"))
        # Relation extraction for preprint <-> published linking (preserve ALL explicit relation DOIs)
        relation = rec.get("relation") or {}
        canonical_ids: dict[str, Any] = {"doi": doi}
        rel_pub_dois: list[str] = []
        rel_pre_dois: list[str] = []
        if isinstance(relation, dict):
            for rel_key in ("is-preprint-of",):
                for item in relation.get(rel_key) or ():
                    if isinstance(item, dict) and item.get("id-type") == "doi":
                        if pdoi := normalize_doi(item.get("id")):
                            if pdoi not in rel_pub_dois:
                                rel_pub_dois.append(pdoi)
            for rel_key in ("has-preprint",):
                for item in relation.get(rel_key) or ():
                    if isinstance(item, dict) and item.get("id-type") == "doi":
                        if bdoi := normalize_doi(item.get("id")):
                            if bdoi not in rel_pre_dois:
                                rel_pre_dois.append(bdoi)
        if rel_pub_dois:
            canonical_ids["published_doi"] = rel_pub_dois[0]
        if rel_pre_dois:
            canonical_ids["related_preprint_doi"] = rel_pre_dois[0]
        all_rel_dois = sorted({*rel_pub_dois, *rel_pre_dois})
        if all_rel_dois:
            canonical_ids["related_work_dois"] = all_rel_dois
        is_preprint_type = str(ctype or "").casefold() == "posted-content"
        if is_preprint_type and BIORXIV_PREFIX_RE.match(doi):
            canonical_ids["biorxiv_doi"] = doi
        article_type, peer_review = classify_article_type(
            provider="biorxiv" if is_preprint_type else "crossref",
            catalogue_types=["preprint"] if is_preprint_type else pub_types,
            journal=journal,
            title=title,
        )
        retracted = any(
            isinstance(u, dict) and "retract" in str(u.get("type") or "").casefold()
            for u in (rec.get("updated-by") or ())
        )
        rows.append({
            "provider": "crossref",
            "record_key": f"crossref:{doi}",
            "title": title,
            "journal": journal,
            "issns": issns,
            "publication_date": pub_date,
            "version": None if is_preprint_type else "published",
            "canonical_ids": canonical_ids,
            "identifiers": {"doi": doi},
            "catalogue_types": pub_types,
            "article_type": article_type,
            "peer_review_status": peer_review,
            "retraction_flag": retracted,
            "nature_portfolio": {
                "member": is_np,
                "journal": np_journal,
                "matched_issn": matched_issn,
                "allowlist_version": NATURE_PORTFOLIO_LIST_VERSION,
            },
            "marked_open_access": False,
            "open_jats_candidate": False,
            "abstract": abstract,
            "abstract_returned": bool(abstract),
            "fulltext_availability": "abstract_only" if abstract else "metadata_only",
            "source_snapshot_ref": f"sha256:{snapshot_sha}",
        })
    return rows, total, next_cursor


def _parse_arxiv_rows(raw: bytes, *, snapshot_sha: str, offset: int, page_size: int) -> tuple[list[dict], int | None, str | None]:
    root = ET.fromstring(raw)
    if root.tag != ATOM_NS + "feed":
        raise ValueError("Missing arXiv Atom feed")
    total_text = root.findtext(OPENSEARCH_TOTAL)
    total = int(total_text) if total_text is not None and total_text.strip().isdigit() else None
    rows = []
    for entry in root.findall(ATOM_NS + "entry"):
        raw_id = (entry.findtext(ATOM_NS + "id") or "").strip()
        parsed = urlsplit(raw_id)
        if parsed.hostname not in ("arxiv.org", "export.arxiv.org") or not parsed.path.startswith("/abs/"):
            continue
        arxiv_id = normalize_arxiv_id(parsed.path.removeprefix("/abs/"))
        if not arxiv_id:
            continue
        m_ver = re.search(r"(v[1-9][0-9]*)$", arxiv_id, re.I)
        version = m_ver.group(1).lower() if m_ver else None
        title = " ".join((entry.findtext(ATOM_NS + "title") or "").split()) or None
        summary = _strip_html(entry.findtext(ATOM_NS + "summary"))
        published = (entry.findtext(ATOM_NS + "published") or "").strip()[:10] or None
        pub_doi = normalize_doi(entry.findtext(ARXIV_NS + "doi"))
        cats = [c.get("term") for c in entry.findall(ATOM_NS + "category") if c.get("term")]
        pdf_url = f"{ARXIV_ARCHIVE}/pdf/{arxiv_id}"
        has_pdf = any(
            link.get("type") == "application/pdf"
            and (link.get("href") or "").removesuffix(".pdf") in (pdf_url, pdf_url.replace("https:", "http:", 1))
            for link in entry.findall(ATOM_NS + "link")
        )
        canonical_ids: dict[str, str] = {"arxiv_id": arxiv_id}
        if pub_doi:
            canonical_ids["published_doi"] = pub_doi
        rows.append({
            "provider": "arxiv",
            "record_key": f"arxiv:{arxiv_id}",
            "title": title,
            "journal": "arXiv" + (f" ({cats[0]})" if cats else ""),
            "issns": [],
            "categories": cats,
            "publication_date": published,
            "version": version,
            "canonical_ids": canonical_ids,
            "identifiers": {"arxiv_id": arxiv_id, **({"doi": pub_doi} if pub_doi else {})},
            "catalogue_types": ["preprint", *cats[:3]],
            "article_type": "preprint",
            "peer_review_status": "preprint_unreviewed",
            "retraction_flag": False,
            "nature_portfolio": {
                "member": False,
                "journal": None,
                "matched_issn": None,
                "allowlist_version": NATURE_PORTFOLIO_LIST_VERSION,
            },
            "marked_open_access": bool(has_pdf and version),
            "open_jats_candidate": False,
            "arxiv_pdf_url": pdf_url if (has_pdf and version) else None,
            "abstract": summary,
            "abstract_returned": bool(summary),
            "fulltext_availability": "open_pdf" if (has_pdf and version) else ("abstract_only" if summary else "metadata_only"),
            "source_snapshot_ref": f"sha256:{snapshot_sha}",
        })
    next_offset = offset + len(rows)
    next_cursor = str(next_offset) if (rows and (total is None or next_offset < total)) else None
    return rows, total, next_cursor


def _norm_preprint_ver(val) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if s.lower().startswith("v"):
        s = s[1:].strip()
    return s if s.isdigit() and int(s) >= 1 else None


def _extract_jats_url_version(url: str | None) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    m = re.search(r"(?:[./_-]|[0-9]|^)v([1-9][0-9]*)(?:\.(?:source|full)\.xml|\.xml\b|[/?#]|$)", url, re.I)
    return m.group(1) if m else None


def _parse_biorxiv_detail(
    raw: bytes,
    *,
    requested_version: str | None = None,
    expected_doi: str | None = None,
    strict_doi: bool = False,
) -> dict:
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("Invalid bioRxiv/medRxiv detail payload (expected JSON object)")
    coll = doc.get("collection")
    if coll is None:
        return {}
    if not isinstance(coll, list):
        raise ValueError("Invalid bioRxiv/medRxiv collection field")
    items = [c for c in coll if isinstance(c, dict)]
    if not items:
        return {}
    if expected_doi:
        exp_norm = normalize_doi(expected_doi) or expected_doi.strip()
        same_doi = [
            c for c in items
            if (normalize_doi(c.get("doi")) or "").casefold() == exp_norm.casefold()
        ]
        if not same_doi:
            if strict_doi:
                got = sorted({normalize_doi(c.get("doi")) or str(c.get("doi") or "") for c in items})
                raise ValueError(
                    f"bioRxiv/medRxiv detail DOI mismatch: requested {expected_doi!r}, received {got!r}"
                )
            return {}
        items = same_doi
    req_v = _norm_preprint_ver(requested_version)
    if req_v is not None:
        matched = [c for c in items if _norm_preprint_ver(c.get("version")) == req_v]
        if not matched:
            avail = sorted({_norm_preprint_ver(c.get("version")) or "?" for c in items})
            raise ValueError(
                f"Requested preprint version v{req_v} is not available in upstream metadata "
                f"(available versions: {avail}); re-select the current candidate"
            )
        chosen = matched[-1]
    else:
        def _vkey(item):
            v = _norm_preprint_ver(item.get("version"))
            return int(v) if v else 0
        chosen = max(items, key=_vkey)
    ver = _norm_preprint_ver(chosen.get("version"))
    published = chosen.get("published")
    pub_doi = normalize_doi(published) if (isinstance(published, str) and published.strip().upper() != "NA") else None
    jats = chosen.get("jatsxml")
    if isinstance(jats, str):
        jats = jats.strip()
        sp = urlsplit(jats)
        if sp.scheme != "https" or sp.hostname not in ("www.biorxiv.org", "www.medrxiv.org"):
            jats = None
        else:
            url_v = _extract_jats_url_version(jats)
            if ver and url_v and url_v != ver:
                raise ValueError(f"bioRxiv/medRxiv JATS URL version v{url_v} conflicts with metadata version v{ver}")
    else:
        jats = None
    return {
        "doi": normalize_doi(chosen.get("doi")),
        "title": " ".join(str(chosen.get("title") or "").split()) or None,
        "version": ver,
        "date": str(chosen.get("date")).strip() if chosen.get("date") else None,
        "category": str(chosen.get("category")).strip() if chosen.get("category") else None,
        "abstract": _strip_html(chosen.get("abstract")),
        "published_doi": pub_doi,
        "jatsxml": jats,
        "server": str(chosen.get("server") or "").strip().lower() or None,
    }


def _enrich_biorxiv_rows(
    provider: str,
    raw_epmc: bytes,
    *,
    download,
    archived_enrich: dict[str, dict] | None,
    replay: bool,
    max_enrich: int = 3,
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Enrich top bioRxiv/medRxiv DOIs with api.biorxiv.org details; archive bytes for offline replay."""
    enrich_map: dict[str, dict] = {}
    enrich_calls: dict[str, dict] = dict(archived_enrich or {})
    if provider not in ("biorxiv", "medrxiv"):
        return enrich_map, enrich_calls
    try:
        payload = json.loads(raw_epmc.decode("utf-8"))
        records = (payload.get("resultList") or {}).get("result") or []
    except Exception:
        return enrich_map, enrich_calls
    dois = []
    for rec in records:
        if isinstance(rec, dict):
            d = normalize_doi(rec.get("doi"))
            if d and BIORXIV_PREFIX_RE.match(d) and d not in dois:
                dois.append(d)
    for doi in dois[:max_enrich]:
        url = f"{BIORXIV_API_BASE}/{provider}/{doi}/na/json"
        if replay:
            call = enrich_calls.get(doi)
            if not call:
                continue
        else:
            call = {"url": url, "retrieved_at": utc_now()}
            try:
                raw = download(url)
            except UpstreamUnavailable as exc:
                call["error"] = str(exc)
            else:
                call["raw_b64"] = base64.b64encode(raw).decode("ascii")
                call["sha256"] = sha256(raw).hexdigest()
            enrich_calls[doi] = call
        if "raw_b64" in call:
            raw = base64.b64decode(call["raw_b64"], validate=True)
            if sha256(raw).hexdigest() != call.get("sha256"):
                raise ValueError(f"Archived {provider} detail digest mismatch for {doi}")
            try:
                parsed = _parse_biorxiv_detail(raw, expected_doi=doi, strict_doi=False)
                if parsed and parsed.get("doi") and parsed["doi"].casefold() == doi.casefold():
                    enrich_map[doi] = parsed
            except Exception:
                pass
    return enrich_map, enrich_calls


def _record_identity_keys(row: dict) -> set[tuple[str, str]]:
    """Identity keys for merging duplicate listings of the SAME artifact/edition (preprint != published journal!)."""
    cids = row.get("canonical_ids") or {}
    is_preprint = row.get("article_type") == "preprint"
    edition = "preprint" if is_preprint else "published"
    keys: set[tuple[str, str]] = set()
    if cids.get("pmcid"):
        keys.add((edition, "pmcid:" + cids["pmcid"].casefold()))
    if cids.get("doi"):
        keys.add((edition, "doi:" + cids["doi"].casefold()))
    if cids.get("pmid"):
        keys.add((edition, "pmid:" + cids["pmid"].casefold()))
    if cids.get("arxiv_id"):
        keys.add((edition, "arxiv:" + cids["arxiv_id"].casefold()))
    if cids.get("biorxiv_doi") and is_preprint:
        keys.add((edition, "doi:" + cids["biorxiv_doi"].casefold()))
    if cids.get("medrxiv_doi") and is_preprint:
        keys.add((edition, "doi:" + cids["medrxiv_doi"].casefold()))
    if not keys:
        keys.add((edition, "record_key:" + str(row.get("record_key", "")).casefold()))
    return keys


def _work_cluster_anchors(cand: dict) -> set[str]:
    """Cross-edition work anchors: links a preprint AND its published journal edition into ONE work_cluster_id.

    Consumes explicit work-relation DOIs (single-valued and list-valued) from both top-level
    canonical_ids and merged provenance records, strictly for study-level clustering only.
    """
    anchors: set[str] = set()
    cid_sources = [cand.get("canonical_ids") or {}]
    for rec in cand.get("records") or ():
        if isinstance(rec, dict) and isinstance(rec.get("canonical_ids"), dict):
            cid_sources.append(rec["canonical_ids"])
    for cids in cid_sources:
        for field in ("doi", "published_doi", "related_preprint_doi", "biorxiv_doi", "medrxiv_doi"):
            val = cids.get(field)
            if isinstance(val, str) and val.strip():
                anchors.add("doi:" + val.strip().casefold())
        for list_field in ("related_work_dois", "related_preprint_dois", "published_dois"):
            vals = cids.get(list_field)
            if isinstance(vals, (list, tuple)):
                for val in vals:
                    if isinstance(val, str) and val.strip():
                        anchors.add("doi:" + val.strip().casefold())
        if isinstance(cids.get("pmcid"), str) and cids["pmcid"].strip():
            anchors.add("pmcid:" + cids["pmcid"].strip().casefold())
        if isinstance(cids.get("pmid"), str) and cids["pmid"].strip():
            anchors.add("pmid:" + cids["pmid"].strip().casefold())
        if isinstance(cids.get("arxiv_id"), str) and cids["arxiv_id"].strip():
            base = strip_arxiv_version(cids["arxiv_id"])
            if base:
                anchors.add("arxiv_base:" + base.casefold())
    if not anchors:
        anchors.add("rk:" + str(cand.get("record_key", "")).casefold())
    return anchors


def _candidate_own_edition_ids(cand: dict) -> dict[str, str | None]:
    """Single shared own-edition identity resolver (strictly excludes cross-edition relations).

    Used identically by _next_action_hint, _candidate_own_identifiers, and resolve_original_target:
    - Cross-edition relations (published_doi on preprints; related_preprint_doi / has-preprint on
      published journal editions) belong ONLY in work_cluster anchors, NEVER in own acquirable IDs.
    - Non-preprint journal editions NEVER adopt biorxiv_doi/medrxiv_doi/arxiv_id as own IDs.
    """
    cids = cand.get("canonical_ids") or {}
    is_preprint = cand.get("article_type") == "preprint"
    pmcid = normalize_pmcid(cids.get("pmcid"))
    doi = normalize_doi(cids.get("doi"))
    pmid = str(cids.get("pmid") or "").strip() or None
    if is_preprint:
        arxiv_id = normalize_arxiv_id(cids.get("arxiv_id"))
        biorxiv_doi = normalize_doi(cids.get("biorxiv_doi")) or (
            doi if (doi and BIORXIV_PREFIX_RE.match(doi)) else None
        )
        medrxiv_doi = normalize_doi(cids.get("medrxiv_doi"))
    else:
        arxiv_id = None
        biorxiv_doi = None
        medrxiv_doi = None
    return {
        "pmcid": pmcid,
        "doi": doi,
        "pmid": pmid,
        "arxiv_id": arxiv_id,
        "biorxiv_doi": biorxiv_doi,
        "medrxiv_doi": medrxiv_doi,
    }


def _next_action_hint(cand: dict) -> dict:
    own = _candidate_own_edition_ids(cand)
    avail = cand.get("fulltext_availability")
    ident = own["pmcid"] or own["arxiv_id"] or own["biorxiv_doi"] or own["medrxiv_doi"] or own["doi"] or cand["record_key"]
    return {
        "capability": "literature-original@5",
        "parameters": {"record_key": cand["record_key"]},
        "standalone_identifier": ident,
        "expected_artifact": "article.xml" if avail == "open_jats" else ("article.pdf" if avail == "open_pdf" else "article-record.md"),
    }


def merge_and_cluster_candidates(provider_groups: list[tuple[str, list[dict]]]) -> tuple[list[dict], dict[str, list[str]]]:
    """Merge same-edition duplicates across providers, then cluster preprint <-> published editions via work_cluster_id."""
    merged_buckets: list[tuple[set[tuple[str, str]], list[dict]]] = []
    for provider, rows in provider_groups:
        for rank, row in enumerate(rows, 1):
            ekeys = _record_identity_keys(row)
            fresh = {"rank": rank, **row}
            matches = [b for b in merged_buckets if b[0].intersection(ekeys)]
            if not matches:
                merged_buckets.append((set(ekeys), [fresh]))
                continue
            head_keys, head_rows = matches[0]
            head_keys.update(ekeys)
            head_rows.append(fresh)
            for other in matches[1:]:
                head_keys.update(other[0])
                head_rows.extend(other[1])
                merged_buckets.remove(other)

    candidates: list[dict] = []
    for _, provenance in merged_buckets:
        primary = provenance[0]
        # Prefer richer record (nature_portfolio / open_jats / abstract present) for primary display fields
        def _score(r):
            return (
                1 if r.get("nature_portfolio", {}).get("member") else 0,
                2 if r.get("fulltext_availability") == "open_jats" else (1 if r.get("fulltext_availability") == "open_pdf" else 0),
                1 if r.get("version") else 0,
                1 if r.get("abstract_version_verified", r.get("abstract_returned")) else 0,
            )
        best = max(provenance, key=_score)
        is_best_preprint = best.get("article_type") == "preprint"
        own_fields = ("doi", "pmcid", "pmid", "arxiv_id", "biorxiv_doi", "medrxiv_doi") if is_best_preprint else ("doi", "pmcid", "pmid")
        cids: dict[str, str] = {}
        for field in own_fields:
            for r in (best, *provenance):
                v = (r.get("canonical_ids") or {}).get(field)
                if v and field not in cids:
                    cids[field] = v
        # Collect ALL explicit work-relation DOIs across all merged provenance rows (independent of
        # which source won display selection `best`), strictly separate from own acquirable IDs.
        all_rel_dois: set[str] = set()
        for r in (best, *provenance):
            rcids = r.get("canonical_ids") or {}
            pub_v = normalize_doi(rcids.get("published_doi"))
            if pub_v:
                if "published_doi" not in cids:
                    cids["published_doi"] = pub_v
                all_rel_dois.add(pub_v)
            pre_v = normalize_doi(rcids.get("related_preprint_doi"))
            if pre_v:
                if "related_preprint_doi" not in cids:
                    cids["related_preprint_doi"] = pre_v
                all_rel_dois.add(pre_v)
            for list_field in ("related_work_dois", "related_preprint_dois", "published_dois"):
                vals = rcids.get(list_field)
                if isinstance(vals, (list, tuple)):
                    for v in vals:
                        if nv := normalize_doi(v):
                            all_rel_dois.add(nv)
        if all_rel_dois:
            cids["related_work_dois"] = sorted(all_rel_dois)
        # Legacy-compatible identifiers dict
        legacy_ids = {
            kind: sorted({(r.get("canonical_ids") or {}).get(kind) for r in provenance if (r.get("canonical_ids") or {}).get(kind)})
            for kind in ("doi", "pmcid", "pmid", "arxiv_id")
        }
        fetchable_pmcids = sorted({
            (r.get("canonical_ids") or {}).get("pmcid")
            for r in provenance
            if r.get("open_jats_candidate") and (r.get("canonical_ids") or {}).get("pmcid")
        })
        avail_rank = {"open_jats": 3, "open_pdf": 2, "abstract_only": 1, "metadata_only": 0}
        best_avail = max((r.get("fulltext_availability", "metadata_only") for r in provenance), key=lambda a: avail_rank.get(a, 0))
        providers_seen = list(dict.fromkeys(r["provider"] for r in provenance))
        np_info = next((r["nature_portfolio"] for r in provenance if r.get("nature_portfolio", {}).get("member")), best["nature_portfolio"])
        best_snippet = best.get("search_snippet") or next((r.get("search_snippet") for r in provenance if r.get("search_snippet")), None)
        cand = {
            "provider": best["provider"],
            "providers": providers_seen,
            "record_key": best["record_key"],
            "title": best.get("title") or primary.get("title"),
            "journal": best.get("journal") or primary.get("journal"),
            "issns": sorted({i for r in provenance for i in (r.get("issns") or ())}),
            "publication_date": best.get("publication_date") or primary.get("publication_date"),
            "version": best.get("version"),
            "canonical_ids": cids,
            "identifiers": legacy_ids,
            "fetchable_pmcids": fetchable_pmcids,
            "article_type": best["article_type"],
            "peer_review_status": best["peer_review_status"],
            "retraction_flag": any(r.get("retraction_flag") for r in provenance),
            "nature_portfolio": np_info,
            "fulltext_availability": best_avail,
            "abstract": best.get("abstract"),
            "abstract_version_verified": best.get("abstract_version_verified", bool(best.get("abstract"))),
            **({"search_snippet": best_snippet} if best_snippet else {}),
            "abstract_returned": bool(best.get("abstract")),
            "source_snapshot_ref": best["source_snapshot_ref"],
            "records": [
                {k: v for k, v in r.items() if k not in ("abstract", "search_snippet")}
                for r in provenance
            ],
        }
        candidates.append(cand)

    # Union-find across candidates for work_cluster_id (preprint <-> published journal edition!).
    parent = list(range(len(candidates)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    anchor_owner: dict[str, int] = {}
    for idx, cand in enumerate(candidates):
        for anc in _work_cluster_anchors(cand):
            if anc in anchor_owner:
                ra, rb = find(anchor_owner[anc]), find(idx)
                if ra != rb:
                    parent[rb] = ra
            else:
                anchor_owner[anc] = idx

    cluster_members: dict[int, list[int]] = {}
    for idx in range(len(candidates)):
        cluster_members.setdefault(find(idx), []).append(idx)

    work_clusters: dict[str, list[str]] = {}
    for indices in cluster_members.values():
        all_anchors = sorted({a for i in indices for a in _work_cluster_anchors(candidates[i])})
        cid = "wc_" + sha256("|".join(all_anchors).encode("utf-8")).hexdigest()[:16]
        rkeys = [candidates[i]["record_key"] for i in indices]
        work_clusters[cid] = rkeys
        editions = sorted({candidates[i]["article_type"] for i in indices})
        for i in indices:
            candidates[i]["work_cluster_id"] = cid
            candidates[i]["cluster_size"] = len(indices)
            if len(indices) > 1:
                candidates[i]["related_editions"] = [
                    {"record_key": candidates[j]["record_key"], "article_type": candidates[j]["article_type"],
                     "peer_review_status": candidates[j]["peer_review_status"], "provider": candidates[j]["provider"]}
                    for j in indices if j != i
                ]
            candidates[i]["next_action"] = _next_action_hint(candidates[i])

    return candidates, work_clusters


def discover(
    *,
    query: str,
    providers: tuple[str, ...] = DEFAULT_PROVIDERS,
    action: str = "first",
    snapshot: dict | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    categories: str = "",
    date_from: str = "",
    date_to: str = "",
    sort_by: str = "relevance",
    sort_order: str = "descending",
    download=retrieve,
) -> tuple[dict, dict]:
    """Run live multi-provider search, continuation ('next'), or offline deterministic replay ('replay')."""
    if action == "first":
        clean_query = validate_query_text(query)
        req_providers = normalize_providers(providers)
        eff_page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        opts = {
            "page_size": eff_page_size,
            "categories": (categories or "").strip(),
            "date_from": (date_from or "").strip(),
            "date_to": (date_to or "").strip(),
            "sort_by": (sort_by or "relevance").strip(),
            "sort_order": (sort_order or "descending").strip(),
        }
        prev_calls: dict[str, dict] = {}
    else:
        if action not in ("next", "replay"):
            raise ValueError("action must be 'first', 'next', or 'replay'")
        if not isinstance(snapshot, dict) or snapshot.get("schema") != SNAPSHOT_SCHEMA:
            raise ValueError(f"action={action!r} requires a {SNAPSHOT_SCHEMA} search-snapshot.json")
        clean_query = validate_query_text(snapshot.get("query", ""))
        req_providers = normalize_providers(snapshot.get("providers_requested"))
        opts = dict(snapshot.get("options") or {})
        eff_page_size = max(1, min(MAX_PAGE_SIZE, int(opts.get("page_size", DEFAULT_PAGE_SIZE))))
        opts["page_size"] = eff_page_size
        raw_prev = snapshot.get("calls")
        if not isinstance(raw_prev, list) or [c.get("provider") for c in raw_prev] != list(req_providers):
            raise ValueError("Archived search-snapshot.json provider list is invalid")
        prev_calls = {c["provider"]: c for c in raw_prev}

    calls: list[dict] = []
    source_briefs: list[dict] = []
    provider_groups: list[tuple[str, list[dict]]] = []

    for provider in req_providers:
        prev = prev_calls.get(provider)
        if action == "replay":
            call = json.loads(json.dumps(prev))
        else:
            page_num = (prev["page"] + 1) if prev else 1
            offset_before = int(prev.get("seen_through", 0)) if prev else 0
            cursor = "*" if not prev else prev.get("next_cursor")
            call = {
                "provider": provider,
                "page": page_num,
                "offset": offset_before,
            }
            if prev and cursor is None:
                call["skipped"] = prev.get("coverage") or "continuation_unknown"
                call["seen_through"] = offset_before
            else:
                if provider == "arxiv" and prev and isinstance(cursor, str) and cursor.isdigit():
                    offset_before = int(cursor)
                    call["offset"] = offset_before
                url = provider_search_url(
                    provider,
                    clean_query,
                    page_size=eff_page_size,
                    cursor=cursor or "*",
                    offset=offset_before,
                    categories=opts.get("categories", ""),
                    date_from=opts.get("date_from", ""),
                    date_to=opts.get("date_to", ""),
                    sort_by=opts.get("sort_by", "relevance"),
                    sort_order=opts.get("sort_order", "descending"),
                )
                call.update(url=url, cursor=cursor or ("0" if provider == "arxiv" else "*"), retrieved_at=utc_now())
                try:
                    raw = download(url)
                except UpstreamUnavailable as exc:
                    call["error"] = str(exc)
                else:
                    call["raw_b64"] = base64.b64encode(raw).decode("ascii")
                    call["sha256"] = sha256(raw).hexdigest()

        # Parse archived or freshly downloaded response bytes
        rows: list[dict] = []
        total: int | None = None
        next_cursor: str | None = None
        detail: dict = {
            k: call[k]
            for k in ("provider", "page", "url", "retrieved_at", "skipped", "sha256", "error")
            if k in call
        }
        offset_before = int(call.get("offset", 0))
        detail.update(
            offset_before=offset_before,
            returned=0,
            provider_hits=None,
            next_cursor=None,
            has_more=None,
        )
        if "skipped" in call:
            detail.update(
                status="not_queried",
                coverage=call["skipped"],
                has_more=False if call["skipped"] == "exhausted" else None,
            )
            call["seen_through"] = offset_before
            call["coverage"] = detail["coverage"]
            call["next_cursor"] = None
        elif "raw_b64" in call:
            raw = base64.b64decode(call["raw_b64"], validate=True)
            if sha256(raw).hexdigest() != call.get("sha256"):
                raise ValueError(f"Search snapshot digest mismatch for {provider}")
            try:
                if provider in ("europepmc", "nature_portfolio", "biorxiv", "medrxiv"):
                    enrich_map, enrich_calls = _enrich_biorxiv_rows(
                        provider,
                        raw,
                        download=download,
                        archived_enrich=call.get("biorxiv_enrichment"),
                        replay=(action == "replay"),
                    )
                    if enrich_calls:
                        call["biorxiv_enrichment"] = enrich_calls
                    rows, total, next_cursor = _parse_epmc_rows(
                        provider, raw, snapshot_sha=call["sha256"], biorxiv_enrich=enrich_map
                    )
                elif provider == "crossref":
                    rows, total, next_cursor = _parse_crossref_rows(raw, snapshot_sha=call["sha256"])
                elif provider == "arxiv":
                    rows, total, next_cursor = _parse_arxiv_rows(
                        raw, snapshot_sha=call["sha256"], offset=offset_before, page_size=eff_page_size
                    )
                else:
                    raise ValueError(f"Unknown provider {provider}")
            except (ValueError, KeyError, TypeError, ET.ParseError) as exc:
                detail.update(status="unavailable", coverage="unknown", error=f"Invalid {provider} response: {exc}")
                call["coverage"] = "unknown"
                call["next_cursor"] = None
                call["seen_through"] = offset_before
            else:
                seen_through = offset_before + len(rows)
                status = "hits" if rows else "empty"
                if (total == 0 and not rows) or (total is not None and seen_through >= total):
                    coverage, has_more = "exhausted", False
                    next_cursor = None
                elif next_cursor and rows:
                    coverage, has_more = "partial", True
                else:
                    coverage, has_more = "continuation_unknown", None
                    next_cursor = None
                detail.update(
                    status=status,
                    provider_hits=total,
                    returned=len(rows),
                    seen_through=seen_through,
                    coverage=coverage,
                    has_more=has_more,
                    next_cursor=next_cursor,
                )
                call["seen_through"] = seen_through
                call["coverage"] = coverage
                call["next_cursor"] = next_cursor
        else:
            detail.update(status="unavailable", coverage="unknown")
            call["seen_through"] = offset_before
            call["coverage"] = "unknown"
            call["next_cursor"] = None

        calls.append(call)
        source_briefs.append(detail)
        provider_groups.append((provider, rows))

    if action == "next" and all("skipped" in c for c in calls):
        raise ValueError("No provider had a usable continuation cursor; revise the query or inspect prior pages")

    candidates, work_clusters = merge_and_cluster_candidates(provider_groups)
    candidates_doc = {
        "schema": CANDIDATES_SCHEMA,
        "query": clean_query,
        "providers_requested": list(req_providers),
        "options": opts,
        "nature_portfolio_allowlist_version": NATURE_PORTFOLIO_LIST_VERSION,
        "source_mode": "snapshot_replay" if action == "replay" else "live_search",
        "returned_before_dedup": sum(len(r) for _, r in provider_groups),
        "unique_count": len(candidates),
        "distinct_work_clusters": len(work_clusters),
        "work_clusters": work_clusters,
        "sources": source_briefs,
        "candidates": candidates,
        "coverage_scope": (
            "Each provider returns one bounded page per Job. Preprints (bioRxiv/medRxiv/arXiv) remain distinct "
            "from published journal articles with explicit peer_review_status='preprint_unreviewed', while sharing "
            "work_cluster_id so independent evidence counts never double-count. Nature Portfolio membership is "
            f"strictly verified against curated ISSN allowlist v{NATURE_PORTFOLIO_LIST_VERSION}."
        ),
    }
    snapshot_doc = {
        "schema": SNAPSHOT_SCHEMA,
        "query": clean_query,
        "providers_requested": list(req_providers),
        "options": opts,
        "calls": calls,
    }
    return candidates_doc, snapshot_doc


# ---------------------------------------------------------------------------
# Multi-source original acquisition (JATS XML / PDF / honest ABSTRACT_ONLY)
# ---------------------------------------------------------------------------

def _extract_jats_article_version(article: ET.Element, ids_map: dict[str, str]) -> str | None:
    """Extract an explicit preprint/article version number from JATS XML front-matter when present."""
    for attr in ("article-version", "version"):
        if v := _norm_preprint_ver(article.get(attr)):
            return v
    front = article.find("{*}front/{*}article-meta")
    if front is not None:
        for attr in ("article-version", "version"):
            if v := _norm_preprint_ver(front.get(attr)):
                return v
        for el in front.findall(".//{*}article-version"):
            txt = "".join(el.itertext()).strip()
            if v := _norm_preprint_ver(txt):
                return v
            if m := re.search(r"\bv(?:ersion)?\s*([1-9][0-9]*)\b", txt, re.I):
                return m.group(1)
        for cm in front.findall(".//{*}custom-meta"):
            mname = "".join((cm.find("{*}meta-name").itertext() if cm.find("{*}meta-name") is not None else ())).strip().lower()
            if mname in ("version", "article-version", "preprint-version", "biorxiv-version", "medrxiv-version"):
                mval = "".join((cm.find("{*}meta-value").itertext() if cm.find("{*}meta-value") is not None else ())).strip()
                if v := _norm_preprint_ver(mval):
                    return v
    for kind in ("doi", "publisher-id", "elocation-id"):
        raw_val = ids_map.get(kind) or ""
        if m := re.search(r"(?:[./_-]|[0-9])v([1-9][0-9]*)$", raw_val.strip(), re.I):
            return m.group(1)
    return None


def _validate_jats_bytes(
    raw: bytes,
    expected_ids: set[str],
    *,
    expected_preprint_version: str | None = None,
    require_matching_version: bool = False,
    expected_doi: str | None = None,
) -> tuple[ET.Element, dict[str, str]]:
    try:
        article = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError("Response is not valid XML") from exc
    if article.tag.rsplit("}", 1)[-1] != "article":
        raise ValueError("XML root is not a JATS <article>")
    body = article.find("{*}body")
    if body is None or not any("".join(p.itertext()).strip() for p in body.findall(".//{*}p")):
        raise ValueError("JATS XML has no body paragraphs")
    front = article.find("{*}front/{*}article-meta")
    if front is None:
        raise ValueError("JATS XML lacks front/article-meta")
    found_map: dict[str, str] = {}
    found_norm: set[str] = set()
    for el in front.findall("{*}article-id"):
        kind = (el.get("pub-id-type") or "").strip().lower()
        val = "".join(el.itertext()).strip()
        if not val:
            continue
        found_map[kind] = val
        if kind in ("pmc", "pmcid", "pmcaid"):
            if pmc := normalize_pmcid(val):
                found_norm.add(pmc.casefold())
        elif kind == "doi":
            if d := normalize_doi(val):
                found_norm.add(d.casefold())
        elif kind in ("pmid", "arxiv"):
            found_norm.add(val.casefold())
    if expected_ids and not found_norm.intersection({e.casefold() for e in expected_ids}):
        raise ValueError(f"JATS accession mismatch: expected one of {sorted(expected_ids)}, found {sorted(found_norm)}")
    if expected_doi and found_map.get("doi"):
        jats_doi = normalize_doi(found_map["doi"])
        if jats_doi and jats_doi.casefold() != expected_doi.casefold():
            raise ValueError(f"JATS DOI mismatch: expected {expected_doi!r}, found {jats_doi!r}")
    req_ver = _norm_preprint_ver(expected_preprint_version)
    if req_ver is not None:
        found_ver = _extract_jats_article_version(article, found_map)
        if found_ver is not None and found_ver != req_ver:
            raise ValueError(
                f"JATS XML version v{found_ver} conflicts with pinned preprint version v{req_ver}"
            )
        if require_matching_version and found_ver != req_ver:
            raise ValueError(
                f"JATS XML does not prove pinned preprint version v{req_ver} (found version: {found_ver!r})"
            )
    return article, found_map


def _lookup_epmc_by_doi_or_id(identifier: str, download) -> dict | None:
    doi = normalize_doi(identifier)
    pmcid = normalize_pmcid(identifier)
    pmid = None
    if pmcid:
        q = f"PMCID:{pmcid}"
    elif doi:
        q = f'DOI:"{doi}"'
    elif m_pmid := re.fullmatch(r"PMID\s*:\s*([0-9]{1,9})", identifier, re.I):
        pmid = m_pmid.group(1).strip()
        q = f"EXT_ID:{pmid} AND SRC:MED"
    else:
        return None
    url = EPMC_BASE + "/search?" + urlencode({"query": q, "format": "json", "pageSize": 3, "resultType": "core"})
    raw = download(url)  # ProxyUnavailable and UpstreamUnavailable propagate directly (never swallowed).
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Europe PMC metadata lookup returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Europe PMC metadata lookup returned non-object JSON")
    result_list = payload.get("resultList")
    if result_list is not None and not isinstance(result_list, dict):
        raise ValueError("Europe PMC metadata lookup returned invalid resultList")
    recs = (result_list or {}).get("result")
    if recs is None:
        return None
    if not isinstance(recs, list):
        raise ValueError("Europe PMC metadata lookup returned non-list result")
    for rec in recs:
        if not isinstance(rec, dict):
            continue
        if pmcid and normalize_pmcid(rec.get("pmcid")) == pmcid:
            return rec
        if doi and normalize_doi(rec.get("doi")) == doi:
            return rec
        if pmid and str(rec.get("pmid") or rec.get("id") or "").strip() == pmid:
            return rec
    return None


def _render_abstract_record_md(meta: dict) -> bytes:
    """Render an honest UTF-8 Markdown abstract/metadata record (never pretends to be full text)."""
    lines = [
        f"# {meta.get('title') or 'Untitled Scholarly Record'}",
        "",
        f"- **Record Identifier**: {meta.get('accession')}",
        f"- **Full-Text Availability**: {meta.get('fulltext_status')}",
        f"- **Article Type**: {meta.get('article_type') or 'unknown'}",
        f"- **Peer-Review Status**: {meta.get('peer_review_status') or 'unknown'}",
    ]
    if meta.get("journal"):
        lines.append(f"- **Journal / Server**: {meta['journal']}")
    if meta.get("publication_date"):
        lines.append(f"- **Publication Date**: {meta['publication_date']}")
    if meta.get("doi"):
        lines.append(f"- **DOI**: https://doi.org/{meta['doi']}")
    if meta.get("published_doi"):
        lines.append(f"- **Published Journal DOI**: https://doi.org/{meta['published_doi']}")
    if meta.get("work_cluster_id"):
        lines.append(f"- **Work Cluster ID**: {meta['work_cluster_id']}")
    lines.append(f"- **Source URL**: {meta.get('url')}")
    lines.append(
        "- **Access Notice**: Open full text (JATS XML / PDF) was not publicly available without paywall or account; "
        "GX did NOT bypass any paywall. Do not infer experimental methods or measurements absent from the text below."
    )
    lines.append("")
    if meta.get("abstract"):
        lines.append("# Abstract")
        lines.append("")
        lines.append(meta["abstract"].strip())
    else:
        lines.append("# Abstract")
        lines.append("")
        lines.append("[No public abstract was returned by the metadata provider; metadata-only record.]")
    return ("\n".join(lines) + "\n").encode("utf-8")


_OWN_CANDIDATE_ID_FIELDS = ("doi", "pmcid", "pmid", "arxiv_id", "biorxiv_doi", "medrxiv_doi")


def _candidate_own_identifiers(cand: dict) -> set[str]:
    """Return ONLY this edition's own identifiers (strictly excluding cross-edition relations)."""
    own = _candidate_own_edition_ids(cand)
    vals: set[str] = set()
    rk = str(cand.get("record_key") or "").strip()
    if rk:
        vals.add(rk.casefold())
    for field in _OWN_CANDIDATE_ID_FIELDS:
        val = own.get(field)
        if isinstance(val, str) and val.strip():
            v = val.strip().casefold()
            vals.add(v)
            if field == "pmid":
                vals.add(f"pmid:{v}")
    return vals


def _select_candidate(candidates_doc: dict | None, record_key: str | None, identifier: str | None) -> dict | None:
    if record_key and identifier:
        raise ValueError(
            "record_key and identifier are mutually exclusive: supply either record_key (from candidates.json) "
            "or identifier, never both"
        )
    if not candidates_doc:
        return None
    if candidates_doc.get("schema") != CANDIDATES_SCHEMA:
        raise ValueError(f"Expected {CANDIDATES_SCHEMA} candidates.json")
    cands = candidates_doc.get("candidates") or []
    if record_key:
        matches = [c for c in cands if c.get("record_key") == record_key]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(
                f"record_key {record_key!r} matches multiple entries in candidates.json; record_keys must be unique"
            )
        raise ValueError(f"record_key {record_key!r} is absent from candidates.json")
    if identifier:
        raw = identifier.strip()
        needles = {raw.casefold()}
        if norm_doi := normalize_doi(raw):
            needles.add(norm_doi.casefold())
        if norm_pmc := normalize_pmcid(raw):
            needles.add(norm_pmc.casefold())
        if norm_ax := normalize_arxiv_id(raw):
            needles.add(norm_ax.casefold())
        if m_pm := re.fullmatch(r"PMID\s*:\s*([0-9]{1,9})", raw, re.I):
            needles.add(f"pmid:{m_pm.group(1)}")
            needles.add(m_pm.group(1))
        matches = [c for c in cands if _candidate_own_identifiers(c).intersection(needles)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            keys = [m.get("record_key") for m in matches]
            raise ValueError(f"identifier {identifier!r} matches multiple editions {keys}; pass an explicit record_key")
        raise ValueError(f"identifier {identifier!r} is absent from candidates.json (matched strictly against each edition's own IDs)")
    raise ValueError("Supply record_key or identifier")


def resolve_original_target(
    *,
    candidates_doc: dict | None = None,
    record_key: str | None = None,
    identifier: str | None = None,
) -> dict:
    """Single shared identity resolution used by both plugin binding/validation and acquisition."""
    rk = (record_key or "").strip() or None
    ident = (identifier or "").strip() or None
    if rk and ident:
        raise ValueError(
            "record_key and identifier are mutually exclusive: pass either (candidates.json + record_key) "
            "or identifier, never both"
        )
    if candidates_doc is not None:
        cand = _select_candidate(candidates_doc, rk, ident)
        assert cand is not None
        cids = dict(cand.get("canonical_ids") or {})
        own = _candidate_own_edition_ids(cand)
        pmcid = own["pmcid"]
        arxiv_id = own["arxiv_id"]
        doi = own["doi"]
        biorxiv_doi = own["biorxiv_doi"]
        medrxiv_doi = own["medrxiv_doi"]
        pmid = own["pmid"]
        is_preprint_cand = cand.get("article_type") == "preprint"
        pinned_version = _norm_preprint_ver(cand.get("version")) if is_preprint_cand else None
        cand_jats_url = next((r.get("biorxiv_jatsxml_url") for r in cand.get("records", ()) if r.get("biorxiv_jatsxml_url")), None) if is_preprint_cand else None
        if pinned_version and cand_jats_url:
            url_v = _extract_jats_url_version(cand_jats_url)
            if url_v and url_v != pinned_version:
                raise ValueError(
                    f"Candidate {cand.get('record_key')!r} has mismatched JATS URL version v{url_v} vs version v{pinned_version}"
                )
        # For versioned preprints, require explicit abstract_version_verified=True (fail closed on legacy candidates lacking the flag).
        abs_verified = (
            cand.get("abstract_version_verified") is True
            if (is_preprint_cand and pinned_version)
            else cand.get("abstract_version_verified", True)
        )
        return {
            "mode": "candidate",
            "candidate": cand,
            "pmcid": pmcid,
            "arxiv_id": arxiv_id,
            "doi": doi,
            "biorxiv_doi": biorxiv_doi,
            "medrxiv_doi": medrxiv_doi,
            "pmid": pmid,
            "pinned_preprint_version": pinned_version,
            "cand_jats_url": cand_jats_url,
            "article_type": cand.get("article_type") or ("preprint" if (arxiv_id or biorxiv_doi or medrxiv_doi) else "unknown"),
            "peer_review_status": cand.get("peer_review_status") or ("preprint_unreviewed" if (arxiv_id or biorxiv_doi or medrxiv_doi) else "unknown"),
            "work_cluster_id": cand.get("work_cluster_id"),
            "title": cand.get("title"),
            "journal": cand.get("journal"),
            "pub_date": cand.get("publication_date"),
            "abstract": cand.get("abstract") if abs_verified else None,
            "published_doi": normalize_doi(cids.get("published_doi")),
            "raw_ident": None,
        }
    if rk:
        raise ValueError("record_key requires a candidates.json input; omit record_key for standalone identifier")
    if not ident:
        raise ValueError("Supply either (candidates.json + record_key/identifier) or a standalone identifier")
    pmcid = normalize_pmcid(ident)
    doi = normalize_doi(ident) if not pmcid else None
    m_pmid = re.fullmatch(r"PMID\s*:\s*([0-9]{1,9})", ident, re.I)
    pmid = m_pmid.group(1) if m_pmid else None
    arxiv_id = normalize_arxiv_id(ident) if (not pmcid and not doi and not pmid) else None
    if not (pmcid or doi or pmid or arxiv_id):
        raise ValueError(
            "Standalone identifier must be a valid PMCID, DOI (incl. 10.64898/10.1101/10.1038), PMID:<digits>, or arXiv ID"
        )
    biorxiv_doi = doi if (doi and BIORXIV_PREFIX_RE.match(doi)) else None
    is_preprint = bool(arxiv_id or biorxiv_doi)
    return {
        "mode": "standalone",
        "candidate": None,
        "pmcid": pmcid,
        "arxiv_id": arxiv_id,
        "doi": doi,
        "biorxiv_doi": biorxiv_doi,
        "medrxiv_doi": None,
        "pmid": pmid,
        "pinned_preprint_version": None,
        "cand_jats_url": None,
        "article_type": "preprint" if is_preprint else "unknown",
        "peer_review_status": "preprint_unreviewed" if is_preprint else "unknown",
        "work_cluster_id": None,
        "title": None,
        "journal": None,
        "pub_date": None,
        "abstract": None,
        "published_doi": None,
        "raw_ident": ident,
    }


def acquire_original(
    *,
    candidates_doc: dict | None = None,
    record_key: str | None = None,
    identifier: str | None = None,
    download=retrieve,
) -> tuple[str, bytes, dict]:
    """Acquire an open original (article.xml / article.pdf) or honest article-record.md + acquisition.json.

    Returns (filename, raw_bytes, acquisition_descriptor).
    """
    target = resolve_original_target(
        candidates_doc=candidates_doc,
        record_key=record_key,
        identifier=identifier,
    )
    cand = target["candidate"]
    pmcid = target["pmcid"]
    arxiv_id = target["arxiv_id"]
    doi = target["doi"]
    biorxiv_doi = target["biorxiv_doi"]
    medrxiv_doi = target["medrxiv_doi"]
    pmid = target["pmid"]
    pinned_preprint_ver = target["pinned_preprint_version"]
    cand_jats_url = target["cand_jats_url"]
    article_type = target["article_type"]
    peer_review = target["peer_review_status"]
    work_cluster_id = target["work_cluster_id"]
    title = target["title"]
    journal = target["journal"]
    pub_date = target["pub_date"]
    abstract = target["abstract"]
    published_doi = target["published_doi"]
    raw_ident = target["raw_ident"]

    # Verified metadata exists if selected from a frozen candidate page OR confirmed by an upstream hit.
    metadata_verified = cand is not None
    last_upstream_error: Exception | None = None

    # 1) If we have a journal DOI or PMID without PMCID and not a bioRxiv/medRxiv/arXiv preprint, query Europe PMC.
    # Never let EPMC hijack a pinned preprint version via a different-version PMCID!
    preprint_doi_hint = medrxiv_doi or biorxiv_doi
    is_pinned_preprint = bool(pinned_preprint_ver or (preprint_doi_hint and BIORXIV_PREFIX_RE.match(preprint_doi_hint)))
    epmc_rec = None
    if not pmcid and not arxiv_id and not is_pinned_preprint and (doi or pmid):
        lookup_id = doi or f"PMID:{pmid}"
        try:
            epmc_rec = _lookup_epmc_by_doi_or_id(lookup_id, download)
        except ProxyUnavailable:
            raise
        except (UpstreamUnavailable, ValueError) as exc:
            last_upstream_error = exc
            epmc_rec = None
        if epmc_rec:
            metadata_verified = True
            if epmc_rec.get("pmcid") and epmc_rec.get("isOpenAccess") == "Y" and epmc_rec.get("inEPMC") == "Y":
                pmcid = normalize_pmcid(epmc_rec.get("pmcid"))
            title = title or (" ".join(str(epmc_rec.get("title") or "").split()) or None)
            abstract = abstract or _strip_html(epmc_rec.get("abstractText"))
            pub_date = pub_date or epmc_rec.get("firstPublicationDate")
            issns = _extract_epmc_issns(epmc_rec)
            is_np, _, np_j = is_nature_portfolio(issns)
            journal = journal or np_j or ((epmc_rec.get("journalInfo") or {}).get("journal") or {}).get("title") or epmc_rec.get("journalTitle")
            if article_type == "unknown":
                pt = (epmc_rec.get("pubTypeList") or {}).get("pubType") or []
                article_type, peer_review = classify_article_type(
                    provider="europepmc", catalogue_types=pt, journal=journal, title=title, source_code=epmc_rec.get("source")
                )
            if not doi and epmc_rec.get("doi"):
                doi = normalize_doi(epmc_rec.get("doi"))

    # 2) Attempt Open PMC JATS XML (highest fidelity, verified front-matter accession & version!)
    if pmcid:
        url = f"{EPMC_BASE}/{pmcid}/fullTextXML"
        try:
            raw = download(url, accept="application/xml")
            _, ids_map = _validate_jats_bytes(
                raw,
                {pmcid},
                expected_preprint_version=pinned_preprint_ver,
                require_matching_version=bool(pinned_preprint_ver),
                expected_doi=preprint_doi_hint or doi,
            )
        except ProxyUnavailable:
            raise
        except ValueError as exc:
            last_upstream_error = exc
            raw = None
            # Explicit version/DOI conflict on a non-preprint-fallback channel must fail closed!
            if (
                ("conflicts with pinned preprint version" in str(exc) or "DOI mismatch" in str(exc))
                and not (preprint_doi_hint and BIORXIV_PREFIX_RE.match(preprint_doi_hint))
            ):
                raise
        except UpstreamUnavailable as exc:
            last_upstream_error = exc
            raw = None
        if raw is not None:
            digest = sha256(raw).hexdigest()
            acq_tags = [
                "fulltext_status:FULL_TEXT_JATS",
                f"article_type:{article_type}",
                f"peer_review_status:{peer_review}",
            ]
            if work_cluster_id:
                acq_tags.append(f"work_cluster_id:{work_cluster_id}")
            desc = {
                "source": f"EuropePMC:{pmcid}",
                "data": f"{url}#sha256={digest}",
                "sha256": digest,
                "publication": f"https://doi.org/{ids_map['doi']}" if ids_map.get("doi") else (f"https://doi.org/{doi}" if doi else None),
                "acquisition": acq_tags,
                "applicability": "Full open-access JATS original. Abstract, body, tables and references have distinct locators.",
                "external_source": {
                    "kind": "article",
                    "accession": pmcid,
                    "version": "sha256:" + digest,
                    "retrieved_at": utc_now(),
                    "url": url,
                },
            }
            return "article.xml", raw, desc
        if not metadata_verified:
            try:
                pmc_meta = _lookup_epmc_by_doi_or_id(pmcid, download)
            except ProxyUnavailable:
                raise
            except (UpstreamUnavailable, ValueError) as exc:
                last_upstream_error = exc
                pmc_meta = None
            if pmc_meta:
                metadata_verified = True
                title = title or (" ".join(str(pmc_meta.get("title") or "").split()) or None)
                abstract = abstract or _strip_html(pmc_meta.get("abstractText"))
                pub_date = pub_date or pmc_meta.get("firstPublicationDate")
                journal = journal or ((pmc_meta.get("journalInfo") or {}).get("journal") or {}).get("title") or pmc_meta.get("journalTitle")
                if not doi and pmc_meta.get("doi"):
                    doi = normalize_doi(pmc_meta.get("doi"))

    # 3) Attempt Versioned arXiv PDF
    if arxiv_id:
        resolved_arxiv = arxiv_id
        if not ARXIV_VERSIONED_RE.fullmatch(resolved_arxiv):
            # Resolve exact vN revision via official arXiv Atom id_list lookup
            lookup_url = ARXIV_API + "?" + urlencode({"id_list": resolved_arxiv})
            raw_feed = download(lookup_url)
            parsed_rows, _, _ = _parse_arxiv_rows(raw_feed, snapshot_sha=sha256(raw_feed).hexdigest(), offset=0, page_size=1)
            if not parsed_rows or not ARXIV_VERSIONED_RE.fullmatch(parsed_rows[0]["canonical_ids"]["arxiv_id"]):
                raise ValueError(f"Could not resolve a versioned arXiv revision for {arxiv_id!r}")
            r0 = parsed_rows[0]
            r0_id = r0["canonical_ids"]["arxiv_id"]
            if r0_id.split("v", 1)[0].casefold() != resolved_arxiv.casefold():
                raise ValueError(f"arXiv lookup ID mismatch: requested {resolved_arxiv!r}, received {r0_id!r}")
            resolved_arxiv = r0_id
            title = title or r0.get("title")
            abstract = abstract or r0.get("abstract")
            pub_date = pub_date or r0.get("publication_date")
            published_doi = published_doi or r0["canonical_ids"].get("published_doi")
        pdf_url = f"{ARXIV_ARCHIVE}/pdf/{resolved_arxiv}"
        raw = download(pdf_url, accept="application/pdf")
        if not raw.lstrip().startswith(b"%PDF-"):
            raise ValueError(f"Versioned arXiv endpoint {pdf_url} did not return a PDF")
        digest = sha256(raw).hexdigest()
        acq_tags = [
            "fulltext_status:FULL_TEXT_PDF",
            "article_type:preprint",
            "peer_review_status:preprint_unreviewed",
        ]
        if published_doi:
            acq_tags.append(f"related_published_doi:{published_doi}")
        if work_cluster_id:
            acq_tags.append(f"work_cluster_id:{work_cluster_id}")
        desc = {
            "source": f"arXiv:{resolved_arxiv}",
            "data": f"{pdf_url}#sha256={digest}",
            "sha256": digest,
            "publication": f"{ARXIV_ARCHIVE}/abs/{resolved_arxiv}",
            "acquisition": acq_tags,
            "applicability": "Versioned arXiv preprint PDF (unreviewed). Embedded-text page extraction may miss figures/tables.",
            "external_source": {
                "kind": "article",
                "accession": resolved_arxiv,
                "version": "sha256:" + digest,
                "retrieved_at": utc_now(),
                "url": pdf_url,
            },
        }
        return "article.pdf", raw, desc

    # 4) Attempt Open bioRxiv / medRxiv JATS XML via api.biorxiv.org (handles 10.1101/ and 10.64898/!)
    preprint_doi = medrxiv_doi or biorxiv_doi
    if preprint_doi and BIORXIV_PREFIX_RE.match(preprint_doi):
        servers = ("medrxiv", "biorxiv") if medrxiv_doi else ("biorxiv", "medrxiv")
        bx_meta = {}
        bx_url = None
        for srv in servers:
            api_url = f"{BIORXIV_API_BASE}/{srv}/{preprint_doi}/na/json"
            try:
                raw_api = download(api_url)
                parsed = _parse_biorxiv_detail(
                    raw_api,
                    requested_version=pinned_preprint_ver,
                    expected_doi=preprint_doi,
                    strict_doi=True,
                )
                if parsed:
                    bx_meta = parsed
                    bx_url = api_url
                    metadata_verified = True
                    journal = journal or srv
                    break
            except ProxyUnavailable:
                raise
            except ValueError as exc:
                # Explicit pinned-version mismatch, DOI mismatch, or parse error MUST fail closed immediately!
                if (
                    "Requested preprint version" in str(exc)
                    or "conflicts with metadata version" in str(exc)
                    or "DOI mismatch" in str(exc)
                ):
                    raise
                last_upstream_error = exc
                continue
            except UpstreamUnavailable as exc:
                last_upstream_error = exc
                continue
        # Version, URL, body, and receipt MUST all come from the exact same version selection!
        resolved_ver = bx_meta.get("version") or pinned_preprint_ver
        if pinned_preprint_ver and resolved_ver and resolved_ver != pinned_preprint_ver:
            raise ValueError(
                f"Preprint version mismatch: candidate pinned v{pinned_preprint_ver} but upstream resolved v{resolved_ver}; "
                "re-select the current candidate"
            )
        if bx_meta:
            title = bx_meta.get("title") or title
            # Always take abstract from the freshly selected same-version record; only retain candidate
            # abstract if candidate was already version-verified for the exact same resolved version.
            abstract = bx_meta.get("abstract") or (abstract if (pinned_preprint_ver and resolved_ver == pinned_preprint_ver) else None)
            pub_date = bx_meta.get("date") or pub_date
            published_doi = bx_meta.get("published_doi") or published_doi
        chosen_jats_url = bx_meta.get("jatsxml")
        if not chosen_jats_url and cand_jats_url:
            url_v = _extract_jats_url_version(cand_jats_url)
            if resolved_ver and url_v and url_v != resolved_ver:
                raise ValueError(
                    f"Candidate JATS URL version v{url_v} mismatches resolved preprint version v{resolved_ver}; "
                    "re-select the current candidate"
                )
            chosen_jats_url = cand_jats_url
        if chosen_jats_url:
            try:
                raw_xml = download(chosen_jats_url, accept="application/xml")
                _validate_jats_bytes(
                    raw_xml,
                    {preprint_doi},
                    expected_preprint_version=resolved_ver,
                    expected_doi=preprint_doi,
                )
            except ProxyUnavailable:
                raise
            except ValueError as exc:
                if (
                    "conflicts with pinned preprint version" in str(exc)
                    or "DOI mismatch" in str(exc)
                    or "accession mismatch" in str(exc)
                ):
                    raise
                last_upstream_error = exc
                raw_xml = None
            except UpstreamUnavailable as exc:
                last_upstream_error = exc
                raw_xml = None
            if raw_xml is not None:
                digest = sha256(raw_xml).hexdigest()
                acq_tags = [
                    "fulltext_status:FULL_TEXT_JATS",
                    "article_type:preprint",
                    "peer_review_status:preprint_unreviewed",
                ]
                if resolved_ver:
                    acq_tags.append(f"preprint_version:v{resolved_ver}")
                if published_doi and published_doi != preprint_doi:
                    acq_tags.append(f"related_published_doi:{published_doi}")
                if work_cluster_id:
                    acq_tags.append(f"work_cluster_id:{work_cluster_id}")
                desc = {
                    "source": f"{(bx_meta.get('server') or 'bioRxiv')}:{preprint_doi}" + (f"@v{resolved_ver}" if resolved_ver else ""),
                    "data": f"{chosen_jats_url}#sha256={digest}",
                    "sha256": digest,
                    "publication": f"https://doi.org/{preprint_doi}",
                    "acquisition": acq_tags,
                    "applicability": "Open preprint JATS XML (unreviewed). Do not double-count alongside its published journal edition.",
                    "external_source": {
                        "kind": "article",
                        "accession": preprint_doi,
                        "version": "sha256:" + digest,
                        "retrieved_at": utc_now(),
                        "url": chosen_jats_url,
                    },
                }
                return "article.xml", raw_xml, desc
        fallback_url = bx_url or f"https://api.biorxiv.org/details/biorxiv/{preprint_doi}/na/json"
    else:
        # 5) Journal DOI without open PMCID -> query Crossref if metadata/abstract still missing (NEVER bypass paywall!)
        fallback_url = f"https://api.crossref.org/works/{doi}" if doi else f"{EPMC_BASE}/search"
        if doi and (not metadata_verified or not title or not abstract):
            try:
                raw_cr = download(f"{CROSSREF_BASE}/{doi}")
                cr_doc = json.loads(raw_cr.decode("utf-8"))
                msg = (cr_doc if isinstance(cr_doc, dict) else {}).get("message")
                if not isinstance(msg, dict):
                    raise ValueError("Crossref work response missing message object")
                cr_doi = normalize_doi(msg.get("DOI"))
                if cr_doi and cr_doi.casefold() == doi.casefold():
                    metadata_verified = True
                    title = title or (" ".join(msg.get("title") or ()).strip() or None)
                    abstract = abstract or _strip_html(msg.get("abstract"))
                    issns = [n for x in (msg.get("ISSN") or ()) if (n := normalize_issn(x))]
                    is_np, _, np_j = is_nature_portfolio(issns)
                    journal = journal or np_j or (" ".join(msg.get("container-title") or ()).strip() or None)
                    if article_type == "unknown":
                        article_type, peer_review = classify_article_type(
                            provider="crossref", catalogue_types=[msg.get("type")] if msg.get("type") else [], journal=journal, title=title
                        )
                    dates = ((msg.get("issued") or {}).get("date-parts") or [[]])[0]
                    pub_date = pub_date or ("-".join(str(n) for n in dates) if dates else None)
            except ProxyUnavailable:
                raise
            except (UpstreamUnavailable, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                last_upstream_error = exc

    accession = preprint_doi or doi or pmcid or (f"PMID:{pmid}" if pmid else None) or raw_ident or (cand or {}).get("record_key") or "unknown"
    # Fail closed if NO verified metadata was obtained (distinguish transport/parse error vs genuine zero hits!)
    if not metadata_verified:
        if last_upstream_error is not None:
            raise last_upstream_error
        raise ValueError(f"No verified public metadata found for {accession!r} (zero hits)")

    status = "ABSTRACT_ONLY" if abstract else "METADATA_ONLY"
    md_bytes = _render_abstract_record_md({
        "title": title,
        "accession": accession,
        "fulltext_status": status,
        "article_type": article_type,
        "peer_review_status": peer_review,
        "journal": journal,
        "publication_date": pub_date,
        "doi": doi or preprint_doi,
        "published_doi": published_doi,
        "work_cluster_id": work_cluster_id,
        "url": fallback_url,
        "abstract": abstract,
    })
    digest = sha256(md_bytes).hexdigest()
    acq_tags = [
        f"fulltext_status:{status}",
        "paywall_or_access_limit:true",
        f"article_type:{article_type}",
        f"peer_review_status:{peer_review}",
    ]
    if pinned_preprint_ver:
        acq_tags.append(f"preprint_version:v{pinned_preprint_ver}")
    if published_doi and published_doi != (doi or preprint_doi):
        acq_tags.append(f"related_published_doi:{published_doi}")
    if work_cluster_id:
        acq_tags.append(f"work_cluster_id:{work_cluster_id}")
    desc = {
        "source": f"ScholarlyRecord:{accession}",
        "data": f"{fallback_url}#sha256={digest}",
        "sha256": digest,
        "publication": f"https://doi.org/{doi or preprint_doi}" if (doi or preprint_doi) else None,
        "acquisition": acq_tags,
        "applicability": (
            f"{status}: Open full text was unavailable without paywall/login; GX returned verified public "
            "metadata/abstract only. Do not infer experimental parameters absent from this record."
        ),
        "external_source": {
            "kind": "article",
            "accession": accession,
            "version": "sha256:" + digest,
            "retrieved_at": utc_now(),
            "url": fallback_url,
        },
    }
    return "article-record.md", md_bytes, desc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("method", choices=("query", "page", "original"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--query", default="")
    parser.add_argument("--providers", default=",".join(DEFAULT_PROVIDERS))
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    parser.add_argument("--categories", default="")
    parser.add_argument("--date-from", default="")
    parser.add_argument("--date-to", default="")
    parser.add_argument("--sort-by", default="relevance")
    parser.add_argument("--sort-order", default="descending")
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--action", choices=("next", "replay"))
    parser.add_argument("--candidates", type=Path)
    parser.add_argument("--record-key", default="")
    parser.add_argument("--identifier", default="")
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    if args.method == "query":
        candidates, snap = discover(
            query=args.query,
            providers=normalize_providers(args.providers),
            action="first",
            page_size=args.page_size,
            categories=args.categories,
            date_from=args.date_from,
            date_to=args.date_to,
            sort_by=args.sort_by,
            sort_order=args.sort_order,
        )
        (args.out / "candidates.json").write_text(json.dumps(candidates, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (args.out / "search-snapshot.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elif args.method == "page":
        snap_in = json.loads(args.snapshot.read_bytes())
        candidates, snap = discover(query="", action=args.action, snapshot=snap_in)
        (args.out / "candidates.json").write_text(json.dumps(candidates, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (args.out / "search-snapshot.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        cands_in = json.loads(args.candidates.read_bytes()) if args.candidates and str(args.candidates) else None
        filename, raw_bytes, descriptor = acquire_original(
            candidates_doc=cands_in,
            record_key=args.record_key.strip() or None,
            identifier=args.identifier.strip() or None,
        )
        (args.out / filename).write_bytes(raw_bytes)
        (args.out / "acquisition.json").write_text(json.dumps(descriptor, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
