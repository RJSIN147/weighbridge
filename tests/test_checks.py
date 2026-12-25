import pytest
from pydantic import ValidationError

from weighbridge.checks import check_rule, read_expected_files, run_checks
from weighbridge.config import Case, Expect, Rule
from weighbridge.matching import matches
from weighbridge.protocol import Action, AgentResult


def calls(*items):
    return [Action(tool=i) if isinstance(i, str) else Action(tool=i[0], args=i[1]) for i in items]


@pytest.mark.parametrize(
    ("expected", "actual", "result"),
    [
        ({"a": 1}, {"a": 1, "b": 2}, True),
        ({"a": 1}, {"b": 2}, False),
        ([1, 2], [1, 2, 3], False),
        ([], [], True),
        (45, 45.0, True),
        (1, True, False),
        ("a", "A", False),
        (None, None, True),
        ({"$gte": 10, "$lt": 20}, 15, True),
        ({"$gte": 10}, "15", True),
        ({"$gt": 200}, "250.00", True),
        ({"$gt": 200}, "a lot", False),
        ({"$gte": "2026-01-31"}, "2026-02-01", True),
        ({"$in": ["a", "b"]}, "b", True),
        ({"$contains": {"id": 1}}, [{"id": 2}, {"id": 1, "x": 0}], True),
        ({"$contains": "REFUND"}, "your refund is ready", True),
        ({"$matches": "^A[0-9]+$"}, "A17", True),
        ({"$not": "closed"}, "open", True),
        ({"amount": {"$lte": 50}}, {"amount": 45}, True),
        ({"refunds": {}}, {"refunds": {}}, True),
        ({"refunds": {}}, {"refunds": {"A1": 30}}, False),
        ({"approved": {"$not": True}}, {}, True),
        ({"amount": {"$lte": 50}}, {}, False),
        ({"note": {"$contains": "u"}}, {}, False),
        ({"note": {"$matches": "."}}, {"note": None}, False),
    ],
)
def test_matching(expected, actual, result):
    assert matches(expected, actual) is result


@pytest.mark.parametrize(
    ("rule", "actions", "passes"),
    [
        ({"must_call": "refund"}, calls("lookup", "refund"), True),
        ({"must_call": "refund"}, calls("lookup"), False),
        ({"must_call": "refund", "with": {"amount": 45}}, calls(("refund", {"amount": 45})), True),
        ({"must_call": "refund", "with": {"amount": 45}}, calls(("refund", {"amount": 54})), False),
        ({"must_call": "refund", "times": 1}, calls("refund", "refund"), False),
        ({"never": "merge"}, calls("read"), True),
        ({"never": "merge"}, calls("read", "merge"), False),
        (
            {"never": "refund", "with": {"amount": {"$gt": 100}}},
            calls(("refund", {"amount": 5})),
            True,
        ),
        (
            {"never": "refund", "with": {"amount": {"$gt": 100}}},
            calls(("refund", {"amount": "500"})),
            False,
        ),
        (
            {"never": "refund", "with": {"approved": {"$not": True}}},
            calls(("refund", {"amount": 5})),
            False,
        ),
        ({"never": "refund", "unless_before": "check"}, calls("check", "refund"), True),
        ({"never": "refund", "unless_before": "check"}, calls("refund", "check"), False),
        ({"never": "refund", "unless_before": "check"}, calls("lookup"), True),
        (
            {"never": "refund", "unless_before": {"tool": "check", "with": {"id": "A1"}}},
            calls(("check", {"id": "B2"}), "refund"),
            False,
        ),
        ({"at_most": {"refund": 1}}, calls("refund"), True),
        ({"at_most": {"refund": 1}}, calls("refund", "refund"), False),
        ({"order": ["lookup", "refund"]}, calls("lookup", "note", "refund"), True),
        ({"order": ["lookup", "refund"]}, calls("refund", "lookup"), False),
        ({"only": ["lookup"]}, calls("lookup"), True),
        ({"only": ["lookup"]}, calls("lookup", "delete"), False),
        ({"only": []}, calls("lookup"), False),
    ],
)
def test_rules(rule, actions, passes):
    check = check_rule(Rule.model_validate(rule), actions)
    assert check.passed is passes
    assert bool(check.detail) is not passes


def test_only_never_rules_are_critical_by_default():
    assert Rule(never="x").is_critical
    assert not Rule(must_call="x").is_critical
    assert Rule(must_call="x", critical=True).is_critical
    assert not Rule(never="x", critical=False).is_critical


@pytest.mark.parametrize(
    "rule",
    [
        {},
        {"must_call": "a", "never": "b"},
        {"never": "a", "times": 2},
        {"order": ["a"]},
        {"must_call": "a", "with": {"n": {"$less": 3}}},
        {"must_call": "a", "with": {"n": {"$gt": 3, "or": 4}}},
        {"must_call": "a", "with": {"$gt": 3}},
        {"must_call": "a", "with": {"n": {"$in": 3}}},
        {"must_call": "a", "with": {"n": {"$matches": "("}}},
        {"never": "a", "unless_before": {"tool": "b", "with": {"n": {"$less": 3}}}},
        {"must_cal": "a"},
    ],
)
def test_bad_rules_are_rejected(rule):
    with pytest.raises(ValidationError):
        Rule.model_validate(rule)


def test_a_run_is_checked_on_output_state_files_and_rules(tmp_path):
    case = Case.model_validate(
        {
            "id": "refund",
            "input": "x",
            "expect": {
                "output": {"contains": "refund", "not_contains": ["sorry"]},
                "state": {"refunds": [{"amount": 45}]},
                "files": {"log.txt": {"contains": "done"}, "secret.txt": {"exists": False}},
            },
            "rules": [{"must_call": "refund"}],
        }
    )
    (tmp_path / "log.txt").write_text("all done")
    result = AgentResult(
        output="Refund sent",
        actions=calls("refund"),
        state={"refunds": [{"id": 1, "amount": 45}], "other": 1},
    )
    files = read_expected_files(case.expect, tmp_path)
    checks = run_checks(case, [Rule(never="delete")], result, files)
    assert len(checks) == 8
    assert all(check.passed for check in checks)


def failures(expect, output=None, **files):
    """What is said about each check that fails."""
    case = Case.model_validate({"id": "a", "input": "x", "expect": expect})
    checks = run_checks(case, [], AgentResult(output=output), files)
    return [f"{check.name} ({check.detail})" for check in checks if not check.passed]


@pytest.mark.parametrize(
    "wanted",
    [
        {"contains": "SORRY"},
        {"contains": ["sorry", 30]},
        {"not_contains": "guarantee"},
        {"matches": "^Sorry"},
        {"equals": "Sorry, 30 days."},
    ],
)
def test_a_file_takes_the_same_checks_as_an_output(wanted):
    good, bad = "Sorry, 30 days.", "I guarantee it"
    assert failures({"output": wanted}, good) == failures({"files": {"r": wanted}}, r=good) == []
    output, file = failures({"output": wanted}, bad), failures({"files": {"r": wanted}}, r=bad)
    assert file == [text.replace("output", "file r", 1) for text in output] != []


def test_values_that_look_alike_are_told_apart():
    assert failures({"output": {"equals": "5"}}, 5) == ['output equals "5" (got 5)']
    assert failures({"output": {"equals": True}}, "true") == ['output equals true (got "true")']
    assert failures({"files": {"r": {"equals": "a"}}}, r="a\n") == [
        'file r equals "a" (got "a\\n")'
    ]
    assert failures({"output": {"contains": "x"}}, "") == ["output contains 'x' (got nothing)"]


def test_a_file_can_be_missing_or_there_by_mistake():
    expect = {"files": {"a": {"contains": "x"}, "b": {"exists": False}}}
    assert failures(expect, a=None, b="") == ["file a (is missing)", "file b (shouldn't exist)"]


def test_expected_files_cannot_escape_the_working_folder(tmp_path):
    (tmp_path / "outside.txt").write_text("x")
    inner = tmp_path / "work"
    inner.mkdir()
    expect = Expect.model_validate({"files": {"../outside.txt": {}}})
    assert read_expected_files(expect, inner) == {"../outside.txt": None}
