# Interface Thermodynamic Cycle & Strain Audit Recipe

Reusable sub-module recipe for diagnosing protein-protein interface `ddG` calculations.

## Checklist
1. **True Thermodynamic Cycle**: Compare `ddG = (E_mut_complex - E_mut_unbound) - (E_wt_complex - E_wt_unbound)` using identical relaxation settings for mutant and WT.
2. **Backbone Strain Watchlist**: Substitutions involving `Pro` (backbone phi/psi lock) or `Gly` (conformational entropy & tight turns) frequently show large artifacts under fixed-backbone repacking—cross-check with Cartesian relaxation (`bio-pyrosetta-cycle@1`) and explicit/implicit-solvent minimization (`bio-openmm-ddg@1`).
3. **Buried Polar & Electrostatic Compensation**: Track `delta_unsat_hbonds` and GB/electrostatic solvation balance so raw Coulomb terms do not dominate uncompensated desolvation penalties.
