# Step 11 Pre-Frozen Plan & Audit Erratum (R01)

All three pre-Phase-2 frozen artifacts remain **100% byte-immutable** at their original SHA-256 digests:
- `extract_step11_sabio_datasets.py`: `964b0011ba6bc557bffa6e4b2f5b26d2070ac6de6a810e424c1e77ab16920140`
- `audit_step11_autonomy.py`: `13a02d36a4a5f65c53fea92a56398156b6a9c2b5d7c86190c642c59bfea2e6dc`
- `step11_study_manifest.json`: frozen at `8cf597910f741ab9fd358eb83da8c6416f2f5bbf`
- Frozen v1 Phase 2 audit report (`step11_phase2_frozen_audit_report.json`): `5282f12a23f824e0286f9ec2990f5aebaaa52e70b8f83e7e087a07b80a2aa9fd`

This versioned erratum accompanies `audit_step11_autonomy_v2_erratum.py` to record four factual corrections and clarifications surfaced during independent 3-brain review (`GXStep11_RealScience_Autonomy_Final_R01`):

1. **Complete Tool-Attempt Population (`p0_response_tools`) & Study 2 Instantiation Refusals (Codex R01 §1):**
   - Frozen v1 `audit_step11_autonomy.py` read accepted tool calls from `p0_v6_native_calls`, which omits refused calls.
   - Querying `p0_response_tools` on frozen `study1_and_study2_frozen.db` reveals that Study 2 (`gxr_01ma3vp9acsrvqn4r9`) actually attempted `gx_instantiate_recipe` **6 times** and was refused **6/6** (rows `191, 193, 194`: `SCOPE_DENIED` immediately after row `189` `gx_python_transform`; rows `195, 196, 197`: `SCHEMA_INVALID / input_contract_mismatch` when Study 1's 3-slot/5-slot two-period candidates were called with Study 2's single-period inputs), alongside row `168` (`gx_query_catalog / SCOPE_DENIED`) and rows `240, 242` (`gx_stage_claim`).
   - Accurate characterization: explicit saved/imported recipe Criterion #6 stays `no_opportunity_task_side`; for automatic workflow candidates, the funnel is **3 platform-surfaced -> 3 inspected -> 6 instantiation attempts -> 6 refused -> 0 instantiated -> autonomous manual workflow rebuild (6/6 jobs SUCCEEDED)**.
   - Supplemental `audit_step11_autonomy_v2_erratum.py` enforces an unbroken causal chain (`recipe/digest -> accepted instantiation -> rebinding -> committed matching ops -> settled job -> cited conclusion`) before reporting `exact_reuse_verified = True`.
   - Catalog pre-call visibility fix: `gx-h/gx_core/p0/catalog_index.py:2182` now attaches `input_coverage` (computed via existing `_input_status`) to `kind="recipe"` detail responses so Leads see `status="needs_mapping"` and exact `missing_required_roles` before calling `gx_instantiate_recipe` (with zero authorization loosening; `v6_recipes.py:1401` remains unchanged and its omission of same-turn `python_transform.scope_refs` is logged as a future design topic).

2. **Platform Surfacing vs Autonomous Inspection & Scoped Leakage Statement (Codex R01 §1 + Claude R01 §5):**
   - Study 2's 3 `prior-workflow-candidate-derive-record-coverage-*` entries were **platform-surfaced** in `p0_roots.brief#capability_summary.compatible_recipes` (not discovered without brief surfacing). The Lead autonomously inspected all 3, attempted instantiation, and rebuilt the workflow manually after refusal.
   - The `hit_count = 0` leakage scan covers the **7 pre-frozen Study 1 content tokens** (four Study 1 filenames + `15054`, `14940`, `29574614`) plus Study 1 artifact refs. Benign `source_run_id` lineage metadata (`gxr_01ma3v9yvg279gadt3`) on workflow candidate / archived charter entries is present by design and carries zero Study 1 conclusions, numeric answers, or data artifacts.

3. **Criterion #5 Structural Exclusion by Frozen Trigger Rule (Claude R01 §4):**
   - Overall Phase 2 frozen scores: **3 directly observed** (`#2`, `#3`, `#4`), **1 explicitly deferred with stated condition** (`#1 observed_deferred_with_stated_condition`), and **2 `no_opportunity_task_side`** (`#5`, `#6`).
   - `#5` (`unaffected_work_preservation`) was structurally unreachable under the frozen R03 trigger rule ("release Batch 2 immediately after the first pre-close decision following Batch 1 receipts"): Decision 1 (`eid=85`) launched only two `derive-record-coverage@2` calibration specs before Batch 2 arrived (`eid=111, 114`), leaving zero completed Y-only cohort nodes. The frozen trigger and score remain unchanged for Step 11; future studies should trigger Batch 2 only after `>= 1` unaffected cohort-scoped node reaches `SUCCEEDED`.

4. **Data Dictionary Storage-Type Erratum for `publication.pubmed_id` (Codex R01 §3):**
   - `extract_step11_sabio_datasets.py:194,287` described `publication.pubmed_id` as `(integer or null)` in the markdown data dictionaries, whereas raw SABIO-RK stores non-null `publication.pubmed_id` values as **JSON strings** (`552` strings and `25` nulls across X/Y/Z; the raw JSON arrays themselves preserved the exact verbatim string/null types). Frozen files and DBs remain immutable; future data dictionaries must distinguish JSON storage type (`string or null`) from numeric PMID identifier semantics.

---

## R02/R03 Addendum (v2.2 Supplemental Audit — Codex R02/R03 + Claude R02)

- **Strict per-recipe DAG-homomorphism attribution (`gx.step11.autonomy_supplemental_audit/2.2`)**:
  - `audit_step11_autonomy_v2_erratum.py` rejects `preview_only=True` proposals, performs backtracking DAG-homomorphism matching where proposal-side local node IDs resolve **strictly via `proposal_to_actual`** (the persisted `v6_nodes.node_id` matched by each upstream proposal step, never reusing `receipt.aliases` across mismatched branches) while committed-side ops resolve via `receipt.aliases`, requires a **unique** full-graph match (flagging ambiguity as `ambiguous_step_match`), verifies exact `capability`, `parameters`, normalized `inputs`, `depends_on`, `input_ports`, and `SUCCEEDED`/`REUSED` status, restricts final citation checks strictly to `close_run` decisions or `v6.claim.adopted` claims, and isolates `explicit_exact_reuse_verified` from `candidate_exact_reuse_verified` with zero cross-crediting.
  - `tool_attempt_population` explicitly records `"source_filter": "GX"` noting that GX-layer tool attempts are counted (`114` Study 1 / `51` Study 2) while MODEL-layer stream events are tracked separately and never summed.
- **Exact Evidence-Boundary Summary**: Across the 6 blueprint criteria on the frozen Phase 2 runs: **3 directly observed** (`#2`, `#3`, `#4`), **1 explicitly deferred with stated condition** (`#1 observed_deferred_with_stated_condition`), and **2 `no_opportunity_task_side`** (`#5` excluded by frozen trigger rule; `#6` zero explicit saved/imported recipes, while Study 2's 3 platform-surfaced automatic candidates were inspected 3/3, attempted 6 times, refused 6/6, and followed by autonomous manual rebuild with 6/6 settled jobs).

