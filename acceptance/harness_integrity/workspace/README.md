# Workspace funding

The local operator can preview an increase to an existing workspace resource and optionally allocate funds to the selected Run in the same transaction. Both limits are absolute. The Run's membership, both budget references, the resource, current line revisions and proposed amounts appear in the displayed plan. A token preview also shows settled usage, actual reservations, unallocated funding and the native allowance after accounting for observed exposure.

From the release directory, a local operator can preview the following example in a disposable project.

```sh
bin/gx-p0 operator budget-preview --state "$STATE" --run-id "$RUN" \
  --budget-scope workspace --resource tokens --limit 52000 --run-limit 52000
```

Omitting `--run-limit` increases the workspace's unallocated funding. To carry out the displayed plan, the operator submits its exact receipt in a separate action.

```sh
bin/gx-p0 operator budget-apply --state "$STATE" --run-id "$RUN" \
  --preview-id "$PREVIEW" --preview-sha256 "$DIGEST" --message-id "$CONFIRMATION"
```

The operator may instead use `budget-decline` with the displayed ID and digest. A declined preview is consumed. Confirmed funding records the original workspace authorization and the existing child funding hold. GX preserves the scientific Goal and spending history and enforces the site profile and independent project limits on later admissions. A paused Run requires the ordinary separate resume action. The local operator is GX's existing single-user CLI authority.

The public-entry regression uses an offline controlled native transport, local instrument readings and a real CPU Job. The named fixture starts at 40,000 tokens. At the funding boundary, the ledger reports 39,980 spent and 20 reserved. A controlled host observation contributes 21 tokens, and the physical workspace meter returns `budget_exhausted` at 40,001 observed plus settled. The separate resume adds one settled unit and reuses the original Job and artifact. [Meter and Job receipt](warm-job.json)

A second disposable project uses the included-OAuth resource profile. It starts at 40 million and confirms 52 million for the workspace and its original Run. The returned grant is the same pending approval ID requested before the preview. The two unrelated pending approvals keep their original IDs and statuses. [Matching approval receipt](matched-approval.json) · [Earlier public-entry failure](before.log)

```sh
GX_CODEX_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 \
PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a \
python -B -m unittest -v acceptance.harness_integrity.workspace.test_budget
```
