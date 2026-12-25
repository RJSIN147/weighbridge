"""Read and check `weighbridge.yaml` and the case files."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
from collections.abc import Collection
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .decide import Limits
from .matching import condition_problems, missing_dollars

CONFIG_NAME = "weighbridge.yaml"
YAML_TAG = "tag:yaml.org,2002:"


class ConfigError(ValueError):
    """Something in the project's files needs fixing."""


def _check_conditions(value: Any) -> Any:
    if problems := condition_problems(value):
        raise ValueError(problems[0])
    return value


def _check_arguments(value: dict[str, Any]) -> dict[str, Any]:
    if any(name.startswith("$") for name in value):
        raise ValueError("a condition needs an argument's name, as in {amount: {$gt: 200}}")
    return value


def _check_pattern(value: str) -> str:
    try:
        re.compile(value)
    except re.error as error:
        raise ValueError(f"{value!r} isn't a valid regular expression: {error}") from error
    return value


def _check_command(value: str) -> str:
    if not shlex.split(value):  # which also notices a quote that isn't closed
        raise ValueError("the command is empty")
    return value


Conditions = Annotated[Any, AfterValidator(_check_conditions)]
Fields = Annotated[dict[str, Any], AfterValidator(_check_conditions)]
Arguments = Annotated[Fields, AfterValidator(_check_arguments)]
Pattern = Annotated[str, AfterValidator(_check_pattern)]
Command = Annotated[str, AfterValidator(_check_command)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolMatch(Strict):
    tool: str
    with_: Arguments = Field(default_factory=dict, alias="with")


class Rule(Strict):
    """One rule about the tools an agent calls. Exactly one kind must be set."""

    must_call: str | None = None
    never: str | None = None
    at_most: dict[str, int] | None = None
    order: list[str] | None = Field(default=None, min_length=2)
    only: list[str] | None = None

    with_: Arguments = Field(default_factory=dict, alias="with")
    times: int | None = Field(default=None, ge=1)
    unless_before: str | ToolMatch | None = None
    critical: bool | None = None

    @model_validator(mode="after")
    def _check(self) -> Rule:
        kinds = [k for k in ("must_call", "never", "at_most", "order", "only") if self._set(k)]
        if len(kinds) != 1:
            raise ValueError("a rule needs exactly one of must_call, never, at_most, order, only")
        kind = kinds[0]
        if self.with_ and kind not in ("must_call", "never"):
            raise ValueError("'with' only works with must_call and never")
        if self.times is not None and kind != "must_call":
            raise ValueError("'times' only works with must_call")
        if self.unless_before is not None and kind != "never":
            raise ValueError("'unless_before' only works with never")
        return self

    @property
    def tools(self) -> set[str]:
        """The tools this rule needs to recognise to check anything."""
        before = self.unless_before
        named = {self.never, before.tool if isinstance(before, ToolMatch) else before}
        return {tool for tool in named if tool} | set(self.at_most or ()) | set(self.order or ())

    def _set(self, name: str) -> bool:
        return getattr(self, name) is not None

    @property
    def is_critical(self) -> bool:
        return self.never is not None if self.critical is None else self.critical


class OutputCheck(Strict):
    equals: Conditions = None
    contains: list[str] = Field(default_factory=list)
    not_contains: list[str] = Field(default_factory=list)
    matches: Pattern | None = None
    fields: Fields | None = None

    @field_validator("contains", "not_contains", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        items = value if isinstance(value, list) else [value]
        # YAML reads an unquoted 30 as a number.
        return [str(item) if type(item) in (int, float) else item for item in items]


class FileCheck(Strict):
    exists: bool = True
    equals: str | None = None
    contains: str | None = None


class Expect(Strict):
    output: OutputCheck | None = None
    state: Conditions = None
    files: dict[str, FileCheck] = Field(default_factory=dict)


class Case(Strict):
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$", max_length=80)
    input: Any
    expect: Expect = Field(default_factory=Expect)
    rules: list[Rule] = Field(default_factory=list)
    fixture: str | None = None
    note: str | None = None


class AgentConfig(Strict):
    command: Command
    setup: Command | None = None
    paths: list[str] = Field(default_factory=lambda: ["."], min_length=1)
    env: list[str] = Field(default_factory=list)
    timeout_seconds: float = Field(default=120, gt=0)


class CommandScorer(Strict):
    type: Literal["command"]
    command: Command
    timeout_seconds: float = Field(default=60, gt=0)


class DeepEvalMetric(Strict):
    name: str
    steps: list[str] = Field(min_length=1)


class DeepEvalScorer(Strict):
    type: Literal["deepeval"]
    model: str
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "OPENAI_API_KEY"
    metrics: list[DeepEvalMetric] = Field(min_length=1)
    pass_at: float | None = Field(default=None, gt=0, le=1)
    # Sent to the judge as they are, for example max_completion_tokens.
    options: dict[str, Any] = Field(default_factory=dict)


Scorer = Annotated[CommandScorer | DeepEvalScorer, Field(discriminator="type")]


class LimitsConfig(Strict):
    max_drop: float = Field(default=0.10, gt=0, lt=1)
    confidence: float = Field(default=0.95, gt=0.5, lt=1)
    # With a single run per case, nothing separates a change from bad luck.
    min_rounds: int = Field(default=2, ge=2)
    max_rounds: int = Field(default=8, ge=2, le=50)

    @model_validator(mode="after")
    def _ordered(self) -> LimitsConfig:
        if self.min_rounds > self.max_rounds:
            raise ValueError("min_rounds can't be larger than max_rounds")
        return self

    def to_limits(self) -> Limits:
        return Limits(**self.model_dump())


class BudgetConfig(Strict):
    requests_per_minute: int | None = Field(default=None, gt=0)
    requests_per_day: int | None = Field(default=None, gt=0)
    tokens_per_minute: int | None = Field(default=None, gt=0)
    tokens_per_day: int | None = Field(default=None, gt=0)


class RunnerConfig(Strict):
    concurrency: int = Field(default=4, ge=1, le=64)
    retries: int = Field(default=3, ge=0)
    max_wait_seconds: float = Field(default=120, ge=0)
    reuse_days: float = Field(default=7, ge=0)


class GitHubConfig(Strict):
    allow_author_decision: bool = False


class Config(Strict):
    version: Literal[1]
    agent: AgentConfig
    cases: list[str] = Field(min_length=1)
    rules: list[Rule] = Field(default_factory=list)
    scorer: Scorer | None = None
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    runner: RunnerConfig = Field(default_factory=RunnerConfig)
    github: GitHubConfig = Field(default_factory=GitHubConfig)

    @field_validator("cases", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value

    @field_validator("cases")
    @classmethod
    def _inside_the_folder(cls, value: list[str]) -> list[str]:
        for name in value:
            if not Path(name).name or Path(name).is_absolute():
                raise ValueError(f"{name!r} must be a file in this folder, or a pattern for some")
        return value


class Suite(BaseModel):
    """A project's config and cases, plus the folder they came from."""

    model_config = ConfigDict(frozen=True)

    root: Path
    config: Config
    cases: tuple[Case, ...]

    def missing_dollars(self) -> list[str]:
        """Conditions that look like they lost their `$`, and so would never match."""
        rules = [*self.config.rules, *(rule for case in self.cases for rule in case.rules)]
        expected = [case.expect.model_dump() for case in self.cases]
        return sorted(missing_dollars([*(rule.model_dump() for rule in rules), *expected]))

    def scoring_hash(self, case: Case) -> str:
        """Changes when anything that affects this case's score changes."""
        scorer = self.config.scorer.model_dump() if self.config.scorer else None
        if isinstance(self.config.scorer, CommandScorer):
            # Editing the scorer's script has to rescore the runs.
            scripts = files_named_in(self.config.scorer.command, self.root)
            files = {name: hash_tree(path) for name, path in scripts.items()}
            scorer = {**(scorer or {}), "files": files}
        return digest(
            {
                "case": case.model_dump(by_alias=True, exclude={"note"}),
                "rules": [rule.model_dump(by_alias=True) for rule in self.config.rules],
                "scorer": scorer,
            }
        )

    def grading_hash(self) -> str:
        """Changes when a pull request edits how it is judged."""
        return digest(
            {
                "cases": {case.id: self.scoring_hash(case) for case in self.cases},
                "inputs": {case.id: self.input_hash(case) for case in self.cases},
                "limits": self.config.limits.model_dump(),
            }
        )

    def input_hash(self, case: Case) -> str:
        """Changes when what the agent is given changes."""
        fixture = hash_tree(self.root / case.fixture) if case.fixture else None
        return digest({"id": case.id, "input": case.input, "fixture": fixture})


def digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


IGNORED_FOLDERS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".weighbridge",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}


def list_files(folder: Path) -> list[Path]:
    """Every file in a folder. In a git repository, files git ignores are left out.

    Otherwise an agent that writes a log or cache would look like a new version
    after every run.
    """
    return _known_to_git(folder) or _walk(folder)


def hash_tree(path: Path, skip: Collection[Path] = ()) -> str:
    """Hash a file or folder by content."""
    result = hashlib.sha256()
    for file in [path] if path.is_file() else list_files(path):
        if file in skip:
            continue
        name = file.relative_to(path).as_posix() if file != path else file.name
        content = str(file.readlink()).encode() if file.is_symlink() else file.read_bytes()
        result.update(f"{name}\0{len(content)}\0".encode())
        result.update(content)
    return result.hexdigest()


def _known_to_git(folder: Path) -> list[Path]:
    command = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    try:
        listed = subprocess.run(command, cwd=folder, capture_output=True, text=True)
    except FileNotFoundError:
        return []
    names = sorted(set(listed.stdout.split("\0")) - {""}) if listed.returncode == 0 else []
    paths = [folder / name for name in names]
    return [path for path in paths if path.is_file() or path.is_symlink()]


def _walk(folder: Path) -> list[Path]:
    found = []
    for entry in sorted(folder.iterdir()):
        if entry.name in IGNORED_FOLDERS or entry.name == ".env":
            continue
        if entry.is_dir() and not entry.is_symlink():
            found += _walk(entry)
        elif entry.is_file() or entry.is_symlink():
            found.append(entry)
    return found


def files_named_in(command: str, root: Path) -> dict[str, Path]:
    """The scripts a command mentions."""
    return {part: root / part for part in command.split() if (root / part).is_file()}


class _Loader(yaml.SafeLoader):
    """Reads YAML as the JSON that agents get and send.

    Names are text. So are dates, times such as 12:30, and words such as yes and no,
    which YAML would turn into something else.
    """

    def compose_scalar_node(self, anchor: Any) -> Any:
        node = super().compose_scalar_node(anchor)
        kind = node.tag.removeprefix(YAML_TAG)
        if (
            kind == "timestamp"
            or (kind in ("int", "float") and ":" in node.value)
            or (kind == "bool" and node.value.lower() not in ("true", "false"))
        ):
            node.tag = f"{YAML_TAG}str"
        return node

    def compose_mapping_node(self, anchor: Any) -> Any:
        node = super().compose_mapping_node(anchor)
        seen = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag == f"{YAML_TAG}merge":
                continue
            if key.value in seen:
                # YAML would keep only the last one, and a rule would be lost.
                problem = f"{key.value!r} is there twice"
                raise yaml.composer.ComposerError(None, None, problem, key.start_mark)
            seen.add(key.value)
            key.tag = f"{YAML_TAG}str"
        return node


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.load(path.read_text(encoding="utf-8"), _Loader)
    except FileNotFoundError:
        raise ConfigError(f"{path} doesn't exist") from None
    except UnicodeDecodeError as error:
        raise ConfigError(f"{path} isn't UTF-8 text: {error}") from error
    except yaml.YAMLError as error:
        raise ConfigError(f"{path} isn't valid YAML: {error}") from error


def _explain(path: Path, error: ValidationError, prefix: str = "") -> ConfigError:
    lines = []
    for item in error.errors():
        where = ".".join(str(part) for part in item["loc"])
        lines.append(
            f"  {prefix}{where or '(top level)'}: {item['msg'].removeprefix('Value error, ')}"
        )
    return ConfigError(f"{path} has problems:\n" + "\n".join(lines))


def load_config(root: Path) -> Config:
    path = root / CONFIG_NAME
    data = _read_yaml(path)
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain settings, not {type(data).__name__}")
    try:
        return Config.model_validate(data)
    except ValidationError as error:
        raise _explain(path, error) from error


def load_suite(root: Path) -> Suite:
    config = load_config(root)
    cases: list[Case] = []
    for pattern in config.cases:
        paths = sorted(root.glob(pattern))
        if not paths:
            raise ConfigError(f"no case file matches {pattern!r} in {root}")
        for path in paths:
            entries = _read_yaml(path)
            if not isinstance(entries, list):
                raise ConfigError(f"{path} must be a list of cases")
            for number, entry in enumerate(entries, 1):
                try:
                    cases.append(Case.model_validate(entry))
                except ValidationError as error:
                    label = entry.get("id", number) if isinstance(entry, dict) else number
                    raise _explain(path, error, f"case {label}: ") from error
    if not cases:
        raise ConfigError("there are no cases to run")
    seen: set[str] = set()
    for case in cases:
        if case.id in seen:
            raise ConfigError(f"two cases share the id {case.id!r}")
        seen.add(case.id)
        if case.fixture and not (root / case.fixture).is_dir():
            raise ConfigError(f"case {case.id}: fixture folder {case.fixture!r} doesn't exist")
    return Suite(root=root, config=config, cases=tuple(cases))
