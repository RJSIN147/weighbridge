import pytest

from weighbridge.config import ConfigError, load_suite
from weighbridge.protocol import ProtocolError, parse_result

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
    ],
)
def test_mistakes_are_explained(tmp_path, config, cases, message):
    with pytest.raises(ConfigError, match=message):
        load_suite(write(tmp_path, config, cases))


def test_hashes_change_only_for_what_matters(tmp_path):
    before = load_suite(write(tmp_path))
    after = load_suite(
        write(tmp_path, cases="- {id: a, input: hi, rules: [{never: x}], note: why}\n")
    )
    a, b = before.cases[0], after.cases[0]
    assert before.input_hash(a) == after.input_hash(b)
    assert before.scoring_hash(a) != after.scoring_hash(b)
    assert before.grading_hash() != after.grading_hash()


def test_the_result_is_the_last_line():
    result = parse_result('loading...\n{"output": "hi", "extra": 1}\n\n')
    assert result.output == "hi"


@pytest.mark.parametrize("stdout", ["", "hello", "[1]", "{}", '{"output": 1, "actions": [{}]}'])
def test_bad_results_are_rejected(stdout):
    with pytest.raises(ProtocolError):
        parse_result(stdout)
