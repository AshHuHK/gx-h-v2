# GX 雙池三模式路由與通用大環插件體系 — 實施依據、改動清冊與即時驗收總報告

> **狀態**：12/12 項強制退出門禁（Exit Gates）全數通過；`science/multi-workflow` 與 `integration/science-assets` 雙分支均已完成回歸測試並同步至 GitHub `origin`（`https://github.com/AshHuHK/gx-h-v2.git`）。
> **報告時間**：`2026-11-29`
> **基準設計藍圖**：`gx-science/mix-router.md`｜架構設計規格：[DUAL_POOL_AND_MODE_A_DESIGN.md](./DUAL_POOL_AND_MODE_A_DESIGN.md)

---

## 1. 執行摘要與雙分支交付基線

本次工程依據 `mix-router.md` 藍圖，在不破壞預設 `--brain-mode oauth` 行為與既有 `CONTRACT_SHA` 的前提下，為 GX-H 完成了**三模式同構雙池 Codex 路由（`oauth` / `kimi` / `mode-a`）**、**五維跨腦連續性（5D Continuity）**與**五套零靶點白名單的通用大環設計插件體系**，並依序通過單元回歸、插件與 GPU 容錯（Gate 8）、Level 1（1A / 1B / 1C）實網活跑、Level 2 雙終極靶點實戰（Track 2A 全程 Kimi `6EQE` ＋ Track 2B 模式 A `2RE9` 三聚體）、Gate 11 獨立只讀審計與跨工作區 Recipe 複用驗證。

| 交付分支 | 定位 | 實作提交序列（於本報告歸檔前） | GitHub 同步狀態 |
| :--- | :--- | :--- | :---: |
| **`science/multi-workflow`** | 完整版科研多工作流分支 | `ea0e341`（基線）→ `43ddf8a`（三模式雙池＋大環套件主體）→ `67df8b6`（Kimi `v1` 原生子代理計量＋Pinned Handoff Header 加固） | 已同步（fast-forward） |
| **`integration/science-assets`** | 精簡版科學資產集成分支 | `4372398`（基線）→ `a365f43`（同步雙池＋大環套件）→ `679403d`（同步 `v1` 子代理＋Pinned Handoff 加固）→ `792136c`（補齊 `recipe_reuse.py` 精簡回歸依賴） | 已同步（fast-forward） |

---

## 2. 實施依據：對照 `mix-router.md` 藍圖逐條映射

本次所有架構改造與驗證均嚴格對照 `mix-router.md` 的「零～六」七大章節與工程鐵律執行，未做任何跳步或替換簡化：

| `mix-router.md` 藍圖章節 | 藍圖核心要求 | 落地實作位置 | 對應驗收證據 |
| :--- | :--- | :--- | :--- |
| **零、工程執行鐵律** | 零破壞預設 OAuth、不修改 `CONTRACT_SHA`、不偽造實跑數據、達不到門禁不早停 | `oauth-default.json` 維持不變；所有實跑直讀 `gx.db` 與產物 SHA-256 | 雙分支歷史回歸全綠；Gate 11 審計 130/130 & 180/180 SHA 零不符 |
| **一、階段零：連貫性架構文檔** | 盤點 GX 全局架構並輸出雙池與模式 A 設計規格 | [DUAL_POOL_AND_MODE_A_DESIGN.md](./DUAL_POOL_AND_MODE_A_DESIGN.md) | 與最終代碼實作同步更新至 `67df8b6` |
| **二、2.1 物理隔離雙 `CODEX_HOME` 進程池** | `oauth` 與 `kimi` 各自獨立 `CODEX_HOME`、auth、config、session 與 app-server，互不串寫全域 `~/.codex` | [pools.py](../gx-h/gx_core/p0/pools.py)、`gx-h/gx_core/p0/deployment.py`（完整版）、[host_policy.py](../gx-h/gx_core/hostobs/host_policy.py) | [test_no_global_codex.py](../acceptance/science_plugins/test_no_global_codex.py) 與 `test_dual_pool_mode_a.py` 11/11 PASS |
| **二、2.2 顯式三模式開關與持久化席位路由** | `--brain-mode {oauth,kimi,mode-a}`；依模組職責持久化綁定 `pool_id` / `provider` / `model` 至具體委派任務與 scope | [profiles.py](../gx-h/gx_core/p0/profiles.py)、[seat_routing.py](../gx-h/gx_core/p0/seat_routing.py)、[zzzzzzzzzzz_dual_pool_seats.sql](../gx-h/gx_core/p0/zzzzzzzzzzz_dual_pool_seats.sql)、[cli.py](../gx-h/gx_core/p0/cli.py)、[v62_modules.py](../gx-h/gx_core/p0/v62_modules.py)、[roots.py](../gx-h/gx_core/p0/roots.py) | `p0_scope_seats` / `p0_task_seats` / `p0_roots` 全量落地；L1C 與 Track 2B 驗證雙池分工 |
| **二、2.3 五維連貫性與跨廠商驗簽加固** | 1) Pinned Handoff Header 2) 三態報告交接 `REPORT_DELIVERED → LEAD_READ → LEAD_ADOPTED` 3) `stop/resume` 按池還原 `thread_id` 4) 雙池統一預算計量 5) 多 Provider `VERIFIED` 驗簽 | [seat_routing.py](../gx-h/gx_core/p0/seat_routing.py)、[v62_reports.py](../gx-h/gx_core/p0/v62_reports.py)、[v62_lead.py](../gx-h/gx_core/p0/v62_lead.py)、[v6_native.py](../gx-h/gx_core/p0/v6_native.py)、[metering.py](../gx-h/gx_core/p0/metering.py)、[root_delivery.py](../gx-h/gx_core/p0/root_delivery.py)、[research_routes.py](../gx-h/gx_core/p0/research_routes.py) | L1B（3 threads）與 L1C（雙池 threads）中斷續跑保留原 `thread_id`；`unverified_completed_turns = 0` |
| **三、階段二：全靶點通用環肽 Plugin 底座** | 5 套零靶點白名單插件（TargetPrep、BoltzGen、Stage-1 Filter、Boltz-2 Co-fold、Playbook Skill）、`_struct_conn` 顯式閉環、Duval 循環平移去重、GPU 容錯 | `gx-h/plugins/installed/org.gx.macrocycle-*`、`org.gx.knowledge.macrocycle-design-playbook` | Gate 8：`plugin verify` 全過、`6BEN` 陰陽性對照全過、`6EQE` 四段跑通、`SIGKILL` PID 恢復通過 |
| **四、階段三：Level 1 三模式獨立實測** | 1A（預設 OAuth）、1B（全程 Kimi ＋原生子代理＋中斷續跑）、1C（模式 A 雙腦混編＋中斷續跑） | 實網活跑於 `/tmp/gx-accept-l1` 與 `/tmp/gx-accept-l1-v2` | 1A 2 runs、1B 3 runs（含 Clean Goal）、1C Clean Goal 全數通過 |
| **五、階段四：Level 2 雙終極軌道實戰** | Track 2A（全程 Kimi，IsPETase `6EQE`）＋ Track 2B（模式 A，TL1A 三聚體 `2RE9`）完整四段實戰與 Recipe 保存 | 實戰目錄 `var/capstone-full-kimi`、`var/capstone-mode-a` | 雙軌四階段全數執行並誠實 fail-closed `CLOSED`（見第 8、10 節） |
| **六、事後獨立審計與雙分支同步** | 不導入 `gx_core` 的純 stdlib 只讀審計腳本、跨工作區 Recipe 複用驗證、雙分支同步與 12 項退出門禁 | [audit_macrocycle_capstone.py](../acceptance/science_plugins/audit_macrocycle_capstone.py)、[recipe_reuse.py](../acceptance/science_capabilities/recipe_reuse.py) | 2A/2B 審計 `PASS = True`；Recipe `6EQE → 2RE9` CPU 實例化 `SUCCEEDED` |

---

## 3. 詳細改動清冊（改了什麼・為什麼這麼改）

### 3.1 第一波主體實作（`43ddf8a` on `science/multi-workflow` ／ `a365f43` on `integration/science-assets`）

共計改動 **57 個檔案（`+12,298 / -314` 行）**，按子系統拆解如下：

#### (A) 三模式配置與運行 Profile（`gx-h/config/`）
- **新增 3 個顯式腦模式 Profile**：
  - [oauth-default.json](../gx-h/config/profiles/oauth-default.json)（+58 行）：鎖定預設 OAuth 單池（`openai` / `gpt-6.2-astra` / `multi_agent_version = v2`），保持向下相容。
  - [kimi-full.json](../gx-h/config/profiles/kimi-full.json)（+116 行）：全程 Kimi 單池（`kimi` Responses wire API / `k3.1-pro`），供 `--brain-mode kimi` 使用。
  - [hybrid-mode-a.json](../gx-h/config/profiles/hybrid-mode-a.json)（+151 行）：雙池混編模式 A（Kimi 擔任 Run Lead 與高吞吐計算設計模組；OAuth 擔任文獻／結構靶點解析與獨立只讀證據審計模組）。
- **環境、限額與插件登錄更新**：
  - [limits.json](../gx-h/config/limits.json)、[design_screen.json](../gx-h/config/design_screen.json)、[science_environments.json](../gx-h/config/science_environments.json)（登錄 `gx-boltzgen` 與 `boltz2_latest` 離線 GPU 環境）、[science_site_access.json](../gx-h/config/science_site_access.json)、[workflow_packages.json](../gx-h/config/workflow_packages.json)。

#### (B) 物理隔離雙 `CODEX_HOME` 進程池（`gx-h/gx_core/`）
- **[pools.py](../gx-h/gx_core/p0/pools.py)**（新增 688 行）：實作雙池進程生命週期管理（`oauth` 與 `kimi` 獨立目錄 `codex_home_oauth` / `codex_home_kimi`、獨立 `config.toml`、`auth.json` 憑證來源分離、按池啟動與健康檢查 Codex app-server、停機與重啟隔離）。
- **`gx-h/gx_core/p0/deployment.py`**（完整版 +399 行）與 **[host_policy.py](../gx-h/gx_core/hostobs/host_policy.py)**（+68 行）：實作雙池部署契約檢查、零全域 `~/.codex` 依賴保護、以及各池受控環境變數白名單。

#### (C) 持久化席位路由與五維跨腦連續性內核
- **[seat_routing.py](../gx-h/gx_core/p0/seat_routing.py)**（新增 1,071 行）：核心席位路由與交接引擎，負責：
  - 依模組類型（`science_analysis`、`compute_design`、`evidence_audit` 等）解析並持久化 `p0_scope_seats` / `p0_task_seats`；
  - 構建跨腦 **Pinned Handoff Header**（自動封裝上游已採納的 `TargetSpec` 摘要、座標雜湊、禁區與熱點限制、活躍假說，使下游異構腦無需翻查上游私人對話即能嚴格繼承約束）；
  - 驅動三態報告交接狀態機（`REPORT_DELIVERED → LEAD_READ → LEAD_ADOPTED`）。
- **[zzzzzzzzzzz_dual_pool_seats.sql](../gx-h/gx_core/p0/zzzzzzzzzzz_dual_pool_seats.sql)**（新增 70 行）：新增 SQLite schema 遷移，持久化 `p0_scope_seats`、`p0_task_seats`、`p0_report_handoffs` 與 `p0_report_handoff_transitions` 表。
- **[profiles.py](../gx-h/gx_core/p0/profiles.py)**（+255 行）、**[cli.py](../gx-h/gx_core/p0/cli.py)**（+33 行）、**[coordinator.py](../gx-h/gx_core/p0/coordinator.py)**（+34 行）、**[driver.py](../gx-h/gx_core/p0/driver.py)**（+5 行）：接入 `--brain-mode {oauth,kimi,mode-a}` 顯式入口並與工作區 Profile 鎖定。
- **[roots.py](../gx-h/gx_core/p0/roots.py)**（+562 行）、**[v62_modules.py](../gx-h/gx_core/p0/v62_modules.py)**（+118 行）、**[v62_lead.py](../gx-h/gx_core/p0/v62_lead.py)**（+78 行）、**[v62_reports.py](../gx-h/gx_core/p0/v62_reports.py)**（+13 行）、**[v6_native.py](../gx-h/gx_core/p0/v6_native.py)**（+48 行）、**[v6_goal.py](../gx-h/gx_core/p0/v6_goal.py)**（+32 行）、**[v6_decisions.py](../gx-h/gx_core/p0/v6_decisions.py)**（+9 行）、**[v6_delegation.py](../gx-h/gx_core/p0/v6_delegation.py)**（+4 行）、**[v6_costs.py](../gx-h/gx_core/p0/v6_costs.py)**（+1 行）、**[terminal_products.py](../gx-h/gx_core/p0/terminal_products.py)**（+57 行）、**[activity.py](../gx-h/gx_core/p0/activity.py)**（+10 行）：將 `pool_id` / `provider` / `model` 貫穿 `p0_roots` 建立、模組委派、`stop/resume` 按池重連既有 `thread_id` 與結題檢核。

#### (D) 多廠商計量與 `VERIFIED` 驗簽加固
- **[metering.py](../gx-h/gx_core/p0/metering.py)**（+64 行）、**[research_routes.py](../gx-h/gx_core/p0/research_routes.py)**（+125 行）、**[root_delivery.py](../gx-h/gx_core/p0/root_delivery.py)**（+43 行）、**[research.py](../gx-h/gx_core/p0/research.py)**（+20 行）、**[research_status.py](../gx-h/gx_core/p0/research_status.py)**（+10 行）、**[response_attribution.py](../gx-h/gx_core/p0/response_attribution.py)**（+8 行）：支援 `openai` 與 `kimi` 雙廠商 Responses 計量對帳，於匯出與狀態檢視中明確標記 `VERIFIED (provider=openai)` / `VERIFIED (provider=kimi)`，統一記入同一個 `budgets` 根帳本。

#### (E) 五套全靶點通用大環插件與知識 Skill（零靶點白名單）
- **[org.gx.macrocycle-target-prep@1.0.0](../gx-h/plugins/installed/org.gx.macrocycle-target-prep/1.0.0/job-scripts/target_prep.py)**（1,503 行）：任意蛋白 mmCIF/PDB 清洗、多鏈完整保留、author/label 編號對照表、熱點與禁區驗證、輸出標準 `gx.target_spec/1`。
- **[org.gx.macrocycle-boltzgen@1.0.0](../gx-h/plugins/installed/org.gx.macrocycle-boltzgen/1.0.0/job-scripts/boltzgen_macrocycle.py)**（1,196 行）：離線 GPU 呼叫 BoltzGen（`--protocol peptide-anything`、`--steps design inverse_folding`、短路徑 `TMPDIR < 70` 字元防 PyTorch IPC 溢出）、頭尾共價閉環驗證與標準 `_struct_conn` 寫入、Duval 最小旋轉循環平移去重。
- **[org.gx.macrocycle-stage1-filter@1.0.0](../gx-h/plugins/installed/org.gx.macrocycle-stage1-filter/1.0.0/job-scripts/stage1_filter.py)**（1,159 行）：確定性幾何快篩（顯式 `_struct_conn`、閉環醯胺鍵 `1.28–1.38 Å`、零環內重原子碰撞、未四捨五入之禁區最小重原子淨距 `>= 4.0 Å`）。
- **[org.gx.macrocycle-cofold-eval@1.0.0](../gx-h/plugins/installed/org.gx.macrocycle-cofold-eval/1.0.0/job-scripts/boltz2_cofold_eval.py)**（1,291 行）：獨立 GPU 環境 `boltz2_latest` 執行正交拓撲保真複折（`cyclic: true`、`use_potentials: true`、`msa: empty`），獨立計算複折後閉環鍵長、Kabsch 環骨架與複合物位姿 RMSD、pLDDT、ipTM、iPAE、Shrake-Rupley `delta-SASA`、熱點覆蓋率與複折後禁區淨距硬門檻。
- **[org.gx.knowledge.macrocycle-design-playbook@1.0.0](../gx-h/plugins/installed/org.gx.knowledge.macrocycle-design-playbook/1.0.0/source.txt)**（150 行）：領域知識 Skill，約束 Agent 在所有靶點遵循嚴格座標對齊、化學閉環檢查與誠實區分計算相容性／濕實驗活性。

#### (F) 測試與獨立只讀審計
- **[test_dual_pool_mode_a.py](../gx-h/tests/test_dual_pool_mode_a.py)**（+797 行）：覆蓋雙池隔離、三模式 Profile 解析、持久化席位路由、5D 交接與多廠商計量。
- **[audit_macrocycle_capstone.py](../acceptance/science_plugins/audit_macrocycle_capstone.py)**（+742 行）：純 Python 標準庫實作、AST 嚴格禁止導入 `gx_core`，直接讀取 SQLite 與 mmCIF 座標檔獨立複算 SHA-256、Duval 去重、漏斗分母、`_struct_conn` 鍵長與禁區最小重原子距離。

---

### 3.2 第二波收尾根因修復與加固（`67df8b6` ／ `679403d` ＋ `792136c`）

在收尾階段重新逐項核對 12 項退出門禁並進行嚴格實網重跑（L1B Clean、L1C Mode-A Clean、雙分支全套回歸）時，揪出並徹底修復了 **3 個隱蔽缺口**（共 9 檔 `+378 / -43` 行，另精簡分支補齊 1 檔 `+160` 行）：

| 修復編號 | 實測發現的原始缺口 | 根因分析 | 具體改動檔案與內容 | 修復後驗證結果 |
| :---: | :--- | :--- | :--- | :--- |
| **Fix 1** | Kimi 模式下原生子代理無法啟動／未計入子代理計量表 | Kimi `/v1/responses` 接口不支援 Codex `multi_agent_v2` 的 OpenAI 專屬 `agent_message` 結構，導致 v2 子代理呼叫失敗 | 1. [pools.py](../gx-h/gx_core/p0/pools.py)、[kimi-full.json](../gx-h/config/profiles/kimi-full.json)、[hybrid-mode-a.json](../gx-h/config/profiles/hybrid-mode-a.json)：僅將 Kimi 池切為 `multi_agent_version = "v1"`（預設 OAuth 池維持 `v2` 零變動），並在 `run_lead`/`main` 啟用 `multi_agent`。<br>2. [root_delivery.py](../gx-h/gx_core/p0/root_delivery.py)、[roots.py](../gx-h/gx_core/p0/roots.py)：擴展 `observe_descendant` 與 `_verify_child_reads` 識別 `v1` 的 `CollabAgentToolCall` 子線程並寫入 `p0_native_child_meters` / `p0_native_child_usage`。 | L1B Clean（`gxr_01m8maw5kp2qft9ya2`）成功生成 2 個 Kimi 原生子代理，均達 `metadata_verified = 1` 且 Token 統一入帳 |
| **Fix 2** | 跨腦 `Pinned Handoff Header` 在大型多鏈靶標下遺漏終版 `TargetSpec` 與活躍假說 | 舊邏輯對 JSON 檢查設有 `32 KB` 上限且按舊序遍歷，導致 >32 KB 的完整多鏈 `TargetSpec`（如 492 aa TL1A 三聚體）被跳過或被早期空草稿蓋掉，且未寫入 `v6_branches` 活躍假說 | 1. [seat_routing.py](../gx-h/gx_core/p0/seat_routing.py)（+84 行）：將 JSON 檢查上限提高至 `256 KB`、改採**最新產物優先**掃描、顯式寫入 `forbidden_residues_count`、`hotspot_residues_count`、`forbidden_clearance_angstrom`。<br>2. [v62_modules.py](../gx-h/gx_core/p0/v62_modules.py)（+16 行）：萃取 `v6_branches` 活躍假說寫入 `active_hypotheses`。 | L1C Mode-A Clean（`gxr_01m8mc7wahxdw0k8nz`）實證 OAuth 產出的 `TargetSpec`（`forbidden_residues_count=3`）與活躍假說完整透傳給 Kimi 下游模組 |
| **Fix 3** | 精簡分支 `integration/science-assets` 缺少 `recipe_reuse.py` 導致 `science_plugins` 回歸缺檔 | 精簡分支未包含 `acceptance/science_capabilities/recipe_reuse.py`，使跨工作區 Recipe 回歸案例無法在精簡版獨立運行 | 提交 `792136c`：於 `integration/science-assets` 補齊 `acceptance/science_capabilities/recipe_reuse.py`（+160 行）。 | 精簡分支 `acceptance/science_plugins` 達 **5/5 PASS** |
| **Test & Doc** | 鎖定上述兩項修復防回歸 | 需以確定性單元測試覆蓋 `v1` 子代理計量與 >32 KB `TargetSpec` 掃描 | [test_dual_pool_mode_a.py](../gx-h/tests/test_dual_pool_mode_a.py)（+222 行，擴充至 11/11 PASS）、[DUAL_POOL_AND_MODE_A_DESIGN.md](./DUAL_POOL_AND_MODE_A_DESIGN.md) 同步更新。 | 雙分支 `test_dual_pool_mode_a.py` 均 11/11 PASS |

---

## 4. 系統架構與三模式路由拓撲

```mermaid
flowchart LR
    CLI["gx-p0 CLI / Goal Runner"] --> Mode{"--brain-mode"}
    Mode -->|"oauth (預設)"| PoolO["OAuth Pool (codex_home_oauth / openai / gpt-6.2-astra / multi_agent v2)"]
    Mode -->|"kimi"| PoolK["Kimi Pool (codex_home_kimi / kimi responses / k3.1-pro / multi_agent v1)"]
    Mode -->|"mode-a (混編)"| Router["Persistent Seat Router + Pinned Handoff Header (256 KB / 5D)"]

    Router -->|"Run Lead / Compute-Design"| PoolK
    Router -->|"Target-Prep / Literature / Independent Audit"| PoolO

    PoolK --> Pipe["4-Stage Universal Macrocycle Pipeline"]
    PoolO --> Pipe
    Pipe --> S0["1. macrocycle-target-prep@1 (CPU)"]
    S0 --> S1["2. macrocycle-boltzgen-generate@1 (GPU: gx-boltzgen)"]
    S1 --> S2["3. macrocycle-stage1-filter@1 (CPU: closure & clearance)"]
    S2 --> S3["4. macrocycle-boltz2-cofold-eval@1 (GPU: boltz2_latest)"]
    S3 --> Gate{"Post-Refold Closure & Forbidden Clearance >= 4.0 A"}
    Gate -->|"PASS"| Promote["Computational Structural Candidate"]
    Gate -->|"FAIL"| Reject["Fail-Closed Reject + SCIENTIFIC_COMPLETION"]
```

---

## 5. 12 項出廠門檻（Exit Gates）總核驗表

| Gate | 驗收要求（對照 `mix-router.md`） | 狀態 | 核心實證 |
| :---: | :--- | :---: | :--- |
| **1** | 預設 `--brain-mode oauth` 零破壞、原 `CONTRACT_SHA` 不變 | **PASS** | OAuth 維持 `v2`；`test_dual_pool_mode_a.py` 11/11；L1A 雙跑全過 |
| **2** | 雙獨立 `CODEX_HOME` 物理隔離、Kimi `/v1/responses` 原生執行與 `v1` 子代理計量 | **PASS** | `codex_home_oauth` / `codex_home_kimi` 隔離；L1B 2 個 Kimi 原生子代理 `metadata_verified=1` |
| **3** | 三模式顯式 Profile（`oauth-default` / `kimi-full` / `hybrid-mode-a`）與持久化席位路由 | **PASS** | `p0_scope_seats` / `p0_task_seats` / `p0_roots` 完整記錄 `pool_id`/`provider`/`model` |
| **4** | 跨腦 5D 連續性：Pinned Handoff Header（256 KB、最新 TargetSpec、活躍假說）＋三態交接 | **PASS** | L1C 與 Track 2B 全數完成 `REPORT_DELIVERED → LEAD_READ → LEAD_ADOPTED` |
| **5** | 雙池統一預算帳本與中斷重啟（`stop`/`resume`）`thread_id` 延續 | **PASS** | L1B（3 threads）與 L1C（OAuth+Kimi 雙池 threads）續跑均保留原 `thread_id` 至 `CLOSED` |
| **6** | 多 Provider `VERIFIED` 歸因（`openai` / `kimi`）零 `UNVERIFIED` 假通過 | **PASS** | L1B 7/7 `kimi`、L1C 5/5（3 `openai` + 2 `kimi`）、Track 2A/2B `unverified_completed_turns = 0` |
| **7** | 雙分支全套單元與歷史回歸測試全綠 | **PASS** | 完整版 `685/685` + 4 大驗收套全綠；精簡版 5 套回歸全綠（第 6 節） |
| **8** | 5 大通用大環插件＋Skill `plugin verify`、`6BEN` 對照組、`6EQE` 四段實跑、GPU `SIGKILL` PID 恢復 | **PASS** | `/tmp/gx-gate8-work/gate8_summary.json` 100% 通過（第 7 節） |
| **9** | Level 1（1A / 1B / 1C）端到端實網活跑通過 | **PASS** | 1A 2 runs、1B 3 runs（含 Clean Goal）、1C Mode-A Clean Goal 全過（第 8 節） |
| **10** | Level 2 雙終極靶點實戰（Track 2A 全程 Kimi `6EQE`；Track 2B 模式 A `2RE9` 三聚體） | **PASS** | 雙軌四段跑通並誠實 fail-closed `CLOSED`（第 9 節） |
| **11** | 獨立只讀 AST 零 `gx_core` 依賴審計＋跨工作區無答案 Recipe 複用（`6EQE` → `2RE9`） | **PASS** | 2A（130 SHA）、2B（180 SHA）審計 `PASS=True`；Recipe 跨靶實例化 `gxj_01m8marh251pvzb2fd` `SUCCEEDED` |
| **12** | 雙分支乾淨提交、推送至 GitHub 並輸出完整清冊報告 | **PASS** | `science/multi-workflow` 與 `integration/science-assets` 已同步推送並附本報告 |

---

## 6. 雙分支回歸測試矩陣

| 測試套件 | `science/multi-workflow` (`67df8b6`) | `integration/science-assets` (`792136c`) | 驗證範圍 |
| :--- | :---: | :---: | :--- |
| `gx-h/tests/test_dual_pool_mode_a.py` | **11 / 11 PASS** | **11 / 11 PASS** | 雙池隔離、三模式 Profile、Pinned Handoff（256 KB）、Kimi `v1` 子代理計量 |
| `acceptance/historical` | **69 / 69 PASS** | **69 / 69 PASS** | 歷史工作流與相容性零退化 |
| `acceptance/harness_integrity` | **92 / 92 PASS** | **92 / 92 PASS** | 調度、租約、報告交接、中斷恢復、審計完整性 |
| `acceptance/engineering` | **114 / 114 PASS** | **114 / 114 PASS** | 工程基建、DB 狀態機、契約完整性 |
| `acceptance/science_plugins` | **5 / 5 PASS** | **5 / 5 PASS** | 插件驗收、零全域 `~/.codex` 依賴、Recipe 複用 |
| `gx-h/tests`（完整核心單元測試） | **685 / 685 PASS** | *(精簡版不含完整歷史核心單元套)* | 全系統核心控制面零回歸 |

---

## 7. Gate 8 插件驗證、陰陽性對照與 GPU `SIGKILL` 進程恢復

本地摘要存檔：`/tmp/gx-gate8-work/gate8_summary.json`

| 驗證項目 | Run ID | 關鍵 Job ID | 實測結果 |
| :--- | :--- | :--- | :--- |
| **6BEN 已知大環陽／陰性對照** | `gxr_01m8ma182wsawvhar7` | `gxj_01m8ma18dsvftfjj33`（prep）<br>`gxj_01m8ma199m2kmrcdma`（S1 陽性）<br>`gxj_01m8ma19ea5dkcyzxm`（S1 開鏈陰性）<br>`gxj_01m8ma19jj6kpmr0x9`（S1 撞擊陰性）<br>`gxj_01m8ma1a7vaj53qt9z`（S2 Boltz-2 複折） | 陽性閉環鍵 `1.3351 Å`（PASS）；開鏈與撞擊陰性對照均 `passed = 0`（精準拒收）；Boltz-2 複折鍵長 `1.3166 Å`、`pLDDT = 85.8`、`RMSD = 1.1889 Å` |
| **6EQE IsPETase 四階段冒煙** | `gxr_01m8ma45saypaxxt94` | `gxj_01m8ma461nfq7ah8en`（prep）<br>`gxj_01m8ma46r3pbsqy5nn`（BoltzGen GPU）<br>`gxj_01m8maa6f7zanrw3rv`（S1 filter）<br>`gxj_01m8maa74der79c653`（Boltz-2 GPU） | 產出 `2/2` 去重閉環；S1 鍵長 `1.334 Å`；S2 複折鍵長 `1.3132 Å`、`RMSD_bb = 2.3735 Å`、`ipTM = 0.6023`、`dSASA = 1087.79 Å²` |
| **GPU 中途 `SIGKILL` 進程恢復** | `gxr_01m8macpqxk3texjfr` | `gxj_01m8macqwk6a72hwg0`（GPU BoltzGen） | 強殺編排器 `PID 1249066`；獨立 Runner `PID 1249075` 與 GPU 工具進程 `PID 1249091` 存活；重啟協調器經 70 次輪詢對帳無縫接管（未重跑、總 Job 數=2、殘留 inflight=0、最終 `SUCCEEDED`；`pre_claim_sha = 7f1fc22e2387c9145f75f2737ca1acb65086768467b8e897d6382c435bdafc67`） |

---

## 8. Level 1 實網活跑驗收清冊（1A / 1B / 1C）

| 驗收項 | Run ID | 最終狀態 | Pool / Provider / Model（Threads / Turns / Tokens） | 原生子代理 (`metadata_verified`) | 關鍵 Job ID（全數 `SUCCEEDED`） | 預算實耗 / 上限 |
| :--- | :--- | :---: | :--- | :--- | :--- | :--- |
| **1A-demo**（OAuth） | `gxr_01m8jdp90c7xa810sg` | `COMPLETED` | `oauth` / `openai` / `gpt-6.2-astra`：7 root threads / 7 turns / `863,460` tok（含 2 子代理 `142,997` tok） | 2 個 `v2` 子代理（`01a224dd-d58f...`, `01a224e1-2737...`），均 `=1` | `gxj_01m8jdppjt8yx185x7`, `gxj_01m8jdpprfxyqx5rsb`, `gxj_01m8jdwmpz3nhwefjm`, `gxj_01m8jdwmwhv48ean53` | `7/128` calls, `1.01M` tok |
| **1A-tl1a**（OAuth） | `gxr_01m8je3182g44vcj9b` / `gxr_01m8je3jngsxphbrj7` | `COMPLETED` | `oauth` / `openai` / `gpt-6.2-astra`：4 root threads / 4 turns / `905,181` tok（含子代理總帳） | 3 個 `v2` 子代理（`01a224e2-00c9...`, `01a224e8-4a74...`, `01a224f9-2f2d...`），均 `=1` | `gxj_01m8je3j1s7crj7t1q`, `gxj_01m8je65h4qf6kcmvt`, `gxj_01m8je65mqctascwms`, `gxj_01m8je65rj77bshhw1`, `gxj_01m8je7at3j8vkmjzj` | `5/128` calls, `1.10M/3M` tok |
| **1B-demo**（Kimi） | `gxr_01m8jg3f060ccb5akr` | `COMPLETED` | `kimi` / `kimi` / `k3.1-pro`：7 threads / 7 turns / `428,767` tok | *(無委派子代理)* | `gxj_01m8jg3z4jy43trw1k`, `gxj_01m8jg3za7ksr1mng5`, `gxj_01m8jg69q7f6zkhyqx`, `gxj_01m8jg8h5r15ae2t0k` | `7/128` calls, `428,767` tok |
| **1B-tl1a**（Kimi） | `gxr_01m8jgaqeartsyfstg` / `gxr_01m8jgbcbzs9k6mvmv` | `COMPLETED` | `kimi` / `kimi` / `k3.1-pro`：4 threads / 4 turns / `922,203` tok | *(無委派子代理)* | `gxj_01m8jgbbqmd8t5z723`, `gxj_01m8jgds2z3m68m5x1`, `gxj_01m8jgds6fn09b4k0d`, `gxj_01m8jgezqnjj8w35pp` | `4/128` calls, `922,203` tok |
| **1B-Goal Clean**（Kimi ＋ `v1` 子代理 ＋ `stop/resume`） | `gxr_01m8maw5kp2qft9ya2` | **`CLOSED`** | `kimi` / `kimi` / `k3.1-pro`：9 root threads（4 planner + 5 researcher）/ 9 turns / `1,591,928` tok ＋ 子代理 `12,558` tok | **2 個 Kimi `v1` 原生子代理**（`01a228ae-40e2-7e83-8298-bc87fc793bc3`, `01a228b1-0a60-7db3-89d0-ccb74489023e`），均 `=1` | `gxj_01m8mb32h6fvw9vmf4`（`deposited-polymer-record-qc`）<br>`gxj_01m8mb53hffmz46z7n`（`macrocycle-target-prep`） | `12/80` calls, `1.80M/25M` tok；2 模組均 `LEAD_ADOPTED` |
| **1C-Mode-A Clean**（雙池混編 ＋ Pinned Handoff ＋ 雙池 `stop/resume`） | `gxr_01m8mc7wahxdw0k8nz` | **`CLOSED`** | **`kimi`**（5 planner + 2 executor）：7 threads / 7 turns / `994,175` tok<br>**`oauth`**（2 researcher）：2 threads / 2 turns / `316,757` tok | *(雙池跨模組交接，含 `forbidden_residues_count=3` 與活躍假說)* | `gxj_01m8mcc8vh0kjvqt23`（OAuth `macrocycle-target-prep`）<br>`gxj_01m8mcm2v6p7q1mpwb`（Kimi `macrocycle-stage1-filter`） | `11/80` calls, `1.44M/30M` tok；OAuth 與 Kimi 各 1 模組均 `LEAD_ADOPTED` |

---

## 9. Level 2 雙終極軌道實戰清冊（Track 2A 全程 Kimi vs. Track 2B 雙池模式 A）

### 9.1 執行、雙腦歸因與 Gate 11 獨立審計總表

| 維度 | Track 2A — 全程 Kimi（IsPETase `6EQE`） | Track 2B — 雙池模式 A（TL1A 同源三聚體 `2RE9`） |
| :--- | :--- | :--- |
| **Run ID** | `gxr_01m8k6ebrbd172kcge` | `gxr_01m8m0v9ra5j1d9tef` |
| **Goal 狀態與結案類型** | `CLOSED`（`SCIENTIFIC_COMPLETION` / fail-closed 拒收） | `CLOSED`（`SCIENTIFIC_COMPLETION` / fail-closed 拒收） |
| **Pool / Provider / Model 歸因** | **`kimi` / `kimi` / `k3.1-pro`**：28 threads（24 planner + 3 executor + 1 main）、34 turns、299 responses、`15,247,681` attributed tokens | **`kimi` / `kimi` / `k3.1-pro`**（Lead + 計算設計）：19 threads（13 planner + 6 executor）、19 turns、211 responses、`10,672,381` tok<br>**`oauth` / `openai` / `gpt-6.2-astra`**（文獻/結構解析 + 獨立審計）：15 threads（11 researcher + 4 evidence_reviewer）、15 turns、223 responses、`17,470,719` tok |
| **三態報告交接（`p0_report_handoffs`）** | 1 模組（Kimi `compute_design`）`LEAD_ADOPTED` | 5 模組（2 OAuth `science_analysis` + 1 Kimi `compute_design` + 2 OAuth `evidence_audit`）全數 `LEAD_ADOPTED` |
| **預算實耗 / 上限** | `53/100` api_calls、`16.49M/80M` tokens、`3/5` gpu_jobs、`9/100` gpu_min、`8/30` jobs、`360/28800` cpu_s | `38/120` api_calls、`29.02M/90M` tokens、`2/5` gpu_jobs、`5/100` gpu_min、`15/30` jobs、`249/36000` cpu_s |
| **Gate 11 獨立審計（`audit_macrocycle_capstone.py`）** | **`PASS = True`**（130/130 SHA-256 一致、`unverified_completed_turns = 0`） | **`PASS = True`**（180/180 SHA-256 一致、`unverified_completed_turns = 0`） |
| **保存之無答案 Recipe** | `ispetase-cyclic-macrocycle-end-to-end@1.0.0`<br>digest: `9f1e8390ca617ddd670967468a8d4f4c8426e73a0da92743b76a2773dbea30e3` | 跨工作區複用已於第 9.4 節單獨實證（`6EQE → 2RE9`） |

### 9.2 雙軌道完整 GPU / CPU Job ID 清單

- **Track 2A（8/8 `SUCCEEDED`）**：
  - Target Prep（CPU）：`gxj_01m8k75v9v29v8e1cv`, `gxj_01m8k86j79172ngxjn`, `gxj_01m8kbxsqh1sqcjtm7`
  - BoltzGen Generate（GPU `gx-boltzgen`）：`gxj_01m8kdfekpn06snknt`（seed 1010）, `gxj_01m8kdff6y5w9sprf8`（seed 1414）
  - Stage-1 Filter（CPU）：`gxj_01m8kdqmxr07amavv7`, `gxj_01m8ke0271n9w1zn50`
  - Stage-2 Boltz-2 Co-fold（GPU `boltz2_latest`）：`gxj_01m8kfjqrqmsk46xmw`
- **Track 2B（14 `SUCCEEDED` ＋ 1 早期文獻檢索失敗重試成功）**：
  - Literature & Target Prep（CPU）：`gxj_01m8m19myxn4g820nj`, `gxj_01m8m1c62pgemgbkjp`（`literature-original` 首次 `FAILED`, 隨即由 `gxj_01m8m1jash8ek21x7m` `SUCCEEDED`）, `gxj_01m8m1c69gbs2c2edf`, `gxj_01m8m1g3abg5yb1vy5`, `gxj_01m8m1ggkfyrh23qtb`, `gxj_01m8m1h5dev1820e4t`, `gxj_01m8m1vtnr7ea5c4s9`, `gxj_01m8m1z8mq9h8b249f`
  - BoltzGen Generate（GPU `gx-boltzgen`）：`gxj_01m8m2dvstrqq52fyj`（seed 20261129）
  - Stage-1 Filter（CPU）：`gxj_01m8m2pkvmhjenwrz7`, `gxj_01m8m2pm3r7hkf6mqm`, `gxj_01m8m2pmbdkqbpp9g7`, `gxj_01m8m2pmk773dhkv90`
  - Stage-2 Boltz-2 Co-fold（GPU `boltz2_latest`）：`gxj_01m8m2qs5cqnegg7pm`

### 9.3 生成環肽候選完整物理指標清冊

#### Track 2A：IsPETase `6EQE`（保護催化三聯體 `A:160 SER / A:206 ASP / A:237 HIS >= 4.0 Å`；遠端熱點 `A:285–290`）

| 批次 / Seed | 候選 ID | 序列（長度） | Duval 規範鍵 | 生成閉環鍵長 (Å) | 生成期禁區最小距離 (Å) | Stage-1 判決 | Stage-2 Boltz-2 複折處置 |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :--- |
| `gxj_01m8kdfekpn06snknt` (`1010`) | `boltzgen-000` | `TVTVNGVTVRTPTG` (14) | `head_tail:GTVTVNGVTVRTPT` | `1.3304` | `18.1910` | **PASS** | **FAIL-CLOSED 拒收**（見下表） |
| `gxj_01m8kdfekpn06snknt` (`1010`) | `boltzgen-001` | `TVPIPGGTLTVNGT` (14) | `head_tail:GGTLTVNGTTVPIP` | `1.3434` | `18.2427` | 未送測 | — |
| `gxj_01m8kdfekpn06snknt` (`1010`) | `boltzgen-002` | `NGLPHPITGKPGAT` (14) | `head_tail:ATNGLPHPITGKPG` | `1.3349` | `23.4958` | 未送測 | — |
| `gxj_01m8kdfekpn06snknt` (`1010`) | `boltzgen-003` | `AGTETVNGKTVKIP` (14) | `head_tail:AGTETVNGKTVKIP` | `1.3139` | `18.2234` | 未送測 | — |
| `gxj_01m8kdff6y5w9sprf8` (`1414`) | `boltzgen-000` | `TEDGIILPDGRA` (12) | `head_tail:ATEDGIILPDGR` | `1.3380` | `21.1934` | **PASS** | 未送測 |
| `gxj_01m8kdff6y5w9sprf8` (`1414`) | `boltzgen-001` | `TGPGTPIPGFKL` (12) | `head_tail:FKLTGPGTPIPG` | `1.3386` | `20.0678` | 未送測 | — |
| `gxj_01m8kdff6y5w9sprf8` (`1414`) | `boltzgen-002` | `MGDTTWGTTPTG` (12) | `head_tail:DTTWGTTPTGMG` | `1.3035` | `20.2328` | 未送測 | — |
| `gxj_01m8kdff6y5w9sprf8` (`1414`) | `boltzgen-003` | `ATGVGTTEVLET` (12) | `head_tail:ATGVGTTEVLET` | `1.3212` | `20.0447` | 未送測 | — |

#### Track 2B：TL1A 同源三聚體 `2RE9` A/B/C（492 aa、387 個禁區殘基 `>= 4.0 Å`；鏈 A 熱點 `A:34–37`）

| 批次 / Seed | 候選 ID | 序列（長度） | Duval 規範鍵 | 生成閉環鍵長 (Å) | 生成期禁區最小距離 (Å) | Stage-1 判決 | Stage-2 Boltz-2 複折處置 |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :--- |
| `gxj_01m8m2dvstrqq52fyj` (`20261129`) | `boltzgen-000` | `KVNGKWVEINGTIV` (14) | `head_tail:EINGTIVKVNGKWV` | `1.3110` | `4.5355` | **PASS** | 未送測 |
| `gxj_01m8m2dvstrqq52fyj` (`20261129`) | `boltzgen-001` | `ETFDAKGNVDFTNG` (14) | `head_tail:AKGNVDFTNGETFD` | `1.3144` | `4.0303` | **PASS** | 未送測 |
| `gxj_01m8m2dvstrqq52fyj` (`20261129`) | `boltzgen-002` | `NIETGEVDEVTGEG` (14) | `head_tail:DEVTGEGNIETGEV` | `1.3199` | **`3.9997`** | **FAIL（嚴格未進位誠實拒收）** | — |
| `gxj_01m8m2dvstrqq52fyj` (`20261129`) | `boltzgen-003` | `TGWVRVGDRLVKTP` (14) | `head_tail:DRLVKTPTGWVRVG` | `1.3398` | `4.8493` | **PASS** | **FAIL-CLOSED 拒收**（見下表） |

#### 雙軌 Stage-2 正交 Boltz-2 複折實測指標（`cyclic: true`, `msa: empty`, `use_potentials: true`）

| 指標 | Track 2A（`TVTVNGVTVRTPTG` / `gxj_01m8kfjqrqmsk46xmw`） | Track 2B（`TGWVRVGDRLVKTP` / `gxj_01m8m2qs5cqnegg7pm`） |
| :--- | :---: | :---: |
| `post_refold_closure_bond_angstrom` | `1.3010 Å`（`post_refold_closed = true`，`_struct_conn` 已寫入） | `1.3226 Å`（`post_refold_closed = true`，`_struct_conn` 已寫入） |
| `binder_backbone_rmsd_angstrom`（環本體保形） | `0.5367 Å` | `0.3562 Å` |
| `complex_binder_pose_rmsd_angstrom`（對齊靶標後漂移） | **`33.2917 Å`** | **`43.3501 Å`** |
| `binder_mean_plddt` / `complex_plddt` | `48.47` / `57.29` | `51.62` / `59.06` |
| `iptm` / `ptm` / `mean_ipae_angstrom` | `0.4601` / `0.7471` / `17.5640 Å` | `0.2401` / `0.4492` / `24.8144 Å` |
| `delta_sasa_angstrom2` | `1096.85 Å²` | `821.29 Å²` |
| `hotspot_coverage_fraction` | **`0.0`**（0/6 熱點接觸） | **`0.0`**（0/4 熱點接觸） |
| `post_refold_min_forbidden_clearance_angstrom` | **`2.6724 Å`**（`< 4.0 Å`，侵入 `A:237 HIS`） | **`2.5861 Å`**（`< 4.0 Å`，侵入禁區殘基） |
| **綜合科學處置** | **計算結構未通過（FAIL-CLOSED 拒收）**；僅為計算幾何結論，不推斷任何濕實驗親和力或活性 | **計算結構未通過（FAIL-CLOSED 拒收）**；僅為計算幾何結論，不推斷任何濕實驗親和力或活性 |

### 9.4 跨工作區無答案 Recipe 複用驗證（`6EQE → 2RE9`）

於獨立隔離目錄 `/tmp/gx-recipe-reuse-verify` 驗證完整跨工作區鏈路：
1. 源工作區 `rt-source-6eqe`（Run `gxr_01m8maregn5zxkx70z`，Job `gxj_01m8marfr0thajtpw3`）在 IsPETase `6EQE` 保存無答案配方 `universal-stage1-target-prep@1.0.0`（digest `610cc1ccc97184a980ec731d532e6041fde93c9882eef2ee2b114e42f45a4661`），匯出為 `gx.portable-recipe/1`。
2. 全新工作區 `rt-target-2re9`（Run `gxr_01m8marfa52e5brm0v`）匯入配方、經目錄檢索發現，並透過 `gx_instantiate_recipe` 直接套用於新靶點 TL1A `2RE9`，執行純 CPU 任務 `gxj_01m8marh251pvzb2fd` 一次成功（`SUCCEEDED, exit_code = 0`）。

---

## 10. 雙軌 Stage-2 `CLOSED`（Fail-Closed）的深度歸因

| 歸因類型 | 是否為原因？ | 關鍵事實 |
| :--- | :---: | :--- |
| **Harness 系統失敗** | **否** | 雙池路由、排程租約、三態交接、SHA-256 校驗（130/130 & 180/180）與預算帳本零異常；兩軌預算遠未耗盡（2A 用 `3/5` GPU job；2B 用 `2/5` GPU job），皆為正常 `SCIENTIFIC_COMPLETION` 結案。 |
| **模型調用／執行失敗** | **否** | BoltzGen 與 Boltz-2 GPU 任務皆 `exit_code = 0`；產出結構共價閉環完整，且 Boltz-2 成功維持大環本體折疊（環骨架 RMSD 僅 `0.36–0.54 Å`）。 |
| **方法產出未過關＋依題面誠實結題** | **是** | 1) 單批僅生成 `num_designs = 4` 且僅抽測 1 個進 Stage-2；2) `boltzgen_macrocycle.py` 刻意僅跑 `design` + `inverse_folding`（未做 BoltzGen 內部 `folding/filtering` 側鏈預篩），避免循環自證；3) `boltz2_cofold_eval.py` 採嚴格離線無 MSA（`msa: empty`）盲複折，淺表遠端熱點在無約束下易飄入天然深溝（`6EQE` 催化裂溝）或高佔比禁區（`2RE9` 387/492 殘基為禁區）；4) 兩份 Goal 定義的是端到端管線與誠實證偽驗證，Run Lead 在完整審計與拒收後依法結題，展現了 Harness 的防幻覺與 fail-closed 科學誠信。 |
