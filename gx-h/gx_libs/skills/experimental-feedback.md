# Experimental Feedback & Cross-Run Continuity

Optional know-how card for assimilating newly arrived wet-lab or follow-up datasets across linked Runs without losing prior provenance or confirmation-biasing belief updates (inspired by FutureHouse Robin and OpenAI Rosalind). Completely optional; zero mandatory invocation.

## When to Pull This Card
- When continuing a completed study after new experimental readouts or supplementary tables arrive:
  `python -B -m gx_core.v3.cli continue --workspace <workspace> --data new_assay.xlsx --prompt "Analyze newly arrived assay readouts and revise prior conclusions if warranted."`
- When starting a follow-up round and inspecting prior runs in the same workspace.

## Cross-Run Assimilation Checklist
1. **Recover prior state on demand (zero-copy, immutable parent).**
   - Call `gx_find(kind="runs")` to see the parent run chain and sealed milestones (`report_ref`, `evidence_table_ref`, `provenance_ref`).
   - Call `gx_find(kind="board", ref=<parent_run_id>)` or `gx_find(ref=<prior_ref>)` to inspect prior predictions, denominators, and negative results without altering the completed parent Run.
2. **Verify construct identity, units, and batch metadata before merging.**
   - Match constructs by exact sequence hash or canonical numbering crosswalk rather than row order or informal labels.
   - Check raw filenames, assay dates, plate layouts, replicate counts, and measurement units. A ranking shift across time points or assays may reflect kinetic behavior, endpoint differences, or a batch/date confounder—test which explanation the metadata actually supports.
3. **Distinguish measuring the *same* endpoint vs a *different* endpoint.**
   - For example, biophysical thermal unfolding (`ΔTm`) and functional thermal activity retention (`ΔT50`) can move in opposite directions for the same variant; narrow each model's applicability scope instead of overwriting earlier negative findings.
4. **Update beliefs honestly and preserve lineage.**
   - State clearly which earlier conclusions still hold under their original conditions, which rankings reversed, and what discriminating experiment would separate competing explanations (e.g., time vs batch vs endpoint).
   - Pass `gx_exec(..., inputs={...})` when transforming sealed follow-up files so later corrections or retractions propagate accurately.
   - Reuse prior sealed artifacts via ancestor refs directly instead of rerunning unchanged upstream jobs.
