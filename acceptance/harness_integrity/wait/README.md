# A research route waits for a method

A Run Lead can open an intent and park it in the same decision. This water-gauge example uses an exact method version.

```json
{
  "rationale": "The archived gauge readings need the versioned instrument summary.",
  "ops": [
    {"op": "open_intent", "intent": "local:gauge", "question": "What is the mean gauge reading?"},
    {"op": "wait_capability", "intent": "local:gauge", "revision": 1, "capability": "instrument-series@1", "reason": "The instrument package is awaiting installation."}
  ]
}
```

`gx-p0 status --state STATE --run-id RUN` reports `waiting_for.kind=WAITING_CAPABILITY`, the route revision, requested method, reason and known content pins. The Run stays open. An explicit operator refresh uses `gx-p0 capabilities --state STATE --run-id RUN --refresh`. A running research driver observes changes to the installed catalog while waiting. A newly resumed driver also checks the catalog. A new matching, permitted catalog card produces one `research.capability.ready` event per Goal and parked route revision. Its recipient can inspect the card, bind work, use other evidence or wait for another method.

When the PI already knows the package, an optional `capability_options` entry with `method`, `digest`, `provider` and `provider_digest` retains the authorization for that exact package across its absence. The refresh uses the existing catalog's available/selectable and PI-scope checks. The recorded card carries its installation digests and grant status. The Lead still owns selection, Job submission and the route's next revision.

A Goal can also authorize an exact future package before its bytes exist. For example, submit `{"method":"instrument-series@1","provider":"org.example.instrument-series@1.0.0"}` in `capability_options`. After the package is built and installed through the usual operator command, the first refresh pins its verified portable method and package digests in the Run. A direct operator enable can perform the same first pin in its admission transaction. Later calls retain these bytes. Hard PI method restrictions still govern both the wake and execution authorization.

[First-build baseline](future-before.log) · [Cold installation and selection receipt](future-receipt.json) · [Future-package regressions](future-regression.log)

## Verification

The original CLI rejected `--refresh`, and the native decision callback rejected the wait operation. Both failures are in [baseline-red.log](baseline-red.log). The fixed experiment used separate CLI processes and the real package installer, SQLite, task leases and native decision delivery with a scripted local host. Its input was a public numerical fixture representing water-gauge readings.

- Two cold research invocations during the wait each added zero host turns and zero Jobs. A different method version and a different package with the same method name and version both left the wait pending.
- Three concurrent refresh commands after installation emitted one wake. The Lead received the original route at revision 2 and a selectable card. The ensuing decision used the existing gauge record. The active execution grant set stayed empty.
- An injected failure while writing the wake rolled back the inventory change with it. A freshly opened driver persisted the wake and recovered one successor Lead task. No idle pass created another task.

[Run receipt](receipt.json) · [Targeted tests](regression.log) · [Affected-suite results](affected.log)

```sh
PYTHONPATH=.:gx-h python -B -m unittest -v acceptance.harness_integrity.wait.test_wait
```

## Installing a provider while the driver is waiting

The normal `gx-p0 research` process held the parked gauge Run across a full idle poll. An independent `gx-p0 plugin install PACKAGE --sha256 DIGEST` then made the approved provider available. The same research PID delivered one ready event, received the Lead’s capability selection and dispatch, and finished one CPU Job. The mean of `[2, 3, 7]` was `4.0`. A fresh station reproduced the output digest. Both waits added zero native turns, model requests, recorded tokens or Jobs. The official App Server used scripted localhost Responses and temporary state. [Process and result receipts](running-driver.json)

The same test runs from either the full or slim checkout. It starts a localhost Responses peer from this acceptance directory and reads the checkout’s own gauge fixture. [Frozen release red and green results](running-driver-portable.json)

The fixture provisions its temporary deployment from the release’s installed `codex-cli 0.169.0` package. Set `GX_RUNNING_GAUGE_RECEIPT` to save the result.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a \
  python -B -m unittest -v acceptance.harness_integrity.wait.test_running_driver
```
