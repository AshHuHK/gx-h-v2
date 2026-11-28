# Install the hello_research example

From a GX installation, review the files under `examples/plugins/hello_research`.
Compute the digest of that directory and keep its `sha256` value with the reviewed copy.

```sh
bin/gx-p0 plugin digest examples/plugins/hello_research
bin/gx-p0 plugin install examples/plugins/hello_research --sha256 "$REVIEWED_SHA256"
bin/gx-p0 plugin list
bin/gx-p0 plugin verify org.example.gx.hello-research@0.2.0
```

Set `REVIEWED_SHA256` to the digest you reviewed before running the install command.
The operator installs that exact version in the local GX installation. Verification
imports the registered tool and prints its package identity and contributions.
The tool accepts `{"name":"Ada"}` and returns `{"greeting":"Hello, Ada!"}`.
Its greeting is imported from a nested plugin-local module on first use.

## Admit a locally reviewed measurement package

Give the operator the versioned GX package, its reviewed SHA-256 and a public fixture document with independently calculated reference values. Run the following commands from the installation.

```sh
bin/gx-p0 plugin admit "$PACKAGE" --sha256 "$REVIEWED_SHA256" --fixtures "$PUBLIC_CONTROLS"
bin/gx-p0 plugin verify "$EXACT_PROVIDER"
```

The `gx.plugin-fixtures/1` document names one package contribution in `capability`. Each entry in `cases` has a distinct `id`, its `control` type, a mapping of input roles to local files in `inputs`, and optional method `parameters`. Relative filenames resolve from the fixture document's directory. Both a positive and a negative numerical reference are required. For each, name the method's JSON `output` and supply `checks` with a JSON `pointer`, finite numerical `expected` and optional nonnegative absolute tolerance `abs_tol` (default zero). An optional `error` case declares `expected_error.stderr_contains`, a distinctive substring of the terminating worker diagnostic. It must match the final nonempty stderr line of a worker that exits with an error.

Admission loads the exact package and its installed dependencies into a temporary station and runs the cases through GX CPU Jobs. It supports utility and scientific-tool capabilities in the installed control-plane Python environment. A passing run publishes the same reviewed package bytes using the normal installer. The JSON receipt records the fixture digest, provider, measured values and diagnostics. A failed reference returns exit status 1 and the target catalog retains its prior entries. [Voltage example and public reference values](../v61-sensor-calibration/README.md)

## Goal-only methods in V6.1

A Goal grant lists the exact capabilities required for a study. The operator can also select a package version when multiple installed packages offer the same capability. For example:

```json
{
  "capabilities": ["tl1a-coordinate-quality@1"],
  "plugins": ["org.gx.protein@0.2.0"]
}
```

GX finds the verified provider, registers the immutable capability bundle and saves the package identity, dependency pins, manifest artifact and portable method digest when it creates the Run. The first decision sees just the requested methods. Omitting capabilities produces an empty catalog. Reopening an existing study uses the original grants. A package-owned worker is admitted for the selected Run, subject to its current Intent, capability lifecycle, resource limits and JobService checks.

A new package uses `ctx.capabilities.add_manifest("methods/calibration.json")` for its own bundle and worker. For a method whose ordered inputs and parameters match the manifest, GX supplies the standard binding. Authors can register any additional behavior in `register(ctx)`:

```python
ctx.goal_methods.register(
    "sensor-calibration@1",
    project=compact_observation,
)
```

The optional callbacks are `describe(capability)`, `validate(ctx, capability, refs, parameters, *, producers)`, `bind(ctx, capability, refs, parameters)`, `project(value)` and `dependencies(capability, python_executable, *, probe)`. The binder returns an input-role dictionary and Job parameters. Projection supplies the next decision brief; the source artifact retains the full result. List a `goal_method` extension in the manifest when registering any of these callbacks.

A scoped evaluator can be registered through `ctx.goal_tools.register(name=..., capability=..., schema=..., handler=..., description=...)` with a `goal_tool` extension. GX advertises the tool only to a Lead holding the named method. The handler receives a method context and validated arguments; it returns `ctx.evaluation(value, original_refs, folder=..., kind=...)`. GX binds the event and replay receipt to the current Run, Task, lease, thread and call. The context can describe/read its visible artifacts and the inputs behind genuine Job outputs. Installed package assets are available as verified bytes through `ctx.read_file(path)` during registration.

The coordinate provider demonstrates custom input binding, projection, dependency probing and evidence-based re-evaluation. The older coordinate provider uses the exact release compatibility mapping; its original package remains part of the verification. [Protein package](../../gx-h/plugins/installed/org.gx.protein/0.2.0/plugin.py)

### Source-grounded knowledge Skills

A knowledge plugin packages a reusable procedure for researchers to apply when interpreting evidence. Begin with the procedure's question, expected inputs, outputs and limits. Choose a public project document or paper that supports the procedure, record its origin and locator, and retain a permitted UTF-8 excerpt in `source.txt`. Use `skill.json` for the versioned procedure, the excerpt's SHA-256 and a literal quote. A repeated quote can include its zero-based Unicode character offset in `source.char_start`. The source excerpt can be up to 1 MiB and the card up to 16 KiB. Include the source license where applicable.

The shipped instrument example includes the original NumPy documentation, license and a card for comparing percentiles. Copy those four files into a new directory for your own procedure. Set a new package ID and version in `gx_plugin.json`, and a new versioned reference in `skill.json`. Use `kind: knowledge`, empty extension and dependency lists, and the standard `plugin digest`, `plugin install` and `plugin verify` commands above. The verified entry appears under `gx_query_catalog(kind="skill")` in current research projects. Search by purpose or alias, then request the exact reference and provider to read the procedure and its ground. A researcher can cite the source and apply the procedure to another dataset. A numerical result requires an applicable executable method and its output. [Instrument example](../../gx-h/plugins/installed/org.gx.percentile-comparability/1.0.0/skill.json)

A researcher can also distill a procedure during a Run. Search the current catalog first. Read the relevant original segment with `gx_read_source`, then submit its exact quote, citation, versioned reference, procedure, input and output roles, and limitations with `gx_propose_knowledge_skill`. GX returns a proposal reference and package digest. An eligible researcher can retrieve that draft using `gx_query_catalog(kind="skill", reference=proposal_ref)`. Separate drafts with the same name remain individually addressable.

To release a proposal from a redistributable source, a local project-authorized operator can inspect the card, verify the original citation and license, then use the existing installer. It reads the original state without opening a new research turn.

```sh
bin/gx-p0 plugin digest --state "$RUN_STATE" --proposal "$PROPOSAL_REF"
bin/gx-p0 plugin install --state "$RUN_STATE" --proposal "$PROPOSAL_REF" --sha256 "$PACKAGE_SHA256"
bin/gx-p0 plugin verify "$EXACT_PROVIDER"
```

An installed proposal becomes discoverable in other projects. Unreleased cards follow the original source audience and the researcher's communication scope. Branch-private material stays within its branch. An isolated researcher retains their draft during the active independent assessment. A changed procedure for an already installed package requires a new version.
