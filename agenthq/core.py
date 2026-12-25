"""SWDEVAgentHQ private queue. All scheduling decisions use a short SQLite write transaction."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path


SCENARIOS = ("pass", "slow", "fail", "blocked", "build-fail", "fail3", "blocked3")
ROLES = {
    "plan": "qa", "develop": "developer", "review": "reviewer", "build": "devops",
    "qa": "qa", "approve": "manager", "supplement": "qa", "devops": "devops",
    "notify": "manager",
}
NEXT = {"plan": "develop", "develop": "review", "review": "build", "build": "qa", "qa": "approve"}
TERMINAL = {"accepted", "escalated", "cancelled", "expired"}
ERROR_CODES = {
    "codex_timeout", "codex_unavailable", "codex_invalid_output", "codex_failed",
    "invalid_input", "build_mismatch", "invalid_result", "duplicate_session",
    "unchanged_product", "duplicate_supplement", "step_timeout", "version_mismatch",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
    name TEXT PRIMARY KEY, adapter TEXT, capacity INTEGER, allow_notify INTEGER
);
CREATE TABLE IF NOT EXISTS jobs(
    id TEXT PRIMARY KEY, project TEXT REFERENCES projects(name), request TEXT,
    goal TEXT, scope TEXT, criteria TEXT, adapter TEXT, format TEXT, approval TEXT,
    notify TEXT, scenario TEXT, created REAL, deadline REAL, timeout INTEGER,
    priority INTEGER, state TEXT DEFAULT 'queued', stage TEXT DEFAULT 'plan',
    version TEXT DEFAULT '', round INTEGER DEFAULT 0, qa_round INTEGER DEFAULT 0,
    token TEXT, lease_until REAL DEFAULT 0, retry_stage TEXT, faults INTEGER DEFAULT 0,
    attempts INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dependencies(
    id TEXT REFERENCES jobs(id), dependency TEXT REFERENCES jobs(id), PRIMARY KEY(id, dependency)
);
CREATE TABLE IF NOT EXISTS history(
    seq INTEGER PRIMARY KEY, id TEXT REFERENCES jobs(id), time REAL, event TEXT,
    stage TEXT, state TEXT, round INTEGER, qa_round INTEGER, version TEXT, details TEXT
);
CREATE TABLE IF NOT EXISTS results(
    seq INTEGER PRIMARY KEY REFERENCES history(seq), session TEXT UNIQUE, artifact TEXT
);
CREATE TABLE IF NOT EXISTS incidents(
    number INTEGER PRIMARY KEY, id TEXT REFERENCES jobs(id), time REAL, stage TEXT,
    version TEXT, severity TEXT, cause TEXT, evidence TEXT, owner TEXT, collaboration TEXT,
    decision TEXT, fix TEXT DEFAULT '', retest TEXT DEFAULT '', state TEXT DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS effects(
    id TEXT REFERENCES jobs(id), kind TEXT, state TEXT, time REAL,
    PRIMARY KEY(id, kind)
);
CREATE INDEX IF NOT EXISTS history_job ON history(id, seq);
CREATE INDEX IF NOT EXISTS incidents_job ON incidents(id, number);
CREATE INDEX IF NOT EXISTS ready ON jobs(state, priority DESC, created);
"""


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _identifier(value):
    _check(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value),
           "識別字僅限 1–80 個英數字、點、底線、連字號，首字需為英數字")
    return value


def _integer(value, lo, hi):
    _check(type(value) is int and lo <= value <= hi, f"需為 {lo}–{hi} 的整數")
    return value


def _text(value, limit=8192):
    _check(isinstance(value, str) and value.strip() and len(value.encode()) <= limit
           and "\x00" not in value, f"文字必填且最多 {limit} bytes")
    return value


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _job(db, job_id):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    _check(row, "無此任務")
    return dict(row)


def _event(db, job, event, **details):
    return db.execute(
        "INSERT INTO history(id,time,event,stage,state,round,qa_round,version,details) "
        "VALUES(:id,:time,:event,:stage,:state,:round,:qa_round,:version,:details)",
        dict(job, time=time.time(), event=event, details=_json(details))
    ).lastrowid


def _change(db, job, **changes):
    # Column names come only from internal keyword arguments.
    fields = ",".join(f"{key}=?" for key in changes)
    db.execute(f"UPDATE jobs SET {fields} WHERE id=?", (*changes.values(), job["id"]))
    job.update(changes)


def _incident(db, job, severity, cause, evidence, owner, decision, fix="", stage=None):
    stage = stage or job["stage"]
    collaboration = f"{ROLES[stage]} → manager → {owner} → {ROLES[stage]}"
    number = db.execute(
        "INSERT INTO incidents(id,time,stage,version,severity,cause,evidence,owner,"
        "collaboration,decision,fix) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (job["id"], time.time(), stage, job["version"], severity, cause, evidence,
         owner, collaboration, decision, fix)
    ).lastrowid
    _event(db, job, "incident", number=number, severity=severity, owner=owner, decision=decision)
    return number


def _terminal(db, job, state):
    _change(db, job, state=state)
    _event(db, job, state)
    if state in ("accepted", "escalated") and job["notify"] != "none":
        db.execute("INSERT INTO effects VALUES(?, 'notify', 'pending', ?)", (job["id"], time.time()))


def _context(db, job_id):
    version = _job(db, job_id)["version"]
    context = {}
    for row in db.execute(
        "SELECT seq,stage,details,version,qa_round,artifact FROM history JOIN results USING(seq) "
        "WHERE id=? AND (stage='plan' OR version=?) ORDER BY seq", (job_id, version)
    ):
        context[row["stage"]] = dict(json.loads(row["details"]), version=row["version"],
                                     artifact=row["artifact"], seq=row["seq"], qa_round=row["qa_round"])
    # A manager's return invalidates even a same-version PASS until the next QA result.
    qa = context.get("qa")
    approval = context.get("approve")
    if qa:
        if approval and approval["seq"] < qa["seq"]:
            del context["approve"]
        elif (approval and approval["verdict"] != "PASS") or db.execute(
            "SELECT 1 FROM history WHERE id=? AND seq>? AND event='returned'", (job_id, qa["seq"])
        ).fetchone():
            del context["qa"]
    incident = db.execute("SELECT * FROM incidents WHERE id=? AND version=? AND state='open' "
                          "ORDER BY number DESC LIMIT 1", (job_id, version)).fetchone()
    if incident:
        context["_incident"] = dict(incident)
    regressions = db.execute(
        "SELECT number,stage,version,cause,evidence,state FROM incidents WHERE id=? AND version!=? "
        "AND cause IN ('product_defect','build_defect') ORDER BY number", (job_id, version)
    ).fetchall()
    if regressions:
        context["_regressions"] = [dict(row) for row in regressions]
    return context


def _failed_checks(db, job):
    checks = db.execute("SELECT details FROM history WHERE id=? AND stage=? AND event='result'",
                        (job["id"], job["stage"]))
    return sum(json.loads(row[0])["verdict"] != "PASS" for row in checks)


class Queue:
    def __init__(self, home: Path | None = None):
        self.home = Path(home or Path.home() / ".local/share/agenthq-v2").absolute()
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.home / "queue.sqlite3"
        try:
            self.path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            _check(self.path.is_file() and not self.path.is_symlink(), "資料庫需為一般檔案")
        with self._connection() as db:
            _check(db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal", "需支援 SQLite WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def _connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        finally:
            db.close()  # rollback on exceptions

    def project(self, name, adapter="fake", limit=1, allow_notify=False):
        _identifier(name)
        _check(adapter in ("fake", "codex") and type(allow_notify) is bool, "專案設定無效")
        config = (name, adapter, _integer(limit, 1, 3), int(allow_notify))
        with self._connection(True) as db:
            db.execute("INSERT OR IGNORE INTO projects VALUES(?,?,?,?)", config)
            row = db.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
            _check(tuple(row) == config, "已註冊專案，禁止更改既有授權")
            return dict(row)

    def submit(self, *, id, project, goal, scope, criteria, authorize, ttl,
               priority=0, depends=(), notify="none", scenario="pass", approval="auto",
               format="text", timeout=300):
        _check(authorize is True, "缺少明確執行授權")
        _identifier(id)
        _identifier(project)
        for field in (goal, scope, criteria):
            _text(field)
        _integer(ttl, 1, 31 * 86400)
        _integer(priority, -100, 100)
        _integer(timeout, 1, 3600)
        _check(isinstance(depends, (list, tuple)) and len(depends) <= 100, "相依性須為至多 100 個 ID")
        depends = sorted({_identifier(dep) for dep in depends})
        _check(id not in depends, "任務不可相依自身")
        _check(notify in ("none", "fake", "unknown", "agent-notify") and scenario in SCENARIOS
               and approval in ("manual", "auto") and format in ("text", "python", "json"),
               "不支援的任務設定")
        request = dict(id=id, project=project, goal=goal, scope=scope, criteria=criteria,
                       authorize=True, ttl=ttl, priority=priority, depends=depends, notify=notify,
                       scenario=scenario, approval=approval, format=format, timeout=timeout)
        with self._connection(True) as db:
            config = db.execute("SELECT * FROM projects WHERE name=?", (project,)).fetchone()
            _check(config, "專案尚未註冊")
            _check(notify != "agent-notify" or (config["allow_notify"] and config["adapter"] == "codex"),
                   "專案未開放正式通知")
            _check(config["adapter"] == "fake" or scenario == "pass", "真實執行器不接受故障情境")
            previous = db.execute("SELECT request FROM jobs WHERE id=?", (id,)).fetchone()
            if previous:
                _check(previous[0] == _json(request), "同 ID 的任務內容不同")
            else:
                for dep in depends:
                    _job(db, dep)  # only previously submitted jobs can be dependencies
                now = time.time()
                db.execute(
                    "INSERT INTO jobs(id,project,request,goal,scope,criteria,adapter,format,approval,"
                    "notify,scenario,created,deadline,timeout,priority) VALUES(:id,:project,:request,"
                    ":goal,:scope,:criteria,:adapter,:format,:approval,:notify,:scenario,:created,"
                    ":deadline,:timeout,:priority)",
                    dict(request, adapter=config["adapter"], created=now, deadline=now + ttl,
                         request=_json(request))
                )
                db.executemany("INSERT INTO dependencies VALUES(?,?)", [(id, dep) for dep in depends])
                _event(db, _job(db, id), "submitted", authorize=True, depends=depends, ttl=ttl)
        return self.show(id)

    def show(self, job_id):
        with self._connection() as db:
            job = _job(db, job_id)
            request = json.loads(job.pop("request"))
            job.update(depends=request["depends"], authorize=request["authorize"])
            job.pop("token")
            return job

    def jobs(self):
        with self._connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,project,state,stage,priority,created,deadline,version,round,qa_round "
                "FROM jobs ORDER BY priority DESC,created")]

    def _rows(self, job_id, query):
        with self._connection() as db:
            _job(db, job_id)
            return [dict(row) for row in db.execute(query, (job_id,))]

    def history(self, job_id):
        rows = self._rows(job_id, "SELECT * FROM history WHERE id=? ORDER BY seq")
        for row in rows:
            row["details"] = json.loads(row["details"])
        return rows

    def incidents(self, job_id):
        return self._rows(job_id, "SELECT * FROM incidents WHERE id=? ORDER BY number")

    def effects(self, job_id):
        return self._rows(job_id, "SELECT * FROM effects WHERE id=? ORDER BY kind")

    def context(self, job_id):
        with self._connection() as db:
            db.execute("BEGIN")
            return _context(db, job_id)

    def control(self, job_id, action, *, priority=None, version=None, evidence=None,
                reason=None, qa_round=None):
        with self._connection(True) as db:
            job = _job(db, job_id)
            state = job["state"]
            _check(state not in TERMINAL and job["deadline"] > time.time(), "任務已結束或逾期")
            if action == "pause":
                _check(state != "paused", "任務已暫停")
                _change(db, job, state="paused")
                _event(db, job, "paused")
            elif action == "resume":
                _check(state == "paused", "任務未暫停")
                manual = job["stage"] == "approve" and job["approval"] == "manual"
                active = job["token"] and job["lease_until"] > time.time()
                _change(db, job, state="review" if manual else ("running" if active else "queued"))
                _event(db, job, "resumed")
            elif action == "cancel":
                _terminal(db, job, "cancelled")
            elif action == "priority":
                _change(db, job, priority=_integer(priority, -100, 100))
                _event(db, job, "priority", priority=priority)
            elif action in ("approve", "return"):
                _check(state == "review" and job["stage"] == "approve" and job["approval"] == "manual"
                       and job["version"] == version, "需同版 QA 通過並等待主管審查")
                _text(evidence)
                if action == "return" or qa_round is not None or db.execute(
                    "SELECT 1 FROM history WHERE id=? AND version=? AND event='returned'",
                    (job_id, version)
                ).fetchone():
                    _check(_integer(qa_round, 1, 3) == job["qa_round"], "主管決定的 QA 輪次不符")
                context = _context(db, job_id)
                qa = context.get("qa", {})
                _check(qa.get("verdict") == "PASS" and qa["qa_round"] == job["qa_round"]
                       and all(context.get(s, {}).get("verdict") == "PASS"
                               for s in ("develop", "review", "build"))
                       and hashlib.sha256(context["develop"]["artifact"].encode()).hexdigest() == version,
                       "產物或同輪驗證不符")
                if action == "return":
                    _check(reason in ("defect", "evidence"), "退件需指定缺陷或證據不足")
                    verdict = "FAIL" if reason == "defect" else "BLOCKED"
                    seq = _event(db, job, "returned", actor="manager", reason=reason, evidence=evidence)
                else:
                    _check(reason is None, "核准不接受退件原因")
                    verdict = "PASS"
                    seq = _event(db, job, "approved", actor="manager", evidence=evidence)
                self._record_retest(db, job, seq, verdict)
                self._route(db, job, verdict, evidence)
            else:
                raise ValueError("未支援的動作")
        return self.show(job_id)

    def claim(self, lease=30):
        """Return one fenced attempt. No lock is held during model or tool calls."""
        _integer(lease, 2, 3600)
        with self._connection(True) as db:
            now = time.time()
            for row in db.execute(
                "SELECT * FROM jobs WHERE state IN ('running','queued','review','paused') "
                "AND deadline<=?", (now,)
            ).fetchall():
                _terminal(db, dict(row), "expired")

            # A failed prerequisite cannot be resubmitted under the same ID.
            blocked = db.execute("""
                WITH RECURSIVE blocked(id) AS (
                    SELECT id FROM jobs WHERE state IN ('expired','cancelled','escalated')
                    UNION
                    SELECT d.id FROM dependencies d JOIN blocked b ON d.dependency=b.id
                )
                SELECT * FROM jobs WHERE state='queued' AND id IN blocked
            """).fetchall()
            for row in blocked:
                job = dict(row)
                _incident(db, job, "P2", "dependency_failed", "相依任務未獲核准",
                          "manager", "停止並核對相依任務")
                _terminal(db, job, "escalated")

            row = db.execute("""
                SELECT j.* FROM jobs j JOIN projects p ON p.name=j.project
                WHERE j.state IN ('queued','running') AND j.lease_until<=:now
                  AND (SELECT count(*) FROM jobs WHERE lease_until>:now)<3
                  AND (SELECT count(*) FROM jobs WHERE project=j.project
                       AND lease_until>:now)<p.capacity
                  AND NOT EXISTS (
                    SELECT 1 FROM dependencies d JOIN jobs parent ON d.dependency=parent.id
                    WHERE d.id=j.id AND parent.state!='accepted')
                ORDER BY j.priority DESC,j.created,j.id LIMIT 1
            """, {"now": now}).fetchone()
            if not row:
                if blocked:
                    return {"id": blocked[0]["id"], "state": "escalated"}
                return None
            job = dict(row)
            if job["attempts"] >= 40:
                _incident(db, job, "P1", "budget", "40 次步驟上限", "manager", "停止派工")
                _terminal(db, job, "escalated")
                return {"id": job["id"], "state": job["state"]}
            recovery = job["state"] == "running"
            if recovery:
                self._fault(db, job, "lease_expired", "原工作租約已逾時", recover=True)
                if job["state"] in TERMINAL:
                    return {"id": job["id"], "state": job["state"]}
            _change(db, job, state="running", token=secrets.token_hex(16),
                    attempts=job["attempts"] + 1, lease_until=now + lease)
            _event(db, job, "reclaimed" if recovery else "claimed", attempt=job["attempts"],
                   owner=ROLES[job["stage"]], lease_until=job["lease_until"])
            return job

    def renew(self, job, lease):
        with self._connection(True) as db:
            now = time.time()
            updated = db.execute(
                "UPDATE jobs SET lease_until=? WHERE id=? AND token=? AND lease_until>? "
                "AND deadline>? AND state IN ('running','paused')",
                (now + lease, job["id"], job["token"], now, now)
            )
            return updated.rowcount == 1

    @staticmethod
    def _fault(db, job, code, evidence, recover=False):
        """Infrastructure faults never consume a QA verdict."""
        _change(db, job, faults=job["faults"] + 1)
        exhausted = job["faults"] >= 3 or job["attempts"] >= 40
        if exhausted:
            _incident(db, job, "P1", code, evidence, "manager", "執行故障已達上限，停止")
            _terminal(db, job, "escalated")
        elif recover:
            _incident(db, job, "P2", code, evidence, "devops", "只重領未完成步驟", "替換過期租約")
        else:
            _incident(db, job, "P1", code, evidence, "devops", "交 DevOps 診斷，限次續跑")
            if job["stage"] != "devops":
                _change(db, job, retry_stage=job["stage"], stage="devops")
            _change(db, job, state="queued")

    @staticmethod
    def _validate(db, job, result):
        if not isinstance(result, dict) or set(result) != {"verdict", "session", "evidence", "artifact"}:
            raise RuntimeError("invalid_result")
        if (result["verdict"] not in ("PASS", "BLOCKED", "FAIL")
                or not isinstance(result["session"], str) or not result["session"].strip()
                or len(result["session"]) > 160
                or not isinstance(result["evidence"], str) or not result["evidence"].strip()
                or len(result["evidence"].encode()) > 16384
                or not isinstance(result["artifact"], str)
                or len(result["artifact"].encode()) > 131072):
            raise RuntimeError("invalid_result")
        if db.execute("SELECT 1 FROM results WHERE session=?", (result["session"],)).fetchone():
            raise RuntimeError("duplicate_session")
        stage = job["stage"]
        if stage == "develop" and result["verdict"] == "PASS":
            if not result["artifact"].strip():
                raise RuntimeError("invalid_result")
            digest = hashlib.sha256(result["artifact"].encode()).hexdigest()
            if db.execute("SELECT 1 FROM history WHERE id=? AND version=? AND event='result'",
                          (job["id"], digest)).fetchone():
                raise RuntimeError("unchanged_product")
            _change(db, job, version=digest, round=job["round"] + 1)
        if stage == "supplement" and result["verdict"] == "PASS":
            for previous in db.execute(
                "SELECT details FROM history WHERE id=? AND event IN ('result','returned') AND version=?",
                (job["id"], job["version"])
            ):
                if json.loads(previous[0])["evidence"].strip() == result["evidence"].strip():
                    raise RuntimeError("duplicate_supplement")

    @staticmethod
    def _record_response(db, job, result, workspace):
        stage = job["stage"]
        verdict = result["verdict"]
        if stage == "qa":
            _change(db, job, qa_round=job["qa_round"] + 1)
        seq = _event(db, job, "result", verdict=verdict, session=result["session"],
                     evidence=result["evidence"], workspace=workspace, role=ROLES[stage],
                     adapter=job["adapter"])
        db.execute("INSERT INTO results VALUES(?,?,?)", (seq, result["session"], result["artifact"]))
        if verdict == "PASS" and stage in ("develop", "devops", "supplement"):
            fix = f"#{seq} {stage} {result['evidence']}"
            db.execute("UPDATE incidents SET fix=? WHERE id=? AND state='open' AND owner=? AND fix=''",
                       (fix, job["id"], ROLES[stage]))
        Queue._record_retest(db, job, seq, verdict)

    @staticmethod
    def _record_retest(db, job, seq, verdict):
        stage = job["stage"]
        # Report negative retests too. Every failed retest gets its own linked incident.
        retest = f"#{seq} {stage} {verdict} {job['version']}"
        db.execute(
            "UPDATE incidents SET retest=?,state=? WHERE id=? AND state='open' AND stage=? "
            "AND fix!=''", (retest, "closed" if verdict == "PASS" else "failed", job["id"], stage)
        )

    @staticmethod
    def _route(db, job, verdict, evidence):
        stage = job["stage"]
        if verdict == "PASS":
            if stage == "approve":
                _terminal(db, job, "accepted")
                return
            if stage == "devops":
                target = job["retry_stage"]
                _change(db, job, retry_stage=None)
            elif stage == "supplement":
                # A DevOps retry of the supplement must not erase the original handoff.
                source = db.execute(
                    "SELECT stage FROM incidents WHERE id=? AND cause='missing_evidence' "
                    "AND state='open' ORDER BY number DESC LIMIT 1", (job["id"],)
                ).fetchone()[0]
                target = "review" if source == "review" else "qa"
            else:
                target = NEXT[stage]
        elif job["qa_round"] >= 3 or job["round"] >= 5 or job["attempts"] >= 40:
            _incident(db, job, "P0", verdict, evidence, "manager", "已達輪次上限，停止發布")
            _terminal(db, job, "escalated")
            return
        elif stage in ("build", "review") and _failed_checks(db, job) >= 3:
            _incident(db, job, "P1", stage + "_limit", evidence, "manager", "同階段三次未通過，停止")
            _terminal(db, job, "escalated")
            return
        elif stage == "build":
            _incident(db, job, "P1", "build_" + verdict, evidence, "devops", "檢查建置與環境後重驗")
            _change(db, job, retry_stage="build")
            target = "devops"
        elif stage == "devops" and verdict == "FAIL" and job["retry_stage"] == "build":
            _incident(db, job, "P2", "build_defect", evidence, "developer", "修正產品後重新建置",
                      stage="build")
            db.execute("UPDATE incidents SET fix=? WHERE id=? AND stage='build' AND state='open' "
                       "AND owner='devops' AND fix=''", ("DevOps 轉交工程修正 " + evidence, job["id"]))
            _change(db, job, retry_stage=None)
            target = "develop"
        elif stage in ("qa", "review", "approve"):
            if verdict == "FAIL":
                _incident(db, job, "P2", "product_defect", evidence, "developer", "退回原工程角色交新版")
                target = "develop"
            else:
                _incident(db, job, "P3", "missing_evidence", evidence, "qa", "同版補件並獨立重驗")
                target = "supplement"
        else:
            _incident(db, job, "P1", verdict, evidence, "manager", "無可自動執行的補救，請主管核對")
            _terminal(db, job, "escalated")
            return
        manual = target == "approve" and job["approval"] == "manual"
        _change(db, job, stage=target, state="review" if manual else "queued")
        _event(db, job, "awaiting_approval" if manual else "scheduled", owner=ROLES[target])

    def finish(self, attempt, workspace, result=None, error=None):
        with self._connection(True) as db:
            job = _job(db, attempt["id"])
            now = time.time()
            if (not job["token"] or job["lease_until"] <= now
                    or any(job[k] != attempt.get(k) for k in ("token", "version", "stage", "qa_round"))):
                return False
            _change(db, job, token=None, lease_until=0)
            if job["state"] != "running":
                _event(db, job, "discarded", workspace=workspace)
                return False
            if job["deadline"] <= now:
                _terminal(db, job, "expired")
                return False
            if not error:
                try:
                    self._validate(db, job, result)
                except RuntimeError as exc:
                    error = str(exc)
                except UnicodeError:
                    error = "invalid_result"
            if error:
                code = error if error in ERROR_CODES else "adapter_error"
                _event(db, job, "error", code=code, workspace=workspace)
                self._fault(db, job, code, f"{code} ({workspace})")
            else:
                self._record_response(db, job, result, workspace)
                self._route(db, job, result["verdict"], result["evidence"])
            return True

    def dispatch(self):
        # The durable unknown state is intentional. A crash on either side of an
        # external call cannot establish whether the remote accepted the request.
        with self._connection(True) as db:
            row = db.execute("SELECT id FROM effects WHERE state='pending' ORDER BY time LIMIT 1").fetchone()
            if not row:
                return None
            job = _job(db, row[0])
            job_id, mode = job["id"], job["notify"]
            if job["deadline"] <= time.time():
                db.execute("UPDATE effects SET state='expired',time=? WHERE id=?", (time.time(), job_id))
                _event(db, job, "notification", status="expired")
                return job_id
            db.execute("UPDATE effects SET state='unknown',time=? WHERE id=?", (time.time(), job_id))
            _event(db, job, "notification_intent", mode=mode)
        status = "simulated" if mode == "fake" else "unknown"
        if mode == "agent-notify":
            from . import adapters
            try:
                if adapters.notify(job, mode) == "accepted":
                    status = "accepted"
            except Exception:
                status = "unknown"
        with self._connection(True) as db:
            changed = db.execute("UPDATE effects SET state=?,time=? WHERE id=? AND state='unknown'",
                                 (status, time.time(), job_id))
            if changed.rowcount:
                _event(db, job, "notification", status=status)
                if status == "unknown":
                    _incident(db, job, "P2", "notification_unknown", "無法確認是否已受理",
                              "manager", "核對外部紀錄，不自動重送", stage="notify")
        return job_id

    def reconcile(self, job_id, result, evidence):
        _check(result in ("accepted", "failed"), "核對結果無效")
        _text(evidence)
        with self._connection(True) as db:
            job = _job(db, job_id)
            changed = db.execute("UPDATE effects SET state=?, time=? WHERE id=? AND state='unknown'",
                                 (result, time.time(), job_id))
            _check(changed.rowcount, "沒有待核對通知")
            _event(db, job, "reconciled", result=result, evidence=evidence)
            db.execute("UPDATE incidents SET state='closed',fix=?,retest=? WHERE id=? "
                       "AND stage='notify' AND state='open'", (evidence, result, job_id))
        return self.effects(job_id)

    def run_once(self, lease=30):
        job_id = self.dispatch()
        if job_id:
            return job_id
        job = self.claim(lease)
        if not job:
            return None
        if job["state"] in TERMINAL:
            return job["id"]

        stop = threading.Event()

        def heartbeat():
            while not stop.wait(lease / 3):
                try:
                    if not self.renew(job, lease):
                        break
                except sqlite3.Error:
                    break  # finish always checks the fence, even on a failed renewal

        pulse = threading.Thread(target=heartbeat, daemon=True)
        pulse.start()
        relative = Path("runs") / job["project"] / job["id"] / f"{job['attempts']:03}-{job['stage']}"
        workspace = self.home / relative
        result = error = None
        try:
            workspace.mkdir(mode=0o700, parents=True)
            context = self.context(job["id"])
            stage = job["stage"]
            if job["version"]:
                digest = hashlib.sha256(context["develop"]["artifact"].encode()).hexdigest()
                if digest != job["version"]:
                    raise RuntimeError("version_mismatch")
            timeout = min(job["timeout"], max(1, int(job["deadline"] - time.time())))
            if job["adapter"] == "codex":
                from .adapters import execute
            else:
                execute = _fake
            result = execute(stage, job, context, workspace, timeout)
        except Exception as exc:
            error = str(exc) if isinstance(exc, RuntimeError) and str(exc) in ERROR_CODES else "adapter_error"
        finally:
            stop.set()
            pulse.join()
        self.finish(job, str(relative), result, error)
        return job["id"]


def _fake(stage, job, context, workspace, timeout):
    """Synthetic, inert fixtures. No model, shell or project files are accessed."""
    scenario = job["scenario"]
    verdict = "PASS"
    artifact = ""
    if stage == "plan":
        artifact = "synthetic QA plan"
        if scenario == "slow" and job["attempts"] == 1:
            time.sleep(min(5, timeout))
            if timeout < 5:
                raise RuntimeError("step_timeout")
    if stage == "develop":
        artifact = _json({"revision": job["round"] + 1, "fixture": job["id"]})
    if stage == "build" and scenario == "build-fail" and "devops" not in context:
        verdict = "FAIL"
    if stage == "qa" and (job["qa_round"] == 0 or scenario.endswith("3")):
        if scenario in ("fail", "fail3"):
            verdict = "FAIL"
        elif scenario in ("blocked", "blocked3"):
            verdict = "BLOCKED"
    evidence = f"synthetic {stage} {verdict} attempt={job['attempts']}"
    return dict(verdict=verdict, artifact=artifact, evidence=evidence,
                session=f"fake-{job['id']}-{job['attempts']}-{stage}")
