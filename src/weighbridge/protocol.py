"""The JSON exchanged with an agent."""

from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

PROTOCOL_VERSION = 1


class ProtocolError(ValueError):
    """The agent printed something that isn't a valid result."""


class Action(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tool: str
    args: Annotated[dict[str, Any], BeforeValidator(lambda args: args or {})] = {}
    result: Any = None


class Usage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requests: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0, allow_inf_nan=False)

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class AgentError(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: str
    retryable: bool = False
    retry_after: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class AgentResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    output: Any = None
    actions: list[Action] = Field(default_factory=list)
    state: Any = None
    usage: Usage = Field(default_factory=Usage)
    error: AgentError | None = None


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


def parse_result(stdout: str) -> AgentResult:
    """Read the result from the last line of stdout, so earlier logging is harmless."""
    # Not splitlines(), which also splits at characters that JSON allows inside text.
    lines = [line for line in stdout.split("\n") if line.strip()]
    if not lines:
        raise ProtocolError("the agent printed nothing")
    try:
        data = json.loads(lines[-1])
        # Half an emoji is valid JSON, but it can't be saved or printed.
        data = json.loads(json.dumps(data, ensure_ascii=False).encode(errors="replace"))
    except (ValueError, RecursionError) as error:
        raise ProtocolError(f"the last line of output isn't JSON: {lines[-1][:200]!r}") from error
    if not isinstance(data, dict) or not ({"output", "error"} & data.keys()):
        raise ProtocolError("the result must be a JSON object with an 'output' or an 'error'")
    try:
        # Null means the same as leaving it out.
        return AgentResult.model_validate({k: v for k, v in data.items() if v is not None})
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ProtocolError(f"bad field {where!r}: {first['msg']}") from error
