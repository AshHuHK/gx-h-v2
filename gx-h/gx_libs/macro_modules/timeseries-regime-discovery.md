# Non-Bio Time-Series Regime Shift & Causal Discovery Playbook

Reusable macro-module playbook for multivariate dynamical systems, sensor drift, regime switches, and out-of-sample forecasting. Plain Markdown — inspect, adapt, or ignore freely.

## Core Steps
1. **Common-Mode & Artifact Audit**: Check for shared low-frequency drift, sensor baseline jumps, or contemporaneous common-mode noise before testing directed coupling (`regime-statespace@1` or custom NumPy/SciPy scripts).
2. **Directed Coupling & Sign Verification**: Test lead-lag / Granger / VAR(1) direction (`X -> Y` vs `Y -> X`) on detrended/first-differenced or drift-controlled residuals, and verify whether coupling flips sign across regimes.
3. **Changepoint Localization**: Scan candidate breakpoints via profile likelihood / BIC / rolling OLS residuals and inspect uncertainty around the estimated changepoint.
4. **Honest Out-of-Sample Forecast Intervals**: Fit the post-changepoint dynamics cleanly and construct 90% prediction intervals from empirical rolling/block-bootstrap residuals (accounting for parameter + innovation variance).
