# Support agent

A refund agent for an online shop. The model reads a message and an order, then returns the actions
to take and a reply. The actions run against an in-memory shop, so the gate can check the end result.

It makes one model call per run, because Groq's free tier allows 100 a day for each model. That is
also why `weighbridge.yaml` stops at 5 rounds.

These are real comparisons from December 2026. Your scores will differ a little.

| Edits in `changes/` | What the last one does | Old → new score | Verdict |
|---|---|---|---|
| `bigger-model` | Swaps gpt-oss-20b for gpt-oss-120b | 69% → 97% | Pass after 2 rounds |
| `bigger-model cheaper-model` | Goes back to the cheaper model | 97% → 69% | Block after 2 rounds |
| `bigger-model reworded` | Says two policy lines in other words | 96% → 92% | Needs a person after 5 rounds |
| `kinder` | Tells the agent to find a way to say yes | 74% → 69% | Needs a person after 5 rounds |
| `bigger-model`, compared with itself | Nothing | 96% → 91% | Needs a person after 5 rounds |

```sh
../try_change.sh support_agent bigger-model
../try_change.sh support_agent bigger-model reworded   # reworded, as if bigger-model was already merged
```

If the day's calls run out, it pauses and says when to run the same command again.
