# SWDEVAgentHQ v2.0

在 Linux 使用者帳號內接收明確授權的工作，將計畫、產物、審查、驗收和主管決定寫入 SQLite WAL。交付 CLI 結束後，常駐 worker 會繼續工作。發布模組另有獨立的鎖、映像核對、切流與回退紀錄。

## Fork 後，讓 AI 按你的團隊習慣調整

在你的 Fork 根目錄開啟能讀取程式碼的 AI 助手。把下面這段貼給它，將第二句換成你的工作方式即可。

> 先讀 `AGENTS.md` 和 `docs/CUSTOMIZE.md`，核對目前分支與未提交變更。
> 我們每個專案同時只執行一個步驟，QA 通過後由我核准，暫時不寄信。
> 先找現有參數能做到的部分，給我可重跑的離線範例。需要改程式時，列出要動的檔案、理由、測試和回復方式。只問會影響實作的缺漏，先不要安裝服務、呼叫真實模型或發布。

[AI 接手規則](AGENTS.md) · [客製化指南與實測範例](docs/CUSTOMIZE.md)

只想試跑可直接往下看。離線範例可在任意簽出目錄執行，無須原團隊的帳號設定或派工工具。

## 專案與目錄

SWDEVAgentHQ 原名 AgentHQ。上游倉庫 [Mighty-Net/SWDEVAgentHQ](https://github.com/Mighty-Net/SWDEVAgentHQ) 保留完整提交歷史。

以下以 `~/projects/SWDEVAgentHQ` 為簽出目錄範例。目錄內的 `agenthq/` 是 Python 套件。專案代號 `agenthq`、Python 匯入 `import agenthq`、CLI `python3 -m agenthq` 和 systemd 使用者單元 `agenthq-v2.service` 維持相容。既有任務 ID、安裝路徑 `~/.local/lib/agenthq-v2` 和資料目錄 `~/.local/share/agenthq-v2` 照常沿用。

- [交付與獨立驗收](docs/DELIVERY.md) · [CLI 與故障處置](docs/CLI.md) · [隔離發布與回退](docs/RELEASE.md)
- [驗收計畫](qa/PLAN.md) · [交接](docs/WORK.md) · [任務目標](MISSION.md)

## 五分鐘離線試跑

使用 Python 3.10 以上與本機支援 WAL 的檔案系統。所有指令都從倉庫根目錄開始。以下使用全新暫存目錄和確定性假模型，不需 Docker 或模型帳號。

```sh
D=$(mktemp -d)
python3 -m agenthq --home "$D" project lab --adapter fake --limit 1
python3 -m agenthq --home "$D" submit --id DEMO --project lab \
  --goal '整理測試摘要' --scope '合成資料' --criteria '一份文件' \
  --authorize --ttl 600 --approval auto --scenario build-fail
python3 -m agenthq --home "$D" worker --drain
python3 -m agenthq --home "$D" show DEMO
python3 -m agenthq --home "$D" incidents DEMO
python3 -m agenthq --home "$D" history DEMO
```

用 `context DEMO` 取得計畫、當版結果和歷版缺陷索引。人工核准或退件先核對 `show` 的版本與 QA 輪次，見[人工決策](docs/CLI.md#人工決策與重驗)。此例會模擬建置失敗和 DevOps 接手，再進入 QA。相同 ID 與內容可安全重送。通知預設關閉。正式通知還需在建立專案時授權，結果未知要查證，禁止直接重送。

## 真實 Codex 與整合演練

在已完成登入、支援 `exec --no-subagents --ephemeral --output-schema` 的 Codex CLI 環境中執行。這會使用模型額度。只提供獲准交給模型的非敏感內容。工作單與產物留在使用者私有目錄，資料庫未另加密。

```sh
RUN=$(mktemp -d)
python3 tools/live.py "$RUN/check"
```

各模型階段啟用獨立唯讀會話與工作目錄，停用 shell、子代理、搜尋和應用程式。輸入經 stdin，輸出依固定 schema 解析。真實執行器可交付文字、JSON 或 Python 原始碼單檔，建置只做資料格式、Python 語法與 SHA-256 核對。模型依提供的資料審查，不能自行操作主機、執行生成的程式或讀取任意專案資料。需實際運行產品的驗收應使用專用測試或發布介面。要求人工把關時使用 `--approval manual`。

若已授權在專用 rootless 環境做一次合成發布，可改用下列整合流程。它核對提交、算術結果、產物雜湊及六個步驟，核准後才執行固定的正常發布演練。使用操作者給定的提交，拒絕從模型文字取出命令。每次需使用全新的演練目錄。既有發布結果不明時先查 manifest，勿建立新目錄重試。

```sh
python3 tools/live.py "$RUN/integration" --commit "$(git rev-parse HEAD)" --deploy-lab
```

## 安裝獨立背景服務

首次安裝時從受驗的完整 Git 提交擷取程式，單元與資料目錄已存在會停止。使用者服務以本帳號執行，依賴既有的 systemd 使用者管理器。不更動登入或全域常駐設定。使用者登出後的可用性取決於該管理器是否仍在執行。

```sh
tools/install.sh "$ACCEPTED_COMMIT"
systemctl --user is-enabled agenthq-v2.service
systemctl --user is-active agenthq-v2.service
cd "$HOME/.local/lib/agenthq-v2/current"
python3 -m agenthq list
```

明確建立專案後再交辦。下例會使用真實模型，背景服務不需重啟。每個專案獨立設定執行器與容量。請勿把舊任務資料放入 v2 的資料目錄。

```sh
python3 -m agenthq project documents --adapter codex --limit 1
python3 -m agenthq submit --id DOC-001 --project documents \
  --goal '產生只有 sum 欄位的 JSON，值為 19 加 23' --format json \
  --scope '只產生文件' --criteria 'sum 是整數 42' --ttl 600 --authorize --approval auto
python3 -m agenthq show DOC-001
python3 -m agenthq context DOC-001
```

## 診斷與撤銷

- 用 `systemctl --user status agenthq-v2.service` 和 `journalctl --user -u agenthq-v2.service -n 30` 本機診斷，勿轉貼原始日誌。用 `history ID`、`incidents ID`、`effects ID` 比對重試、待處理人及副作用。正式通知的 accepted 只代表供應商受理。
- 取消未結案工作可用 `python3 -m agenthq cancel ID`。停止服務前先檢查進行中工作。中斷後須等租約到期才可重領。未知通知和已保留的發布 ID 均須人工核對。
- 撤銷本次安裝時只停本單元，保留程式與 `~/.local/share/agenthq-v2` 供稽核。保留資料庫時須一併保護 WAL，備份可在停止所有 v2 寫入後使用 SQLite backup API。不可用舊資料庫覆寫已發生的外部操作。

```sh
systemctl --user disable --now agenthq-v2.service
unlink "$HOME/.config/systemd/user/agenthq-v2.service"
systemctl --user daemon-reload
```

## 回歸測試

```sh
python3 -m unittest discover -s tests -v
python3 -m unittest -v qa.test_queue
```

上述指令使用本機測試資源。真模型及 Docker 故障矩陣須分開執行，詳見發布文件。自動回退只恢復 HTTP 路由，資料回復需另行授權。

## 授權

本專案採用 [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)。此授權在 MIT 條款基礎上加入第 2 條，排除授權所定義的 Anthropic、關係企業及相關人員與系統，並要求再散布、再授權與衍生作品繼續遵守第 2 條。
