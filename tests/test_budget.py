import threading

import pytest

from weighbridge.budget import Pacer, Paused
from weighbridge.config import BudgetConfig
from weighbridge.protocol import Usage
from weighbridge.store import Store


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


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
    pacer, _ = make(max_wait=0, requests_per_minute=2)
    pacer.start()
    pacer.start()
    with pytest.raises(Paused):
        pacer.start()


def test_a_hold_applies_to_every_run(make):
    pacer, clock = make()
    pacer.hold(6)
    use(pacer)
    assert clock.now == 1_000_006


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
