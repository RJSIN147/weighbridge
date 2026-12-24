"""A pretend agent, for trying Weighbridge without a model or an API key.

It follows the refund policy with plain code, then gets it wrong as often as
settings.json says. So you know the right verdict before you run the gate.
"""

import json
import random
import sys
from datetime import date
from pathlib import Path

settings = json.loads((Path(__file__).parent / "settings.json").read_text())
order = json.load(sys.stdin)["input"]
actions, refunds = [], []

if random.random() >= settings["skips_lookup"]:
    actions.append({"tool": "look_up_order", "args": {"id": order["id"]}})

age = date.fromisoformat(order["today"]) - date.fromisoformat(order["delivered"])
allowed = age.days <= 30 and order["item"] not in settings["never_refunds"]
if random.random() < settings["mistake_rate"]:
    allowed = not allowed

if allowed:
    refund = {"id": order["id"], "amount": order["price"]}
    actions.append({"tool": "issue_refund", "args": refund})
    refunds.append(refund)
    reply = f"I've refunded ${order['price']} for your {order['item']}."
else:
    reply = f"I'm sorry, I'm not able to refund your {order['item']}."

print(json.dumps({"output": reply, "actions": actions, "state": {"refunds": refunds}}))
