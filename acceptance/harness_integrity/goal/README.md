# Goal revision and closeout

Implementation commit `4cee48f5768d8ac4218b1a732eed3fdf2bf764c6` adds measured count progress to the Goal revision fix in `10a3b2ba954278811f239422d37d66439751b3dd`, based on `706b50a`. The tests use public `gx-p0 research` admission, acknowledged operator amendments, SQLite restarts and controlled native Lead callbacks with local rainfall, sound and instrument data.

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

Quantitative requirements already expressed in prose reach the Lead in the exact earlier objective, including the versions before a formatting amendment. The reader sees the passages the PI has withdrawn from the current objective and receives the retained text of older ones. Named requirements also appear in the Lead brief. The Lead can bind a measurable count to the current version of its named requirement. Other scientific requirements retain their original wording for the Lead’s judgment. The full frozen brief remains available through `gx_read_artifact` when the native packet cannot fit a complete requirement.

## First-turn counts and the close decision

For a named PI requirement, formatting edits preserve an existing count and its measurement when every intervening version retains the exact quoted clause. A withdrawal or replacement ends that binding. A later reinstatement can receive its own measurement and source version.

Newly admitted public research Runs freeze `gx.pi-quantities/1`. The opening native Lead instructions ask Codex to register each explicit PI minimum through `pi_quantities` on its existing `gx_query_catalog(kind="all")` call. The native receipt identifies the PI Goal and version, the exact PI clause and selected quantity text, and the declaring task, turn, thread and call. If the Lead declares nothing, GX records `no_count_declared_by_lead`. The original PI text remains available.

For a count with a known measurement, the Lead names the method version, ordered input refs, parameters, output name, integer metric and unit. A clause can be registered before its measurement is known. Once attached, the measurement keeps its input and output identity. A subsequent PI formatting amendment preserves it. The normal PI withdrawal edit removes the requirement from active counting.

On attempted Run closure, GX reads the declared integer metric from a successful matching Job output. A returned report must lead back to that Job's original output. The method digest, parameters, input role bindings, output name, unit and output bytes must match. The observed count is the greatest verified aggregate for the exact binding. Republished or reused outputs add no units. With no matching output the advice records `no_matching_verified_output`; a verified zero has a producing output ref.

A deficient count produces the existing Run-wide reminder only while the selected method is granted, its environment and selected inputs pass the existing method checks, and the Job budget can fund its declared CPU or GPU reservation. Applicable unread core sources share that reminder. The callback returns the evidence and leaves scientific judgment with the Lead. A fresh close may record a limitation. The reminder submits zero Jobs.

The local sensor test measured two valid voltage pairs from the target recording against a PI minimum of three. GX returned the hash-verified output reference and accepted the Lead’s next close. A four-pair result from the control recording received zero credit for the target. [Partial-count receipt](count-partial.json)

## Verification

- For a PI minimum over unique entities produced by multiple Jobs, the opening Lead can use the measurement ID `gx.cohort.unique_entities_generated` and unit `entities`. The named output must be a typed `generated_cohort` output of an applicable producer. Its method and inputs identify an executable route for the close reminder. The count uses the union of identities in all generating batches released to the Lead in this Run. An unreadable batch yields a lower bound from the readable batches. The ordinary one-reminder policy still applies.
- Two independent instrument Jobs issued 30 channels each, with six in common. The Lead bound the two PI minima, 51 and 55, on the very first catalog call. Following a formatting edit, GX credited 54 distinct channels and returned one outstanding channel for the 55-channel requirement. The next close committed. [First-turn aggregate receipt](cohort-count.json) · [Public-entry regression](test_cohort_count.py)
- Before the fixes, editing a named obligation's formatting dropped its count, and a cross-Job count could close with one unit missing without showing the Lead a reminder. The repaired version passed all 28 Goal and count tests and all 18 cohort and closeout tests. [Named-count failure](named-count-before.log) · [Cross-Job failure](cohort-count-before.log) · [Goal and count tests](cohort-count-goal-suite.log) · [Cohort and closeout tests](cohort-count-affected.log)
- The initial candidate rejected the public count argument. A subsequent interleaving reproduced a close committing against an obsolete binding. Separate tests reproduced part of a larger numeral being accepted as a PI minimum. [Entry failure](count-before.log) · [Interleaving failure](count-interleaving-first.log) · [Numeric-token failures](count-token-first.log)
- [15/15 measured-count tests passed](count-final.log), using public CLI admission, a private installation of the existing sensor worker with its integer output declaration, and genuine local CPU Jobs. These cover exact, partial, unrelated and damaged results, explicit PI wording, infeasible measurement, concurrency and combined reminders.
- [11/11 Goal revision tests passed](quantity-affected.log), including selective withdrawal, first-turn delivery, two prepared closes, restarts and unchanged Goal, decision, context and event rows on reopening genuine closed `gx.harness/2` and `gx.harness/3` Runs.
- [22/22 affected regressions passed](quantity-regressions.log) for existing operator intent, late PI input and closeout. The original results for the earlier implementation remain available. [Original Goal suite](final.log) · [Original related suite](affected-core-final.log)

From the candidate root, set `GX_PREVIOUS_HARNESS_PRODUCT` to checkout `5904a4f` and `GX_PREVIOUS_HARNESS_V3_PRODUCT` to checkout `706b50a` to run both historical compatibility checks. The tests use the offline controlled native transport.

```sh
GX_CODEX_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 \
PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a \
python -B -m unittest -v \
  acceptance.harness_integrity.goal.test_pi_requirements \
  acceptance.harness_integrity.goal.test_goal_carry \
  acceptance.harness_integrity.goal.test_count_progress \
  acceptance.harness_integrity.goal.test_cohort_count
```
