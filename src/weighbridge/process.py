"""Run a command safely: with a time limit, and without leaving children behind."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

# Of what a command prints, only the end is kept. The result is on its last line.
MAX_OUTPUT = 50_000_000

# The token could approve the agent's own change. Git sets the others in its hooks, where
# they would point every git command at the hook's repository, whatever folder it runs in.
NOT_FOR_CHILDREN = {"GITHUB_TOKEN", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"}


def child_env() -> dict[str, str]:
    """The environment for agents, scorers and git."""
    return {name: value for name, value in os.environ.items() if name not in NOT_FOR_CHILDREN}


def run_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    # A checkout for the gate is no reason to run the project's git hooks.
    command = ["git", "-c", "core.hooksPath=/dev/null", *args]
    return subprocess.run(
        command,
        cwd=cwd,
        env=child_env(),
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",  # a file's name can be any bytes
    )


@dataclass(frozen=True)
class Finished:
    code: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool


class Stopped(Exception):
    """The command was killed by `kill_all`, or never started because of it."""


class ProcessGroup:
    """Starts commands and can kill all of them at once, for Ctrl-C."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen[str]] = set()
        self._closed = False

    def run(
        self,
        command: str,
        *,
        cwd: Path,
        stdin: str = "",
        timeout: float,
    ) -> Finished:
        started = time.monotonic()
        # Files instead of pipes, because something the command leaves running can keep a
        # pipe open. Waiting for the pipe would then take longer than any time limit.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            with self._lock:
                if self._closed:
                    raise Stopped
                process = subprocess.Popen(
                    shlex.split(command),
                    cwd=cwd,
                    env=child_env(),
                    stdin=subprocess.PIPE,
                    stdout=out,
                    stderr=err,
                    text=True,
                    encoding="utf-8",
                    start_new_session=True,
                )
                self._running.add(process)
            timed_out = False
            try:
                process.communicate(stdin, timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                _kill(process)
                process.wait()
                with self._lock:
                    self._running.discard(process)
            if self._closed:
                raise Stopped
            seconds = time.monotonic() - started
            return Finished(process.returncode, read_end(out), read_end(err), seconds, timed_out)

    def kill_all(self) -> None:
        with self._lock:
            self._closed = True
            for process in self._running:
                _kill(process)


def read_end(file: IO[bytes]) -> str:
    file.seek(max(0, file.seek(0, os.SEEK_END) - MAX_OUTPUT))
    return file.read().decode(errors="replace")


def _kill(process: subprocess.Popen[str]) -> None:
    """Kill the command and anything it started."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
