# 查候選酶在指定溫度的催化證據

`enzyme-thermal-evidence@1` 從已發表的測定中，查候選在指定條件下能否催化海藻糖、蔗糖、麥芽糖或 β-乳糖的正向水解。它讀取 BRENDA 2026.1、SABIO-RK 2026-09-20 的 14 個食品水解酶 EC 動力學索引、CatLog 2026-10-30，以及 BRENDA 原始的 `temperature_stability` 條目。查詢會檢查實際底物與產物，即使該糖的測定被收在另一個已索引的 EC 下也可檢出。[方法卡](../../../gx-h/plugins/installed/org.gx.enzyme-thermal/1.0.0/methods/thermal.json)

## 輸入與結論

1. 第一份材料是 EzHit 或任一 Horizyn-1 方法的原始 `report.json`。方法依該報告的 Top K 取出 accession、序列 SHA-256 與具方向的 Rhea 反應。若已知天然候選，也可用含這三項的 `gx.enzyme_candidates/1` 名單。
2. 第二份材料是條件，例如 `{"target_temperature_c":60,"ph":6.0}`。pH 可選填，省略時保留各測定實際 pH。若有保溫時長要求，可另加 `"hold_minutes":30`。查詢使用來源明列的條件點，不會把相鄰溫度外推到目標溫度。
3. `report.json` 逐條列出候選、相符速率、來源與歸屬。兩個互斥計數區分「受測序列直接吻合」和「速率可歸於野生型 accession，受測製劑的完整序列未知」。只查到標籤製劑、類似反應或缺條件紀錄時，仍保留能追查的證據。完整逐項紀錄在 `evidence.jsonl`，包括條件、構建體、出處和反應立體化學的解析程度。

初速、周轉數或比活性回答測定當時是否催化。加熱後的殘餘活性另行報告，區分保溫溫度、時長及實際測活溫度；百分比的上下界會保留。相同實驗被兩庫收錄時，引用原始文獻判讀，不能累加為兩次獨立驗證。快照缺少符合條件的資料時，結論為未知。

## 海藻糖案例

上一輪模型排名第一的 P32359 和第二的 O43280，在 **60 °C、pH 6.0** 的直接催化證據為 **0/2**。P32359 有 11 筆 BRENDA 與 1 筆 CatLog 背景紀錄；其中兩庫都收錄了同一篇研究在 **30 °C、pH 6.0** 的海藻糖 Km。O43280 在這些快照中沒有匹配紀錄。Lead 因此保留兩個候選在 60 °C 活性未知的結論。[普通 Goal 結題](live/DECISION.md) · [逐條資料](live/evidence.jsonl)

另給同一反應的陽性對照 Q72LF2，條件改成 **70 °C、pH 7.0**。SABIO-RK 36297 記載野生型重組製劑的海藻糖水解 **kcat 為 343 s⁻¹**，並列 Ca²⁺ 為活化劑（PMID 18223075）。這筆證據可歸於該 accession；受測製劑完整序列及葡萄糖異頭物比例未獨立確認。相同條件保溫 30 分鐘後的殘餘活性仍未知。[陽性對照結題](trehalose-control/DECISION.md) · [查詢條件](trehalose-control/conditions.json)

## 普通 Goal

從本分支 `gx-auto/gx-v-6/product-multi-workflow` 執行。範例直接沿用前一輪的 EzHit 輸出，只執行溫度證據查詢。站點沿用已登入的官方 Codex 訂閱與 Clash。

```bash
export GX_ASH_PROJ_ROOT="${GX_ASH_PROJ_ROOT:-$(realpath ../../..)}"
bin/gx-p0 science-env mount
study=./runs/trehalose-temperature
example=acceptance/science_plugins/enzyme_thermal/live
binary="$PWD/vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex"
.venv/bin/python -B acceptance/science_assets/deployment/start_native.py \
  "$PWD" "$binary" "$study/host" research --state "$study" --run-key trehalose-at-60 \
  --task-card "$example/task.json" --goal-config "$example/goal.json"
```

若在同一研究中接續新完成的模型 Job，讓下游第一個輸入綁定上游的具名輸出 `report.json`，第二個輸入綁定條件材料。改變條件時可重用已保存的模型排名。範例的 60 °C、pH 6.0 是驗收用條件。[題目](live/task.json) · [條件](live/conditions.json) · [上游候選原件](../enzyme_mining/author-live/enzyme-ezhit-report.json)

在受控 GX 回歸中，實際 EzHit Job 的報告已直接傳入溫度查詢。另一個真實 Job 查到 Q72LF2 在 70 °C、pH 7 的麥芽糖水解測定，周轉數為 22 s⁻¹（SABIO-RK 36304）。驗收另檢查改變 pH、溫度或候選序列時會收窄結論。[跨 Job 原件交付](handoff-receipt.json) · [麥芽糖陽性對照與條件變更](maltose-control-receipt.json)
