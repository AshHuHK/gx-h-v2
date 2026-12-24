"""Ingest a PI-supplied or user-exported WeChat / Xiaohongshu community lead without fetching it.

Extracts primary scholarly identifiers (DOI incl. 10.1038 / 10.1101 / 10.64898, PMCID, PMID,
versioned/unversioned arXiv IDs, and bioRxiv/medRxiv URLs) so the research brain can follow up
with independent primary sources via literature-original@5.

Always marks evidence_kind='community_lead' and disposition='requires_primary_source_followup'.
Community leads NEVER upgrade to formal_evidence even after independent review.
"""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit


def article_identity(value):
    """Normalize public WeChat article or Xiaohongshu / RedNote note URLs."""
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise ValueError("A public article URL is required")
    url = urlsplit(value)
    if url.scheme != "https" or url.username is not None or url.password is not None or url.port is not None:
        raise ValueError("Expected a public HTTPS community article link")
    if url.hostname == "mp.weixin.qq.com":
        if re.fullmatch(r"/s/[A-Za-z0-9_-]+", url.path):
            return "wechat", f"https://mp.weixin.qq.com{url.path}", f"wechat:{url.path[3:]}"
        query = parse_qs(url.query)
        fields = {"__biz": r"[A-Za-z0-9_+/=-]+", "mid": r"[0-9]+", "idx": r"[0-9]+"}
        if url.path == "/s" and all(
            len(query.get(k, [])) == 1 and re.fullmatch(pattern, query[k][0])
            for k, pattern in fields.items()
        ):
            stable = {k: query[k][0] for k in fields}
            identity = "wechat:" + urlencode(stable)
            if len(query.get("sn", [])) == 1 and re.fullmatch(r"[A-Fa-f0-9]{32}", query["sn"][0]):
                stable["sn"] = query["sn"][0]
            return "wechat", "https://mp.weixin.qq.com/s?" + urlencode(stable), identity
    if url.hostname in {"www.xiaohongshu.com", "www.rednote.com"}:
        match = re.fullmatch(r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})/?", url.path)
        if match:
            note_id = match[1].lower()
            return "xiaohongshu", f"https://{url.hostname}/explore/{note_id}", f"xiaohongshu:{note_id}"
    if url.hostname == "xhslink.com":
        match = re.fullmatch(r"/[A-Za-z0-9/_-]{4,64}", url.path)
        if match:
            code = url.path.strip("/")
            return "xiaohongshu", f"https://xhslink.com/{code}", f"xiaohongshu_short:{code}"
    raise ValueError("Expected an identifiable public WeChat article or Xiaohongshu note URL")


_PRIMARY_PATTERNS = (
    # bioRxiv / medRxiv URLs carrying 10.1101 or 10.64898 DOIs
    (
        "preprint_doi",
        re.compile(r"https?://(?:www\.)?(?:bio|med)rxiv\.org/content/(10\.(?:1101|64898)/[0-9A-Za-z._/-]+?)(?:v[0-9]+(?:\.full(?:\.pdf)?)?)?(?=[\s),;\"'\]>]|$)", re.I),
    ),
    # arXiv URLs (abs / pdf)
    (
        "arxiv",
        re.compile(r"https?://(?:export\.)?arxiv\.org/(?:abs|pdf)/((?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.\-]*/[0-9]{7})(?:v[1-9][0-9]*)?)(?:\.pdf)?", re.I),
    ),
    # Explicit arXiv: identifiers
    (
        "arxiv",
        re.compile(r"\barXiv\s*[:：]\s*((?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.\-]*/[0-9]{7})(?:v[1-9][0-9]*)?)", re.I),
    ),
    # Explicit PMCID
    (
        "pmcid",
        re.compile(r"\b(PMC[1-9][0-9]{0,11})(?![0-9])", re.I),
    ),
    # Explicit PMID
    (
        "pmid",
        re.compile(r"\bPMID\s*[:：]?\s*([0-9]{1,9})(?![0-9])", re.I),
    ),
    # Any DOI (including 10.1038/..., 10.1101/..., 10.64898/...)
    (
        "doi",
        re.compile(r"\b(10\.[0-9]{4,9}/[-._;()/:A-Za-z0-9]+)", re.I),
    ),
)


def extract_primary_candidates(paragraphs: list[dict]) -> list[dict]:
    """Extract normalized primary academic identifiers with follow-up actions for literature-original@5."""
    references: list[dict] = []
    seen: set[str] = set()
    for paragraph in paragraphs:
        text = paragraph.get("text") or ""
        locator = paragraph.get("locator") or "paragraph:1"
        for kind, pattern in _PRIMARY_PATTERNS:
            for match in pattern.finditer(text):
                raw_val = match.group(1).rstrip(".;,)>]\"'")
                if kind in ("doi", "preprint_doi"):
                    # Strip trailing bioRxiv version suffix (.full / v1) if captured inside raw DOI
                    cleaned = re.sub(r"v[0-9]+(?:\.full(?:\.pdf)?)?$", "", raw_val, flags=re.I).rstrip(".;,)/")
                    norm = cleaned.casefold()
                    canon_key = "doi:" + norm
                    followup_id = norm
                    resolved_kind = "preprint_doi" if re.match(r"^10\.(?:1101|64898)/", norm) else "doi"
                elif kind == "arxiv":
                    norm = raw_val
                    canon_key = "arXiv:" + norm.casefold()
                    followup_id = "arXiv:" + norm
                    resolved_kind = "arxiv"
                elif kind == "pmcid":
                    norm = raw_val.upper()
                    canon_key = norm
                    followup_id = norm
                    resolved_kind = "pmcid"
                else:
                    norm = raw_val
                    canon_key = "PMID:" + norm
                    followup_id = "PMID:" + norm
                    resolved_kind = "pmid"
                if canon_key not in seen:
                    seen.add(canon_key)
                    references.append({
                        "kind": resolved_kind,
                        "identifier": canon_key if resolved_kind != "arxiv" else f"arXiv:{norm}",
                        "normalized_id": norm,
                        "locator": locator,
                        "followup_action": {
                            "capability": "literature-original@5",
                            "parameters": {"identifier": followup_id},
                        },
                    })
    return references


def clean_export_link(match):
    try:
        return article_identity(match[0])[1]
    except ValueError:
        return match[0]


def social_intake(raw: bytes) -> dict:
    """Hash the exact submitted JSON and index supplied text. A link alone yields no passages."""
    row = json.loads(raw.decode("utf-8"))
    allowed_fields = {"url", "text", "title", "captured_at", "author", "account", "source_note"}
    if not isinstance(row, dict) or set(row) - allowed_fields:
        raise ValueError(f"Expected url and optional plain-text fields from {sorted(allowed_fields)}")
    provider, canonical_url, source_id = article_identity(row.get("url"))
    for field in allowed_fields - {"url"}:
        if field in row and row[field] is not None and not isinstance(row[field], str):
            raise ValueError(f"{field} must be a string")

    body = row.get("text") or ""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    normalized = re.sub(
        r"https://(?:www\.(?:xiaohongshu|rednote)\.com|mp\.weixin\.qq\.com|xhslink\.com)/[a-zA-Z0-9_./?=&%+#~-]+",
        clean_export_link,
        normalized,
    )
    paragraphs = []
    for chunk in re.split(r"\n[ \t]*\n+", normalized):
        if chunk.strip():
            paragraphs.append({"locator": f"paragraph:{len(paragraphs) + 1}", "text": chunk.strip()})

    # Also extract identifiers that appear in the title if present
    title_block = [{"locator": "title", "text": row["title"]}] if row.get("title") else []
    primaries = extract_primary_candidates(title_block + paragraphs)

    return {
        "schema": "gx.community-lead/2",
        "source_id": source_id,
        "provider": provider,
        "canonical_url": canonical_url,
        "acquisition_mode": "manual_import" if paragraphs else "link_only",
        "evidence_kind": "community_lead",
        "disposition": "requires_primary_source_followup",
        "evidential_warning": (
            "Community lead only (WeChat/Xiaohongshu). May motivate hypotheses and primary-source lookup, "
            "but NEVER qualifies as formal_evidence or supports experimental claims without independent verification."
        ),
        "title": row.get("title"),
        "author": row.get("author") or row.get("account"),
        "captured_at": row.get("captured_at"),
        "source_note": row.get("source_note"),
        "metadata_origin": "as_supplied",
        "passage_normalization": "line endings, outer whitespace, canonical community links",
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "text_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest() if paragraphs else None,
        "paragraphs": paragraphs,
        "primary_source_candidates": primaries,
    }
