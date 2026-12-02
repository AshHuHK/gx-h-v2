# GX 一体化升级施工与离线签收报告（终定版）

> 执行依据：`/inspire/ssd/project/sais-lifescience/public/linzq_hzh/audit_gx/gemini-code-1796236606240.md`  
> 目标分支：`wave2/full`（基于 `28885c4`，含 `675a1e7` 修复）  
> 签收方式：全离线验收矩阵（**0 生产 GPU 消耗、0 外网请求**）

---

## 1. 基线红线核验（全部通过）

| 红线项 | 验收结果 | 核验证据 |
|---|---|---|
| `CONTRACT_DIGEST` / `CONTRACT_SHA` 不可变 | **PASS** | `67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450`；`git diff -- gx-h/contracts/` 为空（0 字节改动） |
| 已签名插件包 0 字节改动 + 0 `.pyc` | **PASS** | `git diff -- gx-h/plugins/installed/` 为空；`find gx-h/plugins/installed -name '*.pyc'` 计数为 `0`；`EC4` 校准走版本化目录勘误（`errata_version: "wave3.1"`） |
| 三个独立特性开关 | **PASS** | `gx-h/config/feature_flags.json` + `gx-h/gx_core/p0/upgrade_flags.py` 独立控制 `enable_formal_version_routing`、`enable_evidence_table_and_async_audit`、`enable_cross_run_rsi`（含 `rsi_mode: off\|shadow\|canary\|on` 与 `rsi_canary_rules`）；默认全关/影子模式，互不耦合 |
| 零日常行政增量与遥测隔离 | **PASS** | 日常派工新增必填字段 `0`、必答消息 `0`、人工审批 `0`、经验打分 `0`、结题等待 `0 ms`、正常作业 Verifier 调用 `0`；后台诊断/异步终审/RSI 提取在既有 `gx_core/metrics.py` 增加 `telemetry_purpose` 标记，不回改已封存 `run` 账本 |
| 单写者短事务铁律 | **PASS** | `build_evidence_table` 与 `infer_input_conditions_from_materials` 严格在 SQLite 写事务外执行（事务内调用 `build_evidence_table` 显式抛出 `RuntimeError`）；`v6_native._call` 在 `store.transaction` 之前完成 RSI 预匹配 |
| Lead 自主选模权保留 | **PASS** | 未硬锁 `RFD4` 为必选单路主线，保持 Lead 按靶点特征自主选模权 |

---

## 2. 模块一：正式版本路由（`enable_formal_version_routing`）

### 2.1 新增与修改文件
- 配置：`gx-h/config/version_routing.json`、`gx-h/config/method_card_taxonomy.json`（版本化勘误支持）
- 核心实现：`gx-h/gx_core/p0/version_routing.py`、`gx-h/gx_core/p0/catalog_taxonomy.py`
- 持久化表：`gx-h/gx_core/p0/zzzzzzzzzzzzzzz_wave3_upgrade.sql`（`p0_node_routing_receipts`）
- 接线入口：`atomic_select.py`、`v624_operations.py`、`v6_decisions.py`、`v6_jobs.py`

### 2.2 `macrocycle-stage1-filter@5` 逐层验真回执（诚实收口，未倒逼改绿）

使用固定受体复合物正例（Chain A `MAGSTV` + 闭合环肽 Chain P `GAPGAP`）与受体链改写负例（Chain A `MAGSTV -> WYFSTV`，非 `forbidden_residues` 位点）直接运行已安装签名插件 `org.gx.macrocycle-stage1-filter@1.3.0`（`@5`）：

| 验真场景 | 正例结果 | 负例实际拦截方 (`actual_blocker`) | `@5` 本体结果 | `@5` 本体是否证实具备固定受体检查 | 兼容性判定 | 默认未锁版路由结论 |
|---|---|---|---|---|---|---|
| 默认正式派工入口 (`enforce_upstream_receptor_guard=False`) | `PROMOTABLE` (`exit_code=0`) | **`neither`** | `PROMOTABLE` (`exit_code=0`) | **`False`** | **`False`** | 诚实维持 **`macrocycle-stage1-filter@4`** + 输出缺口报告 |
| 上游入口开启受体完整性守卫 (`enforce_upstream_receptor_guard=True`) | `PROMOTABLE` (`exit_code=0`) | **`upstream_entry`** | `PROMOTABLE` (`exit_code=0`) | **`False`**（绝不将上游拦截虚报为 `@5` 本体能力） | **`False`** | 诚实维持 **`macrocycle-stage1-filter@4`** + 输出缺口报告 |

实测 4 项具体缺口（自动写入路由回执 `gap_report` 与 `config/version_routing.json`）：
1. `plugin_body_lacks_receptor_rewrite_check`：`@5` 本体放行被改写受体链 A（`MAGSTV -> WYFSTV`）并返回 `PROMOTABLE`。
2. `require_struct_conn_default_weakened`：`@4` 默认 `'true'` 而 `@5` 降级为 `'false'`。
3. `self_calibration_controls_absent`：`@5` 移除 `@4` 的三对照（`4DJS`/`7BOB`/`6RLV`）自校准门禁。
4. `acts_on_semantic_narrowing`：`@4` 声明 `acts_on.fixed_receptor=true, evaluated_entity=cyclic_peptide_binder`，而 `@5` 收缩为 `evaluated_entity=cyclic_peptide_structure`（且移除了 `fixed_receptor`）。

### 2.3 确定性三元组、锁版/重放铁律与相邻版本语义差
- 派工回执与 `p0_node_routing_receipts`、`v6.node.settled` 均自动记录确定性三元组 `(requested_capability, resolved_capability, resolution_source)`（零主观动机猜测）。
- 兼容性证实成立时（离线测试用 verified fixture 验证）未锁版新请求解析至新版（`verified_default_route`）；未证实成立时诚实保留 `@4`（`fallback_verified_binding`）并附具体 `gap_report`。
- 显式 `@4` 锁版（`explicit_pin`）、历史恢复与 `historical_replay=True`（`historical_replay_pin`）100% 按原绑定版本执行。
- 轻量发布语义检查 `check_adjacent_version_semantics` 针对 `@4 -> @5` 的 `acts_on.fixed_receptor` 与 `acts_on.evaluated_entity` 差异仅提示 1 次，重复调用静默。

---

## 3. 模块二：同源程序证据表 ＋ 零阻塞异步可选终审（`enable_evidence_table_and_async_audit`）

### 3.1 新增与修改文件
- 核心实现：`gx-h/gx_core/p0/evidence_audit_closeout.py`
- 持久化表：`p0_async_closeout_audits`（独立于 `p0_fault_incidents`，按 `run_id` 唯一主键幂等）
- `EC4` 勘误：`gx-h/config/method_card_taxonomy.json`（`errata_version: "wave3.1"`，标注 `independent_dimension` 与 `cannot_override_pose_rmsd_failure: true`，0 字节改动签名插件）
- 接线入口：`v6_decisions.py`、`v62_reports.py`、`research_report.py`、`research_page.py`

### 3.2 真实封存 `7ZKR` 运行库只读验真（`gxr_01m8vrbdxm8stye7pb`）
在只读模式（`mode=ro`）下对上一轮真实自主 run 执行 `build_evidence_table`：
- 证据表摘要：`e42260cb6e8be675`（共 `252` 行，覆盖 `16` 个候选）
- 可晋级候选：`0` 个（`overall_gate_status: "DIVERGENT"`）
- `UNMET`：`11` 项（含 `MPAAWEVLAPPVP` 跨模型姿态 RMSD 未过，保留原始精度与原件引用）
- `UNASSESSED`：`2` 项（`interface_developability_ec4` 与 `experimental_binding_kd`）
- `OBSERVED_NO_THRESHOLD`：`238` 项（无冻结通过线的辅助分值仅列数值与来源，绝不强编 `MET`）
- `ec4_independence`：`executed=false, cannot_override_pose_rmsd_failure=true`；专项单测进一步证实即便 `EC4` 实测 `MET`，`override_attempts_blocked=1`，绝不把 `2.097 Å > 2.0 Å` 改判为通过。

### 3.3 摘要越界专项与零阻塞收口验证
- 被动监听既有推荐事件（子席 `COMPLETE` 报告 / Lead `convergence` 摘要，0 新增草稿步骤）；纯模板复述证据时 `status=SKIPPED_TEMPLATE_ONLY` 且 Verifier 模型调用 `0` 次；单条可执行意见校验器拒绝凭 `Pro-Pro` 单一序列特征断定耗时或合成定论。
- **专项用例（Verifier `TIMED_OUT` + 第二次 `gx_close_run`）**：草稿标题/摘要写入“全面验证通过，MPAAWEVLAPPVP 已证实高亲和力”，证据表仍为 `UNMET (2.097 Å > 2.0 Å) / UNASSESSED (EC4, wet-lab KD)`：
  - `wait_ms == 0`、`extra_model_calls == 0`（首次超时收口与第二次调用均严格为 0）；
  - `REPORT.md` 与 `result.json` 共用同一 `evidence_table_digest`；
  - `REPORT.md` 的**标题、摘要、核心结论与客观证据表**完全不含“已证实高亲和力 / 全面验证通过”，并准确呈现 `2.097`、`UNMET`、`UNASSESSED`、`OBSERVED_NO_THRESHOLD`；
  - Lead 探索性越界陈述被自动隔离至独立段落 `## 假设与下一步建议`。

---

## 4. 模块三与模块四：双席自纠错 ＋ 闭环 RSI 离线签收矩阵（`enable_cross_run_rsi`）

### 4.1 新增与修改文件
- 核心实现：`gx-h/gx_core/p0/cross_run_rsi.py`
- 运行图显式重试关联表：`p0_node_retry_links`（位于运行 DB）
- 站点级经验库：`site_rsi.db`（与每局 `gx.db` 物理分离，包含 `rsi_experiences`、`rsi_exposures`、`rsi_outcomes`）
- 接线入口：`fault_triage.py`、`v6_native.py`（事务外预匹配）、`catalog_index.py`、`v6_jobs.py`（被动结果回收）

### 4.2 盘中自纠错与故障合并验证
- **严格 5 元组故障合并** `(run_id, handoff_edge, input_origin, method_version, error_signature)`：真实 `7ZKR` 4 个并发同因 `MPNN` 多链映射报错（`exit_code=2`）合并为 `1` 条事件（`occurrence_count=4`），且在途 `DIAGNOSING` 期间并发事件自动并入（`diagnostic_eligible=False`，最多唤醒 1 次）；仅 `exit_code=2` 相同但报错签名不同（`unsupported target_spec schema`）的两个失败严格保持为 `2` 条独立事件。
- **纯工程自愈边界**：`env_reprobe` / `transient_retry` / 已验证保身份·保链·保单位 `TransformMacro` 复用上游 GPU 产物；静默改科学参数、改锁链掩码或相同输入二次复败立即返回原决策入口。
- **固定对象改写与张冠李戴隔离**：链 A 改写或实体错配仅 `BLOCKED` 受影响分支及下游节点，无关兄弟分支保持 `PENDING` 不受干扰。
- **严禁盲配与灰度发布**：缺失 `explicit_retry_link_verified` 或 `chain_integrity_verified` 一律留置 `pending_verification`（0 匹配）；未过正/边界/合法对照留置 `shadow`（`displayed_to_seat=0`）；支持按 `(capability_id, capability_version, input_conditions)` 灰度；单席最多 2 条提示，经验库离线时 `mode=offline` 优雅降级为 0 提示、0 报错。

### 4.3 全新 `--state` 启闭对照矩阵结果（ON vs OFF）

| 对照用例 | 输入条件 | RSI OFF | RSI ON（标准 `gx_query_catalog`，0 新增字段） | 结论 |
|---|---|---|---|---|
| `7ZKR` `mpnn-sequence-design@2` | 多链复合物（A+P），`TargetSpec` 仅声明保护链 A | 0 提示；首派失败需 1 轮恢复（`recovery_rounds=1`） | 匹配 1 条 `ToolPrior`（显式传 `binder_chain='P'` 保链 A）；首派成功（`first_valid_dispatch_succeeded=True, recovery_rounds=0`），锁链 A 0 突变 | **PASS** |
| 合法异构对照 1：单链单体 | 仅链 A (`chain_count=1`) | 0 提示 | **0 提示、0 误拦** | **PASS** |
| 合法异构对照 2：已声明 `binder` 链 B | 多链复合物（A+B），`TargetSpec` 已声明 `entities[].role='binder'` | 0 提示 | **0 提示、0 误拦** | **PASS** |
| 酶学文献盲评：混合耦合体系 | `coupled_enzyme_mixed_system=True, direct_single_enzyme_measurement=False` | 0 提示 | 匹配 1 条 `ToolPrior`，防止将混合耦合体系动力学误归因至单酶 | **PASS** |
| 酶学文献盲评：单酶直接实测 | `coupled_enzyme_mixed_system=False, direct_single_enzyme_measurement=True` | 0 提示 | **0 提示、0 误拦** | **PASS** |
| 完整闭环追踪链 | 被动监听 `v6.node.settled` 自动回收结果（免 Lead 打分） | 已封存 OFF 运行账本 0 改动 | `trace_chain()` 完整生成 `source_run (gxr_01m8vrbdxm8stye7pb) -> experience -> exposure -> outcome` 及关联 `event_id` | **PASS** |
| 单条经验一键撤回 | `retract_experience("tp_7zkr_mpnn_multichain", 1)` | — | 下一次查询即时返回 **0 提示**；酶学经验与其他开关完全不受影响 | **PASS** |

---

## 5. 自动化测试与回归门禁汇总

| 测试套件 | 运行环境 | 结果 | 说明 |
|---|---|---|---|
| `tests.test_wave3_integrated_upgrade` | `.venv/bin/python` | **14 / 14 PASS** (`11.68s`) | 全覆盖模块 1–4、红线核验、真实 `@5` 子进程、真实 `gx_decide_revision`/`gx_close_run`/`research_report.export` 及全新 `--state` ON vs OFF 矩阵 |
| `tests.test_wave3_macrocycle_overhaul` + `test_wave2_macrocycle_catalog` + `test_science_capability_views` + `test_science_capability_collections` | `python3` (conda) | **19 / 19 PASS** (`13.19s`) | Wave 3 大环肽目录、Eval/Workflow 卡与能力视图 0 回归 |
| `tests.test_wave2_brain_autonomy` | `.venv/bin/python` | **18 / 19 PASS** (`70.33s`) | `test_01`–`test_06`、`test_08`–`test_19` 全部通过（0 新回归）；`test_07` 为既有的 `c7f66c6` 权重调整导致 `protenix-v2-fold-msa@1` 在“多序列比對”检索排位高于 `af3-msa-template-search@3`（本次未改动该目录权重） |
