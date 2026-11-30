# GX-H Repair v2.1.1 多構象精確雜湊隔離與分歧裁決互斥建帳 —— 站點實機全量簽收報告

**日期**：2026-11-30  
**倉庫**：`AshHuHK/gx-h-v2`  
**實施範圍**：`science/multi-workflow`（完整版）與 `integration/science-assets`（精簡部署版）雙分支（**嚴禁且未觸碰 `main@2314eed`**；未接入新模型）

---

## 1. 總覽與雙分支版本錨點

本輪 `Repair v2.1.1` 基於雙分支前序封口基線（完整版 `6be1afb`、精簡版 `29522d5`），完整導入並嚴格審閱離線 Git Bundle（`GX-H-Repair-v2.1.1-offline.zip` / `gx-h-repair-v2.1.1.bundle`，`SHA256SUMS` 11/11 OK、`git bundle verify` OK），並於本機真實 H800 站點環境（固定版 Codex App Server `0.169.0`、`GX_ASH_PROJ_ROOT`、真實 GPU `gx-boltzgen` + `boltz2_latest`）補齊全部真機驗證與雙分支全量站點發版門禁（`56/56` 與 `55/55` 全綠，無須額外修改候選程式碼）。

### 1.1 雙分支提交錨點（最終程式碼提交 vs 純文件封口提交）

| 分支 | 起始基線 SHA | 最終程式碼 Commit SHA（全量門禁實測點） | 純文件封口 Commit | `main` 狀態 |
| :--- | :--- | :--- | :--- | :--- |
| `science/multi-workflow`（完整版） | `6be1afbd0d37481f1ff896aae55c2d1a6d17e0ef` (`6be1afb`) | **`65ba385d7bdabd52e2e52e87fe648ae691e68bf8`** (`65ba385`) | 緊接 `65ba385` 之純 `docs/` 提交 | `2314eed`（未觸碰） |
| `integration/science-assets`（精簡版） | `29522d5ef31d90d84c308ef361485318b28a187a` (`29522d5`) | **`923d3506bc9f0a2783f2c36ba32e5c2ebc02a591`** (`923d350`) | 緊接 `923d350` 之純 `docs/` 提交 | `2314eed`（未觸碰） |

> **註記**：完整版與精簡版之全套 `acceptance/run_suites.sh --station-release-gate` 均於各自**最終程式碼 Commit**（`65ba385`、`923d350`）上實測 `exit=0` 通過；其後之純文件封口提交僅新增本報告 `docs/REPAIR_V2_1_1_DIVERGENCE_CLOSURE_REPORT.md`，不含任何程式碼或插件變更。

### 1.2 程式碼審閱與版本不可變性核對

| 核查項 | 核驗結果 |
| :--- | :--- |
| `1.0.0/`、`1.1.0/`、`1.2.0/` 插件目錄差異（雙分支） | **空輸出（0 檔案變更）** |
| 核心契約 `CONTRACT_SHA`（`gx_core.contracts.contract_digest()['__combined__']`） | **`67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450`**（位元組一致） |
| Gate 11 審計腳本 [`audit_macrocycle_capstone.py`](../acceptance/science_plugins/audit_macrocycle_capstone.py) AST 檢查 | **純 Python 標準庫（0 外部模組、0 導入 `gx_core`）** |
| 離線模型替身（test doubles）隔離檢查 | 嚴格限定於 [`test_repair_v211_divergence_and_conformer.py`](../acceptance/science_plugins/test_repair_v211_divergence_and_conformer.py)，`gx-h/` 與 `1.2.1/`（`@4`）零混入 |
| 跨分支檔案對齊（`6be1afb..65ba385` vs `29522d5..923d350`） | 除 `gx-h/config/workflow_packages.json` 既有插件清單差異（精簡版多 1 既有包）外，全部 29 個程式碼與測試檔案位元組 100% 一致 |
| 全量已安裝插件驗簽（`bin/gx-p0 plugin verify`） | 完整版 **`64/64 verified`**、精簡版 **`65/65 verified`**（`failures: {}`），插件目錄零 `__pycache__` |

#### 新增 `1.2.1` / `@4` 插件包乾淨摘要

| 插件包 | 版本 | 能力／技能 | SHA-256 |
| :--- | :--- | :--- | :--- |
| `org.gx.macrocycle-target-prep` | `1.2.1` | `macrocycle-target-prep@4` | `42c62e6b0e16d3d7e4aba96cd9b004b7d99a0a480f44845216635af6464a2bef` |
| `org.gx.macrocycle-boltzgen` | `1.2.1` | `macrocycle-boltzgen-generate@4` | `503d362f346198f2f374d3d28eabeaa6ad61457eda34664a267cf9bf339ab3f9` |
| `org.gx.macrocycle-stage1-filter` | `1.2.1` | `macrocycle-stage1-filter@4` | `ddd7706ecb3d147a4a91fef948c5c0463e4cf051e544869ba12abc482dc5bbc6` |
| `org.gx.macrocycle-cofold-eval` | `1.2.1` | `macrocycle-boltz2-cofold-eval@4` | `a7025dbe5a0ee6e1ee0faed09b3639f0b209d796f57906c49a51118347d0a0f0` |
| `org.gx.knowledge.macrocycle-design-playbook` | `1.2.1` | `macrocycle-design-playbook@1.2.1` | `81af818f0c82d44bb01151a1aa60ed6c29a5df789c1ed849ca0e91fa357f32aa` |

---

## 2. 先紅後綠基線與核心修復內容

- **基線最小紅燈捕獲（`6be1afb`）**：離線基線日誌（SHA-256 `c79e68f227835d0f360cf26cf8eca75d8d654522db39bb86f41213817f4a93c2`）共確認 2 用例 3 處斷言失敗：
  - **`RL-D1`**：同一規範分子出現 Stage-2 `PROMOTABLE` 與 `REJECTED` 相反結論時，舊彙總桶誤計 `promotable == 1`；
  - **`RL-D2`**：初篩（`org.gx.macrocycle-stage1-filter`）與共折疊（`org.gx.macrocycle-cofold-eval`）在輸入結構 SHA-256 失配時退回 `canonical_entity_key`，將不同三維構象 `conformer_B` 誤洗白繼承 `member_A` 原生連接性。
- **修補一（構象身分嚴格綁定三維結構雜湊）**：發布 `@4` 四階段插件與 `1.2.1` Playbook，[`boltzgen-generate@4`](../gx-h/plugins/installed/org.gx.macrocycle-boltzgen/1.2.1/job-scripts/boltzgen_macrocycle.py) 為同一分子保留全部已輸出構象成員（`conformer_members[]`）及對應 SHA-256；[`stage1-filter@4`](../gx-h/plugins/installed/org.gx.macrocycle-stage1-filter/1.2.1/job-scripts/stage1_filter.py) 與 [`boltz2-cofold-eval@4`](../gx-h/plugins/installed/org.gx.macrocycle-cofold-eval/1.2.1/job-scripts/boltz2_cofold_eval.py) 徹底廢除 `canonical_entity_key` 回退匹配，強制以輸入結構精確 SHA-256 命中上游登記之 `raw_structure_sha256` / `annotated_structure_sha256`（並校驗 `member_id` 與座標推導之 Duval 規範鍵），失配或歧義一律以 `conformer_structure_hash_mismatch` Fail-Closed 拒收。
- **修補二（六桶嚴格互斥與觀察前凍結分歧裁決）**：[`gx-h/contracts/science_io.schema.json`](../gx-h/contracts/science_io.schema.json) 向後相容擴充 `gx.evaluation_criteria/2`（`divergence_adjudication_policy`: `unanimous_pass` 預設 / `conformer_scoped_unanimous`）與 `gx.candidate_cohort/4`；新增生產端裁決模組 [`gx-h/gx_core/p0/molecule_adjudication.py`](../gx-h/gx_core/p0/molecule_adjudication.py) 並接通 [`candidate_cohort.py`](../gx-h/gx_core/p0/candidate_cohort.py)（`bin/gx-p0 cohort --members`）與純標準庫 [`audit_macrocycle_capstone.py`](../acceptance/science_plugins/audit_macrocycle_capstone.py)，確保六個頂層分子桶（`promotable`、`divergent`、`rejected`、`insufficient_evidence`、`unselected`、`unexecuted`）嚴格互斥、總和等於 `len(unique_molecules)`；僅當觀察前凍結判據顯式聲明 `conformer_scoped_unanimous` 且該特定 `(member_id, conformer_structure_sha256)` 自身全票 `PROMOTABLE`、無同構象內部衝突時方簽發構象級晉級憑據；下游竄改自報策略或摘要即被 Gate 11 判 `FAIL`。
- **專項測試與站點必跑註冊**：[`test_repair_v211_divergence_and_conformer.py`](../acceptance/science_plugins/test_repair_v211_divergence_and_conformer.py) 9 項測例全數列入 [`acceptance/station_release_gate.json`](../acceptance/station_release_gate.json) 雙分支必跑清單。

---

## 3. 本機真實 H800 GPU `@4` 端到端冒烟核驗

在真實 H800 80GB 節點（`gx-boltzgen HEALTHY` + `boltz2_latest HEALTHY`，輸入 `6EQE.cif`）透過 GX 正式 Job 准入、顯式 `adopt_governing_versions` 與真實 GPU 排程執行完整四階段 `@4` 鏈路（Run ID `gxr_01m8nyqfdzmexgk25j`），並以 `bin/gx-p0 cohort --members` 端到端核驗生產裁決輸出，**全程零報錯、零參數摩擦**：

| 階段 | 能力版本 | Job ID | 執行結果 / 耗時 | 關鍵產物與驗證欄位 |
| :--- | :--- | :--- | :---: | :--- |
| Stage 0 | `macrocycle-target-prep@4` | `gxj_01m8nyqfrgvnbngq46` | `SUCCEEDED` (`0.7s`) | `gx.evaluation_criteria/2` (`divergence_adjudication_policy="unanimous_pass"`, `criteria_version="1.2.1"`), `bvv=not_applicable` |
| Stage 1a | `macrocycle-boltzgen-generate@4` | `gxj_01m8nyqgg09h1qadj9` | `SUCCEEDED` (`140.6s`, GPU 8192 MiB) | `gx.candidate_cohort/4`（2 候選，均含 `conformer_members[]`）, `bvv=verified` |
| Stage 1b | `macrocycle-stage1-filter@4` | `gxj_01m8nyvssw0s22zwwb` | `SUCCEEDED` (`0.6s`) | `gx.candidate_cohort/4`, `parent_match_type="exact_structure_sha256"`, `member_id="boltzgen-000"`, `verdict="PROMOTABLE"`, `bvv=verified` |
| Stage 2 | `macrocycle-boltz2-cofold-eval@4` | `gxj_01m8nyvtf57dd4014r` | `SUCCEEDED` (`84.5s`, GPU 8192 MiB) | `gx.candidate_cohort/4` + `gx.macrocycle-cofold-eval/4`, `parent_match_type="exact_structure_sha256"`, `evaluation_id="eval-e9a0f98bbc95733893827ff9"`, `bvv=verified` (`target_spec` + `evaluation_criteria`) |
| 生產彙總 CLI | `bin/gx-p0 cohort --members` | — | `exit=0` | `gx.molecule_adjudication/1`：六桶 `{promotable:0, divergent:0, rejected:1, insufficient_evidence:0, unselected:1, unexecuted:0}` (`total_unique=2`)、`all_parent_identity_verified=true` |

---

## 4. 真機封存包離線重放與 3 筆跨代歷史存檔冷重開（填平第 7 門禁）

### 4.1 新版 Gate 11 `--strict-bundle --require-complete --require-v2` 隔離重放

| 封存包 | Run ID | `passed` / `strict_v2_verdict` | `errors` | `host_global_paths_searched` | 產物三桶 (`req/opt/unreg`) | 互斥六桶計數 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| 站點真實 Mode A `@3` 封存包 | `gxr_01m8nk4t55ep5yvb1m` | `true` / **`PASS`** | `[]` | **`false`** | `61 / 17 / 0` | `promotable=0, divergent=0, rejected=1, insufficient_evidence=0, unselected=3, unexecuted=0` |
| 倉內合成封存夾具 | `portable_replay_bundle_v21` | `true` / **`PASS`** | `[]` | **`false`** | `20 / 1 / 0` | 全過 |

### 4.2 3 筆跨代歷史存檔冷重開（於 `65ba385` 上實測）

| 歷史存檔 | Run ID | 退出碼 | Jobs（前 -> 後） | Turns（前 -> 後） | 終態 | 結果 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `ef25f47-mode-a-v2` | `gxr_01m8mwgv4qh1am1h26` | `0` | `4 -> 4` (**`+0`**) | `28 -> 28` (**`+0`**) | `CLOSED` | **PASS** |
| `audit-2A-kimi-historical` (`67df8b6`) | `gxr_01m8k6ebrbd172kcge` | `0` | `8 -> 8` (**`+0`**) | `53 -> 53` (**`+0`**) | `CLOSED` | **PASS** |
| `audit-2B-mode-a-historical` (`67df8b6`) | `gxr_01m8m0v9ra5j1d9tef` | `0` | `15 -> 15` (**`+0`**) | `38 -> 38` (**`+0`**) | `CLOSED` | **PASS** |

---

## 5. 雙分支最終程式碼 Commit 完整站點發版門禁（填平第 8 門禁）

執行命令：`GX_ASH_PROJ_ROOT=/inspire/ssd/tenant_predefaa-9a1b-4522-bb10-8850f313be13/global_public/ash_proj bash acceptance/run_suites.sh --station-release-gate <out_dir>`

### 5.1 完整版（`science/multi-workflow` @ `65ba385d7bdabd52e2e52e87fe648ae691e68bf8`）

| 子套件 | Runner | 狀態 | Exit | Ran | Passed | Failed | Errors | Skipped | Env Unexec | Blocks | 耗時 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `historical` | `acceptance/harness_final/regressions.py` | PASS | 0 | 69 | 68 | 0 | 0 | 1 | 0 | 1 | 153s |
| `harness` | `acceptance/harness_refactor/integration/regressions.py` | PASS | 0 | 92 | 92 | 0 | 0 | 0 | 0 | 1 | 120s |
| `engineering` | `acceptance/harness_integrity/deploy/regressions.py` | PASS | 0 | 114 | 112 | 0 | 0 | 2 | 0 | 1 | 387s |
| `science_plugins` | `acceptance/science_plugins/regressions.py` | **PASS** | 0 | **109** | **109** | 0 | 0 | **0** | **0** | **19** | 514s |
| `dual_pool` | `gx-h/tests/test_dual_pool_mode_a.py` | PASS | 0 | 11 | 11 | 0 | 0 | 0 | 0 | 1 | 1s |
| **總計** | **`STATION_RELEASE_GATE flavor=full`** | **PASS** | **0** | **395** | **392** | **0** | **0** | **3** | **0** | **23** | **1175s** |

- 站點必跑清單：**`56/56 PASS`、`violations = 0`**（含新增 `test_repair_v211_divergence_and_conformer.py` 9/9 全綠）；插件目錄零 `__pycache__`。

### 5.2 精簡部署版（`integration/science-assets` @ `923d3506bc9f0a2783f2c36ba32e5c2ebc02a591`）

| 子套件 | Runner | 狀態 | Exit | Ran | Passed | Failed | Errors | Skipped | Env Unexec | Blocks | 耗時 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `historical` | `acceptance/harness_final/regressions.py` | PASS | 0 | 69 | 68 | 0 | 0 | 1 | 0 | 1 | 153s |
| `harness` | `acceptance/harness_refactor/integration/regressions.py` | PASS | 0 | 92 | 92 | 0 | 0 | 0 | 0 | 1 | 117s |
| `engineering` | `acceptance/harness_integrity/deploy/regressions.py` | PASS | 0 | 114 | 112 | 0 | 0 | 2 | 0 | 1 | 386s |
| `science_plugins` | `acceptance/science_plugins/regressions.py` | **PASS** | 0 | **109** | **108** | 0 | 0 | **1** | **0** | **19** | 572s |
| `dual_pool` | `gx-h/tests/test_dual_pool_mode_a.py` | PASS | 0 | 11 | 11 | 0 | 0 | 0 | 0 | 1 | 1s |
| **總計** | **`STATION_RELEASE_GATE flavor=slim`** | **PASS** | **0** | **395** | **391** | **0** | **0** | **4** | **0** | **23** | **1229s** |

- 站點必跑清單：**`55/55 PASS`、`violations = 0`**（含新增 `test_repair_v211_divergence_and_conformer.py` 9/9 全綠；精簡版僅跳過 1 項已於 [`acceptance/station_release_gate.json`](../acceptance/station_release_gate.json) 顯式宣告之 `p01_inventory` 邊界測例）；插件目錄零 `__pycache__`。

---

## 6. 8 項強制退出門禁自檢表（全數 PASS）

- [x] **1. `RL-D1` 與 `RL-D2` 基線紅燈確認並全數轉綠**：基線 3 處失敗留檔（`c79e68f2...`），新專項雙分支 9/9 全綠。
- [x] **2. 版本不可變與插件驗簽**：`1.0.0/`、`1.1.0/`、`1.2.0/` 零改動、`CONTRACT_SHA` 維持 `67e45fda...`，`1.2.1` / `@4` 成為預設路由，雙分支 `64/64` 與 `65/65` `plugin verify` 零失敗，且真實 H800 GPU `@4` 四階段端到端冒烟一次全通。
- [x] **3. 構象精確 SHA-256 綁定與錯配 Fail-Closed**：`stage1-filter@4`、`boltz2-cofold-eval@4` 與 Gate 11 徹底移除 `canonical_entity_key` 回退繼承，異構象哈希失配 100% 觸發 `conformer_structure_hash_mismatch`。
- [x] **4. 頂層分子六桶嚴格互斥**：未滿足觀察前凍結裁決之分歧分子鎖入 `divergent`，絕不以 `any(PROMOTABLE)` 混入 `promotable`。
- [x] **5. 觀察前凍結 `divergence_adjudication_policy` 與防竄改對齊**：`unanimous_pass` 與 `conformer_scoped_unanimous` 於生產端 `bin/gx-p0 cohort --members` 與純標準庫 Gate 11 雙邊一致，下游篡改與晚凍結均被攔截。
- [x] **6. 新專項納入雙分支站點必跑清單**：9 項新測例均註冊於 `acceptance/station_release_gate.json` 並實跑通過。
- [x] **7. 真機封存包重放與 3 筆歷史冷重開**：`gxr_01m8nk4t55ep5yvb1m` 真實封存包與 `portable_replay_bundle_v21` 合成包 `--strict-bundle` 皆 `PASS`（`host_global_paths_searched=false`）；3 筆跨代歷史存檔冷重開皆 `+0 Job, +0 Turn`。
- [x] **8. 雙分支最終程式碼 Commit 站點門禁全綠並推送遠端**：完整版 `65ba385`（`56/56`, `exit=0`, `env_unexecuted=0`）、精簡版 `923d350`（`55/55`, `exit=0`, `env_unexecuted=0`），工作樹 `CLEAN` 並推送至 `origin/science/multi-workflow` 與 `origin/integration/science-assets`（未觸碰 `main@2314eed`）。
