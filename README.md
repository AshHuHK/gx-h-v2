# GX-H V6.2.3 自主科研

> **獨立候選分支**　使用 [Codex App Server 候選接入與檢查](CODEX_CANDIDATE.md)。以下內容保留上游專案說明與歷史版本報告。

新研究的 Lead 可自行選法、委派與局部重開路線，並以具名證據喚醒後續決策。普通入口、舊 Run 相容及各類回執見[Harness 重構與研究分工](acceptance/harness_refactor/README.md)。

GX 追蹤每項量測何時首次可得、哪位研究者實際收到，以及哪些數值進入正式結論。本版用兩份公開 mmCIF 原件檢查局部區段對幾何摘要的影響，並提供經官方 Codex 宿主執行的公開研究試點。[版本簽收](V623_ACCEPTANCE.md) · [真資料研究報告](acceptance/v623/V623_SCIENCE_REPORT.md) · [公開四格操作](acceptance/v623/oauth/README.md)

本分支的結題報告使用 Pydantic v2。在已啟用的 CPython 3.11 Linux x86_64 環境中，可從隨庫的 wheels 安裝宿主依賴。執行證據回歸與狀態機對拍時，同一指令改用 `requirements-evidence-test.lock`，將 Hypothesis 一併裝入該環境。

```bash
python3 -B -m pip install --no-index --no-compile --require-hashes --find-links release-assets/python -r release-assets/python/requirements-evidence.lock
```

## 科研能力插件

給定已支援的糖水解反應，普通 Goal 可用 Horizyn-1 搜尋作者的 216,132 條蛋白，再把候選交給 EzHit 複評。已有酵母候選時，兩個方法也可對同一批蛋白各自評分。[適用反應、輸入與實跑回執](acceptance/science_plugins/enzyme_mining/README.md)

Lead 也能拿這份排名查詢 BRENDA、SABIO-RK 和 CatLog，判讀哪些候選在指定溫度、pH 有同底物催化測定，並另列保溫後殘餘活性。[依目標溫度查候選](acceptance/science_plugins/enzyme_thermal/README.md)

已接入的實際科研資產涵蓋文獻、天然酵母酶、已發表蛋白、肽及 Fab。各類卡的使用時機、普通 Goal 啟動命令、跨題配方和新 Job 的現場回執見[科研資產與部署](acceptance/science_assets/README.md)。

Lead 可檢索論文原件、查詢酵母糖水解資料庫，並把有來源的計量與已執行的工作流留給後繼問題。[啟動、實例與驗收](acceptance/science_capabilities/README.md)

本版的插件登記、Lead 選法、七個研究 Run 及已知缺口收錄於[科研能力與插件架構審閱](acceptance/science_capabilities/GX-H_Science_Capabilities_and_Plugin_Architecture_Review_zh-TW.md)。目前的[精簡原始碼分支](https://github.com/AshHuHK/gx-h-v2/tree/release/science-capabilities)直接接上已配置的 Codex；安裝與接口見[部署說明](https://github.com/AshHuHK/gx-h-v2/blob/release/science-capabilities/RELEASE.md)。

## 與研究團隊多輪對話

研究進行中，PI 可從網頁或 CLI 追問先前決定、回覆研究者的問題，或把新資料送給指定路線。兩個入口共用同一份訊息紀錄。結題後可引用父題證據，並在同一對話中用新材料開啟後繼研究。[啟動、附著與恢復步驟](acceptance/unified_multiturn/README.md)

## 啟動或繼續一項研究

```bash
bin/gx-p0 research --state ./runs/pcna --run-key pcna-first-01 \
  --goal-file ./examples/pcna/first-flight.md \
  --goal-config ./examples/pcna/goal.json --research-effort medium
```

`--goal-file` 讀入整份 UTF-8 問題卡，也可以用 `--goal` 直接提供題目。配置中的 `input_files` 可為每份原件提供 `path`、`role`、`sha256` 及 `acquisition`。原件與來源描述的相對路徑以配置檔所在目錄為準。GX 在首份 Lead 簡報前綁定來源描述中的 `source` 與實際原件。

中斷後重送相同命令會繼續原 Run。`--timeout` 限定這次驅動的秒數，退出碼 75 時原進度仍可繼續。結題後命令傳回 `REPORT.md` 和 `result.json` 的路徑，兩者位於狀態目錄的 `research/<run_id>/`。機器可讀回執含正式關閉事件、已用讀數、原始預測與評估、工作分支及這次呼叫新增的 Job 和宿主回合。

## V6.2.2 自主科研

新版將預先登記的命題逐一對應到合格材料、具名量測與 Lead 實際收到的證據。研究者改門檻或收窄範圍後，報告保留哪些讀數已經看過。公開離線試點分別驗證直接取數、委派、改路與有據早停，並保存可獨立重評的原始 Run。[版本簽收與重播](V622_ACCEPTANCE.md) · [離線啟動與恢復](acceptance/v622/public/README.md) · [逐項回執](acceptance/v622/receipts/index.json)

## V6.2.1 自主科研

本版把原始材料、具名量測、Lead 實際收到的數字和正式主張連在一起。新 Goal 可採用同一套 deep 研究政策單層執行或委派。舊 Run 延用啟動時的證據政策及插件版本。[V6.2.1 驗收與回放](V621_ACCEPTANCE.md) · [座標材料取得與版本](examples/v621-coordinate-analysis/README.md) · [逐項機讀收據](acceptance/v621/receipts/index.json)

## V6.2B 科研決策

普通科研中，模組用 `gx_submit_module_report` 把完整或部分成果交給 Lead。受委派的分支 Lead 可在授權範圍內停止自己的分支。只有整個 Run 的 Scientific Lead 可以結題；取得 `gx_close_run` 的 Lead 用它提交結論、證據與仍待解答的問題。GX 保存這筆決定，並沿用既有的報告交接與在途作業處置流程。

Lead 可以盤點資料與方法、調閱離線文獻、比較可證偽的假設，再根據發布的證據決定改路、維持或收斂。每項主張同時保留證據方向、成熟度與理由。可從同一個 Goal 入口啟動 quick、medium 或 deep 研究。[啟動與續跑](V62B_DEPLOYMENT.md) · [驗收結果與逐案收據](V62B_ACCEPTANCE.md)

## V6.2A 本地研究模組

Scientific Lead 可在 medium 或 deep Goal 中，把本地資料盤點委派給 `data_inventory@1`。模組用自己的任務、租約及子預算執行已授權的 CPU Job，按來源回報；GX 重啟後可以從同一份已完成的量測繼續。預設 quick 使用單層 Lead。[啟動一個公開範例](examples/v62a-data-inventory/README.md) · [插件與 V6.2B 整合介面](V62A_MODULE_HANDOFF.md) · [工程驗收、遷移與回退](V62A_ACCEPTANCE.md)

用一個問題開題。Scientific Lead 在原生 Codex 會話裡選擇研究方法，引用實際產物，決定繼續、改變分支或結題。GX 保存決定、執行圖、作業和帳本。提供研究題面與授權材料後，可以在第一次付費推理前檢查空圖與已建立的決策任務。[V6 部署、恢復與驗收](V6_DEPLOYMENT.md)

V6.1 的 Goal 能使用已安裝的具版本插件；本版包含蛋白座標與 CSV 感測器校準兩個領域。[V6.1 啟動、升級與回退](V61_DEPLOYMENT.md) · [V6.1 放行結果與可重驗收據](V61_ACCEPTANCE.md)

## v3.2 靜態工作流與 P2A.1

P2A 已冻结于本地标签 `v3.2-p2a.1`。同一提交通过 38 项全量验收和 13 项专项验收，T03 的 42 项历史失败已逐项核对。签收报告附原始记录、复验命令、升级和回退步骤，以及 P2B 的 GraphVersion 写事务门槛。[P2A.1 签收报告](P2A1_HARDENING_REPORT.md)

GX 在 Codex 断开时仍可管理已有 Job、保留等待和恢复静态工作流。当前分支的 Closure 提供用量对账、事务计时和可中断的空闲等待。查看现有项目以 `bin/gx-p0 status --state DIR --run-id RUN` 为入口，逐线程成本位于 `metering.cost_report`。[原 Phase 2A 恢复验证](PHASE_2A_ACCEPTANCE_REPORT.md) · [计量设计](P2A_09_USAGE_RECONCILIATION_REPORT.md) · [签收范围与回退](P2A_CLOSURE_LIMITATIONS.md)

在本机已有固定 Codex 缓存与历史夹具时，从仓库根目录运行以下命令。输出首行是运行 ID；将它替换到后两条命令的 `RUN_ID` 中。其他部署的缓存路径、分类与失败续跑参数见验收说明。[命令与输入](P2A_ACCEPTANCE_AUTOMATION_REPORT.md)

```bash
bin/gx-acceptance run all
bin/gx-acceptance report RUN_ID
bin/gx-acceptance verify RUN_ID
```

## v3.1 科研执行

新项目可在研究规格中设置 `"workflow": "science_grid"`、`"workflow_version": "3"` 和 `"plugins": ["org.gx.science-grid@3.0.0"]`，然后通过原有 `bin/gx-p0 start` 入口启动。可以先执行 `bin/gx-p0 plugin verify org.gx.science-grid@3.0.0` 核对安装。已有项目按各自保存的版本恢复。开发分支的模型请求、结算、科研证据和启动示例见本版验收记录。[源码与基线](V31_SOURCE_AND_BASELINE.md) · [提交与科研工作流](V31_B1_SUBMISSION_PROTOCOL.md) · [角色与简报效率](V31_B2_B3_EFFICIENCY.md) · [适用范围与科研质量](V31_LIMITATIONS_AND_NEXT_STEPS.md)

本次验收的产品提交为 `9cd6655`。同题 13 波完成了 26 个项目；另一个带中途补充资料的两轮数值研究通过独立复算。13 波中一笔最终响应缺少用量回执，历史账本保留估算。原始测试和分组对照记录在 [验收目录](acceptance/v31)。

## v3 插件平台

在 v3 安装目录中，操作员可以按版本安装本地科研插件。GX 校验审核过的包内容，在独立 Python 命名空间中执行 `register(ctx)`，并列出插件贡献的工作流、工具和计算能力。现有项目继续使用各自保存的工作流和科研记录。

V3 的 Linux x86_64 离线包名为 `gx-h-v3-p1-linux-x86_64.tar`，对应提交 `2476f2b`。该版本的安装步骤见 [V3 部署报告](V3_DEPLOYMENT_REPORT.md)。P0 已签收，P1 的科研结果和冷恢复已验证，真实模型的尾延迟仍待签收。稳定版本保留在 v2.1。[阶段验收](V3_ACCEPTANCE_REPORT.md) · [回退操作](V3_ROLLBACK_REPORT.md)

```bash
source .venv/bin/activate
bin/gx-p0 plugin digest examples/plugins/hello_research
bin/gx-p0 plugin install examples/plugins/hello_research --sha256 d425088e9bd646bb34256bd2aee4f2c9029587d7534187400093993bd6b46603
bin/gx-p0 plugin verify org.example.gx.hello-research@0.2.0
```

示例命令的摘要对应本版本随附的 hello_research。发布自有插件时，使用已审核目录的摘要。插件的嵌套模块、工具参数和注册函数可直接参考这个例子。[插件源码](examples/plugins/hello_research/plugin.py) · [插件安装与核验](examples/plugins/README.md)

## v2.1 科研执行基础

官方 Codex App Server 管理模型、原生子代理和会话。GX 保存研究目标、多个工作流的长期任务、Job、科研产物、审查、决策及预算。操作入口为 `bin/gx-p0`。

## 在 v2.1 启动和恢复

在本目录使用已经部署的 Python 环境。以下示例在同一项目中创建两个独立 Run，分别保存工作流版本、任务、Job 和预算。缺少推理凭据时仍可查看状态和使用本地操作命令。

```bash
source .venv/bin/activate
bin/gx-p0 login-status
bin/gx-p0 start --state ./var/study --run-key sampling-a --demo-grid
bin/gx-p0 start --state ./var/study --run-key sampling-b --demo-grid
bin/gx-p0 run --state ./var/study --timeout 3600
bin/gx-p0 status --state ./var/study
```

`status` 列出每个 Run 的 `run_id`。把以下 `RUN_ID` 换为要操作的那一个。在另一终端暂停时，其他 Run 可以继续。重启后再次执行 workspace 的 `run` 可接管仍在运行的工作。显式暂停的 Run 需先恢复。到达命令的墙钟上限时返回码为 75。

```bash
bin/gx-p0 operator pause --state ./var/study --run-id RUN_ID
bin/gx-p0 operator usage --state ./var/study --run-id RUN_ID
bin/gx-p0 operator resume --state ./var/study --run-id RUN_ID
bin/gx-p0 run --state ./var/study --timeout 3600
```

已耗尽模型预算时，`operator budget-preview` 和 `operator budget-apply` 也可本地运行。先用 `--resource tokens --limit 数值 --budget-scope run` 查看变更，再按回执提交对应的预览 ID 和摘要。团队状态由 `team --state DIR --run-id RUN_ID` 查看。普通自然语言交流走模型会话。

为自定义 spec 设置项目总预算用 `workspace_budget`，给单次研究分配额度用 `run_budget`。均可分别指定 `tokens`、`api_calls`、`job_submissions`、`cpu_seconds` 等预算行。未显式指定时，带 key 的新 Run 按可下拨余额分配默认份额。项目实耗、实际在途预留与可下拨余额可在 `status` 的 `workspace_budget` 中分别查看。[带两个团队的可运行规格](acceptance/v21_long_run.py)

安装材料、已部署 staging 的位置、验收命令与适用范围见 [v2.1 部署](V21_DEPLOYMENT_REPORT.md)、[验收矩阵](V21_ACCEPTANCE_REPORT.md)、[限时连续运行](V21_LONG_RUN_REPORT.md)、[故障注入](V21_FAILURE_INJECTION_REPORT.md)、[回退](V21_ROLLBACK_REPORT.md) 和 [已知限制](V21_KNOWN_LIMITATIONS.md)。

## 启动一个项目

用随包的实验坐标开展 2RE9 结构研究。这个入口读取目标、来源与资源上限。研究员选择可比较的原子集合，提交假设，并在计算前冻结覆盖和比较判据。需要官方 Codex 登录、发布包中的 CPU 工具与独立复算环境。[离线安装与材料](RELEASE.md)

```bash
./bin/gx-p0 start --state ./var/tl1a-study --tl1a-geometry
./bin/gx-p0 run --state ./var/tl1a-study
./bin/gx-p0 status --state ./var/tl1a-study
```

在另一个终端使用 `./bin/gx-p0 stop --state ./var/tl1a-study` 暂停，再用 `./bin/gx-p0 resume --state ./var/tl1a-study` 从同一状态继续。`message --state DIR --text '把项目 token 上限降到 10000'` 可提交具体请求，`message --state DIR --supplement '先前对照可能受污染'` 可提交相关资料。状态中的 `supplements`、`reviews` 分别给出来源处置与实际审阅范围，`resource_limits`、`attempt_waits` 和 `unsettled_turns` 用于区分费用、等待及待对账工作。

需要复用本次扩大的预算和两模型分工时，使用随附实跑配置。`GX_P0_TEST=1` 选择验收档 `xhigh`。正式日常项目可按角色使用各自配置的档位。[实际预算规格](acceptance/runs/acc-1-research/oauth-v2/spec.json) · [两模型配置](acceptance/runs/acc-1-research/oauth-v2/model-profile.json) · [角色配置的加载方式](MODEL_PROFILES.md)

下面的快速回归示例生成两条合成数值路线，分别派发审查和决策 Root，并由 GX 推进下一轮。

```bash
./bin/gx-p0 login-status
./bin/gx-p0 doctor
./bin/gx-p0 start --state ./var/my-first-project --demo-grid
./bin/gx-p0 run --state ./var/my-first-project
./bin/gx-p0 status --state ./var/my-first-project
```

使用自己准备的 `--spec project.json` 可设定研究问题、假设路线、判别阈值与轮数。在另一终端可用 `stop --state DIR` 暂停调度，再用 `resume --state DIR` 恢复。主对话可接收 `message --text`、`--supplement` 或精确的 `--action` 文件。不同项目分别使用自己的状态目录。[部署与授权](DEPLOYMENT.md)

默认模型为 `gpt-6.2-astra`。协调者使用 `ultra`，复杂推理、规划、代码和科学审查使用 `max`。简单任务和测试使用 `xhigh`。用 `GX_P0_TEST=1` 启动验收项目可把实际模型 turn 统一设为 `xhigh`。[模型目录与实测](audit/OAUTH_EFFORT.md)

## 交付与证据

- [ACC-1 修复、分批签收和运行证据](ACC_1_IMPLEMENTATION.md)
- [独立 Linux 发布附件、离线安装与复验](RELEASE.md)
- [验收报告](ACCEPTANCE_REPORT.md) 与 [故障注入报告](FAILURE_INJECTION_REPORT.md)
- [已知限制](KNOWN_LIMITATIONS.md) 与 [部署、状态与回退](DEPLOYMENT.md)
- [源码审计](AUDIT_REPORT.md)、[基线](BASELINE_REPORT.md)、[复用与改造](REUSE_DELETE_REWRITE.md)、[架构决定](ARCHITECTURE_DECISIONS.md) 和 [实施计划](P0_IMPLEMENTATION_PLAN.md)
- [原始实施提示](GX_Codex_Implementation_Agent_Prompt.md)、[设计约束](DESIGN_SPEC.md) 与 [验收合同](acceptance/ACCEPTANCE_MATRIX.md)

## v2.1 离线安装包

本次 Linux x86_64 部署包位于 `dist/gx-h-v2.1-linux-x86_64.tar`，旁边附 SHA-256 校验文件。源码与锁定版本的官方二进制、Schema、Python wheels、科研坐标、独立复算代码均随包交付。在具备 CPython 3.11 和 Node 22 的主机上，可解包到新目录。通用分析能力另需系统 libseccomp。

```bash
cd dist
sha256sum -c gx-h-v2.1-linux-x86_64.tar.sha256
mkdir gx-v21-install
tar -xf gx-h-v2.1-linux-x86_64.tar -C gx-v21-install
cd gx-v21-install
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --no-index --require-hashes --find-links release-assets/python -r release-assets/python/requirements.lock
python scripts/release_assets.py all
bin/gx-p0 login-status
```

## 在数值网格项目使用插件

下面的命令沿用随包的数值研究问题，并为新 Run 选择网格插件。工作节点能通过 `gx_grid_measurement` 读取自己负责的路线、冻结阈值和实测结果。

```bash
mkdir -p var
python - <<'PY'
import json
from pathlib import Path
spec = json.loads(Path("examples/paired-grid.json").read_text())
spec["plugins"] = ["org.gx.science-grid@2.0.0"]
Path("var/paired-grid-plugin.json").write_text(json.dumps(spec))
PY
bin/gx-p0 start --state var/research-v3 --run-key paired --spec var/paired-grid-plugin.json
bin/gx-p0 run --state var/research-v3 --timeout 3600
bin/gx-p0 status --state var/research-v3
```

[网格插件](gx-h/plugins/installed/org.gx.science-grid/2.0.0/plugin.py) · [分阶段验收](V3_ACCEPTANCE_REPORT.md)
