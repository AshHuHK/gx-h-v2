# 對同一親本的變體比較 SA-MPNN 與 ThermoMPNN

普通 Goal 可以讓 SA-MPNN 和 ThermoMPNN 分別預測單點突變的摺疊自由能變化（ΔΔG，kcal/mol，越低代表預測越穩定），再由第三個 Job 對照同一親本的實測值。此版已映射兩個親本。β-葡萄糖苷酶 AtBgl1A（P26208）使用 9UPT 晶體結構 A 鏈，作者編號 2–448 對應參考序列 2–448，第 1 位缺座標。上一階段已查到海藻糖水解實測的 Q72LF2，使用 AlphaFold DB v6 預測結構 A 鏈，覆蓋全長 1–528。兩個模型也可以接收這兩個親本在有座標範圍內的新單點清單。[親本與結構登記](../../../gx-h/plugins/installed/org.gx.glycosidase-stability/1.0.0/parents.json)

| 普通 Goal 方法 | 依序提供的材料 | 結果 |
|---|---|---|
| `sa-mpnn-stability@1` | 未附測量的變體清單、親本 PDB | 逐變體的 SA-MPNN ΔΔG 及名次 |
| `thermompnn-stability@1` | 同一份變體清單、同一個 PDB | 逐變體的 ThermoMPNN ΔΔG 及名次 |
| `glycosidase-stability-compare@1` | 兩個 Job 的 `report.json`（前兩項順序可互換）、親本／變體配對實測 | 模型間排序相關，每一種實測條件下的成對筆數、缺值與各模型的等級相關 |

兩個模型依各自的作者權重產生預測。報告會附上原始結構、序列與面板的雜湊，並標明使用實驗或預測結構。

三個方法的 `parameters` 均為空物件。變體位置依完整 UniProt 親本序列從 1 起算。相同親本可使用新的單點面板；測量材料需引用該面板原檔的 SHA-256。若只有預測資料，測量材料保留親本與面板識別，設 `cohorts: []` 即可比較兩個模型。增加其他食品糖苷酶親本時，需提供可對映其序列的結構。從挖酶階段取得的 accession 或反應分數本身無法提供這個對映。[實例面板](panel/panel.json) · [含原文定位的測量](panel/measurements.json)

## 重跑普通 Goal

在此 release 根目錄、已部署官方 Codex 訂閱及 Clash 的站點執行。還原工具會核對已有的模型、權重和原始 PDB，只從作者或資料庫下載缺件。環境登記會檢查本機的兩個推理環境。[資產還原](restore_assets.py) · [環境配置](../../../gx-h/config/science_environments.json)

```bash
export GX_ASH_PROJ_ROOT="${GX_ASH_PROJ_ROOT:-$(realpath ../../..)}"
study=./runs/glycosidase-stability
example=acceptance/science_plugins/enzyme_stability/live
binary="$PWD/vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex"
.venv/bin/python -B acceptance/science_plugins/enzyme_stability/restore_assets.py
bin/gx-p0 science-env register --state "$study" --family enzyme_stability
.venv/bin/python -B acceptance/science_assets/deployment/start_native.py \
  "$PWD" "$binary" "$study/host" research --state "$study" --run-key glycosidase-stability \
  --task-card "$example/task.json" --goal-config "$example/goal.json"
```

## 如何使用這次的驗收

兩個推理 Job 都讀同一批六個已發表單突變。實測值另行交給比較 Job；保留未測標籤，平手採平均名次。這是原作者選定位點上的小型回顧比較。SA-MPNN 的作者也曾用 AtBgl1A 做驗證，因此這個親本不能當作對新酶家族的盲測。分數是否重現作者程式與分數是否預測實測結果是兩個分別驗收的問題。[來源研究](https://doi.org/10.1021/acsomega.5c02381) · [SA-MPNN 研究](https://doi.org/10.1021/acs.jcim.6c01644)

熔解溫度、加熱失活半衰期、60 °C 的昆布二糖催化效率，以及 70 °C 多酶系統的終點產量各自比較。要判定某變體能否維持指定反應，仍需要在相同底物、溫度、暴露時長和測活條件下的親本／變體測量。四個已報告的組合可用於檢查單點加成基線，後續 DECM／Pro-PRIME 的資料條件、實際誤差和獨立測試缺口列於[組合模型評估](follow_on.md)。

在 P26208 的六個單點變體上，兩套接口的 12 筆預測全部重現作者原程式。模型間 Spearman ρ 為 0.771。對實測 ΔTm，SA-MPNN 的 ρ 為 −0.486，ThermoMPNN 為 −0.257。兩者都將實測升幅最大的 A17S（+3.30 °C）排第六。在三個有短時催化測量的變體上，兩者與催化效率改變的 ρ 都是 0；與 70 °C 預熱失活半衰期改變的 ρ 都是 −1。這批資料支持保留兩種模型作篩選假說，並逐條核對實驗端點。[Lead 的普通 Goal 結論](live/DECISION.md) · [普通入口與重開回執](live/receipt.json) · [數值比對](live/controlled-receipt.json) · [測量條件與分母](panel/README.md)

## 接續既有的海藻糖候選 Q72LF2

海藻糖案例直接引用上一階段的野生型測量。新清單取自已表徵的 TC11 同源酶，在模型開跑前依序列位置固定前三個自然差異。此處比較的是將各替換單獨放到 HB27 親本後的預測。已發表的另一個 HB27 改造構建體含插入片段，其速率不能充當任一單點替換的標籤。此題用相同啟動命令，把 `example` 改為 `acceptance/science_plugins/enzyme_stability/trehalose/live`，另選新的 `study` 和 `--run-key` 即可。[親本、同源酶和面板來源](trehalose/README.md) · [普通 Goal 輸入](trehalose/live/goal.json)

Q72LF2 的兩個模型都把 L45I 排第一。SA-MPNN 的 ΔΔG 為 +0.0755 kcal/mol，ThermoMPNN 為 −0.1404 kcal/mol。兩個點估計分處零值兩側，且此面板的成對測量為零筆；現有證據只支持優先比較此候選。[海藻糖案例結題](trehalose/live/DECISION.md) · [執行及重開回執](trehalose/live/receipt.json)

P26208 的普通 Goal 在加入 Q72LF2 前的插件版本上結題，其版本指紋保存在回執中，對應 Git 提交 `f69781a`。增加親本後，在最終版本重跑 P26208 受控 Job、座標來源檢查、普通 Goal 發現、既有挖酶及溫度證據等回歸。20 項測試全部通過，P26208 的 12 筆預測仍逐項符合獨立作者分數。[回歸測試](../test_enzyme_stability_jobs.py)
