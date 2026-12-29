"""Internal SQLite rewrite scorer; fixture equivalence is not a proof.

Steps are SQLite progress callbacks at an interval of one VM instruction,
measured during execution and fetching only. Counts depend on SQLite version
and build; elapsed seconds are observational, not a deterministic score.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import random
import sqlite3
import time

REFERENCE_QUERY = """
SELECT c.region, COUNT(o.customer_id), SUM(o.amount)
FROM customers AS c JOIN orders AS o ON o.customer_id = c.id
GROUP BY c.id, c.region
"""


@dataclass(frozen=True)
class FixtureScore:
    steps: int
    elapsed_seconds: float


@dataclass(frozen=True)
class QueryScore:
    valid: bool
    fixtures: tuple[FixtureScore, ...]
    error: str | None = None


@dataclass(frozen=True)
class _QueryResult:
    rows: tuple[tuple[object, ...], ...]
    steps: int
    elapsed_seconds: float


class QueryError(Exception):
    """Candidate was refused or exceeded a resource limit."""


def _fixture(seed: int) -> sqlite3.Connection:
    rng = random.Random(seed)
    db = sqlite3.connect(":memory:", cached_statements=0)
    db.executescript("""
        CREATE TABLE customers(id INTEGER PRIMARY KEY, region TEXT);
        CREATE TABLE orders(customer_id INTEGER, amount INTEGER);
        CREATE INDEX orders_customer ON orders(customer_id);
    """)
    # Identical groups expose DISTINCT; all-null groups expose null handling.
    customers = [(1, 'north'), (2, 'north'), (3, None), (4, 'west')]
    orders = [(1, 7), (1, None), (2, 7), (2, None), (3, None)]
    for customer_id in range(5, 18 + seed):
        customers.append((customer_id, rng.choice(['east', 'west', None])))
        for _ in range(rng.randrange(4)):
            orders.append((customer_id, rng.choice([None, -3, 0, 5, 12])))
    orders.extend([(None, 101 + seed), (1000 + seed, 211 + seed)])
    db.executemany("INSERT INTO customers VALUES (?, ?)", customers)
    db.executemany("INSERT INTO orders VALUES (?, ?)", orders)
    db.commit()
    return db


# An allowlist excludes date/time, random, extension loading and other functions
# whose results or side effects depend on the environment.
_FUNCTIONS = frozenset({'count', 'sum', 'avg', 'min', 'max', 'total', 'coalesce',
                        'ifnull', 'nullif', 'abs', 'round', 'length', 'lower',
                        'upper', 'substr', 'trim', 'ltrim', 'rtrim', 'replace',
                        'typeof', 'hex', 'unicode', 'char', 'concat'})
_TABLES = frozenset({'customers', 'orders'})
# Preparation has its own budget and does not consume execution steps.
_MAX_PREPARATION_STEPS = 200_000


def _authorize(action: int, arg1: str | None, arg2: str | None,
               database: str | None, source: str | None) -> int:
    del source
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if (action == sqlite3.SQLITE_READ and arg1 in _TABLES
            and (database == 'main' or (database is None and arg2 == ''))):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and arg2 and arg2.lower() in _FUNCTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _run_query(db: sqlite3.Connection, query: str, max_steps: int,
               max_rows: int) -> _QueryResult:
    steps = 0
    preparation_steps = 0
    interrupted = None
    started = None

    def trace(_statement: str) -> None:
        nonlocal started
        started = time.perf_counter()

    def progress() -> int:
        nonlocal steps, preparation_steps, interrupted
        if started is None:
            preparation_steps += 1
            if preparation_steps > _MAX_PREPARATION_STEPS:
                interrupted = 'preparation limit exceeded'
                return 1
            return 0
        steps += 1
        if steps > max_steps:
            interrupted = 'step limit exceeded'
            return 1
        return 0

    db.set_authorizer(_authorize)
    db.set_progress_handler(progress, 1)
    db.set_trace_callback(trace)
    try:
        cursor = db.execute(query)
        if cursor.description is None:
            raise QueryError('query must return rows')
        if started is None:
            raise QueryError('query execution was not traced')
        rows = []
        for row in cursor:
            if len(rows) >= max_rows:
                raise QueryError('row limit exceeded')
            rows.append(row)
        return _QueryResult(tuple(rows), steps, time.perf_counter() - started)
    except sqlite3.Error as exc:
        if interrupted:
            raise QueryError(interrupted) from exc
        raise QueryError(f'query refused or invalid: {exc}') from exc
    finally:
        db.set_progress_handler(None, 0)
        db.set_trace_callback(None)
        db.set_authorizer(None)


def _multiset(rows: tuple[tuple[object, ...], ...]) -> Counter:
    # Python equates 1 and 1.0; keep SQLite's returned storage types distinct.
    return Counter(tuple((type(value), value) for value in row) for row in rows)


def score_query(query: str, *, max_steps: int = 200_000,
                max_rows: int = 1000) -> QueryScore:
    """Compare a single read-only SQL query on three seeded fixtures.

    A valid result includes one candidate measurement per fixture. Refusals
    contain no partial score. Limits apply independently to each query run.
    """
    if type(max_steps) is not int or max_steps < 1 or type(max_rows) is not int or max_rows < 1:
        raise ValueError('limits must be positive integers')
    if not isinstance(query, str) or not query.strip():
        return QueryScore(False, (), 'query must be a nonempty string')
    try:
        query.encode('utf-8')
    except UnicodeEncodeError:
        return QueryScore(False, (), 'query must be valid UTF-8')
    scores = []
    for seed in (0, 1, 2):
        db = _fixture(seed)
        try:
            reference = _run_query(db, REFERENCE_QUERY, max_steps, max_rows)
            candidate = _run_query(db, query, max_steps, max_rows)
            if _multiset(reference.rows) != _multiset(candidate.rows):
                return QueryScore(False, (), f'result mismatch on fixture {seed}')
            scores.append(FixtureScore(candidate.steps, candidate.elapsed_seconds))
        except QueryError as exc:
            return QueryScore(False, (), f'fixture {seed}: {exc}')
        finally:
            db.close()
    return QueryScore(True, tuple(scores))
