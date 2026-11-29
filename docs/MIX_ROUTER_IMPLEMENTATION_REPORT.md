# GX 雙池三模式路由與通用大環插件 — 工程實施、代碼改動與架構解讀專報

> **報告用途**：專門回答「**大體實施了什麼、依據什麼設計、實現了哪些藍圖目標、Harness 層改了什麼、Science 層改了什麼、每個功能具體改在哪些檔案與函數裡**」。
> **配套實跑驗收數據清冊**：[MIX_ROUTER_LIVE_ACCEPTANCE_REPORT.md](./MIX_ROUTER_LIVE_ACCEPTANCE_REPORT.md)
> **底層架構設計規格**：[DUAL_POOL_AND_MODE_A_DESIGN.md](./DUAL_POOL_AND_MODE_A_DESIGN.md)
> **原始需求藍圖**：`gx-science/mix-router.md`

---

## 一、大體實施了什麼？（全局鳥瞰）

一句話總結：在不破壞 GX-H 原有預設 OAuth 單池工作流與 `CONTRACT_SHA` 的前提下，我們把原本**單一 OAuth 模型池**的控制面改造為**物理隔離的雙池三模式同構架構（`oauth` / `kimi` / `mode-a`）**，補齊跨異構大模型協作所需的**五維連續性（5D Continuity）與雙廠商驗簽計量**，並在其上構建了一套**零靶點白名單、100% 離線可複現的四階段通用大環設計插件＋領域 Skill 體系**與**獨立只讀審計工具**，最終在完整版（`science/multi-workflow`）與精簡版（`integration/science-assets`）雙分支乾淨交付並推送至 GitHub。

從體量上看，完整版共新增／修改 **57 個檔案（`+12,676 / -357` 行）**，劃分為兩大層面：

```mermaid
flowchart TB
    BP["藍圖依據: gx-science/mix-router.md"] --> H["Harness 控制面層 (24 個 Python + 1 SQL + 4 配置)"]
    BP --> S["Science 科學能力層 (5 套通用大環套件 + 4 科學配置 + 獨立審計)"]

    H --> H1["雙 CODEX_HOME 物理隔離池<br/>pools.py / host_policy.py"]
    H --> H2["三模式開關與持久化席位路由<br/>cli.py / profiles.py / seat_routing.py / SQL"]
    H --> H3["跨腦 5D 連續性<br/>Pinned Handoff / 三態交接 / stop-resume"]
    H --> H4["多廠商計量與 Kimi v1 子代理<br/>metering.py / root_delivery.py / roots.py"]

    S --> S1["環境與權重掛載<br/>gx-boltzgen / boltz2_latest / design_screen"]
    S --> S2["四階段通用大環插件<br/>target-prep -> boltzgen -> stage1 -> boltz2"]
    S --> S3["領域知識 Skill<br/>macrocycle-design-playbook"]
    S --> S4["零耦合獨立審計與複用<br/>audit_macrocycle_capstone.py / recipe_reuse.py"]
```

---

## 二、依據什麼實施的？（設計依據、硬約束與核心取捨）

所有工程改造直接依據以下 **3 類權威來源**：

1. **主藍圖文件 `gx-science/mix-router.md`**（第一部分架構規劃 ＋ 第二部分零～六章主施工指令 ＋ 12 項強制退出門禁）：
   - 明確要求採用**同構雙池 Codex app-server**（而非把 Kimi 硬塞成非 Codex 外部 HTTP 腳本），使 Kimi 與 OAuth 在同一套 GX 控制面下共用事件流、工具呼叫、租約、報告交接、預算帳本與中斷重啟語義。
   - 明確要求保留預設 `--brain-mode oauth` 零退化（原 `CONTRACT_SHA` 與既有歷史回歸全綠），透過顯式 `--brain-mode {oauth,kimi,mode-a}` 切換。
   - 明確要求 **Mode A（混編模式）** 的分工：高性價比高吞吐的 **Kimi (`k3.1-pro`)** 承擔 Run Lead 與計算設計模組；高推理精度的 **OAuth (`gpt-6.2-astra`)** 承擔前期文獻／靶點結構解析與末期只讀證據審計。
   - 明確要求大環插件**零靶點白名單**（不得寫死 `6EQE`、`2RE9`、`6BEN` 等任何特定蛋白），必須以統一 `gx.target_spec/1` 與 `gx.candidate_cohort/1` 契約服務任意蛋白。
2. **GX-H v6.2 既有內核架構與契約**：
   - 既有的 `p0_roots`、`v62_modules`、`v6_branches`、`budgets`、`p0_response_attribution`、`p0_native_child_meters` 資料庫結構與 `gx-p0` CLI／Coordinator／Driver 狀態機；我們採取**純增量向後相容遷移（Additive Migration）**，舊資料庫與舊測試完全不受影響。
3. **實網聯調與硬體站點真實約束（實證驅動修正）**：
   - **為什麼 Kimi 池切用 `multi_agent_version = "v1"` 而 OAuth 池維持 `v2`？** 實網測試發現 Kimi `/v1/responses` 接口會拒絕 Codex `multi_agent_v2` 的 OpenAI 專屬 `agent_message` 結構，但完全相容 `v1`（`CollabAgentToolCall`）。因此按池隔離版本，既讓 Kimi 原生子代理跑通且完成計量驗簽（`metadata_verified = 1`），又完全不觸碰 OAuth 的 `v2` 行為。
   - **為什麼 `Pinned Handoff Header` 上限從 32 KB 調到 256 KB 且改採最新優先？** 在 492 aa 的 TL1A 同源三聚體（`2RE9`）實戰中，完整多鏈 `TargetSpec` 體積超過 32 KB，舊邏輯會直接跳過大檔或被早期空草稿蓋寫，導致下游異構腦拿不到完整禁區數與熱點約束。
   - **為什麼 BoltzGen 插件設定短 `TMPDIR < 70` 字元且只跑 `design` + `inverse_folding`？** 一方面防止長路徑觸發 PyTorch DataLoader `AF_UNIX sun_path` 溢位；另一方面刻意跳過 BoltzGen 內部自折疊排序，將正交驗證權完全交給獨立的 Stage-2 Boltz-2（`boltz2_latest`），杜絕「同源模型自產自銷」。

---

## 三、Harness 層到底改了什麼？（精確到檔案、類、函數與 SQL 表）

Harness 層改動全部集中在 `gx-h/gx_core/` 與 `gx-h/config/profiles/`，依職責分為 **6 個子系統**：

### 3.1 物理隔離的雙 `CODEX_HOME` 進程池

| 檔案 | 性質 | 關鍵函數 / 符號 | 具體改了什麼 |
| :--- | :---: | :--- | :--- |
| [gx-h/gx_core/p0/pools.py](../gx-h/gx_core/p0/pools.py) | **新增 (+688 行)** | `pool_for_provider`, `pool_home`, `ensure_pool_home`, `_kimi_catalog_document`, `_kimi_config_toml`, `pool_env`, `pool_codex_config`, `normalize_kimi_model`, `map_effort_for_provider`, `normalize_dynamic_tools_for_pool` | 1. 為 `oauth` 與 `kimi` 分配完全隔離的 `CODEX_HOME`（`codex_home_oauth` / `codex_home_kimi`），各自寫入原子化 `config.toml` 與離線 Kimi 模型目錄（`kimi_model_catalog.json`）。<br>2. Kimi 池走 OpenAI Responses 協議（`wire_api = "responses"`），自動正規化動態工具 JSON Schema 以相容 Kimi API，並僅為 Kimi 池設定 `multi_agent_version = "v1"`。<br>3. 隔離憑證來源：Kimi 僅讀專屬環境變數，OAuth 僅用 `oauth` 池內 `auth.json`，嚴格禁止觸碰宿主全域 `~/.codex`。 |
| `gx-h/gx_core/p0/deployment.py`（完整版） | **修改 (+399 行)** | `_kimi_pool_status`, `_doctor`, `_login`, `_login_state`, `_run`, `_local_profiles`, `_saved_profiles`, `add_commands` | 在 `gx-p0 doctor` / `login` / `run` 接入雙池健康檢查與 `--brain-mode` 支援，獨立診斷 OAuth 登入態與 Kimi API Key 可用性。 |
| [gx-h/gx_core/hostobs/host_policy.py](../gx-h/gx_core/hostobs/host_policy.py) | **修改 (+68 行)** | `p0_host`, `p0_policy` | 放行雙池隔離目錄與受控 provider 環境變數，同時鎖死全域 `~/.codex` 隔離策略。 |
| [acceptance/science_plugins/test_no_global_codex.py](../acceptance/science_plugins/test_no_global_codex.py) | **修改 (+7 行)** | 測試案例更新 | 驗證雙池模式下依然零讀取、零寫入全域 `~/.codex`。 |

### 3.2 三模式顯式開關與 Profile 體系

| 檔案 | 性質 | 關鍵函數 / 欄位 | 具體改了什麼 |
| :--- | :---: | :--- | :--- |
| [gx-h/config/profiles/oauth-default.json](../gx-h/config/profiles/oauth-default.json) | **新增 (+58 行)** | `oauth` 單池規則 | 鎖定預設模式行為：`openai` / `gpt-6.2-astra` / `multi_agent v2`。 |
| [gx-h/config/profiles/kimi-full.json](../gx-h/config/profiles/kimi-full.json) | **新增 (+116 行)** | `kimi` 單池規則 + `run_lead`/`main` `multi_agent: true` | 全程 Kimi（`kimi` / `k3.1-pro` / `multi_agent v1`），所有席位路由至 Kimi 池。 |
| [gx-h/config/profiles/hybrid-mode-a.json](../gx-h/config/profiles/hybrid-mode-a.json) | **新增 (+151 行)** | `seat_rules` 分池映射 | 定義 Mode A 混編規則：`run_lead` / `compute_design` → `kimi` 池；`science_analysis`（文獻、結構 QC、靶點製備）/ `evidence_audit`（獨立只讀審計）→ `oauth` 池。 |
| [gx-h/gx_core/p0/profiles.py](../gx-h/gx_core/p0/profiles.py) | **修改 (+255 行)** | `selection_scope`, `active_brain_mode`, `active_model_profile`, `active_state_dir`, `_load_profile_file`, `_merge_profiles`, `project_seat_rules`, `role_profile`, `effort_for`, `app_server_argv`, `codex_config` | 實作三模式 Profile 載入、合併、按角色解析模型與推理強度（`effort_for`）、以及按 `provider` 生成對應 app-server 啟動參數。 |
| [gx-h/gx_core/p0/cli.py](../gx-h/gx_core/p0/cli.py) / [coordinator.py](../gx-h/gx_core/p0/coordinator.py) / [driver.py](../gx-h/gx_core/p0/driver.py) | **修改 (+72 行)** | `cli.main`, `cli.execute`, `coordinator.queue_start`, `coordinator.drain_starts`, `Driver` | 新增 `--brain-mode {oauth,kimi,mode-a}` 與 `--model-profile` 參數，將腦模式透傳至協調器啟動隊列與驅動迴圈。 |

### 3.3 持久化席位路由與 SQLite Schema 增量遷移

| 檔案 | 性質 | 關鍵表 / 函數 | 具體改了什麼 |
| :--- | :---: | :--- | :--- |
| [gx-h/gx_core/p0/zzzzzzzzzzz_dual_pool_seats.sql](../gx-h/gx_core/p0/zzzzzzzzzzz_dual_pool_seats.sql) | **新增 (+70 行)** | `ALTER TABLE p0_roots` + 4 張新表：`p0_scope_seats`、`p0_task_seats`、`p0_report_handoffs`、`p0_report_handoff_transitions` | 1. 在 `p0_roots` 新增 `pool_id`、`seat_category` 欄位。<br>2. 持久化每個 scope 與 task 所綁定的 `pool_id / model_provider / model / reasoning_effort / seat_category / role / multi_agent`，保證中斷重啟後席位不漂移。<br>3. 建立三態報告交接表與狀態轉移審計日誌表（`CHECK(state IN ('REPORT_DELIVERED','LEAD_READ','LEAD_ADOPTED'))`）。 |
| [gx-h/gx_core/p0/seat_routing.py](../gx-h/gx_core/p0/seat_routing.py) | **新增 (+1,071 行)** | `resolve_and_persist_scope_seat`, `persist_scope_seat`, `load_scope_seat`, `persist_task_seat`, `seat_for_task`, `seats_by_pool`, `classify_seat_category`（於 `pools.py`） | 依據模組職責、宣告能力（是否屬於計算設計能力如 BoltzGen / Boltz-2 / Stage-1 Filter）與 Profile 的 `seat_rules`，決定該模組應綁定 `kimi` 還是 `oauth` 池並一次寫死至 SQLite。 |
| [gx-h/gx_core/p0/v62_modules.py](../gx-h/gx_core/p0/v62_modules.py) / [v6_native.py](../gx-h/gx_core/p0/v6_native.py) / [v6_goal.py](../gx-h/gx_core/p0/v6_goal.py) / [v6_delegation.py](../gx-h/gx_core/p0/v6_delegation.py) | **修改 (+202 行)** | `v62_modules.prepare_open`, `commit_open`, `_new_task`, `_brief`; `v6_native._open_tool_with_seat`, `tool_specs`; `v6_goal.persist_brief` | 在 Run Lead 呼叫委派工具開啟子模組時，暴露顯式席位欄位並自動寫入 `p0_scope_seats` / `p0_task_seats`；確保每個模組從誕生那一刻起即鎖定對應腦池。 |

### 3.4 五維跨腦連續性（5D Continuity）實作

| 連續性維度 | 核心檔案與函數 | 具體改動與機制 |
| :--- | :--- | :--- |
| **維度 1：Pinned Handoff Header**（跨腦剛性約束透傳） | [seat_routing.py](../gx-h/gx_core/p0/seat_routing.py)（`_scan_constraints`, `_compact_value`, `_is_empty_constraint`）、[v62_lead.py](../gx-h/gx_core/p0/v62_lead.py)（`attach_pinned_handoff_header`, `_pack_pinned_header`）、[v62_modules.py](../gx-h/gx_core/p0/v62_modules.py)（`_brief`） | 自動掃描已採納產物（JSON 上限 `256 KB`、**最新產物優先**）與 `v6_branches` 活躍假說，將 `TargetSpec` 路徑、SHA-256、`forbidden_residues_count`、`hotspot_residues_count`、`forbidden_clearance_angstrom` 及 `active_hypotheses` 壓縮注入跨腦 Brief 頂部，避免異構腦遺失上游硬約束。 |
| **維度 2：三態報告交接狀態機** | [seat_routing.py](../gx-h/gx_core/p0/seat_routing.py)（`record_report_delivered`, `update_wake_event`, `record_lead_read`, `record_lead_adopted`）、[v62_reports.py](../gx-h/gx_core/p0/v62_reports.py)（`commit_report`, `_wake`）、[roots.py](../gx-h/gx_core/p0/roots.py)（`_record_lead_report_read`）、[v6_decisions.py](../gx-h/gx_core/p0/v6_decisions.py)（`commit`） | 強制追蹤每份子模組報告的完整生命週期：`REPORT_DELIVERED`（模組提交報告＋喚醒 Lead）→ `LEAD_READ`（Lead 實際透過工具讀取報告 artifact）→ `LEAD_ADOPTED`（Lead 透過研究決策正式採納），杜絕跨腦「已回報但 Lead 沒讀就結案」。 |
| **維度 3：按池雙進程多工與 `stop/resume` 續跑** | [roots.py](../gx-h/gx_core/p0/roots.py)（`_client_for`, `_request_pool`, `pool_for_thread`, `read_fds`, `_close_all_clients`）、[terminal_products.py](../gx-h/gx_core/p0/terminal_products.py)（`_pool_for_thread`, `_client_for`, `_retire`）、[activity.py](../gx-h/gx_core/p0/activity.py) | `Roots` 管理器從單一 app-server client 升級為**按 `pool_id` 索引的多 client 池**（可同時驅動 `oauth` 與 `kimi` 兩個 app-server 並多路監聽 `read_fds`）；執行 `stop` 停機後再 `resume`，依 `p0_roots.pool_id` 與 `thread_id` 精準向各自所屬池發送 `thread/resume`，保留所有原線程上下文。 |
| **維度 4：跨池統一預算帳本** | [v6_costs.py](../gx-h/gx_core/p0/v6_costs.py)、[metering.py](../gx-h/gx_core/p0/metering.py)、[limits.json](../gx-h/config/limits.json) | 雙池 Token、API Call、GPU Job/Minutes、CPU Seconds 全數彙整進同一張 `budgets` 根表，同時在 `metering._by_provider` 保留按廠商拆帳明細；`limits.json` 新增 `native_provider.parallel_turns.kimi = 6` 與標準 GPU 預算配額（`gpu_jobs: 5, gpu_minutes: 100`）。 |
| **維度 5：多廠商 `VERIFIED` 驗簽與零假通過** | [research_routes.py](../gx-h/gx_core/p0/research_routes.py)（`_is_loopback_provider`, `_is_real_provider`, `_find_rollout`, `_turns`）、[research.py](../gx-h/gx_core/p0/research.py)、[research_status.py](../gx-h/gx_core/p0/research_status.py)、[response_attribution.py](../gx-h/gx_core/p0/response_attribution.py) | Rollout 掃描同步支援 `codex_home_oauth` 與 `codex_home_kimi` 雙目錄；匯出與狀態報告明確區分 `VERIFIED (provider=openai)` 與 `VERIFIED (provider=kimi)`，嚴格拒絕未驗證的 loopback 或空轉回合混充通過。 |

### 3.5 Kimi 原生子代理（`v1` `CollabAgentToolCall`）計量閉環

- **[root_delivery.py](../gx-h/gx_core/p0/root_delivery.py)**（`RootDelivery.observe_descendant`）＋ **[roots.py](../gx-h/gx_core/p0/roots.py)**（`_verify_child_reads`）：
  - 原先僅辨識 Codex `multi_agent_v2` 的子代理事件；本次擴充對 `v1` `CollabAgentToolCall` 子線程的識別、父子關聯綁定、跨池 rollout 驗證與 Token 結算，將 Kimi 原生子代理完整寫入 `p0_native_child_meters`（`metadata_verified = 1`）與 `p0_native_child_usage`，並計入總預算。

---

## 四、Science 層到底改了什麼？（環境、安全策略、通用大環套件與獨立審計）

Science 層改動集中在 `gx-h/config/science_*.json`、`gx-h/plugins/installed/` 與 `acceptance/science_*`，全部遵循**零靶點白名單、100% 離線可複現、嚴格 fail-closed 物理校驗**原則：

### 4.1 科學環境、權重掛載、白名單與生物安全門檻（`gx-h/config/`）

| 配置檔 | 具體改了什麼 |
| :--- | :--- |
| [gx-h/config/science_environments.json](../gx-h/config/science_environments.json) | 1. 新增離線權重掛載 `science-weights/boltzgen`（校驗 4 個離線 checkpoint：`boltzgen1_diverse.ckpt`、`boltzgen1_ifold.ckpt`、`boltz2_conf_final.ckpt`、`boltz2_aff.ckpt`）。<br>2. 註冊 Conda GPU 環境 **`gx-boltzgen`**（歸屬 `macrocycle_design`、`binder_design` 家族），與既有的正交複折環境 **`boltz2_latest`** 嚴格隔離。 |
| [gx-h/config/science_site_access.json](../gx-h/config/science_site_access.json) | 新增 `macrocycle_design` 站點能力組，註冊 5 項大環能力（`macrocycle-target-prep@1`、`macrocycle-boltzgen-generate@1`、`macrocycle-stage1-filter@1`、`macrocycle-boltz2-cofold-eval@1`、`macrocycle-closure-check@1`）。 |
| [gx-h/config/workflow_packages.json](../gx-h/config/workflow_packages.json) | 鎖定 5 個新套件的目錄 SHA-256 校驗碼，並於 `packages` 下新增 `macrocycle_design` 套件組。 |
| [gx-h/config/design_screen.json](../gx-h/config/design_screen.json) | 補充生物安全篩選條目 `enzyme_active_site_scaffold`（保護對酶催化活性中心進行從頭骨架改造的安全邊界）。 |

### 4.2 五套全靶點通用大環插件＋知識 Skill（`gx-h/plugins/installed/`）

所有插件均包含完整的 `gx_plugin.json`、`plugin.py`、`methods/*.json`（嚴格宣告輸入輸出 Schema 與確定性 `metric_specs` 索引）及自包含執行腳本：

| 套件 ID（版本 `1.0.0`） | 能力 ID / 運行環境 | 核心腳本與行數 | 實作的科學算法與 Fail-Closed 契約 |
| :--- | :--- | :--- | :--- |
| **`org.gx.macrocycle-target-prep`** | `macrocycle-target-prep@1`<br>（CPU `control-plane-python`） | [target_prep.py](../gx-h/plugins/installed/org.gx.macrocycle-target-prep/1.0.0/job-scripts/target_prep.py)（1,503 行） | 1. 解析任意蛋白 mmCIF / PDB（單體或多聚體，如 492 aa 同源三聚體），去除水分子與雜質、保留完整目標鏈與主鏈非標準殘基。<br>2. 建立精確的 `author ↔ label` 殘基編號對照表（crosswalk），檢查跳號與預期胺基酸身份，不符即 fail-closed 拒收。<br>3. 驗證熱點（`hotspot_residues`）與禁區（`forbidden_residues`）存在於結構中且無衝突，輸出標準 `gx.target_spec/1` 與乾淨座標檔。 |
| **`org.gx.macrocycle-boltzgen`** | `macrocycle-boltzgen-generate@1`<br>（GPU `gx-boltzgen`） | [boltzgen_macrocycle.py](../gx-h/plugins/installed/org.gx.macrocycle-boltzgen/1.0.0/job-scripts/boltzgen_macrocycle.py)（1,196 行） | 1. 強制校驗 `target_spec.screening.decision == "permitted"` 與 4 個離線權重皆存在。<br>2. 自動生成 BoltzGen YAML（目標蛋白 file 放第一位附 `binding`/`not_binding` 約束，環肽 protein 放第二位附 `cyclic: true`），建立 `<70` 字元短 `TMPDIR` 離線呼叫 `boltzgen run --protocol peptide-anything --steps design inverse_folding`。<br>3. 實測每個生成設計的頭尾醯胺鍵 `C_last–N_first`，**僅在 `1.28–1.38 Å` 真實閉環結構上寫入標準 `_struct_conn` 共價鍵**，並透過 **Duval 最小旋轉演算法**做循環平移去重，輸出嚴格 `gx.candidate_cohort/1`。 |
| **`org.gx.macrocycle-stage1-filter`** | `macrocycle-stage1-filter@1`<br>（CPU `control-plane-python`） | [stage1_filter.py](../gx-h/plugins/installed/org.gx.macrocycle-stage1-filter/1.0.0/job-scripts/stage1_filter.py)（1,159 行） | 確定性物理快篩：檢查顯式 `_struct_conn` 共價閉環、閉環醯胺鍵長（`1.28–1.38 Å`）、環內非鍵重原子立體碰撞（zero clashes）、不含未配對 Cys（依參數）、以及**未四捨五入之禁區最小重原子距離 `>= 4.0 Å`**（實戰中精準抓出 `3.9997 Å` 並拒收，不進位放水）。 |
| **`org.gx.macrocycle-cofold-eval`** | `macrocycle-boltz2-cofold-eval@1`<br>（GPU `boltz2_latest`） | [boltz2_cofold_eval.py](../gx-h/plugins/installed/org.gx.macrocycle-cofold-eval/1.0.0/job-scripts/boltz2_cofold_eval.py)（1,291 行） | 1. 在完全獨立的 `boltz2_latest` 環境執行離線正交複折（`cyclic: true`、`use_potentials: true`、`msa: empty`），支援單體與多鏈複合物模式，並顯式標註 D-型胺基酸代理限制。<br>2. 獨立複算 12 項物理指標：複折後閉環鍵長與 `_struct_conn`、Kabsch 對齊之大環自身骨架 RMSD（`binder_backbone_rmsd`）與對齊靶蛋白後位姿漂移（`complex_binder_pose_rmsd`）、`binder_mean_plddt`、`complex_plddt`、`iptm`、`ptm`、`mean_ipae`、Shrake-Rupley `delta_sasa`、`hotspot_coverage_fraction`、`post_refold_min_forbidden_clearance`。<br>3. 以 `post_refold_closure` 與 `post_refold_forbidden_clearance` 構成 Stage-2 硬拒收門檻。 |
| **`org.gx.knowledge.macrocycle-design-playbook`** | 領域知識 Skill<br>（`macrocycle-design-playbook`） | [source.txt](../gx-h/plugins/installed/org.gx.knowledge.macrocycle-design-playbook/1.0.0/source.txt)（96 行）＋ [skill.json](../gx-h/plugins/installed/org.gx.knowledge.macrocycle-design-playbook/1.0.0/skill.json) | 規範 Agent 在任意靶點上的科學操作紀律：編號對齊核驗、多聚體完整上下文保留、Duval 循環去重、陰陽性對照、以及嚴格區分計算結構相容性與未驗證濕實驗活性。 |

### 4.3 科學審計、雙池單元測試與跨工作區 Recipe 複用

| 檔案 | 性質 | 核心內容 |
| :--- | :---: | :--- |
| [acceptance/science_plugins/audit_macrocycle_capstone.py](../acceptance/science_plugins/audit_macrocycle_capstone.py) | **新增 (+742 行)** | **Gate 11 獨立只讀審計器**：純 Python stdlib 實作，經 AST 檢查確保**零導入 `gx_core`**；直接對任意 Capstone 狀態目錄重新計算所有產物 SHA-256、驗證多廠商 `VERIFIED` 回合無 `UNVERIFIED`、重算 Duval 規範鍵與漏斗分母、直接解析輸出 mmCIF 重算 `_struct_conn` 鍵長與禁區最小重原子淨距。 |
| [gx-h/tests/test_dual_pool_mode_a.py](../gx-h/tests/test_dual_pool_mode_a.py) | **新增 (+1,019 行累計)** | 11 項高覆蓋率確定性單元測試：覆蓋三模式 Profile、雙 `CODEX_HOME` 隔離、Kimi `v1` 原生子代理計量（`CollabAgentToolCall`）、Pinned Handoff Header（>32 KB `TargetSpec` 掃描與活躍假說）、三態交接狀態機、按池 `stop/resume` 與多廠商驗簽。 |
| [acceptance/science_capabilities/recipe_reuse.py](../acceptance/science_capabilities/recipe_reuse.py) | **同步至精簡分支 (+160 行)** | 補齊精簡版分支執行跨工作區 Recipe 匯出／匯入／實例化回歸所需測試依賴，使雙分支 `acceptance/science_plugins` 皆 5/5 全綠。 |

---

## 五、「功能 → 代碼」速查索引表

| 想查哪個功能？ | 核心檔案 | 關鍵函數 / 表 / 配置 |
| :--- | :--- | :--- |
| `--brain-mode` 命令行開關怎麼接進來的？ | [cli.py](../gx-h/gx_core/p0/cli.py)、[profiles.py](../gx-h/gx_core/p0/profiles.py) | `cli.main`, `profiles.active_brain_mode`, `profiles.selection_scope` |
| `oauth` 和 `kimi` 兩個 `CODEX_HOME` 在哪裡隔離？ | [pools.py](../gx-h/gx_core/p0/pools.py)、[host_policy.py](../gx-h/gx_core/hostobs/host_policy.py) | `pool_home`, `ensure_pool_home`, `_kimi_config_toml`, `_kimi_catalog_document` |
| Mode A 怎麼決定某個模組派給 OAuth 還是 Kimi？ | [hybrid-mode-a.json](../gx-h/config/profiles/hybrid-mode-a.json)、[pools.py](../gx-h/gx_core/p0/pools.py)、[seat_routing.py](../gx-h/gx_core/p0/seat_routing.py) | `classify_seat_category`, `resolve_seat_spec`, `resolve_and_persist_scope_seat` |
| 持久化席位與三態交接存在哪張資料庫表？ | [zzzzzzzzzzz_dual_pool_seats.sql](../gx-h/gx_core/p0/zzzzzzzzzzz_dual_pool_seats.sql) | `p0_scope_seats`, `p0_task_seats`, `p0_report_handoffs`, `p0_report_handoff_transitions`, `p0_roots.pool_id` |
| 跨腦 Pinned Handoff Header 在哪組裝（256 KB & 活躍假說）？ | [seat_routing.py](../gx-h/gx_core/p0/seat_routing.py)、[v62_lead.py](../gx-h/gx_core/p0/v62_lead.py)、[v62_modules.py](../gx-h/gx_core/p0/v62_modules.py) | `_scan_constraints`, `attach_pinned_handoff_header`, `_pack_pinned_header`, `v62_modules._brief` |
| `stop/resume` 怎麼保留雙池各自的 `thread_id`？ | [roots.py](../gx-h/gx_core/p0/roots.py)、[terminal_products.py](../gx-h/gx_core/p0/terminal_products.py) | `Roots._client_for`, `Roots._request_pool`, `Roots.pool_for_thread` |
| Kimi 原生子代理為什麼切 `v1`、在哪裡計量驗簽？ | [pools.py](../gx-h/gx_core/p0/pools.py)、[root_delivery.py](../gx-h/gx_core/p0/root_delivery.py)、[roots.py](../gx-h/gx_core/p0/roots.py) | `_kimi_config_toml` (`multi_agent_version = "v1"`), `RootDelivery.observe_descendant`, `Roots._verify_child_reads` |
| 雙廠商 Token 與 `VERIFIED (provider=...)` 在哪核對？ | [metering.py](../gx-h/gx_core/p0/metering.py)、[research_routes.py](../gx-h/gx_core/p0/research_routes.py) | `metering._by_provider`, `research_routes._find_rollout`, `research_routes._turns` |
| BoltzGen 怎麼保證閉環 `_struct_conn` 與 Duval 去重？ | [boltzgen_macrocycle.py](../gx-h/plugins/installed/org.gx.macrocycle-boltzgen/1.0.0/job-scripts/boltzgen_macrocycle.py) | `build_boltzgen_yaml`, `append_head_tail_struct_conn`, `duval_least_rotation_seq`, `canonical_cohort_member` |
| Stage-2 Boltz-2 怎麼判定複折飄移與禁區拒收？ | [boltz2_cofold_eval.py](../gx-h/plugins/installed/org.gx.macrocycle-cofold-eval/1.0.0/job-scripts/boltz2_cofold_eval.py) | `post_refold_closure`, `post_refold_forbidden_clearance`, `passed_all`（L1000–L1036） |
| 獨立只讀審計怎麼做到不依賴 `gx_core`？ | [audit_macrocycle_capstone.py](../acceptance/science_plugins/audit_macrocycle_capstone.py) | 內建輕量 mmCIF 解析器、Duval 複算器、SQLite 只讀查詢與 SHA-256 逐檔校驗 |

---

## 六、雙分支差異對照（完整版 vs. 精簡版）

| 比較項目 | `science/multi-workflow`（完整版） | `integration/science-assets`（精簡版） |
| :--- | :--- | :--- |
| **全部雙池 Harness 內核與配置** | 完整包含（含 `gx-h/gx_core/p0/deployment.py`） | 完整同步（精簡版分支原本即不含 `p0/deployment.py`） |
| **5 套通用大環插件＋Skill** | 完全一致（SHA-256 100% 相同） | 完全一致（SHA-256 100% 相同） |
| **雙池單元測試與 Gate 11 審計** | `test_dual_pool_mode_a.py` (11/11) + `audit_macrocycle_capstone.py` | 完全一致；並於 `792136c` 補齊 `acceptance/science_capabilities/recipe_reuse.py` 使 `science_plugins` 5/5 全綠 |
| **設計與驗收文件 (`docs/`)** | `DUAL_POOL_AND_MODE_A_DESIGN.md`、`MIX_ROUTER_LIVE_ACCEPTANCE_REPORT.md`、本報告 | 完全一致（三份文檔同步歸檔） |
| **回歸驗證規模** | 685 核心單元測試 ＋ 4 大驗收套全綠 | 5 大回歸套（dual_pool / historical / harness / engineering / science_plugins）全綠 |

---

## 七、收尾實測發現的 3 個關鍵問題與根因修復總結

1. **Kimi 原生子代理協議不相容 (`v2` → `v1`)**：實跑 L1B 時發現 Kimi API 拒收 Codex `multi_agent_v2` 的 `agent_message`，改為僅在 Kimi 池啟用 `v1`（`CollabAgentToolCall`）並於 `root_delivery.py` / `roots.py` 補齊 `v1` 子線程計量驗簽，同時保持 OAuth 池 `v2` 紋絲不動（提交 `67df8b6` / `679403d`）。
2. **大尺寸多鏈 `TargetSpec` 在跨腦交接時被 32 KB 上限截斷**：在多鏈同源三聚體場景下 `TargetSpec` 超過 32 KB，將 `seat_routing.py` 的約束掃描上限提至 `256 KB`、改採最新產物優先、顯式寫入禁區與熱點計數，並於 `v62_modules.py` 萃取 `v6_branches` 活躍假說（提交 `67df8b6` / `679403d`）。
3. **精簡分支缺少 `recipe_reuse.py` 測試模組**：導致 `acceptance/science_plugins` 在精簡分支無法導入配方複用回歸案例，補齊 `acceptance/science_capabilities/recipe_reuse.py` 後雙分支全套測試 100% 通過（提交 `792136c`）。
