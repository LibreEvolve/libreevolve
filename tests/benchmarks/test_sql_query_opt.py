"""Offline checks for the internal SQLite query scoring harness."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks.sql_query_opt import validate as sql
from libreevolve.problems.loader import _load_metrics_yaml, _normalize_metric_schema


CTE = """
WITH totals AS (
  SELECT customer_id, COUNT(*) AS n, SUM(amount) AS total
  FROM orders GROUP BY customer_id
)
SELECT c.region, t.n, t.total
FROM customers AS c JOIN totals AS t ON t.customer_id = c.id
"""


def test_equivalent_cte_and_repeatable_steps():
    first = sql.score_query(CTE)
    second = sql.score_query(CTE)
    assert first.valid, first.error
    assert len(first.fixtures) >= 2
    assert [f.steps for f in first.fixtures] == [f.steps for f in second.fixtures]
    assert all(f.steps > 0 and f.elapsed_seconds >= 0 for f in first.fixtures)
    assert sql.score_query(sql.REFERENCE_QUERY).valid


def test_seed_query_scores_every_fixture_repeatably():
    seed_path = (Path(sql.__file__).parent / "initial_programs" / "seed.sql")
    seed_query = seed_path.read_text(encoding="utf-8")

    first = sql.score_query(seed_query)
    second = sql.score_query(seed_query)

    assert first.valid, first.error
    assert len(first.fixtures) == 3
    assert [fixture.steps for fixture in first.fixtures] == [
        fixture.steps for fixture in second.fixtures
    ]
    assert all(fixture.steps > 0 for fixture in first.fixtures)
    assert all(fixture.elapsed_seconds >= 0 for fixture in first.fixtures)


def test_metrics_yaml_passes_metric_schema_with_observational_elapsed_seconds():
    problem_dir = Path(sql.__file__).parent
    metrics_path = problem_dir / "metrics.yaml"

    raw_metrics = _load_metrics_yaml(metrics_path)
    metrics, _, _ = _normalize_metric_schema(raw_metrics["metrics"], problem_dir)

    elapsed = next(metric for metric in metrics if metric["name"] == "elapsed_seconds")
    assert elapsed["primary"] is False
    assert elapsed["direction"] == "minimize"


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_fixture_has_two_unmatched_orders_and_reference_ignores_them(seed):
    original = sql._fixture(seed)
    cleaned = sql._fixture(seed)
    missing_customer_id = 1000 + seed
    try:
        unmatched = original.execute(
            "SELECT o.customer_id, o.amount FROM orders AS o "
            "LEFT JOIN customers AS c ON c.id = o.customer_id "
            "WHERE c.id IS NULL AND (o.customer_id IS NULL OR o.customer_id = ?)",
            (missing_customer_id,),
        ).fetchall()
        assert unmatched == [(None, 101 + seed), (missing_customer_id, 211 + seed)]

        original_rows = sql._run_query(
            original, sql.REFERENCE_QUERY, 200_000, 1000
        ).rows
        cleaned.execute(
            "DELETE FROM orders WHERE customer_id IS NULL OR customer_id = ?",
            (missing_customer_id,),
        )
        cleaned_rows = sql._run_query(
            cleaned, sql.REFERENCE_QUERY, 200_000, 1000
        ).rows
        assert sql._multiset(original_rows) == sql._multiset(cleaned_rows)
    finally:
        original.close()
        cleaned.close()


def test_orders_first_left_join_is_rejected_on_unmatched_orders():
    query = """
    SELECT c.region, COUNT(o.customer_id), SUM(o.amount)
    FROM orders AS o LEFT JOIN customers AS c ON o.customer_id = c.id
    GROUP BY c.id, c.region
    """
    assert sql.score_query(query) == sql.QueryScore(
        False, (), 'result mismatch on fixture 0'
    )


def test_rewrite_matching_first_two_fixtures_mismatches_third_without_partial_scores():
    query = """
    SELECT c.region, COUNT(o.customer_id), SUM(o.amount)
    FROM customers AS c JOIN orders AS o ON o.customer_id = c.id
    WHERE c.id <> 19
    GROUP BY c.id, c.region
    """
    assert sql.score_query(query) == sql.QueryScore(
        False, (), 'result mismatch on fixture 2'
    )


def test_orders_first_indexed_join_and_cte_pass_every_fixture():
    indexed_join = """
    SELECT c.region, COUNT(o.customer_id), SUM(o.amount)
    FROM orders AS o INDEXED BY orders_customer
    JOIN customers AS c ON o.customer_id = c.id
    GROUP BY c.id, c.region
    """
    for query in (indexed_join, CTE):
        first = sql.score_query(query)
        second = sql.score_query(query)
        assert first.valid, first.error
        assert len(first.fixtures) == 3
        assert [fixture.steps for fixture in first.fixtures] == [
            fixture.steps for fixture in second.fixtures
        ]
        assert all(fixture.steps > 0 for fixture in first.fixtures)


@pytest.mark.parametrize("query", [
    "SELECT DISTINCT region, n, total FROM (" + CTE + ")",
    CTE.replace("t.total", "coalesce(t.total, 0)"),
    CTE.replace("c.region, t.n, t.total", "t.n, c.region, t.total"),
    CTE.replace("t.n, t.total", "CAST(t.n AS REAL), t.total"),
    "SELECT 'wrong', 1, 0",
])
def test_non_equivalent_queries_are_rejected(query):
    result = sql.score_query(query)
    assert not result.valid
    assert result.error


@pytest.mark.parametrize("query", [
    "DELETE FROM orders RETURNING *",
    "UPDATE customers SET region='x' RETURNING *",
    "CREATE TABLE evil(x)",
    "ATTACH DATABASE ':memory:' AS other",
    "PRAGMA table_info(customers)",
    "SELECT * FROM sqlite_master",
    "SELECT random()",
    "SELECT datetime('now')",
    "SELECT load_extension('anything')",
    "SELECT 1; DELETE FROM orders",
])
def test_forbidden_queries_have_no_effect(query):
    connection = sql._fixture(0)
    try:
        before = [connection.execute(f"SELECT * FROM {table}").fetchall()
                  for table in ("customers", "orders")]
        with pytest.raises(sql.QueryError):
            sql._run_query(connection, query, max_steps=10000, max_rows=1000)
        assert [connection.execute(f"SELECT * FROM {table}").fetchall()
                for table in ("customers", "orders")] == before
    finally:
        connection.close()
    assert not sql.score_query(query).valid


def test_resource_limits_and_cleanup():
    connection = sql._fixture(0)
    try:
        with pytest.raises(sql.QueryError, match="step limit"):
            sql._run_query(connection, "WITH RECURSIVE x(n) AS (VALUES(1) UNION ALL "
                           "SELECT n+1 FROM x) SELECT sum(n) FROM x", 1000, 100)
        with pytest.raises(sql.QueryError, match="row limit"):
            sql._run_query(connection, "SELECT a.id FROM customers a, customers b", 100000, 1)
        assert sql._run_query(connection, sql.REFERENCE_QUERY, 100000, 1000).steps > 0
    finally:
        connection.close()


def test_invalid_inputs_fail_cleanly():
    assert not sql.score_query("").valid
    assert not sql.score_query("SELECT missing FROM customers").valid
    assert not sql.score_query(None).valid
    with pytest.raises(ValueError):
        sql.score_query(CTE, max_steps=0)


@pytest.mark.parametrize('query', [
    'EXPLAIN SELECT 1',
    'EXPLAIN QUERY PLAN SELECT * FROM customers',
])
def test_explain_without_trace_is_rejected(query, monkeypatch):
    original_fixture = sql._fixture

    class NoCandidateTrace:
        def __init__(self, db):
            self.db = db

        def __getattr__(self, name):
            return getattr(self.db, name)

        def set_trace_callback(self, callback):
            # Model SQLite builds that do not trace EXPLAIN statements.
            if callback is None:
                self.db.set_trace_callback(None)
            else:
                self.db.set_trace_callback(
                    lambda statement: callback(statement)
                    if not statement.lstrip().upper().startswith('EXPLAIN') else None
                )

    monkeypatch.setattr(sql, '_fixture', lambda seed: NoCandidateTrace(original_fixture(seed)))
    result = sql.score_query(query)
    assert not result.valid
    assert result.fixtures == ()
    assert 'trace' in result.error


def test_unencodable_sql_is_rejected_before_building_fixtures(monkeypatch):
    def unexpected_fixture(seed):
        pytest.fail('invalid SQL must not build fixtures')

    monkeypatch.setattr(sql, '_fixture', unexpected_fixture)
    result = sql.score_query("SELECT '\ud800'")
    assert not result.valid
    assert result.fixtures == ()
    assert 'UTF-8' in result.error


class _PreparationCallbacks:
    """Simulate SQLite builds that invoke progress while preparing SQL."""

    def __init__(self, db, count):
        self.db = db
        self.count = count
        self.progress = None

    def __getattr__(self, name):
        return getattr(self.db, name)

    def set_progress_handler(self, callback, interval):
        self.progress = callback
        self.db.set_progress_handler(callback, interval)

    def execute(self, query):
        for _ in range(self.count):
            if self.progress():
                raise sql.sqlite3.OperationalError('interrupted')
        return self.db.execute(query)


def test_preparation_is_guarded_but_excluded_from_execution_budget(monkeypatch):
    query = sql.REFERENCE_QUERY + ' UNION ALL SELECT NULL,0,NULL WHERE 0' * 299
    db = sql._fixture(2)
    try:
        baseline = sql._run_query(db, query, 200_000, 1000)
        proxy = _PreparationCallbacks(db, 6)
        result = sql._run_query(proxy, query, baseline.steps, 1000)
        assert result.rows == baseline.rows
        assert result.steps == baseline.steps
        with pytest.raises(sql.QueryError, match='step limit'):
            sql._run_query(proxy, query, baseline.steps - 1, 1000)
        monkeypatch.setattr(sql, '_MAX_PREPARATION_STEPS', 5)
        with pytest.raises(sql.QueryError, match='preparation limit'):
            sql._run_query(proxy, query, 200_000, 1000)
        assert sql._run_query(db, sql.REFERENCE_QUERY, 200_000, 1000).rows
    finally:
        db.close()


def test_timer_starts_at_statement_trace(monkeypatch):
    ticks = []

    def clock():
        ticks.append(len(ticks))
        return float(ticks[-1])

    class CheckedPreparation(_PreparationCallbacks):
        def execute(self, query):
            assert not ticks
            return super().execute(query)

    monkeypatch.setattr(sql.time, 'perf_counter', clock)
    db = sql._fixture(0)
    try:
        result = sql._run_query(CheckedPreparation(db, 6), sql.REFERENCE_QUERY, 200_000, 1000)
        assert ticks == [0, 1]
        assert result.elapsed_seconds == 1.0
    finally:
        db.close()


def test_concurrent_scores_are_independent():
    with ThreadPoolExecutor(max_workers=4) as executor:
        reports = list(executor.map(sql.score_query, [CTE, "DELETE FROM orders", CTE, CTE]))
    assert [report.valid for report in reports] == [True, False, True, True]
    assert reports[0].fixtures[0].steps == reports[2].fixtures[0].steps == reports[3].fixtures[0].steps
