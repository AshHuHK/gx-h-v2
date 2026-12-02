#!/usr/bin/env python3
"""Independent read-only Phase 4 auditor for Wave 2 IsPETase (6EQE) RFD4 macrocycle run.

Strict hygiene & isolation:
- Opens gx.db strictly read-only (?mode=ro + PRAGMA query_only=ON): +0 jobs, +0 turns.
- Writes full sanitized verification JSON directly to disk (--out).
- Prints ONLY PASS/FAIL booleans, status enums, job_id, capability_id, and numeric
  metrics/counts to stdout (zero natural-language prose, zero sequences, zero secrets).
- Independently recomputes receptor sequence immutability (0 mutations vs 6EQE),
  head-to-tail closure bond geometry (raw unrounded IEEE-754 floats, OXT absence),
  and forbidden-region heavy-atom clearance directly from on-disk mmCIF files.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
GX_H_ROOT = REPO_ROOT / "gx-h"
if str(GX_H_ROOT) not in sys.path:
    sys.path.insert(0, str(GX_H_ROOT))

from gx_core.domain import ids as gx_ids
from gx_core.p0 import catalog_index, research_routes

AMIDE_MIN = 1.28
AMIDE_MAX = 1.38
RECOMPUTATION_TOL_ANGSTROM = 1e-3
CLASH_CUTOFF_ANGSTROM = 2.0
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
BACKBONE_REQUIRED = frozenset({"N", "CA", "C"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})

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


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_json(raw: Any, default: Any = None) -> Any:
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


def finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def comp_to_aa1(comp_id: str) -> str:
    c = comp_id.upper()
    if c.startswith("GX_"):
        c = c[3:]
    return AA3_TO_1.get(c, "X")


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
    return s[k : k + n]


def canonical_molecular_key(seq: str, chemistry: str = "head_to_tail_amide") -> str:
    chem = (chemistry or "head_to_tail_amide").strip().lower()
    clean = re.sub(r"[^A-Za-z]", "", (seq or "").upper())
    if not clean:
        return ""
    if chem in ("head_to_tail_amide", "head_tail", "cyclic", "amide"):
        return f"head_tail:{duval_least_rotation(clean)}"
    return f"{chem}:{clean}"


def parse_iso_seconds_diff(t0: str | None, t1: str | None) -> float | None:
    if not t0 or not t1:
        return None
    from datetime import datetime
    try:
        dt0 = datetime.fromisoformat(str(t0).replace("Z", "+00:00"))
        dt1 = datetime.fromisoformat(str(t1).replace("Z", "+00:00"))
        return round((dt1 - dt0).total_seconds(), 2)
    except Exception:
        return None


GPU_CAP_TOKENS = (
    "rfd4",
    "rfpeptides",
    "boltzgen",
    "boltz2",
    "protenix",
    "af3-macrocycle",
    "mpnn",
)


def is_gpu_capability(cap_id: str) -> bool:
    low = (cap_id or "").lower()
    if any(x in low for x in ("msa-template-search", "target-prep", "stage1-filter")):
        return False
    return any(tok in low for tok in GPU_CAP_TOKENS)


# --------------------------------------------------------------------------- Pure-stdlib mmCIF parser

def tokenize_mmcif(text: str) -> list[str]:
    tokens: list[str] = []
    lines = text.splitlines()
    n = len(lines)
    i = 0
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
        length = len(line)
        pos = 0
        while pos < length:
            while pos < length and line[pos] in " \t\r":
                pos += 1
            if pos >= length or line[pos] == "#":
                break
            ch = line[pos]
            if ch in ("'", '"'):
                quote = ch
                pos += 1
                start = pos
                while pos < length:
                    if line[pos] == quote and (pos + 1 == length or line[pos + 1] in " \t\r"):
                        break
                    pos += 1
                tokens.append(line[start:pos])
                pos += 1
            else:
                start = pos
                while pos < length and line[pos] not in " \t\r":
                    pos += 1
                tokens.append(line[start:pos])
        i += 1
    return tokens


def parse_mmcif_categories(text: str, wanted: set[str]) -> dict[str, list[dict[str, str]]]:
    tokens = tokenize_mmcif(text)
    tables: dict[str, list[dict[str, str]]] = {cat: [] for cat in wanted}
    singles: dict[str, dict[str, str]] = {cat: {} for cat in wanted}
    n = len(tokens)
    i = 0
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
            ncols = len(cols)
            keep = cat in wanted
            while i < n:
                nxt = tokens[i]
                if nxt == "loop_" or nxt.startswith("_") or nxt.startswith("data_") or nxt in ("stop_", "global_"):
                    break
                if i + ncols > n:
                    break
                if keep:
                    tables[cat].append({cols[k]: tokens[i + k] for k in range(ncols)})
                i += ncols
            continue
        if tok.startswith("_") and "." in tok:
            cat, col = tok.split(".", 1)
            if i + 1 < n and not tokens[i + 1].startswith("_") and tokens[i + 1] != "loop_":
                if cat in wanted:
                    singles[cat][col] = tokens[i + 1]
                i += 2
                continue
        i += 1
    for cat in wanted:
        if singles[cat] and not tables[cat]:
            tables[cat].append(singles[cat])
    return tables


def _cl(v: str | None, d: str = "") -> str:
    return d if v is None or v in (".", "?") else v


def _to_int(v: str | None) -> int | None:
    if v is None or v in ("", ".", "?"):
        return None
    try:
        return int(v)
    except ValueError:
        return None


def _is_hydrogen(element: str, atom_name: str) -> bool:
    el = element.strip().upper()
    if el in ("H", "D"):
        return True
    if el:
        return False
    return atom_name.strip().upper().lstrip("0123456789").startswith("H")


def parse_mmcif_chains(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    """Parse polymer & multi-CCD peptide chains (ATOM and HETATM with N/CA/C backbone)."""
    if path.suffix.lower() == ".gz":
        text = gzip.open(path, "rt", encoding="utf-8", errors="replace").read()
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
    cats = parse_mmcif_categories(text, {"_atom_site", "_struct_conn"})
    rows = cats["_atom_site"]
    conns = cats["_struct_conn"]
    if not rows:
        return {}, conns
    models = sorted({_to_int(r.get("pdbx_PDB_model_num")) or 1 for r in rows})
    m_keep = 1 if 1 in models else models[0]
    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for idx, row in enumerate(rows):
        if (_to_int(row.get("pdbx_PDB_model_num")) or 1) != m_keep:
            continue
        alt = _cl(row.get("label_alt_id"), "")
        if alt not in PRIMARY_ALTLOCS:
            continue
        try:
            x, y, z = float(row["Cartn_x"]), float(row["Cartn_y"]), float(row["Cartn_z"])
        except (ValueError, KeyError):
            continue
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            continue
        ch = _cl(row.get("auth_asym_id")) or _cl(row.get("label_asym_id")) or "A"
        lasym = _cl(row.get("label_asym_id")) or ch
        aseq = _to_int(row.get("auth_seq_id"))
        lseq = _to_int(row.get("label_seq_id"))
        if aseq is None:
            aseq = lseq
        if aseq is None:
            continue
        ins = _cl(row.get("pdbx_PDB_ins_code"), "")
        comp = (_cl(row.get("auth_comp_id")) or _cl(row.get("label_comp_id")) or "UNK").upper()
        if comp in WATER_RES:
            continue
        aname = _cl(row.get("label_atom_id")) or _cl(row.get("auth_atom_id")) or ""
        if not aname:
            continue
        el = (_cl(row.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", aname)[:1] or "C").upper()
        rkey = (ch, aseq, ins)
        entry = groups.get(rkey)
        if entry is None:
            entry = {
                "order": idx,
                "chain": ch,
                "label_asym_id": lasym,
                "auth_seq_id": aseq,
                "label_seq_id": lseq,
                "ins_code": ins,
                "comp_id": comp,
                "aa1": comp_to_aa1(comp),
                "atoms": {},
                "heavy_coords": [],
            }
            groups[rkey] = entry
        entry["atoms"].setdefault(aname, (x, y, z))
        if not _is_hydrogen(el, aname):
            entry["heavy_coords"].append((x, y, z))

    by_chain: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for res in sorted(groups.values(), key=lambda r: (r["chain"], r["order"])):
        if BACKBONE_REQUIRED.issubset(res["atoms"]):
            by_chain[res["chain"]].append(res)
    for ch, rlist in by_chain.items():
        for i, res in enumerate(rlist, 1):
            res["seq_idx"] = i
    return dict(by_chain), conns


def compare_receptor_sequence(
    ref_residues: list[dict[str, Any]],
    obs_residues: list[dict[str, Any]],
) -> dict[str, Any]:
    ref_seq = "".join(r["aa1"] for r in ref_residues)
    obs_seq = "".join(r["aa1"] for r in obs_residues)
    same_len = len(ref_seq) == len(obs_seq)
    if same_len:
        mismatches = sum(1 for a, b in zip(ref_seq, obs_seq) if a != b)
    else:
        common = min(len(ref_seq), len(obs_seq))
        mismatches = abs(len(ref_seq) - len(obs_seq)) + sum(
            1 for a, b in zip(ref_seq[:common], obs_seq[:common]) if a != b
        )
    return {
        "ref_length": len(ref_seq),
        "obs_length": len(obs_seq),
        "ref_seq_sha256": sha256_bytes(ref_seq.encode("utf-8")),
        "obs_seq_sha256": sha256_bytes(obs_seq.encode("utf-8")),
        "length_match": same_len,
        "mutations": mismatches,
        "zero_mutations": same_len and mismatches == 0,
    }


def match_target_and_binder_chains(
    chains: dict[str, list[dict[str, Any]]],
    ref_chains: dict[str, list[dict[str, Any]]],
    target_chain_ids: list[str],
    preferred_binder: str | None = None,
) -> tuple[dict[str, str], str | None]:
    """Map each logical target chain ID to its chain ID in `chains`, and identify binder chain."""
    target_map: dict[str, str] = {}
    used: set[str] = set()
    for tch in target_chain_ids:
        ref_res = ref_chains.get(tch) or []
        ref_seq = "".join(r["aa1"] for r in ref_res)
        if tch in chains and "".join(r["aa1"] for r in chains[tch]) == ref_seq:
            target_map[tch] = tch
            used.add(tch)
            continue
        # Search by exact sequence match (AF3/Protenix may relabel chains)
        found = None
        for cid, rlist in chains.items():
            if cid in used:
                continue
            if "".join(r["aa1"] for r in rlist) == ref_seq:
                found = cid
                break
        if found is None:
            # Fallback: closest chain by length among unused chains
            remaining = [cid for cid in chains if cid not in used]
            if remaining and ref_res:
                cand = min(remaining, key=lambda c: abs(len(chains[c]) - len(ref_res)))
                if len(chains[cand]) >= max(50, int(0.8 * len(ref_res))):
                    found = cand
        if found is not None:
            target_map[tch] = found
            used.add(found)

    non_target = [c for c in chains if c not in used]
    binder_chain = None
    if preferred_binder and preferred_binder in non_target:
        binder_chain = preferred_binder
    elif non_target:
        binder_chain = min(non_target, key=lambda c: len(chains[c]))
    return target_map, binder_chain


def recompute_closure_and_clearance(
    chains: dict[str, list[dict[str, Any]]],
    conns: list[dict[str, str]],
    target_map: dict[str, str],
    ref_chains: dict[str, list[dict[str, Any]]],
    binder_chain: str | None,
    forbidden_refs: list[dict[str, Any]],
) -> dict[str, Any]:
    if not binder_chain or binder_chain not in chains or len(chains[binder_chain]) < 3:
        return {
            "binder_chain": binder_chain,
            "binder_length": 0,
            "closure_bond_angstrom": None,
            "bond_in_amide_range": False,
            "oxt_absent": False,
            "native_struct_conn_count": 0,
            "gx_annotated_struct_conn_count": 0,
            "min_forbidden_clearance_angstrom": None,
            "forbidden_evaluated": 0,
            "forbidden_requested": len(forbidden_refs),
        }
    b_res = chains[binder_chain]
    first_r, last_r = b_res[0], b_res[-1]
    c_last = last_r["atoms"].get("C")
    n_first = first_r["atoms"].get("N")
    bond_dist = math.dist(c_last, n_first) if (c_last is not None and n_first is not None) else None
    oxt_absent = "OXT" not in last_r["atoms"]
    in_range = bool(bond_dist is not None and AMIDE_MIN <= bond_dist <= AMIDE_MAX)

    # Count raw vs GX-annotated head-to-tail _struct_conn records
    native_conn = 0
    gx_conn = 0
    b_asym = {first_r["chain"], first_r["label_asym_id"]}
    f_nums = {str(first_r["auth_seq_id"]), str(first_r["label_seq_id"])}
    l_nums = {str(last_r["auth_seq_id"]), str(last_r["label_seq_id"])}
    for row in conns:
        cid = str(row.get("id") or "")
        details = str(row.get("details") or "")
        a1 = _cl(row.get("ptnr1_auth_asym_id")) or _cl(row.get("ptnr1_label_asym_id"))
        a2 = _cl(row.get("ptnr2_auth_asym_id")) or _cl(row.get("ptnr2_label_asym_id"))
        if a1 not in b_asym or a2 not in b_asym:
            continue
        s1 = _cl(row.get("ptnr1_auth_seq_id")) or _cl(row.get("ptnr1_label_seq_id"))
        s2 = _cl(row.get("ptnr2_auth_seq_id")) or _cl(row.get("ptnr2_label_seq_id"))
        at1 = _cl(row.get("ptnr1_label_atom_id"))
        at2 = _cl(row.get("ptnr2_label_atom_id"))
        is_ht = (
            (s1 in l_nums and at1 == "C" and s2 in f_nums and at2 == "N")
            or (s2 in l_nums and at2 == "C" and s1 in f_nums and at1 == "N")
        )
        if not is_ht:
            continue
        if "GX_DERIVED_CLOSURE_ANNOTATION" in details or cid.startswith("covale_gx"):
            gx_conn += 1
        else:
            native_conn += 1

    # Recompute raw float min heavy-atom distance from binder to every forbidden residue
    binder_pts = [pt for r in b_res for pt in r["heavy_coords"]]
    forb_dists: list[float] = []
    for fref in forbidden_refs:
        if isinstance(fref, dict):
            tch = str(fref.get("chain") or "A")
            num = fref.get("number") if fref.get("number") is not None else fref.get("residue_number")
            expected = str(fref.get("expected_residue") or "").upper()
        else:
            tch, num, expected = "A", fref, ""
        obs_cid = target_map.get(tch)
        if not obs_cid or obs_cid not in chains:
            continue
        ref_list = ref_chains.get(tch) or []
        obs_list = chains[obs_cid]
        match_res = None
        # First map via ordinal index from reference target_prep structure (immune to AF3/Protenix 1..N renumbering)
        if len(ref_list) == len(obs_list):
            idx_m = next((i for i, r in enumerate(ref_list) if r["auth_seq_id"] == num), None)
            if idx_m is not None:
                cand = obs_list[idx_m]
                if not expected or cand["comp_id"].upper() == expected:
                    match_res = cand
        if match_res is None:
            cand = next((r for r in obs_list if r["auth_seq_id"] == num), None)
            if cand is not None and (not expected or cand["comp_id"].upper() == expected):
                match_res = cand
        if match_res is None or not match_res["heavy_coords"] or not binder_pts:
            continue
        dmin = min(math.dist(p, q) for p in binder_pts for q in match_res["heavy_coords"])
        if math.isfinite(dmin):
            forb_dists.append(dmin)

    return {
        "binder_chain": binder_chain,
        "binder_length": len(b_res),
        "binder_seq_sha256": sha256_bytes("".join(r["aa1"] for r in b_res).encode("utf-8")),
        "closure_bond_angstrom": bond_dist,
        "bond_in_amide_range": in_range,
        "oxt_absent": oxt_absent,
        "closure_integrity_ok": in_range and oxt_absent,
        "native_struct_conn_count": native_conn,
        "gx_annotated_struct_conn_count": gx_conn,
        "min_forbidden_clearance_angstrom": min(forb_dists) if forb_dists else None,
        "forbidden_evaluated": len(forb_dists),
        "forbidden_requested": len(forbidden_refs),
    }


# --------------------------------------------------------------------------- DB & Artifact helpers

def open_readonly_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def resolve_artifact_path(state_dir: Path, row: sqlite3.Row) -> Path:
    return state_dir / "artifacts" / row["namespace"] / row["rel_path"]


def verify_artifact_row(state_dir: Path, row: sqlite3.Row) -> tuple[bool, Path, str | None]:
    p = resolve_artifact_path(state_dir, row)
    if not p.is_file():
        return False, p, None
    obs_sha = sha256_file(p)
    return obs_sha == row["sha256"], p, obs_sha


def job_artifacts(conn: sqlite3.Connection, run_id: str, job_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT artifact_ref, kind, namespace, rel_path, bytes, sha256, published "
        "FROM artifacts WHERE run_id = ? AND job_id = ? ORDER BY rel_path",
        (run_id, job_id),
    ).fetchall()


def find_job_artifact(
    rows: list[sqlite3.Row],
    suffix: str,
) -> sqlite3.Row | None:
    norm_s = suffix.lstrip("/")
    for r in rows:
        rp = str(r["rel_path"] or "").lstrip("/")
        if rp == norm_s or rp == f"files/{norm_s}" or rp.endswith(f"/{norm_s}"):
            return r
    return None


def find_job_cifs(rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    out = []
    for r in rows:
        rp = str(r["rel_path"] or "")
        if rp.endswith(".cif") or rp.endswith(".mmcif"):
            out.append(r)
    return out


# --------------------------------------------------------------------------- Main audit sections

def audit_run(state_dir: Path, run_id: str) -> dict[str, Any]:
    db_path = state_dir / "gx.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"Missing gx.db at {db_path}")

    with closing(open_readonly_db(db_path)) as conn:
        run_row = conn.execute(
            "SELECT run_id, status, phase, revision, inputs_json, host_json, created_at, updated_at "
            "FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if run_row is None:
            raise ValueError(f"Run {run_id} not found in {db_path}")

        goal_rows = conn.execute(
            "SELECT goal_version, status, stop_decision_ref FROM v6_goals WHERE run_id = ? ORDER BY goal_version",
            (run_id,),
        ).fetchall()
        goal_status = goal_rows[-1]["status"] if goal_rows else "UNKNOWN"
        goal_version = int(goal_rows[-1]["goal_version"]) if goal_rows else 0

        jobs = conn.execute(
            "SELECT job_id, capability_id, capability_version, env_id, status, scheduler_kind, "
            "resources_json, measured_json, outcome_json, input_manifest_ref, exit_code, "
            "created_at, submitted_at, finished_at "
            "FROM jobs WHERE run_id = ? ORDER BY rowid",
            (run_id,),
        ).fetchall()

        cap_status_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        jobs_by_cap: dict[str, list[sqlite3.Row]] = defaultdict(list)
        jobs_by_id: dict[str, sqlite3.Row] = {}
        for j in jobs:
            cap_status_counts[j["capability_id"]][j["status"]] += 1
            jobs_by_cap[j["capability_id"]].append(j)
            jobs_by_id[j["job_id"]] = j

        manifests_by_job: dict[str, dict[str, Any]] = {}
        for row in conn.execute(
            "SELECT m.job_id, m.admission_json, m.completion_json "
            "FROM p0_execution_manifests m JOIN jobs j ON j.job_id = m.job_id WHERE j.run_id = ?",
            (run_id,),
        ).fetchall():
            manifests_by_job[row["job_id"]] = {
                "admission": safe_json(row["admission_json"], {}),
                "completion": safe_json(row["completion_json"], {}),
            }

        # ------------------------------------------------------------------
        # CHECK A: Social (WeChat + XHS), GitHub, and Literature receipts
        # ------------------------------------------------------------------
        social_jobs_rec = []
        wechat_seen = False
        xhs_seen = False
        social_sha_ok = True
        for cap_name in ("social-workflow-search", "social-source-intake"):
            for j in jobs_by_cap.get(cap_name, []):
                arts = job_artifacts(conn, run_id, j["job_id"])
                entry: dict[str, Any] = {
                    "job_id": j["job_id"],
                    "capability_id": cap_name,
                    "status": j["status"],
                    "providers": {},
                }
                if cap_name == "social-workflow-search":
                    lead_art = find_job_artifact(arts, "workflow-leads.json")
                    if lead_art is None:
                        social_sha_ok = False
                        entry["artifact_ok"] = False
                    else:
                        ok, p, obs_sha = verify_artifact_row(state_dir, lead_art)
                        entry["artifact_ref"] = lead_art["artifact_ref"]
                        entry["artifact_ok"] = ok
                        entry["sha256"] = obs_sha
                        if not ok:
                            social_sha_ok = False
                        else:
                            doc = safe_json(p.read_text(encoding="utf-8", errors="replace"), {})
                            entry["schema"] = doc.get("schema")
                            entry["blocking"] = bool(doc.get("blocking"))
                            entry["fallback_active"] = bool(doc.get("fallback_active"))
                            for src in doc.get("sources") or []:
                                pid = str(src.get("provider_id") or "")
                                entry["providers"][pid] = {
                                    "status": src.get("status"),
                                    "fail_closed": bool(src.get("fail_closed")),
                                    "result_count": len(src.get("results") or []),
                                    "raw_sha256": src.get("raw_sha256"),
                                }
                                if pid == "wechat_sogou":
                                    wechat_seen = True
                                if pid == "xhs_local_1954":
                                    xhs_seen = True
                else:
                    all_ok = True
                    for a in arts:
                        ok, _, _ = verify_artifact_row(state_dir, a)
                        if not ok:
                            all_ok = False
                            social_sha_ok = False
                    entry["artifact_ok"] = all_ok
                    entry["artifact_count"] = len(arts)
                social_jobs_rec.append(entry)

        github_jobs_rec = []
        github_sha_ok = True
        for cap_name in ("github-source-readonly", "zenodo-source-readonly"):
            for j in jobs_by_cap.get(cap_name, []):
                arts = job_artifacts(conn, run_id, j["job_id"])
                entry = {
                    "job_id": j["job_id"],
                    "capability_id": cap_name,
                    "status": j["status"],
                }
                snap_name = "github-snapshot.json" if cap_name == "github-source-readonly" else "zenodo-snapshot.json"
                snap_art = find_job_artifact(arts, snap_name)
                acq_art = find_job_artifact(arts, "acquisition.json")
                snap_ok = acq_ok = False
                if snap_art is not None:
                    snap_ok, p, obs_sha = verify_artifact_row(state_dir, snap_art)
                    entry["snapshot_artifact_ref"] = snap_art["artifact_ref"]
                    entry["snapshot_sha256"] = obs_sha
                    if snap_ok:
                        doc = safe_json(p.read_text(encoding="utf-8", errors="replace"), {})
                        entry["schema"] = doc.get("schema")
                        entry["repo"] = (doc.get("repository") or {}).get("repo") or doc.get("repo")
                        entry["resolved_commit_sha"] = doc.get("resolved_commit_sha")
                        entry["paths_count"] = len(doc.get("paths") or [])
                        entry["issues_count"] = len(doc.get("issues") or [])
                        entry["prs_count"] = len(doc.get("pull_requests") or [])
                if acq_art is not None:
                    acq_ok, p2, obs_sha2 = verify_artifact_row(state_dir, acq_art)
                    entry["acquisition_artifact_ref"] = acq_art["artifact_ref"]
                    entry["acquisition_sha256"] = obs_sha2
                    if acq_ok:
                        adoc = safe_json(p2.read_text(encoding="utf-8", errors="replace"), {})
                        entry["http_calls_count"] = len(adoc.get("calls") or [])
                entry["artifacts_ok"] = snap_ok and acq_ok
                if not entry["artifacts_ok"]:
                    github_sha_ok = False
                github_jobs_rec.append(entry)

        lit_caps = (
            "literature-query", "literature-original",
            "scholarly-search", "scholarly-fetch",
            "arxiv-search", "arxiv-fetch",
        )
        lit_jobs_rec = []
        lit_sha_ok = True
        for cap_name in lit_caps:
            for j in jobs_by_cap.get(cap_name, []):
                arts = job_artifacts(conn, run_id, j["job_id"])
                pub_arts = [a for a in arts if a["kind"] not in ("job_stdout", "job_stderr")]
                all_ok = bool(pub_arts)
                for a in pub_arts:
                    ok, _, _ = verify_artifact_row(state_dir, a)
                    if not ok:
                        all_ok = False
                        lit_sha_ok = False
                lit_jobs_rec.append({
                    "job_id": j["job_id"],
                    "capability_id": cap_name,
                    "status": j["status"],
                    "artifact_count": len(pub_arts),
                    "artifacts_ok": all_ok,
                })

        lit_searches_count = int(conn.execute(
            "SELECT COUNT(*) FROM literature_searches WHERE run_id = ?", (run_id,)
        ).fetchone()[0])
        sources_count = int(conn.execute(
            "SELECT COUNT(*) FROM sources WHERE source_id IN "
            "(SELECT DISTINCT s.source_id FROM sources s JOIN artifacts a ON a.artifact_ref = s.blob_artifact_ref WHERE a.run_id = ?)",
            (run_id,),
        ).fetchone()[0])
        source_reads_count = int(conn.execute(
            "SELECT COUNT(*) FROM source_reads WHERE task_id IN (SELECT task_id FROM tasks WHERE run_id = ?)",
            (run_id,),
        ).fetchone()[0])
        evidence_count = int(conn.execute(
            "SELECT COUNT(*) FROM evidence WHERE run_id = ?", (run_id,)
        ).fetchone()[0])

        social_succeeded = sum(1 for r in social_jobs_rec if r["status"] == "SUCCEEDED")
        github_succeeded = sum(
            1 for r in github_jobs_rec
            if r["capability_id"] == "github-source-readonly" and r["status"] == "SUCCEEDED"
        )
        lit_query_succeeded = sum(
            1 for r in lit_jobs_rec
            if r["capability_id"] in ("literature-query", "scholarly-search", "arxiv-search") and r["status"] == "SUCCEEDED"
        )
        lit_orig_succeeded = sum(
            1 for r in lit_jobs_rec
            if r["capability_id"] in ("literature-original", "scholarly-fetch", "arxiv-fetch") and r["status"] == "SUCCEEDED"
        )

        check_a_pass = (
            social_succeeded >= 1
            and wechat_seen
            and xhs_seen
            and social_sha_ok
            and github_succeeded >= 1
            and github_sha_ok
            and lit_query_succeeded >= 1
            and lit_orig_succeeded >= 1
            and lit_sha_ok
        )
        check_a = {
            "passed": check_a_pass,
            "social_jobs_succeeded": social_succeeded,
            "wechat_receipt_present": wechat_seen,
            "xhs_receipt_present": xhs_seen,
            "social_artifacts_sha256_ok": social_sha_ok,
            "github_jobs_succeeded": github_succeeded,
            "github_artifacts_sha256_ok": github_sha_ok,
            "literature_query_jobs_succeeded": lit_query_succeeded,
            "literature_original_jobs_succeeded": lit_orig_succeeded,
            "literature_artifacts_sha256_ok": lit_sha_ok,
            "db_literature_searches": lit_searches_count,
            "db_sources": sources_count,
            "db_source_reads": source_reads_count,
            "db_evidence": evidence_count,
            "social_jobs": social_jobs_rec,
            "github_jobs": github_jobs_rec,
            "literature_jobs": lit_jobs_rec,
        }

        # ------------------------------------------------------------------
        # CHECK B: Dual-pool (kimi + oauth) turn signatures VERIFIED
        # ------------------------------------------------------------------
        host_doc = safe_json(run_row["host_json"], {})
        selection = host_doc.get("policy_selection") if isinstance(host_doc, dict) else None
        root_rows = conn.execute(
            "SELECT * FROM p0_roots WHERE run_id = ? ORDER BY rowid", (run_id,)
        ).fetchall()
        turns_by_pool: dict[str, dict[str, int]] = defaultdict(
            lambda: {"total": 0, "verified": 0, "scripted": 0, "unverified": 0}
        )
        turns_by_provider: dict[str, int] = Counter()
        turn_records: list[dict[str, Any]] = []
        unverified_turns: list[dict[str, Any]] = []
        for rrow in root_rows:
            tlist = research_routes._turns(conn, run_id, state_dir, rrow, selection=selection)
            for t in tlist:
                pid = str(t.get("pool_id") or ("kimi" if t.get("provider") == "kimi" else "oauth"))
                ver = str(t.get("verification") or "")
                cls = str(t.get("classification") or "")
                turns_by_pool[pid]["total"] += 1
                is_ver = cls == "NATIVE_MODEL" and ver.startswith("VERIFIED")
                if is_ver:
                    turns_by_pool[pid]["verified"] += 1
                elif cls == "SCRIPTED":
                    turns_by_pool[pid]["scripted"] += 1
                else:
                    turns_by_pool[pid]["unverified"] += 1
                    unverified_turns.append({
                        "pool_id": pid,
                        "provider": t.get("provider"),
                        "model": t.get("model"),
                        "thread_id": t.get("thread_id"),
                        "turn_id": t.get("turn_id"),
                        "classification": cls,
                        "verification": ver,
                        "terminal_status": t.get("terminal_status"),
                    })
                turns_by_provider[str(t.get("provider") or "unknown")] += 1
                turn_records.append({
                    "pool_id": pid,
                    "provider": t.get("provider"),
                    "model": t.get("model"),
                    "seat_category": t.get("seat_category"),
                    "thread_id": t.get("thread_id"),
                    "turn_id": t.get("turn_id"),
                    "classification": cls,
                    "verification": ver,
                    "terminal_status": t.get("terminal_status"),
                })

        kimi_stats = dict(turns_by_pool.get("kimi", {"total": 0, "verified": 0, "scripted": 0, "unverified": 0}))
        oauth_stats = dict(turns_by_pool.get("oauth", {"total": 0, "verified": 0, "scripted": 0, "unverified": 0}))
        total_turns = sum(v["total"] for v in turns_by_pool.values())
        total_verified = sum(v["verified"] for v in turns_by_pool.values())
        total_scripted = sum(v["scripted"] for v in turns_by_pool.values())
        total_unverified = sum(v["unverified"] for v in turns_by_pool.values())

        check_b_pass = (
            kimi_stats["total"] >= 1
            and oauth_stats["total"] >= 1
            and total_turns == total_verified
            and total_scripted == 0
            and total_unverified == 0
        )
        check_b = {
            "passed": check_b_pass,
            "roots_count": len(root_rows),
            "total_turns": total_turns,
            "total_verified": total_verified,
            "total_scripted": total_scripted,
            "total_unverified": total_unverified,
            "by_pool": {k: dict(v) for k, v in sorted(turns_by_pool.items())},
            "by_provider": dict(sorted(turns_by_provider.items())),
            "unverified_turns": unverified_turns,
            "turns": turn_records,
        }

        # ------------------------------------------------------------------
        # Reference 6EQE target structure & target-spec.json
        # ------------------------------------------------------------------
        ref_chains: dict[str, list[dict[str, Any]]] = {}
        ref_target_chains: list[str] = ["A"]
        forbidden_refs: list[dict[str, Any]] = []
        forbidden_threshold_angstrom: float = 5.0
        target_prep_records = []

        for j in jobs_by_cap.get("macrocycle-target-prep", []):
            if j["status"] != "SUCCEEDED":
                continue
            arts = job_artifacts(conn, run_id, j["job_id"])
            ts_art = find_job_artifact(arts, "target-spec.json")
            cif_art = find_job_artifact(arts, "prepared-target.cif")
            rec: dict[str, Any] = {"job_id": j["job_id"], "status": j["status"]}
            if ts_art is not None:
                ok_ts, p_ts, sha_ts = verify_artifact_row(state_dir, ts_art)
                rec["target_spec_ok"] = ok_ts
                rec["target_spec_sha256"] = sha_ts
                if ok_ts:
                    ts_doc = safe_json(p_ts.read_text(encoding="utf-8", errors="replace"), {})
                    rec["target_id"] = ts_doc.get("target_id")
                    t_chs = ts_doc.get("target_chains") or ["A"]
                    f_refs = ts_doc.get("forbidden_residues") or []
                    ec = ts_doc.get("evaluation_criteria") or {}
                    f_thr = (
                        ((ec.get("dimensions") or {}).get("geometry") or {}).get("forbidden_clearance_angstrom")
                        or ts_doc.get("forbidden_clearance_angstrom")
                        or 5.0
                    )
                    rec["target_chains"] = t_chs
                    rec["forbidden_count"] = len(f_refs)
                    rec["forbidden_clearance_threshold_angstrom"] = float(f_thr)
                    # Prefer the target_prep that defines 6EQE / IsPETase (largest forbidden or matching 6EQE)
                    if (
                        not forbidden_refs
                        or "6eqe" in str(ts_doc.get("target_id") or "").lower()
                        or len(f_refs) > len(forbidden_refs)
                    ):
                        ref_target_chains = list(t_chs)
                        forbidden_refs = list(f_refs)
                        forbidden_threshold_angstrom = float(f_thr)
            if cif_art is not None:
                ok_c, p_c, sha_c = verify_artifact_row(state_dir, cif_art)
                rec["prepared_cif_ok"] = ok_c
                rec["prepared_cif_sha256"] = sha_c
                if ok_c:
                    chs, _ = parse_mmcif_chains(p_c)
                    rec["chain_lengths"] = {k: len(v) for k, v in chs.items()}
                    if not ref_chains or "6eqe" in str(rec.get("target_id") or "").lower():
                        ref_chains = chs
            target_prep_records.append(rec)

        ref_chain_summary = {
            ch: {
                "length": len(ref_chains.get(ch, [])),
                "seq_sha256": sha256_bytes("".join(r["aa1"] for r in ref_chains.get(ch, [])).encode("utf-8")),
            }
            for ch in ref_target_chains
            if ch in ref_chains
        }

        # ------------------------------------------------------------------
        # CHECK C: RFD4 + control generation H800 jobs, CIF integrity, 0 mutations
        # ------------------------------------------------------------------
        gen_caps = (
            "rfd4-macrocycle-design",
            "rfpeptides-macrocycle-design",
            "macrocycle-boltzgen-generate",
            "rosetta-macrocycle-bridge",
        )
        gen_records = []
        rfd4_succeeded = 0
        control_gen_succeeded = 0
        total_gen_cifs_checked = 0
        total_gen_cif_sha_failures = 0
        total_gen_receptor_mutations = 0
        gen_cohort_sha_ok = True
        unique_mol_keys: set[str] = set()
        unique_mol_keys_by_route: dict[str, set[str]] = defaultdict(set)
        distinct_conformer_shas: set[str] = set()
        distinct_conformer_shas_by_route: dict[str, set[str]] = defaultdict(set)
        cohort_7d = {
            "expected": 0,
            "present": 0,
            "matched": 0,
            "missing": 0,
            "mismatched": 0,
            "unexpected": 0,
            "duplicate": 0,
        }
        seen_mol_key_occurrences: Counter[str] = Counter()

        for cap_name in gen_caps:
            for j in jobs_by_cap.get(cap_name, []):
                arts = job_artifacts(conn, run_id, j["job_id"])
                res_cfg = safe_json(j["resources_json"], {})
                measured = safe_json(j["measured_json"], {})
                gpu_info = res_cfg.get("gpu") if isinstance(res_cfg, dict) else None
                rec = {
                    "job_id": j["job_id"],
                    "capability_id": cap_name,
                    "capability_version": j["capability_version"],
                    "status": j["status"],
                    "has_gpu_declaration": bool(gpu_info),
                    "gpu_peak_delta_mib": measured.get("peak_delta_mib") or measured.get("own_peak_mib"),
                    "wall_seconds": measured.get("wall_seconds") or measured.get("duration_s"),
                    "cif_checks": [],
                }
                if j["status"] == "SUCCEEDED":
                    if cap_name == "rfd4-macrocycle-design":
                        rfd4_succeeded += 1
                    elif cap_name in ("rfpeptides-macrocycle-design", "macrocycle-boltzgen-generate"):
                        control_gen_succeeded += 1

                cohort_art = find_job_artifact(arts, "candidate-cohort.json")
                cohort_doc = None
                expected_cifs_for_job: set[str] = set()
                if cohort_art is not None:
                    ok_ch, p_ch, sha_ch = verify_artifact_row(state_dir, cohort_art)
                    rec["cohort_ok"] = ok_ch
                    rec["cohort_sha256"] = sha_ch
                    if not ok_ch:
                        gen_cohort_sha_ok = False
                    else:
                        cohort_doc = safe_json(p_ch.read_text(encoding="utf-8", errors="replace"), {})
                        rec["denominators"] = cohort_doc.get("denominators")
                        rec["receptor_immutability_declared"] = cohort_doc.get("receptor_immutability")
                        for cand in cohort_doc.get("candidates") or []:
                            if not isinstance(cand, dict):
                                continue
                            ckey = str(cand.get("canonical_entity_key") or "").strip()
                            if not ckey:
                                seq_c = str(cand.get("sequence") or cand.get("binder_sequence") or "")
                                chem_c = str((cand.get("closure") or {}).get("chemistry") or "head_to_tail_amide")
                                ckey = canonical_molecular_key(seq_c, chem_c)
                            if ckey:
                                ckey_hash = sha256_bytes(ckey.encode("utf-8"))
                                seen_mol_key_occurrences[ckey_hash] += 1
                                if seen_mol_key_occurrences[ckey_hash] > 1:
                                    cohort_7d["duplicate"] += 1
                                unique_mol_keys.add(ckey_hash)
                                unique_mol_keys_by_route[cap_name].add(ckey_hash)
                            spath = str(cand.get("structure_rel_path") or cand.get("structure_path") or "").lstrip("/")
                            if spath:
                                expected_cifs_for_job.add(spath.removeprefix("files/"))
                                cohort_7d["expected"] += 1
                else:
                    rec["cohort_ok"] = False
                    if j["status"] == "SUCCEEDED":
                        gen_cohort_sha_ok = False

                cif_arts = find_job_cifs(arts)
                rec["cif_count"] = len(cif_arts)
                present_cifs_for_job: set[str] = set()
                for cart in cif_arts:
                    total_gen_cifs_checked += 1
                    ok_c, p_c, obs_sha = verify_artifact_row(state_dir, cart)
                    rel_norm = str(cart["rel_path"] or "").lstrip("/").removeprefix("files/")
                    present_cifs_for_job.add(rel_norm)
                    cohort_7d["present"] += 1
                    if not ok_c:
                        total_gen_cif_sha_failures += 1
                        cohort_7d["mismatched"] += 1
                    else:
                        if obs_sha:
                            distinct_conformer_shas.add(obs_sha)
                            distinct_conformer_shas_by_route[cap_name].add(obs_sha)
                        if expected_cifs_for_job:
                            if rel_norm in expected_cifs_for_job or any(rel_norm.endswith(e) for e in expected_cifs_for_job):
                                cohort_7d["matched"] += 1
                            elif rel_norm not in ("top-candidate.cif", "passing-candidate.cif"):
                                cohort_7d["unexpected"] += 1
                        else:
                            cohort_7d["matched"] += 1
                    ccheck: dict[str, Any] = {
                        "rel_path": cart["rel_path"],
                        "artifact_ref": cart["artifact_ref"],
                        "sha256_ok": ok_c,
                        "sha256": obs_sha,
                        "bytes": cart["bytes"],
                    }
                    if ok_c and ref_chains:
                        chs, conns = parse_mmcif_chains(p_c)
                        tmap, bch = match_target_and_binder_chains(chs, ref_chains, ref_target_chains)
                        mut_by_chain = {}
                        job_mut = 0
                        for tch in ref_target_chains:
                            if tch in ref_chains and tch in tmap:
                                cmp_r = compare_receptor_sequence(ref_chains[tch], chs[tmap[tch]])
                                mut_by_chain[tch] = cmp_r
                                job_mut += cmp_r["mutations"]
                            elif tch in ref_chains:
                                mut_by_chain[tch] = {"zero_mutations": False, "mutations": len(ref_chains[tch])}
                                job_mut += len(ref_chains[tch])
                        total_gen_receptor_mutations += job_mut
                        geo = recompute_closure_and_clearance(chs, conns, tmap, ref_chains, bch, forbidden_refs)
                        if bch and bch in chs:
                            bseq = "".join(r["aa1"] for r in chs[bch])
                            ckey_cif = canonical_molecular_key(bseq)
                            if ckey_cif:
                                chash = sha256_bytes(ckey_cif.encode("utf-8"))
                                unique_mol_keys.add(chash)
                                unique_mol_keys_by_route[cap_name].add(chash)
                        ccheck["receptor_check"] = mut_by_chain
                        ccheck["zero_receptor_mutations"] = job_mut == 0
                        ccheck["binder_length"] = geo["binder_length"]
                        ccheck["closure_bond_angstrom"] = geo["closure_bond_angstrom"]
                        ccheck["min_forbidden_clearance_angstrom"] = geo["min_forbidden_clearance_angstrom"]
                    rec["cif_checks"].append(ccheck)
                for exp_rel in expected_cifs_for_job:
                    if not any(pr == exp_rel or pr.endswith(exp_rel) for pr in present_cifs_for_job):
                        cohort_7d["missing"] += 1
                gen_records.append(rec)

        # Also audit mpnn-sequence-design receptor immutability
        mpnn_records = []
        mpnn_receptor_mutations = 0
        for j in jobs_by_cap.get("mpnn-sequence-design", []):
            arts = job_artifacts(conn, run_id, j["job_id"])
            cohort_art = find_job_artifact(arts, "candidate-cohort.json")
            rec = {
                "job_id": j["job_id"],
                "capability_version": j["capability_version"],
                "status": j["status"],
            }
            if cohort_art is not None:
                ok_ch, p_ch, sha_ch = verify_artifact_row(state_dir, cohort_art)
                rec["cohort_ok"] = ok_ch
                rec["cohort_sha256"] = sha_ch
                if ok_ch:
                    doc = safe_json(p_ch.read_text(encoding="utf-8", errors="replace"), {})
                    den = doc.get("denominators") or {}
                    rmut = den.get("receptor_mutations")
                    rec["denominators"] = den
                    if isinstance(rmut, int) and rmut > 0:
                        mpnn_receptor_mutations += rmut
            mpnn_records.append(rec)

        check_c_pass = (
            bool(ref_chains)
            and rfd4_succeeded >= 1
            and control_gen_succeeded >= 1
            and total_gen_cifs_checked >= 2
            and total_gen_cif_sha_failures == 0
            and gen_cohort_sha_ok
            and total_gen_receptor_mutations == 0
            and mpnn_receptor_mutations == 0
        )
        check_c = {
            "passed": check_c_pass,
            "reference_target_chains": ref_chain_summary,
            "target_prep_jobs": target_prep_records,
            "rfd4_succeeded_jobs": rfd4_succeeded,
            "control_generation_succeeded_jobs": control_gen_succeeded,
            "total_generation_cifs_checked": total_gen_cifs_checked,
            "generation_cif_sha_failures": total_gen_cif_sha_failures,
            "generation_cohort_sha_ok": gen_cohort_sha_ok,
            "total_receptor_mutations_in_cifs": total_gen_receptor_mutations,
            "mpnn_receptor_mutations": mpnn_receptor_mutations,
            "unique_molecular_keys_count": len(unique_mol_keys),
            "unique_molecular_keys_by_route": {k: len(v) for k, v in sorted(unique_mol_keys_by_route.items())},
            "distinct_conformer_sha256_count": len(distinct_conformer_shas),
            "distinct_conformer_sha256_by_route": {k: len(v) for k, v in sorted(distinct_conformer_shas_by_route.items())},
            "cohort_7d_ledger": cohort_7d,
            "generation_jobs": gen_records,
            "mpnn_jobs": mpnn_records,
        }

        # ------------------------------------------------------------------
        # CHECK D: Single af3-msa-template-search@1 shared by downstream refolds
        # ------------------------------------------------------------------
        msa_jobs = jobs_by_cap.get("af3-msa-template-search", [])
        msa_succeeded = [j for j in msa_jobs if j["status"] == "SUCCEEDED"]
        msa_art_refs: set[str] = set()
        msa_art_shas: set[str] = set()
        msa_details = []
        msa_sha_ok = True
        for j in msa_jobs:
            arts = job_artifacts(conn, run_id, j["job_id"])
            measured = safe_json(j["measured_json"], {})
            detail: dict[str, Any] = {
                "job_id": j["job_id"],
                "version": j["capability_version"],
                "status": j["status"],
                "own_peak_mib": measured.get("own_peak_mib"),
                "wall_seconds": measured.get("wall_seconds") or measured.get("duration_s"),
                "artifacts": {},
            }
            for a in arts:
                if a["kind"] in ("job_stdout", "job_stderr"):
                    continue
                ok_a, p_a, sha_a = verify_artifact_row(state_dir, a)
                if not ok_a:
                    msa_sha_ok = False
                msa_art_refs.add(a["artifact_ref"])
                if sha_a:
                    msa_art_shas.add(sha_a)
                detail["artifacts"][a["rel_path"]] = {
                    "artifact_ref": a["artifact_ref"],
                    "sha256_ok": ok_a,
                    "sha256": sha_a,
                    "bytes": a["bytes"],
                }
                if ok_a and str(a["rel_path"]).endswith("search.json"):
                    sdoc = safe_json(p_a.read_text(encoding="utf-8", errors="replace"), {})
                    detail["search_summary"] = {
                        "unpaired_msa_depth": sdoc.get("unpaired_msa_depth"),
                        "paired_msa_depth": sdoc.get("paired_msa_depth"),
                        "template_count": sdoc.get("template_count") or len(sdoc.get("templates") or []),
                        "unpaired_msa_sha256": sdoc.get("unpaired_msa_sha256"),
                    }
            msa_details.append(detail)

        # Trace downstream consumers of the single MSA search
        msa_consumer_caps = (
            "protenix-macrocycle-cofold-eval",
            "af3-macrocycle-cofold-eval",
            "protenix-v2-fold-msa",
            "af3-fold",
        )
        msa_consumers = []
        shared_consumer_count = 0
        shared_by_engine: dict[str, int] = Counter()
        for cap_name in msa_consumer_caps:
            for j in jobs_by_cap.get(cap_name, []):
                if j["status"] != "SUCCEEDED":
                    continue
                arts = job_artifacts(conn, run_id, j["job_id"])
                man = manifests_by_job.get(j["job_id"], {})
                adm = man.get("admission") or {}
                in_refs = set()
                in_shas = set()
                for inp in adm.get("inputs") or []:
                    if isinstance(inp, dict):
                        if inp.get("artifact_ref"):
                            in_refs.add(str(inp["artifact_ref"]))
                        if inp.get("sha256"):
                            in_shas.add(str(inp["sha256"]))
                cohort_art = find_job_artifact(arts, "candidate-cohort.json")
                msa_reuse = {}
                if cohort_art is not None:
                    ok_c, p_c, _ = verify_artifact_row(state_dir, cohort_art)
                    if ok_c:
                        cdoc = safe_json(p_c.read_text(encoding="utf-8", errors="replace"), {})
                        msa_reuse = cdoc.get("msa_reuse") or {}
                matched_refs = sorted(msa_art_refs & in_refs)
                matched_shas = sorted(msa_art_shas & in_shas)
                used_shared = bool(matched_refs or matched_shas) and bool(msa_reuse.get("used", True))
                peptide_msa = msa_reuse.get("peptide_msa")
                if used_shared:
                    shared_consumer_count += 1
                    shared_by_engine[cap_name] += 1
                msa_consumers.append({
                    "job_id": j["job_id"],
                    "capability_id": cap_name,
                    "used_shared_msa": used_shared,
                    "matched_msa_artifact_refs": matched_refs,
                    "matched_msa_sha256s": matched_shas,
                    "msa_reuse": msa_reuse,
                    "peptide_msa_empty": peptide_msa in (None, "empty"),
                })

        check_d_pass = (
            len(msa_jobs) == 1
            and len(msa_succeeded) == 1
            and msa_sha_ok
            and shared_consumer_count >= 2
            and shared_by_engine.get("protenix-macrocycle-cofold-eval", 0) >= 1
            and shared_by_engine.get("af3-macrocycle-cofold-eval", 0) >= 1
            and all(c["peptide_msa_empty"] for c in msa_consumers if c["used_shared_msa"])
        )
        check_d = {
            "passed": check_d_pass,
            "af3_msa_total_jobs": len(msa_jobs),
            "af3_msa_succeeded_jobs": len(msa_succeeded),
            "msa_artifacts_sha256_ok": msa_sha_ok,
            "shared_consumer_jobs_count": shared_consumer_count,
            "shared_consumers_by_capability": dict(sorted(shared_by_engine.items())),
            "msa_jobs": msa_details,
            "downstream_consumers": msa_consumers,
        }

        # ------------------------------------------------------------------
        # CHECK E: Stage-1 + Boltz-2 / Protenix / AF3 orthogonal refolding,
        #          closure integrity, forbidden clearance, and Chinese recipe catalog
        # ------------------------------------------------------------------
        stage1_records = []
        stage1_passed_jobs = 0
        stage1_recomp_ok = True
        for j in jobs_by_cap.get("macrocycle-stage1-filter", []):
            arts = job_artifacts(conn, run_id, j["job_id"])
            qc_art = find_job_artifact(arts, "stage1-qc.json")
            cohort_art = find_job_artifact(arts, "candidate-cohort.json")
            pass_cif_art = find_job_artifact(arts, "passing-candidate.cif")
            rec: dict[str, Any] = {
                "job_id": j["job_id"],
                "version": j["capability_version"],
                "status": j["status"],
            }
            if qc_art is not None:
                ok_q, p_q, sha_q = verify_artifact_row(state_dir, qc_art)
                rec["qc_ok"] = ok_q
                rec["qc_sha256"] = sha_q
                if ok_q:
                    qdoc = safe_json(p_q.read_text(encoding="utf-8", errors="replace"), {})
                    rec["passed"] = bool(qdoc.get("passed"))
                    rec["overall_verdict"] = qdoc.get("overall_verdict")
                    rec["reported_raw_measurements"] = qdoc.get("raw_measurements")
                    rec["binder_chain"] = qdoc.get("binder_chain")
                    if rec["passed"]:
                        stage1_passed_jobs += 1
            if cohort_art is not None:
                ok_ch, _, sha_ch = verify_artifact_row(state_dir, cohort_art)
                rec["cohort_ok"] = ok_ch
                rec["cohort_sha256"] = sha_ch
                if not ok_ch:
                    stage1_recomp_ok = False
            if pass_cif_art is not None:
                ok_c, p_c, sha_c = verify_artifact_row(state_dir, pass_cif_art)
                rec["passing_cif_ok"] = ok_c
                rec["passing_cif_sha256"] = sha_c
                if ok_c and ref_chains:
                    chs, conns = parse_mmcif_chains(p_c)
                    tmap, bch = match_target_and_binder_chains(
                        chs, ref_chains, ref_target_chains, preferred_binder=rec.get("binder_chain")
                    )
                    geo = recompute_closure_and_clearance(chs, conns, tmap, ref_chains, bch, forbidden_refs)
                    rec["recomputed_geometry"] = geo
                    rep_m = rec.get("reported_raw_measurements") or {}
                    rb = finite_float(rep_m.get("closure_bond_length_angstrom"))
                    rf = finite_float(rep_m.get("min_forbidden_clearance_angstrom"))
                    bond_agree = (
                        rb is None or geo["closure_bond_angstrom"] is None
                        or abs(rb - geo["closure_bond_angstrom"]) <= RECOMPUTATION_TOL_ANGSTROM
                    )
                    forb_agree = (
                        rf is None or geo["min_forbidden_clearance_angstrom"] is None
                        or abs(rf - geo["min_forbidden_clearance_angstrom"]) <= RECOMPUTATION_TOL_ANGSTROM
                    )
                    rec["recomputation_agreement"] = {"bond_ok": bond_agree, "forbidden_ok": forb_agree}
                    if not (bond_agree and forb_agree):
                        stage1_recomp_ok = False
                elif not ok_c:
                    stage1_recomp_ok = False
            stage1_records.append(rec)

        # Orthogonal refolding engines: Boltz-2, Protenix, AF3
        refold_engines = {
            "boltz2": "macrocycle-boltz2-cofold-eval",
            "protenix": "protenix-macrocycle-cofold-eval",
            "af3": "af3-macrocycle-cofold-eval",
        }
        refold_by_engine: dict[str, list[dict[str, Any]]] = {}
        refold_summary: dict[str, dict[str, Any]] = {}
        all_refold_recomp_ok = True
        all_refold_zero_mut = True

        for eng_key, cap_name in refold_engines.items():
            eng_recs = []
            succ_cnt = 0
            closed_cnt = 0
            clearance_ok_cnt = 0
            promotable_cnt = 0
            terms_ok_cnt = 0
            for j in jobs_by_cap.get(cap_name, []):
                arts = job_artifacts(conn, run_id, j["job_id"])
                cohort_art = find_job_artifact(arts, "candidate-cohort.json")
                metrics_art = find_job_artifact(arts, "interface-metrics.json")
                cif_art = find_job_artifact(arts, "refolded-complex.cif")
                terms_art = find_job_artifact(arts, "TERMS_OF_USE.md")
                rec: dict[str, Any] = {
                    "job_id": j["job_id"],
                    "capability_id": cap_name,
                    "version": j["capability_version"],
                    "status": j["status"],
                }
                if j["status"] == "SUCCEEDED":
                    succ_cnt += 1
                if terms_art is not None:
                    ok_t, _, sha_t = verify_artifact_row(state_dir, terms_art)
                    rec["terms_of_use_ok"] = ok_t
                    rec["terms_of_use_sha256"] = sha_t
                    if ok_t:
                        terms_ok_cnt += 1
                if cohort_art is not None:
                    ok_ch, p_ch, sha_ch = verify_artifact_row(state_dir, cohort_art)
                    rec["cohort_ok"] = ok_ch
                    rec["cohort_sha256"] = sha_ch
                    if ok_ch:
                        cdoc = safe_json(p_ch.read_text(encoding="utf-8", errors="replace"), {})
                        cands = cdoc.get("candidates") or []
                        c0 = cands[0] if cands else {}
                        rec["denominators"] = cdoc.get("denominators")
                        rec["verdicts"] = c0.get("verdicts")
                        rec["reported_raw_measurements"] = c0.get("raw_measurements")
                        rec["reported_closure"] = c0.get("closure")
                        rec["canonical_entity_key_sha256"] = sha256_bytes(
                            str(c0.get("canonical_entity_key") or "").encode("utf-8")
                        )
                        if (c0.get("verdicts") or {}).get("overall_verdict") == "PROMOTABLE":
                            promotable_cnt += 1
                    else:
                        all_refold_recomp_ok = False
                if metrics_art is not None:
                    ok_m, _, sha_m = verify_artifact_row(state_dir, metrics_art)
                    rec["metrics_ok"] = ok_m
                    rec["metrics_sha256"] = sha_m
                    if not ok_m:
                        all_refold_recomp_ok = False
                if cif_art is not None:
                    ok_c, p_c, sha_c = verify_artifact_row(state_dir, cif_art)
                    rec["refolded_cif_ok"] = ok_c
                    rec["refolded_cif_sha256"] = sha_c
                    if ok_c and ref_chains:
                        chs, conns = parse_mmcif_chains(p_c)
                        tmap, bch = match_target_and_binder_chains(chs, ref_chains, ref_target_chains)
                        mut_by_chain = {}
                        job_mut = 0
                        for tch in ref_target_chains:
                            if tch in ref_chains and tch in tmap:
                                cmp_r = compare_receptor_sequence(ref_chains[tch], chs[tmap[tch]])
                                mut_by_chain[tch] = cmp_r
                                job_mut += cmp_r["mutations"]
                            elif tch in ref_chains:
                                mut_by_chain[tch] = {"zero_mutations": False, "mutations": len(ref_chains[tch])}
                                job_mut += len(ref_chains[tch])
                        if job_mut > 0:
                            all_refold_zero_mut = False
                        geo = recompute_closure_and_clearance(chs, conns, tmap, ref_chains, bch, forbidden_refs)
                        rec["receptor_check"] = mut_by_chain
                        rec["zero_receptor_mutations"] = job_mut == 0
                        rec["recomputed_geometry"] = geo
                        if geo["closure_integrity_ok"]:
                            closed_cnt += 1
                        if (
                            geo["min_forbidden_clearance_angstrom"] is not None
                            and geo["min_forbidden_clearance_angstrom"] >= forbidden_threshold_angstrom
                        ):
                            clearance_ok_cnt += 1
                        rep_m = rec.get("reported_raw_measurements") or {}
                        rb = finite_float(rep_m.get("closure_bond_length_angstrom"))
                        rf = finite_float(rep_m.get("min_forbidden_clearance_angstrom"))
                        bond_agree = (
                            rb is None or geo["closure_bond_angstrom"] is None
                            or abs(rb - geo["closure_bond_angstrom"]) <= RECOMPUTATION_TOL_ANGSTROM
                        )
                        forb_agree = (
                            rf is None or geo["min_forbidden_clearance_angstrom"] is None
                            or abs(rf - geo["min_forbidden_clearance_angstrom"]) <= RECOMPUTATION_TOL_ANGSTROM
                        )
                        rec["recomputation_agreement"] = {"bond_ok": bond_agree, "forbidden_ok": forb_agree}
                        if not (bond_agree and forb_agree):
                            all_refold_recomp_ok = False
                    elif not ok_c:
                        all_refold_recomp_ok = False
                eng_recs.append(rec)

            refold_by_engine[eng_key] = eng_recs
            refold_summary[eng_key] = {
                "capability_id": cap_name,
                "succeeded_jobs": succ_cnt,
                "recomputed_closed_jobs": closed_cnt,
                "recomputed_clearance_ok_jobs": clearance_ok_cnt,
                "promotable_jobs": promotable_cnt,
                **({"terms_of_use_ok_jobs": terms_ok_cnt} if eng_key == "af3" else {}),
            }

        # Check saved recipes & Chinese catalog discoverability
        saved_recipe_rows = conn.execute(
            "SELECT reference, digest, definition_json, source_run, sources_json "
            "FROM v6_saved_recipes WHERE source_run = ? ORDER BY reference",
            (run_id,),
        ).fetchall()
        inputs_wrapper = safe_json(run_row["inputs_json"], {})
        inputs_obj = inputs_wrapper.get("inputs") if isinstance(inputs_wrapper, dict) else {}
        brief = {
            "scope": "run",
            "harness_policy": inputs_obj.get("harness_policy"),
            "materials": [],
            "nodes": [],
            "catalog_discovery": {"question": "環肽設計與正交復折疊工作流"},
        }
        zh_queries = (
            ("simp_macrocycle", "环肽"),
            ("trad_macrocycle", "環肽"),
            ("simp_workflow", "工作流"),
            ("trad_workflow", "工作流"),
            ("simp_design", "环肽设计"),
            ("trad_design", "環肽設計"),
            ("simp_refold", "复折叠"),
            ("trad_refold", "復折疊"),
            ("rfd4", "RFD4"),
        )
        recipe_records = []
        all_recipes_digest_ok = True
        any_recipe_zh_searchable = False

        for rrow in saved_recipe_rows:
            ref = rrow["reference"]
            defn = safe_json(rrow["definition_json"], {})
            expected_dig = gx_ids.sha256_of_obj(defn) if defn else ""
            dig_ok = expected_dig == rrow["digest"]
            if not dig_ok:
                all_recipes_digest_ok = False

            # Exact reference lookup
            exact_ok = False
            exact_status = None
            try:
                exact_res = catalog_index.query(
                    conn, run_id, brief, {"kind": "recipe", "reference": ref}, inputs_obj
                )
                exact_ok = exact_res.get("reference") == ref
                exact_status = exact_res.get("status")
            except Exception:
                exact_ok = False

            # Chinese catalog queries (kind="recipe" and kind="all")
            query_hits: dict[str, dict[str, Any]] = {}
            simp_hit = False
            trad_hit = False
            for qlabel, qtext in zh_queries:
                r_recipe = catalog_index.query(
                    conn, run_id, brief, {"kind": "recipe", "query": qtext, "limit": 15}, inputs_obj
                )
                r_all = catalog_index.query(
                    conn, run_id, brief, {"kind": "all", "query": qtext, "limit": 15}, inputs_obj
                )
                rec_refs = [it.get("reference") for it in r_recipe.get("items") or []]
                all_refs = [it.get("reference") for it in r_all.get("items") or []]
                in_rec = ref in rec_refs
                in_all = ref in all_refs
                query_hits[qlabel] = {
                    "in_kind_recipe": in_rec,
                    "rank_kind_recipe": (rec_refs.index(ref) + 1) if in_rec else None,
                    "in_kind_all": in_all,
                    "rank_kind_all": (all_refs.index(ref) + 1) if in_all else None,
                }
                if in_rec and qlabel.startswith("simp_"):
                    simp_hit = True
                if in_rec and qlabel.startswith("trad_"):
                    trad_hit = True

            if exact_ok and simp_hit and trad_hit:
                any_recipe_zh_searchable = True

            recipe_records.append({
                "reference": ref,
                "digest": rrow["digest"],
                "digest_ok": dig_ok,
                "schema": defn.get("schema"),
                "steps_count": len(defn.get("steps") or []),
                "step_capabilities": sorted({s.get("capability") for s in defn.get("steps") or [] if s.get("capability")}),
                "exact_lookup_ok": exact_ok,
                "catalog_status": exact_status,
                "zh_simp_hit": simp_hit,
                "zh_trad_hit": trad_hit,
                "query_hits": query_hits,
            })

        three_engines_ok = (
            refold_summary["boltz2"]["succeeded_jobs"] >= 1
            and refold_summary["boltz2"]["recomputed_closed_jobs"] >= 1
            and refold_summary["boltz2"]["recomputed_clearance_ok_jobs"] >= 1
            and refold_summary["protenix"]["succeeded_jobs"] >= 1
            and refold_summary["protenix"]["recomputed_closed_jobs"] >= 1
            and refold_summary["protenix"]["recomputed_clearance_ok_jobs"] >= 1
            and refold_summary["af3"]["succeeded_jobs"] >= 1
            and refold_summary["af3"]["recomputed_closed_jobs"] >= 1
            and refold_summary["af3"]["recomputed_clearance_ok_jobs"] >= 1
            and refold_summary["af3"]["terms_of_use_ok_jobs"] >= 1
        )
        check_e_pass = (
            stage1_passed_jobs >= 1
            and stage1_recomp_ok
            and three_engines_ok
            and all_refold_recomp_ok
            and all_refold_zero_mut
            and len(saved_recipe_rows) >= 1
            and all_recipes_digest_ok
            and any_recipe_zh_searchable
        )
        check_e = {
            "passed": check_e_pass,
            "forbidden_clearance_threshold_angstrom": forbidden_threshold_angstrom,
            "stage1_total_jobs": len(stage1_records),
            "stage1_passed_jobs": stage1_passed_jobs,
            "stage1_recomputation_ok": stage1_recomp_ok,
            "orthogonal_refold_summary": refold_summary,
            "orthogonal_refold_recomputation_ok": all_refold_recomp_ok,
            "orthogonal_refold_zero_receptor_mutations": all_refold_zero_mut,
            "saved_recipes_count": len(saved_recipe_rows),
            "saved_recipes_digest_ok": all_recipes_digest_ok,
            "saved_recipes_zh_searchable": any_recipe_zh_searchable,
            "stage1_jobs": stage1_records,
            "orthogonal_refold_jobs": refold_by_engine,
            "saved_recipes": recipe_records,
        }

        # ------------------------------------------------------------------
        # WAVE 2.5 CONTROL-PLANE METRICS (matched口径 to old_run_baseline_metrics)
        # ------------------------------------------------------------------
        tids = [r["thread_id"] for r in root_rows if r["thread_id"]]
        decision_calls = 0
        decision_refusals_total = 0
        schema_invalid_count = 0
        refusal_codes: Counter[str] = Counter()
        missing_input_retry_refusals = 0
        missing_input_by_cap: Counter[str] = Counter()
        tool_call_counts: Counter[str] = Counter()
        if tids:
            ph = ",".join("?" * len(tids))
            for crow in conn.execute(
                f"SELECT n.request_json, c.result_json FROM p0_v6_native_calls n "
                f"LEFT JOIN p0_root_calls c USING(thread_id, turn_id, call_id) "
                f"WHERE n.thread_id IN ({ph}) ORDER BY n.rowid",
                tids,
            ):
                req = safe_json(crow["request_json"], {})
                tool = str(req.get("tool") or req.get("name") or "")
                tool_call_counts[tool] += 1
                if tool != "gx_decide_revision":
                    continue
                decision_calls += 1
                res = safe_json(crow["result_json"], {})
                if isinstance(res, dict) and (
                    res.get("ok") is False or "error" in res or "decision_refusal" in res
                ):
                    decision_refusals_total += 1
                    refusal = res.get("decision_refusal") if isinstance(res.get("decision_refusal"), dict) else None
                    err = refusal or res.get("error")
                    code = str(err.get("code") if isinstance(err, dict) else (res.get("code") or "ERROR"))
                    refusal_codes[code] += 1
                    if code == "SCHEMA_INVALID":
                        schema_invalid_count += 1
                    det = err.get("details") if isinstance(err, dict) and isinstance(err.get("details"), dict) else {}
                    reason_s = str(det.get("reason") or "")
                    msg_s = str(err.get("message") if isinstance(err, dict) else "").lower()
                    if (
                        "prerequisite" in reason_s.lower()
                        or "missing" in msg_s
                        or "request" in msg_s
                        or "input" in msg_s
                    ):
                        missing_input_retry_refusals += 1
                        cap_hint = det.get("capability")
                        if not cap_hint:
                            ops = ((req.get("arguments") or {}).get("decision") or {}).get("ops") or []
                            for op in ops:
                                if isinstance(op, dict) and op.get("capability"):
                                    cap_hint = str(op["capability"]).split("@", 1)[0]
                                    break
                        if cap_hint:
                            missing_input_by_cap[str(cap_hint).split("@", 1)[0]] += 1

        prereq_missing_events = int(conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id = ? AND kind = 'v625.prerequisite.missing'",
            (run_id,),
        ).fetchone()[0])
        prereq_blocked_events = int(conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id = ? AND kind = 'v625.prerequisite.blocked'",
            (run_id,),
        ).fetchone()[0])
        atomic_selections_count = int(conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id = ? "
            "AND kind IN ('research.capabilities.changed','v62.module.method_selected') "
            "AND (json_extract(payload_json,'$.atomic_selection') = 1 "
            "OR json_extract(payload_json,'$.decision_ref') IS NOT NULL)",
            (run_id,),
        ).fetchone()[0])
        prereq_blocks_rows = 0
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_prerequisite_blocks'").fetchone():
            prereq_blocks_rows = int(conn.execute(
                "SELECT COUNT(*) FROM p0_prerequisite_blocks WHERE run_id = ? AND blocked = 1",
                (run_id,),
            ).fetchone()[0])
        derived_transforms_count = 0
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'").fetchone():
            derived_transforms_count = int(conn.execute(
                "SELECT COUNT(*) FROM p0_derived_transforms WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0])
        working_plan_updates = 0
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_working_plans'").fetchone():
            working_plan_updates = int(conn.execute(
                "SELECT COUNT(*) FROM p0_working_plans WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0])
        guidance_requests_total = 0
        guidance_replies_total = 0
        guidance_resumed_same_thread = 0
        guidance_fallback_successor_thread = 0
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_module_guidance'").fetchone():
            guidance_requests_total = int(conn.execute(
                "SELECT COUNT(*) FROM p0_module_guidance WHERE run_id = ?", (run_id,)
            ).fetchone()[0])
            guidance_replies_total = int(conn.execute(
                "SELECT COUNT(*) FROM p0_module_guidance WHERE run_id = ? AND status = 'REPLIED'", (run_id,)
            ).fetchone()[0])
            guidance_resumed_same_thread = int(conn.execute(
                "SELECT COUNT(*) FROM p0_module_guidance WHERE run_id = ? AND continuation_mode = 'resumed_same_thread'",
                (run_id,),
            ).fetchone()[0])
            guidance_fallback_successor_thread = int(conn.execute(
                "SELECT COUNT(*) FROM p0_module_guidance WHERE run_id = ? AND continuation_mode = 'fallback_successor_thread'",
                (run_id,),
            ).fetchone()[0])
        native_subagent_tool_calls: dict[str, int] = {}
        for row in conn.execute(
            "SELECT COALESCE(json_extract(payload_json,'$.tool'), 'gx_read_artifact') AS tool, COUNT(*) AS cnt "
            "FROM events WHERE run_id = ? AND kind IN ('v6.child.tool_read','v6.child.artifact_read') GROUP BY tool",
            (run_id,),
        ).fetchall():
            native_subagent_tool_calls[str(row["tool"])] = int(row["cnt"])
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'").fetchone():
            cols = {r[1] for r in conn.execute("PRAGMA table_info(p0_derived_transforms)")}
            if "actor_kind" in cols:
                child_xf = int(conn.execute(
                    "SELECT COUNT(*) FROM p0_derived_transforms WHERE run_id = ? AND actor_kind = 'native_subagent'",
                    (run_id,),
                ).fetchone()[0])
                if child_xf:
                    native_subagent_tool_calls["gx_python_transform"] = child_xf
        shown_in_brief = conn.execute(
            "SELECT 1 FROM research_contexts WHERE run_id = ? "
            "AND json_type(snapshot_json,'$.capability_summary') = 'object' LIMIT 1",
            (run_id,),
        ).fetchone() is not None
        queried_explicitly = (
            conn.execute(
                "SELECT 1 FROM events WHERE run_id = ? AND kind = 'research.catalog.surveyed' LIMIT 1", (run_id,)
            ).fetchone() is not None
            or tool_call_counts.get("gx_query_catalog", 0) > 0
        )

        gpu_jobs_list = [j for j in jobs if is_gpu_capability(j["capability_id"])]
        first_gpu_job = gpu_jobs_list[0] if gpu_jobs_list else None
        first_gpu_status = first_gpu_job["status"] if first_gpu_job else "NOT_STARTED"
        first_gpu_launch_s = (
            parse_iso_seconds_diff(run_row["created_at"], first_gpu_job["submitted_at"] or first_gpu_job["created_at"])
            if first_gpu_job
            else None
        )
        # First ready GPU node creation -> launch time
        first_gpu_node_to_launch_s = None
        if first_gpu_job:
            node_ev = conn.execute(
                "SELECT ts FROM events WHERE run_id = ? AND kind IN ('v6.decision.adopted','v6.node.admitted') "
                "AND payload_json LIKE ? ORDER BY event_id LIMIT 1",
                (run_id, f"%{first_gpu_job['capability_id']}%"),
            ).fetchone()
            if node_ev:
                first_gpu_node_to_launch_s = parse_iso_seconds_diff(
                    node_ev["ts"], first_gpu_job["submitted_at"] or first_gpu_job["created_at"]
                )

        # Operator human interventions after run start (exclude bootstrap message)
        human_interventions = int(conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id = ? AND actor = 'PI' "
            "AND kind IN ('v621.material.assigned','research.capabilities.changed','p0.operator.message')",
            (run_id,),
        ).fetchone()[0])

        schema_invalid_per_100 = (
            round(100.0 * schema_invalid_count / decision_calls, 2) if decision_calls else 0.0
        )
        observed_duration_s = parse_iso_seconds_diff(run_row["created_at"], run_row["updated_at"])

        wave25_metrics = {
            "method_scope_policy": inputs_obj.get("method_scope_policy"),
            "budget_pool_policy": inputs_obj.get("budget_pool_policy"),
            "working_plan_updates": working_plan_updates,
            "shown_in_brief": shown_in_brief,
            "queried_explicitly": queried_explicitly,
            "native_subagent_tool_calls": dict(sorted(native_subagent_tool_calls.items())),
            "guidance_requests_total": guidance_requests_total,
            "guidance_replies_total": guidance_replies_total,
            "guidance_resumed_same_thread": guidance_resumed_same_thread,
            "guidance_fallback_successor_thread": guidance_fallback_successor_thread,
            "observed_duration_seconds": observed_duration_s,
            "decision_calls": decision_calls,
            "decision_refusals_total": decision_refusals_total,
            "refusal_codes": dict(sorted(refusal_codes.items())),
            "schema_invalid_count": schema_invalid_count,
            "schema_invalid_per_100_decisions": schema_invalid_per_100,
            "missing_input_retry_refusals": missing_input_retry_refusals,
            "missing_input_by_capability": dict(sorted(missing_input_by_cap.items())),
            "prereq_missing_events": prereq_missing_events,
            "prereq_blocked_events": prereq_blocked_events,
            "prereq_blocks_rows": prereq_blocks_rows,
            "atomic_selections_count": atomic_selections_count,
            "derived_transforms_count": derived_transforms_count,
            "gpu_jobs_started": len(gpu_jobs_list),
            "gpu_jobs_succeeded": sum(1 for j in gpu_jobs_list if j["status"] == "SUCCEEDED"),
            "first_gpu_job_id": first_gpu_job["job_id"] if first_gpu_job else None,
            "first_gpu_capability": first_gpu_job["capability_id"] if first_gpu_job else None,
            "first_gpu_job_status": first_gpu_status,
            "run_start_to_first_gpu_launch_seconds": first_gpu_launch_s,
            "first_ready_gpu_node_to_launch_seconds": first_gpu_node_to_launch_s,
            "human_interventions": human_interventions,
            "tool_call_counts": dict(sorted(tool_call_counts.items())),
        }

        closed_ok = goal_status == "CLOSED" or run_row["status"] in ("CLOSED", "COMPLETED")
        overall_passed = bool(
            closed_ok and check_a_pass and check_b_pass and check_c_pass and check_d_pass and check_e_pass
        )

        return {
            "schema": "gx.wave2_ispetase_phase4_audit/2",
            "run_id": run_id,
            "run_status": run_row["status"],
            "run_phase": run_row["phase"],
            "run_revision": int(run_row["revision"]),
            "goal_version": goal_version,
            "goal_status": goal_status,
            "created_at": run_row["created_at"],
            "updated_at": run_row["updated_at"],
            "total_jobs": len(jobs),
            "jobs_by_capability": {
                cap: dict(sorted(st.items()))
                for cap, st in sorted(cap_status_counts.items())
            },
            "verdicts": {
                "run_closed": closed_ok,
                "check_a_public_sources_and_literature": check_a_pass,
                "check_b_dual_pool_turns_verified": check_b_pass,
                "check_c_generation_cifs_and_receptor_zero_mut": check_c_pass,
                "check_d_single_msa_search_shared": check_d_pass,
                "check_e_stage1_cofold_closure_clearance_recipe": check_e_pass,
                "overall_passed": overall_passed,
            },
            "wave25_control_plane": wave25_metrics,
            "check_a": check_a,
            "check_b": check_b,
            "check_c": check_c,
            "check_d": check_d,
            "check_e": check_e,
        }


def print_sanitized_stdout(report: dict[str, Any]) -> None:
    """Strictly emit ONLY enums, IDs, booleans, and numeric metrics/counts."""
    v = report["verdicts"]
    compact = {
        "run_id": report["run_id"],
        "run_status": report["run_status"],
        "goal_status": report["goal_status"],
        "total_jobs": report["total_jobs"],
        "verdicts": {k: ("PASS" if ok else "FAIL") for k, ok in v.items()},
        "check_a_counts": {
            "social_succeeded": report["check_a"]["social_jobs_succeeded"],
            "wechat_present": report["check_a"]["wechat_receipt_present"],
            "xhs_present": report["check_a"]["xhs_receipt_present"],
            "github_succeeded": report["check_a"]["github_jobs_succeeded"],
            "lit_query_succeeded": report["check_a"]["literature_query_jobs_succeeded"],
            "lit_original_succeeded": report["check_a"]["literature_original_jobs_succeeded"],
            "db_sources": report["check_a"]["db_sources"],
            "db_source_reads": report["check_a"]["db_source_reads"],
            "db_evidence": report["check_a"]["db_evidence"],
        },
        "check_b_counts": {
            "total_turns": report["check_b"]["total_turns"],
            "total_verified": report["check_b"]["total_verified"],
            "total_unverified": report["check_b"]["total_unverified"],
            "total_scripted": report["check_b"]["total_scripted"],
            "by_pool": report["check_b"]["by_pool"],
        },
        "check_c_counts": {
            "rfd4_succeeded": report["check_c"]["rfd4_succeeded_jobs"],
            "control_gen_succeeded": report["check_c"]["control_generation_succeeded_jobs"],
            "cifs_checked": report["check_c"]["total_generation_cifs_checked"],
            "cif_sha_failures": report["check_c"]["generation_cif_sha_failures"],
            "receptor_mutations_in_cifs": report["check_c"]["total_receptor_mutations_in_cifs"],
            "mpnn_receptor_mutations": report["check_c"]["mpnn_receptor_mutations"],
            "unique_molecular_keys_count": report["check_c"]["unique_molecular_keys_count"],
            "unique_molecular_keys_by_route": report["check_c"]["unique_molecular_keys_by_route"],
            "distinct_conformer_sha256_count": report["check_c"]["distinct_conformer_sha256_count"],
            "cohort_7d_ledger": report["check_c"]["cohort_7d_ledger"],
            "rfd4_job_ids": [
                r["job_id"] for r in report["check_c"]["generation_jobs"]
                if r["capability_id"] == "rfd4-macrocycle-design" and r["status"] == "SUCCEEDED"
            ],
            "control_job_ids": [
                r["job_id"] for r in report["check_c"]["generation_jobs"]
                if r["capability_id"] in ("rfpeptides-macrocycle-design", "macrocycle-boltzgen-generate")
                and r["status"] == "SUCCEEDED"
            ],
        },
        "wave25_control_plane": {
            k: report["wave25_control_plane"][k]
            for k in (
                "method_scope_policy",
                "budget_pool_policy",
                "working_plan_updates",
                "shown_in_brief",
                "queried_explicitly",
                "native_subagent_tool_calls",
                "guidance_requests_total",
                "guidance_replies_total",
                "guidance_resumed_same_thread",
                "guidance_fallback_successor_thread",
                "observed_duration_seconds",
                "decision_calls",
                "decision_refusals_total",
                "schema_invalid_count",
                "schema_invalid_per_100_decisions",
                "missing_input_retry_refusals",
                "prereq_missing_events",
                "prereq_blocked_events",
                "prereq_blocks_rows",
                "atomic_selections_count",
                "derived_transforms_count",
                "gpu_jobs_started",
                "gpu_jobs_succeeded",
                "first_gpu_job_id",
                "first_gpu_job_status",
                "run_start_to_first_gpu_launch_seconds",
                "first_ready_gpu_node_to_launch_seconds",
                "human_interventions",
            )
        },
        "check_d_counts": {
            "af3_msa_total_jobs": report["check_d"]["af3_msa_total_jobs"],
            "af3_msa_succeeded_jobs": report["check_d"]["af3_msa_succeeded_jobs"],
            "msa_job_ids": [r["job_id"] for r in report["check_d"]["msa_jobs"]],
            "shared_consumer_jobs": report["check_d"]["shared_consumer_jobs_count"],
            "shared_by_capability": report["check_d"]["shared_consumers_by_capability"],
        },
        "check_e_counts": {
            "stage1_passed_jobs": report["check_e"]["stage1_passed_jobs"],
            "stage1_recomp_ok": report["check_e"]["stage1_recomputation_ok"],
            "orthogonal_refold_summary": report["check_e"]["orthogonal_refold_summary"],
            "refold_recomp_ok": report["check_e"]["orthogonal_refold_recomputation_ok"],
            "refold_zero_mut": report["check_e"]["orthogonal_refold_zero_receptor_mutations"],
            "saved_recipes_count": report["check_e"]["saved_recipes_count"],
            "saved_recipes_refs": [r["reference"] for r in report["check_e"]["saved_recipes"]],
            "saved_recipes_zh_searchable": report["check_e"]["saved_recipes_zh_searchable"],
        },
        "jobs_by_capability": report["jobs_by_capability"],
    }
    print(json.dumps(compact, indent=2, sort_keys=True))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--state",
        type=Path,
        default=REPO_ROOT / "var/wave2-ispetase-6eqe-live-v3",
        help="GX state directory containing gx.db and artifacts/",
    )
    ap.add_argument(
        "--run-id",
        default=None,
        help="Target GX run_id to audit (defaults to latest run in --state)",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output JSON report path (default: <state>/phase4_wave2_audit.json)",
    )
    args = ap.parse_args()
    run_id = args.run_id
    if not run_id:
        with closing(open_readonly_db(args.state / "gx.db")) as conn:
            row = conn.execute("SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            if row is None:
                raise SystemExit("No runs found in gx.db")
            run_id = str(row["run_id"])
    out_path = args.out or (args.state / "phase4_wave2_audit.json")
    report = audit_run(args.state, run_id)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print_sanitized_stdout(report)
    return 0 if report["verdicts"]["overall_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
