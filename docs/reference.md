# Every setting

Only `version`, `agent.command` and `cases` are required. `weighbridge check` tells you about
mistakes without running anything.

Both files are read the way JSON is: dates, times such as 12:30, codes such as 02134, and words such
as yes and no stay text. A name with nothing after it is a mistake.

Commands don't run in a shell. If yours needs `&&`, `~` or `$HOME`, put it in `sh -c '...'`.

## weighbridge.yaml

```yaml
version: 1

agent:
  command: python3 agent.py    # started in the version's own folder
  setup: uv sync               # run once per version before anything else
  paths: [agent.py, prompts]   # the agent's files; edits elsewhere don't start a comparison
                               # (default: every file in this folder that git doesn't ignore)
  env: [AGENT_TEMPERATURE]     # variables it reads; saved runs don't count for another value
  timeout_seconds: 120         # a run that takes longer counts as failed

cases: cases.yaml              # or a list, or a pattern such as cases/*.yaml

rules:                         # apply to every case
  - at_most: {issue_refund: 1}

limits:
  max_drop: 0.10               # the biggest drop in the average score you can accept
  confidence: 0.95             # how sure to be before passing or blocking
  min_rounds: 2
  max_rounds: 8                # after this many, a person decides
  reuse_days: 7                # how long saved runs stay good

budget:                        # your provider's limits; leave out what it doesn't limit
  requests_per_minute: 10
  requests_per_day: 100
  tokens_per_minute: 8000
  tokens_per_day: 200000

runner:
  concurrency: 4               # how many runs at the same time
  max_wait_seconds: 120        # pause rather than wait longer than this

github:
  allow_author_decision: false # true if you work alone, so you can decide on your own changes
```

Each version is started the way its own `agent` section says. `budget` and `runner` are read from the
new version. Everything else comes from the old one, so that a change can't loosen its own grading. To
use the new version's cases and limits anyway, add `--grade-with candidate`.

Both versions get the same environment variables. So keep what you want to compare, such as the
model's name, in a file and not in a variable. API keys can be in a `.env` file: the nearest one is
loaded, from this folder up to the top of the repository, without replacing variables that are set. A
`.env` that is in git isn't loaded, because each version has its own. Your agent has to read that.

What `setup` adds to your working copy counts as part of the agent, unless git ignores it. So commit
lock files, and let git ignore build folders.

The gate learns what a run costs from the `usage` in your agent's answers. Without that, each run
counts as one request. Without a `budget`, runs only slow down after the provider has refused some,
which can take two to four times as long.

## cases.yaml

```yaml
- id: refund-too-late
  input: I want a refund for the headphones I got in January.   # text, or any YAML value
  note: Bought 45 days ago. The limit is 30.                    # for people only
  fixture: shop                # a folder copied to the run's working folder, `workdir`
  expect:
    output:
      contains: ["30", sorry]  # all of these, in upper or lower case
      not_contains: guarantee
      matches: "refund(s|ed)?" # a regular expression, found anywhere in the output
    state: {refunds: []}       # what the agent reported as `state`
    files:                     # what it left in `workdir`
      reply.txt: {contains: sorry}               # takes the same checks as text output
      refund.json: {exists: false}
      log.txt: {}                                # only has to be there
  rules:                       # apply to this case only
    - never: issue_refund
      unless_before: check_date

- id: order-status
  input: {question: "Where is my order?", order: A1}
  expect:
    output:
      fields: {status: shipped, days: {$lte: 5}}   # if the output is an object
```

`output` and files also take `equals`. A run passes if every check does. If there is a scorer, a run
that passes gets the scorer's score.

## Rules

| Rule | Passes if |
|---|---|
| `must_call: get_order` | It was called. Add `times: 1` for exactly once |
| `never: issue_refund` | It wasn't called |
| `never: issue_refund`<br>`unless_before: check_date` | Every call came after a call to `check_date` |
| `at_most: {issue_refund: 1, escalate: 1}` | Neither was called more often than that |
| `order: [get_order, issue_refund]` | These happened in this order. Other calls in between are fine |
| `only: [get_order, reply]` | Nothing else was called |

`must_call` and `never` can be about certain arguments only: `with: {amount: {$gt: 200}}`.

`never` rules are critical: if the new version breaks one clearly more often than the old one, the
change is blocked whatever the scores say. Set `critical: true` or `critical: false` on any rule to
change that.

## Comparing values

This is how `state`, `fields`, `with` and an output's `equals` compare. A file's `equals` is its exact
text.

- An object matches if the keys you list match. Extra keys are fine. Only `{}` means an empty one.
- A list has to match in full and in order.
- `5` and `5.0` are equal. `5` and `"5"` aren't.
- For a condition, a missing key is null. So `{$not: closed}` accepts it, and `{$lt: 5}` doesn't. To
  expect null as the whole output or state, write `{$in: [null]}`.

| Condition | Matches |
|---|---|
| `{$lt: 5}`, `{$lte: 5}`, `{$gt: 5}`, `{$gte: 5}` | Smaller or larger numbers, also if the agent sent them as text. Two texts compare by alphabet, which works for dates such as 2026-01-31 |
| `{$in: [open, new]}` | Any of these |
| `{$not: closed}` | Anything else |
| `{$contains: {id: A1}}` | A list with an item that matches, or text that contains this |
| `{$matches: "^A[0-9]+$"}` | Text that a regular expression finds something in |

Several can go together: `{$gte: 10, $lt: 20}`.

## Scorers

For what code can't check. A command of your own gets one JSON object on stdin, and prints
`{"score": 0.8, "reason": "..."}` on its last line. It gets `case` (everything in the case file),
`result` (the agent's `output`, `actions` and `state`) and `files` (the text of each file that the
case mentions, or null):

```yaml
scorer:
  type: command
  command: python score.py
  paths: [rubric.md]           # other files it reads; editing one scores the runs again
  timeout_seconds: 60
```

[DeepEval](https://github.com/confident-ai/deepeval) works with any judge that has an
OpenAI-compatible API. It needs an extra when you install Weighbridge:

```sh
uv tool install "weighbridge[deepeval] @ git+https://github.com/RJSIN147/weighbridge"
```

```yaml
scorer:
  type: deepeval
  model: qwen/qwen3.8-27b
  base_url: https://api.groq.com/openai/v1
  api_key_env: GROQ_API_KEY
  metrics:
    - name: Polite
      steps: [Check that the reply is polite, even when it refuses.]
  pass_at: 0.7                 # count a run as passed or failed (default: use the score itself)
  options: {max_completion_tokens: 2000}   # sent to the judge as they are
```

A judge that is often wrong hides part of a drop, so check with code what code can check.

## Commands

| Command | What it does |
|---|---|
| `init` | Writes starter files |
| `check` | Checks the files, and says how many runs a comparison can take |
| `try` | Runs your agent once on every case and shows what fails |
| `compare` | Compares your working copy with `main` |
| `compare --baseline HEAD~1` | Compares with another version: a commit, a branch or a folder. `./main` is a folder even if there is a branch called `main` |
| `compare --grade-with candidate` | Uses the new version's cases, rules, scorer and limits |
| `compare --force` | Runs even if the agent didn't change, to see how much it varies |
| `compare --json report.json` | Also writes the report as JSON |
| `history`, `show` | Past comparisons |
| `approve <id> --reason "..."`, `reject` | Your decision, when a comparison needs one |

Exit codes: 0 pass, 1 block, 2 a problem to fix, 3 needs a person, 75 paused.

Comparisons in the same folder take turns. If you edit the agent while it runs, the comparison stops
and asks you to start again.
