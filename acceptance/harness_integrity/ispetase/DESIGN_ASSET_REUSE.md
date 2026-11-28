# IsPETase 设计资产复用矩阵

2026-11-28 离线核对。本题部署 `ee191d7` 和产品检出 `233321f` 的普通 GX 方法目录各返回 53 个方法与提供方条目。两处均未登记下表的设计模型。旧项目有真实推理和可查产物，当前 IsPETase 就绪记录中的生成 Job、新分子、湿实验量测均为 0。下表将历史产物归回实际执行它的程序。[部署版本][deploy] · [目录实现][catalog] · [本题就绪记录][ready]

| 模型及本地资产 | 已核验的历史执行及产物 | 对本题的适用范围 |
|---|---|---|
| **RF** 简称所指版本未指定。此处查到 **RosettaCommons/RFdiffusion** 初代，旧 RFpeptides 接口固定源码 `86507b65`、`Base_ckpt.pt`（SHA-256 前缀 `0fcf7d7c`）和专用 CPU 环境 `rfd1-env`。 | 旧 GX MCP Job `d3c577c5cd7f4b7498a91889cd2641e9` 已完成。原始回执有设备、源码、权重和输出摘要，另有直接执行作者程序的退出记录。产物为 PDB 骨架及轨迹。[资产绑定][rf1] · [Job 结果][rf1run] · [作者程序复核][rf1direct] | 可复用为无条件单体骨架的历史对照。该运行没有靶标输入、序列设计、共价闭环验证或结合量测。 |
| **RFD4-Proteina** 是 RosettaCommons 发布的独立模型。旧 GX 的 `rfd4_workflows` 是规划与审计封装。历史运行固定作者源码 `ddd934f7`、`model.safetensors`（`5b549dd6`）和专用 Python 3.12 运行环境。[上游身份][rf4name] · [封装职责][rf4wrapper] · [源码、权重及环境绑定][rf4pins] | 历史 `science-native-v2` 的 GFP Job `gxj_01m7thryweck2b0tt1` 经原生入口调用作者生成函数，退出码 0。发布了 31 份 CIF 和 1 份指标 CSV。[执行规格][rf4spec] · [实际调用][rf4entry] · [进程回执][rf4out] · [产物报告][rf4report] | 可复用版本、运行回执形式和跨 Job 产物归属。该批坐标属于 GFP，不能填入 IsPETase 的候选分母。 |
| **BindCraft2** 为 PacesaLab/BindCraft2，源码 `a8d0f2002df3`，分发名 `bindcraft`、版本 `1.0.1`。专用 Python 3.12 环境、12 份 MPNN NPZ 及另处保存的 15 份 AF2 NPZ 可定位。旧 BindCraft 为另一检出 `7713aa0d`，使用独立环境。[软件声明][bc2pkg] · [权重说明][bc2weights] | 所查记录中没有 BindCraft2 的本地推理 Job、原始运行产物或已从共享目录加载 AF2 权重的回执。旧 BindCraft 的 CPU 结构指标有独立记录。名为“627 trajectories”的资产是外部论文复核。[旧指标验收][bcmetrics] · [论文复核范围][bcpaper] | 可复用软件身份、权重清单及评述资料。BindCraft2 在本题上的推理、闭环和复折叠均未核验。 |
| **ProteinMPNN**，源码 `8907e667`，权重 `v_48_020.pt`（`c9cb4a67`）。**LigandMPNN**，源码 `26ec57ac`，权重 `ligandmpnn_v_32_030_25.pt`（现存文件 `ed13e130`）。两者在以下历史 Job 均由 `ligandmpnn` 环境调用，具体模型由实际脚本和权重区分。 | GFP 项目的 ProteinMPNN CPU Job `gxj_01m7tfhc0x8qp9ctc8` 完成 4 次校准采样，交付 FASTA 和输出池，回执中的权重摘要与现盘相符。另一糖苷酶项目的 LigandMPNN Job `gxj_01m7ragp6nvkgybvqc` 留有实际调用、退出码 0、FASTA 和 CSV，调用记录仅保存权重路径。[ProteinMPNN 原生回执][mpnn] · [LigandMPNN 原生调用][lmpnn] · [该 Job 报告][lreport] | 可复用来源核对和原始采样归档方式。历史序列、结合判断和活性结论均不计入本题。 |

## 本题已有的输入、分析和归档能力

- **原始输入。** 5XG0、5XJH、6EQE 的沉积修订和原件 SHA-256 已固定。本次逐份解压复核，与材料清单三项均相符。已归档的文献综述提供实测固定化工艺的比较背景。[原件清单][materials] · [工艺与配体文献][ligands]
- **坐标分析。** 三个沉积共同覆盖 UniProt 34–290 位，共 257 个 Cα。已完成的独立 CPU 比较给出 7 个跨沉积链配对的 RMSD 为 0.217–0.301 Å。本结果衡量已发表结构的折叠一致性。普通 GX 的聚合物记录工具可读编号、坐标覆盖和已声明二硫键。闭环质控有独立沉积样本验证，应用于本题还需相应结构原件。[本题数值与适用范围][comparison] · [聚合物方法卡][polymer] · [闭环质控对照][ringqc]
- **归档。** 普通提供方 `candidate-cohort@1` 可对提交的首尾环描述按有向循环移位去重，保存跨路线来源和各阶段状态。历史名单继续归属原项目。对 IsPETase 的亲和力、固定化后水解活性及新的闭环候选，现有资产均未提供本题量测。[队列方法与实测分母][cohort]

[deploy]: ../../../../harness-integrity-ispetase-study/deployment/product.json
[catalog]: ../../../gx-h/gx_core/p0/catalog_index.py
[ready]: ../../../../ispetase-generation-readiness/status.json
[rf1]: ../../../../../../GX-harness/integrations/cyclic_design/native/rfpeptides-binding.json
[rf1run]: ../../../../../../GX-harness/runs/knowledge/cyclic-design-20261109/verification/runtime/job-0-result.json
[rf1direct]: ../../../../../../GX-harness/runs/knowledge/cyclic-design-20261109/verification/runtime/independent-author-execution.json
[rf4name]: ../../../../../../GX-harness/external/scientific/rfd4-proteina/README.md
[rf4wrapper]: ../../../../../../GX-harness/integrations/rfd4_workflows/README.md
[rf4pins]: ../../../../../gxdesign-harness/releases/science-native-v2/adapters/scientific/rfd4_native_reuse_gx3/source_pins.json
[rf4spec]: ../../../../../gxdesign-harness/releases/science-native-v2/scratchpad/gfp_binder_01/state/jobs/gxj_01m7thryweck2b0tt1/spec.json
[rf4entry]: ../../../../../gxdesign-harness/releases/science-native-v2/adapters/scientific/rfd4_native_multireplicate/entry.py
[rf4out]: ../../../../../gxdesign-harness/releases/science-native-v2/scratchpad/gfp_binder_01/state/jobs/gxj_01m7thryweck2b0tt1/outcome.json
[rf4report]: ../../../../../gxdesign-harness/releases/science-native-v2/scratchpad/gfp_binder_01/state/artifacts/gxr_01m7thrytr1bynm5md/jobs/gxj_01m7thryweck2b0tt1/report.json
[bc2pkg]: ../../../../../../code/BindCraft2/pyproject.toml
[bc2weights]: ../../../../../../code/BindCraft2/bindcraft/weights/README.md
[bcmetrics]: ../../../../../../GX-harness/operations/models/paper_bindcraft_metrics_guard_v1.md
[bcpaper]: ../../../../../../GX-harness/runs/papers/cyclic-bindcraft2-cyclic-audit-20261109/method.json
[mpnn]: ../../../../../gxdesign-harness/releases/science-native-v2/scratchpad/gfp_binder_01/state/artifacts/gxr_01m7tfhbxabghb3v2y/jobs/gxj_01m7tfhc0x8qp9ctc8/files/native/receipt.json
[lmpnn]: ../../../../../gxdesign-harness/releases/science-native-v2/scratchpad/chaperone_glycosidase/state/artifacts/gxr_01m7ragp4d3nxa9dva/jobs/gxj_01m7ragp6nvkgybvqc/files/native/ori-42/invocation.json
[lreport]: ../../../../../gxdesign-harness/releases/science-native-v2/scratchpad/chaperone_glycosidase/state/artifacts/gxr_01m7ragp4d3nxa9dva/jobs/gxj_01m7ragp6nvkgybvqc/report.json
[materials]: materials.json
[ligands]: EXISTING_LIGANDS.md
[comparison]: comparison/ispetase-mapped-coordinate-interpretation.md
[polymer]: ../../../gx-h/plugins/installed/org.gx.polymer-record-qc/1.0.0/methods/polymer-records.json
[ringqc]: ../structure_qc/README.md
[cohort]: ../cohort/README.md
