# 留出数据和探索性评价

在正常 `gx-p0 research` 入口创建水文研究，研究员通过原生回调读取材料和交付报告，站点方法在 CPU 上计算记录时长。数据和研究员回合均由测试控制。未调用外部模型或网络服务。

在 `706b50a` 上，已执行研究能够把留出原件、评估结果或引用它们的报告保存为开发模块的输入。已有的不安全配方在新课题上也能展开。此前读过留出材料的开发者可以继续运行评估，但回执没有给出可恢复的评级。[首次失败](red.log) · [扩充后的基线](red-expanded.log) · [提前委派的基线](red-pending.log)

修复版本 `0e0732e` 在保存、展开和实际委派阶段检查具名输入及其来源。评价 Job 受理时，以该时刻的 GX 记录冻结 `classification` 和 `reasons`。新材料且无已知先前暴露时记录为 `confirmatory`。在此之前研究员已读材料、已有相关计算、与配方来源的评估材料重合或来源无法比较时记录为 `exploratory`。正常阅读完成后的评估结果保留原评级。已有 Job 缺少该字段时，重新展开显示 `unrecorded`，历史回执保持原样。

该评级覆盖 GX 观测到的材料、来源和披露路径。人在线下读过原件，或换一份字节不同且没有来源关联的文件，超出这些证据的判定范围。验证性标记只说明通过本项隔离检查。

8 项水文回归覆盖已注册但仍在等待上游的模块被提前委派、留出原件、计算输出、转交报告、同类型报告重绑、早期模块或 Lead 读取、图受理后抢先读取、同字节复用、干净新材料、冷重开和交付后的重新阅读。[水文回归](test_holdout.py) · [修复后结果](green.log)

另有 5 项水文回归验证引用留出来源的话题。普通预测席位只收到空页。获授权的席位收到引用原件的研究内容后，配方把评价标为 `exploratory`，并在冷重开和实际评价 Job 的受理回执中保留原因。覆盖模块订阅、上下文、历史查询、Lead 主动预览和已送达的 Lead 简报。仅收到原件编号和 SHA 时，评价仍为 `confirmatory`。[话题回归](test_holdout.py)

51 项相邻回归覆盖原有宏与分阶段配方、证据条件、具名端口、来源读取、模块交接、原生 Root 及 Job 清单。[相邻回归结果](compat.log)

在发行版根目录执行下列命令。要重复基线，在独立的 `706b50a` 工作树中放入相同测试模块后运行第一条测试命令。

```sh
export GX_CODEX_OFFLINE=1
export PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a
python -m unittest -v acceptance.harness_integrity.holdout.test_holdout
python -m unittest -v \
  tests.test_p0_manifest tests.test_v62_outputs tests.test_v62b_handoff \
  tests.test_p0_roots tests.test_v62_sources \
  acceptance.science_plugin_blueprint.test_recipe_binding acceptance.v621.test_evidence_gate \
  tests.test_v6_named_ports acceptance.harness_final.macro.test_portable_stages \
  acceptance.harness_final.macro.test_adoption acceptance.harness_final.macro.test_adopt_computation \
  acceptance.harness_refactor.macro.test_macro_recipe
```
