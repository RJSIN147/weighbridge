"""An agent whose behaviour is set by `behaviour.json` next to it. Makes no model calls."""

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

request = json.load(sys.stdin)
here = Path.cwd()
plan = json.loads((here / "behaviour.json").read_text())
case, number = request["case"], request["round"]
plan = {**plan, **plan.get("cases", {}).get(case, {})}

calls = here / "calls.log"
with calls.open("a") as log:
    log.write(f"{case} {number}\n")

if len(calls.read_text().splitlines()) > int(os.environ.get("NETWORK_DIES_AFTER", 10**9)):
    error = {"message": "HTTP 403: check your network settings"}
    print(json.dumps({"error": {**error, "retryable": plan.get("reports_outages", False)}}))
    sys.exit()
while plan.get("wait_for") and not (here / plan["wait_for"]).exists():
    time.sleep(0.02)
if plan.get("sleep"):
    time.sleep(plan["sleep"])
if plan.get("crash"):
    sys.exit("boom: the model name is wrong")
if plan.get("outages"):
    seen = sum(line.startswith(f"{case} {number}\n") for line in calls.read_text().splitlines(True))
    if seen <= plan["outages"]:
        error = {
            "message": plan.get("message", "over limit"),
            "retryable": True,
            "retry_after": plan["retry_after"],
        }
        print(json.dumps({"error": error, "usage": plan.get("usage_when_refused", {})}))
        sys.exit()

rng = random.Random(f"{plan.get('seed', 0)}:{case}:{number}")
good = rng.random() < plan.get("rate", 1.0) and number not in plan.get("fails_in", [])
workdir = Path(request["workdir"])
(workdir / "answer.txt").write_text("right" if good else "wrong")
if plan.get("leaves_helper"):
    # Like a browser that goes on writing its profile into the working folder.
    script = """if True:
        import os, sys, time
        end = time.time() + 2
        while time.time() < end:
            os.makedirs(sys.argv[1], exist_ok=True)
            open(f"{sys.argv[1]}/{time.time()}", "w").close()
    """
    helper = [sys.executable, "-c", script, str(workdir / "profile")]
    subprocess.Popen(helper, start_new_session=True, stderr=subprocess.DEVNULL)
    time.sleep(0.2)
actions = plan.get("actions", ["lookup"])
if plan.get("only_round", number) != number:
    actions = ["lookup"]
print("some logging first")
print(
    json.dumps(
        {
            "output": f"right {os.environ.get('LEAK', '')}" if good else "wrong ``` @everyone",
            "actions": [{"tool": tool, "args": {"case": case}} for tool in actions],
            "state": {
                "token": "GITHUB_TOKEN" in os.environ,
                "files": sorted(p.name for p in workdir.iterdir()),
            },
            "usage": plan.get("usage", {"requests": 1, "input_tokens": 80, "output_tokens": 20}),
        }
    )
)
