"""Integration tests: talk to the real Postgres from docker-compose.yml.

Excluded from `make test`. Run with `make test-integration` after `docker compose up -d`.
A database that can't be reached is a failure here, not a skip: you asked for these tests.
"""

from collections.abc import Iterator

import psycopg
import pytest

from ns_delay.db import connect, get_db_settings

pytestmark = pytest.mark.integration  # applies the marker to every test in this file

# The major version pinned in docker-compose.yml.
EXPECTED_MAJOR_VERSION = 17


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    """A connection for one test, closed afterwards. Not caught: a connection error fails."""
    with connect() as connection:
        yield connection


def test_select_one(conn: psycopg.Connection) -> None:
    assert conn.execute("SELECT 1").fetchone() == (1,)


def test_connected_as_configured_user_and_database(conn: psycopg.Connection) -> None:
    settings = get_db_settings()
    row = conn.execute("SELECT current_user, current_database()").fetchone()
    assert row == (settings.user, settings.dbname)


def test_server_is_the_compose_postgres(conn: psycopg.Connection) -> None:
    # Catches connecting to a different Postgres on the same machine, e.g. a local install
    # listening on 5432 when POSTGRES_PORT points at the wrong port.
    major = conn.info.server_version // 10_000  # e.g. 170012 -> 17
    assert major == EXPECTED_MAJOR_VERSION
