# Cross-seat Job identity and delivery

New ordinary Goals carry the `gx.harness/3` contract. Each receiving node must have an active grant, compatible prospective conditions, the same named inputs, method, provider, executable, weights, parameters, effective seed, runtime and side-data pins. A shared Job retains its original reservation and publisher. Each subscribing node stores its own operation key and receives its own settlement and next-decision brief carrying the same physical Job and artifact. Unknown randomness, unavailable side-data pins, isolated seats and independent repetitions have separate identities. Cross-seat sharing is currently limited to the same Run-wide original inputs. Derived or nonpublic inputs stay within the owning branch. A mutable dataset without a byte pin requires fresh computation.

The fixtures use the ordinary research command, native Goal callbacks and real local CPU processes. Researchers are scripted to make the event interleavings reproducible. The lost callback is injected after the real process has launched. A separate process test kills the driver with SIGKILL immediately after the actual external CPU runner starts. A fresh driver process reacquires the workspace lock and reconciles without permission to launch any new execution. Its Job ID, artifact ID, pre-recovery hold and final settlement are in `process-crash-receipt.json`. The two-dispatcher admission/recovery campaign retained in the existing budget suite exercises independent database connections, parent/child limits and recovery from unavailable scheduler observation.

Run at the release root with the configured Python interpreter.

```sh
PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a GX_CODEX_OFFLINE=1 python -B -m unittest -v \
  acceptance.harness_final.jobs.test_shared_jobs \
  tests.test_v6_jobs tests.test_v6_prospective_jobs \
  acceptance.harness_refactor.budget.test_admission \
  acceptance.science_plugin_blueprint.test_recipe_binding
```

Two baseline regressions are retained for each release in `baselines.json` and the referenced logs. The eight new tests exercise concurrent first admissions, simultaneous subscriptions with three separate delivered briefs, physical cancellation and cold recovery, driver-level reuse, a subsequent warm hit after the producer withdrew, isolated seats, excluded terminal producer work, explicit independent computation, and mismatched execution inputs. The digest checks for modified weight declarations and seed parameters use identity-layer fixtures. The CPU end-to-end tests use a pinned deterministic method. The tests leave existing historical runs and their evidence unchanged.

## Large site snapshots

A station can supply `gx-h/var/science-assets/MOUNT.sha256.json` alongside a mount used by a method's `required_data`. Use a relative member name and the publisher's SHA-256 for each frozen file. Set `read_only` to true only for a version that the station will keep stable during execution. Atomically install updates to the declaration. The existing archive mount command verifies the four publisher digests and writes this declaration beside the symlink. Running it again on an existing installation uses the same mounted source.

```json
{"read_only": true, "files": {"level.bin": "64864d97b7617d67b076642792191935e18a25c7954d630cb9544c7b19fdc370"}}
```

The Job owner streams the selected member and compares the complete digest on its first use in a process. A bounded cache reuses the observation while device, inode, size, modification time and change time match. A fresh process verifies the member again. Replacing or truncating a declared file invalidates the observation, including truncation below 1 MiB. Files declared mutable remain independent. Other files retain the cumulative 1 MiB limit. Unregistered directories and large files have no reusable data identity. A previously compiled independent node retains its own operation and Job when its mount gains a declaration. For fully pinned new Goal Jobs the physical admission record includes the path-to-digest map in `external_data_sha256`.

The [instrument regression](../../harness_integrity/site_snapshots/test_site_snapshots.py) admits a Goal with the ordinary research command, dispatches the installed deterministic CPU reader to two seats using scripted native callbacks, and resumes a third compatible request in a fresh public driver process. Both original seats receive the reading at byte offset 1,048,576 from the same physical Job and Artifact. The mutable, wrong-content and truncated cases use the same method and supplied query. If the driver stops after admission and data change before the first physical launch, recovery records the Job as failed before start and returns its budget hold.

```sh
GX_CODEX_OFFLINE=1 PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a .venv/bin/python -B -m unittest -v acceptance.harness_integrity.site_snapshots.test_site_snapshots
```
