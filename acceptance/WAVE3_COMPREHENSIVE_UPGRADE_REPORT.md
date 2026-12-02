# GX 综合升级最终验收报告｜方法卡分层选型、固定受体、候选评分血缘与异常恢复

- **分支与工作树**：`wave2/full`（`/tmp/gx-wave1/wt-full`）
- **核心代码提交**：`7eae2ab`（基线 `f1c3e4a` / `d6e857f`）
- **日期（UTC）**：`2026-12-01`
- **实施取舍总则**：默认由 Lead 自主选卡、组合工作流和调整研究顺序；目录分类用于发现、排序与解释；仅对明确的产物冲突、必要输入缺失或可复核的身份错误阻断受影响操作；分类未知保留探索空间，证据不足如实记录；正常路径 0 额外必填表、前置搜索、审批或验证子席回合。

---

## 一、默认路由、新增/升级包与契约完整性基线

### 1.1 不可变基线校验（在干净提交树 `7eae2ab` 上复核）

| 检查项 | 实测结果 | 证据来源 |
| --- | --- | --- |
| `CONTRACT_SHA` 恒等 | `67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450`（0 字节变动） | `test_01_contract_sha_and_immutability_of_v1_v2_packages` PASS；`git diff f1c3e4a -- gx-h/contracts gx-h/gx_core/p0/db_schema.sql` 为空 |
| 历史 74 个 Wave 1 插件包 | `74` 个包，对比 `f1c3e4a` 变动 `0` 字节 | `git diff f1c3e4a -- <74 Wave 1 packages>` 字节数 `0` |
| 全量插件校验 `bin/gx-p0 plugin verify` | **85 / 85 PASS**（`returncode=0`, `failures={}`） | 85 个 `ID@VERSION` 一次全检通过 |
| 插件目录字节码残留 | `0` 个 `.pyc` / `__pycache__` | `gx-h/plugins/installed/` 递归扫描与 `test_pin_integrity` 4/4 PASS |
| 分类真源表 `gx-h/config/method_card_taxonomy.json` | `103` 条摘要绑定条目覆盖全站 `118` 张能力卡（含新版卡内建 `catalog_taxonomy.json`） | `test_01_dim1_unified_base_set_six_views_readiness_multipath_and_bilingual` PASS |

### 1.2 升级后默认方法路由与包级固定钉（`gx-h/config/workflow_packages.json`）

| 能力路由（默认推荐版本） | 对应插件包 | 包 SHA-256 Pin | 核心升级职责 |
| --- | --- | --- | --- |
| `mpnn-sequence-design@2` | `org.gx.seq-mpnn/1.1.0` | `bd6d7efae3e27eb45b18577361122be76f8a2e238cdb28688243b62ce733b5a0` | `TargetSpec` 固定受体默认 0 突变，`fixed_positions` 按输入 3D 坐标解析与 `effective_design_mask` 审计回执 |
| `rosetta-macrocycle-bridge@1` | `org.gx.macrocycle-rosetta-bridge/1.0.0` | `e1b697d4427a42e5f52127f4a9612fae8f1e89053dddd398470505922481f549` | 环肽序列→全原子 3D 衍生结构桥接，出口强核受体未变 + 环化闭环键长/几何 + 序列逐残基匹配，失败自动隔离 |
| `rosetta-interface-filter@2` | `org.gx.biophys-filter/1.2.0` | `20954c387377bf6c15f75308f97720fe884ac40d5d351374fba87b87bb898b87` | 评分坐标实际读取 SHA-256 闭环；阻断母骨架冒充重设计衍生候选（`parent_scaffold_impersonation_blocked`）；保留显式 `baseline_control` 隔离基线对照 |
| `macrocycle-boltz2-cofold-eval@5` | `org.gx.macrocycle-cofold-eval/1.3.0` | `536cdbe26389cd5f4364c27d13c7f172f4ec2362481c86fc6ee7295d22996085` | 原生 CCD/修饰输入映射（零静默替代）、显式共价键约束、上游 `parse_boltz_schema` 解析图核对与同序实体碰撞防御、输出 3D 手性体积复算与 Gate 11 同源独立重算 |

---

## 二、核心架构改动清单

1. **目录可见底集统一与三级方法卡分类（`catalog_taxonomy.py`、`capability_views.py`、`catalog_index.py`、`v62_catalog.py`、`v6_native.py`、`v62_native.py`、`method_card_taxonomy.json`）**
   - 解耦「全量可见底集」与「当前就绪度」，显式分离展示 `installed`、`env_ready`、`authorized`、`input_ready`。
   - 6 个快捷视图（`all`、`active`、`ready`、`design`、`evaluation`、`reference`）共享同一底集与 3 级分类（`domain / activity / task`），支持中英双语检索、按对象标签过滤与多路径并列暴露（如 `rfd4`、`rfpeptides`、`boltzgen`、MPNN、Rosetta Bridge/Filter、Boltz-2/AF3/Protenix）。
   - `gx_query_catalog` 原生工具模式（`v6_native._call` + `v62_native.query_tool`）原生放行 `view`、`taxonomy_domain`、`taxonomy_activity`、`taxonomy_task`、`object_tag`，零前置仪式。
2. **三分法选型护栏（`method_selection_guard.py`、`v6_decisions.py`）**
   - 在 `v6_decisions.prepare()` 阶段先于环境探针执行 `enforce_decision_nodes`：
     - **明确冲突（`method_product_conflict`）**：如将基序支架工具（`apnovo-motif-scaffold@2`）派往明确环肽结合体任务时，精准阻断受影响节点并给出替代同族建议，不波及其他节点；
     - **匹配**：在基序支架任务（含中文「催化基序 / 基序支架 / 围绕基序构建」等表达）下正常放行 `apnovo-motif-scaffold@2`；
     - **尚不确定**：对缺乏三级分类标签的历史老卡默认放行探索，杜绝行政锁死。
3. **固定受体、桥接出口核验与评分血缘防冒充（`mpnn_design_v2.py`、`rosetta_macrocycle_bridge.py`、`rosetta_interface_v2.py`）**
   - `mpnn-sequence-design@2` 从 `TargetSpec` 锁定受体链为不可变，校验设计后序列与 `fixed_positions` 逐位一致，并输出 `effective_design_mask` 审计元数据。
   - `rosetta-macrocycle-bridge@1` 落盘带独立 SHA-256 的衍生结构，并在出口校验 `bridge_exit_verification`（受体 0 突变、环化键长/几何、设计序列 100% 匹配），任一不符即隔离（`quarantined=True`）且禁止向下游放行。
   - `rosetta-interface-filter@2` 校验实际读取的 3D 坐标与目标候选 `member_id`、衍生 SHA-256 及序列，拦截母骨架冒充衍生候选，同时允许 `scoring_role="baseline_control"` 显式记录基线而不误归入候选得分。
4. **Boltz-2 `@5` 化学身份、解析图校验与 Gate 11 同源独立复核（`boltz2_cofold_eval.py`、`audit_macrocycle_capstone.py`）**
   - 取消 L-AA / 规范残基静默替代；所有 D-AA 与非规范 CCD 均显式落入 `modifications` 并检查本地 `mols/` 词典可用性；未知/无映射化学诚实输出 `INSUFFICIENT_EVIDENCE` 且不得落盘 `PROMOTABLE`。
   - 复现并防御上游 `parse_boltz_schema()` 同序列实体合并碰撞缺陷；独立复算输出 3D 坐标 Cα 四面体手性符号；Gate 11 (`audit_macrocycle_capstone.py`) 在纯标准库环境下重算受体在场、化学身份、代理计数与解析图状态，双向防止「假绿」与「一律判不可判作弊」。
5. **零开销确定性隔离与轻量只读排障子席（`fault_triage.py`、`v6_jobs.py`、`v6_decisions.py`、`v62_reports.py`、`v62_native.py`、`v6_native.py`）**
   - 正常路径与常规确定性首次失败 **0 次**唤醒排障子席；仅对 `unexplained_original_contradiction` 或「实质性修复后仍复发且原因未明（`post_fix_recurrence_unknown`）」唤醒轻量只读子席，且同一证据摘要绝不重复唤醒。
   - 仅隔离失败节点的直接/传递下游与受损共享输入消费方（`isolate_blast_radius`），无关兄弟分支保持 `READY`/`RUNNING`。
   - 排障子席硬约束为只读（无 `gx_decide_revision` / `gx_python_transform` / `gx_select_capability` / `gx_open_module`，算力预算线显式为 `0`，即使根预算 `gpu_jobs=0` 也可安全分配并自动组装无裸数字外层报告）。
   - 修复 `v6_jobs.method_identity()`：支持已安装科学插件声明的 `method_card.applicable_domain.<role>.randomness`（`deterministic` / `seeded`），使相同参数与输入的下游重跑真实命中增量 `exec_key` 复用。

---

## 三、六维行为验收矩阵（离线反例 vs 实站正例分离记录）

### 3.1 离线行为与反例套件（`acceptance/science_plugins/test_wave3_comprehensive_upgrade.py` — **6 / 6 PASS**）

| 维度 | 测试方法 ID | 覆盖的核心正反例行为 | 结果 |
| --- | --- | --- | --- |
| 维 1：统一底集、6 视图、就绪度分离与双语多路径 | `test_01_dim1_unified_base_set_six_views_readiness_multipath_and_bilingual` | 6 视图底集同源；未探测环境不藏卡、`installed/env_ready/authorized/input_ready` 分列；中英双语检索与环肽多路径并列暴露 | **PASS** |
| 维 2：三分法选型护栏与自由探索 | `test_02_dim2_cross_domain_guard_and_exploration_freedom_apnovo` | `apnovo-motif-scaffold@2` 派往环肽结合体触发 `method_product_conflict` 且仅拦受影响节点；基序支架（中/英）正常放行；无三级分类老卡保留自由探索 | **PASS** |
| 维 3：固定受体、MPNN 掩码与桥接出口隔离 | `test_03_dim3_fixed_receptor_mpnn_effective_mask_and_bridge_exit_quarantine` | 受体链默认锁死 0 突变；`fixed_positions` 审计进 `effective_design_mask`；受体偏移/闭环断裂/序列不符在桥接出口强拦截并隔离 | **PASS** |
| 维 4：桥接衍生与母骨架冒充拦截 | `test_04_dim4_bridge_derivation_and_parent_scaffold_impersonation_guard` | 衍生结构正常通过并归属候选；传母骨架充当衍生候选被 `parent_scaffold_impersonation_blocked` 阻断；`baseline_control` 隔离记录不误归候选分 | **PASS** |
| 维 5：Boltz-2 化学身份、解析图、双向防作弊与 Gate 11 | `test_05_dim5_boltz2_chemical_identity_parse_graph_anti_gaming_and_gate11` | 非规范/缺失化学拒用代理替代并标 `INSUFFICIENT_EVIDENCE`；同序实体合并碰撞拦截；手性反转拦截；已支持化学正常入分且未过判据保留真阴性 `REJECTED`；Gate 11 独立复算拦截伪造通过 | **PASS** |
| 维 6：零开销隔离、只读排障子席与增量 `exec_key` | `test_06_dim6_zero_overhead_isolation_readonly_diagnostic_and_incremental_exec_key` | 正常/常规首错 0 唤醒；仅爆炸半径内受影响节点被隔离而兄弟分支继续；实质修复复发唤醒只读子席（拒绝派工、0 GPU、最小报告自动组装、同摘要不重唤）；相同确定性/定种任务命中 `exec_key` 复用 | **PASS** |

> 同步回归：`test_wave25_brain_autonomy_gate`（**18 / 18 PASS**）、`test_repair_v21_plugins_v3`（**5 / 5 PASS**）、`test_catalog_cjk_discovery`、`test_wave2_macrocycle_catalog`、`test_dual_pool_mode_a`、`test_open_discovery` 合计 **70 / 70 PASS（0 failures, 0 errors, 0 skips）**。

### 3.2 实站正例与真实产物核验（独立脚本与实跑回执）

实站正例回执已落盘至 `/tmp/wave3-station-positives/station_positives_receipt.json`，涵盖 4 项真实引擎/真实产物的端到端实测与 1 项 Step 1 上游解析器实探：

| 实站正例编号 | 真实环境 / 上游代码与输入产物 | 关键实测指标与 SHA-256 证据 | 结果 |
| --- | --- | --- | --- |
| **实站正例 1：ProteinMPNN `@2` 实跑** | `ligandmpnn` Conda 环境实跑 `org.gx.seq-mpnn/1.1.0/job-scripts/mpnn_design_v2.py`；真实 `supplement-v4` 产物 `rfpep-000.cif`（SHA-256 `48517ae9de4e92170a571ac56ba1820e74d07b40823a4471b01f361803e871e6`），`--fixed-positions P:3` | 实生成 3 条序列 `GMGPVHPESSELL` / `GAGPVHPEASSLL` / `GAGPVHPDAQSLL`；第 3 位 `G` 100% 保持；`effective_design_mask` 实证受体链 `A` 可设计残基数 `0`、结合体链 `P` 固定 `[3]` | **PASS** |
| **实站正例 2：PyRosetta Macrocycle Bridge `@1` 实跑** | `gx-rosetta-mcp` 环境实跑 `org.gx.macrocycle-rosetta-bridge/1.0.0/job-scripts/rosetta_macrocycle_bridge.py` 桥接 `GMGPVHPESSELL` 至 `rfpep-000.cif` | 产出实全原子衍生结构 `bridged-candidate.cif`（SHA-256 `9c1bda75d06e53d455da2da01da517b87fbf1d1664e2b7d40c4951d4651a9358` != 母骨架 `48517ae9...`）；头尾酰胺闭环键长 `1.3287 Å`；`bridge_exit_verification.verified = True`，`quarantined_count = 0` | **PASS** |
| **实站正例 3：Rosetta Interface Filter `@2` 血缘闭环 + PyRosetta 2026 实算** | `org.gx.biophys-filter/1.2.0/job-scripts/rosetta_interface_v2.py` 血缘校验 + `gx-rosetta-mcp` PyRosetta 2026 `InterfaceAnalyzerMover` 实算 `bridged-candidate.cif` | 衍生结构血缘验证通过并归属 `ros-mc-000`；实算界面指标 `interface_dG = -12.984 REU`、`interface_dSASA = 853.95 Å²`、`interface_sc = 0.370`；母骨架冒充被 `parent_scaffold_impersonation_blocked` 拦截；`baseline_control` 允许且 `attributed_to_redesigned_candidate = False` | **PASS** |
| **实站正例 4：Boltz-2 `@5` + Gate 11 实产物复核（含 `live-v4` 与 `6BEN.cif`）** | 真实 `live-v4` Boltz-2 复折产物 `gxj_01m8s3fn9qzgghmejk/refolded-complex.cif`（SHA-256 `a3eed2b591ce17ec99c5e61488d7fe3d674d30e626d57697899b59a96751f333`，序列 `TNPDNPLEN`）+ 真实实验结构 `6BEN.cif` | `live-v4`：`proxy_count = 0`，3D 手性复算通过，Gate 11 `confirmed = True` 且 `receptor_present = True`，正常进入评分并保留真阴性 `REJECTED`；`6BEN.cif`：原生识别 4 处 D-AA CCD 修饰（`1:DAR, 3:DPR, 4:DGN, 6:DGL`），`proxy_count = 0`，3D 手性复算通过 | **PASS** |
| **实站正例 5（Step 1 实探）：上游 `parse_boltz_schema()` 实测** | 在共享宿主机外部清理前（2026-12-01 21:25 UTC），实跑 `probe_boltz_parser.py` 对接上游 `ash_proj/code/boltz/src/boltz/data/parse/schema.py`（SHA-256 `c0dae4c89c4c4a22175a433b5a0c68860329d2a292c76224328bdde19b73b743`）与 `boltz-cache/mols`（45,227 份 CCD `.pkl`） | 实证确认：D-AA + `cyclic=True` 生成真实头尾环化与手性 `extra_mols`；显式 `bond` 约束落入 `structure.bonds`；且复现上游同序实体合并碰撞缺陷，直接驱动 `@5` 与 Gate 11 的双防线实现 | **PASS** |

---

## 四、全量站级释放闸门（`acceptance/run_suites.sh --station-release-gate`）实测结果与宿主机外部事件透明说明

在干净提交 `7eae2ab` 上执行：
```bash
GX_ASH_PROJ_ROOT=/inspire/ssd/tenant_predefaa-9a1b-4522-bb10-8850f313be13/global_public/ash_proj \
  bash acceptance/run_suites.sh --station-release-gate /tmp/wave3-release-gate-logs
```

### 4.1 套件总览（共跑 487 项，通过 467 项，**本次代码改动引入的回归 = 0**）

| 套件 | 状态 | 运行数 | 通过 | 失败 | 错误 | 跳过 / 环境未执行 | 耗时 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `historical` | **PASS** | 69 | 68 | 0 | 0 | 1 / 0 | 136s |
| `harness` | **PASS** | 92 | 92 | 0 | 0 | 0 / 0 | 115s |
| `engineering` | **PASS** | 114 | 112 | 0 | 0 | 2 / 0 | 393s |
| `dual_pool` | **PASS** | 11 | 11 | 0 | 0 | 0 / 0 | 1s |
| `science_plugins` | **FAIL（宿主机外部目录缺失）** | 201 | 184 | 7 | 8 | 0 / 2 | 442s |
| **合计** | `STATION_RELEASE_GATE: 98/114` | **487** | **467** | **7** | **8** | **3 / 2** | **1087s** |

> 其中所有本次升级新增/强化的闸门项全部 100% 通过：`test_wave3_comprehensive_upgrade`（6/6）、`test_wave25_brain_autonomy_gate`（18/18）、`test_repair_v21_plugins_v3`（5/5）、`test_repair_v21_gate11_and_bundle`、`test_repair_v211_divergence_and_conformer`、`test_repair_v21_admission_adoption_partial`、`test_repair_v21_station_gate`、`test_enzyme_stability_jobs`（3/3 实跑）、`test_enzyme_thermal`（4/4 实跑）、`test_enzyme_activity_jobs`（4/4 实跑）、`test_pin_integrity`（4/4）、`test_manifest_schema`（3/3）、`test_declared_limits`（5/5）等全部 **PASS**。

### 4.2 16 项 `science_plugins` 闸门违规的 1-对-1 根因审计（全部源自共享宿主机外部删除）

在 2026-12-01 `22:33–23:27 UTC` 期间，共享 NFS 宿主机上的外部活动移除了 `/inspire/ssd/tenant_predefaa-9a1b-4522-bb10-8850f313be13/global_public/ash_proj/{code,data}/` 下的 9 个上游挂载源目录（本任务严格遵守边界红线，未触碰宿主机外部目录、未篡改或弱化 `station_release_gate.json`）：

| 缺失的宿主机外部挂载源 | 对应 `gx-h/var/` 悬空软链 | 受阻的闸门测试（共 16 / 16） |
| --- | --- | --- |
| `ash_proj/code/{ProteinMPNN,LigandMPNN,BindCraft,horizyn,alphafold3,RFdiffusion-rfpeptides}` 与 `ash_proj/data/ccd-mirror/snapshot_20261030` | `science-env mount` 报 `SOURCE_MISSING` 退出码 1 | `test_apnovo_gpu_job`、`test_design_screen`、`test_mpnn_job_path`、`test_rfd4_gpu_job`、`test_fold_orthogonal_controls`（4 项：`test_archived_fold_calibration` / `test_natural_food_fold` / `test_protenix_20250630_fold` / `test_protenix_v2_fold`）— 共 **8** 项 |
| `ash_proj/code/BindCraft/example/PDL1.pdb` | `science-code/bindcraft` | `test_bindcraft_gpu_job`（上游样例缺失 skip）— **1** 项 |
| `ash_proj/code/horizyn` & `ash_proj/data/horizyn` | `science-code/horizyn`、`science-assets/horizyn` | `test_enzyme_author_pool`（上游失败后新隔离机制准确拦截下游 `enzyme-ezhit@1`）、`test_enzyme_mining_jobs.test_trehalose_common_panel`、`test_wave1_trehalase_14job.test_02_full_14_job_trehalase_workflow_from_ordinary_goal`、`test_trehalase_design_handoffs`（2 项：`sota/prots.fasta` 缺失）— 共 **5** 项 |
| `ash_proj/code/alphafold3` | `archival-af3/source` | `test_wave1_msa_chain.test_05_live_same_run_msa_to_af3_and_protenix_plus_successor`（`af3-msa-template-search@1` 缺少 AF3 源码）— **1** 项 |
| `ash_proj/data/ccd-mirror/snapshot_20261030` | `science-data/ccd-mirror` | `test_wave1_protein_design_chain.test_03_live_rfd4_v2_to_mpnn_and_rosetta_in_one_goal`（`rfd4-binder-design@2` 在 `HF_HUB_OFFLINE=1` 下读取 `CCD_MIRROR_PATH` 失败）— **1** 项 |

待宿主机恢复上述 `ash_proj/{code,data}` 上游资产后，直接复跑同一条 `acceptance/run_suites.sh --station-release-gate` 命令即可完成 114/114 全量复绿，无需任何代码或闸门改动。
