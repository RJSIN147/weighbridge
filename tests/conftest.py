import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from weighbridge.cli import main

FAKE = Path(__file__).with_name("fake_agent.py")


class Project:
    """A folder with an old and a new version of the fake agent."""

    def __init__(self, root):
        self.root = root
        self.versions = ["old", "new"]
        self.config = {
            "version": 1,
            "agent": {
                "command": f"{sys.executable} fake_agent.py",
                "paths": ["fake_agent.py", "behaviour.json"],
                "timeout_seconds": 20,
            },
            "cases": "cases.yaml",
            "limits": {"max_rounds": 3},
            "runner": {"concurrency": 8},
        }
        self.cases = [
            {
                "id": f"case-{i}",
                "input": f"question {i}",
                "expect": {"output": {"contains": "right"}},
            }
            for i in range(12)
        ]
        for name in self.versions:
            (root / name).mkdir()
            shutil.copy(FAKE, root / name)
            self.behave(name)
        self.save()

    def add_cases(self, count):
        """Cases that always pass, so that one bad case hardly moves the average."""
        self.cases += [{"id": f"more-{i}", "input": "x"} for i in range(count)]
        self.save()

    def behave(self, version, **behaviour):
        (self.root / version / "behaviour.json").write_text(json.dumps(behaviour))

    def save(self, version=None):
        for name in [version] if version else self.versions:
            folder = self.root / name
            (folder / "weighbridge.yaml").write_text(yaml.safe_dump(self.config))
            (folder / "cases.yaml").write_text(yaml.safe_dump(self.cases))

    def compare(self, *extra):
        """Returns the exit code and the report."""
        path = self.root / "report.json"
        path.unlink(missing_ok=True)
        code = self.run("compare", "--baseline=old", "--candidate=new", f"--json={path}", *extra)
        return code, json.loads(path.read_text()) if path.exists() else None

    def run(self, *args):
        return main(["--project", str(self.root), *args])

    def start(self, *args):
        """The same in a process of its own, to do something to it while it runs."""
        command = [sys.executable, "-m", "weighbridge.cli", "--project", str(self.root), *args]
        return subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def calls(self, version):
        log = self.root / version / "calls.log"
        return log.read_text().splitlines() if log.exists() else []


class Repo(Project):
    """The same agent in a git repository, with its old version on main."""

    def __init__(self, root):
        super().__init__(root)
        shutil.rmtree(root / "new")
        self.root, self.versions = root / "old", ["."]
        (self.root / ".gitignore").write_text("*.log\nreport.json\n")
        git(self.root, "init", "-b", "main")
        self.commit("old")

    def commit(self, message):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-m", message)

    def compare(self, *extra):
        """Compares main with the working copy, unless told otherwise."""
        path = self.root / "report.json"
        code = self.run("compare", f"--json={path}", *extra)
        return code, json.loads(path.read_text()) if path.exists() else None

    @property
    def checkout(self):
        """Where the only old version is checked out."""
        [folder] = (self.root / ".weighbridge" / "versions").iterdir()
        return folder


def git(folder, *args):
    settings = ["user.name=t", "user.email=t@example.com", "protocol.file.allow=always"]
    command = ["git", *(part for setting in settings for part in ("-c", setting)), *args]
    done = subprocess.run(command, cwd=folder, check=True, capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("weighbridge.budget.MINUTE", 0.5)  # so that waits are short
    return Project(tmp_path)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)
