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


## RFD4 binder generation: installed and verified (2026-11-28)

`org.gx.model-rfd4@1.0.0`, package digest
`99b8369a618c52b837b42205c8d5168bd92b514e472915a966d694b21170b4fe`, installed against that
reviewed digest and `plugin verify` returns it with `failures: {}` and the capability
`methods/rfd4-binder-design.json`.

The upstream run that proves the path, before any GX Job:

| what | measured |
|---|---|
| exit | 0, with a 244,454-byte mmCIF and a metrics CSV |
| target chain A | 51 residues, exactly the `A10-60` contig span |
| designed chain B | 26 residues, inside the requested 20-30 range |
| residue types | 17 distinct, so a sequence was sampled rather than a poly-glycine trace |
| checkpoint | `model.safetensors`, digest matching the bundle's own `weights_sha256` |
| wall | 74 s end to end for one replicate, of which 16 s was generation |
| AE checkpoint | not needed for the binder task, so the absent `ae_checkpoints/` is not a blocker |

Three things the method does that are worth keeping when it is edited.

`hotspot_residues` is honoured through the upstream `C_HOT` channel at residue level, in the
documented path syntax `sel('<chain>/<res_name>/<res_id>/<atom_name>')` where trailing
fields default to `*`. A requested hotspot that is not in the target chain is counted
separately under `hotspots_not_found` and never folded into `hotspots_conditioned`, and the
run is refused outright when none can be found, because a binder conditioned on fewer sites
than asked is aimed at a different interface and would otherwise pass silently.

Rigid-group conditioning is restricted to `N, CA, C, O`. RFD4 conditions on atoms and its
atom37 slots fingerprint the amino acid, so conditioning on ANY sidechain atom also fixes
that residue's identity (`docs/how-to/input_prep/agent.md` upstream). The target sequence is
supplied deliberately through `C_SEQ` instead. A caller who conditions on sidechains and
then reports the result as a designed sequence is reporting a sequence that was partly given.

Output mmCIF is parsed by field name, never by position: RFD4 writes an `atom_site` loop
with 59 fields, and a positional read returns coordinates where a chain id was expected.

Only four manifest path tokens exist: `{workspace}`, `{harness}`, `{env.python}`,
`{env.prefix}`. Weights and data outside the release are reached through station mounts under
`{harness}/var/...`, which is how the existing `org.gx.natural-food-fold` method reaches its
AF3 bundle.

## Regression state after the GPU grant and the mounts

| suite | result |
|---|---|
| historical | exit 0, ran 69, OK |
| harness | exit 0, ran 92, OK |
| engineering | exit 1, ran 114, **1 failure, not caused by this work — see below** |
| science_plugins | exit 0, two modules, 1 test each, both OK |

`run_suites.sh` prints one `Ran N tests` line for the science suite although it runs one
process per module, so its count reads 1 where the real total is 2. The verdict is the exit
code and that is 0; the count line needs summing.

### The engineering failure is a host change, not a code change

`acceptance/harness_integrity/wait/test_running_driver.py:93` expected exit 75 and got 1:

    ScopeDenied: SCOPE_DENIED: GX requires official Codex App Server 0.169.0

The station pins Codex App Server 0.169.0. The host now has `codex-cli 0.172.0`, and the
symlink `/inspire/ssd/project/sais-lifescience/public/ash_proj/.npm-global/bin/codex` has
mtime **2026-11-28 17:49**, which is after this branch's green baseline and before this run.
Codex was upgraded on the shared machine mid-session. Only 0.172.0 is present under
`node_modules`; 0.169.0 was replaced, not kept alongside.

The test is failing because the station's version guard is working and its precondition no
longer holds. Neither the test nor the pin was touched.

**Resolved, and my framing of it was wrong.** I had presented two remedies that both change
shared state. Neither was needed: GX vendors its own pinned App Server, and the PI pointed
at it. The binary is

    <site>/gx-auto/gx-v-6/harness-capability-integration-20261128/field-full
        /vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex

which reports `codex-cli 0.169.0`, and the IsPETase field run's `first-invocation.json` and
`resume-01.json` both record starting that path. What I had failed to read was how the
failing test obtains its executable: `GX_P0_CODEX` **or** `shutil.which("codex")`. I ran the
suites without that variable, so the fallback resolved the host's newly upgraded global
install. The test's own assertion message says to set it. One grep would have shown this,
and I went looking at the state of the world instead of at the resolution order.

### GX now starts only its own vendored package

Three helpers each resolved the executable differently, and the worst read
`shutil.which("codex")` without consulting the operator's selection at all:

| was | now |
|---|---|
| `acceptance/native_probe.py:find_binary` — `which("codex")`, PATH only | delegates |
| `acceptance/harness_integrity/wait/test_running_driver.py` — `GX_P0_CODEX or which(...)` | delegates |
| `acceptance/oauth_loopback.py` — `which(GX_P0_CODEX or "codex")` | delegates |

`gx_core/p0/codex_runtime.py` is the single owner. Order: `GX_P0_CODEX`, then this release's
own `vendor/codex-runtime`, then the package the site declares in
`config/codex_runtime.json` (needed because `vendor/` is untracked and a worktree does not
carry its own copy). **There is no PATH fallback**, and a candidate must report
`profiles.CODEX_VERSION` — read from the station, not restated — so a vendored binary of the
wrong version is refused here rather than starting and failing later as a scope denial that
reads like a code fault.

Measured with `GX_P0_CODEX` unset while PATH still offered 0.172.0: GX resolved its own
vendored 0.169.0. `acceptance/science_plugins/test_codex_runtime.py` covers five cases
including the one that matters — a decoy `codex` as the only one on PATH is refused, and the
refusal does not even list it among what was tried.
