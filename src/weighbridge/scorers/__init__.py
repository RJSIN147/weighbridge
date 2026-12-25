"""Scorers judge what the built-in checks can't."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from ..config import Case, CommandScorer, Suite
from ..process import ProcessGroup
from ..protocol import AgentResult

# Gets the case, the agent's result and the files that the case mentions. Returns a score from
# 0 to 1 and the reason for it. Raises TryLater if it can't answer now.
ScoreFunction = Callable[[Case, AgentResult, Mapping[str, str | None]], tuple[float, str]]


def build_scorer(suite: Suite, processes: ProcessGroup) -> ScoreFunction | None:
    settings = suite.config.scorer
    if settings is None:
        return None
    if isinstance(settings, CommandScorer):
        from .command import command_scorer

        return command_scorer(settings, Path(suite.root), processes)
    from .deepeval import deepeval_scorer

    return deepeval_scorer(settings)
