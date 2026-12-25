"""Running a command, and reading what it printed."""

import sys
import time

import pytest

from weighbridge.config import Case, CommandScorer, ConfigError
from weighbridge.process import ProcessGroup
from weighbridge.protocol import AgentResult, ProtocolError, parse_result
from weighbridge.scorers.command import command_scorer


def run(folder, script, **options):
    return ProcessGroup().run(f"sh -c '{script}'", cwd=folder, **options)


def test_a_time_limit_also_ends_what_the_command_started(tmp_path):
    done = run(tmp_path, "(sleep 1; touch late) & echo started; sleep 60", timeout=0.5)
    assert (done.timed_out, done.stdout) == (True, "started\n")
    time.sleep(1)
    assert not (tmp_path / "late").exists()


def test_a_server_left_running_does_not_hold_up_the_result(tmp_path):
    (tmp_path / "agent.py").write_text(
        "import subprocess\n"
        "subprocess.Popen(['sleep', '4'], start_new_session=True)\n"
        "print('done')\n"
    )
    done = ProcessGroup().run(f"{sys.executable} agent.py", cwd=tmp_path, timeout=3)
    assert (done.timed_out, done.stdout) == (False, "done\n")


def test_a_command_may_ignore_its_input(tmp_path):
    assert run(tmp_path, "echo hi", stdin="x" * 10**6, timeout=10).stdout == "hi\n"


@pytest.mark.parametrize(
    ("printed", "output"),
    [
        ('loading...\n{"output": "hi", "extra": 1}\n\n', "hi"),
        ('{"output": "one\u2028two\x85three"}', "one\u2028two\x85three"),
        ('{"output": "half an emoji: \\ud83d"}', "half an emoji: ?"),
        ('{"output": "hi", "actions": null, "usage": null}', "hi"),
        ('{"output": "hi", "actions": [{"tool": "look", "args": null}]}', "hi"),
        ('loading 10%\rloading 100%\r{"output": "hi"}', "hi"),
        ('{"output": "hi"}\r\n', "hi"),
    ],
)
def test_the_result_is_the_last_line(printed, output):
    assert parse_result(printed).output == output


@pytest.mark.parametrize(
    "printed",
    [
        "",
        "hello",
        "[1]",
        "{}",
        '{"output": 1, "actions": [{}]}',
        '{"output": ' + "[" * 100_000,
    ],
)
def test_bad_results_are_rejected(printed):
    with pytest.raises(ProtocolError):
        parse_result(printed)


@pytest.mark.parametrize(
    ("usage", "requests", "tokens"),
    [
        ('{"requests": 2, "input_tokens": 700, "output_tokens": 90}', 2, 790),
        ('{"requests": null, "input_tokens": null, "output_tokens": 90.0}', 0, 90),
        ('{"requests": "2", "input_tokens": -1, "output_tokens": "many"}', 2, 0),
        ('{"cost_usd": Infinity}', 0, 0),
        ("[]", 0, 0),
    ],
)
def test_odd_bookkeeping_is_no_crash(usage, requests, tokens):
    result = parse_result(f'{{"output": "hi", "usage": {usage}}}')
    assert (result.output, result.usage.requests, result.usage.tokens) == ("hi", requests, tokens)
    assert result.usage.cost_usd == 0


@pytest.mark.parametrize(
    ("error", "message", "retryable", "after"),
    [
        ('{"message": "429", "retryable": true, "retry_after": 2.5}', "429", True, 2.5),
        ('{"message": "429", "retryable": true, "retry_after": "7"}', "429", True, 7),
        # The time of the reset minus the time now can be just below zero.
        ('{"message": "429", "retryable": true, "retry_after": -0.4}', "429", True, 0),
        ('{"message": "429", "retryable": true, "retry_after": "soon"}', "429", True, None),
        ('{"message": "429", "retryable": true, "retry_after": 1766650000000}', "429", True, None),
        ('{"message": {"code": 429}, "retryable": true}', '{"code": 429}', True, None),
        ('{"retryable": true}', "no reason given", True, None),
        ('"it broke"', "it broke", False, None),
    ],
)
def test_an_error_is_read_as_well_as_possible(error, message, retryable, after):
    found = parse_result(f'{{"error": {error}}}').error
    assert (found.message, found.retryable, found.retry_after) == (message, retryable, after)


def score(folder, printed):
    (folder / "reply.txt").write_text(printed)
    settings = CommandScorer(type="command", command="cat reply.txt")
    scorer = command_scorer(settings, folder, ProcessGroup())
    return scorer(Case(id="a", input=""), AgentResult(), {})


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ('loading\r{"score": 1, "reason": "one\u2028two"}', (1, "one\u2028two")),
        ('{"score": 0.5, "reason": "half an emoji: \\ud83d"}', (0.5, "half an emoji: ?")),
        ('{"score": "0.5"}', (0.5, "")),
        ('{"score": 0, "reason": null}', (0, "")),
        ('{"score": 1, "reason": {"tone": "fine"}}', (1, '{"tone": "fine"}')),
    ],
)
def test_the_reply_of_a_scorer(tmp_path, printed, expected):
    assert score(tmp_path, printed) == expected


@pytest.mark.parametrize("printed", ["", "[]", "1", "{}", '{"score": NaN}', '{"score": 1.1}'])
def test_a_scorer_that_makes_no_sense_stops_everything(tmp_path, printed):
    """Its mistakes must not count against the agent."""
    with pytest.raises(ConfigError, match="case a"):
        score(tmp_path, printed)
