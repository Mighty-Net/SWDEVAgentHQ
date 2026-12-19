"""獨立 CLI 回歸。於候選提交根目錄執行 python3 -m unittest -v qa.test_queue。"""
import concurrent.futures
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


class QueueProbe(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="hq001-qa-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.cli = [sys.executable, "-m", "agenthq", "--home", temp.name]
        self.call("project", "sample", "--adapter", "fake", "--limit", "1")

    def call(self, *args, reject=False):
        p = subprocess.run([*self.cli, *args], capture_output=True, text=True, timeout=40)
        if reject:
            self.assertNotEqual(p.returncode, 0, args)
            return
        self.assertEqual(p.returncode, 0, (args, p.stderr[-500:]))
        if args[0] in {"show", "history", "effects", "incidents", "list"}:
            return json.loads(p.stdout)

    def submit(self, name, *args):
        self.call("submit", "--id", name, "--project", "sample", "--goal", "合成測試",
                  "--scope", "sandbox", "--criteria", "產物可核對", "--authorize",
                  "--approval", "auto", "--ttl", "300", *args)

    def state(self, name, expected):
        job = self.call("show", name)
        self.assertEqual(job["state"], expected, name)
        return job

    def test_empty_and_authorization(self):
        self.call("worker", "--once")
        self.assertEqual(self.call("list"), [])
        data = self.home / "input.json"
        fields = dict(project="sample", id="JSON-1", goal="文字輸入", scope="sample",
                      criteria="可驗證", approval="auto", ttl=300)
        for value in (False, "false"):
            data.write_text(json.dumps(dict(fields, authorize=value)))
            self.call("submit", "--json", str(data), reject=True)
        data.write_text(json.dumps(dict(fields, authorize=True)))
        self.call("submit", "--json", str(data))
        self.call("worker", "--drain")
        self.state("JSON-1", "accepted")
        with closing(sqlite3.connect(self.home / "queue.sqlite3")) as db:
            self.assertEqual(db.execute("pragma journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("select id,state from jobs").fetchall(),
                             [("JSON-1", "accepted")])

    def test_expired(self):
        self.call("submit", "--id", "EXP", "--project", "sample", "--goal", "合成",
                  "--scope", "sandbox", "--criteria", "過期不執行", "--authorize", "--ttl", "1")
        time.sleep(1.1)
        self.call("worker", "--once")
        self.state("EXP", "expired")
        events = [e["event"] for e in self.call("history", "EXP")]
        self.assertNotIn("claimed", events)

    def test_controls(self):
        self.submit("BASE")
        self.submit("DEP", "--depends", "BASE", "--priority", "9")
        self.submit("HOLD")
        self.call("pause", "HOLD")
        self.submit("FAST")
        self.call("priority", "FAST", "5")
        self.call("worker", "--once")
        self.assertNotEqual(self.state("FAST", "queued")["stage"], "plan")
        self.assertEqual(self.state("DEP", "queued")["stage"], "plan")
        self.call("cancel", "FAST")
        self.call("worker", "--drain")
        self.state("BASE", "accepted")
        self.state("DEP", "accepted")
        self.state("FAST", "cancelled")
        self.state("HOLD", "paused")
        self.call("resume", "HOLD")
        self.call("worker", "--drain")
        self.state("HOLD", "accepted")

    def test_restart(self):
        self.submit("SLOW", "--scenario", "slow", "--priority", "5")
        self.submit("OTHER")
        proc = subprocess.Popen([*self.cli, "worker", "--once", "--lease", "2"],
                                stdout=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                job = self.call("show", "SLOW")
                if job["state"] == "running":
                    break
                time.sleep(.05)
            self.assertEqual(job["state"], "running")
            self.call("worker", "--once")
            self.assertEqual(self.state("OTHER", "queued")["stage"], "plan")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        lost = self.state("SLOW", "running")
        with closing(sqlite3.connect((self.home / "queue.sqlite3").as_uri() + "?mode=ro",
                                     uri=True)) as db:
            token = db.execute("SELECT token FROM jobs WHERE id='SLOW'").fetchone()[0]
            self.assertTrue(bool(token))
            self.call("worker", "--once")
            self.state("SLOW", "running")
            unchanged = db.execute("SELECT token=? FROM jobs WHERE id='SLOW'", (token,))
            self.assertEqual(unchanged.fetchone()[0], 1)
        remaining = lost["lease_until"] - time.time()
        self.assertLess(remaining, 6)
        time.sleep(max(0, remaining + .2))
        self.call("worker", "--drain")
        self.state("SLOW", "accepted")
        self.state("OTHER", "accepted")

    def test_manual(self):
        self.call("submit", "--id", "REVIEW", "--project", "sample", "--goal", "合成",
                  "--scope", "sandbox", "--criteria", "驗明版本", "--authorize",
                  "--approval", "manual", "--ttl", "300")
        self.call("worker", "--drain")
        job = self.state("REVIEW", "review")
        self.call("approve", "REVIEW", "--version", "0"*64, "--evidence", "錯版", reject=True)
        self.state("REVIEW", "review")
        self.call("approve", "REVIEW", "--version", job["version"], "--evidence", "同版核對")
        self.call("worker", "--drain")
        self.state("REVIEW", "accepted")

    def test_concurrent_submit_and_unknown(self):
        args = ("DUP", "--notify", "unknown")
        with concurrent.futures.ThreadPoolExecutor(3) as executor:
            futures = [executor.submit(self.submit, *args) for _ in range(3)]
            for future in futures:
                future.result()
        self.assertEqual(len(self.call("list")), 1)
        self.call("submit", "--id", "DUP", "--project", "sample", "--goal", "其他內容",
                  "--scope", "sandbox", "--criteria", "驗證", "--authorize", "--ttl", "300",
                  reject=True)
        self.call("worker", "--drain")
        effects = self.call("effects", "DUP")
        self.assertEqual(sum(e["state"] == "unknown" for e in effects), 1)
        self.submit(*args)
        self.call("worker", "--drain")
        self.assertEqual(self.call("effects", "DUP"), effects)
        events = [e["event"] for e in self.call("history", "DUP")]
        self.assertEqual(events.count("submitted"), 1)

    def test_incidents(self):
        for scenario, rounds in [("build-fail", 1), ("fail", 2), ("blocked", 2),
                                 ("fail3", 3), ("blocked3", 3)]:
            with self.subTest(scenario=scenario):
                name = scenario.upper()
                self.submit(name, "--scenario", scenario)
                self.call("worker", "--drain")
                job = self.state(name, "escalated" if rounds == 3 else "accepted")
                self.assertEqual(job["qa_round"], rounds)
                incidents = self.call("incidents", name)
                self.assertTrue(incidents)
                for incident in incidents:
                    self.assertIn(incident["severity"], ["P0", "P1", "P2", "P3"])
                    for key in ("owner", "cause", "evidence", "collaboration", "decision"):
                        self.assertTrue(incident[key], key)
                    if rounds < 3:
                        self.assertTrue(incident["fix"])
                        self.assertTrue(incident["retest"])
                history = self.call("history", name)
                claims = [e for e in history if e["event"] == "claimed"]
                stages = [e["stage"] for e in claims]
                versions = [e["version"] for e in claims if e["stage"] == "qa"]
                self.assertEqual(len(versions), rounds)
                self.assertTrue(all(versions))
                if scenario.startswith("fail"):
                    self.assertEqual(len(set(versions)), rounds)
                if scenario.startswith("blocked"):
                    self.assertEqual(len(set(versions)), 1)
                    self.assertEqual(stages.count("supplement"), rounds - 1)
                if scenario == "build-fail":
                    self.assertEqual([s for s in stages if s in {"build", "devops", "qa"}],
                                     ["build", "devops", "build", "qa"])
                if rounds == 3:
                    self.call("worker", "--once")
                    self.assertEqual(self.call("history", name), history)
