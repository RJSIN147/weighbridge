import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

import pytest

from weighbridge.evidence import Report, SideTotals
from weighbridge.github import CONTEXT, MARKER, handle_comment, publish

HEAD = "1a2b3c4d5e6f70819203a4b5c6d7e8f901234567"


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
            sha = path.split("/")[-2]
            return {"statuses": [s for s in self.statuses if s["sha"] == sha]}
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
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("GITHUB_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/agent")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token-value")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))

    def event(data):
        (tmp_path / "event.json").write_text(json.dumps(data))

    fake.event = event
    yield fake
    server.shutdown()


def report(verdict="review", reason="The runs don't settle it either way"):
    side = SideTotals(label="x", runs=30, score=0.9, crashes=0, tokens=0, cost_usd=0, seconds=1)
    return Report(
        id="abc", verdict=verdict, reason=reason, baseline=side, candidate=side, cases=10,
        rounds=3, max_rounds=3, max_drop=0.1, change=-0.05, low=-0.12, high=0.02,
    )  # fmt: skip


def publish_report(github, **kwargs):
    github.event({"pull_request": {"number": 7, "head": {"sha": HEAD}}})
    publish(report(**kwargs))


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
    return handle_comment(allow_author=False)


def test_publishing_twice_updates_one_comment(github):
    publish_report(github)
    publish_report(github, verdict="pass", reason="Fine")
    assert len(github.comments) == 1
    assert github.comments[0]["body"].startswith(MARKER)
    assert "✅ Pass" in github.comments[0]["body"]
    assert [s["state"] for s in github.statuses] == ["success", "pending"]


def test_someone_pasting_the_marker_is_not_mistaken_for_the_report(github):
    github.comments.append({"id": 1, "user": {"type": "User"}, "body": f"{MARKER} hi"})
    publish_report(github)
    assert github.comments[0]["body"] == f"{MARKER} hi"
    assert len(github.comments) == 2


@pytest.mark.parametrize(("word", "state"), [("approve", "success"), ("reject", "failure")])
def test_a_person_decides(github, word, state):
    publish_report(github)
    outcome = comment(github, f"Looked at it.\n/weighbridge {word} 1a2b3c4 wording only")
    assert outcome.endswith("by maria: wording only")
    assert github.statuses[0]["state"] == state
    assert github.statuses[0]["sha"] == HEAD
    assert github.statuses[0]["context"] == CONTEXT
    assert "by maria**" in github.comments[0]["body"]


@pytest.mark.parametrize(
    ("body", "person", "why"),
    [
        ("/weighbridge approve 1a2b3c4 ok", "stranger", "doesn't have write access"),
        ("/weighbridge approve 1a2b3c4 ok", "author", "Authors can't decide"),
        ("/weighbridge approve 9999999 ok", "maria", "isn't the latest commit"),
        ("/weighbridge approve 1a2b3c4", "maria", "include the commit and a reason"),
        ("/weighbridge approve looks good", "maria", "include the commit and a reason"),
        ("please approve", "maria", "No /weighbridge command"),
    ],
)
def test_bad_decisions_change_nothing(github, body, person, why):
    publish_report(github)
    assert why in comment(github, body, person)
    assert github.statuses[0]["state"] == "pending"


def test_a_block_or_a_pause_cannot_be_approved(github):
    for verdict in ("block", "paused"):
        publish_report(github, verdict=verdict, reason="Worse")
        assert "isn't waiting" in comment(github, "/weighbridge approve 1a2b3c4 ok")
        assert github.statuses[0]["state"] != "success"


def test_a_new_commit_needs_a_new_decision(github):
    publish_report(github)
    github.head = "f" * 40
    assert "isn't the latest" in comment(github, "/weighbridge approve 1a2b3c4 ok")
    assert "isn't waiting" in comment(github, "/weighbridge approve fffffff ok")


def test_bots_are_ignored(github):
    publish_report(github)
    assert "Not a comment by a person" in comment(
        github, "/weighbridge approve 1a2b3c4 x", kind="Bot"
    )
