"""Domain-general joint multi-order inference, identifiability audit & per-item divergence forensics.

Pure NumPy/SciPy diagnostic & benchmark primitive (`0` core LOC, zero hardcoded domain priors):
  - Evaluates transparent baselines (`mean_baseline`, `additive_only`, `additive_ridge`) side-by-side
    with a scale-invariant, closed-form PSD ANOVA-2 hierarchical GP (`joint_anova2_gp`) with exact
    analytic gradients on identical leakage-free folds (concatenated multi-group CV, never overwritten).
  - Audits combinatorial design matrix rank, exact candidate identifiability, and baseline-aware
    observed cycle residuals.
  - Emits `summary.json`, `predictions.csv`, and `divergence.csv` (highlighting top disagreements,
    exact additive/interaction/feature decomposition, correlated GP Top-1 flip probability, and sign checks).
"""
from __future__ import annotations

import os

# Prevent BLAS thread oversubscription on high-core hosts unless caller explicitly configured threads.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import argparse
import csv
import json
import math
from pathlib import Path
import re
from typing import Any

import numpy as np
from scipy.optimize import minimize
from scipy.special import ndtr
from scipy.stats import rankdata

GX_METHOD_SPEC = {
    "id": "stat-joint-model@1",
    "tier": "diagnostic",
    "description": "Domain-general joint multi-order inference, identifiability & CV divergence audit (NumPy/SciPy).",
    "env_id": "control-plane-python",
    "inputs": [
        {"role": "measured", "required": True},
        {"role": "candidates", "required": False},
        {"role": "external_preds", "required": False},
    ],
    "outputs": [
        {"name": "summary.json", "object_type": "stat.joint_summary/1"},
        {"name": "predictions.csv", "object_type": "table"},
        {"name": "divergence.csv", "object_type": "table"},
    ],
    "parameter_defaults": {
        "id_col": "",
        "target": "",
        "components_col": "",
        "component_sep": "+",
        "features": "",
        "group_map": "",
        "sign_priors": "",
        "external_provenance": "descriptive_unknown",
        "direction": "min",
    },
    "resources": {"cpu_threads": 2, "memory_mib": 4096, "wall_seconds": 120},
    "method_card": {
        "family": "statistical_inference",
        "mechanism": "nested_cv_joint_anova2_gp_and_divergence_forensics",
        "applicable_domain": {
            "inputs": [
                "csv", "json", "table", "tabular", "regression", "statistics", "cv",
                "prediction", "modeling", "ranking", "calibration", "combinations",
                "identifiability", "combinatorial", "extrapolation", "epistasis",
                "multi_mutant", "variants", "ddg", "binding", "alloys", "materials", "hardness",
                "uncertainty", "divergence", "gp", "ridge", "diagnostics",
            ],
        },
        "contract": {
            "models": "always compares mean_baseline, additive_only, additive_ridge, and joint_anova2_gp on identical inside-fold scaled CV splits",
            "identifiability": "SVD row-space test on component incidence matrix + baseline-aware strictly observed multi-order cycle residuals (no imputation)",
            "external_preds": "pass --external-provenance oof|independent|descriptive_unknown; descriptive_unknown is never treated as leakage-free CV",
            "outputs": "summary.json (CV metrics + identifiability), predictions.csv, divergence.csv (mu_add/int/feat, sd_epi/pred, p_beats_top1, sign_prior_check)",
        },
    },
    "input_slots": {
        "measured": {"object_type": "table"},
        "candidates": {"object_type": "table"},
        "external_preds": {"object_type": "table"},
    },
    "reusable": True,
}

_TARGET_EXACT = {"y", "target", "label", "response", "outcome", "ddg", "score", "value"}
_TARGET_WORDS_RE = re.compile(r"(^|_)(ddg|target|label|response|outcome|y|score|value)($|_)")


def _load_table(path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    txt = path.read_text(encoding="utf-8", errors="replace").strip()
    if not txt:
        return [], []
    if txt.startswith(("[", "{")):
        doc = json.loads(txt)
        rows = doc if isinstance(doc, list) else (doc.get("rows") or doc.get("data") or [])
        cols = list(dict.fromkeys(k for r in rows if isinstance(r, dict) for k in r.keys()))
        return cols, [dict(r) for r in rows if isinstance(r, dict)]
    rdr = csv.DictReader(txt.splitlines())
    return list(rdr.fieldnames or ()), [dict(r) for r in rdr]


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    if not s or s.lower() in ("nan", "na", "null", "none", "inf", "-inf"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _parse_components(raw: str, sep: str) -> list[tuple[str, float]]:
    s = str(raw or "").strip()
    if not s or s.upper() in ("WT", "BASELINE", "NONE", "CONTROL"):
        return []
    pat = re.escape(sep) if sep else r"[+,;]"
    out: list[tuple[str, float]] = []
    for tok in re.split(pat, s):
        t = tok.strip()
        if not t:
            continue
        if "=" in t:
            k, w_s = t.rsplit("=", 1)
            w = _to_float(w_s)
            if w is not None:
                if abs(w) > 0.0:
                    out.append((k.strip(), w))
                continue
        out.append((t, 1.0))
    return out


def _metrics(y_true: np.ndarray, y_pred: np.ndarray, sd: np.ndarray | None = None) -> dict[str, Any]:
    mask = np.isfinite(y_true) & np.isfinite(y_pred)
    yt, yp = y_true[mask], y_pred[mask]
    n = int(yt.size)
    if n == 0:
        return {"n": 0}
    err = yp - yt
    rmse = float(np.sqrt(np.mean(err * err)))
    mae = float(np.mean(np.abs(err)))
    mse_bias = float(np.mean(err))
    mse_r = round(mse_bias, 5)
    res: dict[str, Any] = {
        "n": n,
        "rmse": round(rmse, 5),
        "mae": round(mae, 5),
        "mean_signed_error": 0.0 if mse_r == 0.0 else mse_r,
    }
    var_t = float(np.var(yt))
    var_p = float(np.var(yp))
    if n >= 3 and var_p > max(1e-18, 1e-12 * var_t):
        mu_t = float(np.mean(yt))
        mu_p = float(np.mean(yp))
        cov_pt = float(np.mean((yp - mu_p) * (yt - mu_t)))
        slope = cov_pt / var_p
        intercept = mu_t - slope * mu_p
        res["calibration_slope"] = round(slope, 5)
        res["calibration_intercept"] = round(intercept, 5)
    if n >= 3 and np.std(yt) > 1e-12 and np.std(yp) > 1e-12:
        res["pearson"] = round(float(np.corrcoef(yt, yp)[0, 1]), 5)
        rt = rankdata(yt, method="average")
        rp = rankdata(yp, method="average")
        if np.std(rt) > 1e-12 and np.std(rp) > 1e-12:
            res["spearman"] = round(float(np.corrcoef(rt, rp)[0, 1]), 5)
    if sd is not None:
        sdm = sd[mask]
        ok_s = np.isfinite(sdm) & (sdm > 1e-9)
        if np.any(ok_s):
            lo = yp[ok_s] - 1.64485 * sdm[ok_s]
            hi = yp[ok_s] + 1.64485 * sdm[ok_s]
            cov = float(np.mean((yt[ok_s] >= lo) & (yt[ok_s] <= hi)))
            v = sdm[ok_s] ** 2
            nll = float(np.mean(0.5 * (np.log(2.0 * math.pi * v) + ((yt[ok_s] - yp[ok_s]) ** 2) / v)))
            res["pi90_coverage"] = round(cov, 4)
            res["gaussian_nll"] = round(nll, 5)
    return res


def _fit_scale_features(X_tr: np.ndarray, X_te: np.ndarray) -> tuple[np.ndarray, np.ndarray, list[int]]:
    if X_tr.shape[1] == 0:
        return np.zeros((X_tr.shape[0], 0)), np.zeros((X_te.shape[0], 0)), []
    fin = np.isfinite(X_tr)
    med = np.zeros(X_tr.shape[1], dtype=float)
    for j in range(X_tr.shape[1]):
        if np.any(fin[:, j]):
            med[j] = float(np.median(X_tr[fin[:, j], j]))
    tr_f = np.where(fin, X_tr, med)
    te_f = np.where(np.isfinite(X_te), X_te, med)
    mu = tr_f.mean(axis=0)
    sd = tr_f.std(axis=0)
    keep = [i for i in range(X_tr.shape[1]) if sd[i] > 1e-10]
    if not keep:
        return np.zeros((X_tr.shape[0], 0)), np.zeros((X_te.shape[0], 0)), []
    return (tr_f[:, keep] - mu[keep]) / sd[keep], (te_f[:, keep] - mu[keep]) / sd[keep], keep


def _fit_predict_ridge(Z_tr: np.ndarray, y_tr: np.ndarray, Z_te: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
    """Closed-form centered SVD inner-LOO ridge regression with exact 1/n intercept leverage."""
    y_mu = float(np.mean(y_tr))
    yc = y_tr - y_mu
    n, p = Z_tr.shape
    if p == 0 or n < 2 or float(np.std(yc)) < 1e-12:
        return np.full(Z_te.shape[0], y_mu), np.zeros(p), 1.0
    z_mu = Z_tr.mean(axis=0)
    Zc = Z_tr - z_mu
    Z_te_c = Z_te - z_mu
    U, s, Vt = np.linalg.svd(Zc, full_matrices=False)
    uty = U.T @ yc
    best_lam, best_mse = 1.0, float("inf")
    inv_n = 1.0 / float(n)
    for lam in np.logspace(-4, 4, 33):
        filt = (s * s) / (s * s + lam)
        yhat = U @ (filt * uty)
        h_diag = np.clip(inv_n + (U * U) @ filt, 0.0, 0.9999)
        loo_err = (yc - yhat) / (1.0 - h_diag)
        mse = float(np.mean(loo_err * loo_err))
        if mse < best_mse:
            best_mse, best_lam = mse, float(lam)
    coef = Vt.T @ ((s / (s * s + best_lam)) * uty)
    return y_mu + Z_te_c @ coef, coef, best_lam


def _anova2_pair_gram(A1: np.ndarray, A2: np.ndarray) -> np.ndarray:
    """Closed-form exact PSD ANOVA-2 pairwise interaction kernel (valid for binary & continuous weights)."""
    if A1.shape[1] == 0:
        return np.zeros((A1.shape[0], A2.shape[0]))
    dot1 = A1 @ A2.T
    dot2 = (A1 * A1) @ (A2 * A2).T
    return 0.5 * (dot1 * dot1 - dot2)


def _sqdist(X1: np.ndarray, X2: np.ndarray) -> np.ndarray:
    if X1.shape[1] == 0:
        return np.zeros((X1.shape[0], X2.shape[0]))
    a2 = np.sum(X1 * X1, axis=1, keepdims=True)
    b2 = np.sum(X2 * X2, axis=1, keepdims=True).T
    return np.maximum(0.0, a2 + b2 - 2.0 * (X1 @ X2.T))


def _cholesky_safe(K: np.ndarray) -> tuple[np.ndarray, float]:
    """Progressive jitter Cholesky factorization that never crashes on near-singular kernels."""
    n = K.shape[0]
    eye = np.eye(n)
    base_scale = max(1.0, float(np.mean(np.diag(K))))
    for jit in (0.0, 1e-6, 1e-5, 1e-4, 1e-3, 1e-2, 1e-1):
        try:
            return np.linalg.cholesky(K + (jit * base_scale) * eye), jit * base_scale
        except np.linalg.LinAlgError:
            continue
    vals, vecs = np.linalg.eigh(0.5 * (K + K.T))
    floor = max(1e-6 * base_scale, -float(np.min(vals)) + 1e-6 * base_scale)
    return np.linalg.cholesky(K + floor * eye), floor


def _fit_predict_joint_gp(
    A_tr: np.ndarray, G_tr: np.ndarray, X_tr: np.ndarray, y_tr: np.ndarray,
    A_te: np.ndarray, G_te: np.ndarray, X_te: np.ndarray,
) -> dict[str, Any]:
    """Scale-invariant composite PSD hierarchical GP with exact analytic gradients & jitter safety."""
    n = y_tr.shape[0]
    m = A_te.shape[0]
    y_mu = float(np.mean(y_tr))
    y_sd = float(np.std(y_tr))
    if n < 2 or y_sd < 1e-12:
        return {
            "mu": np.full(m, y_mu),
            "mu_base": np.full(m, y_mu),
            "mu_add": np.zeros(m),
            "mu_int": np.zeros(m),
            "mu_feat": np.zeros(m),
            "sd_epi": np.zeros(m),
            "sd_pred": np.zeros(m),
            "cov_post": np.zeros((m, m)),
            "noise_sd": 0.0,
        }

    # Standardize target & normalize kernel grams by training mean-diagonal scale for true scale invariance!
    yc = (y_tr - y_mu) / y_sd
    p_feat = max(1, X_tr.shape[1])

    K_c_raw = A_tr @ A_tr.T if A_tr.shape[1] else np.zeros((n, n))
    sc_c = float(np.mean(np.diag(K_c_raw))) if A_tr.shape[1] else 0.0
    has_c = sc_c > 1e-12
    K_c_tt = (K_c_raw / sc_c) if has_c else np.zeros((n, n))

    K_g_raw = G_tr @ G_tr.T if G_tr.shape[1] else np.zeros((n, n))
    sc_g = float(np.mean(np.diag(K_g_raw))) if G_tr.shape[1] else 0.0
    has_g = sc_g > 1e-12
    K_g_tt = (K_g_raw / sc_g) if has_g else np.zeros((n, n))

    K_p_raw = _anova2_pair_gram(A_tr, A_tr)
    sc_p = float(np.mean(np.diag(K_p_raw))) if A_tr.shape[1] else 0.0
    has_p = sc_p > 1e-12
    K_p_tt = (K_p_raw / sc_p) if has_p else np.zeros((n, n))

    has_x = X_tr.shape[1] > 0
    K_l_tt = (X_tr @ X_tr.T) / p_feat if has_x else np.zeros((n, n))
    D_tt = _sqdist(X_tr, X_tr) / p_feat if has_x else np.zeros((n, n))
    ones_tt = np.ones((n, n), dtype=float)
    eye_n = np.eye(n, dtype=float)

    def _build_k_and_rbf(theta: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        s0, sc, sg, sp, sl, sr, ell, sn = np.exp(theta)
        K = (s0 * s0) * ones_tt + (sn * sn + 1e-6) * eye_n
        if has_c:
            K = K + (sc * sc) * K_c_tt
        if has_g:
            K = K + (sg * sg) * K_g_tt
        if has_p:
            K = K + (sp * sp) * K_p_tt
        rbf = np.exp(-0.5 * D_tt / (ell * ell)) if has_x else np.zeros((n, n))
        if has_x:
            K = K + (sl * sl) * K_l_tt + (sr * sr) * rbf
        return K, rbf

    def _neg_mll_and_grad(theta: np.ndarray) -> tuple[float, np.ndarray]:
        K, rbf = _build_k_and_rbf(theta)
        try:
            L = np.linalg.cholesky(K)
        except np.linalg.LinAlgError:
            return 1e12, np.zeros_like(theta)
        alpha = np.linalg.solve(L.T, np.linalg.solve(L, yc))
        logdet = 2.0 * float(np.sum(np.log(np.diag(L))))
        reg = 0.02 * float(np.sum(theta * theta))
        val = 0.5 * float(yc @ alpha) + 0.5 * logdet + 0.5 * n * math.log(2.0 * math.pi) + reg

        # Exact analytic gradient: d(-log p)/dtheta_j = -0.5 * tr((alpha alpha^T - K^-1) dK/dtheta_j) + 0.04*theta_j
        L_inv = np.linalg.solve(L, eye_n)
        K_inv = L_inv.T @ L_inv
        W = K_inv - np.outer(alpha, alpha)
        s0, sc, sg, sp, sl, sr, ell, sn = np.exp(theta)
        g = 0.04 * theta
        g[0] += (s0 * s0) * float(np.sum(W))
        if has_c:
            g[1] += (sc * sc) * float(np.sum(W * K_c_tt))
        if has_g:
            g[2] += (sg * sg) * float(np.sum(W * K_g_tt))
        if has_p:
            g[3] += (sp * sp) * float(np.sum(W * K_p_tt))
        if has_x:
            g[4] += (sl * sl) * float(np.sum(W * K_l_tt))
            wr = W * rbf
            g[5] += (sr * sr) * float(np.sum(wr))
            g[6] += 0.5 * (sr * sr) * float(np.sum(wr * D_tt)) / (ell * ell)
        g[7] += (sn * sn) * float(np.trace(W))
        return val, g

    bounds = [(-6.0, 3.0)] * 6 + [(-2.0, 3.0), (-5.0, 2.0)]
    starts = [
        np.array([-1.5, -0.5, -1.0, -1.2, -0.8, -1.0, 0.5, -1.0]),
        np.array([-2.0, -0.2, -1.5, -0.8, -1.2, -1.5, 0.0, -0.7]),
    ]
    best_th, best_val = starts[0], float("inf")
    for st in starts:
        res = minimize(_neg_mll_and_grad, st, jac=True, method="L-BFGS-B", bounds=bounds, options={"maxiter": 60})
        if math.isfinite(res.fun) and res.fun < best_val:
            best_val, best_th = float(res.fun), res.x

    s0, sc, sg, sp, sl, sr, ell, sn = np.exp(best_th)
    K_tt, _ = _build_k_and_rbf(best_th)
    L, _ = _cholesky_safe(K_tt)
    alpha = np.linalg.solve(L.T, np.linalg.solve(L, yc))

    K_c_st = (sc * sc) * ((A_te @ A_tr.T) / sc_c) if has_c else np.zeros((m, n))
    K_g_st = (sg * sg) * ((G_te @ G_tr.T) / sc_g) if has_g else np.zeros((m, n))
    K_p_st = (sp * sp) * (_anova2_pair_gram(A_te, A_tr) / sc_p) if has_p else np.zeros((m, n))
    K_l_st = (sl * sl) * ((X_te @ X_tr.T) / p_feat) if has_x else np.zeros((m, n))
    K_r_st = (sr * sr) * np.exp(-0.5 * (_sqdist(X_te, X_tr) / p_feat) / (ell * ell)) if has_x else np.zeros((m, n))
    K_0_st = np.full((m, n), s0 * s0)
    K_st = K_0_st + K_c_st + K_g_st + K_p_st + K_l_st + K_r_st

    mu_base = y_mu + y_sd * (K_0_st @ alpha)
    mu_add = y_sd * ((K_c_st + K_g_st) @ alpha)
    mu_int = y_sd * (K_p_st @ alpha)
    mu_feat = y_sd * ((K_l_st + K_r_st) @ alpha)
    mu = mu_base + mu_add + mu_int + mu_feat

    K_ss = np.full((m, m), s0 * s0)
    if has_c:
        K_ss = K_ss + (sc * sc) * ((A_te @ A_te.T) / sc_c)
    if has_g:
        K_ss = K_ss + (sg * sg) * ((G_te @ G_te.T) / sc_g)
    if has_p:
        K_ss = K_ss + (sp * sp) * (_anova2_pair_gram(A_te, A_te) / sc_p)
    if has_x:
        K_ss = K_ss + (sl * sl) * ((X_te @ X_te.T) / p_feat) + (sr * sr) * np.exp(-0.5 * (_sqdist(X_te, X_te) / p_feat) / (ell * ell))
    V = np.linalg.solve(L, K_st.T)
    cov_std = K_ss - V.T @ V
    cov_post = (y_sd * y_sd) * (0.5 * (cov_std + cov_std.T))
    v_epi = np.maximum(0.0, np.diag(cov_post))
    noise_sd = float(sn * y_sd)
    v_pred = v_epi + noise_sd * noise_sd
    return {
        "mu": mu,
        "mu_base": mu_base,
        "mu_add": mu_add,
        "mu_int": mu_int,
        "mu_feat": mu_feat,
        "sd_epi": np.sqrt(v_epi),
        "sd_pred": np.sqrt(v_pred),
        "cov_post": cov_post,
        "noise_sd": noise_sd,
    }


def _identifiability_and_cycles(A_tr: np.ndarray, y_tr: np.ndarray, ids_tr: list[str], orders_tr: np.ndarray, A_ca: np.ndarray) -> dict[str, Any]:
    if A_tr.shape[1] == 0:
        return {"has_components": False, "n_components": 0, "design_rank": 0, "candidate_identifiable": []}
    has_baseline_rows = bool(np.any(orders_tr == 0))
    # Include an explicit intercept whenever order=0 baseline/control rows are observed!
    M_tr = np.hstack([np.ones((A_tr.shape[0], 1)), A_tr]) if has_baseline_rows else A_tr
    M_ca = np.hstack([np.ones((A_ca.shape[0], 1)), A_ca]) if (has_baseline_rows and A_ca.shape[0] > 0) else A_ca

    _, s, Vt = np.linalg.svd(M_tr, full_matrices=False)
    tol = max(M_tr.shape) * float(s[0]) * 1e-10 if s.size else 1e-10
    rank = int(np.sum(s > tol))
    V_r = Vt[:rank]
    ident_ca: list[bool] = []
    if M_ca.shape[0] > 0:
        proj = (M_ca @ V_r.T) @ V_r if rank > 0 else np.zeros_like(M_ca)
        res_n = np.linalg.norm(M_ca - proj, axis=1)
        ident_ca = [bool(v < 1e-7) for v in res_n]

    # Strictly observed cycle residuals: order >= 2 whose vector lies in row(M_{order <= 1})
    cycles: list[dict[str, Any]] = []
    idx_low = np.where(orders_tr <= 1)[0]
    idx_hi = np.where(orders_tr >= 2)[0]
    if idx_low.size > 0 and idx_hi.size > 0:
        M_lo, y_lo = M_tr[idx_low], y_tr[idx_low]
        _, sl, Vtl = np.linalg.svd(M_lo, full_matrices=False)
        rl = int(np.sum(sl > (max(M_lo.shape) * float(sl[0]) * 1e-10))) if sl.size else 0
        Vl = Vtl[:rl]
        w_lo, *_ = np.linalg.lstsq(M_lo, y_lo, rcond=None)
        for i in idx_hi:
            mi = M_tr[i]
            proj_i = (mi @ Vl.T) @ Vl if rl > 0 else np.zeros_like(mi)
            if float(np.linalg.norm(mi - proj_i)) < 1e-7:
                y_add = float(mi @ w_lo)
                cycles.append({
                    "id": ids_tr[i],
                    "order": int(orders_tr[i]),
                    "observed": round(float(y_tr[i]), 5),
                    "additive_sum": round(y_add, 5),
                    "cycle_residual": round(float(y_tr[i]) - y_add, 5),
                })
    return {
        "has_components": True,
        "n_components": int(A_tr.shape[1]),
        "design_rank": rank,
        "baseline_assumption": "intercept_from_order0_rows" if has_baseline_rows else "zero_baseline_no_order0_rows",
        "n_identifiable_candidates": sum(ident_ca),
        "n_candidates": len(ident_ca),
        "candidate_identifiable": ident_ca,
        "observed_cycles": cycles,
    }


def _select_target_col(m_cols: list[str], id_col: str, comp_col: str) -> str:
    skip = {id_col, comp_col}
    for c in m_cols:
        if c in skip:
            continue
        cl = c.strip().lower()
        if cl in _TARGET_EXACT or _TARGET_WORDS_RE.search(cl):
            return c
    for c in reversed(m_cols):
        if c not in skip:
            return c
    return m_cols[-1]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--measured", required=True, type=Path)
    ap.add_argument("--candidates", type=Path, default=None)
    ap.add_argument("--external-preds", type=Path, default=None)
    ap.add_argument("--id-col", default="")
    ap.add_argument("--target", default="")
    ap.add_argument("--components-col", default="")
    ap.add_argument("--component-sep", default="+")
    ap.add_argument("--features", default="")
    ap.add_argument("--group-map", default="")
    ap.add_argument("--sign-priors", default="")
    ap.add_argument("--external-provenance", default="descriptive_unknown", choices=("oof", "independent", "descriptive_unknown"))
    ap.add_argument("--direction", default="min", choices=("min", "max"))
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    m_cols, m_rows = _load_table(args.measured)
    if not m_rows:
        raise ValueError("measured table is empty")
    id_col = args.id_col or next((c for c in ("id", "variant_id", "sample_id", "name") if c in m_cols), m_cols[0])
    if id_col not in m_cols:
        raise ValueError(f"id_col {id_col!r} not found in measured columns {m_cols}")
    comp_col = args.components_col if args.components_col in m_cols else ""
    if args.components_col and not comp_col:
        raise ValueError(f"components_col {args.components_col!r} not found in measured columns {m_cols}")
    target_col = args.target or _select_target_col(m_cols, id_col, comp_col)
    if target_col not in m_cols:
        raise ValueError(f"target column {target_col!r} not found in measured columns {m_cols}")
    if target_col == id_col:
        raise ValueError(f"target column {target_col!r} cannot equal id_col")

    c_rows: list[dict[str, Any]] = []
    c_cols: list[str] = []
    if args.candidates and args.candidates.is_file():
        c_cols, c_rows = _load_table(args.candidates)

    forbidden = {id_col, target_col, comp_col} - {""}
    if args.features.strip():
        feat_cols = [f.strip() for f in args.features.split(",") if f.strip()]
        bad_leak = [f for f in feat_cols if f in forbidden]
        if bad_leak:
            raise ValueError(f"Target/identifier leakage blocked: features {bad_leak} overlap reserved columns {sorted(forbidden)}")
        missing_f = [f for f in feat_cols if f not in m_cols]
        if missing_f:
            raise ValueError(f"Requested features {missing_f} not found in measured table")
    else:
        cand_set = set(c_cols) if c_cols else set(m_cols)
        feat_cols = [
            c for c in m_cols
            if c not in forbidden and c in cand_set and sum(_to_float(r.get(c)) is not None for r in m_rows) >= max(2, len(m_rows) // 2)
        ]

    # Build measured arrays (reject empty or duplicate IDs cleanly)
    ids_tr, y_list, comps_tr = [], [], []
    seen_tr_ids: set[str] = set()
    X_tr_rows: list[list[float]] = []
    for r in m_rows:
        yv = _to_float(r.get(target_col))
        if yv is None:
            continue
        rid = str(r.get(id_col) or "").strip()
        if not rid:
            raise ValueError("measured table contains row with empty identifier")
        if rid in seen_tr_ids:
            raise ValueError(f"measured table contains duplicate identifier: {rid!r}")
        seen_tr_ids.add(rid)
        ids_tr.append(rid)
        y_list.append(yv)
        comps_tr.append(_parse_components(str(r.get(comp_col) or ""), args.component_sep) if comp_col else [])
        X_tr_rows.append([(_to_float(r.get(fc)) if _to_float(r.get(fc)) is not None else float("nan")) for fc in feat_cols])
    y_tr = np.asarray(y_list, dtype=float)
    n_tr = len(ids_tr)
    if n_tr < 3:
        raise ValueError(f"Need at least 3 finite measured rows for modeling, got {n_tr}")
    X_tr_raw = np.asarray(X_tr_rows, dtype=float).reshape(n_tr, len(feat_cols))

    ids_ca, comps_ca, X_ca_rows = [], [], []
    seen_ca_ids: set[str] = set()
    for r in c_rows:
        cid = str(r.get(id_col) or "").strip()
        if not cid:
            raise ValueError("candidates table contains row with empty identifier")
        if cid in seen_ca_ids:
            raise ValueError(f"candidates table contains duplicate identifier: {cid!r}")
        seen_ca_ids.add(cid)
        ids_ca.append(cid)
        comps_ca.append(_parse_components(str(r.get(comp_col) or ""), args.component_sep) if comp_col else [])
        X_ca_rows.append([(_to_float(r.get(fc)) if _to_float(r.get(fc)) is not None else float("nan")) for fc in feat_cols])
    n_ca = len(ids_ca)
    X_ca_raw = np.asarray(X_ca_rows, dtype=float).reshape(n_ca, len(feat_cols)) if n_ca else np.zeros((0, len(feat_cols)))

    # Component & optional group incidence matrices
    vocab = sorted({k for lst in (*comps_tr, *comps_ca) for k, _ in lst})
    v_idx = {k: i for i, k in enumerate(vocab)}
    A_tr = np.zeros((n_tr, len(vocab)), dtype=float)
    for i, lst in enumerate(comps_tr):
        for k, w in lst:
            A_tr[i, v_idx[k]] += w
    A_ca = np.zeros((n_ca, len(vocab)), dtype=float)
    for i, lst in enumerate(comps_ca):
        for k, w in lst:
            A_ca[i, v_idx[k]] += w
    orders_tr = np.array([int(np.sum(np.abs(A_tr[i]) > 1e-12)) for i in range(n_tr)], dtype=int) if A_tr.shape[1] else np.zeros(n_tr, dtype=int)
    auto_excluded_order_cols: list[str] = []
    if not args.features.strip() and A_tr.shape[1] > 0 and feat_cols and np.unique(orders_tr).size >= 2:
        keep_idx: list[int] = []
        ord_f = orders_tr.astype(float)
        for j, fc in enumerate(feat_cols):
            col_v = X_tr_raw[:, j]
            if np.all(np.isfinite(col_v)) and np.allclose(col_v, ord_f, atol=1e-9, rtol=0.0):
                auto_excluded_order_cols.append(fc)
            else:
                keep_idx.append(j)
        if auto_excluded_order_cols:
            feat_cols = [feat_cols[j] for j in keep_idx]
            X_tr_raw = X_tr_raw[:, keep_idx] if keep_idx else np.zeros((n_tr, 0), dtype=float)
            X_ca_raw = X_ca_raw[:, keep_idx] if keep_idx else np.zeros((n_ca, 0), dtype=float)

    gmap = json.loads(args.group_map) if args.group_map.strip() else {}
    g_vocab = sorted({str(gmap[k]) for k in vocab if k in gmap})
    g_idx = {g: i for i, g in enumerate(g_vocab)}
    G_tr = np.zeros((n_tr, len(g_vocab)), dtype=float)
    G_ca = np.zeros((n_ca, len(g_vocab)), dtype=float)
    for i, lst in enumerate(comps_tr):
        for k, w in lst:
            if k in gmap:
                G_tr[i, g_idx[str(gmap[k])]] += w
    for i, lst in enumerate(comps_ca):
        for k, w in lst:
            if k in gmap:
                G_ca[i, g_idx[str(gmap[k])]] += w

    ident = _identifiability_and_cycles(A_tr, y_tr, ids_tr, orders_tr, A_ca)

    def _run_cv_splits(splits: list[tuple[np.ndarray, np.ndarray]]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Accumulate concatenated fold evaluations and per-observation index records."""
        idx_chunks: list[np.ndarray] = []
        yt_chunks: list[np.ndarray] = []
        pred_chunks: dict[str, list[np.ndarray]] = {
            k: [] for k in ("mean_baseline", "additive_only", "additive_ridge", "joint_anova2_gp")
        }
        sd_chunks: list[np.ndarray] = []
        for tr_i, te_i in splits:
            if tr_i.size < 2 or te_i.size == 0:
                continue
            y_sub = y_tr[tr_i]
            idx_chunks.append(te_i)
            yt_chunks.append(y_tr[te_i])
            pred_chunks["mean_baseline"].append(np.full(te_i.size, float(np.mean(y_sub))))
            X_tr_s, X_te_s, _ = _fit_scale_features(X_tr_raw[tr_i], X_tr_raw[te_i])
            if A_tr.shape[1] > 0:
                p_add, _, _ = _fit_predict_ridge(A_tr[tr_i], y_sub, A_tr[te_i])
                pred_chunks["additive_only"].append(p_add)
            Z_tr = np.hstack([A_tr[tr_i], X_tr_s]) if A_tr.shape[1] else X_tr_s
            Z_te = np.hstack([A_tr[te_i], X_te_s]) if A_tr.shape[1] else X_te_s
            p_rdg, _, _ = _fit_predict_ridge(Z_tr, y_sub, Z_te)
            pred_chunks["additive_ridge"].append(p_rdg)
            gp_f = _fit_predict_joint_gp(A_tr[tr_i], G_tr[tr_i], X_tr_s, y_sub, A_tr[te_i], G_tr[te_i], X_te_s)
            pred_chunks["joint_anova2_gp"].append(gp_f["mu"])
            sd_chunks.append(gp_f["sd_pred"])

        active_keys = (
            ("mean_baseline", "additive_only", "additive_ridge", "joint_anova2_gp")
            if A_tr.shape[1]
            else ("mean_baseline", "additive_ridge", "joint_anova2_gp")
        )
        if not yt_chunks:
            return {k: {"n": 0} for k in active_keys}, {}

        idx_all = np.concatenate(idx_chunks)
        yt_all = np.concatenate(yt_chunks)
        sd_all = np.concatenate(sd_chunks)
        yp_map: dict[str, np.ndarray] = {}
        out_m: dict[str, Any] = {}
        for k in active_keys:
            yp_all = np.concatenate(pred_chunks[k])
            yp_map[k] = yp_all
            out_m[k] = _metrics(yt_all, yp_all, sd_all if k == "joint_anova2_gp" else None)
        return out_m, {"idx": idx_all, "yt": yt_all, "yp": yp_map, "sd": sd_all}

    # 1. Exact LOO up to n <= 80; deterministically shuffled 10-fold CV for larger n
    idx_all = np.arange(n_tr)
    if n_tr <= 80:
        loo_splits = [(idx_all[idx_all != i], np.array([i])) for i in range(n_tr)]
        cv_name = "loo"
    else:
        perm = np.random.default_rng(0).permutation(n_tr)
        folds = np.array_split(perm, 10)
        loo_splits = [(np.setdiff1d(idx_all, f), f) for f in folds]
        cv_name = "kfold_10"
    primary_cv, primary_raw = _run_cv_splits(loo_splits)
    cv_results: dict[str, Any] = {cv_name: primary_cv}

    # Sibling by_order stratification from primary OOF predictions (supports order_0, 1, 2, exact order_k, and order_3plus)
    if primary_raw and A_tr.shape[1] > 0:
        p_idx = primary_raw["idx"]
        p_ord = orders_tr[p_idx]
        p_yt = primary_raw["yt"]
        p_yp = primary_raw["yp"]
        p_sd = primary_raw["sd"]
        by_order: dict[str, Any] = {}
        uniq_ords = sorted(int(o) for o in np.unique(p_ord))
        for ord_k in uniq_ords:
            m_k = p_ord == ord_k
            if np.any(m_k):
                by_order[f"order_{ord_k}"] = {
                    mk: _metrics(p_yt[m_k], yv[m_k], p_sd[m_k] if mk == "joint_anova2_gp" else None)
                    for mk, yv in p_yp.items()
                }
        m_3p = p_ord >= 3
        if np.any(m_3p) and len([o for o in uniq_ords if o >= 3]) >= 2:
            by_order["order_3plus"] = {
                mk: _metrics(p_yt[m_3p], yv[m_3p], p_sd[m_3p] if mk == "joint_anova2_gp" else None)
                for mk, yv in p_yp.items()
            }
        if by_order:
            cv_results["by_order"] = by_order

    # 2. Leave-Group-Out (derived from same nonzero A_tr mask as orders_tr, + deduplicated unique-obs Gaussian mixture)
    if A_tr.shape[1] > 0 and np.any(orders_tr > 0):
        row_groups = []
        for i in range(n_tr):
            nz_keys = [vocab[j] for j in range(len(vocab)) if abs(A_tr[i, j]) > 1e-12]
            row_groups.append(frozenset(str(gmap.get(k, k)) for k in nz_keys) if nz_keys else frozenset({"__BASE__"}))
        uniq_g = sorted({g for gs in row_groups for g in gs})
        if 2 <= len(uniq_g) <= 80:
            lgo_splits = []
            for g in uniq_g:
                te_i = np.array([i for i, gs in enumerate(row_groups) if g in gs], dtype=int)
                tr_i = np.setdiff1d(idx_all, te_i)
                if tr_i.size >= 2 and te_i.size > 0:
                    lgo_splits.append((tr_i, te_i))
            if lgo_splits:
                lgo_cv, lgo_raw = _run_cv_splits(lgo_splits)
                cv_results["leave_group_out"] = lgo_cv
                if lgo_raw:
                    l_idx = lgo_raw["idx"]
                    uniq_rows = sorted(set(int(i) for i in l_idx))
                    yt_u = np.array([y_tr[i] for i in uniq_rows], dtype=float)
                    lgo_uniq: dict[str, Any] = {}
                    for mk, yv in lgo_raw["yp"].items():
                        mu_u = np.array([float(np.mean(yv[l_idx == i])) for i in uniq_rows], dtype=float)
                        sd_u = None
                        if mk == "joint_anova2_gp":
                            # Exact Gaussian-mixture total variance: E[sigma^2] + Var(mu)
                            sd_vals = []
                            for r_pos, r_i in enumerate(uniq_rows):
                                mask_i = l_idx == r_i
                                mu_k = yv[mask_i]
                                sd_k = lgo_raw["sd"][mask_i]
                                tot_v = float(np.mean(sd_k * sd_k) + np.mean((mu_k - mu_u[r_pos]) ** 2))
                                sd_vals.append(math.sqrt(max(0.0, tot_v)))
                            sd_u = np.array(sd_vals, dtype=float)
                        lgo_uniq[mk] = _metrics(yt_u, mu_u, sd_u)
                    cv_results["leave_group_out_unique_obs"] = lgo_uniq

    # 3. Multi-order extrapolation (train order <= 1, test order >= 2)
    idx_low = np.where(orders_tr <= 1)[0]
    idx_hi = np.where(orders_tr >= 2)[0]
    if idx_low.size >= 2 and idx_hi.size >= 1:
        cv_results["multi_order_extrap"], _ = _run_cv_splits([(idx_low, idx_hi)])

    # Optional external predictions comparison (blocks target-column leakage & duplicate IDs!)
    ext_by_id: dict[str, dict[str, float]] = {}
    ext_cols: list[str] = []
    ext_eval: dict[str, Any] = {}
    if args.external_preds and args.external_preds.is_file():
        ec, erows = _load_table(args.external_preds)
        if ec and erows:
            eid_c = id_col if id_col in ec else ec[0]
            if target_col in ec and target_col != eid_c:
                raise ValueError(f"Target leakage blocked: external_preds contains measured target column {target_col!r}")
            ext_cols = [c for c in ec if c != eid_c and any(_to_float(r.get(c)) is not None for r in erows)]
            for r in erows:
                rid = str(r.get(eid_c) or "").strip()
                if not rid:
                    continue
                if rid in ext_by_id:
                    raise ValueError(f"external_preds contains duplicate identifier: {rid!r}")
                ext_by_id[rid] = {c: v for c in ext_cols if (v := _to_float(r.get(c))) is not None}
            for c in ext_cols:
                yp_e = np.array([ext_by_id.get(i, {}).get(c, float("nan")) for i in ids_tr], dtype=float)
                ext_eval[c] = {
                    "provenance": args.external_provenance,
                    "leakage_caveat": None if args.external_provenance in ("oof", "independent") else "descriptive_only_training_provenance_unknown",
                    **_metrics(y_tr, yp_e),
                }

    # Full fit on all measured data -> predict candidates + divergence forensics
    X_tr_f, X_ca_f, kept_feat_idx = _fit_scale_features(X_tr_raw, X_ca_raw)
    kept_feats = [feat_cols[i] for i in kept_feat_idx]
    Z_tr_f = np.hstack([A_tr, X_tr_f]) if A_tr.shape[1] else X_tr_f
    Z_ca_f = np.hstack([A_ca, X_ca_f]) if A_tr.shape[1] else X_ca_f
    rdg_ca, rdg_coef, best_lam = _fit_predict_ridge(Z_tr_f, y_tr, Z_ca_f)
    gp_ca = _fit_predict_joint_gp(A_tr, G_tr, X_tr_f, y_tr, A_ca, G_ca, X_ca_f) if n_ca else None

    # Sign-prior observational check on ridge feature coefficients
    sign_priors = json.loads(args.sign_priors) if args.sign_priors.strip() else {}
    sign_check: dict[str, Any] = {}
    if sign_priors and kept_feats:
        f_coefs = rdg_coef[A_tr.shape[1] :]
        for f_name, want_sgn in sign_priors.items():
            if f_name in kept_feats:
                cv_val = float(f_coefs[kept_feats.index(f_name)])
                sign_check[f_name] = {
                    "expected_sign": int(want_sgn),
                    "ridge_coef": round(cv_val, 5),
                    "matches_prior": bool(cv_val * float(want_sgn) >= 0.0),
                }

    pred_rows: list[dict[str, Any]] = []
    div_rows: list[dict[str, Any]] = []
    if n_ca and gp_ca is not None:
        mu_gp = gp_ca["mu"]
        cov_p = gp_ca["cov_post"]
        top_i = int(np.argmin(mu_gp) if args.direction == "min" else np.argmax(mu_gp))
        for i in range(n_ca):
            if i == top_i:
                p_flip = 0.5
            else:
                v_diff = max(1e-12, float(cov_p[i, i] + cov_p[top_i, top_i] - 2.0 * cov_p[i, top_i]))
                delta = float(mu_gp[top_i] - mu_gp[i]) if args.direction == "min" else float(mu_gp[i] - mu_gp[top_i])
                p_flip = float(ndtr(delta / math.sqrt(v_diff)))
            ext_vals = ext_by_id.get(ids_ca[i], {})
            all_preds_i = [float(mu_gp[i]), float(rdg_ca[i]), *ext_vals.values()]
            disagree = float(max(all_preds_i) - min(all_preds_i))
            ident_i = ident["candidate_identifiable"][i] if i < len(ident["candidate_identifiable"]) else True
            pred_rows.append({
                "id": ids_ca[i],
                "pred_gp": round(float(mu_gp[i]), 5),
                "pi90_low": round(float(mu_gp[i] - 1.64485 * gp_ca["sd_pred"][i]), 5),
                "pi90_high": round(float(mu_gp[i] + 1.64485 * gp_ca["sd_pred"][i]), 5),
                "pred_ridge": round(float(rdg_ca[i]), 5),
                "sd_epi": round(float(gp_ca["sd_epi"][i]), 5),
                "sd_pred": round(float(gp_ca["sd_pred"][i]), 5),
                "is_identifiable": ident_i,
            })
            div_rows.append({
                "id": ids_ca[i],
                "disagreement_span": round(disagree, 5),
                "p_beats_top1": round(p_flip, 4),
                "pred_gp": round(float(mu_gp[i]), 5),
                "pred_ridge": round(float(rdg_ca[i]), 5),
                "mu_base": round(float(gp_ca["mu_base"][i]), 5),
                "mu_add": round(float(gp_ca["mu_add"][i]), 5),
                "mu_int": round(float(gp_ca["mu_int"][i]), 5),
                "mu_feat": round(float(gp_ca["mu_feat"][i]), 5),
                "sd_epi": round(float(gp_ca["sd_epi"][i]), 5),
                "is_identifiable": ident_i,
                **{f"ext_{k}": round(v, 5) for k, v in ext_vals.items()},
            })
        div_rows.sort(key=lambda r: (-float(r["disagreement_span"]), -float(r["p_beats_top1"])))

    pcols = ["id", "pred_gp", "pi90_low", "pi90_high", "pred_ridge", "sd_epi", "sd_pred", "is_identifiable"]
    with (args.out / "predictions.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=pcols)
        w.writeheader()
        w.writerows(pred_rows)

    dcols = ["id", "disagreement_span", "p_beats_top1", "pred_gp", "pred_ridge", "mu_base", "mu_add", "mu_int", "mu_feat", "sd_epi", "is_identifiable", *[f"ext_{c}" for c in ext_cols]]
    with (args.out / "divergence.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=dcols)
        w.writeheader()
        for r in div_rows:
            w.writerow({c: r.get(c, "") for c in dcols})

    summary = {
        "schema": "stat.joint_summary/1",
        "method": "stat-joint-model@1",
        "n_measured": n_tr,
        "n_candidates": n_ca,
        "target_col": target_col,
        "features_used": kept_feats,
        **({"auto_excluded_order_cols": auto_excluded_order_cols} if auto_excluded_order_cols else {}),
        "ridge_lambda": best_lam,
        "identifiability": {k: v for k, v in ident.items() if k != "candidate_identifiable"},
        "cv": cv_results,
        **({"external_preds_eval": ext_eval} if ext_eval else {}),
        **({"sign_prior_check": sign_check} if sign_check else {}),
        "top_divergent_candidates": div_rows[:5],
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
