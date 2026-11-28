# Archived whole-chain comparison

The public GX research entry admitted each replay into a new store. The native scenario transport supplied the Lead's scripted tool calls. Each store submitted one real CPU scoring Job using the published bovine α-lactalbumin prediction and experimental coordinates. GX delivered the named result to the Lead, committed the ensuing claim decision, and returned the recorded publication through a separate status process.

| Registered and executed inputs | Matched Cα / mature-chain length | RMSD (Å) | New machine verdict |
| --- | ---: | ---: | --- |
| Frozen model, experimental 1F6S chain A, full map | 122/123 | 12.287726 | Opposed |
| Same model and crystal, separately registered three-position map | 3/123 | 0.069947 | Undetermined, insufficient coverage |
| Full map registered, cyclic offset used | 122/123 | 12.340725 | Undetermined, different input |
| Frozen model registered, experimental coordinates used as model | 122/123 | approximately 0 | Undetermined, different input |
| Original reference registered, same filename with different bytes used | 122/123 | 12.287726 | Undetermined, different input |

New claim publications expose each assessed comparison in `publication.measurement_verdicts`, with its output, primary metric and registered coverage. The full-map reading is `opposed`. The three-position reading is `insufficient`. Its evidence gap is `insufficient_coverage` and the claim is open with undetermined direction. The saved publications in the original replay retain their recorded fields.

The registered primary readout was Cα RMSD ≤2 Å and required matches at ≥90% of the 123 mature-chain positions. A second registration of the full tuple after first publication received retrospective status. The full comparison reproduced the bytes of the original CPU output. The external model was imported as a prediction. The experimental comparator was separately ingested with its original wwPDB acquisition metadata. Each replay used zero new model calls and zero GPU Jobs. Prior exposure in this test refers to availability in the GX store. Whether the prediction model encountered 1F6S during training remains unknown.

The historical scientific Run retains its two original machine classifications of `registered_without_qualifying_result`. The older single-input declaration also remained undetermined when exercised on baseline and candidate. That declaration omitted the joint input contract and machine-readable coverage. [Historical decisions](../../harness_final/gpu/first-run/REPORT.md) · [Original CPU controls](../../harness_final/gpu/role-scope/replay.json)

## Reproduction

Run the following from the product root in its Python environment. The `research` launcher uses a short admission window, then the existing native callback transport takes over the Lead task. Both comparison modes consume archived local materials.

```sh
.venv/bin/python -B acceptance/harness_integrity/measurement/replay.py --receipt /tmp/measurement.json
.venv/bin/python -B acceptance/harness_integrity/measurement/replay.py --legacy --receipt /tmp/measurement-legacy.json
```

The baseline at `706b50a` rejected both new registration fields at the native claim tool. Its legacy control ran to completion. At `5516a626`, all five versioned-input cases and the legacy control ran to completion. The receipts contain the tested commit, immutable input versions, score artifact, event ordering, Lead decision, and cold machine verdict for each completed run. [First failure](first-red.json) · [Baseline legacy](baseline-legacy.json) · [Candidate legacy](candidate-legacy.json) · [Candidate verdicts](green.json)

The claim, provenance, measurement and chronology regressions passed 51 checks. A separate legacy decision-menu test still fails six hash assertions on both the baseline and candidate. Comparing each actual and expected hash reproduced the same six differences. [Regression commands and output](regressions.json) · [Baseline and candidate hash comparison](compatibility.json)
