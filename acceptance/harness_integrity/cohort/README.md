# Candidate cohort accounting

Each settled Job can contribute one or more immutable, named outputs of kind `file:candidate_cohort`. The required format is `gx.candidate-cohort-batch/1`. GX recovers the route and stage from the batch and the producing Job, capability, execution owner, source artifact references and digests from its sealed execution manifest. A Run's publications form the ledger. Replaying a decision for an existing Job contributes its original publication once.

The bundled CPU method `candidate-cohort@1`, in `org.gx.candidate-cohort@1.0.0`, accepts one immutable `records` input and publishes `cohort-batch.json`. It records supplied statuses. It makes no inference about activity. An example input using artificial labels follows.

```json
{
  "schema": "gx.cohort-records/1",
  "route": "archive-a",
  "stage": "reviewed",
  "records": [
    {
      "record_id": "instrument-label-3",
      "member": {
        "monomers": [
          {"symbol": "tile-1", "stereochemistry": "left"},
          {"symbol": "tile-2", "stereochemistry": "right", "modifications": ["mark"]}
        ],
        "closure": {"kind": "head_tail"}
      },
      "technical_status": "succeeded",
      "scientific_status": "unassessed"
    }
  ]
}
```

The identity algorithm uses the lexicographically least directed rotation for a head-to-tail ring. Direction, symbol, stereochemistry, modification labels and multiplicity enter the key. A side-chain closure uses the listed order as its origin, with two explicitly named sites and **one-based** positions. For example, `{"kind":"side_chain","endpoints":[{"position":1,"site":"left-port"},{"position":2,"site":"right-port"}]}` names an unsigned pair of endpoints. The optional closure field `bond_class` and optional endpoint field `stereochemistry` preserve supplied distinctions. An omitted annotation leaves existing keys byte-for-byte identical. Version 1 represents one closure. Unsupported fields or kinds fail validation.

`record_id` is unique within an individual batch. Replicate records, including records with conflicting labels, keep their original provenance. Technical status is `succeeded`, `failed` or `not_run`. Scientific status is `positive`, `negative`, `inconclusive` or `unassessed`. A failed or unrun record requires `unassessed`. The method outputs the normalized descriptor and content-derived `member_key` for every row.

```bash
bin/gx-p0 cohort --state STATE --run-id RUN --stage first --stage second
```

The `reported` section counts distinct keys per route, stage and supplied technical/scientific label. A key observed under multiple labels occurs in each applicable status count. The combined total counts that key once. Repeat `--stage` to intersect all named stages. A stage with no published members has an empty intersection. Omitting stage names gives the entire union. Add `--members` for each original row and its Job and source pins. A failed or cancelled Job with a declared cohort batch or scoped measurement appears under `failed_jobs`, with its logs and source inputs. It contributes zero measured members.

### Measurements in the retrospective report

The `gx.candidate-cohort-report/2` document places supplied labels in `reported` and registered numeric results in `measured`. Each section has its own union, stage denominators and intersection. GX reads its existing Job receipts and input material during reporting. It dispatches zero Jobs.

A credited observation comes from a successfully completed Job with an `analysis` or `observed` named output. Its frozen metric declaration identifies the numeric endpoint and scope fields `input_sha256`, `record_id`, `member_key` and `cohort_stage`. The stage must agree with the Job's admitted parameter. The numeric reader must produce a verified metric, the runner and publication digests must agree, and GX must find the same record ID and canonical member key in the exact bound input bytes. The original input may be an archive batch or a normalized upstream cohort output. Each row with a missing metric or mismatched identity adds zero to the measured denominator. With `--members`, the report identifies each admitted observation, its value and unit, the exact Job, method and source pins, and the reason for each exclusion.


### Generated entities and stage outcomes

Pass the filter stage and each desired evaluation stage to the existing retrospective report.

~~~sh
bin/gx-p0 cohort --state STATE --run-id RUN --filter-stage calibration \
  --stage signed --stage absolute --members
~~~

The installed producer declares a named batch output using the same normalized record format.

| Output kind | Meaning |
| --- | --- |
| `file:generated_cohort` | An analysis or model-prediction Job created the descriptors. Successful records establish the originating members and routes. |
| `file:cohort_disposition` | An analysis or observation Job applied a selection rule to members of an upstream batch. A positive decision records a pass at that stage and a negative decision records elimination there. |
| `file:candidate_cohort` | An archive of supplied records. Its rows retain their original status labels in `reported`. A handoff can carry existing generated identities through its bound source batches. |

The `outcomes` section counts each canonical identity once per set. It gives the generation union, passes at the requested filter, each selected evaluation, their intersection, technical failures and scientific eliminations. The `evaluation_stages` map identifies the count field for each supplied stage name. An evaluation requires a verified numeric row traced through its exact input artifact to a generated member. Distinct input archives have separate provenance even when they contain the same identity. A report can include a member in several outcomes when independent computations reached different results. Whole-Job failures with unknown member outcomes retain their Job-level receipts.

With `--members`, each outcome has the exact member keys and `provenance_routes` retains every generating row with its producing Job, graph owner and batch reference. The read-only report queries the existing publications in one snapshot.

## Verification

Two local instrument-planning Jobs emitted 81 synthetic rows across two independent branches. The report recovered 59 identities and all 81 origins. It counted 24 filter passes, two completions at each requested evaluation, one in their intersection, eight explicit technical failures and 25 scientific eliminations. The two evaluation labels in this test name signed and absolute voltage calculations. A separate archive carried two of the same keys through a third calculation and retained its own provenance. A fresh CLI process reproduced the result. The original 6BEN deposit control and its closure-stripped copy were replayed separately from the synthetic Run. [Stress receipt](outcome-stress-summary.json) · [Complete receipt](outcome-stress.json.gz) · [First failure](outcome-baseline.log) · [Cohort tests](outcome-tests.log) · [Affected tests](outcome-affected.log)

The [baseline](baseline-tests.log) failed at normal Goal admission because the provider was unavailable. The first implementation [failed package validation](provider-first.log). The installed accounting method then ran through the normal Goal and real local CPU Job path. The fixture uses artificial descriptors labeled from archived sensor-calibration voltages. It supplied five rows from two routes. Both stages contained two distinct keys, with one common key and three in their union. The native callback replay, reopened store and separate CLI process preserved both Job IDs and the full report. The malformed batch failed its Job and contributed zero negative findings. [Job tests](jobs.log) · [Run receipt](jobs-receipt.json)

Two CPU sensor calculations demonstrate the measurement boundary. Five archive records carried supplied positive labels. Each calculation produced usable measurements for two records, with three unique identities across the two stages and one in common. Four scoped numeric results agreed with independent decimal arithmetic within `1e-12 mV`. Two wrong record/key pairs and two missing readings were excluded. A separate process reproduced the warm report through the public CLI. [v1 failure](measured-baseline.log) · [v2 result](measured-green.log) · [Versioned measurement receipt](measured-sensor.json)

The [identity tests](archive-v2.log) cover directed cyclic rotations, tagged units, modification multiplicity, side-chain endpoints and malformed descriptors. [Existing source, provider, named output and Job regressions](regressions.log) cover the shared publication path.

```bash
PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a \
  python -B -m unittest -v \
  acceptance.harness_integrity.cohort.test_identity \
  acceptance.harness_integrity.cohort.test_job \
  acceptance.harness_integrity.cohort.test_measured
```
