# Module call budgets

On `706b50a`, a Lead could delegate a researcher with a token allowance and a worker slot while omitting `sub_budget.api_calls`. GX accepted the request and allocated zero turns. The first callback regression captured the accepted omission. Its deterministic CPU control passed on the same revision. [Baseline log](baseline.log)

New research Runs freeze an explicit call allocation in their existing module policy. The Lead sees the field in full and compact tool menus. An omission returns `SCHEMA_INVALID` with the field to repair before GX opens a module. The Lead can correct the allocation on the same turn using the same operation key. A request exceeding the Run budget still goes through the existing budget owner.

The controlled native callbacks exercised three cases through `gx-p0 research` with a scripted local Codex transport.

- An omitted allocation and an excessive correction left the ledger intact. The one-call correction opened one module. A repeated callback returned its original receipt. The researcher read a local input on one reserved turn. When that allowance ran out, GX published one genuine `PARTIAL` report.
- An explicit zero on `gx_open_module` requested a model-free handback. GX returned one `PARTIAL` report and one wake, with zero child Roots.
- A Lead used `add_node` on a branch with `api_calls: 0`. A real local CPU Job evaluated the grid input at two, returned score zero, and added no native turns.

The old Run was admitted on the baseline and reopened with the candidate. Redelivery of the original omitted-budget callback returned the same receipt digest. Its partial report and wake remained singular. [Cold replay](legacy-replay.json)

The candidate suite passed 26 tests. It includes simultaneous budget admission, token reconciliation and the current and historical tool declaration surfaces. [Test log](candidate.log)

From the product directory, using the installed product Python environment, run

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=gx-h:gx-h/tests:. python -m unittest -v \
  acceptance.harness_integrity.delegation.test_call_budget \
  acceptance.harness_final.delegation.test_opening_budget \
  acceptance.harness_refactor.budget.test_admission \
  tests.test_v61_opening_budget tests.test_oauth_research_budget tests.test_p0_meter_recovery
```

## Handoff when a researcher seat runs out of budget

When GX closes an exhausted researcher seat, its `PARTIAL` report records the reason, child limits, booked usage and native token-receipt confidence. The Lead’s packet adds its expected deliverable, a confirmed source locator and read receipt, any saved extraction or review, an example Job output, and a visible topic hint when available. The Lead can select the report and remaining original inputs for a bounded successor. The successor’s material list carries progress only for original sources and outputs in its own grant.

The public gauge case removes both input files after registration. A one-turn researcher reads paragraph `p2`, publishes a topic hint and runs one grid Job. Its successor opens the first report, verifies the same paragraph under its own receipt, reads the existing score and publishes a source-linked result. The scope control checks a confidential PI original and its hint. A researcher who signs a `PARTIAL` retains the findings, gaps and next steps they submitted. [Original reproduction and candidate receipts](partial-handoff.json)

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a \
  python -B -m unittest -v acceptance.harness_integrity.delegation.test_partial_handoff
```
