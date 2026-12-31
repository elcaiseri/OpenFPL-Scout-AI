"""The CI step that raises the version after a merge to main."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/auto-version.sh"

# Stand-ins: no request is made and nothing is pushed, only recorded.
GH = '#!/bin/sh\necho x >> "$CALLS/gh"\necho "$DEPLOY"\n'
UV = """#!/bin/sh
if [ "$2" = --short ]; then echo 1.0.1; exit; fi
echo "$*" >> "$CALLS/uv"
printf 'version = "1.0.1"\\n' > pyproject.toml
"""
GIT = """#!/bin/sh
if [ "$1" = push ]; then echo "$*" >> "$CALLS/push"; exit; fi
exec "$REAL_GIT" "$@"
"""


class AutoVersionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.repo, self.calls, self.bin = root / "repo", root / "calls", root / "bin"
        for path in (self.repo, self.calls, self.bin):
            path.mkdir()
        for name, body in {"gh": GH, "uv": UV, "git": GIT}.items():
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", str(self.repo))
        self.commit("start", **{"uv.lock": "", "main.py": "", "README.md": ""})
        self.commit("version", **{"pyproject.toml": 'version = "1.0.0"\n'})

    def git(self, *arguments):
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        return subprocess.run(
            ["git", *identity, *arguments],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, message, **files):
        for name, content in files.items():
            (self.repo / name).write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def merge(self, **files):
        self.git("checkout", "-q", "-b", "feature")
        self.commit("work", **files)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "Merge pull request", "feature")

    def run_script(self, deploy="success"):
        real_git = subprocess.run(
            ["which", "git"], capture_output=True, text=True, check=True
        ).stdout.strip()
        return subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "REAL_GIT": real_git,
                "CALLS": str(self.calls),
                "DEPLOY": deploy,
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_SHA": self.git("rev-parse", "HEAD"),
                "POLL_SECONDS": "0",
                "POLL_LIMIT": "3",
            },
        )

    def called(self, name):
        path = self.calls / name
        return path.read_text().splitlines() if path.exists() else []

    def test_a_merge_that_changes_the_app_raises_the_patch_version(self):
        self.merge(**{"main.py": "new"})

        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.called("uv"), ["version --bump patch --no-sync"])
        self.assertEqual(self.called("push"), ["push origin HEAD:main"])
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Bump the version to 1.0.1")

        again = self.run_script()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len(self.called("push")), 1)

    def test_a_merge_of_docs_only_keeps_the_version(self):
        self.merge(**{"README.md": "new"})

        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.called("push"), [])

    def test_a_version_set_in_the_pull_request_is_kept(self):
        self.merge(**{"main.py": "new", "pyproject.toml": 'version = "2.0.0"\n'})

        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.called("push"), [])

    def test_a_failed_or_missing_deploy_fails_without_raising_the_version(self):
        self.merge(**{"main.py": "new"})

        for deploy, checks in (("failure", 1), ("pending", 3)):
            with self.subTest(deploy=deploy):
                before = len(self.called("gh"))
                result = self.run_script(deploy)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"'{deploy}'", result.stdout)
                self.assertEqual(len(self.called("gh")) - before, checks)
                self.assertEqual(self.called("push"), [])

    def test_leaves_it_to_the_newest_merge_when_main_has_moved_on(self):
        self.merge(**{"main.py": "new"})
        self.commit("newer", **{"main.py": "newer"})
        self.git("checkout", "-q", "--detach", "HEAD~1")

        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual(self.called("push"), [])


if __name__ == "__main__":
    unittest.main()
