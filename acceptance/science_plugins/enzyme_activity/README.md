# 用同底物動力學預測比較糖苷酶親本與變體

普通 Goal 可重用已登記的 P26208 昆布二糖或 Q72LF2 海藻糖單點面板。三個模型逐一計算野生型與各變體的動力學值。第四個 Job 讀取這些預測、既有的 SA-MPNN／ThermoMPNN 摺疊比較報告及獨立測量，交給 Lead 決定哪些結果值得追蹤。[方法調查](methods.md) · [條件模型調查](condition_models.md)

| GX 方法 | 作者模型的輸入及輸出 |
|---|---|
| `catapro-activity@1` | 蛋白質序列與底物 SMILES。原始集成模型給出 kcat、Km 及直接建模的 kcat/Km。 |
| `catpred-activity@1` | kcat 頭讀取序列與此次水解反應的糖及水，Km 頭讀取序列與糖。比較報告中的效率是兩個預測點估計的商。 |
| `dltkcat-activity@1` | 序列、底物、溫度。直接輸出該溫度下的 kcat。 |
| `glycosidase-activity-review@1` | 逐變體比較三個模型的周轉數、兩個模型的效率、兩個摺疊模型的 ΔΔG。對有實測的變體，另算方向、排名、相對 WT 的誤差及「維持親本值」基線。 |

**科學判讀。** 每個模型先跟自己的親本比，保留絕對值和變體／親本的 log₂ 比值。三個動力學模型共用部分資料來源，輸出不能視作獨立投票。方向一致可作為計算篩選訊號，接近零的效應需保留不確定性。三個模型都沒有以 pH 或反應時長作輸入。目標 pH 與時長在本版用於識別實驗測量，溫度另外傳入 DLTKcat。第 30 分鐘末段的反應速率、以及預熱後另外測得的殘餘活性，均超出這三個模型的預測端點。[P26208 標籤與實驗條件](p26208/README.md) · [Q72LF2 工況與可用證據](q72lf2/README.md)

## 使用現有面板或新的單點面板

三個模型的材料順序相同。第一份是未附實測的親本／單點替換面板，沿用穩定性方法的格式；第二份 `gx.glycosidase_activity_assay/1` 指定親本、ChEBI 底物、目標溫度、pH、時長。兩個親本均可提供新單點面板，測量檔與摺疊比較報告須對應相同面板。模型推理階段只接收面板與測定條件。比較 Job 的五份輸入依序為 CataPro 與 CatPred 的 `report.json`（順序可互換）、DLTKcat 的 `report.json`、同面板的既有摺疊比較、實驗測量。完全沒有成對測量時，保留識別資訊及 `cohorts: []`，即可執行計算篩選。[底物來源](../../../gx-h/plugins/installed/org.gx.glycosidase-activity/1.0.0/substrates.json) · [有標籤題](live/goal.json) · [無標籤題](q72lf2/live/goal.json)

## 從普通 Goal 啟動

在已配置官方 Codex 訂閱及 Clash 的 release 根目錄執行，資產還原器重用已有檔案。CataPro、CatPred 沿用站點的唯讀 Python 環境，DLTKcat 使用相容的 CataPro 環境。方法卡列出每個模型實際使用的權重、輸入和單位。

```bash
export GX_ASH_PROJ_ROOT="${GX_ASH_PROJ_ROOT:-$(realpath ../../..)}"
assets=acceptance/science_plugins/enzyme_activity
.venv/bin/python -B "$assets/restore_catapro.py"
.venv/bin/python -B "$assets/restore_catpred.py"
.venv/bin/python -B "$assets/restore_dltkcat.py"
study=./runs/p26208-paired-activity
example="$assets/live"
bin/gx-p0 science-env register --state "$study" --family enzyme_activity
binary="$PWD/vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex"
.venv/bin/python -B acceptance/science_assets/deployment/start_native.py \
  "$PWD" "$binary" "$study/host" research --state "$study" --run-key p26208-paired-activity \
  --task-card "$example/task.json" --goal-config "$example/goal.json"
```

Q72LF2 的範例在 `$assets/q72lf2/live`，使用不同的 `study` 及 `--run-key`。站點若尚未備妥 CatPred 的主機資產，請參照還原器說明與作者發行包。[CataPro 還原器](restore_catapro.py) · [CatPred 還原器](restore_catpred.py) · [DLTKcat 還原器](restore_dltkcat.py)

## 對照作者版本與已知訓練重疊

CataPro 的 GX CPU 推理在兩個親本上重現作者的三個端點。CatPred 的 kcat 與 Km 分開輸入，驗收時逐個親本建立相同長度的批次，以免改變作者模型的序列填充。DLTKcat 初版轉接遺漏了作者在批次建立時保留的詞元索引，已改用作者的 `batch2tensor`。修正後，兩個親本與九個變體在各自目標溫度的 11 筆預測，以及同批 40 °C 對照的 11 筆，皆逐項符合原始程式。[CataPro 數值](catapro_author_reference.json) · [CatPred 數值](catpred_author_reference.json) · [DLTKcat 修正與溫度對照](dltkcat_author_reference.json)

Q72LF2 野生型對海藻糖的已知周轉數 343 s⁻¹ 在三個模型的訓練資料均可找到。DLTKcat 的測試分割也包含該筆測量。P26208 與這次的六個單點在所查作者資料表中均無完全相同的序列；同源酶與研究層級的重疊仍有可能。[CataPro 訓練資料核對](catapro_training_overlap.md) · [CatPred 訓練資料核對](catpred_training_overlap.json) · [DLTKcat 原始資料核對](methods.md)

## 實測如何改變篩選判斷

P26208 的 T105V 是這個面板中值得保留的錯判。兩個摺疊模型均預測穩定性改善，三個動力學模型均預測周轉數上升，兩個可提供效率的模型也都預測上升。原文同條件下測得 WT→T105V 的 kcat 為 **152→93.3 s⁻¹**（保留約 61%），kcat/Km 為 **278→122 mM⁻¹ s⁻¹**（保留約 44%）。實測熔解溫度雖提高 0.39 °C，原反應效率仍明顯下降。此次計算方向一致可作選取實驗對象的訊號，尚缺以獨立變體校準的放行線。[三個有標籤單點的原始數據](p26208/README.md) · [摺疊穩定性與原始面板](../enzyme_stability/panel/README.md)

對 Q72LF2 的 L45I，CataPro、CatPred 和 DLTKcat 給出的變體／WT 周轉數比值約為 1.015、1.001、1.191。前兩個模型給出的效率比值約為 1.021、1.005。L45I 可保留為待驗候選，兩個摺疊模型仍對穩定性改變的正負號有分歧。五模型合併後，G25A、L45I 均為混合訊號，L27V 的方向一致不利。三個變體都缺少相同工況的成對測量，沒有可估計的經驗準確率。

四個受控回歸測試涵蓋普通 Goal 選法、獨立作者輸出、跨 Job 身分與雜湊對映、實測端點、缺測、溫度不符，以及同底物面板約束。P26208 的 7 個序列共比對 49 個模型端點值（含 CatPred 的效率商），全部符合作者參照值。另有 20 個相鄰回歸測試通過。[受控執行回執](live/controlled-receipt.json) · [驗收程式](../test_enzyme_activity_jobs.py)

兩個普通 Goal 均使用本分支的官方 Codex 宿主，在三個動力學報告及合併報告交付 Lead 後結題。P26208 於事件 208 結題，Q72LF2 於事件 203 結題。各完成 4 個 Job，兩題以原鍵重開都增加 0 個 Job、0 個宿主回合。[P26208 科研結論](live/DECISION.md) · [P26208 回執](live/receipt.json) · [Q72LF2 科研結論](q72lf2/live/DECISION.md) · [Q72LF2 回執](q72lf2/live/receipt.json)
