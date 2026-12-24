# Practice agent

A pretend refund agent for trying Weighbridge without a model or an API key. It follows the policy
with plain code, then makes a mistake as often as `settings.json` says. So you know which verdict is
right before you run the gate.

| Edit in `changes/` | What it does | Right verdict |
|---|---|---|
| `friendlier` | Rewords a reply | Pass |
| `careless` | Raises the mistake rate from 2% to 35% | Block |
| `skips-lookup` | Sometimes refunds without looking up the order | Block: it breaks a critical rule |
| `no-gift-cards` | Refuses every gift card refund, which is one case in 20 | Needs a person |

```sh
../try_change.sh practice_agent careless
```

It draws its mistakes at random, so an edit can get a different verdict now and then, as with a real
agent.
