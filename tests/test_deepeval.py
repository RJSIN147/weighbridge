import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from weighbridge.config import Case, ConfigError, DeepEvalScorer
from weighbridge.protocol import AgentResult
from weighbridge.scorers import ScorerUnavailable
from weighbridge.scorers.deepeval import deepeval_scorer

pytest.importorskip("deepeval")


@pytest.fixture
def judge(monkeypatch):
    """A local stand-in for an OpenAI-compatible API."""
    server_state = {"status": 200, "content": '{"score": 8, "reason": "fine"}', "seen": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            server_state["seen"].append(json.loads(body)["messages"][0]["content"])
            message = {"message": {"content": server_state["content"]}}
            reply = json.dumps({"choices": [message]}).encode()
            self.send_response(server_state["status"])
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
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
    return scorer(Case(id="a", input="Refund me"), result)


def test_the_judge_sees_the_reply_and_the_actions(judge):
    value, reason = score(judge)
    assert value == pytest.approx(0.8)
    assert reason == "Tone 0.80: fine"
    assert "Sure!" in judge["seen"][0] and "refund" in judge["seen"][0]


def test_pass_at_turns_the_score_into_pass_or_fail(judge):
    assert score(judge, pass_at=0.7)[0] == 1
    assert score(judge, pass_at=0.9)[0] == 0


def test_a_busy_judge_is_not_a_bad_score(judge):
    judge["status"] = 429
    with pytest.raises(ScorerUnavailable):
        score(judge)


def test_a_missing_key_is_explained(judge, monkeypatch):
    monkeypatch.delenv("JUDGE_KEY")
    with pytest.raises(ConfigError, match="JUDGE_KEY"):
        score(judge)
