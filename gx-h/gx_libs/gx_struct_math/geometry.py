"""Tetrahedral signed chiral volume V, specified-endpoint cyclic closure,
decoupled intra-ring / cross-interface clashes, clash-filtered hotspots, and
fixed-receptor sequence conservation.

Pure stdlib math; zero gx_core imports.
"""
from __future__ import annotations

from collections import defaultdict
from itertools import product
import math
from typing import Any, Mapping, Sequence

from .cofold_correspondence import corresponding_residues
from .kabsch import Vec3, _vec_cross, _vec_dot, _vec_norm, _vec_sub
from .parser import (
    ALL_AA_3TO1,
    D_AA_3TO1,
    L_AA_3TO1,
    AtomRecord,
    ChainRecord,
    ParsedStructure,
    ResidueRecord,
    StructConnRecord,
    _residue_identity,
)
from .residue_resolver import (
    TargetChainMap,
    normalize_ins_code,
    parse_residue_token,
    resolve_hotspots_on_chain,
    resolve_hotspots_on_structure,
)


def _dist(a: Vec3, b: Vec3) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _angle_deg(a: Vec3, b: Vec3, c: Vec3) -> float | None:
    ba = _vec_sub(a, b)
    bc = _vec_sub(c, b)
    na = _vec_norm(ba)
    nc = _vec_norm(bc)
    if na < 1e-9 or nc < 1e-9:
        return None
    cos_val = max(-1.0, min(1.0, _vec_dot(ba, bc) / (na * nc)))
    return math.degrees(math.acos(cos_val))


def signed_tetrahedral_volume(
    n_coord: Vec3,
    ca_coord: Vec3,
    c_coord: Vec3,
    cb_coord: Vec3,
) -> float:
    """Compute signed tetrahedral volume factor V = [(N - CA) x (C - CA)] . (CB - CA) (A^3).

    Invariant under rigid translations and proper rotations (det(R) = +1);
    inverts sign under mirror reflection / stereochemical inversion (L <-> D).
    Standard L-amino acids give V > 0 (~ +2.0 to +2.7 A^3);
    D-amino acids give V < 0 (~ -2.0 to -2.7 A^3).
    """
    v_n = _vec_sub(n_coord, ca_coord)
    v_c = _vec_sub(c_coord, ca_coord)
    v_cb = _vec_sub(cb_coord, ca_coord)
    return _vec_dot(_vec_cross(v_n, v_c), v_cb)


def _chiral_volumes(residue, altloc):
    volumes = set()
    for alt, group in residue.coexisting_sites(("N", "CA", "C", "CB"), altloc=altloc):
        value = (signed_tetrahedral_volume(*(a.coord for a in group))
                 if all(a is not None and a.located for a in group) else None)
        volumes.add((alt, value))
    return sorted(volumes, key=lambda entry: (entry[0], entry[1] is None, entry[1]))


def _volume_sign(value, min_abs_volume):
    if value is None:
        return None
    return 0 if value == 0 or abs(value) < min_abs_volume else (1 if value > 0 else -1)


def _chiral_status(signs, expected):
    if len(signs) != 1:
        return "AMBIGUOUS_PLACEMENTS"
    sign, = signs
    if sign is None:
        return "MISSING_CHIRAL_ATOMS"
    if sign == 0:
        return "NEAR_PLANAR_DISTORTED"
    if expected is None:
        return "OBSERVED_NO_EXPECTED_SIGN"
    return "MATCH" if sign == expected else "INVERTED"


def check_chirality(
    pred_chain: ChainRecord,
    *,
    ref_chain: ChainRecord | None = None,
    declared_chiralities: Sequence[str | None] | None = None,
    min_abs_volume: float = 0.5,
    altloc: str = "",
    reference_altloc: str = "",
) -> dict[str, Any]:
    """Audit chiral centers via signed tetrahedral volume V against reference coordinates
    or declared chirality signs.

    Flags:
    - `chiral_inversion_count`: residues whose reliably measured observed V sign disagrees with reference or declared sign.
    - `near_planar_centers`: residues with |V| < min_abs_volume (geometric distortion; direction unreliable, not counted as inversion).
    - `proxy_residue_substitution_count`: residues where reference had a D-amino-acid comp_id
      (e.g. DAR/DPR/DGN/DGL) and prediction replaced it with an L-amino-acid comp_id (ARG/PRO/GLN/GLU).
    - `verdict`: 'CONTRADICTED' if any reliable sign inversion is detected; 'NOT_APPLICABLE' if the evaluated
      construct/reference has zero expected chiral centers (e.g. poly-Gly); 'UNASSESSED' if any expected center
      is unmodeled, missing atoms, near-planar, or lacks an expected sign; 'PASS' only when all expected centers
      are reliably evaluated and match.
    """
    per_residue: list[dict[str, Any]] = []
    expected_centers = 0
    evaluated = 0
    inversions = 0
    missing_cb = 0
    near_planar = 0
    ambiguous_centers = 0
    no_expected_sign = 0
    unmodeled_chiral = 0
    proxy_subs = 0

    paired_reference = {}
    if ref_chain:
        labelled = pred_chain.has_explicit_label_seq and ref_chain.has_explicit_label_seq
        observed = pred_chain.numbered_residues(label=labelled)
        template = ref_chain.numbered_residues(label=labelled)
        if not labelled and pred_chain.sequence == ref_chain.sequence and {k for k, _ in observed} != {k for k, _ in template}:
            observed = list(enumerate(pred_chain.residues))
            template = list(enumerate(ref_chain.residues))
        paired_reference = {r.index: ref for _, r, ref in corresponding_residues(observed, template)}

    for idx, res in enumerate(pred_chain.residues):
        ref_res = paired_reference.get(res.index)
        position = res.label_seq_id if pred_chain.has_explicit_label_seq else idx + 1
        construct_comp = pred_chain.construct_positions.get(position)
        decl = (
            declared_chiralities[position-1]
            if (declared_chiralities is not None and 0 < position <= len(declared_chiralities))
            else None
        )
        # Detect D->L comp_id proxy substitution vs reference
        proxy_sub = False
        if ref_res is not None:
            ref_comp = ref_res.comp_id.upper()
            pred_comp = res.comp_id.upper()
            if ref_comp in D_AA_3TO1 and pred_comp in L_AA_3TO1:
                proxy_sub = True
                proxy_subs += 1

        if res.is_non_polymer:
            per_residue.append({
                "index": idx + 1,
                "auth_seq_id": res.auth_seq_id,
                "comp_id": res.comp_id,
                "status": "NON_POLYMER",
                "observed_V": None,
                "expected_sign": None,
            })
            continue

        # Tetrahedral C-alpha (N, CA, C, CB) chirality applies only to peptide residues.
        # Known nucleic-acid polymers record NOT_APPLICABLE; truly unknown polymers remain UNASSESSED.
        if res.is_nucleic_acid:
            per_residue.append({
                "index": idx + 1,
                "auth_seq_id": res.auth_seq_id,
                "comp_id": res.comp_id,
                "status": "NON_PEPTIDE_POLYMER",
                "observed_V": None,
                "expected_sign": None,
            })
            continue

        # Skip achiral Gly unless reference or declaration indicates a chiral residue
        if (res.comp_id.upper() == "GLY" and construct_comp in (None, "", "G", "GLY") and
                (ref_res is None or ref_res.comp_id.upper() == "GLY") and decl in (None, "ACHIRAL", "G")):
            per_residue.append({
                "index": idx + 1,
                "auth_seq_id": res.auth_seq_id,
                "comp_id": res.comp_id,
                "status": "ACHIRAL_GLY",
                "observed_V": None,
                "expected_sign": None,
            })
            continue

        expected_centers += 1

        # Signed volumes refer to four sites of one deposited conformation.
        # A/B labels name the local alternatives; neither letter is a privileged measurement.
        observed = _chiral_volumes(res, altloc)
        reference = _chiral_volumes(ref_res, reference_altloc) if ref_res else []
        ref_values = {value for _, value in reference}
        ref_v = next(iter(ref_values)) if len(ref_values) == 1 else None
        reference_signs = {_volume_sign(value, min_abs_volume) for value in ref_values}
        expected_sign = None
        expected_source = None
        if len(reference_signs) == 1 and reference_signs <= {-1, 1}:
            expected_sign = next(iter(reference_signs))
            expected_source = "reference_coordinates"
        if expected_sign is None and decl is not None:
            expected_sign = {"L": 1, "+": 1, "+1": 1, "1": 1, "D": -1, "-": -1, "-1": -1}.get(
                str(decl).strip().upper())
            if expected_sign is not None:
                expected_source = "declared_chirality"
        for source, handedness in (("reference_comp_id", ref_res.declared_chirality if ref_res else None),
                                   ("construct_comp_id", _residue_identity(construct_comp)[1] if construct_comp else None),
                                   ("predicted_comp_id", res.declared_chirality)):
            if expected_sign is None and handedness in ("L", "D"):
                expected_sign = 1 if handedness == "L" else -1
                expected_source = source

        values = {v for _, v in observed}
        signs = {_volume_sign(v, min_abs_volume) for v in values}
        obs_v = next(iter(values)) if len(values) == 1 else None
        obs_sign = next(iter(signs)) if len(signs) == 1 else None
        status = _chiral_status(signs, expected_sign)
        missing_cb += status == "MISSING_CHIRAL_ATOMS"
        near_planar += status == "NEAR_PLANAR_DISTORTED"
        ambiguous_centers += status == "AMBIGUOUS_PLACEMENTS"
        no_expected_sign += status == "OBSERVED_NO_EXPECTED_SIGN"
        evaluated += status in ("MATCH", "INVERTED")
        inversions += status == "INVERTED"
        row = {
            "index": idx + 1,
            "auth_seq_id": res.auth_seq_id,
            "comp_id": res.comp_id,
            "ref_comp_id": ref_res.comp_id if ref_res else None,
            "status": status,
            "observed_V": round(obs_v, 4) if obs_v is not None else None,
            "reference_V": round(ref_v, 4) if ref_v is not None else None,
            "expected_sign": expected_sign,
            "observed_sign": obs_sign,
            "expected_source": expected_source,
            "proxy_substitution": proxy_sub,
        }
        if len(observed) > 1:
            row["conformer_volumes"] = [{"altloc": alt, "observed_V": round(v, 4) if v is not None else None,
                                         "status": _chiral_status({_volume_sign(v, min_abs_volume)}, expected_sign)}
                                        for alt, v in observed]
        per_residue.append(row)

    # Account for chiral residues declared in the construct or reference that are unmodeled in pred_chain.
    if pred_chain.is_peptide and pred_chain.construct_positions:
        modeled_pos = (
            {r.label_seq_id for r in pred_chain.residues}
            if pred_chain.has_explicit_label_seq
            else {i + 1 for i in range(pred_chain.length)}
        )
        for pos, mon in sorted(pred_chain.construct_positions.items()):
            if pos not in modeled_pos and mon.strip().upper() not in ("", "GLY", "G"):
                unmodeled_chiral += 1
                expected_centers += 1
    elif pred_chain.is_peptide and ref_chain is not None:
        modeled_reference = {r.index for r in paired_reference.values()}
        for ref_res in ref_chain.residues:
            if ref_res.index not in modeled_reference and ref_res.comp_id.upper() != "GLY":
                unmodeled_chiral += 1
                expected_centers += 1

    unassessed_centers = missing_cb + near_planar + no_expected_sign + unmodeled_chiral + ambiguous_centers
    if inversions > 0:
        verdict = "CONTRADICTED"
    elif expected_centers == 0:
        verdict = "NOT_APPLICABLE" if pred_chain.length > 0 else "UNASSESSED"
    elif evaluated == 0 or unassessed_centers > 0:
        verdict = "UNASSESSED"
    else:
        verdict = "PASS"

    return {
        "verdict": verdict,
        "expected_centers": expected_centers,
        "evaluated_centers": evaluated,
        "unassessed_centers": unassessed_centers,
        "inverted_centers": inversions,
        "near_planar_centers": near_planar,
        "missing_cb_centers": missing_cb,
        "unmodeled_chiral_centers": unmodeled_chiral,
        "proxy_residue_substitution_count": proxy_subs,
        "per_residue": per_residue,
    }


def _connection_pair(conn, chain, res_a, atom_a, res_b, atom_b):
    if conn.covalent:
        first = conn.resolve_partner(1, (chain,))
        second = conn.resolve_partner(2, (chain,))
        if (first, second) == ((res_a, atom_a), (res_b, atom_b)):
            return conn.ptnr1_alt_id, conn.ptnr2_alt_id
        if (first, second) == ((res_b, atom_b), (res_a, atom_a)):
            return conn.ptnr2_alt_id, conn.ptnr1_alt_id
    return None


def check_specified_closure(
    struct: ParsedStructure,
    ligand_chain_id: str,
    *,
    chemistry: str = "head_to_tail_amide",
    endpoint_a: Mapping[str, Any] | None = None,
    endpoint_b: Mapping[str, Any] | None = None,
    bond_range_angstrom: tuple[float, float] | None = None,
    require_struct_conn: bool = True,
    resolved_measurement: bool = False,
    construct_length: int | None = None,
    construct_sequence: str | None = None,
    model_id: str | int | None = None,
) -> dict[str, Any]:
    """Verify cyclic closure strictly on the declared closing atom pair.

    Checks:
    1. Exact Euclidean distance on the specified endpoint atom pair.
    2. Matching `_struct_conn` (or PDB LINK/SSBOND/CONECT) for that exact atom pair.
    3. Residual terminal atom check (e.g. C-terminal `OXT` on head-to-tail amide).
    4. Amide closing angles (`CA-C-N`, `C-N-CA`) for head-to-tail amide.

    A host freezing a coordinate measurement can retain full residue identities
    and unrounded precision. The released plugin view keeps its display format.
    """
    if model_id is not None:
        struct = struct.select_model(model_id)
        if not struct.chains:
            return {"chemistry": chemistry, "verdict": "UNASSESSED", "reason": "Bound model absent",
                    "bond_length_angstrom": None, "matching_struct_conn_count": 0}
    if struct.models and not struct.representative_model_id:
        options = dict(chemistry=chemistry, endpoint_a=endpoint_a, endpoint_b=endpoint_b,
                       bond_range_angstrom=bond_range_angstrom, require_struct_conn=require_struct_conn,
                       resolved_measurement=resolved_measurement, construct_length=construct_length,
                       construct_sequence=construct_sequence)
        readings = {n: check_specified_closure(model, ligand_chain_id, **options)
                    for n, model in sorted(struct.models.items())}
        # Preserve common facts only. No model is the representative of its ensemble.
        fields = {}
        for key in set.intersection(*(set(reading) for reading in readings.values())):
            values = [reading[key] for reading in readings.values()]
            if all(value == values[0] for value in values):
                fields[key] = values[0]
        fields.setdefault("bond_length_angstrom", None)
        fields.setdefault("verdict", "UNASSESSED")
        if fields["verdict"] == "UNASSESSED":
            fields["reason"] = "Ensemble outcomes unresolved"
        return {**fields, "model_readings": readings}

    chain = struct.chain(ligand_chain_id)
    if chain is None or chain.length < 2:
        return {
            "chemistry": chemistry,
            "verdict": "UNASSESSED",
            "reason": f"Missing or too-short ligand chain {ligand_chain_id!r}",
            "bond_length_angstrom": None,
            "bond_length_in_range": False,
            "matching_struct_conn_count": 0,
            "residual_oxt_present": False,
        }

    chem = (chemistry or "head_to_tail_amide").strip().lower()
    if chem == "linear":
        return {
            "chemistry": "linear",
            "verdict": "NOT_APPLICABLE_LINEAR",
            "bond_length_angstrom": None,
            "bond_length_in_range": True,
            "matching_struct_conn_count": 0,
            "residual_oxt_present": any(r.has_oxt for r in chain.residues),
        }

    def resolve_endpoint(spec: Mapping[str, Any], default_res: ResidueRecord | None, default_atom: str) -> tuple[ResidueRecord | None, str]:
        atom_name = str(spec.get("atom") or default_atom).strip()
        if "index" in spec and spec["index"] is not None:
            idx = int(spec["index"])
            if 0 <= idx < chain.length:
                return chain.residues[idx], atom_name
            return None, atom_name
        if "res_index_1based" in spec and spec["res_index_1based"] is not None:
            idx = int(spec["res_index_1based"]) - 1
            if 0 <= idx < chain.length:
                return chain.residues[idx], atom_name
            return None, atom_name
        has_auth = "auth_seq_id" in spec and spec["auth_seq_id"] is not None
        has_label = "label_seq_id" in spec and spec["label_seq_id"] is not None
        if has_label:
            by_label = [r for r in chain.residues if r.label_seq_id == int(spec["label_seq_id"])]
            hit = by_label[0] if len(by_label) == 1 else None
            if hit is not None and has_auth:
                key = parse_residue_token(spec["auth_seq_id"], spec.get("ins_code") or spec.get("insertion_code"))
                if key is None or (hit.auth_seq_id, normalize_ins_code(hit.ins_code)) != key:
                    return None, atom_name
            return hit, atom_name
        if has_auth:
            key = parse_residue_token(spec["auth_seq_id"], spec.get("ins_code") or spec.get("insertion_code"))
            if key is None:
                return None, atom_name
            matches = [r for r in chain.residues if (r.auth_seq_id, normalize_ins_code(r.ins_code)) == key]
            return (matches[0] if len(matches) == 1 else None), atom_name
        return default_res, atom_name

    # Resolve endpoints strictly according to declared chemistry.
    # NEVER fall back to head-to-tail backbone C-N for non-head-to-tail macrocycle chemistries!
    _NON_HEAD_TAIL_SIDECHAIN = frozenset({
        "sidechain_lactam", "lactam", "isopeptide",
        "sidechain_ester", "ester", "thioether", "stapled",
        "head_to_sidechain", "sidechain_to_tail", "sidechain_to_sidechain",
    })
    _AMIDE_LIKE = frozenset({
        "head_to_tail_amide", "sidechain_lactam", "lactam", "isopeptide",
        "sidechain_ester", "ester", "head_to_sidechain", "sidechain_to_tail",
    })

    if endpoint_a is not None and endpoint_b is not None:
        res_a, atom_a_name = resolve_endpoint(endpoint_a, chain.residues[-1], "C")
        res_b, atom_b_name = resolve_endpoint(endpoint_b, chain.residues[0], "N")
        if chem in _NON_HEAD_TAIL_SIDECHAIN and {atom_a_name.upper(), atom_b_name.upper()} <= {"C", "N"}:
            return {
                "chemistry": chem,
                "verdict": "UNASSESSED",
                "reason": (
                    f"Chemistry {chem!r} requires at least one sidechain functional atom endpoint; "
                    f"backbone C-N pair ({atom_a_name}-{atom_b_name}) cannot satisfy {chem!r} closure"
                ),
                "bond_length_angstrom": None,
                "bond_length_in_range": False,
                "matching_struct_conn_count": 0,
                "struct_conn_ok": False,
                "residual_oxt_present": False,
            }
        default_range = (1.28, 1.38) if chem in _AMIDE_LIKE else (1.90, 2.20)
    elif chem == "head_to_tail_amide":
        # Lock cyclization endpoints from the bound polymer construct & frozen topology FIRST,
        # then resolve into coordinates (never guess termini from _atom_site appearance order
        # or min/max of whichever partial residues happen to carry coordinates).
        declared_len: int | None = None
        if isinstance(construct_length, int) and not isinstance(construct_length, bool) and construct_length >= 2:
            declared_len = construct_length
        elif isinstance(construct_sequence, str):
            seq_s = construct_sequence.strip()
            if seq_s and seq_s.isalpha() and len(seq_s) >= 2:
                declared_len = len(seq_s)

        atom_a_name, atom_b_name = "C", "N"
        default_range = (1.28, 1.38)
        missing_endpoints: list[str] = []

        if chain.has_explicit_label_seq:
            by_label_lists: dict[int, list[ResidueRecord]] = {}
            for r in chain.residues:
                by_label_lists.setdefault(r.label_seq_id, []).append(r)
            if chain.construct_positions:
                target_start = min(chain.construct_positions)
                target_end = max(chain.construct_positions)
                if declared_len is not None and declared_len > target_end:
                    target_end = declared_len
            elif declared_len is not None:
                target_start, target_end = 1, declared_len
            elif chain.construct_length is not None and chain.construct_length >= 2:
                target_start, target_end = 1, chain.construct_length
            else:
                target_start = 1
                target_end = max(by_label_lists)

            end_hits = by_label_lists.get(target_end, ())
            start_hits = by_label_lists.get(target_start, ())
            res_a = end_hits[0] if len(end_hits) == 1 else None
            res_b = start_hits[0] if len(start_hits) == 1 else None
            if res_b is None:
                missing_endpoints.append(f"N-terminal label_seq_id={target_start}")
            if res_a is None:
                missing_endpoints.append(f"C-terminal label_seq_id={target_end}")
            if missing_endpoints or res_a is res_b:
                return {
                    "chemistry": chem,
                    "verdict": "UNASSESSED",
                    "reason": (
                        "Missing bound construct closure endpoint coordinate(s): "
                        + (", ".join(missing_endpoints) if missing_endpoints else "degenerate endpoints")
                    ),
                    "missing_endpoints": missing_endpoints,
                    "bond_length_angstrom": None,
                    "bond_length_in_range": False,
                    "matching_struct_conn_count": 0,
                    "matching_original_struct_conn_count": 0,
                    "residual_oxt_present": False,
                }
        else:
            if declared_len is not None and chain.length != declared_len:
                return {
                    "chemistry": chem,
                    "verdict": "UNASSESSED",
                    "reason": (
                        f"Missing bound construct closure endpoint coordinate(s): "
                        f"coordinate chain has {chain.length} residue(s) vs bound construct length {declared_len}"
                    ),
                    "missing_endpoints": [f"construct_length={declared_len}!=observed_length={chain.length}"],
                    "bond_length_angstrom": None,
                    "bond_length_in_range": False,
                    "matching_struct_conn_count": 0,
                    "matching_original_struct_conn_count": 0,
                    "residual_oxt_present": False,
                }
            res_a, res_b = chain.residues[-1], chain.residues[0]
    elif chem == "disulfide":
        cys_res = [r for r in chain.residues if r.comp_id.upper() in ("CYS", "DCY")]
        if len(cys_res) != 2:
            return {
                "chemistry": chem,
                "verdict": "UNASSESSED",
                "reason": (
                    f"Disulfide closure requires explicit endpoint pair when Cys count != 2 "
                    f"(found {len(cys_res)} Cys residues)"
                ),
                "bond_length_angstrom": None,
                "bond_length_in_range": False,
                "matching_struct_conn_count": 0,
                "struct_conn_ok": False,
                "residual_oxt_present": False,
            }
        res_a, atom_a_name = cys_res[0], "SG"
        res_b, atom_b_name = cys_res[1], "SG"
        default_range = (1.90, 2.20)
    else:
        return {
            "chemistry": chem,
            "verdict": "UNASSESSED",
            "reason": (
                f"Chemistry {chem!r} requires explicit sidechain/covalent endpoint_a and endpoint_b "
                f"atom specification; head-to-tail C-N fallback is forbidden"
            ),
            "bond_length_angstrom": None,
            "bond_length_in_range": False,
            "matching_struct_conn_count": 0,
            "struct_conn_ok": False,
            "residual_oxt_present": False,
        }

    lo, hi = bond_range_angstrom if bond_range_angstrom is not None else default_range
    if res_a is None or res_b is None:
        return {
            "chemistry": chem,
            "verdict": "UNASSESSED",
            "reason": "Declared closure endpoint residue not found in ligand chain",
            "bond_length_angstrom": None,
            "bond_length_in_range": False,
            "matching_struct_conn_count": 0,
            "residual_oxt_present": False,
        }

    selections = set()
    matching_count = 0
    deposited_count = 0
    uncertain_instance = False
    for conn in struct.struct_conns:
        pair = _connection_pair(conn, chain, res_a, atom_a_name, res_b, atom_b_name)
        if pair is None:
            continue
        same = struct.same_instance(conn)
        if same is True:
            selections.add(pair)
            matching_count += 1
            deposited_count += conn in struct.deposited_connections
        elif same is None:
            uncertain_instance = True
    connection_counts = {"matching_struct_conn_count": matching_count,
                         "matching_original_struct_conn_count": deposited_count}
    def placements(res, name, side):
        variants = {pair[side] for pair in selections if pair[side]}
        if len(variants) > 1:
            return ()
        return res.applicable_placements(name, next(iter(variants), ""))

    def selected(res, name, side):
        group = placements(res, name, side)
        return group[0] if len(group) == 1 and group[0].located else None

    a_sites, b_sites = placements(res_a, atom_a_name, 0), placements(res_b, atom_b_name, 1)
    aa, ab = selected(res_a, atom_a_name, 0), selected(res_b, atom_b_name, 1)
    carbon_side = 0 if atom_a_name.upper() == "C" or atom_b_name.upper() != "C" else 1
    carbon_res = (res_a, res_b)[carbon_side]
    residual_oxt = bool(chem == "head_to_tail_amide" and any(a.located for a in placements(carbon_res, "OXT", carbon_side)))

    def endpoint(residue: ResidueRecord, atom: str, side: int) -> dict[str, Any]:
        record = {"auth_seq_id": residue.auth_seq_id, "comp_id": residue.comp_id, "atom": atom}
        alternate_ids = sorted({pair[side] for pair in selections if pair[side]})
        if resolved_measurement or alternate_ids:
            record.update(auth_asym_id=residue.auth_asym_id, label_asym_id=residue.label_asym_id,
                          label_seq_id=residue.label_seq_id, ins_code=residue.ins_code, index=residue.index,
                          connection_altlocs=alternate_ids)
        return record

    endpoints = {"endpoint_a": endpoint(res_a, atom_a_name, 0), "endpoint_b": endpoint(res_b, atom_b_name, 1)}
    if resolved_measurement:
        endpoints["deposited_terminal_oxt_altlocs"] = sorted(alt for name, alt in (*carbon_res.sites, *carbon_res.alternatives) if name == "OXT")
    distances = sorted({_dist(a.coord, b.coord) for a in a_sites for b in b_sites if a.located and b.located})
    if not distances:
        return {
            "chemistry": chem,
            "verdict": "UNASSESSED",
            "reason": (
                f"Missing closure endpoint coordinate(s): "
                f"{res_a.comp_id}:{res_a.auth_seq_id}.{atom_a_name}({aa is not None}), "
                f"{res_b.comp_id}:{res_b.auth_seq_id}.{atom_b_name}({ab is not None})"
            ),
            **endpoints,
            "bond_length_angstrom": None,
            "bond_length_in_range": False,
            **connection_counts,
            "residual_oxt_present": residual_oxt,
        }

    missing_placement = any(not atom.located for atom in (*a_sites, *b_sites))
    bond_len = distances[0] if len(distances) == 1 and not missing_placement else None
    comparisons = {lo <= value <= hi for value in distances}
    in_range = comparisons.pop() if len(comparisons) == 1 and not missing_placement else None

    conn_ok = True if matching_count or not require_struct_conn else (None if uncertain_instance else False)
    # Lock residual OXT and amide closing angles onto the exact same resolved C/N endpoint pair.
    if atom_a_name.upper() == "C" or atom_b_name.upper() != "C":
        c_res, c_atom, n_res, n_atom = res_a, aa, res_b, ab
    else:
        c_res, c_atom, n_res, n_atom = res_b, ab, res_a, aa

    angles: dict[str, float | None] = {}
    if chem == "head_to_tail_amide":
        ca_last = selected(c_res, "CA", carbon_side)
        ca_first = selected(n_res, "CA", 1 - carbon_side)
        angles["ca_c_n_deg"] = _angle_deg(ca_last.coord, c_atom.coord, n_atom.coord) if ca_last and c_atom and n_atom else None
        angles["c_n_ca_deg"] = _angle_deg(c_atom.coord, n_atom.coord, ca_first.coord) if ca_first and c_atom and n_atom else None

    if in_range is not False and conn_ok is not False and not residual_oxt and (in_range is None or conn_ok is None):
        verdict = "UNASSESSED"
    elif in_range and conn_ok and not residual_oxt:
        verdict = "PASS"
    else:
        verdict = "FAIL"

    return {
        "chemistry": chem,
        "verdict": verdict,
        **endpoints,
        "bond_length_angstrom": bond_len if resolved_measurement or bond_len is None else round(bond_len, 5),
        **({"bond_length_candidates_angstrom": distances + ([None] if missing_placement else [])} if bond_len is None else {}),
        "accepted_range_angstrom": [lo, hi],
        "bond_length_in_range": in_range,
        **connection_counts,
        "struct_conn_required": require_struct_conn,
        "struct_conn_ok": conn_ok,
        "residual_oxt_present": residual_oxt,
        "angles": angles,
    }


def _count_range(conditions, domains):
    """Exact count bounds. A condition needs one contact and no excluded contact.

    Separate unrelated placement variables before branching. A deposited pair
    is active only when all its local residue/atom choices coexist.
    """
    fixed, pending = 0, []
    for include, exclude in conditions:
        if not include or frozenset() in exclude:
            continue
        if frozenset() in include:
            include = (frozenset(),)
            if not exclude:
                fixed += 1
                continue
        variables = {k for terms in (include, exclude) for term in terms for k, _ in term}
        pending.append((include, exclude, variables))
    if not pending:
        return fixed, fixed
    # Connected components of the actual contact conditions, not of the protein.
    by_variable = defaultdict(set)
    for i, (_, _, variables) in enumerate(pending):
        for variable in variables:
            by_variable[variable].add(i)

    low = high = fixed
    while by_variable:
        component, frontier = set(), {next(iter(by_variable))}
        weights = {}
        while frontier:
            variable = frontier.pop()
            neighbours = by_variable.pop(variable, set())
            if not neighbours:
                continue
            weights[variable] = len(neighbours)
            for i in neighbours - component:
                frontier.update(pending[i][2])
            component.update(neighbours)
        items = [pending[i] for i in component]
        variable = max(weights, key=weights.get)
        bounds = []
        for choice in domains[variable]:
            def restrict(terms):
                return {frozenset((k, v) for k, v in term if k != variable) for term in terms
                        if all(k != variable or v == choice for k, v in term)}
            bounds.append(_count_range([(restrict(pos), restrict(neg)) for pos, neg, _ in items], domains))
        low += min(b[0] for b in bounds)
        high += max(b[1] for b in bounds)
    return low, high


def _exact(bounds):
    return bounds[0] if bounds[0] == bounds[1] else None


def _contact_counts(terms, domains):
    return _count_range([((term,), ()) for term in terms], domains)


def check_clashes_and_hotspots(
    struct: ParsedStructure,
    *,
    ligand_chain_id: str,
    receptor_chain_id: str | None = None,
    receptor_chain_ids: Sequence[str] = (),
    hotspots: Sequence[Mapping[str, Any]] | None = None,
    clash_cutoff_angstrom: float = 2.0,
    hotspot_contact_cutoff_angstrom: float = 4.0,
    min_hotspot_hits: int | None = None,
    crosswalk: Sequence[Mapping[str, Any]] | None = None,
    target_spec: Mapping[str, Any] | None = None,
    reference_structure: ParsedStructure | None = None,
    target_chain_map: TargetChainMap | None = None,
    closure: Mapping[str, Any] | None = None,
    resolved_measurement: bool = False,
) -> dict[str, Any]:
    """Decoupled intra-ring clash, cross-interface severe clash (< 2.0 A), and
    clash-filtered hotspot contact (< 4.0 A excluding < 2.0 A interpenetration).

    When the ligand has non-Gly residues whose sidechain heavy atoms are all unplaced
    at (0,0,0) (`valid_sidechain_atom_fraction == 0.0`), backbone-only clashes are still
    reported for backbone downstream while `all_atom_clash_status` is `UNASSESSED`.
    The *range* fields are attainable extrema. Signed legacy consumers require
    integer counts: their scalar is the guaranteed count; a resolved reading
    exposes a scalar only when all placements agree.
    """
    lig = struct.chain(ligand_chain_id)
    if lig is None:
        raise ValueError(f"Ligand chain {ligand_chain_id!r} not found")

    # Known non-sequential neighbours come from this model's bond records or
    # the evaluated polymer closure (including a method's geometry-only ring).
    bonded = defaultdict(set)
    closure_ends = []
    selected_altlocs = {}
    for key in ("endpoint_a", "endpoint_b"):
        end = (closure or {}).get(key) or {}
        index = end.get("index")
        if index is None and "auth_seq_id" in end:
            matches = [r.index for r in lig.residues if r.auth_seq_id == end["auth_seq_id"]]
            index = matches[0] if len(matches) == 1 else None
        if index is not None:
            closure_ends.append(index)
            alts = end.get("connection_altlocs") or []
            if len(alts) == 1:
                selected_altlocs[index] = alts[0]
    domains = {}
    ligand_atoms = [(r, a, cond) for r in lig.residues for a, cond in
                    r.heavy_placements(domains, altloc=selected_altlocs.get(r.index, ""))]
    for conn in struct.struct_conns:
        if conn.covalent and struct.same_instance(conn):
            first, second = (conn.resolve_partner(side, (lig,)) for side in (1, 2))
            if first and second:
                choices = [(first[0], conn.ptnr1_alt_id), (second[0], conn.ptnr2_alt_id)]
                if all(not alt or selected_altlocs.get(res.index, alt) == alt for res, alt in choices):
                    state = frozenset(((res.auth_asym_id, res.index, "alt"), alt) for res, alt in choices
                                      if alt and (res.auth_asym_id, res.index, "alt") in domains)
                    bonded[frozenset((first[0].index, second[0].index))].add(state)
    if closure and closure.get("verdict") == "PASS" and len(set(closure_ends)) == 2:
        bonded[frozenset(closure_ends)].add(frozenset())
    backbone_complete = lig.backbone_complete
    all_atom_assessable = lig.all_atom_assessable and backbone_complete
    intra_all_atom, intra_backbone_only, cross_clashes = [], [], []
    intra_terms, real_intra_terms, backbone_terms, cross_terms = [], [], [], []
    rec = struct.chain(receptor_chain_id) if receptor_chain_id else None

    # Pre-resolve hotspots across single- or multi-chain receptor(s) via unified residue resolver
    resolved_items: list[dict[str, Any]] = []
    resolution_strategy = "none"
    involved_receptor_chains: list[ChainRecord] = [rec] if rec is not None else []
    if hotspots and (rec is not None or any(isinstance(h, Mapping) and h.get("chain") for h in hotspots)):
        resolved_items, resolution_strategy, involved_receptor_chains = resolve_hotspots_on_structure(
            struct,
            receptor_chain_id,
            hotspots,
            ligand_chain_id=ligand_chain_id,
            target_spec=target_spec,
            reference_structure=reference_structure,
            crosswalk=crosswalk,
            target_chain_map=target_chain_map,
        )
    receptor_scope = {chain.chain_id: chain for chain in involved_receptor_chains}
    for name in receptor_chain_ids:
        chain = struct.chain(name)
        if chain is not None:
            receptor_scope[chain.chain_id] = chain

    # Each local contact is conditional on the *same* choices as all the other
    # contacts made by that atom. The cell index only selects possible neighbours.
    side = max(clash_cutoff_angstrom, hotspot_contact_cutoff_angstrom, 1.0)
    cells = defaultdict(list)
    def cell(atom):
        return tuple(math.floor(v / side) for v in atom.coord)
    for lr, la, term in ligand_atoms:
        cells[cell(la)].append((lr, la, term))

    def neighbours(atom):
        x, y, z = cell(atom)
        for dx, dy, dz in product((-1, 0, 1), repeat=3):
            yield from cells.get((x+dx, y+dy, z+dz), ())

    for ri, a, first in ligand_atoms:
        for rj, b, second in neighbours(a):
            if rj.index < ri.index + 2:
                continue
            exclude = bonded.get(frozenset((ri.index, rj.index)), ())
            term = first | second
            if any(active <= term for active in exclude):
                continue
            d = _dist(a.coord, b.coord)
            if d < clash_cutoff_angstrom:
                record = {"res_a": f"{ri.auth_asym_id}:{ri.auth_seq_id}:{ri.comp_id}.{a.atom_name}",
                          "res_b": f"{rj.auth_asym_id}:{rj.auth_seq_id}:{rj.comp_id}.{b.atom_name}",
                          "distance_angstrom": round(d, 4),
                          "backbone_only": ri.is_backbone_atom(a.atom_name) and rj.is_backbone_atom(b.atom_name)}
                intra_all_atom.append(record)
                intra_terms.append(((term,), exclude))
                if a.atom_name not in ri.unplaced_origin_atoms and b.atom_name not in rj.unplaced_origin_atoms:
                    real_intra_terms.append(((term,), exclude))
                if record["backbone_only"]:
                    intra_backbone_only.append(record)
                    backbone_terms.append(((term,), exclude))
    intra_range = _count_range(intra_terms, domains)
    real_intra_range = _count_range(real_intra_terms, domains)
    bb_range = _count_range(backbone_terms, domains)
    def clash_status(bounds, complete=True):
        return "FAIL" if bounds[0] else ("UNASSESSED" if bounds[1] or not complete else "PASS")

    all_atom_clash_status = clash_status(real_intra_range, all_atom_assessable)
    backbone_clash_status = clash_status(bb_range, backbone_complete)

    contacts = defaultdict(list)
    penetrations = defaultdict(list)
    hotspot_residues = {(r.auth_asym_id, r.index) for item in resolved_items
                        if (r := item["observed_residue"]) is not None}
    distances = defaultdict(list)
    for chain in receptor_scope.values():
        for rr in chain.residues:
            key = (rr.auth_asym_id, rr.index)
            for ra, first in rr.heavy_placements(domains):
                # For declared hotspots retain exact nearest distances even outside contact range.
                for lr, la, second in (ligand_atoms if key in hotspot_residues else neighbours(ra)):
                    d = _dist(ra.coord, la.coord)
                    if d >= side and key not in hotspot_residues:
                        continue
                    term = first | second
                    if key in hotspot_residues:
                        distances[key].append((d, term))
                    if d < hotspot_contact_cutoff_angstrom:
                        contacts[key].append(term)
                    if d < clash_cutoff_angstrom:
                        cross_terms.append(term)
                        penetrations[key].append(term)
                        cross_clashes.append({
                            "receptor_chain": rr.auth_asym_id, "receptor_auth_seq_id": rr.auth_seq_id,
                            "receptor_label_seq_id": rr.label_seq_id, "receptor_comp_id": rr.comp_id,
                            "receptor_atom": ra.atom_name, "ligand_chain": lr.auth_asym_id,
                            "ligand_auth_seq_id": lr.auth_seq_id, "ligand_comp_id": lr.comp_id,
                            "ligand_atom": la.atom_name, "distance_angstrom": round(d, 4),
                        })
    cross_range = _contact_counts(cross_terms, domains)

    # 3) Clash-filtered hotspot hits (< 4.0 A AND NOT clashing < 2.0 A) via unified residue resolver
    hotspot_details: list[dict[str, Any]] = []
    raw_conditions, effective_conditions = [], []
    clashing_hotspots: list[dict[str, Any]] = []
    unresolved_hotspots: list[dict[str, Any]] = []
    counted_physical_keys: set[tuple[str, int]] = set()

    if resolved_items:

        for item in resolved_items:
            hs_chain = item.get("declared_chain")
            hs_scheme = item.get("declared_scheme")
            hs_num_i = item["declared_number"]
            hs_ins = item["declared_ins_code"]
            expected_res = item["expected_residue"]
            rr = item["observed_residue"]
            res_status = item["status"]
            res_note = item["note"]
            dup_phys = bool(item.get("duplicate_of_physical_residue"))
            phys_key = item.get("physical_residue_key")

            if res_status != "RESOLVED" or rr is None:
                entry = {
                    "declared_chain": hs_chain,
                    "declared_scheme": hs_scheme,
                    "declared_number": hs_num_i,
                    "declared_ins_code": hs_ins or None,
                    "expected_residue": expected_res or None,
                    "resolved": False,
                    "resolution_status": res_status,
                    "resolution_note": res_note,
                    "min_distance_angstrom": None,
                    "raw_hit": False,
                    "severe_clash": False,
                    "effective_hit": False,
                    "duplicate_of_physical_residue": False,
                    "counted_for_hits": False,
                }
                hotspot_details.append(entry)
                unresolved_hotspots.append(entry)
                continue

            key = (rr.auth_asym_id, rr.index)
            contact, severe = set(contacts[key]), set(penetrations[key])
            raw = _count_range([(contact, ())], domains)
            clash = _count_range([(severe, ())], domains)
            hit = _count_range([(contact, severe)], domains)
            ds = distances[key]
            # A nearest distance is exact when at least one closest pair is
            # present in every placement. Keep the alternatives otherwise.
            min_d = min((d for d, _ in ds), default=math.inf)
            nearest = {term for d, term in ds if d == min_d}
            exact_distance = _count_range([(nearest, ())], domains)[0] > 0
            count_this = bool(item.get("counted_for_hits", not dup_phys))
            if phys_key is not None:
                if phys_key in counted_physical_keys:
                    count_this = False
                    dup_phys = True
                elif count_this:
                    counted_physical_keys.add(phys_key)
            if count_this:
                raw_conditions.append((contact, ()))
                effective_conditions.append((contact, severe))
            entry = {
                "declared_chain": hs_chain,
                "declared_scheme": hs_scheme,
                "declared_number": hs_num_i,
                "declared_ins_code": hs_ins or None,
                "resolved_chain": rr.auth_asym_id,
                "resolved_auth_seq_id": rr.auth_seq_id,
                "resolved_ins_code": normalize_ins_code(rr.ins_code) or None,
                "resolved_label_seq_id": rr.label_seq_id,
                "comp_id": rr.comp_id,
                "expected_residue": expected_res or None,
                "resolved": True,
                "resolution_status": "RESOLVED",
                "resolution_note": res_note,
                "min_distance_angstrom": round(min_d, 4) if exact_distance else None,
                "raw_hit": None if _exact(raw) is None else bool(raw[0]),
                "severe_clash": None if _exact(clash) is None else bool(clash[0]),
                "effective_hit": None if _exact(hit) is None else bool(hit[0]),
                "duplicate_of_physical_residue": dup_phys,
                "counted_for_hits": count_this,
            }
            hotspot_details.append(entry)
            if clash[0] and count_this:
                clashing_hotspots.append(entry)

    raw_range = _count_range(raw_conditions, domains)
    hits_range = _count_range(effective_conditions, domains)
    unresolved_count = len(unresolved_hotspots)
    hotspot_verdict: str
    assessed_sites = any(d["resolved"] for d in hotspot_details)
    if not assessed_sites:
        hotspot_verdict = "UNASSESSED"
    elif min_hotspot_hits is None:
        hotspot_verdict = "OBSERVED_NO_THRESHOLD"
    elif hits_range[0] >= int(min_hotspot_hits):
        hotspot_verdict = "MET"
    elif hits_range[1] + unresolved_count >= int(min_hotspot_hits):
        # Unresolved site(s) could alter pass/fail outcome: report honestly as UNASSESSED, never false UNMET!
        hotspot_verdict = "UNASSESSED"
    else:
        hotspot_verdict = "UNMET"

    def count(bounds):
        return _exact(bounds) if resolved_measurement else bounds[0]

    return {
        "count_projection": "exact_or_range" if resolved_measurement else "guaranteed_lower_bound",
        **({"receptor_chains": list(receptor_scope)} if receptor_chain_ids else {}),
        "cross_interface_severe_clash_status": clash_status(cross_range),
        "clash_cutoff_angstrom": clash_cutoff_angstrom,
        "hotspot_contact_cutoff_angstrom": hotspot_contact_cutoff_angstrom,
        "valid_backbone_fraction": lig.valid_backbone_fraction,
        "valid_sidechain_atom_fraction": lig.valid_sidechain_atom_fraction,
        "origin_unplaced_sidechain_atoms": lig.origin_unplaced_sidechain_atoms,
        "all_atom_assessable": all_atom_assessable,
        "intra_ring_clash_count": count(intra_range),
        "intra_ring_clash_count_range": list(intra_range),
        "intra_ring_backbone_clash_count": count(bb_range),
        "intra_ring_backbone_clash_count_range": list(bb_range),
        "intra_ring_clashes": intra_all_atom[:50],
        "all_atom_clash_status": all_atom_clash_status,
        "backbone_clash_status": backbone_clash_status,
        "cross_interface_severe_clash_count": count(cross_range),
        "cross_interface_severe_clash_count_range": list(cross_range),
        "cross_interface_severe_clashes": cross_clashes[:50],
        "raw_hotspot_hits": count(raw_range) if assessed_sites or not resolved_measurement else None,
        "raw_hotspot_hits_range": list(raw_range) if assessed_sites else None,
        "effective_hotspot_hits": count(hits_range) if assessed_sites or not resolved_measurement else None,
        "effective_hotspot_hits_range": list(hits_range) if assessed_sites else None,
        "clashing_hotspot_count": len(clashing_hotspots),
        "clashing_hotspots": clashing_hotspots,
        "unresolved_hotspot_count": unresolved_count,
        "unresolved_hotspots": unresolved_hotspots,
        "hotspot_resolution_strategy": resolution_strategy,
        "min_hotspot_hits": min_hotspot_hits,
        "hotspot_verdict": hotspot_verdict,
        "hotspot_details": hotspot_details,
    }


def check_receptor_conservation(
    observed_chain: ChainRecord,
    *,
    expected_sequence: str | None = None,
    reference_chain: ChainRecord | None = None,
) -> dict[str, Any]:
    """Verify full-length fixed-receptor residue conservation position by position."""
    ref_seq = expected_sequence if expected_sequence else (reference_chain.sequence if reference_chain else None)
    if not ref_seq:
        return {
            "status": "UNASSESSED",
            "conserved": None,
            "mutation_count": None,
            "reference_length": 0,
            "observed_length": observed_chain.length,
            "mutations": [],
        }

    obs_seq = observed_chain.sequence
    mutations: list[dict[str, Any]] = []
    min_len = min(len(ref_seq), len(obs_seq))
    for i in range(min_len):
        if ref_seq[i] != obs_seq[i]:
            mutations.append({
                "index_1based": i + 1,
                "auth_seq_id": observed_chain.residues[i].auth_seq_id,
                "expected": ref_seq[i],
                "observed": obs_seq[i],
            })
    length_diff = abs(len(ref_seq) - len(obs_seq))
    total_diffs = len(mutations) + length_diff
    return {
        "status": "CONSERVED" if total_diffs == 0 else "MUTATED",
        "conserved": total_diffs == 0,
        "mutation_count": len(mutations),
        "length_difference": length_diff,
        "reference_length": len(ref_seq),
        "observed_length": len(obs_seq),
        "mutations": mutations[:100],
    }
