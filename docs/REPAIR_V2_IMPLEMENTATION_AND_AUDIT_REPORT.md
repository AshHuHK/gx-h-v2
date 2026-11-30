# GX-H Repair v2 科學判定升版、跨腦四態事實記帳與單 Run 獨立審計完整實施與驗收報告

> **狀態**：`PASS`（12 / 12 退出門禁全數達成；離線反例全集、固定預算 Mode A 真機 GPU 整合簽收、歷史封存審計與雙分支完整回歸總入口皆綠燈）  
> **依據規格**：`GX_Repair_Plan_v2.md` ＋ 用戶附加指令（全線啟用 Kimi `k3.1-pro` `effort="max"`、擴充非度量識別碼白名單且不放寬科學讀數、通用子 Agent 反覆拒收升級交由 Run Lead／主 Agent 驗證決策）  
> **簽收日期**：2026-11-30（UTC）

---

## 1. 交付總目標與雙分支基線／提交對照

本次實施達成之核心保證：**給定任意一次研究 Run 與任一候選分子，第三方獨立審計腳本僅憑凍結的任務要求、所用原件、計算讀數與決策回執，即可獨立重建它為何晉級（`PROMOTABLE`）、被拒收（`REJECTED`）、未送測（`UNSELECTED`）或證據不足（`INSUFFICIENT_EVIDENCE`）；即使研究結論為科學陰性，完整的證據鏈仍可嚴格通過 Gate 11 獨立審計（`strict_v2_verdict = PASS`）。**

### 1.1 雙分支錨點與提交記錄

| 分支 | 角色 | 起修基線 | 前序對照點 | Repair v2 核心實施 | 審計／白名單／升級強化 | `@version` 嚴格註冊綁定修正 | 備註 |
|---|---|---|---|---|---|---|---|
| `science/multi-workflow` | 完整研發分支 | `a33683a` | `67df8b6` | `fb45dd3` | `f292d13` | `338ebab` | 本報告置於後續乾淨提交 |
| `integration/science-assets` | 精簡部署分支 | `32ce62f` | `792136c` | `d85eace` | `d17e0f3` | `774c067` | 與完整分支同步 cherry-pick |

### 1.2 版本不可變保護與插件驗證（10 / 10 `PASS`）

- 嚴格遵守 `gx-h/gx_core/plugins/cli.py` 與 `gx-h/gx_core/capabilities/registry.py` 之已發布版本不可變保護：**零改動**任何既有 `1.0.0/` 插件包檔案，既有 `CONTRACT_SHA` 維持不變（`67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450`）。
- 新發布 5 個 `1.1.0` 插件包（4 個 `@2` 科學計算能力 ＋ 1 個 `@1.1.0` 知識 Skill），並同步更新 `gx-h/contracts/science_io.schema.json`、`gx-h/config/workflow_packages.json`、`gx-h/config/science_site_access.json` 與 `gx-h/gx_core/p0/catalog_index.py` 預設版本降冪排序，確保所有新開 Goal 預設發現並綁定 `1.1.0` / `@2`，同時完整保留 `1.0.0` / `@1` 向下相容歷史 Run 與舊 Recipe。
- 雙分支獨立執行 `bin/gx-p0 plugin verify` 驗證全部 10 個插件包（`1.0.0` × 5 ＋ `1.1.0` × 5），結果均為 **`"failures": {}`**：
  - `org.gx.macrocycle-target-prep@1.0.0` / `@1.1.0`（`06c759dc...`）
  - `org.gx.macrocycle-boltzgen@1.0.0` / `@1.1.0`（`8813eadb...`）
  - `org.gx.macrocycle-stage1-filter@1.0.0` / `@1.1.0`（`7ffe7c2d...`）
  - `org.gx.macrocycle-cofold-eval@1.0.0` / `@1.1.0`（`9e1e30a1...`）
  - `org.gx.knowledge.macrocycle-design-playbook@1.0.0` / `@1.1.0`（`f87e5144...`）

### 1.3 Kimi `k3.1-pro` `effort="max"` 全線配置與探針確認

- 依用戶指令，在 [kimi-full.json](../gx-h/config/profiles/kimi-full.json)、[hybrid-mode-a.json](../gx-h/config/profiles/hybrid-mode-a.json) 與 [pools.py](../gx-h/gx_core/p0/pools.py) 中將 Kimi `k3.1-pro` 統一設定為 `effort = "max"`（含 `default_reasoning_level`、`model_reasoning_effort` 與 `multi_agent_reasoning_effort`）。
- 實機端點探針確認 Kimi Responses API 接受 `reasoning: {"effort": "max"}`（`HTTP 200 status=completed`），`bin/gx-p0 doctor --brain-mode mode-a` 回報 `ready: true`、`required_efforts: ["max"]`，且下方 Mode A 實機整合 Run 全部 25 個 Kimi 回合與 3 個 OAuth 回合皆實測執行於 `effort="max"`。

---

## 2. 階段零：四個基線最小紅燈 → 修復後綠燈對照

修改任何生產程式碼前，已於基線（`a33683a` / `32ce62f`）完整重現並封存四項紅燈（`/tmp/gx-repair-v2/red_lights/red_lights_summary.json`）：

| 編號 | 漏洞類別 | 基線紅燈實證（修改前） | 修復後綠燈實證（修改後） | 驗證用例 |
|---|---|---|---|---|
| **RL0** | `acceptance/run_suites.sh` 吞退出碼與多區塊少算 | 注入 `harness` 失敗（`exit=1`）與 `historical` 兩段摘要（`10+2=12`）時，總腳本仍回傳 **`exit=0`** 且只計 `ran=2` | 精準解析每份 log 全部 `Ran/OK/FAILED` 區塊，正確累計 **`ran=12`（`blocks=2`）**、區分 `skipped` vs `env_unexecuted`，且任一必需套件失敗時回傳 **`exit=1`** 並列出 `failed_suites=["harness"]` | `test_run_suites_sh_negative_injection_and_multiblock_aggregation` |
| **RL1** | `boltz2_cofold_eval@1` 錯位誤放（`passed_all=True`） | 輸入「環閉合 `1.33 Å`、遠離禁區 `14.0186 Å`、熱點可對位但 `0/6` 命中、偏移 `23.5 Å`」夾具，`@1` 誤標 `denominators.passed=1` | `@2` 輸出三欄正交判定：`geometry_verdict=PASS`、`site_contact_verdict=FAIL`、`pose_preservation_verdict=FAIL`、`overall_verdict=REJECTED`、`passed_all=False`、`denominators.passed=0` | `test_04_mis_site_rejection_red_light_1_to_green` |
| **RL2** | 共享 `source_id` 跨報告連帶採納污染 | 報告 A、B 共用同一底層 `source_id`；Lead 只讀並引用 A 與該共享 `source_id`，基線 `seat_routing.py` 將 B 一併標為 `LEAD_ADOPTED` 並回填偽造 `read_at` | 改用 `p0_report_handoff_facts` 四態正交表且僅按直接 `report_ref` 或報告獨佔產物記帳：A 具 `decision_cited`，**B 維持 `REPORT_DELIVERED`，`explicit_body_read=False`、`decision_cited=False`** | `test_red_light_2_shared_source_id_never_pollutes_sibling_report` |
| **RL3** | Gate 11 舊版審計器三大盲區（缺證仍通過） | ① 空 Run `0=0` 判 `passed=True`；② 同時刪除必需產物檔與 DB 登記列仍 `passed=True`；③ 刪除磁碟原始 rollout 後僅靠 SQLite 欄位仍 `passed=True` | 新版嚴格獨立審計於上述三例＋保數換人＋跨 Run 補數全數 fail-closed（`passed=False`、`strict_v2_verdict=FAIL`），並由 7 維對帳台帳精確定位 `missing`／`mismatched` | `Gate11AuditorRepairV2Tests`（`test_negative_1`–`6`） |

---

## 3. 核心架構與程式碼改造摘要

### 3.1 Repair 1：科學判定分欄與版本化升版（`1.1.0` / `@2`）

- **版本化契約**（[science_io.schema.json](../gx-h/contracts/science_io.schema.json)）：新增 `gx.target_spec/2`、`gx.evaluation_criteria/1`（觀察前凍結）與 `gx.candidate_cohort/2`，向下相容 `/1`。
- **`macrocycle-target-prep@2`**（[target_prep.py](../gx-h/plugins/installed/org.gx.macrocycle-target-prep/1.1.0/job-scripts/target_prep.py)）：
  - 明確標註 `hotspot_origin`（`pi_specified` / `researcher_explicit` / `auto_surface_heuristic`），啟發式熱點永不自動升級為硬門檻或允許 `PROMOTABLE`；
  - 產出與 `target-spec.json` SHA-256 強綁定的觀察前凍結 `evaluation-criteria.json`（`gx.evaluation_criteria/1`），並拒絕互相矛盾的輸入組合。
- **`macrocycle-boltzgen-generate@2`**（[boltzgen_macrocycle.py](../gx-h/plugins/installed/org.gx.macrocycle-boltzgen/1.1.0/job-scripts/boltzgen_macrocycle.py)）與 **`macrocycle-stage1-filter@2`**（[stage1_filter.py](../gx-h/plugins/installed/org.gx.macrocycle-stage1-filter/1.1.0/job-scripts/stage1_filter.py)）：
  - 強制裸參數衝突拒收（禁止用鬆弛裸參數覆蓋凍結的 `TargetSpec`）；
  - 全程以原始有限浮點數比較（`3.99996 < 4.0` 拒收、`1.38004 > 1.38` 拒收），顯示值四捨五入絕不影響門檻判定；
  - 輸出完整 4 來源拓樸證據（`input_closure_requirement`、`raw_model_connectivity`、`gx_added_annotation` 標註 `counts_as_independent_evidence=false`、`coordinate_measured_closure`）。
- **`macrocycle-boltz2-cofold-eval@2`**（[boltz2_cofold_eval.py](../gx-h/plugins/installed/org.gx.macrocycle-cofold-eval/1.1.0/job-scripts/boltz2_cofold_eval.py)）：
  - 三欄正交判定：`geometry_verdict`、`site_contact_verdict`、`pose_preservation_verdict`（各取 `PASS | FAIL | UNKNOWN | N/A`）獨立計算，再依觀察前凍結的 `required_dimensions` 合成 `overall_verdict`（`PROMOTABLE | REJECTED | INSUFFICIENT_EVIDENCE`）；
  - 單體模式（如 `6BEN` 環閉合驗證）將位點與複合物姿態標為 `N/A`，不受誤傷；受體鏈缺失或必檢熱點無法對位時 fail-closed 標為 `UNKNOWN` → `INSUFFICIENT_EVIDENCE`；
  - 輸出 `site_contact`、`forbidden_clearance`、`pose_alignment` 完整四分母（`requested_count / mapped_count / evaluable_count / hit_count` ＋ `unmapped_reasons`）。

### 3.2 Repair 2：跨腦四態正交事實記帳、准入版本核對與通用子 Agent 拒收升級

- **新資料庫遷移**（[zzzzzzzzzzzz_repair_v2_handoffs.sql](../gx-h/gx_core/p0/zzzzzzzzzzzz_repair_v2_handoffs.sql)）：新增 `p0_report_handoff_facts` 與 `p0_branch_adopted_versions` 兩張持久表，透過 `store.py` 自動遷移安裝於新舊資料庫。
- **四類正交交接事實**（[seat_routing.py](../gx-h/gx_core/p0/seat_routing.py)、[root_delivery.py](../gx-h/gx_core/p0/root_delivery.py)、[roots.py](../gx-h/gx_core/p0/roots.py)、[v6_decisions.py](../gx-h/gx_core/p0/v6_decisions.py)）：
  1. `summary_delivered`：僅記錄 brief 摘要送達，絕不回填 `explicit_body_read`；
  2. `explicit_body_read`：記錄實際呼叫 `gx_read_artifact` 之真實 `actor_kind`（`lead` / `module` / `native_subagent`，原生子 Agent 絕不誤歸給 Lead）、`read_scope`（`full` / `partial`）與精確 `page_range_json`；
  3. `decision_cited`：僅在決策直接引用 `report_ref` 或該報告獨佔產物時入帳，徹底根除共享 `source_id` 連帶污染；
  4. `action_materialized`：獨立記錄由該報告具體落地的 `job_admitted`、`branch_revision`、`decision_stop` 等實體動作。
- **Job 准入單點分支版本核對**（[manifest.py](../gx-h/gx_core/p0/manifest.py)）：
  - 在 `manifest.admit` 統一比對 Job 輸入的 `target_spec`、`candidate_cohort`、`evaluation_criteria` 與 `p0_branch_adopted_versions` 中該分支（無則回退 `run`）的當前採用版本；
  - 吻合時將 `branch_version_verification` 回執（`status: "verified"`、核對角色與 SHA-256、統治 `decision_ref`）寫入執行 manifest；
  - 過期草稿或跨分支錯配當場拒絕准入；多分支各自持有不同採用版本可並行無干擾；已准入在途 Job 於後續修訂或重啟時保持原始凍結版本不變。
- **用戶核准之通用 Harness 強化**：
  - **非度量識別碼白名單擴充**（[v621_metrics.py](../gx-h/gx_core/p0/v621_metrics.py)）：精準放行非度量識別碼（如 `boltzgen-001`、`boltz2-000`、`Boltz-2`、`Stage 1`/`Stage-2`、`Gate 11`、`gx.candidate_cohort/2`、`A:160`、`A:285-290`、`SER160`、`R285-S290`、`A0A0K8P6T7`、`gxa_...`、`2026-11-30`），同時將 `@version` 豁免嚴格限定為當前 Run 實際綁定／註冊／安裝之能力、技能與插件版本（偽造如 `deposited-chain-geometry@99` 與任何真實裸科學數字如 `3.06 Å`、`0.688`、`149/164`、`101–120`、`rmsd-2` 均維持嚴格拒收）；
  - **通用子 Agent 反覆拒收升級至 Run Lead／主 Agent 驗證**（[terminal_products.py](../gx-h/gx_core/p0/terminal_products.py)、[v62_reports.py](../gx-h/gx_core/p0/v62_reports.py)、[v62_lead.py](../gx-h/gx_core/p0/v62_lead.py)、[driver.py](../gx-h/gx_core/p0/driver.py)）：適用於任意委派子 Agent／模組與任意結構性拒收類別（`module_report_structure`、`product_structure` 等）；達 `GX_REPAIR_LIMIT` 時寫入 `v62.subagent.rejection_escalated` 事件，重試耗盡時自動回交附帶完整 `partial_handoff.rejection_escalation`（拒收錯誤歷程與已完成產物清單）之 `PARTIAL` 報告並強制喚醒 Run Lead，同步於 Lead brief 與主 Agent `snapshot()` 呈現 `subagent_rejection_escalations` 供介入驗證與決策。

### 3.3 Repair 3：Gate 11 單 Run 上游義務獨立審計器

- **純標準庫獨立性**（[audit_macrocycle_capstone.py](../acceptance/science_plugins/audit_macrocycle_capstone.py)）：經 AST 靜態測試確認零 import `gx_core` 或插件代碼，內建純標準庫 mmCIF 解析與 Horn 四元數 Kabsch 對齊，以原始浮點數與獨立容差（`0.001 Å`）從零重算閉合鍵長、禁區間隙、熱點覆蓋率與三欄判定。
- **單 Run 鎖定與三來源上游義務**：強制鎖定單一 `run_id`，拒絕跨 Run 補數；以 Goal 義務、已准入 Job 的 `output_declarations`、任務與決策引用構成 `expected`，並輸出完整 **7 維對帳台帳**（`expected / present / matched / missing / mismatched / unexpected / duplicate`），分列 `obligations`、`artifacts`、`turns`、`subagents` 四個維度。
- **全回合磁碟原始 Rollout 核驗**：嚴格模式下核驗 `p0_root_turn_usage` 中所有已結算原生回合（含自然 `completed` 與終止產物正常中斷 `interrupted`）之磁碟原始 JSONL rollout 檔（`session_meta`、provider、model、`response_id`、終止回執與子 Agent 委派回執）；歷史封存模式明確分欄呈現 `historical_verdict` vs `strict_v2_verdict` 並將 v2 前未採集項標為 `HISTORICAL_UNCOLLECTED`。

---

## 4. 固定預算 Mode A 真機 GPU 整合簽收結果

### 4.1 實機 Run 摘要（已去敏）

- **Run ID**：`gxr_01m8mwgv4qh1am1h26`（`run_key`: `repair-v2-mode-a-live-clean`）
- **Goal 終態**：`v6_goals.status = CLOSED`，`runs.status = STOPPED`（自然收口，0 額外重抽）
- **雙池路由與推理等級實測（`p0_roots` 全量 26 根／28 回合）**：

| Pool | Provider | Model | Effort | Seat Category | Roots | 磁碟原始 Rollout 驗證通過回合 |
|---|---|---|---|---|---:|---:|
| `kimi` | `kimi` | `k3.1-pro` | **`max`** | `run_lead` | 15 | 25 / 25（`VERIFIED (provider=kimi)`） |
| `kimi` | `kimi` | `k3.1-pro` | **`max`** | `compute_design` | 7 | （同上計入 Kimi 總回合） |
| `kimi` | `kimi` | `k3.1-pro` | **`max`** | `main` | 1 | （同上計入 Kimi 總回合） |
| `oauth` | `openai` | `gpt-6.2-astra` | **`max`** | `science_analysis` | 2 | 3 / 3（`VERIFIED (provider=openai)`） |
| `oauth` | `openai` | `gpt-6.2-astra` | **`max`** | `evidence_audit` | 1 | （同上計入 OpenAI 總回合） |
| **合計** | — | — | **全線 `max`** | **5 席位全覆蓋** | **26** | **28 / 28（100% 原始磁碟驗證）** |

### 4.2 四階段 `@2` 科學計算 Job 與准入版本驗證

| 階段 | Job ID | 能力版本 | 狀態 / 退出碼 | `branch_version_verification` 准入回執 |
|---|---|---|---|---|
| Stage 0 | `gxj_01m8mwtnwaqxss0dn1` | `macrocycle-target-prep@2` | `SUCCEEDED` (`0`) | `status=no_governing_adoption`（產生並凍結 `TargetSpec` + `EvaluationCriteria`） |
| Stage 1a | `gxj_01m8mz28gd1fazztwc` | `macrocycle-boltzgen-generate@2`（GPU） | `SUCCEEDED` (`0`) | **`status=verified`**（`target_spec` SHA-256 `4c9ffee0...` 吻合） |
| Stage 1b | `gxj_01m8mz8af70k42rh1v` | `macrocycle-stage1-filter@2` | `SUCCEEDED` (`0`) | **`status=verified`**（`target_spec` SHA-256 `4c9ffee0...` 吻合） |
| Stage 2 | `gxj_01m8mzesd39ry3awdr` | `macrocycle-boltz2-cofold-eval@2`（GPU） | `SUCCEEDED` (`0`) | **`status=verified`**（`target_spec` ＋ `evaluation_criteria` `d3bbe057...` 雙吻合） |

### 4.3 Stage-2 實測三欄科學判定、四分母與四來源拓樸證據（`gx.candidate_cohort/2`）

候選 `boltz2-000`（來自 `gxa_01m8mzh1344wvgc0xw`，`VVTNGKVFKGG` / `head_tail:FKGGVVTNGKV`）於 H800 GPU 執行 Boltz-2 複折實測結果：

- **觀察前凍結規則**：`applicable_scope = complex_site_targeted`、`hotspot_origin = pi_specified`（`A:285-290`）、`required_dimensions = ["geometry", "site_contact"]`（`pose_preservation` 診斷性報告，不作硬門檻）。
- **原始浮點讀數（`raw_measurements`）**：
  - `closure_bond_length_angstrom`: **`1.321402638146299 Å`**（落於 `[1.28, 1.38] Å`，環閉合完整）
  - `min_forbidden_clearance_angstrom`: **`3.05793382101379 Å`**（`< 4.0 Å`，2/3 催化三聯體禁區殘基遭入侵）
  - `hotspot_coverage_fraction`: **`0.0`**（6 個 PI 指定熱點全數對位成功，命中 `0/6`）
  - `complex_binder_pose_rmsd_angstrom`: **`32.774475770910584 Å`**（複折後大距離偏移至催化口袋）
- **四分母（`mapping_denominators`）**：
  - `site_contact`: `requested=6, mapped=6, evaluable=6, hit=0, unmapped_reasons=[]`
  - `forbidden_clearance`: `requested=3, mapped=3, evaluable=3, hit=2, unmapped_reasons=[]`
  - `pose_alignment`: `requested=265, mapped=265, evaluable=265, hit=265, unmapped_reasons=[]`
- **四來源拓樸證據（`topology_evidence`）**：
  1. `input_closure_requirement`: `cyclic_requested=true`（`Boltz-2 YAML cyclic=true, --use_potentials`）
  2. `raw_model_connectivity`: `present=false, declared_connections=0, inspected_before_gx_annotation=true`（`cofold_input_model_0.cif`）
  3. `gx_added_annotation`: `appended=true, counts_as_independent_evidence=false`
  4. `coordinate_measured_closure`: `atom_pair="C_last-N_first", raw_bond_length_angstrom=1.321402638146299, in_range=true`
- **三欄正交判定與最終結論**：
  - `geometry_verdict = FAIL`（禁區入侵 `3.05793382101379 < 4.0 Å`）
  - `site_contact_verdict = FAIL`（錯位 `0/6` 熱點命中）
  - `pose_preservation_verdict = FAIL`（診斷性偏移 `32.774 Å`）
  - **`overall_verdict = REJECTED`**（`passed_all = false`；候選分布：`unique_candidates=4, promotable=0, rejected=1, insufficient_evidence=0, unselected=3, unexecuted=0`）

### 4.4 跨腦四態事實台帳（`p0_report_handoff_facts` 共 63 筆，100% 獨立核對通過）

| 事實類型（`fact_kind`） | 行為者（`actor_kind`） | 範圍／動作細項 | 筆數 |
|---|---|---|---:|
| `summary_delivered` | `lead` | `read_scope = summary` | 22 |
| `explicit_body_read` | `lead` | `read_scope = full` | 14 |
| `explicit_body_read` | `lead` | `read_scope = partial`（分頁／端點讀取） | 2 |
| `explicit_body_read` | `module` | `read_scope = full` | 3 |
| `decision_cited` | `lead` | 直接引用 `report_ref` 或報告獨佔產物 | 16 |
| `action_materialized` | `lead` | `action_kind = job_admitted`（3）＋ `decision_stop`（3） | 6 |
| **合計** | — | **四類正交事實全覆蓋** | **63** |

### 4.5 Gate 11 嚴格審計完整 7 維對帳台帳（`--expected-mode mode-a --require-complete --require-v2`）

- **審計結果**：**`passed = true`、`strict_v2_verdict = PASS`、`errors = []`、退出碼 `0`**
- **獨立重算核對**：81/81 磁碟產物 SHA-256 零不符、3/3 候選佇列 Duval 去重與分母完全對帳、7/7 結構檔原始浮點幾何重算於 `0.001 Å` 容差內零偏差、8/8 Job 輸入血統與 4/4 分支採用版本核對全過、63/63 交接事實全過。

| 對帳維度（`scope`） | `expected` | `present` | `matched` | `missing` | `mismatched` | `unexpected` | `duplicate` |
|---|---:|---:|---:|---:|---:|---:|---:|
| `obligations` | 14 | 14 | 14 | 0 | 0 | 0 | 0 |
| `artifacts` | 54 | 81 | 54 | 0 | 0 | 0 | 0 |
| `turns`（`25 kimi` + `3 openai`） | 28 | 28 | 28 | 0 | 0 | 0 | 0 |
| `subagents`（`NONE_DELEGATED_OK`） | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| **TOTAL** | **96** | **123** | **96** | **0** | **0** | **0** | **0** |

---

## 5. 歷史封存（`67df8b6`）Run 獨立審計與冷重開零新增驗證

以 `--historical --require-complete` 審計前序 `67df8b6` 兩次封存實跑，嚴格區分 `historical_verdict` 與 `strict_v2_verdict`，絕不偽造回填：

| 封存 Run | Run ID | Mode | `historical_verdict` | `strict_v2_verdict` | 7 維對帳（`matched/expected`, `missing/mismatched`） | 磁碟 Rollout 核驗 | `HISTORICAL_UNCOLLECTED` 類別 | 冷重開前後 `(jobs, turns)` |
|---|---|---|---|---|---|---|---|---|
| `capstone-full-kimi` | `gxr_01m8k6ebrbd172kcge` | `kimi` | `PASS` | `HISTORICAL_INCOMPLETE` | `127/127`, `0/0` | `33/33` 通過 | `handoff_facts_table`, `capability_version`, `execution_manifest_v2`, `cohort_schema` | `(8, 53) → (8, 53)` (`+0, +0`) |
| `capstone-mode-a` | `gxr_01m8m0v9ra5j1d9tef` | `mode-a` | `PASS` | `HISTORICAL_INCOMPLETE` | `156/156`, `0/0` | `37/37` 通過 | `handoff_facts_table`, `capability_version`, `execution_manifest_v2`, `cohort_schema` | `(15, 38) → (15, 38)` (`+0, +0`) |

---

## 6. 雙分支完整回歸總入口 `acceptance/run_suites.sh` 實測明細

兩分支皆在潔淨檢出下獨立執行完整 5 套件回歸總入口（`historical`、`harness`、`engineering`、`science_plugins` 含 H800 GPU 實測、`dual_pool`），皆回傳**退出碼 `0`（`PASS`）**：

| 套件 | `science/multi-workflow`（`f292d13`） | `integration/science-assets`（`d17e0f3`） |
|---|---|---|
| `historical`（`harness_final/regressions.py`） | `PASS` (`exit=0`, `ran=69, passed=68, skipped=1, blocks=1`, 145s) | `PASS` (`exit=0`, `ran=69, passed=68, skipped=1, blocks=1`, 130s) |
| `harness`（`harness_refactor/integration/regressions.py`） | `PASS` (`exit=0`, `ran=92, passed=90, env_unexecuted=2, blocks=1`, 117s) | `PASS` (`exit=0`, `ran=92, passed=92, env_unexecuted=0, blocks=1`, 111s) |
| `engineering`（`harness_integrity/deploy/regressions.py`） | `PASS` (`exit=0`, `ran=114, passed=112, skipped=2, blocks=1`, 369s) | `PASS` (`exit=0`, `ran=114, passed=112, skipped=2, blocks=1`, 376s) |
| `science_plugins`（`science_plugins/regressions.py`，含 GPU） | `PASS` (`exit=0`, `ran=64, passed=64, skipped=0, blocks=11`, 213s) | `PASS` (`exit=0`, `ran=64, passed=63, skipped=1, blocks=11`, 209s) |
| `dual_pool`（`gx-h/tests/test_dual_pool_mode_a.py`） | `PASS` (`exit=0`, `ran=11, passed=11, blocks=1`, 1s) | `PASS` (`exit=0`, `ran=11, passed=11, blocks=1`, 1s) |
| **合計（`TOTAL`）** | **`status=PASS, exit=0, ran=350, passed=345, failed=0, errors=0, skipped=3, env_unexecuted=2`** | **`status=PASS, exit=0, ran=350, passed=346, failed=0, errors=0, skipped=4, env_unexecuted=0`** |

- `@version` 註冊嚴格綁定修正提交（`338ebab` / `774c067`）後，已於最新 HEAD 複驗 `science_plugins`（`64/64` 含 GPU）、`dual_pool`（`11/11`）、`test_v62_modules_publication`（`4/4`）、`test_verified_metrics`（`5/5`）、`test_report_retries`（`3/3`）、`test_research_metric_text`（`2/2`）及相關核心單元測試（`test_p0_cold_input`、`test_p0_review_sources`、`test_phase2a_driver`、`test_v3_dispatch`）全數 `OK`。

---

## 7. 十二項退出門禁逐項核驗清單（12 / 12 `PASS`）

| # | 門禁要求 | 狀態 | 關鍵證據 |
|---|---|---|---|
| 1 | `run_suites.sh` 修復退出碼吞錯與多區塊少算，通過負向注入單測 | **PASS** | `RL0 → GREEN`；注入單一失敗回傳 `exit=1`、`blocks=11` 完整加總 |
| 2 | 四個基線紅燈於改碼前完整捕獲並封存，改碼後全轉綠 | **PASS** | `RL0`–`RL3` 紅燈封存檔 ＋ `test_repair_v2_*` 全綠 |
| 3 | 嚴守 `1.0.0` / `@1` 不可變與 `CONTRACT_SHA` 保護，新發布 `1.1.0` / `@2` 並預設發現 | **PASS** | `1.0.0/` 零改動、`CONTRACT_SHA` 不變、10/10 `plugin verify` 無失敗、`catalog_index` 降冪優先 `@2` |
| 4 | 科學三欄正交判定、觀察前凍結規則、原始浮點邊界與 `auto_surface_heuristic` 絕不自動晉級 | **PASS** | `test_repair_v2_science_verdicts.py` 12/12 `PASS` ＋ 實機 `gx.candidate_cohort/2` 實測 |
| 5 | 四分母完整記錄、四來源拓樸證據分離與裸參數衝突拒收 | **PASS** | 實機 Stage-2 輸出 4 分母＋4 來源拓樸證據（`gx_added_annotation.counts_as_independent_evidence=false`） |
| 6 | 跨腦交接四態正交事實記帳（無共享 `source_id` 連帶污染、無摘要回填、子 Agent 真實歸屬） | **PASS** | `test_repair_v2_handoff_and_admission.py` 12/12 `PASS` ＋ 實機 63 筆正交事實全核過 |
| 7 | Job 准入單點分支採用版本核對（過期草稿拒收、多分支並行隔離、在途凍結不變） | **PASS** | 實機 BoltzGen／Stage-1／Boltz-2 全部寫入 `branch_version_verification.status=verified` |
| 8 | Gate 11 純標準庫零 `gx_core` 依賴、單 Run 鎖定、3 上游義務與 7 維對帳台帳 | **PASS** | `test_repair_v2_gate11_auditor.py` 14/14 `PASS`（含 AST 零依賴檢驗） |
| 9 | Gate 11 嚴格模式全數攔截 6 類缺證／篡改反例，且誠實通過完整陰性研究與 0 子 Agent Run | **PASS** | `test_negative_1`–`6` 全拒收、`test_positive_7`–`9` 全通過 |
| 10 | 歷史封存 `67df8b6` 雙 Run 分欄審計並標註 `HISTORICAL_UNCOLLECTED`，冷重開零新增 | **PASS** | `2A`（`127/127`, `33/33` turns）與 `2B`（`156/156`, `37/37` turns）皆 `PASS`/`HISTORICAL_INCOMPLETE`、`+0/+0` |
| 11 | 固定預算 Mode A 真機 GPU 全流程（`k3.1-pro max` + `gpt-6.2-astra max`）自然 `CLOSED` 並通過 Gate 11 嚴格審計 `PASS` | **PASS** | `gxr_01m8mwgv4qh1am1h26` 4/4 `@2` Jobs `SUCCEEDED`、28/28 磁碟 rollout 驗證、`96/96` 7 維對帳 `missing=0`、`strict_v2_verdict=PASS` |
| 12 | 雙分支同步提交、完整 `run_suites.sh` 雙雙退出碼 `0`、報告無斷鏈且無憑證洩漏、推送遠端 | **PASS** | `science/multi-workflow`（`350 ran, exit=0`）與 `integration/science-assets`（`350 ran, exit=0`）同步推送至 `AshHuHK/gx-h-v2` |
