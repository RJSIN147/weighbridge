"""Stay inside a provider's limits per minute and per day."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from .config import BudgetConfig
from .protocol import Usage
from .store import Store

MINUTE = 60.0
DAY = 86400.0

T = TypeVar("T")


class Paused(Exception):
    """Waiting any longer isn't sensible. Finished runs are saved."""

    def __init__(self, reason: str, resume_at: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.resume_at = resume_at


class Outage(Paused):
    """The provider or the network doesn't work, so a run that fails now says nothing."""


class TryLater(Exception):
    """A provider, not the agent, was at fault, so the same thing is worth another try."""

    def __init__(self, reason: str, after: float | None = None, used: Usage | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.after = after
        self.used = used or Usage()


@dataclass(eq=False)
class _Reservation:
    at: float
    requests: int
    tokens: int


class Pacer:
    """Holds each run back until it fits, counting runs that are still going.

    What a run costs is known when it ends. Until then it counts as an average one.

    Only one run goes at first, when nothing shows yet what one costs, and again after a
    refusal. Each one that gets through makes room for one more. Otherwise, runs that need
    several requests each could keep using up the limit together, and none would ever end.
    """

    def __init__(
        self,
        budget: BudgetConfig,
        store: Store | None = None,
        *,
        max_wait: float,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], object] | None = None,
    ) -> None:
        self._budget = budget
        self._store = store
        self._max_wait = max_wait
        self._clock = clock
        self._stopped = threading.Event()
        self._why_stopped = Paused("stopped")
        self._sleep = sleep or self._stopped.wait
        self._lock = threading.Lock()
        self._active: list[_Reservation] = []
        self._costs = deque(((r, t) for _, r, t in self._used_since(clock() - DAY)), maxlen=50)
        self._at_once: float = 1 if budget.is_set and not self._costs else math.inf
        self._refusals = 0
        self._refused_since = 0.0
        self._held_until = 0.0

    def run(self, attempt: Callable[[], tuple[T, Usage]]) -> T:
        """Call `attempt` once there is room for it, and again if it raises TryLater."""
        while True:
            reservation = self.start()
            try:
                result, used = attempt()
            except TryLater as refusal:
                self.refused(reservation, refusal)
                continue
            except BaseException:
                self.finish(reservation, Usage())
                raise
            self.finish(reservation, used)
            return result

    def stop(self, why: Paused | None = None) -> None:
        """Start nothing new, and wake every waiting thread."""
        self._why_stopped = why or self._why_stopped
        self._stopped.set()

    def start(self) -> _Reservation:
        while True:
            if self._stopped.is_set():
                raise self._why_stopped
            with self._lock:
                now = self._clock()
                if len(self._active) >= self._at_once:
                    wait = 0.2
                else:
                    wait, limit = self._wait_needed(now)
                    if wait <= 0:
                        reservation = _Reservation(now, *self._average())
                        self._active.append(reservation)
                        return reservation
                    # Waits aren't added up: standing in line behind other runs is progress.
                    if wait > self._max_wait:
                        raise Paused(f"{limit} allows no more runs yet", now + wait)
            self._sleep(wait)

    def finish(self, reservation: _Reservation, used: Usage) -> None:
        with self._lock:
            self._active.remove(reservation)
            # An agent that was cut off, or that doesn't report its usage, still used some.
            cost = used.requests or reservation.requests, used.tokens or reservation.tokens
            self._costs.append(cost)
            self._save(cost)
            self._at_once += 1
            self._refusals = 0

    def refused(self, reservation: _Reservation, refusal: TryLater) -> None:
        """Hold every run back for a while. Pause if nothing got through for too long."""
        with self._lock:
            self._active.remove(reservation)
            self._save((max(refusal.used.requests, 1), refusal.used.tokens))
            self._at_once = 1
            now = self._clock()
            if self._refusals == 0:
                self._refused_since = now
            # Runs that were already going at the last refusal say nothing new.
            if self._refusals == 0 or reservation.at >= self._held_until:
                self._refusals += 1
            # Each wait is four times as long as the one before, up to a whole minute. By
            # then, there is room again under any limit per minute.
            wait = max(refusal.after or 0, min(MINUTE * 4.0 ** (self._refusals - 5), MINUTE))
            self._held_until = max(self._held_until, now + wait)
            if self._held_until - self._refused_since > self._max_wait:
                self.stop(Outage(refusal.reason, self._held_until))
                raise self._why_stopped

    def _save(self, cost: tuple[int, int]) -> None:
        if self._store:
            self._store.add_usage(self._clock(), *cost)

    def _used_since(self, at: float) -> list[tuple[float, int, int]]:
        return self._store.usage_since(at) if self._store else []

    def _average(self) -> tuple[int, int]:
        count = len(self._costs) or 1
        requests, tokens = (math.ceil(sum(c[i] for c in self._costs) / count) for i in (0, 1))
        return max(requests, 1), tokens

    def _wait_needed(self, now: float) -> tuple[float, str]:
        budget = self._budget
        requests, tokens = self._average()
        longest, reason = max(self._held_until - now, 0.0), "the provider"
        for window, name, max_requests, max_tokens in (
            (MINUTE, "minute", budget.requests_per_minute, budget.tokens_per_minute),
            (DAY, "day", budget.requests_per_day, budget.tokens_per_day),
        ):
            if max_requests is None and max_tokens is None:
                continue
            used = self._used_since(now - window)
            used += [(r.at, r.requests, r.tokens) for r in self._active]
            for unit, limit, needed, amounts in (
                ("requests", max_requests, requests, [(a, r) for a, r, _ in used]),
                ("tokens", max_tokens, tokens, [(a, t) for a, _, t in used]),
            ):
                if limit is None:
                    continue
                wait = _until_free(amounts, limit, needed, now, window)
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
