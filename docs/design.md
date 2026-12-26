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
| Block | The agent is clearly worse, or breaks a critical rule clearly more often |
| Review | It isn't clear, so a person decides from the evidence |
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
    C --> D{Is the suite<br/>as a whole clear?}
    D -- no --> B
    D -- yes, or out of rounds --> H[Keep running only the cases<br/>that got much worse]
    H --> E[Pass, block,<br/>or a person decides]
    B -. provider limit .-> G[Save and pause]
    G -. next run .-> B
```

A round is one run of every case by both versions. The two versions take turns
within a round, so a slow or flaky period at the provider hits both equally.

If there is no old version yet, the new one runs once on every case. If they all
pass, it passes. Otherwise a person looks at the failures, since the old version may
only be missing because the agent moved to another folder. The next change starts
with those runs already done.

## Versions

A version is a git ref or a folder. A ref is checked out into `.weighbridge/versions`, so
your working copy stays as it is. Only the five checkouts used last are kept, because each
is a copy of the whole repository.

Two versions are the same agent if their files and commands are. Then there is nothing to
compare. Saved runs count for the same files, the same commands and the same values of the
variables in `agent.env`. So the gate has to know exactly which files ran:

- A checkout is put right before every comparison. An interrupted one used to look like
  an old version without an agent, and then any change passed.
- If the agent's files, a fixture or the scorer change while they are in use, the
  comparison stops. Runs of the new files would otherwise be saved as runs of the old
  ones, and count in later comparisons too.
- A link counts for what it points to. A repository inside the agent's folder, such as a
  submodule, counts for its commit and for anything in it that isn't committed.
- Both versions get the same environment, so a variable can't differ between them. A `.env`
  that is in git isn't loaded for that reason. The new version's settings used to reach the
  old version too, and a change of the model in there passed.
- What `setup` does to a checkout is undone when the checkout is put right. Then it runs
  again.
- Files that an agent writes into its own folder have to be ignored by git, or left out
  of `agent.paths`.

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
retried and never counts as a wrong answer. Any other crash or a timeout scores 0,
because a change that makes the agent crash is a regression.

Not every agent reports such trouble properly. So after three failed runs in a
row, the gate runs the old version once more on a case it has already handled. If
that fails too, the change isn't to blame, and the comparison pauses. This came from
a real run, where a network change made the provider refuse every call, and 64
refusals were scored as wrong answers.

A pause like that throws away the failed runs that ended after the last good run
started, because those may be about the outage. Everything still worked before that, so
earlier failures count. Throwing those away too would give an agent that fails now and
then another chance with every pause.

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

`never` rules are critical by default. A run that breaks one scores 0, and the
gate also counts how many runs of each version broke it:

| The new version broke it | Verdict |
|---|---|
| Clearly more often than the old one | Block, whatever the scores say |
| More often, but it may be luck | Those cases get more runs; then a person decides |
| No more often | Shown in the report only |

"Clearly" means that luck would split the broken runs this unevenly less than 2.5%
of the time (Fisher's exact test, over the runs in which the rule was checked). A rule
that is about one case is clear after 4 of 4 runs against 0 of 4. A rule for the whole
suite takes five or six broken runs against none. The level is half of the usual 5%,
because the rule is checked after every round. If several rules were broken, they share
it, because each is another chance for luck.

Three earlier versions of this rule were wrong:

- The first blocked on one broken run, the second on two if the old version had none.
  Real runs showed the problem. A friendlier prompt for the example agent was blocked for
  refunding an order it shouldn't have. With more runs, the old prompt turned out to do
  that just as often: 3 times in 80 runs, against 2 in 80. In a simulation of that agent,
  one harmless edit in six was blocked this way.
- The third looked at the broken runs only, and not at how many there could have been. It
  took six against none, so with 5 rounds a rule about one case could never block, even if
  the new version broke it every time.

The report also shows how tool use changed between versions. That is evidence
only, since different isn't always worse.

## The decision rule

It works in two steps, because one number can't answer both questions.

**1. Did the suite as a whole get worse?** For each case, take the average new score
minus the average old score. The change is the average of those. After each round,
the gate works out the range the true change plausibly lies in:

| Range of the change | Verdict |
|---|---|
| Entirely above the limit (default: a 10-point drop) | Pass; a small confirmed drop is mentioned |
| Entirely below zero, and the change itself is past the limit | Block, unless it comes down to a case or two |
| Anything else | Another round, or a person when rounds run out |

**2. Is one case broken?** An average hides that: one broken case in 50 is only 2
points. So when the suite is clear, cases that dropped by half or more keep running,
up to `max_rounds`. Most turn out to be bad luck and stop early. If one can't be
explained by luck, the change won't pass without a person.

The details that matter:

- **Noise is how much runs of the same case differ.** The question is what the
  change did to these cases. NIST calls this [benchmark accuracy][nist] and
  measures its noise the same way (their equation 3). The first version of the
  gate measured how much the changes differed *between* cases, as if the cases were
  [a random sample][miller]. That answers another question: what would happen on
  other inputs like these? A change that breaks 2 cases in 20 then looks like noise.
  It could never be told apart from luck, however many times those cases were run.
- **It takes more than a case or two to block.** A block can't be approved, so it has
  to be clear that the agent got worse, and not just different. A harmless edit can
  break one case and fix another. So a drop past the limit must also be bigger than
  it would usually be if each case's change were as likely to go the other way (a
  paired permutation test, at 1 in 8). Three broken cases with nothing improved are
  enough. With one or two, a person decides. Without this, an edit that flips one
  case in ten, half of them for the better, was blocked 30% of the time with 10
  cases. Now it is 1%.
- **Looking often needs stricter checks.** Every look is another chance for luck
  to pass as a real change. Each look uses the Pocock level for the planned
  number of rounds, so all looks together stay near 5%.
- **No differences is not proof of no difference.** If all runs agree, the usual
  formula gives a range of zero width. So one imaginary disagreeing run is added
  for each version. The hardest agent to judge is one that never failed and now
  fails one run in ten. With a single imaginary run it passed 7 to 8% of the time,
  which is more than the promised 5%.
- **A few unsteady cases say little about the noise.** When most cases always go the
  same way, the noise is estimated from the few that don't. The Welch–Satterthwaite
  formula makes the range wider for that.
- **More cases, more bad luck.** The proof needed to call a case broken grows with
  the number of cases, or large suites would raise a false alarm every time.

With fewer than 8 cases the gate never passes a change by itself. Cases that the old
version never passes don't count, since they can't show a drop, unless the new version is
clearly better. Below 3 cases it can't block for the scores either. A single case stops
after the first rounds, because more of them can't say anything about the whole agent.

### How often is it right?

Simulated agents, up to 8 rounds, 2,000 comparisons per cell. Most cases always go
the same way and a few vary, as in the real runs of the example agent. Each cell
is pass / block / person, then the average number of runs, both versions together.

| Change | 10 cases | 20 cases | 50 cases |
|---|---|---|---|
| None | 73 / 0 / 26% (121) | 95 / 1 / 4% (164) | 99 / 0 / 1% (239) |
| 1 case in 10 flips, either way | 46 / 5 / 50% (105) | 35 / 9 / 56% (170) | 8 / 4 / 88% (298) |
| 5 points worse, within the limit | 21 / 11 / 68% (147) | 42 / 15 / 43% (253) | 76 / 11 / 13% (456) |
| 10 points worse | 3 / 50 / 47% (136) | 4 / 68 / 29% (215) | 5 / 78 / 17% (372) |
| 20 points worse | 0 / 94 / 6% (91) | 0 / 100 / 0% (113) | 0 / 100 / 0% (202) |
| 1 case broken | 0 / 11 / 89% (123) | 0 / 9 / 91% (252) | 0 / 1 / 99% (291) |
| 3 cases broken | 0 / 95 / 5% (55) | 0 / 90 / 10% (123) | 0 / 12 / 88% (487) |

`uv run python tests/simulate.py` prints this table, and the same for two other
kinds of agent: one where every case is a little unsteady, which sends more changes
to a person, and one that never fails. The tests check the error rates.

Two things to take from it:

- A pass means "not much worse", not "no worse". With 20 cases, a change that costs
  5 points passes about as often as it goes to a person. Lower `max_drop` or add
  cases if that matters to you.
- Small suites send many changes to a person. That is the honest answer: 10 cases
  can't measure small changes.

[nist]: https://doi.org/10.6028/NIST.AI.800-3
[miller]: https://arxiv.org/abs/2411.00640

## Limits and resuming

Free API tiers are tight. Groq's free tier gave this project 100 requests a day
per model, so the runner treats calls as the scarce resource.

- Every finished run is saved to SQLite at once. A crash loses only the runs in
  progress.
- Runs are saved under the version's content, the case's content and the round
  number. Starting again finds them and carries on. The same lookup reuses the
  old version's runs in later comparisons.
- Two comparisons in the same folder take turns. Together they would run the old
  version twice and go over the provider's limits.
- Ctrl-C and SIGTERM stop the round, save what finished and exit as paused.
- Re-running a comparison gives the same answer. You can't get a lucky pass by
  pressing the button again.
- Saved runs expire after 7 days, because hosted models change. After 30 days they are
  deleted.
- A new version of the gate that checks answers differently scores the saved runs again.
  Old and new scores side by side would look like a change in the agent.
- The runner paces itself to the configured limits per minute and per day. If
  the wait is too long, it saves, prints when to continue and exits.

What a run costs is only known when it ends. So the first run goes alone, and later ones
count as an average run until they end. Each comparison finds this out again, since the last
one may have been about another agent. After a refusal, every worker waits. Then one goes
first again, and each run that gets through lets one more start. The waits grow from a
quarter of a second to a minute, and the comparison pauses if nothing gets through for
`max_wait_seconds`.

This came from a simulation of an agent that makes five requests per run, on a limit of ten
per minute. Four runs used to start together and use up the limit, and all four were refused
halfway, every time. Repeating the comparison didn't help: after nine minutes and 454
requests, no run had finished. Now the 16 runs take 8.3 minutes, where 7 is the least
possible.

## When a person decides

The report shows the likely range, the cases that changed with both versions'
runs side by side, changes in tool use, and changes in cost and time. If the runs
don't settle it, it names the cases in which runs of the same version disagree. Those
are the ones to improve for a clearer answer next time.

On GitHub the `weighbridge` status stays pending until someone comments:

```
/weighbridge approve 5927cdef52 The two failures are wording only
/weighbridge reject 5927cdef52 It skips the date check
```

- The id stands for one comparison, with exactly the runs in the report. A new push
  needs a new decision. Running the job again doesn't, unless the runs changed.
- A later decision about the same comparison replaces the earlier one.
- Commands in a code block or a quote don't count, and neither does an example that
  was copied without giving a reason. Two decisions in one comment don't count either.
- Only people with write access can decide. Authors can't decide on their own
  pull request unless the project allows it.
- Only a review can be approved. A block means the change needs fixing, or the
  limits need changing in the open.

## Trust

A pull request must not be able to change its own grading. Cases, rules, scorer
and limits come from the old version. The report says so if the pull request
edits them. Only the `agent` section, which says how to start the agent, and the
provider's limits come from the new version. To change the cases, merge that
first, or compare locally with `--grade-with candidate`. Nothing compares a change
that only edits the cases, so someone should read it. `CODEOWNERS` can ask for that.

There is one exception. If the old version's files have a mistake, the new ones are
used and the report says why. Otherwise the pull request that repairs them could never
be merged. A mistake in the new version's files always stops the comparison, so it
can't get onto `main` that way.

Every agent in a repository has its own status and its own comment. They used to
share one, so an agent that passed could hide another that was blocked. A pull request
that doesn't touch an agent only gets the status.

Agent output is untrusted text. In pull request comments it is put in code
blocks, shortened, and stripped of secrets that are in the environment. An agent
that encodes a secret first would get past that. In the job's log, its output can't
give commands to GitHub. Pull requests from forks don't get secrets, so they aren't
run.

The gate doesn't sandbox the agent. Tools with side effects should be pointed
at fakes, which is also the only way to check the end result.

## Code layout

| Module | Job |
|---|---|
| `config` | Read and check the YAML files |
| `versions`, `hashing` | Turn a git ref or folder into something runnable, and tell when it changed |
| `protocol` | The JSON exchanged with the agent |
| `runner`, `budget`, `process` | Run rounds, retry, pace, pause, time out |
| `store` | SQLite: runs, scores, comparisons, decisions |
| `checks`, `matching`, `scorers` | Score one run |
| `stats`, `decide` | The decision rule |
| `evidence`, `report`, `redact` | What a person sees, without secrets |
| `github` | Comment, status, approval |
| `cli` | The commands |

## Known gaps

- The new version's code runs on the same machine as the gate, so a teammate
  who wants to cheat could edit the saved runs. The token that sets the status
  is kept from agents, but the gate is a guard against mistakes, not attacks.
- A status belongs to a commit, not to a pull request. A comparison of the same
  commit with another branch would count for both, so the workflow should only run
  for the branch you protect.
- The verdict is about your cases. If they don't represent real use, a pass means
  little.
- Submodules are empty in the checkout of an old version, unless the `setup` command
  fetches them.
- A noisy LLM judge hides part of a drop. If it gets one run in ten wrong either way,
  a real drop of 10 points measures as 8. So check with code what code can check, and
  use a lower `max_drop` with a judge.
- The old version's saved runs can be up to a week old. If the provider changed the
  model since, that looks like a change in your agent. A lower `reuse_days` helps.
- Cost and time changes are shown but don't block.
