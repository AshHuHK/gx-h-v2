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
| 2 · 生成式设计 | RFD4、BindCraft、AP.Novo 升版 `@2`（发布结构目录并接入 `protein_design` 集合，`rfd4@2 → mpnn@1 / rosetta@1` 真机消费闭环）；BindCraft2／RFpeptides／Proteína-Complexa 留待后续批次 | **Wave 1 已落地 `@2` 三生成器与下游消费链**，见 [Wave 1 整合报告](WAVE1_SCIENCE_INTEGRATION_REPORT.md) |
| 3 · 折叠与界面评估 | AF3 9 库 CPU MSA 搜索、AF3／Protenix 正交复折（`fold_orthogonal` 7 方法）与同 Run／后继 Goal 显式 MSA 复用；Boltz／Chai-1／HighFold 留待后续批次 | **Wave 1 已落地 AF3/Protenix 与 MSA 链**，见 [MSA 接入报告](../acceptance/science_plugins/MSA_INTEGRATION_REPORT.md) · [Wave 1 整合报告](WAVE1_SCIENCE_INTEGRATION_REPORT.md) |
| 4 · 酶线 | 反应检索天然酶、数据库查询、热稳定性（SA-MPNN/ThermoMPNN）、催化活性（CataPro/CatPred/DLTKcat）与 14-Job 海藻糖酶（Nth1/P32356）端到端闭环；CLIPZyme 与全库上新留待后续批次 | **Wave 1 已落地 `enzyme_stability`、`enzyme_activity` 与 `trehalase_design` 14-Job 全链**，见 [海藻糖酶接入报告](../acceptance/science_plugins/trehalase_design/INTEGRATION_REPORT.zh-TW.md) · [挖酶方法](../acceptance/science_plugins/enzyme_mining/README.md) · [温度测定](../acceptance/science_plugins/enzyme_thermal/README.md) |
| 5 · Skills 与 Workflows | 一等公民 Skill 包、多阶段 Workflow（含大环 `@4`、MSA→AF3/Protenix、海藻糖酶 14-Job、蛋白设计 `@2` 消费链） | **Wave 1 三条核心科学工作流已接入站點门禁** |
| 6 · 双分支同步 | 完整分支（`science/multi-workflow`）与精简分支（`integration/science-assets`）同步及 `--station-release-gate` 签收 | **Wave 1 双分支已签收通过**（完整 `106/106` @ `93de6138`、精简 `105/105` @ `fba24cca`），见 [Wave 1 整合报告](WAVE1_SCIENCE_INTEGRATION_REPORT.md) |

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

### Codex used by ordinary GX research

`bin/gx-p0 research` opens the absolute executable under this release's `vendor/codex-runtime`. The installer checks the official binary against the release lock. The launcher checks package ownership and version before admitting or resuming research. A missing package produces an installation diagnostic. Exporting an already closed study reads its saved decision.

Researchers can update their interactive npm Codex independently. Installation and runtime selection use the release installer, the same resolver for probes and ordinary starts, and the existing native app-server handshake. [Installation](../DEPLOYMENT.md) · [Runtime selection](../gx-h/gx_core/p0/codex_runtime.py)


## Macrocycle line: both generators are blocked, so the gap gets an instrument instead

Measured on 2026-11-28, before writing anything:

| route | state | exact reason |
|---|---|---|
| RFpeptides via RFdiffusion1 | **ENV_BLOCKED** | source and all four checkpoints are on disk, but no environment on this host has `dgl` or `se3_transformer`. Upstream's `env/SE3nv.yml` declares python 3.9 + pytorch 1.9 + dglteam; the env the archive names, `gx-rfd2`, is a 0-byte stub. `modify_shared_conda_envs` and `network_downloads` are both off, so the environment cannot be built here either. |
| cyclic generation via RFD4 | **not an exposed inference capability** | `configs/design_tasks/presets/cyclic_peptide_binder.yaml` is a training-time design-task preset (`frequency`, `p_sample_ppi_crop`), the three `tests/data/cyclic_peptides` fixtures are consumed only by `tests/pipeline/test_canonical_polymer_ordering.py`, a token-ordering test, and the docs mention cyclisation nowhere. Writing an inference recipe would be inventing a protocol. |

So no macrocycle generator is deployed. What is deployed is the instrument the archive shows
was missing.

### org.gx.macrocycle-closure@1.0.0

Digest `9f51f3659ceb4308d24d014bb14653727f1db8686a4aed3ae1148f9876e49af8`, installed against
that reviewed digest, `plugin verify` with no failures.

This station's archived cyclic run recorded, in its own words:

    Seed0 terminal C-N 0.9941559233842545 angstrom; unvalidated_geometry,
    needs_physical_assessment true, chemically_closed_molecule_validated false

0.994 A is not a peptide bond. Measured in upstream's own head-to-tail fixture, the closing
C-N is **1.346 A**, so that design sat 0.35 A short of a bond: a clash, not a cycle. The
archive was honest about it, but nothing in the pipeline could decide the question, so
"a cyclic peptide was requested" and "a cyclic peptide was produced" were one step apart with
no instrument between them.

Chemistries and endpoint conventions come from upstream's own test matrix, not from me:

| chemistry | atoms | backbone linkage | reference, measured from | value |
|---|---|---|---|---|
| head_tail | C-N | yes | 4DJS | **1.346 A** |
| disulfide | SG-SG | no | 7BOB | **2.030 A** |
| isopeptide | NZ-CG | no | 6RLV | **1.350 A** |

Each reference is a measurement of a real closed macrocycle, not a textbook number typed in.
Tolerance is 0.15 A: it spans the three controls and still rejects 0.994 A by more than twice
the margin.

Validated in both directions, which is the point:

| control | measured | verdict |
|---|---|---|
| upstream's real 4DJS macrocycle | 1.3465 A | **closed** |
| the same structure with its terminal carbon moved to the archived 0.9942 A | 0.995 A | **not closed** |

And the instrument checks itself: every run re-measures all three known-closed fixtures under
its own criterion and refuses to emit a verdict if any fails. A criterion that rejected real
cycles would otherwise report every design as open, and that reads like a finding rather than
a fault. The closure chemistry is taken from the specification and never inferred from
coordinates, because guessing it picks whichever atom pair happens to be closest and returns a
confident verdict about a bond nobody asked about.


## org.gx.model-bindcraft@1.0.0

Digest `0b7536ffcede3e577be254f7de1e54e3aba6b81c5f39dd1d7c74972e726c706b`, installed against
that reviewed digest, `plugin verify` with no failures.

Runnable here, measured before anything was written: python 3.10.12, jax 0.6.0 with
`CudaDevice(id=0)`, colabdesign and pyrosetta both importing, AF2 parameters present in
`code/BindCraft/params`, and 218 published filter entries in `settings_filters`.

Two properties of its campaign loop decide how a Job must drive it, and both are silent.

### max_trajectories does not bound attempts

`generic_utils.check_n_trajectories` counts PDBs in **`Trajectory/Relaxed`** and compares that
to the setting. It therefore bounds trajectories that got far enough to be relaxed, not
attempts. A configuration too weak to produce a relaxable trajectory never increments it.

Measured: with `max_trajectories: 1` and 20 soft iterations, **fourteen** trajectories ran at
about two minutes each, every one triaged into `Clashing` or `LowConfidence`, `Relaxed` stayed
empty, and the run ended only when the wall clock expired (exit 124). The setting named
"max trajectories" had no effect at all.

So the Job's wall budget is the real bound. The method records which bound stopped it, and
reports four counts rather than one verdict — attempted, relaxed, MPNN-designed, accepted — so
a campaign that ran and accepted nothing cannot read as a success, and cannot be confused with
one that never started.

### A plotting switch can end a healthy campaign

`save_design_animations` defaults to true and renders the trajectory to MP4 through ffmpeg
inside `binder_hallucination`. The first bounded run died at `colabdesign_utils.py:229` with a
`CalledProcessError` from ffmpeg **after** the pipeline had already produced its structure. I
had set `save_design_trajectory_plots: false` and missed that the animation has its own
switch.

A hypothesis worth recording as wrong: I assumed the conda-forge ffmpeg lacked an h264
encoder. It does not — `libx264`, `libx264rgb`, `libopenh264` and `h264_nvenc` are all
present. The real cause stayed hidden because matplotlib invokes ffmpeg with
`-loglevel error`. The fix does not depend on knowing it: an automated design Job should not
render video, so all three plot and animation switches are forced off by the method regardless
of the preset.


## org.gx.model-apnovo@1.0.0

Digest `865c13738fbf33be5fbaafab6fc90a1a89adaf78ff98218b51433a0f59da29df`, `plugin verify` with
no failures. Proven on upstream's own kemp eliminase benchmark.

AP.Novo builds a protein around a bare active site: that benchmark's input is three residues,
a Glu/Ser dyad on one chain and the transition-state analogue `6NT` on another. Measured
output at 20 sampling steps: chain A of **131 residues** inside the requested 120-160, the
ligand retained, and the dyad placed at **GLU 57** and **SER 110**.

### Two copies of AP.Novo, and the entry script imported the wrong one

| tree | structure_utils | has `add_license_and_terms_of_use_header` | mtime |
|---|---|---|---|
| `GX-harness/external/scientific/alphaprotein-novo` | 1347 lines | yes | 2026-11-03 |
| `code/alphaprotein-novo` — what the editable install resolves to | 1303 lines | **no** | 2026-10-06 |

The first run used the newer tree's `run_generator.py` while `import alphaprotein_novo`
resolved to the older tree. It sampled a complete design, wrote a 77,872-byte PDB, and then
died writing the mmCIF on that missing function. A process runs the code it imported, not the
code you are reading. The source tree is now a pinned mount and the method asserts the library
resolves inside it **before** sampling, rather than discovering the mismatch after spending a
GPU budget.

### The motif is verified, not assumed

`is_author_naming` decides whether motif indices are author numbering or internal.
`motif_spec.with_internal_naming` converts only when it is true, against a structure built
through `generate_bioassembly()`, so the mapping is assembly-dependent. Pass author numbers
with the flag false and the catalytic residues are placed somewhere else **and the run still
succeeds**. For an enzyme that is the entire result, and nothing in the output says so.

So the method sets the flag true, since TargetSpec carries author numbering, and then checks
the model's own `*_motif.cif`, which is poly-alanine except at the motif positions. Identity is
confirmed by identifying sidechain atoms, not by the residue label, because a label with no
sidechain is a placeholder wearing a name. The scaffold segment lengths are checked against the
ranges the motif string declares.

Validated in both directions on the real output:

| direction | result |
|---|---|
| the declared Glu/Ser dyad | `motif_landed: true`, placed at 57 and 110, segments **[56, 52, 21]** inside the declared [10-100], [2-80], [10-100], `layout_consistent: true` |
| a catalytic HIS that was never placed | `motif_landed: false`, `missing_identities: {"HIS": 1}`, and the reason names `is_author_naming` as the usual cause |

### Weights and output terms

The run log confirms what the earlier recommendation argued: it loaded parameters straight from
the directory holding `generator.bin.zst`, **unpacked nothing**. The archive stays packed.

AP.Novo is a Google DeepMind model. Its parameters are available only directly from Google
under WEIGHTS_TERMS_OF_USE, and every structure and sequence it writes carries an
OUTPUT_TERMS_OF_USE header — which is exactly what the function missing from the older tree
attaches. Those headers are preserved, and both terms are recorded in the manifest's licence
basis.

Honest limit on this run: 20 sampling steps against upstream's 1000 produced a
compositionally skewed sequence (GLU 30, SER 24, ALA 22 of 131). It proves the pipeline, not a
design.


## The station leases a GPU and drives RFD4: verified end to end

`acceptance/science_plugins/test_rfd4_gpu_job.py`, receipt in
`evidence/rfd4-gpu-job-receipt.json`.

Until this ran, "the model runs on the GPU" was evidence and "GX can lease a GPU and drive the
model through its own Job system" was not. The direct smokes proved the first. Only a real Job
proves the second, and it is the second that the plugin layer exists for.

| funded Run | measured |
|---|---|
| run / job | `gxr_01m8j4dh3egw4mp37e` / `gxj_01m8j4dhd04nmnmdby` |
| status | **SUCCEEDED**, exit code 0 |
| capability | `rfd4-binder-design` v1 |
| `runtime.env_id` | `gx-rfd4-proteina` |
| `limits.gpu` | `{"memory_mib": 8192, "scope": "generative_protein_design"}` |
| `runtime.execution_host` | `ash-gpu--e7ed9c93ca7b-kfaa4ldexx` |
| `measured` | cpu 418.078 s, device 0, 69,407 MiB free at launch |
| inputs | completion manifest ties the cohort to the supplied structure by sha256 |
| cohort | `artifacts/<run>/jobs/<job>/files/candidate-cohort.json` |
| contig | `20-30, /0, A3-94` |
| hotspots | requested 2, **conditioned 2, not found 0** |

The station did not merely permit the GPU: it ran a preflight on the device, recorded
`active_gpu_jobs: 0` and a one-job-at-a-time lease, and measured actual use.

The other direction, which is what makes the budget a constraint rather than a note: the same
node under a Run granted `gpu_jobs: 0` is refused at the decision, before any Job exists.

    BUDGET_EXCEEDED: Branch ceiling cannot fund the proposed capability's minimum Job reservation

### Six defects this found that no direct run could

| defect | did `plugin verify` pass it? |
|---|---|
| `method_card.applicable_domain` must be an object; `nature` outside the enum | **yes** |
| `metric_specs: {}` refused -- an ABSENT key is fine, an empty one is not | **yes** |
| `MethodCard` rejects any field outside its fixed set | **yes** |
| contig built in the wrong index space, with HETATM inflating the chain span | n/a |
| **`OSError: AF_UNIX path too long`** | n/a |
| my own receipt code reading admission fields from the wrong place | n/a |

`plugin verify` does not validate the manifest against the admission schema, and there are two
layers of that validation, not one. `acceptance/science_plugins/test_manifest_schema.py` now
runs both over every installed capability bundle.

### The AF_UNIX finding is station-wide

torch's DataLoader talks to its workers over Unix domain sockets, whose path is bounded by
`sun_path` at 108 bytes and derived from `TMPDIR`. A Job's staging directory carries session,
run, job and attempt and runs to about 250 characters, so the workers die at startup. They die
silently as far as the run is concerned: the DataLoader retries until something kills it, so
two Jobs burned 914 and 1218 seconds and were recorded only as a wall-clock kill with no exit
code.

The next step I was about to take was raising the station's GPU wall ceiling. That would have
dressed a path-length bug up as a slow model, and widened a limit for everyone to do it. What
stopped it was a control: the same generation, under the same two CPU cores and writing to the
same filesystem, started from a short path, **finished in 65 seconds**.

This applies to any method run through a Job that uses a torch DataLoader, so
`org.gx.model-rfd4`, `org.gx.model-bindcraft` and `org.gx.model-apnovo` all give the child a
short `TMPDIR` and refuse rather than proceed if they cannot get one under 70 characters.

## Wave 1 科研能力整合与站点内核避坑（2026-11-30）

完整实测数据、10 个新增插件摘要、双分支门禁与三类产物复用口径见
[Wave 1 科研能力整合报告](WAVE1_SCIENCE_INTEGRATION_REPORT.md)。本节补充一条与 `AF_UNIX`
同等重要的站点级运行时发现：

### NumPy >= 2.4 与宿主机 THP 压缩停顿（`NUMPY_MADVISE_HUGEPAGE=0`）

本机内核开启 `transparent_hugepage/defrag=[madvise]`，在长时间运行（351 天）后内存碎片化导致同步压缩失败率达 99.3%（`compact_stall` 累计 46.8M）。NumPy >= 2.4 默认对 `> 2 MiB` 的数组分配调用 `madvise(MADV_HUGEPAGE)`，导致 `Protenix.__init__` 内部 `scipy.stats.truncnorm.rvs` 产生大量 `majflt` 并在 1200 秒墙钟内卡死。

控制实验（`gx-protenix` 同一环境、`scipy.stats.truncnorm.rvs(size=1_000_000)`）：
- 默认（未设置）：`32.90 s`（`majflt = 4719`），`protenix-v2-fold-msa@1` 在 `1200 s` 超时。
- 设置 `NUMPY_MADVISE_HUGEPAGE="0"`：`0.30 s`（`majflt = 0`，提速 **110×**），`protenix-v2-fold-msa@1` 全程降为 `122–155 s`。

因此 Wave 1 新增的 NumPy >= 2.4 工作脚本（`org.gx.model-protenix/1.0.0`、`org.gx.model-af3/1.0.0`、`org.gx.model-rfd4/1.1.0`、`org.gx.model-apnovo/1.1.0`）均在子进程环境中显式设置 `NUMPY_MADVISE_HUGEPAGE="0"`；既有已发布 `1.0.0/` 插件保持零字节不变。
