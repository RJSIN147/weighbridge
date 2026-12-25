import threading
from itertools import pairwise

import pytest

from weighbridge.budget import Pacer, Paused, TryLater
from weighbridge.config import BudgetConfig
from weighbridge.protocol import Usage
from weighbridge.store import Store


class Clock:
    def __init__(self):
        self.now = 1_000_000.0
        self.events = []

    def __call__(self):
        return self.now

    def after(self, seconds, action):
        self.events.append((self.now + seconds, action))

    def sleep(self, seconds):
        self.now += seconds
        due = [event for event in self.events if event[0] <= self.now]
        for event in due:
            self.events.remove(event)
            event[1]()


@pytest.fixture
def make(tmp_path):
    def build(max_wait=120, clock=None, **limits):
        clock = clock or Clock()
        store = Store(tmp_path / "test.db")
        budget = BudgetConfig(**limits)
        return Pacer(budget, store, max_wait=max_wait, clock=clock, sleep=clock.sleep), clock

    return build


def use(pacer, requests=1, tokens=0):
    pacer.finish(pacer.start(), Usage(requests=requests, input_tokens=tokens))


def test_no_limits_means_no_waiting(make):
    pacer, clock = make()
    for _ in range(100):
        use(pacer)
    assert clock.now == 1_000_000


def test_requests_per_minute(make):
    pacer, clock = make(requests_per_minute=10)
    for _ in range(25):
        use(pacer)
    assert 120 <= clock.now - 1_000_000 < 121


def test_tokens_per_minute_uses_what_runs_really_cost(make):
    pacer, clock = make(tokens_per_minute=1000)
    for _ in range(4):
        use(pacer, tokens=400)
    assert 60 <= clock.now - 1_000_000 < 61


def test_runs_in_progress_count(make):
    pacer, _ = make(max_wait=0, requests_per_minute=4)
    use(pacer)
    use(pacer)
    pacer.start()
    pacer.start()
    with pytest.raises(Paused):
        pacer.start()


def test_a_wait_asked_for_by_the_provider_applies_to_every_run(make):
    pacer, clock = make()
    pacer.refused(pacer.start(), TryLater("over limit", 6))
    use(pacer)
    assert clock.now == 1_000_006


def test_waits_grow_to_a_whole_minute_until_one_gets_through(make):
    """A provider may name the wait for one request when a run needs ten of them."""
    pacer, clock = make()
    seen = []

    def attempt():
        seen.append(clock.now)
        if len(seen) % 6:
            raise TryLater("over limit", 3)
        return "done", Usage()

    for _ in range(2):
        seen.clear()
        assert pacer.run(attempt) == "done"
        assert [b - a for a, b in pairwise(seen)] == [3, 3, 3.75, 15, 60]


def test_it_pauses_when_nothing_gets_through_for_too_long(make):
    pacer, clock = make(max_wait=120)

    def attempt():
        raise TryLater("over limit", 0)

    with pytest.raises(Paused, match="over limit") as paused:
        pacer.run(attempt)
    assert 60 < clock.now - 1_000_000 < 120
    assert paused.value.resume_at == clock.now + 60
    with pytest.raises(Paused, match="over limit"):
        pacer.start()


def test_what_a_refused_run_used_counts_too(make):
    pacer, clock = make(requests_per_minute=10)
    pacer.refused(pacer.start(), TryLater("over limit", 1, Usage(requests=10)))
    pacer.start()
    assert 60 <= clock.now - 1_000_000 < 61


def test_it_can_wait_for_most_of_a_day(make):
    pacer, clock = make(max_wait=80_000)

    def attempt():
        raise TryLater("over limit")

    with pytest.raises(Paused, match="over limit"):
        pacer.run(attempt)
    assert clock.now - 1_000_000 > 79_000


def test_runs_refused_together_count_as_one_refusal(make):
    pacer, clock = make()
    for run in [pacer.start() for _ in range(30)]:
        pacer.refused(run, TryLater("over limit"))
    pacer.start()
    assert clock.now - 1_000_000 < 1


def test_one_run_goes_first_to_show_what_a_run_costs(make):
    """Four runs of five requests each, started together, would all be refused."""
    pacer, clock = make(requests_per_minute=10)
    first = pacer.start()
    clock.after(30, lambda: pacer.finish(first, Usage(requests=5)))
    pacer.start()
    assert 30 <= clock.now - 1_000_000 < 31
    pacer.start()
    assert 90 <= clock.now - 1_000_000 < 91


def test_after_a_refusal_one_run_goes_first_and_then_ever_more(make):
    pacer, clock = make()
    pacer.refused(pacer.start(), TryLater("over limit", 1))
    started = []
    for _ in range(7):
        run = pacer.start()
        started.append(round(clock.now - 1_000_000))
        clock.after(10, lambda run=run: pacer.finish(run, Usage()))
    assert started == [1, 11, 11, 21, 21, 21, 21]


def test_a_run_that_reports_nothing_still_counts(make):
    pacer, clock = make(requests_per_minute=10)
    for _ in range(25):
        pacer.finish(pacer.start(), Usage())
    assert 120 <= clock.now - 1_000_000 < 121


def test_one_expensive_run_hardly_slows_down_the_rest(make):
    pacer, clock = make(tokens_per_minute=8000)
    for tokens in [500, 7000, *[500] * 30]:
        use(pacer, tokens=tokens)
    assert clock.now - 1_000_000 < 181  # 22,500 tokens can't take less than 2 minutes


def test_the_daily_limit_says_when_to_come_back(make):
    pacer, clock = make(requests_per_day=3)
    for _ in range(3):
        use(pacer)
    with pytest.raises(Paused) as paused:
        pacer.start()
    assert paused.value.resume_at == pytest.approx(clock.now + 86400, abs=1)
    assert "3 requests per day" in paused.value.reason


def test_usage_is_remembered_across_restarts(make):
    pacer, clock = make(requests_per_day=3)
    for _ in range(3):
        use(pacer)
    again, _ = make(requests_per_day=3, clock=clock)
    with pytest.raises(Paused):
        again.start()


def test_a_run_bigger_than_the_limit_still_runs_alone(make):
    pacer, _ = make(tokens_per_minute=100)
    use(pacer, tokens=500)
    use(pacer, tokens=500)


def test_stopping_wakes_waiting_threads(tmp_path):
    store = Store(tmp_path / "test.db")
    pacer = Pacer(BudgetConfig(requests_per_minute=1), store, max_wait=120)
    pacer.start()
    seen = []

    def wait():
        try:
            pacer.start()
        except Paused as paused:
            seen.append(paused.reason)

    thread = threading.Thread(target=wait)
    thread.start()
    pacer.stop()
    thread.join(timeout=5)
    assert seen == ["stopped"]
