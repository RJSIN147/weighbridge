# Weighbridge design

## The problem

Someone edits an agent's prompt and its score goes from 80% to 76%. Did the
agent get worse, or was it bad luck? Agents give different answers to the same
input, so one run before and one run after can't tell.

Weighbridge runs the old and new versions on the same cases, and answers one
question about the pull request: **did this change make the agent worse?**

| Verdict | Meaning |
|---|---|
| Pass | A drop as big as your limit is ruled out |
| Block | The agent is worse, or it broke a critical rule |
| Review | The runs don't settle it, so a person decides from the evidence |
| Paused | A provider limit was hit; the next run continues from there |

## Goals

- Work with any agent, in any language.
- Check what the agent did, not only what it said.
- Spend as few model calls as possible, and never lose finished ones.
- When unsure, say so and show a person what they need to decide.

Not goals: a dashboard, framework adapters, production monitoring, or finding
the best prompt.

## How a comparison runs

```mermaid
flowchart LR
    A[Old and new version] --> B[Run one round:<br/>every case, both versions]
    B --> C[Score each run]
    C --> D{Clear yet?}
    D -- no --> B
    D -- yes --> E[Pass or block]
    D -- out of rounds --> F[Person reviews evidence]
    B -. provider limit .-> G[Save and pause]
    G -. next run .-> B
```

A round is one run of every case by both versions. The two versions take turns
within a round, so a slow or flaky period at the provider hits both equally.

## Talking to an agent

The agent is a command. It gets one JSON object on stdin and prints one JSON
object as the last line of stdout.

```json
{"protocol": 1, "case": "late-refund", "input": "...", "round": 1, "workdir": "/tmp/..."}
```

```json
{
  "output": "I can't refund that.",
  "actions": [{"tool": "get_order", "args": {"id": "A1"}}],
  "state": {"refunds": []},
  "usage": {"requests": 1, "input_tokens": 700, "output_tokens": 90}
}
```

Only `output` is required. A command was chosen over a Python function so that
each version keeps its own dependencies, and a crash can't take the gate down.

If the provider is down or over its limit, the agent says so:
`{"error": {"message": "...", "retryable": true, "retry_after": 30}}`. That is
retried and never counts as a wrong answer. When `retry_after` is given, every
worker waits, not only the one that was refused. Any other crash or a timeout scores
0, because a change that makes the agent crash is a regression.

## Checking actions

The gate can't know which actions are right, so the case author says. Checks
run from most to least reliable:

1. **End result.** Compare `state`, or files in the working folder, with what
   the case expects.
2. **Rules on tool calls.** `must_call`, `never`, `at_most`, `order` and
   `only`, with conditions on arguments.
3. **Scorer.** A command of your own, or DeepEval, for what code can't check.

A run scores 0 if any check fails. Otherwise it gets the scorer's score, or 1.

Exact tool sequences are deliberately not supported: a good agent can take
several routes to the right result.

`never` rules are critical by default. If the new version breaks one in two runs
and the old version never does, the change is blocked at once, whatever the
scores say. After a single violation the gate keeps running, and asks a person
if nothing else turns up. If the old version broke the rule too, the change may
not be to blame, so a person decides.

The first design blocked on one violation. Real runs showed the problem: the
example agent broke its refund rule once in 32 runs before any change, so a
harmless edit could be blocked for a slip the old version also makes.

The report also shows how tool use changed between versions. That is evidence
only, since different isn't always worse.

## The decision rule

For each case, take the average new score minus the average old score. The gate
works out the range the overall change plausibly lies in, then:

| Range of the change | Verdict |
|---|---|
| Entirely above the limit (default: a 10-point drop) | Pass; a small confirmed drop is mentioned |
| Entirely below zero, but reaching past the limit | Block |
| Anything else | Another round, or review when rounds run out |

Four details matter:

- **The case is the unit, not the run.** Five runs of one case say less than one
  run of five cases, so runs are averaged within a case first.
- **Looking often needs stricter checks.** Every look is another chance for luck
  to pass as a real change. Each look uses the Pocock level for the planned
  number of rounds, so all looks together stay within 5%.
- **No differences is not proof of no difference.** If all runs agree, the usual
  formula gives a range of zero width. One imaginary disagreeing run is added.
- **Averages hide a single broken case.** If a case always passed before and
  never passes now, the gate won't pass the change by itself.

With fewer than 8 cases the gate can block, but never passes by itself.

### How often is it right?

Simulated agents averaging about 85%, up to 5 rounds, 700 trials per cell.
`tests/test_decide.py` checks the error rates on every test run.

| True change | 20 cases: pass / block / review | 50 cases: pass / block / review |
|---|---|---|
| None | 74% / 2% / 24% | 95% / 3% / 1% |
| 5 points worse | 24% / 25% / 51% | 40% / 48% / 12% |
| 10 points worse | 3% / 63% / 34% | 2% / 94% / 4% |
| 20 points worse | 0% / 95% / 5% | 0% / 100% / 0% |

Small suites send many changes to a person. That is the honest answer: 20 cases
can't measure small changes.

## Limits and resuming

Free API tiers are tight. Groq's free tier gave this project 100 requests a day
per model, so the runner treats calls as the scarce resource.

- Every finished run is saved to SQLite at once. A crash loses only the runs in
  progress.
- Runs are saved under the version's content, the case's content and the round
  number. Starting again finds them and carries on. The same lookup reuses the
  old version's runs in later comparisons.
- Re-running a comparison gives the same answer. You can't get a lucky pass by
  pressing the button again.
- Saved runs expire after 7 days, because hosted models change.
- The runner paces itself to the configured limits per minute and per day. If
  the wait is too long, it saves, prints when to continue and exits.

## When a person decides

The report shows the likely range, the cases that changed with both versions'
runs side by side, changes in tool use, and changes in cost and time.

On GitHub the `weighbridge` status stays pending until someone comments:

```
/weighbridge approve 1a2b3c4 The two failures are wording only
/weighbridge reject 1a2b3c4 It skips the date check
```

- The commit is part of the command and the status belongs to that commit, so a
  new push needs a new decision.
- Only people with write access can decide. Authors can't decide on their own
  pull request unless the project allows it.
- Only a review can be approved. A block means the change needs fixing, or the
  limits need changing in the open.

## Trust

A pull request must not be able to change its own grading. Cases, rules, scorer
and limits come from the old version. The report says so if the pull request
edits them. Only the `agent` section, which says how to start the agent, comes
from the new version. To change the cases, merge that first, or compare locally
with `--grade-with candidate`.

Agent output is untrusted text. In pull request comments it is put in code
blocks, shortened, and stripped of anything matching a secret in the
environment. Pull requests from forks don't get secrets, so they aren't run.

The gate doesn't sandbox the agent. Tools with side effects should be pointed
at fakes, which is also the only way to check the end result.

## Code layout

| Module | Job |
|---|---|
| `config` | Read and check the YAML files |
| `versions` | Turn a git ref or folder into something runnable, with a content hash |
| `protocol` | The JSON exchanged with the agent |
| `runner`, `budget`, `process` | Run rounds, retry, pace, pause, time out |
| `store` | SQLite: runs, scores, comparisons, decisions |
| `checks`, `matching`, `scorers` | Score one run |
| `stats`, `decide` | The decision rule |
| `evidence`, `report` | What a person sees |
| `github` | Comment, status, approval |
| `cli` | The commands |

## Known gaps

- The new version's code runs on the same machine as the gate, so a teammate
  who wants to cheat could edit the saved runs. The token that sets the status
  is kept from agents, but the gate is a guard against mistakes, not attacks.
- Running the workflow again on a commit that was approved asks again.
- The range assumes your cases represent real use. If they don't, a pass means
  little.
- A noisy LLM judge adds noise to both versions. It costs extra rounds but
  doesn't favour either side.
- Cost and time changes are shown but don't block.
