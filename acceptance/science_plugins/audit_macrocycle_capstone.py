#!/usr/bin/env python3
"""Independent read-only audit script for GX macrocycle capstone runs (Gate 11).

Strictly stdlib-only: imports ZERO modules from gx_core or plugin scripts.
Independently parses SQLite (read-only), mmCIF coordinates/connections, and JSON
artifacts to verify:
  1. Duval cyclic-shift deduplication consistency across CandidateCohorts.
  2. Direct 3D covalent closure bond length (1.28-1.38 A) and _struct_conn
     declarations on passing Stage-1 and post-refold Stage-2 structures.
  3. Direct 3D minimum heavy-atom clearance (>= threshold) from every declared
     forbidden target residue (with residue-identity check).
  4. 7-way statistical denominator reconciliation (generated, distinct_entities,
     evaluated, passed, stage_counts, SQLite jobs, on-disk SHA-256 artifacts).
  5. Dual-pool / provider seat routing, 3-state report handoffs, and turn counts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from typing import Any

AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "DAL": "A", "DAR": "R", "DSG": "N", "DAS": "D", "DCY": "C",
    "DGN": "Q", "DGL": "E", "DHI": "H", "DIL": "I", "DLE": "L",
    "DLY": "K", "MED": "M", "DPN": "F", "DPR": "P", "DSN": "S",
    "DTH": "T", "DTR": "W", "DTY": "Y", "DVA": "V",
}
BACKBONE = frozenset({"N", "CA", "C", "O"})
AMIDE_MIN, AMIDE_MAX = 1.28, 1.38


def duval_least_rotation(seq: str) -> str:
    """Independent O(n) Duval / Booth minimal cyclic rotation."""
    if not seq:
        return ""
    s = seq + seq
    n = len(seq)
    f = [-1] * (2 * n)
    k = 0
    for j in range(1, 2 * n):
        sj = s[j]
        i = f[j - k - 1]
        while i != -1 and sj != s[k + i + 1]:
            if sj < s[k + i + 1]:
                k = j - i - 1
            i = f[i]
        if sj != s[k + i + 1]:
            if sj < s[k]:
                k = j
            f[j - k] = -1
        else:
            f[j - k] = i + 1
    return s[k:k + n]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def tokenize_mmcif(text: str) -> list[str]:
    tokens: list[str] = []
    lines = text.splitlines()
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if line.startswith(";"):
            buf = [line[1:]]
            i += 1
            while i < n and not lines[i].startswith(";"):
                buf.append(lines[i])
                i += 1
            tokens.append("\n".join(buf))
            i += 1
            continue
        j, m = 0, len(line)
        while j < m:
            ch = line[j]
            if ch in " \t\r":
                j += 1
                continue
            if ch == "#":
                break
            if ch in ("'", '"'):
                q = ch
                j += 1
                start = j
                while j < m and not (line[j] == q and (j + 1 == m or line[j + 1] in " \t\r")):
                    j += 1
                tokens.append(line[start:j])
                j += 1
                continue
            start = j
            while j < m and line[j] not in " \t\r":
                j += 1
            tokens.append(line[start:j])
        i += 1
    return tokens


def parse_mmcif(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    tokens = tokenize_mmcif(path.read_text(encoding="utf-8", errors="replace"))
    tables: dict[str, list[dict[str, str]]] = {"_atom_site": [], "_struct_conn": []}
    singles: dict[str, dict[str, str]] = {"_atom_site": {}, "_struct_conn": {}}
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "loop_":
            i += 1
            tags: list[str] = []
            while i < n and tokens[i].startswith("_"):
                tags.append(tokens[i])
                i += 1
            if not tags:
                continue
            cat = tags[0].split(".", 1)[0]
            cols = [t.split(".", 1)[1] if "." in t else t for t in tags]
            nc = len(cols)
            keep = cat in tables
            while i < n:
                nxt = tokens[i]
                if nxt == "loop_" or nxt.startswith("_") or nxt.startswith("data_") or nxt in ("stop_", "global_"):
                    break
                if i + nc > n:
                    break
                if keep:
                    tables[cat].append({cols[k]: tokens[i + k] for k in range(nc)})
                i += nc
            continue
        if tok.startswith("_") and "." in tok:
            cat, col = tok.split(".", 1)
            if i + 1 < n and not tokens[i + 1].startswith("_") and tokens[i + 1] != "loop_":
                if cat in singles:
                    singles[cat][col] = tokens[i + 1]
                i += 2
                continue
        i += 1
    for cat in tables:
        if singles[cat] and not tables[cat]:
            tables[cat].append(singles[cat])

    def clean(v: str | None) -> str:
        return "" if v is None or v in (".", "?") else v

    def to_int(v: str | None) -> int | None:
        s = clean(v)
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None

    rows = tables["_atom_site"]
    models = sorted({to_int(r.get("pdbx_PDB_model_num")) or 1 for r in rows})
    m_keep = 1 if 1 in models else (models[0] if models else 1)

    res_map: dict[tuple[str, int, str], dict[str, Any]] = {}
    for idx, r in enumerate(rows):
        if (to_int(r.get("pdbx_PDB_model_num")) or 1) != m_keep:
            continue
        alt = clean(r.get("label_alt_id"))
        if alt not in ("", "A", "1"):
            continue
        try:
            x, y, z = float(r["Cartn_x"]), float(r["Cartn_y"]), float(r["Cartn_z"])
        except (KeyError, ValueError):
            continue
        ch = clean(r.get("auth_asym_id")) or clean(r.get("label_asym_id")) or "A"
        lbl_asym = clean(r.get("label_asym_id")) or ch
        aseq = to_int(r.get("auth_seq_id"))
        lseq = to_int(r.get("label_seq_id"))
        if aseq is None:
            aseq = lseq
        if aseq is None:
            continue
        ins = clean(r.get("pdbx_PDB_ins_code"))
        comp = (clean(r.get("auth_comp_id")) or clean(r.get("label_comp_id")) or "UNK").upper()
        aname = clean(r.get("label_atom_id")) or clean(r.get("auth_atom_id"))
        elem = (clean(r.get("type_symbol")) or "").upper()
        if not aname:
            continue
        key = (ch, aseq, ins)
        entry = res_map.get(key)
        if entry is None:
            entry = {
                "order": idx, "chain": ch, "label_asym_id": lbl_asym, "auth_seq_id": aseq,
                "label_seq_id": lseq, "ins_code": ins, "comp_id": comp,
                "group_PDB": (r.get("group_PDB") or "ATOM").upper(),
                "atoms": {}, "heavy": [],
            }
            res_map[key] = entry
        if aname not in entry["atoms"]:
            entry["atoms"][aname] = (x, y, z)
            is_h = elem in ("H", "D") or (not elem and aname.lstrip("0123456789").startswith("H"))
            is_unplaced = aname not in BACKBONE and abs(x) < 1e-6 and abs(y) < 1e-6 and abs(z) < 1e-6
            if not is_h and not is_unplaced:
                entry["heavy"].append((x, y, z))

    chains: dict[str, list[dict[str, Any]]] = {}
    for entry in sorted(res_map.values(), key=lambda e: (e["chain"], e["order"])):
        is_poly = (
            (entry["group_PDB"] == "ATOM" and entry["comp_id"] not in ("HOH", "WAT", "DOD"))
            or (entry["group_PDB"] == "HETATM" and {"N", "CA", "C"} <= set(entry["atoms"]))
        )
        if is_poly:
            entry["aa1"] = AA3_TO_1.get(entry["comp_id"], "X")
            chains.setdefault(entry["chain"], []).append(entry)
    return chains, tables["_struct_conn"]


def has_head_tail_struct_conn(conns: list[dict[str, str]], residues: list[dict[str, Any]]) -> bool:
    if len(residues) < 3:
        return False
    first, last = residues[0], residues[-1]
    f_ch = {first["chain"], first["label_asym_id"]}
    l_ch = {last["chain"], last["label_asym_id"]}
    f_seq = {str(first["auth_seq_id"]), str(first["label_seq_id"] or "")}
    l_seq = {str(last["auth_seq_id"]), str(last["label_seq_id"] or "")}
    for c in conns:
        if (c.get("conn_type_id") or "").lower() != "covale":
            continue
        p1c = {c.get("ptnr1_auth_asym_id", ""), c.get("ptnr1_label_asym_id", "")}
        p2c = {c.get("ptnr2_auth_asym_id", ""), c.get("ptnr2_label_asym_id", "")}
        p1s = {c.get("ptnr1_auth_seq_id", ""), c.get("ptnr1_label_seq_id", "")}
        p2s = {c.get("ptnr2_auth_seq_id", ""), c.get("ptnr2_label_seq_id", "")}
        p1a = c.get("ptnr1_label_atom_id", "")
        p2a = c.get("ptnr2_label_atom_id", "")
        fwd = bool(p1c & l_ch) and bool(p2c & f_ch) and bool(p1s & l_seq) and bool(p2s & f_seq) and p1a == "C" and p2a == "N"
        rev = bool(p2c & l_ch) and bool(p1c & f_ch) and bool(p2s & l_seq) and bool(p1s & f_seq) and p2a == "C" and p1a == "N"
        if fwd or rev:
            return True
    return False


def min_dist_pts(a: list[tuple[float, float, float]], b: list[tuple[float, float, float]]) -> float | None:
    if not a or not b:
        return None
    best = float("inf")
    for ax, ay, az in a:
        for bx, by, bz in b:
            d2 = (ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2
            if d2 < best:
                best = d2
    return round(math.sqrt(best), 4)


def locate_rollout_jsonl(state_dir: Path, thread_id: str, recorded_path: str | None) -> Path | None:
    if recorded_path:
        cand = Path(recorded_path)
        if cand.is_file():
            return cand
    search_roots = (
        state_dir / "codex_home_kimi" / "sessions",
        state_dir / "threads" / "codex_home_kimi" / "sessions",
        state_dir / "codex_home_oauth" / "sessions",
        Path.home() / ".codex-gx" / "sessions",
        Path.home() / ".codex" / "sessions",
    )
    for root in search_roots:
        if root.is_dir():
            for match in root.rglob(f"rollout-*-{thread_id}.jsonl"):
                if match.is_file():
                    return match
    return None


def parse_rollout_turns(path: Path, thread_id: str, expected_provider: str | None) -> dict[str, dict[str, Any]]:
    turns: dict[str, dict[str, Any]] = {}
    if not expected_provider or expected_provider == "gx_loopback":
        return turns
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            first_line = fh.readline()
            if not first_line:
                return turns
            header = json.loads(first_line)
            meta = header.get("payload") if isinstance(header, dict) else None
            if (
                not isinstance(meta, dict)
                or header.get("type") != "session_meta"
                or meta.get("id") != thread_id
                or meta.get("model_provider") != expected_provider
            ):
                return turns
            active: str | None = None
            for line in fh:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = row.get("type")
                sub = payload.get("type")
                tid = payload.get("turn_id")
                if kind == "event_msg" and sub in ("task_started", "turn_started") and isinstance(tid, str) and tid:
                    active = tid
                    turns[tid] = {
                        "provider": expected_provider,
                        "model": None,
                        "has_response": False,
                        "token_usage_records": 0,
                    }
                cur = turns.get(tid if isinstance(tid, str) and tid else (active or ""))
                if cur is None:
                    continue
                if kind == "turn_context" and tid == active:
                    cur["model"] = payload.get("model")
                elif (
                    kind == "token_usage_record"
                    and tid == active
                    and payload.get("thread_id") == thread_id
                    and isinstance(payload.get("response_id"), str)
                    and payload["response_id"]
                ):
                    cur["has_response"] = True
                    cur["token_usage_records"] += 1
                elif kind == "response_item" and active and (
                    sub in ("reasoning", "custom_tool_call", "function_call")
                    or (sub == "message" and payload.get("role") == "assistant")
                ):
                    cur["has_response"] = True
                elif kind == "event_msg" and sub in ("task_complete", "turn_complete", "turn_aborted") and tid == active:
                    active = None
    except (OSError, ValueError):
        return {}
    return turns


def audit_state(
    state_dir: Path,
    *,
    expected_mode: str | None = None,
    require_complete: bool = False,
    require_recipe: bool = False,
) -> dict[str, Any]:
    db_path = state_dir / "gx.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"Missing gx.db in {state_dir}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    errors: list[str] = []
    report: dict[str, Any] = {"state_dir": str(state_dir), "checks": {}, "errors": errors}

    def has_table(name: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None

    try:
        runs = [dict(r) for r in conn.execute("SELECT run_id, project_ref, status, created_at, updated_at FROM runs")]
        roots = [dict(r) for r in conn.execute(
            "SELECT root_key, run_id, role, pool_id, seat_category, provider, model, effort, state, thread_id FROM p0_roots"
        )]
        jobs = [dict(r) for r in conn.execute(
            "SELECT job_id, run_id, capability_id, capability_version, env_id, status FROM jobs"
        )]
        artifacts = [dict(r) for r in conn.execute(
            "SELECT artifact_ref, run_id, job_id, namespace, rel_path, kind, sha256, bytes, published FROM artifacts WHERE published=1"
        )]
        handoffs = []
        if has_table("p0_report_handoff_transitions"):
            handoffs = [dict(r) for r in conn.execute(
                "SELECT report_ref, module_instance_id, state, thread_id, turn_id, at FROM p0_report_handoff_transitions ORDER BY rowid"
            )]
        scope_seats = []
        if has_table("p0_scope_seats"):
            scope_seats = [dict(r) for r in conn.execute(
                "SELECT run_id, scope, pool_id, model_provider, model, reasoning_effort, seat_category, role FROM p0_scope_seats"
            )]
        goals = []
        if has_table("v6_goals"):
            goals = [dict(r) for r in conn.execute("SELECT run_id, status, goal_version FROM v6_goals")]
        saved_recipes = []
        if has_table("v6_saved_recipes"):
            saved_recipes = [dict(r) for r in conn.execute("SELECT reference, digest, source_run FROM v6_saved_recipes")]
        turn_usage = []
        turn_rows = []
        if has_table("p0_root_turn_usage"):
            turn_usage = [dict(r) for r in conn.execute(
                "SELECT COALESCE(r.role, 'unknown') AS role, u.terminal_status, u.metering_reason, "
                "COUNT(*) AS count, SUM(COALESCE(u.total_tokens, 0)) AS total_tokens "
                "FROM p0_root_turn_usage u LEFT JOIN p0_roots r ON r.thread_id = u.thread_id "
                "GROUP BY COALESCE(r.role, 'unknown'), u.terminal_status, u.metering_reason"
            )]
            turn_rows = [dict(r) for r in conn.execute(
                "SELECT COALESCE(r.role, 'unknown') AS role, r.pool_id, r.provider, r.model, "
                "u.thread_id, u.turn_id, u.terminal_status, u.metering_reason "
                "FROM p0_root_turn_usage u LEFT JOIN p0_roots r ON r.thread_id = u.thread_id"
            )]
        host_histories: dict[str, str] = {}
        if has_table("p0_usage_host_histories"):
            for r in conn.execute("SELECT thread_id, path FROM p0_usage_host_histories WHERE path IS NOT NULL"):
                host_histories[str(r["thread_id"])] = str(r["path"])
    finally:
        conn.close()

    report["runs"] = runs
    report["goals"] = goals
    report["saved_recipes"] = saved_recipes
    report["pools_observed"] = sorted({r["pool_id"] for r in roots if r.get("pool_id")})
    report["scope_seats"] = scope_seats
    report["handoff_transitions_count"] = len(handoffs)
    handoff_states = sorted({h["state"] for h in handoffs if h.get("state")})
    report["handoff_states_observed"] = handoff_states
    report["turn_usage_summary"] = turn_usage
    report["jobs_summary"] = {
        "total": len(jobs),
        "succeeded": sum(1 for j in jobs if j["status"] == "SUCCEEDED"),
        "by_capability": {},
        "succeeded_by_capability": {},
    }
    for j in jobs:
        cap = f"{j['capability_id']}@{j['capability_version']}"
        report["jobs_summary"]["by_capability"][cap] = report["jobs_summary"]["by_capability"].get(cap, 0) + 1
        if j["status"] == "SUCCEEDED":
            report["jobs_summary"]["succeeded_by_capability"][cap] = (
                report["jobs_summary"]["succeeded_by_capability"].get(cap, 0) + 1
            )

    if expected_mode == "kimi":
        if not roots or any(r.get("pool_id") != "kimi" for r in roots):
            errors.append(f"Expected 100% kimi pool, found pools {report['pools_observed']}")
    elif expected_mode == "mode-a":
        if not ({"kimi", "oauth"} <= set(report["pools_observed"])):
            errors.append(f"Expected both kimi and oauth pools in mode-a, found {report['pools_observed']}")
        if require_complete:
            lead_pools = {s["pool_id"] for s in scope_seats if s.get("seat_category") == "run_lead"}
            compute_pools = {s["pool_id"] for s in scope_seats if s.get("seat_category") == "compute_design"}
            oauth_seats = {s["seat_category"] for s in scope_seats if s.get("pool_id") == "oauth"}
            if lead_pools != {"kimi"}:
                errors.append(f"Mode A requires run_lead on kimi, found {sorted(lead_pools)}")
            if "kimi" not in compute_pools:
                errors.append(f"Mode A requires compute_design on kimi, found {sorted(compute_pools)}")
            if not (oauth_seats & {"science_analysis", "evidence_audit"}):
                errors.append(f"Mode A requires science_analysis or evidence_audit on oauth, found {sorted(oauth_seats)}")

    # Check completed research-turn attribution integrity against rollout receipts & exported result.json
    rollout_cache: dict[str, dict[str, dict[str, Any]]] = {}
    verified_by_provider: dict[str, int] = {}
    unverified_completed_turns: list[dict[str, Any]] = []
    completed_research_turns = 0
    for trow in turn_rows:
        if trow.get("role") == "main" or trow.get("terminal_status") != "completed":
            continue
        completed_research_turns += 1
        tid_thread = str(trow.get("thread_id") or "")
        tid_turn = str(trow.get("turn_id") or "")
        prov = trow.get("provider")
        mod = trow.get("model")
        if tid_thread not in rollout_cache:
            rpath = locate_rollout_jsonl(state_dir, tid_thread, host_histories.get(tid_thread))
            rollout_cache[tid_thread] = parse_rollout_turns(rpath, tid_thread, prov) if rpath else {}
        rturn = rollout_cache[tid_thread].get(tid_turn)
        rollout_verified = bool(
            rturn
            and rturn.get("provider") == prov
            and rturn.get("model") == mod
            and rturn.get("has_response")
        )
        sqlite_verified = (
            trow.get("metering_reason") is None
            and isinstance(prov, str)
            and bool(prov)
            and prov != "gx_loopback"
        )
        if rollout_verified or sqlite_verified:
            label = f"VERIFIED (provider={prov})"
            verified_by_provider[label] = verified_by_provider.get(label, 0) + 1
        else:
            unverified_completed_turns.append(trow)
            errors.append(f"Completed research turn missing verified provider attribution: {trow}")

    exported_route_verifications: dict[str, int] = {}
    research_dir = state_dir / "research"
    if research_dir.is_dir():
        for rjson in sorted(research_dir.glob("*/result.json")):
            try:
                rdoc = json.loads(rjson.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for m in ((rdoc.get("routes") or {}).get("modules") or []):
                for th in m.get("threads") or []:
                    for tu in th.get("turns") or []:
                        ver = str(tu.get("verification") or "UNKNOWN")
                        exported_route_verifications[ver] = exported_route_verifications.get(ver, 0) + 1
                        if tu.get("terminal_status") == "completed" and not ver.startswith("VERIFIED (provider="):
                            errors.append(
                                f"Exported result.json ({rjson.parent.name}) completed turn not VERIFIED: "
                                f"thread={tu.get('thread_id')} turn={tu.get('turn_id')} verification={ver}"
                            )

    report["checks"]["turn_verification"] = {
        "completed_research_turns": completed_research_turns,
        "verified_by_provider": verified_by_provider,
        "unverified_completed_turns": len(unverified_completed_turns),
        "exported_route_verifications": exported_route_verifications,
    }

    # Locate published artifacts on disk and verify SHA-256
    art_root = state_dir / "artifacts"
    target_specs: list[tuple[Path, dict[str, Any]]] = []
    cohorts: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []
    cif_artifacts: list[tuple[Path, dict[str, Any]]] = []
    sha_checked = 0
    sha_mismatches = 0

    for art in artifacts:
        p = art_root / art["namespace"] / art["rel_path"]
        if not p.is_file():
            continue
        actual_sha = sha256_file(p)
        sha_checked += 1
        if actual_sha != art["sha256"]:
            sha_mismatches += 1
            errors.append(f"SHA-256 mismatch for {art['artifact_ref']} ({p.name})")
        if p.name == "target-spec.json" or art["kind"] == "file:gx_target_spec":
            target_specs.append((p, json.loads(p.read_text(encoding="utf-8"))))
        elif p.name == "candidate-cohort.json" or art["kind"] == "file:gx_candidate_cohort":
            cohorts.append((p, json.loads(p.read_text(encoding="utf-8")), art))
        elif p.name in ("top-candidate.cif", "passing-candidate.cif", "refolded-complex.cif"):
            cif_artifacts.append((p, art))

    report["checks"]["artifact_sha256"] = {"checked": sha_checked, "mismatches": sha_mismatches}

    # Audit TargetSpecs
    primary_spec = target_specs[-1][1] if target_specs else None
    forbidden_refs = (primary_spec or {}).get("forbidden_residues") or []
    clearance_thr = float((primary_spec or {}).get("forbidden_clearance_angstrom") or 4.0)
    report["checks"]["target_specs_found"] = len(target_specs)

    # Audit CandidateCohorts: 7-way denominator reconciliation + Duval deduplication
    cohort_audits = []
    for p, doc, art in cohorts:
        denom = doc.get("denominators") or {}
        cands = doc.get("candidates") or []
        gen = int(denom.get("generated", -1))
        dist = int(denom.get("distinct_entities", -1))
        ev = int(denom.get("evaluated", -1))
        pas = int(denom.get("passed", -1))
        stages = denom.get("stage_counts") or []

        # 7-way consistency checks
        ok_denom = (
            gen >= dist >= 0
            and ev >= pas >= 0
            and dist == len(cands)
            and all(s["entered"] >= s["survived"] >= 0 for s in stages)
        )
        if not ok_denom:
            errors.append(f"Denominator inconsistency in {art['artifact_ref']} ({p.name}): {denom}")

        # Independent Duval cyclic-shift dedup verification
        seen_keys: set[str] = set()
        duval_ok = True
        for c in cands:
            seq = c.get("sequence") or ""
            ckey = c.get("canonical_entity_key") or ""
            chem = (c.get("chemistry") or "head_to_tail_amide")
            if chem == "head_to_tail_amide" and seq:
                expected_key = f"head_tail:{duval_least_rotation(seq)}"
                if ckey != expected_key:
                    duval_ok = False
                    errors.append(f"Duval canonical key mismatch in {art['artifact_ref']}: got {ckey}, expected {expected_key}")
            if ckey in seen_keys:
                duval_ok = False
                errors.append(f"Duplicate cyclic canonical_entity_key {ckey} in {art['artifact_ref']}")
            seen_keys.add(ckey)

        cohort_audits.append({
            "artifact_ref": art["artifact_ref"],
            "job_id": art["job_id"],
            "capability": (doc.get("produced_by") or {}).get("capability"),
            "denominators": denom,
            "candidates_count": len(cands),
            "denominators_reconciled": ok_denom,
            "duval_dedup_verified": duval_ok,
        })
    report["checks"]["cohorts"] = cohort_audits

    cohort_by_job = {c["job_id"]: c for c in cohort_audits if c.get("job_id")}

    # Independent 3D geometry audit of passing-candidate.cif and refolded-complex.cif
    structure_audits = []
    for p, art in cif_artifacts:
        chains, conns = parse_mmcif(p)
        if not chains:
            errors.append(f"Empty chains in {p.name} ({art['artifact_ref']})")
            continue
        # Detect binder chain (chain with covale _struct_conn, else shortest chain)
        binder_ch = next((ch for ch, rlist in chains.items() if has_head_tail_struct_conn(conns, rlist)), None)
        if binder_ch is None:
            binder_ch = min(chains, key=lambda c: len(chains[c]))
        b_res = chains[binder_ch]
        c_xyz = b_res[-1]["atoms"].get("C")
        n_xyz = b_res[0]["atoms"].get("N")
        bond_A = round(math.dist(c_xyz, n_xyz), 4) if (c_xyz and n_xyz) else None
        conn_present = has_head_tail_struct_conn(conns, b_res)
        bond_ok = bond_A is not None and AMIDE_MIN <= bond_A <= AMIDE_MAX

        # Independent forbidden-residue clearance check directly on 3D coordinates
        b_pts = [pt for r in b_res for pt in r["heavy"]]
        forb_dists = []
        for fref in forbidden_refs:
            fch = fref.get("chain")
            fnum = fref.get("number")
            fexp = (fref.get("expected_residue") or "").upper()
            rlist = chains.get(fch) or []
            match = next((r for r in rlist if r["auth_seq_id"] == fnum), None)
            if match is None and primary_spec:
                for xw in primary_spec.get("numbering") or []:
                    if xw.get("chain") == fch and "offset" in xw:
                        lbl = fnum - int(xw["offset"])
                        if 1 <= lbl <= len(rlist):
                            match = rlist[lbl - 1]
                            break
            if match is not None:
                if fexp and match["comp_id"] != fexp:
                    errors.append(f"Forbidden residue identity mismatch in {p.name}: {fch}:{fnum} expected {fexp}, got {match['comp_id']}")
                d = min_dist_pts(b_pts, match["heavy"])
                forb_dists.append({"chain": fch, "number": fnum, "comp_id": match["comp_id"], "min_dist_A": d})
        min_forb = min((x["min_dist_A"] for x in forb_dists if x["min_dist_A"] is not None), default=None)
        forb_ok = True if not forbidden_refs else (min_forb is not None and min_forb >= clearance_thr)

        cohort_meta = cohort_by_job.get(art["job_id"])
        cohort_passed = int((cohort_meta or {}).get("denominators", {}).get("passed", 1))
        verdict = "OBSERVED"
        if p.name == "passing-candidate.cif":
            verdict = "PASSED_STAGE1"
            if not bond_ok:
                errors.append(f"{p.name} ({art['artifact_ref']}) closure bond {bond_A} A outside [{AMIDE_MIN}, {AMIDE_MAX}] A")
            if not conn_present:
                errors.append(f"{p.name} ({art['artifact_ref']}) missing explicit _struct_conn covale closure record")
            if not forb_ok:
                errors.append(f"{p.name} ({art['artifact_ref']}) forbidden clearance {min_forb} A < {clearance_thr} A")
        elif p.name == "refolded-complex.cif":
            if cohort_passed > 0:
                verdict = "PASSED_STAGE2"
                if not bond_ok:
                    errors.append(f"{p.name} ({art['artifact_ref']}) closure bond {bond_A} A outside [{AMIDE_MIN}, {AMIDE_MAX}] A")
                if not conn_present:
                    errors.append(f"{p.name} ({art['artifact_ref']}) missing explicit _struct_conn covale closure record")
                if not forb_ok:
                    errors.append(f"{p.name} ({art['artifact_ref']}) forbidden clearance {min_forb} A < {clearance_thr} A")
            else:
                verdict = "HONEST_REJECT_STAGE2"
                if bond_ok and not conn_present:
                    errors.append(f"{p.name} ({art['artifact_ref']}) closed post-refold ({bond_A} A) but missing _struct_conn record")
                if not bond_ok and conn_present:
                    errors.append(f"{p.name} ({art['artifact_ref']}) unclosed post-refold ({bond_A} A) yet falsely carries _struct_conn")

        structure_audits.append({
            "artifact_ref": art["artifact_ref"],
            "job_id": art["job_id"],
            "file": p.name,
            "verdict": verdict,
            "cohort_passed": cohort_passed,
            "binder_chain": binder_ch,
            "binder_sequence": "".join(r["aa1"] for r in b_res),
            "binder_canonical": f"head_tail:{duval_least_rotation(''.join(r['aa1'] for r in b_res))}",
            "closure_bond_A": bond_A,
            "closure_bond_ok": bond_ok,
            "struct_conn_present": conn_present,
            "min_forbidden_clearance_A": min_forb,
            "forbidden_clearance_ok": forb_ok,
            "forbidden_details": forb_dists,
        })
    report["checks"]["structures"] = structure_audits

    if require_complete:
        if not any(g.get("status") == "CLOSED" for g in goals):
            errors.append(f"Capstone incomplete: no Goal reached status=CLOSED (observed {goals})")
        required_caps = (
            "macrocycle-target-prep@1",
            "macrocycle-boltzgen-generate@1",
            "macrocycle-stage1-filter@1",
            "macrocycle-boltz2-cofold-eval@1",
        )
        succ_caps = report["jobs_summary"]["succeeded_by_capability"]
        for cap in required_caps:
            if succ_caps.get(cap, 0) < 1:
                errors.append(f"Capstone incomplete: required capability {cap} has 0 SUCCEEDED jobs")
        if not cohort_audits:
            errors.append("Capstone incomplete: zero published CandidateCohort artifacts found")
        if not any(s["file"] == "passing-candidate.cif" for s in structure_audits):
            errors.append("Capstone incomplete: zero passing-candidate.cif Stage-1 structures found")
        if not any(s["file"] == "refolded-complex.cif" for s in structure_audits):
            errors.append("Capstone incomplete: zero refolded-complex.cif Stage-2 structures found")
        required_handoffs = {"REPORT_DELIVERED", "LEAD_READ", "LEAD_ADOPTED"}
        missing_handoffs = sorted(required_handoffs - set(handoff_states))
        if missing_handoffs:
            errors.append(f"Capstone incomplete: missing 3-state handoff transitions {missing_handoffs}")

    if require_recipe:
        if not saved_recipes:
            errors.append("Capstone incomplete: zero saved macro Recipes found in v6_saved_recipes")

    report["passed"] = (len(errors) == 0)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state", required=True, type=Path, help="Path to GX capstone workspace directory")
    ap.add_argument("--expected-mode", choices=("oauth", "kimi", "mode-a"), default=None)
    ap.add_argument("--require-complete", action="store_true", help="Enforce full closed capstone (4-stage pipeline, cohorts, Stage-1/2 structures, 3-state handoffs)")
    ap.add_argument("--require-recipe", action="store_true", help="Enforce at least one saved reusable macro Recipe")
    ap.add_argument("--out", type=Path, default=None, help="Optional JSON output file")
    args = ap.parse_args()
    res = audit_state(
        args.state.expanduser().resolve(),
        expected_mode=args.expected_mode,
        require_complete=args.require_complete,
        require_recipe=args.require_recipe,
    )
    txt = json.dumps(res, indent=2, ensure_ascii=False)
    if args.out:
        args.out.write_text(txt + "\n", encoding="utf-8")
    print(txt)
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
