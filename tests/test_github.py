import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

import pytest

from weighbridge.evidence import CaseChange, Report, RunView, SideTotals
from weighbridge.github import handle_comment, marker, publish

HEAD = "1a2b3c4d5e6f70819203a4b5c6d7e8f901234567"
BASE = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432"
ID = "abcdef0123"


class FakeGitHub:
    """Just enough of GitHub's API to test against, over real HTTP."""

    def __init__(self):
        self.comments = []
        self.statuses = []
        self.permissions = {"maria": "write", "author": "write", "stranger": "read"}
        self.head = HEAD

    def handle(self, method, path, body):
        if path.endswith("/permission"):
            return {"permission": self.permissions[path.split("/")[-2]]}
        if path.startswith("/pulls/"):
            return {"head": {"sha": self.head}, "user": {"login": "author"}}
        if path.startswith("/statuses/"):
            self.statuses.insert(0, {**body, "sha": path.rsplit("/", 1)[1]})
            return {}
        if path.endswith("/status"):
            sha, latest = path.split("/")[-2], {}
            for status in self.statuses:
                if status["sha"] == sha:
                    latest.setdefault(status["context"], status)
            return {"statuses": list(latest.values())}
        if path.startswith("/issues/comments/"):
            comment = next(c for c in self.comments if c["id"] == int(path.rsplit("/", 1)[1]))
            comment["body"] = body["body"]
            return comment
        if method == "POST":
            comment = {"id": len(self.comments) + 1, "user": {"type": "Bot"}, **body}
            self.comments.append(comment)
            return comment
        return self.comments


@pytest.fixture
def github(monkeypatch, tmp_path):
    fake = FakeGitHub()

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size)) if size else None
            path = urlparse(self.path).path.removeprefix("/repos/me/agent")
            reply = json.dumps(fake.handle(self.command, path, body)).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        do_GET = do_POST = do_PATCH = respond

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setenv("GITHUB_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/agent")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token-value")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))

    def event(data):
        (tmp_path / "event.json").write_text(json.dumps(data))

    fake.event, fake.folder = event, tmp_path
    yield fake
    server.shutdown()


def report(verdict="review", reason="The runs don't settle it either way", id=ID):
    side = SideTotals(
        label=BASE[:7], runs=30, score=0.9, crashes=0, tokens=0, cost_usd=0, seconds=1
    )
    return Report(
        id=id, verdict=verdict, reason=reason, baseline=side, candidate=side, cases=10,
        rounds=3, max_rounds=3, max_drop=0.1, change=-0.05, low=-0.12, high=0.02,
    )  # fmt: skip


def publish_data(github, data, project="."):
    head, base = {"sha": HEAD, "ref": "kinder"}, {"sha": BASE, "ref": "main"}
    github.event({"pull_request": {"number": 7, "head": head, "base": base}})
    path = github.folder / "report.json"
    path.write_text(json.dumps(data))
    return publish(path, project)


def publish_report(github, project=".", **kwargs):
    return publish_data(github, report(**kwargs).model_dump(), project)


def comment(github, body, person="maria", kind="User"):
    github.event(
        {
            "issue": {"number": 7, "pull_request": {}},
            "comment": {
                "body": body,
                "user": {"login": person, "type": kind},
                "html_url": "https://github.com/me/agent/pull/7#c1",
            },
        }
    )
    return handle_comment(lambda project: project == "agents/mine")


def test_publishing_twice_updates_one_comment(github):
    publish_report(github)
    publish_report(github, verdict="pass", reason="Fine")
    assert len(github.comments) == 1
    assert github.comments[0]["body"].startswith(marker("."))
    assert "✅ Pass" in github.comments[0]["body"]
    assert [s["state"] for s in github.statuses] == ["success", "pending"]


def test_the_summary_has_every_case_and_the_comment_links_to_it(github, monkeypatch):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(github.folder / "summary.md"))
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    run = RunView(status="ok", score=0, reason="", output="hi", actions=[], failed=[])
    case = {"input": "x", "baseline_scores": [1], "candidate_scores": [0], "broken": False}
    worse = [CaseChange(id=f"c{i}", baseline=run, candidate=run, **case) for i in range(7)]
    publish_data(github, report().model_copy(update={"worse": worse}).model_dump())
    comment, summary = github.comments[0]["body"], (github.folder / "summary.md").read_text()
    assert comment.count("<details>") == 5 and summary.count("<details>") == 7
    link = "[page of this run](https://github.com/me/agent/actions/runs/42)"
    assert f"The {link} shows every case." in comment and link not in summary


def test_a_pause_says_how_to_go_on(github, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    data = report(verdict="paused", reason="The daily limit").model_dump()
    publish_data(github, {**data, "resume_at": 1766671500})
    body = github.comments[0]["body"]
    link = "[page of this run](https://github.com/me/agent/actions/runs/42)"
    assert f"To go on, choose **Re-run all jobs** on the {link}" in body
    assert re.search(r"more runs from \d\d:\d\d [A-Z+0-9]+ on \d\d Dec", body)


def test_a_block_says_that_it_cannot_be_approved(github):
    publish_report(github, verdict="block", reason="Worse")
    assert "A block can't be approved. Fix the change." in github.comments[0]["body"]
    assert "/weighbridge" not in github.comments[0]["body"]


def test_a_change_that_does_not_touch_the_agent_gets_no_comment(github):
    assert publish_report(github, verdict="unchanged") == 0
    assert (github.comments, github.statuses[0]["state"]) == ([], "success")
    # An older report would be wrong by now, so that one changes.
    publish_report(github)
    publish_report(github, verdict="unchanged")
    [only] = github.comments
    assert "didn't change" in only["body"] and "Needs a person" not in only["body"]


@pytest.mark.parametrize(
    ("found", "text"),
    [
        ({"unwatched": ["tools.py"]}, "edits `tools.py`, which `agent.paths` doesn't cover"),
        ({"grading_edited": True}, "They count once it's merged."),
    ],
)
def test_there_is_a_comment_if_the_agent_only_seems_unchanged(github, found, text):
    publish_data(github, {**report(verdict="unchanged").model_dump(), **found})
    assert text in github.comments[0]["body"]


def test_versions_are_named_after_their_branches(github):
    publish_report(github)
    assert "| Old: main (9f8e7d6) | New: kinder (1a2b3c4) |" in github.comments[0]["body"]


@pytest.mark.parametrize(
    ("verdict", "code"), [("pass", 0), ("unchanged", 0), ("block", 1), ("review", 0), ("paused", 0)]
)
def test_only_a_block_fails_the_job(github, verdict, code):
    assert publish_report(github, verdict=verdict) == code


def test_a_problem_is_explained_on_the_pull_request(github):
    publish_report(github, verdict="pass")
    assert publish_data(github, {"problem": "cases.yaml: `expect` is missing"}) == 2
    assert "cases.yaml: `expect` is missing" in github.comments[0]["body"]
    assert "✅" not in github.comments[0]["body"]
    assert github.statuses[0]["state"] == "error"


def test_a_missing_report_is_an_error_not_a_pass(github):
    github.event({"pull_request": {"number": 7, "head": {"sha": HEAD}}})
    assert publish(github.folder / "nothing.json", ".") == 2
    assert github.statuses[0]["state"] == "error"


def test_someone_pasting_the_marker_is_not_mistaken_for_the_report(github):
    github.comments.append({"id": 1, "user": {"type": "User"}, "body": f"{marker('.')} hi"})
    publish_report(github)
    assert github.comments[0]["body"] == f"{marker('.')} hi"
    assert len(github.comments) == 2


@pytest.mark.parametrize(
    ("word", "state", "title"),
    [("approve", "success", "✅ Approved"), ("reject", "failure", "⛔ Rejected")],
)
def test_a_person_decides(github, word, state, title):
    publish_report(github)
    outcome = comment(github, f"Looked at it.\n/weighbridge {word} {ID} wording only")
    assert outcome.endswith(f"by maria ({ID}): wording only")
    assert github.statuses[0]["state"] == state
    assert github.statuses[0]["sha"] == HEAD
    assert github.statuses[0]["context"] == "weighbridge"
    body = github.comments[0]["body"]
    assert body.startswith(
        f"{marker('.')}\n## {title} by maria\n\n**Why:** [maria's comment](https:"
    )
    assert "Needs a person" not in body and "### Decide" not in body
    assert "| Score |" in body and "For commit `1a2b3c4`" in body


@pytest.mark.parametrize(
    ("body", "person", "why"),
    [
        (f"/weighbridge approve {ID} ok", "stranger", "doesn't have write access"),
        (f"/weighbridge approve {ID} ok", "author", "Authors can't decide"),
        ("/weighbridge approve 9999999999 ok", "maria", f"The latest is `{ID}`"),
        ("/weighbridge approve 1a2b3c4 ok", "maria", f"`/weighbridge approve {ID} why`"),
        (f"/weighbridge approve {ID}", "maria", "include the comparison's id and your reason"),
        ("/weighbridge approve looks good", "maria", "include the comparison's id"),
        ("please approve", "maria", "No /weighbridge command"),
        # Copied from the report without filling it in.
        (f"/weighbridge approve {ID} your reason", "maria", "include the comparison's id and your"),
        (
            f"/weighbridge approve {ID} ok\n/weighbridge reject {ID} or not",
            "maria",
            "more than one decision",
        ),
        ("/weighbridge\napprove the change?", "maria", "No /weighbridge command"),
        # Showing how it works isn't deciding.
        (f"Like this:\n```\n/weighbridge approve {ID} ok\n```\nBut don't.", "maria", "No /weigh"),
        (f"~~~text\r\n/weighbridge approve {ID} ok", "maria", "No /weighbridge command"),
        (f"> /weighbridge approve {ID} ok", "maria", "No /weighbridge command"),
    ],
)
def test_bad_decisions_change_nothing(github, body, person, why):
    publish_report(github)
    assert why in comment(github, body, person)
    assert github.statuses[0]["state"] == "pending"


def test_the_examples_in_the_report_work_once_a_reason_is_filled_in(github):
    publish_report(github)
    examples = re.findall(r"```\n(/weighbridge .*?)\n```", github.comments[0]["body"])
    assert [example.split()[1] for example in examples] == ["approve", "reject"]
    # Someone may paste both, and fill in only one.
    comment(github, "\n".join([examples[0], examples[1].replace("your reason", "Too rude")]))
    assert github.statuses[0]["description"] == f"Rejected by maria ({ID}): Too rude"


def test_a_person_can_change_their_mind(github):
    publish_report(github)
    comment(github, f"/weighbridge approve {ID} looks fine")
    comment(github, f"/weighbridge reject {ID} I had missed the second case")
    assert [status["state"] for status in github.statuses] == ["failure", "success", "pending"]
    body = github.comments[0]["body"]
    assert "Rejected by maria" in body and "Approved" not in body
    assert body.count("**Why:**") == 1 and "The runs don't settle it" in body


@pytest.mark.parametrize(
    ("verdict", "why"),
    [("block", "A block can't be approved"), ("paused", "is waiting for a decision")],
)
def test_a_block_or_a_pause_cannot_be_approved(github, verdict, why):
    publish_report(github, verdict=verdict, reason="Worse")
    assert why in comment(github, f"/weighbridge approve {ID} ok")
    assert github.statuses[0]["state"] != "success"


def test_a_new_commit_needs_a_new_decision(github):
    publish_report(github)
    github.head = "f" * 40
    refused = comment(github, f"/weighbridge approve {ID} ok")
    assert refused == "Nothing on the latest commit, `fffffff`, is waiting for a decision."
    assert {status["state"] for status in github.statuses} == {"pending"}


def test_a_command_can_follow_a_code_block(github):
    publish_report(github)
    comment(github, f"```\nsome output\n```\n/weighbridge approve {ID} it's only wording")
    assert github.statuses[0]["state"] == "success"


def test_running_the_job_again_keeps_a_decision_until_the_evidence_changes(github):
    publish_report(github)
    comment(github, f"/weighbridge reject {ID} it skips the date check")
    assert publish_report(github) == 0
    assert github.statuses[0]["state"] == "failure"
    assert "Rejected by maria" in github.comments[0]["body"]

    publish_report(github, id="0123456789")
    assert github.statuses[0]["state"] == "pending"
    assert "Needs a person" in github.comments[0]["body"]


def test_an_old_commits_job_does_not_replace_the_latest_report(github):
    github.head = "f" * 40
    publish_report(github, verdict="pass", reason="Fine")
    assert github.comments == []
    assert (github.statuses[0]["sha"], github.statuses[0]["state"]) == (HEAD, "success")


def test_two_agents_in_one_repository_cannot_hide_each_other(github):
    publish_report(github, project="agents/a", verdict="block", reason="Worse")
    publish_report(github, project="agents/b", verdict="pass", reason="The same")
    assert [(s["context"], s["state"]) for s in github.statuses] == [
        ("weighbridge (agents/b)", "success"),
        ("weighbridge (agents/a)", "failure"),
    ]
    assert len(github.comments) == 2
    assert "## ⛔ Block in `agents/a`" in github.comments[0]["body"]


def test_a_decision_is_about_one_agent_only(github):
    publish_report(github, project="agents/theirs")
    publish_report(github, project="agents/mine", id="0123456789")
    # Only this project lets authors decide on their own changes.
    assert "Authors can't" in comment(github, f"/weighbridge approve {ID} ok", "author")
    comment(github, "/weighbridge approve 0123456789 ok", "author")
    latest = {}
    for status in github.statuses:
        latest.setdefault(status["context"], status["state"])
    assert latest == {
        "weighbridge (agents/mine)": "success",
        "weighbridge (agents/theirs)": "pending",
    }
    theirs, mine = [found["body"] for found in github.comments if "## " in found["body"]]
    assert "Needs a person in `agents/theirs`" in theirs
    assert "## ✅ Approved by author in `agents/mine`\n" in mine


def test_a_report_that_is_too_long_still_arrives(github):
    publish_data(github, {"problem": "x"})
    publish_report(github, reason="much " * 20_000)
    assert len(github.comments[0]["body"]) < 65_536
    assert "too long for a comment" in github.comments[0]["body"]


def test_bots_are_ignored(github):
    publish_report(github)
    command = f"/weighbridge approve {ID} x"
    assert "Not a comment by a person" in comment(github, command, kind="Bot")
