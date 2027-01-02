# Optional Station Method, Skill & Domain Authoring Guide

GX discovers reusable capabilities symmetrically across three drop-in layers without touching `gx_core/`:
1. Built-in `gx_libs/`
2. External operator packs (`GX_PACK_PATHS=/path/to/pack1:/path/to/pack2`)
3. Dynamic station memory (`$GX_STATION_HOME/station_memory/`, disabled automatically when `GX_HELDOUT_RUN=1`)

## Drop-In Directory Convention (Every Folder Optional)

```text
<root>/
  methods/<domain>/my_method.py   # Top-level literal `GX_METHOD_SPEC = {...}`
  skills/my-skill.md              # Optional Markdown methodology note
  databases/my-db.json            # Optional `gx.database/1` resource card
  domains/my-domain.json          # Optional domain-scoped aliases, formats, URI shorthands
  environments.json               # Optional env overlay (Layers 1-2 only)
```

## Copyable Minimal Single-File Method (`GX_METHOD_SPEC`)

```python
import argparse, json
from pathlib import Path

GX_METHOD_SPEC = {
    "id": "my-domain-solver@1",
    "tier": "general",
    "description": "Concise 1-line description of what this solver computes.",
    "inputs": [{"role": "data", "required": True}],
    "outputs": [{"name": "summary.json", "object_type": "my_domain.summary/1"}],
    "parameter_defaults": {"tol": 1e-6},
    "resources": {"cpu_threads": "auto", "cpu_min": 2, "cpu_max": 32, "wall_seconds": 600},
    "method_card": {
        "family": "my_domain",
        "applicable_domain": {"inputs": ["specific_domain_term", "model_name"]},  # avoid bare "csv"/"json"/"table"!
        "verified": "Optional 1-line receipt, e.g. '60/60 synthetic controls MAE=0.003; valid for exact BV+iR model'",
    },
    "reusable": True,
}
```

## Best Practices (Zero Bureaucracy)

- Prototype and validate in `work/` first; copy into `$GX_STATION_HOME/station_memory/methods/` (creating the directory if absent) after confirming accuracy on controls.
- Record concise optional `method_card["verified"]` notes (controls passed, accuracy, scope/limitations) so future projects can inspect `gx_find(ref=<id>)` and reuse directly without re-deriving from scratch.
- Do **not** put generic format tokens (`"csv"`, `"json"`, `"table"`, `"data"`) in `applicable_domain.inputs` — use domain-specific terms so ambient discovery stays clean.
- Write all outputs into `--out` (or `$GX_OUT_DIR`), including a compact `summary.json` (optional `"warnings": [...]` strings are passively surfaced to the Lead).
- Shared stdlib helpers available directly on `PYTHONPATH`: `gx_batch` (`parse_batch_manifest`, `write_batch_outputs`, `write_batch_tar`, `write_files_tar`, `derive_item_seed`), `gx_item_cache` (`compute_item_key`, `lookup_items`, `store_items`, `code_fingerprint`), and `rank_divergence` (`compare_rankings`).
- Built-in and external pack method families always take precedence over `station_memory`. Reusable methods are capabilities, not verified scientific conclusions (which remain governed by R15 provenance).
