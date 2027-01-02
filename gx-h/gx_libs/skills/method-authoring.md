# Optional Station Method, Skill & Domain Authoring Guide

GX discovers reusable capabilities symmetrically across three drop-in layers without touching `gx_core/`:
1. Built-in `gx_libs/`
2. External operator packs (`GX_PACK_PATHS=/path/to/pack1:/path/to/pack2`)
3. Dynamic station memory (`$GX_STATION_HOME/station_memory/`, disabled automatically when `GX_HELDOUT_RUN=1`)

## Drop-In Directory Convention (Every Folder Optional)

```text
<root>/
  methods/<domain>/my_method.py   # MUST define literal top-level `GX_METHOD_SPEC = {...}`
  skills/my-skill.md              # Optional Markdown methodology note
  databases/my-db.json            # Optional `gx.database/1` resource card
  domains/my-domain.json          # Optional formats, aliases, URI shorthands
  environments.json               # Optional env/container overlay (Layers 1-2 only)
```

## Minimal Single-File Method (`GX_METHOD_SPEC`)

- Prototype and validate in `work/` first; copy into `$GX_STATION_HOME/station_memory/methods/` only after verifying numerical accuracy against your reference/control.
- Write all outputs into `--out` (or `$GX_OUT_DIR`), including a compact `summary.json`.
- Declare `"resources": {"cpu_threads": "auto", "cpu_min": 4, "cpu_max": 64, "wall_seconds": 600}` for host-elastic CPU scaling; do not hardcode core counts or single-GPU assumptions.
- For multi-item collections or per-item caching across domains, import `gx_batch` (`parse_batch_manifest`, `write_batch_outputs`, `write_batch_tar`, `derive_item_seed`) and `gx_item_cache` (`compute_item_key`, `lookup_items`, `store_items`, `code_fingerprint`) directly from `PYTHONPATH`.
- Built-in and external pack method families always take precedence over `station_memory` (choose a distinct `id`, e.g., `"my-domain-solver@1"`). Reusable methods/skills are capabilities, not verified scientific conclusions (which remain governed by R15 Study Cards).
