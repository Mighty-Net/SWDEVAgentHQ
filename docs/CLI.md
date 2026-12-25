# 任務佇列與異常處置

從程式根目錄執行 `python3 -m agenthq [--home DIR] 子命令`。資料預設位於 `~/.local/share/agenthq-v2`。相同資料目錄的 CLI 和 worker 共用 `queue.sqlite3` 及 `runs/`。請使用本人專屬、權限 0700、支援 SQLite WAL 的本機目錄。不要填入密碼、郵件地址、完整日誌或私人資料。任務、產物和證據會以明文保存。

## 用 JSON 提交離線案例

以下範例使用假模型，工作目錄由 `mktemp` 建立。JSON 可從檔案或標準輸入讀取，最多 65536 bytes。禁止重複鍵、未知欄位及混用參數。逐欄傳入自然語言的用法見 [README](../README.md)。

```sh
D=$(mktemp -d)
python3 -m agenthq --home "$D" project demo --adapter fake --limit 1
python3 -m agenthq --home "$D" submit --json - <<'JSON'
{
  "id": "DEMO-1", "project": "demo", "authorize": true, "ttl": 600,
  "goal": "產生合成案例", "scope": "只用測試資料", "criteria": "修正後有新版",
  "scenario": "fail", "approval": "manual", "notify": "fake"
}
JSON
python3 -m agenthq --home "$D" worker --drain
python3 -m agenthq --home "$D" show DEMO-1
python3 -m agenthq --home "$D" history DEMO-1
python3 -m agenthq --home "$D" context DEMO-1
python3 -m agenthq --home "$D" incidents DEMO-1
```

此時 `state` 應為 `review`，`qa_round` 與 `round` 均為 2。核對最新產物、版本、測試及剩餘風險。確認接受時將 `show` 回傳的 `version` 放入 `VERSION` 再執行下列指令。不要把任務或模型產物交給 shell 求值。

```sh
python3 -m agenthq --home "$D" approve DEMO-1 --version "$VERSION" --qa-round 2 --evidence '核對新版合成結果與獨立 QA 紀錄'
python3 -m agenthq --home "$D" worker --drain
python3 -m agenthq --home "$D" effects DEMO-1
```

## 接單與排程

- `project NAME [--adapter fake|codex] [--limit 1]` 固定專案設定。相同設定可重複登記，改變執行器或授權需另用專案名。專案預設使用假模型。真實 Codex 會使用已登入帳號的模型額度，僅提交適合交給模型的內容。
- `submit` 必填 `--id`、`--project`、`--goal`、`--scope`、`--criteria`、`--ttl` 與 `--authorize`。JSON 對應同名欄位，授權必須為布林值 true。任務 ID 在同一資料庫內唯一。完全相同的提交回傳目前狀態，期限不重設。內容不同則拒絕。任務 ID 及專案名長度 1–80，限英數字、點、底線和連字號，首字須為英數字。
- `--priority N` 範圍 -100 至 100，預設 0，數值高者先領，同分依建立時間。`--depends ID ...` 可列至多 100 筆已提交任務，JSON 使用陣列。所有相依任務須先獲核准。相依任務逾期、取消或升級時，下游會升級交回主管。
- `--ttl` 是受理後的總秒數，含等待及暫停時間，範圍 1–2678400。`--timeout` 是單步上限，預設 300 秒，範圍 1–3600。每次工作最多 40 個步驟，超過上限、授權期限或故障預算即停止。時間欄位為 Unix 秒數。
- `--format text|json|python` 指定單檔產物格式，預設 text。真實建置只檢查格式及雜湊，不執行交付程式。`--approval auto|manual` 預設 auto，由獨立主管階段核對。manual 在 QA 通過後等候 CLI 確認。
- `worker` 常駐，每個程序一次處理一個步驟，閒置時每 `--poll` 秒檢查佇列，預設 1 秒。`--once` 最多處理一個步驟或通知，`--drain` 處理至無可領工作即退出。已暫停、尚未到期的租約或待人工核准的工作不會使 drain 等待。欲從 CLI 離開後繼續執行，需先啟動相同資料目錄的常駐服務。
- 可部署多個同資料目錄的 worker。資料庫內同時最多三個有效工作租約，每專案由 `--limit` 限制 1–3 個。租約長度 `--lease` 預設 30 秒，範圍 2–3600，每三分之一租期續租一次。程序意外中止，等待租期結束後重領未完成步驟。舊租約無法回寫。模型可能再次被呼叫並產生費用。

## 控制、證據及 Incident

| 子命令 | 操作 |
| --- | --- |
| `list`、`show ID` | 排程概況、單筆授權與目前階段 |
| `history ID` | 領取、租約恢復、分工、判定、版本及證據的時間序列 |
| `context ID` | 原 QA 計畫、當版各階段結果、當版最新未結事件及歷版缺陷索引 |
| `approve ID --version HASH --qa-round N --evidence TEXT` | 主管核對當版當輪結果後接受 |
| `return ID --version HASH --qa-round N --reason defect\|evidence --evidence TEXT` | 主管指定退件原因，記錄可重現的缺陷或缺少的證據 |
| `incidents ID` | 異常等級、原因、負責人、協作、主管決定、修復、重驗及結案 |
| `priority ID N` | 調整下一次領取的優先順序 |
| `pause ID`、`resume ID` | 暫停排程、恢復同一任務及原有計數 |
| `cancel ID` | 取消尚未結案的工作，不撤回已完成的操作 |
| `effects ID` | 核對通知狀態 |

暫停或取消後不領新步驟。已發出的請求可能仍會完成。回寫時如仍處於暫停或取消狀態，成果會被捨棄。恢復時若原執行尚在有效租約內可繼續該次嘗試。

一般流程為 QA 計畫、工程、審查、建置、獨立 QA、主管核准。每次嘗試使用獨立的 `runs/專案/任務/序號-階段` 工作目錄。受驗版本取自工程產物 UTF-8 位元組的 SHA-256。各階段結果儲存於 SQLite，透過結構化資料交給下一角色。查核 `history` 中的 `seq` 可對應異常的修復與重驗。不同角色不得共用同一會話。

### 人工決策與重驗

只在 `--approval manual` 的 `state=review`、`stage=approve` 階段執行核准或退件。從 `show` 取出 `version` 和 `qa_round`，核對交付內容、審查、建置及同版 QA 通過證據後再決定。舊版 `approve` 可省略輪次，但同一版本經主管退件後必須指定，避免晚到的核准套用到下一輪。

- `--reason defect` 退回工程，須交不同於歷次產物的新版，再次審查、建置及驗證。以 `context` 中的 `_regressions` 追查舊版、發現階段與缺陷證據，依 `number` 對照 `incidents` 的修正和重驗結果。
- `--reason evidence` 沿用原產物，交由補件階段提供新證據，再交獨立 QA 同版重驗。工具能拒絕重複文字，證據是否充分仍由 QA 及主管核實。
- 退件記為 `history` 的 `returned`，保留原始判定。`context` 會移除被退回的 QA 通過結果，重驗後才顯示新判定。只有 QA 作出判定才計一輪，主管退件不另扣次數。錯版、錯輪及重送均拒絕。第三輪退件直接升級，停止派工。

模型只取得工作所需的欄位。QA 計畫限驗證、補件和主管階段使用。會話識別碼、工作目錄及其他角色的草稿不傳入提示。共享的證據欄僅填去敏、可供重驗的事實。模型審查與單檔格式檢查的結果只涵蓋實際檢查範圍，另需環境實測的項目應列為待驗。

| 合成情境 `--scenario` | 處置與核對點 |
| --- | --- |
| `pass` | 正常通過，預設情境 |
| `build-fail` | P1 建置失敗，DevOps 接手後重建，QA 計數從首次判定起算 |
| `fail` | P2 產品缺陷，退回工程交付不同雜湊版本，再審查、建置及重驗 |
| `blocked` | P3 證據不足，QA 補交新證據，同版重驗 |
| `fail3`、`blocked3` | 三輪仍未通過，P0 升級主管並停止 |
| `slow` | 首次計畫階段延遲約 5 秒，用於觀察租約與重啟 |

合成情境只供 fake 使用。真實執行器故障保留去敏錯誤碼並交 DevOps。執行器故障與租約中斷共用三次上限。建置與審查分別最多三次未通過。上述故障不計入 QA 判定。第三次 QA 判定仍未通過或該輪主管退回，即停止重派。補件不得重送相同證據，產品退件不得重用歷次交付。升級後由主管核對歷程與剩餘風險，不可另開工作規避輪次。

## 通知及發布邊界

`--notify` 預設 none。fake 模擬受理，unknown 模擬結果不明。正式模式 agent-notify 僅在註冊 codex 專案時另外指定 `--allow-notify` 並於本次提交明確要求才可使用。僅在主管核准或升級時建立一筆通知。通知狀態和任務結果分開查核。

外部呼叫前先以交易將 pending 改為 unknown。任何一側中斷均不自動重送。核對原通知紀錄後，可用 `reconcile ID --result accepted|failed --evidence '去敏回執摘要'` 登記結果。accepted 僅代表受理，缺少回執時維持 unknown。不要重複送出。發布另由[發布流程](RELEASE.md)核對指定版本、授權與鎖，任務核准本身不會切換流量。
