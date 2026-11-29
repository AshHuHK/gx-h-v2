# GX-H 雙池同構架構與模式 A（Dual-Pool & Mode-A）設計文檔

> **適用倉庫**：`AshHuHK/gx-h-v2`（`science-plugins-20261128` 及其雙分支 `science/multi-workflow` / `integration/science-assets`）  
> **約束前提**：零改動凍結契約（`gx-h/contracts/CONTRACT_SHA` 及其 8 份契約檔案保持原樣）；不傳 `--brain-mode`（或顯式 `--brain-mode oauth`）時 100% 維持既有官方 ChatGPT OAuth（`gpt-6.2-astra`）行為與回歸全綠；兩個進程池 100% 由綁定版本的原生 `codex app-server 0.169.0` 承載，嚴禁裸 HTTP 工具循環。

---

## 一、GX 外層 SQLite 狀態機與內層 `codex app-server` 的驅動模型

GX-H 採用嚴格的雙層分離架構：

```mermaid
flowchart TD
  CLI["bin/gx-p0 (cli.py / research.py / deployment.py)"] --> SM["GX 外層 SQLite 唯一寫者 (gx.db)"]
  SM --> VG["v6_goal.py / v62_modules.py / v6_delegation.py<br/>凍結 Brief + 持久化 ResolvedSeatSpec"]
  VG --> DR["Driver (driver.py) + WorkspaceWait (idle.py)"]
  DR --> RT["Roots 雙池路由器 (roots.py + pools.py)"]
  RT --> PO["oauth 池: codex 0.169.0 app-server<br/>CODEX_HOME = 宿主預設 OAuth Home<br/>gpt-6.2-astra (ultra/max/xhigh)"]
  RT --> PK["kimi 池: codex 0.169.0 app-server<br/>CODEX_HOME = <runtime>/codex_home_kimi<br/>wire_api='responses', k3.1-pro / kimi-k3.1-pro"]
  PO -- "item/tool/call (gx_* 動態工具回調)" --> RT
  PK -- "item/tool/call (gx_* 動態工具回調)" --> RT
  RT -- "短事務落庫 / 預算預留 / 授權檢查" --> SM
  SM --> JS["JobService 外部 CPU/GPU 執行器<br/>獨立 PID / 租約 / 產物 SHA 驗簽"]
```

### 1.1 外層狀態機如何透過 `v6_native` 簡報與動態工具驅動內層 `codex app-server`

1. **只讀快照與簡報凍結（Short WAL Snapshot → Freeze）**：
   - `v6_goal.ensure_task`（`gx-h/gx_core/p0/v6_goal.py:914-997`）在單一 `SAVEPOINT` 內執行 `_prepare_brief`（`L1000-1036`），聚合 `v6_goals`、`v6_decisions`、`v6_branches`、`v6_nodes`、`v6_claims`、已釋放的 `v62_module_reports`、`v6_routes`、`research_topics`、`research_joins`、`pi_dialogue` 與 `budget`。
   - 當簡報體積超過 `brief_bytes`（預設 `65536` bytes）時，`v62_lead.deliver`（`gx-h/gx_core/p0/v62_lead.py:120-443`）先將完整簡報落盤為不可變產物 `full_brief_ref`（`kind="research_brief"`），再構造滿足 64 KB 上限的截斷投遞包 `delivery`，兩者透過 `persist_brief`（`v6_goal.py:1039-1090`）原子寫入 `research_contexts`（存完整 `brief`）、`tasks`（存 `delivery`）與 `v6_decision_tasks`（存 `scope`、`context_ref`、`visible_refs_json`）。
2. **Thread 掛載與沙箱鎖死（`Roots._materialize` / `_settings`）**：
   - `Roots._new_row`（`gx-h/gx_core/p0/roots.py:369-428`）將 `v6_native.PREFIX + canonical_json(frozen)` 寫入 `p0_roots.brief`，並為每個 Root 建立空白臨時 `cwd`（`0o700`）與最小產物授權表 `p0_root_artifact_reads`。
   - `Roots._settings`（`roots.py:537-658`）在 `thread/start` 時將 `sandbox="read-only"`、`approvalPolicy="never"`、`environments=[]`、`web_search="disabled"`、`mcp_servers={name: {"enabled": False}}` 與 `v6_native.access_config()`（停用 shell、unified_exec、host skills、host memories、browser、code_mode）全部注入，僅暴露 `v6_native.tool_specs()` 計算出的受控 `gx_*` 動態工具集合，從物理層封死對宿主持久目錄與封存 `Holdout` 留出集的直接讀寫。
   - `Roots._verify_settings`（`roots.py:692-706`）驗證 Codex 回傳的 `modelProvider`、`model`、`reasoningEffort`、`sandbox.type == "readOnly"`、`sandbox.networkAccess is False` 與 `environments == []`，並將實測值寫入 `p0_roots.effective_profile_json`。
3. **動態工具回調與終態切斷（`item/tool/call` → `TerminalProducts`）**：
   - 內層模型呼叫 `gx_read_artifact`、`gx_query_catalog`、`gx_open_module`、`gx_decide_revision`、`gx_close_run`、`gx_submit_module_report` 等動態工具時，`AppServerClient` 以 JSON-RPC Server Request 送入 `Roots._callback`（`roots.py:1087-1175`）→ `_call`（`L1177-1318`）。
   - 所有狀態變更均在 SQLite 短事務內核驗 `require_binding`（目前活租約 + 活回合 `active_turns`）與 `p0_root_calls` 冪等收據後落庫；終態工具（`gx_decide_revision`、`gx_close_run`、`gx_submit_module_report`、`gx_submit_product`）由 `TerminalProducts` 接管回合中斷與帳務結算，防止單次決策後模型繼續消耗額外推理。
4. **為什麼 `hostobs/pool.py` 不是 P0 進程池**：
   - 源碼審計確認：`gx-h/gx_core/hostobs/pool.py`（`HostPoolService`）是外層 MCP 宿主適配器的 SQLite 槽位帳本（管理 `host_pools` / `host_pool_slots` 與 `state_5.sqlite` 盤點），P0 主循環（`Driver` → `Roots`）並未調用它；真正啟動與控制 `codex app-server` 子進程的層是 `gx-h/gx_core/p0/roots.py` 與 `gx-h/gx_core/p0/deployment.py`（搭配 `hostobs/app_server_client.py`）。因此本次將雙 `CODEX_HOME` 原生進程池管理抽象為 `gx-h/gx_core/p0/pools.py`（並與 `hostobs/pool.py` 的池概念保持命名與語義對齊），由 `Roots`、`deployment.py`、`profiles.py`、`host_policy.py` 統一調用。

---

## 二、為何現行代碼會統一落入 `planner` 角色，以及委派級持久化路由解耦方案

### 2.1 現有硬編碼根因（精確行號）

1. **唯一寫入口硬編碼**：在 `gx-h/gx_core/p0/v6_goal.py:1066-1074`，`persist_brief()` 固定以 `role="planner"` 建立 `tasks` 紀錄：
   - Run Lead：`v6_goal.ensure_task`（`v6_goal.py:995`，`scope="run"`）
   - 委派研究模組：`v62_modules._new_task`（`v62_modules.py:377`，`scope="module:<instance>"`）
   - 分支委派：`v6_delegation.commit`（`v6_delegation.py:155`，`scope="branch:<id>"`）
2. **下游四處重複按 `task["role"]` 查表**：
   - 容量預檢：`Roots._claim_once`（`roots.py:478`）讀 `host_policy.p0_role_for_run(self.run, task["role"])`；
   - Root 建立：`Roots._new_row`（`roots.py:372-375`）讀 `host_policy.p0_role_for_run(self.run, role)` 並寫入 `p0_roots.(provider, model, effort)`；
   - 會話設定：`Roots._settings`（`roots.py:542`）再次按 `row["role"]` 讀 `multi_agent`；
   - 靜態政策快照：`host_policy.p0_policy`（`host_policy.py:213-221`）依 `task_classes` 預設 OpenAI 檔位（`ultra`/`max`/`xhigh`），未按目標供應商映射。
3. **後果**：在 `bin/gx-p0 research`（Goal 模式）下，無論 `p0_role_profiles` 為 `researcher`、`evidence_reviewer` 或 `executor` 設定什麼路由，所有 Run Lead、研究子模組與分支都一律落到 `planner`，導致模式 A 無法將「Kimi Lead／計算席」與「OAuth 科學分析／審計席」分流，且若中途重啟或跨輪續跑，還可能因規則變更造成路由漂移。

### 2.2 解耦與委派級持久化設計（零改動凍結契約表）

因為 `gx-h/contracts/db_schema.sql` 內的核心表受 `CONTRACT_SHA` 與 `store._resync_same_major` 嚴格欄位比對保護，**所有新增持久化均放在新增 P0 增量遷移檔 `gx-h/gx_core/p0/zzzzzzzzzzz_dual_pool_seats.sql`**：

1. **新增欄位與側表**：
   - `ALTER TABLE p0_roots ADD COLUMN pool_id TEXT;`
   - `ALTER TABLE p0_roots ADD COLUMN seat_category TEXT;`
   - `p0_scope_seats(run_id, scope, pool_id, model_provider, model, reasoning_effort, seat_category, role, multi_agent, created_at)` — 主鍵 `(run_id, scope)`，鎖定每個模組／分支／Run Lead 的終身席位規格。
   - `p0_task_seats(task_id, run_id, scope, pool_id, model_provider, model, reasoning_effort, seat_category, role, multi_agent, created_at)` — 主鍵 `task_id`，與 `persist_brief()` 在**同一 SQLite 短事務**內原子寫入 `ResolvedSeatSpec = {pool_id, model_provider, model, reasoning_effort, seat_category}`，並鏡像進 `tasks.input_json["seat_spec"]`。
2. **三模式標準 Profile（`gx-h/config/profiles/`）與顯式開關**：
   - `--brain-mode {oauth,kimi,mode-a}`（預設 `oauth`）與 `--model-profile <file>` 透過 `ContextVar` 作用域掛載到 `start`、`research`、`doctor`、`login-status`、`profiles`。
   - `gx-h/config/profiles/oauth-default.json`：全席位 `pool_id="oauth"`、`provider="openai"`、`model="gpt-6.2-astra"`（保留 `ultra`/`max`/`xhigh`）。
   - `gx-h/config/profiles/kimi-full.json`：全席位（含 `Run Lead`、文獻、結構、假設、設計、審計）100% `pool_id="kimi"`、`provider="kimi"`、`model="kimi-k3.1-pro"`（對 `api.kimi.com/coding/v1` 自動規範化為 `k3.1-pro`，對 `api.moonshot.cn/v1` 保留 `kimi-k3.1-pro`；支援 `GX_KIMI_BASE_URL` 與 `GX_KIMI_MODEL` 覆蓋），推理檔位映射為 Kimi 相容值（`ultra/xhigh -> high/max`，零 `400` 報錯）。
   - `gx-h/config/profiles/hybrid-mode-a.json`（模式 A 雙腦協同）：
     - `run_lead`（`scope == "run"`）與 `compute_design` 模組（`module_id` 屬 `molecular_design` / `workflow_execution` / `capability_onboarding`，或授權能力具 GPU 資源／屬於 `de_novo_design`、`binder_design`、`macrocycle_design`、`sequence_design`、`topological_refold`、`binder_interface_design`、`inverse_folding_sequence_design`、`interface_biophysics_filter`、`macrocycle_closure_validation`、`macrocycle_refold_evaluation`、`backbone_generation`、`structure_prediction`、`co_folding` 等生成與計算評估標籤，或匹配明確計算設計能力詞元如 `macrocycle-boltzgen`、`macrocycle-stage1-filter`、`macrocycle-cofold`、`macrocycle-boltz2`、`macrocycle-closure`、`rfd4`、`bindcraft`、`mpnn`，或顯式 `seat_category="compute_design"`）$\rightarrow$ **`kimi` 池**；
     - `science_analysis` 模組（`offline_literature_mechanism`、`literature_research`、`publication_discovery`、`arxiv_investigation`、`scholarly_investigation`、`scholarly_page_investigation`、`data_inventory`、`method_workflow_survey`、`hypothesis_space`、`evidence_audit`、`structure_qc_review`、`investigation` 等分析模組，以及僅搭載歸檔／文獻能力 `deposited-*`、`literature-*`、`scholarly-*` 或純 CPU 座標對照與 `TargetSpec` 組裝能力 `macrocycle-target-prep@1` 且無生成／共折疊能力的科學分析席，或具 `gx_review_evidence` 且無設計能力）$\rightarrow$ **`oauth` 池（`gpt-6.2-astra`, `max`）**。
3. **全生命週期單一事實來源**：
   - 委派時：`v6_goal.ensure_task`、`v62_modules.commit_open` / `_new_task`、`v6_delegation.commit` 呼叫 `resolve_seat_spec()`，在同一個短事務寫入 `p0_scope_seats`、`p0_task_seats` 與對應的 `tasks.role`（不再一律寫死 `"planner"`，改按席位寫 `"planner"` / `"researcher"` / `"evidence_reviewer"` / `"executor"`）。
   - 領取與容量檢查：`Roots._claim_once` 先讀 `p0_task_seats` 再做 `activity.require_provider_capacity`。
   - Root 建立、啟動與續跑：`Roots._new_row` 將 `ResolvedSeatSpec` 寫入 `p0_roots.(pool_id, provider, model, effort, seat_category)`；`_materialize`、`_resume`、`_settings`、`_verify_settings` 與 `stop`/`resume` 對帳全部嚴格讀取該持久化紀錄。

---

## 三、物理隔離雙 `CODEX_HOME` 進程池與全角色相容性設計

### 3.1 雙池環境與 `config.toml` 自動生成（`gx-h/gx_core/p0/pools.py`）

| 屬性 | `oauth` 池 | `kimi` 池 |
| --- | --- | --- |
| 進程實例 | 獨立 `codex 0.169.0 app-server --listen stdio://` | 獨立 `codex 0.169.0 app-server --listen stdio://` |
| `CODEX_HOME` | 獨立 `~/.codex-gx`（可由 `GX_P0_OAUTH_CODEX_HOME` 或顯式 `CODEX_HOME` 覆蓋，與全域 npm `codex` 的 `~/.codex` 物理分離） | 獨立 `<state_or_runtime>/codex_home_kimi`（權限 `0700`） |
| 憑證來源 | 官方 ChatGPT OAuth（`account/read` 核驗 `type=="chatgpt"`） | `MOONSHOT_API_KEY` 或 `KIMI_API_KEY`（只寫 `env_key` 名稱，絕不落盤明文密鑰） |
| `config.toml` | 不改寫宿主配置 | 自動寫入 `model_provider="kimi"`、`wire_api="responses"`、`requires_openai_auth=false`、`supports_websockets=false`、`model_context_window=262144`（或 `1048576`）、`model_catalog_json=<kimi_home>/models.json`、`respect_system_proxy=true`、`system_proxy_fallback=false`、`web_search="disabled"` |
| 代理規則 | 強制經 Clash `127.0.0.1:7890` / `socks5h://127.0.0.1:7891` | 同樣強制經 Clash，僅對 `localhost,127.0.0.1,::1` 繞過 |
| 外部 MCP / 工具隔離 | `config/read` 掃描並強制關閉全部外部 `mcp_servers` + 停用 shell/web | 同等隔離：零外部 MCP、零 shell、零 web search，僅暴露 `gx_*` 動態工具 |

> **關鍵細節（Codex 0.169.0 源碼實證）**：Codex `0.169.0` 的 `model/list` 對自定義供應商要求 Codex JSON 模型目錄格式（`supported_reasoning_levels` + `multi_agent_version`），不會直接解析 OpenAI `/v1/models`。實測顯示 Kimi `/v1/responses` 端點會拒收 Codex `multi_agent_version: "v2"` 獨有的 `type: "agent_message"` 輸入項，而 `multi_agent_version: "v1"`（`CollabAgentToolCall`）完全相容標準 Responses 線協議；因此在 `<codex_home_kimi>/models.json` 自動產出內含 `kimi-k3.1-pro`、`k3.1-pro`、`kimi-k3`、`k3`、`k3-256k`（均支援 `low`/`medium`/`high`/`max` 檔位、`supports_parallel_tool_calls=true` 與 `multi_agent_version="v1"`）的標準目錄，並在 `roots.py` 與 `root_delivery.py` 中僅對 `kimi` 池停用 `multi_agent_v2` 同時同時兼容 `subAgentActivity`（v2）與 `CollabAgentToolCall`（v1）子代理計量驗簽，使 `oauth` 池維持原生 v2 而 `kimi` 池原生子代理 100% 無縫運作並寫入 `p0_native_child_meters` / `p0_native_child_usage`。

### 3.2 雙池並發、多路復用與防碰撞

1. **按需啟動**：
   - `oauth` 模式僅啟動 `oauth` 池（零 `kimi` 子進程）；
   - `kimi` 模式僅啟動 `kimi` 池（完全不檢查 ChatGPT OAuth 狀態、零 `oauth` 子進程）；
   - `mode-a` 模式同時啟動雙池並先做雙邊預檢。
2. **多路事件輪詢與無飢餓喚醒**：
   - `Roots.clients: dict[str, AppServerClient]` 儲存全部活躍池客戶端（保留 `self.client` 指向主池以相容既有單元測試）。
   - `Roots.read_fds` 匯總全部池的 `transport.read_fds` 提供給 `Driver.read_fds` 與 `WorkspaceWait`（`idle.py`），任意一池有事件立即喚醒；`Roots.poll()` 以 `selectors.DefaultSelector` 同時監聽雙池，避免單池阻塞另一池。
3. **RPC 路由與 `TerminalProducts` 請求 ID 隔離**：
   - `Roots._request(method, params, *, pool_id=None)` 依序透過顯式 `pool_id` → `params["threadId"]`（查 `p0_roots.pool_id` 或 `p0_native_child_meters.root_id -> p0_roots.pool_id`）→ `params["modelProvider"]` → 預設池精準路由，使 `RootDelivery`、`Heartbeats`、`refresh_blocked_account` 全自動多池化。
   - `TerminalProducts` 的 `late_rpcs` 與 `retire_after` 改以 `(pool_id, request_id)` 為鍵，徹底杜絕兩個獨立 `AppServerClient` 均從 `1` 起算導致的 JSON-RPC `request_id` 碰撞。
4. **供應商併發容量**：
   - `activity.py:require_provider_capacity` 原已按 `r.provider` 獨立計數與退避（`p0_provider_limits`），但當 `limits.json` 的 `native_provider.parallel_turns` 未列出 `"kimi"` 時會退回 `unknown_parallel_turns=1`。本次為 `kimi` 配置合理並發上限（並受 `workspace.max_parallel_roots` 總上限約束），確保全程 Kimi 與模式 A 均可真正並行推進 `>= 2` 個模組。

---

## 四、五維連貫性（記憶・目標・兩級子 Agent・作業・中斷恢復）與多廠商驗簽機制

| 連貫維度 | 資料表與狀態鍵 | 具體代碼機制 |
| --- | --- | --- |
| **1. 目標連貫（Goal）** | `v6_goals`、`p0_intent_versions`、`research_contexts`、`v6_routes` | 根意圖與 `goal_version`、定量承諾 `quantitative_commitments`、現行活躍假設／研究意圖 `research_intents` 寫入首屏 `pinned_handoff_header`，跨輪與跨池不可遺失。 |
| **2. 記憶連貫（Memory & Pinned Handoff Header）** | `p0_roots(pool_id, thread_id)`、`p0_report_handoffs`、`p0_report_handoff_transitions`、`research_topics`、`v62_module_reports` | ① 同一任務席位在多輪工具、等待作業與 `stop`/`resume` 期間固定復用同一 `(pool_id, thread_id)`；<br>② 在 `v62_lead.attach_reports` 與 `v62_lead.deliver`（`v62_lead.py`）構造 JSON 頂層鍵 **`pinned_handoff_header`**（維持 `v6_native.PREFIX + JSON` 摘要不變式），將根目標定量要求、當前活躍假設、高水位跨模組黑板線索、以及已釋放報告中的關鍵結構化發現（殘基偏移、`hotspot_residues`、`forbidden_residues`、`TargetSpec` / `CandidateCohort` SHA 與 `handoff_state`）在 64 KB 截斷前以保底配額優先釘選，並同步保留對應 `evidence_refs`；對模組接手簡報（`v62_modules._brief`）同樣注入前序已簽署發現的 `pinned_handoff_header`；<br>③ 追蹤三態交接：`REPORT_DELIVERED`（`v62_reports.commit_report` 寫入）$\rightarrow$ `LEAD_READ`（`RootDelivery._ack` 確認簡報投遞或 Lead 呼叫 `gx_read_artifact` 寫入）$\rightarrow$ `LEAD_ADOPTED`（`v6_decisions.commit` 引用報告或來源時寫入），全歷程持久化至 `p0_report_handoffs` 與 `p0_report_handoff_transitions`。 |
| **3. 兩級子 Agent 連貫（GX 模組 ＋ Codex 原生 Subagents）** | `v62_modules`、`p0_task_seats`、`p0_native_child_meters`、`p0_native_child_usage` | ① 外層一級委派由 `gx_open_module` 建立獨立模組與持久化 `ResolvedSeatSpec`（可跨池，由 SQLite 帳本協調）；<br>② 內層二級原生子代理在各自 `AppServerClient` 與獨立 `CODEX_HOME` 內派生與收束；`Roots._pending_child_reads` 記錄 `(turn_id, pool_id)`，`_verify_child_reads` 嚴格向所屬池查詢 `thread/read` / `thread/items/list` / `thread/turns/list`，絕不跨池串線；直接子代理同樣受父 Root `p0_root_artifact_reads` 最小權限約束，無法越權存取 `Holdout`。 |
| **4. 任務作業連貫（Jobs & Unified Budget）** | `jobs`、`v6_nodes`、`leases`、`budgets`、`budget_reservations`、`p0_meter_native_turns` | ① `JobService` 外部 CPU/GPU 進程與模型池完全解耦，作業以獨立 PID 與 `p0_execution_manifests` 執行；<br>② 雙池的所有原生回合 token 與 `api_calls` 均經 `RootDelivery` 與 `v62_budget.py` 匯入同一父子預算帳本；超限觸發 `p0_meter_interrupts` 時，`flush_interrupts` 按每個 `thread_id` 所屬 `pool_id` 精準送出 `turn/interrupt`。 |
| **5. 中斷與崩潰恢復連貫（Stop / Resume / Crash Reconciliation）** | `p0_roots`、`p0_root_creations(host_pid, host_start_ticks)`、`p0_root_deliveries`、`p0_attempt_waits` | ① `stop` 透過 `waits.on_run_transition` 對全 Run 所有池的活躍 Root 寫入 `operator_pause`，`Driver.drain` 同時排空雙池活躍回合；<br>② `resume` 時，`Roots._admit_creation` 記錄該池 `codex app-server` 的精確 PID；`Roots._materialize` 對 `state='creating'` 的 Root 按其持久 `pool_id` 向對應池執行 `thread/list` 對帳，對 `state='bound'` 的 Root 向對應池執行 `thread/resume`，並保持執行中 GPU/CPU Job 按原 PID 零重派接回。 |

### 4.1 多廠商真實回合驗簽（消除 `UNVERIFIED` 誤標）

在 `gx-h/gx_core/p0/research_routes.py:102-133`：
- 修正原本寫死 `root['provider'] == 'openai'` 的邏輯；
- 讀取 `host_json["policy_selection"]`（`test_mode`、`test_endpoints`），對非 `gx_loopback` 且非 loopback 測試端點的真實供應商（如 `kimi` 與 `openai`），核驗：
  1. `p0_usage_host_histories`（或可攜路徑 `codex*/sessions/rollout-*-<thread>.jsonl`）內 `session_meta.model_provider == root["provider"]` 且 `id == thread_id`；
  2. `turn_context.model == root["model"]` 且存在真實模型回執（`token_usage_record.response_id` 或 `response_item`）；
  3. 若有 `effective_profile_json`，則 `effective.provider == root["provider"]` 且 `effective.model == root["model"]`。
- 核驗通過即標記 `classification = "NATIVE_MODEL"` 並附加 `verification_label = f"VERIFIED (provider={root['provider']})"`（腳本測試維持 `SCRIPTED`，證據缺漏維持 `UNVERIFIED`），同時在 `metering.py` 與 `v6_costs.py` 增補唯讀 `by_provider` 統計分欄。

---

## 五、全靶點通用環肽設計插件鏈銜接規範（Phase 2 預對齊）

在 `gx-h/plugins/installed/` 中打通並透過 `bin/gx-p0 plugin digest / verify / install` 上架全靶點通用環肽插件鏈（接收任意合規靶點 `TargetSpec`，嚴禁任何單蛋白白名單）：
1. **靶點預處理與位點偏移對齊（CPU）**：讀取任意序列與 `.cif`/`.pdb` 結構，輸出殘基編號偏移表、活性／功能禁區與候選結合區幾何，產出標準 `TargetSpec`。
2. **通用環肽生成（GPU）**：打通本機實裝模型（`BindCraft2` 原生 `cyclic_peptide` 模態 / `BoltzGen` + `RFD4` / `ProteinMPNN`），並修復現行插件輸出缺口（於 `manifest.outputs` 發布結構產物，不讓 staging 清理刪除下游所需 `.cif`/`.pdb`；寫出顯式 `_struct_conn` 共價閉環聲明與頭尾環循環移位最小字典序正規化去重及 `provenance_routes[]`；強制短 `TMPDIR` 避開 PyTorch `AF_UNIX` 108 位元組上限）。
3. **Stage-1 閉環與禁區零遮擋初篩（CPU）**：核驗循環移位正規化去重、理化指標、共價閉環鍵長（`1.28–1.38 Å` head-to-tail 醯胺鍵，附公開控制件自檢）、立體衝突與對 `forbidden_residues` 的最小重原子空間距離零遮擋。
4. **Stage-2 保留閉環拓撲正交共折疊與界面評估（GPU + CPU）**：接入本機 `boltz2_latest`（顯式 `cyclic: true` 拓撲保留共折疊）與複合物界面幾何計算，輸出真實 `RMSD`、`pLDDT`、複折後閉環鍵長、`ipTM`、`iPAE`、`ΔSASA`、熱點接觸覆蓋率，配齊領域判讀 `Skill` 並於 `gx-h/config/science_site_access.json` 開放給普通 `bin/gx-p0 research` 目錄發現。

---

## 六、實測相容性與獨立審計補強（Phase 2–3 沉澱）

1. **Codex `0.169.0` × Kimi 開放物件 Schema 正規化（`pools.normalize_dynamic_tools_for_pool`）**：
   - Codex `0.169.0` 對裸 `{"type": "object"}` 動態工具參數會自動收緊為嚴格空物件（`properties: {}, additionalProperties: false`），導致 Kimi 語法約束解碼器在 `gx_submit_product` 等含開放 `product` 欄位的工具中僅能輸出 `{}`。
   - 在 `roots.py` 僅對 `pool_id == "kimi"` 套用 `normalize_dynamic_tools_for_pool`（為無 `properties` 的開放物件節點補齊 `"additionalProperties": true`），不影響 `oauth` 池；已透過單元測試與真實 Kimi 全量工作流（`--demo-grid`、`--tl1a-geometry`、多模組 Goal）驗證。
2. **Mode A 計算設計、歸檔排除與 `TargetSpec` 科學分析席位路由（`pools.classify_seat_category`）**：
   - 顯式 `evidence_audit` 模組固定路由 `oauth`（`gpt-6.2-astra` `max`）；
   - 對 `deposited-*`（如 `deposited-macrocycle-qc@1`）、`literature-*`、`scholarly-*` 等純歸檔／文獻能力做顯式排除，絕不因名稱子字串誤觸 `compute_design`，確保 `structure_qc_review` / `data_inventory` / `science_analysis` 穩定留駐 `oauth` 池；
   - 從 `compute_design_tags` 移除 `target_structure_preparation`，並在 `_is_compute_design` 中將純 CPU 座標對照與 `TargetSpec` 建構能力 `macrocycle-target-prep@1` 排除於強制升級觸發項之外：當 `offline_literature_mechanism`、`structure_qc_review`、`data_inventory` 或 `requested_seat_category="science_analysis"` 僅獲授 `macrocycle-target-prep@1`（無生成／Stage-1／共折疊能力）時保留在 `oauth`（`science_analysis`）席位直接產出並簽署 `TargetSpec`；而 `molecular_design` / `workflow_execution` / `capability_onboarding`、顯式 `requested_seat_category="compute_design"`、或同時獲授 `macrocycle-boltzgen-generate@1`、`rfd4-binder-design@1`、`mpnn-sequence-design@1`、`bindcraft-binder-campaign@1`、`macrocycle-stage1-filter@1`、`macrocycle-boltz2-cofold-eval@1` 等生成與計算設計能力之模組仍 100% 路由至 `kimi`（`compute_design`）；
   - **下游模組 `pinned_handoff_header` 產物譜系繼承、大尺寸 TargetSpec 與 Holdout 隔離（`v62_modules._brief` & `seat_routing.build_pinned_handoff_header`）**：下游模組簡報除匹配 `evidence_refs` 內顯式授權的報告外，亦透過原始 `materials[*].publication.report_ref`（不改動 `brief["materials"]` 對外欄位）與 `v62_module_reports` 的 `sources` / `artifact_refs` 產物交集自動繼承簽發該產物（如 `TargetSpec`）之前序 `oauth` 報告摘要、席位 `pool_id`、`handoff_state` 與結構化約束（`hotspot_residues`、`forbidden_residues`、`forbidden_residues_count`、`forbidden_clearance_angstrom`、`numbering`、`residue_offset`、`closure_type`、`target_spec_ref`、`artifact_shas`）；對 JSON 產物檢查上限放寬至 256 KB 並按新到舊掃描（確保多鏈三聚體等 >32 KB 終版 `TargetSpec` 覆蓋空列表初稿），同時於 `_compact_hypotheses` 納入活躍 `v6_branches` 假設（不變更模組簡報頂層欄位契約，透過 `extra_context` 匯入 `v6_routes`、`v6_branches` 與 `research_topics` 線索）；並嚴格維持 Holdout 邊界，未顯式列入 `visible_refs` 的上游 `report_ref` 與非授權產物絕不進入 `pinned_evidence_refs` 或 `artifact_shas`。
3. **BoltzGen 序列索引對映與未放置側鏈佔位原子處理**：
   - `macrocycle-boltzgen@1` 在產生 YAML 前依 `TargetSpec` 編號對照表將作者編號（`auth_seq_id`）轉譯為 BoltzGen 所需的 1-based 實測鏈索引（`1..N`），並於輸出 `.cif`（及 `macrocycle-cofold-eval@1` 的 `refolded-complex.cif`）還原靶點 `auth_seq_id` 與顯式 `_struct_conn` 閉環記錄；同時於衝突檢測中略過 `boltzif` 未放置之精確 `(0, 0, 0)` 非骨架佔位原子，對真實骨架／側鏈衝突嚴格拒收。
4. **零依賴獨立唯讀審計腳本（`acceptance/science_plugins/audit_macrocycle_capstone.py`）**：
   - 僅使用 Python 標準函式庫（零導入 `gx_core` 或任何插件模組），唯讀直連 `gx.db` 與磁碟產物，獨立執行 SHA-256 校驗、Duval 循環移位正規化核對、7 口徑統計漏斗對帳、3D 頭尾醯胺閉環鍵長（`1.28–1.38 Å`）與 `_struct_conn` 實測、禁區重原子淨距核驗、雙池席位與三態交接驗證，並支援 `--require-complete` 與 `--require-recipe` 嚴格閘門。
