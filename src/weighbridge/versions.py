"""Turn a git ref or a folder into an agent version that can be run."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import CONFIG_NAME, AgentConfig, Config, ConfigError, load_config
from .hashing import digest, files_named_in, hash_files, list_files
from .process import child_env, read_end, run_git

DATA_FOLDER = ".weighbridge"
SETUP_DONE = "setup-done"
NO_AGENT = "none"
KEEP_CHECKOUTS = 5


class NoConfig(ConfigError):
    """This version has no weighbridge.yaml."""


@dataclass(frozen=True)
class Version:
    name: str
    root: Path
    config: Config
    fingerprint: str
    commit: str | None = None
    has_config: bool = True
    found_at: float = field(default_factory=time.time)

    @property
    def agent(self) -> AgentConfig:
        return self.config.agent

    @property
    def has_agent(self) -> bool:
        return self.fingerprint != NO_AGENT

    @property
    def label(self) -> str:
        if self.commit is None:
            return "working copy" if self.name == "." else self.name
        short = self.commit[:7]
        return short if self.commit.startswith(self.name) else f"{self.name} ({short})"


def data_folder(project: Path) -> Path:
    """Where the gate keeps its database and checkouts, kept out of git."""
    folder = project / DATA_FOLDER
    folder.mkdir(exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n")
    return folder


def usual_baseline(project: Path) -> str:
    """The branch that changes are merged into, if nobody says what to compare with."""
    usual = ("main", "master", "origin/main", "origin/master")
    return next((name for name in usual if _find_commit(name, project)), usual[0])


def resolve(spec: str, project: Path, other: Version | None = None) -> Version:
    """Find the version called `spec`: a git ref, or else a folder. `./main` is always a folder.

    Without a config that can be read, it borrows the one of the `other` version. That is
    normal for a pull request that is only now adding Weighbridge, or that repairs a mistake
    in the config. If the agent's files aren't there either, there is no agent to run.
    """
    if not spec.strip():
        raise ConfigError("the name of a version is empty. Does it come from a variable?")
    commit = _find_commit(spec, project)
    folder = _checkout(commit, project) if commit else (project / spec).resolve()
    if not commit and not folder.is_dir():
        advice = _what_to_compare_with(project)
        raise ConfigError(f"{spec!r} is neither a git ref nor a folder. {advice}")
    if (folder / CONFIG_NAME).exists():
        try:
            config = load_config(folder)
            return Version(spec, folder, config, _fingerprint(folder, config, commit), commit)
        except ConfigError:
            if other is None:
                raise
    if other is None:
        raise NoConfig(f"{spec} has no {CONFIG_NAME}")
    needed = [*other.agent.paths, *files_named_in(other.agent.command, other.root)]
    complete = all((folder / name).exists() for name in needed)
    fingerprint = _fingerprint(folder, other.config, commit) if complete else NO_AGENT
    return Version(spec, folder, other.config, fingerprint, commit, has_config=False)


def unwatched_changes(old: Version, new: Version) -> list[str]:
    """Files that differ between two versions, but that `agent.paths` doesn't cover."""
    found = []
    for version in (old, new):
        root, config = version.root, version.config
        watched = _agent_files(root, config, version.commit)
        skip = _grading_files(root, config).union(*watched.values())
        others = [f for f in list_files(root, tracked_only=bool(version.commit)) if f not in skip]
        found.append({_name(file, root): hash_files([file], root) for file in others})
    before, after = found
    return sorted(name for name in before | after if before.get(name) != after.get(name))


def missing_from_command(version: Version) -> list[str]:
    """What the agent's command needs, but isn't there. Its setup may still install that."""
    if version.agent.setup:
        return []
    program, *rest = shlex.split(version.agent.command)
    where = str(version.root / program) if "/" in program else program
    problems = [] if shutil.which(where) else [f"can't find the program {program!r}"]
    scripts = [part for part in rest if re.fullmatch(r"[\w./-]+\.(py|m?js|ts|sh|rb|jar)", part)]
    return problems + [
        f"{script!r} in the command doesn't exist in {version.root}"
        for script in scripts
        if not (version.root / script).exists()
    ]


def files_not_in_git(version: Version) -> list[str]:
    """Files of a working copy's agent that no commit has yet."""
    if version.commit:
        return []
    root, config = version.root, version.config
    known = set(list_files(root, tracked_only=True))
    files = [file for group in _agent_files(root, config, None).values() for file in group]
    return [_name(file, root) for file in files if file not in known]


def check_unedited(version: Version) -> None:
    """Fail if the agent's files changed after we found this version.

    A run of the new files would be saved as one of the old files, and count for them
    in every later comparison.
    """
    root, config = version.root, version.config
    if version.commit or _fingerprint(root, config, None) == version.fingerprint:
        return
    files = [file for group in _agent_files(root, config, None).values() for file in group]
    edited = [_name(f, root) for f in files if f.exists() and f.stat().st_mtime > version.found_at]
    raise ConfigError(
        f"the agent changed while it was running ({', '.join(edited[:5]) or 'files are gone'})."
        " Run this again to compare the new files. If the agent writes them itself, add them to"
        " .gitignore, or list only the agent's own files in agent.paths"
    )


def run_setup(version: Version) -> Version:
    """Run the version's setup command, unless it was the last one to run in this folder.

    Returns the version as it is now. What setup adds to a working copy is part of it.
    """
    if not version.agent.setup:
        return version
    # Kept in the folder that it's about, so that it's gone when the folder is.
    marker = data_folder(version.root) / SETUP_DONE
    if marker.exists() and marker.read_text() == version.fingerprint:
        return version
    marker.unlink(missing_ok=True)
    # A file instead of a pipe, which a server that setup starts would keep open.
    with tempfile.TemporaryFile() as log:
        try:
            done = subprocess.run(
                shlex.split(version.agent.setup),
                cwd=version.root,
                env=child_env(),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )
        except OSError as error:
            raise ConfigError(f"can't run the setup command of {version.label}: {error}") from error
        if done.returncode:
            problem = read_end(log).strip()[-2000:]
            raise ConfigError(f"setup failed for {version.label}:\n{problem}")
    if not version.commit:
        now = _fingerprint(version.root, version.config, None)
        version = replace(version, fingerprint=now, found_at=time.time())
    marker.write_text(version.fingerprint)
    return version


def _fingerprint(root: Path, config: Config, commit: str | None) -> str:
    """Two versions with the same fingerprint are the same agent."""
    agent = config.agent
    files = _agent_files(root, config, commit)
    parts = {name: hash_files(group, root / name) for name, group in files.items()}
    settings = {name: os.environ.get(name) for name in agent.env}
    return digest({"files": parts, "command": agent.command, "setup": agent.setup, "env": settings})


def _agent_files(root: Path, config: Config, commit: str | None) -> dict[str, list[Path]]:
    """The files that make the agent, for each of its paths.

    What an agent or its setup adds to a checkout isn't part of that commit.
    """
    skip = _grading_files(root, config)
    found = {}
    for name in config.agent.paths:
        path = root / name
        if not path.exists():
            raise ConfigError(f"agent path {name!r} doesn't exist in {root}")
        files = list_files(path, tracked_only=bool(commit))
        found[name] = [file for file in files if file not in skip]
    return found


def _grading_files(root: Path, config: Config) -> set[Path]:
    """The config and the cases. Editing those doesn't make it another agent."""
    return {root / CONFIG_NAME, *(path for name in config.cases for path in root.glob(name))}


def _name(file: Path, root: Path) -> str:
    return file.relative_to(root).as_posix().encode(errors="replace").decode()


def _git(*args: str, cwd: Path) -> str:
    done = run_git(args, cwd)
    if done.returncode:
        raise ConfigError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout.strip()


def _find_commit(ref: str, project: Path) -> str | None:
    if ref.startswith("-"):
        return None
    try:
        done = run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], project)
    except FileNotFoundError:
        return None
    return done.stdout.strip() or None


def _what_to_compare_with(project: Path) -> str:
    try:
        in_git = run_git(["rev-parse", "--git-dir"], project).returncode == 0
    except FileNotFoundError:
        return "Git isn't installed, so name the folder with the old version: --baseline ../before"
    if not in_git:
        return (
            f"{project} isn't in a git repository, so name the folder with the old version:"
            " --baseline ../before"
        )
    if not _find_commit("HEAD", project):
        return "Nothing is committed here yet. Commit the agent first, then edit it"
    return "Say what to compare with, for example: --baseline HEAD~1"


def _checkout(commit: str, project: Path) -> Path:
    """Check a commit out inside the data folder, leaving the working copy alone."""
    target = data_folder(project) / "versions" / commit
    inside = target / _git("rev-parse", "--show-prefix", cwd=project)
    if not _restore(target, commit, inside):
        shutil.rmtree(target, ignore_errors=True)
        # Forced twice, because git keeps the place of an interrupted checkout locked.
        _git("worktree", "add", "--detach", "--force", "--force", str(target), commit, cwd=project)
    os.utime(target)
    # Each one is a copy of the whole repository, often with its own dependencies.
    by_age = sorted(target.parent.iterdir(), key=lambda folder: folder.stat().st_mtime)
    for unused in by_age[:-KEEP_CHECKOUTS]:
        run_git(["worktree", "remove", "--force", "--force", str(unused)], project)
    return inside


def _restore(target: Path, commit: str, project: Path) -> bool:
    """Undo what an agent did to an earlier checkout, or what an interruption left undone."""
    if not (target / ".git").exists():
        return False
    # Both paths are given, so that git can't mistake the project itself for the checkout.
    paths = [f"--git-dir={target / '.git'}", f"--work-tree={target}"]
    if run_git([*paths, "diff", "--quiet", "HEAD"], target).returncode:
        # Some of this may be the work of setup, which then has to run again.
        (project / DATA_FOLDER / SETUP_DONE).unlink(missing_ok=True)
    done = run_git([*paths, "checkout", "--force", "--detach", commit], target)
    return done.returncode == 0
