# Candidate cohort accounting

Each settled Job can contribute one or more immutable, named analysis outputs of kind `file:candidate_cohort`. The required format is `gx.candidate-cohort-batch/1`. GX recovers the route and stage from the batch and the producing Job, capability, execution owner, source artifact references and digests from its sealed execution manifest. A Run's publications form the ledger. Replaying a decision for an existing Job contributes its original publication once.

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

The identity algorithm uses the lexicographically least directed rotation for a head-to-tail ring. Direction, symbol, stereochemistry, modification labels and multiplicity enter the key. A side-chain closure uses the listed order as its origin, with two explicitly named sites and **one-based** positions. For example, `{"kind":"side_chain","endpoints":[{"position":1,"site":"left-port"},{"position":2,"site":"right-port"}]}` names an unsigned pair of endpoints. Version 1 represents one closure. Unsupported fields or kinds fail validation.

`record_id` is unique within an individual batch. Replicate records, including records with conflicting labels, keep their original provenance. Technical status is `succeeded`, `failed` or `not_run`. Scientific status is `positive`, `negative`, `inconclusive` or `unassessed`. A failed or unrun record requires `unassessed`. The method outputs the normalized descriptor and content-derived `member_key` for every row.

```bash
bin/gx-p0 cohort --state STATE --run-id RUN --stage first --stage second
```

The public command counts distinct keys per route, stage and supplied technical/scientific label. A key observed under multiple labels occurs in each applicable status count. The combined total counts that key once. Repeat `--stage` to intersect all named stages. A stage with no published members has an empty intersection. Omitting stage names gives the entire union. Add `--members` for each original row and its Job and source pins. Unsuccessful Jobs that declared a cohort output appear under `failed_jobs`, with their logs and source inputs. They supply zero scientific members.

## Verification

The [baseline](baseline-tests.log) failed at normal Goal admission because the provider was unavailable. The first implementation [failed package validation](provider-first.log). The installed accounting method then ran through the normal Goal and real local CPU Job path. The fixture uses artificial descriptors labeled from archived sensor-calibration voltages. It supplied five rows from two routes. Both stages contained two distinct keys, with one common key and three in their union. The native callback replay, reopened store and separate CLI process preserved both Job IDs and the full report. The malformed batch failed its Job and contributed zero negative findings. [Job tests](jobs.log) · [Run receipt](jobs-receipt.json)

The [identity tests](identity.log) cover directed cyclic rotations, tagged units, modification multiplicity, side-chain endpoints and malformed descriptors. [Existing source, provider, named output and Job regressions](regressions.log) cover the shared publication path.

```bash
PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a \
  python -B -m unittest -v \
  acceptance.harness_integrity.cohort.test_identity \
  acceptance.harness_integrity.cohort.test_job
```
