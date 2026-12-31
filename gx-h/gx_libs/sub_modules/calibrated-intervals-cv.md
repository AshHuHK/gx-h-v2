# Finite-Sample Uncertainty & PI90 Calibration Recipe

Reusable sub-module recipe for producing well-calibrated 90% prediction intervals (`lower_90`, `upper_90`) on small-N scientific datasets (`n = 4..30`).

## Why Naive Intervals Fail
- Residual standard deviation computed in-sample underestimates out-of-sample error (especially with `p >= 2` features), producing `50%` coverage instead of `90%` and heavy Winkler90 penalties.

## Practical Recipe
1. Compute out-of-fold residuals `r_i = y_i - y_hat_cv_i` (leave-one-out or site-grouped CV).
2. Estimate predictive scale `s_cv = sqrt(sum(r_i^2) / max(1, n - df))`, including leverage inflation `sqrt(1 + h_new)` when using linear/ridge regression.
3. Use Student-t quantile `t_{0.95, df}` (from `scipy.stats.t.ppf(0.95, df)`) or split/jackknife+ conformal quantile `Q_{0.90}(|r_i|)` — never `1.645 * s_in_sample` on `n < 15`.
4. Add explicit extra width for structurally extrapolated variants (e.g. unseen sites, Pro/Gly mutations, or unanchored charge changes).
