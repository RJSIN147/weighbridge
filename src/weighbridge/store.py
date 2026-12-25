"""Everything that must survive a crash, kept in one SQLite file."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .checks import Check
from .protocol import AgentResult

RunStatus = Literal["ok", "crash", "timeout"]

# Raise this when the same run would now be judged differently, for example after a change in
# checks.py, matching.py or protocol.py. What was judged before is then judged again.
JUDGING = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    version TEXT NOT NULL,
    case_hash TEXT NOT NULL,
    slot TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT NOT NULL,
    files TEXT NOT NULL,
    problem TEXT NOT NULL,
    seconds REAL NOT NULL,
    created REAL NOT NULL,
    UNIQUE (version, case_hash, slot)
);
CREATE TABLE IF NOT EXISTS scores (
    run_id INTEGER NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    scoring TEXT NOT NULL,
    score REAL NOT NULL,
    checks TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (run_id, scoring)
);
CREATE TABLE IF NOT EXISTS usage (
    at REAL NOT NULL,
    requests INTEGER NOT NULL,
    tokens INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_at ON usage (at);
CREATE TABLE IF NOT EXISTS comparisons (
    id TEXT PRIMARY KEY,
    created REAL NOT NULL,
    verdict TEXT NOT NULL,
    report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    comparison TEXT NOT NULL REFERENCES comparisons (id),
    approved INTEGER NOT NULL,
    person TEXT NOT NULL,
    reason TEXT NOT NULL,
    created REAL NOT NULL
);
"""


@dataclass(frozen=True)
class RunKey:
    version: str
    case_hash: str
    slot: str


@dataclass(frozen=True)
class Run:
    id: int
    status: RunStatus
    result: AgentResult
    files: dict[str, str | None]
    problem: str
    seconds: float
    created: float


@dataclass(frozen=True)
class Score:
    value: float
    checks: tuple[Check, ...]
    reason: str


@dataclass(frozen=True)
class PersonDecision:
    approved: bool
    person: str
    reason: str
    created: float


class Store:
    """One connection shared by all worker threads, guarded by a lock."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(SCHEMA)
        if self._rows("PRAGMA user_version")[0][0] != JUDGING:
            with self._write() as db:
                db.execute("DELETE FROM scores")
                db.execute("DELETE FROM runs WHERE status != 'ok'")
                db.execute(f"PRAGMA user_version = {JUDGING}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._db:
            yield self._db

    def _rows(self, sql: str, *values: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, values).fetchall()

    # Runs

    def find_run(self, key: RunKey, not_before: float = 0) -> Run | None:
        rows = self._rows(
            "SELECT * FROM runs WHERE version = ? AND case_hash = ? AND slot = ? AND created >= ?",
            key.version,
            key.case_hash,
            key.slot,
            not_before,
        )
        if not rows:
            return None
        row = rows[0]
        return Run(
            id=row["id"],
            status=row["status"],
            result=AgentResult.model_validate_json(row["result"]),
            files=json.loads(row["files"]),
            problem=row["problem"],
            seconds=row["seconds"],
            created=row["created"],
        )

    def save_run(
        self,
        key: RunKey,
        status: RunStatus,
        result: AgentResult,
        *,
        files: dict[str, str | None] | None = None,
        problem: str = "",
        seconds: float = 0,
        now: float | None = None,
    ) -> None:
        with self._write() as db:
            # Replacing an expired run gives it a new id, so its old scores go too.
            db.execute(
                "DELETE FROM runs WHERE version = ? AND case_hash = ? AND slot = ?",
                (key.version, key.case_hash, key.slot),
            )
            db.execute(
                "INSERT INTO runs (version, case_hash, slot, status, result, files, problem,"
                " seconds, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key.version,
                    key.case_hash,
                    key.slot,
                    status,
                    result.model_dump_json(),
                    json.dumps(files or {}),
                    problem,
                    seconds,
                    time.time() if now is None else now,
                ),
            )

    def forget_runs(self, keys: Iterable[RunKey]) -> None:
        with self._write() as db:
            db.executemany(
                "DELETE FROM runs WHERE version = ? AND case_hash = ? AND slot = ?",
                [(key.version, key.case_hash, key.slot) for key in keys],
            )

    def forget_runs_before(self, at: float) -> None:
        with self._write() as db:
            db.execute("DELETE FROM runs WHERE created < ?", (at,))

    def forget_failed_runs(self, keys: Iterable[RunKey]) -> None:
        with self._write() as db:
            db.executemany(
                "DELETE FROM runs WHERE version = ? AND case_hash = ? AND slot = ?"
                " AND status != 'ok'",
                [(key.version, key.case_hash, key.slot) for key in keys],
            )

    # Scores

    def find_score(self, run_id: int, scoring: str) -> Score | None:
        rows = self._rows("SELECT * FROM scores WHERE run_id = ? AND scoring = ?", run_id, scoring)
        if not rows:
            return None
        checks = tuple(Check.model_validate(item) for item in json.loads(rows[0]["checks"]))
        return Score(rows[0]["score"], checks, rows[0]["reason"])

    def save_score(self, run_id: int, scoring: str, score: Score) -> None:
        checks = json.dumps([check.model_dump() for check in score.checks])
        with self._write() as db:
            db.execute(
                "INSERT OR REPLACE INTO scores VALUES (?, ?, ?, ?, ?)",
                (run_id, scoring, score.value, checks, score.reason),
            )

    # Usage, for staying inside provider limits

    def add_usage(self, at: float, requests: int, tokens: int) -> None:
        with self._write() as db:
            db.execute("INSERT INTO usage VALUES (?, ?, ?)", (at, requests, tokens))
            db.execute("DELETE FROM usage WHERE at < ?", (at - 3 * 86400,))

    def usage_since(self, at: float) -> list[tuple[float, int, int]]:
        rows = self._rows("SELECT * FROM usage WHERE at > ? ORDER BY at", at)
        return [(row["at"], row["requests"], row["tokens"]) for row in rows]

    # Comparisons and what people decided about them

    def save_comparison(self, id: str, verdict: str, report: str) -> None:
        with self._write() as db:
            db.execute(
                "INSERT INTO comparisons VALUES (?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET"
                " created = excluded.created, verdict = excluded.verdict, report = excluded.report",
                (id, time.time(), verdict, report),
            )

    def find_comparisons(self, prefix: str = "", limit: int = 20) -> list[tuple[str, float, str]]:
        """Newest first, as (id, created, report)."""
        rows = self._rows(
            "SELECT id, created, report FROM comparisons WHERE substr(id, 1, ?) = ?"
            " ORDER BY created DESC LIMIT ?",
            len(prefix),
            prefix,
            limit,
        )
        return [(row["id"], row["created"], row["report"]) for row in rows]

    def add_decision(self, comparison: str, approved: bool, person: str, reason: str) -> None:
        with self._write() as db:
            db.execute(
                "INSERT INTO decisions VALUES (?, ?, ?, ?, ?)",
                (comparison, approved, person, reason, time.time()),
            )

    def last_decision(self, comparison: str) -> PersonDecision | None:
        rows = self._rows(
            "SELECT * FROM decisions WHERE comparison = ? ORDER BY rowid DESC LIMIT 1", comparison
        )
        if not rows:
            return None
        row = rows[0]
        return PersonDecision(bool(row["approved"]), row["person"], row["reason"], row["created"])
