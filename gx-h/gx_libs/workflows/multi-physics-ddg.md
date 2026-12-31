# Multi-Physics + Evolutionary ddG Discovery Workflow

Transparent plain-file workflow template (NOT a rigid state machine; inspect, modify, or run steps selectively via native bash or `gx_run`).

## Suggested Multi-Axis Path
1. **Axis A — Implicit-Solvent All-Atom Cycle**: `bio-openmm-ddg@1` (AMBER14 + OBC2 on H800 GPU/CPU) on `anchors.csv` + `candidates.csv`.
2. **Axis B — Dual-Forcefield Rosetta Cycle**: `bio-pyrosetta-cycle@1` (`ref2015` + `beta_nov16` paired bound/unbound relaxation).
3. **Axis C — Zero-Shot Structural/Sequence Prior**: `bio-score-variants@1` (LigandMPNN + ESM-2).
4. **Filter & Cross-Validated Calibration**: Evaluate each axis and simple low-DOF ensembles via LOO-CV / site-grouped CV on anchors (`calibrated-intervals-cv`).
5. **Decision & Targeted Verification**: Record competing axis performance on the Hypothesis Board (`gx_send to='board'`), inspect `gx_find(kind='board')` for axis divergences, and run targeted deterministic or blind checks only where model disagreement could flip rankings.
