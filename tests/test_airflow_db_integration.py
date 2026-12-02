"""Integration tests for ensure_airflow_database.

CREATE DATABASE can't run inside a transaction, so these tests can't use the roll-back trick.
They use throwaway names instead and always drop them afterwards.
"""

import secrets
from collections.abc import Iterator

import psycopg
import pytest

from ns_delay.airflow_db import ensure_airflow_database
from ns_delay.db import DbSettings, connect, get_db_settings

pytestmark = pytest.mark.integration


@pytest.fixture
def admin() -> Iterator[psycopg.Connection]:
    with connect(autocommit=True) as conn:
        yield conn


@pytest.fixture
def throwaway(admin: psycopg.Connection) -> Iterator[tuple[str, str]]:
    """A unique user and database name; both are dropped after the test, pass or fail."""
    suffix = secrets.token_hex(4)
    user, dbname = f"test_airflow_{suffix}", f"test_airflow_{suffix}"
    yield user, dbname
    admin.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
    admin.execute(f'DROP ROLE IF EXISTS "{user}"')


def login_as(user: str, password: str, dbname: str) -> DbSettings:
    """Our own settings (host, port), but logging in as someone else.

    Built with the constructor, not model_copy(update=...): model_copy skips validation, so the
    password would stay a plain str instead of becoming a SecretStr.
    """
    ours = get_db_settings()
    return DbSettings(host=ours.host, port=ours.port, user=user, password=password, dbname=dbname)


def test_creates_user_and_database(admin: psycopg.Connection, throwaway: tuple[str, str]) -> None:
    user, dbname = throwaway
    ensure_airflow_database(admin, user, "pw-1", dbname, app_dbname=get_db_settings().dbname)

    with connect(login_as(user, "pw-1", dbname)) as conn:
        row = conn.execute("SELECT current_user, current_database()").fetchone()
    assert row == (user, dbname)


def test_is_idempotent_and_resets_password(
    admin: psycopg.Connection, throwaway: tuple[str, str]
) -> None:
    user, dbname = throwaway
    app_db = get_db_settings().dbname
    ensure_airflow_database(admin, user, "old-password", dbname, app_dbname=app_db)
    ensure_airflow_database(admin, user, "new-password", dbname, app_dbname=app_db)

    with connect(login_as(user, "new-password", dbname)) as conn:
        conn.execute("SELECT 1")
    with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
        connect(login_as(user, "old-password", dbname))


def test_airflow_user_cannot_connect_to_our_database(
    admin: psycopg.Connection, throwaway: tuple[str, str]
) -> None:
    user, dbname = throwaway
    app_db = get_db_settings().dbname
    ensure_airflow_database(admin, user, "pw", dbname, app_dbname=app_db)

    with pytest.raises(psycopg.OperationalError, match="permission denied"):
        connect(login_as(user, "pw", app_db))


def test_needs_an_autocommit_connection() -> None:
    with connect() as conn, pytest.raises(ValueError, match="autocommit"):
        ensure_airflow_database(conn, "u", "p", "d", app_dbname="x")
