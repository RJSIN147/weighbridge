import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from weighbridge.budget import TryLater
from weighbridge.config import Case, ConfigError, DeepEvalScorer
from weighbridge.protocol import AgentResult
from weighbridge.scorers.deepeval import deepeval_scorer

pytest.importorskip("deepeval")


@pytest.fixture
def judge(monkeypatch):
    """A local stand-in for an OpenAI-compatible API."""
    server_state = {
        "status": 200,
        "content": '{"score": 8, "reason": "fine"}',
        "seen": [],
        "headers": {},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            server_state["body"] = json.loads(body)
            server_state["seen"].append(server_state["body"]["messages"][0]["content"])
            message = {"message": {"content": server_state["content"]}}
            reply = json.dumps({"choices": [message]}).encode()
            self.send_response(server_state["status"])
            for name, value in server_state["headers"].items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    server_state["url"] = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("JUDGE_KEY", "test")
    yield server_state
    server.shutdown()


def score(judge, **settings):
    metric = {"name": "Tone", "steps": ["Check that the reply is polite."]}
    scorer = deepeval_scorer(
        DeepEvalScorer(
            type="deepeval",
            model="judge",
            base_url=judge["url"],
            api_key_env="JUDGE_KEY",
            metrics=[metric],
            **settings,
        )
    )
    result = AgentResult.model_validate({"output": "Sure!", "actions": [{"tool": "refund"}]})
    return scorer(Case(id="a", input="Refund me"), result, {"letter.txt": "Dear Maria"})


def test_the_judge_sees_the_reply_the_actions_and_the_files(judge):
    value, reason = score(judge)
    assert value == pytest.approx(0.8)
    assert reason == "Tone 0.80: fine"
    assert all(text in judge["seen"][0] for text in ("Sure!", "refund", "letter.txt", "Dear Maria"))


def test_pass_at_turns_the_score_into_pass_or_fail(judge):
    assert score(judge, pass_at=0.7)[0] == 1
    assert score(judge, pass_at=0.9)[0] == 0


def test_a_busy_judge_is_not_a_bad_score(judge):
    judge["status"], judge["headers"] = 429, {"retry-after": "7"}
    with pytest.raises(TryLater) as error:
        score(judge)
    assert error.value.after == 7


def test_a_judge_that_talks_nonsense_is_not_a_bad_score(judge):
    judge["content"] = "I think it is quite good"
    with pytest.raises(TryLater, match="valid JSON"):
        score(judge)


def test_options_reach_the_judge(judge):
    score(judge, options={"max_completion_tokens": 300})
    assert judge["body"]["max_completion_tokens"] == 300


def test_a_missing_key_is_explained(judge, monkeypatch):
    monkeypatch.delenv("JUDGE_KEY")
    with pytest.raises(ConfigError, match="JUDGE_KEY"):
        score(judge)
