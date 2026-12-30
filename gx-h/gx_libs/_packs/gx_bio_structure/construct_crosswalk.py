"""Unified Gemmi-backed construct, numbering, and multi-chain crosswalk helper for GX bio workflows.

Addresses the three recurring structural-biology failure modes observed across Live Runs 1-3:
  1. Multi-chain ambiguity (Run 1 5GGS): explicitly reports every polymer/ligand chain and refuses
     silent chain-A selection when multiple chains match a query sequence equally well.
  2. Assay-vs-structure numbering offsets (Run 2 PETase +26/+27/+29; Run 3 BglB Carlin +3):
     auto-aligns assay/query sequence against structure chain(s), builds a bidirectional
     query_pos <-> (seq_1based, model_index_0based, auth_seq_id, ins_code) crosswalk, and
     audits WT amino acids on every declared mutation string.
  3. Downstream plugin coordinate translation (Run 3 LigandMPNN auth_seq_id vs SA-MPNN/CataPro 1-based):
     translates single and multi-point mutations cleanly into auth_seq_id, seq_1based, or model_index.
"""
from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import gemmi

_CANONICAL_AA = frozenset("ACDEFGHIKLMNPQRSTVWY")
_WATER_NAMES = frozenset({"HOH", "WAT", "DOD", "H2O"})
_MUT_RE = re.compile(r"^(?:(?P<chain>[A-Za-z0-9]+):)?(?P<wt>[A-Z])(?P<pos>-?[0-9]+)(?P<ins>[A-Za-z]?)(?P<mut>[A-Z])$")


def _one_letter(comp_id: str) -> tuple[str, bool]:
    info = gemmi.find_tabulated_residue(comp_id)
    code = info.one_letter_code.upper() if info.one_letter_code else "X"
    if len(code) == 1 and code in _CANONICAL_AA and info.is_amino_acid():
        return code, info.is_standard()
    return "X", False


def inspect_structure_chains(structure_path: str | Path, *, model_index: int = 0) -> dict[str, Any]:
    """Inspect all polymer chains and non-water ligands in a PDB/mmCIF file via Gemmi."""
    p = Path(structure_path).resolve()
    st = gemmi.read_structure(str(p))
    if not len(st):
        raise ValueError(f"Structure contains no models: {p}")
    model = st[model_index]

    polymers: list[dict[str, Any]] = []
    ligands: list[dict[str, Any]] = []
    for ch in model:
        poly = ch.get_polymer()
        if len(poly) > 0:
            ptype = str(poly.check_polymer_type()).split(".")[-1]
            residues: list[dict[str, Any]] = []
            seq_chars: list[str] = []
            non_canon: list[dict[str, Any]] = []
            gaps: list[tuple[int, int]] = []
            prev_auth: int | None = None
            label_asym = ""
            for idx, res in enumerate(poly):
                aa, is_std = _one_letter(res.name)
                auth_num = int(res.seqid.num)
                icode = res.seqid.icode.strip()
                label_seq = int(res.label_seq) if res.label_seq is not None else None
                if not label_asym and res.subchain:
                    label_asym = str(res.subchain)
                if prev_auth is not None and not icode and auth_num > prev_auth + 1:
                    gaps.append((prev_auth, auth_num))
                prev_auth = auth_num
                seq_chars.append(aa)
                rec = {
                    "model_index": idx,
                    "seq_1based": idx + 1,
                    "auth_seq_id": auth_num,
                    "ins_code": icode,
                    "label_seq_id": label_seq,
                    "resname": res.name,
                    "aa": aa,
                    "is_standard": is_std,
                }
                residues.append(rec)
                if not is_std:
                    non_canon.append({"auth_seq_id": auth_num, "ins_code": icode, "resname": res.name, "aa": aa})
            polymers.append({
                "chain_id": ch.name,
                "label_asym_id": label_asym or ch.name,
                "polymer_type": ptype,
                "length": len(residues),
                "sequence": "".join(seq_chars),
                "auth_range": [residues[0]["auth_seq_id"], residues[-1]["auth_seq_id"]],
                "missing_internal_gaps": gaps,
                "non_canonical_residues": non_canon,
                "residues": residues,
            })
        for res in ch.get_ligands():
            if res.name.upper() in _WATER_NAMES:
                continue
            ligands.append({
                "chain_id": ch.name,
                "resname": res.name,
                "auth_seq_id": int(res.seqid.num),
                "n_atoms": len(res),
            })

    return {
        "schema": "gx.bio.structure_chains/1",
        "path": str(p),
        "n_models": len(st),
        "polymer_chain_ids": [c["chain_id"] for c in polymers],
        "multi_polymer_ambiguous": len(polymers) > 1,
        "polymers": polymers,
        "ligands": ligands,
    }


def _align_query_to_chain(query: str, chain_rec: Mapping[str, Any]) -> dict[str, Any]:
    q = re.sub(r"\s+", "", query).upper()
    s = str(chain_rec["sequence"])
    residues = chain_rec["residues"]
    if not q or not s:
        return {"identity": 0.0, "coverage": 0.0, "mapping": {}, "mode": "empty"}

    # Fast exact substring checks first (handles PETase/BglB/His-tag/signal-peptide offsets cleanly!)
    pos_in_q = q.find(s)
    if pos_in_q >= 0:
        mapping = {pos_in_q + i + 1: residues[i] for i in range(len(s))}
        return {"identity": 1.0, "coverage": len(s) / len(q), "mapping": mapping, "mode": "exact_struct_in_query"}
    pos_in_s = s.find(q)
    if pos_in_s >= 0:
        mapping = {i + 1: residues[pos_in_s + i] for i in range(len(q))}
        return {"identity": 1.0, "coverage": 1.0, "mapping": mapping, "mode": "exact_query_in_struct"}

    # General sequence alignment supporting missing internal loops / N- or C-terminal truncations
    sm = SequenceMatcher(None, q, s, autojunk=False)
    mapping: dict[int, dict[str, Any]] = {}
    matches = 0
    for block in sm.get_matching_blocks():
        for k in range(block.size):
            q_pos = block.a + k + 1
            s_idx = block.b + k
            mapping[q_pos] = residues[s_idx]
            if q[q_pos - 1] == residues[s_idx]["aa"]:
                matches += 1
    denom = max(1, min(len(q), len(s)))
    return {
        "identity": matches / denom,
        "coverage": len(mapping) / len(q),
        "mapping": mapping,
        "mode": "aligned",
    }


def parse_mutation_string(mut_str: str) -> list[dict[str, Any]]:
    """Parse single or '+'/'/'/','/';'-separated multi-point mutation string (e.g. 'Y166F' or 'E166A+Q20P')."""
    s = str(mut_str or "").strip()
    if not s or s.upper() == "WT":
        return []
    tokens = [t.strip() for t in re.split(r"[+/,:;\s]+", s) if t.strip()]
    out: list[dict[str, Any]] = []
    for tok in tokens:
        m = _MUT_RE.match(tok)
        if not m:
            raise ValueError(f"Unrecognized mutation token {tok!r} in {mut_str!r}")
        out.append({
            "token": tok,
            "chain": m.group("chain"),
            "wt": m.group("wt"),
            "pos": int(m.group("pos")),
            "ins_code": m.group("ins") or "",
            "mut": m.group("mut"),
        })
    return out


def build_construct_crosswalk(
    query_sequence: str,
    structure_path: str | Path,
    *,
    chain_id: str | None = None,
    assay_mutations: Sequence[str] = (),
    min_identity: float = 0.85,
) -> dict[str, Any]:
    """Build a verified bidirectional query-to-structure numbering crosswalk with multi-chain ambiguity guard."""
    q = re.sub(r"\s+", "", str(query_sequence or "")).upper()
    if not q:
        raise ValueError("query_sequence must be non-empty")
    info = inspect_structure_chains(structure_path)
    polymers = info["polymers"]
    if not polymers:
        raise ValueError(f"No polymer chains found in {structure_path}")

    if chain_id is not None:
        cands = [c for c in polymers if c["chain_id"] == chain_id]
        if not cands:
            raise ValueError(f"Requested chain_id={chain_id!r} not found; available={info['polymer_chain_ids']}")
        chosen_chain = cands[0]
        aln = _align_query_to_chain(q, chosen_chain)
    else:
        scored = [(c, _align_query_to_chain(q, c)) for c in polymers]
        passing = [(c, a) for c, a in scored if a["identity"] >= min_identity]
        if not passing:
            best = max(scored, key=lambda x: (x[1]["identity"], x[1]["coverage"]))
            raise ValueError(
                f"No chain reached min_identity={min_identity:.2f} (best chain {best[0]['chain_id']!r}: "
                f"identity={best[1]['identity']:.3f}, coverage={best[1]['coverage']:.3f})"
            )
        passing.sort(key=lambda x: (x[1]["identity"], x[1]["coverage"]), reverse=True)
        top_id, top_cov = passing[0][1]["identity"], passing[0][1]["coverage"]
        tied = [c["chain_id"] for c, a in passing if abs(a["identity"] - top_id) < 1e-6 and abs(a["coverage"] - top_cov) < 1e-6]
        if len(tied) > 1:
            raise ValueError(
                f"Ambiguous multi-chain match ({tied} all match query equally at identity={top_id:.3f}); "
                f"pass explicit chain_id=..."
            )
        chosen_chain, aln = passing[0]

    if aln["identity"] < min_identity:
        raise ValueError(f"Chain {chosen_chain['chain_id']!r} identity {aln['identity']:.3f} < min_identity {min_identity:.2f}")

    mapping: dict[int, dict[str, Any]] = aln["mapping"]
    offsets = [int(r["auth_seq_id"]) - int(qp) for qp, r in mapping.items() if not r["ins_code"]]
    dominant_offset = max(set(offsets), key=offsets.count) if offsets else 0
    constant_offset = len(set(offsets)) == 1 if offsets else False

    query_to_struct: dict[int, dict[str, Any]] = {}
    auth_to_query: dict[str, int] = {}
    for qp, r in sorted(mapping.items()):
        query_to_struct[qp] = {
            "chain_id": chosen_chain["chain_id"],
            "seq_1based": r["seq_1based"],
            "model_index": r["model_index"],
            "auth_seq_id": r["auth_seq_id"],
            "ins_code": r["ins_code"],
            "aa": r["aa"],
            "query_aa": q[qp - 1],
        }
        auth_to_query[f"{r['auth_seq_id']}{r['ins_code']}"] = qp

    has_ins_codes = any(r["ins_code"] for r in query_to_struct.values())
    unmodeled = [i for i in range(1, len(q) + 1) if i not in query_to_struct]
    mut_audit: list[dict[str, Any]] = []
    mismatches: list[str] = []
    for mstr in assay_mutations:
        parts = parse_mutation_string(mstr)
        for pt in parts:
            # Resolve insertion-coded tokens (e.g. G2AV) directly via auth_to_query so identity is preserved without blocking!
            qp = auth_to_query.get(f"{pt['pos']}{pt['ins_code']}") if pt["ins_code"] else pt["pos"]
            q_aa = q[qp - 1] if (qp is not None and 1 <= qp <= len(q)) else None
            st_rec = query_to_struct.get(qp) if qp is not None else None
            ok = (q_aa == pt["wt"]) and (st_rec is not None and st_rec["aa"] == pt["wt"])
            entry = {
                "mutation": mstr, "token": pt["token"], "query_pos": qp, "declared_wt": pt["wt"],
                "query_aa": q_aa, "struct_aa": st_rec["aa"] if st_rec else None,
                "auth_seq_id": st_rec["auth_seq_id"] if st_rec else None,
                "ins_code": st_rec["ins_code"] if st_rec else "",
                "model_index": st_rec["model_index"] if st_rec else None, "ok": ok,
            }
            mut_audit.append(entry)
            if not ok:
                mismatches.append(f"{pt['token']} (query={q_aa}, struct={entry['struct_aa']}, auth={entry['auth_seq_id']})")

    return {
        "schema": "gx.bio.construct_crosswalk/1",
        "structure_path": str(Path(structure_path).resolve()),
        "chain_id": chosen_chain["chain_id"],
        "polymer_chain_ids": info["polymer_chain_ids"],
        "alignment_mode": aln["mode"],
        "identity": round(aln["identity"], 6),
        "coverage": round(aln["coverage"], 6),
        "dominant_offset": dominant_offset,
        "constant_offset": constant_offset and not has_ins_codes,
        "has_insertion_codes": has_ins_codes,
        "enzyme_panel_crosswalk": (
            {"offset": dominant_offset}
            if (constant_offset and not has_ins_codes)
            else {"explicit_map": {str(qp): r["auth_seq_id"] for qp, r in query_to_struct.items() if not r["ins_code"]}}
        ),
        "unmodeled_query_positions": unmodeled,
        "query_to_struct": query_to_struct,
        "auth_to_query": auth_to_query,
        "mutation_audit": mut_audit,
        "mutation_mismatches": mismatches,
        "all_mutations_verified": len(mismatches) == 0,
    }


def translate_mutations(
    crosswalk: Mapping[str, Any],
    mutations: Sequence[str],
    *,
    target: str = "auth_seq_id",
    include_chain: bool = False,
) -> list[str]:
    """Translate assay-numbered single/multi-point mutation strings into auth_seq_id, seq_1based, or model_index."""
    if target not in ("auth_seq_id", "seq_1based", "model_index"):
        raise ValueError(f"Unsupported target coordinate space: {target!r}")
    q2s = crosswalk["query_to_struct"]
    a2q = crosswalk.get("auth_to_query") or {}
    cid = str(crosswalk["chain_id"])
    translated: list[str] = []
    for mstr in mutations:
        parts = parse_mutation_string(mstr)
        if not parts:
            translated.append("WT")
            continue
        out_toks: list[str] = []
        for pt in parts:
            qp = a2q.get(f"{pt['pos']}{pt['ins_code']}") if pt["ins_code"] else pt["pos"]
            rec = (q2s.get(qp) or q2s.get(str(qp))) if qp is not None else None
            if rec is None:
                raise ValueError(f"Mutation {pt['token']!r} (in {mstr!r}) falls on unmodeled/out-of-range position {qp}")
            if rec["aa"] != pt["wt"]:
                raise ValueError(
                    f"WT mismatch on {pt['token']!r} (in {mstr!r}): structure chain {cid} has {rec['aa']} at auth={rec['auth_seq_id']}"
                )
            pos_val = f"{rec['auth_seq_id']}{rec.get('ins_code') or ''}" if target == "auth_seq_id" else str(rec[target])
            prefix = f"{cid}:" if include_chain else ""
            out_toks.append(f"{prefix}{pt['wt']}{pos_val}{pt['mut']}")
        translated.append("+".join(out_toks))
    return translated
