"""Exercise the first-install path with a disposable HOME and a stub user manager."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InstallTest(unittest.TestCase):
    def test_snapshot_and_non_overwrite(self):
        with tempfile.TemporaryDirectory(prefix="hq001-install-") as temp:
            home = Path(temp)
            env = {"HOME": temp, "PATH": temp + os.pathsep + "/usr/bin:/bin",
                   "GIT_CONFIG_NOSYSTEM": "1"}
            for name in ("systemctl", "systemd-analyze"):
                stub = home / name
                stub.write_text(
                    '#!/bin/sh\nset -eu\n'
                    'echo "$*" >> "$HOME/actions"\n'
                    'if [ "$2" = show ]; then echo not-found; fi\n')
                stub.chmod(0o700)

            def run(*cmd, check=True):
                return subprocess.run(cmd, check=check, cwd=home, env=env, text=True,
                                      capture_output=True, timeout=15)

            run("git", "init", "--quiet")
            shutil.copytree(ROOT / "systemd", home / "systemd")
            (home / "agenthq").mkdir()
            source = home / "agenthq/fixture"
            source.write_text("pinned")
            run("git", "add", "agenthq", "systemd")
            run("git", "-c", "user.name=Test", "-c", "user.email=test.invalid",
                "commit", "-qm", "fixture")
            version = run("git", "rev-parse", "HEAD").stdout.strip()
            source.write_text("unreviewed")
            script = ROOT / "tools/install.sh"
            run("sh", script, version)
            current = home / ".local/lib/agenthq-v2/current"
            self.assertEqual(current.resolve().name, version)
            self.assertEqual((current / "agenthq/fixture").read_text(), "pinned")
            unit = home / ".config/systemd/user/agenthq-v2.service"
            self.assertEqual(unit.read_bytes(), (ROOT / "systemd" / unit.name).read_bytes())
            actions = (home / "actions").read_text()
            self.assertIn("--user enable --now agenthq-v2.service", actions)
            self.assertNotEqual(run("sh", script, version, check=False).returncode, 0)
            self.assertEqual((home / "actions").read_text(), actions)
