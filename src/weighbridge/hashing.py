"""Tell whether files or settings changed, by hashing them."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import Any

from .process import run_git


def digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


# Not part of an agent, even where git doesn't ignore them.
IGNORED = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".weighbridge",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".DS_Store",
    ".env",
}


def list_files(path: Path, *, tracked_only: bool = False) -> list[Path]:
    """Every file in a folder, or the file itself.

    In a git repository, files git ignores are left out. Otherwise an agent that writes
    a log or cache would look like a new version after every run.
    """
    if not path.is_dir():
        return [path]
    return _known_to_git(path, tracked_only) or walk(path)


def hash_tree(path: Path) -> str:
    """Hash a file or folder by content."""
    return hash_files(list_files(path), path)


def hash_files(files: Iterable[Path], root: Path, *, follow: bool = True) -> str:
    result = hashlib.sha256()
    for file in files:
        name = file.relative_to(root).as_posix() if file != root else file.name
        if file.is_symlink() or not file.is_file() or not os.access(file, os.R_OK):
            content = _stand_in(file, follow).encode()
            result.update(f"{name}\0{len(content)}\0".encode() + content)
            continue
        with file.open("rb") as stream:
            result.update(f"{name}\0{os.fstat(stream.fileno()).st_size}\0".encode())
            # In parts, because an agent's folder can hold files bigger than the memory.
            while part := stream.read(1 << 20):
                result.update(part)
    return result.hexdigest()


def _stand_in(file: Path, follow: bool) -> str:
    """What to hash for something that isn't an ordinary file."""
    if file.is_symlink():
        # What it points to can change while the link stays the same. In a folder it points
        # to, other links to folders aren't followed, because they may lead back here.
        target = Path(os.path.realpath(file))
        files = [target] if target.is_file() else []
        if follow and target.is_dir():
            files = _known_to_git(target, tracked_only=False)
        return f"{file.readlink()} {hash_files(files, target, follow=False)}"
    if file.is_dir():
        # Git lists a submodule as a single entry. Its commit says what is in it.
        status = _from_git(["submodule", "status", "--", file.name], file.parent)
        return " ".join(re.findall(r"[0-9a-f]{40,}", status))
    return "missing or unreadable"


def _known_to_git(folder: Path, tracked_only: bool) -> list[Path]:
    command = ["ls-files", "-z", "--cached"]
    if not tracked_only:
        command += ["--others", "--exclude-standard"]
        command += [f"--exclude={name}" for name in sorted(IGNORED)]
    names = sorted(set(_from_git(command, folder).split("\0")) - {""})
    paths = [folder / name for name in names]
    return [path for path in paths if path.exists() or path.is_symlink()]


def _from_git(args: list[str], folder: Path) -> str:
    """What git prints, or nothing if it isn't there or fails."""
    try:
        done = run_git(args, folder)
    except FileNotFoundError:
        return ""
    return done.stdout if done.returncode == 0 else ""


def walk(folder: Path, skip: Collection[str] = IGNORED) -> list[Path]:
    """Every file in a folder, without asking git."""
    found = []
    for entry in sorted(folder.iterdir()):
        if entry.name in skip:
            continue
        if entry.is_dir() and not entry.is_symlink():
            found += walk(entry, skip)
        elif entry.is_file() or entry.is_symlink():
            found.append(entry)
    return found


def files_named_in(command: str, root: Path) -> dict[str, Path]:
    """The scripts a command mentions."""
    return {part: root / part for part in shlex.split(command) if (root / part).is_file()}
