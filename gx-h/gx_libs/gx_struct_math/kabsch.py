"""Exact pure-Python SO(3) Kabsch alignment (det(R) = +1, no reflections) and
direct receptor-aligned inter-model ligand pose RMSD(A, B).

Zero third-party dependencies (pure stdlib math), so this module executes identically
in `control-plane-python`, isolated `gx_python_transform` (`python3 -I -B`), and any
plugin interpreter.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .cofold_correspondence import corresponding_residues
from .parser import ChainRecord, ParsedStructure, ResidueRecord

Vec3 = tuple[float, float, float]
Mat3 = tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]


def _vec_sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec_add(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _vec_dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec_cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec_norm(a: Vec3) -> float:
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _mat_mul(A: list[list[float]], B: list[list[float]]) -> list[list[float]]:
    return [
        [sum(A[i][k] * B[k][j] for k in range(3)) for j in range(3)]
        for i in range(3)
    ]


def _mat_transpose(A: list[list[float]]) -> list[list[float]]:
    return [[A[j][i] for j in range(3)] for i in range(3)]


def _mat_vec(A: Sequence[Sequence[float]], v: Vec3) -> Vec3:
    return (
        A[0][0] * v[0] + A[0][1] * v[1] + A[0][2] * v[2],
        A[1][0] * v[0] + A[1][1] * v[1] + A[1][2] * v[2],
        A[2][0] * v[0] + A[2][1] * v[1] + A[2][2] * v[2],
    )


def mat3_det(M: Sequence[Sequence[float]]) -> float:
    return (
        M[0][0] * (M[1][1] * M[2][2] - M[1][2] * M[2][1])
        - M[0][1] * (M[1][0] * M[2][2] - M[1][2] * M[2][0])
        + M[0][2] * (M[1][0] * M[2][1] - M[1][1] * M[2][0])
    )


def _jacobi_eigen_3x3(sym: list[list[float]], max_iter: int = 80, tol: float = 1e-15) -> tuple[list[float], list[list[float]]]:
    """Exact Jacobi eigendecomposition of a 3x3 real symmetric matrix.

    Returns (eigenvalues_desc, V_cols) where column k of V_cols is the unit eigenvector
    for eigenvalues_desc[k], sorted descending by eigenvalue.
    """
    A = [[float(sym[i][j]) for j in range(3)] for i in range(3)]
    V = [[1.0 if i == j else 0.0 for j in range(3)] for i in range(3)]

    for _ in range(max_iter):
        # Find largest off-diagonal element
        p, q = 0, 1
        max_off = abs(A[0][1])
        for i, j in ((0, 2), (1, 2)):
            if abs(A[i][j]) > max_off:
                max_off = abs(A[i][j])
                p, q = i, j
        if max_off <= tol:
            break
        app = A[p][p]
        aqq = A[q][q]
        apq = A[p][q]
        if abs(app - aqq) < 1e-30:
            theta = math.pi / 4.0 if apq >= 0.0 else -math.pi / 4.0
        else:
            theta = 0.5 * math.atan2(2.0 * apq, aqq - app)
        c = math.cos(theta)
        s = math.sin(theta)
        # Rotate A <- G^T A G
        A[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq
        A[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq
        A[p][q] = 0.0
        A[q][p] = 0.0
        r = 3 - p - q
        arp = A[r][p]
        arq = A[r][q]
        A[r][p] = A[p][r] = c * arp - s * arq
        A[r][q] = A[q][r] = s * arp + c * arq
        # Accumulate eigenvectors V <- V G
        for i in range(3):
            vip = V[i][p]
            viq = V[i][q]
            V[i][p] = c * vip - s * viq
            V[i][q] = s * vip + c * viq

    evals = [A[0][0], A[1][1], A[2][2]]
    order = sorted(range(3), key=lambda k: evals[k], reverse=True)
    evals_sorted = [evals[k] for k in order]
    V_sorted = [[V[i][k] for k in order] for i in range(3)]
    # Normalize columns
    for k in range(3):
        nrm = math.sqrt(sum(V_sorted[i][k] ** 2 for i in range(3)))
        if nrm > 0:
            for i in range(3):
                V_sorted[i][k] /= nrm
    return evals_sorted, V_sorted


def _svd_3x3(H: list[list[float]]) -> tuple[list[list[float]], list[float], list[list[float]]]:
    """Compute U, S, V such that H = U * diag(S) * V^T with U, V orthogonal 3x3."""
    Ht = _mat_transpose(H)
    HtH = _mat_mul(Ht, H)
    evals, V = _jacobi_eigen_3x3(HtH)
    sigmas = [math.sqrt(max(0.0, ev)) for ev in evals]

    # Ensure V is right-handed (det(V) = +1) for cleaner handling of rank-deficient cases
    if mat3_det(V) < 0.0:
        for i in range(3):
            V[i][2] = -V[i][2]

    # Build U columns from H * v_k / sigma_k for non-zero singular values
    u_cols: list[Vec3 | None] = [None, None, None]
    tol = max(1e-12, (sigmas[0] if sigmas else 0.0) * 1e-10)
    valid_indices: list[int] = []
    for k in range(3):
        if sigmas[k] > tol:
            vk = (V[0][k], V[1][k], V[2][k])
            hv = _mat_vec(H, vk)
            u_raw = (hv[0] / sigmas[k], hv[1] / sigmas[k], hv[2] / sigmas[k])
            # Orthogonalize against earlier u_cols for numerical precision
            for prev_k in valid_indices:
                prev = u_cols[prev_k]
                assert prev is not None
                proj = _vec_dot(u_raw, prev)
                u_raw = (u_raw[0] - proj * prev[0], u_raw[1] - proj * prev[1], u_raw[2] - proj * prev[2])
            nrm = _vec_norm(u_raw)
            if nrm > 1e-12:
                u_cols[k] = (u_raw[0] / nrm, u_raw[1] / nrm, u_raw[2] / nrm)
                valid_indices.append(k)

    # Complete orthonormal basis for any zero/degenerate singular values
    basis = [(1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]
    if len(valid_indices) == 2:
        u0 = u_cols[valid_indices[0]]
        u1 = u_cols[valid_indices[1]]
        assert u0 is not None and u1 is not None
        u2 = _vec_cross(u0, u1)
        nrm = _vec_norm(u2)
        u2 = (u2[0] / nrm, u2[1] / nrm, u2[2] / nrm)
        missing_k = next(k for k in range(3) if k not in valid_indices)
        u_cols[missing_k] = u2
    elif len(valid_indices) == 1:
        u0 = u_cols[valid_indices[0]]
        assert u0 is not None
        # Pick basis vector least parallel to u0
        b = min(basis, key=lambda e: abs(_vec_dot(e, u0)))
        proj = _vec_dot(b, u0)
        u1 = (b[0] - proj * u0[0], b[1] - proj * u0[1], b[2] - proj * u0[2])
        nrm1 = _vec_norm(u1)
        u1 = (u1[0] / nrm1, u1[1] / nrm1, u1[2] / nrm1)
        u2 = _vec_cross(u0, u1)
        nrm2 = _vec_norm(u2)
        u2 = (u2[0] / nrm2, u2[1] / nrm2, u2[2] / nrm2)
        rem = [k for k in range(3) if k not in valid_indices]
        u_cols[rem[0]] = u1
        u_cols[rem[1]] = u2
    elif len(valid_indices) == 0:
        u_cols = list(basis)

    U = [[u_cols[k][i] for k in range(3)] for i in range(3)]  # type: ignore[index]
    return U, sigmas, V


def kabsch_align_proper(
    mobile_pts: Sequence[Vec3],
    ref_pts: Sequence[Vec3],
) -> dict[str, Any]:
    """Compute proper rotation R in SO(3) (det(R) = +1) and translation t minimizing
    sum_i || (R @ mobile_pts[i] + t) - ref_pts[i] ||^2.

    Never allows improper reflections (det(R) = -1).
    """
    if len(mobile_pts) != len(ref_pts):
        raise ValueError(f"Point count mismatch: mobile={len(mobile_pts)} vs ref={len(ref_pts)}")
    n = len(mobile_pts)
    if n < 3:
        raise ValueError(f"Proper Kabsch alignment requires at least 3 paired points, got {n}")

    # Centroids
    cm = (
        sum(p[0] for p in mobile_pts) / n,
        sum(p[1] for p in mobile_pts) / n,
        sum(p[2] for p in mobile_pts) / n,
    )
    cr = (
        sum(q[0] for q in ref_pts) / n,
        sum(q[1] for q in ref_pts) / n,
        sum(q[2] for q in ref_pts) / n,
    )

    # Cross-covariance H = P_c^T Q_c (3x3)
    H = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    for p, q in zip(mobile_pts, ref_pts):
        px, py, pz = p[0] - cm[0], p[1] - cm[1], p[2] - cm[2]
        qx, qy, qz = q[0] - cr[0], q[1] - cr[1], q[2] - cr[2]
        H[0][0] += px * qx
        H[0][1] += px * qy
        H[0][2] += px * qz
        H[1][0] += py * qx
        H[1][1] += py * qy
        H[1][2] += py * qz
        H[2][0] += pz * qx
        H[2][1] += pz * qy
        H[2][2] += pz * qz

    U, sigmas, V = _svd_3x3(H)
    Ut = _mat_transpose(U)
    R0 = _mat_mul(V, Ut)
    d = 1.0 if mat3_det(R0) >= 0.0 else -1.0
    D = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, d]]
    R = _mat_mul(_mat_mul(V, D), Ut)
    det_r = mat3_det(R)

    # Translation t = cr - R @ cm
    rcm = _mat_vec(R, cm)
    t = (cr[0] - rcm[0], cr[1] - rcm[1], cr[2] - rcm[2])

    sq_sum = 0.0
    for p, q in zip(mobile_pts, ref_pts):
        rp = _mat_vec(R, p)
        dx = (rp[0] + t[0]) - q[0]
        dy = (rp[1] + t[1]) - q[1]
        dz = (rp[2] + t[2]) - q[2]
        sq_sum += dx * dx + dy * dy + dz * dz
    rmsd = math.sqrt(sq_sum / n)

    return {
        "rotation": tuple(tuple(row) for row in R),
        "translation": t,
        "det_R": det_r,
        "reflection_corrected": d < 0.0,
        "rmsd_angstrom": rmsd,
        "paired_count": n,
        "singular_values": tuple(sigmas),
    }


def apply_rigid_transform(
    pts: Sequence[Vec3],
    rotation: Sequence[Sequence[float]],
    translation: Vec3,
) -> list[Vec3]:
    out: list[Vec3] = []
    tx, ty, tz = translation
    for p in pts:
        rp = _mat_vec(rotation, p)
        out.append((rp[0] + tx, rp[1] + ty, rp[2] + tz))
    return out


def direct_rmsd(pts_a: Sequence[Vec3], pts_b: Sequence[Vec3]) -> float:
    """Direct corresponding-point RMSD with zero re-fitting and zero cyclic shift."""
    if len(pts_a) != len(pts_b):
        raise ValueError(f"Atom count mismatch: {len(pts_a)} vs {len(pts_b)}")
    if not pts_a:
        raise ValueError("Cannot compute RMSD over 0 atom pairs")
    sq = 0.0
    for a, b in zip(pts_a, pts_b):
        dx = a[0] - b[0]
        dy = a[1] - b[1]
        dz = a[2] - b[2]
        sq += dx * dx + dy * dy + dz * dz
    return math.sqrt(sq / len(pts_a))


def _pair_receptor_ca(
    rec_a: ChainRecord,
    rec_b: ChainRecord,
    *,
    crosswalk: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[list[Vec3], list[Vec3], list[dict[str, Any]]]:
    """Pair fixed receptor CA coordinates between two structures using crosswalk or exact numbering."""
    pts_a: list[Vec3] = []
    pts_b: list[Vec3] = []
    pairs_meta: list[dict[str, Any]] = []

    by_auth_a = rec_a.by_auth_key()
    by_auth_b = rec_b.by_auth_key()
    by_label_a = rec_a.by_label_seq()
    by_label_b = rec_b.by_label_seq()
    coords_a = {r.index: ca.coord for r in rec_a.residues if (ca := r.unique_site("CA"))}
    coords_b = {r.index: ca.coord for r in rec_b.residues if (ca := r.unique_site("CA"))}

    if crosswalk:
        for entry in crosswalk:
            auth_num = entry.get("auth_seq_id")
            if auth_num is None:
                auth_num = entry.get("author_number")
            label_num = entry.get("label_seq_id")
            if label_num is None:
                label_num = entry.get("label_number")
            auth_key = (int(auth_num), str(entry.get("ins_code") or "").strip()) if auth_num is not None else None
            ra = by_auth_a.get(auth_key) or (
                by_label_a.get(int(label_num)) if label_num is not None else None
            )
            rb = by_auth_b.get(auth_key) or (
                by_label_b.get(int(label_num)) if label_num is not None else None
            )
            if ra is None or rb is None:
                continue
            if ra.index not in coords_a or rb.index not in coords_b:
                continue
            pts_a.append(coords_a[ra.index])
            pts_b.append(coords_b[rb.index])
            pairs_meta.append({
                "auth_seq_a": ra.auth_seq_id,
                "auth_seq_b": rb.auth_seq_id,
                "comp_a": ra.comp_id,
                "comp_b": rb.comp_id,
            })
        if len(pts_a) >= 3:
            return pts_a, pts_b, pairs_meta
        # A partial crosswalk and the fallback can describe the very same coordinate pairs.
        pts_a.clear()
        pts_b.clear()
        pairs_meta.clear()

    # Try exact auth_seq_id overlap first (when both chains share numbering)
    common_auth = sorted(set(by_auth_a) & set(by_auth_b))
    auth_pairs: list[tuple[ResidueRecord, ResidueRecord]] = []
    for num in common_auth:
        ra, rb = by_auth_a[num], by_auth_b[num]
        if ra.index in coords_a and rb.index in coords_b and ra.one_letter == rb.one_letter:
            auth_pairs.append((ra, rb))

    # Also check sequential index pairing if chains have identical sequence (e.g. author 3..117 vs label 1..115)
    seq_pairs: list[tuple[ResidueRecord, ResidueRecord]] = []
    if rec_a.sequence == rec_b.sequence and rec_a.length == rec_b.length:
        for ra, rb in zip(rec_a.residues, rec_b.residues):
            if ra.index in coords_a and rb.index in coords_b:
                seq_pairs.append((ra, rb))

    chosen = seq_pairs if len(seq_pairs) > len(auth_pairs) else auth_pairs
    for ra, rb in chosen:
        pts_a.append(coords_a[ra.index])
        pts_b.append(coords_b[rb.index])
        pairs_meta.append({
            "auth_seq_a": ra.auth_seq_id,
            "auth_seq_b": rb.auth_seq_id,
            "comp_a": ra.comp_id,
            "comp_b": rb.comp_id,
        })
    return pts_a, pts_b, pairs_meta


def _ligand_pairs(left, right, *, expected_sequence, require_identity):
    """Residue correspondence and denominator for a direct, unshifted ligand comparison."""
    labelled = left.has_explicit_label_seq and right.has_explicit_label_seq
    a, b = left.numbered_residues(label=labelled), right.numbered_residues(label=labelled)
    if labelled:
        positions = set(left.construct_positions) | set(right.construct_positions)
        positions.update(range(1, len(expected_sequence) + 1))
    else:
        # A complete, ordered identical sequence establishes a bijection even when the two
        # writers used different author numbering. Never bridge a missing internal residue by zip.
        if (left.sequence == right.sequence and len(a) == len(b)
                and {k for k, _ in a} != {k for k, _ in b}
                and max(len(expected_sequence), left.construct_length or 0, right.construct_length or 0) <= len(a)):
            a, b = list(enumerate(left.residues, 1)), list(enumerate(right.residues, 1))
        positions = set()
    positions.update(key for key, _ in (*a, *b))
    pairs = []
    for key, ra, rb in corresponding_residues(a, b):
        if require_identity and ra.comp_id != rb.comp_id:
            continue
        if labelled:
            if expected_sequence and not (0 < key <= len(expected_sequence) and
                                           ra.one_letter == rb.one_letter == expected_sequence[key - 1]):
                continue
            if any(ch.construct_positions.get(key, r.comp_id) != r.comp_id for ch, r in ((left, ra), (right, rb))):
                continue
        pairs.append((ra, rb))
    denominator = max(len(positions), len(a), len(b), len(expected_sequence),
                      left.construct_length or 0, right.construct_length or 0)
    sequence_agrees = not expected_sequence or (
        left.sequence == right.sequence == expected_sequence or labelled
    )
    return pairs, denominator, sequence_agrees


def receptor_aligned_ligand_rmsd(
    struct_a: ParsedStructure,
    struct_b: ParsedStructure,
    *,
    receptor_chain_a: str | Sequence[str],
    receptor_chain_b: str | Sequence[str],
    ligand_chain_a: str,
    ligand_chain_b: str,
    crosswalk: Sequence[Mapping[str, Any]] | None = None,
    ligand_atoms: Sequence[str] = ("CA",),
    require_identical_ligand_sequence: bool = True,
    expected_ligand_sequence: str | None = None,
) -> dict[str, Any]:
    """Superpose fixed receptor CA with det(R)=+1 Kabsch and compute direct ligand RMSD(A, B).

    - Superposes `struct_b` receptor onto `struct_a` receptor via proper Kabsch (det(R) = +1).
    - Applies that receptor transformation directly to `struct_b`'s ligand coordinates.
    - Computes corresponding-atom RMSD(A, B) with NO ligand re-fit and NO free cyclic shift.
    """
    receptors_a = (receptor_chain_a,) if isinstance(receptor_chain_a, str) else tuple(receptor_chain_a)
    receptors_b = (receptor_chain_b,) if isinstance(receptor_chain_b, str) else tuple(receptor_chain_b)
    lig_a = struct_a.chain(ligand_chain_a)
    lig_b = struct_b.chain(ligand_chain_b)
    if lig_a is None or lig_b is None:
        raise ValueError(
            f"Missing ligand chain: A[{ligand_chain_a}]={lig_a is not None}, "
            f"B[{ligand_chain_b}]={lig_b is not None}"
        )
    rec_pts_a, rec_pts_b = [], []
    if len(receptors_a) != len(receptors_b):
        raise ValueError("Receptor chains have no one-to-one correspondence")
    for name_a, name_b in zip(receptors_a, receptors_b):
        rec_a, rec_b = struct_a.chain(name_a), struct_b.chain(name_b)
        if rec_a is None or rec_b is None:
            raise ValueError(f"Missing receptor chain: A[{name_a}], B[{name_b}]")
        a, b, _ = _pair_receptor_ca(rec_a, rec_b, crosswalk=crosswalk)
        if not a:
            raise ValueError(f"No corresponding receptor CAs: A[{name_a}], B[{name_b}]")
        rec_pts_a.extend(a)
        rec_pts_b.extend(b)
    if len(rec_pts_a) < 3:
        raise ValueError(f"Insufficient paired receptor CA atoms ({len(rec_pts_a)} < 3)")

    fit = kabsch_align_proper(mobile_pts=rec_pts_b, ref_pts=rec_pts_a)

    atom_set = tuple(dict.fromkeys(ligand_atoms))
    pairs, residues_expected, sequence_agrees = _ligand_pairs(
        lig_a, lig_b, expected_sequence=expected_ligand_sequence or "", require_identity=require_identical_ligand_sequence,
    )
    expected_count = len(atom_set) * residues_expected
    lig_pts_a: list[Vec3] = []
    lig_pts_b: list[Vec3] = []
    for ra, rb in pairs:
        for aname in atom_set:
            aa = ra.unique_site(aname)
            ab = rb.unique_site(aname)
            if aa is not None and ab is not None:
                lig_pts_a.append(aa.coord)
                lig_pts_b.append(ab.coord)
    lig_pts_b_aligned = apply_rigid_transform(lig_pts_b, fit["rotation"], fit["translation"])
    observed_rmsd = direct_rmsd(lig_pts_a, lig_pts_b_aligned) if lig_pts_a else None

    return {
        "ligand_rmsd_angstrom": observed_rmsd if len(lig_pts_a) == expected_count and sequence_agrees else None,
        "observed_ligand_rmsd_angstrom": observed_rmsd,
        "receptor_ca_rmsd_angstrom": fit["rmsd_angstrom"],
        "det_R": fit["det_R"],
        "reflection_corrected": fit["reflection_corrected"],
        "paired_receptor_ca_count": fit["paired_count"],
        "paired_ligand_atom_count": len(lig_pts_a),
        "expected_ligand_atom_count": expected_count,
        "ligand_atoms": list(atom_set),
        "ligand_sequence_a": lig_a.sequence,
        "ligand_sequence_b": lig_b.sequence,
        "no_ligand_refit": True,
        "no_cyclic_shift": True,
    }
