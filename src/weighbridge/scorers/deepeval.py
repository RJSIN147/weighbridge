"""Score with DeepEval's GEval metric, using any OpenAI-compatible judge.

It needs the `deepeval` extra.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

from ..budget import TryLater
from ..config import Case, ConfigError, DeepEvalScorer
from ..matching import as_text
from ..protocol import AgentResult
from . import ScoreFunction


def deepeval_scorer(settings: DeepEvalScorer) -> ScoreFunction:
    # Set before the import: DeepEval reports usage to its makers unless told not to.
    os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
    os.environ.setdefault("ERROR_REPORTING", "NO")
    try:
        from deepeval.metrics import GEval
        from deepeval.models import DeepEvalBaseLLM
        from deepeval.test_case import LLMTestCase, SingleTurnParams
    except ImportError as error:
        raise ConfigError(
            "this project scores with DeepEval, which needs an extra. Install it with:\n"
            'uv tool install "weighbridge[deepeval] @ git+https://github.com/RJSIN147/weighbridge"'
        ) from error
    key = os.environ.get(settings.api_key_env, "")
    if not key:
        raise ConfigError(f"the DeepEval judge needs {settings.api_key_env} to be set")

    class Judge(DeepEvalBaseLLM):  # type: ignore[misc]
        def load_model(self) -> Any:
            return self

        def get_model_name(self) -> str:
            return settings.model

        def generate(self, prompt: str, schema: Any = None) -> Any:
            text = _ask(settings, key, prompt, as_json=schema is not None)
            return schema.model_validate_json(text) if schema is not None else text

        async def a_generate(self, prompt: str, schema: Any = None) -> Any:
            return self.generate(prompt, schema)

    judge = Judge()

    def score(
        case: Case, result: AgentResult, files: Mapping[str, str | None]
    ) -> tuple[float, str]:
        actions = [{"tool": action.tool, "args": action.args} for action in result.actions]
        seen = f"{as_text(result.output)}\n\nActions taken: {json.dumps(actions)}"
        if files:
            seen += f"\n\nFiles left behind: {json.dumps(files, ensure_ascii=False)}"
        test_case = LLMTestCase(input=as_text(case.input), actual_output=seen)
        values, reasons = [], []
        for wanted in settings.metrics:
            metric = GEval(
                name=wanted.name,
                evaluation_steps=wanted.steps,
                evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
                model=judge,
                async_mode=False,
            )
            try:
                metric.measure(test_case, _show_indicator=False)
            except ValueError as error:
                raise TryLater("the judge's answer wasn't valid JSON") from error
            values.append(float(metric.score))
            reasons.append(f"{wanted.name} {metric.score:.2f}: {metric.reason}")
        if settings.pass_at is not None:
            return float(all(value >= settings.pass_at for value in values)), " | ".join(reasons)
        return sum(values) / len(values), " | ".join(reasons)

    return score


def _ask(settings: DeepEvalScorer, key: str, prompt: str, *, as_json: bool) -> str:
    body: dict[str, Any] = {
        "model": settings.model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        **settings.options,
    }
    if as_json:
        body["response_format"] = {"type": "json_object"}
    request = urllib.request.Request(
        f"{settings.base_url.rstrip('/')}/chat/completions",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "weighbridge",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            reply = json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:300]
        if error.code == 429 or error.code >= 500:
            raise TryLater(f"the judge: HTTP {error.code}: {detail}", _seconds(error)) from error
        raise ConfigError(f"the DeepEval judge refused, HTTP {error.code}: {detail}") from error
    except OSError as error:
        raise TryLater(f"the judge can't be reached: {error}") from error
    return str(reply["choices"][0]["message"]["content"])


def _seconds(error: urllib.error.HTTPError) -> float | None:
    try:
        return float(error.headers.get("retry-after", ""))
    except ValueError:
        return None
