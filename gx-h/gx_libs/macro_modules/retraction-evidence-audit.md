# Retraction & Multi-Source Evidence Audit Playbook

Reusable macro-module playbook for multi-wave literature, replication, and retraction synthesis. Plain Markdown — inspect, adapt, or ignore freely.

## Core Steps
1. **Direct Denominator Verification**: Always compute row counts, valid/excluded denominators, and unit conversions directly from raw CSV/TSV tables—never trust summary prose claims alone.
2. **Formal Retraction Logging**: When a retraction or reagent-contamination notice invalidates specific source files/tables, record the retraction cleanly with `gx_send(to="board", text=..., retract_ref=<ref_or_filename>, retract_reason=...)` so machine-readable R15 lineage invalidates downstream derivations automatically.
3. **Selective Preservation**: Keep independent orthogonal controls (e.g. uncontaminated thermal/blank controls or independent replication tables) intact; never over-retract clean evidence.
4. **Hypothesis Comparison**: Check `gx_find(kind="board")` to confirm rival hypotheses (`H_A` vs `H_B` vs controls) reflect updated valid vs retracted support before publishing final verdicts.
