"""Non-bio general primitive: bivariate state-space / VAR(1) regime-shift, causal direction, changepoint & forecast.

100% pure NumPy/SciPy (domain-agnostic; zero bio imports).
Detects common-mode sensor artifacts, tests Granger/VAR(1) causal direction (`X->Y` vs `Y->X`),
localizes regime-shift changepoints via profile likelihood / BIC, and optionally generates
out-of-sample forecasts with finite-sample Student-t / residual-calibrated 90% intervals.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
import time
from typing import Any

GX_METHOD_SPEC = {
    "id": "regime-statespace@1",
    "tier": "general",
    "description": "Non-bio bivariate VAR(1) / state-space regime-shift, common-mode artifact, Granger causal direction, changepoint & calibrated PI90 forecast.",
    "inputs": [
        {"role": "data", "required": True},
        {"role": "future_x", "required": False},
    ],
    "outputs": [
        {"name": "summary.json", "object_type": "general.regime_statespace_summary/1"},
        {"name": "forecast.csv", "object_type": "table", "required": False},
    ],
    "parameter_defaults": {
        "t_col": "",
        "x_col": "",
        "y_col": "",
        "min_segment": 60,
        "step": 5,
    },
    "resources": {"cpu_threads": 2, "memory_mib": 1024, "wall_seconds": 120},
    "method_card": {
        "family": "timeseries_statespace",
        "mechanism": "var1_granger_common_mode_profile_likelihood_changepoint",
        "applicable_domain": {
            "inputs": ["timeseries", "sensor", "var1", "granger", "changepoint", "regime", "drift", "forecast", "csv"],
        },
    },
    "input_slots": {
        "data": {"object_type": "table"},
        "future_x": {"object_type": "table"},
    },
    "reusable": True,
}


def _ols(X: Any, y: Any) -> tuple[Any, float, Any]:
    import numpy as np

    beta, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    sse = float(np.sum(resid * resid))
    return beta, sse, resid


def analyze_bivariate_series(
    t: Any, x: Any, y: Any, *, min_segment: int = 60, step: int = 5,
) -> dict[str, Any]:
    import numpy as np
    from scipy.stats import f as f_dist, pearsonr

    n = len(t)
    m = n - 1
    if m < 12:
        raise ValueError(f"time series too short for VAR(1) regime analysis (n={n})")
    if 2 * int(min_segment) > m:
        raise ValueError(f"min_segment={min_segment} too large for series length n={n} (need 2*min_segment <= {m})")
    min_seg = int(min_segment)

    y_cur, y_lag, x_cur, x_lag = y[1:], y[:-1], x[1:], x[:-1]
    t_idx = t[1:]

    # Common-mode / shared-drift statistical co-movement audit (verify physical coupling vs sensor artifact!)
    _, _, ry_ar = _ols(np.column_stack([np.ones(m), y_lag]), y_cur)
    _, _, rx_ar = _ols(np.column_stack([np.ones(m), x_lag]), x_cur)
    contemp_r = float(pearsonr(rx_ar, ry_ar).statistic) if (np.std(rx_ar) > 0 and np.std(ry_ar) > 0) else 0.0
    dx, dy = np.diff(x), np.diff(y)
    diff_r = float(pearsonr(dx, dy).statistic) if (np.std(dx) > 0 and np.std(dy) > 0) else 0.0
    win = max(15, min(80, n // 15))
    # Strictly causal (backward-looking trailing) moving average so NO future points leak into Granger lags!
    def _causal_ma(arr: Any, w: int) -> Any:
        csum = np.cumsum(np.insert(arr, 0, 0.0))
        out = np.empty_like(arr, dtype=float)
        for i in range(len(arr)):
            lo = max(0, i - w + 1)
            out[i] = (csum[i + 1] - csum[lo]) / float(i - lo + 1)
        return out

    x_lp = _causal_ma(x, win)
    y_lp = _causal_ma(y, win)
    lowfreq_r = float(pearsonr(x_lp[win:], y_lp[win:]).statistic) if (n > win + 5 and np.std(x_lp[win:]) > 0 and np.std(y_lp[win:]) > 0) else 0.0
    common_mode_detected = abs(contemp_r) >= 0.25 or abs(diff_r) >= 0.25 or abs(lowfreq_r) >= 0.50

    if abs(lowfreq_r) >= 0.50:
        x_est, y_est = x - x_lp, y - y_lp
    else:
        x_est, y_est = x, y
    ye_cur, ye_lag, xe_cur, xe_lag = y_est[1:], y_est[:-1], x_est[1:], x_est[:-1]
    dxe_cur = xe_cur - xe_lag

    # 2. Piecewise two-regime profile likelihood scan on causally detrended VAR(1)
    X_full = np.column_stack([np.ones(m), ye_lag, xe_lag, dxe_cur])
    b_one_est, sse_one, _ = _ols(X_full, ye_cur)
    bic_one = m * math.log(max(sse_one / m, 1e-12)) + 4 * math.log(m)

    best_k = min_seg
    best_sse = float("inf")
    for k in range(min_seg, m - min_seg + 1, max(1, int(step))):
        _, sse1, _ = _ols(X_full[:k], ye_cur[:k])
        _, sse2, _ = _ols(X_full[k:], ye_cur[k:])
        tot = sse1 + sse2
        if tot < best_sse:
            best_sse = tot
            best_k = k
    lo_k = max(min_seg, best_k - max(1, int(step)))
    hi_k = min(m - min_seg, best_k + max(1, int(step)))
    for k in range(lo_k, hi_k + 1):
        _, sse1, _ = _ols(X_full[:k], ye_cur[:k])
        _, sse2, _ = _ols(X_full[k:], ye_cur[k:])
        tot = sse1 + sse2
        if tot < best_sse:
            best_sse = tot
            best_k = k

    bic_two = m * math.log(max(best_sse / m, 1e-12)) + 9 * math.log(m)
    bic_gain = bic_one - bic_two
    cp_supported = bic_gain > 0.0

    if cp_supported:
        b1_xy, _, _ = _ols(X_full[:best_k], ye_cur[:best_k])
        b2_xy, _, _ = _ols(X_full[best_k:], ye_cur[best_k:])
        X_raw_fit = np.column_stack([np.ones(m - best_k), y_lag[best_k:], x_lag[best_k:], x_cur[best_k:] - x_lag[best_k:]])
        b_raw_fit, _, r_raw_fit = _ols(X_raw_fit, y_cur[best_k:])
    else:
        b1_xy = b2_xy = b_one_est
        X_raw_fit = np.column_stack([np.ones(m), y_lag, x_lag, x_cur - x_lag])
        b_raw_fit, _, r_raw_fit = _ols(X_raw_fit, y_cur)

    # 3. Granger causal direction on causally detrended series (respecting statistical significance!)
    def _granger_f(target: Any, self_lag: Any, other_lag: Any, split: int | None) -> tuple[float, float]:
        slices = (slice(0, split), slice(split, len(target))) if split is not None else (slice(0, len(target)),)
        sse_r, sse_u = 0.0, 0.0
        for sl in slices:
            _, sr, _ = _ols(np.column_stack([np.ones(len(target[sl])), self_lag[sl]]), target[sl])
            _, su, _ = _ols(np.column_stack([np.ones(len(target[sl])), self_lag[sl], other_lag[sl]]), target[sl])
            sse_r += sr
            sse_u += su
        df1 = len(slices)
        df2 = max(1, len(target) - 3 * len(slices))
        f_stat = ((sse_r - sse_u) / df1) / max(sse_u / df2, 1e-12)
        pval = float(f_dist.sf(max(0.0, f_stat), df1, df2))
        return float(f_stat), pval

    eff_split = best_k if cp_supported else None
    f_xy, p_xy = _granger_f(ye_cur, ye_lag, xe_lag, eff_split)
    f_yx, p_yx = _granger_f(xe_cur, xe_lag, ye_lag, eff_split)
    sig_xy, sig_yx = (p_xy < 0.01), (p_yx < 0.01)
    if sig_xy and not sig_yx:
        direction = "X->Y"
    elif sig_yx and not sig_xy:
        direction = "Y->X"
    elif sig_xy and sig_yx:
        direction = "X->Y" if f_xy > 2.0 * f_yx else ("Y->X" if f_yx > 2.0 * f_xy else "BIDIRECTIONAL")
    else:
        direction = "INCONCLUSIVE"

    return {
        "n_obs": n,
        "common_mode_artifact_detected": bool(common_mode_detected),
        "common_mode_note": "Statistical co-movement / shared low-frequency drift indicator; verify physical coupling vs sensor artifact.",
        "contemp_residual_corr": round(contemp_r, 4),
        "first_diff_corr": round(diff_r, 4),
        "low_freq_corr": round(lowfreq_r, 4),
        "causal_direction": direction,
        "granger_f_x_to_y": round(f_xy, 3),
        "granger_p_x_to_y": p_xy,
        "granger_f_y_to_x": round(f_yx, 3),
        "granger_p_y_to_x": p_yx,
        "changepoint_supported": bool(cp_supported),
        "changepoint_index": int(best_k + 1) if cp_supported else None,
        "changepoint_t": int(round(float(t_idx[best_k]))) if cp_supported else None,
        "bic_gain_two_regime": round(float(bic_gain), 3),
        "regime1_coupling": round(float(b1_xy[2]), 5),
        "regime2_coupling": round(float(b2_xy[2]), 5),
        "regime1_coupling_sign": "positive" if float(b1_xy[2]) >= 0 else "negative",
        "regime2_coupling_sign": "positive" if float(b2_xy[2]) >= 0 else "negative",
        "regime2_params": [float(v) for v in b_raw_fit],
        "regime2_resid_std": float(np.std(r_raw_fit, ddof=4)) if len(r_raw_fit) > 5 else float(np.std(r_raw_fit)),
    }


def main() -> None:
    import numpy as np
    from scipy.stats import t as t_dist

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--future-x", type=Path, default=None)
    ap.add_argument("--t-col", default="")
    ap.add_argument("--x-col", default="")
    ap.add_argument("--y-col", default="")
    ap.add_argument("--min-segment", type=int, default=60)
    ap.add_argument("--step", type=int, default=5)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    with args.data.open(encoding="utf-8-sig", newline="") as fh:
        rdr = csv.DictReader(fh)
        cols = list(rdr.fieldnames or ())
        tc = args.t_col or next((c for c in cols if c.lower() in ("t", "time", "step", "index")), cols[0])
        xc = args.x_col or next((c for c in cols if c.lower() in ("x", "x_obs", "sensor_x", "u")), cols[1])
        yc = args.y_col or next((c for c in cols if c.lower() in ("y", "y_obs", "sensor_y", "v")), cols[2])
        rows = list(rdr)

    t = np.array([float(r[tc]) for r in rows], dtype=float)
    x = np.array([float(r[xc]) for r in rows], dtype=float)
    y = np.array([float(r[yc]) for r in rows], dtype=float)

    res = analyze_bivariate_series(t, x, y, min_segment=args.min_segment, step=args.step)

    if args.future_x and args.future_x.is_file():
        with args.future_x.open(encoding="utf-8-sig", newline="") as fh:
            frdr = csv.DictReader(fh)
            fcols = list(frdr.fieldnames or ())
            ftc = next((c for c in fcols if c.lower() in ("t", "time", "step")), fcols[0])
            fxc = next((c for c in fcols if c.lower() in ("x", "x_obs", "sensor_x", "u")), fcols[1])
            frows = list(frdr)
        # Fit post-changepoint pure predictive model Y_t = c + a*Y_{t-1} + b*X_{t-1} + d*(X_t - X_{t-1})
        c0, a1, b1, d1 = res["regime2_params"]
        sig = max(res["regime2_resid_std"], 1e-6)
        seg_n = (len(t) - int(res["changepoint_index"])) if res.get("changepoint_index") is not None else len(t)
        df = max(10, seg_n - 4)
        q90 = float(t_dist.ppf(0.95, df))
        y_prev = float(y[-1])
        x_prev = float(x[-1])
        var_acc = 0.0
        out_rows = []
        for fr in frows:
            tk = fr[ftc]
            x_cur = float(fr[fxc])
            y_hat = c0 + a1 * y_prev + b1 * x_prev + d1 * (x_cur - x_prev)
            var_acc = (a1 * a1) * var_acc + sig * sig
            half = q90 * math.sqrt(var_acc)
            out_rows.append({"t": tk, "pred_y": round(y_hat, 5), "lower_90": round(y_hat - half, 5), "upper_90": round(y_hat + half, 5)})
            y_prev, x_prev = y_hat, x_cur
        with (args.out / "forecast.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["t", "pred_y", "lower_90", "upper_90"])
            w.writeheader()
            w.writerows(out_rows)
        res["n_forecast"] = len(out_rows)

    summary = {
        "schema": "general.regime_statespace_summary/1",
        "method": "regime-statespace@1",
        "status": "SUCCEEDED",
        "elapsed_s": round(time.monotonic() - t0, 3),
        **res,
        "gx_metrics": {
            "changepoint_t": res["changepoint_t"],
            "causal_direction": res["causal_direction"],
            "bic_gain_two_regime": res["bic_gain_two_regime"],
            "common_mode_artifact_detected": res["common_mode_artifact_detected"],
        },
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
