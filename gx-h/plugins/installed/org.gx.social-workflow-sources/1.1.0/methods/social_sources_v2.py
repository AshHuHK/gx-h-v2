"""Audited read-only community workflow clue probe (v2: WeChat Sogou + local XHS 1954 status).

Key v2 integrity upgrades:
- Explicitly separates CHANNEL_NOT_CONNECTED, LIVE_SEARCH_ZERO_HITS, VERIFICATION_OR_LOGIN_WALL_FAIL_CLOSED,
  PROXY_UNAVAILABLE_FAIL_CLOSED, and OK_COMMUNITY_LEADS.
- NEVER fakes READY_READONLY with empty search results for XHS when only a status check exists.
- Enforces mandatory Clash proxy (127.0.0.1:7890) for all outbound WeChat Sogou HTTP requests (fail-closed, zero direct fallback).
- Extracts primary scholarly identifiers (DOI incl. 10.1038/10.1101/10.64898, PMCID, PMID, arXiv) from snippets.
- Always stamps evidence_kind='community_lead' and disposition='requires_primary_source_followup'.
- Zero browser launch, zero cookie/credential reading, zero CAPTCHA/login-wall bypass, zero write actions.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
from hashlib import sha256
import html
import http.client
import json
import os
from pathlib import Path
import re
from urllib.parse import quote_plus, urlsplit
import zlib

SCHEMA = "gx.social_workflow_leads/2"
MAX_WECHAT_RAW = 1048576
MAX_WECHAT_EXPANDED = 1048576
MAX_XHS_BYTES = 32768
CLASH_HOST = "127.0.0.1"
CLASH_PORT = 7890
CLASH_PROXY_URL = "http://127.0.0.1:7890"

ALLOWED_XHS_KEYS = frozenset({
    "network_authorized", "browser_online", "browser_authenticated", "pending_tasks",
    "operations", "server_proxy", "checked_at", "prototype_only", "scientific_review",
    "operation", "browser_status", "authenticated", "candidate_count", "capture_file",
    "live_search_supported",
})

FALLBACK_METHODS = [
    "social-source-intake@2",
    "literature-query@5",
    "arxiv-search@2",
    "github-source-readonly@1",
]

VERIFICATION_MARKERS = (
    "antispider",
    "verify",
    "captcha",
    "seccode",
    "验证码",
    "訪問過於頻繁",
    "访问过于频繁",
    "异常访问",
    "请输入验证码",
    "请先登录",
    "扫码登录",
)

EMPTY_RESULT_MARKERS = (
    "没有找到相关的微信公众号文章",
    "暂无与",
    "no-sosuo",
)


class ProxyUnavailable(ConnectionError):
    """Mandatory Clash proxy 127.0.0.1:7890 is unavailable."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _decode_bounded(raw: bytes, encoding: str, max_bytes: int) -> bytes:
    enc = (encoding or "identity").strip().lower()
    if enc in ("", "identity"):
        data = raw
    elif enc == "gzip":
        data = gzip.decompress(raw)
    elif enc == "deflate":
        data = zlib.decompress(raw)
    else:
        raise ValueError(f"UNSUPPORTED_CONTENT_ENCODING:{enc}")
    if len(data) > max_bytes:
        raise ValueError("EXPANDED_BODY_LIMIT_EXCEEDED")
    return data


def _http_get_via_clash(url: str, timeout: float = 12.0, max_bytes: int = MAX_WECHAT_RAW):
    proxy = (os.getenv("https_proxy") or os.getenv("HTTPS_PROXY") or "").strip()
    if proxy != CLASH_PROXY_URL:
        raise ProxyUnavailable(f"Mandatory Clash proxy {CLASH_PROXY_URL} is required (got {proxy!r})")
    target = urlsplit(url)
    if target.scheme != "https" or target.hostname != "weixin.sogou.com" or target.port or target.username or target.password:
        raise ValueError("SEARCH_HOST_DENIED")
    conn = http.client.HTTPSConnection(CLASH_HOST, CLASH_PORT, timeout=timeout)
    conn.set_tunnel(target.hostname, 443)
    try:
        path = target.path + ("?" + target.query if target.query else "")
        conn.request(
            "GET",
            path,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; GX-H-Readonly-Social-Probe/2.0)",
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Encoding": "identity",
            },
        )
        resp = conn.getresponse()
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("RAW_BODY_LIMIT_EXCEEDED")
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, raw
    except ConnectionRefusedError as exc:
        raise ProxyUnavailable("Clash refused 127.0.0.1:7890") from exc
    finally:
        conn.close()


def _http_get_xhs_loopback(port: int = 1954, timeout: float = 3.0):
    if port != 1954:
        raise ValueError("XHS_PORT_RESTRICTED_TO_1954")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/gx/api/status", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        raw = resp.read(MAX_XHS_BYTES + 1)
        if len(raw) > MAX_XHS_BYTES:
            raise ValueError("XHS_METADATA_BOUND_EXCEEDED")
        content_type = resp.getheader("Content-Type", "") or ""
        return resp.status, content_type, raw
    finally:
        conn.close()


def _extract_snippet_primaries(text: str) -> list[dict]:
    found = []
    seen = set()
    patterns = (
        ("pmcid", re.compile(r"\b(PMC[1-9][0-9]{0,11})(?![0-9])", re.I)),
        ("pmid", re.compile(r"\bPMID\s*[:：]?\s*([0-9]{1,9})(?![0-9])", re.I)),
        ("arxiv", re.compile(r"\barXiv\s*[:：]\s*((?:[0-9]{4}\.[0-9]{4,5})(?:v[1-9][0-9]*)?)", re.I)),
        ("doi", re.compile(r"\b(10\.[0-9]{4,9}/[-._;()/:A-Za-z0-9]+)", re.I)),
    )
    for kind, pat in patterns:
        for m in pat.finditer(text or ""):
            val = m.group(1).rstrip(".;,)")
            ident = val.upper() if kind == "pmcid" else (f"PMID:{val}" if kind == "pmid" else (f"arXiv:{val}" if kind == "arxiv" else val.casefold()))
            if ident not in seen:
                seen.add(ident)
                found.append({
                    "kind": kind,
                    "identifier": ident,
                    "followup_action": {"capability": "literature-original@5", "parameters": {"identifier": ident}},
                })
    return found


def evaluate_xhs_metadata(status: int, content_type: str, raw: bytes) -> dict:
    """Honest XHS broker assessment: never reports READY_READONLY with empty fake search results."""
    stripped = raw.lstrip()
    if "application/json" not in content_type.lower() or stripped.startswith(b"<"):
        return {
            "status": "CHANNEL_NOT_CONNECTED",
            "channel_detail": "NON_JSON_TRANSPORT",
            "http_status": status,
            "content_type": content_type[:100],
            "body_bytes": len(raw),
            "body_looks_html": stripped.startswith(b"<"),
            "live_search_executed": False,
            "fail_closed": True,
        }
    try:
        value = json.loads(raw.decode("utf-8"))
    except Exception:
        return {
            "status": "CHANNEL_NOT_CONNECTED",
            "channel_detail": "MALFORMED_JSON_TRANSPORT",
            "http_status": status,
            "body_bytes": len(raw),
            "live_search_executed": False,
            "fail_closed": True,
        }
    if status >= 400:
        return {
            "status": "VERIFICATION_OR_LOGIN_WALL_FAIL_CLOSED" if status in (401, 403, 429) else "CHANNEL_NOT_CONNECTED",
            "channel_detail": f"HTTP_{status}",
            "http_status": status,
            "live_search_executed": False,
            "fail_closed": True,
        }
    if not isinstance(value, dict) or set(value) - ALLOWED_XHS_KEYS:
        return {
            "status": "CHANNEL_NOT_CONNECTED",
            "channel_detail": "UNEXPECTED_JSON_SCHEMA",
            "http_status": status,
            "live_search_executed": False,
            "fail_closed": True,
        }
    online = bool(value.get("browser_online"))
    authed = bool(value.get("browser_authenticated") or value.get("authenticated"))
    if not (online and authed):
        return {
            "status": "VERIFICATION_OR_LOGIN_WALL_FAIL_CLOSED" if online and not authed else "CHANNEL_NOT_CONNECTED",
            "channel_detail": "BROKER_UNAUTHENTICATED" if online and not authed else "BROKER_BROWSER_OFFLINE",
            "http_status": status,
            "metadata": value,
            "live_search_executed": False,
            "fail_closed": True,
        }
    # Even if status endpoint says online+authed, /gx/api/status does NOT execute a live query.
    # Never conflate status health with a zero-hit live search!
    return {
        "status": "CHANNEL_NOT_CONNECTED",
        "channel_detail": "STATUS_BROKER_ONLY_NO_LIVE_SEARCH_ENDPOINT",
        "http_status": status,
        "metadata": value,
        "live_search_executed": False,
        "fail_closed": True,
    }


def probe_xhs_local_1954(query: str, port: int = 1954, transport=None) -> dict:
    checked_at = _now_iso()
    fetcher = transport or _http_get_xhs_loopback
    try:
        status, content_type, raw = fetcher(port=port)
    except Exception as exc:
        return {
            "provider_id": "xhs_local_1954",
            "endpoint": f"http://127.0.0.1:{port}/gx/api/status",
            "checked_at": checked_at,
            "query": query,
            "status": "CHANNEL_NOT_CONNECTED",
            "channel_detail": "BROKER_OFFLINE",
            "live_search_executed": False,
            "fail_closed": True,
            "error": f"{type(exc).__name__}: {exc}"[:200],
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    verdict = evaluate_xhs_metadata(status, content_type, raw)
    return {
        "provider_id": "xhs_local_1954",
        "endpoint": f"http://127.0.0.1:{port}/gx/api/status",
        "checked_at": checked_at,
        "query": query,
        "raw_sha256": sha256(raw).hexdigest(),
        "results": [],
        **verdict,
        "fallback_methods": FALLBACK_METHODS if verdict["fail_closed"] else [],
    }


def _parse_sogou_snippets(text: str, limit: int = 5) -> list[dict]:
    items = []
    blocks = re.findall(r'<div[^>]*class="txt-box"[^>]*>(.*?)</div>', text, flags=re.S | re.I)
    for block in blocks[:limit]:
        m_title = re.search(r'<h3[^>]*>(.*?)</h3>', block, flags=re.S | re.I)
        m_href = re.search(r'href="([^"]+)"', m_title.group(1) if m_title else block, flags=re.I)
        m_snip = re.search(r'<p[^>]*class="txt-info"[^>]*>(.*?)</p>', block, flags=re.S | re.I)
        m_acct = re.search(r'<a[^>]*class="account"[^>]*>(.*?)</a>', block, flags=re.S | re.I)
        clean = lambda s: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()
        title = clean(m_title.group(1)) if m_title else ""
        if not title:
            continue
        snippet = clean(m_snip.group(1)) if m_snip else ""
        href = html.unescape(m_href.group(1)) if m_href else ""
        items.append({
            "title": title[:240],
            "account": clean(m_acct.group(1))[:128] if m_acct else "",
            "snippet": snippet[:600],
            "locator_sha256": sha256((href or title).encode("utf-8")).hexdigest(),
            "text_coverage": "TITLE_SNIPPET_ONLY",
            "evidence_kind": "community_lead",
            "disposition": "requires_primary_source_followup",
            "primary_source_candidates": _extract_snippet_primaries(title + " " + snippet),
        })
    return items


def probe_wechat_sogou(query: str, transport=None) -> dict:
    checked_at = _now_iso()
    url = f"https://weixin.sogou.com/weixin?type=2&query={quote_plus(query)}"
    fetcher = transport or _http_get_via_clash
    try:
        status, headers, raw = fetcher(url)
    except ProxyUnavailable as exc:
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "status": "PROXY_UNAVAILABLE_FAIL_CLOSED",
            "live_search_executed": False,
            "fail_closed": True,
            "error": str(exc)[:200],
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    except Exception as exc:
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "status": "TRANSPORT_ERROR_FAIL_CLOSED",
            "live_search_executed": False,
            "fail_closed": True,
            "error": f"{type(exc).__name__}: {exc}"[:200],
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    raw_digest = sha256(raw).hexdigest()
    if status in (401, 403, 429):
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "http_status": status,
            "raw_bytes": len(raw),
            "raw_sha256": raw_digest,
            "status": "VERIFICATION_OR_LOGIN_WALL_FAIL_CLOSED",
            "live_search_executed": False,
            "fail_closed": True,
            "error": f"HTTP_{status}_RATE_OR_ACCESS_LIMIT",
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    if status != 200:
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "http_status": status,
            "raw_bytes": len(raw),
            "raw_sha256": raw_digest,
            "status": "HTTP_ERROR_FAIL_CLOSED",
            "live_search_executed": False,
            "fail_closed": True,
            "error": f"HTTP_{status}",
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    try:
        decoded = _decode_bounded(raw, headers.get("content-encoding", "identity"), MAX_WECHAT_EXPANDED)
    except Exception as exc:
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "http_status": status,
            "raw_bytes": len(raw),
            "raw_sha256": raw_digest,
            "status": "DECODE_ERROR_FAIL_CLOSED",
            "live_search_executed": False,
            "fail_closed": True,
            "error": str(exc)[:200],
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    text = decoded.decode("utf-8", errors="replace")
    lower = text.lower()
    if any(marker in lower for marker in VERIFICATION_MARKERS):
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "http_status": status,
            "raw_bytes": len(raw),
            "raw_sha256": raw_digest,
            "status": "VERIFICATION_OR_LOGIN_WALL_FAIL_CLOSED",
            "live_search_executed": False,
            "fail_closed": True,
            "error": "PUBLIC_SEARCH_VERIFICATION_REQUIRED",
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    hits = _parse_sogou_snippets(text, limit=5)
    if hits:
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "http_status": status,
            "raw_bytes": len(raw),
            "raw_sha256": raw_digest,
            "status": "OK_COMMUNITY_LEADS",
            "live_search_executed": True,
            "fail_closed": False,
            "text_coverage": "TITLE_SNIPPET_ONLY",
            "results": hits,
            "fallback_methods": [],
        }
    if any(marker in text for marker in EMPTY_RESULT_MARKERS):
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "http_status": status,
            "raw_bytes": len(raw),
            "raw_sha256": raw_digest,
            "status": "LIVE_SEARCH_ZERO_HITS",
            "live_search_executed": True,
            "fail_closed": False,
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    return {
        "provider_id": "wechat_sogou",
        "url": url,
        "checked_at": checked_at,
        "query": query,
        "http_status": status,
        "raw_bytes": len(raw),
        "raw_sha256": raw_digest,
        "status": "VERIFICATION_OR_LOGIN_WALL_FAIL_CLOSED",
        "channel_detail": "UNPARSEABLE_OR_GATED_SEARCH_PAGE",
        "live_search_executed": False,
        "fail_closed": True,
        "error": "EMPTY_SEARCH_NOT_ESTABLISHED",
        "results": [],
        "fallback_methods": FALLBACK_METHODS,
    }


def run_social_workflow_search(
    query: str,
    sources: tuple[str, ...] = ("wechat", "xhs"),
    xhs_port: int = 1954,
    wechat_transport=None,
    xhs_transport=None,
) -> dict:
    if not isinstance(query, str) or not query.strip() or len(query.strip()) > 300:
        raise ValueError("query must be a non-empty string up to 300 characters")
    clean_query = query.strip()
    source_reports = []
    leads = []
    primaries = []
    seen_p = set()
    for src in sources:
        if src == "wechat":
            rep = probe_wechat_sogou(clean_query, transport=wechat_transport)
        elif src == "xhs":
            rep = probe_xhs_local_1954(clean_query, port=xhs_port, transport=xhs_transport)
        else:
            raise ValueError(f"Unsupported social source: {src!r}")
        source_reports.append(rep)
        for item in rep.get("results", ()):
            leads.append({"provider_id": rep["provider_id"], **item})
            for p in item.get("primary_source_candidates", ()):
                if p["identifier"] not in seen_p:
                    seen_p.add(p["identifier"])
                    primaries.append(p)
    all_fail_closed = all(r.get("fail_closed", True) for r in source_reports)
    any_fail_closed = any(r.get("fail_closed", True) for r in source_reports)
    return {
        "schema": SCHEMA,
        "query": clean_query,
        "retrieved_at": _now_iso(),
        "evidence_kind": "community_lead",
        "disposition": "requires_primary_source_followup",
        "sources_requested": list(sources),
        "sources": source_reports,
        "leads": leads,
        "lead_count": len(leads),
        "primary_source_candidates": primaries,
        "fallback_active": any_fail_closed,
        "all_sources_fail_closed": all_fail_closed,
        "fallback_methods": FALLBACK_METHODS if any_fail_closed else [],
        "blocking": False,
        "evidential_note": (
            "Community leads are heuristic workflow pointers only (evidence_kind='community_lead') and NEVER "
            "qualify as formal_evidence. Verify every claim via primary publications (literature-original@5) "
            "or official repositories (github-source-readonly@1)."
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query", required=True)
    parser.add_argument("--sources", default="wechat,xhs")
    parser.add_argument("--xhs-port", type=int, default=1954)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    sources = tuple(s.strip() for s in args.sources.split(",") if s.strip())
    result = run_social_workflow_search(args.query, sources=sources, xhs_port=args.xhs_port)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "workflow-leads.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
