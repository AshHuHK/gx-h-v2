# Goal revision and closeout

Implementation commit `10a3b2ba954278811f239422d37d66439751b3dd` is based on `706b50a`. The tests use public `gx-p0 research` admission, acknowledged operator amendments, SQLite restarts and controlled native Lead callbacks with local rainfall, sound and instrument data.

At baseline, a formatting amendment moved an unread PI source out of the revised question. The first insufficient-data close committed, and GX emitted zero reminders. An unrelated new route could also capture an older nomination by using the same question text. A later brief omitted a previous objective requesting nine paired measurements and a 90% interval. The original receipts are in [before.log](before.log), [before-competing.log](before-competing.log), [before-pi-question.log](before-pi-question.log) and [before-quantity.log](before-quantity.log).

Revised briefs retain unread, visible core evidence and the original identities of independent subquestions. The root question follows the current Goal version. The insufficient-data reminder uses the existing single Run event across versions, concurrent preparations and retries. A later close can record the remaining limitation.

## PI amendments

The ordinary PI `message --action` change accepts the following versioned intent edits. Each entry below is an independent example.

| Purpose | Item type | Value |
|---|---|---|
| Declare a named quantitative requirement in the Goal config's `intent_items` or a later PI edit | `quantitative_commitment` | The PI's wording, e.g. `"Report the 95% interval for each station in dB."` |
| Withdraw the named requirement | Same item ID and type | `null` using the item's current `expected_version` |
| Withdraw a PI or Lead material designation | `goal_withdrawal` | `{"material_id":"<material_id from the Lead brief or nomination receipt>"}` |
| Withdraw an exact passage of an objective | `goal_withdrawal` | `{"goal_version":2,"quote":"Include a 90% interval."}` |

Quantitative requirements already expressed in prose reach the Lead in the exact earlier objective, including the versions before a formatting amendment. The reader sees the passages the PI has withdrawn from the current objective and receives the retained text of older ones. Named quantitative requirements additionally appear in the insufficient-data reminder. The Lead decides whether a free-text scientific requirement has been fulfilled. The full frozen brief remains available through `gx_read_artifact` when the native packet cannot fit a complete requirement.

## Verification

- [10/10 targeted tests passed](final.log), covering CLI admission and amendment, selective withdrawal, quantity-only close, compact native delivery, competing names, two concurrent closes, cold recovery, and reopening a genuinely closed `gx.harness/2` fixture through the current CLI. The latter compares its Goal, decisions, contexts and event rows against the original snapshot.
- [22/22 affected regressions passed](affected-core-final.log), covering existing closeout, late PI changes and versioned operator intent. Execution used local controlled callbacks with `GX_CODEX_OFFLINE=1`. No model provider was contacted.

From the candidate root, set `GX_PREVIOUS_HARNESS_PRODUCT` to an existing checkout of the `5904a4f` release before running the historical compatibility check.

```sh
GX_CODEX_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 \
PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a \
python -B -m unittest -v \
  acceptance.harness_integrity.goal.test_pi_requirements \
  acceptance.harness_integrity.goal.test_goal_carry
```
