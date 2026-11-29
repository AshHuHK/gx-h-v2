# 科研能力插件层：地基与第一个可执行方法

**基线** `science/multi-workflow@73cd984`（Codex 收工于 2026-11-28 13:59）。分支 `integration/science-plugins-20261128`。
**本批口径** 四个部件都有实测回执；没有任何条目在未经真实运行的情况下被标为可执行。

## 为什么先建这四件，而不是先堆插件

任务单禁止用假输出冒充模型，也禁止单样本白名单。要同时满足这两条，必须先有：
**一份跨插件的 I/O 契约**（否则每两个方法之间都要写适配器）、**一条外部环境的正式接入路径**
（本机 44 个既有方法全部跑在 `control-plane-python` 里，从没有插件声明过外部 conda env）、
**一个逻辑挂载机制**（上游模型仓库不在 harness 内，而 manifest 不许带宿主路径），
以及**一条能在不买推理的前提下证明真 Job 的验收路径**。

## 1. 跨插件 I/O 契约

[`gx-h/contracts/science_io.schema.json`](../../gx-h/contracts/science_io.schema.json)，`gx.science_io/1`，两个形状：

- **TargetSpec**：靶点实体与链角色、坐标（含 `assembly` 选择）、**编号方案交叉表**、
  `hotspot_residues`、`forbidden_residues` 与所需净距、设计约束、以及站点的 `screening` 回执。
- **CandidateCohort**：逐候选的化学拓扑、`canonical_entity_key`（头尾环取最小字典序旋转，
  使循环移位的重复折叠成同一实体）、闭环证据、`provenance_routes`、逐阶段 `scores` 与 `filters`、
  以及 **`denominators`**（各阶段进出计数）。

**它不进已冻结的契约摘要**：`gx_core.contracts._CONTRACT_FILES` 是固定元组、不扫目录，
实测 `contract_digest()['__combined__']` 与 `CONTRACT_SHA` 一致，钉子未动。

契约里写进了几条实测教训，而不是泛泛的字段说明：环肽闭环必须有显式连接记录
（归档 6BEN 对照在删掉连接声明后 20 组端点距离全不变）；重复引用同一计算仍是一条来源；
分母必须随存活数一起给（历史靶向环肽题算了 8 个、入围 0 个）。

## 2. 科研环境的正式接入

[`gx-h/config/science_environments.json`](../../gx-h/config/science_environments.json) 用站点令牌声明环境，
[`gx_core/capabilities/science_sites.py`](../../gx-h/gx_core/capabilities/science_sites.py) 解析令牌后交给
**既有**的环境所有者 `capabilities.environments.register`，由它自己跑 probe 写入观测状态。
本文件不声明就绪度。契约原话即是「科学工作在自己的环境里跑，用绝对解释器路径解析，绝不靠 activate」。

```bash
export GX_ASH_PROJ_ROOT=/<mount>/ash_proj
bin/gx-p0 science-env list                      # 解析声明，不碰任何库
bin/gx-p0 science-env mount                     # 建立 var/ 下的逻辑挂载
bin/gx-p0 science-env register --state DIR      # probe 并记录实测状态
```

**实测结果：16 个环境全部 HEALTHY**（2026-11-28）。过程中 probe 真的抓到了问题，按实测改了三处：

| 实测发现 | 处置 |
|---|---|
| `gx-rfd2`、`gx-esmfold` 是 **0 字节空壳**（仅 25 个 site-packages 条目，torch 无法 import） | 前者移出声明；ESMFold 改指 `gx-esm`（torch 2.7.1+cu126、`fair-esm` 2.0.0 可用） |
| `alphaprotein_novo` 实为 **JAX/Haiku 栈**（jax 0.10.2、dm-haiku 0.0.17），没有 torch | requirement 由 torch 改为 `jax` + `dm-haiku` |
| 两个继承 venv 的解释器悬空：`gx-rosetta-mcp` 指向**未挂载的 sais-bio 租户**，`gx-clipzyme-mcp` 指向已清理的 run 目录 | 重绑到本机唯一的 CPython 3.10.12（`BindCraft`）。见 [阶段一报告](../../../science-onboarding-20261128/PHASE1_ASSET_READINESS.md) |

`requirements` 只写「必须存在」（`*`），不编版本约束——让 probe 去报实测版本。
声明 torch 的那三个环境正是被 probe 判为 DEGRADED 的，复核确认是真的没装，不是元数据缺失。

## 3. 逻辑挂载

manifest 不得带宿主路径，但上游仓库不在 harness 内。沿用酵母快照既有先例
（`var/science-assets/yeast-archive`），把上游仓库链接到 `gx-h/var/science-code/<name>`，
manifest 用 `{harness}/var/...` 引用。`var/` 已被 gitignore，所以挂载是宿主状态、不进仓库。
`science-env mounts` 只检查、`mount` 才创建，并核对声明的 `expect` 文件是否解析得到。

## 4. 第一个可执行方法：逆折叠序列设计

[`org.gx.seq-mpnn@1.0.0`](../../gx-h/plugins/installed/org.gx.seq-mpnn/1.0.0) 提供
`mpnn-sequence-design@1`：接受**任意**合规骨架（mmCIF 或 PDB），输出 CandidateCohort。
没有靶点白名单；它拒绝的是无法精确执行的请求，并指明哪个字段不对。

- 走上游自己的入口（`parse_multiple_chains.py`、`assign_fixed_chains.py`、
  `make_fixed_positions_dict.py`、`protein_mpnn_run.py`），不重写模型，并把上游 FASTA 头里的
  `model_name`、`git_hash`、`seed` 带进 cohort。
- 出处链：上游仓库 `github.com/dauparas/ProteinMPNN.git@8907e667…`——**与模型自己报的 `git_hash` 吻合**；
  权重 `v_48_020.pt` 以 sha256 加上游 git blob 摘要钉住，`load_mode: FULL_PICKLE`。
- 本版**仅 CPU**：脚本给子进程钉 `CUDA_VISIBLE_DEVICES=""`，使资源记账与实际一致。
  本站 `gpu_jobs` 开关为关；GPU 版需要自己的 manifest 声明 GPU 资源并开启该开关。

### 残基编号：一个会静默固定错残基的坑

上游的固定位点助手按**它自己那条序列**的 1-based 位置计数，而那条序列不是作者编号，也不是
「第 k 个观测残基」：它按 `min..max` 作者编号区间展开、缺口填 `-`、每个插入码各占一位，
并且把 **HETATM 的 MSE 改写成 ATOM/MET**（`parse_multiple_chains.py:47-49, 85`）。

第一版实现按「第 k 个标准氨基酸」建索引，在 1QYS 上得到 91 位而上游是 92 位——
只因 MSE 位于固定位点之后才没出错。现在改为**读上游将要读的那份 PDB、用同一条规则**建索引，
两边索引空间按构造一致，并以逐字节比对证明：

```
my index space : len 92   DIQVQVNIDDNGKNFDYTYTVTTESELQKVLNELMDYIKKQGAKRVRISITARTKKEAEKFAAILIKVFAELGYNDINVTFDGDTVTVEGQL
upstream seq   : len 92   DIQVQVNIDDNGKNFDYTYTVTTESELQKVLNELMDYIKKQGAKRVRISITARTKKEAEKFAAILIKVFAELGYNDINVTFDGDTVTVEGQL
IDENTICAL      : YES
```

定位不到、或落在编号缺口上的固定残基一律报错，不做位移猜测。

### 验收：真实 GX Job

[`test_mpnn_job_path.py`](test_mpnn_job_path.py) 在本发行版的一份新副本里冷安装、挂载、注册环境，
再用脚本化 native 回调提交一条被采纳的 Lead 决策。**证据类别 SCRIPTED_CALLBACK 加真实 CPU Job**：
没有购买任何模型推理，而 Job、准入与完成清单、产物、预算全部是 GX 自己的。

```bash
export GX_ASH_PROJ_ROOT=/<mount>/ash_proj
.venv/bin/python -B -m unittest acceptance.science_plugins.test_mpnn_job_path
```

| 案例 | 结果 | 实测 |
|---|---|---|
| `permitted` | **SUCCEEDED** | Top7（1QYS）上 4 条设计、长 92；作者编号 10/25 映射到解析位置 8/23 并**逐条核实不变**；最佳 `mpnn_score` 0.845；两个具名量测可由 Lead 自己的 `gx_read_artifact` 按 `source_ref#key` 分页读到 |
| `referred` | **FAILED** | 筛查回执不是 `permitted` 时 Job 以退出码 2 结束、**不发布 cohort**，stderr 留下 `REFUSED` 与原因 |

可移植方法摘要在两个 Run 间稳定（`92599ca0…`），所以用于复用与引用的身份是可靠的。
（`admission.capability.sha256` 每 Run 不同，那是各 Run 自己的 DRAFT 资产内容摘要。）

## 生物安全闸门的实测现状（2026-11-28 更正）

本分支早先的说法「V6 Goal 不写 objective 记录，所以筛查所有者休眠」**是错的**。
实测把它拆成三件事，回执见
[`biosafety-screen-observation.json`](evidence/biosafety-screen-observation.json)
（策略文件 sha256 `6fba8384…`，随每次筛查结果记录）：

1. **筛查是活的。** `orchestration/service.run_start` 对**每一个** run（含 V6 Goal）调用
   `seams.screen_objective`，并把结果写进 `objectives.screen_json`。中英双语 tripwire 都命中：
   `enhance virulence`／`increase transmissibility` 与「增强毒力」／「提高传播力」均被认出。
2. **`BLOCKED` 确实拦得住。** `service.py:634` 在 BLOCKED 时拒绝开题。但 BLOCKED 只来自
   明确声明的 `harm_enhancement` 回答，**纯文本命中不会产生 BLOCKED**。
3. **`NEEDS_HUMAN_REVIEW` 只记录、不拦。** 实测用命中 tripwire 的题面开题：CLI `exit=0`，
   筛查结果如实记为 NEEDS_HUMAN_REVIEW，objective 停在 `DRAFT`，而 **Run 进入 ACTIVE**。
   `objective.require_confirmed()` 存在但在 `gx_core` 里没有调用者，也没有任何地方把
   objective 从 DRAFT 推进出去。

### 闸门已落地并实测（三个方向）

`config/design_screen.json` 列出哪些**方法族**不得在被筛查拦下的 objective 上运行，
`gx_core/p0/design_screen.py` 在 `check_capability` 里执行。它**不重新筛查**、不加第二套策略，
只读站点已经写好的结果。所有权划分是刻意的：能力在自己的方法卡里声明 `family`，
站点决定哪些族需要已放行的 objective——**插件无法自我豁免**。

闸门排在组成检查**之后**，这样本库解析不到的能力先由它自己的所有者拒掉，
不会落到一个读不出方法族的闸门上（否则就是安全闸门失效开放）。

| 方向 | 条件 | 实测 |
|---|---|---|
| cleared | 列名族 + `CLEAR` objective | 节点 **SUCCEEDED**——放行不受影响 |
| stopped | 列名族 + `NEEDS_HUMAN_REVIEW` | **Goal 准入即拒**，`start` 退出码 1，根本没有节点；消息点明方法、族与筛查结果 |
| unlisted | **未列名**族 + 同一个被拦的 objective | 节点 **SUCCEEDED**——这是反方向，证明闸门有界，既有 44 个方法行为不变 |

机读 reason 单独钉住（CLI 只打印消息，不打印 details）：
`design_screen_not_cleared`，带 capability、family、`screen_result`、`objective_status`、
策略文件名、列名理由与生物安全命中项。回执见
[`design-screen-gate-receipt.json`](evidence/design-screen-gate-receipt.json)。

列入一个族只会「拒得更多」；`families` 清空即完全关闭。
从头生成式方法（RFD4、BindCraft／BindCraft2、RFpeptides、Proteína-Complexa、AP.Novo）
与这道门同批落地，不先发插件再补——它们正是需要这道门的方法类。

插件侧不该自己造筛查：插件拿到的 `MethodContext` 把 conn 设为私有（`_conn`）。
本批的逆折叠方法读 TargetSpec 里站点已记录的筛查回执，非 `permitted` 即拒（验收负例即此路径）。

## 本批不声明什么

未执行签收：新序列生成与重设计、酶的改造与活性优化、Fab 亲和力设计、新构象预测。
逆折叠分数不是表达、折叠、稳定性、结合或催化活性的量测。
环肽化学拓扑由 TargetSpec 带入 cohort，属于输入的性质，不是本方法验证过的事实。
