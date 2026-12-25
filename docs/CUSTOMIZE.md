# 讓 SWDEVAgentHQ 配合你的團隊

接手 fork 時，先讀 [AGENTS.md](../AGENTS.md) 與本指南。從團隊提供的需求確認角色分工、交付證據、人工核准點及允許的外部操作，記下起始提交與工作樹差異。若需求已有 CLI 參數，先用參數在獨立資料目錄重現。需要改程式時，依下表找入口並用同一套案例比較改動前後結果。

| 團隊想改什麼 | 從哪裡改 | 怎麼驗證 |
| --- | --- | --- |
| 調整既有角色的責任或證據要求 | 修改 [agenthq/adapters.py](../agenthq/adapters.py) 的 `ROLES`，由 `execute()` 組成提示。共通限制寫在 `GUIDE`。 | 用 `tests.test_adapters` 檢查提示、回應和執行限制。離線 fake 可驗流程，提示效果須另用獲授權的 Codex 合成案例驗證。 |
| 增加必經的獨立資安審查 | 例如在一般審查與建置之間加入 `security`。更新 [agenthq/core.py](../agenthq/core.py) 的 `NEXT`、`ROLES` 與 `Queue._route()`，同時定義通過、退件及缺證時的走向。為 `adapters.py` 的 `ROLES` 增加提示，並在 `core.py` 的 `_fake()` 加入合成判定。若要補件後回到該階段，也要調整 `_route()` 的補件分支。 | 查 `history` 和 `context`，確認獨立階段、會話及版本證據。測試缺證或退件時無法繞過新階段，以及舊資料庫裡進行中的任務如何過渡。 |
| 選模型或改交付格式 | 以 `project NAME --adapter fake\|codex` 選執行器。需要固定或按角色選模型時，調整 `adapters.py` 的 `execute()` 與 `_run()` 所組的 Codex 參數。單檔格式用 `submit --format text\|json\|python`。新增格式時核對 [agenthq/cli.py](../agenthq/cli.py) 的 `parser()`、`Queue.submit()` 和 `adapters.py` 的 `_build()`。模型回應欄位由 [response.json](../agenthq/response.json) 和 `_decode()` 定義，變更時也要核對 `Queue._validate()`。 | 用 `tests.test_adapters` 檢查實際傳入參數、格式與錯誤回應。`_build()` 只驗格式與雜湊，交付內容以資料處理。 |
| 限制並行或要求人工核准 | 每專案用 `project NAME --limit 1` 至 `--limit 3`。同一資料目錄的全域上限為三個有效工作租約，由 `Queue.claim()` 控制。每個 worker 同時處理一個步驟。用 `submit --approval manual` 等待[人工決策](CLI.md#人工決策與重驗)。`Queue.control()` 核對版本、輪次及產物，`Queue._route()` 分流缺陷與補件。`_context()` 區分當版與歷版缺陷，`adapters.execute()` 篩選角色可見欄位。既有專案登記的設定固定，改設定可另用專案名。 | 跑下方範例、`tests.test_core`、`tests.test_adapters` 及 `qa.test_queue`。核對錯版、晚到重送、補件重驗與三輪上限。若調整排程，驗證多 worker 與租約重領仍遵守上限。 |
| 停用、模擬或更換通知 | 用 `submit --notify none\|fake\|unknown`。正式 `agent-notify` 需要以 `--allow-notify` 登記 codex 專案，並由該任務指定 `--notify agent-notify`。更換發送方式時對照 `adapters.py` 的 `notify()` 與 `Queue.dispatch()`、`Queue.reconcile()`。 | 用 `effects ID` 檢查狀態。模擬結果不明後重跑 worker，確認沒有重送，保留結果供人工核對。 |
| 接到自己的發布環境 | 任務核准停在佇列。依 [發布演練](RELEASE.md) 另行核對目標、版本與授權，從 [agenthq/release.py](../agenthq/release.py) 的 `Target`、`release_scope()` 和 `deploy()` 接入受控發布。`Target` 提供 `identify()`、`probe()` 與 `switch()`。 | 用 `tests.test_release` 檢查版本與保護條件，再於獲授權的隔離環境測試阻擋、切換及回切。 |

## 離線驗證人工核准

在 fork 根目錄以 Python 3.10 以上執行。範例只用合成資料與暫存目錄，不需要登入模型、讀取私有團隊設定或啟動服務。

```sh
(
  set -eu
  D=$(mktemp -d)
  trap 'rm -rf -- "$D"' EXIT
  export PYTHONDONTWRITEBYTECODE=1

  python3 -m agenthq --home "$D" project demo --adapter fake --limit 1
  python3 -m agenthq --home "$D" submit --id DEMO-REVIEW --project demo \
    --authorize --ttl 600 --goal '產生合成紀錄' --scope '只用測試資料' \
    --criteria '取得合成 QA 判定' --approval manual --notify none
  python3 -m agenthq --home "$D" worker --drain
  python3 -m agenthq --home "$D" show DEMO-REVIEW > "$D/job.json"
  python3 -m agenthq --home "$D" context DEMO-REVIEW > "$D/context.json"
  python3 -m agenthq --home "$D" effects DEMO-REVIEW > "$D/effects.json"

  python3 - "$D" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
job = json.loads((root / "job.json").read_text())
context = json.loads((root / "context.json").read_text())
effects = json.loads((root / "effects.json").read_text())
assert job["state"] == "review" and job["stage"] == "approve", job
assert job["qa_round"] == 1, job
assert context["qa"]["verdict"] == "PASS", context["qa"]
assert context["qa"]["version"] == job["version"], context["qa"]
assert "approve" not in context and effects == [], (context, effects)
print("合成 QA 通過，任務停在 review，待人工核准。")
PY
)
```

## 驗證與回復

1. 修改前後都跑上方範例和 `python3 -m unittest discover -s tests -v`。變更流程時另跑 `python3 -m unittest -v qa.test_queue`，依 [CLI 指引](CLI.md) 比對正常通過、退件重驗、補件與升級的歷程。記下提交與實測證據。
2. 在分支或獨立工作樹驗證，保留原提交。要撤回已提交的客製化時，回退該提交並用新的暫存資料目錄重跑。需要相容既有資料時，先在隔離的資料庫備份上驗證前後版本能否讀取並接續任務。只有確認相容後，才依原授權切回上一個執行版本。
3. 暫存範例結束時只清理自己的目錄。真實工作回復前先核對任務歷程、通知狀態及發布證據。通知結果不明時先人工對帳，應用切回後另行核對服務與資料，資料還原需獨立授權。
