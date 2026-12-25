"""Tell whether files or settings changed, by hashing them."""

from __future__ import annotations

import hashlib
import json
import os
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
        name = os.fsencode(file.relative_to(root) if file != root else file.name)
        if file.is_symlink() or not file.is_file() or not os.access(file, os.R_OK):
            content = os.fsencode(_stand_in(file, follow))
            result.update(name + f"\0{len(content)}\0".encode() + content)
            continue
        if os.access(file, os.X_OK):
            name += b"\0can be started"
        with file.open("rb") as stream:
            result.update(name + f"\0{os.fstat(stream.fileno()).st_size}\0".encode())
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
        return _repository(file)
    return "missing or unreadable"


def _repository(folder: Path) -> str:
    """What is in a submodule or another repository, which git lists as a single entry."""
    if not (folder / ".git").exists():
        # A submodule that nobody fetched. Its commit is known all the same.
        entry = _from_git(["ls-files", "--stage", "--", folder.name], folder.parent)
        return entry.split()[1] if entry else ""
    commit = _from_git(["rev-parse", "HEAD"], folder).strip()
    files = _known_to_git(folder, tracked_only=False)
    new = len(files) > len(_known_to_git(folder, tracked_only=True))
    if new or _from_git(["diff", "--name-only", "HEAD"], folder):
        return f"{commit} and {hash_files(files, folder)}"
    return commit


def in_git(file: Path) -> bool:
    return bool(_from_git(["ls-files", "--", file.name], file.parent))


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
    parts = shlex.split(command)
    # Unlike Path.is_file(), this is fine with a part that is too long for a file name.
    return {part: root / part for part in parts if os.path.isfile(root / part)}
