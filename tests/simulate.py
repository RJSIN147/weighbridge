"""Play the decision rule against simulated agents whose real quality is known.

Run this file to print the error rates in docs/design.md:

    uv run python tests/simulate.py
"""

import random
from concurrent.futures import ProcessPoolExecutor
from itertools import product

from weighbridge.decide import BrokenRule, CaseScores, Limits, Verdict, decide, settle, suspects


def play(rng, old_rates, new_rates, limits, critical=""):
    """One comparison, the way the runner does it. Returns the verdict and the runs it took.

    `critical` makes every failed run also break a critical rule: "one" for all cases, or
    one for "each" case.
    """
    old, new = [[] for _ in old_rates], [[] for _ in old_rates]

    def run(cases):
        for i in cases:
            old[i].append(float(rng.random() < old_rates[i]))
            new[i].append(float(rng.random() < new_rates[i]))
        scores = {i: CaseScores(old[i], new[i]) for i in range(len(old))}
        everywhere = range(len(old))
        rules = []
        for about in {"": [], "one": [everywhere], "each": [[i] for i in everywhere]}[critical]:
            failures = [{i: side[i].count(0) for i in about} for side in (old, new)]
            if any(failures[0].values()) or any(failures[1].values()):
                runs = sum(len(old[i]) for i in about)
                rules.append(BrokenRule("never", *failures, runs, runs))
        return scores, limits, rules

    decision, rounds = None, 0
    while decision is None or decision.verdict == Verdict.CONTINUE:
        seen, rounds = run(range(len(old))), rounds + 1
        decision = decide(*seen)
    while decision.verdict != Verdict.BLOCK and rounds < limits.max_rounds and suspects(*seen):
        seen, rounds = run(suspects(*seen)), rounds + 1
    return settle(decision, *seen).verdict, 2 * sum(map(len, old))


def steady(rng, count):
    """Like the example agent on Groq: most cases always go the same way, and a few vary."""
    kinds = [1.0] * 15 + [0.0] + [None] * 4
    return [rng.uniform(0.3, 0.95) if (r := rng.choice(kinds)) is None else r for _ in range(count)]


def erratic(rng, count):
    """Every case has its own chance of passing, 85% on average."""
    return [rng.betavariate(3, 0.53) for _ in range(count)]


def flawless(rng, count):
    """Every case always passes. The hardest agent to judge, since its runs show no noise."""
    return [1.0] * count


def unchanged(rng, rates):
    return rates, rates


def worse_by(drop):
    """Every case gets worse, for an average drop of exactly `drop`."""
    return lambda rng, rates: (rates, [r * (1 - drop * len(rates) / sum(rates)) for r in rates])


def breaks(broken):
    """Some cases that always passed never do now. The rest don't change."""
    return lambda rng, rates: (
        [1.0] * broken + rates[broken:],
        [0.0] * broken + rates[broken:],
    )


def flips(share):
    """Some cases that always passed never do now, and as many go the other way."""

    def change(rng, rates):
        old, new = list(rates), list(rates)
        for i in range(len(rates)):
            if rng.random() < share:
                old[i], new[i] = rng.choice([(1.0, 0.0), (0.0, 1.0)])
        return old, new

    return change


def outcomes(agent, count, change, trials=600, critical="", seed=1, limits=Limits()):  # noqa: B008
    """How often each verdict comes up, and the average number of runs under "runs"."""
    rng = random.Random(seed)
    tally = {**dict.fromkeys(Verdict, 0), "runs": 0}
    for _ in range(trials):
        verdict, runs = play(rng, *change(rng, agent(rng, count)), limits, critical)
        tally[verdict] += 1
        tally["runs"] += runs
    return {key: total / trials for key, total in tally.items()}


CHANGES = {
    "None": unchanged,
    "1 case in 10 flips, either way": flips(0.10),
    "5 points worse": worse_by(0.05),
    "10 points worse": worse_by(0.10),
    "20 points worse": worse_by(0.20),
    "1 case broken": breaks(1),
    "3 cases broken": breaks(3),
}


def _cell(job):
    agent, change, count = job
    return outcomes(agent, count, CHANGES[change], trials=2000)


if __name__ == "__main__":
    counts = (10, 20, 50)
    with ProcessPoolExecutor() as pool:
        for agent in (steady, erratic, flawless):
            print(f"\n{agent.__name__}: {agent.__doc__}\n")
            print("| Change |" + "".join(f" {n} cases |" for n in counts))
            print("|---|" + "---|" * len(counts))
            cells = iter(pool.map(_cell, product([agent], CHANGES, counts)))
            for change in CHANGES:
                row = [next(cells) for _ in counts]
                text = [
                    f"{r[Verdict.PASS]:.0%} / {r[Verdict.BLOCK]:.0%} / {r[Verdict.REVIEW]:.0%}"
                    f" ({r['runs']:.0f} runs)"
                    for r in row
                ]
                print(f"| {change} | {' | '.join(text)} |")
