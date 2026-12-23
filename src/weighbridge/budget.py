"""Stay inside a provider's limits per minute and per day."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .config import BudgetConfig
from .protocol import Usage
from .store import Store

MINUTE = 60.0
DAY = 86400.0


class Paused(Exception):
    """Waiting any longer isn't sensible. Finished runs are saved."""

    def __init__(self, reason: str, resume_at: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.resume_at = resume_at


@dataclass(eq=False)
class _Reservation:
    at: float
    requests: int
    tokens: int


class Pacer:
    """Holds each run back until it fits, counting runs that are still going.

    A run's cost is unknown until it ends, so the largest recent run is used as
    the guess and replaced by the real numbers afterwards.
    """

    def __init__(
        self,
        budget: BudgetConfig,
        store: Store,
        *,
        max_wait: float,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], object] | None = None,
    ) -> None:
        self._budget = budget
        self._store = store
        self._max_wait = max_wait
        self._clock = clock
        self._stop = threading.Event()
        self._sleep = sleep or self._stop.wait
        self._lock = threading.Lock()
        self._active: list[_Reservation] = []
        self._held_until = 0.0
        recent = store.usage_since(clock() - DAY)
        self._guess_requests = max([r for _, r, _ in recent[-50:]], default=1) or 1
        self._guess_tokens = max([t for _, _, t in recent[-50:]], default=0)

    def stop(self) -> None:
        """Wake every waiting thread."""
        self._stop.set()

    def wait(self, seconds: float) -> None:
        """Sleep, unless told to stop."""
        self._sleep(seconds)
        if self._stop.is_set():
            raise Paused("stopped")

    def hold(self, seconds: float) -> None:
        """Start nothing new for a while, because the provider said to wait."""
        with self._lock:
            self._held_until = max(self._held_until, self._clock() + seconds)

    def start(self) -> _Reservation:
        waited = 0.0
        while True:
            if self._stop.is_set():
                raise Paused("stopped")
            with self._lock:
                now = self._clock()
                wait, limit = self._wait_needed(now)
                if wait <= 0:
                    reservation = _Reservation(now, self._guess_requests, self._guess_tokens)
                    self._active.append(reservation)
                    return reservation
            if waited + wait > self._max_wait:
                raise Paused(f"{limit} allows no more runs yet", now + wait)
            self._sleep(wait)
            waited += wait

    def finish(self, reservation: _Reservation, usage: Usage) -> None:
        with self._lock:
            self._active.remove(reservation)
            if usage.requests or usage.tokens:
                self._store.add_usage(self._clock(), usage.requests, usage.tokens)
                self._guess_requests = max(self._guess_requests, usage.requests)
                self._guess_tokens = max(self._guess_tokens, usage.tokens)

    def _wait_needed(self, now: float) -> tuple[float, str]:
        budget = self._budget
        longest, reason = max(self._held_until - now, 0.0), "the provider"
        for window, name, max_requests, max_tokens in (
            (MINUTE, "minute", budget.requests_per_minute, budget.tokens_per_minute),
            (DAY, "day", budget.requests_per_day, budget.tokens_per_day),
        ):
            if max_requests is None and max_tokens is None:
                continue
            used = self._store.usage_since(now - window)
            used += [(r.at, r.requests, r.tokens) for r in self._active]
            for unit, limit, guess, amounts in (
                ("requests", max_requests, self._guess_requests, [(a, r) for a, r, _ in used]),
                ("tokens", max_tokens, self._guess_tokens, [(a, t) for a, _, t in used]),
            ):
                if limit is None:
                    continue
                wait = _until_free(amounts, limit, guess, now, window)
                if wait > longest:
                    longest, reason = wait, f"the limit of {limit:,} {unit} per {name}"
        return longest, reason


def _until_free(
    used: list[tuple[float, int]], limit: int, needed: int, now: float, window: float
) -> float:
    """Seconds until enough old usage leaves the window."""
    # A single run larger than the limit can only wait for an empty window.
    room = limit - min(needed, limit)
    total = sum(amount for _, amount in used)
    if total <= room:
        return 0.0
    for at, amount in sorted(used):
        total -= amount
        if total <= room:
            return max(at + window - now, 0.0) + 0.05
    return math.inf
