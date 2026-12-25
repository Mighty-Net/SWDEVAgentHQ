import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid

from agenthq import adapters


class AdapterTest(unittest.TestCase):
    @patch("agenthq.adapters._run")
    def test_role_context_separates_qa_plan_and_prior_version(self, run):
        run.return_value = dict(verdict="PASS", artifact="new")
        context = {"plan": {"artifact": "qa-plan", "evidence": "plan-private"},
                   "develop": {"artifact": "candidate", "version": "now", "workspace": "private"},
                   "qa": {"version": "old", "verdict": "PASS", "evidence": "stale"},
                   "review": {"artifact": "review-private", "version": "now", "evidence": "facts"},
                   "_incident": {"version": "now", "cause": "adapter_error",
                                 "owner": "devops", "evidence": "adapter_error (private)"},
                   "_regressions": [{"number": 8, "version": "old", "evidence": "case-8",
                                     "session": "private"}]}
        for role in ("develop", "qa"):
            adapters.execute(role, {"version": "now"}, context, Path("."), 5)
            prompt = run.call_args.args[0]
            prior = json.loads(prompt.splitlines()[-1])["prior"]
            self.assertEqual("plan" in prior, role == "qa")
            self.assertNotIn("qa", prior)
            self.assertNotIn("private", json.dumps({k: v for k, v in prior.items() if k != "plan"}))
            self.assertEqual(prior["develop"]["artifact"], "candidate")
            self.assertEqual(prior["_regressions"], [{"number": 8, "version": "old", "evidence": "case-8"}])

    def test_build_is_data_only(self):
        with tempfile.TemporaryDirectory() as d:
            flag = Path(d) / "not-created"
            source = f"open({str(flag)!r}, 'x')"
            for fmt, text, expected in (
                ("python", source, "PASS"), ("python", "if :", "FAIL"),
                ("json", "NaN", "FAIL"), ("json", '{"sum":42}', "PASS"),
                ("text", " ", "FAIL"),
            ):
                ctx = {"develop": {"artifact": text}}
                digest = hashlib.sha256(text.encode()).hexdigest()
                self.assertEqual(adapters.execute("build", dict(version=digest, format=fmt),
                                                  ctx, Path(d), 5)["verdict"], expected)
                with self.assertRaisesRegex(RuntimeError, "build_mismatch"):
                    adapters.execute("build", dict(version="0"*64), ctx, Path(d), 5)
            self.assertFalse(flag.exists())

    def test_incomplete_or_malformed_events_fail_closed(self):
        sid = str(uuid.uuid4())
        events = [{"type": "thread.started", "thread_id": sid},
                  {"type": "item.completed", "item": {"type": "agent_message", "text":
                   json.dumps(dict(verdict="PASS", artifact="answer", evidence="compared"))}},
                  {"type": "turn.completed"}]
        lines = list(map(json.dumps, events))
        self.assertEqual(adapters._decode(lines)["session"], sid)
        for malformed in (lines[1:], lines[:-1], lines + ["bad"], ['{"type":"error"}'],
                          [line.replace("PASS", "OTHER") for line in lines]):
            with self.assertRaises(RuntimeError):
                adapters._decode(malformed)

    @patch("agenthq.adapters.subprocess.Popen")
    def test_untrusted_text_only_on_stdin(self, popen):
        popen.return_value.__enter__.return_value.returncode = 1
        marker = "--fake-command; $(false)"
        with self.assertRaisesRegex(RuntimeError, "codex_failed"):
            adapters.execute("plan", {"goal": marker},
                             {"qa": {"session": "private", "workspace": "/tmp/excluded"}},
                             Path("."), 2)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:2], ["codex", "exec"])
        self.assertNotIn(marker, " ".join(argv))
        prompt = popen.return_value.__enter__.return_value.communicate.call_args.args[0]
        self.assertIn(marker.encode(), prompt)
        self.assertNotIn(b"private", prompt)
        self.assertNotIn(b"excluded", prompt)
        self.assertEqual(argv[argv.index("--sandbox")+1], "read-only")
        for flag in ("--ephemeral", "--no-subagents", "shell_tool", "apps"):
            self.assertIn(flag, argv)
        self.assertFalse(popen.call_args.kwargs.get("shell"))

    @patch("agenthq.adapters.subprocess.run")
    def test_offline_notification_project_display(self, run):
        run.return_value.returncode = 0
        for project, display in (("agenthq", "SWDEVAgentHQ"), ("sample", "sample")):
            with self.subTest(project=project):
                job = dict(project=project, id="TEST-001", state="accepted")
                self.assertEqual(adapters.notify(job, "offline"), "checked")
                self.assertEqual(run.call_args.args[0], [
                    Path.home() / ".local/bin/agent-notify",
                    "--subject", "SWDEVAgentHQ v2",
                    "--body", f"專案 {display} 任務 TEST-001 狀態 accepted。請於本機核對證據。",
                ])
                self.assertEqual(job["project"], project)

    @patch("agenthq.adapters.subprocess.run")
    def test_offline_and_timeout(self, run):
        job = dict(project="sample", id="T", state="accepted", goal="private")
        run.return_value.returncode = 0
        self.assertEqual(adapters.notify(job, "offline"), "checked")
        self.assertNotIn("--send", run.call_args.args[0])
        self.assertNotIn("private", str(run.call_args))
        run.side_effect = subprocess.TimeoutExpired("mock", 1)
        self.assertEqual(adapters.notify(job, "agent-notify"), "unknown")
        self.assertEqual(run.call_count, 2)
