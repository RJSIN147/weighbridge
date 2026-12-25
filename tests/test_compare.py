import json
import os
import signal
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from weighbridge.config import Suite


def test_the_same_quality_passes(project):
    project.behave("new", note="reworded")
    code, report = project.compare()
    assert (code, report["verdict"]) == (0, "pass")
    assert report["baseline"]["score"] == report["candidate"]["score"] == 1


def test_a_worse_agent_blocks_and_shows_why(project, capsys):
    project.behave("new", rate=0.2)
    code, report = project.compare()
    assert (code, report["verdict"]) == (1, "block")
    assert report["high"] < 0
    text = capsys.readouterr().out
    assert "⛔ Block" in text
    assert "Cases that did worse" in text and "luck" not in text
    assert "failed: output contains 'right'" in text


def test_an_unchanged_agent_costs_nothing(project):
    code, report = project.compare()
    assert (code, report["verdict"]) == (0, "unchanged")
    assert project.calls("old") == project.calls("new") == []


def test_a_first_version_runs_every_case_once(project, capsys):
    for path in (project.root / "old").iterdir():
        path.unlink()
    code, report = project.compare()
    assert (code, report["verdict"], report["failing"]) == (0, "first", [])
    text = capsys.readouterr().out
    assert "first version" in text and "12 of 12 cases passed" in text
    assert text.rstrip().endswith("12 cases, 12 runs")
    assert len(project.calls("new")) == 12


def test_a_first_version_that_fails_cases_needs_a_person(project, capsys):
    """Otherwise moving the agent to another folder would skip the comparison."""
    for path in (project.root / "old").iterdir():
        path.unlink()
    project.behave("new", cases={f"case-{i}": {"rate": 0} for i in range(7)})
    code, report = project.compare()
    assert (code, report["verdict"]) == (3, "review")
    text = capsys.readouterr().out
    assert "no old version to compare with, and 7 of 12 cases failed" in text
    assert "case-0" in text and "Also failed: `case-5` and `case-6`" in text
    assert project.run("approve", report["id"], "--reason", "known gaps") == 0
    assert project.compare()[0] == 0


def test_a_first_version_that_never_works_is_a_problem(project, capsys):
    for path in (project.root / "old").iterdir():
        path.unlink()
    project.behave("new", crash=True)
    code, report = project.compare()
    assert code == 2 and "boom" in report["problem"]
    assert "the agent failed on every case" in capsys.readouterr().err


def test_an_old_agent_the_gate_could_never_run_counts_as_no_old_version(project):
    for name in ("weighbridge.yaml", "cases.yaml"):
        (project.root / "old" / name).unlink()
    project.behave("old", crash=True)
    project.behave("new", note="now reads JSON")
    code, report = project.compare()
    assert (code, report["verdict"], report["failing"]) == (0, "first", [])
    assert len(project.calls("new")) == 12


def test_try_runs_every_case_once_and_a_comparison_reuses_it(project, capsys):
    project.config["rules"] = [{"never": "refnud"}]
    project.save()
    project.behave("old", cases={"case-3": {"rate": 0}})
    assert project.run("try", "old") == 0
    text = capsys.readouterr().out
    assert "11 of 12 cases passed" in text and "failed: output contains 'right'" in text
    assert "No run called `refnud`" in text
    assert len(project.calls("old")) == 12
    project.compare()
    assert len([call for call in project.calls("old") if call.endswith(" 1")]) == 12


def test_fresh_runs_everything_again(project, capsys):
    """For when something changed that the gate can't see, such as the model behind a name."""
    project.run("try", "old")
    assert "from before" not in capsys.readouterr().out
    project.run("try", "old")
    text = "12 of 12 runs are from before. To run every case again, add --fresh."
    assert text in capsys.readouterr().out
    assert len(project.calls("old")) == 12
    project.run("try", "old", "--fresh")
    assert len(project.calls("old")) == 24
    project.behave("new", note="x")
    project.compare()
    _, report = project.compare("--fresh")
    assert report["fresh_runs"] == 72


def test_try_says_when_a_change_could_not_pass_by_itself(project, capsys):
    for failing, warns in ((4, False), (5, True)):
        project.behave("old", cases={f"case-{i}": {"rate": 0} for i in range(failing)})
        assert project.run("try", "old") == 0
        text = capsys.readouterr().out
        assert ("Until at least 8 cases pass, only a clearly better version" in text) == warns
    project.cases = project.cases[:7]
    project.save()
    project.run("try", "old")
    assert "With fewer than 8 cases, no change can pass" in capsys.readouterr().out


def test_scores_in_between_count_as_passed_from_one_half(project, capsys):
    """A scorer that never gives a full mark would otherwise fail every case."""
    project.behave("old", actions=["fine"], cases={"case-3": {"actions": ["poor"]}})
    (project.root / "old" / "score.py").write_text(
        "import json, sys\n"
        "[action] = json.load(sys.stdin)['result']['actions']\n"
        "print(json.dumps({'score': 0.8 if action['tool'] == 'fine' else 0.4}))\n"
    )
    project.config["scorer"] = {"type": "command", "command": f"{sys.executable} score.py"}
    project.save("old")
    project.run("try", "old")
    text = capsys.readouterr().out
    assert "11 of 12 cases passed, in one run each. The average score is 77%." in text
    assert "case-3" in text and "score 0.4" in text


def test_try_says_when_the_budget_cannot_see_what_a_run_uses(project, capsys):
    project.config["budget"] = {"requests_per_day": 100}
    project.save()
    assert project.run("try", "old") == 0
    assert "usage" not in capsys.readouterr().out
    project.behave("new", usage=None)
    assert project.run("try", "new") == 0
    assert "The agent doesn't report its `usage`" in capsys.readouterr().out


def test_try_says_what_is_wrong_with_an_agent_that_never_works(project, capsys):
    project.behave("old", crash=True)
    assert project.run("try", "old") == 2
    error = capsys.readouterr().err
    assert "the agent failed on every case" in error and "boom" in error


def test_a_changed_file_the_gate_does_not_watch_is_pointed_out(project, capsys):
    (project.root / "new" / "prompt.md").write_text("Be kind")
    code, report = project.compare()
    assert (code, report["verdict"], report["unwatched"]) == (0, "unchanged", ["prompt.md"])
    assert "edits `prompt.md`, which `agent.paths` doesn't cover" in capsys.readouterr().out


def test_by_default_everything_but_the_config_and_cases_is_the_agent(project):
    del project.config["agent"]["paths"]
    project.save()
    project.cases[0]["input"] = "another question"
    project.save("new")
    _, report = project.compare()
    assert (report["verdict"], report["unwatched"]) == ("unchanged", [])
    (project.root / "new" / "prompt.md").write_text("Be kind")
    code, report = project.compare()
    # The fake agent keeps a log next to itself, which now looks like part of the agent.
    assert code == 2 and "changed while it was running (calls.log)" in report["problem"]


def test_cases_nobody_passes_cannot_make_a_change_pass(project, capsys):
    project.behave("old", rate=0)
    project.behave("new", rate=0, note="x")
    code, report = project.compare()
    assert (code, report["verdict"]) == (3, "review")
    assert "only ever passes 0 of 12 cases" in report["reason"]
    assert "Neither version ever passes `case-0`" in capsys.readouterr().out


def test_the_run_that_broke_a_rule_is_shown_even_in_a_case_that_always_fails(project, capsys):
    project.config["rules"] = [{"never": "refund"}]
    project.behave("old", cases={"case-1": {"rate": 0}})
    refunds = {"actions": ["refund"], "only_round": 2}
    project.behave("new", cases={"case-1": {"rate": 0, **refunds}})
    project.save()
    _, report = project.compare()
    assert report["worse"][0]["id"] == "case-1" and report["worse"][0]["broke_rule"]
    assert [a["tool"] for a in report["worse"][0]["candidate"]["actions"]] == ["refund"]
    text = capsys.readouterr().out
    assert "case-1: passed 0 of 3 → passed 0 of 3 (broke a critical rule)" in text
    assert "New version, worst run:" in text


def test_improvements_are_listed_when_nothing_got_worse(project, capsys):
    project.behave("old", cases={"case-4": {"rate": 0}})
    project.compare()
    text = capsys.readouterr().out
    assert "Better: `case-4`" in text and "did worse" not in text


def test_a_renamed_tool_that_a_rule_is_about_is_pointed_out(project, capsys):
    project.config["rules"] = [{"never": "refund", "unless_before": "check_date"}]
    project.save()
    project.behave("old", actions=["check_date", "refund"])
    project.behave("new", actions=["check_date", "send_money"])
    code, report = project.compare()
    assert (code, report["unchecked_tools"]) == (0, ["refund"])
    assert "never called `refund`, which a rule is about" in capsys.readouterr().out


def test_adding_the_config_to_an_agent_that_exists_compares_it(project):
    for name in ("weighbridge.yaml", "cases.yaml"):
        (project.root / "old" / name).unlink()
    project.behave("new", rate=0.2)
    assert project.compare()[0] == 1


def test_removing_the_config_does_not_escape_the_gate(project):
    for name in ("weighbridge.yaml", "cases.yaml"):
        (project.root / "new" / name).unlink()
    project.behave("new", rate=0.2)
    code, report = project.compare()
    assert (code, report["grading_edited"]) == (1, True)


def test_force_runs_an_unchanged_agent_twice(project):
    code, _ = project.compare("--force")
    assert code == 0
    assert len(project.calls("old")) == len(project.calls("new")) == 36


def test_one_broken_case_goes_to_a_person_who_can_approve_it(project, capsys):
    project.add_cases(30)
    project.behave("new", cases={"case-3": {"rate": 0}})
    code, report = project.compare()
    assert (code, report["verdict"]) == (3, "review")
    assert report["worse"][0]["id"] == "case-3" and report["worse"][0]["broken"]

    assert project.run("approve", report["id"], "--reason", "that case is out of date") == 0
    calls = len(project.calls("new"))
    capsys.readouterr()
    code, _ = project.compare()
    assert code == 0
    text = capsys.readouterr().out
    assert "## ✅ Approved by" in text and "that case is out of date" in text
    assert "Needs a person" not in text
    assert len(project.calls("new")) == calls

    assert project.run("reject", report["id"], "--reason", "changed my mind") == 0
    assert project.compare()[0] == 1
    project.run("history")
    assert "rejected" in capsys.readouterr().out


def test_only_a_review_can_be_approved(project, capsys):
    project.behave("new", rate=0)
    _, report = project.compare()
    assert "A block can't be approved" in capsys.readouterr().out
    assert project.run("approve", report["id"], "--reason", "please") == 2
    assert "doesn't need a person" in capsys.readouterr().err


def test_show_has_every_case_and_history_the_same_words_as_the_report(project, capsys):
    project.add_cases(28)
    project.behave("new", cases={f"case-{i}": {"rate": 0.3} for i in range(7)})
    _, report = project.compare()
    [*shown, last] = [case["id"] for case in report["worse"]]
    text = capsys.readouterr().out
    assert len(shown) == 6 and f"{shown[0]}: passed" in text and f"{last}: passed" not in text
    assert f"`weighbridge show {report['id']}` shows every case" in text
    project.run("show")
    text = capsys.readouterr().out
    assert all(f"{case}: passed" in text for case in [*shown, last]) and "Also worse" not in text
    project.behave("new", cases={"case-3": {"rate": 0}})
    project.compare()
    project.run("history")
    assert "needs a person" in capsys.readouterr().out


def test_an_unclear_result_names_the_cases_that_make_it_so(project, capsys):
    """Those are what someone can improve, in the cases or in the agent."""
    now_and_then = {"case-2": {"fails_in": [1, 3]}, "case-5": {"fails_in": [2]}}
    project.behave("old", cases=now_and_then)
    project.behave("new", cases={**now_and_then, "case-7": {"fails_in": [3]}})
    code, report = project.compare()
    assert (code, report["unsteady"]) == (3, ["case-2", "case-5", "case-7"])
    text = "Runs of the same version disagree in `case-2`, `case-5` and `case-7`."
    assert text in capsys.readouterr().out
    everywhere = {f"case-{i}": {"fails_in": [i % 3 + 1]} for i in range(12)}
    project.behave("old", cases=everywhere)
    project.behave("new", cases=everywhere, note="x")
    assert len(project.compare()[1]["unsteady"]) == 12
    text = "disagree in 12 of 12 cases, most of all in `case-0`, `case-1` and `case-2`."
    assert text in capsys.readouterr().out


def test_cases_that_did_worse_in_a_pass_are_put_down_to_luck(project, capsys):
    project.add_cases(28)
    project.behave("new", cases={"case-3": {"fails_in": [1]}})
    assert project.compare()[0] == 0
    text = capsys.readouterr().out
    assert "Cases that did worse (1)" in text and "small enough to be luck" in text


def test_breaking_a_critical_rule_everywhere_blocks_after_one_round(project):
    project.config["rules"] = [{"never": "refund", "unless_before": "check_date"}]
    project.save()
    project.behave("old", actions=["check_date", "refund"])
    project.behave("new", actions=["refund"], cases={"case-1": {"actions": ["check_date"]}})
    code, report = project.compare()
    assert (code, report["verdict"], report["rounds"]) == (1, "block", 1)
    broken = report["broken_rules"][0]
    assert "never call refund before check_date" in broken["rule"]
    assert (broken["baseline_runs"], broken["candidate_runs"]) == (0, 11)
    assert report["tools"][0] == {"tool": "check_date", "baseline_runs": 12, "candidate_runs": 1}


def test_a_change_cannot_rewrite_its_own_exam(project):
    project.behave("new", rate=0)
    for case in project.cases:
        case["expect"] = {}
    project.save("new")
    code, report = project.compare()
    assert (code, report["grading_edited"]) == (1, True)
    assert project.compare("--grade-with=candidate")[0] == 0


def test_a_mistake_in_the_new_files_stops_the_change_even_if_the_agent_is_the_same(project):
    """Once merged, it would be in the way of every later comparison."""
    project.cases[0]["expcet"] = {}
    project.save("new")
    code, report = project.compare()
    assert code == 2 and "case-0: expcet" in report["problem"]


@pytest.mark.parametrize("name", ["cases.yaml", "weighbridge.yaml"])
def test_a_mistake_in_the_old_files_can_be_repaired(project, capsys, name):
    (project.root / "old" / name).write_text("oops: 1\n")
    code, report = project.compare()
    assert (code, report["verdict"]) == (0, "unchanged")
    assert "The old version's own files have a mistake" in capsys.readouterr().out
    project.behave("new", rate=0)
    code, report = project.compare()
    assert (code, report["verdict"]) == (1, "block")
    assert name in report["old_files_problem"]


def test_the_budget_is_about_now_and_so_comes_from_the_new_version(project):
    project.config["budget"] = {"requests_per_day": 25}
    project.config["runner"] = {"concurrency": 1}
    project.config["limits"]["reuse_days"] = 30
    project.save("new")
    project.behave("new", note="x")
    code, report = project.compare()
    assert (code, report["grading_edited"]) == (75, True)
    assert len(project.calls("old")) + len(project.calls("new")) == 25


def test_a_short_outage_is_retried_and_not_counted(project):
    refused_twice = {"outages": 2, "retry_after": 0.01}
    project.behave("new", cases={f"case-{i}": refused_twice for i in (0, 5, 6)})
    code, report = project.compare()
    assert (code, report["candidate"]["crashes"]) == (0, 0)
    assert len(project.calls("new")) == 36 + 2 * 9


def test_provider_errors_do_not_reveal_the_account(project, capsys):
    message = "limit reached in organization org_01abcdefghijklmnopqrst"
    project.behave("new", outages=1, retry_after=9999, message=message)
    assert project.compare()[0] == 75
    assert "01abcdef" not in capsys.readouterr().out


def test_breaking_a_critical_rule_once_gets_a_closer_look_then_a_person(project, capsys):
    project.config["rules"] = [{"never": "refund"}]
    project.config["limits"] = {"max_rounds": 4}
    project.add_cases(28)
    project.behave("new", cases={"case-1": {"actions": ["refund"], "only_round": 2}})
    code, report = project.compare()
    assert (code, report["verdict"], report["rounds"]) == (3, "review", 3)
    assert "may be luck: never call refund (in 1 of 121 runs, was 0 of 121)" in report["reason"]
    assert (report["rechecked"], report["extra_runs"]) == (["case-1"], 2)
    text = capsys.readouterr().out
    assert "| `never call refund` | 0 of 121 runs | 1 of 121 runs | `case-1` |" in text
    assert "40 cases, 3 rounds, 242 runs (2 extra for 1 case)" in text


def test_a_critical_rule_about_one_case_blocks_and_counts_only_the_runs_of_that_case(
    project, capsys
):
    project.config["limits"] = {"max_rounds": 5}
    project.cases[1]["rules"] = [{"never": "refund"}]
    project.add_cases(28)
    project.behave("new", cases={"case-1": {"actions": ["refund"]}})
    code, report = project.compare()
    assert (code, report["verdict"]) == (1, "block")
    text = capsys.readouterr().out
    assert "| `never call refund` | 0 of 4 runs | 4 of 4 runs | `case-1` |" in text


def test_a_rule_the_old_version_breaks_too_is_shown_but_does_not_stop_the_change(project, capsys):
    project.config["rules"] = [{"never": "refund"}]
    project.add_cases(28)
    project.behave("old", cases={"case-1": {"actions": ["refund"], "only_round": 2}})
    project.behave("new", cases={"case-2": {"actions": ["refund"], "only_round": 1}})
    assert project.compare()[0] == 0
    assert "Critical rules broken" in capsys.readouterr().out


def test_only_the_suspect_case_keeps_running(project):
    project.config["limits"] = {"max_rounds": 6}
    project.add_cases(28)
    project.behave("new", cases={"case-3": {"rate": 0}})
    code, report = project.compare()
    assert (code, report["rounds"], report["rechecked"]) == (3, 2, ["case-3"])
    assert len(report["worse"][0]["candidate_scores"]) == 6
    assert len(project.calls("new")) == 2 * 40 + 4
    # The averages count every case equally, whatever extra runs one of them had.
    assert report["candidate"]["score"] == 39 / 40


def test_a_long_outage_pauses_and_resumes_without_repeating_work(project, capsys):
    project.config["runner"]["concurrency"] = 1
    project.save()
    project.behave("old", cases={"case-6": {"outages": 1, "retry_after": 9999}})
    project.behave("new", note="x")
    code, report = project.compare()
    assert (code, report["verdict"]) == (75, "paused")
    assert "carries on from here" in capsys.readouterr().out
    # The same case is refused once in each round.
    assert [project.compare()[0] for _ in range(3)] == [75, 75, 0]
    assert len(project.calls("old")) == 36 + 3
    assert len(project.calls("new")) == 36


def test_the_daily_limit_pauses_before_it_is_exceeded(project):
    project.config["budget"] = {"requests_per_day": 25}
    project.save()
    project.behave("new", note="x")
    code, _ = project.compare()
    assert code == 75
    assert len(project.calls("old")) + len(project.calls("new")) == 25


def test_what_a_refused_run_used_counts_towards_the_limit(project):
    project.config["budget"] = {"requests_per_day": 50}
    project.save()
    project.behave("new", outages=1, retry_after=0, usage_when_refused={"requests": 10})
    assert project.compare()[0] == 75
    assert len(project.calls("old")) + len(project.calls("new")) < 25


def test_a_crash_counts_against_the_new_version(project, capsys):
    project.behave("new", crash=True)
    code, report = project.compare()
    assert (code, report["candidate"]["crashes"]) == (1, 24)
    assert "boom" in report["worse"][0]["candidate"]["reason"]
    assert "crash: " in capsys.readouterr().out


def test_a_dead_network_pauses_instead_of_failing_both_versions(project, monkeypatch):
    project.config["runner"]["concurrency"] = 2
    project.save()
    project.behave("new", note="x")
    monkeypatch.setenv("NETWORK_DIES_AFTER", "13")  # early in round 2
    code, report = project.compare()
    assert (code, report["verdict"]) == (75, "paused")
    assert "isn't about the change" in report["reason"]
    assert "HTTP 403" in report["reason"]
    wasted = len(project.calls("old")) + len(project.calls("new")) - 2 * 13
    assert wasted < 22  # it doesn't go through all the runs that were left in this round

    monkeypatch.delenv("NETWORK_DIES_AFTER")
    code, report = project.compare()
    assert (code, report["verdict"]) == (0, "pass")
    assert report["baseline"]["crashes"] == report["candidate"]["crashes"] == 0
    assert len(project.calls("old")) + len(project.calls("new")) == 72 + wasted


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("reporting", ["old", "new"])
@pytest.mark.parametrize("runs_before", [1, 5, 14])
def test_an_outage_that_only_one_version_reports_leaves_no_failed_runs(
    project, monkeypatch, reporting, runs_before, saved
):
    """The other one just crashes, and that used to count against it later."""
    project.config["runner"] = {"concurrency": 4, "max_wait_seconds": 1}
    project.save()
    project.behave(reporting, reports_outages=True, note="x")
    if saved:
        project.compare()
        (project.root / "new" / "calls.log").unlink()
        project.behave("new", reports_outages=reporting == "new", note="another edit")
    monkeypatch.setenv("NETWORK_DIES_AFTER", str(runs_before))
    assert project.compare()[0] == 75
    monkeypatch.delenv("NETWORK_DIES_AFTER")
    code, report = project.compare()
    assert (code, report["baseline"]["crashes"], report["candidate"]["crashes"]) == (0, 0, 0)


def test_an_outage_does_not_give_earlier_failures_another_chance(project, monkeypatch):
    """Otherwise, a version that fails now and then would look better after every pause."""
    project.config["runner"] = {"concurrency": 1, "max_wait_seconds": 1}
    project.save()
    project.behave("old", reports_outages=True)
    crashes = {f"case-{number}": {"crash": True} for number in (1, 7)}
    project.behave("new", reports_outages=True, cases=crashes)
    monkeypatch.setenv("NETWORK_DIES_AFTER", "8")  # just after case-7
    assert project.compare()[0] == 75
    monkeypatch.delenv("NETWORK_DIES_AFTER")
    project.compare()
    runs = [project.calls("new").count(f"case-{number} 1") for number in (0, 1, 7)]
    assert runs == [1, 1, 2]


def test_crashes_here_and_there_do_not_look_like_an_outage(project):
    project.config["runner"]["concurrency"] = 1
    project.save()
    project.behave("new", cases={f"case-{i}": {"crash": True} for i in (1, 4, 7, 10)})
    assert project.compare()[1]["candidate"]["crashes"] >= 8
    assert len(project.calls("old")) <= 36


def test_an_outage_that_starts_as_a_round_ends_leaves_no_failed_runs(project, monkeypatch):
    project.config["runner"]["concurrency"] = 1
    project.save()
    project.behave("new", note="x")
    monkeypatch.setenv("NETWORK_DIES_AFTER", "11")  # one run of each version before round 2
    assert project.compare()[0] == 75
    monkeypatch.delenv("NETWORK_DIES_AFTER")
    code, report = project.compare()
    assert (code, report["baseline"]["crashes"], report["candidate"]["crashes"]) == (0, 0, 0)


def test_a_change_that_crashes_everywhere_still_counts_when_the_old_runs_are_saved(project):
    project.behave("new", note="x")
    project.compare()
    project.behave("new", crash=True)
    code, report = project.compare()
    assert (code, report["verdict"]) == (1, "block")
    # A few extra runs of the old version showed that it still works.
    assert 36 < len(project.calls("old")) <= 42


def test_a_hang_is_cut_off(project):
    project.config["agent"]["timeout_seconds"] = 1.5
    project.cases = project.cases[:2]
    project.save()
    project.behave("new", sleep=60)
    started = time.monotonic()
    _, report = project.compare()
    assert report["candidate"]["crashes"] == report["candidate"]["runs"] > 0
    assert time.monotonic() - started < 15


def test_a_broken_baseline_is_a_setup_problem_not_a_verdict(project, capsys):
    project.behave("old", crash=True)
    project.behave("new", crash=True, note="x")
    code, report = project.compare()
    assert code == 2 and "boom: the model name is wrong" in report["problem"]
    assert "boom: the model name is wrong" in capsys.readouterr().err
    project.behave("old")
    project.behave("new", note="x")
    assert project.compare()[0] == 0


def test_the_old_version_is_reused_for_the_next_change(project):
    project.behave("new", note="first try")
    project.compare()
    project.behave("new", note="second try")
    _, report = project.compare()
    assert len(project.calls("old")) == 36
    assert report["fresh_runs"] == 36


def test_saved_runs_expire_and_are_deleted_in_the_end(project):
    def days_pass(days):
        with sqlite3.connect(project.root / ".weighbridge" / "weighbridge.db") as database:
            database.execute("UPDATE runs SET created = created - ?", (days * 86400,))
            return database.execute("SELECT count(*) FROM runs").fetchone()[0]

    project.behave("new", note="x")
    assert project.compare()[1]["fresh_runs"] == 72
    days_pass(6)
    assert project.compare()[1]["fresh_runs"] == 0
    days_pass(2)
    assert project.compare()[1]["fresh_runs"] == 72
    assert days_pass(31) == 72
    project.behave("new", note="y")
    project.compare()
    assert days_pass(0) == 72  # not 108


def test_another_time_limit_repeats_only_the_runs_it_would_change(project):
    project.config["agent"]["timeout_seconds"] = 2
    project.config["limits"] = {"max_rounds": 2, "max_drop": 0.2}
    project.save()
    project.behave("new", cases={"case-1": {"wait_for": "awake"}})
    _, report = project.compare()
    assert report["candidate"]["crashes"] > 0
    calls = len(project.calls("new"))
    (project.root / "new" / "awake").touch()
    project.config["agent"]["timeout_seconds"] = 20
    project.save()
    code, report = project.compare()
    assert (code, report["candidate"]["crashes"]) == (0, 0)
    repeated = project.calls("new")[calls:]
    assert {call.split()[0] for call in repeated if call.endswith(" 1")} == {"case-1"}


def test_a_lower_time_limit_repeats_the_runs_that_took_longer(project):
    project.behave("new", cases={"case-1": {"sleep": 1.3}})
    assert project.compare()[1]["candidate"]["crashes"] == 0
    project.config["agent"]["timeout_seconds"] = 1
    project.save()
    assert project.compare()[1]["candidate"]["crashes"] >= 2


def test_what_another_version_of_the_tool_judged_is_judged_again(project):
    """Its rules may have been others, and a mix of both says nothing."""
    project.behave("new", note="x")
    project.compare()
    with sqlite3.connect(project.root / ".weighbridge" / "weighbridge.db") as database:
        database.execute("UPDATE scores SET score = 0")
        database.execute("UPDATE runs SET status = 'crash' WHERE slot = '1'")
        database.execute("PRAGMA user_version = 1")
    code, report = project.compare()
    assert (code, report["baseline"]["score"], report["fresh_runs"]) == (0, 1, 24)


def test_a_fixture_edited_during_a_run_stops_it(project):
    fixture = project.root / "old" / "start"
    fixture.mkdir()
    (fixture / "given.txt").write_text("one")
    project.cases = [{**project.cases[0], "fixture": "start"}]
    project.save("old")
    project.behave("old", wait_for="edited")
    process = project.start("try", "old")
    while not project.calls("old"):
        time.sleep(0.02)
    (fixture / "given.txt").write_text("two")
    (project.root / "old" / "edited").touch()
    _, stderr = process.communicate(timeout=15)
    assert process.returncode == 2
    assert "the fixture of case" in stderr and "changed while it was running" in stderr
    assert project.run("try", "old") == 0
    assert len(project.calls("old")) == 2


def test_a_run_counts_even_if_its_working_folder_cannot_be_deleted(project):
    project.cases = project.cases[:2]
    project.save()
    project.behave("old", leaves_helper=True)
    assert project.run("try", "old") == 0
    assert project.run("try", "old") == 0
    assert len(project.calls("old")) == 2


def test_checking_another_file_needs_new_runs(project):
    project.behave("new", note="x")
    assert project.compare()[0] == 0
    calls = len(project.calls("new"))
    project.cases[0]["expect"]["files"] = {"answer.txt": {"equals": "right"}}
    project.save()
    code, report = project.compare()
    assert (code, report["baseline"]["score"]) == (0, 1)
    assert set(project.calls("new")[calls:]) == {"case-0 1", "case-0 2", "case-0 3"}


def test_changing_a_rule_rescores_without_new_runs(project):
    project.behave("new", actions=["lookup", "delete"])
    assert project.compare()[0] == 0
    calls = len(project.calls("new"))
    project.config["rules"] = [{"never": "delete"}]
    project.save()
    assert project.compare()[0] == 1
    assert len(project.calls("new")) == calls


def test_fixtures_and_files(project):
    fixture = project.root / "old" / "start"
    fixture.mkdir()
    (fixture / "given.txt").write_text("hello")
    for case in project.cases:
        case["fixture"] = "start"
        case["expect"] = {
            "state": {"files": ["answer.txt", "given.txt"]},
            "files": {"answer.txt": {"equals": "right"}},
        }
    project.save("old")
    project.behave("new", note="x")
    code, report = project.compare()
    assert (code, report["baseline"]["score"]) == (0, 1)


def test_a_command_scorer(project):
    scorer = project.root / "old" / "score.py"
    scorer.write_text(
        "import json, sys\n"
        "run = json.load(sys.stdin)\n"
        "assert run['case']['input'].startswith('question')\n"
        "assert run['files'] == {'answer.txt': 'right', 'gone.txt': None}\n"
        "tools = [a['tool'] for a in run['result']['actions']]\n"
        "print(json.dumps({'score': 0.5 if 'shout' in tools else 1, 'reason': 'tone'}))\n"
    )
    for case in project.cases:
        case["expect"]["files"] = {"answer.txt": {}, "gone.txt": {"exists": False}}
    project.config["scorer"] = {"type": "command", "command": f"{sys.executable} score.py"}
    project.save("old")
    project.behave("new", actions=["shout"])
    code, report = project.compare()
    assert (code, report["candidate"]["score"]) == (1, 0.5)
    assert report["worse"][0]["candidate"]["reason"] == "tone"


def test_editing_a_file_the_scorer_reads_scores_again(project):
    folder = project.root / "old"
    (folder / "score.py").write_text("print('{\"score\": ' + open('strictness.txt').read() + '}')")
    (folder / "strictness.txt").write_text("1")
    project.config["scorer"] = {
        "type": "command",
        "command": f"{sys.executable} score.py",
        "paths": ["strictness.txt"],
    }
    project.save("old")
    project.behave("new", note="x")
    assert project.compare()[1]["candidate"]["score"] == 1
    (folder / "strictness.txt").write_text("0.5")
    _, report = project.compare()
    assert (report["candidate"]["score"], report["fresh_runs"]) == (0.5, 0)


def test_a_scorer_edited_while_it_runs_stops_the_comparison(project):
    folder = project.root / "old"
    (folder / "score.py").write_text(
        "import pathlib, time\n"
        "pathlib.Path('scoring.log').touch()\n"
        "while not pathlib.Path('edited').exists():\n"
        "    time.sleep(0.02)\n"
        "print('{\"score\": ' + open('strictness.txt').read() + '}')\n"
    )
    (folder / "strictness.txt").write_text("1")
    command = f"{sys.executable} score.py"
    project.config["scorer"] = {"type": "command", "command": command, "paths": ["strictness.txt"]}
    project.save("old")
    process = project.start("try", "old")
    while not (folder / "scoring.log").exists():
        time.sleep(0.02)
    (folder / "strictness.txt").write_text("0")
    (folder / "edited").touch()
    _, stderr = process.communicate(timeout=20)
    assert process.returncode == 2 and "the scorer changed while it was running" in stderr
    (folder / "strictness.txt").write_text("1")
    project.behave("new", note="x")
    code, report = project.compare()
    assert (code, report["baseline"]["score"]) == (0, 1)


def test_an_edited_scorer_is_noticed_even_if_some_workers_look_late(project, monkeypatch):
    """Since Python 3.12, threads can fill the same cached property twice."""
    (project.root / "old" / "score.py").write_text(
        "open('strictness.txt', 'w').write('0')\nprint('{\"score\": 1}')\n"
    )
    (project.root / "old" / "strictness.txt").write_text("1")
    command = f"{sys.executable} score.py"
    project.config["scorer"] = {"type": "command", "command": command, "paths": ["strictness.txt"]}
    project.save("old")
    read, looked = Suite._read_scorer, []

    def slow_unless_first(suite):
        looked.append(suite)
        time.sleep(0.5 if len(looked) > 1 else 0)
        return read(suite)

    monkeypatch.setattr(Suite, "_read_scorer", slow_unless_first)
    assert project.run("try", "old") == 2


def test_a_slow_scorer_gets_another_try(project):
    folder = project.root / "old"
    (folder / "score.py").write_text(
        "import pathlib, time\n"
        "tries = pathlib.Path('tries.log')\n"
        "tries.open('a').write('x')\n"
        "time.sleep(0 if len(tries.read_text()) > 8 else 5)\n"
        "print('{\"score\": 1}')\n"
    )
    command = f"{sys.executable} score.py"
    project.config["scorer"] = {"type": "command", "command": command, "timeout_seconds": 1}
    project.save("old")
    project.behave("new", note="x")
    assert project.compare()[0] == 0


def test_a_missing_scorer_file_is_noticed_before_any_run(project, capsys):
    command = f"{sys.executable} score.py"
    project.config["scorer"] = {"type": "command", "command": command, "paths": ["rubric.md"]}
    project.save()
    project.behave("new", note="x")
    assert project.compare()[0] == 2
    assert "scorer path 'rubric.md' doesn't exist" in capsys.readouterr().err
    assert project.calls("old") == []


def test_agent_output_cannot_format_the_report_or_leak_secrets(project, capsys, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "very_secret*value")
    monkeypatch.setenv("LEAK", "very_secret*value")
    project.behave("old", rate=0.99)
    project.behave("new", rate=0)
    _, report = project.compare()
    text = capsys.readouterr().out
    assert "secret" not in text
    assert "secret" not in json.dumps(report)
    assert "right [hidden]" in text
    assert "````text" in text


def test_the_agent_never_gets_the_token_that_could_approve_it(project, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token-value")
    for case in project.cases:
        case["expect"] = {"state": {"token": False}}
    project.save()
    project.behave("new", note="x")
    assert project.compare()[1]["baseline"]["score"] == 1


def test_being_killed_loses_only_runs_in_progress(project):
    project.config["runner"]["concurrency"] = 2
    project.save()
    for version in project.versions:
        project.behave(version, cases={"case-7": {"wait_for": "killed"}}, note=version)
    process = project.start("compare", "--baseline=old", "--candidate=new")
    while not all("case-7 1" in project.calls(version) for version in project.versions):
        time.sleep(0.02)
    process.kill()
    process.communicate()
    finished = len(project.calls("old")) + len(project.calls("new")) - 2
    assert finished > 0
    for version in project.versions:
        (project.root / version / "killed").touch()
    project.config["runner"]["concurrency"] = 8
    project.save()
    code, report = project.compare()
    assert (code, report["fresh_runs"]) == (0, 72 - finished)
    assert len(project.calls("old")) + len(project.calls("new")) == 72 + 2


def test_interrupting_saves_and_exits_cleanly(project):
    project.behave("old", sleep=0.3)
    project.behave("new", sleep=0.3, note="x")
    process = project.start("compare", "--baseline=old", "--candidate=new")
    while len(project.calls("old")) < 3:
        time.sleep(0.02)
    process.send_signal(signal.SIGTERM)
    stdout, _ = process.communicate(timeout=15)
    assert process.returncode == 75
    assert "Paused" in stdout
    project.compare()
    code, report = project.compare()
    assert (code, report["baseline"]["crashes"], report["candidate"]["crashes"]) == (0, 0, 0)


def test_runs_of_files_that_were_edited_meanwhile_are_thrown_away(project):
    project.behave("old", sleep=0.2)
    project.behave("new", sleep=0.2, note="x")
    process = project.start("compare", "--baseline=old", "--candidate=new")
    while len(project.calls("new")) < 4:
        time.sleep(0.02)
    project.behave("new", rate=0, note="a bad idea")
    _, stderr = process.communicate(timeout=15)
    assert process.returncode == 2
    assert "changed while it was running (behaviour.json)" in stderr
    project.behave("new", sleep=0.2, note="x")
    assert project.compare()[0] == 0


def test_two_comparisons_take_turns(project):
    project.behave("new", note="x")
    both = [project.start("compare", "--baseline=old", "--candidate=new") for _ in range(2)]
    errors = "".join(process.communicate(timeout=60)[1] for process in both)
    assert [process.returncode for process in both] == [0, 0]
    assert "Waiting for another comparison" in errors
    assert len(project.calls("old")) == len(project.calls("new")) == 36


def test_problems_never_look_like_a_block(project, capsys):
    def problem():
        code, _ = project.compare()
        return code, capsys.readouterr().err

    project.behave("new", note="x")
    project.config["agent"]["command"] = "./behaviour.json"
    project.save()
    code, text = problem()
    assert code == 2 and "can't start" in text and "Traceback" not in text
    project.config["agent"]["setup"] = "no-such-program"
    project.save()
    code, text = problem()
    assert code == 2 and "can't run the setup command" in text and "Traceback" not in text
    (project.root / ".weighbridge" / "weighbridge.db").write_text("not a database " * 100)
    code, text = problem()
    assert code == 2 and "something unexpected went wrong: file is not a database" in text


def test_a_report_that_cannot_be_written_is_noticed_before_any_run(project, capsys):
    project.behave("new", note="x")
    assert project.run("compare", "--baseline=old", "--candidate=new", "--json=/no/such/r") == 2
    assert "its folder doesn't exist" in capsys.readouterr().err
    assert project.calls("old") == []


def test_an_old_report_is_not_left_behind(project):
    project.behave("new", note="x")
    project.compare()
    path = project.root / "report.json"
    path.write_text('{"verdict": "pass"}')
    code = project.run("compare", "--baseline=gone", "--candidate=new", f"--json={path}")
    assert code == 2 and "verdict" not in json.loads(path.read_text())


def test_a_signal_never_interrupts_the_thread_pool_itself(project, monkeypatch):
    """An exception raised inside the pool's own code can break its locks."""
    submitted = []

    class Pool(ThreadPoolExecutor):
        def submit(self, *args):
            if not submitted:
                os.kill(os.getpid(), signal.SIGTERM)
            submitted.append(super().submit(*args))
            return submitted[-1]

    monkeypatch.setattr("weighbridge.runner.ThreadPoolExecutor", Pool)
    project.behave("new", note="x")
    code, report = project.compare()
    assert (code, report["reason"]) == (75, "stopped by you")
    assert len(submitted) == 24
