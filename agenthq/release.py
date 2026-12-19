"""Guarded blue/green promotion and HQ-001 release drill entry point."""

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Protocol


class ReleaseError(RuntimeError):
    """Safe to persist. Never pass through arbitrary service or command output."""


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return "sha256:" + hashlib.sha256(encoded(value)).hexdigest()


def save(path, value):
    temp = path.with_suffix(".new")
    with temp.open("wb") as stream:
        stream.write(encoded(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    sync_dir(path.parent)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Manifest:
    def __init__(self, directory, metadata):
        self.directory = directory
        self.data = {**metadata, "result": "unknown", "events": []}

    def record(self, phase, **details):
        self.data["events"].append({
            "time": datetime.now(timezone.utc).isoformat(), "phase": phase, **details
        })
        save(self.directory / "manifest.json", self.data)


@contextmanager
def release_scope(state, release_id, commit, scenario):
    """One state root per target. Reserve an id permanently before any side effect."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", release_id):
        raise ReleaseError("invalid release ID")
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ReleaseError("full git commit required")
    state = Path(state)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "release.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ReleaseError("target locked") from error
        directory = state / release_id
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError as error:
            raise ReleaseError("release ID reserved; inspect previous outcome") from error
        sync_dir(state)
        log = Manifest(directory, dict(release_id=release_id, commit=commit, scenario=scenario))
        log.record("reserved")
        try:
            yield log
        except Exception as error:
            reason = str(error) if isinstance(error, ReleaseError) else type(error).__name__
            log.record("error", reason=reason)
            raise


@dataclass(frozen=True)
class Artifact:
    commit: str
    source: str
    image: str

    def valid(self):
        return (re.fullmatch(r"[a-f0-9]{40}", self.commit)
                and re.fullmatch(r"sha256:[a-f0-9]{64}", self.source)
                and re.fullmatch(r"sha256:[a-f0-9]{64}", self.image))


@dataclass(frozen=True)
class Protection:
    compatible: bool
    backup_digest: str
    web_only: bool


@dataclass(frozen=True)
class Check:
    status: int
    body: dict

    def healthy(self, slot, snapshot):
        return self.status == 200 and self.body == {"version": slot, "data": snapshot}


class Target(Protocol):
    """Adapters verify the running identity, expose readiness and route live HTTP."""

    def identify(self, slot: str) -> Artifact: ...
    def probe(self, slot: str, path: str) -> Check: ...
    def switch(self, slot: str) -> None: ...


def validate(candidate, approval, approved_digest, protection, snapshot):
    """Compare against the digest retained by the approver, never a file alone."""
    if not candidate.valid() or approval.get("artifact") != asdict(candidate):
        raise ReleaseError("QA artifact mismatch")
    expected = [{"path": path, "status": 200, "body": {"version": "green", "data": snapshot}}
                for path in ("/ready", "/")]
    if (approval.get("checks") != expected or approval.get("passed") is not True
            or digest(approval) != approved_digest):
        raise ReleaseError("QA evidence rejected")
    if protection.compatible is not True or protection.web_only is not True:
        raise ReleaseError("compatibility or single worker guarantee missing")
    if not snapshot or protection.backup_digest != digest(snapshot):
        raise ReleaseError("missing or mismatched backup")


def deploy(target: Target, blue: Artifact, green: Artifact, approval, approved_digest,
           protection: Protection, snapshot, log: Manifest):
    """Call under release_scope. Return deployed, blocked, rolled_back or rollback_failed."""
    validate(green, approval, approved_digest, protection, snapshot)
    if not blue.valid() or blue.image == green.image or green.commit != log.data["commit"]:
        raise ReleaseError("unexpected release identity")

    def observe(phase, slot, path="/"):
        probe = target.probe("green" if phase == "readiness" else "live", path)
        expected = green if slot == "green" else blue
        actual = target.identify(slot)
        log.record(phase, slot=slot, image=actual.image, path=path, **asdict(probe))
        return actual == expected and probe.healthy(slot, snapshot)

    def verify_old():
        if not all(observe("recheck", "blue", path) for path in ("/ready", "/")):
            raise ReleaseError("old version recheck failed")

    if not observe("baseline", "blue"):
        raise ReleaseError("unhealthy baseline")
    if not observe("readiness", "green", "/ready"):
        verify_old()
        return "blocked"

    log.record("switch_requested", slot="green")
    try:
        target.switch("green")
        log.record("switch", slot="green")
        for path in ("/", "/ready", "/"):
            if not observe("monitor", "green", path):
                raise ReleaseError("post-switch health failure")
            time.sleep(0.15)
    except Exception as error:
        # Restore routing even on a partial switch or failure to persist monitoring.
        reason = str(error) if isinstance(error, ReleaseError) else type(error).__name__
        try:
            target.switch("blue")
            log.record("rollback", slot="blue", reason=reason)
            verify_old()
        except Exception as failure:
            log.record("rollback_failed", trigger=reason, error=type(failure).__name__)
            return "rollback_failed"
        return "rolled_back"
    return "deployed"


SCENARIOS = {"normal": "deployed", "db-down": "blocked", "http-500": "rolled_back"}


def run(state, release_id, commit, scenario="normal", repository=None):
    from .release_docker import drill
    if scenario not in SCENARIOS:
        raise ReleaseError("unknown scenario")
    with release_scope(state, release_id, commit, scenario) as log:
        result = drill(log, repository)
        log.data["result"] = result
        log.record("finished")
        return {"manifest": str(log.directory / "manifest.json"), "result": result}


def main():
    parser = argparse.ArgumentParser(description="HQ-001 synthetic blue/green drill")
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--scenario", choices=SCENARIOS, default="normal")
    parser.add_argument("--repository", type=Path)
    args = parser.parse_args()
    try:
        result = run(**vars(args))
    except Exception as error:
        reason = str(error) if isinstance(error, ReleaseError) else type(error).__name__
        print(json.dumps({"error": reason}))
        return 2
    print(json.dumps(result))
    return 0 if result["result"] == SCENARIOS[args.scenario] else 1


if __name__ == "__main__":
    from .release import main as entrypoint
    raise SystemExit(entrypoint())
