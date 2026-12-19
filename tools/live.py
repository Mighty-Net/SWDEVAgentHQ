"""Opt-in real Codex end-to-end check. Never sends a notification."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def run(home, commit=None, deploy=False):
    if commit and not re.fullmatch("[a-f0-9]{40}", commit):
        raise SystemExit("expected full commit")
    require(not deploy or commit, "--deploy-lab requires --commit")
    home = home.resolve()
    home.mkdir(mode=0o700, parents=True, exist_ok=False)
    cli = [sys.executable, "-m", "agenthq", "--home", str(home)]

    def call(*args):
        return subprocess.check_output([*cli, *args], cwd=ROOT, timeout=660, text=True)

    expected = {"sum": 42}
    if commit:
        expected["commit"] = commit
    target = json.dumps(expected, separators=(",", ":"))
    call("project", "lab", "--adapter", "codex", "--limit", "1")
    call("submit", "--id", "LIVE", "--project", "lab", "--authorize", "--ttl", "600",
         "--approval", "auto", "--format", "json", "--notify", "none",
         "--goal", "Generate one JSON file with the sum of 19 and 23."
         + (f" Include the literal source identifier {commit} in commit." if commit else ""),
         "--scope", "Only the JSON document. Use the supplied inputs. No external actions.",
         "--criteria", f"The artifact must parse as exactly this JSON object: {target}. No Markdown.")
    # The submitter is gone before the worker starts.
    call("worker", "--drain")
    job = json.loads(call("show", "LIVE"))
    require(job["state"] == "accepted", f"unexpected final state {job['state']}")
    ctx = json.loads(call("context", "LIVE"))
    stages = ("plan", "develop", "review", "build", "qa", "approve")
    require(all(ctx[s]["verdict"] == "PASS" and ctx[s]["evidence"] for s in stages),
            "stage evidence missing")
    require(len({ctx[s]["session"] for s in stages}) == len(stages), "reused session")
    artifact = ctx["develop"]["artifact"]
    parsed = json.loads(artifact)
    require(parsed == expected and type(parsed["sum"]) is int, "wrong artifact")
    version = hashlib.sha256(artifact.encode()).hexdigest()
    require(job["version"] == ctx["build"]["artifact"] == version, "digest mismatch")
    report = dict(state=job["state"], version=version, artifact=parsed,
                  stages={s: ctx[s]["verdict"] for s in stages}, qa_round=job["qa_round"])
    (home / "verification.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), flush=True)
    if deploy:
        # Only the operator-supplied commit goes to the fixed lab. No model text in argv.
        subprocess.run([sys.executable, "-m", "agenthq.release", "--commit", commit,
                        "--release-id", "HQ-001-LIVE", "--state", str(home / "releases"),
                        "--scenario", "normal"], cwd=ROOT, timeout=240, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("home", type=Path, help="new private evidence directory")
    parser.add_argument("--commit", help="include this immutable source in the synthetic task")
    parser.add_argument("--deploy-lab", action="store_true",
                        help="also run the isolated rootless normal case after approval")
    args = parser.parse_args()
    run(args.home, args.commit, args.deploy_lab)
