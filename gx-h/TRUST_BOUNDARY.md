# GX v3 Trust Boundary & Audit Charter

GX separates exploration speed, managed scientific provenance, and OS-level isolation into three explicit tiers instead of emulating a container in userspace Python.

## Three-Tier Trust Boundary

### Tier 1 — `gx_exec`: Cooperative Native Research Shell
- Runs natively in `run_cwd` with `/bin/sh -c` and **zero** workspace copying, **zero** command string rewriting, **zero** full-workspace scanning, and **zero** execution-time locking.
- Default foreground CPU calls execute directly (< 15 ms on large workspaces) and auto-promote without killing to a durable detached shell handle (`still_running=True`, `wait:<job_id>` / `cancel:<job_id>`) only if a command with `timeout_seconds=None` exceeds the MCP wait slice.
- `bg=True`, `gpus >= 1`, or explicit `timeout_seconds > slice_cap` runs via detached `v2 ComputeEngine` directly in `run_cwd` with per-job `$GX_OUT_DIR` and atomic output installation into `work/out/`.
- **Provenance contract**: Fast stat-only diff on `work/out/` seals newly created/modified outputs (<= 64 MiB), attaches declared `inputs` (`source.derived`), preserves R15 retraction ancestry, and taints interrupted (`timeout` / `cancel`) outputs so they cannot support `SUPPORTED` claims.
- **Explicitly out of scope for Tier 1**: Same-UID OS evasion by arbitrary processes in a shared writable directory (e.g., `os.rename(work, old)` mid-run, arbitrary-depth symlink swaps, timestamp-forged `cp -p` overwrites, undocumented absolute-path reads bypassing declared inputs, or concurrent unmanaged writes to identical paths in `work/out/`). Commands requiring strict input immutability or isolated outputs use Tier 2 (`gx_run`) or Tier 3 (`blind=True` / `base='.'`).

### Tier 2 — `gx_run` & `gx_publish`: Strict Managed Scientific Ledger
- **Immutable CAS inputs + isolated per-job `$GX_OUT_DIR`**: Structurally eliminates input drift and concurrent output cross-talk without runtime polling probes.
- **R15 transitive retraction cascade**: Local, cross-run, cross-project whole-job cache, and cross-project item-level cache (`_item_cache.py`) fail closed (`RETRACTED` / `UNASSESSED`) on upstream retractions, missing/corrupt blobs, partial batches, cycles, self-references, or missing `item_cache_origins` when `item_cache_hits > 0`.
- **Held-out seed integrity**: Disjointness from `search_seeds`, disabled cache reuse, and strict verification that effective seeds bind into post-pruning `argv_template` or trusted request patches.
- **Multi-GPU gang scheduling & durability**: Atomic `GpuAllocator` leases, deterministic queue/pump, `HotWeightsServer` short-path normalized AF_UNIX sockets, and `esm2_3b` bf16 + sidecarless loading.

### Tier 3 — `blind=True` & `base='.'`: Real OS / Copy-on-Write Isolation
- `blind.py` (`nobody` + `unshare -U -n`) enforces real OS/network isolation for blind reviews and verification seats.
- `workspaces.py` (`FICLONE` CoW checkpoints + conflict-checked `apply:`) isolates speculative parallel research branches.

## Permanent Engineering & Audit Rules

1. **Performance invariants**: Ordinary `gx_exec("true")` in a 500-file / 120 MiB workspace must stay `< 150 ms` with `0` copied files, `0` unchanged-file hashing, and `0` lock held during execution/waiting.
2. **Readability & honest slimming**: Never compress code horizontally (zero Python semicolons; avoid single-line compound-statement golfing) to game LOC ceilings.
3. **Two-round external review cap**: External Codex reviews under this charter are strictly capped at **2 rounds** (Round 1: find P0/P1 bugs within Tier 1–3 guarantees; Round 2: verify fixes). Findings that require emulating kernel mount namespaces or same-UID POSIX auditing inside Tier 1 userspace Python are `OUT_OF_SCOPE`.
