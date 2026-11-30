# GX-H Repair v2.1 小範圍封口實施與雙分支最終簽收報告

**日期**：2026-11-30  
**倉庫**：`AshHuHK/gx-h-v2`  
**實施範圍**：`science/multi-workflow`（完整版）與 `integration/science-assets`（精簡部署版）雙分支封口（**嚴禁且未觸碰 `main@2314eed`**；未接入新模型）

---

## 1. 總覽與版本錨點

本輪 Repair v2.1 封口徹底消除生產判定與獨立審計的規則分裂、補齊同一分子多次評估的獨立血統與跨階段 `_struct_conn` 防洗白拓撲溯源、收緊逐角色准入與顯式治理採納門禁、隔離 `PARTIAL` 拒收升級原文、並以站點發版強制門禁（`--station-release-gate`）和可搬遷封存包（Portable Replay Bundle）離線重放完成雙分支簽收。

### 1.1 雙分支提交錨點（程式碼提交 vs 純文件提交）

| 分支 | 起始基線 SHA | 同步既有酵素能力提交 | 最終程式碼 Commit SHA（全量門禁執行點） | 純文件封口 Commit | `main` 狀態 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `science/multi-workflow`（完整版） | `ef25f47d25905afa867dfa74b562f9e82940c710` (`ef25f47`) | 基線已含（`1dac3ee`、`6d92746`） | **`0e69389695361e65bfecbc4f0100a507837daafc`** (`0e69389`) | 緊接 `0e69389` 之純 `docs/` 提交 | `2314eed`（未觸碰） |
| `integration/science-assets`（精簡版） | `3fbec18e4b297bf32d3c2f64cbe798f803a0be46` (`3fbec18`) | 同步酵素提交 `bcf3f5c`、`7090ffc`（對應 `1dac3ee`、`6d92746`） | **`b3dd56a2a515b46aad2682be6a1d4c7616f4c0cb`** (`b3dd56a`) | 緊接 `b3dd56a` 之純 `docs/` 提交 | `2314eed`（未觸碰） |

> **註記**：完整版與精簡版之全套 `acceptance/run_suites.sh --station-release-gate` 站點發版回歸均在各自**最終程式碼 Commit**（`0e69389`、`b3dd56a`）上實測通過；其後的最終提交僅新增本報告（`docs/REPAIR_V2_1_CLOSURE_REPORT.md`）與真機封存包純文字摘要清單（`docs/live_mode_a_v21_bundle_manifest.json`，20.6 KB，零二進制檔案），不含任何程式碼或插件改動。

### 1.2 版本不可變性與核心契約雜湊不變量驗證

| 不變量項目 | 驗證命令／準則 | 驗證結果 |
| :--- | :--- | :--- |
| `1.0.0/`（`@1`）與 `1.1.0/`（`@2`）零改動 | `git diff --stat ef25f47..0e69389 -- 'gx-h/plugins/installed/*/1.0.0' 'gx-h/plugins/installed/*/1.1.0'` | **空輸出（0 檔案變更）** |
| 核心契約 `CONTRACT_SHA` 零漂移 | `gx_core.contracts.contract_digest()['__combined__']` | **`67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450`**（位元組完全一致） |
| 全部已安裝插件驗簽（15 大環 + 3 酵素） | `bin/gx-p0 plugin verify <18 packages>` | **`18/18 verified`, `failures: {}`**，插件目錄零 `__pycache__` |
| 目錄預設解析排序 | `catalog_index` 預設排序與 `workflow_packages.json` / `science_site_access.json` | 預設路由切至 `@3` / `1.2.0`（`@3 < @2 < @1`），完整保留 `@1`、`@2` 歷史解析 |

#### 新發布 `1.2.0` / `@3` 插件包雜湊清單（乾淨簽出驗證通過）

| 插件包 | 版本 | 能力／技能 | SHA-256（乾淨目錄） |
| :--- | :--- | :--- | :--- |
| `org.gx.macrocycle-target-prep` | `1.2.0` | `macrocycle-target-prep@3` | `14327b13c7c6d9c6f1f90fd4ebba344d6257244aa9a427ebf903ff68a102ead7` |
| `org.gx.macrocycle-boltzgen` | `1.2.0` | `macrocycle-boltzgen-generate@3` | `5598385eb03585d76dc67aa170b13a928b20cb33fcfabbe940df4bcb044cf19b` |
| `org.gx.macrocycle-stage1-filter` | `1.2.0` | `macrocycle-stage1-filter@3` | `3973dff5146a1618e031af6542053adfb8b9a6fc6f9c0a13f415b56e2e9ecc31` |
| `org.gx.macrocycle-cofold-eval` | `1.2.0` | `macrocycle-boltz2-cofold-eval@3` | `f542a0af1ee7c2c0b0e22bd809dd250522a0b722ec7161735b539a891cc353a5` |
| `org.gx.knowledge.macrocycle-design-playbook` | `1.2.0` | `macrocycle-design-playbook@1.2.0` | `b2fb58856405aa5526874817bdf34b62f0e34b567fa1c692433d04e144f63225` |

---

## 2. 先紅後綠基線捕獲（8 項最小紅燈全數轉綠）

動刀前在 `science/multi-workflow@ef25f47` 基線上捕獲並歸檔全部 8 項最小失敗紅燈（全部 `red_light_confirmed = true`），修復後全部轉綠並納入常態自動化測試：

| 編號 | 修復前基線紅燈現象（`@ef25f47`） | 修復後綠燈驗證用例 |
| :--- | :--- | :--- |
| **RL1** | `geometry=PASS`、`site_contact=PASS`、診斷性 `pose_preservation=FAIL` 在生產端 `PROMOTABLE`，但 Gate 11 硬檢查姿態並誤報 `FAIL` | [`test_repair_v21_gate11_and_bundle.py`](../acceptance/science_plugins/test_repair_v21_gate11_and_bundle.py) (`test_req1_*`) |
| **RL2** | Gate 11 嚴格模式仍可回退至宿主全域目錄搜尋 rollout JSONL（逃逸封存邊界） | [`test_repair_v21_gate11_and_bundle.py`](../acceptance/science_plugins/test_repair_v21_gate11_and_bundle.py) (`test_req2_*`) |
| **RL3** | 同一規範大環分子兩次評估（不同結論）被以單一鍵覆寫，缺乏獨立 `evaluation_records` | [`test_repair_v21_gate11_and_bundle.py`](../acceptance/science_plugins/test_repair_v21_gate11_and_bundle.py) (`test_req5_*`) |
| **RL4** | Stage-1a 無原生 `_struct_conn` 但經 GX 標註後，Stage-1b 誤判為 `raw_model_connectivity=true`（拓撲洗白） | [`test_repair_v21_plugins_v3.py`](../acceptance/science_plugins/test_repair_v21_plugins_v3.py) (`test_03_*`) |
| **RL5** | `boltz2-cofold-eval` 僅採納 `target_spec`、未採納 `evaluation_criteria` 時，`manifest.admit` 仍回傳整體 `status="verified"` | [`test_repair_v21_admission_adoption_partial.py`](../acceptance/science_plugins/test_repair_v21_admission_adoption_partial.py) (`test_boltz2_cofold_eval_v2_and_v3_fail_closed_*`) |
| **RL6** | Lead 於比較性決策的 `evidence_refs` 引用舊版 `target_spec` 時，隱式覆寫分支已採納治理版本（`v2 -> v1`） | [`test_repair_v21_admission_adoption_partial.py`](../acceptance/science_plugins/test_repair_v21_admission_adoption_partial.py) (`test_explicit_adoption_comparison_isolation_*`) |
| **RL7** | 子代理反覆被拒升級至 `PARTIAL` 時，`partial_handoff` 與升級陣列直接外洩原始 `error` 自由文字 | [`test_repair_v21_admission_adoption_partial.py`](../acceptance/science_plugins/test_repair_v21_admission_adoption_partial.py) (`test_partial_rejection_escalation_sanitized_*`) |
| **RL8** | `acceptance/run_suites.sh` 缺少 `--station-release-gate`，站點必跑項跳過時仍回傳 `exit=0` | [`test_repair_v21_station_gate.py`](../acceptance/science_plugins/test_repair_v21_station_gate.py) (`test_run_suites_station_release_gate_*`) |

---

## 3. 四大修復模組實施摘要

### 3.1 修復一：統一凍結判據權威、獨立評估血統與可搬遷封存包（Gate 11）

- **檔案**：[`acceptance/science_plugins/audit_macrocycle_capstone.py`](../acceptance/science_plugins/audit_macrocycle_capstone.py)（AST 驗證純標準庫、零導入 `gx_core`）、[`scripts/export_run_audit_bundle.py`](../scripts/export_run_audit_bundle.py)（純標準庫）。
- **凍結 `EvaluationCriteria` 單一權威**：Gate 11 嚴格從該 Job 准入清單綁定的凍結 `evaluation-criteria.json`（或相容嵌入式 `target-spec.json`）讀取 `required_dimensions` 與閾值，拒絕採信下游自報欄位，移除晉級分支上未經凍結判據要求的額外硬性姿態阻斷；竄改下游 `required_dimensions` 會被審計即時抓出。
- **可搬遷封存包導出與嚴格離線重放**：`export_run_audit_bundle.py` 以 WAL 安全的 `sqlite3.backup()` 打包唯讀 `gx.db`、全部已登記產物原件（含 SHA-256）、及經正則脫敏（清除 API Key / Bearer / JWT / OAuth Token）的池內 rollout JSONL，輸出 `gx.portable_replay_bundle/1` 規格的 `bundle_manifest.json`（支援 `--tar-gz`）。Gate 11 `--strict-bundle`（與 `--strict-local`）徹底關閉任何宿主全域路徑搜尋（`host_global_paths_searched = false`）。
- **產物三桶分類與穿透式交接核驗**：將 Run 產物嚴格分為 `required_matched`、`declared_optional_or_auxiliary` 與 `unregistered_or_unexpected`（必須為 `0`）；對 `p0_report_handoff_facts` 逐行回溯事件／決策／閱讀回執，輸出報告級 `handoff_trace_table`。
- **唯一分子與單次評估解耦**：輸出 `evaluation_records`（以獨立 `evaluation_id` 鍵值化，保留單次評估血統與三欄結論）與 `unique_molecules`（依規範分子鍵彙總，不再發生同分子多次評估互蓋）。

### 3.2 修復二：`1.2.0` / `@3` 不可變升版、防洗白拓撲繼承與化學幾何檢核

- **契約擴展**：[`gx-h/contracts/science_io.schema.json`](../gx-h/contracts/science_io.schema.json) 新增 `gx.candidate_cohort/3`（`CandidateCohortV3`、`evaluation_lineage`、`topology_evidence_v3`、`chemical_geometry_checks`），完整保留 `/1` 與 `/2` 向後相容，且未觸動 `_CONTRACT_FILES`。
- **防洗白跨階段拓撲溯源**：`macrocycle-boltzgen-generate@3` 寫出 GX 標註頭尾連接時使用顯式標記（`covale_gx*`、`GX_DERIVED_CLOSURE_ANNOTATION`）並記錄 `raw_structure_sha256` 與 `annotated_structure_sha256`；`macrocycle-stage1-filter@3` 讀取 `parent_cohort` 繼承上游真實原始模型連接性（`inherited_from_upstream_cohort`），絕不將 GX 補寫的標記洗白成原生模型連接；`macrocycle-boltz2-cofold-eval@3` 為每次評估生成獨立 `evaluation_id` 與完整 `evaluation_lineage`。
- **閉環化學幾何理化健檢**：Stage-1b 與 Stage-2 同步實測並記錄 C 端 `OXT` 缺席檢查、`CA-C-N` / `C-N-CA` / `O-C-N` 鍵角與閉環相鄰 `CA-CA` 距離（`chemical_geometry_checks`），於 `6BEN` 偽閉環與真環對照組全數驗證通過。
- **預設路由與 Playbook 同步**：更新 [`gx-h/config/workflow_packages.json`](../gx-h/config/workflow_packages.json)、[`gx-h/config/science_site_access.json`](../gx-h/config/science_site_access.json) 與 `org.gx.knowledge.macrocycle-design-playbook@1.2.0`。

### 3.3 修復三：逐角色 Fail-Closed 准入、顯式治理採納與 `PARTIAL` 脫敏升級

- **逐角色准入與跨階段血統**：[`gx-h/gx_core/p0/manifest.py`](../gx-h/gx_core/p0/manifest.py) 解析能力宣告之 `required_governed_roles`（`target-prep@3: []` -> `not_applicable`；`boltzgen@3`/`stage1-filter@3: ["target_spec"]`；`boltz2-cofold-eval@3: ["target_spec", "evaluation_criteria"]`），缺失任一必需角色即 Fail-Closed 拒絕（`missing_required_governing_adoption` / `branch_adopted_version_mismatch` / `incomplete_governing_adoption`）；跨階段 `candidate_cohort` / `parent_cohort` 透過去重上游 Job 輸出血統核驗（`verified_upstream_job_output`），無須每階段要求 Lead 重複採納，同時阻擋偽造 cohort。
- **顯式採納分離與衝突拒收**：[`gx-h/gx_core/p0/seat_routing.py`](../gx-h/gx_core/p0/seat_routing.py)、[`v6_decisions.py`](../gx-h/gx_core/p0/v6_decisions.py)、[`v6_graph.py`](../gx-h/gx_core/p0/v6_graph.py)、[`v6_routes.py`](../gx-h/gx_core/p0/v6_routes.py)、[`v62_native.py`](../gx-h/gx_core/p0/v62_native.py) 透過純執行期動態 schema 擴充（零修改 `v6_revision.schema.json`）提供 `decision.adopt_governing_versions`，記錄 `v6.governing_version.adopted`（`adoption_mode: "explicit"`），嚴禁普通比較性 `evidence_refs` 引用覆寫既有已採納版本，並於同一決策同角色雙版本衝突時直接拒收（`conflicting_governing_version_adoption`）。
- **`PARTIAL` 升級脫敏與防捏造守門**：[`gx-h/gx_core/p0/v62_reports.py`](../gx-h/gx_core/p0/v62_reports.py) 從交給 Lead 的 `partial_handoff.rejection_escalation` 與 `subagent_rejection_escalations` 徹底剝離原始 `error` 自由文字，僅傳遞 9 欄位結構化元組（`attempt_no`, `rejection_category`, `field_path`, `rule_code`, `raw_attempt_receipt_ref`, `failure_count`, `max_failures`, `task_status`, `recorded_at`），原始錯誤詳情僅留存 SQLite；[`gx-h/gx_core/p0/v621_metrics.py`](../gx-h/gx_core/p0/v621_metrics.py) 保留 20 種標準胺基酸三字母縮寫，顯式阻擋未宣告的 `IC50`/`EC50`/`LD50`/`GI50`/`KI50`/`AC50`/`CC50`/`KD`（含帶值與連字號／底線變體），並校驗結構上下文定位器。

### 3.4 修復四：站點發版門禁、小型合成重放夾具與歷史冷重開

- **站點門禁清單與總腳本**：新增 [`acceptance/station_release_gate.json`](../acceptance/station_release_gate.json) 與 [`acceptance/run_suites.sh`](../acceptance/run_suites.sh) `--station-release-gate` 模式（支援單行與雙行 docstring unittest 識別碼解析，任一站點必跑項發生 `skipped` / `env_unexecuted` / 未執行 / 失敗即返回非零退出碼），明確宣告完整版（47 項）與精簡版（46 項，僅顯式排除 1 項未打包 `p01_inventory` 範例測例 `test_the_exempt_observer_really_only_observes`）邊界。
- **倉庫輕量合成封存夾具**：入庫小型純合成重放封存夾具 [`acceptance/science_plugins/fixtures/portable_replay_bundle_v21/`](../acceptance/science_plugins/fixtures/portable_replay_bundle_v21/)（約 310 KB，含 `gx.db`、合成產物與脫敏 rollout），供無 GPU 的離線 CI 持續驗證 Gate 11 `--strict-bundle`；大型實跑封存壓縮包（6.58 MB）僅置於站點歸檔路徑，倉庫僅入庫 20.6 KB 純文字清單 [`docs/live_mode_a_v21_bundle_manifest.json`](./live_mode_a_v21_bundle_manifest.json)。

---

## 4. 真機 Mode A `@3` 固定預算實跑與隔離封存包重放簽收

在最終程式碼 Commit `0e69389` 上使用真實雙池（Kimi `k3.1-pro max` + OAuth `gpt-6.2-astra max`）與真實 GPU 環境（`gx-boltzgen HEALTHY`、`boltz2_latest HEALTHY`，`6EQE.cif` + `A0A0K8P6T7.txt`，PI 指定遠端熱點 `A:285-290`，禁止催化三聯體 `A:160, 206, 237`，淨距 ≥ 4.0 Å，`require_site_contact=true`、`require_pose_preservation=false`）完整跑完一次單通四階段 `@3` 研究並自然結案為 `CLOSED`：

### 4.1 運行總覽與雙池路由

| 指標 | 實測值 |
| :--- | :--- |
| Run ID / 最終狀態 | `gxr_01m8nk4t55ep5yvb1m` / **`CLOSED`**（自然結案，Decision 663 / Event 665） |
| 雙池席位（Mode A） | `run` (`kimi / k3.1-pro max`)；`structure_qc_review` (`oauth / gpt-6.2-astra max`)；`molecular_design` (`kimi / k3.1-pro max`)；`evidence_audit` (`oauth / gpt-6.2-astra max`) |
| 計算任務總計 | **7/7 `SUCCEEDED (exit_code=0)`**（`target-prep@3` x1、`boltzgen-generate@3` GPU x1、`stage1-filter@3` x4、`boltz2-cofold-eval@3` GPU x1） |
| 顯式治理版本採納 | Event 222（`decision.adopt_governing_versions`, `branch="run"`）：`target_spec` = `gxa_01m8nkk3dshym22crx`、`evaluation_criteria` = `gxa_01m8nkk3dw0e7dywyd` |
| 准入 `branch_version_verification` | 7/7 全部通過：`target-prep@3` (`NOT_APPLICABLE`)、`boltzgen@3` (`VERIFIED`: `target_spec`)、`stage1-filter@3` x4 (`VERIFIED`: `target_spec` + `parent_cohort` `verified_upstream_job_output`)、`boltz2-cofold-eval@3` (`VERIFIED`: `target_spec` + `evaluation_criteria` + `parent_cohort` `verified_upstream_job_output`) |
| 真機 `PARTIAL` 脫敏升級實證 | `molecular_design` 觸發連續裸數字格式拒收（Event 412, `v62.subagent.rejection_escalated`），原始錯誤僅留存 SQLite，轉交上層 brief 零外洩裸數字錯誤原文，Lead 妥善處置後接續 OAuth `evidence_audit` (`COMPLETE`) |

### 4.2 科學判定與「誠實科學陰性 + 嚴格審計通過」實證

- **生成與 Stage-1 篩選（4 個唯一 12-aa 頭尾環肽）**：`boltzgen-000` (`TGIPALPGFKAM`, `head_tail:ALPGFKAMTGIP`)、`boltzgen-001` (`RTAPRGGPVVRG`)、`boltzgen-002` (`APGETALPGFRT`)、`boltzgen-003` (`RGADAEGRATAG`) 均具 BoltzGen 原生 `_struct_conn` (`covale1`)，4/4 通過 `stage1-filter@3`（含 `inherited_from_upstream_cohort=true` 與全部 5 項閉環化學幾何檢核）。
- **Stage-2 正交 Boltz-2 複合物共折疊（`gxj_01m8nmeptjtnt0j76y`, `eval-9ebcc94275401e8ac907a8e7`）**：
  - 對象：`boltzgen-000`（`head_tail:ALPGFKAMTGIP`，`evaluation_id` 與 Stage-1 `eval-d8b1b9c577686d0dce47fd1d` 獨立分欄）。
  - 閉環與理化幾何：`post_refold_closure_bond = 1.3242 Å`、`oxt_absent_at_c_terminus = true`、`CA-C-N = 118.76°`、`C-N-CA = 122.20°`、`O-C-N = 122.12°`、`CA-CA = 3.815 Å`、`intra_ring_clash_count = 0`。
  - 拓撲防洗白：Boltz-2 原生未輸出 `_struct_conn`（`raw_model_connectivity.present = false`），GX 附加 `covale_gx1`（`GX_DERIVED_CLOSURE_ANNOTATION`, `counts_as_independent_evidence = false`），`raw_structure_sha256` 與 `annotated_structure_sha256` 分離存證。
  - 三欄判定（凍結必需維度 `["geometry", "site_contact"]`）：
    - `site_contact_verdict`: **`PASS`**（遠端熱點 `6/6` 映射可評、`1` 命中，`delta_sasa = 1420.29 Å²`，`iptm = 0.8331`）
    - `pose_preservation_verdict`: **`FAIL`**（`pose_rmsd = 28.44 Å`，**僅診斷、不阻斷**）
    - `geometry_verdict`: **`FAIL`**（複合物共折疊後與受保護催化三聯體最小重原子距離降至 **`2.5811 Å < 4.0 Å`**，違反 2/3 保護殘基）
    - `overall_verdict`: **`REJECTED`**（明確歸因於必需的催化位點淨距違規；報告誠實宣告此為科學陰性且未做濕實驗親和力／活性主張）。

### 4.3 可搬遷封存包導出與獨立隔離 `--strict-bundle` 審計結果

- **封存包導出**：`export_run_audit_bundle.py` 打包為自包含歸檔（`6,578,219 bytes`，含唯讀 `gx.db` SHA-256 `ad63dc9e...`、78 個已登記產物與 13 個池內 rollout JSONL），導出過程自動脫敏命中 **2 處**敏感憑證模式，對解壓後全部文字檔二次掃描確認 **`SECRET_LEAK_HITS = 0`**；純文字摘要清單已入庫於 [`docs/live_mode_a_v21_bundle_manifest.json`](./live_mode_a_v21_bundle_manifest.json)。
- **隔離目錄離線重放審計（`audit_macrocycle_capstone.py --strict-bundle --require-complete --require-v2 --expected-mode mode-a`）**：
  - **`passed = true`**、**`strict_v2_verdict = "PASS"`**、**`errors = []`**、exit code `0`；
  - **`strict_bundle_isolation`**：`enforced = true`、**`host_global_paths_searched = false`**、`bundle_manifest_present = true`；
  - **三桶產物分類**：`required_matched = 61`、`declared_optional_or_auxiliary = 17`、**`unregistered_or_unexpected = 0`**，78/78 產物磁碟 SHA-256 校驗零失配；
  - **單 Run 對帳總帳**：`obligations = 14/14`、`artifacts = 61/61`、`turns = 15/15`（`missing = 0`, `mismatched = 0`, `unexpected = 0`, `duplicate = 0`）；
  - **穿透式交接核驗**：`p0_report_handoff_facts` **30/30 驗證通過**（9 次狀態躍遷），3 份模組報告之 `handoff_trace_table` 全部 `receipt_verified = true` 且 `disposition = "ACTION_MATERIALIZED"`；
  - **解耦血統統計**：`evaluation_records = 5`（4 Stage-1 + 1 Stage-2）、`unique_molecules = 4`（`promotable = 0`, `rejected = 1`, `unselected = 3`, `unexecuted = 0`）。

---

## 5. 歷史存檔冷重開回歸（零新增 Job、零新增 Turn）

以新程式碼冷重開 3 筆跨基線歷史封存 Run（含 `ef25f47` Repair v2 實跑與 2 筆 `67df8b6` 歷史實跑），全部 100% 保持原狀：

| 歷史存檔 | Run ID | 重開退出碼 | Jobs（前 -> 後） | Turns（前 -> 後） | 終態 | 結果 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `ef25f47-mode-a-v2` | `gxr_01m8mwgv4qh1am1h26` | `0` | `4 -> 4` (`+0`) | `28 -> 28` (`+0`) | `CLOSED` | **PASS** |
| `audit-2A-kimi-historical` (`67df8b6`) | `gxr_01m8k6ebrbd172kcge` | `0` | `8 -> 8` (`+0`) | `53 -> 53` (`+0`) | `CLOSED` | **PASS** |
| `audit-2B-mode-a-historical` (`67df8b6`) | `gxr_01m8m0v9ra5j1d9tef` | `0` | `15 -> 15` (`+0`) | `38 -> 38` (`+0`) | `CLOSED` | **PASS** |

---

## 6. 雙分支最終程式碼 Commit 全套站點門禁回歸結果

環境變數：`GX_ASH_PROJ_ROOT=/inspire/ssd/tenant_predefaa-9a1b-4522-bb10-8850f313be13/global_public/ash_proj`  
命令：`bash acceptance/run_suites.sh --station-release-gate <out_dir>`

### 6.1 完整版（`science/multi-workflow` @ `0e69389695361e65bfecbc4f0100a507837daafc`）

| 子套件 | Runner | 狀態 | Exit | Ran | Passed | Failed | Errors | Skipped | Env Unexec | Blocks | 耗時 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `historical` | `acceptance/harness_final/regressions.py` | PASS | 0 | 69 | 68 | 0 | 0 | 1 | 0 | 1 | 149s |
| `harness` | `acceptance/harness_refactor/integration/regressions.py` | PASS | 0 | 92 | 92 | 0 | 0 | 0 | 0 | 1 | 117s |
| `engineering` | `acceptance/harness_integrity/deploy/regressions.py` | PASS | 0 | 114 | 112 | 0 | 0 | 2 | 0 | 1 | 381s |
| `science_plugins` | `acceptance/science_plugins/regressions.py` | **PASS** | 0 | **100** | **100** | 0 | 0 | **0** | **0** | **18** | 271s |
| `dual_pool` | `gx-h/tests/test_dual_pool_mode_a.py` | PASS | 0 | 11 | 11 | 0 | 0 | 0 | 0 | 1 | 1s |
| **總計** | `STATION_RELEASE_GATE flavor=full` | **PASS** | **0** | **386** | **383** | **0** | **0** | **3** | **0** | **22** | **919s** |

- **站點門禁必跑項**：**`47/47 PASS`、`violations = 0`**（原 5 項酵素掛載測例 + 原 2 項固定版 Codex runtime 測例全數實跑通過）。

### 6.2 精簡部署版（`integration/science-assets` @ `b3dd56a2a515b46aad2682be6a1d4c7616f4c0cb`）

| 子套件 | Runner | 狀態 | Exit | Ran | Passed | Failed | Errors | Skipped | Env Unexec | Blocks | 耗時 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `historical` | `acceptance/harness_final/regressions.py` | PASS | 0 | 69 | 68 | 0 | 0 | 1 | 0 | 1 | 151s |
| `harness` | `acceptance/harness_refactor/integration/regressions.py` | PASS | 0 | 92 | 92 | 0 | 0 | 0 | 0 | 1 | 118s |
| `engineering` | `acceptance/harness_integrity/deploy/regressions.py` | PASS | 0 | 114 | 112 | 0 | 0 | 2 | 0 | 1 | 378s |
| `science_plugins` | `acceptance/science_plugins/regressions.py` | **PASS** | 0 | **100** | **99** | 0 | 0 | **1** | **0** | **18** | 354s |
| `dual_pool` | `gx-h/tests/test_dual_pool_mode_a.py` | PASS | 0 | 11 | 11 | 0 | 0 | 0 | 0 | 1 | 1s |
| **總計** | `STATION_RELEASE_GATE flavor=slim` | **PASS** | **0** | **386** | **382** | **0** | **0** | **4** | **0** | **22** | **1002s** |

- **站點門禁必跑項**：**`46/46 PASS`、`violations = 0`**（`science_plugins` 雙分支完整對齊 18 個測試模組）。
- **跳過項透明說明**：
  - 雙分支共通之 3 項歷史跨版本發布跳過：`test_previous_release_run_keeps_its_original_callback_and_grade`（需指定前序發布目錄）與 `test_closed_v2/v3_policy_history_is_identical_after_current_status`（需指定舊版 `gx.harness/2,3` 發布目錄），非站點門禁必跑項，且已由第 5 節 3 筆實機歷史存檔冷重開直接驗證；
  - 精簡版獨有之 1 項顯式宣告邊界跳過：`test_the_exempt_observer_really_only_observes`（`'exempt observer examples are not shipped in the slim release'`），因精簡版不含 `gx-h/examples/p01_inventory.py`，已明文登記於 [`acceptance/station_release_gate.json`](../acceptance/station_release_gate.json) `slim_excluded_tests`。

---

## 7. 10 項強制退出門禁逐條核對

| # | 強制退出門禁 | 達成狀態 | 證據錨點 |
| :---: | :--- | :---: | :--- |
| 1 | 消除生產判定與 Gate 11 診斷性姿態分裂；凍結 `EvaluationCriteria` 單一權威 | **PASS** | RL1 紅轉綠、`test_req1_*` 全綠、真機 `@3` 診斷姿態不誤阻斷 |
| 2 | 唯一分子與單次評估解耦（`unique_molecules` vs `evaluation_records`） | **PASS** | RL3 紅轉綠、`test_req5_*`、真機 `5 evaluation_records / 4 unique_molecules` |
| 3 | `1.2.0`/`@3` 不可變升版、防洗白 `_struct_conn` 繼承與化學幾何檢核且預設路由切換 | **PASS** | `1.0.0`/`1.1.0` 0 變更、18/18 `plugin verify`、RL4 紅轉綠、`test_repair_v21_plugins_v3.py` 5/5 |
| 4 | 逐角色 `required_governed_roles` Fail-Closed、跨階段血統無需重複採納、顯式採納與衝突拒收 | **PASS** | RL5/RL6 紅轉綠、`test_repair_v21_admission_adoption_partial.py` 10/10、真機 7/7 BVV |
| 5 | `PARTIAL` 升級剝離原始錯誤原文（僅留 SQLite）+ `IC50/EC50/LD50/KD` 顯式阻擋 + E2E | **PASS** | RL7 紅轉綠、`Track33` 3/3、真機 Event 412 升級 brief 零原文洩漏 |
| 6 | Gate 11 三桶產物分類（`unregistered_or_unexpected == 0`）+ 穿透式 `handoff_trace_table` | **PASS** | `test_req3/4_*`、真機 `61/17/0` 與 `30/30` 交接事實全驗通過 |
| 7 | 可搬遷封存包導出脫敏 + Gate 11 `--strict-bundle` 零宿主路徑回退 + 真機 `@3` 隔離重放 `PASS` | **PASS** | `export_run_audit_bundle.py`、2 處脫敏後 `0` 洩漏、隔離目錄 `strict_v2_verdict=PASS` |
| 8 | 7 項站點必跑項（5 酵素 + 2 Codex runtime）100% 實跑通過 + `--station-release-gate` 遇跳過非零退出 | **PASS** | RL8 紅轉綠、`test_repair_v21_station_gate.py` 5/5、雙分支 `0 env_unexecuted` |
| 9 | 雙分支 18 個 `science_plugins` 模組對齊（顯式宣告精簡邊界）+ 3 筆歷史冷重開 `+0 jobs, +0 turns` | **PASS** | 完整版 100/100、精簡版 99/100 (+1 宣告邊界)、3/3 冷重開 `rc=0` |
| 10 | 雙分支最終程式碼 Commit 全套 `--station-release-gate` `exit=0` + 純文件提交 + 雙分支推送且不動 `main` | **PASS** | `0e69389` (47/47) & `b3dd56a` (46/46) 全綠 + 純 `docs/` 提交 + 遠端 `origin` 驗證 |
