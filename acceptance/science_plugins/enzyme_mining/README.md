# 用反應搜尋天然酶

普通 Goal 的 Scientific Lead 可選用下列三個方法。輸入材料的角色為 `query`，內容為 JSON。每個方法各自產生完整排名，分數適合在同一方法、同一反應和候選集合內比較。

| 方法 | 可回答的問題 | 本版支援範圍 |
|---|---|---|
| `horizyn1-author-search@1` | 只給一個反應，哪些天然蛋白值得複評？ | 海藻糖、蔗糖、麥芽糖正向水解。對作者庫 216,132 條蛋白的發表特徵逐一評分，保留全排名和前 K 條序列的身分。 |
| `enzyme-ezhit@1` | 這些蛋白對指定方向反應的模型分數是多少？ | 海藻糖、蔗糖、麥芽糖、β-乳糖的正反向反應。每次 1–32 條，來自 Swiss-Prot S288C 或 Horizyn 作者 FASTA。保留五組模型分數、集成平均及不確定性。 |
| `horizyn1-screen@1` | 在選定的 S288C 酵母蛋白中，哪些排在前面？ | 上述四種糖的正向水解。每次 1–6 條，合計最多 1,500 個胺基酸。使用與序列核對的特徵，缺少特徵時可用本地 ProtT5 編碼。 |

三個方法使用 Rhea 142 的具方向反應快照。海藻糖、蔗糖、麥芽糖、β-乳糖的正向 ID 依序是 `32676`、`33796`、`68797`、`28660`，EzHit 對應的反向 ID 是 `32677`、`33797`、`68798`、`28661`。

EzHit 從 Swiss-Prot 2026_03 的 6,733 條 S288C 序列或 Horizyn 作者 FASTA 取出候選，以本地 ProtT5 和五組 EzHit 權重評分。Horizyn-1 全庫搜尋讀取作者的 HDF5 蛋白特徵，並以 FASTA 核對命中序列。它的酵母方法另使用 S288C 特徵和 SQLite 參考索引。逐項依賴見方法卡。[EzHit](../../../gx-h/plugins/installed/org.gx.enzyme-ezhit/1.0.0/methods/ezhit.json) · [Horizyn 全庫](../../../gx-h/plugins/installed/org.gx.enzyme-horizyn/1.0.0/methods/author.json) · [Horizyn 酵母](../../../gx-h/plugins/installed/org.gx.enzyme-horizyn/1.0.0/methods/selected.json) · [站點掛載](../../../gx-h/config/science_environments.json)

## 從反應開始

例如，將以下 JSON 作為 `horizyn1-author-search@1` 的 `query` 即可在全庫檢索海藻糖水解。

```json
{"rhea_id": 32676, "top_k": 2}
```

Lead 可將上游 `selected-query.json` 原件接到 `enzyme-ezhit@1` 的 `query`。這會保留反應、候選順序和作者庫來源。一次 EzHit 複評可接收最多 32 條。

這個普通 Goal 的輸入只有反應與 `top_k`。Lead 用 Horizyn-1 評了 216,132 條蛋白，再用 EzHit 對上游交付的兩條序列複評。P32359 在兩法都排第一（Horizyn-1 0.734751，EzHit 0.988364），O43280 都排第二（0.728383，0.959749）。Lead 選擇優先測定 P32359，保留高溫活性未知的結論。同一 Run 重開後新增 0 個 Job、0 個宿主回合。[Lead 決定](author-live/DECISION.md) · [普通 Goal 回執](author-live/receipt.json) · [傳給 EzHit 的原件](author-live/selected-query.json) · [受控回歸](author-pool/receipt.json)

## 啟動普通 Goal

從 `gx-auto/gx-v-6/product-multi-workflow` 執行。下面使用驗收時的官方 Codex OAuth 啟動器，沿用站點已登入的帳號與 Clash。初次部署以 `bin/gx-p0 science-env mount` 建立邏輯掛載。

```bash
export GX_ASH_PROJ_ROOT="${GX_ASH_PROJ_ROOT:-$(realpath ../../..)}"
study=./runs/natural-enzyme-demo
example=acceptance/science_plugins/enzyme_mining/author-live
binary="$PWD/vendor/codex-runtime/package/vendor/x86_64-unknown-linux-musl/bin/codex"
bin/gx-p0 science-env register --family enzyme_mining --state "$study"
.venv/bin/python -B acceptance/science_assets/deployment/start_native.py \
  "$PWD" "$binary" "$study/host" research --state "$study" --run-key reaction-trehalose \
  --task-card "$example/task.json" --goal-config "$example/goal.json"
```

若手上已有酵母候選，將上例的 `example` 改為 `acceptance/science_plugins/enzyme_mining/live` 並使用新的 `--run-key`。在這個普通 Goal 中，Lead 對同一份 S288C 輸入各跑了一次 EzHit 與 Horizyn-1。兩法都把 P32356 排在 Q2V2P4 前面，Lead 讀完兩份報告後選擇優先測定 P32356。相同 Run 再次開啟時新增 0 個 Job。另有受控回歸將同一批序列的四個分數逐項與 v2 對照。[輸入](live/query.json) · [Lead 結題](live/DECISION.md) · [普通 Goal 回執](live/receipt.json) · [逐項數值對照](selected-panel-receipt.json)

兩個模型預測蛋白與反應的相容性。要回答「能否在指定溫度催化」，可將任一方法的原始 `report.json` 和目標條件交給下游測定查詢。評估改酶效果還需要能對照野生型與變體的量測。[查詢指定溫度的催化證據](../enzyme_thermal/README.md)
