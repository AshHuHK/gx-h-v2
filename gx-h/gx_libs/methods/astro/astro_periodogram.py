"""Non-bio general domain primitive: exact Lomb-Scargle periodogram + observing-window spectral alias rejection.

Pure NumPy/stdlib (zero external astronomy dependencies required; proves GX v3.5 core is 100% domain-agnostic!).
Accepts raw time-series light-curve CSV/TSV (`time,flux[,flux_err]`), detects top frequencies, computes the
observing-window spectral power (`window_power`), flags 1-day / harmonic aliases, and estimates bootstrap FAP.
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
    "id": "astro-periodogram@1",
    "tier": "general",
    "description": "Astronomy/time-series Lomb-Scargle periodogram with observing-window spectral alias audit, harmonic check & bootstrap FAP from raw CSV/TSV light curves.",
    "inputs": [
        {"role": "lightcurve", "required": True},
    ],
    "outputs": [
        {"name": "periodogram.csv", "object_type": "table"},
        {"name": "summary.json", "object_type": "astro.periodogram_summary/1"},
    ],
    "parameter_defaults": {
        "min_period": 0.2,
        "max_period": 50.0,
        "n_grid": 2000,
        "n_bootstrap": 100,
        "seed": 42,
    },
    "resources": {"cpu_threads": 2, "memory_mib": 1024, "wall_seconds": 180},
    "method_card": {
        "family": "timeseries_periodicity",
        "mechanism": "lomb_scargle_and_window_alias_rejection",
        "applicable_domain": {"inputs": ["lightcurve", "astro", "timeseries", "periodogram", "frequency", "alias", "exoplanet", "tess"]},
    },
    "input_slots": {
        "lightcurve": {"object_type": "astro.lightcurve/1"},
    },
    "reusable": True,
}


def _lomb_scargle(t: Any, y: Any, w: Any, freqs: Any) -> Any:
    import numpy as np
    y0 = y - np.sum(w * y) / np.sum(w)
    yy = np.sum(w * y0 * y0)
    if yy <= 0:
        return np.zeros_like(freqs)
    omega = 2.0 * math.pi * freqs[:, None]  # [F, 1]
    wt = omega * t[None, :]  # [F, N]
    # Exact Zechmeister-Kurster / Lomb-Scargle phase offset tau
    s2 = np.sum(w[None, :] * np.sin(2.0 * wt), axis=1)
    c2 = np.sum(w[None, :] * np.cos(2.0 * wt), axis=1)
    tau = 0.5 * np.arctan2(s2, c2) / (2.0 * math.pi * freqs)
    phase = omega * (t[None, :] - tau[:, None])
    cp, sp = np.cos(phase), np.sin(phase)
    yc = np.sum(w[None, :] * y0[None, :] * cp, axis=1)
    ys = np.sum(w[None, :] * y0[None, :] * sp, axis=1)
    cc = np.sum(w[None, :] * cp * cp, axis=1) + 1e-12
    ss = np.sum(w[None, :] * sp * sp, axis=1) + 1e-12
    return (yc * yc / cc + ys * ys / ss) / yy


def _window_power(t: Any, freqs: Any) -> Any:
    import numpy as np
    wt = 2.0 * math.pi * freqs[:, None] * t[None, :]
    c = np.mean(np.cos(wt), axis=1)
    s = np.mean(np.sin(wt), axis=1)
    return c * c + s * s


def main() -> None:
    import numpy as np
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--lightcurve", required=True, type=Path)
    ap.add_argument("--min-period", type=float, default=0.2)
    ap.add_argument("--max-period", type=float, default=50.0)
    ap.add_argument("--n-grid", type=int, default=2000)
    ap.add_argument("--n-bootstrap", type=int, default=100)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    txt = args.lightcurve.read_text(encoding="utf-8", errors="replace").splitlines()
    delim = "\t" if ("\t" in txt[0] and "," not in txt[0]) else ","
    rdr = csv.DictReader(txt, delimiter=delim)
    cols = list(rdr.fieldnames or ())
    tc = next((c for c in ("time", "t", "bjd", "mjd", "jd") if c.lower() in {x.lower() for x in cols} for c in cols if c.lower() in ("time", "t", "bjd", "mjd", "jd")), cols[0])
    fc = next((c for c in cols if c.lower() in ("flux", "mag", "y", "value", "signal")), cols[1])
    ec = next((c for c in cols if c.lower() in ("flux_err", "err", "sigma", "mag_err")), None)
    ts, ys, es = [], [], []
    n_dropped = 0
    for row in rdr:
        try:
            tv = float(row[tc])
            yv = float(row[fc])
            ev = float(row[ec]) if (ec and row.get(ec)) else 1.0
        except Exception:
            n_dropped += 1
            continue
        if not (math.isfinite(tv) and math.isfinite(yv) and math.isfinite(ev) and ev > 0.0):
            n_dropped += 1
            continue
        ts.append(tv)
        ys.append(yv)
        es.append(ev)
    t_arr = np.asarray(ts, dtype=np.float64)
    y_arr = np.asarray(ys, dtype=np.float64)
    e_arr = np.maximum(np.asarray(es, dtype=np.float64), 1e-6)
    w_arr = 1.0 / (e_arr * e_arr)

    f_min = 1.0 / max(args.max_period, 1e-3)
    f_max = 1.0 / max(args.min_period, 1e-4)
    freqs = np.linspace(f_min, f_max, max(100, int(args.n_grid)))

    if len(t_arr) < 6 or float(np.ptp(t_arr)) <= 0.0 or float(np.ptp(y_arr)) <= 0.0:
        with (args.out / "periodogram.csv").open("w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerow(["frequency", "period", "power", "window_power"])
        summary = {
            "schema": "astro.periodogram_summary/1",
            "method": "astro-periodogram@1",
            "status": "insufficient_valid_data",
            "n_points": int(len(t_arr)),
            "n_dropped_nonfinite": n_dropped,
            "time_span": round(float(np.ptp(t_arr)), 4) if len(t_arr) else 0.0,
            "top_peaks": [],
            "gx_metrics": {"n_points": int(len(t_arr)), "n_dropped_nonfinite": n_dropped, "elapsed_s": round(time.monotonic() - t0, 2)},
        }
        (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        return

    power = _lomb_scargle(t_arr, y_arr, w_arr, freqs)
    win = _window_power(t_arr, freqs)
    if not bool(np.all(np.isfinite(power))):
        raise ValueError("Periodogram produced non-finite power values")

    best_i = int(np.argmax(power))
    best_f = float(freqs[best_i])
    best_p = 1.0 / best_f
    best_pow = float(power[best_i])

    # Identify top-5 distinct local peaks and check alias proximity to f_best +/- 1.0 (sidereal/solar day alias) & 2*f_best
    peaks: list[dict[str, Any]] = []
    order = np.argsort(power)[::-1]
    for idx in order:
        f = float(freqs[idx])
        if any(abs(f - pk["frequency"]) < 0.03 * max(f, 0.1) for pk in peaks):
            continue
        alias_of_best = False
        alias_reason = ""
        if peaks:
            f0 = peaks[0]["frequency"]
            for df, tag in ((1.0, "1d_alias"), (-1.0, "1d_alias"), (2.0, "2d_alias"), (f0, "harmonic_2f")):
                if abs(f - abs(f0 + df)) < 0.02 or abs(f - 0.5 * f0) < 0.02:
                    alias_of_best = True
                    alias_reason = tag
                    break
        peaks.append({
            "rank": len(peaks) + 1, "period": round(1.0 / f, 6), "frequency": round(f, 6),
            "power": round(float(power[idx]), 5), "window_power": round(float(win[idx]), 5),
            "is_alias_of_top": alias_of_best, "alias_reason": alias_reason,
        })
        if len(peaks) >= 5:
            break

    # Deterministic permutation bootstrap FAP
    rng = np.random.default_rng(int(args.seed))
    n_boot = max(10, int(args.n_bootstrap))
    exceed = 0
    for _ in range(n_boot):
        yp = rng.permutation(y_arr)
        p_boot = _lomb_scargle(t_arr, yp, w_arr, freqs)
        if np.all(np.isfinite(p_boot)) and float(np.max(p_boot)) >= best_pow:
            exceed += 1
    fap = (exceed + 1.0) / (n_boot + 1.0)

    with (args.out / "periodogram.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["frequency", "period", "power", "window_power"])
        for f, p, wp in zip(freqs, power, win):
            w.writerow([round(float(f), 6), round(1.0 / float(f), 6), round(float(p), 6), round(float(wp), 6)])

    summary = {
        "schema": "astro.periodogram_summary/1",
        "method": "astro-periodogram@1",
        "n_points": int(len(t_arr)),
        "n_dropped_nonfinite": n_dropped,
        "time_span": round(float(t_arr.max() - t_arr.min()), 4),
        "top_peaks": peaks,
        "gx_metrics": {
            "best_period": round(best_p, 6),
            "best_power": round(best_pow, 4),
            "bootstrap_fap": round(fap, 5),
            "top_window_power": round(float(win[best_i]), 4),
            "elapsed_s": round(time.monotonic() - t0, 2),
        },
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
