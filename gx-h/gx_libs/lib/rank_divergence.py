"""Domain-general pure-stdlib cross-model rank correlation & rank-inversion detector (`gx_libs/lib/`)."""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence


def _avg_ranks(values: Sequence[float], *, lower_is_better: bool = True) -> list[float]:
    n = len(values)
    order = sorted(range(n), key=lambda i: (values[i] if lower_is_better else -values[i]))
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_r = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_r
        i = j + 1
    return ranks


def _spearman(r1: Sequence[float], r2: Sequence[float]) -> float | None:
    n = len(r1)
    if n < 2:
        return None
    m1, m2 = sum(r1) / n, sum(r2) / n
    num = sum((a - m1) * (b - m2) for a, b in zip(r1, r2))
    d1 = math.sqrt(sum((a - m1) ** 2 for a in r1))
    d2 = math.sqrt(sum((b - m2) ** 2 for b in r2))
    if d1 == 0.0 or d2 == 0.0:
        return None
    return round(num / (d1 * d2), 4)


def compare_rankings(
    rows: Sequence[Mapping[str, Any]],
    *,
    id_col: str,
    score_cols: Sequence[str],
    lower_is_better: Mapping[str, bool] | None = None,
    top_k: int = 5,
) -> dict[str, Any]:
    """Compare candidate rankings across score columns and flag large cross-model rank inversions."""
    cols = [str(c) for c in score_cols]
    lib_map = {str(k): bool(v) for k, v in (lower_is_better or {}).items()}
    valid = [
        r for r in rows
        if r.get(id_col) is not None and all(isinstance(r.get(c), (int, float)) and not isinstance(r.get(c), bool) and math.isfinite(float(r[c])) for c in cols)
    ]
    n = len(valid)
    if n < 2 or len(cols) < 2:
        return {"n_comparable": n, "spearman": {}, "rank_inversions": [], "warnings": []}
    ranks_by_col = {
        c: _avg_ranks([float(r[c]) for r in valid], lower_is_better=lib_map.get(c, True))
        for c in cols
    }
    spearman: dict[str, float | None] = {}
    for i in range(len(cols)):
        for j in range(i + 1, len(cols)):
            c1, c2 = cols[i], cols[j]
            spearman[f"{c1}__vs__{c2}"] = _spearman(ranks_by_col[c1], ranks_by_col[c2])
    inversions: list[dict[str, Any]] = []
    min_gap = max(3, n // 3)
    for idx, r in enumerate(valid):
        cid = str(r[id_col])
        r_map = {c: round(ranks_by_col[c][idx], 2) for c in cols}
        best_r, worst_r = min(r_map.values()), max(r_map.values())
        if best_r <= top_k and (worst_r - best_r) >= min_gap:
            inversions.append({
                "id": cid,
                "ranks": r_map,
                "max_rank_gap": round(worst_r - best_r, 2),
            })
    inversions.sort(key=lambda x: (-float(x["max_rank_gap"]), x["id"]))
    warnings = [
        f"{inv['id']}: rank divergence across models ({', '.join(f'{c}=#{rk:g}' for c, rk in inv['ranks'].items())})"
        for inv in inversions[:3]
    ]
    return {"n_comparable": n, "spearman": spearman, "rank_inversions": inversions, "warnings": warnings}


__all__ = ["compare_rankings"]
