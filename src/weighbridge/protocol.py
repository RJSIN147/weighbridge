"""The JSON exchanged with an agent."""

from __future__ import annotations

import json
import math
import re
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from .matching import as_text

PROTOCOL_VERSION = 1


class ProtocolError(ValueError):
    """The agent printed something that isn't a valid result."""


# Bookkeeping that can't be read is no reason to call an agent broken.


def _amount(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if 0 <= number < math.inf else 0


def _seconds(value: Any) -> float | None:
    """How long to wait. A huge number is the time of day instead."""
    try:
        number = max(float(value), 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number < 1e9 else None


Count = Annotated[int, BeforeValidator(lambda value: int(_amount(value)))]


class Action(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tool: str
    args: Annotated[dict[str, Any], BeforeValidator(lambda args: args or {})] = {}
    result: Any = None


class Usage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requests: Count = 0
    input_tokens: Count = 0
    output_tokens: Count = 0
    cost_usd: Annotated[float, BeforeValidator(_amount)] = 0

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class AgentError(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: Annotated[str, BeforeValidator(as_text)] = "no reason given"
    retryable: Annotated[bool, BeforeValidator(bool)] = False
    retry_after: Annotated[float | None, BeforeValidator(_seconds)] = None


class AgentResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    output: Any = None
    actions: list[Action] = Field(default_factory=list)
    state: Any = None
    usage: Annotated[Usage, BeforeValidator(lambda v: v if isinstance(v, dict | Usage) else {})] = (
        Field(default_factory=Usage)
    )
    error: Annotated[
        AgentError | None,
        BeforeValidator(lambda v: v if isinstance(v, dict | AgentError | None) else {"message": v}),
    ] = None


def build_request(case_id: str, case_input: Any, round_number: int, workdir: str) -> str:
    return json.dumps(
        {
            "protocol": PROTOCOL_VERSION,
            "case": case_id,
            "input": case_input,
            "round": round_number,
            "workdir": workdir,
        }
    )


def last_line(stdout: str) -> Any:
    """Read the JSON on the last line of stdout, so earlier logging is harmless."""
    # Not splitlines(), which also splits at characters that JSON allows inside text.
    lines = [line for line in re.split(r"[\r\n]", stdout) if line.strip()]
    if not lines:
        raise ProtocolError("it printed nothing")
    try:
        data = json.loads(lines[-1])
        # Half an emoji is valid JSON, but it can't be saved or printed.
        return json.loads(json.dumps(data, ensure_ascii=False).encode(errors="replace"))
    except (ValueError, RecursionError) as error:
        raise ProtocolError(f"the last line of output isn't JSON: {lines[-1][:200]!r}") from error


def parse_result(stdout: str) -> AgentResult:
    data = last_line(stdout)
    if not isinstance(data, dict) or not ("output" in data or data.get("error")):
        raise ProtocolError("the result must be a JSON object with an 'output' or an 'error'")
    try:
        # Null means the same as leaving it out.
        return AgentResult.model_validate({k: v for k, v in data.items() if v is not None})
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ProtocolError(f"bad field {where!r}: {first['msg']}") from error
