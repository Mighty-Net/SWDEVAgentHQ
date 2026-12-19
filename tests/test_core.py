"""Self-checks use private temporary homes and synthetic data only."""
import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agenthq.cli import main
from agenthq.core import Queue, _fake


class QueueCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="agenthq-v2-core-")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.q = Queue(self.home)
        self.q.project("demo")
        self.request = dict(project="demo", authorize=True, ttl=600, goal="合成",
                            scope="測試目錄", criteria="符合合成規格")

    def submit(self, name="x", **overrides):
        return self.q.submit(id=name, **dict(self.request, **overrides))

    def drain(self):
        for _ in range(50):
            if self.q.run_once() is None:
                return
        self.fail("worker did not go idle")

    def results(self, name="x"):
        return [e for e in self.q.history(name) if e["event"] == "result"]

    def test_input_validation(self):
        for options in (dict(authorize="true"), dict(authorize=1), dict(ttl=False),
                        dict(depends=["missing"]), dict(project="other"), dict(scope=" "),
                        dict(criteria=""), dict(priority=101), dict(scenario="script"),
                        dict(notify="agent-notify"), dict(depends=["x"])):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.submit(**options)
        with self.assertRaises(ValueError):
            self.submit("../bad")
        with self.assertRaises(ValueError):
            self.q.project("demo", adapter="codex")
        self.assertEqual(self.q.jobs(), [])

    def test_cli_json_strict_and_no_shell(self):
        source = self.home / "input.json"
        marker = self.home / "unexpected"
        data = dict(self.request, id="x", goal=f"touch {marker}")
        argv = ["--home", str(self.home), "submit", "--json", str(source)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for raw in (json.dumps(dict(data, command="echo")),
                        '{"authorize":false,' + json.dumps(data)[1:],
                        json.dumps(dict(data, authorize=False)), "[]"):
                source.write_text(raw)
                self.assertEqual(main(argv), 2)
            source.write_text(json.dumps(data))
            self.assertEqual(main(argv + ["--authorize"]), 2)
            self.assertEqual(main(argv), 0)
            self.assertEqual(main(["--home", str(self.home), "worker", "--drain"]), 0)
        self.assertFalse(marker.exists())
        self.assertEqual(self.q.show("x")["state"], "accepted")

    def test_wal_dedup_and_competing_workers(self):
        self.assertEqual(self.q.path.stat().st_mode & 0o077, 0)
        with contextlib.closing(sqlite3.connect(self.q.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        with ThreadPoolExecutor(6) as pool:
            jobs = list(pool.map(lambda _: self.submit(), range(8)))
            claims = list(pool.map(lambda _: self.q.claim(), range(8)))
        self.assertEqual(len(set(j["deadline"] for j in jobs)), 1)
        self.assertEqual(sum(bool(job) for job in claims), 1)
        with self.assertRaises(ValueError):
            self.submit(ttl=10)
        self.assertEqual([e["event"] for e in self.q.history("x")], ["submitted", "claimed"])

    def test_global_and_project_capacity(self):
        self.q.project("other", limit=3)
        self.submit("a", priority=5)
        self.submit("b", priority=4)
        for name in ("c", "d", "e"):
            self.submit(name, project="other")
        self.assertEqual([self.q.claim()["id"] for _ in range(3)], ["a", "c", "d"])
        self.assertIsNone(self.q.claim())

    def test_pause_priority_cancel_and_dependencies(self):
        self.submit("a")
        self.submit("b", depends=["a"], priority=42)
        self.submit("c", depends=["b"], priority=50, notify="fake")
        self.submit("d")
        self.q.control("d", "priority", priority=5)
        claim = self.q.claim()
        self.assertEqual(claim["id"], "d")
        self.q.control("d", "pause")
        self.assertFalse(self.q.finish(claim, "unused", error="codex_failed"))
        self.q.control("a", "cancel")
        self.drain()
        self.assertEqual([self.q.show(key)["state"] for key in "abcd"],
                         ["cancelled", "escalated", "escalated", "paused"])
        self.assertEqual(self.q.effects("c")[0]["state"], "simulated")
        self.q.control("d", "resume")
        self.drain()
        self.assertEqual(self.q.show("d")["state"], "accepted")
        with self.assertRaises(ValueError):
            self.q.control("a", "resume")

    def test_dependency_waits_for_manager(self):
        self.submit("a", approval="manual")
        self.submit("b", depends=["a"], priority=80)
        self.drain()
        self.assertEqual(self.q.show("a")["state"], "review")
        self.assertEqual(self.results("b"), [])
        self.q.control("a", "pause")
        self.q.control("a", "resume")
        with self.assertRaises(ValueError):
            self.q.control("a", "approve", version="bad", evidence="bad")
        self.q.control("a", "approve", version=self.q.show("a")["version"], evidence="複核同版")
        self.drain()
        self.assertEqual(self.q.show("b")["state"], "accepted")

    def test_reclaim_fences_stale_result(self):
        self.submit()
        original = self.q.claim(lease=2)
        now = time.time()
        with patch("agenthq.core.time.time", return_value=now + 1):
            self.assertTrue(self.q.renew(original, 2))
        restarted = Queue(self.home)
        with patch("agenthq.core.time.time", return_value=now + 2.5):
            self.assertIsNone(restarted.claim())
        with patch("agenthq.core.time.time", return_value=now + 4):
            replacement = restarted.claim()
            self.assertFalse(self.q.renew(original, 2))
            self.assertFalse(self.q.finish(original, "old", error="codex_timeout"))
            self.assertTrue(restarted.finish(replacement, "new",
                            _fake("plan", replacement, {}, None, 60)))
        self.drain()
        self.assertEqual(self.q.show("x")["state"], "accepted")
        self.assertEqual(self.q.incidents("x")[0]["state"], "closed")
        self.assertEqual(self.results()[0]["details"]["workspace"], "new")

    def test_expiry_rejects_late_results(self):
        self.submit(ttl=1)
        claim = self.q.claim()
        with patch("agenthq.core.time.time", return_value=claim["deadline"] + .1):
            self.assertFalse(self.q.finish(claim, "late", error="codex_failed"))
        self.assertEqual(self.q.show("x")["state"], "expired")
        self.assertEqual(self.results(), [])

    def test_role_and_version_evidence(self):
        for case, expected_round, expected_qa, expected_state in [
            ("pass", 1, 1, "accepted"), ("fail", 2, 2, "accepted"), ("blocked", 1, 2, "accepted"),
            ("build-fail", 1, 1, "accepted"), ("fail3", 3, 3, "escalated"),
            ("blocked3", 1, 3, "escalated")
        ]:
            with self.subTest(case=case):
                self.submit(case, scenario=case)
                self.drain()
                results = self.results(case)
                job = self.q.show(case)
                self.assertEqual((job["round"], job["qa_round"], job["state"]),
                                 (expected_round, expected_qa, expected_state))
                self.assertEqual(len(set(r["details"]["session"] for r in results)), len(results))
                workspaces = {self.home / r["details"]["workspace"] for r in results}
                self.assertEqual(len(workspaces), len(results))
                self.assertTrue(all(path.is_dir() for path in workspaces))
                versions = {r["version"] for r in results if r["stage"] == "qa"}
                self.assertEqual(len(versions), expected_round)
                digest = hashlib.sha256(self.q.context(case)["develop"]["artifact"].encode()).hexdigest()
                self.assertEqual(job["version"], digest)
                if expected_state == "accepted":
                    for incident in self.q.incidents(case):
                        self.assertEqual(incident["state"], "closed")
                        self.assertTrue(incident["fix"] and incident["retest"])
                else:
                    self.assertEqual(results[-1]["stage"], "qa")
                    self.assertEqual(self.q.incidents(case)[-1]["severity"], "P0")
                if case == "build-fail":
                    self.assertEqual([r["stage"] for r in results][3:7],
                                     ["build", "devops", "build", "qa"])

    def test_build_failure_limit_without_consuming_qa(self):
        def broken(stage, *args):
            value = _fake(stage, *args)
            if stage == "build":
                value.update(verdict="FAIL", evidence="synthetic build unavailable")
            return value

        self.submit()
        with patch("agenthq.core._fake", side_effect=broken):
            self.drain()
        job = self.q.show("x")
        self.assertEqual((job["qa_round"], job["state"]), (0, "escalated"))
        stages = [e["stage"] for e in self.results()]
        self.assertEqual((stages.count("build"), stages.count("devops")), (3, 2))

    def test_infrastructure_failure_during_supplement(self):
        def broken(stage, job, *args):
            if stage == "supplement" and not job["faults"]:
                raise RuntimeError("codex_timeout")
            return _fake(stage, job, *args)

        self.submit(scenario="blocked")
        with patch("agenthq.core._fake", side_effect=broken):
            self.drain()
        self.assertEqual([r["stage"] for r in self.results()][-4:],
                         ["devops", "supplement", "qa", "approve"])
        self.assertEqual(self.q.show("x")["qa_round"], 2)
        self.assertEqual([i["state"] for i in self.q.incidents("x")], ["closed", "closed"])

    def test_duplicate_product_and_duplicate_supplement_rejected(self):
        def repeat(stage, job, context, *args):
            value = _fake(stage, job, context, *args)
            if stage == "develop" and job["round"]:
                value["artifact"] = context["develop"]["artifact"]
            if stage == "supplement":
                value["evidence"] = context["qa"]["evidence"]
            return value

        for case in ("fail", "blocked"):
            self.submit(case, scenario=case)
            with patch("agenthq.core._fake", side_effect=repeat):
                self.drain()
            job = self.q.show(case)
            self.assertEqual((job["state"], job["qa_round"], job["faults"]), ("escalated", 1, 3))

    def test_invalid_adapter_does_not_invent_verdict(self):
        self.submit()
        with patch("agenthq.core._fake", return_value={"verdict": "PASS"}):
            self.drain()
        self.assertEqual(self.results(), [])
        self.assertEqual(self.q.show("x")["state"], "escalated")
        self.assertEqual(self.q.show("x")["qa_round"], 0)

    def test_no_shared_session(self):
        def reused(stage, *args):
            return dict(_fake(stage, *args), session="synthetic-one-session")

        self.submit()
        with patch("agenthq.core._fake", side_effect=reused):
            self.drain()
        self.assertEqual(len(self.results()), 1)
        self.assertEqual(self.q.incidents("x")[0]["cause"], "duplicate_session")

    def test_unknown_notification_concurrent_consumers(self):
        self.submit(notify="unknown")
        for _ in range(6):
            self.q.run_once()
        with ThreadPoolExecutor(6) as pool:
            dispatched = list(pool.map(lambda _: self.q.dispatch(), range(8)))
        self.assertEqual(dispatched.count("x"), 1)
        self.assertEqual(self.q.effects("x")[0]["state"], "unknown")
        self.submit(notify="unknown")
        self.assertIsNone(Queue(self.home).run_once())
        events = [e["event"] for e in self.q.history("x")]
        self.assertEqual(events.count("notification_intent"), 1)
        self.q.reconcile("x", "failed", "離線合成回執")
        self.assertEqual(self.q.effects("x")[0]["state"], "failed")
        self.assertEqual(self.q.incidents("x")[0]["state"], "closed")

    def test_crash_after_intent_no_resend(self):
        # Both adapter boundaries are mocked before any worker is started.
        with patch("agenthq.adapters.execute", side_effect=_fake), \
             patch("agenthq.adapters.notify", side_effect=KeyboardInterrupt) as notify:
            self.q.project("mocked", adapter="codex", allow_notify=True)
            self.submit(project="mocked", notify="agent-notify")
            with self.assertRaises(KeyboardInterrupt):
                self.drain()
            self.assertEqual(self.q.effects("x")[0]["state"], "unknown")
            self.assertIsNone(Queue(self.home).run_once())
            notify.assert_called_once()
