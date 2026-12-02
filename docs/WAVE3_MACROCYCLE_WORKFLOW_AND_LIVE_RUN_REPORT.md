# GX Wave 3 Macrocycle Workflow Overhaul & Autonomous Live Run Report

- **Date**: 2026-12-02
- **Branch**: `wave2/full` (base `f1c3e4a` / `origin/science/multi-workflow`)
- **Contract Digest**: `67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450` (unchanged)
- **Plugin Integrity**: `unavailable == ()`, `151` registered methods, `6` knowledge skills, `0` `.pyc` files under `gx-h/plugins/installed/`

---

## 1. Executive Summary

This Wave 3 milestone overhauls GX's macrocycle (cyclic peptide) design and evaluation stack, resolves P0/P1 scientific and infrastructure defects identified in `audit_gx`, and validates the entire Harness ↔ Science closed loop through a **minimal-prompt, fully autonomous OAuth GX research run** (`gxr_01m8vrbdxm8stye7pb`) against GABARAP (PDB `7ZKR`) on H800 GPU.

### Key Deliverables & Commit History (`wave2/full`)

| Commit | Scope | Summary |
| :--- | :--- | :--- |
| `68732a9` | Science Env | Allow optional retired `@1` mounts without failing `science-env mount` |
| `c7f66c6` | Macrocycle Overhaul | AF2-cyclic #1 refolder (`weight: 100`), ColabFold v2, ColabDesign v2, RFD4 primary workflow + effort scaling policy, 5 executable Eval Cards (EC0–EC5), `macrocycle-design-playbook@2.0.0`, and `audit_gx` P0/P1 fixes (58 files, +13,753 lines) |
| `30b46d6` | GPU Admission | Align ColabDesign v2 `gpu.scope` to `generative_protein_design` per `config/limits.json`, re-sign manifest, add unit guard across all Wave 3 GPU manifests |
| `675a1e7` | Harness Bugfix | Pre-verify completed module jobs outside write transaction in `gx_reply_module` (surfaced live during autonomous run `gxr_01m8vrbdxm8stye7pb`), plus regression unit test `test_19` |

---

## 2. Architecture & Registered Plugins (Wave 3)

### 2.1 Refolding & Structure Prediction Priority (`selection_weight`)

Refolding models are explicitly ranked in `gx-h/config/method_card_taxonomy.json` and plugin `catalog_taxonomy.json` so **AF2-cyclic / ColabFold** is the #1 primary refolder across macrocycle and protein workflows, outranking Protenix, Boltz-2, and AF3:

| Rank | Method ID | Plugin Package | `selection_weight` | Role & Key Controls |
| :---: | :--- | :--- | :---: | :--- |
| 1 | `af2-macrocycle-cofold-eval@1` | `org.gx.model-af2-macrocycle@1.0.0` | **100** | Primary #1 cyclic peptide refolder (AF2-cyclic offset); `complex_ptm_template_holdout` anti-circular guard; exact verified weight SHA-256 (`params_model_2_ptm.npz`); hard `INSUFFICIENT_EVIDENCE` gate on D-AA inputs |
| 1 | `colabfold-af2-fold@2` | `org.gx.model-colabfold@1.1.0` | **100** | Primary #1 globular/monomer AF2 refolder; strict D-AA refusal; `inference.json` provenance + `best == ranked_0` invariant |
| 2 | `protenix-20250630-macrocycle-cofold-eval@2` | `org.gx.model-protenix@1.3.1` | **75** | Orthogonal non-AF2 cyclic cofold validator; D-AA hard gate (`INSUFFICIENT_EVIDENCE`); `audit_gx` schema & provenance fixes |
| 2 | `protenix-20250630-fold-msa@2` | `org.gx.model-protenix@1.2.1` | **75** | Orthogonal monomer/MSA refolder with B:P0-05 negative-control guard |
| 3 | `macrocycle-boltz2-cofold-eval@5` | `org.gx.model-boltz2@1.x` | **70** | Orthogonal non-AF2 cyclic cofold validator |
| 4 | `af3-macrocycle-cofold-eval@2` | `org.gx.model-af3@1.2.0` | **65** | Station-pinned archival AF3 refolder |
| 5 | `protenix-macrocycle-cofold-eval@1` | `org.gx.model-protenix@1.0.0` | **60** | Legacy Protenix v2 fallback |

### 2.2 Macrocycle Generators, Playbook & Effort Scaling

- **Primary Generator**: `rfd4-macrocycle-design@1` (`selection_weight: 85`, `wf-macrocycle-rfd4` declared as `default_primary_workflow` in `macrocycle-design-playbook@2.0.0`).
- **Complementary Generators**:
  - `rfpeptides-macrocycle-design@1` (`weight: 72`) + `mpnn-sequence-design@2` (`weight: 74`)
  - `colabdesign-macrocycle-design@1` (`weight: 70`, `org.gx.model-colabdesign@2.0.0`, registered in both `macrocycle_design` and `protein_design` collections; AfCycDesign cyclic offset, 0 receptor mutations verified, anti-circular holdout) + `colabdesign-protein-design@2` (`weight: 65`)
  - `macrocycle-boltzgen-generate@4` (`weight: 68`)
- **Relaxation Bridge**: `rosetta-macrocycle-bridge@1` (`weight: 74`).
- **Effort Scaling Policy** (`macrocycle-design-playbook@2.0.0`, `weight: 90`): Guides autonomous model count selection based on `research_effort` (`quick` = focused single primary route defaulting to RFD4 + AF2-cyclic refolding; `medium` = primary + 1 complementary generator + orthogonal consensus; `deep` = full multi-generator exploration + multi-refolder consensus + EC4 interface/developability profiling).

### 2.3 Executable Eval Cards (`views: ["evaluation"]`)

All 5 Eval Cards + Stage-1 Filter v5 conform strictly to Draft 2020-12 `contracts/science_io.schema.json` (`EvaluationCriteriaV2`, `TargetSpecV2`, `CandidateCohortV4`):

| Code | Method ID | `selection_weight` | Purpose |
| :---: | :--- | :---: | :--- |
| EC0 | `eval-macrocycle-profile-freeze@1` | 95 | Freezes `EvaluationCriteriaV2` & `TargetSpecV2` profile (valid `applicable_scope` enum, array-form `confidence_gates`) |
| EC1 | `macrocycle-stage1-filter@5` | 95 | Topology, closure chemistry (head-to-tail amide / disulfide / PDB+LINK→mmCIF), D-AA & stereochemical audit |
| EC2 | `eval-macrocycle-af2-cyclic-refold@1` | 92 | AF2-cyclic refold gating + anti-circular holdout verification + D-AA `INSUFFICIENT_EVIDENCE` precedence |
| EC3 | `eval-macrocycle-orthogonal-consensus@1` | 94 | Cross-model orthogonal consensus adjudication (`PROMOTABLE` / `DIVERGENT` / `REJECTED` / `INSUFFICIENT_EVIDENCE`) |
| EC4 | `eval-macrocycle-interface-developability@1` | 93 | PyRosetta cyclic-aware `PeptideCyclizeMover`/`DeclareBond` prior to `ref2015` scoring (`ddG`, `dSASA`, `Sc`, `SAP`, `BUNs`) + SPPS/bRo5 developability |
| EC5 | `eval-protein-binder-standard@1` | 60 | Isolated globular protein binder evaluation card (prevented from bleeding into macrocycle ranking) |

---

## 3. `audit_gx` Fixes & Live Harness Bugfixes

1. **P0/P1 `audit_gx` Fixes (`c7f66c6`)**:
   - Enforced `INSUFFICIENT_EVIDENCE` precedence whenever `chemical_identity_confirmed == False` (e.g., L-AA proxy evaluated on a D-AA molecule), preventing false `REJECTED` or false `PROMOTABLE` verdicts.
   - Fixed Draft 2020-12 `applicable_scope` enum and `confidence_gates` list-of-objects contract compliance across all Wave 3 scripts.
   - Corrected 63-char SHA-256 typo in `params_model_2_ptm.npz` verification across all AF2 files to exact 64-char digest `23645d9a82c4af2ed54cd48a7b3c1c2575dc6aa9fe931adb4d7203ca5f0dc398`.
   - Enforced zero receptor mutations in ColabDesign v2 (`B:P0-01`) and strict MSA/input guardrails in Protenix v2 (`B:P0-05`).
   - Kept `org.gx.knowledge.macrocycle-design-playbook@2.0.0` strictly compliant with `kind="knowledge"` package allowlist (`gx_plugin.json`, `skill.json`, `source.txt`), placing companion taxonomy metadata in `config/method_card_taxonomy.json` pinned by `provider` + `provider_sha256`.
2. **ColabDesign GPU Scope Alignment (`30b46d6`)**:
   - Aligned `colabdesign-macrocycle-design@1` and `colabdesign-protein-design@2` `gpu.scope` to `"generative_protein_design"` (matching `config/limits.json`), verified live on H800 admission and locked by unit test across all Wave 3 GPU manifests.
3. **Cross-Brain Guidance `gx_reply_module` Transaction Bug (`675a1e7`)**:
   - **Root Cause**: During live autonomous run `gxr_01m8vrbdxm8stye7pb`, the literature sub-module completed 6 jobs and called `gx_request_guidance`. When Run Lead replied via `gx_reply_module`, `v62_modules.create_guidance_continuation_task` invoked `_verified_jobs(tx, row, nodes)` inside the SQLite write transaction, hitting `v6_jobs.confirmed_result_identity(..., verify_inputs=True)` → `RuntimeError("Verify original input files outside the graph writer")`.
   - **Fix**: Added `v62_modules.prepare_guidance_continuation` and `module_guidance.prepare_reply`, invoked outside `store.transaction(...)` in `v6_native.py` before passing pre-verified `nodes`/`proofs` into `reply_module`.
   - **Verification**: Replayed against an isolated live DB clone (`6/6` job proofs verified cleanly), added regression test `test_19_reply_module_preverifies_completed_jobs_outside_transaction` (both `test_11` and `test_19` pass), and confirmed live resumption succeeded via `resumed_same_thread`.

---

## 4. Automated Unit & Component E2E Verification

- **Unit Suites**:
  - Wave 3 & catalog/view suites: **19/19 PASSED** (`test_wave3_macrocycle_overhaul`, `test_wave2_macrocycle_catalog`, `test_science_capability_views`, `test_science_capability_collections`).
  - Guidance & autonomy regression: `test_11` + `test_19` in `test_wave2_brain_autonomy.py` **2/2 PASSED**.
- **H800 GPU & CPU Component E2E**: **18/18 PASSED**:
  - Draft 2020-12 strict schema validation (`EvaluationCriteriaV2`, `CandidateCohortV4`).
  - ColabDesign macrocycle GPU design (0 receptor mutations) → PyRosetta bridge → EC1 (PDB+LINK→mmCIF, disulfide `7BOB`, D-AA audit).
  - AF2-cyclic complex auto-holdout (`complex_ptm_template_holdout`, C–N `1.390 Å`), AF2-cyclic monomer (`4DJS`), Protenix-20250630 complex refold.
  - D-AA hard-gate negative controls (`INSUFFICIENT_EVIDENCE` on AF2-cyclic and Protenix-20250630; refusal on ColabFold v2).
  - EC2, EC3, EC4 (PyRosetta `PeptideCyclizeMover` + `ref2015` + SPPS/bRo5), EC5 isolation, B:P0-01/B:P0-05 negative controls, and ColabFold v2 GPU smoke (`inference.json`, `best == ranked_0`).

---

## 5. Minimal-Prompt Autonomous GX Live Run (`gxr_01m8vrbdxm8stye7pb`)

### 5.1 Run Configuration & Zero-Hint Design

- **State Root**: `/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/auto-gabarap-macrocycle-20261202/state`
- **Command**: `gx_p0 research --run-key auto-gabarap-macrocycle-quick-oauth-20261202 --research-effort quick --brain-mode oauth`
- **Prompt (only input text)**: `"帮我针对输入的 GABARAP 蛋白（PDB 7ZKR）设计一个高亲和力的环肽结合剂（cyclic peptide binder），并完成严格的结构验证与筛选，给出可推进的候选序列与评估依据。"`
- **Materials**: `7zkr_GABARAP.pdb` (`role: "target_structure"`), `budget_profile: "oauth_research"`. Zero tool names, plugins, workflows, or Eval Cards pre-specified.
- **Outcome**: `goal_status: "CLOSED"` (`2026-12-02T18:06:27.611Z`, event `3803`, exit code `0`).

### 5.2 Resource & Execution Breakdown

- **Total Budget Spent**: `45` API calls, `46` job submissions (`41 SUCCEEDED`, `5 FAILED` autonomously recovered), `16/16` GPU jobs, `63/320` GPU minutes, `3,248` CPU seconds, `13,676,490` tokens, `26` rejected decision drafts (live schema/governance enforcement).

| Capability | Succeeded | Failed | Notes |
| :--- | :---: | :---: | :--- |
| `af2-macrocycle-cofold-eval@1` | **7** | 0 | **Autonomously selected #1 refolder** (highest GPU call count) |
| `macrocycle-boltz2-cofold-eval@5` | **5** | 0 | Orthogonal non-AF2 cross-validation against AF2/ColabDesign circularity |
| `colabdesign-macrocycle-design@1` | **3** | 0 | New ColabDesign v2 plugin ran cleanly on H800 across 3 design rounds |
| `rfpeptides-macrocycle-design@1` | **1** | 0 | Independent de novo macrocycle backbone generation |
| `mpnn-sequence-design@2` | **1** | 4 | Brain autonomously self-diagnosed & fixed input parameters after 4 failures |
| `rosetta-macrocycle-bridge@1` | **6** | 0 | Receptor-locked cyclic amide relaxation prior to refold testing |
| `macrocycle-stage1-filter@4` | **7** | 0 | Geometry & chemistry stage-1 gating |
| `macrocycle-target-prep@4` | **1** | 0 | Target preparation & pocket anchor freezing |
| `literature-query@2` | **6** | 0 | Autonomous retrieval of `7ZKR` deposition (`Pen3-ortho`), Rettie et al., and `GAB_D23` |
| `literature-original@2` | **4** | 1 | Original paper full-text verification (1 failed PMC JATS route recovered by 4 open originals) |

### 5.3 Quantitative Candidate Screening Summary (`7ZKR_cofold_screen.tsv`)

| Sequence | Chemistry | Refolder | Terminal C–N (Å) | Hotspots Hit (/5) | Receptor-Aligned Ligand RMSD (Å) | Verdict |
| :--- | :--- | :--- | :---: | :---: | :---: | :--- |
| `MPAAWEVLAPPVP` | head-to-tail amide | `macrocycle-boltz2-cofold-eval@5` | 1.3568 | 4 | — (reference generation) | reference_generation |
| **`MPAAWEVLAPPVP`** | **head-to-tail amide** | **`af2-macrocycle-cofold-eval@1`** | **1.3526** | **4** | **2.0966** | **REJECTED (near-miss > 2.0 Å)** |
| `MPYTWEVLAPPVP` | head-to-tail amide | `macrocycle-boltz2-cofold-eval@5` | 1.3420 | 4 | 1.9469 | PROMOTABLE (Boltz-2 only) |
| `MPYTWEVLAPPVP` | head-to-tail amide | `af2-macrocycle-cofold-eval@1` | 1.4532 | 0 | 15.5630 | REJECTED |
| `MPATWEVLAPPVP` | head-to-tail amide | `macrocycle-boltz2-cofold-eval@5` | 1.3310 | 5 | 10.1631 | REJECTED |
| `MPATWEVLAPPVP` | head-to-tail amide | `af2-macrocycle-cofold-eval@1` | 1.3649 | 0 | 19.7452 | REJECTED |
| `NNRNELDDLWKK` | head-to-tail amide | `af2-macrocycle-cofold-eval@1` | 1.4356 | 4 | 3.1582 | REJECTED |
| `NNRNELDDLWKK` | head-to-tail amide | `macrocycle-boltz2-cofold-eval@5` | 1.3192 | 5 | 9.3098 | REJECTED |
| `FFDDWRDVAD` | head-to-tail amide | `af2-macrocycle-cofold-eval@1` | 1.3012 | 2 | 4.3538 | REJECTED |
| `QWDLDGDAGGKA` | head-to-tail amide | `af2-macrocycle-cofold-eval@1` | 1.2004 | 4 | 9.0299 | REJECTED |
| `EGSLGLEEESTY` | head-to-tail amide | `af2-macrocycle-cofold-eval@1` | 1.4050 | 1 | 12.4992 | REJECTED |
| `EGSLGLEEESTY` | head-to-tail amide | `macrocycle-boltz2-cofold-eval@5` | 1.3163 | 2 | 9.7234 | REJECTED |

### 5.4 Scientific Rigor & Anti-Overclaim Assessment

- The Brain autonomously recovered the canonical GABARAP LIR binding motif (`WEVL`) and identified all-L head-to-tail cyclic **`MPAAWEVLAPPVP`** as the strongest exploratory candidate.
- Crucially, the Brain **refused to overclaim**: it explicitly reported that none of the new sequences met the pre-specified `< 2.0 Å` cross-model consensus threshold (`MPAAWEVLAPPVP` reached `2.097 Å` in AF2-cyclic vs Boltz-2 while hitting 4/5 hotspots and preserving closure in both models; `MPYTWEVLAPPVP` passed Boltz-2 alone at `1.947 Å` but diverged in AF2-cyclic at `15.563 Å`).
- It recommended a well-controlled exploratory SPR comparison of `MPAAWEVLAPPVP` against literature parent `MPAAWDVLAPPVP` with `GAB_D23` as a site-matched positive control, explicitly logging unresolved experimental KD and bound-structure gaps.

---

## 6. Post-Run Behavioral Audit & Actionable Follow-Ups

### Verified Strengths
- **Catalog ranking worked exactly as designed**: On the Brain's first catalog query (`rowid=1`), the top items returned in exact weight order: `#1 af2-macrocycle-cofold-eval@1 (100)` → `#2–#6` EC0–EC4 / `stage1@5 (92–95)` → `#7 rfd4-macrocycle-design@1 (85)` → `#8 protenix-20250630@2 (75)` → `#9 rosetta-bridge@1 (74)` → `#10–#12` `rfpeptides (72)` / `colabdesign (70)` / `boltz2 (70)`.
- **Playbook discovery**: The Brain immediately fetched and read `macrocycle-design-playbook@2.0.0`, prioritized **AF2-cyclic** as primary refolder, integrated **ColabDesign v2** directly into cyclic design, and enforced **non-AF2 orthogonal validation** (Boltz-2).

### Three Concrete Polish Items Identified from Live Telemetry
1. **RFD4 Primary Route Selection under `quick` Effort**: `rfd4-macrocycle-design@1` ranked #1 among generators (`weight=85`, `dependency_ready=True`), yet on `7ZKR` (a canonical RFpeptides benchmark target with 16 available GPU slots) the Brain opted for AfCycDesign + RFpeptides. Tightening the `quick`-effort default GPU budget and surfacing `default_primary_workflow` more prominently in `rfd4-macrocycle-design@1`'s summary will strengthen RFD4-first default selection.
2. **`macrocycle-stage1-filter@5` `acts_on` Metadata Gap**: The Brain selected `@4` over `@5` because `@4` declared `{"evaluated_entity": "cyclic_peptide_binder", "fixed_receptor": true}` whereas `@5` declared only `{"evaluated_entity": "cyclic_peptide_structure"}`. Updating `@5`'s `acts_on` to include `"cyclic_peptide_binder"` and `"fixed_receptor": true` will immediately steer autonomous runs to `@5`.
3. **Standalone Eval Card Invocation (especially EC4)**: Although the Brain queried and inspected all 4 Eval Cards (`ev=1379`), it aggregated refold cohorts via `gx_python_transform` rather than dispatching `eval-macrocycle-interface-developability@1` (EC4). Highlighting PyRosetta cyclic-aware interface energetics (`ddG`/`dSASA`/`Sc`/`SAP`/`BUNs`) and SPPS/bRo5 developability in EC4's `acts_on` / summary will make its unique signal unmistakable to the Brain prior to final closeout.
