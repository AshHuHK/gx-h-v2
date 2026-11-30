#!/usr/bin/env python3
"""Export a self-contained, secret-redacted portable replay audit bundle for a single GX Run.

Strictly pure Python standard library (zero imports from gx_core or plugins).

Creates a standalone directory containing:
  - gx.db                  Immutable clean SQLite snapshot via sqlite3 .backup() (WAL/SHM folded)
  - artifacts/...          All artifacts belonging to run_id preserving exact namespace/rel_path
                           with per-file SHA-256 verification
  - rollouts/<pool>/<file> All rollout JSONL files referenced by p0_roots, p0_root_turn_usage,
                           and p0_native_child_meters for run_id, strictly scrubbed of secrets
                           and verified line-by-line as valid JSON
  - research/<run_id>/result.json  (when present, scrubbed of secrets)
  - bundle_manifest.json   gx.portable_replay_bundle/1 manifest with SHA-256 inventory and
                           redaction telemetry

Optional --tar-gz <archive.tar.gz> packs the exported bundle into a portable gzip tarball.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tarfile
from typing import Any

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_SENSITIVE_KEY_RE = re.compile(
    r"^(?:.*[_-])?(?:moonshot_api_key|kimi_api_key|openai_api_key|anthropic_api_key|"
    r"openrouter_api_key|api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"auth[_-]?token|bearer[_-]?token|authorization|cookie|set[_-]?cookie|"
    r"private[_-]?key|client[_-]?secret|secret[_-]?key|passwd|password)$",
    re.IGNORECASE,
)

_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{12,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"ghp_[A-Za-z0-9]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED_GH_PAT]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=\-]{16,}"), "Bearer [REDACTED]"),
    (
        re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
        "[REDACTED_JWT]",
    ),
)

_ENV_ASSIGN_RE = re.compile(
    r"(?i)\b(MOONSHOT_API_KEY|KIMI_API_KEY|OPENAI_API_KEY|ANTHROPIC_API_KEY|OPENROUTER_API_KEY|"
    r"access_token|refresh_token|id_token|api_key)\b(\s*[=:]\s*)(['\"]?)([^\s'\",;}\]\r\n]+)(\3)"
)

_HEADER_SECRET_RE = re.compile(
    r"(?i)\b(authorization|cookie|set-cookie)(\s*:\s*)([^\r\n;}\]\"']+)"
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _sanitize_pool_name(pool_id: str | None) -> str:
    raw = str(pool_id or "unknown").strip().lower()
    cleaned = re.sub(r"[^a-z0-9_\-]+", "_", raw).strip("_")
    return cleaned or "unknown"


def redact_string(text: str) -> tuple[str, int]:
    """Scrub secret tokens and credential assignments from a string, preserving SHA-256 hex digests."""
    if not text or _SHA256_HEX_RE.match(text):
        return text, 0

    hits = 0
    s = text

    # If the string itself encodes a JSON object/array (e.g. tool call arguments/output),
    # recursively redact sensitive keys/values inside it without breaking JSON syntax.
    stripped = s.strip()
    if (stripped.startswith("{") and stripped.endswith("}")) or (
        stripped.startswith("[") and stripped.endswith("]")
    ):
        try:
            nested = json.loads(s)
        except ValueError:
            nested = None
        if isinstance(nested, (dict, list)):
            redacted_nested, sub_hits = redact_json_value(nested)
            if sub_hits > 0:
                return json.dumps(redacted_nested, ensure_ascii=False), sub_hits

    for pat, repl in _TOKEN_PATTERNS:
        s, n = pat.subn(repl, s)
        hits += n

    def _replace_env(match: re.Match[str]) -> str:
        nonlocal hits
        val = match.group(4)
        if val in ("[REDACTED]", "[REDACTED_API_KEY]", "[REDACTED_JWT]", "[REDACTED_GH_TOKEN]", "[REDACTED_GH_PAT]"):
            return match.group(0)
        hits += 1
        return f"{match.group(1)}{match.group(2)}{match.group(3)}[REDACTED]{match.group(5)}"

    s = _ENV_ASSIGN_RE.sub(_replace_env, s)

    def _replace_header(match: re.Match[str]) -> str:
        nonlocal hits
        val = match.group(3).strip()
        if val in ("[REDACTED]", "Bearer [REDACTED]") or not val:
            return match.group(0)
        hits += 1
        return f"{match.group(1)}{match.group(2)}[REDACTED]"

    s = _HEADER_SECRET_RE.sub(_replace_header, s)
    return s, hits


def redact_json_value(obj: Any) -> tuple[Any, int]:
    """Recursively redact secrets in parsed JSON while preserving structure and IDs."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        total_hits = 0
        for k, v in obj.items():
            ks = str(k)
            if _SENSITIVE_KEY_RE.match(ks):
                if v is None or v == "" or v == "[REDACTED]":
                    out[ks] = v
                else:
                    out[ks] = "[REDACTED]"
                    total_hits += 1
            else:
                new_v, sub_hits = redact_json_value(v)
                out[ks] = new_v
                total_hits += sub_hits
        return out, total_hits
    if isinstance(obj, list):
        out_list: list[Any] = []
        total_hits = 0
        for item in obj:
            new_item, sub_hits = redact_json_value(item)
            out_list.append(new_item)
            total_hits += sub_hits
        return out_list, total_hits
    if isinstance(obj, str):
        return redact_string(obj)
    return obj, 0


def locate_rollout_for_export(
    state_dir: Path,
    thread_id: str,
    recorded_path: str | None,
) -> Path | None:
    """Locate a rollout JSONL during EXPORT ONLY (searches state_dir and host pool dirs)."""
    if not thread_id:
        return None
    if recorded_path:
        cand = Path(recorded_path)
        if cand.is_file():
            return cand
    search_roots: list[Path] = [
        state_dir / "rollouts",
        state_dir / "codex_home_kimi" / "sessions",
        state_dir / "threads" / "codex_home_kimi" / "sessions",
        state_dir / "codex_home_oauth" / "sessions",
        state_dir / "threads" / "codex_home_oauth" / "sessions",
    ]
    for base in (state_dir, state_dir / "threads"):
        if base.is_dir():
            for match_dir in sorted(base.glob("codex*/sessions")):
                if match_dir not in search_roots:
                    search_roots.append(match_dir)
    search_roots.extend((
        Path.home() / ".codex-gx" / "sessions",
        Path.home() / ".codex" / "sessions",
    ))
    for root in search_roots:
        if root.is_dir():
            for match in sorted(root.rglob(f"rollout-*-{thread_id}.jsonl")):
                if match.is_file():
                    return match
    return None


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _table_cols(conn: sqlite3.Connection, name: str) -> set[str]:
    if not _has_table(conn, name):
        return set()
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({name})")}


def _snapshot_sqlite_db(src_db: Path, dst_db: Path) -> None:
    """Create a clean standalone SQLite snapshot using .backup() (folds WAL/SHM cleanly)."""
    if dst_db.exists():
        dst_db.unlink()
    for sidecar in (dst_db.with_name(dst_db.name + "-wal"), dst_db.with_name(dst_db.name + "-shm")):
        if sidecar.exists():
            sidecar.unlink()
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    try:
        dst_conn = sqlite3.connect(str(dst_db))
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            # Transition destination snapshot from WAL -> DELETE so the exported
            # single-file gx.db is truly self-contained and never spawns -wal/-shm
            # sidecars when opened read-only during offline replay.
            dst_conn.execute("PRAGMA journal_mode=DELETE")
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    for sidecar in (dst_db.with_name(dst_db.name + "-wal"), dst_db.with_name(dst_db.name + "-shm")):
        if sidecar.exists():
            sidecar.unlink()


def export_run_audit_bundle(
    state_dir: Path,
    run_id: str,
    out_dir: Path,
    *,
    tar_gz: Path | None = None,
) -> dict[str, Any]:
    """Export a standalone portable replay audit bundle for a single run_id."""
    state_dir = Path(state_dir).expanduser().resolve()
    out_dir = Path(out_dir).expanduser().resolve()
    src_db = state_dir / "gx.db"
    if not src_db.is_file():
        raise FileNotFoundError(f"Source gx.db not found at {src_db}")
    if out_dir == state_dir or _is_within(out_dir, state_dir):
        raise ValueError(f"Output directory {out_dir} must not be inside or equal to state_dir {state_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)
    dst_db = out_dir / "gx.db"

    # 1. Clean read-only snapshot via sqlite3 .backup() (left untouched/immutable afterwards!)
    _snapshot_sqlite_db(src_db, dst_db)
    db_sha256 = sha256_file(dst_db)

    file_sha256s: dict[str, str] = {"gx.db": db_sha256}
    rollouts_manifest: list[dict[str, Any]] = []
    total_redaction_hits = 0

    conn = sqlite3.connect(f"file:{dst_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        run_exists = conn.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run_exists is None:
            avail = [str(r[0]) for r in conn.execute("SELECT run_id FROM runs ORDER BY run_id")]
            raise ValueError(f"run_id {run_id!r} not found in gx.db (available: {avail})")

        # 2. Copy all artifacts belonging to run_id preserving exact namespace/rel_path & verifying SHA-256
        art_cols = _table_cols(conn, "artifacts")
        pub_col = "published" if "published" in art_cols else "1 AS published"
        art_rows = [
            dict(r) for r in conn.execute(
                f"SELECT artifact_ref, namespace, rel_path, sha256, {pub_col} "
                f"FROM artifacts WHERE run_id=? ORDER BY rowid",
                (run_id,),
            )
        ]
        src_art_root = state_dir / "artifacts"
        dst_art_root = out_dir / "artifacts"
        artifact_count = 0
        for row in art_rows:
            ns = str(row["namespace"])
            rel = str(row["rel_path"])
            src_p = src_art_root / ns / rel
            if not _is_within(src_p, src_art_root):
                raise ValueError(f"Artifact {row['artifact_ref']} escapes source artifacts directory: {ns}/{rel}")
            if not src_p.is_file():
                if int(row.get("published", 1)) == 1:
                    raise FileNotFoundError(
                        f"Published artifact {row['artifact_ref']} missing on disk: {src_p}"
                    )
                continue
            dst_p = dst_art_root / ns / rel
            if not _is_within(dst_p, dst_art_root):
                raise ValueError(f"Artifact {row['artifact_ref']} escapes destination artifacts directory: {ns}/{rel}")
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_p, dst_p)
            actual_sha = sha256_file(dst_p)
            expected_sha = str(row.get("sha256") or "")
            if expected_sha and actual_sha != expected_sha:
                raise ValueError(
                    f"SHA-256 mismatch while exporting artifact {row['artifact_ref']} ({ns}/{rel}): "
                    f"copied={actual_sha} db={expected_sha}"
                )
            rel_bundle_path = str(dst_p.relative_to(out_dir).as_posix())
            file_sha256s[rel_bundle_path] = actual_sha
            artifact_count += 1

        # 3. Collect all threads referenced by p0_roots / p0_root_turn_usage / p0_native_child_meters for run_id
        thread_pool_map: dict[str, str] = {}
        required_threads: set[str] = set()
        if _has_table(conn, "p0_roots"):
            rcols = _table_cols(conn, "p0_roots")
            pool_expr = "pool_id" if "pool_id" in rcols else "NULL AS pool_id"
            for r in conn.execute(
                f"SELECT thread_id, {pool_expr} FROM p0_roots WHERE run_id=? AND thread_id IS NOT NULL ORDER BY rowid",
                (run_id,),
            ):
                tid = str(r["thread_id"])
                thread_pool_map[tid] = _sanitize_pool_name(r["pool_id"])

        if _has_table(conn, "p0_root_turn_usage") and _has_table(conn, "p0_roots"):
            for r in conn.execute(
                "SELECT DISTINCT u.thread_id, u.terminal_status "
                "FROM p0_root_turn_usage u JOIN p0_roots r ON r.thread_id = u.thread_id "
                "WHERE r.run_id=?",
                (run_id,),
            ):
                tid = str(r["thread_id"])
                thread_pool_map.setdefault(tid, "unknown")
                if str(r["terminal_status"] or "") in ("completed", "interrupted"):
                    required_threads.add(tid)

        if _has_table(conn, "p0_native_child_meters"):
            for r in conn.execute(
                "SELECT child_id, root_id, parent_id FROM p0_native_child_meters WHERE run_id=? ORDER BY rowid",
                (run_id,),
            ):
                cid = str(r["child_id"])
                parent_pool = (
                    thread_pool_map.get(str(r["root_id"] or ""))
                    or thread_pool_map.get(str(r["parent_id"] or ""))
                    or "subagent"
                )
                thread_pool_map[cid] = parent_pool
                required_threads.add(cid)

        host_histories: dict[str, str] = {}
        if _has_table(conn, "p0_usage_host_histories"):
            hh_cols = _table_cols(conn, "p0_usage_host_histories")
            if "run_id" in hh_cols:
                for r in conn.execute(
                    "SELECT thread_id, path FROM p0_usage_host_histories WHERE run_id=? AND path IS NOT NULL",
                    (run_id,),
                ):
                    host_histories[str(r["thread_id"])] = str(r["path"])
            elif thread_pool_map:
                tids = sorted(thread_pool_map)
                ph = ",".join("?" for _ in tids)
                for r in conn.execute(
                    f"SELECT thread_id, path FROM p0_usage_host_histories WHERE path IS NOT NULL AND thread_id IN ({ph})",
                    tuple(tids),
                ):
                    host_histories[str(r["thread_id"])] = str(r["path"])
    finally:
        conn.close()

    # 4. Copy & strictly redact every rollout JSONL for run_id into <out_dir>/rollouts/<pool_id>/<filename>
    for tid in sorted(thread_pool_map):
        pool_dir = thread_pool_map[tid]
        src_rollout = locate_rollout_for_export(state_dir, tid, host_histories.get(tid))
        if src_rollout is None:
            if tid in required_threads:
                raise FileNotFoundError(
                    f"Required rollout JSONL for thread {tid} (run {run_id}) not found in state_dir or host pools"
                )
            continue

        dst_rollout = out_dir / "rollouts" / pool_dir / src_rollout.name
        dst_rollout.parent.mkdir(parents=True, exist_ok=True)

        file_hits = 0
        out_lines: list[str] = []
        with src_rollout.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                if not raw_line.strip():
                    continue
                try:
                    parsed = json.loads(raw_line)
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid JSON at {src_rollout}:{lineno} while exporting rollout for {tid}: {exc}"
                    ) from exc
                redacted_obj, line_hits = redact_json_value(parsed)
                file_hits += line_hits
                out_lines.append(json.dumps(redacted_obj, ensure_ascii=False, separators=(",", ":")))

        dst_rollout.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")

        # Verify every line of the exported rollout parses cleanly as valid JSON!
        verified_lines = 0
        with dst_rollout.open("r", encoding="utf-8") as vfh:
            for vno, vline in enumerate(vfh, start=1):
                if not vline.strip():
                    continue
                try:
                    json.loads(vline)
                except ValueError as exc:
                    raise ValueError(
                        f"Post-redaction JSON verification failed at {dst_rollout}:{vno}: {exc}"
                    ) from exc
                verified_lines += 1

        r_sha = sha256_file(dst_rollout)
        rel_r = str(dst_rollout.relative_to(out_dir).as_posix())
        file_sha256s[rel_r] = r_sha
        total_redaction_hits += file_hits
        rollouts_manifest.append({
            "thread_id": tid,
            "pool_id": pool_dir,
            "rel_path": rel_r,
            "sha256": r_sha,
            "redaction_hits": file_hits,
            "lines_verified": verified_lines,
        })

    # 5. Copy research/<run_id>/result.json if present (with secret redaction)
    src_rjson = state_dir / "research" / run_id / "result.json"
    if src_rjson.is_file():
        dst_rjson = out_dir / "research" / run_id / "result.json"
        dst_rjson.parent.mkdir(parents=True, exist_ok=True)
        parsed_r = json.loads(src_rjson.read_text(encoding="utf-8", errors="replace"))
        redacted_r, r_hits = redact_json_value(parsed_r)
        total_redaction_hits += r_hits
        dst_rjson.write_text(json.dumps(redacted_r, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        rel_rj = str(dst_rjson.relative_to(out_dir).as_posix())
        file_sha256s[rel_rj] = sha256_file(dst_rjson)

    # Confirm gx.db was never modified after .backup()
    assert sha256_file(dst_db) == db_sha256, "gx.db snapshot SHA-256 unexpectedly changed during export"

    # 6. Write bundle_manifest.json
    manifest: dict[str, Any] = {
        "schema": "gx.portable_replay_bundle/1",
        "run_id": run_id,
        "exported_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "db_sha256": db_sha256,
        "artifact_count": artifact_count,
        "rollout_count": len(rollouts_manifest),
        "rollouts": rollouts_manifest,
        "redaction_applied": True,
        "redaction_hits_count": total_redaction_hits,
        "file_sha256s": dict(sorted(file_sha256s.items())),
    }
    manifest_path = out_dir / "bundle_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # 7. Optional tar.gz packing
    if tar_gz is not None:
        tar_path = Path(tar_gz).expanduser().resolve()
        tar_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_path, "w:gz") as tf:
            for fp in sorted(out_dir.rglob("*")):
                if fp.is_file():
                    tf.add(fp, arcname=str(fp.relative_to(out_dir).as_posix()))

    return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state", required=True, type=Path, help="Path to source GX workspace directory")
    ap.add_argument("--run-id", required=True, help="Single run_id to export")
    ap.add_argument("--out", required=True, type=Path, help="Destination directory for portable replay bundle")
    ap.add_argument("--tar-gz", default=None, type=Path, help="Optional output .tar.gz archive path")
    args = ap.parse_args()
    manifest = export_run_audit_bundle(
        args.state,
        args.run_id,
        args.out,
        tar_gz=args.tar_gz,
    )
    print(json.dumps(manifest, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
