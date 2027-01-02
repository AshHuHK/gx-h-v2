"""Peripheral linked-run continuation, ancestor materialization, watch observer & turn capture service."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable, Mapping, Sequence

from gx_core.domain import ids
from gx_core.v2.store import strict_json_loads
from gx_core.v3.evidence import fold_with_provenance, resolve_validity, scan_all_events
from gx_libs.services.shell_exec import guess_media_type as _guess_media_type


def _safe_file_matches_sha(path: Path, expected_sha: str) -> bool | None:
    try:
        if not path.exists():
            return False
        if not path.is_file():
            return None
        return True if (not expected_sha or hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha) else None
    except OSError:
        return None


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".gx_tmp.{os.getpid()}.{hashlib.sha256(data).hexdigest()[:12]}.part"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _safe_data_filename(orig_name: str) -> str:
    p = Path(orig_name or "data.bin")
    name = p.name or "data.bin"
    if len(name.encode("utf-8")) <= 200:
        return name
    sfx_b = p.suffix.encode("utf-8")[:40]
    safe_stem = p.stem.encode("utf-8")[: max(1, 195 - len(sfx_b))].decode("utf-8", errors="ignore") or "data"
    return f"{safe_stem}{sfx_b.decode('utf-8', errors='ignore')}"


def _reserved_rel_owners(events: list[dict[str, Any]]) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    for ev in events:
        if ev.get("kind") in ("source.acquired", "source.materialized") and (p := ev.get("payload") or {}).get("rel_path") and p.get("ref"):
            owners.setdefault(str(p["rel_path"]), set()).add(str(p["ref"]))
    return owners


def _materialize_acquisition(
    work_dir: Path, *, ref: str, orig_name: str, raw: bytes, sha: str,
    owners_map: dict[str, set[str]], claimed_rels: dict[str, str], preferred_rel: str | None = None,
) -> tuple[str | None, Path | None, str | None]:
    safe_name, last_err = _safe_data_filename(orig_name), None
    for rel in dict.fromkeys(r for r in (preferred_rel, f"data/{safe_name}", f"data/{ref}/{safe_name}") if r):
        if (owners_map.get(rel, set()) - {ref}) or claimed_rels.get(rel) not in (None, ref):
            continue
        dest = (work_dir / rel).resolve()
        if (state := _safe_file_matches_sha(dest, sha)) is None:
            last_err = f"path occupied or obstructed: {rel}"
            continue
        try:
            if state is False:
                _atomic_write_bytes(dest, raw)
            if _safe_file_matches_sha(dest, sha) is True:
                claimed_rels[rel] = ref
                owners_map.setdefault(rel, set()).add(ref)
                return rel, dest, None
            last_err = f"verification failed after write: {rel}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
    return None, None, last_err or "materialization path unavailable"


def _latest_mat_rel(all_evs: Sequence[Mapping[str, Any]], ref: str, fallback: str | None = None) -> str | None:
    return fallback or next((str(e["payload"]["rel_path"]) for e in reversed(all_evs) if e["kind"] == "source.materialized" and e["payload"].get("ref") == ref and e["payload"].get("rel_path")), None)


def _record_mat_binding_in_tx(
    store: Any, run_id: str, all_evs: list[dict[str, Any]], *,
    ref: str, source_id: str, sha_v: str, dest_p: Path, rel_p: str,
    origin_run: str | None = None, orig_name: str | None = None,
) -> bool:
    if any(ev["kind"] in ("source.acquired", "source.materialized") and ev["payload"].get("ref") == ref and ev["payload"].get("rel_path") == rel_p and ev["payload"].get("sha256") == sha_v for ev in all_evs):
        return False
    pay = {"origin_run": origin_run or run_id, "source_id": source_id, "ref": ref, "sha256": sha_v, "path": str(dest_p), "rel_path": rel_p, **({"orig_name": orig_name} if orig_name else {})}
    store.append(run_id, "source.materialized", "pi", pay, subject_id=ref)
    all_evs.append({"kind": "source.materialized", "payload": pay})
    return True


def _retraction_sets(board: dict[str, Any], chain_evs: Sequence[tuple[str, dict[str, Any]]]) -> tuple[set[str], set[tuple[str, str]]]:
    retr_refs = set(board.get("retracted_refs") or ())
    retr_sids: set[tuple[str, str]] = {tuple(str(x).split("::", 1)) if "::" in str(x) else ("", str(x)) for x in (board.get("retracted_sources") or ())}  # type: ignore[misc]
    for rid, ev in chain_evs:
        if ev["kind"] == "source.retracted":
            p = ev.get("payload") or {}
            orun = str(p.get("origin_run") or rid)
            if p.get("ref"):
                retr_refs.add(str(p["ref"]))
            if p.get("source_id"):
                retr_sids.add((orun, str(p["source_id"])))
    return retr_refs, retr_sids


def _is_source_retracted(orun: str, sid: str, ref: str, retr_refs: set[str], retr_sids: set[tuple[str, str]]) -> bool:
    return (ref in retr_refs) or (f"{orun}::{ref}" in retr_refs) or (bool(sid) and ((orun, sid) in retr_sids or ("", sid) in retr_sids))


def _finalize_mat_records(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for it in items:
        es = str(it.pop("_sha", "") or "")
        if it.get("path") and es and _safe_file_matches_sha(Path(str(it["path"])), es) is not True:
            it.update({"path": None, "rel_path": None, "materialization_unavailable": True})
    return items


def _mat_entry(name: str, ref: str, sid: str, sha: str, rel: str | None, dest: Path | None, err: str | None, *, reused: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"name": name, "path": str(dest) if dest else None, "rel_path": rel, "ref": ref, "source_id": sid, "_sha": sha}
    if reused is not None:
        out["reused_existing"] = reused
    if not (rel and dest):
        out.update({"materialization_unavailable": True, "error": err or "read via gx_find(ref=...)"})
    return out


def ingest_data_files(store: Any, artifacts: Any, run_id: str, work_dir: Path, data_files: Sequence[Path]) -> list[dict[str, Any]]:
    if not data_files:
        return []
    claimed_rels: dict[str, str] = {}
    ingested: list[dict[str, Any]] = []
    for src in data_files:
        raw = src.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        mt = _guess_media_type(src)
        prep = artifacts.prepare_bytes(raw)
        with store.tx():
            all_evs = scan_all_events(store, run_id)
            owners_map = _reserved_rel_owners(all_evs)
            matched = next((
                ev["payload"] for ev in all_evs
                if ev["kind"] == "source.acquired" and ev["payload"].get("sha256") == sha
                and ((str(ev["payload"]["origin_file"]) == str(src)) if ev["payload"].get("origin_file") else (ev["payload"].get("orig_name") == src.name))
            ), None)
            if matched is not None:
                m_ref, m_sid = str(matched["ref"]), str(matched["source_id"])
                rel, dest, err = _materialize_acquisition(work_dir, ref=m_ref, orig_name=src.name, raw=raw, sha=sha, owners_map=owners_map, claimed_rels=claimed_rels, preferred_rel=_latest_mat_rel(all_evs, m_ref, matched.get("rel_path")))
                if rel and dest:
                    _record_mat_binding_in_tx(store, run_id, all_evs, ref=m_ref, source_id=m_sid, sha_v=sha, dest_p=dest, rel_p=rel)
                ingested.append(_mat_entry(src.name, m_ref, m_sid, sha, rel, dest, err, reused=True))
                continue
            art = artifacts.register_prepared(run_id, prep, media_type=mt, object_type="gx.continuation_data/1", origin_ref=f"continue_data:{src.name}")
            src_id = f"data:{art.ref}"
            rel, dest, err = _materialize_acquisition(work_dir, ref=art.ref, orig_name=src.name, raw=raw, sha=sha, owners_map=owners_map, claimed_rels=claimed_rels)
            store.append(run_id, "source.acquired", "pi", {"origin_run": run_id, "source_id": src_id, "ref": art.ref, "sha256": sha, "path": str(dest) if dest else None, "rel_path": rel, "orig_name": src.name, "origin_file": str(src)}, subject_id=art.ref)
            ingested.append(_mat_entry(src.name, art.ref, src_id, sha, rel, dest, err, reused=False))
    return _finalize_mat_records(ingested)


def ensure_materialized_acquisitions(store: Any, artifacts: Any, run_id: str, work_dir: Path) -> list[dict[str, Any]]:
    """Verify or cleanly re-materialize prior PI acquisitions on resume via the exact same unified helper."""
    all_evs = scan_all_events(store, run_id)
    owners_map = _reserved_rel_owners(all_evs)
    claimed_rels: dict[str, str] = {}
    shown: list[dict[str, Any]] = []
    for ev in all_evs:
        ep = ev["payload"]
        if ev["kind"] != "source.acquired" or ev.get("actor") != "pi" or not (ep.get("rel_path") or ep.get("orig_name")):
            continue
        ref, sha, sid = str(ep.get("ref") or ""), str(ep.get("sha256") or ""), str(ep.get("source_id") or "")
        orig_name = str(ep.get("orig_name") or Path(str(ep.get("rel_path") or "data.bin")).name)
        try:
            raw = artifacts.blob_path(ref, run_id=run_id).read_bytes() if ref else b""
        except Exception as exc:
            shown.append(_mat_entry(orig_name, ref, sid, sha, None, None, f"{type(exc).__name__}: {exc}"))
            continue
        rel, dest, err = _materialize_acquisition(
            work_dir, ref=ref, orig_name=orig_name, raw=raw, sha=sha,
            owners_map=owners_map, claimed_rels=claimed_rels, preferred_rel=_latest_mat_rel(all_evs, ref, ep.get("rel_path")),
        )
        if rel and dest and rel != ep.get("rel_path") and ref and sha:
            with store.tx():
                _record_mat_binding_in_tx(store, run_id, all_evs, ref=ref, source_id=sid, sha_v=sha, dest_p=dest, rel_p=rel)
            all_evs.append({"kind": "source.materialized", "payload": {"ref": ref, "rel_path": rel, "sha256": sha}})
        shown.append(_mat_entry(orig_name, ref, sid, sha, rel, dest, err))
    return _finalize_mat_records(shown)


def materialize_ancestor_valid_sources(store: Any, artifacts: Any, run_id: str, work_dir: Path, anc_runs: Sequence[str]) -> str | None:
    """Materialize non-retracted ancestor sources into child work_dir/data/ (R15-safe, cleans newly retracted files on resume)."""
    if not anc_runs:
        return None
    rep_dst = work_dir / "prior_data" / "parent_report.md"
    try:
        board = fold_with_provenance(store, artifacts, run_id)
    except Exception:
        rep_dst.unlink(missing_ok=True)
        return None
    chain_evs = [(rid, ev) for rid in [run_id, *anc_runs] for ev in scan_all_events(store, rid)]
    retr_refs, retr_sids = _retraction_sets(board, chain_evs)
    cur_evs = [ev for rid, ev in chain_evs if rid == run_id]
    owners_map, claimed_rels, verified_refs = _reserved_rel_owners(cur_evs), {}, set()

    for ev in cur_evs:
        if ev["kind"] not in ("source.acquired", "source.materialized"):
            continue
        ep = ev.get("payload") or {}
        ref, sha, orun, sid, rel = str(ep.get("ref") or "").strip(), str(ep.get("sha256") or "").strip(), str(ep.get("origin_run") or run_id), str(ep.get("source_id") or ""), str(ep.get("rel_path") or "")
        if not ref:
            continue
        dest = (work_dir / rel).resolve() if rel else None
        is_inv = _is_source_retracted(orun, sid, ref, retr_refs, retr_sids)
        if not is_inv and ev["kind"] == "source.materialized" and sid.startswith("prior_out:"):
            try:
                is_inv = resolve_validity(store, artifacts, [run_id], [{"origin_run": orun, "ref": ref}])[0] != "VALID"
            except Exception:
                is_inv = True
        if ev["kind"] == "source.materialized" and is_inv:
            if dest is not None and dest.is_relative_to(work_dir) and _safe_file_matches_sha(dest, sha) is True:
                dest.unlink(missing_ok=True)
            continue
        if dest is not None and _safe_file_matches_sha(dest, sha) is True:
            verified_refs.add(ref)
            if rel:
                claimed_rels[rel] = ref

    for anc_rid in reversed(anc_runs):
        for ev in scan_all_events(store, anc_rid):
            if ev["kind"] != "source.acquired" or ev.get("actor") != "pi":
                continue
            ep = ev.get("payload") or {}
            ref, sha, orun, sid = str(ep.get("ref") or "").strip(), str(ep.get("sha256") or "").strip(), str(ep.get("origin_run") or anc_rid), str(ep.get("source_id") or "")
            if not ref or ref in verified_refs or _is_source_retracted(orun, sid, ref, retr_refs, retr_sids):
                continue
            orig_name = str(ep.get("orig_name") or Path(str(ep.get("rel_path") or "data.bin")).name)
            try:
                raw = artifacts.blob_path(ref, run_id=anc_rid).read_bytes()
            except Exception:
                continue
            rel, dest, _err = _materialize_acquisition(work_dir, ref=ref, orig_name=orig_name, raw=raw, sha=sha, owners_map=owners_map, claimed_rels=claimed_rels, preferred_rel=_latest_mat_rel(cur_evs, ref, ep.get("rel_path")))
            if rel and dest:
                verified_refs.add(ref)
                with store.tx():
                    _record_mat_binding_in_tx(store, run_id, cur_evs, ref=ref, source_id=sid or f"data:{ref}", sha_v=sha, dest_p=dest, rel_p=rel, origin_run=orun, orig_name=orig_name)

    parent_rid, latest_parent_outs, all_parent_out_shas = anc_runs[0], {}, {}
    for pev in scan_all_events(store, parent_rid):
        if pev["kind"] == "exec.completed":
            for sout in (pev.get("payload") or {}).get("sealed_outputs") or ():
                if not isinstance(sout, dict):
                    continue
                rpath, oref, osha, obytes = str(sout.get("path") or "").strip().replace("\\", "/"), str(sout.get("ref") or "").strip(), str(sout.get("sha256") or "").strip(), int(sout.get("bytes") or 0)
                if rpath.startswith("out/") and oref and ".." not in Path(rpath).parts:
                    latest_parent_outs[rpath] = (oref, osha, obytes)
                    if osha:
                        all_parent_out_shas.setdefault(rpath, set()).add(osha)
    prior_root = (work_dir / "prior_data").resolve()
    for rpath, (oref, _osha, obytes) in sorted(latest_parent_outs.items()):
        rel_dest = f"prior_data/{rpath}"
        dest_o = (work_dir / rel_dest).resolve()
        if not dest_o.is_relative_to(prior_root) or dest_o.is_symlink():
            continue
        try:
            is_valid = obytes <= 16 * 1024 * 1024 and resolve_validity(store, artifacts, [run_id], [{"origin_run": parent_rid, "ref": oref}])[0] == "VALID"
        except Exception:
            is_valid = False
        if not is_valid:
            if dest_o.is_file() and any(_safe_file_matches_sha(dest_o, ks) is True for ks in all_parent_out_shas.get(rpath, ())):
                dest_o.unlink(missing_ok=True)
            continue
        try:
            art = artifacts.verify(oref, run_id=parent_rid)
            if art.bytes > 16 * 1024 * 1024:
                continue
            raw_o = artifacts.blob_path(oref, run_id=parent_rid).read_bytes()
        except Exception:
            continue
        same_sha = dest_o.exists() and _safe_file_matches_sha(dest_o, art.sha256) is True
        if dest_o.exists() and not same_sha and not any(_safe_file_matches_sha(dest_o, os_) is True for os_ in all_parent_out_shas.get(rpath, ())):
            continue
        with store.tx():
            _record_mat_binding_in_tx(store, run_id, cur_evs, ref=oref, source_id=f"prior_out:{oref}", sha_v=art.sha256, dest_p=dest_o, rel_p=rel_dest, origin_run=parent_rid, orig_name=Path(rpath).name)
        if not same_sha:
            _atomic_write_bytes(dest_o, raw_o)
        claimed_rels[rel_dest] = oref

    prep_ref = str(((store.get_run(run_id) or {}).get("pins") or {}).get("parent_report_ref") or "").strip()
    if prep_ref:
        try:
            if resolve_validity(store, artifacts, [run_id], [{"origin_run": anc_runs[0], "ref": prep_ref}])[0] == "VALID":
                _atomic_write_bytes(rep_dst, artifacts.blob_path(prep_ref, run_id=anc_runs[0]).read_bytes())
                return "prior_data/parent_report.md"
        except Exception:
            pass
    rep_dst.unlink(missing_ok=True)
    return None


def continue_v3_run(
    root_dir: Path,
    *,
    open_workspace_fn: Callable[..., tuple[Any, str]],
    from_run_id: str | None = None,
    data_files: Sequence[str | Path] = (),
    project: str = "gx-v3-research",
    gpu_slots_db: Path | None = None,
) -> tuple[Any, str, dict[str, Any]]:
    """Thin Linked-Run continuation: resumes ACTIVE run or creates an immutable-parent linked child Run + seals new data."""
    resolved_data: list[Path] = []
    for df in data_files:
        src = Path(df).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"continue --data file not found: {src}")
        resolved_data.append(src)
    root = Path(root_dir).resolve()
    sess0, base_rid = open_workspace_fn(root, run_id=from_run_id, project=project, create_new_if_completed=False, gpu_slots_db=gpu_slots_db)
    store = sess0.store
    base_row = store.get_run(base_rid)
    info: dict[str, Any] = {"parent_run_id": None, "resumed": False, "ingested_data": []}
    target_rid = base_rid

    if base_row["status"] == "ACTIVE":
        pins_cur = dict(base_row.get("pins") or {})
        info["resumed"] = True
        info["parent_run_id"] = pins_cur.get("continued_from")
        if pins_cur.get("continued_from") and not pins_cur.get("work_subdir"):
            pins_cur["work_subdir"] = f"work_runs/{base_rid}"
            with store.tx():
                store.conn.execute("UPDATE runs SET pins_json=? WHERE run_id=?", (json.dumps(pins_cur, sort_keys=True), base_rid))
            sess0.close()
            sess0.store.close()
            sess, target_rid = open_workspace_fn(root, run_id=base_rid, project=project, gpu_slots_db=gpu_slots_db)
        else:
            sess = sess0
    else:
        with store.tx():
            active_child, active_pins = None, {}
            for r in store.conn.execute("SELECT run_id, pins_json FROM runs WHERE status='ACTIVE' ORDER BY rowid DESC").fetchall():
                pins = strict_json_loads(r["pins_json"], require_object=True) if r["pins_json"] else {}
                if pins.get("continued_from") == base_rid:
                    active_child, active_pins = str(r["run_id"]), pins
                    break
            if active_child is not None:
                target_rid, info["parent_run_id"], info["resumed"] = active_child, base_rid, True
                if not active_pins.get("work_subdir"):
                    active_pins["work_subdir"] = f"work_runs/{active_child}"
                    store.conn.execute("UPDATE runs SET pins_json=? WHERE run_id=?", (json.dumps(active_pins, sort_keys=True), active_child))
            else:
                lead_final_row = fallback_ms_row = None
                for mr in store.conn.execute("SELECT event_id, actor, payload_json FROM events WHERE run_id=? AND kind='milestone.sealed' ORDER BY event_id DESC", (base_rid,)).fetchall():
                    mp_m = strict_json_loads(mr["payload_json"], require_object=True)
                    fallback_ms_row = fallback_ms_row or (int(mr["event_id"]), mp_m)
                    if str(mr["actor"]) == "lead" and bool(mp_m.get("final")):
                        lead_final_row = (int(mr["event_id"]), mp_m)
                        break
                chosen_ms, child_id = (lead_final_row or fallback_ms_row), ids.new_id("run")
                pins_new: dict[str, Any] = {"continued_from": base_rid, "work_subdir": f"work_runs/{child_id}"}
                if chosen_ms is not None:
                    pins_new["parent_final_event_id"] = chosen_ms[0]
                    if chosen_ms[1].get("report_ref"):
                        pins_new["parent_report_ref"] = chosen_ms[1]["report_ref"]
                store.create_run(str(base_row["project_ref"]), run_id=child_id, pins=pins_new)
                target_rid, info["parent_run_id"], info["resumed"] = child_id, base_rid, False
        sess0.close()
        sess0.store.close()
        sess, target_rid = open_workspace_fn(root, run_id=target_rid, project=project, gpu_slots_db=gpu_slots_db)

    if resolved_data:
        info["ingested_data"] = ingest_data_files(sess.store, sess.artifacts, sess.run_id, sess.work_dir, resolved_data)
    prior_rep_rel = materialize_ancestor_valid_sources(sess.store, sess.artifacts, sess.run_id, sess.work_dir, sess._ancestor_run_ids())
    if prior_rep_rel:
        info["parent_report_path"] = prior_rep_rel
    return sess, target_rid, info


def format_continue_context(store: Any, artifacts: Any, run_id: str, work_dir: Path, anc_runs: Sequence[str], cinfo: Mapping[str, Any]) -> str:
    """Single-pass compact continuation brief: sealed filename->ref map + priority-ordered <=500 B exploration summary."""
    lines: list[str] = []
    run_chain = [run_id, *anc_runs]
    try:
        board = fold_with_provenance(store, artifacts, run_id)
    except Exception:
        board = {}
    chain_evs = [(rid, ev) for rid in reversed(run_chain) for ev in scan_all_events(store, rid)]
    retr_refs, retr_sids = _retraction_sets(board, chain_evs)
    hyp_order: dict[str, int] = {}
    for seq_i, (_rid, ev) in enumerate(chain_evs):
        ek, p = ev["kind"], ev.get("payload") or {}
        if ek == "hypothesis.noted" and p.get("id"):
            hyp_order[str(p["id"])] = seq_i
        elif ek == "milestone.sealed":
            for eh in p.get("endorsed_hypotheses") or ():
                if str(eh).strip():
                    hyp_order[str(eh).strip()] = seq_i
    local_rel_by_ref = {
        str(p["ref"]): str(p["rel_path"])
        for rid, ev in chain_evs if rid == run_id and ev["kind"] in ("source.acquired", "source.materialized")
        for p in (ev.get("payload") or {},)
        if p.get("ref") and p.get("rel_path") and _safe_file_matches_sha((work_dir / str(p["rel_path"])).resolve(), str(p.get("sha256") or "")) is True
    }
    seen_refs, src_entries = set(), []
    for rid, ev in chain_evs:
        if ev["kind"] not in ("source.acquired", "source.materialized"):
            continue
        p = ev.get("payload") or {}
        ref = str(p.get("ref") or "").strip()
        if not ref or ref in seen_refs:
            continue
        seen_refs.add(ref)
        orun, sid = str(p.get("origin_run") or rid), str(p.get("source_id") or "")
        is_ret = _is_source_retracted(orun, sid, ref, retr_refs, retr_sids)
        if ref in local_rel_by_ref:
            label, tag = local_rel_by_ref[ref], ("[RETRACTED]" if is_ret else "")
        else:
            label = str(p.get("rel_path") or p.get("orig_name") or (Path(str(p["path"])).name if p.get("path") else "") or sid or ref)
            tag = "[RETRACTED]" if is_ret else ("[not_local]" if anc_runs else "")
        src_entries.append(f"{label}->{ref}{tag}")
    if src_entries:
        lines.append(f"Local/Sealed Sources ({len(src_entries)}, valid files already in cwd): " + ", ".join(src_entries[-24:]))
    if cinfo.get("parent_report_path"):
        lines.append(f"Prior Report File: {cinfo['parent_report_path']}")
    pins = dict((store.get_run(run_id) or {}).get("pins") or {})
    parent_rep = pins.get("parent_report_ref") or (board["sealed_milestones"][-1].get("report_ref") if board.get("sealed_milestones") else None)
    recent_hyps = [h for h, _ in sorted(hyp_order.items(), key=lambda kv: (-kv[1], kv[0]))][:8]
    reopen = [hid for iss_d in (board.get("issues") or {}).values() for hid, hd in (iss_d.get("hypotheses") or {}).items() if hd.get("reopen_candidate")][:4]
    lessons = [
        f"{ins.get('hypothesis_id')}:{str(ins.get('text') or '')[:80]}"
        for iss_d in (board.get("issues") or {}).values() for ins in (iss_d.get("propagated_insights") or ())
    ] + [
        f"{hid}:{str((hd.get('lessons') or [{}])[-1].get('text') or '')[:80]}"
        for iss_d in (board.get("issues") or {}).values() for hid, hd in (iss_d.get("hypotheses") or {}).items()
        if hd.get("lessons") and hd.get("status") in ("DEAD_END", "FALSIFIED")
    ]
    meta_parts = [
        *([f"latest_report={parent_rep}"] if parent_rep else ()),
        *(["hypotheses=" + ",".join(recent_hyps)] if recent_hyps else ()),
        *(["reopen_candidates=" + ",".join(reopen)] if reopen else ()),
        *(["lessons=" + "; ".join(list(dict.fromkeys(lessons))[-3:])] if lessons else ()),
        *(["live_jobs=" + ",".join(list(board["in_flight_jobs"])[:6])] if board.get("in_flight_jobs") else ()),
    ]
    if meta_parts:
        raw_b = ("Prior Ledger Context: " + " | ".join(meta_parts)).encode("utf-8")
        lines.append(raw_b[:499].decode("utf-8", errors="ignore") if len(raw_b) > 499 else raw_b.decode("utf-8"))
    return ("\n".join(lines) + "\n") if lines else ""


def read_only_watch_snapshot(workspace: Path, *, run_id: str | None = None) -> dict[str, Any]:
    """Strictly read-only SQLite observer (zero write locks) for live PI monitoring."""
    ws, db_p = Path(workspace).resolve(), Path(workspace).resolve() / "project.db"
    if not db_p.is_file():
        return {"error": f"project.db not found in {ws}"}
    con = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        rrow = con.execute("SELECT run_id, status FROM runs WHERE run_id=?", (run_id,)).fetchone() if run_id else con.execute("SELECT run_id, status FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        if rrow is None:
            return {"error": "no runs found"}
        rid = str(rrow["run_id"])
        jobs = [dict(r) for r in con.execute("SELECT job_id, op_id, status FROM jobs WHERE run_id=? ORDER BY rowid ASC", (rid,)).fetchall()]
        max_eid = int((con.execute("SELECT COALESCE(MAX(event_id), 0) AS mx FROM events WHERE run_id=?", (rid,)).fetchone() or {"mx": 0})["mx"])
        recent = [{"event_id": int(r["event_id"]), "kind": str(r["kind"]), "subject_id": r["subject_id"]} for r in con.execute("SELECT event_id, kind, subject_id FROM events WHERE run_id=? ORDER BY event_id DESC LIMIT 8", (rid,)).fetchall()][::-1]
        gpu_slots, gdb = [], (ws / "gpu_slots.db" if (ws / "gpu_slots.db").is_file() else Path(os.environ.get("GX_GPU_LOCK_DB") or "/tmp/gx_v3_gpu_slots.db"))
        if gdb.is_file():
            gcon = sqlite3.connect(f"file:{gdb}?mode=ro", uri=True, timeout=2.0)
            gcon.row_factory = sqlite3.Row
            try:
                gpu_slots = [dict(r) for r in gcon.execute("SELECT uuid, slot, job_id, mib, state FROM gpu_slots ORDER BY uuid, slot").fetchall()]
            finally:
                gcon.close()
        return {"run_id": rid, "status": str(rrow["status"]), "max_event_id": max_eid, "jobs": jobs, "gpu_slots": gpu_slots, **({"gpu_slots_db": str(gdb)} if gdb.is_file() else {}), "recent_events": recent}
    finally:
        con.close()


def capture_turn_deliverables(
    workspace: Path,
    run_id: str,
    work_dir: Path,
    out_file: Path | None,
    *,
    open_workspace_fn: Callable[..., tuple[Any, str]],
) -> None:
    """Zero-ceremony by-product capture on clean Codex exit: seals out/* & final text without fabricating lineage or SUPPORTED."""
    try:
        sess, _ = open_workspace_fn(workspace, run_id=run_id, work_dir_override=work_dir)
    except Exception:
        return
    try:
        try:
            sess._reconcile_and_pump()
        except Exception:
            pass
        out_dir = (work_dir / "out").resolve()
        max_bytes = 16 * 1024 * 1024
        deliverables: dict[str, str] = {}
        if out_dir.is_dir():
            for fp in sorted(out_dir.rglob("*"))[:64]:
                if not fp.is_file() or fp.is_symlink() or fp.name.startswith("."):
                    continue
                try:
                    st = fp.stat()
                    if st.st_size <= 0 or st.st_size > max_bytes:
                        continue
                    raw = fp.read_bytes()
                    sha = hashlib.sha256(raw).hexdigest()
                    rel = fp.resolve().relative_to(work_dir.resolve()).as_posix()
                    orig = f"deliverable:{rel}"
                    dup = sess.store.conn.execute(
                        "SELECT ref FROM artifacts WHERE run_id=? AND sha256=? AND object_type='gx.deliverable/1' AND origin_ref=? ORDER BY rowid DESC LIMIT 1",
                        (run_id, sha, orig),
                    ).fetchone()
                    if dup is not None:
                        deliverables[rel] = str(dup["ref"])
                    else:
                        art = sess.artifacts.seal(
                            run_id,
                            raw,
                            media_type=_guess_media_type(fp),
                            object_type="gx.deliverable/1",
                            origin_ref=orig,
                        )
                        deliverables[rel] = art.ref
                except Exception:
                    continue
        final_ref: str | None = None
        final_text: str | None = None
        if out_file is not None and out_file.is_file() and not out_file.is_symlink():
            try:
                raw_f = out_file.read_bytes()
                if 0 < len(raw_f) <= max_bytes:
                    final_text = raw_f.decode("utf-8", errors="replace")
                    sha_f = hashlib.sha256(raw_f).hexdigest()
                    dup_f = sess.store.conn.execute(
                        "SELECT ref FROM artifacts WHERE run_id=? AND sha256=? AND object_type='gx.final_response/1' ORDER BY rowid DESC LIMIT 1",
                        (run_id, sha_f),
                    ).fetchone()
                    if dup_f is not None:
                        final_ref = str(dup_f["ref"])
                    else:
                        final_ref = sess.artifacts.seal(
                            run_id,
                            raw_f,
                            media_type="text/markdown",
                            object_type="gx.final_response/1",
                            origin_ref="codex:final_response",
                        ).ref
            except Exception:
                pass
        job_ids = [
            str(r["job_id"])
            for r in sess.store.conn.execute(
                "SELECT job_id FROM jobs WHERE run_id=? ORDER BY rowid ASC",
                (run_id,),
            ).fetchall()
        ]
        if deliverables or final_ref or job_ids:
            with sess.store.tx():
                sess.store.append(
                    run_id,
                    "run.turn_completed",
                    "host",
                    {
                        "deliverables": deliverables,
                        **({"final_response_ref": final_ref} if final_ref else {}),
                        "job_ids": job_ids,
                    },
                    subject_id=run_id,
                )
        from gx_libs.services.study_memory import safe_write_study_card
        safe_write_study_card(
            sess.store,
            sess.artifacts,
            run_id,
            work_dir=work_dir,
            deliverables=deliverables,
            final_response=final_text,
        )
    except Exception:
        pass
    finally:
        try:
            sess.close()
            sess.store.close()
        except Exception:
            pass
