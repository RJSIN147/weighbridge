"""Scorers judge what the built-in checks can't."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..config import Case, CommandScorer, Suite
from ..process import ProcessGroup
from ..protocol import AgentResult

# Returns a score from 0 to 1, and the reason for it.
ScoreFunction = Callable[[Case, AgentResult], tuple[float, str]]


class ScorerUnavailable(Exception):
    """The scorer can't answer now, but might later."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def build_scorer(suite: Suite, processes: ProcessGroup) -> ScoreFunction | None:
    settings = suite.config.scorer
    if settings is None:
        return None
    if isinstance(settings, CommandScorer):
        from .command import command_scorer

        return command_scorer(settings, Path(suite.root), processes)
    from .deepeval import deepeval_scorer

    return deepeval_scorer(settings)
