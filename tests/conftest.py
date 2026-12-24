import json
import shutil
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
        for name in ("old", "new"):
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
        for name in [version] if version else ["old", "new"]:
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

    def calls(self, version):
        log = self.root / version / "calls.log"
        return log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path)
