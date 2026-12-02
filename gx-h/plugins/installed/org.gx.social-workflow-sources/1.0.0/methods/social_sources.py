"""Read-only social workflow clue probes (WeChat Sogou + local XHS 1954 broker) with fail-closed fallback.

Preserves the fail-closed contracts of:
- adapters/research/wechat_search_entry.mjs & wechat_bounded_reader.mjs
- scratchpad/plugin_builder/xhs-local-audit/prototype/client.py

No credentials are read, printed, or transmitted. No browser or background service is started.
No verification or anti-bot gate is ever bypassed. Any offline or abnormal response fails closed
for that source and routes immediately to social-source-intake@1 and public literature search.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
from hashlib import sha256
import html
import http.client
import json
from pathlib import Path
import re
from urllib.parse import quote_plus, urlsplit
import zlib

SCHEMA = "gx.social_workflow_leads/1"
MAX_WECHAT_RAW = 1048576
MAX_WECHAT_EXPANDED = 1048576
MAX_XHS_BYTES = 32768
CLASH_HOST = "127.0.0.1"
CLASH_PORT = 7890
ALLOWED_XHS_KEYS = frozenset({
    "network_authorized", "browser_online", "browser_authenticated", "pending_tasks",
    "operations", "server_proxy", "checked_at", "prototype_only", "scientific_review",
    "operation", "browser_status", "authenticated", "candidate_count", "capture_file",
})
FALLBACK_METHODS = [
    "social-source-intake@1",
    "literature-query@2",
    "arxiv-search@1",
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
)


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
                "User-Agent": "Mozilla/5.0 (compatible; GX-H-Readonly-Social-Probe/1.0)",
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


def evaluate_xhs_metadata(status: int, content_type: str, raw: bytes) -> dict:
    """Mirror scratchpad/plugin_builder/xhs-local-audit/prototype/client.py metadata_response."""
    stripped = raw.lstrip()
    if "application/json" not in content_type.lower() or stripped.startswith(b"<"):
        return {
            "status": "NON_JSON_TRANSPORT",
            "http_status": status,
            "content_type": content_type[:100],
            "body_bytes": len(raw),
            "body_looks_html": stripped.startswith(b"<"),
            "account_authentication": "UNKNOWN",
            "fail_closed": True,
        }
    try:
        value = json.loads(raw.decode("utf-8"))
    except Exception:
        return {
            "status": "MALFORMED_JSON_TRANSPORT",
            "http_status": status,
            "body_bytes": len(raw),
            "account_authentication": "UNKNOWN",
            "fail_closed": True,
        }
    if status >= 400:
        return {
            "status": "JSON_ERROR_RESPONSE",
            "http_status": status,
            "fail_closed": True,
        }
    if not isinstance(value, dict) or set(value) - ALLOWED_XHS_KEYS:
        return {
            "status": "UNEXPECTED_JSON_SCHEMA",
            "http_status": status,
            "fail_closed": True,
        }
    online = bool(value.get("browser_online"))
    authed = bool(value.get("browser_authenticated") or value.get("authenticated"))
    return {
        "status": "READY_READONLY" if (online and authed) else "UNAUTHENTICATED_OR_OFFLINE_FAIL_CLOSED",
        "http_status": status,
        "metadata": value,
        "fail_closed": not (online and authed),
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
            "status": "BROKER_OFFLINE_FAIL_CLOSED",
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


def _parse_sogou_snippets(text: str, limit: int = 3) -> list[dict]:
    items = []
    # Conservative extraction of public search result titles/snippets only (no article fetch).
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
        href = html.unescape(m_href.group(1)) if m_href else ""
        items.append({
            "title": title[:240],
            "account": clean(m_acct.group(1))[:128] if m_acct else "",
            "snippet": clean(m_snip.group(1))[:600] if m_snip else "",
            "locator_sha256": sha256((href or title).encode("utf-8")).hexdigest(),
            "text_coverage": "TITLE_SNIPPET_ONLY",
        })
    return items


def probe_wechat_sogou(query: str, transport=None) -> dict:
    checked_at = _now_iso()
    url = f"https://weixin.sogou.com/weixin?type=2&query={quote_plus(query)}"
    fetcher = transport or _http_get_via_clash
    try:
        status, headers, raw = fetcher(url)
    except Exception as exc:
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "status": "TRANSPORT_ERROR_FAIL_CLOSED",
            "fail_closed": True,
            "error": f"{type(exc).__name__}: {exc}"[:200],
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    raw_digest = sha256(raw).hexdigest()
    if status == 429:
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "http_status": status,
            "raw_bytes": len(raw),
            "raw_sha256": raw_digest,
            "status": "RATE_LIMITED_FAIL_CLOSED",
            "fail_closed": True,
            "error": "HTTP_429_RATE_LIMITED",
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
            "status": "VERIFICATION_REQUIRED_FAIL_CLOSED",
            "fail_closed": True,
            "error": "PUBLIC_SEARCH_VERIFICATION_REQUIRED",
            "results": [],
            "fallback_methods": FALLBACK_METHODS,
        }
    hits = _parse_sogou_snippets(text, limit=3)
    if not hits:
        # Mirror wechat_search_entry.mjs: zero parsed hits cannot certify an empty search.
        return {
            "provider_id": "wechat_sogou",
            "url": url,
            "checked_at": checked_at,
            "query": query,
            "http_status": status,
            "raw_bytes": len(raw),
            "raw_sha256": raw_digest,
            "status": "EMPTY_SEARCH_NOT_ESTABLISHED_FAIL_CLOSED",
            "fail_closed": True,
            "error": "EMPTY_SEARCH_NOT_ESTABLISHED",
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
        "status": "OK_SNIPPETS_ONLY",
        "fail_closed": False,
        "text_coverage": "TITLE_SNIPPET_ONLY",
        "results": hits,
        "fallback_methods": [],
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
    all_fail_closed = all(r.get("fail_closed", True) for r in source_reports)
    any_fail_closed = any(r.get("fail_closed", True) for r in source_reports)
    return {
        "schema": SCHEMA,
        "query": clean_query,
        "retrieved_at": _now_iso(),
        "sources_requested": list(sources),
        "sources": source_reports,
        "leads": leads,
        "lead_count": len(leads),
        "fallback_active": any_fail_closed,
        "all_sources_fail_closed": all_fail_closed,
        "fallback_methods": FALLBACK_METHODS if any_fail_closed else [],
        "blocking": False,
        "evidential_note": (
            "Community leads are heuristic workflow pointers only and cannot substantiate "
            "experimental or structural claims independently. Verify every parameter against "
            "official repositories (github-source-readonly@1) and primary publications."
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
