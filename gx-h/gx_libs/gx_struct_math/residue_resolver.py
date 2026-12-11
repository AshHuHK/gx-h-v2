"""Unified deterministic target-to-predicted residue resolver (pure stdlib).

Shared by runtime scientific verification (`sci_verification.py`), closeout evidence
recomputation (`evidence_audit_closeout.py`), `check_clashes_and_hotspots()`, and
adapter plugins (e.g., `rfpeptides-macrocycle-design@2`).

Design invariants:
- Never infers a numbering scheme solely from "starts at 1" (handles chains starting at
  1 with internal missing-residue gaps, insertion codes, or label_seq_id != sequence index).
- Eliminates per-hotspot fallback collisions on identical amino acids (e.g., 9HGD K46 & K48).
- When predicted structures renumber residues, uses deterministic affine-gap global
  sequence alignment with exact forward/backward optimality verification to detect
  unique mappings, missing residues, sequence conflicts, and genuine ambiguities.
- Enforces 1-to-1 residue resolution for distinct declared target sites; any unresolvable
  site is explicitly flagged (`UNRESOLVED_MISSING`, `UNRESOLVED_CONFLICT`,
  `UNRESOLVED_AMBIGUOUS`) rather than silently collapsed or miscounted.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .parser import ALL_AA_3TO1, ChainRecord, L_AA_3TO1, ParsedStructure, ResidueRecord, _residue_identity

_AA1_TO_3: dict[str, str] = {v: k for k, v in L_AA_3TO1.items()}
# Add canonical modified residues commonly seen in PDB targets
_EXTRA_3TO1: dict[str, str] = {
    "MSE": "M",
    "SEP": "S",
    "TPO": "T",
    "PTR": "Y",
    "HYP": "P",
    "MLY": "K",
    "M3L": "K",
    "CSO": "C",
    "CSD": "C",
    "CME": "C",
    "PCA": "E",
    "NLE": "L",
    "ORN": "K",
    "ABA": "A",
}


def normalize_ins_code(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s in ("", ".", "?") else s


def parse_residue_token(raw_num: Any, explicit_ins: Any = None) -> tuple[int, str] | None:
    """Parse an integer or string residue locator (e.g. -1, '52', '52A') + optional insertion code."""
    if raw_num is None or isinstance(raw_num, bool):
        return None
    ins = normalize_ins_code(explicit_ins)
    if isinstance(raw_num, int):
        return raw_num, ins
    s = str(raw_num).strip()
    if not s:
        return None
    try:
        return int(s), ins
    except ValueError:
        pass
    # Handle forms like "52A", "-1B", "100a"
    i = 0
    if s[0] in ("+", "-"):
        i = 1
    while i < len(s) and s[i].isdigit():
        i += 1
    if i == 0 or (i == 1 and s[0] in ("+", "-")):
        return None
    num_part = s[:i]
    ins_part = normalize_ins_code(s[i:])
    if ins and ins_part and ins != ins_part:
        return None
    return int(num_part), (ins or ins_part)


def _normalize_scheme(raw: Any, default: str = "author") -> str:
    if raw is None:
        return default
    s = str(raw).strip().lower()
    if not s:
        return default
    if s in ("auth", "author", "pdb", "pdb_author"):
        return "author"
    if s in ("label", "label_seq", "seq", "sequence", "mmcif_label"):
        return "label"
    if s in ("uniprot", "uniprot_canonical", "sp"):
        return "uniprot"
    if s in ("imgt", "imgt_unique"):
        return "imgt"
    return s


def comp_to_one_letter(comp_id: str | None) -> str:
    if not comp_id:
        return "X"
    c = str(comp_id).strip().upper()
    if len(c) == 1 and c.isalpha():
        return c
    letter, _ = _residue_identity(c)
    return letter or ALL_AA_3TO1.get(c) or _EXTRA_3TO1.get(c) or "X"


def aa_compatible(expected: str | None, obs_comp_id: str | None, obs_one_letter: str | None = None) -> bool:
    """Check chemical-identity compatibility between an expected residue label and an observed residue."""
    if not expected:
        return True
    exp = str(expected).strip().upper()
    if not exp or exp in ("X", "UNK", "ANY"):
        return True
    comp = str(obs_comp_id or "").strip().upper()
    aa1 = str(obs_one_letter or "").strip().upper() or comp_to_one_letter(comp)
    if exp == comp or (len(exp) == 1 and exp == aa1):
        return True
    # Selenomethionine <-> Methionine equivalence
    if {exp, comp} <= {"MET", "MSE"}:
        return True
    exp_aa1 = comp_to_one_letter(exp)
    obs_aa1 = comp_to_one_letter(comp) if comp else aa1
    if exp_aa1 != "X" and obs_aa1 != "X" and exp_aa1 == obs_aa1:
        # Preserve D- vs L-amino-acid distinction if both are explicit 3-letter codes
        if len(exp) == 3 and len(comp) == 3:
            exp_is_d = exp in ALL_AA_3TO1 and exp not in L_AA_3TO1 and exp != "MSE"
            obs_is_d = comp in ALL_AA_3TO1 and comp not in L_AA_3TO1 and comp != "MSE"
            if exp_is_d != obs_is_d:
                return False
        return True
    return False


@dataclass(frozen=True)
class TargetResidue:
    chain_id: str
    index: int  # 0-based order along target chain
    auth_seq_id: int
    ins_code: str = ""
    label_seq_id: int | None = None
    comp_id: str = ""
    one_letter: str = "X"
    source: str = "target_spec"

    @property
    def auth_key(self) -> tuple[int, str]:
        return (self.auth_seq_id, self.ins_code)


@dataclass
class TargetChainMap:
    chain_id: str
    residues: list[TargetResidue]
    has_author_numbers: bool = True
    has_chemical_identities: bool = True
    source: str = "target_spec"
    scheme_maps: dict[str, dict[tuple[int, str], list[TargetResidue]]] = field(default_factory=dict)
    ambiguous_scheme_keys: dict[str, set[tuple[int, str]]] = field(default_factory=dict)
    _by_auth_ins: dict[tuple[int, str], TargetResidue] = field(default_factory=dict, repr=False)
    _by_label: dict[int, TargetResidue] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._by_auth_ins = {r.auth_key: r for r in self.residues}
        self._by_label = {r.label_seq_id: r for r in self.residues if r.label_seq_id is not None}

    @property
    def length(self) -> int:
        return len(self.residues)

    @property
    def sequence(self) -> str:
        return "".join(r.one_letter for r in self.residues)

    def by_auth(self, auth_seq_id: int, ins_code: str = "") -> TargetResidue | None:
        return self._by_auth_ins.get((int(auth_seq_id), normalize_ins_code(ins_code)))

    def by_label(self, label_seq_id: int) -> TargetResidue | None:
        return self._by_label.get(int(label_seq_id))

    def resolve_spec_residue(self, ref: Mapping[str, Any]) -> tuple[TargetResidue | None, str]:
        """Resolve a hotspot/forbidden spec entry to a canonical `TargetResidue`.

        Supports `author`, `label`, `uniprot`, `imgt`, and explicit scheme mappings without
        ever silently falling back from an unmapped/ambiguous `uniprot`/`imgt` locator to author numbers.

        Returns `(residue_or_None, status)` where status is one of:
        `RESOLVED`, `UNRESOLVED_MISSING`, `UNRESOLVED_CONFLICT`, `UNRESOLVED_AMBIGUOUS`, `UNRESOLVED_INVALID`.
        """
        raw_num = ref.get("number")
        if raw_num is None:
            raw_num = ref.get("auth_seq_id")
        if raw_num is None:
            raw_num = ref.get("residue_number")
        if raw_num is None and ref.get("label_seq_id") is not None:
            raw_num = ref.get("label_seq_id")
        parsed_tok = parse_residue_token(raw_num, ref.get("ins_code") or ref.get("insertion_code"))
        if parsed_tok is None:
            return None, "UNRESOLVED_INVALID"
        num, ins = parsed_tok

        default_scheme = (
            "label"
            if ("label_seq_id" in ref and "number" not in ref and "auth_seq_id" not in ref and "scheme" not in ref)
            else "author"
        )
        scheme = _normalize_scheme(ref.get("scheme"), default=default_scheme)
        expected = str(ref.get("expected_residue") or ref.get("comp_id") or ref.get("residue") or "").strip().upper()

        hit: TargetResidue | None = None
        if scheme == "label":
            hit = self.by_label(num)
            if hit is not None and ins and hit.ins_code and hit.ins_code != ins:
                return None, "UNRESOLVED_MISSING"
        elif scheme == "author":
            hit = self.by_auth(num, ins)
            # If caller did not specify ins_code and exact ("", num) missed, do NOT guess across multiple ins_codes
            if hit is None and not ins:
                candidates = [r for r in self.residues if r.auth_seq_id == num]
                if len(candidates) == 1:
                    hit = candidates[0]
                elif len(candidates) > 1:
                    return None, "UNRESOLVED_AMBIGUOUS"
        else:
            # Named external/domain numbering scheme (e.g. uniprot, imgt): NEVER silently fall back to author numbering!
            amb_keys = self.ambiguous_scheme_keys.get(scheme) or set()
            if (num, ins) in amb_keys or (not ins and any(k[0] == num for k in amb_keys)):
                return None, "UNRESOLVED_AMBIGUOUS"
            smap = self.scheme_maps.get(scheme)
            if not smap:
                return None, "UNRESOLVED_MISSING"
            matched = list(smap.get((num, ins)) or ())
            if not matched and not ins:
                for (k_num, _k_ins), res_list in smap.items():
                    if k_num == num:
                        matched.extend(res_list)
            # Deduplicate by physical residue index on this chain
            uniq_by_idx: dict[int, TargetResidue] = {r.index: r for r in matched}
            if not uniq_by_idx:
                return None, "UNRESOLVED_MISSING"
            if len(uniq_by_idx) > 1:
                return None, "UNRESOLVED_AMBIGUOUS"
            hit = next(iter(uniq_by_idx.values()))

        if hit is None:
            return None, "UNRESOLVED_MISSING"
        if expected and hit.one_letter != "X" and not aa_compatible(expected, hit.comp_id, hit.one_letter):
            return None, "UNRESOLVED_CONFLICT"
        return hit, "RESOLVED"


@dataclass
class ResidueMappingEntry:
    target_index: int
    target_residue: TargetResidue
    observed_residue: ResidueRecord | None
    status: str  # RESOLVED, UNRESOLVED_MISSING, UNRESOLVED_CONFLICT, UNRESOLVED_AMBIGUOUS, UNRESOLVED_SEQUENCE_MISMATCH
    note: str = ""


@dataclass
class ChainAlignmentResult:
    strategy: str  # direct_author, exact_sequence_bijection, sequence_alignment, crosswalk_label, unresolved
    target_map: TargetChainMap
    entries: dict[int, ResidueMappingEntry]  # keyed by target_residue.index
    identity_fraction: float | None = None
    aligned_pairs: int = 0

    def for_target(self, target_res: TargetResidue) -> ResidueMappingEntry:
        return self.entries.get(
            target_res.index,
            ResidueMappingEntry(target_res.index, target_res, None, "UNRESOLVED_MISSING", "not in alignment"),
        )


def _iter_explicit_map_pairs(raw_map: Any) -> list[tuple[tuple[int, str], list[tuple[int, str]], str, bool]]:
    """Parse preprocessor `explicit_map` (list of `{from, to}` dicts OR `{from: to}` mapping).

    Returns list of `((from_num, from_ins), [(to_num, to_ins), ...], comp_id, explicit_ambiguous)`.
    """
    parsed: list[tuple[tuple[int, str], list[tuple[int, str]], str, bool]] = []
    if isinstance(raw_map, list):
        for row in raw_map:
            if not isinstance(row, Mapping):
                continue
            f_tok = parse_residue_token(
                row.get("from", row.get("src", row.get("source"))),
                row.get("from_ins_code") or row.get("src_ins_code"),
            )
            if f_tok is None:
                continue
            amb = bool(row.get("ambiguous"))
            comp = str(row.get("comp_id") or row.get("residue") or row.get("expected_residue") or "").strip().upper()
            raw_to = row.get("to", row.get("dst", row.get("target")))
            to_ins = row.get("to_ins_code") or row.get("dst_ins_code") or row.get("ins_code") or row.get("insertion_code")
            to_toks: list[tuple[int, str]] = []
            if isinstance(raw_to, list):
                for item in raw_to:
                    t_tok = parse_residue_token(item, to_ins)
                    if t_tok is not None:
                        to_toks.append(t_tok)
                if len(to_toks) > 1:
                    amb = True
            else:
                t_tok = parse_residue_token(raw_to, to_ins)
                if t_tok is not None:
                    to_toks.append(t_tok)
            if to_toks or amb:
                parsed.append((f_tok, to_toks, comp, amb))
    elif isinstance(raw_map, Mapping):
        for k, v in raw_map.items():
            f_tok = parse_residue_token(k)
            if f_tok is None:
                continue
            to_toks = []
            amb = False
            if isinstance(v, list):
                for item in v:
                    t_tok = parse_residue_token(item)
                    if t_tok is not None:
                        to_toks.append(t_tok)
                if len(to_toks) > 1:
                    amb = True
            else:
                t_tok = parse_residue_token(v)
                if t_tok is not None:
                    to_toks.append(t_tok)
            if to_toks or amb:
                parsed.append((f_tok, to_toks, "", amb))
    return parsed


def _extract_numbering_residues(
    chain_id: str,
    numbering: Sequence[Mapping[str, Any]],
    sequence: str,
) -> list[TargetResidue]:
    """Expand `target_spec["numbering"]` entries for `chain_id` into ordered `TargetResidue`s.

    Supports:
      1. Explicit per-residue crosswalk lists (`residues` / `crosswalk`).
      2. Preprocessor non-uniform `explicit_map` (`[{"from": ..., "to": ...}]` or `{from: to}`)
         in BOTH directions (`label -> author` and `author -> label`), preserving insertion codes and gaps.
      3. Uniform / piecewise `offset` + `valid_over` segments in BOTH directions.
    """
    chain_entries = [
        e for e in (numbering or ())
        if isinstance(e, Mapping) and str(e.get("chain") or "").strip() == chain_id
    ]
    if not chain_entries:
        return []

    out: list[TargetResidue] = []
    seen_labels: set[int] = set()
    seen_auth: set[tuple[int, str]] = set()

    # 1) Explicit per-residue crosswalk list inside numbering entries
    for entry in chain_entries:
        explicit = entry.get("residues") or entry.get("crosswalk")
        if isinstance(explicit, list) and explicit:
            for row in explicit:
                if not isinstance(row, Mapping):
                    continue
                anum = row.get("auth_seq_id", row.get("author_number", row.get("author")))
                lnum = row.get("label_seq_id", row.get("label_number", row.get("label")))
                if anum is None and lnum is None:
                    continue
                a_tok = parse_residue_token(anum if anum is not None else lnum, row.get("ins_code") or row.get("insertion_code"))
                if a_tok is None:
                    continue
                auth_i, ins = a_tok
                label_i = int(lnum) if lnum is not None else None
                comp = str(row.get("comp_id") or row.get("residue") or row.get("expected_residue") or "").strip().upper()
                aa1 = comp_to_one_letter(comp)
                if aa1 == "X" and label_i is not None and 1 <= label_i <= len(sequence):
                    aa1 = sequence[label_i - 1]
                    comp = _AA1_TO_3.get(aa1, comp)
                if (auth_i, ins) in seen_auth:
                    continue
                seen_auth.add((auth_i, ins))
                if label_i is not None:
                    seen_labels.add(label_i)
                out.append(TargetResidue(
                    chain_id=chain_id,
                    index=len(out),
                    auth_seq_id=auth_i,
                    ins_code=ins,
                    label_seq_id=label_i,
                    comp_id=comp,
                    one_letter=aa1,
                    source="target_spec_numbering_explicit",
                ))
    if out:
        return out

    # 2) Preprocessor non-uniform `explicit_map` (label <-> author) AND segment/offset rules
    # Store tuples `(label_seq_id, auth_seq_id, ins_code, explicit_comp)`
    label_auth_rows: list[tuple[int, int, str, str]] = []
    for entry in chain_entries:
        from_s = _normalize_scheme(entry.get("from_scheme"), default="label")
        to_s = _normalize_scheme(entry.get("to_scheme"), default="author")
        if not ((from_s == "label" and to_s == "author") or (from_s == "author" and to_s == "label")):
            continue

        raw_emap = entry.get("explicit_map")
        if raw_emap:
            for (f_num, f_ins), to_toks, comp, _amb in _iter_explicit_map_pairs(raw_emap):
                if len(to_toks) != 1:
                    continue
                t_num, t_ins = to_toks[0]
                if from_s == "label" and to_s == "author":
                    l_i, a_i, ins = f_num, t_num, t_ins
                else:
                    a_i, ins, l_i = f_num, f_ins, t_num
                if (a_i, ins) in seen_auth or l_i in seen_labels:
                    continue
                seen_auth.add((a_i, ins))
                seen_labels.add(l_i)
                label_auth_rows.append((l_i, a_i, ins, comp))
            continue

        base_offset = entry.get("offset")
        segs = entry.get("valid_over") or entry.get("segments")
        if isinstance(segs, list) and segs:
            for seg in segs:
                if not isinstance(seg, Mapping):
                    continue
                st = seg.get("start", seg.get("label_start"))
                en = seg.get("end", seg.get("label_end"))
                if st is None or en is None:
                    continue
                seg_off = seg.get("offset", base_offset)
                if seg_off is None and seg.get("author_start") is not None:
                    seg_off = int(seg["author_start"]) - int(st)
                if seg_off is None:
                    continue
                off_i = int(seg_off)
                if from_s == "author" and to_s == "label":
                    # `to = from + offset` -> label = author + off_i
                    for a_i in range(int(st), int(en) + 1):
                        l_i = a_i + off_i
                        if l_i not in seen_labels and (a_i, "") not in seen_auth:
                            seen_labels.add(l_i)
                            seen_auth.add((a_i, ""))
                            label_auth_rows.append((l_i, a_i, "", ""))
                else:
                    for l_i in range(int(st), int(en) + 1):
                        a_i = l_i + off_i
                        if l_i not in seen_labels and (a_i, "") not in seen_auth:
                            seen_labels.add(l_i)
                            seen_auth.add((a_i, ""))
                            label_auth_rows.append((l_i, a_i, "", ""))
        elif base_offset is not None and sequence:
            off_i = int(base_offset)
            if from_s == "author" and to_s == "label":
                # `label = author + offset` => `author = label - offset`
                off_i = -off_i
            for l_i in range(1, len(sequence) + 1):
                a_i = l_i + off_i
                if l_i not in seen_labels and (a_i, "") not in seen_auth:
                    seen_labels.add(l_i)
                    seen_auth.add((a_i, ""))
                    label_auth_rows.append((l_i, a_i, "", ""))

    if not label_auth_rows:
        return []

    label_auth_rows.sort(key=lambda row: row[0])
    # Distinguish observed-only sequence (`len(seq) == len(pairs)`) vs full-length sequence indexed by label_seq_id
    seq_matches_count = bool(sequence) and len(sequence) == len(label_auth_rows)
    max_lbl = label_auth_rows[-1][0]
    seq_covers_labels = bool(sequence) and len(sequence) >= max_lbl

    for idx, (l_i, a_i, ins, explicit_comp) in enumerate(label_auth_rows):
        aa1 = comp_to_one_letter(explicit_comp) if explicit_comp else "X"
        if aa1 == "X":
            if seq_matches_count:
                aa1 = sequence[idx]
            elif seq_covers_labels and l_i >= 1:
                aa1 = sequence[l_i - 1]
        comp = explicit_comp or _AA1_TO_3.get(aa1, "")
        out.append(TargetResidue(
            chain_id=chain_id,
            index=idx,
            auth_seq_id=a_i,
            ins_code=ins,
            label_seq_id=l_i,
            comp_id=comp,
            one_letter=aa1,
            source="target_spec_numbering",
        ))
    return out


def _attach_auxiliary_scheme_maps(
    tmap: TargetChainMap,
    numbering: Sequence[Mapping[str, Any]],
) -> TargetChainMap:
    """Populate `uniprot`, `imgt`, and other auxiliary scheme crosswalks on `tmap` in either direction."""
    chain_entries = [
        e for e in (numbering or ())
        if isinstance(e, Mapping) and str(e.get("chain") or "").strip() == tmap.chain_id
    ]
    if not chain_entries:
        return tmap

    def _lookup_anchor(anchor_scheme: str, tok: tuple[int, str]) -> list[TargetResidue]:
        num, ins = tok
        if anchor_scheme == "author":
            r = tmap.by_auth(num, ins)
            if r is not None:
                return [r]
            if not ins:
                return [x for x in tmap.residues if x.auth_seq_id == num]
            return []
        if anchor_scheme == "label":
            r = tmap.by_label(num)
            return [r] if r is not None else []
        return list((tmap.scheme_maps.get(anchor_scheme) or {}).get(tok) or ())

    def _record(ext_scheme: str, ext_tok: tuple[int, str], targets: list[TargetResidue], amb: bool) -> None:
        if amb:
            tmap.ambiguous_scheme_keys.setdefault(ext_scheme, set()).add(ext_tok)
        if not targets:
            return
        bucket = tmap.scheme_maps.setdefault(ext_scheme, {}).setdefault(ext_tok, [])
        existing_idx = {r.index for r in bucket}
        for r in targets:
            if r.index not in existing_idx:
                bucket.append(r)
                existing_idx.add(r.index)

    # Two passes so transitive mappings (e.g., imgt -> uniprot -> author) also resolve if present
    for _pass in range(2):
        for entry in chain_entries:
            from_s = _normalize_scheme(entry.get("from_scheme"), default="label")
            to_s = _normalize_scheme(entry.get("to_scheme"), default="author")
            if {from_s, to_s} <= {"author", "label"}:
                continue

            # Determine which side is external scheme and which side is anchored in tmap
            # Note: either `from_s` is external (e.g. uniprot -> author/label) OR `to_s` is external (author/label -> uniprot)
            raw_emap = entry.get("explicit_map")
            if raw_emap:
                for f_tok, to_toks, _comp, amb in _iter_explicit_map_pairs(raw_emap):
                    if from_s not in ("author", "label") and to_s in ("author", "label", *tmap.scheme_maps):
                        targets = [r for t in to_toks for r in _lookup_anchor(to_s, t)]
                        _record(from_s, f_tok, targets, amb or len(to_toks) > 1)
                    elif to_s not in ("author", "label") and from_s in ("author", "label", *tmap.scheme_maps):
                        anchors = _lookup_anchor(from_s, f_tok)
                        for t_tok in to_toks:
                            _record(to_s, t_tok, anchors, amb)
                continue

            # Check per-residue explicit crosswalk rows containing `uniprot` / `imgt` fields
            explicit_rows = entry.get("residues") or entry.get("crosswalk")
            if isinstance(explicit_rows, list) and explicit_rows:
                for row in explicit_rows:
                    if not isinstance(row, Mapping):
                        continue
                    ext_s = from_s if from_s not in ("author", "label") else to_s
                    ext_tok = parse_residue_token(row.get(ext_s) or row.get(f"{ext_s}_number") or row.get(f"{ext_s}_seq_id"))
                    if ext_tok is None:
                        continue
                    anc_targets: list[TargetResidue] = []
                    anum = row.get("auth_seq_id", row.get("author_number", row.get("author")))
                    lnum = row.get("label_seq_id", row.get("label_number", row.get("label")))
                    if anum is not None:
                        at = parse_residue_token(anum, row.get("ins_code") or row.get("insertion_code"))
                        if at is not None:
                            anc_targets = _lookup_anchor("author", at)
                    elif lnum is not None:
                        lt = parse_residue_token(lnum)
                        if lt is not None:
                            anc_targets = _lookup_anchor("label", lt)
                    _record(ext_s, ext_tok, anc_targets, bool(row.get("ambiguous")))
                continue

            # Offset / valid_over segments
            base_offset = entry.get("offset")
            segs = entry.get("valid_over") or entry.get("segments")
            if isinstance(segs, list) and segs:
                for seg in segs:
                    if not isinstance(seg, Mapping):
                        continue
                    st = seg.get("start")
                    en = seg.get("end")
                    seg_off = seg.get("offset", base_offset)
                    if st is None or en is None or seg_off is None:
                        continue
                    off_i = int(seg_off)
                    if from_s not in ("author", "label") and to_s in ("author", "label", *tmap.scheme_maps):
                        for u_i in range(int(st), int(en) + 1):
                            targets = _lookup_anchor(to_s, (u_i + off_i, ""))
                            _record(from_s, (u_i, ""), targets, False)
                    elif to_s not in ("author", "label") and from_s in ("author", "label", *tmap.scheme_maps):
                        for a_i in range(int(st), int(en) + 1):
                            anchors = _lookup_anchor(from_s, (a_i, ""))
                            _record(to_s, (a_i + off_i, ""), anchors, False)
            elif base_offset is not None:
                off_i = int(base_offset)
                if from_s not in ("author", "label") and to_s in ("author", "label"):
                    for r in tmap.residues:
                        anc_num = r.auth_seq_id if to_s == "author" else r.label_seq_id
                        if anc_num is not None:
                            _record(from_s, (anc_num - off_i, r.ins_code if to_s == "author" else ""), [r], False)
                elif to_s not in ("author", "label") and from_s in ("author", "label"):
                    for r in tmap.residues:
                        anc_num = r.auth_seq_id if from_s == "author" else r.label_seq_id
                        if anc_num is not None:
                            _record(to_s, (anc_num + off_i, r.ins_code if from_s == "author" else ""), [r], False)
    return tmap


def build_target_chain_map(
    chain_id: str,
    *,
    target_spec: Mapping[str, Any] | None = None,
    reference_structure: ParsedStructure | None = None,
    crosswalk: Sequence[Mapping[str, Any]] | None = None,
) -> TargetChainMap | None:
    """Build the authoritative per-residue map for a target chain.

    Priority:
      1. Bound `reference_structure` (e.g., `prepared-target.cif`) — preserves exact
         `(auth_seq_id, ins_code, label_seq_id, comp_id)` including negative numbers,
         insertion codes, and real internal missing-residue gaps.
      2. `target_spec["entities"]` + `target_spec["numbering"]`.
      3. Explicit `crosswalk` rows (legacy callers).
    """
    cid = str(chain_id or "").strip()
    if not cid:
        return None

    # 1) Authoritative reference structure (e.g. prepared-target.cif)
    if reference_structure is not None:
        ref_ch = reference_structure.chain(cid)
        if ref_ch is not None and ref_ch.residues:
            # Optional numbering table only used to fill missing label_seq_id on PDB inputs
            auth_to_label_hint: dict[tuple[int, str], int] = {}
            if isinstance(target_spec, Mapping) and target_spec.get("numbering"):
                ent_seq = ""
                for ent in target_spec.get("entities") or ():
                    if isinstance(ent, Mapping) and str(ent.get("chain") or "").strip() == cid:
                        ent_seq = str(ent.get("sequence") or "").strip().upper()
                        break
                for tr in _extract_numbering_residues(cid, target_spec.get("numbering") or (), ent_seq):
                    if tr.label_seq_id is not None:
                        auth_to_label_hint[tr.auth_key] = tr.label_seq_id

            residues: list[TargetResidue] = []
            for idx, rr in enumerate(ref_ch.residues):
                ins = normalize_ins_code(rr.ins_code)
                lbl = rr.label_seq_id
                if reference_structure.format == "pdb" and (rr.auth_seq_id, ins) in auth_to_label_hint:
                    lbl = auth_to_label_hint[(rr.auth_seq_id, ins)]
                residues.append(TargetResidue(
                    chain_id=ref_ch.chain_id,
                    index=idx,
                    auth_seq_id=int(rr.auth_seq_id),
                    ins_code=ins,
                    label_seq_id=int(lbl) if lbl is not None else None,
                    comp_id=rr.comp_id.upper(),
                    one_letter=comp_to_one_letter(rr.comp_id),
                    source="reference_structure",
                ))
            tmap_ref = TargetChainMap(
                chain_id=ref_ch.chain_id,
                residues=residues,
                has_author_numbers=True,
                has_chemical_identities=any(r.one_letter != "X" for r in residues),
                source="reference_structure",
            )
            if isinstance(target_spec, Mapping) and target_spec.get("numbering"):
                _attach_auxiliary_scheme_maps(tmap_ref, target_spec.get("numbering") or ())
            return tmap_ref

    # 2) target_spec entities + numbering
    if isinstance(target_spec, Mapping):
        ent_seq = ""
        for ent in target_spec.get("entities") or ():
            if not isinstance(ent, Mapping):
                continue
            ec = str(ent.get("chain") or "").strip()
            el = str(ent.get("label_asym_id") or "").strip()
            if ec == cid or el == cid:
                ent_seq = str(ent.get("sequence") or "").strip().upper()
                break
        numbering = target_spec.get("numbering") or ()
        num_rows = _extract_numbering_residues(cid, numbering, ent_seq)
        if num_rows:
            tmap_num = TargetChainMap(
                chain_id=cid,
                residues=num_rows,
                has_author_numbers=True,
                has_chemical_identities=any(r.one_letter != "X" for r in num_rows),
                source="target_spec_numbering",
            )
            return _attach_auxiliary_scheme_maps(tmap_num, numbering)
        if ent_seq:
            residues = [
                TargetResidue(
                    chain_id=cid,
                    index=idx,
                    auth_seq_id=idx + 1,
                    ins_code="",
                    label_seq_id=idx + 1,
                    comp_id=_AA1_TO_3.get(aa, ""),
                    one_letter=aa,
                    source="target_spec_sequence_only",
                )
                for idx, aa in enumerate(ent_seq)
            ]
            tmap_seq = TargetChainMap(
                chain_id=cid,
                residues=residues,
                has_author_numbers=False,
                has_chemical_identities=True,
                source="target_spec_sequence_only",
            )
            return _attach_auxiliary_scheme_maps(tmap_seq, numbering)

    # 3) Explicit crosswalk rows (legacy callers)
    if crosswalk:
        rows_cw: list[TargetResidue] = []
        parsed_rows: list[tuple[int | None, int, str, str, str]] = []
        for row in crosswalk:
            if not isinstance(row, Mapping):
                continue
            rch = row.get("chain")
            if rch is not None and str(rch).strip() and str(rch).strip() != cid:
                continue
            anum = row.get("auth_seq_id", row.get("author_number", row.get("author")))
            lnum = row.get("label_seq_id", row.get("label_number", row.get("label")))
            if anum is None and lnum is None:
                continue
            auth_i = int(anum) if anum is not None else int(lnum)
            label_i = int(lnum) if lnum is not None else None
            ins = normalize_ins_code(row.get("ins_code") or row.get("insertion_code"))
            comp = str(row.get("comp_id") or row.get("expected_residue") or row.get("residue") or "").strip().upper()
            aa1 = comp_to_one_letter(comp)
            parsed_rows.append((label_i, auth_i, ins, comp, aa1))
        if parsed_rows:
            parsed_rows.sort(key=lambda x: (x[0] is None, x[0] if x[0] is not None else x[1], x[1], x[2]))
            for idx, (label_i, auth_i, ins, comp, aa1) in enumerate(parsed_rows):
                rows_cw.append(TargetResidue(
                    chain_id=cid,
                    index=idx,
                    auth_seq_id=auth_i,
                    ins_code=ins,
                    label_seq_id=label_i,
                    comp_id=comp,
                    one_letter=aa1,
                    source="crosswalk",
                ))
            return TargetChainMap(
                chain_id=cid,
                residues=rows_cw,
                has_author_numbers=True,
                has_chemical_identities=any(r.one_letter != "X" for r in rows_cw),
                source="crosswalk",
            )

    return None


def _affine_nw_exact_unique(
    target_res: Sequence[TargetResidue],
    obs_res: Sequence[ResidueRecord],
) -> tuple[dict[int, ResidueMappingEntry], float, int]:
    """Exact affine-gap Needleman–Wunsch with forward/backward optimality verification.

    Returns `(entries_by_target_index, identity_fraction, aligned_pair_count)`.
    Guarantees:
    - A target residue is `RESOLVED` ONLY if EVERY globally optimal alignment pairs it
      with the exact same observed residue `j` (never gapped, never tied with another `j`)
      AND chemical identity is compatible.
    - If gapped on all optimal paths -> `UNRESOLVED_MISSING`.
    - If uniquely paired with an incompatible residue -> `UNRESOLVED_CONFLICT`.
    - If tied across multiple observed positions or between match and gap -> `UNRESOLVED_AMBIGUOUS`.
    """
    n = len(target_res)
    m = len(obs_res)
    if n == 0:
        return {}, 1.0, 0
    if m == 0:
        return (
            {
                tr.index: ResidueMappingEntry(tr.index, tr, None, "UNRESOLVED_MISSING", "empty observed chain")
                for tr in target_res
            },
            0.0,
            0,
        )

    # Fast path 1: exact equal-length compatible sequence (O(N))
    if n == m and all(
        tr.one_letter != "X" and aa_compatible(tr.comp_id or tr.one_letter, ob.comp_id, ob.one_letter)
        for tr, ob in zip(target_res, obs_res)
    ):
        entries = {
            tr.index: ResidueMappingEntry(tr.index, tr, ob, "RESOLVED", "exact_full_length_sequence_match")
            for tr, ob in zip(target_res, obs_res)
        }
        return entries, 1.0, n

    MATCH = 4
    MISMATCH = -5
    GAP_OPEN = -6
    GAP_EXT = -1
    NEG_INF = -10**12

    t_comp = [tr.comp_id or tr.one_letter for tr in target_res]
    o_comp = [ob.comp_id for ob in obs_res]
    o_aa1 = [ob.one_letter for ob in obs_res]

    # Precompute compatibility matrix rows (n x m)
    compat: list[list[bool]] = [
        [
            (target_res[i].one_letter != "X" and aa_compatible(t_comp[i], o_comp[j], o_aa1[j]))
            for j in range(m)
        ]
        for i in range(n)
    ]

    # Forward DP: arrays of shape (n+1) x (m+1)
    fM = [[NEG_INF] * (m + 1) for _ in range(n + 1)]
    fIx = [[NEG_INF] * (m + 1) for _ in range(n + 1)]
    fIy = [[NEG_INF] * (m + 1) for _ in range(n + 1)]
    fM[0][0] = 0
    for i in range(1, n + 1):
        fIx[i][0] = GAP_OPEN + i * GAP_EXT
    for j in range(1, m + 1):
        fIy[0][j] = GAP_OPEN + j * GAP_EXT

    open_ext = GAP_OPEN + GAP_EXT
    for i in range(1, n + 1):
        crow = compat[i - 1]
        fM_i, fIx_i, fIy_i = fM[i], fIx[i], fIy[i]
        fM_p, fIx_p, fIy_p = fM[i - 1], fIx[i - 1], fIy[i - 1]
        for j in range(1, m + 1):
            prev_best = fM_p[j - 1]
            if fIx_p[j - 1] > prev_best:
                prev_best = fIx_p[j - 1]
            if fIy_p[j - 1] > prev_best:
                prev_best = fIy_p[j - 1]
            fM_i[j] = prev_best + (MATCH if crow[j - 1] else MISMATCH)

            # Ix: consume target[i-1], gap in obs
            ix1 = fM_p[j] + open_ext
            ix2 = fIx_p[j] + GAP_EXT
            ix3 = fIy_p[j] + open_ext
            fIx_i[j] = ix1 if ix1 >= ix2 and ix1 >= ix3 else (ix2 if ix2 >= ix3 else ix3)

            # Iy: gap in target, consume obs[j-1]
            iy1 = fM_i[j - 1] + open_ext
            iy2 = fIy_i[j - 1] + GAP_EXT
            iy3 = fIx_i[j - 1] + open_ext
            fIy_i[j] = iy1 if iy1 >= iy2 and iy1 >= iy3 else (iy2 if iy2 >= iy3 else iy3)

    best_score = max(fM[n][m], fIx[n][m], fIy[n][m])

    # Backward DP: optimal suffix score starting from (i, j) in state M / Ix / Iy
    bM = [[NEG_INF] * (m + 1) for _ in range(n + 1)]
    bIx = [[NEG_INF] * (m + 1) for _ in range(n + 1)]
    bIy = [[NEG_INF] * (m + 1) for _ in range(n + 1)]
    bM[n][m] = 0
    bIx[n][m] = 0
    bIy[n][m] = 0
    for i in range(n - 1, -1, -1):
        # Only Ix transitions possible along j = m
        bIx[i][m] = GAP_EXT + bIx[i + 1][m]
        bM[i][m] = open_ext + bIx[i + 1][m]
        bIy[i][m] = open_ext + bIx[i + 1][m]
    for j in range(m - 1, -1, -1):
        # Only Iy transitions possible along i = n
        bIy[n][j] = GAP_EXT + bIy[n][j + 1]
        bM[n][j] = open_ext + bIy[n][j + 1]
        bIx[n][j] = open_ext + bIy[n][j + 1]

    for i in range(n - 1, -1, -1):
        crow = compat[i]
        bM_i, bIx_i, bIy_i = bM[i], bIx[i], bIy[i]
        bM_n, bIx_n = bM[i + 1], bIx[i + 1]
        for j in range(m - 1, -1, -1):
            step_m = (MATCH if crow[j] else MISMATCH) + bM_n[j + 1]
            step_ix_open = open_ext + bIx_n[j]
            step_ix_ext = GAP_EXT + bIx_n[j]
            step_iy_open = open_ext + bIy_i[j + 1]
            step_iy_ext = GAP_EXT + bIy_i[j + 1]

            bM_i[j] = step_m if step_m >= step_ix_open and step_m >= step_iy_open else (
                step_ix_open if step_ix_open >= step_iy_open else step_iy_open
            )
            bIx_i[j] = step_m if step_m >= step_ix_ext and step_m >= step_iy_open else (
                step_ix_ext if step_ix_ext >= step_iy_open else step_iy_open
            )
            bIy_i[j] = step_m if step_m >= step_ix_open and step_m >= step_iy_ext else (
                step_ix_open if step_ix_open >= step_iy_ext else step_iy_ext
            )

    entries: dict[int, ResidueMappingEntry] = {}
    matched_identities = 0
    aligned_pairs = 0
    obs_claims: dict[int, list[int]] = {}

    for i, tr in enumerate(target_res):
        opt_j = [j for j in range(m) if fM[i + 1][j + 1] + bM[i + 1][j + 1] == best_score]
        opt_gap = any(fIx[i + 1][j] + bIx[i + 1][j] == best_score for j in range(m + 1))

        if len(opt_j) == 1 and not opt_gap:
            j = opt_j[0]
            ob = obs_res[j]
            aligned_pairs += 1
            if compat[i][j]:
                matched_identities += 1
                entries[tr.index] = ResidueMappingEntry(tr.index, tr, ob, "RESOLVED", "unique_optimal_alignment")
                obs_claims.setdefault(j, []).append(tr.index)
            else:
                entries[tr.index] = ResidueMappingEntry(
                    tr.index,
                    tr,
                    ob,
                    "UNRESOLVED_CONFLICT",
                    f"aligned residue mismatch: expected {tr.comp_id or tr.one_letter}, got {ob.comp_id}",
                )
        elif len(opt_j) == 0 and opt_gap:
            entries[tr.index] = ResidueMappingEntry(
                tr.index, tr, None, "UNRESOLVED_MISSING", "residue absent (aligned to gap) in observed chain"
            )
        else:
            entries[tr.index] = ResidueMappingEntry(
                tr.index,
                tr,
                None,
                "UNRESOLVED_AMBIGUOUS",
                f"multiple optimal alignment placements (obs_indices={opt_j}, gap_possible={opt_gap})",
            )

    # Guard against any 2 target indices claiming the same observed index
    for j, t_indices in obs_claims.items():
        if len(t_indices) > 1:
            for ti in t_indices:
                tr = target_res[ti]
                entries[ti] = ResidueMappingEntry(
                    ti, tr, None, "UNRESOLVED_AMBIGUOUS", f"duplicate observed target claim on index {j}"
                )

    denom = max(1, min(n, m))
    identity_frac = matched_identities / denom
    # Fail closed if whole-chain alignment identity is too low (unrelated receptor sequence!)
    min_id_req = 0.80 if min(n, m) >= 10 else 0.70
    if identity_frac < min_id_req:
        entries = {
            tr.index: ResidueMappingEntry(
                tr.index,
                tr,
                None,
                "UNRESOLVED_SEQUENCE_MISMATCH",
                f"whole-chain alignment identity {identity_frac:.3f} below threshold {min_id_req:.2f}",
            )
            for tr in target_res
        }
    return entries, identity_frac, aligned_pairs


def map_target_to_observed_chain(
    target_map: TargetChainMap,
    observed_chain: ChainRecord,
) -> ChainAlignmentResult:
    """Align a canonical `TargetChainMap` onto an observed/predicted `ChainRecord`.

    Never decides based on whether numbering starts at 1. Evaluates exact whole-chain
    `(auth_seq_id, ins_code)` + chemical-identity agreement first; when the model
    renumbered or altered residue numbering (e.g. Protenix 1..N or squashed gaps),
    uses gap-aware exact whole-chain sequence alignment.
    """
    obs_res = observed_chain.residues
    obs_by_auth_ins: dict[tuple[int, str], ResidueRecord] = {}
    obs_auth_collisions: set[tuple[int, str]] = set()
    for rr in obs_res:
        key = (rr.auth_seq_id, normalize_ins_code(rr.ins_code))
        if key in obs_by_auth_ins:
            obs_auth_collisions.add(key)
        else:
            obs_by_auth_ins[key] = rr

    obs_by_label: dict[int, ResidueRecord] = {rr.label_seq_id: rr for rr in obs_res}

    # 1) Whole-chain direct `(auth_seq_id, ins_code)` + chemical-identity check
    if target_map.has_author_numbers and target_map.residues and not obs_auth_collisions:
        direct_present = 0
        direct_aa_checked = 0
        direct_aa_matched = 0
        for tr in target_map.residues:
            ob = obs_by_auth_ins.get(tr.auth_key)
            if ob is None:
                continue
            direct_present += 1
            if tr.one_letter != "X":
                direct_aa_checked += 1
                if aa_compatible(tr.comp_id or tr.one_letter, ob.comp_id, ob.one_letter):
                    direct_aa_matched += 1

        # Direct author numbering is accepted ONLY if:
        # - For chains with chemical identities: substantial overlap AND near-perfect AA identity
        #   across ALL overlapping residues (no silent shifted-chain collision!), AND not beaten
        #   by a full-chain shifted sequence alignment.
        if target_map.has_chemical_identities and direct_aa_checked > 0:
            aa_rate = direct_aa_matched / direct_aa_checked
            cov_rate = direct_present / max(1, min(target_map.length, len(obs_res)))
            exact_small = (direct_aa_checked < 10 and direct_aa_matched == direct_aa_checked and cov_rate >= 0.8)
            strong_direct = (direct_aa_checked >= 10 and aa_rate >= 0.95 and cov_rate >= 0.80)
            if exact_small or strong_direct:
                # If direct coverage is not 100% of min(N, M), check whether sequence alignment
                # explains strictly more residues (e.g. a starts-at-1 chain whose internal gap was squashed!)
                use_direct = True
                if cov_rate < 1.0 or aa_rate < 1.0:
                    nw_entries, nw_id, nw_pairs = _affine_nw_exact_unique(target_map.residues, obs_res)
                    nw_resolved = sum(1 for e in nw_entries.values() if e.status == "RESOLVED")
                    if nw_resolved > direct_aa_matched:
                        return ChainAlignmentResult(
                            strategy="sequence_alignment",
                            target_map=target_map,
                            entries=nw_entries,
                            identity_fraction=nw_id,
                            aligned_pairs=nw_pairs,
                        )
                if use_direct:
                    entries: dict[int, ResidueMappingEntry] = {}
                    for tr in target_map.residues:
                        ob = obs_by_auth_ins.get(tr.auth_key)
                        if ob is None:
                            entries[tr.index] = ResidueMappingEntry(
                                tr.index, tr, None, "UNRESOLVED_MISSING", "author residue absent from observed chain"
                            )
                        elif tr.one_letter != "X" and not aa_compatible(tr.comp_id or tr.one_letter, ob.comp_id, ob.one_letter):
                            entries[tr.index] = ResidueMappingEntry(
                                tr.index,
                                tr,
                                ob,
                                "UNRESOLVED_CONFLICT",
                                f"author residue {tr.auth_seq_id}{tr.ins_code} expected {tr.comp_id or tr.one_letter}, got {ob.comp_id}",
                            )
                        else:
                            entries[tr.index] = ResidueMappingEntry(
                                tr.index, tr, ob, "RESOLVED", "direct_author_match"
                            )
                    return ChainAlignmentResult(
                        strategy="direct_author",
                        target_map=target_map,
                        entries=entries,
                        identity_fraction=aa_rate,
                        aligned_pairs=direct_present,
                    )

    # 2) Gap-aware whole-chain sequence alignment when chemical identities are known
    if target_map.has_chemical_identities and target_map.residues and obs_res:
        # Check if sparse crosswalk only (e.g. 6 hotspot rows vs 119-residue chain): NW global alignment
        # on 6 non-contiguous residues vs 119 residues is NOT meaningful; handle sparse crosswalk below!
        is_sparse_crosswalk = (
            target_map.source == "crosswalk" and target_map.length < len(obs_res) * 0.5
        )
        if not is_sparse_crosswalk:
            nw_entries, nw_id, nw_pairs = _affine_nw_exact_unique(target_map.residues, obs_res)
            strategy = (
                "exact_sequence_bijection"
                if (target_map.length == len(obs_res) and nw_id == 1.0)
                else "sequence_alignment"
            )
            return ChainAlignmentResult(
                strategy=strategy,
                target_map=target_map,
                entries=nw_entries,
                identity_fraction=nw_id,
                aligned_pairs=nw_pairs,
            )

    # 3) Sparse / identity-free crosswalk fallback (uniform chain-wide scheme selection, NEVER per-residue flip-flop)
    if target_map.residues:
        has_nonzero_offset = any(
            tr.label_seq_id is not None and tr.label_seq_id != tr.auth_seq_id
            for tr in target_map.residues
        )
        obs_all_auth_eq_label = bool(obs_res) and all(r.auth_seq_id == r.label_seq_id for r in obs_res)

        auth_hits = 0
        auth_aa_ok = 0
        label_hits = 0
        label_aa_ok = 0
        for tr in target_map.residues:
            oa = obs_by_auth_ins.get(tr.auth_key)
            if oa is not None:
                auth_hits += 1
                if tr.one_letter == "X" or aa_compatible(tr.comp_id or tr.one_letter, oa.comp_id, oa.one_letter):
                    auth_aa_ok += 1
            if tr.label_seq_id is not None and tr.label_seq_id in obs_by_label:
                ol = obs_by_label[tr.label_seq_id]
                label_hits += 1
                if tr.one_letter == "X" or aa_compatible(tr.comp_id or tr.one_letter, ol.comp_id, ol.one_letter):
                    label_aa_ok += 1

        # Prefer uniform crosswalk label lookup when crosswalk has non-zero offset AND observed
        # chain uses label numbering (or label lookup strictly improves chemical-identity matches)
        use_label = False
        if label_hits > 0:
            if label_aa_ok > auth_aa_ok:
                use_label = True
            elif has_nonzero_offset and obs_all_auth_eq_label and label_aa_ok >= auth_aa_ok:
                use_label = True

        entries = {}
        strategy = "crosswalk_label" if use_label else "direct_author"
        for tr in target_map.residues:
            ob = (obs_by_label.get(tr.label_seq_id) if (use_label and tr.label_seq_id is not None) else obs_by_auth_ins.get(tr.auth_key))
            if ob is None:
                entries[tr.index] = ResidueMappingEntry(tr.index, tr, None, "UNRESOLVED_MISSING", f"{strategy}: absent")
            elif tr.one_letter != "X" and not aa_compatible(tr.comp_id or tr.one_letter, ob.comp_id, ob.one_letter):
                entries[tr.index] = ResidueMappingEntry(
                    tr.index, tr, ob, "UNRESOLVED_CONFLICT",
                    f"{strategy}: expected {tr.comp_id or tr.one_letter}, got {ob.comp_id}",
                )
            else:
                entries[tr.index] = ResidueMappingEntry(tr.index, tr, ob, "RESOLVED", strategy)
        return ChainAlignmentResult(
            strategy=strategy,
            target_map=target_map,
            entries=entries,
            identity_fraction=(label_aa_ok / max(1, label_hits)) if use_label else (auth_aa_ok / max(1, auth_hits)),
            aligned_pairs=label_hits if use_label else auth_hits,
        )

    return ChainAlignmentResult(strategy="unresolved", target_map=target_map, entries={})


def resolve_hotspots_on_chain(
    observed_chain: ChainRecord,
    hotspots: Sequence[Mapping[str, Any]],
    *,
    target_spec: Mapping[str, Any] | None = None,
    reference_structure: ParsedStructure | None = None,
    crosswalk: Sequence[Mapping[str, Any]] | None = None,
    target_chain_map: TargetChainMap | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Resolve declared hotspot specifications onto `observed_chain` via the unified resolver.

    Returns `(resolved_items, strategy)`. Each item contains:
    - `hotspot`: original spec mapping
    - `declared_number`: int | None
    - `declared_ins_code`: str
    - `expected_residue`: str | None
    - `target_residue`: TargetResidue | None
    - `observed_residue`: ResidueRecord | None
    - `status`: `RESOLVED` | `UNRESOLVED_MISSING` | `UNRESOLVED_CONFLICT` | `UNRESOLVED_AMBIGUOUS` | `UNRESOLVED_SEQUENCE_MISMATCH` | `UNRESOLVED_INVALID`
    - `note`: str
    """
    tmap = target_chain_map or build_target_chain_map(
        observed_chain.chain_id,
        target_spec=target_spec,
        reference_structure=reference_structure,
        crosswalk=crosswalk,
    )

    if tmap is None:
        # No TargetSpec / reference_structure / crosswalk supplied: direct author/label lookup on observed chain
        # preserving insertion codes and verifying expected_residue strictly.
        obs_by_auth_ins = {(r.auth_seq_id, normalize_ins_code(r.ins_code)): r for r in observed_chain.residues}
        obs_by_label = {r.label_seq_id: r for r in observed_chain.residues}
        results: list[dict[str, Any]] = []
        claimed_physical: dict[int, tuple[str, int, str]] = {}
        for hs in hotspots:
            hs_chain = hs.get("chain")
            if hs_chain is not None and str(hs_chain).strip() and str(hs_chain).strip() not in (
                observed_chain.chain_id,
                observed_chain.label_asym_id,
            ):
                continue
            raw_num = hs.get("number", hs.get("auth_seq_id", hs.get("residue_number")))
            if raw_num is None and hs.get("label_seq_id") is not None:
                raw_num = hs.get("label_seq_id")
            parsed_tok = parse_residue_token(raw_num, hs.get("ins_code") or hs.get("insertion_code"))
            if parsed_tok is None:
                continue
            num, ins = parsed_tok
            expected = str(hs.get("expected_residue") or hs.get("comp_id") or "").strip().upper() or None
            default_scheme = (
                "label"
                if ("label_seq_id" in hs and "number" not in hs and "auth_seq_id" not in hs and "scheme" not in hs)
                else "author"
            )
            scheme = _normalize_scheme(hs.get("scheme"), default=default_scheme)
            duplicate_phys = False
            if scheme not in ("author", "label"):
                ob = None
                status, note = "UNRESOLVED_MISSING", f"no {scheme} numbering mapping available"
            else:
                ob = obs_by_label.get(num) if scheme == "label" else obs_by_auth_ins.get((num, ins))
                if ob is None:
                    status, note = "UNRESOLVED_MISSING", "residue absent in observed chain"
                elif expected and not aa_compatible(expected, ob.comp_id, ob.one_letter):
                    status, note = "UNRESOLVED_CONFLICT", f"expected {expected}, got {ob.comp_id}"
                    ob = None
                elif ob.index in claimed_physical:
                    prev_scheme, prev_num, prev_ins = claimed_physical[ob.index]
                    # Same physical residue specified via both author & label (or repeated) -> deduplicate (count once!)
                    duplicate_phys = True
                    status = "RESOLVED"
                    note = (
                        f"duplicate specification of physical residue {observed_chain.chain_id}:{ob.auth_seq_id}"
                        f"{normalize_ins_code(ob.ins_code)} (already counted via {prev_scheme}:{prev_num}{prev_ins})"
                    )
                else:
                    claimed_physical[ob.index] = (scheme, num, ins)
                    status, note = "RESOLVED", "direct_no_target_map"
            results.append({
                "hotspot": hs,
                "declared_chain": observed_chain.chain_id,
                "declared_scheme": scheme,
                "declared_number": num,
                "declared_ins_code": ins,
                "expected_residue": expected,
                "target_residue": None,
                "observed_residue": ob,
                "physical_residue_key": (observed_chain.chain_id, ob.index) if ob is not None else None,
                "duplicate_of_physical_residue": duplicate_phys,
                "counted_for_hits": bool(status == "RESOLVED" and ob is not None and not duplicate_phys),
                "status": status,
                "note": note,
            })
        return results, "direct_no_target_map"

    alignment = map_target_to_observed_chain(tmap, observed_chain)
    results = []
    claimed_obs_indices: dict[int, tuple[tuple[int, str], str]] = {}

    for hs in hotspots:
        raw_num = hs.get("number", hs.get("auth_seq_id", hs.get("residue_number")))
        if raw_num is None and hs.get("label_seq_id") is not None:
            raw_num = hs.get("label_seq_id")
        parsed_tok = parse_residue_token(raw_num, hs.get("ins_code") or hs.get("insertion_code"))
        if parsed_tok is None:
            continue
        num, ins = parsed_tok
        expected = str(hs.get("expected_residue") or hs.get("comp_id") or "").strip().upper() or None
        default_scheme = (
            "label"
            if ("label_seq_id" in hs and "number" not in hs and "auth_seq_id" not in hs and "scheme" not in hs)
            else "author"
        )
        scheme = _normalize_scheme(hs.get("scheme"), default=default_scheme)

        # Skip hotspots declared for a different chain
        hs_chain = hs.get("chain")
        if hs_chain is not None and str(hs_chain).strip() and str(hs_chain).strip() not in (
            observed_chain.chain_id,
            observed_chain.label_asym_id,
            tmap.chain_id,
        ):
            continue

        tres, tstatus = tmap.resolve_spec_residue(hs)
        if tres is None:
            results.append({
                "hotspot": hs,
                "declared_chain": observed_chain.chain_id,
                "declared_scheme": scheme,
                "declared_number": num,
                "declared_ins_code": ins,
                "expected_residue": expected,
                "target_residue": None,
                "observed_residue": None,
                "physical_residue_key": None,
                "duplicate_of_physical_residue": False,
                "counted_for_hits": False,
                "status": tstatus,
                "note": f"target_spec {scheme} residue lookup failed ({tstatus})",
            })
            continue

        entry = alignment.for_target(tres)
        ob = entry.observed_residue
        status = entry.status
        note = entry.note
        duplicate_phys = False

        if status == "RESOLVED" and ob is not None:
            if expected and not aa_compatible(expected, ob.comp_id, ob.one_letter):
                status = "UNRESOLVED_CONFLICT"
                note = f"mapped residue {ob.auth_seq_id}{normalize_ins_code(ob.ins_code)} is {ob.comp_id}, expected {expected}"
                ob = None
            elif ob.index in claimed_obs_indices:
                prev_auth_key, prev_desc = claimed_obs_indices[ob.index]
                if prev_auth_key != tres.auth_key:
                    # Two distinct target hotspots collided onto the exact same observed residue!
                    status = "UNRESOLVED_AMBIGUOUS"
                    note = f"collision: observed residue index {ob.index} already claimed by target {prev_auth_key}"
                    ob = None
                else:
                    # Exact same physical target residue referenced again (e.g. author=46 + label=48):
                    # resolve transparently but count ONLY ONCE!
                    duplicate_phys = True
                    note = (
                        f"duplicate specification of physical residue {observed_chain.chain_id}:"
                        f"{tres.auth_seq_id}{tres.ins_code} (already counted via {prev_desc})"
                    )
            else:
                claimed_obs_indices[ob.index] = (tres.auth_key, f"{scheme}:{num}{ins}")

        results.append({
            "hotspot": hs,
            "declared_chain": observed_chain.chain_id,
            "declared_scheme": scheme,
            "declared_number": num,
            "declared_ins_code": ins,
            "expected_residue": expected or (tres.comp_id or None),
            "target_residue": tres,
            "observed_residue": ob,
            "physical_residue_key": (observed_chain.chain_id, ob.index) if ob is not None else None,
            "duplicate_of_physical_residue": duplicate_phys,
            "counted_for_hits": bool(status == "RESOLVED" and ob is not None and not duplicate_phys),
            "status": status,
            "note": note,
        })

    return results, alignment.strategy


def resolve_hotspots_on_structure(
    struct: ParsedStructure,
    default_receptor_chain_id: str | None,
    hotspots: Sequence[Mapping[str, Any]],
    *,
    ligand_chain_id: str | None = None,
    target_spec: Mapping[str, Any] | None = None,
    reference_structure: ParsedStructure | None = None,
    crosswalk: Sequence[Mapping[str, Any]] | None = None,
    target_chain_map: TargetChainMap | None = None,
) -> tuple[list[dict[str, Any]], str, list[ChainRecord]]:
    """Resolve hotspots across single- or multi-chain receptors, deduplicating each physical `(chain_id, index)`.

    - Same physical residue specified via both author number and label number on the same chain is counted ONCE.
    - Distinct chains (e.g. `A:46` vs `B:46`) and distinct insertion codes (e.g. `A:52` vs `A:52A`) stay independent.
    - Missing/ambiguous `uniprot`/`imgt` mappings report `UNRESOLVED_MISSING`/`UNRESOLVED_AMBIGUOUS` per site.
    """
    if not hotspots:
        rec = struct.chain(default_receptor_chain_id) if default_receptor_chain_id else None
        return [], "none", ([rec] if rec is not None else [])

    # Partition hotspots by target receptor chain while preserving declaration order
    chain_buckets: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    missing_chain_items: list[tuple[int, dict[str, Any]]] = []
    chains_used: dict[str, ChainRecord] = {}

    default_rec = struct.chain(default_receptor_chain_id) if default_receptor_chain_id else None
    if default_rec is not None:
        chains_used[default_rec.chain_id] = default_rec

    for pos, hs in enumerate(hotspots):
        if not isinstance(hs, Mapping):
            continue
        req_chain = str(hs.get("chain") or "").strip()
        if req_chain:
            ch = struct.chain(req_chain)
            if ch is not None and ch.chain_id != ligand_chain_id:
                chains_used[ch.chain_id] = ch
                chain_buckets.setdefault(ch.chain_id, []).append((pos, hs))
            elif default_rec is not None and req_chain in (default_rec.chain_id, default_rec.label_asym_id):
                chain_buckets.setdefault(default_rec.chain_id, []).append((pos, hs))
            else:
                raw_num = hs.get("number", hs.get("auth_seq_id", hs.get("residue_number")))
                if raw_num is None and hs.get("label_seq_id") is not None:
                    raw_num = hs.get("label_seq_id")
                tok = parse_residue_token(raw_num, hs.get("ins_code") or hs.get("insertion_code"))
                missing_chain_items.append((
                    pos,
                    {
                        "hotspot": hs,
                        "declared_chain": req_chain,
                        "declared_scheme": _normalize_scheme(hs.get("scheme"), default="author"),
                        "declared_number": tok[0] if tok else None,
                        "declared_ins_code": tok[1] if tok else "",
                        "expected_residue": str(hs.get("expected_residue") or hs.get("comp_id") or "").strip().upper() or None,
                        "target_residue": None,
                        "observed_residue": None,
                        "physical_residue_key": None,
                        "duplicate_of_physical_residue": False,
                        "counted_for_hits": False,
                        "status": "UNRESOLVED_MISSING",
                        "note": f"declared receptor chain {req_chain!r} absent in observed structure",
                    },
                ))
        elif default_rec is not None:
            chain_buckets.setdefault(default_rec.chain_id, []).append((pos, hs))

    ordered_out: list[tuple[int, dict[str, Any]]] = list(missing_chain_items)
    strategies: list[str] = []
    for cid, indexed_hs in chain_buckets.items():
        obs_ch = chains_used[cid]
        tcm = target_chain_map if (target_chain_map is not None and target_chain_map.chain_id == cid) else None
        resolved, strat = resolve_hotspots_on_chain(
            obs_ch,
            [h for _, h in indexed_hs],
            target_spec=target_spec,
            reference_structure=reference_structure,
            crosswalk=crosswalk,
            target_chain_map=tcm,
        )
        if strat and strat not in strategies:
            strategies.append(strat)
        for (orig_pos, _), item in zip(indexed_hs, resolved):
            ordered_out.append((orig_pos, item))

    ordered_out.sort(key=lambda pair: pair[0])
    strategy_str = strategies[0] if len(strategies) == 1 else (",".join(strategies) if strategies else "none")
    return [item for _, item in ordered_out], strategy_str, list(chains_used.values())
