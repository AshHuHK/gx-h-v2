# 六項共用內核修補的工程驗收

完整版凍結提交 `ee191d75a232e3c5b53bda8bfc5904c22191f579`。下表從各項首次可重現的失敗連到修補後的觀測。研究入口使用受控的原生工具回調，涉及計算的案例使用本地 CPU Job。官方 OAuth 的即時表現、GPU 工作流和兩站最終掛載驗收各有獨立的簽收範圍。

| 修補 | 原有行為 | 修補後可核對的結果 |
| --- | --- | --- |
| 1. 留出材料 | 開發模組能經配方或報告取得留出材料。[原始失敗](holdout/red.log) · [提前委派](holdout/red-pending.log) | 保存、展開和委派均檢查給開發席的具名輸入。受理評估時凍結已知暴露狀態，有先前暴露時列為 `exploratory`。8 項回歸涵蓋報告重綁、冷啟和乾淨材料。[結果](holdout/green.log) |
| 2. PI 改題繼承 | 只改版式也會丟失未讀材料或較早的定量要求。[材料](goal/before.log) · [定量義務](goal/before-quantity.log) | 新版 Goal 保留原材料、子問題及未撤回的 PI 義務。11 項回歸涵蓋選擇性撤回、重啟和舊版已結題 Run。[結果](goal/quantity-affected.log) |
| 3. 重讀同一原件後更正 | 已結清路線無法憑已引用資料的具體區段修訂判斷。[原始失敗](reopen/baseline.log) | 指定已讀表格區段、前後主張和方法後，GX 建立探索性修訂。重放僅保留一次重開，獨立 CPU Job 保留原 ID。[回執](reopen/receipt.json) · [結果](reopen/green.log) |
| 4. 定量承諾收尾 | 首回合無法綁定具名計數，或已準備的結題會遺漏新綁定。[入口失敗](goal/count-before.log) · [並發失敗](goal/count-interleaving-first.log) | 目標記錄實測 2 對、PI 下限為 3，Lead 得到缺額與具名輸出。其他記錄的 4 對不抵數。可執行的未滿額承諾與未讀材料共用全 Run 一次提醒，Lead 可保留限制結題。[回執](goal/count-partial.json) · [15 項結果](goal/count-final.log) |
| 5. 委派補正及能力等待 | 研究員漏填 `api_calls` 會領到零回合，缺少方法的路線無法停駐。[委派失敗](delegation/baseline.log) · [等待失敗](wait/baseline-red.log) | 同回合補正只開一個模組，明示零回合的 CPU 任務照常執行。`WAITING_CAPABILITY` 在兩次冷啟間新增零回合、零 Job，匹配方法安裝後三個並發刷新只喚醒一次。[委派結果](delegation/candidate.log) · [等待結果](wait/regression.log) · [喚醒回執](wait/receipt.json) |
| 6. 多輸入裁決及批次帳本 | 原合同拒收具名輸入與覆蓋規則，批次帳本也未能區分匯入標記和逐筆實測。[裁決失敗](measurement/first-red.json) · [帳本失敗](cohort/measured-baseline.log) | 五個真 CPU 對照中，全長比對 122/123 對原命題給出 `opposed`，3/123 維持未定，替換輸入同樣未定。兩條測試路線各有兩個具實測的實體，聯集三個、交集一個。冷開後可追到各自來源與數值，匯入標記保留在 `reported`。[五項裁決](measurement/green.json) · [批次實測](cohort/measured-sensor.json) · [九項結果](cohort/final-v2.log) |

在選定發行版根目錄以本站環境執行 `.venv/bin/python -B acceptance/harness_integrity/deploy/regressions.py`，命令會收集該版本的所有工程案例並列出跳過項。舊 Run 夾具各有指定的歷史提交與掛載方式。[舊版相容測試](goal/README.md#verification) · [測試入口](deploy/regressions.py)

完整站 `333c75b` 的中途檢查記錄了既有套件 121/121、92/92、69/69，補掛歷史發行版後當時的工程套件為 35/35。精簡站 `eae5a72` 的乾淨檢查為 33/35，兩個跳過項分別需要本機 wheel 和前版源碼。這些分母對應各自的提交。表中的紅燈各自綁定原回執所載的基線或中間版本。[中途雙站回執](deploy/interim/results.json)

## 回退與續跑

1. 升級前停止該 state 的 Driver，記下 Run ID、已受理 Job 的外部句柄及產物位置。留存一致的完整 state、產物、站點配置、環境與已安裝插件。完整版回退點是 `706b50a86545ab3442a4b0459377db21f3ce69e3`，精簡版是 `b4e637b494bd6160f0eb1c9209f8f10ad67f7c5d`。
2. 需要回退時，先停候選 Driver，將升級後的程式、state 與產物另存。切回該站對應的舊版安裝，掛回與它成對的升級前快照。升級後才建立的 Run 保留在原候選安裝及其 state，由該版本續跑。
3. 在舊站用 `bin/gx-p0 status --state "$STUDY_STATE" --run-id "$RUN_ID"` 比對 Run、報告與 Job ID。逐筆核對快照之後已交由外部執行的 Job，避免重派。對仍需繼續的 Run 以 `bin/gx-p0 research --state "$STUDY_STATE" --run-id "$RUN_ID"` 恢復，核對接回的是原 Job。[操作手冊](../harness_final/OPERATIONS.md#升級與回退) · [閉題冷開相容回執](deploy/interim/results.json)
