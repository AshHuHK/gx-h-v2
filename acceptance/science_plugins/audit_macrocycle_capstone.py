#!/usr/bin/env python3
"""Independent read-only single-run auditor for GX macrocycle capstone runs (Gate 11).

Strictly pure Python standard library: imports ZERO modules from gx_core or plugins.
Opens SQLite strictly read-only (?mode=ro + PRAGMA query_only=ON) and never mutates
workspace state (+0 jobs, +0 model turns on reopen).

Key guarantees:
  1. Single-Run Isolation: locks strictly to a single run_id (fails loudly in strict
     mode if multiple runs exist and --run-id is omitted); EVERY SQL query filters
     strictly by WHERE run_id = ? so foreign runs can never satisfy this Run.
  2. Independent 3-Authority Expected Construction & 7-Dimension Reconciliation Ledger
     (expected, present, matched, missing, mismatched, unexpected, duplicate):
       - Authority A: Pre-frozen Goal acceptance obligations (v6_goals, runs, stages;
         rejects empty 0==0 runs; honors legitimate scientific negative studies).
       - Authority B: Admitted job versioned output declarations (p0_execution_manifests
         + jobs.outcome_json + capability contracts) — catches disk-only deletion,
         simultaneous disk+DB deletion, and count-preserving identity swaps.
       - Authority C: Decisions, nodes, modules, job input manifests, and
         branch_version_verification lineage strictly within this run_id.
  3. Raw On-Disk Rollout / Protocol Receipt Penetration:
       - Verifies every completed native turn against raw on-disk rollout JSONL
         (session_meta, thread_id, turn_id, provider, model, response, completion).
       - In strict mode, sqlite_verified NEVER substitutes for missing on-disk rollouts.
       - Dynamically computes expected_subagents from p0_native_child_meters and
         parent rollout spawn calls (0 delegated subagents is legal and passes).
       - Sanitizes output to traceable IDs and SHA-256 digests only (zero secret leaks).
  4. Independent Raw-Float Scientific Recomputation & Full Candidate Classification:
       - Parses mmCIF coordinates as raw unrounded finite IEEE-754 floats.
       - Evaluates scientific thresholds EXACTLY without premature rounding or
         tolerance-shifted thresholds, while comparing continuous floats against
         plugin raw_measurements within declared recomputation_tolerance_angstrom.
       - Verifies discrete verdicts, rejection reasons, 4-source topology_evidence,
         Duval canonical keys, Horn-quaternion Kabsch pose RMSD, and file SHA-256.
       - Separates job_attempts vs unique_candidates (Duval-deduplicated) and classifies
         candidates into promotable, rejected, insufficient_evidence, unselected,
         and unexecuted.
  5. Honest Historical Archive Support (--historical / automatic historical column):
       - Emits historical_verdict (PASS/FAIL), strict_v2_verdict
         (PASS/FAIL/HISTORICAL_INCOMPLETE), recomputed_today, and marks uncollected
         v2 events honestly as HISTORICAL_UNCOLLECTED without backfilling or forging.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import math
from pathlib import Path
import re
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
    "MSE": "M", "SEP": "S", "TPO": "T", "PTR": "Y", "HYP": "P",
    "MLY": "K", "CSO": "C", "CSD": "C", "CME": "C", "SEC": "C",
    "PYL": "K", "NLE": "L", "PCA": "E",
}
BACKBONE = frozenset({"N", "CA", "C", "O"})
BACKBONE_REQUIRED = frozenset({"N", "CA", "C"})
WATER_RES = frozenset({"HOH", "WAT", "DOD", "H2O"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})

AMIDE_MIN, AMIDE_MAX = 1.28, 1.38
DISULFIDE_MIN, DISULFIDE_MAX = 1.93, 2.13
DEFAULT_RECOMPUTATION_TOLERANCE_ANGSTROM = 1e-3

MACROCYCLE_STAGES = (
    ("target_prep", "macrocycle-target-prep"),
    ("boltzgen_generate", "macrocycle-boltzgen-generate"),
    ("stage1_filter", "macrocycle-stage1-filter"),
    ("boltz2_cofold_eval", "macrocycle-boltz2-cofold-eval"),
)
MACROCYCLE_STAGE_BY_CAP = {cap: stage for stage, cap in MACROCYCLE_STAGES}

KNOWN_CAPABILITY_REQUIRED_OUTPUTS: dict[str, tuple[tuple[str, str], ...]] = {
    "macrocycle-target-prep": (
        ("target-spec.json", "file:gx_target_spec"),
        ("prepared-target.cif", "file:mmcif_structure"),
        ("residue-crosswalk.json", "file:json_report"),
    ),
    "macrocycle-boltzgen-generate": (
        ("candidate-cohort.json", "file:gx_candidate_cohort"),
        ("upstream-run.log", "file:upstream_log"),
    ),
    "macrocycle-stage1-filter": (
        ("candidate-cohort.json", "file:gx_candidate_cohort"),
        ("stage1-qc.json", "file:json_report"),
    ),
    "macrocycle-boltz2-cofold-eval": (
        ("candidate-cohort.json", "file:gx_candidate_cohort"),
        ("refolded-complex.cif", "file:mmcif_structure"),
        ("interface-metrics.json", "file:json_report"),
        ("upstream-run.log", "file:upstream_log"),
    ),
}

KNOWN_CAPABILITY_OPTIONAL_OUTPUTS: dict[str, tuple[str, ...]] = {
    "macrocycle-target-prep": (),
    "macrocycle-boltzgen-generate": ("top-candidate.cif", "structures", "cohort-batch.json"),
    "macrocycle-stage1-filter": ("passing-candidate.cif",),
    "macrocycle-boltz2-cofold-eval": ("refolded",),
}

LOG_ARTIFACT_KINDS = frozenset({"job_stdout", "job_stderr"})

_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|secret|"
    r"password|passwd|authorization|private[_-]?key|credential|cookie|bearer)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{12,}|Bearer\s+[A-Za-z0-9._\-]{12,}|"
    r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}|"
    r"ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})",
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


# --------------------------------------------------------------------------- Pure-stdlib helpers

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


def canonical_entity_key_for(seq: str, chemistry: str = "head_to_tail_amide") -> str:
    chem = chemistry or "head_to_tail_amide"
    if chem == "head_to_tail_amide" and seq:
        return f"head_tail:{duval_least_rotation(seq)}"
    return f"{chem}:{seq}" if seq else ""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_json_loads(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def normalize_output_name(rel_path: str) -> str:
    norm = str(rel_path or "").strip().lstrip("/")
    if norm.startswith("files/"):
        norm = norm[len("files/"):]
    return norm


def normalize_kind(kind: str | None) -> str:
    s = str(kind or "").strip()
    if ":" in s:
        prefix, rest = s.split(":", 1)
        if prefix in ("file", "dir"):
            return rest or "job_output_file"
    return s


def finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def sanitize_report(obj: Any) -> Any:
    """Strip any secret keys or raw credential-like values; preserve IDs and SHA-256 digests."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _SECRET_KEY_RE.search(ks):
                cleaned[ks] = "[REDACTED]"
            else:
                cleaned[ks] = sanitize_report(v)
        return cleaned
    if isinstance(obj, list):
        return [sanitize_report(x) for x in obj]
    if isinstance(obj, tuple):
        return [sanitize_report(x) for x in obj]
    if isinstance(obj, str):
        if _SHA256_HEX_RE.match(obj):
            return obj
        if _SECRET_VALUE_RE.search(obj):
            return _SECRET_VALUE_RE.sub("[REDACTED]", obj)
        return obj
    return obj


def build_reconciliation_ledger(
    *,
    expected: list[dict[str, Any]],
    present: list[dict[str, Any]],
    matched: list[dict[str, Any]],
    missing: list[dict[str, Any]],
    mismatched: list[dict[str, Any]],
    unexpected: list[dict[str, Any]],
    duplicate: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "expected": expected,
        "present": present,
        "matched": matched,
        "missing": missing,
        "mismatched": mismatched,
        "unexpected": unexpected,
        "duplicate": duplicate,
        "counts": {
            "expected": len(expected),
            "present": len(present),
            "matched": len(matched),
            "missing": len(missing),
            "mismatched": len(mismatched),
            "unexpected": len(unexpected),
            "duplicate": len(duplicate),
        },
    }


def merge_reconciliation_ledgers(scoped: dict[str, dict[str, Any]]) -> dict[str, Any]:
    dims = ("expected", "present", "matched", "missing", "mismatched", "unexpected", "duplicate")
    merged: dict[str, list[dict[str, Any]]] = {d: [] for d in dims}
    by_scope: dict[str, dict[str, int]] = {}
    for scope_name, ledger in scoped.items():
        by_scope[scope_name] = dict(ledger.get("counts") or {})
        for d in dims:
            for item in ledger.get(d) or []:
                entry = dict(item) if isinstance(item, dict) else {"identity_key": str(item)}
                entry.setdefault("scope", scope_name)
                merged[d].append(entry)
    out = build_reconciliation_ledger(**merged)
    out["by_scope"] = by_scope
    return out


# --------------------------------------------------------------------------- mmCIF parser & raw-float geometry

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
    """Parse mmCIF _atom_site and _struct_conn preserving raw unrounded finite floats."""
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

    def to_float(v: str | None, default: float = 1.0) -> float:
        s = clean(v)
        if not s:
            return default
        try:
            return float(s)
        except ValueError:
            return default

    rows = tables["_atom_site"]
    models = sorted({to_int(r.get("pdbx_PDB_model_num")) or 1 for r in rows})
    m_keep = 1 if 1 in models else (models[0] if models else 1)

    res_map: dict[tuple[str, int, str], dict[str, Any]] = {}
    for idx, r in enumerate(rows):
        if (to_int(r.get("pdbx_PDB_model_num")) or 1) != m_keep:
            continue
        alt = clean(r.get("label_alt_id"))
        if alt not in PRIMARY_ALTLOCS:
            continue
        if to_float(r.get("occupancy"), 1.0) <= 0.0:
            continue
        try:
            x, y, z = float(r["Cartn_x"]), float(r["Cartn_y"]), float(r["Cartn_z"])
        except (KeyError, ValueError):
            continue
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            raise ValueError(f"Non-finite coordinate in {path.name} at _atom_site row {idx}")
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
        else:
            if entry["label_seq_id"] is None and lseq is not None:
                entry["label_seq_id"] = lseq
            if (r.get("group_PDB") or "").upper() == "ATOM":
                entry["group_PDB"] = "ATOM"
        if aname not in entry["atoms"]:
            entry["atoms"][aname] = (x, y, z)
            is_h = elem in ("H", "D") or (not elem and aname.lstrip("0123456789").startswith("H"))
            is_unplaced = aname not in BACKBONE and abs(x) < 1e-6 and abs(y) < 1e-6 and abs(z) < 1e-6
            if not is_h and not is_unplaced:
                entry["heavy"].append((x, y, z))

    chains: dict[str, list[dict[str, Any]]] = {}
    for entry in sorted(res_map.values(), key=lambda e: (e["chain"], e["order"])):
        is_poly = (
            (entry["group_PDB"] == "ATOM" and entry["comp_id"] not in WATER_RES)
            or (entry["group_PDB"] == "HETATM" and BACKBONE_REQUIRED <= set(entry["atoms"]) and entry["comp_id"] not in WATER_RES)
        )
        if is_poly:
            entry["aa1"] = AA3_TO_1.get(entry["comp_id"], "X")
            chains.setdefault(entry["chain"], []).append(entry)

    for _ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for seq_idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = seq_idx
    return chains, tables["_struct_conn"]


def _conn_matches_res_atom(row: dict[str, str], prefix: str, res: dict[str, Any], atom_want: str | None = None) -> bool:
    def _c(v: str | None) -> str:
        return "" if v is None or v in (".", "?") else v

    atom = _c(row.get(f"{prefix}_label_atom_id")) or _c(row.get(f"{prefix}_auth_atom_id"))
    if atom_want is not None and atom != atom_want:
        return False
    sym = _c(row.get(f"{prefix}_symmetry")) or "1_555"
    if sym not in ("1_555", ""):
        return False
    ach = _c(row.get(f"{prefix}_auth_asym_id"))
    aseq = _c(row.get(f"{prefix}_auth_seq_id"))
    if ach == res["chain"] and aseq == str(res["auth_seq_id"]):
        return True
    lch = _c(row.get(f"{prefix}_label_asym_id"))
    lseq = _c(row.get(f"{prefix}_label_seq_id"))
    res_lseq = str(res["label_seq_id"] if res["label_seq_id"] is not None else res.get("seq_idx", ""))
    if lch in (res["label_asym_id"], res["chain"]) and lseq in (res_lseq, str(res["auth_seq_id"])):
        return True
    return False


def count_head_tail_struct_conn(conns: list[dict[str, str]], residues: list[dict[str, Any]]) -> int:
    if len(residues) < 3:
        return 0
    first, last = residues[0], residues[-1]
    cnt = 0
    for c in conns:
        if (c.get("conn_type_id") or "").lower() != "covale":
            continue
        fwd = _conn_matches_res_atom(c, "ptnr1", last, "C") and _conn_matches_res_atom(c, "ptnr2", first, "N")
        rev = _conn_matches_res_atom(c, "ptnr1", first, "N") and _conn_matches_res_atom(c, "ptnr2", last, "C")
        if fwd or rev:
            cnt += 1
    return cnt


def has_head_tail_struct_conn(conns: list[dict[str, str]], residues: list[dict[str, Any]]) -> bool:
    return count_head_tail_struct_conn(conns, residues) > 0


def min_dist_pts_raw(a: list[tuple[float, float, float]], b: list[tuple[float, float, float]]) -> float | None:
    """Raw unrounded finite Euclidean minimum distance between two 3D heavy-atom sets."""
    if not a or not b:
        return None
    best = float("inf")
    for ax, ay, az in a:
        for bx, by, bz in b:
            dx = ax - bx
            dy = ay - by
            dz = az - bz
            d2 = dx * dx + dy * dy + dz * dz
            if d2 < best:
                best = d2
    if not math.isfinite(best):
        return None
    return math.sqrt(best)


def min_dist_pts(a: list[tuple[float, float, float]], b: list[tuple[float, float, float]]) -> float | None:
    """Raw unrounded minimum distance (replaces legacy rounded helper)."""
    return min_dist_pts_raw(a, b)


def count_intra_ring_clashes_raw(
    binder_residues: list[dict[str, Any]],
    closing_pair: tuple[int, int] | None,
    cutoff: float = 2.0,
) -> int:
    n = len(binder_residues)
    excluded: set[tuple[int, int]] = {(i, i + 1) for i in range(n - 1)}
    if closing_pair is not None:
        excluded.add((min(closing_pair), max(closing_pair)))
    cut_sq = cutoff * cutoff
    clashes = 0
    for i in range(n):
        hi = binder_residues[i]["heavy"]
        for j in range(i + 1, n):
            if (i, j) in excluded:
                continue
            hj = binder_residues[j]["heavy"]
            for ax, ay, az in hi:
                for bx, by, bz in hj:
                    dx = ax - bx
                    dy = ay - by
                    dz = az - bz
                    if dx * dx + dy * dy + dz * dz < cut_sq:
                        clashes += 1
    return clashes


def _jacobi_eigen_symmetric_4x4(a_in: list[list[float]], max_iter: int = 100, tol: float = 1e-14) -> tuple[list[float], list[list[float]]]:
    n = 4
    a = [list(row) for row in a_in]
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for _ in range(max_iter):
        p, q, max_val = 0, 1, 0.0
        for i in range(n):
            for j in range(i + 1, n):
                val = abs(a[i][j])
                if val > max_val:
                    max_val = val
                    p, q = i, j
        if max_val < tol:
            break
        diff = a[q][q] - a[p][p]
        if abs(diff) < 1e-30:
            t = 1.0 if a[p][q] >= 0.0 else -1.0
        else:
            tau = diff / (2.0 * a[p][q])
            t = (1.0 if tau >= 0.0 else -1.0) / (abs(tau) + math.sqrt(1.0 + tau * tau))
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = a[q][p] = 0.0
        for r in range(n):
            if r != p and r != q:
                arp, arq = a[r][p], a[r][q]
                a[r][p] = a[p][r] = c * arp - s * arq
                a[r][q] = a[q][r] = s * arp + c * arq
        for r in range(n):
            vrp, vrq = v[r][p], v[r][q]
            v[r][p] = c * vrp - s * vrq
            v[r][q] = s * vrp + c * vrq
    evals = [a[i][i] for i in range(n)]
    evecs = [[v[r][i] for r in range(n)] for i in range(n)]
    return evals, evecs


def kabsch_transform_raw(
    mobile: list[tuple[float, float, float]],
    target: list[tuple[float, float, float]],
) -> tuple[list[list[float]], tuple[float, float, float]] | None:
    """Pure-stdlib Horn quaternion optimal proper rotation (R, t): aligned = R @ mobile + t."""
    n = len(mobile)
    if n < 3 or n != len(target):
        return None
    cm = (
        sum(p[0] for p in mobile) / n,
        sum(p[1] for p in mobile) / n,
        sum(p[2] for p in mobile) / n,
    )
    ct = (
        sum(q[0] for q in target) / n,
        sum(q[1] for q in target) / n,
        sum(q[2] for q in target) / n,
    )
    s = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    for p, q in zip(mobile, target):
        pm = (p[0] - cm[0], p[1] - cm[1], p[2] - cm[2])
        qm = (q[0] - ct[0], q[1] - ct[1], q[2] - ct[2])
        for i in range(3):
            for j in range(3):
                s[i][j] += pm[i] * qm[j]
    sxx, sxy, sxz = s[0]
    syx, syy, syz = s[1]
    szx, szy, szz = s[2]
    mat_n = [
        [sxx + syy + szz, syz - szy, szx - sxz, sxy - syx],
        [syz - szy, sxx - syy - szz, sxy + syx, szx + sxz],
        [szx - sxz, sxy + syx, -sxx + syy - szz, syz + szy],
        [sxy - syx, szx + sxz, syz + szy, -sxx - syy + szz],
    ]
    evals, evecs = _jacobi_eigen_symmetric_4x4(mat_n)
    best_i = max(range(4), key=lambda idx: evals[idx])
    w, x, y, z = evecs[best_i]
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    r = [
        [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - w * z), 2.0 * (x * z + w * y)],
        [2.0 * (x * y + w * z), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - w * x)],
        [2.0 * (x * z - w * y), 2.0 * (y * z + w * x), 1.0 - 2.0 * (x * x + y * y)],
    ]
    rcm = (
        r[0][0] * cm[0] + r[0][1] * cm[1] + r[0][2] * cm[2],
        r[1][0] * cm[0] + r[1][1] * cm[1] + r[1][2] * cm[2],
        r[2][0] * cm[0] + r[2][1] * cm[1] + r[2][2] * cm[2],
    )
    t = (ct[0] - rcm[0], ct[1] - rcm[1], ct[2] - rcm[2])
    return r, t


def apply_rigid_transform(
    pts: list[tuple[float, float, float]],
    r: list[list[float]],
    t: tuple[float, float, float],
) -> list[tuple[float, float, float]]:
    return [
        (
            r[0][0] * p[0] + r[0][1] * p[1] + r[0][2] * p[2] + t[0],
            r[1][0] * p[0] + r[1][1] * p[1] + r[1][2] * p[2] + t[1],
            r[2][0] * p[0] + r[2][1] * p[1] + r[2][2] * p[2] + t[2],
        )
        for p in pts
    ]


def rmsd_raw(a: list[tuple[float, float, float]], b: list[tuple[float, float, float]]) -> float | None:
    if not a or len(a) != len(b):
        return None
    acc = 0.0
    for p, q in zip(a, b):
        dx = p[0] - q[0]
        dy = p[1] - q[1]
        dz = p[2] - q[2]
        acc += dx * dx + dy * dy + dz * dz
    val = math.sqrt(acc / len(a))
    return val if math.isfinite(val) else None


def resolve_spec_residue(
    ref: dict[str, Any],
    chains: dict[str, list[dict[str, Any]]],
    numbering: list[dict[str, Any]],
) -> dict[str, Any] | None:
    ch = ref.get("chain")
    num = ref.get("number")
    scheme = ref.get("scheme", "author")
    icode = (ref.get("insertion_code") or "").strip()
    expected = (ref.get("expected_residue") or "").strip().upper()
    if ch not in chains or num is None:
        return None
    rlist = chains[ch]
    is_one_based = [r["auth_seq_id"] for r in rlist] == list(range(1, len(rlist) + 1))
    has_nonzero_offset = any(
        xw.get("chain") == ch
        and xw.get("from_scheme") == "label"
        and xw.get("to_scheme") == "author"
        and int(xw.get("offset") or 0) != 0
        for xw in numbering
    )

    def _from_crosswalk() -> dict[str, Any] | None:
        for xw in numbering:
            if xw.get("chain") == ch and xw.get("from_scheme") == "label" and xw.get("to_scheme") == "author":
                if "offset" in xw:
                    lbl = int(num) - int(xw["offset"])
                    if 1 <= lbl <= len(rlist):
                        return rlist[lbl - 1]
                elif "explicit_map" in xw:
                    lbl = next((m["from"] for m in xw["explicit_map"] if m["to"] == num), None)
                    if lbl is not None and 1 <= int(lbl) <= len(rlist):
                        return rlist[int(lbl) - 1]
        return None

    if scheme == "author":
        if is_one_based and has_nonzero_offset:
            cand = _from_crosswalk()
            if cand is not None and (not expected or cand["comp_id"].upper() == expected):
                return cand
        cand = next((r for r in rlist if r["auth_seq_id"] == num and r["ins_code"] == icode), None)
        if cand is not None and (not expected or cand["comp_id"].upper() == expected):
            return cand
        cand = _from_crosswalk()
        if cand is not None and (not expected or cand["comp_id"].upper() == expected):
            return cand
        # Still return unverified-identity match if present so caller can catch residue identity mismatch!
        return next((r for r in rlist if r["auth_seq_id"] == num and r["ins_code"] == icode), None)
    if scheme == "label":
        return next((r for r in rlist if (r["label_seq_id"] or r["seq_idx"]) == num), None)
    return None


def detect_binder_and_target_chains(
    chains: dict[str, list[dict[str, Any]]],
    conns: list[dict[str, str]],
    spec: dict[str, Any] | None,
) -> tuple[str, list[str]]:
    target_chains = [
        e["chain"] for e in (spec or {}).get("entities", [])
        if e.get("role") in ("target", "scaffold") and e.get("chain") in chains
    ]
    explicit_binders = [
        e["chain"] for e in (spec or {}).get("entities", [])
        if e.get("role") == "binder" and e.get("chain") in chains
    ]
    if explicit_binders:
        b = explicit_binders[0]
        return b, [c for c in target_chains if c != b]
    if len(chains) == 1:
        only = next(iter(chains))
        return only, []
    non_target = [c for c in chains if c not in target_chains]
    if len(non_target) == 1:
        return non_target[0], target_chains
    if non_target:
        with_conn = next((ch for ch in non_target if has_head_tail_struct_conn(conns, chains[ch])), None)
        if with_conn is not None:
            return with_conn, target_chains
        return min(non_target, key=lambda c: len(chains[c])), target_chains
    with_conn = next((ch for ch, rlist in chains.items() if has_head_tail_struct_conn(conns, rlist)), None)
    if with_conn is not None:
        return with_conn, [c for c in chains if c != with_conn]
    b = min(chains, key=lambda c: len(chains[c]))
    return b, [c for c in chains if c != b]


# --------------------------------------------------------------------------- Raw on-disk rollout parsing

def locate_rollout_jsonl(state_dir: Path, thread_id: str, recorded_path: str | None) -> Path | None:
    if not thread_id:
        return None
    if recorded_path:
        cand = Path(recorded_path)
        if cand.is_file():
            return cand
    search_roots: list[Path] = [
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


def _extract_subagent_delegations_from_row(row: dict[str, Any], payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract delegated native subagent calls (CollabAgentToolCall / subAgentActivity / spawn_agent)."""
    found: list[dict[str, Any]] = []
    kind = row.get("type")
    sub = payload.get("type")
    if kind == "event_msg" and sub in ("item_started", "item_completed"):
        item = payload.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "")
            if itype in ("collabAgentToolCall", "CollabAgentToolCall"):
                tool = str(item.get("tool") or item.get("name") or "")
                if tool in ("spawnAgent", "spawn_agent", "sendInput", "send_input", "resumeAgent", "resume_agent"):
                    targets: list[str] = []
                    for key in ("receiverThreadIds", "receiver_thread_ids"):
                        vals = item.get(key)
                        if isinstance(vals, list):
                            targets.extend(str(v) for v in vals if isinstance(v, str) and v)
                    for key in ("agentThreadId", "agent_thread_id", "child_id", "receiverThreadId"):
                        v = item.get(key)
                        if isinstance(v, str) and v:
                            targets.append(v)
                    if targets:
                        for cid in dict.fromkeys(targets):
                            found.append({"child_id": cid, "call_id": item.get("id"), "tool": tool})
                    else:
                        found.append({"child_id": None, "call_id": item.get("id"), "tool": tool})
            elif itype == "subAgentActivity" and item.get("kind") in ("started", "interacted"):
                cid = item.get("agentThreadId") or item.get("child_id")
                if isinstance(cid, str) and cid:
                    found.append({"child_id": cid, "call_id": item.get("id"), "tool": "subAgentActivity"})
    elif kind == "response_item" and sub in ("function_call", "custom_tool_call"):
        name = str(payload.get("name") or "")
        if name in ("spawn_agent", "spawnAgent"):
            found.append({"child_id": None, "call_id": payload.get("call_id"), "tool": name})
    return found


def parse_rollout_file(
    path: Path,
    thread_id: str,
    expected_provider: str | None,
    *,
    expected_session_id: str | None = None,
    expected_parent_id: str | None = None,
) -> dict[str, Any]:
    """Parse raw on-disk rollout JSONL into structured turn/meta/delegation receipts."""
    result: dict[str, Any] = {
        "exists": path.is_file(),
        "sha256": None,
        "session_meta_valid": False,
        "session_meta_reason": None,
        "observed_id": None,
        "observed_session_id": None,
        "observed_parent_thread_id": None,
        "observed_provider": None,
        "turns": {},
        "delegated_subagents": [],
    }
    if not path.is_file():
        result["session_meta_reason"] = "rollout_file_missing"
        return result
    try:
        result["sha256"] = sha256_file(path)
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            first_line = fh.readline()
            if not first_line.strip():
                result["session_meta_reason"] = "empty_rollout_file"
                return result
            header = json.loads(first_line)
            meta = header.get("payload") if isinstance(header, dict) else None
            if not isinstance(meta, dict) or header.get("type") != "session_meta":
                result["session_meta_reason"] = "missing_session_meta_header"
                return result
            obs_id = meta.get("id")
            obs_sid = meta.get("session_id", obs_id)
            obs_prov = meta.get("model_provider")
            obs_parent = meta.get("parent_thread_id")
            if not obs_parent:
                src_meta = meta.get("source")
                sub_meta = src_meta.get("subagent") if isinstance(src_meta, dict) else None
                spawn = sub_meta.get("thread_spawn") if isinstance(sub_meta, dict) else None
                obs_parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
            result["observed_id"] = obs_id
            result["observed_session_id"] = obs_sid
            result["observed_parent_thread_id"] = obs_parent
            result["observed_provider"] = obs_prov

            meta_ok = True
            reasons: list[str] = []
            if obs_id != thread_id:
                meta_ok = False
                reasons.append(f"id_mismatch({obs_id!r}!={thread_id!r})")
            if expected_session_id is not None:
                if obs_sid not in (expected_session_id, thread_id):
                    meta_ok = False
                    reasons.append(f"session_id_mismatch({obs_sid!r}!={expected_session_id!r})")
            elif obs_sid != thread_id:
                meta_ok = False
                reasons.append(f"session_id_mismatch({obs_sid!r}!={thread_id!r})")
            if expected_parent_id is not None and obs_parent and obs_parent != expected_parent_id:
                meta_ok = False
                reasons.append(f"parent_mismatch({obs_parent!r}!={expected_parent_id!r})")
            if expected_provider and expected_provider != "gx_loopback":
                if obs_prov != expected_provider:
                    meta_ok = False
                    reasons.append(f"provider_mismatch({obs_prov!r}!={expected_provider!r})")
            result["session_meta_valid"] = meta_ok
            if reasons:
                result["session_meta_reason"] = "; ".join(reasons)

            turns: dict[str, dict[str, Any]] = {}
            delegated: list[dict[str, Any]] = []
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
                        "provider": obs_prov,
                        "model": None,
                        "has_start": True,
                        "has_response": False,
                        "has_completion": False,
                        "aborted": False,
                        "token_usage_records": 0,
                        "response_ids": [],
                        "session_meta_valid": meta_ok,
                    }
                for d_item in _extract_subagent_delegations_from_row(row, payload):
                    d_item["owner_turn_id"] = tid if isinstance(tid, str) and tid else active
                    delegated.append(d_item)
                cur_tid = tid if isinstance(tid, str) and tid else (active or "")
                cur = turns.get(cur_tid)
                if cur is None:
                    continue
                if kind == "turn_context" and (tid == active or cur_tid == active):
                    if isinstance(payload.get("model"), str) and payload["model"]:
                        cur["model"] = payload["model"]
                elif (
                    kind == "token_usage_record"
                    and (tid == active or cur_tid == active)
                    and payload.get("thread_id") == thread_id
                    and isinstance(payload.get("response_id"), str)
                    and payload["response_id"]
                ):
                    cur["has_response"] = True
                    cur["token_usage_records"] += 1
                    rid_val = payload["response_id"]
                    if rid_val not in cur["response_ids"]:
                        cur["response_ids"].append(rid_val)
                elif kind == "response_item" and active and (
                    sub in ("reasoning", "custom_tool_call", "function_call")
                    or (sub == "message" and payload.get("role") == "assistant")
                ):
                    cur["has_response"] = True
                elif kind == "event_msg" and sub in ("task_complete", "turn_complete") and (tid == active or tid is None):
                    cur["has_completion"] = True
                    active = None
                elif kind == "event_msg" and sub == "turn_aborted" and (tid == active or tid is None):
                    cur["aborted"] = True
                    active = None
            result["turns"] = turns
            result["delegated_subagents"] = delegated
    except (OSError, ValueError) as exc:
        result["session_meta_valid"] = False
        result["session_meta_reason"] = f"rollout_parse_error: {type(exc).__name__}"
    return result


def parse_rollout_turns(path: Path, thread_id: str, expected_provider: str | None) -> dict[str, dict[str, Any]]:
    """Backward-compatible wrapper returning parsed turn receipts when session_meta matches."""
    if not expected_provider or expected_provider == "gx_loopback":
        return {}
    parsed = parse_rollout_file(path, thread_id, expected_provider)
    if not parsed.get("session_meta_valid"):
        return {}
    return parsed.get("turns") or {}


# --------------------------------------------------------------------------- Helpers for v2 verdicts & topology_evidence

def _verdict_category(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return "PASS" if val else "REJECTED"
    s = str(val).strip().upper()
    if s in ("PASS", "PASSED", "PROMOTABLE", "ACCEPT", "ACCEPTED", "OK", "VALID", "TRUE"):
        return "PASS"
    if s in ("REJECTED", "REJECT", "FAIL", "FAILED", "FALSE"):
        return "REJECTED"
    if s in ("INSUFFICIENT_EVIDENCE", "INCONCLUSIVE", "UNASSESSED", "UNKNOWN"):
        return "INSUFFICIENT_EVIDENCE"
    if s in ("NOT_APPLICABLE", "N/A", "NA", "SKIPPED"):
        return "NOT_APPLICABLE"
    return s


def _check_branch_version_verification(bvv: Any) -> tuple[bool, str]:
    if isinstance(bvv, bool):
        return bvv, ("verified" if bvv else "branch_version_verification=False")
    if isinstance(bvv, dict):
        checked_roles = bvv.get("checked_roles")
        if isinstance(checked_roles, list):
            for role_rec in checked_roles:
                if isinstance(role_rec, dict):
                    rst = str(role_rec.get("status", "")).upper()
                    if rst and rst not in ("PASS", "PASSED", "OK", "VERIFIED", "MATCHED", "VALID", "NO_GOVERNING_ADOPTION"):
                        return False, f"checked_roles[{role_rec.get('role')}].status={rst}"
        for flag in ("passed", "verified", "ok", "matched"):
            if flag in bvv:
                if bvv[flag] is False:
                    return False, f"branch_version_verification.{flag}=False"
                if bvv[flag] is True:
                    status = str(bvv.get("status", "")).upper()
                    if status in ("FAIL", "FAILED", "MISMATCH", "STALE", "ERROR", "INVALID"):
                        return False, f"branch_version_verification.status={status}"
                    return True, status or "verified"
        status = str(bvv.get("status", "")).upper()
        if status in ("PASS", "PASSED", "OK", "VERIFIED", "MATCHED", "VALID", "NO_GOVERNING_ADOPTION"):
            return True, f"status={status}"
        if status in ("FAIL", "FAILED", "MISMATCH", "STALE", "ERROR", "INVALID"):
            return False, f"status={status}"
        return False, "branch_version_verification lacks pass/verified signal"
    return False, f"invalid branch_version_verification type {type(bvv).__name__}"


def _verify_topology_evidence(
    topo: Any,
    *,
    conn_present: bool,
    conn_count: int,
    bond_raw: float | None,
    bond_ok: bool,
    tolerance: float,
) -> tuple[bool, list[str], int]:
    """Verify 4-source topology_evidence structure and cross-check against independent mmCIF parse."""
    issues: list[str] = []
    sources_list: list[tuple[str, Any]] = []
    meta_keys = {
        "schema", "summary", "verdict", "overall", "complete", "sources_count",
        "source_count", "all_passed", "consistent", "all_consistent", "passed",
        "closed", "verified", "chemistry",
    }
    if isinstance(topo, dict):
        if isinstance(topo.get("sources"), list):
            sources_list = [(str(s.get("source") or s.get("name") or f"src_{i}"), s) for i, s in enumerate(topo["sources"]) if isinstance(s, dict)]
        elif isinstance(topo.get("sources"), dict):
            sources_list = [(str(k), v) for k, v in topo["sources"].items()]
        else:
            sources_list = [(str(k), v) for k, v in topo.items() if k not in meta_keys]
    elif isinstance(topo, list):
        sources_list = [(str(s.get("source") or s.get("name") or f"src_{i}"), s) for i, s in enumerate(topo) if isinstance(s, dict)]
    else:
        return False, ["topology_evidence is neither dict nor list"], 0

    src_count = len(sources_list)
    if src_count < 4:
        issues.append(f"topology_evidence requires 4 sources, found {src_count}")

    src_by_name = {k: v for k, v in sources_list if isinstance(v, dict)}

    # Explicit Repair 2 4-source schema:
    # (input_closure_requirement, raw_model_connectivity, gx_added_annotation, coordinate_measured_closure)
    gx_ann = src_by_name.get("gx_added_annotation")
    raw_conn_src = src_by_name.get("raw_model_connectivity")
    if isinstance(gx_ann, dict):
        if gx_ann.get("counts_as_independent_evidence") is not False:
            issues.append("topology_evidence[gx_added_annotation].counts_as_independent_evidence must be False")
        gx_appended = bool(gx_ann.get("appended"))
        if gx_appended:
            if not bond_ok:
                issues.append("topology_evidence[gx_added_annotation].appended=True on unclosed structure")
            if not conn_present:
                issues.append("topology_evidence[gx_added_annotation].appended=True yet on-disk _struct_conn absent")
        elif isinstance(raw_conn_src, dict):
            if isinstance(raw_conn_src.get("present"), bool) and raw_conn_src["present"] != conn_present:
                issues.append(f"topology_evidence[raw_model_connectivity].present={raw_conn_src['present']} != recomputed {conn_present}")
            if isinstance(raw_conn_src.get("declared_connections"), int) and raw_conn_src["declared_connections"] != conn_count:
                issues.append(f"topology_evidence[raw_model_connectivity].declared_connections={raw_conn_src['declared_connections']} != recomputed {conn_count}")

    for sname, sbody in sources_list:
        lname = sname.lower()
        if not isinstance(sbody, dict):
            continue
        # Cross-check _struct_conn source (skip raw_model_connectivity when gx_added_annotation already handled it)
        if sname != "raw_model_connectivity" and ("struct_conn" in lname or "declared_connections" in sbody or "struct_conn_present" in sbody):
            if "present" in sbody and isinstance(sbody["present"], bool) and sbody["present"] != conn_present:
                issues.append(f"topology_evidence[{sname}].present={sbody['present']} != recomputed {conn_present}")
            if "struct_conn_present" in sbody and isinstance(sbody["struct_conn_present"], bool) and sbody["struct_conn_present"] != conn_present:
                issues.append(f"topology_evidence[{sname}].struct_conn_present={sbody['struct_conn_present']} != recomputed {conn_present}")
            if "declared_connections" in sbody and isinstance(sbody["declared_connections"], int):
                if (sbody["declared_connections"] > 0) != conn_present or sbody["declared_connections"] != conn_count:
                    issues.append(f"topology_evidence[{sname}].declared_connections={sbody['declared_connections']} != recomputed {conn_count}")
            if "passed" in sbody and isinstance(sbody["passed"], bool) and sbody["passed"] != conn_present:
                issues.append(f"topology_evidence[{sname}].passed={sbody['passed']} != recomputed {conn_present}")
        # Cross-check 3D bond geometry source (supports both Repair 2 coordinate_measured_closure and generic)
        if any(tok in lname for tok in ("bond", "geometry", "3d", "distance", "coordinate_measured")) or any(
            k in sbody for k in ("raw_bond_length_angstrom", "bond_length_angstrom", "raw_distance_angstrom", "closure_bond_angstrom")
        ):
            for dk in ("raw_bond_length_angstrom", "bond_length_angstrom", "raw_distance_angstrom", "closure_bond_angstrom", "measured_angstrom"):
                rep_d = finite_float(sbody.get(dk))
                if rep_d is not None and bond_raw is not None:
                    if abs(rep_d - bond_raw) > tolerance:
                        issues.append(
                            f"topology_evidence[{sname}].{dk}={rep_d} differs from recomputed {bond_raw:.6f} (> {tolerance} A)"
                        )
            for bk in ("in_range", "bond_in_range", "bond_length_in_range", "passed"):
                if bk in sbody and isinstance(sbody[bk], bool) and sbody[bk] != bond_ok:
                    issues.append(f"topology_evidence[{sname}].{bk}={sbody[bk]} != recomputed {bond_ok}")

    # Cross-check top-level topology summary if present
    if isinstance(topo, dict):
        for tk in ("closed", "all_passed", "passed", "verified"):
            if tk in topo and isinstance(topo[tk], bool):
                expected_closed = bool(bond_ok and conn_present)
                if topo[tk] and not expected_closed:
                    issues.append(f"topology_evidence.{tk}=True contradicts recomputed bond_ok={bond_ok}, conn_present={conn_present}")

    return len(issues) == 0, issues, src_count


def _extract_raw_measurement(sources: list[dict[str, Any]], keys: tuple[str, ...]) -> tuple[str | None, float | None]:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for k in keys:
            if k in src and src[k] is not None:
                val = finite_float(src[k])
                if val is not None:
                    return k, val
    return None, None


# --------------------------------------------------------------------------- Main auditor

def audit_state(
    state_dir: Path,
    *,
    run_id: str | None = None,
    expected_mode: str | None = None,
    require_complete: bool = False,
    require_recipe: bool = False,
    strict: bool | None = None,
    historical: bool = False,
    require_v2: bool = False,
    recomputation_tolerance_angstrom: float = DEFAULT_RECOMPUTATION_TOLERANCE_ANGSTROM,
) -> dict[str, Any]:
    """Independently audit a single GX macrocycle Run in strict read-only mode."""
    state_dir = Path(state_dir).expanduser().resolve()
    db_path = state_dir / "gx.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"Missing gx.db in {state_dir}")

    if strict is None:
        strict_mode = not historical
    else:
        strict_mode = bool(strict) and not historical

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.DatabaseError:
        pass

    strict_errors: list[str] = []
    historical_errors: list[str] = []
    historical_uncollected: list[dict[str, Any]] = []
    recomputed_today: list[dict[str, Any]] = []

    def add_error(msg: str, *, historical_fatal: bool = True) -> None:
        if msg not in strict_errors:
            strict_errors.append(msg)
        if historical_fatal and msg not in historical_errors:
            historical_errors.append(msg)

    def add_uncollected(item: str, category: str, reason: str) -> None:
        key = (item, category)
        if not any((x["item"], x["category"]) == key for x in historical_uncollected):
            historical_uncollected.append({
                "item": item,
                "category": category,
                "status": "HISTORICAL_UNCOLLECTED",
                "reason": reason,
            })

    def has_table(name: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None

    def table_cols(name: str) -> set[str]:
        if not has_table(name):
            return set()
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({name})")}

    def _finalize_early(target_rid: str | None, all_run_ids: list[str]) -> dict[str, Any]:
        empty_ledger = build_reconciliation_ledger(
            expected=[], present=[], matched=[], missing=[], mismatched=[], unexpected=[], duplicate=[]
        )
        rep = {
            "state_dir": str(state_dir),
            "run_id": target_rid,
            "available_run_ids": all_run_ids,
            "audit_mode": "historical" if historical else "strict",
            "strict_mode": strict_mode,
            "require_complete": require_complete,
            "require_v2": require_v2,
            "recomputation_tolerance_angstrom": float(recomputation_tolerance_angstrom),
            "is_historical_archive": False,
            "historical_verdict": "FAIL",
            "strict_v2_verdict": "FAIL",
            "passed": False,
            "errors": list(strict_errors),
            "historical_errors": list(historical_errors),
            "historical_uncollected": historical_uncollected,
            "recomputed_today": recomputed_today,
            "artifacts_reconciliation": empty_ledger,
            "obligations_reconciliation": empty_ledger,
            "turns_reconciliation": empty_ledger,
            "subagents_reconciliation": empty_ledger,
            "reconciliation_ledger": merge_reconciliation_ledgers({
                "obligations": empty_ledger,
                "artifacts": empty_ledger,
                "turns": empty_ledger,
                "subagents": empty_ledger,
            }),
            "checks": {},
        }
        return sanitize_report(rep)

    try:
        # ------------------------------------------------------------------- 1. Single-Run Lock
        run_cols = table_cols("runs")
        sel_run_cols = [c for c in ("run_id", "project_ref", "objective", "status", "inputs_json", "host_json", "created_at", "updated_at") if c in run_cols]
        all_runs = [dict(r) for r in conn.execute(f"SELECT {', '.join(sel_run_cols)} FROM runs ORDER BY created_at, run_id")]
        all_run_ids = [str(r["run_id"]) for r in all_runs]

        target_run_id: str | None = None
        if run_id is not None:
            if run_id not in all_run_ids:
                add_error(f"Requested --run-id {run_id!r} not found in gx.db (available: {all_run_ids})")
                return _finalize_early(run_id, all_run_ids)
            target_run_id = run_id
        else:
            if len(all_run_ids) == 0:
                add_error("No runs found in gx.db; empty workspace cannot pass audit")
                return _finalize_early(None, all_run_ids)
            if len(all_run_ids) > 1:
                add_error(
                    f"Multiple runs found in gx.db ({all_run_ids}); specify --run-id explicitly for single-run isolation"
                )
                return _finalize_early(None, all_run_ids)
            target_run_id = all_run_ids[0]

        run_row = dict(conn.execute(
            f"SELECT {', '.join(sel_run_cols)} FROM runs WHERE run_id=?",
            (target_run_id,),
        ).fetchone())
        run_inputs = safe_json_loads(run_row.get("inputs_json"), {}) or {}
        runs = [{
            k: v for k, v in run_row.items()
            if k not in ("inputs_json", "host_json")
        }]

        # Strictly single-run SQL queries (EVERY query filtered by target_run_id!)
        root_cols = table_cols("p0_roots")
        sel_root_cols = [c for c in (
            "root_key", "run_id", "task_id", "role", "pool_id", "seat_category",
            "provider", "model", "effort", "state", "thread_id", "effective_profile_json",
        ) if c in root_cols]
        roots = (
            [dict(r) for r in conn.execute(
                f"SELECT {', '.join(sel_root_cols)} FROM p0_roots WHERE run_id=? ORDER BY rowid",
                (target_run_id,),
            )]
            if sel_root_cols else []
        )

        job_cols = table_cols("jobs")
        sel_job_cols = [c for c in (
            "job_id", "run_id", "path_id", "task_id", "job_attempt", "capability_id",
            "capability_version", "env_id", "status", "input_manifest_ref",
            "submit_intent_json", "outcome_json", "exit_code", "created_at", "finished_at",
        ) if c in job_cols]
        jobs = (
            [dict(r) for r in conn.execute(
                f"SELECT {', '.join(sel_job_cols)} FROM jobs WHERE run_id=? ORDER BY created_at, job_id",
                (target_run_id,),
            )]
            if sel_job_cols else []
        )

        art_cols = table_cols("artifacts")
        sel_art_cols = [c for c in (
            "artifact_ref", "run_id", "path_id", "task_id", "job_id", "namespace",
            "rel_path", "kind", "media_type", "sha256", "bytes", "origin", "provenance_json", "published", "created_at",
        ) if c in art_cols]
        all_run_artifacts = (
            [dict(r) for r in conn.execute(
                f"SELECT {', '.join(sel_art_cols)} FROM artifacts WHERE run_id=? ORDER BY rowid",
                (target_run_id,),
            )]
            if sel_art_cols else []
        )
        artifacts = [a for a in all_run_artifacts if a.get("published", 1) == 1]

        # Execution manifests strictly joined to jobs WHERE run_id = ?
        manifests_by_job: dict[str, dict[str, Any]] = {}
        if has_table("p0_execution_manifests"):
            for r in conn.execute(
                "SELECT m.job_id, m.admission_json, m.admission_sha256, m.completion_json, m.completion_sha256 "
                "FROM p0_execution_manifests m JOIN jobs j ON j.job_id = m.job_id "
                "WHERE j.run_id=?",
                (target_run_id,),
            ):
                manifests_by_job[str(r["job_id"])] = dict(r)

        # Goals strictly for target_run_id
        goals: list[dict[str, Any]] = []
        if has_table("v6_goals"):
            gcols = [c for c in ("run_id", "goal", "status", "goal_version", "capabilities_json", "materials_json", "limits_json", "stop_decision_ref") if c in table_cols("v6_goals")]
            if gcols:
                goals = [dict(r) for r in conn.execute(
                    f"SELECT {', '.join(gcols)} FROM v6_goals WHERE run_id=?",
                    (target_run_id,),
                )]

        # Decisions, nodes, branches, modules strictly for target_run_id
        decisions: list[dict[str, Any]] = []
        if has_table("v6_decisions"):
            dcols = [c for c in ("decision_ref", "run_id", "task_id", "thread_id", "turn_id", "call_id", "request_json", "receipt_json") if c in table_cols("v6_decisions")]
            if dcols:
                decisions = [dict(r) for r in conn.execute(
                    f"SELECT {', '.join(dcols)} FROM v6_decisions WHERE run_id=? ORDER BY rowid",
                    (target_run_id,),
                )]

        v6_nodes: list[dict[str, Any]] = []
        if has_table("v6_nodes"):
            ncols = [c for c in ("node_id", "run_id", "branch_id", "version", "decision_ref", "spec_json", "status", "job_id", "result_ref") if c in table_cols("v6_nodes")]
            if ncols:
                v6_nodes = [dict(r) for r in conn.execute(
                    f"SELECT {', '.join(ncols)} FROM v6_nodes WHERE run_id=? ORDER BY rowid",
                    (target_run_id,),
                )]

        v62_modules: list[dict[str, Any]] = []
        if has_table("v62_modules"):
            mcols = [c for c in ("module_instance_id", "run_id", "scope", "branch_id", "module_id", "module_version", "goal_version", "round", "status", "snapshot_json") if c in table_cols("v62_modules")]
            if mcols:
                v62_modules = [dict(r) for r in conn.execute(
                    f"SELECT {', '.join(mcols)} FROM v62_modules WHERE run_id=? ORDER BY rowid",
                    (target_run_id,),
                )]

        v62_module_reports: list[dict[str, Any]] = []
        if has_table("v62_module_reports"):
            mrcols = [c for c in ("module_instance_id", "run_id", "report_ref", "receipt_json") if c in table_cols("v62_module_reports")]
            if mrcols:
                v62_module_reports = [dict(r) for r in conn.execute(
                    f"SELECT {', '.join(mrcols)} FROM v62_module_reports WHERE run_id=? ORDER BY rowid",
                    (target_run_id,),
                )]

        # Dual-pool seats & handoffs strictly for target_run_id
        scope_seats: list[dict[str, Any]] = []
        if has_table("p0_scope_seats"):
            scols = [c for c in ("run_id", "scope", "pool_id", "model_provider", "model", "reasoning_effort", "seat_category", "role") if c in table_cols("p0_scope_seats")]
            if scols:
                scope_seats = [dict(r) for r in conn.execute(
                    f"SELECT {', '.join(scols)} FROM p0_scope_seats WHERE run_id=? ORDER BY rowid",
                    (target_run_id,),
                )]

        report_handoffs: list[dict[str, Any]] = []
        if has_table("p0_report_handoffs"):
            rhcols = [c for c in ("report_ref", "run_id", "module_instance_id", "report_status", "handoff_state", "pool_id", "seat_category", "provider", "model", "adopted_decision_ref") if c in table_cols("p0_report_handoffs")]
            if rhcols:
                report_handoffs = [dict(r) for r in conn.execute(
                    f"SELECT {', '.join(rhcols)} FROM p0_report_handoffs WHERE run_id=? ORDER BY rowid",
                    (target_run_id,),
                )]

        handoff_transitions: list[dict[str, Any]] = []
        if has_table("p0_report_handoff_transitions"):
            htcols = table_cols("p0_report_handoff_transitions")
            if "run_id" in htcols:
                handoff_transitions = [dict(r) for r in conn.execute(
                    "SELECT run_id, report_ref, module_instance_id, state, thread_id, turn_id, at "
                    "FROM p0_report_handoff_transitions WHERE run_id=? ORDER BY rowid",
                    (target_run_id,),
                )]

        has_handoff_facts_table = has_table("p0_report_handoff_facts")
        handoff_facts: list[dict[str, Any]] = []
        if has_handoff_facts_table:
            hfcols = table_cols("p0_report_handoff_facts")
            if "run_id" in hfcols:
                handoff_facts = [dict(r) for r in conn.execute(
                    "SELECT * FROM p0_report_handoff_facts WHERE run_id=? ORDER BY rowid",
                    (target_run_id,),
                )]
            elif "report_ref" in hfcols and has_table("p0_report_handoffs"):
                handoff_facts = [dict(r) for r in conn.execute(
                    "SELECT f.* FROM p0_report_handoff_facts f "
                    "JOIN p0_report_handoffs h ON h.report_ref = f.report_ref "
                    "WHERE h.run_id=? ORDER BY f.rowid",
                    (target_run_id,),
                )]

        # Branch adopted versions (Repair 1 table, if present)
        branch_adopted_versions: list[dict[str, Any]] = []
        if has_table("p0_branch_adopted_versions"):
            branch_adopted_versions = [dict(r) for r in conn.execute(
                "SELECT * FROM p0_branch_adopted_versions WHERE run_id=? ORDER BY rowid",
                (target_run_id,),
            )]

        # Recipes: run-owned vs explicit verified cross-run imported receipts (never execution outputs!)
        saved_recipes: list[dict[str, Any]] = []
        if has_table("v6_saved_recipes"):
            saved_recipes = [dict(r) for r in conn.execute(
                "SELECT reference, digest, source_run FROM v6_saved_recipes WHERE source_run=?",
                (target_run_id,),
            )]
        imported_recipes: list[dict[str, Any]] = []
        if has_table("events"):
            for r in conn.execute(
                "SELECT event_id, subject_id, payload_json FROM events "
                "WHERE subject_kind='portable_recipe' AND kind='research.recipe.imported' ORDER BY event_id"
            ):
                p = safe_json_loads(r["payload_json"], {}) or {}
                if isinstance(p, dict) and p.get("digest"):
                    imported_recipes.append({
                        "reference": r["subject_id"],
                        "digest": p.get("digest"),
                        "source_run": p.get("source_run"),
                        "import_event_id": r["event_id"],
                        "imported": True,
                    })

        # Turns & subagent meters strictly filtered by target_run_id
        turn_usage: list[dict[str, Any]] = []
        turn_rows: list[dict[str, Any]] = []
        if has_table("p0_root_turn_usage") and has_table("p0_roots"):
            ucols = table_cols("p0_root_turn_usage")
            tot_expr = "COALESCE(u.total_tokens, 0)" if "total_tokens" in ucols else "0"
            reason_expr = "u.metering_reason" if "metering_reason" in ucols else "NULL AS metering_reason"
            pool_expr = "r.pool_id" if "pool_id" in root_cols else "NULL AS pool_id"
            seat_expr = "r.seat_category" if "seat_category" in root_cols else "NULL AS seat_category"
            prov_expr = "r.provider" if "provider" in root_cols else "NULL AS provider"
            turn_usage = [dict(r) for r in conn.execute(
                f"SELECT COALESCE(r.role, 'unknown') AS role, u.terminal_status, {reason_expr}, "
                f"COUNT(*) AS count, SUM({tot_expr}) AS total_tokens "
                f"FROM p0_root_turn_usage u JOIN p0_roots r ON r.thread_id = u.thread_id "
                f"WHERE r.run_id=? "
                f"GROUP BY COALESCE(r.role, 'unknown'), u.terminal_status, "
                f"{'u.metering_reason' if 'metering_reason' in ucols else 'NULL'}",
                (target_run_id,),
            )]
            turn_rows = [dict(r) for r in conn.execute(
                f"SELECT r.run_id, COALESCE(r.role, 'unknown') AS role, {pool_expr}, {seat_expr}, "
                f"{prov_expr}, r.model, u.thread_id, u.turn_id, u.terminal_status, {reason_expr} "
                f"FROM p0_root_turn_usage u JOIN p0_roots r ON r.thread_id = u.thread_id "
                f"WHERE r.run_id=? ORDER BY u.rowid",
                (target_run_id,),
            )]

        native_child_meters: list[dict[str, Any]] = []
        native_child_usage: list[dict[str, Any]] = []
        if has_table("p0_native_child_meters"):
            native_child_meters = [dict(r) for r in conn.execute(
                "SELECT child_id, run_id, root_id, parent_id, owner_turn, metadata_verified, awaiting_turn "
                "FROM p0_native_child_meters WHERE run_id=? ORDER BY rowid",
                (target_run_id,),
            )]
            if has_table("p0_native_child_usage"):
                native_child_usage = [dict(r) for r in conn.execute(
                    "SELECT u.child_id, u.turn_id, u.owner_turn, u.total_tokens, u.terminal "
                    "FROM p0_native_child_usage u "
                    "JOIN p0_native_child_meters m ON m.child_id = u.child_id "
                    "WHERE m.run_id=? ORDER BY u.rowid",
                    (target_run_id,),
                )]

        host_histories: dict[str, str] = {}
        if has_table("p0_usage_host_histories"):
            hh_cols = table_cols("p0_usage_host_histories")
            if "run_id" in hh_cols:
                for r in conn.execute(
                    "SELECT thread_id, path FROM p0_usage_host_histories WHERE run_id=? AND path IS NOT NULL",
                    (target_run_id,),
                ):
                    host_histories[str(r["thread_id"])] = str(r["path"])
            else:
                run_thread_ids = {str(r["thread_id"]) for r in roots if r.get("thread_id")} | {
                    str(c["child_id"]) for c in native_child_meters if c.get("child_id")
                }
                if run_thread_ids:
                    placeholders = ",".join("?" for _ in run_thread_ids)
                    for r in conn.execute(
                        f"SELECT thread_id, path FROM p0_usage_host_histories WHERE path IS NOT NULL AND thread_id IN ({placeholders})",
                        tuple(sorted(run_thread_ids)),
                    ):
                        host_histories[str(r["thread_id"])] = str(r["path"])
    finally:
        conn.close()

    # ----------------------------------------------------------------------- 2. Summaries & Setup
    report: dict[str, Any] = {
        "state_dir": str(state_dir),
        "run_id": target_run_id,
        "available_run_ids": all_run_ids,
        "audit_mode": "historical" if historical else "strict",
        "strict_mode": strict_mode,
        "require_complete": require_complete,
        "require_v2": require_v2,
        "recomputation_tolerance_angstrom": float(recomputation_tolerance_angstrom),
        "runs": runs,
        "goals": goals,
        "saved_recipes": saved_recipes,
        "imported_recipes": imported_recipes,
        "pools_observed": sorted({r["pool_id"] for r in roots if r.get("pool_id")}),
        "scope_seats": scope_seats,
        "handoff_transitions_count": len(handoff_transitions),
        "handoff_states_observed": sorted({h["state"] for h in handoff_transitions if h.get("state")}),
        "handoff_facts_count": len(handoff_facts),
        "turn_usage_summary": turn_usage,
        "checks": {},
    }

    jobs_by_id = {str(j["job_id"]): j for j in jobs}
    by_cap: dict[str, int] = {}
    succ_by_cap: dict[str, int] = {}
    succ_by_base_cap: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for j in jobs:
        cap = f"{j['capability_id']}@{j['capability_version']}"
        by_cap[cap] = by_cap.get(cap, 0) + 1
        if j.get("status") == "SUCCEEDED":
            succ_by_cap[cap] = succ_by_cap.get(cap, 0) + 1
            succ_by_base_cap[str(j["capability_id"])].append(j)

    report["jobs_summary"] = {
        "total": len(jobs),
        "succeeded": sum(1 for j in jobs if j.get("status") == "SUCCEEDED"),
        "by_capability": by_cap,
        "succeeded_by_capability": succ_by_cap,
    }

    # Check if run looks like a pre-repair historical @1 archive
    macro_jobs = [j for j in jobs if str(j.get("capability_id")) in MACROCYCLE_STAGE_BY_CAP]
    uses_v2_caps = any(str(j.get("capability_version")) == "2" for j in macro_jobs)
    uses_v1_only_caps = bool(macro_jobs) and all(str(j.get("capability_version")) == "1" for j in macro_jobs)
    has_any_bvv = False
    for mrow in manifests_by_job.values():
        adm = safe_json_loads(mrow.get("admission_json"), {}) or {}
        if isinstance(adm, dict) and adm.get("branch_version_verification") is not None:
            has_any_bvv = True
            break

    if not has_handoff_facts_table:
        if require_v2:
            add_error("Missing required v2 table p0_report_handoff_facts", historical_fatal=False)
        else:
            add_uncollected(
                "p0_report_handoff_facts",
                "handoff_facts_table",
                "Table p0_report_handoff_facts absent in pre-repair schema",
            )
    if uses_v1_only_caps:
        add_uncollected(
            "macrocycle_capabilities@2",
            "capability_version",
            "Run executed @1 macrocycle plugins rather than @2",
        )
    if macro_jobs and not has_any_bvv:
        if require_v2:
            add_error("Missing branch_version_verification in execution manifests for v2 run", historical_fatal=False)
        else:
            add_uncollected(
                "branch_version_verification",
                "execution_manifest_v2",
                "No branch_version_verification field present in admitted manifests",
            )

    # ----------------------------------------------------------------------- 3. Authority B: Artifacts Reconciliation
    art_root = state_dir / "artifacts"

    # Parse manifests and construct independent expected artifact inventory
    expected_art_map: dict[str, dict[str, Any]] = {}
    expected_art_list: list[dict[str, Any]] = []
    art_duplicates: list[dict[str, Any]] = []
    job_declared_optional: dict[str, set[str]] = collections.defaultdict(set)
    job_declared_dirs: dict[str, set[str]] = collections.defaultdict(set)
    parsed_manifests: dict[str, tuple[dict[str, Any], dict[str, Any] | None]] = {}

    def _register_expected_artifact(key: str, entry: dict[str, Any]) -> None:
        if key in expected_art_map:
            # Merge richer pin info if one came from output_declarations and another from sealed outcome
            prev = expected_art_map[key]
            for fld in ("expected_artifact_ref", "expected_sha256", "expected_kind", "expected_bytes"):
                if prev.get(fld) is None and entry.get(fld) is not None:
                    prev[fld] = entry[fld]
                elif prev.get(fld) is not None and entry.get(fld) is not None and prev[fld] != entry[fld]:
                    add_error(
                        f"Conflicting upstream expectation for {key} field {fld}: "
                        f"{prev[fld]!r} vs {entry[fld]!r}"
                    )
            return
        expected_art_map[key] = entry
        expected_art_list.append(entry)

    for j in jobs:
        jid = str(j["job_id"])
        cap_id = str(j["capability_id"])
        status = str(j.get("status") or "")
        mrow = manifests_by_job.get(jid)
        adm: dict[str, Any] = {}
        comp: dict[str, Any] | None = None

        if mrow is not None:
            adm = safe_json_loads(mrow.get("admission_json"), {}) or {}
            comp = safe_json_loads(mrow.get("completion_json"), None)
            parsed_manifests[jid] = (adm, comp)
            if adm.get("run_id") and adm.get("run_id") != target_run_id:
                add_error(f"Manifest run_id mismatch for job {jid}: {adm.get('run_id')!r} != {target_run_id!r}")
            if adm.get("job_id") and adm.get("job_id") != jid:
                add_error(f"Manifest job_id mismatch for job {jid}: {adm.get('job_id')!r}")
            if comp is not None:
                if comp.get("admission_sha256") and mrow.get("admission_sha256") and comp["admission_sha256"] != mrow["admission_sha256"]:
                    add_error(f"Completion manifest admission_sha256 mismatch for job {jid}")
                if comp.get("job_id") and comp["job_id"] != jid:
                    add_error(f"Completion manifest job_id mismatch for job {jid}")

        if status != "SUCCEEDED":
            continue

        # Sealed outputs from jobs.outcome_json and p0_execution_manifests.completion_json
        outcome = safe_json_loads(j.get("outcome_json"), {}) or {}
        outcome_outputs = [o for o in (outcome.get("outputs") or []) if isinstance(o, dict)]
        comp_outputs = [o for o in ((comp or {}).get("outputs") or []) if isinstance(o, dict)]
        comp_logs = [o for o in ((comp or {}).get("logs") or []) if isinstance(o, dict)]

        sealed_by_name: dict[str, dict[str, Any]] = {}
        for source_label, items in (
            ("completion_manifest", [*comp_outputs, *comp_logs]),
            ("job_outcome", outcome_outputs),
        ):
            for item in items:
                oname = str(item.get("output_name") or normalize_output_name(item.get("rel_path") or "") or item.get("name") or "")
                if not oname:
                    continue
                kind_norm = normalize_kind(item.get("kind"))
                is_log = kind_norm in LOG_ARTIFACT_KINDS
                if item.get("runner_sha256") and item.get("sha256") and item["runner_sha256"] != item["sha256"]:
                    add_error(f"Job {jid} output {oname} runner_sha256 != published sha256")
                sha = item.get("sha256") or item.get("runner_sha256")
                aref = item.get("artifact_ref")
                if oname in sealed_by_name:
                    prev = sealed_by_name[oname]
                    if prev.get("artifact_ref") and aref and prev["artifact_ref"] != aref:
                        add_error(f"Job {jid} output {oname} artifact_ref differs between manifest and outcome")
                    if prev.get("sha256") and sha and prev["sha256"] != sha:
                        add_error(f"Job {jid} output {oname} sha256 differs between manifest and outcome")
                else:
                    sealed_by_name[oname] = {
                        "output_name": oname,
                        "artifact_ref": aref,
                        "sha256": sha,
                        "kind": kind_norm,
                        "bytes": item.get("bytes"),
                        "is_log": is_log,
                        "source": source_label,
                    }

        for oname, sitem in sealed_by_name.items():
            key = f"job:{jid}:{oname}"
            _register_expected_artifact(key, {
                "identity_key": key,
                "job_id": jid,
                "output_name": oname,
                "expected_artifact_ref": sitem["artifact_ref"],
                "expected_sha256": sitem["sha256"],
                "expected_kind": sitem["kind"],
                "expected_bytes": sitem["bytes"],
                "is_log": sitem["is_log"],
                "required": True,
                "authority": sitem["source"],
            })

        # Admitted output_declarations (independent of outcome_json & artifacts table!)
        decls = adm.get("output_declarations") if isinstance(adm.get("output_declarations"), list) else []
        declared_names: set[str] = set()
        for decl in decls:
            if not isinstance(decl, dict) or not decl.get("name"):
                continue
            dname = str(decl["name"])
            dkind_raw = str(decl.get("kind") or "")
            dkind = normalize_kind(dkind_raw)
            is_dir = dkind_raw.startswith("dir:")
            declared_names.add(dname)
            if is_dir:
                job_declared_dirs[jid].add(dname)
            elif decl.get("required"):
                key = f"job:{jid}:{dname}"
                _register_expected_artifact(key, {
                    "identity_key": key,
                    "job_id": jid,
                    "output_name": dname,
                    "expected_artifact_ref": None,
                    "expected_sha256": None,
                    "expected_kind": dkind,
                    "expected_bytes": None,
                    "is_log": False,
                    "required": True,
                    "authority": "output_declarations",
                })
            else:
                job_declared_optional[jid].add(dname)

        # Fallback to known macrocycle capability contracts if output_declarations absent/minimal
        for req_name, req_kind in KNOWN_CAPABILITY_REQUIRED_OUTPUTS.get(cap_id, ()):
            if req_name not in declared_names:
                key = f"job:{jid}:{req_name}"
                _register_expected_artifact(key, {
                    "identity_key": key,
                    "job_id": jid,
                    "output_name": req_name,
                    "expected_artifact_ref": None,
                    "expected_sha256": None,
                    "expected_kind": normalize_kind(req_kind),
                    "expected_bytes": None,
                    "is_log": False,
                    "required": True,
                    "authority": "capability_contract",
                })
        for opt_name in KNOWN_CAPABILITY_OPTIONAL_OUTPUTS.get(cap_id, ()):
            if opt_name in ("structures", "refolded"):
                job_declared_dirs[jid].add(opt_name)
            else:
                job_declared_optional[jid].add(opt_name)

        # Expected non-job inputs referenced in admission_json (input_manifest & ingested inputs)
        in_man = adm.get("input_manifest")
        if isinstance(in_man, dict) and in_man.get("artifact_ref"):
            ref = str(in_man["artifact_ref"])
            _register_expected_artifact(f"ref:{ref}", {
                "identity_key": f"ref:{ref}",
                "job_id": None,
                "output_name": None,
                "expected_artifact_ref": ref,
                "expected_sha256": in_man.get("sha256"),
                "expected_kind": None,
                "expected_bytes": None,
                "is_log": False,
                "required": True,
                "authority": "job_input_manifest",
            })

    # Also expect decision_ref and module report_ref artifacts from Authority C
    for d in decisions:
        ref = d.get("decision_ref")
        if ref:
            _register_expected_artifact(f"ref:{ref}", {
                "identity_key": f"ref:{ref}",
                "job_id": None,
                "output_name": None,
                "expected_artifact_ref": str(ref),
                "expected_sha256": None,
                "expected_kind": None,
                "expected_bytes": None,
                "is_log": False,
                "required": True,
                "authority": "v6_decisions",
            })
    for mr in v62_module_reports:
        ref = mr.get("report_ref")
        if ref:
            rec = safe_json_loads(mr.get("receipt_json"), {}) or {}
            _register_expected_artifact(f"ref:{ref}", {
                "identity_key": f"ref:{ref}",
                "job_id": None,
                "output_name": None,
                "expected_artifact_ref": str(ref),
                "expected_sha256": rec.get("report_sha256"),
                "expected_kind": None,
                "expected_bytes": None,
                "is_log": False,
                "required": True,
                "authority": "v62_module_reports",
            })
    for rh in report_handoffs:
        ref = rh.get("report_ref")
        if ref:
            _register_expected_artifact(f"ref:{ref}", {
                "identity_key": f"ref:{ref}",
                "job_id": None,
                "output_name": None,
                "expected_artifact_ref": str(ref),
                "expected_sha256": None,
                "expected_kind": None,
                "expected_bytes": None,
                "is_log": False,
                "required": True,
                "authority": "p0_report_handoffs",
            })

    # Inspect present artifacts from DB (run_id == target_run_id) + live disk SHA-256
    present_art_list: list[dict[str, Any]] = []
    present_by_job_name: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    present_by_ref: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    sha_checked = 0
    sha_mismatches = 0
    missing_on_disk_count = 0

    target_specs: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []
    cohorts: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []
    detail_reports_by_job: dict[str, dict[str, tuple[Path, dict[str, Any], dict[str, Any]]]] = collections.defaultdict(dict)
    cif_artifacts: list[tuple[Path, dict[str, Any]]] = []
    cif_by_job_name: dict[tuple[str, str], tuple[Path, dict[str, Any]]] = {}
    disk_path_by_ref: dict[str, Path] = {}
    actual_sha_by_ref: dict[str, str] = {}

    for art in artifacts:
        aref = str(art["artifact_ref"])
        jid = str(art["job_id"]) if art.get("job_id") else None
        art_prov = safe_json_loads(art.get("provenance_json"), {}) or {}
        prov_oname = art_prov.get("output_name") if isinstance(art_prov, dict) else None
        raw_kind = normalize_kind(art.get("kind"))
        if isinstance(prov_oname, str) and prov_oname.strip():
            oname = normalize_output_name(prov_oname.strip())
        elif raw_kind == "job_stdout":
            oname = "stdout"
        elif raw_kind == "job_stderr":
            oname = "stderr"
        else:
            oname = normalize_output_name(art.get("rel_path") or "")
        p = art_root / str(art["namespace"]) / str(art["rel_path"])
        disk_exists = p.is_file()
        actual_sha: str | None = None
        actual_bytes: int | None = None
        if disk_exists:
            actual_sha = sha256_file(p)
            actual_bytes = p.stat().st_size
            sha_checked += 1
            disk_path_by_ref[aref] = p
            actual_sha_by_ref[aref] = actual_sha
            if actual_sha != art["sha256"]:
                sha_mismatches += 1
                add_error(f"SHA-256 mismatch on disk for {aref} ({p.name}): disk={actual_sha} db={art['sha256']}")
        else:
            missing_on_disk_count += 1
            add_error(f"Published artifact missing on disk: {aref} ({art['namespace']}/{art['rel_path']})")

        rec = {
            "identity_key": f"job:{jid}:{oname}" if jid else f"ref:{aref}",
            "artifact_ref": aref,
            "job_id": jid,
            "output_name": oname,
            "kind": normalize_kind(art.get("kind")),
            "db_sha256": art.get("sha256"),
            "disk_sha256": actual_sha,
            "disk_exists": disk_exists,
            "bytes": actual_bytes,
            "origin": art.get("origin"),
            "rel_path": art.get("rel_path"),
            "namespace": art.get("namespace"),
            "path": str(p),
        }
        present_art_list.append(rec)
        present_by_ref[aref].append(rec)
        if jid is not None:
            present_by_job_name[(jid, oname)].append(rec)

        if disk_exists:
            if p.name == "target-spec.json" or normalize_kind(art.get("kind")) == "gx_target_spec":
                doc = safe_json_loads(p.read_text(encoding="utf-8", errors="replace"), None)
                if isinstance(doc, dict):
                    target_specs.append((p, doc, art))
            elif p.name == "candidate-cohort.json" or normalize_kind(art.get("kind")) == "gx_candidate_cohort":
                doc = safe_json_loads(p.read_text(encoding="utf-8", errors="replace"), None)
                if isinstance(doc, dict):
                    cohorts.append((p, doc, art))
            elif p.name in ("stage1-qc.json", "interface-metrics.json", "residue-crosswalk.json"):
                doc = safe_json_loads(p.read_text(encoding="utf-8", errors="replace"), None)
                if isinstance(doc, dict) and jid:
                    detail_reports_by_job[jid][p.name] = (p, doc, art)
            elif p.suffix.lower() == ".cif":
                if jid:
                    cif_by_job_name[(jid, oname)] = (p, art)
                if p.name in ("top-candidate.cif", "passing-candidate.cif", "refolded-complex.cif") or oname.startswith("structures/"):
                    cif_artifacts.append((p, art))

    # Reconcile expected vs present artifacts
    art_matched: list[dict[str, Any]] = []
    art_missing: list[dict[str, Any]] = []
    art_mismatched: list[dict[str, Any]] = []
    art_unexpected: list[dict[str, Any]] = []
    consumed_present_refs: set[str] = set()

    # Check duplicates in present DB rows
    for aref, rows in present_by_ref.items():
        if len(rows) > 1:
            art_duplicates.append({"identity_key": f"ref:{aref}", "count": len(rows), "reason": "duplicate_artifact_ref"})
            add_error(f"Duplicate artifact_ref {aref} ({len(rows)} rows)")
    for (jid, oname), rows in present_by_job_name.items():
        if len(rows) > 1:
            art_duplicates.append({
                "identity_key": f"job:{jid}:{oname}",
                "count": len(rows),
                "artifact_refs": [r["artifact_ref"] for r in rows],
                "reason": "duplicate_job_output_name",
            })
            add_error(f"Duplicate published artifacts for job {jid} output {oname}: {[r['artifact_ref'] for r in rows]}")

    for exp in expected_art_list:
        ekey = exp["identity_key"]
        ejid = exp["job_id"]
        eoname = exp["output_name"]
        eref = exp["expected_artifact_ref"]
        esha = exp["expected_sha256"]
        ekind = exp["expected_kind"]

        matches: list[dict[str, Any]] = []
        if ejid is not None and eoname:
            matches = present_by_job_name.get((ejid, eoname), [])
        elif eref:
            matches = present_by_ref.get(eref, [])

        if not matches:
            art_missing.append({
                "identity_key": ekey,
                "job_id": ejid,
                "output_name": eoname,
                "expected_artifact_ref": eref,
                "expected_sha256": esha,
                "authority": exp["authority"],
                "reason": "missing_in_db_and_disk",
            })
            add_error(
                f"Expected artifact missing ({exp['authority']}): {ekey}"
                + (f" ref={eref}" if eref else "")
            )
            continue

        obs = matches[0]
        consumed_present_refs.add(obs["artifact_ref"])
        if not obs["disk_exists"]:
            art_missing.append({
                "identity_key": ekey,
                "job_id": ejid,
                "output_name": eoname,
                "artifact_ref": obs["artifact_ref"],
                "expected_sha256": esha or obs["db_sha256"],
                "authority": exp["authority"],
                "reason": "missing_on_disk",
            })
            continue

        mismatch_reasons: list[str] = []
        if eref and obs["artifact_ref"] != eref:
            mismatch_reasons.append(f"artifact_ref({obs['artifact_ref']}!={eref})")
        if obs["disk_sha256"] != obs["db_sha256"]:
            mismatch_reasons.append(f"disk_vs_db_sha256({obs['disk_sha256']}!={obs['db_sha256']})")
        if esha and obs["db_sha256"] != esha:
            mismatch_reasons.append(f"db_vs_expected_sha256({obs['db_sha256']}!={esha})")
        if esha and obs["disk_sha256"] != esha:
            mismatch_reasons.append(f"disk_vs_expected_sha256({obs['disk_sha256']}!={esha})")
        if ekind and obs["kind"] and obs["kind"] != ekind:
            # Allow generic json_report / gx_target_spec alias only when exact kind wasn't violated
            if not ({obs["kind"], ekind} <= {"json_report", "gx_target_spec", "target_spec"}):
                mismatch_reasons.append(f"kind({obs['kind']}!={ekind})")

        if mismatch_reasons:
            art_mismatched.append({
                "identity_key": ekey,
                "job_id": ejid,
                "output_name": eoname,
                "expected_artifact_ref": eref,
                "observed_artifact_ref": obs["artifact_ref"],
                "expected_sha256": esha,
                "observed_sha256": obs["disk_sha256"],
                "reasons": mismatch_reasons,
            })
            add_error(f"Artifact mismatch for {ekey}: {', '.join(mismatch_reasons)}")
        else:
            art_matched.append({
                "identity_key": ekey,
                "artifact_ref": obs["artifact_ref"],
                "job_id": ejid,
                "output_name": eoname,
                "sha256": obs["disk_sha256"],
            })

    # Check every present published artifact not consumed by expected
    for obs in present_art_list:
        if obs["artifact_ref"] in consumed_present_refs:
            continue
        jid = obs["job_id"]
        oname = obs["output_name"]
        if jid is not None:
            if jid not in jobs_by_id:
                art_unexpected.append({
                    "identity_key": obs["identity_key"],
                    "artifact_ref": obs["artifact_ref"],
                    "job_id": jid,
                    "output_name": oname,
                    "reason": "foreign_or_unknown_job_id",
                })
                add_error(f"Published artifact {obs['artifact_ref']} references unknown/foreign job_id {jid}")
            else:
                # Was it declared as an optional output or inside a declared directory, or is it completely undeclared?
                is_declared_opt = oname in job_declared_optional.get(jid, set())
                is_declared_dir = any(oname.startswith(d + "/") for d in job_declared_dirs.get(jid, set()))
                is_log = obs["kind"] in LOG_ARTIFACT_KINDS
                if not (is_declared_opt or is_declared_dir or is_log):
                    art_unexpected.append({
                        "identity_key": obs["identity_key"],
                        "artifact_ref": obs["artifact_ref"],
                        "job_id": jid,
                        "output_name": oname,
                        "reason": "undeclared_job_output",
                    })
                    add_error(f"Unexpected undeclared job artifact {obs['artifact_ref']} ({oname}) on job {jid}")
                elif not obs["disk_exists"]:
                    art_missing.append({
                        "identity_key": obs["identity_key"],
                        "artifact_ref": obs["artifact_ref"],
                        "job_id": jid,
                        "output_name": oname,
                        "reason": "missing_on_disk",
                    })
                elif obs["disk_sha256"] != obs["db_sha256"]:
                    art_mismatched.append({
                        "identity_key": obs["identity_key"],
                        "artifact_ref": obs["artifact_ref"],
                        "job_id": jid,
                        "output_name": oname,
                        "reasons": ["disk_vs_db_sha256"],
                    })
                else:
                    # Declared optional/dir output not in sealed list — still flag if job had sealed outcome_json!
                    jrow = jobs_by_id[jid]
                    out_doc = safe_json_loads(jrow.get("outcome_json"), {}) or {}
                    if out_doc.get("outputs") and not is_log:
                        art_unexpected.append({
                            "identity_key": obs["identity_key"],
                            "artifact_ref": obs["artifact_ref"],
                            "job_id": jid,
                            "output_name": oname,
                            "reason": "absent_from_job_sealed_outputs",
                        })
                        add_error(f"Job artifact {obs['artifact_ref']} ({oname}) is absent from sealed job outputs for {jid}")
        else:
            # Non-job artifact (e.g. INGEST input, input_manifest, research_decision, etc.)
            if not obs["disk_exists"]:
                art_missing.append({
                    "identity_key": obs["identity_key"],
                    "artifact_ref": obs["artifact_ref"],
                    "reason": "missing_on_disk",
                })
            elif obs["disk_sha256"] != obs["db_sha256"]:
                art_mismatched.append({
                    "identity_key": obs["identity_key"],
                    "artifact_ref": obs["artifact_ref"],
                    "reasons": ["disk_vs_db_sha256"],
                })

    # Check on-disk files under each job's files/ dir for unrecorded/swapped stray files
    tracked_paths = {Path(r["path"]).resolve() for r in present_art_list}
    for j in jobs:
        jid = str(j["job_id"])
        cand_dirs = [art_root / target_run_id / "jobs" / jid / "files"]
        if j.get("path_id"):
            cand_dirs.append(art_root / target_run_id / str(j["path_id"]) / "jobs" / jid / "files")
        for fdir in cand_dirs:
            if fdir.is_dir():
                for fp in sorted(fdir.rglob("*")):
                    if fp.is_file() and fp.resolve() not in tracked_paths:
                        rel = str(fp.relative_to(fdir))
                        art_unexpected.append({
                            "identity_key": f"job:{jid}:{rel}",
                            "job_id": jid,
                            "output_name": rel,
                            "reason": "untracked_file_on_disk",
                        })
                        add_error(f"Untracked file on disk in job {jid} output directory: {rel}")

    artifacts_reconciliation = build_reconciliation_ledger(
        expected=[{k: v for k, v in e.items() if k in ("identity_key", "job_id", "output_name", "expected_artifact_ref", "expected_sha256", "authority")} for e in expected_art_list],
        present=[{k: v for k, v in p.items() if k in ("identity_key", "artifact_ref", "job_id", "output_name", "disk_sha256", "disk_exists")} for p in present_art_list],
        matched=art_matched,
        missing=art_missing,
        mismatched=art_mismatched,
        unexpected=art_unexpected,
        duplicate=art_duplicates,
    )
    report["checks"]["artifact_sha256"] = {
        "checked": sha_checked,
        "mismatches": sha_mismatches,
        "missing_on_disk": missing_on_disk_count,
    }
    recomputed_today.append({
        "check": "artifact_sha256",
        "checked": sha_checked,
        "mismatches": sha_mismatches,
        "missing_on_disk": missing_on_disk_count,
    })

    # ----------------------------------------------------------------------- 4. Independent Raw-Float Scientific Recomputation
    primary_spec = target_specs[-1][1] if target_specs else None
    target_spec_by_ref = {str(art["artifact_ref"]): doc for _p, doc, art in target_specs}
    forbidden_refs = (primary_spec or {}).get("forbidden_residues") or []
    hotspot_refs = (primary_spec or {}).get("hotspot_residues") or []
    numbering_spec = (primary_spec or {}).get("numbering") or []
    clearance_thr = float((primary_spec or {}).get("forbidden_clearance_angstrom") or 4.0)
    report["checks"]["target_specs_found"] = len(target_specs)

    # Also build mapping from artifact_ref -> parsed structure/sequence for cross-stage pose RMSD & candidate mapping
    parsed_cif_cache: dict[Path, tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]] = {}

    def get_parsed_cif(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
        if path not in parsed_cif_cache:
            parsed_cif_cache[path] = parse_mmcif(path)
        return parsed_cif_cache[path]

    # Map job_id -> upstream input structure Path & parameters
    job_input_structure_path: dict[str, Path] = {}
    job_input_refs: dict[str, dict[str, str]] = {}
    job_params_by_id: dict[str, dict[str, Any]] = {}
    for j in jobs:
        jid = str(j["job_id"])
        intent = safe_json_loads(j.get("submit_intent_json"), {}) or {}
        adm, _comp = parsed_manifests.get(jid, ({}, None))
        params = adm.get("parameters") or intent.get("parameters") or {}
        job_params_by_id[jid] = params if isinstance(params, dict) else {}
        inputs_list = adm.get("inputs") if isinstance(adm.get("inputs"), list) else []
        role_map: dict[str, str] = {}
        for inp in inputs_list:
            if isinstance(inp, dict) and inp.get("role") and inp.get("artifact_ref"):
                role_map[str(inp["role"])] = str(inp["artifact_ref"])
        job_input_refs[jid] = role_map
        sref = role_map.get("structure")
        if sref and sref in disk_path_by_ref:
            job_input_structure_path[jid] = disk_path_by_ref[sref]

    # Audit CandidateCohorts: 7-way denominator reconciliation + Duval dedup + v2 checks
    cohort_audits: list[dict[str, Any]] = []
    cohort_doc_by_job: dict[str, dict[str, Any]] = {}
    has_v2_cohort = False

    for p, doc, art in cohorts:
        jid = str(art.get("job_id") or "")
        if jid:
            cohort_doc_by_job[jid] = doc
        schema_str = str(doc.get("schema") or "")
        is_v2_cohort = schema_str == "gx.candidate_cohort/2"
        if is_v2_cohort:
            has_v2_cohort = True
        elif require_v2:
            add_error(f"Cohort {art['artifact_ref']} uses schema {schema_str!r}, expected 'gx.candidate_cohort/2'", historical_fatal=False)

        denom = doc.get("denominators") or {}
        cands = doc.get("candidates") or []
        gen = int(denom.get("generated", -1))
        dist = int(denom.get("distinct_entities", -1))
        ev = int(denom.get("evaluated", -1))
        pas = int(denom.get("passed", -1))
        stages = denom.get("stage_counts") or []

        ok_denom = (
            gen >= dist >= 0
            and ev >= pas >= 0
            and dist == len(cands)
            and all(isinstance(s, dict) and int(s.get("entered", -1)) >= int(s.get("survived", -1)) >= 0 for s in stages)
        )
        if not ok_denom:
            add_error(f"Denominator inconsistency in {art['artifact_ref']} ({p.name}): {denom}")

        seen_keys: set[str] = set()
        duval_ok = True
        for c in cands:
            seq = str(c.get("sequence") or "")
            ckey = str(c.get("canonical_entity_key") or "")
            chem = str(c.get("chemistry") or "head_to_tail_amide")
            if chem == "head_to_tail_amide" and seq:
                expected_key = canonical_entity_key_for(seq, chem)
                if ckey != expected_key:
                    duval_ok = False
                    add_error(f"Duval canonical key mismatch in {art['artifact_ref']}: got {ckey}, expected {expected_key}")
            if ckey in seen_keys:
                duval_ok = False
                add_error(f"Duplicate cyclic canonical_entity_key {ckey} in {art['artifact_ref']}")
            seen_keys.add(ckey)

            # Verify cohort's embedded structure SHA-256 matches the actual file on disk (catches identity swaps!)
            sinfo = c.get("structure") if isinstance(c.get("structure"), dict) else {}
            s_ref_name = str(sinfo.get("artifact_ref") or "")
            s_sha_decl = sinfo.get("sha256")
            if jid and s_ref_name and s_sha_decl:
                cif_entry = cif_by_job_name.get((jid, normalize_output_name(s_ref_name)))
                if cif_entry is not None:
                    cif_p, cif_art = cif_entry
                    cif_disk_sha = actual_sha_by_ref.get(str(cif_art["artifact_ref"])) or sha256_file(cif_p)
                    if cif_disk_sha != s_sha_decl:
                        add_error(
                            f"Cohort {art['artifact_ref']} candidate {c.get('candidate_id')} structure SHA-256 mismatch: "
                            f"cohort={s_sha_decl} disk={cif_disk_sha}"
                        )
                        art_mismatched.append({
                            "identity_key": f"job:{jid}:{normalize_output_name(s_ref_name)}",
                            "artifact_ref": str(cif_art["artifact_ref"]),
                            "expected_sha256": s_sha_decl,
                            "observed_sha256": cif_disk_sha,
                            "reasons": ["cohort_structure_sha256_mismatch"],
                        })
                    # Also cross-check sequence / Duval key of mmCIF directly against cohort candidate!
                    try:
                        c_chains, c_conns = get_parsed_cif(cif_p)
                        if c_chains:
                            bch, _tch = detect_binder_and_target_chains(c_chains, c_conns, primary_spec)
                            cif_seq = "".join(r["aa1"] for r in c_chains[bch])
                            cif_key = canonical_entity_key_for(cif_seq, chem)
                            if seq and cif_key != canonical_entity_key_for(seq, chem):
                                add_error(
                                    f"Identity swap detected in job {jid} ({s_ref_name}): "
                                    f"cohort declares {ckey} ({seq}) but mmCIF has {cif_key} ({cif_seq})"
                                )
                                art_mismatched.append({
                                    "identity_key": f"job:{jid}:{normalize_output_name(s_ref_name)}",
                                    "artifact_ref": str(cif_art["artifact_ref"]),
                                    "expected_canonical": ckey,
                                    "observed_canonical": cif_key,
                                    "reasons": ["candidate_identity_swap"],
                                })
                    except OSError:
                        pass

        # If Stage-1 cohort reports passed > 0, passing-candidate.cif MUST exist for this job!
        cap_name = str((doc.get("produced_by") or {}).get("capability") or "")
        if cap_name.startswith("macrocycle-stage1-filter") and jid:
            has_passing_cif = (jid, "passing-candidate.cif") in cif_by_job_name
            if pas > 0 and not has_passing_cif:
                add_error(f"Stage-1 job {jid} reports passed={pas} > 0 but passing-candidate.cif is absent")
                art_missing.append({
                    "identity_key": f"job:{jid}:passing-candidate.cif",
                    "job_id": jid,
                    "output_name": "passing-candidate.cif",
                    "reason": "stage1_passed_without_passing_cif",
                })
            elif pas == 0 and has_passing_cif:
                add_error(f"Stage-1 job {jid} reports passed=0 (REJECTED) yet published passing-candidate.cif")

        cohort_audits.append({
            "artifact_ref": art["artifact_ref"],
            "job_id": jid or None,
            "schema": schema_str,
            "capability": cap_name,
            "denominators": denom,
            "candidates_count": len(cands),
            "denominators_reconciled": ok_denom,
            "duval_dedup_verified": duval_ok,
        })

    if cohorts and not has_v2_cohort:
        add_uncollected(
            "gx.candidate_cohort/2",
            "cohort_schema",
            "Cohorts use legacy gx.candidate_cohort/1 without raw_measurements / 4-source topology_evidence",
        )
    report["checks"]["cohorts"] = cohort_audits
    recomputed_today.append({
        "check": "cohorts_duval_and_denominators",
        "cohorts_checked": len(cohort_audits),
        "all_reconciled": all(c["denominators_reconciled"] and c["duval_dedup_verified"] for c in cohort_audits),
    })

    # Rebuild artifacts_reconciliation cleanly: remove any item newly flagged as mismatched from art_matched
    mismatched_keys = {m.get("identity_key") for m in art_mismatched if m.get("identity_key")}
    if mismatched_keys:
        art_matched = [m for m in art_matched if m.get("identity_key") not in mismatched_keys]
    artifacts_reconciliation = build_reconciliation_ledger(
        expected=artifacts_reconciliation["expected"],
        present=artifacts_reconciliation["present"],
        matched=art_matched,
        missing=art_missing,
        mismatched=art_mismatched,
        unexpected=art_unexpected,
        duplicate=art_duplicates,
    )

    cohort_by_job = {c["job_id"]: c for c in cohort_audits if c.get("job_id")}

    # Independent RAW-FLOAT 3D geometry & scientific verdict verification
    structure_audits: list[dict[str, Any]] = []
    # Deduplicate cif_artifacts by (job_id, rel_path) while evaluating primary CIFs + structures/*.cif
    seen_cif_keys: set[tuple[str, str]] = set()
    # Also ensure rejected Stage-1 jobs (which didn't copy passing-candidate.cif) still get their input structure independently recomputed!
    stage1_input_evals: list[tuple[Path, dict[str, Any], str]] = []
    for j in jobs:
        jid = str(j["job_id"])
        if j.get("status") == "SUCCEEDED" and str(j.get("capability_id")) == "macrocycle-stage1-filter":
            if (jid, "passing-candidate.cif") not in cif_by_job_name and jid in job_input_structure_path:
                stage1_input_evals.append((job_input_structure_path[jid], {"artifact_ref": job_input_refs[jid].get("structure"), "job_id": jid, "rel_path": "stage1-input-evaluated.cif"}, jid))

    def _audit_one_structure(
        p: Path,
        art: dict[str, Any],
        *,
        eval_job_id: str | None = None,
        is_stage1_rejected_input: bool = False,
    ) -> dict[str, Any] | None:
        jid = eval_job_id or str(art.get("job_id") or "")
        jrow = jobs_by_id.get(jid, {})
        cap_id = str(jrow.get("capability_id") or "")
        params = job_params_by_id.get(jid, {})
        cohort_doc = cohort_doc_by_job.get(jid)
        detail_docs = detail_reports_by_job.get(jid, {})
        qc_doc = detail_docs.get("stage1-qc.json", (None, None, None))[1]
        metrics_doc = detail_docs.get("interface-metrics.json", (None, None, None))[1]
        detail_doc = qc_doc or metrics_doc or {}

        try:
            chains, conns = get_parsed_cif(p)
        except (OSError, ValueError) as exc:
            add_error(f"Failed to parse mmCIF {p.name} ({art.get('artifact_ref')}): {exc}")
            return None
        if not chains:
            add_error(f"Empty polymer chains in {p.name} ({art.get('artifact_ref')})")
            return None

        ts_ref = job_input_refs.get(jid, {}).get("target_spec")
        spec_for_job = target_spec_by_ref.get(ts_ref) if ts_ref else None
        if spec_for_job is None:
            spec_for_job = primary_spec
        job_forb_refs = (spec_for_job or {}).get("forbidden_residues") or []
        job_hotspot_refs = (spec_for_job or {}).get("hotspot_residues") or []
        job_numbering = (spec_for_job or {}).get("numbering") or []
        job_spec_clearance = float((spec_for_job or {}).get("forbidden_clearance_angstrom") or clearance_thr)

        binder_ch, target_chs = detect_binder_and_target_chains(chains, conns, spec_for_job)
        b_res = chains[binder_ch]
        b_seq = "".join(r["aa1"] for r in b_res)
        chemistry = str(((spec_for_job or {}).get("design_constraints") or {}).get("chemistry") or "head_to_tail_amide")
        b_canonical = canonical_entity_key_for(b_seq, chemistry)

        # Raw unrounded closure bond distance (NO round()!)
        bond_min = float(params.get("bond_min_angstrom", AMIDE_MIN if chemistry != "disulfide" else DISULFIDE_MIN))
        bond_max = float(params.get("bond_max_angstrom", AMIDE_MAX if chemistry != "disulfide" else DISULFIDE_MAX))
        c_xyz = b_res[-1]["atoms"].get("C")
        n_xyz = b_res[0]["atoms"].get("N")
        bond_raw: float | None = math.dist(c_xyz, n_xyz) if (c_xyz is not None and n_xyz is not None) else None
        if bond_raw is not None and not math.isfinite(bond_raw):
            add_error(f"Non-finite closure bond distance in {p.name} ({art.get('artifact_ref')})")
            bond_raw = None
        conn_count = count_head_tail_struct_conn(conns, b_res)
        conn_present = conn_count > 0
        bond_ok = True if chemistry == "linear" else (bond_raw is not None and bond_min <= bond_raw <= bond_max)

        # Raw unrounded intra-ring steric clash count
        clash_cutoff = float(params.get("min_clash_angstrom", 2.0))
        clash_count = count_intra_ring_clashes_raw(
            b_res,
            (0, len(b_res) - 1) if chemistry == "head_to_tail_amide" else None,
            cutoff=clash_cutoff,
        )
        clash_ok = (clash_count == 0)

        # Raw unrounded forbidden-residue heavy-atom clearance (NO round()!; respect -1.0 inherit sentinel!)
        ec_dims = ((spec_for_job or {}).get("evaluation_criteria") or {}).get("dimensions") or {}
        ec_geom = ec_dims.get("geometry") if isinstance(ec_dims, dict) else {}
        ec_site = ec_dims.get("site_contact") if isinstance(ec_dims, dict) else {}
        ec_pose = ec_dims.get("pose_preservation") if isinstance(ec_dims, dict) else {}
        raw_param_forb = finite_float(params.get("forbidden_clearance_angstrom"))
        if raw_param_forb is not None and raw_param_forb > 0.0:
            job_forb_thr = raw_param_forb
        else:
            ec_forb = finite_float((ec_geom or {}).get("forbidden_clearance_angstrom"))
            job_forb_thr = ec_forb if (ec_forb is not None and ec_forb > 0.0) else job_spec_clearance
        b_pts = [pt for r in b_res for pt in r["heavy"]]
        forb_dists: list[dict[str, Any]] = []
        missing_forb: list[str] = []
        if job_forb_refs and len(chains) > 1:
            for fref in job_forb_refs:
                fch = fref.get("chain")
                fnum = fref.get("number")
                fexp = (fref.get("expected_residue") or "").upper()
                match = resolve_spec_residue(fref, chains, job_numbering)
                if match is None:
                    missing_forb.append(f"{fch}:{fnum}")
                    continue
                if fexp and match["comp_id"].upper() != fexp:
                    add_error(
                        f"Forbidden residue identity mismatch in {p.name}: {fch}:{fnum} expected {fexp}, got {match['comp_id']}"
                    )
                d_raw = min_dist_pts_raw(b_pts, match["heavy"])
                forb_dists.append({
                    "chain": fch,
                    "number": fnum,
                    "comp_id": match["comp_id"],
                    "min_dist_raw_A": d_raw,
                })
        min_forb_raw = min((x["min_dist_raw_A"] for x in forb_dists if x["min_dist_raw_A"] is not None), default=None)
        eval_forbidden = bool(job_forb_refs and len(chains) > 1)
        if not eval_forbidden:
            forb_ok = True
        elif missing_forb or min_forb_raw is None:
            forb_ok = False
        else:
            # EXACT threshold comparison on raw unrounded float! (3.99996 < 4.0 is ALWAYS False!)
            forb_ok = (min_forb_raw >= job_forb_thr)

        # Raw unrounded hotspot contact distance & coverage
        hotspot_cutoff = float(params.get("hotspot_contact_cutoff", 4.0))
        hotspot_contacts_raw: int | None = None
        hotspot_coverage_raw: float | None = None
        if job_hotspot_refs and len(chains) > 1:
            contacted = 0
            for href in job_hotspot_refs:
                hmatch = resolve_spec_residue(href, chains, job_numbering)
                if hmatch is None:
                    continue
                hd_raw = min_dist_pts_raw(b_pts, hmatch["heavy"])
                if hd_raw is not None and hd_raw <= hotspot_cutoff:
                    contacted += 1
            hotspot_contacts_raw = contacted
            hotspot_coverage_raw = contacted / len(job_hotspot_refs)

        # Independent raw-float Kabsch binder CA & complex pose RMSD for Stage-2 refolded-complex.cif
        binder_ca_rmsd_raw: float | None = None
        complex_pose_rmsd_raw: float | None = None
        if p.name == "refolded-complex.cif" and jid in job_input_structure_path:
            in_cif = job_input_structure_path[jid]
            if in_cif.is_file():
                try:
                    in_chains, in_conns = get_parsed_cif(in_cif)
                except (OSError, ValueError):
                    in_chains, in_conns = {}, []
                in_bch, in_tchs = detect_binder_and_target_chains(in_chains, in_conns, spec_for_job) if in_chains else ("", [])
                in_b_ca = [r["atoms"]["CA"] for r in in_chains.get(in_bch, []) if "CA" in r["atoms"]]
                ref_b_ca = [r["atoms"]["CA"] for r in b_res if "CA" in r["atoms"]]
                if len(in_b_ca) == len(ref_b_ca) and len(in_b_ca) >= 3:
                    tr_b = kabsch_transform_raw(ref_b_ca, in_b_ca)
                    if tr_b is not None:
                        binder_ca_rmsd_raw = rmsd_raw(apply_rigid_transform(ref_b_ca, *tr_b), in_b_ca)
                in_t_ca: list[tuple[float, float, float]] = []
                ref_t_ca: list[tuple[float, float, float]] = []
                for tch in in_tchs:
                    for r_in, r_rf in zip(in_chains.get(tch, []), chains.get(tch, [])):
                        if "CA" in r_in["atoms"] and "CA" in r_rf["atoms"]:
                            in_t_ca.append(r_in["atoms"]["CA"])
                            ref_t_ca.append(r_rf["atoms"]["CA"])
                if len(in_t_ca) >= 3 and len(in_b_ca) == len(ref_b_ca) and len(in_b_ca) >= 1:
                    tr_t = kabsch_transform_raw(ref_t_ca, in_t_ca)
                    if tr_t is not None:
                        complex_pose_rmsd_raw = rmsd_raw(apply_rigid_transform(ref_b_ca, *tr_t), in_b_ca)

        # Match corresponding candidate record from this job's cohort (if available)
        matched_cand: dict[str, Any] | None = None
        if isinstance(cohort_doc, dict):
            cands_list = cohort_doc.get("candidates") or []
            if len(cands_list) == 1:
                matched_cand = cands_list[0]
            else:
                oname_this = normalize_output_name(art.get("rel_path") or p.name)
                matched_cand = next(
                    (
                        c for c in cands_list
                        if normalize_output_name((c.get("structure") or {}).get("artifact_ref") or "") == oname_this
                        or c.get("canonical_entity_key") == b_canonical
                    ),
                    None,
                )

        # Compare continuous raw floats against plugin-reported raw_measurements / scores within tolerance
        tol = float(recomputation_tolerance_angstrom)
        continuous_checks: list[dict[str, Any]] = []
        raw_sources: list[dict[str, Any]] = []
        if isinstance(matched_cand, dict):
            if isinstance(matched_cand.get("raw_measurements"), dict):
                raw_sources.append(matched_cand["raw_measurements"])
            if isinstance(matched_cand.get("closure"), dict):
                raw_sources.append(matched_cand["closure"])
            score_map = {
                str(s["metric"]): s.get("value")
                for s in (matched_cand.get("scores") or [])
                if isinstance(s, dict) and s.get("metric")
            }
            if score_map:
                raw_sources.append(score_map)
        if isinstance(detail_doc, dict):
            if isinstance(detail_doc.get("raw_measurements"), dict):
                raw_sources.append(detail_doc["raw_measurements"])
            raw_sources.append(detail_doc)
            if isinstance(detail_doc.get("closure"), dict):
                raw_sources.append(detail_doc["closure"])
            if isinstance(detail_doc.get("forbidden_clearance"), dict):
                raw_sources.append(detail_doc["forbidden_clearance"])

        def _compare_continuous(label: str, recomp: float | None, keys: tuple[str, ...]) -> None:
            if recomp is None:
                return
            k_found, rep_val = _extract_raw_measurement(raw_sources, keys)
            if rep_val is None:
                return
            diff = abs(recomp - rep_val)
            ok = diff <= tol
            continuous_checks.append({
                "metric": label,
                "reported_key": k_found,
                "recomputed_raw": recomp,
                "reported": rep_val,
                "abs_diff": diff,
                "tolerance": tol,
                "within_tolerance": ok,
            })
            if not ok:
                add_error(
                    f"Continuous recomputation mismatch in {p.name} (job {jid}) for {label}: "
                    f"recomputed={recomp:.6f} vs reported={rep_val:.6f} (|diff|={diff:.6f} > tol={tol})"
                )

        if cap_id in ("macrocycle-stage1-filter", "macrocycle-boltz2-cofold-eval", "macrocycle-boltzgen-generate") and (
            is_stage1_rejected_input or p.name in ("passing-candidate.cif", "refolded-complex.cif") or normalize_output_name(art.get("rel_path") or "").startswith("structures/")
        ):
            _compare_continuous(
                "closure_bond_angstrom",
                bond_raw,
                ("closure_bond_angstrom", "post_refold_closure_bond_angstrom", "bond_length_angstrom", "closure_bond_length_angstrom"),
            )
            _compare_continuous(
                "min_forbidden_clearance_angstrom",
                min_forb_raw,
                ("min_forbidden_clearance_angstrom", "post_refold_min_forbidden_clearance_angstrom", "min_distance_angstrom", "forbidden_clearance_angstrom"),
            )
            _compare_continuous(
                "hotspot_coverage_fraction",
                hotspot_coverage_raw,
                ("hotspot_coverage_fraction", "hotspot_coverage"),
            )
            _compare_continuous(
                "binder_backbone_rmsd_angstrom",
                binder_ca_rmsd_raw,
                ("binder_backbone_rmsd_angstrom", "binder_ca_rmsd_angstrom"),
            )
            _compare_continuous(
                "complex_binder_pose_rmsd_angstrom",
                complex_pose_rmsd_raw,
                ("complex_binder_pose_rmsd_angstrom", "pose_rmsd_angstrom"),
            )

        # Verify 4-source topology_evidence when present (or required on v2)
        topo_obj = None
        if isinstance(matched_cand, dict):
            topo_obj = matched_cand.get("topology_evidence") or (matched_cand.get("closure") or {}).get("topology_evidence")
        if topo_obj is None and isinstance(detail_doc, dict):
            topo_obj = detail_doc.get("topology_evidence")

        topology_verified: bool | None = None
        topology_sources_count = 0
        if topo_obj is not None:
            t_ok, t_issues, topology_sources_count = _verify_topology_evidence(
                topo_obj,
                conn_present=conn_present,
                conn_count=conn_count,
                bond_raw=bond_raw,
                bond_ok=bond_ok,
                tolerance=tol,
            )
            topology_verified = t_ok
            for ti in t_issues:
                add_error(f"{p.name} (job {jid}): {ti}")
        elif cap_id in ("macrocycle-stage1-filter", "macrocycle-boltz2-cofold-eval") and (
            require_v2 or (isinstance(cohort_doc, dict) and cohort_doc.get("schema") == "gx.candidate_cohort/2")
        ):
            topology_verified = False
            add_error(f"{p.name} (job {jid}): missing required 4-source topology_evidence", historical_fatal=False)

        # Verify discrete verdicts & rejection_reasons & exact filter booleans!
        verdict_sources: list[dict[str, Any]] = []
        if isinstance(matched_cand, dict):
            verdict_sources.append(matched_cand)
            if isinstance(matched_cand.get("verdicts"), dict):
                verdict_sources.append(matched_cand["verdicts"])
        if isinstance(detail_doc, dict):
            verdict_sources.append(detail_doc)
            if isinstance(detail_doc.get("verdicts"), dict):
                verdict_sources.append(detail_doc["verdicts"])

        def _get_verdict_field(name: str) -> Any:
            for vs in verdict_sources:
                if name in vs and vs[name] is not None:
                    return vs[name]
            return None

        rep_geom_v = _verdict_category(_get_verdict_field("geometry_verdict"))
        rep_site_v = _verdict_category(_get_verdict_field("site_contact_verdict"))
        rep_pose_v = _verdict_category(_get_verdict_field("pose_preservation_verdict"))
        rep_overall_v = _verdict_category(_get_verdict_field("overall_verdict"))
        rep_passed_all = _get_verdict_field("passed_all")
        if rep_passed_all is None and isinstance(qc_doc, dict) and "passed" in qc_doc:
            rep_passed_all = qc_doc["passed"]
        rep_reject_reasons = _get_verdict_field("rejection_reasons")

        # Exact threshold checks for optional v2 site_contact / pose_preservation limits (respect -1.0 inherit sentinels!)
        raw_max_pose = finite_float(
            params.get("max_pose_rmsd")
            if params.get("max_pose_rmsd") is not None
            else (
                params.get("max_pose_rmsd_angstrom")
                if params.get("max_pose_rmsd_angstrom") is not None
                else (detail_doc.get("thresholds") or {}).get("max_pose_rmsd_angstrom")
            )
        )
        if raw_max_pose is not None and raw_max_pose > 0.0:
            max_pose_rmsd: float | None = raw_max_pose
        else:
            ec_max_pose = finite_float((ec_pose or {}).get("max_pose_rmsd_angstrom"))
            max_pose_rmsd = ec_max_pose if (ec_max_pose is not None and ec_max_pose > 0.0) else None

        min_hotspot_cov = finite_float(
            params.get("min_hotspot_coverage")
            if params.get("min_hotspot_coverage") is not None
            else ((detail_doc.get("thresholds") or {}).get("min_hotspot_coverage") or (ec_site or {}).get("min_hotspot_coverage"))
        )
        min_hotspot_cnt = finite_float(
            params.get("min_hotspot_contacts")
            if params.get("min_hotspot_contacts") is not None
            else ((detail_doc.get("thresholds") or {}).get("min_hotspot_contacts") or (ec_site or {}).get("min_hotspot_hits"))
        )
        req_dims_raw = _get_verdict_field("required_dimensions")
        req_dims: set[str] | None = (
            {str(d).strip().lower() for d in req_dims_raw if isinstance(d, str)}
            if isinstance(req_dims_raw, list) else None
        )
        pose_required = ("pose_preservation" in req_dims) if req_dims is not None else (max_pose_rmsd is not None)
        site_required = ("site_contact" in req_dims) if req_dims is not None else (min_hotspot_cov is not None or min_hotspot_cnt is not None)

        pose_ok = True
        if max_pose_rmsd is not None and complex_pose_rmsd_raw is not None:
            pose_ok = (complex_pose_rmsd_raw <= max_pose_rmsd)

        hotspot_ok = True
        if min_hotspot_cov is not None and hotspot_coverage_raw is not None:
            hotspot_ok = hotspot_ok and (hotspot_coverage_raw >= min_hotspot_cov)
        if min_hotspot_cnt is not None and hotspot_contacts_raw is not None:
            hotspot_ok = hotspot_ok and (hotspot_contacts_raw >= min_hotspot_cnt)

        # Verify every filter in matched_cand.filters[] against exact raw-float outcomes
        require_conn_param = str(params.get("require_struct_conn", "true")).strip().lower() in ("true", "1", "yes")
        conn_ok_eval = True if (chemistry == "linear" or not require_conn_param) else conn_present
        if isinstance(matched_cand, dict) and isinstance(matched_cand.get("filters"), list):
            for flt in matched_cand["filters"]:
                if not isinstance(flt, dict):
                    continue
                fname = str(flt.get("filter") or "")
                fpass = flt.get("passed")
                if not isinstance(fpass, bool):
                    continue
                if fname == "struct_conn_declared" and fpass != conn_ok_eval:
                    add_error(f"Filter verdict mismatch in job {jid} ({fname}): reported={fpass} recomputed={conn_ok_eval}")
                elif fname in ("closure_bond_length", "post_refold_closure") and fpass != bond_ok:
                    add_error(f"Filter verdict mismatch in job {jid} ({fname}): reported={fpass} recomputed={bond_ok} (bond_raw={bond_raw})")
                elif fname in ("intra_ring_steric_clash", "post_refold_intra_ring_clash") and fpass != clash_ok:
                    add_error(f"Filter verdict mismatch in job {jid} ({fname}): reported={fpass} recomputed={clash_ok} (clashes={clash_count})")
                elif fname in ("forbidden_region_clearance", "post_refold_forbidden_clearance") and fpass != forb_ok:
                    add_error(f"Filter verdict mismatch in job {jid} ({fname}): reported={fpass} recomputed={forb_ok} (min_forb_raw={min_forb_raw}, thr={job_forb_thr})")
                elif fname in ("pose_preservation", "pose_preservation_gate") and pose_required and max_pose_rmsd is not None and complex_pose_rmsd_raw is not None and fpass != pose_ok:
                    add_error(f"Filter verdict mismatch in job {jid} ({fname}): reported={fpass} recomputed={pose_ok} (rmsd_raw={complex_pose_rmsd_raw}, max={max_pose_rmsd})")
                elif fname in ("hotspot_contact", "site_contact", "site_contact_gate") and site_required and (min_hotspot_cov is not None or min_hotspot_cnt is not None) and fpass != hotspot_ok:
                    add_error(f"Filter verdict mismatch in job {jid} ({fname}): reported={fpass} recomputed={hotspot_ok}")

        # Verify discrete v2 verdicts against raw-float recomputation (exact thresholds!)
        geom_pass_expected = bool(bond_ok and (conn_ok_eval if cap_id == "macrocycle-stage1-filter" else True) and (clash_ok if cap_id in ("macrocycle-stage1-filter", "macrocycle-boltz2-cofold-eval") else True))
        if rep_geom_v is not None:
            if rep_geom_v == "PASS" and not geom_pass_expected:
                add_error(f"Discrete geometry_verdict mismatch in job {jid}: reported PASS but raw recomputation failed (bond_ok={bond_ok}, conn={conn_present}, clashes={clash_count})")
            elif rep_geom_v == "REJECTED" and geom_pass_expected and forb_ok:
                add_error(f"Discrete geometry_verdict mismatch in job {jid}: reported REJECTED but raw geometry passed")

        if rep_site_v is not None and rep_site_v != "NOT_APPLICABLE":
            if rep_site_v == "PASS" and ((not forb_ok and not req_dims) or (site_required and not hotspot_ok)):
                add_error(f"Discrete site_contact_verdict mismatch in job {jid}: reported PASS but raw recomputation failed (forb_ok={forb_ok}, hotspot_ok={hotspot_ok})")
            elif rep_site_v == "REJECTED" and forb_ok and hotspot_ok and site_required and (min_hotspot_cov is not None or min_hotspot_cnt is not None):
                add_error(f"Discrete site_contact_verdict mismatch in job {jid}: reported REJECTED but raw site_contact passed")

        if rep_pose_v is not None and rep_pose_v != "NOT_APPLICABLE" and max_pose_rmsd is not None and complex_pose_rmsd_raw is not None:
            if rep_pose_v == "PASS" and not pose_ok:
                add_error(f"Discrete pose_preservation_verdict mismatch in job {jid}: reported PASS but raw pose_rmsd={complex_pose_rmsd_raw:.6f} > {max_pose_rmsd}")
            elif rep_pose_v == "REJECTED" and pose_ok:
                add_error(f"Discrete pose_preservation_verdict mismatch in job {jid}: reported REJECTED but raw pose_rmsd={complex_pose_rmsd_raw:.6f} <= {max_pose_rmsd}")

        all_raw_passed = bool(
            geom_pass_expected
            and forb_ok
            and (hotspot_ok if site_required else True)
            and (pose_ok if pose_required else True)
        )
        if rep_overall_v is not None:
            dim_verdicts = {"geometry": rep_geom_v, "site_contact": rep_site_v, "pose_preservation": rep_pose_v}
            checked_dims = (
                [dim_verdicts[d] for d in req_dims if d in dim_verdicts and dim_verdicts[d] is not None]
                if req_dims is not None
                else [v for v in dim_verdicts.values() if v is not None and v != "NOT_APPLICABLE"]
            )
            if rep_overall_v == "PASS":
                if not all_raw_passed:
                    add_error(f"Discrete overall_verdict mismatch in job {jid}: reported PASS/PROMOTABLE but raw recomputation failed")
                if any(v in ("REJECTED", "INSUFFICIENT_EVIDENCE", "NOT_APPLICABLE") for v in checked_dims):
                    add_error(f"Discrete overall_verdict=PASS contradicts failing required sub-verdict in job {jid}")
                if rep_passed_all is False:
                    add_error(f"Discrete overall_verdict=PASS contradicts passed_all=False in job {jid}")
                if isinstance(rep_reject_reasons, list) and len(rep_reject_reasons) > 0:
                    add_error(f"Discrete overall_verdict=PASS has non-empty rejection_reasons in job {jid}")
            elif rep_overall_v == "REJECTED":
                if rep_passed_all is True:
                    add_error(f"Discrete overall_verdict=REJECTED contradicts passed_all=True in job {jid}")
                if isinstance(rep_reject_reasons, list) and len(rep_reject_reasons) == 0:
                    add_error(f"Discrete overall_verdict=REJECTED has empty rejection_reasons in job {jid}")
            elif rep_overall_v == "INSUFFICIENT_EVIDENCE":
                if rep_passed_all is True:
                    add_error(f"Discrete overall_verdict=INSUFFICIENT_EVIDENCE contradicts passed_all=True in job {jid}")

        if isinstance(rep_passed_all, bool) and cap_id in ("macrocycle-stage1-filter", "macrocycle-boltz2-cofold-eval"):
            if rep_passed_all and not all_raw_passed:
                add_error(f"passed_all=True in job {jid} contradicts raw-float recomputation (bond_ok={bond_ok}, conn={conn_present}, clash_ok={clash_ok}, forb_ok={forb_ok}, hotspot_ok={hotspot_ok}, pose_ok={pose_ok})")

        # Legacy Stage-1/Stage-2 CIF structural contract assertions
        cohort_meta = cohort_by_job.get(jid)
        cohort_passed = int((cohort_meta or {}).get("denominators", {}).get("passed", 1))
        verdict = "OBSERVED"
        if p.name == "passing-candidate.cif":
            verdict = "PASSED_STAGE1"
            if not bond_ok:
                add_error(f"{p.name} ({art.get('artifact_ref')}) raw closure bond {bond_raw} A outside [{bond_min}, {bond_max}] A")
            if not conn_ok_eval:
                add_error(f"{p.name} ({art.get('artifact_ref')}) missing explicit _struct_conn covale closure record")
            if not clash_ok:
                add_error(f"{p.name} ({art.get('artifact_ref')}) has {clash_count} intra-ring steric clash(es)")
            if not forb_ok:
                add_error(f"{p.name} ({art.get('artifact_ref')}) raw forbidden clearance {min_forb_raw} A < {job_forb_thr} A")
        elif is_stage1_rejected_input:
            verdict = "HONEST_REJECT_STAGE1"
            if cohort_passed > 0:
                add_error(f"Stage-1 job {jid} claims passed={cohort_passed} without passing-candidate.cif")
            if all_raw_passed and rep_overall_v != "INSUFFICIENT_EVIDENCE":
                add_error(f"Stage-1 job {jid} rejected candidate whose raw geometry & clearance passed all checks")
        elif p.name == "refolded-complex.cif":
            if cohort_passed > 0:
                verdict = "PASSED_STAGE2"
                if not bond_ok:
                    add_error(f"{p.name} ({art.get('artifact_ref')}) raw closure bond {bond_raw} A outside [{bond_min}, {bond_max}] A")
                if chemistry != "linear" and not conn_present:
                    add_error(f"{p.name} ({art.get('artifact_ref')}) missing explicit _struct_conn covale closure record")
                if not forb_ok:
                    add_error(f"{p.name} ({art.get('artifact_ref')}) raw forbidden clearance {min_forb_raw} A < {job_forb_thr} A")
                if not pose_ok:
                    add_error(f"{p.name} ({art.get('artifact_ref')}) raw pose RMSD {complex_pose_rmsd_raw} A > {max_pose_rmsd} A")
                if not hotspot_ok:
                    add_error(f"{p.name} ({art.get('artifact_ref')}) hotspot coverage {hotspot_coverage_raw} below threshold")
            else:
                verdict = "HONEST_REJECT_STAGE2"
                if chemistry != "linear":
                    if bond_ok and not conn_present:
                        add_error(f"{p.name} ({art.get('artifact_ref')}) closed post-refold ({bond_raw} A) but missing _struct_conn record")
                    if not bond_ok and conn_present:
                        add_error(f"{p.name} ({art.get('artifact_ref')}) unclosed post-refold ({bond_raw} A) yet falsely carries _struct_conn")

        # Verify file SHA-256 recorded in qc_doc / metrics_doc matches on-disk SHA-256
        if isinstance(qc_doc, dict) and qc_doc.get("input_sha256") and jid in job_input_structure_path:
            in_p = job_input_structure_path[jid]
            if in_p.is_file():
                in_disk_sha = sha256_file(in_p)
                if in_disk_sha != qc_doc["input_sha256"]:
                    add_error(f"stage1-qc.json input_sha256 mismatch for job {jid}: qc={qc_doc['input_sha256']} disk={in_disk_sha}")
        if isinstance(metrics_doc, dict) and metrics_doc.get("refolded_complex_sha256") and p.name == "refolded-complex.cif":
            disk_sha = sha256_file(p)
            if disk_sha != metrics_doc["refolded_complex_sha256"]:
                add_error(f"interface-metrics.json refolded_complex_sha256 mismatch for job {jid}: metrics={metrics_doc['refolded_complex_sha256']} disk={disk_sha}")

        return {
            "artifact_ref": art.get("artifact_ref"),
            "job_id": jid or None,
            "file": p.name,
            "rel_path": art.get("rel_path"),
            "verdict": verdict,
            "cohort_passed": cohort_passed,
            "binder_chain": binder_ch,
            "binder_sequence": b_seq,
            "binder_canonical": b_canonical,
            "closure_bond_raw_A": bond_raw,
            "closure_bond_A": bond_raw,
            "closure_bond_ok": bond_ok,
            "struct_conn_present": conn_present,
            "struct_conn_count": conn_count,
            "intra_ring_clash_count": clash_count,
            "intra_ring_clash_ok": clash_ok,
            "min_forbidden_clearance_raw_A": min_forb_raw,
            "min_forbidden_clearance_A": min_forb_raw,
            "forbidden_clearance_ok": forb_ok,
            "hotspot_contacts_raw": hotspot_contacts_raw,
            "hotspot_coverage_raw": hotspot_coverage_raw,
            "binder_backbone_rmsd_raw_A": binder_ca_rmsd_raw,
            "complex_binder_pose_rmsd_raw_A": complex_pose_rmsd_raw,
            "topology_evidence_verified": topology_verified,
            "topology_evidence_sources_count": topology_sources_count,
            "continuous_recomputation_checks": continuous_checks,
            "forbidden_details": forb_dists,
        }

    for p, art in cif_artifacts:
        ckey_file = (str(art.get("job_id") or ""), str(art.get("rel_path") or p.name))
        if ckey_file in seen_cif_keys:
            continue
        seen_cif_keys.add(ckey_file)
        sa = _audit_one_structure(p, art)
        if sa is not None:
            structure_audits.append(sa)

    for in_p, fake_art, jid in stage1_input_evals:
        sa = _audit_one_structure(in_p, fake_art, eval_job_id=jid, is_stage1_rejected_input=True)
        if sa is not None:
            structure_audits.append(sa)

    report["checks"]["structures"] = structure_audits
    recomputed_today.append({
        "check": "structures_raw_float_geometry",
        "structures_checked": len(structure_audits),
        "tolerance_angstrom": float(recomputation_tolerance_angstrom),
    })

    # ----------------------------------------------------------------------- 5. Authority C: Decisions, Nodes, Modules, Lineage & branch_version_verification
    run_artifact_refs = {str(a["artifact_ref"]) for a in all_run_artifacts}
    run_node_ids = {str(n["node_id"]) for n in v6_nodes}
    run_decision_refs = {str(d["decision_ref"]) for d in decisions}

    lineage_checks: list[dict[str, Any]] = []
    bvv_checks: list[dict[str, Any]] = []

    for j in jobs:
        jid = str(j["job_id"])
        adm, _comp = parsed_manifests.get(jid, ({}, None))
        # Verify job input_manifest_ref belongs to this run
        im_ref = j.get("input_manifest_ref")
        if im_ref and str(im_ref) not in run_artifact_refs:
            add_error(f"Lineage violation on job {jid}: input_manifest_ref {im_ref!r} not owned by run {target_run_id}")
        # Verify every admitted input belongs to this run and matches SHA-256
        for inp in (adm.get("inputs") or []):
            if not isinstance(inp, dict):
                continue
            iref = str(inp.get("artifact_ref") or "")
            isha = inp.get("sha256")
            if not iref:
                continue
            owned = iref in run_artifact_refs
            sha_ok = (not isha) or (actual_sha_by_ref.get(iref) == isha)
            lineage_checks.append({
                "job_id": jid,
                "role": inp.get("role"),
                "artifact_ref": iref,
                "owned_by_run": owned,
                "sha256_verified": sha_ok,
            })
            if not owned:
                add_error(f"Cross-run or missing input lineage on job {jid}: input {iref!r} not in run {target_run_id}")
            elif not sha_ok:
                add_error(f"Input SHA-256 mismatch on job {jid} role {inp.get('role')}: {iref!r}")

        # Verify branch_version_verification when present
        if "branch_version_verification" in adm and adm["branch_version_verification"] is not None:
            bvv_ok, bvv_note = _check_branch_version_verification(adm["branch_version_verification"])
            bvv_checks.append({"job_id": jid, "passed": bvv_ok, "detail": bvv_note})
            if not bvv_ok:
                add_error(f"Job {jid} branch_version_verification failed: {bvv_note}")

    # Verify v6_nodes reference only this run's jobs, artifacts, and decisions
    for node in v6_nodes:
        nid = str(node["node_id"])
        if node.get("job_id") and str(node["job_id"]) not in jobs_by_id:
            add_error(f"Node {nid} references job {node['job_id']!r} outside run {target_run_id}")
        if node.get("result_ref") and str(node["result_ref"]) not in run_artifact_refs:
            add_error(f"Node {nid} references result artifact {node['result_ref']!r} outside run {target_run_id}")
        if decisions and node.get("decision_ref") and str(node["decision_ref"]) not in run_decision_refs:
            add_error(f"Node {nid} references decision {node['decision_ref']!r} outside run {target_run_id}")
        nspec = safe_json_loads(node.get("spec_json"), {}) or {}
        ninputs = nspec.get("inputs") if isinstance(nspec, dict) else None
        if isinstance(ninputs, dict):
            for _role, val in ninputs.items():
                if isinstance(val, str) and val.startswith("gxa_") and val not in run_artifact_refs:
                    add_error(f"Node {nid} input {val!r} does not belong to run {target_run_id}")
        elif isinstance(ninputs, list):
            for item in ninputs:
                val = item.get("artifact_ref") if isinstance(item, dict) else item
                if isinstance(val, str) and val.startswith("gxa_") and val not in run_artifact_refs:
                    add_error(f"Node {nid} input {val!r} does not belong to run {target_run_id}")

    # Verify v6_decisions reference only this run's artifacts/nodes
    for dec in decisions:
        dref = str(dec["decision_ref"])
        req = safe_json_loads(dec.get("request_json"), {}) or {}
        rec = safe_json_loads(dec.get("receipt_json"), {}) or {}
        dec_body = req.get("decision") if isinstance(req.get("decision"), dict) else req
        for ev_ref in (dec_body.get("evidence_refs") or []):
            if isinstance(ev_ref, str) and ev_ref.startswith("gxa_") and ev_ref not in run_artifact_refs:
                add_error(f"Decision {dref} cites evidence_ref {ev_ref!r} outside run {target_run_id}")
        ops = rec.get("resolved_ops") or dec_body.get("ops") or []
        for op in ops:
            spec = op.get("spec") if isinstance(op, dict) and isinstance(op.get("spec"), dict) else op
            if isinstance(spec, dict) and spec.get("op") == "add_node":
                raw_inputs = spec.get("inputs")
                input_vals: list[Any] = []
                if isinstance(raw_inputs, dict):
                    input_vals = list(raw_inputs.values())
                elif isinstance(raw_inputs, list):
                    for item in raw_inputs:
                        input_vals.append(item.get("artifact_ref") if isinstance(item, dict) else item)
                for val in input_vals:
                    if isinstance(val, str) and val.startswith("gxa_") and val not in run_artifact_refs:
                        add_error(f"Decision {dref} add_node selects foreign artifact {val!r}")

    # Verify v62_modules snapshot materials belong to target_run_id
    for mod in v62_modules:
        snap = safe_json_loads(mod.get("snapshot_json"), {}) or {}
        for mat in (snap.get("materials") or []):
            if isinstance(mat, dict) and mat.get("artifact_ref"):
                mref = str(mat["artifact_ref"])
                if mref not in run_artifact_refs:
                    add_error(f"Module {mod['module_instance_id']} snapshot material {mref!r} outside run {target_run_id}")

    # Verify p0_report_handoff_facts (Repair 1 4-fact schema + generic columns)
    valid_fact_kinds = {"summary_delivered", "explicit_body_read", "decision_cited", "action_materialized"}
    handoff_facts_verified = 0
    for hf in handoff_facts:
        for ref_col in ("report_ref", "artifact_ref", "source_ref", "decision_ref"):
            rv = hf.get(ref_col)
            if isinstance(rv, str) and rv.startswith("gxa_") and rv not in run_artifact_refs:
                add_error(f"p0_report_handoff_facts cites {ref_col}={rv!r} outside run {target_run_id}")
        if hf.get("artifact_ref") and hf.get("artifact_sha256"):
            obs_sha = actual_sha_by_ref.get(str(hf["artifact_ref"]))
            if obs_sha and obs_sha != hf["artifact_sha256"]:
                add_error(f"p0_report_handoff_facts artifact_sha256 mismatch for {hf['artifact_ref']}")
        if hf.get("action_kind") == "job_admitted" and hf.get("action_ref") and str(hf["action_ref"]) not in jobs_by_id:
            add_error(f"p0_report_handoff_facts action_ref {hf['action_ref']!r} not in jobs of run {target_run_id}")
        failed_flag = False
        if "fact_kind" in hf and hf.get("fact_kind") and str(hf["fact_kind"]) not in valid_fact_kinds:
            failed_flag = True
        for ok_col in ("verified", "passed", "ok"):
            if ok_col in hf and hf[ok_col] in (0, False):
                failed_flag = True
        if str(hf.get("status", "")).upper() in ("FAIL", "FAILED", "MISMATCH", "STALE", "INVALID"):
            failed_flag = True
        if failed_flag:
            add_error(f"p0_report_handoff_facts verification failed for report {hf.get('report_ref')}")
        else:
            handoff_facts_verified += 1

    # Verify p0_branch_adopted_versions (Repair 1 table, if present)
    for bav in branch_adopted_versions:
        aref = str(bav.get("artifact_ref") or "")
        dref = str(bav.get("decision_ref") or "")
        asha = bav.get("artifact_sha256")
        if aref and aref not in run_artifact_refs:
            add_error(f"p0_branch_adopted_versions cites artifact_ref {aref!r} outside run {target_run_id}")
        if dref and dref.startswith("gxa_") and dref not in run_artifact_refs:
            add_error(f"p0_branch_adopted_versions cites decision_ref {dref!r} outside run {target_run_id}")
        if aref and asha and actual_sha_by_ref.get(aref) and actual_sha_by_ref[aref] != asha:
            add_error(f"p0_branch_adopted_versions sha256 mismatch for {aref}")

    report["checks"]["lineage"] = {
        "job_input_lineage_checked": len(lineage_checks),
        "branch_version_verifications": bvv_checks,
        "branch_adopted_versions_checked": len(branch_adopted_versions),
        "decisions_checked": len(decisions),
        "nodes_checked": len(v6_nodes),
        "modules_checked": len(v62_modules),
        "handoff_facts_checked": len(handoff_facts),
        "handoff_facts_verified": handoff_facts_verified,
    }
    recomputed_today.append({
        "check": "lineage_and_manifests",
        "job_input_pins_checked": len(lineage_checks),
        "decisions_checked": len(decisions),
        "nodes_checked": len(v6_nodes),
    })

    # ----------------------------------------------------------------------- 6. Full Candidate Breakdown & Retry Deduplication
    # Map artifact_ref -> canonical_entity_key so unexecuted nodes/jobs map accurately to candidates
    artifact_ref_to_ckey: dict[str, str] = {}
    for p, doc, art in cohorts:
        jid = str(art.get("job_id") or "")
        for c in (doc.get("candidates") or []):
            seq = str(c.get("sequence") or "")
            chem = str(c.get("chemistry") or "head_to_tail_amide")
            ckey = canonical_entity_key_for(seq, chem) if seq else str(c.get("canonical_entity_key") or "")
            if not ckey:
                continue
            sref_name = normalize_output_name((c.get("structure") or {}).get("artifact_ref") or "")
            if jid and sref_name:
                pair = cif_by_job_name.get((jid, sref_name))
                if pair is not None:
                    artifact_ref_to_ckey[str(pair[1]["artifact_ref"])] = ckey
            if jid and (jid, "top-candidate.cif") in cif_by_job_name and c == (doc.get("candidates") or [None])[0]:
                artifact_ref_to_ckey[str(cif_by_job_name[(jid, "top-candidate.cif")][1]["artifact_ref"])] = ckey
            if jid and (jid, "passing-candidate.cif") in cif_by_job_name:
                artifact_ref_to_ckey[str(cif_by_job_name[(jid, "passing-candidate.cif")][1]["artifact_ref"])] = ckey
    for sa in structure_audits:
        if sa.get("artifact_ref") and sa.get("binder_canonical"):
            artifact_ref_to_ckey.setdefault(str(sa["artifact_ref"]), str(sa["binder_canonical"]))

    cand_records: dict[str, dict[str, Any]] = {}

    def _ensure_cand(ckey: str, seq: str = "", cid: str = "") -> dict[str, Any]:
        rec = cand_records.get(ckey)
        if rec is None:
            rec = {
                "canonical_entity_key": ckey,
                "sequence": seq,
                "candidate_ids": [],
                "gen_jobs": [],
                "gen_closed_ok": None,
                "stage1_jobs": [],
                "stage1_verdicts": [],
                "stage2_jobs": [],
                "stage2_verdicts": [],
                "planned_unexecuted_stages": [],
            }
            cand_records[ckey] = rec
        if seq and not rec["sequence"]:
            rec["sequence"] = seq
        if cid and cid not in rec["candidate_ids"]:
            rec["candidate_ids"].append(cid)
        return rec

    def _cand_eval_verdict(cand: dict[str, Any], cohort_doc: dict[str, Any], detail_doc: dict[str, Any]) -> str:
        ov = _verdict_category(
            cand.get("overall_verdict")
            or (cand.get("verdicts") or {}).get("overall_verdict")
            or detail_doc.get("overall_verdict")
            or (detail_doc.get("verdicts") or {}).get("overall_verdict")
        )
        if ov in ("PASS", "REJECTED", "INSUFFICIENT_EVIDENCE"):
            return ov
        pa = cand.get("passed_all")
        if pa is None and "passed" in detail_doc:
            pa = detail_doc.get("passed")
        if isinstance(pa, bool):
            return "PASS" if pa else "REJECTED"
        flts = cand.get("filters")
        if isinstance(flts, list) and flts:
            return "PASS" if all(bool(f.get("passed")) for f in flts if isinstance(f, dict)) else "REJECTED"
        pas = int((cohort_doc.get("denominators") or {}).get("passed", 0))
        return "PASS" if pas > 0 else "REJECTED"

    for _p, doc, art in cohorts:
        jid = str(art.get("job_id") or "")
        cap_raw = str((doc.get("produced_by") or {}).get("capability") or "")
        cap_base = cap_raw.split("@", 1)[0] if "@" in cap_raw else str(jobs_by_id.get(jid, {}).get("capability_id") or "")
        ddocs = detail_reports_by_job.get(jid, {})
        ddoc = (ddocs.get("stage1-qc.json") or ddocs.get("interface-metrics.json") or (None, {}, None))[1] or {}

        for c in (doc.get("candidates") or []):
            seq = str(c.get("sequence") or "")
            chem = str(c.get("chemistry") or "head_to_tail_amide")
            ckey = canonical_entity_key_for(seq, chem) if seq else str(c.get("canonical_entity_key") or "")
            if not ckey:
                continue
            rec = _ensure_cand(ckey, seq, str(c.get("candidate_id") or ""))
            if cap_base == "macrocycle-boltzgen-generate":
                if jid and jid not in rec["gen_jobs"]:
                    rec["gen_jobs"].append(jid)
                cl = c.get("closure") or {}
                closed_ok = bool(cl.get("bond_length_in_range") and (int(cl.get("declared_connections", 0)) >= 1 or chem == "linear"))
                rec["gen_closed_ok"] = bool(rec["gen_closed_ok"] or closed_ok)
            elif cap_base == "macrocycle-stage1-filter":
                if jid and jid not in rec["stage1_jobs"]:
                    rec["stage1_jobs"].append(jid)
                rec["stage1_verdicts"].append(_cand_eval_verdict(c, doc, ddoc))
            elif cap_base == "macrocycle-boltz2-cofold-eval":
                if jid and jid not in rec["stage2_jobs"]:
                    rec["stage2_jobs"].append(jid)
                rec["stage2_verdicts"].append(_cand_eval_verdict(c, doc, ddoc))

    # Detect planned/selected but unexecuted Stage-1 / Stage-2 evaluations (non-SUCCEEDED jobs or v6_nodes)
    unexecuted_unmapped: list[dict[str, Any]] = []

    def _resolve_ckey_for_input_ref(ref_str: str | None) -> str | None:
        if not ref_str:
            return None
        if ref_str in artifact_ref_to_ckey:
            return artifact_ref_to_ckey[ref_str]
        # If ref_str is a node_id, trace its result_ref
        for n in v6_nodes:
            if str(n["node_id"]) == ref_str and n.get("result_ref"):
                return artifact_ref_to_ckey.get(str(n["result_ref"]))
        # Try parsing CIF on disk directly if artifact exists in this run
        if ref_str in disk_path_by_ref and disk_path_by_ref[ref_str].suffix.lower() == ".cif":
            try:
                ch, cn = get_parsed_cif(disk_path_by_ref[ref_str])
                if ch:
                    bch, _ = detect_binder_and_target_chains(ch, cn, primary_spec)
                    seq = "".join(r["aa1"] for r in ch[bch])
                    chem = str(((primary_spec or {}).get("design_constraints") or {}).get("chemistry") or "head_to_tail_amide")
                    return canonical_entity_key_for(seq, chem)
            except OSError:
                pass
        return None

    for j in jobs:
        cap_base = str(j.get("capability_id") or "")
        if cap_base not in ("macrocycle-stage1-filter", "macrocycle-boltz2-cofold-eval"):
            continue
        if j.get("status") == "SUCCEEDED":
            continue
        jid = str(j["job_id"])
        sref = job_input_refs.get(jid, {}).get("structure")
        ckey = _resolve_ckey_for_input_ref(sref)
        stage_lbl = "stage1" if cap_base == "macrocycle-stage1-filter" else "stage2"
        if ckey and ckey in cand_records:
            rec = cand_records[ckey]
            has_succ = bool(rec["stage1_jobs"] if stage_lbl == "stage1" else rec["stage2_jobs"])
            if not has_succ and stage_lbl not in rec["planned_unexecuted_stages"]:
                rec["planned_unexecuted_stages"].append(stage_lbl)
        elif ckey:
            rec = _ensure_cand(ckey)
            if stage_lbl not in rec["planned_unexecuted_stages"]:
                rec["planned_unexecuted_stages"].append(stage_lbl)
        else:
            unexecuted_unmapped.append({"job_id": jid, "capability": cap_base, "status": j.get("status"), "input_ref": sref})

    for node in v6_nodes:
        if node.get("status") in ("SUCCEEDED", "REUSED"):
            continue
        nspec = safe_json_loads(node.get("spec_json"), {}) or {}
        cap_raw = str(nspec.get("capability") or "")
        cap_base = cap_raw.split("@", 1)[0]
        if cap_base not in ("macrocycle-stage1-filter", "macrocycle-boltz2-cofold-eval"):
            continue
        stage_lbl = "stage1" if cap_base == "macrocycle-stage1-filter" else "stage2"
        sref = (nspec.get("inputs") or {}).get("structure") if isinstance(nspec.get("inputs"), dict) else None
        ckey = _resolve_ckey_for_input_ref(str(sref) if sref else None)
        if ckey and ckey in cand_records:
            rec = cand_records[ckey]
            has_succ = bool(rec["stage1_jobs"] if stage_lbl == "stage1" else rec["stage2_jobs"])
            if not has_succ and stage_lbl not in rec["planned_unexecuted_stages"]:
                rec["planned_unexecuted_stages"].append(stage_lbl)
        elif ckey:
            rec = _ensure_cand(ckey)
            if stage_lbl not in rec["planned_unexecuted_stages"]:
                rec["planned_unexecuted_stages"].append(stage_lbl)
        elif not node.get("job_id"):
            unexecuted_unmapped.append({"node_id": node["node_id"], "capability": cap_base, "status": node.get("status"), "input_ref": sref})

    # Classify each unique Duval candidate into exactly one disposition bucket
    buckets: dict[str, list[dict[str, Any]]] = {
        "promotable": [],
        "rejected": [],
        "insufficient_evidence": [],
        "unselected": [],
        "unexecuted": [],
    }
    for ckey in sorted(cand_records):
        rec = cand_records[ckey]
        s2v = rec["stage2_verdicts"]
        s1v = rec["stage1_verdicts"]
        summary = {
            "canonical_entity_key": ckey,
            "sequence": rec["sequence"],
            "candidate_ids": rec["candidate_ids"],
            "stage1_jobs": rec["stage1_jobs"],
            "stage2_jobs": rec["stage2_jobs"],
        }
        if s2v:
            latest = s2v[-1]
            summary["latest_stage"] = "stage2"
            summary["latest_verdict"] = latest
            if latest == "PASS":
                buckets["promotable"].append(summary)
            elif latest == "INSUFFICIENT_EVIDENCE":
                buckets["insufficient_evidence"].append(summary)
            else:
                buckets["rejected"].append(summary)
        elif "stage2" in rec["planned_unexecuted_stages"]:
            summary["latest_stage"] = "stage2_planned"
            summary["latest_verdict"] = "UNEXECUTED"
            buckets["unexecuted"].append(summary)
        elif s1v:
            latest = s1v[-1]
            summary["latest_stage"] = "stage1"
            summary["latest_verdict"] = latest
            if latest == "PASS":
                buckets["unselected"].append(summary)
            elif latest == "INSUFFICIENT_EVIDENCE":
                buckets["insufficient_evidence"].append(summary)
            else:
                buckets["rejected"].append(summary)
        elif "stage1" in rec["planned_unexecuted_stages"]:
            summary["latest_stage"] = "stage1_planned"
            summary["latest_verdict"] = "UNEXECUTED"
            buckets["unexecuted"].append(summary)
        else:
            summary["latest_stage"] = "generation"
            if rec["gen_closed_ok"] is False:
                summary["latest_verdict"] = "REJECTED"
                buckets["rejected"].append(summary)
            else:
                summary["latest_verdict"] = "UNSELECTED"
                buckets["unselected"].append(summary)

    for item in unexecuted_unmapped:
        buckets["unexecuted"].append({
            "canonical_entity_key": None,
            "sequence": None,
            "latest_stage": "planned_unmapped",
            "latest_verdict": "UNEXECUTED",
            **item,
        })

    stage1_attempts = sum(1 for j in jobs if str(j.get("capability_id")) == "macrocycle-stage1-filter")
    stage2_attempts = sum(1 for j in jobs if str(j.get("capability_id")) == "macrocycle-boltz2-cofold-eval")
    eval_job_attempts = stage1_attempts + stage2_attempts
    unique_eval_candidates = sum(1 for r in cand_records.values() if r["stage1_jobs"] or r["stage2_jobs"])

    candidate_breakdown = {
        "job_attempts": eval_job_attempts,
        "stage1_job_attempts": stage1_attempts,
        "stage2_job_attempts": stage2_attempts,
        "all_pipeline_job_attempts": len(jobs),
        "unique_candidates": len(cand_records),
        "unique_evaluated_candidates": unique_eval_candidates,
        "unique_stage1_evaluated": sum(1 for r in cand_records.values() if r["stage1_jobs"]),
        "unique_stage2_evaluated": sum(1 for r in cand_records.values() if r["stage2_jobs"]),
        "counts": {k: len(v) for k, v in buckets.items()},
        **buckets,
    }
    report["checks"]["candidate_breakdown"] = candidate_breakdown
    report["candidate_summary"] = {
        "job_attempts": eval_job_attempts,
        "unique_candidates": len(cand_records),
        "unique_evaluated_candidates": unique_eval_candidates,
        **candidate_breakdown["counts"],
    }

    # ----------------------------------------------------------------------- 7. Raw On-Disk Rollout Verification (Turns & Subagents)
    rollout_file_cache: dict[str, dict[str, Any]] = {}
    verified_by_provider: dict[str, int] = {}
    unverified_completed_turns: list[dict[str, Any]] = []
    completed_native_turns = 0

    turn_expected: list[dict[str, Any]] = []
    turn_present: list[dict[str, Any]] = []
    turn_matched: list[dict[str, Any]] = []
    turn_missing: list[dict[str, Any]] = []
    turn_mismatched: list[dict[str, Any]] = []
    turn_unexpected: list[dict[str, Any]] = []
    turn_duplicate: list[dict[str, Any]] = []
    seen_turn_keys: set[tuple[str, str]] = set()
    rollout_delegated_subagents: list[dict[str, Any]] = []

    for trow in turn_rows:
        t_status = str(trow.get("terminal_status") or "")
        if t_status not in ("completed", "interrupted"):
            continue
        tid_thread = str(trow.get("thread_id") or "")
        tid_turn = str(trow.get("turn_id") or "")
        prov = trow.get("provider")
        mod = trow.get("model")
        pool_id = trow.get("pool_id")
        role = trow.get("role")
        tkey = (tid_thread, tid_turn)
        ikey = f"turn:{target_run_id}:{tid_thread}:{tid_turn}"

        if tkey in seen_turn_keys:
            turn_duplicate.append({"identity_key": ikey, "thread_id": tid_thread, "turn_id": tid_turn, "reason": "duplicate_turn_row"})
            add_error(f"Duplicate settled turn row in p0_root_turn_usage: {tid_thread}/{tid_turn}")
            continue
        seen_turn_keys.add(tkey)

        completed_native_turns += 1
        exp_item = {
            "identity_key": ikey,
            "run_id": target_run_id,
            "pool_id": pool_id,
            "role": role,
            "thread_id": tid_thread,
            "turn_id": tid_turn,
            "provider": prov,
            "model": mod,
            "terminal_status": t_status,
        }
        turn_expected.append(exp_item)

        if tid_thread not in rollout_file_cache:
            rpath = locate_rollout_jsonl(state_dir, tid_thread, host_histories.get(tid_thread))
            if rpath is not None:
                parsed_rf = parse_rollout_file(rpath, tid_thread, prov)
                rollout_file_cache[tid_thread] = parsed_rf
                for d_sub in parsed_rf.get("delegated_subagents") or []:
                    rollout_delegated_subagents.append({**d_sub, "parent_thread_id": tid_thread})
            else:
                rollout_file_cache[tid_thread] = {"exists": False, "sha256": None, "session_meta_valid": False, "session_meta_reason": "rollout_file_missing", "turns": {}, "delegated_subagents": []}

        rf = rollout_file_cache[tid_thread]
        rturn = (rf.get("turns") or {}).get(tid_turn)

        # Pool-provider sanity check
        pool_mismatch = False
        if pool_id == "kimi" and prov and prov != "kimi":
            pool_mismatch = True
        elif pool_id == "oauth" and prov and prov not in ("openai", "oauth"):
            pool_mismatch = True

        if rf.get("exists") and rturn is not None:
            turn_present.append({
                "identity_key": ikey,
                "thread_id": tid_thread,
                "turn_id": tid_turn,
                "terminal_status": t_status,
                "rollout_sha256": rf.get("sha256"),
                "observed_provider": rf.get("observed_provider"),
                "observed_model": rturn.get("model"),
                "has_response": bool(rturn.get("has_response")),
                "has_completion": bool(rturn.get("has_completion")),
                "aborted": bool(rturn.get("aborted")),
                "response_ids": list(rturn.get("response_ids") or []),
            })

        is_real_provider = isinstance(prov, str) and bool(prov) and prov != "gx_loopback"
        if t_status == "completed":
            terminal_receipt_ok = bool(rturn and rturn.get("has_completion") and not rturn.get("aborted"))
        else:
            # Clean GX terminal-product interrupt writes turn_aborted (or completion) after response receipts.
            terminal_receipt_ok = bool(rturn and (rturn.get("aborted") or rturn.get("has_completion")))
        rollout_verified = bool(
            is_real_provider
            and not pool_mismatch
            and rf.get("exists")
            and rf.get("session_meta_valid")
            and rturn is not None
            and rturn.get("provider") == prov
            and rturn.get("model") == mod
            and rturn.get("has_response")
            and terminal_receipt_ok
        )

        if rollout_verified:
            label = f"VERIFIED (provider={prov})"
            verified_by_provider[label] = verified_by_provider.get(label, 0) + 1
            turn_matched.append({
                "identity_key": ikey,
                "thread_id": tid_thread,
                "turn_id": tid_turn,
                "terminal_status": t_status,
                "provider": prov,
                "model": mod,
                "pool_id": pool_id,
                "rollout_sha256": rf.get("sha256"),
                "verification": label,
            })
            continue

        # Not rollout_verified! Check SQLite fallback ONLY in historical mode (NEVER in strict mode!)
        sqlite_verified = (
            (trow.get("metering_reason") is None or t_status == "interrupted")
            and is_real_provider
            and not pool_mismatch
        )
        if historical and not rf.get("exists") and sqlite_verified:
            label = f"VERIFIED (provider={prov})"
            verified_by_provider[label] = verified_by_provider.get(label, 0) + 1
            add_uncollected(
                f"rollout:{tid_thread}:{tid_turn}",
                "raw_rollout_receipt",
                "External rollout JSONL absent from historical archive; verified via historical SQLite column only",
            )
            turn_missing.append({
                "identity_key": ikey,
                "thread_id": tid_thread,
                "turn_id": tid_turn,
                "provider": prov,
                "model": mod,
                "status": "HISTORICAL_UNCOLLECTED",
                "reason": "rollout_file_missing_in_historical_archive",
            })
            # Do NOT add to historical_errors, but DO note it makes strict_v2_verdict = HISTORICAL_INCOMPLETE!
            continue

        # Failure path (strict mode, or historical mode when sqlite_verified is false or rollout contradicts DB)
        unverified_completed_turns.append({
            "thread_id": tid_thread,
            "turn_id": tid_turn,
            "terminal_status": t_status,
            "pool_id": pool_id,
            "provider": prov,
            "model": mod,
            "role": role,
        })
        if not rf.get("exists"):
            turn_missing.append({
                "identity_key": ikey,
                "thread_id": tid_thread,
                "turn_id": tid_turn,
                "provider": prov,
                "model": mod,
                "reason": "rollout_file_missing",
            })
            add_error(
                f"Settled native turn ({t_status}) missing raw on-disk rollout receipt: "
                f"run={target_run_id} thread={tid_thread} turn={tid_turn} provider={prov}",
                historical_fatal=not sqlite_verified,
            )
        elif rturn is None:
            turn_missing.append({
                "identity_key": ikey,
                "thread_id": tid_thread,
                "turn_id": tid_turn,
                "rollout_sha256": rf.get("sha256"),
                "reason": "turn_id_missing_in_rollout" if rf.get("session_meta_valid") else f"session_meta_invalid:{rf.get('session_meta_reason')}",
            })
            add_error(
                f"Settled native turn ({t_status}) absent or session_meta invalid in on-disk rollout: "
                f"thread={tid_thread} turn={tid_turn} ({rf.get('session_meta_reason') or 'turn_missing'})"
            )
        else:
            m_reasons: list[str] = []
            if not is_real_provider:
                m_reasons.append(f"non_native_provider({prov!r})")
            if pool_mismatch:
                m_reasons.append(f"pool_provider_mismatch(pool={pool_id!r},provider={prov!r})")
            if not rf.get("session_meta_valid"):
                m_reasons.append(f"session_meta_invalid({rf.get('session_meta_reason')})")
            if rturn.get("provider") != prov:
                m_reasons.append(f"provider({rturn.get('provider')!r}!={prov!r})")
            if rturn.get("model") != mod:
                m_reasons.append(f"model({rturn.get('model')!r}!={mod!r})")
            if not rturn.get("has_response"):
                m_reasons.append("missing_response_receipt")
            if t_status == "completed":
                if not rturn.get("has_completion"):
                    m_reasons.append("missing_completion_receipt")
                if rturn.get("aborted"):
                    m_reasons.append("turn_aborted_in_rollout")
            else:
                if not (rturn.get("aborted") or rturn.get("has_completion")):
                    m_reasons.append("missing_interrupt_or_completion_receipt")
            turn_mismatched.append({
                "identity_key": ikey,
                "thread_id": tid_thread,
                "turn_id": tid_turn,
                "rollout_sha256": rf.get("sha256"),
                "reasons": m_reasons,
            })
            add_error(f"Rollout verification mismatch for thread={tid_thread} turn={tid_turn}: {', '.join(m_reasons)}")

    # Check exported result.json strictly for target_run_id ONLY (never glob other runs!)
    exported_route_verifications: dict[str, int] = {}
    research_dir = state_dir / "research"
    candidate_result_jsons: list[Path] = []
    direct_rjson = research_dir / target_run_id / "result.json"
    if direct_rjson.is_file():
        candidate_result_jsons.append(direct_rjson)
    elif research_dir.is_dir():
        for rjson in sorted(research_dir.glob("*/result.json")):
            rdoc_probe = safe_json_loads(rjson.read_text(encoding="utf-8", errors="replace"), {})
            if isinstance(rdoc_probe, dict) and rdoc_probe.get("run_id") == target_run_id:
                candidate_result_jsons.append(rjson)

    for rjson in candidate_result_jsons:
        rdoc = safe_json_loads(rjson.read_text(encoding="utf-8", errors="replace"), None)
        if not isinstance(rdoc, dict):
            continue
        for m in ((rdoc.get("routes") or {}).get("modules") or []):
            for th in m.get("threads") or []:
                for tu in th.get("turns") or []:
                    ver = str(tu.get("verification") or "UNKNOWN")
                    exported_route_verifications[ver] = exported_route_verifications.get(ver, 0) + 1
                    if tu.get("terminal_status") == "completed" and not ver.startswith("VERIFIED (provider="):
                        add_error(
                            f"Exported result.json ({target_run_id}) completed turn not VERIFIED: "
                            f"thread={tu.get('thread_id')} turn={tu.get('turn_id')} verification={ver}"
                        )

    turns_reconciliation = build_reconciliation_ledger(
        expected=turn_expected,
        present=turn_present,
        matched=turn_matched,
        missing=turn_missing,
        mismatched=turn_mismatched,
        unexpected=turn_unexpected,
        duplicate=turn_duplicate,
    )

    # Subagent verification: build expected_subagents strictly from actual delegations
    sub_expected: list[dict[str, Any]] = []
    sub_present: list[dict[str, Any]] = []
    sub_matched: list[dict[str, Any]] = []
    sub_missing: list[dict[str, Any]] = []
    sub_mismatched: list[dict[str, Any]] = []
    sub_unexpected: list[dict[str, Any]] = []
    sub_duplicate: list[dict[str, Any]] = []

    child_meters_by_id: dict[str, dict[str, Any]] = {}
    for cm in native_child_meters:
        cid = str(cm["child_id"])
        if cid in child_meters_by_id:
            sub_duplicate.append({"identity_key": f"subagent:{cid}", "child_id": cid, "reason": "duplicate_child_meter"})
            add_error(f"Duplicate p0_native_child_meters row for {cid}")
        else:
            child_meters_by_id[cid] = cm

    child_usage_by_id: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for cu in native_child_usage:
        child_usage_by_id[str(cu["child_id"])].append(cu)

    # Gather union of expected subagents from p0_native_child_meters AND parent rollout delegations
    expected_child_ids: dict[str, dict[str, Any]] = {}
    for cid, cm in child_meters_by_id.items():
        expected_child_ids[cid] = {
            "identity_key": f"subagent:{cid}",
            "child_id": cid,
            "root_id": cm.get("root_id"),
            "parent_id": cm.get("parent_id"),
            "owner_turn": cm.get("owner_turn"),
            "source": "p0_native_child_meters",
        }
    unmatched_spawn_calls: list[dict[str, Any]] = []
    for dsub in rollout_delegated_subagents:
        cid = dsub.get("child_id")
        if cid:
            if cid not in expected_child_ids:
                expected_child_ids[cid] = {
                    "identity_key": f"subagent:{cid}",
                    "child_id": cid,
                    "root_id": None,
                    "parent_id": dsub.get("parent_thread_id"),
                    "owner_turn": dsub.get("owner_turn_id"),
                    "source": "parent_rollout_delegation",
                }
        else:
            # spawn_agent tool call without explicit child_id in call item: require at least one child meter for that parent/turn
            p_id = dsub.get("parent_thread_id")
            o_turn = dsub.get("owner_turn_id")
            has_meter = any(
                cm.get("parent_id") == p_id and (not o_turn or cm.get("owner_turn") == o_turn)
                for cm in native_child_meters
            )
            if not has_meter:
                unmatched_spawn_calls.append(dsub)

    for ucall in unmatched_spawn_calls:
        key = f"subagent_spawn:{ucall.get('parent_thread_id')}:{ucall.get('call_id') or ucall.get('owner_turn_id')}"
        entry = {"identity_key": key, "parent_id": ucall.get("parent_thread_id"), "call_id": ucall.get("call_id"), "tool": ucall.get("tool")}
        sub_expected.append(entry)
        sub_missing.append({**entry, "reason": "delegated_subagent_missing_meter_row"})
        add_error(f"Parent rollout delegated subagent ({key}) with no p0_native_child_meters record")

    root_provider_by_thread = {str(r["thread_id"]): r.get("provider") for r in roots if r.get("thread_id")}
    for cid, exp_sub in expected_child_ids.items():
        sub_expected.append(exp_sub)
        cm = child_meters_by_id.get(cid)
        if cm is None:
            sub_missing.append({**exp_sub, "reason": "missing_in_p0_native_child_meters"})
            add_error(f"Delegated subagent {cid} missing from p0_native_child_meters")
            continue
        cpath = locate_rollout_jsonl(state_dir, cid, host_histories.get(cid))
        exp_prov = root_provider_by_thread.get(str(cm.get("root_id") or "")) or root_provider_by_thread.get(str(cm.get("parent_id") or ""))
        c_rf = parse_rollout_file(
            cpath,
            cid,
            exp_prov,
            expected_session_id=str(cm.get("root_id") or cid),
            expected_parent_id=str(cm.get("parent_id") or "") or None,
        ) if cpath else {"exists": False, "sha256": None, "session_meta_valid": False, "session_meta_reason": "child_rollout_missing", "turns": {}}

        if c_rf.get("exists"):
            sub_present.append({
                "identity_key": exp_sub["identity_key"],
                "child_id": cid,
                "metadata_verified": int(cm.get("metadata_verified") or 0),
                "rollout_sha256": c_rf.get("sha256"),
            })

        meta_v_ok = int(cm.get("metadata_verified") or 0) == 1
        c_turns = c_rf.get("turns") or {}
        c_has_receipt = bool(c_turns and any(t.get("has_response") and t.get("has_completion") for t in c_turns.values()))
        if not c_rf.get("exists"):
            if historical and meta_v_ok:
                add_uncollected(
                    f"subagent_rollout:{cid}",
                    "subagent_rollout_receipt",
                    "Child subagent rollout JSONL absent from historical archive; metadata_verified=1 in SQLite",
                )
                sub_missing.append({**exp_sub, "status": "HISTORICAL_UNCOLLECTED", "reason": "child_rollout_missing_in_historical_archive"})
            else:
                sub_missing.append({**exp_sub, "reason": "child_rollout_file_missing"})
                add_error(f"Delegated subagent {cid} missing raw on-disk rollout receipt")
        elif not meta_v_ok or not c_rf.get("session_meta_valid") or not c_has_receipt:
            reasons: list[str] = []
            if not meta_v_ok:
                reasons.append(f"metadata_verified={cm.get('metadata_verified')}")
            if not c_rf.get("session_meta_valid"):
                reasons.append(f"session_meta_invalid({c_rf.get('session_meta_reason')})")
            if not c_has_receipt:
                reasons.append("missing_child_turn_response_or_completion")
            sub_mismatched.append({**exp_sub, "rollout_sha256": c_rf.get("sha256"), "reasons": reasons})
            add_error(f"Delegated subagent {cid} verification failed: {', '.join(reasons)}")
        else:
            sub_matched.append({
                "identity_key": exp_sub["identity_key"],
                "child_id": cid,
                "metadata_verified": 1,
                "rollout_sha256": c_rf.get("sha256"),
            })

    subagents_reconciliation = build_reconciliation_ledger(
        expected=sub_expected,
        present=sub_present,
        matched=sub_matched,
        missing=sub_missing,
        mismatched=sub_mismatched,
        unexpected=sub_unexpected,
        duplicate=sub_duplicate,
    )

    report["checks"]["turn_verification"] = {
        "completed_native_turns": completed_native_turns,
        "completed_research_turns": completed_native_turns,
        "verified_by_provider": verified_by_provider,
        "unverified_completed_turns": len(unverified_completed_turns),
        "exported_route_verifications": exported_route_verifications,
        "expected_subagents": len(sub_expected),
        "verified_subagents": len(sub_matched),
        "subagent_status": "NONE_DELEGATED_OK" if len(sub_expected) == 0 else ("VERIFIED" if len(sub_matched) == len(sub_expected) and not sub_missing and not sub_mismatched else "FAILED"),
    }
    recomputed_today.append({
        "check": "rollout_and_subagent_receipts",
        "completed_native_turns": completed_native_turns,
        "rollout_matched_turns": len(turn_matched),
        "expected_subagents": len(sub_expected),
        "verified_subagents": len(sub_matched),
    })

    # ----------------------------------------------------------------------- 8. Authority A: Pre-Frozen Goal Acceptance Obligations
    ob_expected: list[dict[str, Any]] = []
    ob_present: list[dict[str, Any]] = []
    ob_matched: list[dict[str, Any]] = []
    ob_missing: list[dict[str, Any]] = []
    ob_mismatched: list[dict[str, Any]] = []
    ob_unexpected: list[dict[str, Any]] = []
    ob_duplicate: list[dict[str, Any]] = []

    def _record_obligation(
        key: str,
        *,
        satisfied: bool,
        present: bool,
        detail: str,
        historical_fatal: bool = True,
        mismatch: bool = False,
        uncollected: bool = False,
    ) -> None:
        item = {"identity_key": key, "detail": detail}
        ob_expected.append(item)
        if present:
            ob_present.append(item)
        if satisfied:
            ob_matched.append(item)
        elif uncollected:
            ob_missing.append({**item, "status": "HISTORICAL_UNCOLLECTED", "reason": detail})
        elif mismatch:
            ob_mismatched.append({**item, "reason": detail})
            add_error(f"Obligation failed ({key}): {detail}", historical_fatal=historical_fatal)
        else:
            ob_missing.append({**item, "reason": detail})
            add_error(f"Obligation missing ({key}): {detail}", historical_fatal=historical_fatal)

    # Obligation A1: Non-empty execution (0==0 empty run MUST NEVER PASS!)
    non_empty_ok = (len(jobs) > 0 and len(artifacts) > 0)
    _record_obligation(
        "run:non_empty_execution",
        satisfied=non_empty_ok,
        present=non_empty_ok,
        detail=f"jobs={len(jobs)}, published_artifacts={len(artifacts)}, turns={completed_native_turns}",
    )

    # Obligation A2: Expected pool/mode routing constraints (strictly single-run!)
    if expected_mode == "kimi":
        kimi_ok = bool(roots) and all(r.get("pool_id") == "kimi" for r in roots)
        _record_obligation(
            "mode:kimi_pool",
            satisfied=kimi_ok,
            present=bool(roots),
            detail=f"Expected 100% kimi pool, observed {report['pools_observed']}",
            mismatch=bool(roots) and not kimi_ok,
        )
    elif expected_mode == "mode-a":
        dual_ok = {"kimi", "oauth"} <= set(report["pools_observed"])
        _record_obligation(
            "mode:mode_a_dual_pool",
            satisfied=dual_ok,
            present=bool(roots),
            detail=f"Expected both kimi and oauth pools in mode-a, observed {report['pools_observed']}",
            mismatch=bool(roots) and not dual_ok,
        )
        if require_complete:
            lead_pools = {s["pool_id"] for s in scope_seats if s.get("seat_category") == "run_lead"}
            compute_pools = {s["pool_id"] for s in scope_seats if s.get("seat_category") == "compute_design"}
            oauth_seats = {s["seat_category"] for s in scope_seats if s.get("pool_id") == "oauth"}
            seat_ok = (lead_pools == {"kimi"}) and ("kimi" in compute_pools) and bool(oauth_seats & {"science_analysis", "evidence_audit"})
            _record_obligation(
                "mode:mode_a_seats",
                satisfied=seat_ok,
                present=bool(scope_seats),
                detail=f"lead={sorted(lead_pools)}, compute={sorted(compute_pools)}, oauth_seats={sorted(oauth_seats)}",
                mismatch=bool(scope_seats) and not seat_ok,
            )

    # Obligation A3: Explicit acceptance_obligations declared on runs.inputs_json (if any)
    frozen_obligations = run_inputs.get("acceptance_obligations") or (run_inputs.get("inputs") or {}).get("acceptance_obligations")
    if isinstance(frozen_obligations, dict):
        req_caps_frozen = frozen_obligations.get("required_capabilities") or []
        for rcap in req_caps_frozen:
            cap_s = str(rcap)
            ok_cap = succ_by_cap.get(cap_s, 0) >= 1 if "@" in cap_s else len(succ_by_base_cap.get(cap_s, [])) >= 1
            _record_obligation(
                f"frozen_capability:{cap_s}",
                satisfied=ok_cap,
                present=ok_cap,
                detail=f"Pre-frozen required capability {cap_s} succeeded={ok_cap}",
            )

    # Obligation A4: Full closed capstone checks when require_complete=True
    if require_complete:
        goal_closed = any(g.get("status") == "CLOSED" for g in goals)
        _record_obligation(
            "goal:CLOSED",
            satisfied=goal_closed,
            present=bool(goals),
            detail=f"Goal statuses observed: {[g.get('status') for g in goals]}",
            mismatch=bool(goals) and not goal_closed,
        )

        # Determine Stage-1 survivors so honest Stage-1-all-rejected negative studies are recognized!
        stage1_succ_jobs = succ_by_base_cap.get("macrocycle-stage1-filter", [])
        stage1_passed_total = sum(
            int((cohort_by_job.get(str(j["job_id"])) or {}).get("denominators", {}).get("passed", 0))
            for j in stage1_succ_jobs
        )
        all_stage1_honestly_rejected = (
            len(stage1_succ_jobs) >= 1
            and stage1_passed_total == 0
            and goal_closed
            and all(
                s["verdict"] == "HONEST_REJECT_STAGE1"
                for s in structure_audits
                if s.get("job_id") in {str(j["job_id"]) for j in stage1_succ_jobs}
            )
        )

        for stage_name, base_cap in MACROCYCLE_STAGES:
            allowed_versions = ("2",) if require_v2 else ("2", "1")
            matched_jobs = [
                j for j in succ_by_base_cap.get(base_cap, [])
                if str(j.get("capability_version")) in allowed_versions
            ]
            if stage_name == "boltz2_cofold_eval" and len(matched_jobs) == 0 and all_stage1_honestly_rejected:
                _record_obligation(
                    f"stage:{base_cap}",
                    satisfied=True,
                    present=True,
                    detail="NOT_REQUIRED_ALL_STAGE1_REJECTED (honest negative study: 0 Stage-1 survivors)",
                )
                continue
            ok_stage = len(matched_jobs) >= 1
            _record_obligation(
                f"stage:{base_cap}",
                satisfied=ok_stage,
                present=ok_stage,
                detail=(
                    f"{base_cap} ({'@2' if require_v2 else '@2 or @1'}) succeeded_jobs={len(matched_jobs)}"
                ),
            )

        # Cohort artifact obligation
        _record_obligation(
            "artifact:candidate_cohorts",
            satisfied=len(cohort_audits) >= 1,
            present=len(cohort_audits) >= 1,
            detail=f"Published CandidateCohort artifacts={len(cohort_audits)}",
        )

        # Stage-1 passing-candidate.cif required ONLY when stage1_passed_total > 0!
        if stage1_passed_total > 0:
            has_pass_cif = any(s["file"] == "passing-candidate.cif" for s in structure_audits)
            _record_obligation(
                "artifact:passing-candidate.cif",
                satisfied=has_pass_cif,
                present=has_pass_cif,
                detail=f"Stage-1 passed={stage1_passed_total}, passing-candidate.cif present={has_pass_cif}",
            )
        else:
            _record_obligation(
                "artifact:stage1_verdict_structure",
                satisfied=len(stage1_succ_jobs) >= 1,
                present=len(stage1_succ_jobs) >= 1,
                detail="Honest negative Stage-1 study (0 passing candidates; passing-candidate.cif legitimately omitted)",
            )

        # Stage-2 refolded-complex.cif required whenever Stage-2 is required (i.e. not all-Stage-1-rejected)
        if not all_stage1_honestly_rejected:
            has_refold_cif = any(s["file"] == "refolded-complex.cif" for s in structure_audits)
            _record_obligation(
                "artifact:refolded-complex.cif",
                satisfied=has_refold_cif,
                present=has_refold_cif,
                detail=f"Stage-2 refolded-complex.cif present={has_refold_cif}",
            )

        # 3-state report handoffs when modules or handoffs exist (or in mode-a)
        handoff_states = set(report["handoff_states_observed"])
        if v62_modules or report_handoffs or expected_mode == "mode-a":
            req_states = {"REPORT_DELIVERED", "LEAD_READ", "LEAD_ADOPTED"}
            missing_hs = sorted(req_states - handoff_states)
            _record_obligation(
                "handoffs:3_state_complete",
                satisfied=len(missing_hs) == 0,
                present=len(handoff_states) > 0,
                detail=f"observed={sorted(handoff_states)}, missing={missing_hs}",
            )
            if require_v2 and (report_handoffs or v62_modules):
                expected_hrefs = {str(h["report_ref"]) for h in report_handoffs if h.get("report_ref")}
                covered_hrefs = {str(f["report_ref"]) for f in handoff_facts if f.get("report_ref")}
                missing_fact_refs = sorted(expected_hrefs - covered_hrefs)
                has_facts = (
                    len(handoff_facts) > 0
                    and handoff_facts_verified == len(handoff_facts)
                    and len(missing_fact_refs) == 0
                )
                _record_obligation(
                    "handoffs:p0_report_handoff_facts",
                    satisfied=has_facts,
                    present=len(handoff_facts) > 0,
                    detail=f"handoff_facts={len(handoff_facts)}, verified={handoff_facts_verified}, missing_report_refs={missing_fact_refs}",
                    historical_fatal=False,
                )

        # Completed verified agent turn obligation when require_complete=True
        if roots or decisions or strict_mode:
            has_turns = completed_native_turns > 0
            _record_obligation(
                "turns:completed_native_turns",
                satisfied=has_turns,
                present=has_turns,
                detail=f"completed_native_turns={completed_native_turns}",
            )

    if require_recipe:
        has_recipe = bool(saved_recipes) or bool(imported_recipes)
        _record_obligation(
            "recipe:saved_or_verified_import",
            satisfied=has_recipe,
            present=has_recipe,
            detail=f"saved_recipes={len(saved_recipes)}, imported_recipes={len(imported_recipes)}",
        )

    obligations_reconciliation = build_reconciliation_ledger(
        expected=ob_expected,
        present=ob_present,
        matched=ob_matched,
        missing=ob_missing,
        mismatched=ob_mismatched,
        unexpected=ob_unexpected,
        duplicate=ob_duplicate,
    )

    # ----------------------------------------------------------------------- 9. Strict Ledger Gate & Dual Verdicts
    reconciliation_ledger = merge_reconciliation_ledgers({
        "obligations": obligations_reconciliation,
        "artifacts": artifacts_reconciliation,
        "turns": turns_reconciliation,
        "subagents": subagents_reconciliation,
    })

    # Enforce strict 7-dimension ledger invariants (no empty 0==0, no missing/mismatched/unexpected/duplicate)
    if strict_mode:
        if len(artifacts_reconciliation["expected"]) == 0:
            add_error("Strict audit failed: artifacts_reconciliation.expected is empty (0 == 0 prohibited)")
        if len(obligations_reconciliation["expected"]) == 0:
            add_error("Strict audit failed: obligations_reconciliation.expected is empty (0 == 0 prohibited)")
        if (roots or require_complete) and len(turns_reconciliation["expected"]) == 0:
            add_error("Strict audit failed: turns_reconciliation.expected is empty for run with native roots/complete goal")
        for sname, led in (
            ("obligations", obligations_reconciliation),
            ("artifacts", artifacts_reconciliation),
            ("turns", turns_reconciliation),
            ("subagents", subagents_reconciliation),
        ):
            for bad_dim in ("missing", "mismatched", "unexpected", "duplicate"):
                if led[bad_dim]:
                    add_error(f"Strict reconciliation failure: {sname}.{bad_dim} has {len(led[bad_dim])} item(s)")

    is_historical_archive = bool(historical or (uses_v1_only_caps and not has_v2_cohort and not has_handoff_facts_table))
    historical_verdict = "PASS" if len(historical_errors) == 0 else "FAIL"

    if historical_verdict == "FAIL" or len(strict_errors) > 0:
        strict_v2_verdict = "FAIL"
    elif len(historical_uncollected) > 0:
        strict_v2_verdict = "HISTORICAL_INCOMPLETE"
    else:
        strict_v2_verdict = "PASS"

    if historical:
        passed = (historical_verdict == "PASS")
    else:
        passed = (len(strict_errors) == 0) and (strict_v2_verdict in ("PASS", "HISTORICAL_INCOMPLETE") if not require_v2 else strict_v2_verdict == "PASS")

    report["is_historical_archive"] = is_historical_archive
    report["historical_verdict"] = historical_verdict
    report["strict_v2_verdict"] = strict_v2_verdict
    report["passed"] = passed
    report["errors"] = strict_errors
    report["historical_errors"] = historical_errors
    report["historical_uncollected"] = historical_uncollected
    report["recomputed_today"] = recomputed_today
    report["artifacts_reconciliation"] = artifacts_reconciliation
    report["obligations_reconciliation"] = obligations_reconciliation
    report["turns_reconciliation"] = turns_reconciliation
    report["subagents_reconciliation"] = subagents_reconciliation
    report["reconciliation_ledger"] = reconciliation_ledger

    return sanitize_report(report)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state", required=True, type=Path, help="Path to GX capstone workspace directory")
    ap.add_argument("--run-id", default=None, help="Explicit single run_id to audit (required in strict mode if DB has >1 runs)")
    ap.add_argument("--expected-mode", choices=("oauth", "kimi", "mode-a"), default=None)
    ap.add_argument("--require-complete", action="store_true", help="Enforce full closed capstone (4-stage pipeline or honest negative study, cohorts, structures, 3-state handoffs)")
    ap.add_argument("--require-recipe", action="store_true", help="Enforce at least one saved reusable macro Recipe (or verified imported recipe)")
    ap.add_argument("--strict", action="store_true", default=False, help="Explicitly enable strict mode (default unless --historical is passed)")
    ap.add_argument("--historical", action="store_true", default=False, help="Audit archived pre-repair historical run; mark missing v2 items HISTORICAL_UNCOLLECTED")
    ap.add_argument("--require-v2", action="store_true", default=False, help="Require @2 capabilities, gx.candidate_cohort/2, 4-source topology_evidence, branch_version_verification, and p0_report_handoff_facts")
    ap.add_argument("--tolerance-angstrom", type=float, default=DEFAULT_RECOMPUTATION_TOLERANCE_ANGSTROM, help="Declared numerical tolerance (Angstrom) for continuous recomputation comparisons (never shifts thresholds)")
    ap.add_argument("--out", type=Path, default=None, help="Optional JSON output file")
    args = ap.parse_args()
    res = audit_state(
        args.state.expanduser().resolve(),
        run_id=args.run_id,
        expected_mode=args.expected_mode,
        require_complete=args.require_complete,
        require_recipe=args.require_recipe,
        strict=(True if args.strict else (False if args.historical else True)),
        historical=args.historical,
        require_v2=args.require_v2,
        recomputation_tolerance_angstrom=args.tolerance_angstrom,
    )
    txt = json.dumps(res, indent=2, ensure_ascii=False)
    if args.out:
        args.out.write_text(txt + "\n", encoding="utf-8")
    print(txt)
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
