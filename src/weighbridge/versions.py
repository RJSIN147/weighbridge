"""Turn a git ref or a folder into an agent version that can be run."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import (
    CONFIG_NAME,
    AgentConfig,
    Config,
    ConfigError,
    digest,
    files_named_in,
    hash_tree,
    list_files,
    load_config,
)
from .process import child_env

DATA_FOLDER = ".weighbridge"
NO_AGENT = "none"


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


def resolve(spec: str, project: Path, other: Version | None = None) -> Version:
    """Find the version called `spec`: a folder if one exists, otherwise a git ref.

    Without a config of its own, it borrows the one of the `other` version. That is
    normal for a pull request that is only now adding Weighbridge. If the agent's
    files aren't there either, the version has no agent to run.
    """
    folder = (project / spec).resolve()
    commit = None
    if not folder.is_dir():
        commit, folder = _checkout(spec, project)
    if (folder / CONFIG_NAME).exists():
        config = load_config(folder)
        return Version(spec, folder, config, _fingerprint(folder, config), commit)
    if other is None:
        raise NoConfig(f"{spec} has no {CONFIG_NAME}")
    needed = [*other.agent.paths, *files_named_in(other.agent.command, other.root)]
    complete = all((folder / name).exists() for name in needed)
    fingerprint = _fingerprint(folder, other.config) if complete else NO_AGENT
    return Version(spec, folder, other.config, fingerprint, commit, has_config=False)


def unwatched_changes(old: Version, new: Version) -> list[str]:
    """Files that differ between two versions, but that `agent.paths` doesn't cover."""
    found = []
    for version in (old, new):
        watched = [version.root / name for name in version.agent.paths]
        skip = _grading_files(version.root, version.config)
        found.append(
            {
                file.relative_to(version.root).as_posix(): hash_tree(file)
                for file in list_files(version.root)
                if file not in skip
                and not any(file == path or path in file.parents for path in watched)
            }
        )
    before, after = found
    return sorted(name for name in before | after if before.get(name) != after.get(name))


def run_setup(version: Version, data: Path) -> None:
    """Run the version's setup command once per version."""
    if not version.agent.setup:
        return
    marker = data / "setup" / digest([version.fingerprint, str(version.root)])
    if marker.exists():
        return
    done = subprocess.run(
        shlex.split(version.agent.setup),
        cwd=version.root,
        env=child_env(),
        capture_output=True,
        text=True,
    )
    if done.returncode:
        raise ConfigError(f"setup failed for {version.label}:\n{done.stderr.strip()[-2000:]}")
    marker.parent.mkdir(exist_ok=True)
    marker.touch()


def _fingerprint(root: Path, config: Config) -> str:
    """Two versions with the same fingerprint are the same agent."""
    agent, parts = config.agent, {}
    for name in agent.paths:
        path = root / name
        if not path.exists():
            raise ConfigError(f"agent path {name!r} doesn't exist in {root}")
        parts[name] = hash_tree(path, skip=_grading_files(root, config))
    settings = {name: os.environ.get(name) for name in agent.env}
    return digest({"files": parts, "command": agent.command, "setup": agent.setup, "env": settings})


def _grading_files(root: Path, config: Config) -> set[Path]:
    """The config and the cases. Editing those doesn't make it another agent."""
    return {root / CONFIG_NAME, *(path for name in config.cases for path in root.glob(name))}


def _git(*args: str, cwd: Path) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise ConfigError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout.strip()


def _checkout(ref: str, project: Path) -> tuple[str, Path]:
    """Check the ref out next to the project, leaving the working copy alone."""
    if ref.startswith("-"):
        raise ConfigError(f"{ref!r} isn't a valid git ref")
    try:
        top = Path(_git("rev-parse", "--show-toplevel", cwd=project))
        commit = _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=project)
    except ConfigError:
        raise ConfigError(
            f"{ref!r} is neither a folder nor a git ref."
            " Say what to compare with, for example: --baseline HEAD~1"
        ) from None
    target = data_folder(project) / "versions" / commit
    if not (target / ".git").exists():
        if target.exists():
            shutil.rmtree(target)
        _git("worktree", "prune", cwd=project)
        _git("worktree", "add", "--detach", "--force", str(target), commit, cwd=project)
    return commit, target / project.resolve().relative_to(top.resolve())
