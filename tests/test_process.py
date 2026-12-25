"""Running an agent's command, and reading what it printed."""

import sys
import time

import pytest

from weighbridge.process import ProcessGroup
from weighbridge.protocol import ProtocolError, parse_result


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
        '{"output": 1, "usage": {"cost_usd": Infinity}}',
        '{"output": ' + "[" * 100_000,
    ],
)
def test_bad_results_are_rejected(printed):
    with pytest.raises(ProtocolError):
        parse_result(printed)
