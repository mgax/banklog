"""A data directory kept as a git repo, committed after each update and pushed if it has a remote."""

import subprocess
from pathlib import Path


class GitRepo:
    def __init__(self, root: Path):
        self.root = root

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True)

    def ensure_repo(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.root / ".git").exists():
            self._git("init", "--quiet")

    def commit(self, message: str) -> bool:
        """Commit all changes; return False if there was nothing to commit."""
        self.ensure_repo()
        self._git("add", "--all")
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=self.root, check=False).returncode == 0:
            return False
        identity = []
        if (
            subprocess.run(["git", "config", "user.email"], cwd=self.root, capture_output=True, check=False).returncode
            != 0
        ):
            identity = ["-c", "user.name=banklog", "-c", "user.email=banklog@localhost"]
        self._git(*identity, "commit", "--quiet", "--message", message)
        return True

    def push(self) -> bool:
        """Push to the upstream branch if the repo has a remote; return False if it has none."""
        if not self._git("remote").stdout.strip():
            return False
        self._git("push", "--quiet")
        return True
