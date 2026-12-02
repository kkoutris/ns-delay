"""Integration tests for the live-departures schema (src/ns_delay/sql/).

Each test runs inside a transaction that is always rolled back, so nothing is left behind in
your development database. Run with `make test-integration` after `make db-up`.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg import errors

from ns_delay.db import connect, init_schema

pytestmark = pytest.mark.integration

PLANNED = datetime(2026, 12, 1, 17, 54, tzinfo=UTC)  # 18:54 Amsterdam time


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    """Make sure the tables exist (committed: the schema is idempotent, so this is harmless)."""
    with connect() as conn:
        init_schema(conn)


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    """A connection whose changes are rolled back when the test ends, pass or fail."""
    with connect() as connection, connection.transaction(force_rollback=True):
        yield connection


def insert_request(conn: psycopg.Connection, requested_at: datetime) -> int:
    """Insert a successful poll_requests row and return its id."""
    row = conn.execute(
        """
        INSERT INTO poll_requests (station_code, requested_at, responded_at, http_status, payload)
        VALUES ('ASD', %s, %s, 200, '{}')
        RETURNING id
        """,
        (requested_at, requested_at + timedelta(milliseconds=300)),
    ).fetchone()
    assert row is not None
    return row[0]


def insert_snapshot(
    conn: psycopg.Connection,
    request_id: int,
    observed_at: datetime,
    actual: datetime | None = None,
    cancelled: bool = False,
) -> int:
    """Insert one snapshot of train 3069 at ASD with ON CONFLICT DO NOTHING; return rows added."""
    cur = conn.execute(
        """
        INSERT INTO live_departure_snapshots (
            station_code, planned_departure, train_number, observed_at, poll_request_id,
            actual_departure, cancelled, direction, category_code, operator_code, route_uic
        )
        VALUES ('ASD', %s, 3069, %s, %s, %s, %s, 'Nijmegen', 'IC', 'NS', %s)
        ON CONFLICT DO NOTHING
        """,
        (PLANNED, observed_at, request_id, actual, cancelled, ["8400057", "8400621"]),
    )
    return cur.rowcount


def test_schema_can_be_applied_twice(conn: psycopg.Connection) -> None:
    init_schema(conn)
    init_schema(conn)


def test_tables_and_view_exist(conn: psycopg.Connection) -> None:
    names = ["poll_requests", "live_departure_snapshots", "live_departures_latest"]
    row = conn.execute("SELECT " + ", ".join(f"to_regclass('{n}')" for n in names)).fetchone()
    assert row is not None
    assert all(row), f"missing: {[n for n, found in zip(names, row, strict=True) if not found]}"


def test_same_snapshot_twice_is_ignored(conn: psycopg.Connection) -> None:
    t = PLANNED - timedelta(minutes=30)
    request_id = insert_request(conn, t)
    assert insert_snapshot(conn, request_id, observed_at=t) == 1
    assert insert_snapshot(conn, request_id, observed_at=t) == 0  # same key: DO NOTHING


def test_new_observation_of_same_departure_is_a_new_row(conn: psycopg.Connection) -> None:
    t1 = PLANNED - timedelta(minutes=30)
    t2 = PLANNED - timedelta(minutes=25)
    assert insert_snapshot(conn, insert_request(conn, t1), observed_at=t1) == 1
    assert insert_snapshot(conn, insert_request(conn, t2), observed_at=t2) == 1


def test_snapshot_must_point_to_an_existing_request(conn: psycopg.Connection) -> None:
    # Nested transaction (a savepoint): the failed insert doesn't break the test's transaction.
    with pytest.raises(errors.ForeignKeyViolation), conn.transaction():
        insert_snapshot(conn, request_id=-1, observed_at=PLANNED)


def test_request_must_record_how_it_ended(conn: psycopg.Connection) -> None:
    with pytest.raises(errors.CheckViolation), conn.transaction():
        conn.execute(
            "INSERT INTO poll_requests (station_code, requested_at) VALUES ('ASD', %s)",
            (PLANNED,),
        )


def test_latest_view_shows_newest_snapshot_with_floored_delay(conn: psycopg.Connection) -> None:
    t1 = PLANNED - timedelta(minutes=30)
    t2 = PLANNED - timedelta(minutes=5)
    insert_snapshot(conn, insert_request(conn, t1), observed_at=t1, actual=PLANNED)
    insert_snapshot(
        conn,
        insert_request(conn, t2),
        observed_at=t2,
        actual=PLANNED + timedelta(minutes=5, seconds=7),
    )

    rows = conn.execute(
        "SELECT observed_at, delay_minutes FROM live_departures_latest WHERE train_number = 3069"
    ).fetchall()

    assert rows == [(t2, 5)]  # one row per departure; 5 min 7 s floors to 5


def test_latest_view_has_no_delay_for_cancelled(conn: psycopg.Connection) -> None:
    t = PLANNED - timedelta(minutes=30)
    insert_snapshot(conn, insert_request(conn, t), observed_at=t, actual=PLANNED, cancelled=True)

    row = conn.execute(
        "SELECT delay_minutes FROM live_departures_latest WHERE train_number = 3069"
    ).fetchone()

    assert row == (None,)
