"""Load API keys and other settings from a `.env` file."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .hashing import in_git


def load_env_file(project: Path) -> None:
    """Load the nearest `.env`, without replacing anything already set.

    One that is in git is part of the agent. Both versions have their own then, and the new
    one's settings must not reach the old version.
    """
    for folder in (project, *project.parents):
        path = folder / ".env"
        if path.is_file() and not in_git(path):
            for name, value in read_env(path.read_text()).items():
                os.environ.setdefault(name, value)
            return
        if (folder / ".git").exists():
            return


def read_env(text: str) -> dict[str, str]:
    found = {}
    for line in text.splitlines():
        name, equals, value = line.strip().removeprefix("export ").partition("=")
        if equals and name.strip().isidentifier():
            quoted = re.match(r"""\s*(['"])(.*?)\1\s*(#.*)?$""", value)
            found[name.strip()] = quoted[2] if quoted else re.split(r"\s#", value)[0].strip()
    return found
