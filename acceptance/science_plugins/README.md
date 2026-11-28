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

## 生物安全闸门的现状，以及为什么生成式方法还没上

本站已有筛查所有者：`gx_core/planning/screen_policy.json`（`gx.objective_screen_policy/1`），
三态 CLEAR / NEEDS_HUMAN_REVIEW / BLOCKED，其中 `harm_enhancement` 直接 BLOCKED，
`objective.require_confirmed()` 会在 BLOCKED 或 NEEDS_HUMAN_REVIEW 时抛错。

**但实测：`require_confirmed` 在 `gx_core` 里没有任何调用者**，V6 Goal 路径不写 `objectives` 表——
这个所有者目前是休眠的。本批方法是对既有骨架做逆折叠，在 TargetSpec 里读站点已记录的筛查回执
并在非 `permitted` 时拒绝（上表负例即此路径）。

从头生成式方法（RFD4、BindCraft/BindCraft2、RFpeptides、Proteína-Complexa、AP.Novo）
**要和闸门一起落地**，不先发插件再补：它们正是需要这道门的方法类。待做的是把既有所有者接到
Goal 准入与 Job 准入上，而不是在插件里另造一套筛查（插件拿到的 `MethodContext` 把 conn 设为私有，
本来就不该从插件侧做这件事）。

## 三套锁定回归：与基线逐项一致

一条命令跑全部四套：`acceptance/run_suites.sh <logdir>`，判据取各 runner 的退出码而非输出末行。

| 套件 | 基线 `73cd984` | 本批后 |
|---|---|---|
| historical | exit=0 · 69 OK（skip 1） | exit=0 · 69 OK（skip 1） |
| harness | exit=0 · 92 OK（skip 2） | exit=0 · 92 OK（skip 2） |
| engineering | exit=0 · 114 OK（skip 2） | exit=0 · 114 OK（skip 2） |
| science_plugins（新增） | — | exit=0 · 1 OK |

## 本批不声明什么

未执行签收：新序列生成与重设计、酶的改造与活性优化、Fab 亲和力设计、新构象预测。
逆折叠分数不是表达、折叠、稳定性、结合或催化活性的量测。
环肽化学拓扑由 TargetSpec 带入 cohort，属于输入的性质，不是本方法验证过的事实。
