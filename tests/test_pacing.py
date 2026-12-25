"""Workers that share a rate limit, simulated in time that only passes while all of them wait."""

import threading

import pytest

from weighbridge.budget import Pacer, TryLater
from weighbridge.config import BudgetConfig
from weighbridge.protocol import Usage
from weighbridge.store import Store


class Time:
    def __init__(self, workers):
        self.now, self.workers = 0.0, workers
        self.asleep = {}
        self.changed = threading.Condition()

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        me = threading.get_ident()
        with self.changed:
            wake = self.asleep[me] = self.now + seconds
            self.move_on()
            self.changed.wait_for(lambda: self.now >= wake, timeout=10)
            del self.asleep[me]

    def leave(self):
        with self.changed:
            self.workers -= 1
            self.move_on()

    def move_on(self):
        if self.asleep and len(self.asleep) == self.workers:
            self.now = max(self.now, min(self.asleep.values()))
            self.changed.notify_all()


class Provider:
    """Allows some requests per minute, which come back one by one."""

    def __init__(self, clock, limit):
        self.clock, self.limit = clock, limit
        self.left, self.at = float(limit), clock.now
        self.lock = threading.Lock()
        self.refused = 0

    def ask(self):
        with self.lock:
            now = self.clock()
            self.left = min(self.limit, self.left + (now - self.at) * self.limit / 60)
            self.at = now
            if self.left < 0.999:
                self.refused += 1
                raise TryLater("over limit", (1 - self.left) * 60 / self.limit)
            self.left -= 1
        self.clock.sleep(1)


def minutes_for(store, *, runs, requests, limit, workers, budget, start=0.0):
    clock = Time(workers)
    clock.now = start
    provider = Provider(clock, limit)
    settings = BudgetConfig(requests_per_minute=limit) if budget else BudgetConfig()
    pacer = Pacer(settings, store, max_wait=120, clock=clock, sleep=clock.sleep)
    todo = list(range(runs))

    def run():
        for _ in range(requests):
            provider.ask()
        return None, Usage(requests=requests)

    def work():
        try:
            while todo:
                todo.pop()
                pacer.run(run)
        finally:
            clock.leave()

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    return (clock.now - start) / 60, provider.refused


@pytest.mark.parametrize(
    ("requests", "limit", "workers"), [(1, 10, 8), (2, 10, 4), (5, 10, 16), (8, 30, 4), (10, 10, 4)]
)
def test_agents_that_need_several_requests_get_through(tmp_path, requests, limit, workers):
    """They used to refuse each other for ever: each run used up what another one needed."""
    scenario = {"runs": 24, "requests": requests, "limit": limit, "workers": workers}
    shortest = (24 * requests - limit) / limit
    took, refused = minutes_for(Store(tmp_path / "a.db"), budget=True, **scenario)
    assert refused == 0
    assert took < 1.8 * shortest
    took, _ = minutes_for(Store(tmp_path / "b.db"), budget=False, **scenario)
    assert took < 4.5 * shortest


def test_refusals_of_an_earlier_session_do_not_mislead_the_next_one(tmp_path):
    """They were saved as runs of one request each, which made a run look cheap."""
    store = Store(tmp_path / "a.db")
    scenario = {"runs": 24, "requests": 5, "limit": 10, "workers": 4}
    minutes_for(store, budget=False, **scenario)
    took, refused = minutes_for(store, budget=True, start=5 * 3600, **scenario)
    assert (refused, took < 1.8 * 11) == (0, True)
