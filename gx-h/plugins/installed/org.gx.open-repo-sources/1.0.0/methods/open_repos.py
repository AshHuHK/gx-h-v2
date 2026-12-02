"""Read-only GitHub and Zenodo metadata/source snapshotter via explicit Clash CONNECT proxy.

Strictly read-only GET requests against allowlisted public APIs:
- api.github.com / raw.githubusercontent.com
- zenodo.org

Computes exact SHA-256 over every retrieved raw payload and file. Never downloads bulk weights
or datasets and never executes downloaded code.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
from hashlib import sha256
import http.client
import json
from pathlib import Path
import re
from urllib.parse import quote, urlencode, urlsplit

GITHUB_SCHEMA = "gx.github_source_snapshot/1"
ZENODO_SCHEMA = "gx.zenodo_source_snapshot/1"
CLASH_HOST = "127.0.0.1"
CLASH_PORT = 7890
MAX_FILE_BYTES = 512 * 1024
MAX_API_BYTES = 2 * 1024 * 1024
MAX_TEXT_EXCERPT = 32768
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REF_RE = re.compile(r"^[A-Za-z0-9_./-]{1,128}$")
RECORD_ID_RE = re.compile(r"^[0-9]{1,15}$")
ALLOWED_GITHUB_HOSTS = frozenset({"api.github.com", "raw.githubusercontent.com"})
ALLOWED_ZENODO_HOSTS = frozenset({"zenodo.org"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo.strip()):
        raise ValueError("repo must match 'owner/name'")
    return repo.strip()


def validate_ref(ref: str) -> str:
    val = (ref or "").strip()
    if not val:
        return ""
    if not REF_RE.fullmatch(val) or ".." in val:
        raise ValueError("ref contains invalid characters")
    return val


def validate_rel_path(path: str) -> str:
    clean = path.strip().strip("/")
    if not clean:
        return ""
    parts = clean.split("/")
    if any(p in ("", ".", "..") or any(ord(ch) < 32 for ch in p) for p in parts):
        raise ValueError(f"Invalid repository relative path: {path!r}")
    return "/".join(parts)


def _clash_get(url: str, allowed_hosts: frozenset[str], accept: str, max_bytes: int, timeout: float = 25.0):
    target = urlsplit(url)
    if target.scheme != "https" or target.hostname not in allowed_hosts or target.port or target.username or target.password:
        raise ValueError(f"HOST_DENIED:{target.hostname}")
    conn = http.client.HTTPSConnection(CLASH_HOST, CLASH_PORT, timeout=timeout)
    conn.set_tunnel(target.hostname, 443)
    try:
        path = target.path + ("?" + target.query if target.query else "")
        conn.request(
            "GET",
            path,
            headers={
                "User-Agent": "GX-H-OpenRepo-Readonly/1.0",
                "Accept": accept,
                "Accept-Encoding": "identity",
            },
        )
        resp = conn.getresponse()
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"RESPONSE_EXCEEDS_BOUND:{max_bytes}")
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, raw
    finally:
        conn.close()


def _github_json(url: str, transport=None) -> tuple[int, dict, bytes, object]:
    fetcher = transport or (lambda u: _clash_get(u, ALLOWED_GITHUB_HOSTS, "application/vnd.github+json", MAX_API_BYTES))
    status, headers, raw = fetcher(url)
    parsed = None
    if raw:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            parsed = None
    return status, headers, raw, parsed


def _github_raw(url: str, transport=None) -> tuple[int, dict, bytes]:
    fetcher = transport or (lambda u: _clash_get(u, ALLOWED_GITHUB_HOSTS, "application/octet-stream", MAX_FILE_BYTES))
    return fetcher(url)


def fetch_github_readonly(
    repo: str,
    ref: str = "",
    paths: tuple[str, ...] = ("README.md", ""),
    issues: tuple[int, ...] = (),
    prs: tuple[int, ...] = (),
    include_comments: bool = True,
    api_transport=None,
    raw_transport=None,
) -> tuple[dict, dict]:
    repo = validate_repo(repo)
    ref = validate_ref(ref)
    clean_paths = tuple(dict.fromkeys(validate_rel_path(p) for p in paths))
    if len(clean_paths) > 16:
        raise ValueError("At most 16 repository paths per call")
    if len(issues) > 10 or len(prs) > 10:
        raise ValueError("At most 10 issues and 10 PRs per call")

    retrieved_at = _now_iso()
    provenance_rows = []
    warnings = []

    def record_call(kind: str, label: str, url: str, status: int, raw: bytes):
        digest = sha256(raw).hexdigest()
        provenance_rows.append({
            "kind": kind,
            "label": label,
            "url": url,
            "http_status": status,
            "bytes": len(raw),
            "sha256": digest,
        })
        return digest

    # 1. Repository metadata
    repo_url = f"https://api.github.com/repos/{repo}"
    st, hdrs, raw, repo_obj = _github_json(repo_url, api_transport)
    repo_sha = record_call("repo_metadata", repo, repo_url, st, raw)
    default_branch = "main"
    repo_meta = {"repo": repo, "http_status": st, "raw_sha256": repo_sha}
    if st == 200 and isinstance(repo_obj, dict):
        default_branch = repo_obj.get("default_branch") or "main"
        repo_meta.update({
            "full_name": repo_obj.get("full_name"),
            "description": repo_obj.get("description"),
            "default_branch": default_branch,
            "html_url": repo_obj.get("html_url"),
            "license": (repo_obj.get("license") or {}).get("spdx_id"),
            "archived": repo_obj.get("archived"),
            "pushed_at": repo_obj.get("pushed_at"),
            "stargazers_count": repo_obj.get("stargazers_count"),
        })
    else:
        warnings.append(f"repo_metadata_http_{st}")

    target_ref = ref or default_branch
    # 2. Commit resolution
    commit_url = f"https://api.github.com/repos/{repo}/commits/{quote(target_ref, safe='')}"
    c_st, _, c_raw, c_obj = _github_json(commit_url, api_transport)
    c_sha_json = record_call("commit", target_ref, commit_url, c_st, c_raw)
    resolved_sha = target_ref
    commit_meta = {"requested_ref": target_ref, "http_status": c_st, "raw_sha256": c_sha_json}
    if c_st == 200 and isinstance(c_obj, dict) and isinstance(c_obj.get("sha"), str):
        resolved_sha = c_obj["sha"]
        commit_meta.update({
            "sha": resolved_sha,
            "date": ((c_obj.get("commit") or {}).get("committer") or {}).get("date"),
            "message": ((c_obj.get("commit") or {}).get("message") or "")[:500],
            "html_url": c_obj.get("html_url"),
        })
    else:
        warnings.append(f"commit_resolve_http_{c_st}")

    # 3. Files & directory listings
    path_records = []
    for rel in clean_paths:
        api_path = f"https://api.github.com/repos/{repo}/contents/{quote(rel, safe='/')}?ref={quote(resolved_sha, safe='')}"
        p_st, _, p_raw, p_obj = _github_json(api_path, api_transport)
        p_raw_sha = record_call("contents", rel or "<root>", api_path, p_st, p_raw)
        if p_st == 200 and isinstance(p_obj, list):
            entries = [
                {"name": e.get("name"), "path": e.get("path"), "type": e.get("type"),
                 "size": e.get("size"), "git_blob_sha": e.get("sha")}
                for e in p_obj[:200] if isinstance(e, dict)
            ]
            path_records.append({
                "path": rel or ".",
                "kind": "directory",
                "http_status": p_st,
                "api_sha256": p_raw_sha,
                "entry_count": len(p_obj),
                "entries": entries,
            })
        elif p_st == 200 and isinstance(p_obj, dict) and p_obj.get("type") == "file":
            content_bytes = b""
            if p_obj.get("encoding") == "base64" and isinstance(p_obj.get("content"), str):
                content_bytes = base64.b64decode(p_obj["content"])
            elif rel:
                raw_url = f"https://raw.githubusercontent.com/{repo}/{quote(resolved_sha, safe='')}/{quote(rel, safe='/')}"
                r_st, _, r_bytes = _github_raw(raw_url, raw_transport)
                record_call("raw_file", rel, raw_url, r_st, r_bytes)
                if r_st == 200:
                    content_bytes = r_bytes
            content_sha = sha256(content_bytes).hexdigest()
            text = content_bytes.decode("utf-8", errors="replace")
            path_records.append({
                "path": rel,
                "kind": "file",
                "http_status": p_st,
                "size": len(content_bytes),
                "content_sha256": content_sha,
                "git_blob_sha": p_obj.get("sha"),
                "truncated": len(text) > MAX_TEXT_EXCERPT,
                "content": text[:MAX_TEXT_EXCERPT],
            })
        elif rel:
            # Fallback to raw.githubusercontent.com for direct file fetch (e.g. if API rate-limited)
            raw_url = f"https://raw.githubusercontent.com/{repo}/{quote(resolved_sha, safe='')}/{quote(rel, safe='/')}"
            r_st, _, r_bytes = _github_raw(raw_url, raw_transport)
            r_sha = record_call("raw_file_fallback", rel, raw_url, r_st, r_bytes)
            if r_st == 200:
                text = r_bytes.decode("utf-8", errors="replace")
                path_records.append({
                    "path": rel,
                    "kind": "file",
                    "http_status": r_st,
                    "via": "raw.githubusercontent.com",
                    "size": len(r_bytes),
                    "content_sha256": r_sha,
                    "truncated": len(text) > MAX_TEXT_EXCERPT,
                    "content": text[:MAX_TEXT_EXCERPT],
                })
            else:
                path_records.append({
                    "path": rel,
                    "kind": "error",
                    "http_status": p_st,
                    "raw_fallback_status": r_st,
                    "api_sha256": p_raw_sha,
                })
        else:
            path_records.append({
                "path": ".",
                "kind": "error",
                "http_status": p_st,
                "api_sha256": p_raw_sha,
            })

    # 4. Issues
    issue_records = []
    for num in issues:
        i_url = f"https://api.github.com/repos/{repo}/issues/{num}"
        i_st, _, i_raw, i_obj = _github_json(i_url, api_transport)
        i_sha = record_call("issue", f"#{num}", i_url, i_st, i_raw)
        rec = {"number": num, "http_status": i_st, "raw_sha256": i_sha}
        if i_st == 200 and isinstance(i_obj, dict):
            rec.update({
                "title": i_obj.get("title"),
                "state": i_obj.get("state"),
                "html_url": i_obj.get("html_url"),
                "author": (i_obj.get("user") or {}).get("login"),
                "created_at": i_obj.get("created_at"),
                "updated_at": i_obj.get("updated_at"),
                "labels": [lb.get("name") for lb in (i_obj.get("labels") or []) if isinstance(lb, dict)],
                "body": (i_obj.get("body") or "")[:MAX_TEXT_EXCERPT],
                "comments_count": i_obj.get("comments", 0),
                "comments": [],
            })
            if include_comments and i_obj.get("comments", 0):
                cm_url = f"https://api.github.com/repos/{repo}/issues/{num}/comments?per_page=30"
                cm_st, _, cm_raw, cm_obj = _github_json(cm_url, api_transport)
                cm_sha = record_call("issue_comments", f"#{num}", cm_url, cm_st, cm_raw)
                rec["comments_sha256"] = cm_sha
                if cm_st == 200 and isinstance(cm_obj, list):
                    rec["comments"] = [
                        {
                            "id": cm.get("id"),
                            "author": (cm.get("user") or {}).get("login"),
                            "created_at": cm.get("created_at"),
                            "body": (cm.get("body") or "")[:8192],
                        }
                        for cm in cm_obj[:30] if isinstance(cm, dict)
                    ]
        issue_records.append(rec)

    # 5. Pull Requests
    pr_records = []
    for num in prs:
        pr_url = f"https://api.github.com/repos/{repo}/pulls/{num}"
        pr_st, _, pr_raw, pr_obj = _github_json(pr_url, api_transport)
        pr_sha = record_call("pull_request", f"PR#{num}", pr_url, pr_st, pr_raw)
        rec = {"number": num, "http_status": pr_st, "raw_sha256": pr_sha}
        if pr_st == 200 and isinstance(pr_obj, dict):
            rec.update({
                "title": pr_obj.get("title"),
                "state": pr_obj.get("state"),
                "merged": pr_obj.get("merged"),
                "merged_at": pr_obj.get("merged_at"),
                "html_url": pr_obj.get("html_url"),
                "author": (pr_obj.get("user") or {}).get("login"),
                "created_at": pr_obj.get("created_at"),
                "updated_at": pr_obj.get("updated_at"),
                "base_ref": (pr_obj.get("base") or {}).get("ref"),
                "base_sha": (pr_obj.get("base") or {}).get("sha"),
                "head_ref": (pr_obj.get("head") or {}).get("ref"),
                "head_sha": (pr_obj.get("head") or {}).get("sha"),
                "body": (pr_obj.get("body") or "")[:MAX_TEXT_EXCERPT],
                "changed_files": [],
                "comments": [],
            })
            # PR changed files
            fl_url = f"https://api.github.com/repos/{repo}/pulls/{num}/files?per_page=50"
            fl_st, _, fl_raw, fl_obj = _github_json(fl_url, api_transport)
            rec["files_sha256"] = record_call("pr_files", f"PR#{num}", fl_url, fl_st, fl_raw)
            if fl_st == 200 and isinstance(fl_obj, list):
                rec["changed_files"] = [
                    {
                        "filename": f.get("filename"),
                        "status": f.get("status"),
                        "additions": f.get("additions"),
                        "deletions": f.get("deletions"),
                        "sha": f.get("sha"),
                        "patch": (f.get("patch") or "")[:6000],
                    }
                    for f in fl_obj[:50] if isinstance(f, dict)
                ]
            if include_comments:
                ic_url = f"https://api.github.com/repos/{repo}/issues/{num}/comments?per_page=30"
                ic_st, _, ic_raw, ic_obj = _github_json(ic_url, api_transport)
                rec["comments_sha256"] = record_call("pr_comments", f"PR#{num}", ic_url, ic_st, ic_raw)
                if ic_st == 200 and isinstance(ic_obj, list):
                    rec["comments"] = [
                        {
                            "id": cm.get("id"),
                            "author": (cm.get("user") or {}).get("login"),
                            "created_at": cm.get("created_at"),
                            "body": (cm.get("body") or "")[:8192],
                        }
                        for cm in ic_obj[:30] if isinstance(cm, dict)
                    ]
        pr_records.append(rec)

    snapshot = {
        "schema": GITHUB_SCHEMA,
        "repo": repo,
        "requested_ref": target_ref,
        "resolved_commit_sha": resolved_sha,
        "retrieved_at": retrieved_at,
        "repository": repo_meta,
        "commit": commit_meta,
        "paths": path_records,
        "issues": issue_records,
        "pull_requests": pr_records,
        "warnings": warnings,
    }
    snap_bytes = (json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    acquisition = {
        "source": f"github:{repo}@{resolved_sha}",
        "retrieved_at": retrieved_at,
        "snapshot_sha256": sha256(snap_bytes).hexdigest(),
        "calls": provenance_rows,
        "external_source": {
            "kind": "repository",
            "accession": f"{repo}@{resolved_sha}",
            "url": f"https://github.com/{repo}",
            "version": resolved_sha,
            "retrieved_at": retrieved_at,
        },
    }
    return snapshot, acquisition


def fetch_zenodo_readonly(
    record_id: str = "",
    query: str = "",
    size: int = 5,
    transport=None,
) -> tuple[dict, dict]:
    rid = (record_id or "").strip()
    q = (query or "").strip()
    if bool(rid) == bool(q):
        raise ValueError("Provide exactly one of record_id or query")
    if rid and not RECORD_ID_RE.fullmatch(rid):
        raise ValueError("record_id must be numeric")
    if q and len(q) > 300:
        raise ValueError("query must be at most 300 characters")
    if not isinstance(size, int) or not 1 <= size <= 10:
        raise ValueError("size must be an integer between 1 and 10")

    retrieved_at = _now_iso()
    fetcher = transport or (lambda u: _clash_get(u, ALLOWED_ZENODO_HOSTS, "application/json", MAX_API_BYTES))
    if rid:
        url = f"https://zenodo.org/api/records/{rid}"
    else:
        url = "https://zenodo.org/api/records?" + urlencode({"q": q, "size": size})
    status, _, raw = fetcher(url)
    raw_sha = sha256(raw).hexdigest()
    parsed = None
    if raw:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            parsed = None

    def summarize_record(rec: dict) -> dict:
        meta = rec.get("metadata") or {}
        files = [
            {
                "key": f.get("key"),
                "size": f.get("size"),
                "checksum": f.get("checksum"),
            }
            for f in (rec.get("files") or [])[:50] if isinstance(f, dict)
        ]
        return {
            "id": rec.get("id"),
            "doi": rec.get("doi") or meta.get("doi"),
            "title": meta.get("title"),
            "publication_date": meta.get("publication_date"),
            "version": meta.get("version"),
            "license": (meta.get("license") or {}).get("id") if isinstance(meta.get("license"), dict) else meta.get("license"),
            "creators": [c.get("name") for c in (meta.get("creators") or [])[:20] if isinstance(c, dict)],
            "description": re.sub(r"<[^>]+>", " ", str(meta.get("description") or ""))[:4000],
            "html_url": (rec.get("links") or {}).get("self_html") or f"https://zenodo.org/records/{rec.get('id')}",
            "file_count": len(rec.get("files") or []),
            "files": files,
        }

    records = []
    total = None
    if status == 200 and isinstance(parsed, dict):
        if rid:
            records = [summarize_record(parsed)]
            total = 1
        else:
            hits_obj = parsed.get("hits") or {}
            total = hits_obj.get("total")
            records = [summarize_record(r) for r in (hits_obj.get("hits") or [])[:size] if isinstance(r, dict)]

    snapshot = {
        "schema": ZENODO_SCHEMA,
        "mode": "record" if rid else "search",
        "record_id": rid or None,
        "query": q or None,
        "url": url,
        "http_status": status,
        "raw_sha256": raw_sha,
        "retrieved_at": retrieved_at,
        "total": total,
        "records": records,
        "bulk_downloads_attempted": 0,
    }
    snap_bytes = (json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    acquisition = {
        "source": f"zenodo:{rid}" if rid else f"zenodo:search:{q[:64]}",
        "url": url,
        "http_status": status,
        "raw_sha256": raw_sha,
        "snapshot_sha256": sha256(snap_bytes).hexdigest(),
        "retrieved_at": retrieved_at,
        "external_source": {
            "kind": "repository",
            "accession": rid or q[:64],
            "url": url,
            "version": f"sha256:{raw_sha}",
            "retrieved_at": retrieved_at,
        },
    }
    return snapshot, acquisition


def _parse_int_csv(value: str) -> tuple[int, ...]:
    if not value or not value.strip():
        return ()
    out = []
    for tok in value.split(","):
        tok = tok.strip()
        if not tok:
            continue
        num = int(tok)
        if num <= 0:
            raise ValueError("Issue/PR numbers must be positive integers")
        out.append(num)
    return tuple(dict.fromkeys(out))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("github", "zenodo"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repo", default="")
    parser.add_argument("--ref", default="")
    parser.add_argument("--paths", default="README.md,")
    parser.add_argument("--issues", default="")
    parser.add_argument("--prs", default="")
    parser.add_argument("--include-comments", default="true")
    parser.add_argument("--record-id", default="")
    parser.add_argument("--query", default="")
    parser.add_argument("--size", type=int, default=5)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.action == "github":
        paths = tuple(p.strip() for p in args.paths.split(",")) if args.paths else ("README.md", "")
        inc = args.include_comments.strip().lower() not in ("0", "false", "no")
        snapshot, acq = fetch_github_readonly(
            repo=args.repo,
            ref=args.ref,
            paths=paths,
            issues=_parse_int_csv(args.issues),
            prs=_parse_int_csv(args.prs),
            include_comments=inc,
        )
        (args.out / "github-snapshot.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (args.out / "acquisition.json").write_text(json.dumps(acq, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        snapshot, acq = fetch_zenodo_readonly(record_id=args.record_id, query=args.query, size=args.size)
        (args.out / "zenodo-snapshot.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (args.out / "acquisition.json").write_text(json.dumps(acq, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
