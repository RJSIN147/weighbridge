# Support agent

A refund agent for an online shop. The model reads a message and an order, then returns the actions
to take and a reply. The actions run against an in-memory shop, so the gate can check the end result.

It makes one model call per run, because Groq's free tier allows 100 a day for each model. That is
also why `weighbridge.yaml` stops at 3 rounds.

| Edit in `changes/` | What it does |
|---|---|
| `kinder` | Tells the agent to find a way to say yes |
| `bigger-model` | Swaps gpt-oss-20b for gpt-oss-120b |
| `reworded` | Says two policy lines in other words |

```sh
../try_change.sh support_agent kinder
../try_change.sh support_agent bigger-model reworded   # reworded, as if bigger-model was already merged
```

If the day's calls run out, it pauses and says when to run the same command again.
