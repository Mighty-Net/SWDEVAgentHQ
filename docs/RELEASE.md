# 隔離發布與回退

`agenthq.release` 僅提供 HQ-001 合成目標。每次演練有專屬 Docker bridge、SQLite 記憶體資料庫、兩個 HTTP 版本、映像驗證容器與本機反向代理。測完即停止。未連接正式主站，未啟動排程或佇列消費者。應用回切時不操作資料。

## 執行

需要 Python 3.10 以上、Git、Linux、可用的 rootless Docker context 與本機已有的 `node:22-alpine` 映像，Node 必須支援 `node:sqlite`。只在已授權的環境執行。以倉庫根目錄為起點。下列三個固定 ID 對應三次不同演練。同一目標共用私有、持久且支援 flock 的目錄。

```sh
docker --context rootless image inspect node:22-alpine --format '{{.Id}}'
VERSION=$(git rev-parse HEAD)
STATE="$HOME/.local/share/agenthq-v2/release-lab"
python3 -m agenthq.release --state "$STATE" --release-id HQ-001-normal --commit "$VERSION" --scenario normal
python3 -m agenthq.release --state "$STATE" --release-id HQ-001-db --commit "$VERSION" --scenario db-down
python3 -m agenthq.release --state "$STATE" --release-id HQ-001-http --commit "$VERSION" --scenario http-500
python3 -m json.tool "$STATE/HQ-001-http/manifest.json"
```

若從 Git 匯出的目錄執行，可另傳 `--repository` 指向包含已驗版本的本機倉庫。版本須為完整提交雜湊。建置來源與本機發布程式皆須吻合該提交。從 Python 可呼叫 `agenthq.release.run(state, release_id, commit, scenario, repository=None)`，回傳 `result` 和 `manifest`。傳入的版本、狀態目錄與識別碼由已授權的控制端提供，不接受模型命令。應用程式部署成功只對應 `deployed`。

| 情境 | 實際判定條件 | result |
| --- | --- | --- |
| normal | 舊版 200，候選就緒 200，切換後代理連續三次取得新版 200 與正確合成資料 | deployed |
| db-down | 候選連到資料庫側車未監聽的埠，取得 ECONNREFUSED，回應 503，未切流，舊版複驗 200 | blocked |
| http-500 | 就緒後切換，候選在代理請求時實際回 500，回切一次後舊版兩個端點均為 200 | rolled_back |

CLI 結束碼 0 表示符合該情境預期，1 表示結果不符，2 表示操作發生錯誤、鎖衝突或重複 ID。回切失敗或回切後檢查未過記 `rollback_failed`，停止切換，交由主管處理。監測窗口為三次代理請求，間隔約 150 毫秒加映像核對時間，演練結束後不持續監控。

## 核對版本與副作用

1. `release.lock` 鎖定整個目標，建立發行目錄並同步到磁碟後才觸碰 Docker。即使上次程序中斷，重送相同 ID 也會被拒絕。切勿換目錄或刪掉紀錄重試未知結果。
2. 從提交只取 `examples/release/` 的 Dockerfile 與 service.js 送進建置。記錄兩檔的內容摘要、快取基底映像 ID 和建置結果。建置禁用 RUN 網路與主動拉取，核對基底 ID 及檔案層。藍綠共用同一份合成程式，建置參數 SLOT 區分兩個映像版本。每版各建一次。所有容器透過完整 image ID 啟動，並以執行中的映像 ID、標籤、網路及埠核對。
3. SQLite 僅由資料庫側車初始化合成紀錄並透過內網提供查詢。藍版讀取全部資料，建立邏輯備份 `backup.json`，核對結構與資料摘要。資料庫不掛資料卷、不公開埠。兩版本均以 node 使用者、唯讀檔案系統執行。容器限制 128 MiB、64 個程序，支援 CPU 配額時另設 0.5 核心。所有主機監聽都綁定 127.0.0.1。
4. `qa.json` 記錄受驗候選映像、來源摘要、提交及兩個 HTTP 端點實測。自動映像檢查和獨立 QA 分別記錄。候選沿用同一映像，故障只由演練環境設定注入。切換前重新讀取 QA 和備份，核對受驗摘要、相容性、HTTP 專用模式及舊版基準。
5. `manifest.json` 每個階段原子更新，`blue`、`green`、`qa.artifact` 及 `resources.containers` 可交叉比對。對照 `events` 內 baseline、readiness、switch、monitor、rollback、recheck 的時間、狀態碼、合成回應及映像。回切後代理實查 `/ready` 和 `/`，重驗舊映像與原資料。`data_restore` 固定為 false。
6. 僅移除本次建立的容器、網路及映像 ID，再依隨機專屬標籤檢查殘留。保留建置快取。若 `result` 為 unknown、`cleanup` 非 true 或缺少 manifest，先保留現場。由主管與 DevOps 核對執行程序、版本、最後事件及容器身分，限處置已確認屬於此次的資源。禁止全域清理。下列查詢的 RUN 必須取自該次 `resources.name`。

```sh
docker --context rootless container ls -a --filter "label=agenthq.run=$RUN"
docker --context rootless network ls --filter "label=agenthq.run=$RUN"
docker --context rootless image ls -a --filter "label=agenthq.run=$RUN"
```

## 測試與後續接入

`python3 -m unittest -v tests.test_release` 是離線模擬測試，涵蓋版本錯配、缺備份、資料不相容、鎖衝突、中斷、異常回切與複驗失敗。獨立驗收的實際 Docker 測試另使用專屬空目錄執行。

```sh
HQ001_QA_REPO="$PWD" HQ001_QA_COMMIT="$(git rev-parse HEAD)" \
  HQ001_QA_EVIDENCE="$(mktemp -d)" python3 -m unittest -v qa.test_release
```

[LineSight 離線設定範例](../examples/linesight.release.json) 預設停用，沒有主站位置、憑證或執行命令，CLI 不會載入。接入時需另行核准目標與服務範圍，實作 `Target.identify` 核對執行版本、`Target.probe` 將就緒及關鍵流程轉成去敏的 `Check`，並實作可回復的 `Target.switch`。在 `release_scope` 內呼叫 `deploy`，提供已核准 QA 摘要與舊版相容性、備份、排程及佇列唯一性證據。摘要須由可信的驗收端保留。同一帳號內的本機檔案無法提供獨立簽章保證。真實資料庫、持久代理、長期監控、資料庫 migration 與還原皆需另作設計與演練。
