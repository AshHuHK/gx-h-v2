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

`gx-p0 status --state STATE --run-id RUN` reports `waiting_for.kind=WAITING_CAPABILITY`, the route revision, requested method, reason and known content pins. The Run stays open. An explicit operator refresh uses `gx-p0 capabilities --state STATE --run-id RUN --refresh`. The normal research driver also observes changes to the installed catalog when it resumes. A new matching, permitted catalog card produces one `research.capability.ready` event per Goal and parked route revision. Its recipient can inspect the card, bind work, use other evidence or wait for another method.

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
