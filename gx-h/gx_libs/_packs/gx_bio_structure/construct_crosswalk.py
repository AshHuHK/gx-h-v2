"""Unified Gemmi-backed construct, numbering, and multi-chain crosswalk helper for GX bio workflows.

Addresses the three recurring structural-biology failure modes observed across Live Runs 1-4:
  1. Multi-chain transparency (Run 1 5GGS, Run 4 3TG0): inspects every polymer/ligand chain,
     ranks all matching candidates, exposes explicit multi-chain ambiguity without blocking,
     and selects deterministically (preferring canonical Chain A on near-equal homotetramers).
  2. Assay-vs-structure numbering offsets & crystal point mutations (Run 2 PETase, Run 3 BglB, Run 4 EcAP):
     uses Gemmi sequence alignment (`gemmi.align_string_sequences`) so mutated crystal residues stay
     aligned instead of disappearing, builds a bidirectional query_pos <-> (seq_1based, model_index,
     auth_seq_id, ins_code) crosswalk, and audits WT amino acids on every declared mutation string.
  3. Downstream plugin coordinate translation (chain-prefixed & insertion-coded mutations round-trip cleanly).
"""
from __future__ import annotations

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
        return {"identity": 0.0, "coverage": 0.0, "aligned_positions": 0, "exact_matches": 0, "mapping": {}, "mode": "empty"}

    # Fast exact substring checks first (handles His-tag / signal-peptide offsets cleanly)
    pos_in_q = q.find(s)
    if pos_in_q >= 0:
        mapping = {pos_in_q + i + 1: residues[i] for i in range(len(s))}
        return {
            "identity": 1.0, "coverage": len(s) / len(q), "aligned_positions": len(s),
            "exact_matches": len(s), "mapping": mapping, "mode": "exact_struct_in_query",
        }
    pos_in_s = s.find(q)
    if pos_in_s >= 0:
        mapping = {i + 1: residues[pos_in_s + i] for i in range(len(q))}
        return {
            "identity": 1.0, "coverage": 1.0, "aligned_positions": len(q),
            "exact_matches": len(q), "mapping": mapping, "mode": "exact_query_in_struct",
        }

    # Gemmi global alignment preserves point-mutated crystal residues (e.g. S102A) at their aligned position!
    aln = gemmi.align_string_sequences(list(q), list(s), [])
    q_aln = aln.add_gaps(q, 1)
    s_aln = aln.add_gaps(s, 2)
    mapping: dict[int, dict[str, Any]] = {}
    q_idx = 0
    s_idx = 0
    matches = 0
    for qc, sc in zip(q_aln, s_aln):
        if qc != "-" and sc != "-":
            mapping[q_idx + 1] = residues[s_idx]
            if qc == sc:
                matches += 1
            q_idx += 1
            s_idx += 1
        elif qc != "-":
            q_idx += 1
        elif sc != "-":
            s_idx += 1
    aligned_n = len(mapping)
    return {
        "identity": (matches / aligned_n) if aligned_n else 0.0,
        "coverage": aligned_n / len(q),
        "aligned_positions": aligned_n,
        "exact_matches": matches,
        "mapping": mapping,
        "mode": "gemmi_aligned",
    }


def parse_mutation_string(mut_str: str) -> list[dict[str, Any]]:
    """Parse single or '+'/'/'/','/';'-separated multi-point mutation string (preserving optional 'A:D101A' chain prefixes)."""
    s = str(mut_str or "").strip()
    if not s or s.upper() == "WT":
        return []
    tokens = [t.strip() for t in re.split(r"[+/,;\s]+", s) if t.strip()]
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
    """Build a verified bidirectional query-to-structure numbering crosswalk with transparent multi-chain ranking."""
    q = re.sub(r"\s+", "", str(query_sequence or "")).upper()
    if not q:
        raise ValueError("query_sequence must be non-empty")
    info = inspect_structure_chains(structure_path)
    polymers = info["polymers"]
    if not polymers:
        raise ValueError(f"No polymer chains found in {structure_path}")

    scored_all = [(c, _align_query_to_chain(q, c)) for c in polymers]
    ranked_all = sorted(scored_all, key=lambda x: (-x[1]["identity"], -x[1]["coverage"], x[0]["chain_id"]))
    candidate_chains = [
        {
            "chain_id": c["chain_id"],
            "length": c["length"],
            "identity": round(a["identity"], 6),
            "coverage": round(a["coverage"], 6),
            "aligned_positions": a["aligned_positions"],
            "exact_matches": a["exact_matches"],
            "mode": a["mode"],
        }
        for c, a in ranked_all
    ]

    ambiguous_chains: list[str] = []
    selection_reason = "explicit_chain_id"
    if chain_id is not None:
        cands = [(c, a) for c, a in scored_all if c["chain_id"] == chain_id]
        if not cands:
            raise ValueError(f"Requested chain_id={chain_id!r} not found; available={info['polymer_chain_ids']}")
        chosen_chain, aln = cands[0]
    else:
        passing = [(c, a) for c, a in ranked_all if a["identity"] >= min_identity]
        if not passing:
            best = ranked_all[0]
            raise ValueError(
                f"No chain reached min_identity={min_identity:.2f} (best chain {best[0]['chain_id']!r}: "
                f"identity={best[1]['identity']:.3f}, coverage={best[1]['coverage']:.3f})"
            )
        top_id, top_cov = passing[0][1]["identity"], passing[0][1]["coverage"]
        near_tied = [
            (c, a) for c, a in passing
            if abs(a["identity"] - top_id) <= 0.02 and abs(a["coverage"] - top_cov) <= 0.02
        ]
        if len(near_tied) > 1:
            # Transparent non-blocking multi-chain selection: prefer canonical first chain (e.g. A over D on homotetramers)
            near_tied.sort(key=lambda x: (0 if x[0]["chain_id"] == "A" else 1, x[0]["chain_id"]))
            ambiguous_chains = [c["chain_id"] for c, _ in near_tied]
            chosen_chain, aln = near_tied[0]
            selection_reason = f"near_tie_canonical_first({','.join(ambiguous_chains)})"
        else:
            chosen_chain, aln = passing[0]
            selection_reason = "unique_best_match"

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
            chain_ok = (pt["chain"] is None) or (pt["chain"] == chosen_chain["chain_id"])
            qp = auth_to_query.get(f"{pt['pos']}{pt['ins_code']}") if pt["ins_code"] else pt["pos"]
            q_aa = q[qp - 1] if (qp is not None and 1 <= qp <= len(q)) else None
            st_rec = query_to_struct.get(qp) if qp is not None else None
            ok = chain_ok and (q_aa == pt["wt"]) and (st_rec is not None and st_rec["aa"] == pt["wt"])
            entry = {
                "mutation": mstr, "token": pt["token"], "declared_chain": pt["chain"], "query_pos": qp, "declared_wt": pt["wt"],
                "query_aa": q_aa, "struct_aa": st_rec["aa"] if st_rec else None,
                "auth_seq_id": st_rec["auth_seq_id"] if st_rec else None,
                "ins_code": st_rec["ins_code"] if st_rec else "",
                "model_index": st_rec["model_index"] if st_rec else None, "ok": ok,
            }
            mut_audit.append(entry)
            if not ok:
                mismatches.append(f"{pt['token']} (chain={pt['chain'] or chosen_chain['chain_id']}, query={q_aa}, struct={entry['struct_aa']}, auth={entry['auth_seq_id']})")

    return {
        "schema": "gx.bio.construct_crosswalk/1",
        "structure_path": str(Path(structure_path).resolve()),
        "chain_id": chosen_chain["chain_id"],
        "selection_reason": selection_reason,
        "multi_chain_match": len(ambiguous_chains) > 1,
        "ambiguous_chains": ambiguous_chains,
        "candidate_chains": candidate_chains,
        "polymer_chain_ids": info["polymer_chain_ids"],
        "alignment_mode": aln["mode"],
        "aligned_positions": aln["aligned_positions"],
        "exact_matches": aln["exact_matches"],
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
            if pt["chain"] is not None and pt["chain"] != cid:
                raise ValueError(f"Mutation {pt['token']!r} targets chain {pt['chain']!r}, but crosswalk is for chain {cid!r}")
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
