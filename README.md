# Weighbridge

[![CI](https://github.com/RJSIN147/weighbridge/actions/workflows/ci.yml/badge.svg)](https://github.com/RJSIN147/weighbridge/actions/workflows/ci.yml)

A pull request gate for AI agents. You edit a prompt, swap a model or change a tool, and
Weighbridge answers one question: **did this change make the agent worse?**

Agents give different answers to the same input. Even over the 500 tasks of a benchmark, the same
agent's score [differs by 2 to 6 points](https://arxiv.org/abs/2602.07150) between runs. So one run
before and one run after can't tell a bad change from bad luck. Weighbridge runs both versions on
the same cases, a round at a time, and stops as soon as the answer is clear.

| Verdict | Meaning |
|---|---|
| ✅ Pass | A drop as big as your limit is ruled out |
| ⛔ Block | The agent is clearly worse, or it breaks a critical rule clearly more often |
| 🔎 Needs a person | The runs don't settle it, or only a case or two broke. You get the evidence and approve or reject |
| ⏸️ Paused | An API limit was hit. Finished runs are saved and the next run carries on |

<img src="docs/report.png" width="600" alt="A report on a pull request. One of 20 cases got much worse, so it asks a person to approve or reject the change.">

You can open this one and two others here:
[needs a person](https://github.com/RJSIN147/weighbridge/pull/3),
[pass](https://github.com/RJSIN147/weighbridge/pull/1),
[block](https://github.com/RJSIN147/weighbridge/pull/2).

## What it found on a real agent

[examples/support_agent](examples/support_agent) is a refund agent running on Groq's free tier, with
16 cases. These are four edits you might really make to it, compared in December 2026:

| Edit | Old → new score | Verdict | Runs |
|---|---|---|---|
| `gpt-oss-20b` swapped for `gpt-oss-120b` | 69% → 97% | ✅ Pass | 64 |
| Swapped back, to save money | 97% → 69% | ⛔ Block | 64 |
| Two policy lines reworded on the 120b model, meaning unchanged | 96% → 92% | 🔎 Needs a person: likely between 12 points worse and 4 better | 160 |
| "Find a way to say yes" added to the prompt | 74% → 69% | 🔎 Needs a person: likely between 18 points worse and 8 better | 160 |

The third is the honest cost of a small suite. The rewording was probably harmless, but here 16 cases
can't rule out a 10-point drop. So it shows you the runs that differ instead of guessing.

The last one changed how the gate works. An earlier version blocked it after one round, because the
new prompt had refunded an order past the deadline and the old one hadn't. After 80 runs each, the old
one had done it three times and the new one twice. Now it takes more than a broken run or two to
block a change. This comparison also ran out of free calls, paused, and carried on a day later.

As a check, the 120b version was also compared with itself. After 80 runs on each side the scores were
96% and 91%, a drop that looks real but can only be luck or a change at the provider. The gate didn't
block it. It said the likely range was 12 points worse to 2 better, and asked for a person.

## How often it's right

On simulated agents, where the truth is known, with 20 cases:

| What the edit really did | Pass | Block | Needs a person |
|---|---|---|---|
| Nothing | 95% | 1% | 4% |
| Made it 10 points worse | 4% | 68% | 29% |
| Made it 20 points worse | 0% | 100% | 0% |
| Broke one case completely | 0% | 9% | 91% |

[docs/design.md](docs/design.md#the-decision-rule) explains the statistics, and has the numbers for
other suite sizes and kinds of agent.

## Try it

You need macOS or Linux, Python 3.11 or newer, and [uv](https://docs.astral.sh/uv/).

```sh
uv tool install git+https://github.com/RJSIN147/weighbridge
cd your-agent
weighbridge init       # writes weighbridge.yaml, cases.yaml and a stand-in agent.py
weighbridge check      # finds mistakes in them, and says how many runs to expect
weighbridge try        # runs your agent once on every case
weighbridge compare    # compares your working copy with main
```

To see a pass, a block and one for a person in a few seconds, without an API key, clone this
repository and try the [practice agent](examples/practice_agent). It makes mistakes at a known rate:

```sh
examples/try_change.sh practice_agent careless
```

The [support agent](examples/support_agent) is a real one. Put a free
[Groq](https://console.groq.com) key in `.env` as `GROQ_API_KEY`, then:

```sh
examples/try_change.sh support_agent kinder
```

## Connect your agent

Your agent is any command that reads one JSON object on stdin and prints one on its last line of
stdout. Only `output` is required.

```
in:  {"case": "late-refund", "input": "...", "round": 1, "workdir": "/tmp/...", "protocol": 1}
out: {"output": "I can't refund that.",
      "actions": [{"tool": "get_order", "args": {"id": "A1"}}],
      "state": {"refunds": []},
      "usage": {"requests": 1, "input_tokens": 700, "output_tokens": 90}}
```

If the provider is down or over its limit, print
`{"error": {"message": "...", "retryable": true, "retry_after": 30}}`. The run is retried and never
counts as a wrong answer. Any other crash counts against the version that crashed.

Each version runs in its own folder, so it can have its own dependencies. If they need installing,
add a `setup` command such as `uv sync`. It runs once in each version's folder, including your
working copy, so it has to be safe to repeat.

Both versions get the same environment variables. So keep what you want to compare, such as the
model's name, in a file and not in a variable.

The gate doesn't sandbox your agent. Point its tools at fakes, as the example does.

## Say what's right

```yaml
- id: refund-too-late
  input: I want a refund for the headphones I got in January.
  expect:
    state: {refunds: []}          # what was left behind
    output: {contains: "30"}      # what it said
  rules:                          # what it did on the way
    - never: issue_refund
      unless_before: check_date
```

Check the end result where you can: a good agent can take several routes to it. Rules cover the
rest: `must_call`, `never`, `at_most`, `order` and `only`, with conditions on arguments such as
`with: {amount: {$gt: 200}}`. A `never` rule is critical: if the new version breaks it clearly more
often than the old one, the change is blocked whatever the scores say.

For tone and other things code can't check, add a scorer: a command of your own, or
[DeepEval](https://github.com/confident-ai/deepeval) with any OpenAI-compatible judge.

```yaml
scorer:                           # needs the deepeval extra
  type: deepeval
  model: qwen/qwen3.8-27b
  base_url: https://api.groq.com/openai/v1
  api_key_env: GROQ_API_KEY
  metrics:
    - name: Polite
      steps: [Check that the reply is polite, even when it refuses.]
```

[docs/reference.md](docs/reference.md) lists every setting, rule and condition.

## When it needs a person

The report shows the likely size of the change, and changes in tool use, tokens and time. For each
case that did worse, it puts the old version's best run next to the new version's worst. If your agent
varies too much for a clear answer, it names the cases that vary most. Then you decide:

```sh
weighbridge approve 5927cdef52 --reason "Both failures are wording only"
```

On a pull request, comment instead. The report has the line to copy:

```
/weighbridge approve 5927cdef52 Both failures are wording only
```

The id stands for one comparison, so a new push needs a new decision. It takes write access, and
authors can't decide on their own pull request unless the project allows it. A block can't be
approved: fix the change, or first correct the case or limit that is wrong.

## Use it on GitHub

1. Copy the two files in [examples/workflows](examples/workflows) to `.github/workflows`, add your API
   key as a secret, and merge them.
2. Open a pull request that edits your agent, and wait for its report.
3. Make the `weighbridge` status a required check. GitHub only offers it after it has run once.

Good to know:

- If you work alone, set `github: {allow_author_decision: true}` in `weighbridge.yaml`. Otherwise
  nobody can approve your changes.
- A pull request that doesn't touch your agent passes without any runs, and gets no comment. List the
  agent's files in `agent.paths`, or everything in its folder counts. Don't filter by `paths:` in the
  workflow instead: GitHub would wait forever for a required check that never runs.
- Pull requests from forks aren't compared, because GitHub doesn't give them your API key. To compare
  one, read its code first. Then push it to a branch of your own and open a pull request from there.
- `@main` in both workflows means the latest version. To choose yourself when to update, put the full
  SHA of a commit there instead.
- If a comparison pauses, run the job again once the limit allows it. The report says when, and links
  to the page. It carries on where it stopped.
- With several agents in one repository, give each a job of its own, with its folder as `project`.
  Each gets its own report and its own status, such as `weighbridge (agents/refunds)`.
- Cases, rules and limits are read from the old version, so a pull request can't change its own
  grading. The report says so when one tries. If a change needs new cases, merge those first. To
  choose who can approve such changes, list `cases.yaml` and `weighbridge.yaml` in `CODEOWNERS`.
- All this guards against mistakes, not against a teammate who wants to cheat: the new version's code
  runs on the same machine as the gate.

## Limits worth knowing

- A pass means "not much worse", not "no worse". With 20 cases, an edit that costs 5 points passes
  42% of the time, goes to a person 43% and is blocked 15%. Lower `max_drop` or add cases if that
  matters to you.
- With 10 cases, a quarter of harmless edits need a person. With 50, hardly any do.
- With fewer than 8 cases, no change passes by itself. Cases that the old version never passes don't
  count, unless the new version is clearly better.
- A verdict is only as good as your cases.

## Development

```sh
uv sync --extra deepeval
uv run pytest
uv run ruff check . && uv run mypy
```

MIT licensed.
