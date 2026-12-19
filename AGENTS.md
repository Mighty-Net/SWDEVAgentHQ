# SWDEVAgentHQ 開發與交接

依序讀取帳號 ~/.config/ai-agent/AGENTS.md、POLICY.md、OWNER.md、ORGANIZATION.md、DELIVERY.md、角色指引、MISSION.md 及 docs/WORK.md。需求與實際狀態以任務原文、版本和證據核對。新會話或壓縮後重新讀取。禁止在專案內記錄真實憑證、完整日誌、郵件地址及個人影像。

主管依任務分派獨立 QA、全端與 DevOps。先取得 QA 計畫，依角色使用獨立工作階段，工程與 QA 禁止共用會話。主管可安排子代理及獨立 Codex CLI 會話，工程師和 QA 不得再分派。同時最多三個執行者，各有明確可寫範圍。按任務使用 agent-team 登記。每次交付固定提交、實際 QA 及執行副作用證據。首次和重驗合計三輪，嚴禁改標準讓失敗變成功。

本專案是獨立管理工具。沿用 Python 3.10 及以上、SQLite WAL、systemd --user。預設僅允許明確提交的工作，禁止自動發掘任務、無限重試、任意執行任務文字或模型產生的命令。所有工具遵循既有沙箱及授權流程。Docker 僅可使用 docker --context rootless，禁止 sudo docker。演練使用專案專屬測試資源與合成資料，主機服務只綁定 loopback。不得操作 LineSight 或其他專案的正式環境、資料、網路、容器及排程。禁止全域清理。

背景執行遇到異常時先保留去敏證據，主管協調相關角色排查，記錄處理人、原因、修復、重驗與未解風險。驗收、發布、實際運行、回復、通知分開紀錄。交接寫入 docs/WORK.md，主機特有的證據留在任務目錄。通知由指定單一發送者處理。
