"""Peripheral R15-governed cross-project Study Card memory service (0 core bloat, fail-closed live validation).

Design invariants (enforcing TRUST_BOUNDARY.md + R15):
  - Study Cards are compact discovery indices (<= 2048 B UTF-8, 0o700 dir / 0o600 files, signed `card_sha256`).
  - Never upgrades unverified turn-captured notes into `SUPPORTED` facts (verdict/status ALWAYS read from live SQLite).
  - Never overwrites a `published_milestone` card's notes with an unverified turn summary or a blocked publication.
  - Validates EVERY recalled card at LIVE HEAD (`watermark_event_id=None`) against `source_run`, ALL transitive
    descendant continuation runs (`continued_from`), ALL live inputs/jobs/`job.reused`/`exec.completed` outputs,
    deliverables, and multi-hop external cache producers (with descendant propagation in `evidence.py`).
  - Never exposes host absolute paths or `objects/blobs` paths in recalled records; completely disabled (both read
    and write) for `blind=True` seats, `GX_HELDOUT_RUN=1`, `GX_AUTO_REUSE=0`, or `GX_STUDY_MEMORY=0`.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Mapping
from urllib.parse import quote as _url_quote
import uuid

from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.store import Store, strict_json_loads
from gx_core.v3.evidence import (
    collect_provenance_graph,
    decode_retraction_graph,
    descendant_runs,
    fold,
    resolve_retraction,
    scan_all_events,
)

MAX_CARD_BYTES = 2048
_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:])(?:/[A-Za-z0-9._-]+){2,}/?")
_BLOB_PATH_RE = re.compile(r"objects/blobs/[0-9a-f]{2}/[0-9a-f]{64}", re.IGNORECASE)


def _canon_bytes(obj: Mapping[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sanitize_notes(text: str) -> str:
    """Redact absolute filesystem paths and CAS blob paths before storing or recalling notes."""
    if not text:
        return ""
    s = _BLOB_PATH_RE.sub("<cas-blob>", str(text))
    s = _ABS_PATH_RE.sub("<path>", s)
    return " ".join(s.split())


def _studies_dir(station_home: Path | str | None = None) -> Path | None:
    if (
        os.environ.get("GX_HELDOUT_RUN") == "1"
        or os.environ.get("GX_STUDY_MEMORY") == "0"
        or os.environ.get("GX_AUTO_REUSE") == "0"
    ):
        return None
    raw = str(station_home) if station_home is not None else (os.environ.get("GX_STATION_HOME") or "")
    if not raw.strip():
        return None
    return Path(raw).expanduser().resolve() / "station_memory" / "studies"


def _extract_compact_notes(work_dir: Path | None, milestone_report: str | None = None) -> str:
    """Extract compact, sanitized diagnostic notes from milestone text or out/*summary*.json."""
    parts: list[str] = []
    if milestone_report and milestone_report.strip():
        lines = [ln.strip() for ln in milestone_report.splitlines() if ln.strip() and not ln.strip().startswith("```")]
        parts.append(" | ".join(lines[:4])[:480])
    if work_dir is not None and (out_d := work_dir / "out").is_dir():
        for fp in sorted(out_d.glob("*summary*.json"))[:2]:
            try:
                if fp.is_symlink() or fp.stat().st_size > 262_144:
                    continue
                doc = strict_json_loads(fp.read_bytes(), require_object=True)
            except Exception:
                continue
            for key in ("key_findings", "hypotheses_falsified", "falsified_hypotheses", "failure_modes", "warnings", "limitations", "caveats", "summary"):
                val = doc.get(key)
                if not val:
                    continue
                if isinstance(val, str):
                    parts.append(f"{key}: {val[:200]}")
                elif isinstance(val, list):
                    items = [str(x)[:120] for x in val[:3] if x]
                    if items:
                        parts.append(f"{key}: {'; '.join(items)}")
                elif isinstance(val, Mapping):
                    kv = [f"{k}={str(v)[:60]}" for k, v in list(val.items())[:3]]
                    if kv:
                        parts.append(f"{key}: {', '.join(kv)}")
    return _sanitize_notes(" ; ".join(p.strip() for p in parts if p.strip()))[:700]


def _collect_run_anchors(store: Store, run_id: str) -> tuple[list[dict[str, str]], list[str], list[dict[str, Any]], dict[str, Any] | None]:
    """Collect sealed input refs (preserving ancestor origin_run), succeeded jobs, method summaries, and latest milestone."""
    in_refs: dict[tuple[str, str], dict[str, str]] = {}
    reused_methods: list[dict[str, Any]] = []
    for ev in scan_all_events(store, run_id):
        k = ev["kind"]
        p = ev.get("payload") or {}
        if k in ("source.acquired", "source.materialized"):
            ref = str(p.get("ref") or ev.get("subject_id") or "").strip()
            sha = str(p.get("sha256") or "").strip()
            orun = str(p.get("origin_run") or run_id).strip() or run_id
            name = Path(str(p.get("name") or p.get("rel_path") or p.get("source_id") or ref)).name[:64]
            if ref and sha:
                ent = {"name": name, "ref": ref, "sha256": sha}
                if orun != run_id:
                    ent["origin_run"] = orun
                in_refs[(orun, ref)] = ent
        elif k == "job.reused":
            cap = str(p.get("capability_version") or p.get("method_id") or "").strip()
            if cap:
                reused_methods.append({"method": cap, "status": "REUSED"})

    for row in store.conn.execute(
        "SELECT ref, sha256, origin_ref FROM artifacts WHERE run_id=? AND object_type='gx.local_input/1' ORDER BY rowid ASC",
        (run_id,),
    ).fetchall():
        ref = str(row["ref"])
        if (run_id, ref) not in in_refs:
            nm = Path(str(row["origin_ref"] or ref).split(":")[-1]).name[:64]
            in_refs[(run_id, ref)] = {"name": nm, "ref": ref, "sha256": str(row["sha256"])}

    job_ids: list[str] = []
    methods_used: list[dict[str, Any]] = []
    for jr in store.conn.execute(
        "SELECT job_id, status, resources_json FROM jobs WHERE run_id=? ORDER BY rowid ASC",
        (run_id,),
    ).fetchall():
        jid, st = str(jr["job_id"]), str(jr["status"])
        cap = ""
        if jr["resources_json"]:
            try:
                cap = str(strict_json_loads(jr["resources_json"], require_object=True).get("capability_version") or "")
            except Exception:
                cap = ""
        if st == "SUCCEEDED":
            job_ids.append(jid)
        methods_used.append({"method": cap or jid, "status": st})
    methods_used.extend(reused_methods)

    ms_row = store.conn.execute(
        "SELECT event_id, payload_json FROM events WHERE run_id=? AND kind='milestone.sealed' ORDER BY event_id DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    milestone: dict[str, Any] | None = None
    if ms_row is not None:
        mp = strict_json_loads(ms_row["payload_json"], require_object=True)
        milestone = {
            "event_id": int(ms_row["event_id"]),
            "report_ref": str(mp.get("report_ref") or ""),
            "claim_verdict": mp.get("claim_verdict"),
            "verification_tier": mp.get("verification_tier"),
            "issue": str(mp.get("issue") or "default"),
        }
    return list(in_refs.values())[:12], job_ids[:20], methods_used[:12], milestone


def _trim_utf8_chars(text: str, excess_bytes: int) -> str:
    """Trim UTF-8 text smoothly to shed at least `excess_bytes` without over-stripping multi-byte chars."""
    if excess_bytes <= 0 or not text:
        return text
    raw = text.encode("utf-8")
    target = max(0, len(raw) - excess_bytes - 16)
    if target <= 0:
        return ""
    return raw[:target].decode("utf-8", errors="ignore").rstrip()


def write_study_card(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    work_dir: Path | None = None,
    deliverables: Mapping[str, str] | None = None,
    milestone_report: str | None = None,
    station_home: Path | str | None = None,
) -> Path | None:
    """Atomically write a <=2048 B signed Study Card without downgrading or clobbering published milestones."""
    sdir = _studies_dir(station_home)
    if sdir is None:
        return None
    try:
        sdir.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(sdir.parent, 0o700)
        sdir.mkdir(parents=True, exist_ok=True)
        os.chmod(sdir, 0o700)
    except OSError:
        return None

    in_refs, job_ids, methods_used, milestone = _collect_run_anchors(store, run_id)
    if not (in_refs or job_ids or methods_used or milestone or deliverables):
        return None

    card_path = sdir / f"{run_id}.json"
    existing_ms: dict[str, Any] | None = None
    existing_notes = ""
    if card_path.is_file() and not card_path.is_symlink():
        try:
            old = strict_json_loads(card_path.read_bytes(), require_object=True)
            if isinstance(old.get("milestone"), Mapping) and old["milestone"].get("report_ref"):
                existing_ms = dict(old["milestone"])
                existing_notes = _sanitize_notes(str(old.get("notes") or ""))
        except Exception:
            pass

    eff_ms = milestone or existing_ms
    # Never let an ordinary turn capture clobber an already-published milestone's notes!
    if (
        existing_ms is not None
        and not milestone_report
        and (milestone is None or milestone.get("report_ref") == existing_ms.get("report_ref"))
    ):
        notes = existing_notes
    else:
        notes = _extract_compact_notes(work_dir, milestone_report=milestone_report)

    deliv_list = [{"name": Path(k).name[:48], "ref": str(v)} for k, v in list((deliverables or {}).items())[:8]]
    ver_status = "published_milestone" if (eff_ms and eff_ms.get("report_ref")) else "unverified_prior_note"
    unsigned: dict[str, Any] = {
        "schema": "gx.study_card/1",
        "created_ts": int(time.time()),
        "origin": {"source_db": str(store.path.resolve()), "source_run": run_id},
        "verification_status": ver_status,
        "input_refs": in_refs,
        "job_ids": job_ids,
        "methods_used": methods_used,
        **({"milestone": eff_ms} if eff_ms else {}),
        **({"deliverables": deliv_list} if deliv_list else {}),
        **({"notes": notes} if notes else {}),
    }

    def _sign(doc: dict[str, Any]) -> bytes:
        sig = hashlib.sha256(_canon_bytes(doc)).hexdigest()
        return _canon_bytes({**doc, "card_sha256": sig})

    # Strictly enforce serialized UTF-8 byte budget <= MAX_CARD_BYTES (2048 B).
    # Safe to trim card summary lists because `verify_study_card_live` always verifies ALL live DB anchors!
    raw_bytes = _sign(unsigned)
    while len(raw_bytes) > MAX_CARD_BYTES and unsigned.get("notes"):
        trimmed = _trim_utf8_chars(str(unsigned["notes"]), len(raw_bytes) - MAX_CARD_BYTES)
        if not trimmed or len(trimmed) >= len(str(unsigned["notes"])):
            unsigned.pop("notes", None)
        else:
            unsigned["notes"] = trimmed
        raw_bytes = _sign(unsigned)
    if len(raw_bytes) > MAX_CARD_BYTES:
        unsigned.pop("deliverables", None)
        unsigned["methods_used"] = list(unsigned.get("methods_used") or ())[:4]
        raw_bytes = _sign(unsigned)
    while len(raw_bytes) > MAX_CARD_BYTES and len(unsigned.get("job_ids") or ()) > 1:
        unsigned["job_ids"] = list(unsigned["job_ids"])[:-1]
        raw_bytes = _sign(unsigned)
    while len(raw_bytes) > MAX_CARD_BYTES and len(unsigned.get("input_refs") or ()) > 2:
        unsigned["input_refs"] = list(unsigned["input_refs"])[:-1]
        raw_bytes = _sign(unsigned)
    if len(raw_bytes) > MAX_CARD_BYTES:
        unsigned["methods_used"] = []
        unsigned["job_ids"] = []
        unsigned["input_refs"] = list(unsigned.get("input_refs") or ())[:1]
        raw_bytes = _sign(unsigned)
    if len(raw_bytes) > MAX_CARD_BYTES:
        try:
            card_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    tmp = sdir / f".{run_id}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw_bytes)
        finally:
            os.close(fd)
        os.replace(tmp, card_path)
        return card_path
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def verify_study_card_live(card: Mapping[str, Any]) -> tuple[str, list[str], dict[str, Any]]:
    """Fail-closed live-head R15 validator covering `source_run`, ALL live anchors, descendants & external origins."""
    if card.get("schema") != "gx.study_card/1":
        return "UNASSESSED", ["invalid_study_card_schema"], {}
    sig = str(card.get("card_sha256") or "")
    unsigned = {k: v for k, v in card.items() if k != "card_sha256"}
    try:
        full_bytes = _canon_bytes(card)
        if len(full_bytes) > MAX_CARD_BYTES:
            return "UNASSESSED", ["study_card_oversized"], {}
        if not sig or hashlib.sha256(_canon_bytes(unsigned)).hexdigest() != sig:
            return "UNASSESSED", ["study_card_sha_mismatch"], {}
    except Exception:
        return "UNASSESSED", ["study_card_encode_error"], {}

    orig = card.get("origin")
    if not isinstance(orig, Mapping):
        return "UNASSESSED", ["missing_origin"], {}
    src_db_raw, src_run = str(orig.get("source_db") or ""), str(orig.get("source_run") or "")
    if not (src_db_raw and src_run):
        return "UNASSESSED", ["incomplete_origin"], {}
    src_db = Path(src_db_raw)
    objs_dir = src_db.parent / "objects"
    blobs_dir = objs_dir / "blobs"
    if (
        not src_db.is_absolute()
        or src_db.is_symlink()
        or not src_db.is_file()
        or objs_dir.is_symlink()
        or blobs_dir.is_symlink()
        or not blobs_dir.is_dir()
    ):
        return "UNASSESSED", ["source_db_missing_or_unsafe"], {}

    ro_conn: sqlite3.Connection | None = None
    try:
        ro_conn = sqlite3.connect(f"file:{_url_quote(str(src_db), safe='/')}?mode=ro", uri=True, timeout=5.0)
        ro_conn.row_factory = sqlite3.Row
        src_store = Store(src_db, ro_conn)
        src_arts = ArtifactStore(src_store, objs_dir)
        if not ro_conn.execute("SELECT 1 FROM runs WHERE run_id=?", (src_run,)).fetchone():
            return "UNASSESSED", ["source_run_missing"], {}

        desc_runs = descendant_runs(ro_conn, src_run)
        # Validate at LIVE HEAD across source_run + all transitive descendants + recursive external origins!
        graph = collect_provenance_graph(src_store, src_arts, [src_run, *desc_runs], watermark_event_id=None)
        brd = fold(graph["all_evs"], watermark_event_id=None, primary_run_id=src_run)
        r_src, r_ref, d_par, d_row = decode_retraction_graph(brd)

        check_edges: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str]] = set()

        def _add_edge(orun: str, ref: str) -> None:
            key = (orun, ref)
            if ref and key not in seen_edges:
                seen_edges.add(key)
                check_edges.append({"origin_run": orun, "ref": ref})

        # 1. Verify card-listed input refs (respecting ancestor origin_run on continuations)
        for ent in card.get("input_refs") or ():
            if isinstance(ent, Mapping) and ent.get("ref"):
                ref_i = str(ent["ref"])
                orun_i = str(ent.get("origin_run") or src_run)
                art_i = src_arts.verify(ref_i, run_id=orun_i)
                if ent.get("sha256") and art_i.sha256 != str(ent["sha256"]):
                    return "UNASSESSED", [f"input_blob_tampered:{ref_i}"], {}
                _add_edge(orun_i, ref_i)

        # 2. Verify ALL live source inputs, job.reused outputs, and exec.completed sealed_outputs in src_run!
        for ev in scan_all_events(src_store, src_run):
            ek = ev["kind"]
            ep = ev.get("payload") or {}
            if ek in ("source.acquired", "source.materialized"):
                ref_i = str(ep.get("ref") or ev.get("subject_id") or "").strip()
                orun_i = str(ep.get("origin_run") or src_run).strip() or src_run
                if ref_i:
                    src_arts.verify(ref_i, run_id=orun_i)
                    _add_edge(orun_i, ref_i)
            elif ek == "job.reused":
                outs = ep.get("outputs") if isinstance(ep.get("outputs"), Mapping) else {}
                for ent in outs.values():
                    rref = str(ent.get("artifact_ref") or ent.get("ref") or "") if isinstance(ent, Mapping) else str(ent or "")
                    if rref:
                        src_arts.verify(rref, run_id=src_run)
                        _add_edge(src_run, rref)
                if ep.get("ref"):
                    rref = str(ep["ref"])
                    if not ep.get("item_cache_job"):
                        src_arts.verify(rref, run_id=src_run)
                    _add_edge(src_run, rref)
            elif ek == "exec.completed":
                for so in ep.get("sealed_outputs") or ():
                    if isinstance(so, Mapping) and so.get("ref"):
                        sref = str(so["ref"])
                        src_arts.verify(sref, run_id=src_run)
                        _add_edge(src_run, sref)
        for row in ro_conn.execute(
            "SELECT ref FROM artifacts WHERE run_id=? AND object_type='gx.local_input/1'",
            (src_run,),
        ).fetchall():
            lref = str(row["ref"])
            src_arts.verify(lref, run_id=src_run)
            _add_edge(src_run, lref)

        # 3. Verify card-listed deliverables
        for dent in card.get("deliverables") or ():
            if isinstance(dent, Mapping) and dent.get("ref"):
                dref = str(dent["ref"])
                src_arts.verify(dref, run_id=src_run)
                _add_edge(src_run, dref)

        # 4. Verify live milestone.sealed events (never trust static card verdict/tier!)
        live_ms_rows = ro_conn.execute(
            "SELECT event_id, payload_json FROM events WHERE run_id=? AND kind='milestone.sealed' ORDER BY event_id ASC",
            (src_run,),
        ).fetchall()
        live_ms_by_ref: dict[str, dict[str, Any]] = {}
        latest_ms: dict[str, Any] | None = None
        for mrow in live_ms_rows:
            mp = strict_json_loads(mrow["payload_json"], require_object=True)
            m_info = {
                "event_id": int(mrow["event_id"]),
                "report_ref": str(mp.get("report_ref") or ""),
                "claim_verdict": mp.get("claim_verdict"),
                "verification_tier": mp.get("verification_tier"),
                "issue": str(mp.get("issue") or "default"),
            }
            if m_info["report_ref"]:
                live_ms_by_ref[m_info["report_ref"]] = m_info
            latest_ms = m_info

        ms_card = card.get("milestone")
        ms_live: dict[str, Any] = {}
        if isinstance(ms_card, Mapping) and ms_card.get("report_ref"):
            mref = str(ms_card["report_ref"])
            if mref not in live_ms_by_ref:
                return "UNASSESSED", [f"milestone_event_missing:{mref}"], {}
            src_arts.verify(mref, run_id=src_run)
            _add_edge(src_run, mref)
            eff_live = latest_ms or live_ms_by_ref[mref]
            if eff_live["report_ref"] != mref:
                src_arts.verify(eff_live["report_ref"], run_id=src_run)
                _add_edge(src_run, eff_live["report_ref"])
            ms_live = {
                "claim_verdict": eff_live.get("claim_verdict"),
                "verification_tier": eff_live.get("verification_tier"),
                "issue": eff_live.get("issue"),
            }
            # Check descendant continuation runs for superseding milestones on the same issue
            for drun in desc_runs:
                for drow_m in ro_conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND kind='milestone.sealed' ORDER BY event_id ASC",
                    (drun,),
                ).fetchall():
                    dmp = strict_json_loads(drow_m["payload_json"], require_object=True)
                    d_issue = str(dmp.get("issue") or "default")
                    if d_issue == ms_live.get("issue") or dmp.get("claim_verdict") in ("REFUTED", "INCONCLUSIVE", "NEGATIVE"):
                        ms_live["claim_verdict"] = dmp.get("claim_verdict")
                        ms_live["verification_tier"] = dmp.get("verification_tier")
                        ms_live["superseded_by_run"] = drun
        elif card.get("verification_status") == "published_milestone":
            return "UNASSESSED", ["milestone_status_without_event"], {}

        # 5. Verify ALL card-listed jobs AND all live SUCCEEDED jobs in src_run (no [:20] gap!)
        card_jids = {str(j) for j in (card.get("job_ids") or ()) if j}
        live_jobs = {
            str(r["job_id"]): r
            for r in ro_conn.execute(
                "SELECT job_id, status, completion_ref FROM jobs WHERE run_id=?",
                (src_run,),
            ).fetchall()
        }
        for jid in card_jids:
            jrow = live_jobs.get(jid)
            if not jrow or str(jrow["status"]) != "SUCCEEDED" or not jrow["completion_ref"]:
                return "UNASSESSED", [f"job_invalid:{jid}"], {}
        for jid, jrow in live_jobs.items():
            if str(jrow["status"]) != "SUCCEEDED" or not jrow["completion_ref"]:
                continue
            _add_edge(src_run, f"job:{jid}")
            comp = src_arts.read_json(str(jrow["completion_ref"]), run_id=src_run)
            for cent in (comp.get("outputs") or {}).values():
                if isinstance(cent, Mapping) and cent.get("artifact_ref"):
                    oref = str(cent["artifact_ref"])
                    src_arts.verify(oref, run_id=src_run)
                    _add_edge(src_run, oref)

        if not check_edges:
            return "UNASSESSED", ["no_verifiable_anchors"], {}
        rstat, reasons = resolve_retraction(check_edges, r_src, r_ref, d_par, derived_row_parents=d_row)
        return rstat, reasons, ms_live
    except Exception as exc:
        return "UNASSESSED", [f"study_card_verify_error:{type(exc).__name__}"], {}
    finally:
        if ro_conn is not None:
            ro_conn.close()


def safe_write_study_card(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    work_dir: Path | None = None,
    deliverables: Mapping[str, str] | None = None,
    milestone_report: str | None = None,
    station_home: Path | str | None = None,
) -> Path | None:
    """Best-effort wrapper around `write_study_card` that never interrupts callers."""
    try:
        return write_study_card(
            store, artifacts, run_id, work_dir=work_dir, deliverables=deliverables,
            milestone_report=milestone_report, station_home=station_home,
        )
    except Exception:
        return None


def query_study_memory_for_run(
    store: Store,
    run_id: str,
    *,
    query: str | None = None,
    limit: int = 8,
    station_home: Path | str | None = None,
) -> dict[str, Any]:
    """Collect current run input hashes from SQLite and query live-R15-validated Study Cards."""
    cur_shas = {
        str(r["ref"]): str(r["sha256"])
        for r in store.conn.execute(
            "SELECT ref, sha256 FROM artifacts WHERE run_id=? AND object_type IN ('gx.local_input/1','gx.fetched/1','gx.continuation_data/1') ORDER BY rowid DESC LIMIT 32",
            (run_id,),
        ).fetchall()
    }
    for ev in scan_all_events(store, run_id):
        if ev["kind"] in ("source.acquired", "source.materialized") and ev["payload"].get("sha256"):
            cur_shas[str(ev["payload"].get("ref") or ev["event_id"])] = str(ev["payload"]["sha256"])
    return query_study_memory(
        current_run_id=run_id, current_input_shas=cur_shas, query=query, limit=limit, station_home=station_home,
    )


def query_study_memory(
    *,
    current_run_id: str,
    current_input_shas: Mapping[str, str] | None = None,
    query: str | None = None,
    limit: int = 8,
    station_home: Path | str | None = None,
) -> dict[str, Any]:
    """Recall live-R15-validated cross-project Study Cards (never leaks private paths or retracted claims)."""
    sdir = _studies_dir(station_home)
    if sdir is None or not sdir.is_dir():
        return {"kind": "memory", "studies": [], "suppressed_retracted": 0, "suppressed_unassessed": 0}

    cur_shas = set(str(v) for v in (current_input_shas or {}).values() if v)
    q_toks = [t for t in str(query or "").lower().split() if len(t) >= 2]
    scored: list[tuple[int, int, dict[str, Any]]] = []
    sup_ret = 0
    sup_una = 0

    for fp in sorted(sdir.glob("*.json"), reverse=True)[:100]:
        try:
            if fp.is_symlink() or not fp.is_file() or fp.stat().st_size > MAX_CARD_BYTES:
                if not fp.is_symlink() and fp.is_file():
                    sup_una += 1
                continue
            raw_b = fp.read_bytes()
        except OSError:
            continue
        if len(raw_b) > MAX_CARD_BYTES:
            sup_una += 1
            continue
        try:
            card = strict_json_loads(raw_b, require_object=True)
        except Exception:
            sup_una += 1
            continue
        orig = card.get("origin") if isinstance(card.get("origin"), Mapping) else {}
        srun = str(orig.get("source_run") or "")
        if not srun or srun == current_run_id:
            continue

        # Pre-rank relevance before opening source SQLite DB
        card_in_shas = {
            str(e.get("sha256") or ""): str(e.get("name") or "")
            for e in (card.get("input_refs") or ())
            if isinstance(e, Mapping) and e.get("sha256")
        }
        matched_inputs = [card_in_shas[s] for s in cur_shas if s in card_in_shas]
        blob = json.dumps({k: card.get(k) for k in ("methods_used", "notes", "input_refs", "deliverables")}, ensure_ascii=False).lower()
        q_hits = sum(1 for t in q_toks if t in blob)
        if q_toks and not matched_inputs and q_hits == 0:
            continue

        st, _reasons, ms_live = verify_study_card_live(card)
        if st == "RETRACTED":
            sup_ret += 1
            continue
        if st != "VALID":
            sup_una += 1
            continue

        ver_status = "published_milestone" if ms_live else "unverified_prior_note"
        score = len(matched_inputs) * 50 + q_hits * 10 + (5 if ver_status == "published_milestone" else 0)
        clean_notes = _sanitize_notes(str(card.get("notes") or ""))
        safe_card: dict[str, Any] = {
            "source_run": srun,
            "verification_status": ver_status,
            **(
                {
                    "scientific_verdict": ms_live.get("claim_verdict"),
                    "verification_tier": ms_live.get("verification_tier"),
                    **({"superseded_by_run": ms_live["superseded_by_run"]} if ms_live.get("superseded_by_run") else {}),
                }
                if ms_live
                else {}
            ),
            "matched_inputs": sorted(matched_inputs),
            "methods_used": list(card.get("methods_used") or ()),
            **({"deliverables": [d.get("name") for d in (card.get("deliverables") or ()) if isinstance(d, Mapping)]} if card.get("deliverables") else {}),
            **({"notes": clean_notes} if clean_notes else {}),
            "caveat": "Prior station study record (R15-valid); verify hypotheses against current workspace data before relying.",
        }
        scored.append((-score, -int(card.get("created_ts") or 0), safe_card))

    scored.sort(key=lambda x: (x[0], x[1]))
    return {
        "kind": "memory",
        "studies": [x[2] for x in scored[: max(1, int(limit))]],
        "suppressed_retracted": sup_ret,
        "suppressed_unassessed": sup_una,
    }
