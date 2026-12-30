# Control-First Computational Design

Optional know-how card for calibrating scoring proxies and controls *before* committing large batch compute (inspired by Run 3 BglB forensics and Biomni know-how). Delete or ignore freely; nothing here is mandatory.

## When to Pull This Card
- Before launching a multi-variant sweep (docking, folding, MD, sequence design) that will consume significant CPU/GPU hours.
- When a computational proxy (e.g. catalytic geometry, binding energy, stability score) has not yet been tested on known wild-type, crystal, or negative controls.

## Core Questions to Check First
1. **Does the proxy pass on known positive controls?**
   - Run wild-type and native co-crystal complexes first and inspect their actual quantitative readout *before* submitting 20+ mutant jobs.
   - Example (Run 3 BglB): 8 WT/reference GNINA dockings finished before 22 mutant dockings were launched, but the strict catalytic-geometry check wasn't inspected until afterward—where **0/72 WT poses** (and even crystal complexes `2O9R`/`2Z1S`) passed. Those 22 premature mutant jobs represented 72.96% of total run CPU core-hours.
2. **Separate pose placement from mechanistic proxy validity.**
   - A method may reproduce ligand placement (low heavy-atom RMSD) while a hand-crafted H-bond/distance gate fails due to rigid receptor approximation or protonation state. Check both separately.
3. **Include a negative or null-discriminating control.**
   - Check whether known inactive, destabilized, or decoy variants actually score worse than active controls; otherwise rank differences are noise.
4. **Decide early: continue, adjust proxy, or stop honestly.**
   - If controls fail to discriminate, either refine the scoring readout on the already-completed controls, switch to a complementary evidence axis, or conclude the proxy is non-discriminating and record a `relation="refutes"` observation.
   - If mutant expansion still has independent comparative value, proceed intentionally—never treat a negative control result as an engineering failure to hide or retry away.

## Practical GX Usage
- Launch small control jobs first (`gx_run`), inspect materialized paths directly from `output_paths` or `gx_find(ref=<job_id>)`, and check control discrimination before scaling up.
- Record calibration failures transparently via `gx_send(to="board", text="WT reference poses failed catalytic geometry check (0/72)", hypothesis_id="H1", relation="refutes", observation={"wt_pass": 0, "wt_total": 72})` so downstream decisions inherit the exact evidence.
