"""只有明確提供候選提交及獨立證據目錄時，才會進行 rootless 實測。"""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest


@unittest.skipUnless(os.getenv("HQ001_QA_COMMIT"), "需指定 HQ001_QA_COMMIT")
class ReleaseProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commit = os.environ["HQ001_QA_COMMIT"]
        if not re.fullmatch("[0-9a-f]{40}", commit):
            raise ValueError("需指定完整提交")
        repo = Path(os.environ["HQ001_QA_REPO"]).resolve(strict=True)
        cls.root = Path(os.environ["HQ001_QA_EVIDENCE"]).resolve(strict=True) / "deploy"
        cls.root.mkdir(mode=0o700)
        cls.cli = [sys.executable, "-m", "agenthq.release", "--repository", str(repo),
                   "--state", str(cls.root), "--commit", commit]

    def run_case(self, scenario, expected_code, suffix=""):
        name = "HQ-001-" + scenario + suffix
        p = subprocess.run([*self.cli, "--release-id", name, "--scenario", scenario],
                           timeout=180, capture_output=True, text=True)
        self.assertEqual(p.returncode, expected_code, (name, p.stderr[-500:]))
        return self.root / name / "manifest.json"

    def test_lock(self):
        with (self.root / "release.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.run_case("normal", 2, "-locked")

    def test_matrix(self):
        for scenario, status in [("normal", "deployed"), ("db-down", "blocked"),
                                 ("http-500", "rolled_back")]:
            with self.subTest(scenario=scenario):
                path = self.run_case(scenario, 0)
                original = path.read_bytes()
                manifest = json.loads(original)
                self.run_case(scenario, 2)
                self.assertEqual(path.read_bytes(), original)
                self.check_manifest(manifest, status)

    def check_manifest(self, manifest, status):
        self.assertEqual(manifest["commit"], os.environ["HQ001_QA_COMMIT"])
        self.assertEqual(manifest["result"], status)
        self.assertTrue(manifest["cleanup"])
        green, blue = manifest["green"], manifest["blue"]
        self.assertEqual(green["commit"], manifest["commit"])
        self.assertNotEqual(blue["image"], green["image"])
        for slot in [blue, green]:
            self.assertRegex(slot["image"], "^sha256:[a-f0-9]{64}$")
        for phase, slot, code in [("baseline", blue, 200),
                                  ("readiness", green, None if status == "blocked" else 200),
                                  ("monitor", green, 500 if status == "rolled_back" else 200),
                                  ("recheck", blue, 200)]:
            if phase == "monitor" and status == "blocked":
                continue
            if phase == "recheck" and status == "deployed":
                continue
            events = [e for e in manifest["events"] if e["phase"] == phase]
            self.assertTrue(events, phase)
            self.assertEqual(events[-1]["image"], slot["image"], phase)
            if code is None:
                self.assertGreaterEqual(events[-1]["status"], 400)
            else:
                self.assertEqual(events[-1]["status"], code, phase)
        phases = [e["phase"] for e in manifest["events"]]
        self.assertEqual(phases.count("switch"), int(status != "blocked"))
        self.assertEqual(phases.count("rollback"), int(status == "rolled_back"))
        if status != "blocked":
            self.assertTrue(manifest["qa"]["passed"])
            self.assertEqual(manifest["qa"]["artifact"], green)
            self.assertLess(phases.index("readiness"), phases.index("switch"))
            self.assertLess(phases.index("switch"), phases.index("monitor"))
        if status == "rolled_back":
            self.assertLess(phases.index("monitor"), phases.index("rollback"))
            self.assertLess(phases.index("rollback"), phases.index("recheck"))
