# 科研能力插件生态交接清册

**这是逐批更新的运行记录，不是完工报告。** 每一批把实测回执写进来；没有回执的条目留在
「尚未建成」一节，不进矩阵。下一阶段的双脑（前脑 Codex + 后脑）按本文件取用。

**基线** 完整研发 `science/multi-workflow@73cd984`，精简部署 `integration/science-assets@4372398`
（Codex 于 2026-11-28 13:59 收工后锁定）。本批工作分支 `integration/science-plugins-20261128`。

## 批次状态

| 批次 | 内容 | 状态 |
|---|---|---|
| 0 · 资产实测 | 实测就绪度总账、站点根、两处继承环境修复 | **已完成**，见 [阶段一报告](../../science-onboarding-20261128/PHASE1_ASSET_READINESS.md) |
| 1 · 地基与首个方法 | 跨插件 I/O 契约、外部环境接入、逻辑挂载、逆折叠序列设计 | **已完成**，见 [本批验收](../acceptance/science_plugins/README.md) |
| 2 · 生成式设计 | RFD4、BindCraft/BindCraft2、RFpeptides、Proteína-Complexa、AP.Novo，**与生物安全闸门同批** | 尚未建成 |
| 3 · 折叠与界面评估 | AF3／Protenix／Boltz／Chai-1／HighFold 正交复折，界面与催化几何评估 | 尚未建成 |
| 4 · 酶线 | 五个已编译索引与 26 库统一查询、CLIPZyme 配对筛选、理性改酶 | 尚未建成 |
| 5 · Skills 与 Workflows | 一等公民 Skill 包、四条旗舰多阶段 Workflow | 尚未建成 |
| 6 · 双分支同步 | 精简部署同步、两套环境全量回归 | 尚未执行 |

## 回归分母

三个锁定套件的 runner 各只收集自己的目录，所以新套件不改它们的分母。
改动后三套与基线**逐项一致**（同样的条数、同样的跳过数、全部 exit=0）。
一条命令跑全部四个：`acceptance/run_suites.sh <logdir>`，判据取各 runner 的退出码。

| 套件 | 入口 | 基线 `73cd984` | 本批后 |
|---|---|---|---|
| historical | `acceptance/harness_final/regressions.py` | 69 OK（skip 1） | 69 OK（skip 1） |
| harness | `acceptance/harness_refactor/integration/regressions.py` | 92 OK（skip 2） | 92 OK（skip 2） |
| engineering | `acceptance/harness_integrity/deploy/regressions.py` | 114 OK（skip 2） | 114 OK（skip 2） |
| science_plugins（新增） | `acceptance/science_plugins/regressions.py` | — | 1 OK |

## 已上架插件矩阵

就绪度口径：`VERIFIED_EXECUTABLE` 只给**真的跑过 GX Job 并留下准入／完成清单**的方法。
环境状态由 GX 自己的环境所有者 probe 写入，不由本文件声明。

| 包 | 方法 | 双脑路由标签 | 环境（实测） | 就绪度 | 回执 |
|---|---|---|---|---|---|
| `org.gx.seq-mpnn@1.0.0` | `mpnn-sequence-design@1` | `sequence_design` `protein_design` `binder_design` `macrocycle_design`；中文别名：序列设计／逆折叠／蛋白设计／结合剂设计／环肽设计 | `ligandmpnn`（CONDA，HEALTHY；torch 2.2.1+cu121、numpy） | **VERIFIED_EXECUTABLE** | [Job 回执](../acceptance/science_plugins/evidence/mpnn-job-receipt.json) |

**`mpnn-sequence-design@1` 接口**：`TargetSpec`（必填，`gx.target_spec/1`）+ 骨架坐标（mmCIF 或 PDB）
→ `candidate-cohort.json`（`gx.candidate_cohort/1`）。参数 `num_sequences`、`sampling_temp`、`seed`、
`weights`（vanilla／soluble／ca）。具名量测：`designs_generated`、`distinct_entities`。
出处：上游 `dauparas/ProteinMPNN@8907e667…`（与模型自报 `git_hash` 吻合），
权重 `v_48_020.pt` 按 sha256 加上游 git blob 摘要钉住。**本版仅 CPU**。

## 站点环境

16 个环境注册并实测 **全部 HEALTHY**：
[`environment-registration.json`](../acceptance/science_plugins/evidence/environment-registration.json)。
声明在 `gx-h/config/science_environments.json`（站点令牌，不含宿主路径），
入口 `bin/gx-p0 science-env list|mount|mounts|register`。

覆盖族：`protein_design`（rfd4-proteina、proteina-complexa、alphaprotein_novo、opendde）、
`binder_design`（BindCraft、BindCraft2）、`macrocycle_design`（rfpeptides、highfold3）、
`sequence_design`（ligandmpnn）、`fold_orthogonal`（protenix、boltz2、chai、gx-esm、auox8-af3）、
`biophys_filter`（rosetta）、`enzyme_design`（clipzyme）。

## 尚未建成，以及为什么

- **从头生成式设计方法**要和生物安全闸门同批落地。实测现状（更正早先说法）：
  筛查**是活的**，`run_start` 对每个 run 都跑并记录结果，中英双语 tripwire 均命中；
  `BLOCKED` 确实在准入时被拒，但它只来自明确声明的 `harm_enhancement`；
  **`NEEDS_HUMAN_REVIEW` 只记录不拦**——实测命中 tripwire 的题面仍以 `exit=0` 开题、Run 进入 ACTIVE，
  因为 `require_confirmed()` 在 `gx_core` 里没有调用者。回执：
  [`biosafety-screen-observation.json`](../acceptance/science_plugins/evidence/biosafety-screen-observation.json)。
  待做：把已记录的筛查结果在准入处和设计类 Job 之前真正生效，而不是在插件里另造筛查。
- **RFdiffusion2 本机无可用 env**（`gx-rfd2` 是 0 字节空壳）。RFD4 是可用的生成路线。
- **RFD4 的 AE checkpoint**：本地 HF bundle 只有 `config.json` + `model.safetensors`（1.74 GB，
  config 自带 `weights_sha256`）。`inference.yaml` 另有 `autoencoder_ckpt_path`
  指向 `${DATA_PATH}/ae_checkpoints/...`，本机**没有**该文件，也没有 `flow_checkpoints`。
  是否必需取决于任务（AE 相关 preset 才用），实跑会点名。

## 站点 GPU 授权（2026-11-28，PI 批准）

按站点既有做法（`acceptance/harness_final/gpu/configure_site.py` 的形状）开启，**带作用域**：

```
switches.gpu_jobs = {"value": true, "scope": "generative_protein_design", "reason": "PI 授权…"}
approvals.rules  += {"id": "generative-design-within-declared-gpu-budget", "action_kind": "gpu_job"}
```

实测仍然收口：`require_switch("gpu_jobs", scope="generative_protein_design")` 通过，
换成别的 scope 仍抛 `ApprovalRequired`。GPU 段约束保持原样：`min_free_mib 24576`、
`max_self_memory_mib 8192`、`max_concurrent_gpu_jobs 1`、`max_wall_minutes 20`。
GPU 方法在自己的 manifest 里写 `resources.gpu = {"scope": "generative_protein_design", "memory_mib": N}`，
模板见既有的 `org.gx.natural-food-fold@1.0.0`。

PI 同时确认折叠评估可用**单链 MSA**，所以 20 分钟墙钟够用；该条件会写进各折叠方法的方法卡。

## 权重保持 zstd 打包，不解压

站点惯例是把大权重留在 `.zst` 里，由模型自己流式读，并以 `.zst` 的 sha256 入出处链：

| 模型 | 证据 |
|---|---|
| AF3（既有 GPU 方法） | `predict.py` 把 `af3.bin.zst` 原样软链进 `parameters/`，交 `run_alphafold.py` 读；manifest 声明 `load_mode: NATIVE_FORMAT` |
| AP.Novo | `run_generator.py` 的帮助写 `.bin.zst`；`model/params.py` 用 `zstandard.ZstdDecompressor().stream_reader`，支持单文件与分片；env 内装有 `zstandard 0.25.0` |

解压会往共享树多写 1–2 GB、产出 CLI 不期待的文件名、并使已记录的权重摘要失效，因此不做。

## 上游源码的落点

`GX-harness/external/scientific/` 下有各大模型的源码树（editable 安装的目标）：
`alphaprotein-novo`、`foundry`、`opendde`、`proteina-complexa`、`protenix`、
`protenix-mcp-reference`、`rfd4-proteina`。RFdiffusion1 另在
`GX-harness/runs/knowledge/cyclic-design-20261109/backends/discovery/references/sources/RFdiffusion`。

## 不要凭猜设数据镜像环境变量

RFD4 的 `atomworks` 在 `CCD_MIRROR_PATH` **已设时只用镜像、不再回退 Biotite**
（`utils/ccd.py:_get_standard_ccd_codes_cached`）。镜像要求 `<root>/<首字母>/<CODE>/<CODE>.cif` 布局；
本机 `Protein/data/Enzyme_Databases/PDB_CCD/releases/snapshot_20261030/raw` **不是**该布局。
我按猜测设上后，标准残基 MET 反而取不到模板而整跑失败；不设时 Biotite 提供 49,195 个码（含 MET）。
结论：这两个变量不设，除非确有合规布局的镜像。

## 本清册不声明什么

新序列生成与重设计、酶改造与活性优化、Fab 亲和力设计、新构象预测均未执行签收。
已上架方法的计算输出不是表达、折叠、稳定性、结合或催化活性的量测。
旧平台盘点到的组件数（117 MCP、958 工具定义、192 workflow、554 技能文件）是**可追查的迁移来源**，
不是可用能力数；本矩阵只收有现行提供者且留下回执的条目。
