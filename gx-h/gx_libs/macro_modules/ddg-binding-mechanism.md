# Binding Affinity (ddG) Mechanism & Multi-Physics Playbook

Reusable macro-module playbook for protein-protein / enzyme-variant binding affinity (`ddG`) studies. Plain Markdown — inspect, adapt, or ignore freely.

## Investigation Loop (`effort` / `recycle`)
1. **Structural & Sign Hygiene**: Verify chain IDs, residue numbering/insertion codes, WT residue identity, missing atoms/altlocs, and sign convention (`ddG > 0` = destabilizing/weaker binding unless stated otherwise).
2. **Anchor-First Diagnostic**: Run at least two orthogonal physics/ML axes on labeled anchor variants FIRST before trusting any single predictor:
   - `bio-openmm-ddg@1` (OpenMM AMBER14 + OBC2 implicit-solvent thermodynamic cycle, fast on H800 GPU or CPU).
   - `bio-pyrosetta-cycle@1` (PyRosetta paired bound/unbound relaxation cycle across `ref2015` & `beta_nov16`).
   - `bio-score-variants@1` (ESM-2 / LigandMPNN zero-shot structural/evolutionary log-likelihood).
3. **Mechanistic Disagreement Audit**: Inspect outliers (especially Pro/Gly backbone strain, buried charges, cavity creation, or steric clashes) directly in the 3D coordinates rather than blindly averaging conflicting models.
4. **Validated Weighting & Calibrated Uncertainty**: Combine axes ONLY via leave-one-out / site-grouped cross-validation on anchors; calibrate 90% prediction intervals (`lower_90`, `upper_90`) from out-of-fold residuals (using finite-sample Student-t or conformal quantiles so PI90 coverage is honest, not artificially narrow).
