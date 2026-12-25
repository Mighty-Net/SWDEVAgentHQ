"""JSON command-line interface for the SWDEVAgentHQ v2 queue."""
import argparse
import json
import math
import sqlite3
import sys
import time
from pathlib import Path

from .core import Queue, SCENARIOS


def parser():
    root = argparse.ArgumentParser(prog="python3 -m agenthq",
                                   description="SWDEVAgentHQ v2 工作佇列", allow_abbrev=False)
    root.add_argument("--home", type=Path, help="獨立資料目錄，預設 ~/.local/share/agenthq-v2")
    commands = root.add_subparsers(dest="action", required=True)

    def command(name, help):
        return commands.add_parser(name, help=help, allow_abbrev=False)

    project = command("project", "註冊固定專案設定")
    project.add_argument("name")
    project.add_argument("--adapter", choices=("fake", "codex"), default="fake")
    project.add_argument("--limit", type=int, default=1)
    project.add_argument("--allow-notify", action="store_true", help="允許明確要求的正式通知")

    submit = command("submit", "提交完整授權內容或 --json FILE，- 表示 stdin")
    submit.argument_default = argparse.SUPPRESS
    submit.add_argument("--json", type=Path)
    for key in ("id", "project", "goal", "scope", "criteria"):
        submit.add_argument("--" + key)
    submit.add_argument("--authorize", action="store_true")
    submit.add_argument("--ttl", type=int, help="總期限秒數，從受理起算")
    submit.add_argument("--priority", type=int)
    submit.add_argument("--depends", nargs="+")
    submit.add_argument("--approval", choices=("manual", "auto"))
    submit.add_argument("--notify", choices=("none", "fake", "unknown", "agent-notify"))
    submit.add_argument("--scenario", choices=SCENARIOS)
    submit.add_argument("--format", choices=("text", "json", "python"))
    submit.add_argument("--timeout", type=int, help="單步執行上限秒數")

    command("list", "列出工作")
    for name in ("show", "history", "incidents", "effects", "context", "pause", "resume", "cancel"):
        command(name, f"{name} ID").add_argument("id")
    priority = command("priority", "調整排程優先順序")
    priority.add_argument("id")
    priority.add_argument("priority", type=int)
    for name, help_text in (("approve", "核准同版手動審查"), ("return", "主管退回缺陷或要求補證")):
        decision = command(name, help_text)
        decision.add_argument("id")
        decision.add_argument("--version", required=True)
        decision.add_argument("--qa-round", type=int, required=name == "return",
                              help="show 顯示的 QA 輪次，退件或同版退件後核准必填")
        decision.add_argument("--evidence", required=True)
        if name == "return":
            decision.add_argument("--reason", choices=("defect", "evidence"), required=True)
    reconcile = command("reconcile", "核對未知通知結果，不重送")
    reconcile.add_argument("id")
    reconcile.add_argument("--result", required=True, choices=("accepted", "failed"))
    reconcile.add_argument("--evidence", required=True)

    worker = command("worker", "預設常駐，閒置不呼叫模型")
    mode = worker.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="最多處理一個步驟或一筆通知")
    mode.add_argument("--drain", action="store_true", help="處理所有目前可領取的步驟後退出")
    worker.add_argument("--lease", type=int, default=30)
    worker.add_argument("--poll", type=float, default=1)
    return root


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("JSON 不允許重複欄位")
    return data


def _submission(args):
    if "json" in args:
        source = args.pop("json")
        if args:
            raise ValueError("--json 和個別任務欄位不可混用")
        if str(source) == "-":
            raw = sys.stdin.buffer.read(65537)
        else:
            with source.open("rb") as stream:
                raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("任務單上限 65536 bytes")
        args = json.loads(raw.decode(), object_pairs_hook=_unique)
    required = {"id", "project", "goal", "scope", "criteria", "authorize", "ttl"}
    optional = {"priority", "depends", "approval", "notify", "scenario", "format", "timeout"}
    if not isinstance(args, dict) or not required <= args.keys() <= required | optional:
        raise ValueError("必填 id project goal scope criteria authorize ttl，禁止未知欄位")
    return args


def _worker(queue, once, drain, poll, lease):
    if not math.isfinite(poll) or not 0.05 <= poll <= 3600 or not 2 <= lease <= 3600:
        raise ValueError("poll 需 0.05–3600 秒，lease 需 2–3600 秒")
    steps = 0
    while True:
        current = queue.run_once(lease)
        if current:
            steps += 1
        if once or (drain and not current):
            return {"steps": steps}
        if not current:
            time.sleep(poll)


def main(argv=None):
    args = vars(parser().parse_args(argv))
    action = args.pop("action")
    try:
        queue = Queue(args.pop("home"))
        if action == "submit":
            output = queue.submit(**_submission(args))
        elif action == "worker":
            output = _worker(queue, **args)
        elif action == "project":
            output = queue.project(**args)
        elif action == "list":
            output = queue.jobs()
        elif action in ("show", "history", "incidents", "effects", "context"):
            output = getattr(queue, action)(args["id"])
        elif action == "reconcile":
            output = queue.reconcile(args.pop("id"), **args)
        else:
            output = queue.control(args.pop("id"), action, **args)
        print(json.dumps(output, ensure_ascii=False))
        return 0
    except (ValueError, OSError, sqlite3.Error, RecursionError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(json.dumps({"error": reason}, ensure_ascii=False), file=sys.stderr)
        return 2
