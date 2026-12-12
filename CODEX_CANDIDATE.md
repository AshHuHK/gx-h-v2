# GX 獨立候選發行與 Codex App Server

本分支由 GX `b4fa013` 分出。現役服務使用原發行包。這份檢出使用獨立 Python 環境及本地安裝的 App Server，沒有掛接現役服務、對話資料夾與工作資料庫。預設檢查只產生臨時資料。

## 本機驗證

在已安裝的候選 repo 根目錄執行。需要 Linux x86_64、CPython 3.11、可用的本機 Clash 及已解包的版本化發行資產。

```bash
scripts/check_codex_candidate.sh
```

這條命令檢查當前發行與協議，走本機 Responses 模擬端點，檢查兩個獨立進程的恢復及分頁，最後跑受影響的測試。測試中的故障注入會印出交易回滾的日誌。以命令退出碼與最後的 unittest 結果判定。

[供應商探針](scripts/probe_codex_pools.py)只接受顯式指定的登入檔路徑，預設不調用真實模型。指定兩種登入路徑和 `--dual-preflight` 可用獨立的臨時 SQLite 驗證 GX Mode A 建立兩個池與模型目錄。`--live-turn` 另外消耗供應端配額，僅使用固定的合成工具。臨時 OAuth 副本不攜帶可用的刷新令牌，無法驗證登入續期。不要把帳號檔、密鑰或測試資料庫加入 Git。

## 以後升級

1. 新建獨立檢出。只從官方穩定標籤、對應的 npm 平台版本取得輸入，按工作區規定使用 Clash。核實標籤、提交、平台、套件 SRI、binary SHA256、模型目錄和授權檔。
2. 用相同版本的 `codex app-server generate-ts --experimental` 及 `generate-json-schema --experimental` 匯出到新目錄。對照使用中的 RPC、回呼、必填欄位、事件、模型與恢復能力。更新 [release-assets/lock.json](release-assets/lock.json)、源碼封包、規格封包及檔案清單。原發行不原地升級。
3. 在乾淨新檢出，按鎖檔的 `linux_x64.file` 放置平台 tgz，再執行下列命令。原始碼、協議與本機套件的安裝沿用 GX。命令不會更新全域 npm。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --disable-pip-version-check --no-index --require-hashes --find-links=release-assets/python -r release-assets/python/requirements-evidence-test.lock
.venv/bin/python -B scripts/release_assets.py all
.venv/bin/python -B scripts/render_codex_pin.py
scripts/check_codex_candidate.sh
```

4. 審查 [codex_pin.py](gx-h/gx_core/hostobs/codex_pin.py) 的差異，驗證兩個真實池與角色工具後，才評估新 Run 試行。舊局回原包恢復。版本判定及工具摘要不提供跨版本移植保證。歷史驗收報告與舊專項腳本可能明確鎖舊版，不能拿它們替本候選簽收。

## 原生管理、計算與通訊驗收

升級先保留每個席位原有的原生控制與權限，再比較相同工作量的效能。測試從這份檢出執行。下列命令只用本機模擬端點，建立獨立的暫存資料。故障測試會終止自己建立的測試 App Server。

```bash
umask 077
export PATH="$PWD/.venv/bin:$PATH" PYTHONPATH="$PWD:$PWD/gx-h"
out="$(mktemp -d /tmp/gx-control.XXXXXXXX)"
python -B scripts/check_native_management.py > "$out/management.json"
python -B acceptance/e2e_grid.py --output "$out/grid" --timeout 80
python -B acceptance/e2e_grid.py --output "$out/crash" --interrupt-worker --timeout 75
```

先查 `management.json` 的每組狀態，再查兩個 `summary.json`。實際送入模型請求、原生確認、作業完成及預算結算分開判定。只收到 `turn/completed` 仍須檢查回合狀態。故障場景的精確對帳目前會失敗。查看 `crash/metering.json` 的預留、暫估、未綁定回合、調整與費用分類。禁止把累計快照當作單回合實耗，禁止直接放寬驗收。上述結果不足以證明雙池長局、實際 GPU 吞吐或現役效能等價。
