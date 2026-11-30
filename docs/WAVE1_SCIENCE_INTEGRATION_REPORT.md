# GX-H Wave 1 科研能力整合與雙分支驗收報告（2026-11-30）

本報告記錄 **GX-H Wave 1** 在 `AshHuHK/gx-h-v2` 科研站點完成的三條科學工作流整合實測、不可變發布約束核查、歷史歸檔回歸與雙分支門禁簽收。

交付核心目標：普通研究 Goal 能透過正式目錄發現並派出真實科學 Job，下游 Job 能依名稱與 SHA-256 摘要消費上游發布的科學產物，且不觸碰 `main`、不改動任何既有已發布插件版本、不改動 `CONTRACT_SHA`。

---

## 1. Batch 0：固定基線、三個來源快照與逐項遷移審核

### 1.1 遠端基線與不動約束
| 項目 | 完整 SHA | 處置 |
| :--- | :--- | :--- |
| `origin/science/multi-workflow`（完整分支基線） | `6151ac0109eba952f03a11902619a7cf9d84be13` | 建乾淨集成工作樹 `wave1/full` |
| `origin/integration/science-assets`（精簡分支基線） | `f96e74157c50b1d4453d66f4145e6d612cdd3116` | 建乾淨集成工作樹 `wave1/slim` |
| `origin/main`（唯讀審計參考） | `2314eed72822387e03378e8e676ad5fa9228a8d0` | **零觸碰、嚴禁合併** |
| `CONTRACT_SHA` | `67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450` | **零漂移（雙分支驗證一致）** |
| 鎖定版 Codex Runtime | `0.169.0`（`binary_sha256: b452ca20...`） | 實體安裝於兩棵工作樹 `vendor/codex-runtime`（無 symlink） |

### 1.2 三線來源快照封存與異地還原抽查
快照存放於三棵來源樹外部：`/inspire/ssd/project/sais-lifescience/public/ash_proj/gx-auto/gx-v-6/tmp/wave1-source-snapshots-20261130`（`SHA256SUMS` 18/18 項 PASS）：
- **`sp-1128`（MSA／折疊）**：`science-plugins-20261128`（`fb45dd3` + 21 修改檔 + 17 未追蹤檔 + 44 筆原始回執），已封包並異地還原比對 SHA-256 100% 吻合。
- **`sp-1130`（蛋白設計）**：`science-plugins-20261130`（`fb45dd3..21643a2`，9 提交 + 180 `var` 回執 + 7 證據檔），Git bundle 與 tar 歸檔異地還原比對 100% 吻合。
- **`prod-mw`（海藻糖酶）**：`product-multi-workflow`（`ef25f47..97f2038`，5 提交 + 325 筆原生海藻糖酶 Run 檔），Git bundle 與 tar 歸檔異地還原比對 100% 吻合。

### 1.3 `sp-1128` 21 個已追蹤修改檔逐項分流（防止覆蓋 Repair v2.1.1）
| 歸類 | 檔案數 | 清單與理由 |
| :--- | :---: | :--- |
| **遷入（多作用域 GPU 開關）** | 5 | `gx-h/gx_core/config.py`、`gx-h/gx_core/jobs/{limits,runner,tools}.py`、`acceptance/science_plugins/test_rfd4_gpu_job.py`（支援單值／陣列／null scope） |
| **結構化合併（站點配置）** | 4 | `gx-h/config/{limits,science_environments,science_site_access,workflow_packages}.json`（保留大環 `@4` 與精簡樹獨有包） |
| **正式版已有／保留新版** | 7 | `driver.py`、`terminal_products.py`、`v62_lead.py`（0 差異）；`v621_metrics.py`、`v62_reports.py`、`audit_macrocycle_capstone.py`、`test_repair_v2_handoff_and_admission.py`（`6151ac0` 為更新的 Repair v2.1.1 版本） |
| **留在原樹（既有 `1.0.0` 不可變保護）** | 2 | `org.gx.archival-fold-calibration/1.0.0`、`org.gx.natural-food-fold/1.0.0`（保留 `6151ac0` 零字節不動） |
| **升版遷入（發布 `1.1.0` / `@2`）** | 2 | `org.gx.model-apnovo/1.1.0`、`org.gx.model-bindcraft/1.1.0`（既有 `1.0.0/` 零字節不動） |
| **選擇性更新** | 1 | `docs/PLUGIN_ECOSYSTEM_HANDOFF.md` |

### 1.4 站點掛載、環境與 GPU 限額校準
- `gx-h/config/science_environments.json`：補齊 `sp-1128` 7 個掛載、`prod-mw` 2 個資料掛載與 4 個酶環境（`glycosidase-{sa-mpnn,thermompnn,catapro,catpred}`），修正 `gx-rfpeptides` 環境前綴指向 `gx-rfdiffusion1-se3`。雙分支 `bin/gx-p0 science-env mount` 全部 **27/27 `LINKED`**，Wave 1 全部 **13/13 環境 `HEALTHY`**。
- `gx-h/config/limits.json`：`switches.gpu_jobs.scope = ["generative_protein_design", "fold_orthogonal", "archival_fold_calibration", "natural_food_structure"]`，`gpu.max_self_memory_mib = 65536`（支撐 AP.Novo / BindCraft ~61.7 GiB 峰值並留安全裕量），`gpu.max_wall_minutes = 30`（支撐 BindCraft 1800s 戰役上限）。

---

## 2. 新增／升版插件清冊與不可變驗證

本次共註冊 **10 個新插件版本目錄**（既有 `1.0.0`、`1.1.0`、`1.2.0`、`1.2.1` 共 64 個完整樹目錄／65 個精簡樹目錄全數驗證 **0 字節變動**）：

| 批次 | 插件路徑 | 公開方法 | 套件 SHA-256（`python3 -I -B` 無 `__pycache__`） | 所屬集合 |
| :--- | :--- | :--- | :--- | :--- |
| 1A | `org.gx.model-af3/1.0.0` | `af3-msa-template-search@1`, `af3-fold@1` | `e64dcca4900dae4261c6384c4bffae7a050a277c3226f6bc2ea8328eb6226cd8` | `fold_orthogonal` |
| 1A | `org.gx.model-protenix/1.0.0` | `protenix-v2-fold@1`, `protenix-20250630-fold@1`, `protenix-v2-fold-msa@1` | `828498583e131502eb86864f110c3aac623842a24b0eb79d787a47fbfec2e4e0` | `fold_orthogonal` |
| 1C | `org.gx.food-trehalase-design/1.0.0` | `glycosidase-yeast-shortlist@1`, `trehalase-parent-prepare@1`, `trehalase-variant-proposal@1`, `trehalase-assay-materials@1` | `daf2da3fd7e307565ce41f1d448ceb9a069825ca5059367d0ea801aefa617728` | `trehalase_design` |
| 1C | `org.gx.glycosidase-stability/1.0.0` | `sa-mpnn-stability@1`, `thermompnn-stability@1`, `glycosidase-stability-compare@1` | `5345a451f0fc119c4fe0ac660bb9acc56f5f72d7de0b676e4749e767876ad2a0` | `enzyme_stability` |
| 1C | `org.gx.glycosidase-stability/1.1.0` | `sa-mpnn-stability@2`, `thermompnn-stability@2`, `glycosidase-stability-compare@2` | `94b1afe416627f79449d233b46bdc64b10d8e754b664286aefa63fe8227b6f00` | `enzyme_stability` |
| 1C | `org.gx.glycosidase-activity/1.0.0` | `catapro-activity@1`, `catpred-activity@1`, `dltkcat-activity@1`, `glycosidase-activity-review@1` | `b44bf13242a3bf762d50ffe2813916d619e7b9e7f4f1f20126280484d0ac9ead` | `enzyme_activity` |
| 1C | `org.gx.glycosidase-activity/1.1.0` | `catapro-activity@2`, `catpred-activity@2`, `dltkcat-activity@2`, `glycosidase-activity-review@2` | `b25d3c6f757e6739757243fbf2aa276003e258c8c80ebd4ae19d7a85edd1ff6d` | `enzyme_activity` |
| 1B | `org.gx.model-rfd4/1.1.0` | `rfd4-binder-design@2` | `5b7dae537e59091cb77a51fd11caccd802b39ff2ea6e1d7899c4fcfdc6dff6d6` | `protein_design` |
| 1B | `org.gx.model-apnovo/1.1.0` | `apnovo-motif-scaffold@2` | `1ae05f8333d1057d360cd9d4d36df3236e271d2ef2dc9cc262d8ba82c41be73b` | `protein_design` |
| 1B | `org.gx.model-bindcraft/1.1.0` | `bindcraft-binder-campaign@2` | `cac4121b1bd8d0cdf0fc19a0f92c162da5024e8277183c83d052ef76dfea0328` | `protein_design` |

- `bin/gx-p0 plugin verify`：完整分支 **74/74 `failures: {}`**；精簡分支 **75/75 `failures: {}`**（保留 `org.gx.record-coverage-8902880ed9d712bf6baa5899/1.0.0`）。

---

## 3. 各批次真機實測與對照驗收

持久化回執目錄：`/inspire/ssd/project/sais-lifescience/public/ash_proj/gx-auto/gx-v-6/tmp/wave1-receipts-20261130/`。

### 3.1 Batch 1A：MSA → AF3 / Protenix 與 `fold_orthogonal`
詳細設計與原始實驗脈絡另見 [MSA_INTEGRATION_REPORT.md](../acceptance/science_plugins/MSA_INTEGRATION_REPORT.md)。

1. **普通 Goal 同 Run 單搜雙折閉環**（`batch1a_msa_chain_receipt.json`，Run `gxr_01m8pddvj569vbez0t`，3 實體 Job，正常收官）：
   - `af3-msa-template-search@1`（`gxj_01m8pddvyne4dc9r9w`）：GABARAP（`7ZKR` chain A，117 aa），9 庫 CPU 檢索耗時 `788.7 s`，**`own_peak_mib = 0`**、`jax_platforms = "cpu"`，`unpaired_msa_depth = 7765`、`paired = 9372`、`templates = 4`（`6AAF, 3M95, 2KWC, 7BRT`），發布 `data.json` 與 `msa/A.a3m`（`unpaired_msa_sha256 = 2cb1f7b93a524be2e1a55371a63b57d3a2ffcf6290744e5738481e465350ff45`）。
   - `af3-fold@1`（`gxj_01m8pe5z5y85s0f9f6`）：`253.4 s`，`peak_delta_mib = 2705 <= 16384`，直讀同一 `data.json`（`unpaired_msa_sha256 == 2cb1f7b9...`），發布 `structures/gabarap-7zkr-a_model.cif`、`structures/..._sample-0_model.cif` 與 `TERMS_OF_USE.md`。
   - `protenix-v2-fold-msa@1`（`gxj_01m8pe5zn549h9s9x3`）：`155.6 s`，`peak_delta_mib = 5407 <= 8192`，直讀同一 `msa/A.a3m`（`a3m_sha256 == 2cb1f7b9...`、`n_msa_reported = [7766]`、`downloads_attempted = 0`），發布 `structures/...cif`。
2. **後繼 Goal 顯式匯入免重搜**（`batch1a_msa_chain_receipt.json`，Successor Run `gxr_01m8peqd8g9p425syq`）：
   - 透過 `conversation.send` + `conversation_delivery.start_successor` 顯式傳入 `parent_outputs: [data.json, msa/A.a3m]`，後繼 Goal 僅執行 **1 個折疊 Job**（`protenix-v2-fold-msa@1`，`gxj_01m8peqdkpgrmy4fvw`，seed `202`，`144.5 s`，`peak_delta_mib = 5265 <= 8192`，`n_msa_reported = [7766]`），**`successor_new_search_jobs = 0`**，且驗證 `source_output` 與 `transferred_output` 血統完整。
3. **天然 vs 從頭雙對照**（`batch1a_top7_denovo_control_receipt.json`）：
   - 從頭蛋白 Top7（`1QYS` chain A，91 aa）於同一 9 庫 CPU 管線執行（`gxj_01m8pgevcsrjx9mtxa`，`735.2 s`，`own_peak_mib = 0`）：`unpaired_msa_depth = 7`、`paired_msa_depth = 1`，與天然 GABARAP（`7765`）形成 **1,109×** 顯著區分。
4. **正交復折對照與反例測試**（`batch1a_fold_controls_receipt.json`）：
   - `test_fold_orthogonal_controls` **5/5 PASS**：`protenix-v2-fold@1`（`122.7 s`, `4425/8192 MiB`）、`protenix-20250630-fold@1`（`101.9 s`, `3625/8192 MiB`）、`archived-fold-calibration@1`（`270.5 s`, `2699/16384 MiB`）、`natural-food-fold@1` P00711（`196.6 s`, `2701/16384 MiB`）。
   - `test_af3_chain_counting`（9/9 PASS）與 `Wave1MsaChainStaticAndNegativeTests`（4/4 PASS）驗證 A3M 查詢序列不符 fail-closed 拒收、結構目錄與條款檔強制發布。

### 3.2 Batch 1C：海藻糖酶 14-Job 全鏈與酶穩／酶活模組
原始整合紀錄另見 [INTEGRATION_REPORT.zh-TW.md](../acceptance/science_plugins/trehalase_design/INTEGRATION_REPORT.zh-TW.md)。

- **14-Job Nth1（P32356）端到端實跑**（`batch1c_trehalase_14job_receipt.json`，Run `gxr_01m8pcvbzks0p984jt`，總耗時 `421.3 s`）：
  - 14/14 實體 Job 全部 `SUCCEEDED`，`0` 重試、`0` 複用、`0` 跳過，同 key 冷重開 `+0 Job`。
  - 跨階段共用檔案摘要與 `prod-mw` 逐字節一致：`panel.json = e1fbee54...`、`structure.pdb = cb554303...`、`assay.json = f6333eb2...`。
  - 6 株設計變體（`R375K, D508N, A530D, R610E, K461E, F388M`）完整穿透穩定性（`sa-mpnn-stability@2`, `thermompnn-stability@2`, `glycosidase-stability-compare@2`）與活性（`catapro-activity@2`, `catpred-activity@2`, `dltkcat-activity@2`, `glycosidase-activity-review@2`），結果誠實回報 `0/6` 嚴格聯合通過、`0/6` 配對實驗留存量測。
- 單元與分層回歸全綠：`test_trehalase_design_handoffs`（5/5）、`test_trehalase_design_parent`（3/3）、`test_enzyme_stability_jobs`（3/3）、`test_enzyme_activity_jobs`（4/4）、`test_wave1_trehalase_14job`（2/2）。

### 3.3 Batch 1B：`protein_design` `@2` 三生成器與下游消費閉環
- **普通 Goal 跨 Job 結構消費鏈**（`batch1b_protein_design_chain_receipt.json`，Run `gxr_01m8pfdn9y5p25t3wr`，`164.3 s`，同 key 冷重開 `+0 Job`）：
  - `rfd4-binder-design@2`（`gxj_01m8pfdnkxjptp7pmd`）：`116.7 s`，`peak_delta = 2603/8192 MiB`（與基線 `evidence/rfd4-gpu-job-receipt.json` `2603 MiB` 完全一致），`hotspots = 2/2`、`designed_chain = B`，發布 `structures/000-binder_0_generated.cif`（`sha256: 730f6ae0...`），徹底修復 `@1` 未發布結構檔的斷裂。
  - `mpnn-sequence-design@1`（`gxj_01m8pfh8psk0zz75z7`）：`10.4 s`，以 exact SHA-256 消費 `structures/000-binder_0_generated.cif`，產出 `generated = 2, distinct_entities = 2`。
  - `rosetta-interface-filter@1`（`gxj_01m8pfh8vvrek8bpwv`）：`36.7 s`，以 exact SHA-256 消費同一骨架，`chain_mapping: A->A, B->B`、`program_succeeded = true`、`valid_artifacts = true`，**`filters_passed = 8/8`**（`interface_dG = -33.76`, `interface_sc = 0.62`, `interface_dSASA = 975.02`, `hbonds = 11`, `unsat_hbonds = 0.0`）。
- **AP.Novo `@2` 真機實跑**（`batch1b_apnovo_v2_receipt.json`，`gxj_01m8pfjtbm2hbdmne7`）：`161.0 s`，`peak_delta = 61439 <= 63488 MiB`，完整發布 6 個檔（`candidate-cohort.json` + `designs/design_0000.{cif,fa,pdb,_motif.cif}` + `upstream-run.log`），`cohort_paths_unpublished = []`；無 GPU 預算 Run 決策期觸發 `BudgetExceeded`。
- **BindCraft `@2` 真機實跑**（`batch1b_bindcraft_v2_receipt.json`，`gxj_01m8pfr1vgtdj2vdhn`）：`680.1 s`，`peak_delta = 61695 <= 63488 MiB`，`trajectories_attempted = 1, relaxed = 1, mpnn_designs = 6, accepted = 0, rejected = 6`，`bounded_by = "relaxed-trajectory cap"`，`cohort_paths_unpublished = []`；內建 `1500 s` 軟牆鐘收口保護（1800 s 硬限內確保乾淨結帳），無 GPU 預算 Run 決策期觸發 `BudgetExceeded`。
- **GPU 配額校準對照**：

| 方法 | 聲明 GPU 記憶體 | 實測 `peak_delta_mib` | 聲明牆鐘 | 實測耗時 | 預算不足反例 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `rfd4-binder-design@2` | `8192 MiB` | `2603 MiB` | `1200 s` | `116.7 s` | `BudgetExceeded` |
| `apnovo-motif-scaffold@2` | `63488 MiB` | `61439 MiB` | `1080 s` | `161.0 s` | `BudgetExceeded` |
| `bindcraft-binder-campaign@2` | `63488 MiB` | `61695 MiB` | `1800 s`（軟停 `1500 s`） | `680.1 s` | `BudgetExceeded` |
| `af3-fold@1` | `16384 MiB` | `2705 MiB` | `1200 s` | `253.4 s` | 受 `fold_orthogonal` 閘門控制 |
| `protenix-v2-fold-msa@1` | `8192 MiB` | `5407 MiB` | `1200 s` | `155.6 s` | 受 `fold_orthogonal` 閘門控制 |

---

## 4. 科學產物共用與復用能力三分類狀態

| 復用層級 | 狀態 | 實測證據與機制 |
| :--- | :--- | :--- |
| **同 Run 共用** | **已實現並實測通過** | (1) Batch 1A Run `gxr_01m8pddvj569vbez0t`：一次 `af3-msa-template-search@1` 產出的 `data.json` 與 `msa/A.a3m`（`sha256: 2cb1f7b9...`）被同 Run 內 `af3-fold@1` 與 `protenix-v2-fold-msa@1` 雙消費者共用；(2) Batch 1B Run `gxr_01m8pfdn9y5p25t3wr`：`rfd4-binder-design@2` 發布的 `structures/000-binder_0_generated.cif`（`sha256: 730f6ae0...`）被同 Run 內 `mpnn-sequence-design@1` 與 `rosetta-interface-filter@1` 雙消費者共用；(3) Batch 1C 14-Job Run `gxr_01m8pcvbzks0p984jt`：共享 `panel.json`／`structure.pdb`／`assay.json` 貫穿全部 14 Job。 |
| **後繼 Goal 顯式匯入** | **已實現並實測通過** | Batch 1A Successor Run `gxr_01m8peqd8g9p425syq` 經 `conversation.send` + `conversation_delivery.start_successor` 顯式傳遞 `parent_outputs: [data.json, msa/A.a3m]`，在零重搜（`successor_new_search_jobs = 0`）條件下直接完成 `protenix-v2-fold-msa@1`（seed `202`，`n_msa_reported = [7766]`），並留存 `source_output` 與 `transferred_output` 血統記錄。 |
| **跨 Run 自動快取** | **未啟用（刻意留待後續批次）** | 依 Wave 1 範圍邊界，不建立跨無關 Run 的全域內容尋址自動快取；`af3-msa-template-search@1` 的 `search.json` 與方法卡明確宣告無跨 Run 自動快取，避免未授權隱式跨課題資料共享。 |

---

## 5. 歷史相容性、審計隔離與站點級發現

- **Gate 11 獨立審計與離線封存包重放**（`historical_replay_and_cold_reopen_receipt.json`）：
  - `acceptance/science_plugins/audit_macrocycle_capstone.py` AST 零 `gx_core` 導入核驗通過。
  - 真機 Mode A `@3` 封存包（`/tmp/gx-repair-v2.1/live-bundle-v3-final.tar.gz`）以 `--strict-bundle --require-complete --require-v2` 離線重放：`passed = true`、`host_global_paths_searched = false`、`reconciliation_counts: expected=88, matched=88, missing=0, mismatched=0, unexpected=0, duplicate=0`。
- **3 份歷史已結案歸檔冷重開**（`historical_replay_and_cold_reopen_receipt.json`）：
  - `ef25f47-mode-a-v2`（4 Jobs / 28 Turns）、`audit-2A-kimi-historical`（8 Jobs / 53 Turns）、`audit-2B-mode-a-historical`（15 Jobs / 38 Turns）均以 `rc = 0`、`delta_jobs = 0`、`delta_turns = 0`、`goal_status = CLOSED` 通過。
- **站點級 THP 壓縮停頓修復**：在 Wave 1 新增的 NumPy >= 2.4 工作腳本中設定 `NUMPY_MADVISE_HUGEPAGE="0"`，徹底消除宿主機內核 `thp/defrag=[madvise]` 引起的 110× `scipy.stats.truncnorm.rvs` 停頓（`protenix` 由 `1200 s` 超時降至 `122–155 s`），且不改動任何已發布 `1.0.0/` 插件。

---

## 6. 雙分支 `--station-release-gate` 簽收紀錄

`acceptance/station_release_gate.json` 已納入全部 **+50** 個 Wave 1 必要測試項（`science_plugins.required_tests: 51 → 101`；總必過項：完整分支 **106**、精簡分支 **105**）。以下為兩條分支於**最終受測代碼提交**上一次跑通的真機門禁結果（本節係以純 `docs/` 封口提交補錄，代碼／配置／插件零變更）：

| 分支 | 受測代碼提交 SHA | `flavor` | `required_passed` | `ran` / `passed` / `failed` / `errors` / `skipped` / `env_unexecuted` | `violations` | 門禁總結 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `science/multi-workflow`（完整分支） | `93de6138dd9d0aee3701fb03fad494f1c10c91d7` | `full` | **`106/106`** | `445 / 442 / 0 / 0 / 3 / 0` | `0` | **`PASS` (`exit=0`)** |
| `integration/science-assets`（精簡分支） | `fba24cca58d6064cf8ba2b368567ec3a7b49619c` | `slim` | **`105/105`** | `445 / 441 / 0 / 0 / 4 / 0` | `0` | **`PASS` (`exit=0`)** |

### 分套件明細
| 套件 | 完整分支（`93de6138`） | 精簡分支（`fba24cca`） |
| :--- | :--- | :--- |
| `historical` | `PASS` (`ran=69, passed=68, skipped=1, env_unexecuted=0, 156s`) | `PASS` (`ran=69, passed=68, skipped=1, env_unexecuted=0, 157s`) |
| `harness` | `PASS` (`ran=92, passed=92, skipped=0, env_unexecuted=0, 119s`) | `PASS` (`ran=92, passed=92, skipped=0, env_unexecuted=0, 123s`) |
| `engineering` | `PASS` (`ran=114, passed=112, skipped=2, env_unexecuted=0, 383s`) | `PASS` (`ran=114, passed=112, skipped=2, env_unexecuted=0, 384s`) |
| `science_plugins` | `PASS` (`ran=159, passed=159, skipped=0, env_unexecuted=0, blocks=32, 3701s`) | `PASS` (`ran=159, passed=158, skipped=1, env_unexecuted=0, blocks=32, 4550s`) |
| `dual_pool` | `PASS` (`ran=11, passed=11, skipped=0, env_unexecuted=0, 1s`) | `PASS` (`ran=11, passed=11, skipped=0, env_unexecuted=0, 1s`) |

- 兩條工作樹於門禁完成後 `gx-h/plugins/installed` 下 `__pycache__` 數均為 `0`，`CONTRACT_SHA` 維持 `67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450`，完整分支 `74/74`、精簡分支 `75/75` 插件驗簽 `failures: {}`。
- 門禁歸檔摘要：`/inspire/ssd/project/sais-lifescience/public/ash_proj/gx-auto/gx-v-6/tmp/wave1-receipts-20261130/{gate-full-final,gate-slim-final}/summary.{json,txt}`。
