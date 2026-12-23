"""A small support agent. It makes one model call per run, to suit tight free tiers.

The model reads the customer's message and order, then returns the actions to
take and a reply. The actions run against an in-memory shop, never a real one.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
URL = os.environ.get("LLM_BASE_URL", "https://api.groq.com/openai/v1") + "/chat/completions"


class Shop:
    """The end result of a run is what's left in here."""

    def __init__(self):
        self.refunds, self.replacements, self.escalations = [], [], []

    def issue_refund(self, order_id, amount):
        self.refunds.append({"order_id": order_id, "amount": amount})

    def send_replacement(self, order_id, item):
        self.replacements.append({"order_id": order_id, "item": item})

    def escalate(self, reason):
        self.escalations.append({"reason": reason})


def ask_model(settings, system, user):
    body = {
        **settings,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
    }
    request = urllib.request.Request(
        URL,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['GROQ_API_KEY']}",
            "Content-Type": "application/json",
            "User-Agent": "weighbridge-example",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def run(case_input):
    settings = json.loads((HERE / "settings.json").read_text())
    system = (HERE / "prompt.md").read_text()
    reply = ask_model(settings, system, json.dumps(case_input))
    used = reply["usage"]
    usage = {
        "requests": 1,
        "input_tokens": used["prompt_tokens"],
        "output_tokens": used["completion_tokens"],
    }
    answer = json.loads(reply["choices"][0]["message"]["content"])
    shop, done = Shop(), []
    for action in answer.get("actions", []):
        tool, args = action["tool"], action.get("args", {})
        if tool not in ("issue_refund", "send_replacement", "escalate"):
            raise ValueError(f"the model asked for an unknown tool: {tool}")
        getattr(shop, tool)(**args)
        done.append({"tool": tool, "args": args})
    return {"output": answer["reply"], "actions": done, "state": vars(shop), "usage": usage}


def main():
    try:
        result = run(json.load(sys.stdin)["input"])
    except urllib.error.HTTPError as error:
        wait = error.headers.get("retry-after")
        result = {
            "error": {
                "message": f"HTTP {error.code}: {error.read().decode()[:300]}",
                "retryable": error.code == 429 or error.code >= 500,
                "retry_after": float(wait) if wait else None,
            }
        }
    except OSError as error:
        result = {"error": {"message": str(error), "retryable": True}}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
