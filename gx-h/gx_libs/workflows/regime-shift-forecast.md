# Regime-Shift Time-Series Discovery & Forecasting Workflow

Transparent plain-file workflow template for non-bio dynamical systems and sensor traces (inspect, adapt, or run selectively).

## Suggested Path
1. **Baseline Diagnostics**: Run `regime-statespace@1` (or custom NumPy/SciPy script) to inspect common-mode drift, Granger/VAR(1) causal direction, and profile-likelihood changepoint.
2. **Competing Model Check**: Compare static VAR(1) vs piecewise two-regime VAR(1) vs common-mode-detrended state-space model via out-of-sample rolling validation and BIC.
3. **Calibrated Forecast**: Generate point forecasts and empirically calibrated 90% intervals (`lower_90`, `upper_90`) from post-changepoint residual distribution.
