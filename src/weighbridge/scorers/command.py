"""Score with a command: JSON in on stdin, `{"score": 0..1, "reason": "..."}` out."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from ..budget import TryLater
from ..config import Case, CommandScorer, ConfigError
from ..matching import as_text
from ..process import ProcessGroup
from ..protocol import AgentResult, last_line
from . import ScoreFunction


def command_scorer(settings: CommandScorer, root: Path, processes: ProcessGroup) -> ScoreFunction:
    def score(
        case: Case, result: AgentResult, files: Mapping[str, str | None]
    ) -> tuple[float, str]:
        request = json.dumps(
            {
                "case": case.model_dump(by_alias=True),
                "result": result.model_dump(exclude={"error", "usage"}),
                "files": files,
            }
        )
        try:
            done = processes.run(
                settings.command, cwd=root, stdin=request, timeout=settings.timeout_seconds
            )
        except OSError as error:
            raise ConfigError(f"can't start the scorer: {error}") from error
        if done.timed_out:
            raise TryLater(f"the scorer took over {settings.timeout_seconds:g}s")
        if done.code:
            raise ConfigError(
                f"the scorer failed on case {case.id}:\n{done.stderr.strip()[-2000:]}"
            )
        try:
            reply = last_line(done.stdout)
            value, reason = float(reply["score"]), as_text(reply.get("reason") or "")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ConfigError(
                f"the scorer's reply for case {case.id} isn't valid: {done.stdout.strip()[-200:]!r}"
            ) from error
        if not 0 <= value <= 1:
            raise ConfigError(f"the scorer gave case {case.id} {value}, not a score from 0 to 1")
        return value, reason

    return score
