"""Deterministic release regressions. No Docker and no host listeners."""

from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agenthq.release import (
    Artifact, Check, Protection, ReleaseError, deploy, digest, release_scope, run,
)
from agenthq.release_docker import DockerTarget, sources


COMMIT = "a" * 40
DATA = {"rows": [1], "schema": 1}
BLUE = Artifact("b" * 40, digest("old"), digest("blue"))
GREEN = Artifact(COMMIT, digest("new"), digest("green"))
APPROVAL = {
    "artifact": asdict(GREEN),
    "passed": True,
    "checks": [{"path": path, "status": 200, "body": {"version": "green", "data": DATA}}
               for path in ("/ready", "/")],
}
PROTECTION = Protection(True, digest(DATA), True)


class Simulation:
    def __init__(self):
        self.active = "blue"
        self.switches = []
        self.override = {}
        self.images = {"green": GREEN, "blue": BLUE}

    def identify(self, slot):
        return self.images[slot]

    def probe(self, slot, path):
        actual = self.active if slot == "live" else slot
        override = self.override.get((slot, actual, path))
        if isinstance(override, Exception):
            raise override
        return override or Check(200, {"version": actual, "data": DATA})

    def switch(self, slot):
        self.active = slot
        self.switches.append(slot)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.target = Simulation()
        self.sequence = 0

    def execute(self, *, candidate=GREEN, approval=APPROVAL, stamp=None, protection=PROTECTION):
        self.sequence += 1
        with release_scope(self.state, str(self.sequence), COMMIT, "simulation") as log:
            return deploy(self.target, BLUE, candidate, approval, stamp or digest(approval),
                          protection, DATA, log)

    def test_reject_mismatched_source_image_commit(self):
        for key, value in (("commit", "f" * 40), ("image", digest("unverified")),
                           ("source", digest("altered")), ("image", "mutable:latest")):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ReleaseError, "QA artifact"):
                    self.execute(candidate=replace(GREEN, **{key: value}))
        forged = replace(GREEN, commit="c" * 40)
        with self.assertRaisesRegex(ReleaseError, "release identity"):
            self.execute(candidate=forged, approval=dict(APPROVAL, artifact=asdict(forged)))
        self.assertEqual(self.target.switches, [])

    def test_failed_or_tampered_qa(self):
        for invalid in (dict(passed=False), dict(checks=[]), dict(checks=[{"status": 500}])):
            with self.assertRaisesRegex(ReleaseError, "QA evidence"):
                self.execute(approval=dict(APPROVAL, **invalid))
        with self.assertRaisesRegex(ReleaseError, "QA evidence"):
            self.execute(stamp=digest("changed"))
        self.assertEqual(self.target.switches, [])

    def test_missing_data_protection_or_singleton(self):
        for key, value in (("compatible", False), ("backup_digest", ""),
                           ("backup_digest", digest({"schema": 0})), ("web_only", False)):
            with self.subTest(key=key), self.assertRaises(ReleaseError):
                self.execute(protection=replace(PROTECTION, **{key: value}))
        self.assertEqual(self.target.switches, [])

    def test_live_artifact_drift_blocks_switch(self):
        self.target.images["green"] = replace(GREEN, image=digest("other"))
        self.assertEqual(self.execute(), "blocked")
        self.assertEqual(self.target.switches, [])

    def test_unhealthy_old_baseline(self):
        self.target.override["live", "blue", "/"] = Check(503, {})
        with self.assertRaisesRegex(ReleaseError, "baseline"):
            self.execute()
        self.assertEqual(self.target.switches, [])

    def test_bad_readiness_rechecks_old(self):
        self.target.override["green", "green", "/ready"] = Check(503, {})
        self.assertEqual(self.execute(), "blocked")
        self.assertEqual(self.target.switches, [])
        log = json.loads((self.state / "1/manifest.json").read_bytes())
        self.assertEqual([e["phase"] for e in log["events"]][-2:], ["recheck", "recheck"])

    def test_rollback_on_health_or_data_drift(self):
        for failure in (Check(500, {}), Check(200, {"version": "green", "data": {}}),
                        TimeoutError()):
            self.target.override["live", "green", "/"] = failure
            self.assertEqual(self.execute(), "rolled_back")
        self.assertEqual(self.target.switches, ["green", "blue"] * 3)

    def test_failed_recheck_stops(self):
        self.target.override["live", "green", "/"] = Check(500, {})
        self.target.override["live", "blue", "/ready"] = Check(500, {})
        self.assertEqual(self.execute(), "rollback_failed")
        self.assertEqual(self.target.switches, ["green", "blue"])

    @patch("agenthq.release.time.sleep")
    def test_healthy_switch(self, _sleep):
        self.assertEqual(self.execute(), "deployed")
        self.assertEqual(self.target.switches, ["green"])

    @patch("agenthq.release_docker.drill")
    def test_lock_interruption_and_replay(self, drill):
        with release_scope(self.state, "one", COMMIT, "normal"):
            with self.assertRaisesRegex(ReleaseError, "locked"):
                run(self.state, "two", COMMIT)
        with self.assertRaisesRegex(ReleaseError, "reserved"):
            run(self.state, "one", COMMIT)
        drill.assert_not_called()
        drill.return_value = "deployed"
        self.assertEqual(run(self.state, "two", COMMIT)["result"], "deployed")
        with self.assertRaisesRegex(ReleaseError, "reserved"):
            run(self.state, "two", COMMIT)
        drill.assert_called_once()

    @patch("agenthq.release_docker.docker")
    def test_bad_identifiers_or_source_do_not_reach_docker(self, docker):
        for release_id, commit in (("../one", COMMIT), ("one", "main"), ("one", COMMIT)):
            with self.assertRaises(ReleaseError):
                run(self.state, release_id, commit, repository=self.state)
        docker.assert_not_called()

    @patch("agenthq.release_docker.docker", return_value="")
    def test_create_unknown_does_not_claim_cleanup(self, _docker):
        with release_scope(self.state, "one", COMMIT, "normal") as log:
            target = DockerTarget(log)
            target.pending = "container green"
            target.close()
            self.assertIsNone(log.data["cleanup"])
            self.assertEqual(log.data["events"][-1]["unknown"], "container green")

    @patch("agenthq.release_docker.checked", return_value=b"tree\n")
    def test_tree_hash_is_not_a_release_commit(self, _checked):
        with self.assertRaisesRegex(ReleaseError, "git commit"):
            sources(COMMIT, self.state)

    @patch("agenthq.release_docker.checked", side_effect=[b"commit\n", b"different"])
    def test_local_adapter_must_match_release_commit(self, _checked):
        with self.assertRaisesRegex(ReleaseError, "source diverges"):
            sources(COMMIT, self.state)
