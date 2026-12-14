import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from src import repository
from src.rubino_runtime import _resilient_commit_current_repo_locked


class RuntimeGitSyncTests(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )

    def _run_scenario(self, *, conflicting_unstaged_change: bool) -> None:
        with tempfile.TemporaryDirectory(prefix="tlp-git-sync-test-") as temp:
            root = Path(temp)
            origin = root / "origin.git"
            first = root / "first"
            worker = root / "worker"

            self._git(root, "init", "--bare", str(origin))
            subprocess.run(["git", "clone", str(origin), str(first)], check=True, capture_output=True)
            self._git(first, "config", "user.name", "TLP Test")
            self._git(first, "config", "user.email", "tlp-test@example.invalid")
            (first / "rubino").mkdir()
            (first / "rubino" / "control.json").write_text('{"version":0}\n', encoding="utf-8")
            (first / "state.json").write_text("base\n", encoding="utf-8")
            (first / "other.txt").write_text("base\n", encoding="utf-8")
            self._git(first, "add", ".")
            self._git(first, "commit", "-m", "base")
            self._git(first, "branch", "-M", "main")
            self._git(first, "push", "-u", "origin", "main")

            subprocess.run(
                ["git", "clone", "--branch", "main", str(origin), str(worker)],
                check=True,
                capture_output=True,
            )
            self._git(first, "config", "user.name", "TLP Test")
            self._git(first, "config", "user.email", "tlp-test@example.invalid")
            if conflicting_unstaged_change:
                (first / "state.json").write_text("base\nremote change\n", encoding="utf-8")
                self._git(first, "add", "state.json")
            else:
                (first / "other.txt").write_text("base\nremote change\n", encoding="utf-8")
                self._git(first, "add", "other.txt")
            self._git(first, "commit", "-m", "remote change")
            self._git(first, "push", "origin", "main")

            self._git(worker, "config", "user.name", "TLP Test")
            self._git(worker, "config", "user.email", "tlp-test@example.invalid")
            # Model save_control(): it writes the selected control file, but
            # the runtime commit function is responsible for staging/committing it.
            (worker / "rubino" / "control.json").write_text('{"version":1}\n', encoding="utf-8")
            (worker / "state.json").write_text(
                "base\nlocal uncommitted change\n", encoding="utf-8"
            )

            old_root = repository.ROOT
            old_git_run = repository._git_run
            old_branch = os.environ.get("GITHUB_REF_NAME")
            repository.ROOT = worker
            repository._git_run = lambda args: subprocess.run(
                ["git", *args],
                cwd=str(worker),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            os.environ["GITHUB_REF_NAME"] = "main"
            try:
                ok, detail = _resilient_commit_current_repo_locked(
                    ["rubino/control.json"], "TLP callback control sync test"
                )
            finally:
                repository.ROOT = old_root
                repository._git_run = old_git_run
                if old_branch is None:
                    os.environ.pop("GITHUB_REF_NAME", None)
                else:
                    os.environ["GITHUB_REF_NAME"] = old_branch

            self.assertTrue(ok, detail)
            remote_log = subprocess.run(
                ["git", "--git-dir", str(origin), "log", "--format=%s", "main"],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            ).stdout
            self.assertIn("TLP callback control sync test", remote_log)

            status = self._git(worker, "status", "--porcelain").stdout
            if conflicting_unstaged_change:
                stash = self._git(worker, "stash", "list").stdout
                self.assertIn("autostash", stash)
                self.assertNotIn("UU state.json", status)
                self.assertIn("stash", detail.casefold())
            else:
                self.assertIn("M state.json", status)
                self.assertIn("local uncommitted change", (worker / "state.json").read_text(encoding="utf-8"))

    def test_unstaged_tracked_file_is_restored_after_rebase(self):
        self._run_scenario(conflicting_unstaged_change=False)

    def test_autostash_conflict_is_kept_without_unmerged_index(self):
        self._run_scenario(conflicting_unstaged_change=True)


if __name__ == "__main__":
    unittest.main()
