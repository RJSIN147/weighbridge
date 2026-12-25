"""Run a command safely: with a time limit, and without leaving children behind."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

# The token could approve the agent's own change. Git sets the others in its hooks, where
# they would point every git command at the hook's repository, whatever folder it runs in.
NOT_FOR_CHILDREN = {"GITHUB_TOKEN", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"}


def child_env() -> dict[str, str]:
    """The environment for agents, scorers and git."""
    return {name: value for name, value in os.environ.items() if name not in NOT_FOR_CHILDREN}


@dataclass(frozen=True)
class Finished:
    code: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool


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
        with self._lock:
            if self._closed:
                raise InterruptedError("stopping")
            process = subprocess.Popen(
                shlex.split(command),
                cwd=cwd,
                env=child_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
            self._running.add(process)
        timed_out = False
        try:
            try:
                stdout, stderr = process.communicate(stdin, timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill(process)
                stdout, stderr = process.communicate()
        finally:
            _kill(process)
            with self._lock:
                self._running.discard(process)
        if self._closed:
            raise InterruptedError("stopping")
        seconds = time.monotonic() - started
        return Finished(process.returncode, stdout, stderr, seconds, timed_out)

    def kill_all(self) -> None:
        with self._lock:
            self._closed = True
            for process in self._running:
                _kill(process)


def _kill(process: subprocess.Popen[str]) -> None:
    """Kill the command and anything it started."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
