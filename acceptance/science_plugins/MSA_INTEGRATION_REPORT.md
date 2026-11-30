# MSA 链路接入报告：AF3 搜索 → AF3 折叠 ／ Protenix 折叠

**这是回执驱动的接入报告，不是完工报告。** 每一条结论后面挂一个真实 GX Job 的回执；没有回执的事情
写在[第 10 节「本报告不声明什么」](#10-本报告不声明什么)，不进结论表。

- 日期：2026-11-30（UTC）
- 工作树：`gx-v-6/science-plugins-20261128`，分支 `release/rna-nanodesign-v2`
- **未提交 git**：以下改动全部留在工作树里，入不入库由库主决定。
- 验收口径（库主定的）：**MSA 能力必须被 AF3 和 Protenix 真的消费掉才算过**。套件全绿不算验收，
  GPU 那一半也不准用「没有卡」跳过（两个消费方的用例都是 `must_run=True`）。

## 1. 结论

| 问题 | 回答 | 凭据（都是真实 Job 的回执字段） |
|---|---|---|
| MSA／模板搜索接进来了吗 | **是** | 两个真实 Job 读到九个数据库，自然对照 7765 条、de novo 对照 7 条 |
| AF3 消费了搜到的对齐吗 | **是** | `denominators.total_unpaired_msa_depth = 7765`；记录里 `msa: "supplied, 7765 sequences across all chains"`；`run_data_pipeline` 为 false，所以特征只能来自请求 |
| Protenix 消费了同一份对齐吗 | **是** | 上游自报 `n_msa = 7766`（7765 搜到的＋query 一行）；`use_msa false` 时这个数字是 1 |
| 一次搜索能同时喂两个模型吗 | **是** | AF3 读 JSON 内联 A3M，Protenix 读路径 `unpairedMsaPath`；两边吃的是同一份 `data.json` / `unpaired_msa.a3m`（sha256 记在 provenance 里） |
| 三个能力在站点注册上了吗 | **是** | `capability_views.freeze_scope('fold_orthogonal')` 解析出 7 个方法，三个新的全在里面；反方向对照（喂一个没注册的集合名）被 `SCHEMA_INVALID` 拒掉 |
| 全量回归过了吗 | **本报告的三个能力全绿；套件整体 FAIL** | 五套 `ran=373 passed=366 failed=2`。两条失败都不在这三个能力里，是这一轮因为卡空了、**第一次真正执行到**的两行（bindcraft 的预算夹具、natural-food-fold 的占位输入），已定位、已修、正在重跑。见[第 12 节](#12-回归状态) |

## 2. 接进来的三个能力

| capability_id | 插件／版本 | env | GPU | 作用 |
|---|---|---|---|---|
| `af3-msa-template-search@1` | `org.gx.model-af3/1.0.0` | `control-plane-python` | **不声明、也不许拿**（JAX 钉 cpu） | 跑 AF3 自己的数据流水线（`--run_data_pipeline=true --run_inference=false`），产出两个模型都能吃的特征 |
| `af3-fold@1` | `org.gx.model-af3/1.0.0` | `gx-af3` | `fold_orthogonal`，16384 MiB | 用请求里带的特征折叠（`--run_data_pipeline=false`），不自己搜 |
| `protenix-v2-fold-msa@1` | `org.gx.model-protenix/1.0.0` | `gx-protenix` | `fold_orthogonal`，8192 MiB | Protenix v2 折叠，对齐作为第二个输入进来 |

插件摘要（`workflow_packages.json` 共 53 行，全部 `plugin verify` 无失败）：
`org.gx.model-af3/1.0.0` = `159b89199a6c40a0…`，`org.gx.model-protenix/1.0.0` = `860767a78733339f…`。

注册证明用的是**系统自己解析**，不是手改配置：

```
freeze_scope('fold_orthogonal') -> 7 methods
    af3-fold@1                 <-- new
    af3-msa-template-search@1  <-- new
    protenix-v2-fold-msa@1     <-- new
    archived-fold-calibration@1  mapped-structure-agreement@1
    protenix-20250630-fold@1     protenix-v2-fold@1
  of the three new ones, ABSENT: []
negative control ok: 未注册的集合名 -> SchemaInvalid: SCHEMA_INVALID
```

## 3. 真实 Job 回执

### 搜索（CPU 半，`test_search_discriminates_natural_from_de_novo`）

| Job | 目标 | 链长 | unpaired 深度 | paired | 模板 | wall s | cpu s | max_rss MiB |
|---|---|---|---|---|---|---|---|---|
| `gxj_01m8nsgq58n4xmxdpy` | GABARAP（7ZKR A，自然） | 117 | **7765** | 9372 | 4 | 758.694 | 3179.664 | 257.5 |
| `gxj_01m8nt7ys3nmp2rmxt` | Top7（1QYS，de novo） | 91 | **7** | 1 | 4 | 732.894 | 2954.502 | 215.1 |

两个 Job 的 `chains_requested = chains_reported = chains_with_msa = chains_with_templates = 1`；
`own_peak_mib = 0`（搜索自己的进程树一点卡都没碰，这是判据；全卡读数只是上下文）；
`obsolete.dat` 的 sha256 与九个库的文件清单逐 run 记录。

### 折叠（GPU 半，`test_both_models_consume_a_searched_alignment`）

| Job | 能力 | wall s | GPU peak_delta MiB | 宣告 MiB | 消费信号 | 结果 |
|---|---|---|---|---|---|---|
| `gxj_01m8nryf276hste1wq` | `af3-fold@1` | 245.179 | 2705（峰值全卡 14857，含别租户 12152 基线） | 16384 | `msa: supplied, 7765 …`，`total_unpaired_msa_depth 7765` | 2 个预测，`ptm 0.9`，`problems: []` |
| `gxj_01m8ns65tqs0e500xe` | `protenix-v2-fold-msa@1` | 140.645 | 5399 | 8192 | `n_msa_reported [7766]`，`downloads_attempted 0` | `plddt 92.0758`，`ptm 0.9479` |

两个 Job 的 `limit_wall_seconds` 都是 **1200**，即新宣告已经在实机上生效（旧值 1800 等于站台上限，零余量）。
AF3 这一侧 `limit_mib = 16384`，也就是收紧后的宣告真的被 preflight 读到了。

## 4. 为什么要两个对照

深度不是判据。同一套库给自然对照 7765 条、给 de novo 对照 7 条；单库（17 GB）口径的早期实测是
516 对 2。**对一个没有天然同源物的设计蛋白，搜到个位数就是正确答案**，所以 de novo 一侧不设下限，
判据写成相对的（自然 > 100 且远多于 de novo）。只有一个对照的话，分不出「搜索在工作」和
「搜索什么都没返回」。另外：搜索的开销是读库，不是命中——两个对照的 wall 只差 26 s，de novo 便宜不了。

## 5. bucket 全程扫描：`af3-fold` 的 wall／GPU 宣告凭什么

manifest 允许 `buckets: "256,512,768,1024"`。只用一个 117-token 的收据去定 1200 s，等于拿一个 regime
的界去管 4 倍大的 regime——那正是本次要修的错。所以三个 bucket 各跑一个真 Job，**总对齐量held 住
在 7760 条左右**，分摊到各链：

| bucket | tokens | 链数 | 每链深度 | wall s | peak_delta MiB | max_rss MiB | Job |
|---|---|---|---|---|---|---|---|
| 256 | 117 | 1 | 7765 | 222.0 | 2707 | 5878.8 | `gxj_01m8njsw9tassaf3k6` |
| 512 | 468 | 4 | 1941 | 253.5 | 4751 | 5982.8 | `gxj_01m8nr8a4edhc7kq56` |
| 1024 | 936 | 8 | 970 | 286.6 | 8855 | 6162.6 | `gxj_01m8nrg6fj8hw22vtb` |

两件事值得写下来：

- 117 token 会被 **padding 到 256**，所以从它往上真正的台阶是 256→512（2 倍），不是 117→468（4 倍）。
- 4.2 倍的 token 只贵 1.29 倍时间：这个尺度上 MSA 栈压过 pair 栈。GPU 则是 3.3 倍，所以
  **宣告该贴着 GPU 的曲线走，不是贴着 wall 的**。

## 6. 交换格式：一次搜索喂两个消费方

交换格式就是 AF3 自己的 `<name>_data.json`（`dialect: alphafold3`、`version: 4`），
`sequences[].protein = {id, modifications, sequence, unpairedMsa, pairedMsa, templates}`。
两个消费方读法不同：**AF3 读 JSON 里的内联 A3M，Protenix 读一个路径**
（`protenix/data/msa/msa_featurizer.py` 里打开 `c['unpairedMsaPath']`），所以搜索同时把每条链的
A3M 落到 `msa/<chain>.a3m`，并声明成 `dir:feature_bundle` 的目录输出。

一个会咬人的细节：输出名不能带路径分隔符，而且**只有声明过的输出才会发布**。`unpaired_msa.a3m`
（必需输出）只装第一条蛋白链；多链请求要么读目录输出 `msa/`，要么自己从 `data.json` 里取。

## 7. 接入过程中发现并修掉的真实缺陷

这些不是测试里的失败，是**只有把能力真跑到那个 regime 才会露出来的**东西。

| # | 现象 | 根因 | 处置 |
|---|---|---|---|
| 1 | 一个**成功**的四链预测被判 `FAILED`（`gxj_01m8nqtt6bf44kpmyc`：468 token、四条链 A–D、四个 `chain_ptm`、两个预测全写出） | 守卫比对「送进去几条」和「回声几条」，但两边数的不是同一种东西：AF3 把相同链收合成**一个 entry 带 `id: ["A","B","C","D"]`**，数 entry 得 1，数链得 4 | `af3_fold.py`／`af3_search.py` 一律数链；搜索那侧还会把 `msa/['A','B',…].a3m` 这种文件名一起修掉。新增 9 条测试，做过变异测试（回退旧写法恰好杀死 2 条，报 `4 != 1`） |
| 2 | 搜索 exit 0、两层校验全绿，**消费方拿到空列表** | `msa/<chain>.a3m` 写了，但没声明，所以根本没进 `files/` | 声明 `msa` 为 `dir:feature_bundle`；`required: false`，因为「真的什么都没搜到」是正确结果，空目录不发布 artifact，不能读成缺输出 |
| 3 | 一个**名义纯 CPU** 的阶段圈走整张卡 | `run_alphafold.py` 即使只跑流水线也是 JAX 程序，光 import 就把 nvidia-smi 从 12152 推到 73455 MiB（约 61 GB 预分配） | `JAX_PLATFORMS=cpu` 钉死，运行前后各记一次读数、升高即失败；判据是自己进程树的 `own_peak_mib`，不是共享卡的全局读数 |
| 4 | 超过墙上限的 GPU 节点**静默停在 `PENDING`**、`job_id null`，什么都不报 | `gpu.max_wall_minutes` 用严格 `>` 在三处比较 | 站台 20→30（这一条有实测损害：35 分钟静默阻塞）。**30→35 已拒绝**：没有实测需求，而且这是库主的配置 |
| 5 | 本树 `plugin verify` 绿，起 Run 时 `package digest mismatch` | `plugin digest` 把 `__pycache__/*.pyc` 算进去，任何让 CPython 处理插件目录里 .py 的动作（import／`exec_module`／`py_compile`）都会污染它；`release(work)` 复制时 ignore 掉 pycache，所以本地看不出来 | 需要解析就用 `ast.parse`，需要 import 就从副本 import（闸门测试就是这么做的，并断言插件目录没留字节码） |
| 6 | 设备半第一次直接失败：Goal 不认识 Protenix 这个能力 | MSA 变体没进注册扫描 | 补注册；并把「注册证明」从「verify 过了」换成 **freeze_scope 能解析出来** |
| 7 | 四个真实搜索 Job 跑完，搜索的 `cpu_threads`／`wall_seconds`／`memory_mib` **还是估值** | 验收把 Job 的 `measured` 块丢了 | provenance 里留下 `natural_measured`／`de_novo_measured`，重跑后宣告才有实测可对 |

## 8. 宣告与实测的对账

规则不是「一律贴实测」，因为三个字段被读的方式不一样：

- `gpu.memory_mib` 会被 `probe.gpu_preflight` 的 `requested_fits_free` 拿去和**空闲显存**比——**过宣告
  会直接拒掉能跑的活**，所以要贴着实测留余量。
- 宿主 `memory_mib` 只变成 `max_group_rss_bytes`（一个 RSS abort 阈值），没有任何预算画像有 memory 行，
  也不是准入输入——**宽松不拒绝任何东西、也不花钱，收紧反而会掐死一个合法的大 run**。
- `cpu_threads` 既进预算（`cpu_seconds = wall_seconds × cpu_threads`），又是「这个进程可能用到多少并行」
  的声明——**砍到实测均值是低报进程，而低报是这里没有任何一层能发现的方向**。

| 方法 | 字段 | 宣告 | 实测 | 处置与理由 |
|---|---|---|---|---|
| `af3-fold` | `gpu.memory_mib` | **16384** | peak_delta 2707 / 4751 / 8855 | 由 32768 收到 16384（最大实测的约 1.85 倍）；过宣告有害 |
| `af3-fold` | `wall_seconds` | **1200** | 222.0 / 253.5 / 286.6 | 由 1800 降到 1200（最慢一次的约 4.2 倍）；1800 恰好等于站台上限，零余量 |
| `af3-fold` | `memory_mib` | 32768 | max_rss 5879 / 5983 / 6163 | **故意不收**，理由同上 |
| `af3-msa-template-search` | `wall_seconds` | **2400** | 758.7 / 752.1 / 732.9 / 717.6 | 保留；旧的 1040 s 投影高报了三分之一，已标为作废。按链线性增长，2400 覆盖**约 3 条蛋白链**，更多链会被墙杀掉 |
| `af3-msa-template-search` | `cpu_threads` | **8** | 4.19 / 4.03（含串行阶段的均值） | 保留 8＝`HMMER_NCPU`，即进程可能达到的并行度；砍到均值是低报。代价写在 manifest 里：预算信封 8×2400 = 19200 cpu_seconds，实耗 3180／2955 |
| `af3-msa-template-search` | `memory_mib` | 32768 | 257.5 / 215.1 | **故意不收** |
| `protenix-v2-fold-msa` | `gpu.memory_mib` | **8192** | peak_delta 5399（两个 Job 一模一样） | 保留，约 1.5 倍余量；对照 MSA 关掉时的 2702——**给真对齐让显存需求差不多翻倍，这是特征的性质，不是靶点的** |
| `protenix-v2-fold-msa` | `wall_seconds` | **1200** | 126.7 / 140.6 | 保留 |
| `protenix-v2-fold-msa` | `memory_mib` | 32768 | max_rss 4576 | **故意不收** |

站台限制（库主的配置，本次只动过一处）：`max_wall_minutes = 30`，
`max_self_memory_mib = 1048576`（库主 2026-11-30 刻意留成 no-op，判据交给 preflight）。

## 9. 新增的两道闸门

| 文件 | 条数 | 管什么 | **不**管什么 |
|---|---|---|---|
| `test_declared_limits.py` | 5 | 任何已安装方法的宣告漂出站台 GPU 限制就报出来；顺带打印余量表 | 管不了准入规则本身的缺陷，也管不了「宣告低报了自己的进程」。**刻意不设最低余量门槛**——凭空发明余量跟零余量是同一个错的两个方向 |
| `test_af3_chain_counting.py` | 9 | 两种正规形式（`id` 是字符串／是列表）必须数出同一个链数；真丢了一条链仍要报不一致；跑完插件目录不许留字节码 | — |

两道闸门都做过变异测试，不是空闸门。余量表现状：`af3-fold` 1200／余量 600；
唯一还是零余量的是同批伙伴的 `bindcraft-binder-campaign`（1800 对 1800），但**它的 1800 有实测支撑**
（最坏 1264 s），所以刻意不动。

## 10. 本报告不声明什么

- **没测**：一个真正的多链复合物、**每条链都带深对齐**。第 5 节三个 Job 是把总对齐量摊薄到各链的
  （每链 7765→970），16384 MiB 是覆盖那种情形的**余量，不是对它的测量**；第一个这样的 Job 就是它自己的测量。
- 搜索的 2400 s 覆盖约 3 条蛋白链。更多链不是慢一点，是**被墙杀掉**。
- **没有 Job 复用**：复用需要 `var/science-assets/<name>.sha256.json` 边车，而这些库挂在 `var/science-data` 下，
  所以每个 Goal 都要为**同一条序列、永不改变的对齐**重付约 750 s／链。
- **链序（搜索→折叠）没有任何声明表达**，只有验收测试表达。测试不是声明。
- Protenix 上游推荐的 `cycle 10`／`step 200` **没在本机计时**；本次两个 Job 跑的是 `cycle 4`／`step 20`。
  大复合物在 1200 s 里跑不完（585 残基两链三配体在缩减设置下 13 分钟还没完）。
- 模板特征这个 checkpoint 支持，但默认关、**本站未测**。
- `af3-fold` 的 `RUNNER_SHA256` 钉的是上游 `run_alphafold.py`，不受本次改动影响。
- HighFold3 **未接入**。
- **未提交 git。**

## 11. 待库主裁决的两件事（是决定，不是活）

1. **链序没有声明表达**。现在「搜索先于折叠」只活在验收测试里。要不要在 manifest 层表达（例如输入
   `source_roles` 之外再加一个前置能力声明），是个设计决定。
2. **MSA Job 复用**。要开复用就得给搜索一个可复用的 Job 身份（`var/science-assets/<name>.sha256.json`
   边车），或者把库挪到 `science-assets` 下。不开就一直重付。

## 12. 回归状态

`final-regression-090248`，2026-11-30 09:02Z 起跑，**exit=1**：

| 套件 | 状态 | 条数 | 耗时 |
|---|---|---|---|
| `historical` | **PASS** | ran=69 passed=68 skipped=1 | 117 s |
| `harness` | **PASS** | ran=92 passed=90 env_unexecuted=2 | 100 s |
| `engineering` | **PASS** | ran=114 passed=112 skipped=2 | 366 s |
| `science_plugins` | **FAIL** | ran=87 passed=85 **failed=2** **skipped=0** | 4432 s |
| `dual_pool` | **PASS** | ran=11 passed=11 | 0 s |
| **TOTAL** | **FAIL** | ran=373 passed=366 failed=2 skipped=3 env_unexecuted=2 | |

和 06:45 那一轮（exit 0、`ran=359 passed=348 skipped=7`）的差别是**卡空了**（68844 MiB），
所以上一轮因为只剩 6809 MiB 而跳过的六个 GPU 行这一轮**全部真跑**——`science_plugins` 的
`skipped` 从 7 变成 **0**，分母从 359 涨到 373。**跑绿的套件是跳过了东西的套件**，这一轮是第一次
没有。

本报告的三个能力在这一轮**全绿**：

- `test_msa_chain`：`Ran 2 tests in 3431.494s OK`（设备半与 CPU 半都在套件里跑完）
- `test_af3_chain_counting` 9 条 OK、`test_declared_limits` 5 条 OK
- `test_capability_jobs` 里 `protenix-v2`、`protenix-20250630`、`apnovo`、`archival-fold-calibration`
  四行 **ok**（前三轮它们都在跳过）

### 12.1 两个失败：都是第一次执行就露出来的旧坑

两条都不在本报告的三个能力里，而且**都是这一轮才第一次真正执行到的行**。

**(1) `test_bindcraft_binder_campaign` —— 预算夹具的漂移，不是能力的问题。**
在 decision 就被拒：`BUDGET_EXCEEDED`，`shortfall_lines: ['gpu_minutes']`，要求 30、分支只给 20。
根因：`bindcraft-binder-campaign` 的 `wall_seconds` 从 1080 改成 1800（本批从伙伴分支取过来的配置），
而站点按 `ceil(wall_seconds/60)` 算最小 GPU 预留（`jobs/service.py:950`），所以要求从 18 分钟变成
30 分钟；`drive()` 里却把 `gpu_minutes=20` 写死。1080 的时候刚好塞得进去，1800 就塞不进了——
**而这件事只要那一行还在因为没卡而跳过，就永远看不见**。
处置：`declared_reservation()` 改成**从能力自己的声明算出该给多少**（`cpu_threads × wall_seconds`
与 `ceil(wall_seconds/60)`），旧常数留作下限，所以其它行的funding 一个字都没变。

**(2) `test_natural_food_fold` —— 一个从来没被执行过的输入契约。**
Job `gxj_01m8nw21cce7knam53` 真的起来了，**0.222 秒后 exit 1**，`artefact_files: []`。
根因写在那一行自己的注释里：它的输入是**临时占位**（借用 calibration 行的 `af3_specimen`），
因为「AF3 挂载不在这台机器上，所以这行会跳过」。**现在 AF3 挂载在了——正是本批接入 AF3 装上的**，
`requires` 过了，于是这行第一次跑到能力里，而 `natural-food-fold` 只收
`{accession, sequence}` 并把序列 sha256 对自己的 `specimens.json` 比对，占位输入当场被拒。
处置：改喂站点**自己仓库里就有**的注册标本 `acceptance/harness_final/gpu/materials/P00711.json`
（α-乳白蛋白成熟链，123 残基，sha256 与 `specimens.json` 登记的 `720cb5fb…` **逐位相符**，
已实测比对），把那段「等挂载出现再回来看」的注释换成这次量到的事实。

### 12.2 两处修完后的实跑

两条**单独重跑过才算修好**（`two-rows-103111`，2026-11-30 10:31–10:54Z）：

```
test_natural_food_fold ... ok
test_bindcraft_binder_campaign ... ok
Ran 2 tests in 1401.000s
OK
```

这两行的断言不只是「跑完了」：站点承认了能力、租到了它声明的东西、exit 0、声明的产物存在且
denominators 相符，并且**实测 GPU 峰值不超过自己宣告的数字**（`peak_delta_mib ≤ declared`——
就是这条断言当初抓到 apnovo 与 bindcraft 实耗约 62 GiB 却宣告 16384）。

全量回归已按修完后的状态重跑（`regression-after-fixes-105546`），**本节的套件级结论要等它落地**：
两行单跑过不等于套件绿，而且 `declared_reservation()` 改的是 `test_capability_jobs` 里**每一行**的
funding 路径——其它五行按下限算出来应该和原来逐位相同，但「按推理相同」不是「按实跑相同」。

这两条也印证本批一直在踩的同一个形状：**绿的闸门可能只是没走到那条路**——
`natural-food-fold` 从头到尾就没执行过，`bindcraft` 的预算夹具从改配置那天起就已经坏了。

## 13. 复跑口令

```bash
cd gx-v-6/science-plugins-20261128
export PYTHONPATH="$PWD:$PWD/gx-h:$PWD/gx-h/tests"

# 全量回归（判据取各 runner 的退出码，不是 tail）
acceptance/run_suites.sh <logdir>

# 只跑 MSA 链路的两半（两半可以分开重试：搜索结果会落到 GX_CHAIN_MSA_DIR）
GX_CHAIN_MSA_DIR=<store> GX_CHAIN_KEEP=<evidence-dir> \
  ./.venv/bin/python -B -m unittest -v \
  acceptance.science_plugins.test_msa_chain.MsaChain.test_search_discriminates_natural_from_de_novo
GX_CHAIN_MSA_DIR=<store> GX_CHAIN_KEEP=<evidence-dir> \
  ./.venv/bin/python -B -m unittest -v \
  acceptance.science_plugins.test_msa_chain.MsaChain.test_both_models_consume_a_searched_alignment

# 两道闸门
./.venv/bin/python -B -m unittest -v \
  acceptance.science_plugins.test_declared_limits \
  acceptance.science_plugins.test_af3_chain_counting

# 摘要（digest 吃「包目录」，verify 吃 ID@VERSION；都在仓库根的 ./bin/gx-p0，不是 gx-h/bin/gx-science）
./bin/gx-p0 plugin digest gx-h/plugins/installed/org.gx.model-af3/1.0.0
./bin/gx-p0 plugin verify org.gx.model-af3@1.0.0
```

改过插件目录里的 `.py` 之后**必须**重算摘要并写回 `workflow_packages.json`，否则下一次起 Run 会报
`package digest mismatch`——而本树的 `plugin verify` 不会红。
