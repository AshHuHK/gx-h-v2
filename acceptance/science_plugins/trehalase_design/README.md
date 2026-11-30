# 酵母海藻糖酶的反應搜尋、變體設計與耐熱篩選

[完整實施與接入報告](INTEGRATION_REPORT.zh-TW.md) 納入了版本、各 Job 的材料交接、實際資料庫覆蓋、五模型原始結果與純模型篩選判準。

這個普通 Goal 以麵包酵母 S288C 的可溶性中性酶為範圍，要求 α,α-海藻糖 + H₂O → α-D-葡萄糖 + β-D-葡萄糖（正向 RHEA:32676）。目標是 60 °C、pH 7，持續 30 分鐘後仍能催化。啟動時提供反應和工況兩份材料。候選序列、親本、結構和變體面板由相依的 Jobs 產出。[反應輸入](live/query.json) · [工況](live/conditions.json) · [普通 Goal 題卡](live/task.json)

普通 Goal `gxr_01m8nda5p0hjeqmssm` 完成 14 個科研 Job，Lead 依據結果在事件 555 結題。相同 run key 重開時新增 0 個 Job、0 個宿主回合。當次完整排名 TSV 和親本結構的內容摘要留在原始 GX 記錄。八個專項回歸測試驗證候選、親本、結構、面板與測定條件的交接，涵蓋序列不符、截斷排名與缺失座標。[結題與重用回執](live/receipt.json) · [GX 原始執行記錄](live/result.json)

## 從同一個反應選出改造親本

Horizyn-1 共評分 216,132 條作者庫序列。6,733 條 S288C 參考序列中，1,266 條在作者庫中以相同 accession 與完全相同的序列獲得分數。另有 5,467 條沒有作者庫分數。EzHit 的比較範圍為這次酵母排名前三的三條序列。

| S288C 候選 | Horizyn 酵母／全庫名次 | EzHit 名次／模型分數 | 選親本的依據 |
|---|---:|---:|---|
| Ath1（P48016） | 1／16 | 3／0.5640 | 已表徵的酸性海藻糖酶。EzHit 實際編碼 1,211 個殘基中的 1,022 個。 |
| Nth1（P32356） | 2／35 | 1／0.9948 | 純化中性海藻糖酶有直接催化證據。EzHit 編碼全長 751 個殘基，選作本題親本。 |
| Nth2（P35172） | 3／90 | 2／0.9921 | 有基因與細胞內海藻糖動員的功能證據。這次所取證據中，純化蛋白測定的支持較弱。EzHit 編碼全長 780 個殘基。 |

三個候選在此次檢索中符合目標溫度與 pH 的速率測定、以及符合目標持溫條件的結果均為零。Nth1 在其他條件已有直接酶學證據，例如含 Bmh1、30 °C、pH 7.5 時的 WT kcat 為 71 s⁻¹。[酶學研究](https://doi.org/10.1042/BJ20111615) · [親本與對照條件](parent.md)

## 六個變體的實際模型輸出

下表的 ΔΔG 是變體減 WT 的預測值，單位 kcal/mol。活性欄是同一模型、同一底物所預測的變體／WT 倍數，1 表示持平。五個功能欄位來自三個動力學模型。分類使用未取整的數值。

| 提名策略 | Nth1 單點 | SA-MPNN ΔΔG | ThermoMPNN ΔΔG | CataPro kcat | CatPred kcat | DLTKcat kcat，60 °C | CataPro kcat/Km | CatPred kcat/Km |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 近緣酵母 | R375K | +0.035 | +0.023 | 0.9988 | 1.0193 | 1.0004 | 0.9893 | 1.0150 |
| 近緣酵母 | D508N | -0.322 | -0.236 | 0.9914 | 0.9566 | 2.0149 | 1.0061 | 0.9755 |
| 近緣酵母 | A530D | +0.303 | +0.488 | 0.9711 | 1.0132 | 1.0744 | 0.9757 | 1.0453 |
| ProteinMPNN | R610E | -0.782 | -0.461 | 0.9849 | 0.9763 | 1.0389 | 0.9808 | 0.9730 |
| ProteinMPNN | K461E | -0.922 | -0.618 | 0.9920 | 0.9919 | 1.0114 | 0.9824 | 0.9800 |
| ProteinMPNN | F388M | +0.125 | +0.487 | 1.0080 | 1.0013 | 0.9849 | 1.0022 | 0.9977 |

**3/6** 個變體獲兩個摺疊模型同向支持。近緣酵母策略為 D508N（1/3）；ProteinMPNN 策略為 K461E、R610E（2/3）。**0/6** 通過事前的摺疊與催化聯合判準。

K461E 在兩個摺疊模型都排第一。CataPro、CatPred 對它的周轉數各預測下降約 0.8%，對效率各預測下降約 2%。D508N 是值得區分溫度效應的案例，DLTKcat 在 60 °C 預測其 kcat 為 WT 的 2.015 倍，CataPro 和 CatPred 則各為 0.991 與 0.957 倍。模型差異及微小方向變化均未經 Nth1 成對實測校準。Lead 將 K461E 與 D508N 列為優先釐清分歧的候選，R610E 次之。[Lead 科研決定](live/DECISION.md) · [逐變體聯合報告](live/glycosidase-activity-review-report.json)

## 每一步用什麼作決定

| 步驟 | 方法和下游可用的結果 |
|---|---|
| 按反應找酶 | Horizyn-1 對作者蛋白庫做完整排名，保留與 Swiss-Prot S288C 參考序列完全一致的候選。EzHit 讀取酵母前三名，對同一水解方向重新評分。 |
| 選改造親本 | 核對三個候選的原始酶學研究、熱測定的歸屬、反應方向與完整序列。依這題的中性、可溶、具純化酶表徵條件選取候選；模型名次保留給 Lead。輸出親本與已映射座標。 |
| 天然同源替換 | 在五個近緣酵母的序列比對中找一致替換。限定有結構支持且遠離已知功能接觸的位置，依多數支持程度提名三個不同位置。五種酵母彼此近緣，亦未按生長溫度取樣。 |
| 結構模型提名 | ProteinMPNN 用同一親本骨架及其餘野生型序列，計算替換相對原殘基的對數機率差。事先從可用位置分層選取 16 處，各評估 19 種非野生型殘基。兩策略的提名合併去重。[作者程式數值核對](proteinmpnn_author_reference.json) |
| 比較折疊穩定性 | SA-MPNN 與 ThermoMPNN 各自預測親本→變體的 ΔΔG（kcal/mol），負值表示預測穩定化。兩者有共享的 ProteinMPNN 表示與訓練資料。 |
| 比較原反應活性 | 同底物與同一序列面板下，CataPro、CatPred、DLTKcat 分別比較變體與各自野生型的 kcat。前兩者也比較 kcat/Km。CatPred 的效率取兩個預測值的商。DLTKcat 使用目標溫度。三者均未將 pH、暴露時長或 Nth1 調控狀態納入推理。[動力學方法](../enzyme_activity/README.md) |
| 判讀 | 兩個 ΔΔG 皆 < 0、三個 kcat 和兩個 kcat/Km 皆 ≥ 各模型自身的 WT，才列為方向一致支持後續驗證。使用原始精度，極小差異仍會改變分類。熱處理後活性、工況內第 30 分鐘的瞬時速率與 Tm 各有不同的物理意義。[既有判準](../../../gx-h/plugins/installed/org.gx.glycosidase-activity/1.1.0/job-scripts/review.py) |

Nth1 的 WT 酶學資料、底物結合結構 5M4A、含 Bmh1 與鈣離子的調控複合體 5N6N、全長預測骨架及訓練集重疊核對，見[親本證據](parent.md)。

## 使用正常入口重跑

在已配置官方 Codex 訂閱、Clash 和科研資產的 release 根目錄執行。固定 study 路徑與 run key 可重開同一份研究。新建獨立研究時另選 study 路徑。結構原件可由既有還原器核對。[結構資產](../enzyme_stability/restore_assets.py) · [挖酶環境](../enzyme_mining/README.md) · [動力學環境](../enzyme_activity/README.md)

```bash
export GX_ASH_PROJ_ROOT="${GX_ASH_PROJ_ROOT:-$(realpath ../../..)}"
case_dir=acceptance/science_plugins/trehalase_design
study="$PWD/runs/trehalase-60C"
mkdir -p "$study"
.venv/bin/python -B acceptance/science_plugins/enzyme_stability/restore_assets.py --include-nth1
bin/gx-p0 science-env register --state "$study/state" \
  --env-id enzyme-ezhit-cpu --env-id enzyme-horizyn-cpu --env-id ligandmpnn \
  --env-id glycosidase-sa-mpnn --env-id glycosidase-thermompnn \
  --env-id glycosidase-catapro --env-id glycosidase-catpred
binary="$PWD/vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex"
.venv/bin/python -B acceptance/science_assets/deployment/start_native.py \
  "$PWD" "$binary" "$study" research --state "$study/state" \
  --run-key reaction-to-trehalase-thermostability \
  --task-card "$case_dir/live/task.json" --goal-config "$case_dir/live/goal.json" \
  --timeout 7200
```
