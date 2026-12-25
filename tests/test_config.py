import re
from pathlib import Path

import pytest

from weighbridge.cli import main
from weighbridge.config import (
    AgentConfig,
    BudgetConfig,
    Config,
    ConfigError,
    GitHubConfig,
    LimitsConfig,
    RunnerConfig,
    load_suite,
)

CONFIG = "version: 1\nagent: {command: python agent.py}\ncases: cases.yaml\n"


def write(root, config=CONFIG, cases="- {id: a, input: hi}\n"):
    (root / "weighbridge.yaml").write_text(config)
    (root / "cases.yaml").write_text(cases)
    return root


def test_loads_a_small_project(tmp_path):
    suite = load_suite(write(tmp_path))
    assert [case.id for case in suite.cases] == ["a"]
    assert suite.config.limits.max_drop == 0.10


@pytest.mark.parametrize(
    ("config", "cases", "message"),
    [
        (CONFIG + "limts: {}\n", "- {id: a, input: hi}", "limts"),
        (CONFIG + "limits: {min_rounds: 9}\n", "- {id: a, input: hi}", "min_rounds"),
        (CONFIG, "- {id: a, input: 1}\n- {id: a, input: 2}", "share the id"),
        (CONFIG, "- {id: a, input: 1, rules: [{nver: x}]}", "case a: rules.0.nver"),
        (CONFIG, "- {id: a, input: 1, fixture: gone}", "fixture folder"),
        (CONFIG, "[]", "no cases"),
        (CONFIG.replace("cases.yaml", "other.yaml"), "[]", "no case file"),
        ("just text", "[]", "must contain settings"),
        (CONFIG + "rules: [{never: x, never: y}]", "[]", "'never' is there twice"),
        (CONFIG.replace("python agent.py", '"python \'agent.py"'), "[]", "No closing quotation"),
        (CONFIG.replace("python agent.py", '""'), "[]", "command is empty"),
        (CONFIG.replace("cases.yaml", "."), "[]", "must be a file in this folder"),
        (CONFIG.replace("cases.yaml", "/cases.yaml"), "[]", "must be a file in this folder"),
        (CONFIG, "- {id: a, input: 1, expect: {output: {matches: '('}}}", "regular expression"),
        (CONFIG, "- {id: a, input: 1, expect: {output: {equals: {$is: 1}}}}", "condition '\\$is'"),
        (CONFIG, "- {id: a, input: 1, expect: {output: {fields: {n: {$is: 1}}}}}", "'\\$is'"),
        (CONFIG, "- {id: a, input: 1, expect: {state: {n: {$is: 1}}}}", "'\\$is'"),
        # Without anything after them, these would quietly check or limit nothing.
        (CONFIG + "budget:\n", "- {id: a, input: 1}", "'budget' is empty"),
        (CONFIG, "- {id: a, input: 1, expect: {state: }}", "'state' is empty"),
        (CONFIG, "- {id: a, input: 1, expect: {output: {equals: null}}}", "'equals' is empty"),
        (CONFIG, "- {id: a, input: 1, rules: [{never: x, unless_before: }]}", "'unless_before' is"),
    ],
)
def test_mistakes_are_explained(tmp_path, config, cases, message):
    with pytest.raises(ConfigError, match=message):
        load_suite(write(tmp_path, config, cases))


@pytest.mark.parametrize("text", ["2026-03-20", "12:30", "yes", "No", "off", "=", "<<", "1.2.3"])
def test_only_what_json_knows_is_more_than_text(tmp_path, text):
    [case] = load_suite(write(tmp_path, cases=f"- {{id: a, input: [{text}]}}")).cases
    assert case.input == [text]


@pytest.mark.parametrize(
    "text", ["02134", "010", "-01", "0x1F", "0o7", "1_000", "+4930", "1.", ".inf"]
)
def test_a_code_that_looks_a_bit_like_a_number_stays_text(tmp_path, text):
    [case] = load_suite(write(tmp_path, cases=f"- {{id: a, input: [{text}]}}")).cases
    assert case.input == [text]


def test_values_that_json_knows(tmp_path):
    cases = "- {id: a, input: [0, -12, 1.50, .5, 1e3, 2.5E-1, true, False, null, ~, '7', !!str 8]}"
    [case] = load_suite(write(tmp_path, cases=cases)).cases
    assert case.input == [0, -12, 1.5, 0.5, 1000.0, 0.25, True, False, None, None, "7", "8"]
    assert [type(value) for value in case.input[:3]] == [int, int, float]


def test_names_are_text_and_anchors_work(tmp_path):
    cases = """
- {id: a, input: {1: x, yes: y, 2026-01-31: z}, expect: &same {state: {refunds: []}}}
- {id: b, input: x, expect: {<<: *same, output: {contains: 30}}}
"""
    a, b = load_suite(write(tmp_path, cases=cases)).cases
    assert a.input == {"1": "x", "yes": "y", "2026-01-31": "z"}
    assert b.expect.state == {"refunds": []} and b.expect.output.contains == ["30"]


def test_null_can_be_an_input_and_can_be_expected(tmp_path):
    cases = "- {id: a, input: null, expect: {output: {equals: {$in: [null]}, fields: {n: null}}}}"
    [case] = load_suite(write(tmp_path, cases=cases)).cases
    assert case.input is None and case.expect.output.fields == {"n": None}


def test_a_file_that_is_not_utf8_is_explained(tmp_path):
    write(tmp_path)
    (tmp_path / "cases.yaml").write_bytes("- {id: a, input: café}".encode("latin-1"))
    with pytest.raises(ConfigError, match="isn't UTF-8"):
        load_suite(tmp_path)


def test_a_folder_of_cases_needs_a_pattern(tmp_path):
    (tmp_path / "cases").mkdir()
    (tmp_path / "cases" / "refunds.yaml").write_text("- {id: a, input: hi}")
    write(tmp_path, CONFIG.replace("cases.yaml", "cases/*.yaml"))
    assert [case.id for case in load_suite(tmp_path).cases] == ["a"]
    write(tmp_path, CONFIG.replace("cases.yaml", "cases"))
    with pytest.raises(ConfigError, match="is a folder"):
        load_suite(tmp_path)


def test_an_unquoted_number_is_text_to_look_for(tmp_path):
    suite = load_suite(
        write(tmp_path, cases="- {id: a, input: 1, expect: {output: {contains: 30}}}")
    )
    assert suite.cases[0].expect.output.contains == ["30"]


def test_a_condition_without_its_dollar_is_noticed(tmp_path):
    rules = "[{never: refund, with: {amount: {gt: 200}}}, {never: x, with: {gt: soon}}]"
    state = "{total: {$lte: 5}, lines: [{lt: 3}]}"
    cases = f"- {{id: a, input: 1, rules: {rules}, expect: {{state: {state}}}}}"
    assert load_suite(write(tmp_path, cases=cases)).missing_dollars() == ["gt", "lt"]


def test_check_warns_about_what_would_quietly_not_work(tmp_path, capsys):
    write(tmp_path, cases="- {id: a, input: 1, rules: [{never: pay, with: {usd: {gt: 9}}}]}")
    assert main(["--project", str(tmp_path), "check"]) == 0
    text = capsys.readouterr().out
    assert "at most 16 agent runs" in text
    assert "can't pass by itself with fewer than 8 cases" in text
    assert "write '$gt'" in text


def test_check_warns_when_the_limit_is_too_small_for_the_suite(tmp_path, capsys):
    cases = "".join(f"- {{id: c{i}, input: 1}}\n" for i in range(10))
    for limit, warns in (("0.03", True), ("0.10", False)):
        write(tmp_path, CONFIG + f"limits: {{max_drop: {limit}}}\n", cases)
        assert main(["--project", str(tmp_path), "check"]) == 0
        assert ("rule out a drop of 3 points" in capsys.readouterr().out) == warns


@pytest.mark.parametrize(
    ("agent", "code", "message"),
    [
        ("{command: python3 agnet.py}", 0, "'agnet.py' in the command doesn't exist"),
        ("{command: pyhton3 agent.py}", 0, "can't find the program 'pyhton3'"),
        ("{command: ./run.sh}", 0, "can't find the program './run.sh'"),
        ("{command: .venv/bin/python agent.py, setup: uv sync}", 0, ""),
        ("{command: python3 -m shop.agent --url https://a.example/x.py}", 0, ""),
        ("{command: python3 agent.py, paths: [prompts]}", 2, "agent path 'prompts' doesn't exist"),
    ],
)
def test_check_finds_what_is_missing(tmp_path, capsys, agent, code, message):
    write(tmp_path, CONFIG.replace("{command: python agent.py}", agent))
    (tmp_path / "agent.py").touch()
    assert main(["--project", str(tmp_path), "check"]) == code
    printed = "".join(capsys.readouterr())
    assert message in printed
    assert message or not re.search("doesn't exist|can't find", printed)


def test_the_starter_files_work_as_they_are(tmp_path, capsys):
    assert main(["--project", str(tmp_path), "init"]) == 0
    assert "weighbridge try" in capsys.readouterr().out
    assert load_suite(tmp_path).config.agent.paths == ["."]
    assert main(["--project", str(tmp_path), "try"]) == 0
    assert "1 of 1 case passed" in capsys.readouterr().out


def test_init_leaves_your_files_alone(tmp_path, capsys):
    (tmp_path / "agent.py").write_text("mine")
    main(["--project", str(tmp_path), "init"])
    assert (tmp_path / "agent.py").read_text() == "mine"
    assert "has to read" in capsys.readouterr().out
    (tmp_path / "cases.yaml").unlink()
    main(["--project", str(tmp_path), "init"])
    assert "already set up" in capsys.readouterr().out and not (tmp_path / "cases.yaml").exists()


def test_the_examples_in_the_reference_are_valid(tmp_path):
    text = (Path(__file__).parents[1] / "docs" / "reference.md").read_text()
    config, cases, *scorers = re.findall(r"```yaml\n(.*?)```", text, re.S)
    (tmp_path / "shop").mkdir()
    (tmp_path / "rubric.md").touch()
    assert len(scorers) == 2
    for scorer in ["", *scorers]:
        suite = load_suite(write(tmp_path, config + scorer, cases))
    # The first example shows the defaults, apart from the agent, rules and budget.
    shown = suite.config.model_dump(include={"limits", "runner", "github"})
    defaults = load_suite(write(tmp_path)).config
    assert shown == defaults.model_dump(include={"limits", "runner", "github"})
    # And it leaves nothing out.
    for model in (Config, AgentConfig, LimitsConfig, BudgetConfig, RunnerConfig, GitHubConfig):
        assert [name for name in model.model_fields if f"{name}:" not in text] == []


def test_hashes_change_only_for_what_matters(tmp_path):
    before = load_suite(write(tmp_path))
    after = load_suite(
        write(tmp_path, cases="- {id: a, input: hi, rules: [{never: x}], note: why}\n")
    )
    a, b = before.cases[0], after.cases[0]
    assert before.input_hash(a) == after.input_hash(b)
    assert before.scoring_hash(a) != after.scoring_hash(b)
    assert before.grading_hash() != after.grading_hash()


def test_every_file_in_a_fixture_counts(tmp_path):
    """Even those that aren't part of an agent, such as a .env."""
    (tmp_path / "shop" / "__pycache__").mkdir(parents=True)
    suite = load_suite(write(tmp_path, cases="- {id: a, input: hi, fixture: shop}\n"))
    seen = {suite.input_hash(suite.cases[0])}
    for name in (".env", "__pycache__/x", "stock.txt"):
        (tmp_path / "shop" / name).write_text("x")
        seen.add(suite.input_hash(suite.cases[0]))
    assert len(seen) == 4
