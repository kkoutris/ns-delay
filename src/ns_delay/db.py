"""Postgres: connection settings from the environment (.env), connect(), and the schema.

Run `python -m ns_delay.db` (or `make db-init`) to create the tables.
"""

import logging
import os
from collections.abc import Mapping
from importlib import resources
from importlib.resources.abc import Traversable

import psycopg
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, SecretStr

CONNECT_TIMEOUT_SECONDS = 5

logger = logging.getLogger(__name__)


class DbSettings(BaseModel):
    """Where and how to connect. Defaults match .env.example; only the password has none."""

    model_config = ConfigDict(frozen=True)

    host: str = "localhost"
    port: int = Field(default=5432, gt=0, le=65535)
    user: str = "ns_delay"
    # SecretStr: printing or logging the settings shows '**********', not the password.
    password: SecretStr
    dbname: str = "ns_delay"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "DbSettings":
        """Build settings from POSTGRES_* variables. Missing ones fall back to the defaults.

        Takes the mapping as an argument (instead of reading os.environ) so tests can pass a dict.

        Raises:
            pydantic.ValidationError: if POSTGRES_PASSWORD is missing or a value is invalid.
        """
        names = {
            "host": "POSTGRES_HOST",
            "port": "POSTGRES_PORT",
            "user": "POSTGRES_USER",
            "password": "POSTGRES_PASSWORD",
            "dbname": "POSTGRES_DB",
        }
        # Empty strings count as missing, so `POSTGRES_PASSWORD=` in .env is an error, not "".
        values = {field: env[var] for field, var in names.items() if env.get(var)}
        return cls.model_validate(values)


def get_db_settings() -> DbSettings:
    """Settings from the process environment, after loading .env (real env vars win over .env)."""
    load_dotenv()
    return DbSettings.from_env(os.environ)


def connect(settings: DbSettings | None = None, autocommit: bool = False) -> psycopg.Connection:
    """Open a new connection. Use it as a context manager so it is always closed:

        with connect() as conn:
            conn.execute("SELECT 1")

    autocommit=True: every statement commits on its own, except inside a
    `with conn.transaction():` block, which commits (or rolls back) as one unit. Code that
    manages its own transactions, like the poller, uses this.

    Raises:
        pydantic.ValidationError: if the settings are incomplete (see DbSettings.from_env).
        psycopg.OperationalError: if the server can't be reached or rejects the login.
    """
    s = settings if settings is not None else get_db_settings()
    return psycopg.connect(
        host=s.host,
        port=s.port,
        user=s.user,
        password=s.password.get_secret_value(),
        dbname=s.dbname,
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        autocommit=autocommit,
    )


def schema_files() -> list[Traversable]:
    """The SQL files in ns_delay/sql, in the order they must run (by their number prefix)."""
    sql_dir = resources.files("ns_delay") / "sql"
    return sorted(
        (f for f in sql_dir.iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )


def init_schema(conn: psycopg.Connection) -> list[str]:
    """Run every schema file on this connection and return their names.

    Every statement in the files is idempotent, so this is safe to run again. It doesn't
    commit: the caller decides (connect()'s `with` block commits on success). Postgres DDL is
    transactional, so if one file fails, none of them take effect.
    """
    applied = []
    for sql_file in schema_files():
        # No parameters, so psycopg sends the whole file at once and Postgres runs every
        # statement in it.
        conn.execute(sql_file.read_text(encoding="utf-8"))
        applied.append(sql_file.name)
    return applied


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_db_settings()
    with connect(settings) as conn:
        applied = init_schema(conn)
    logger.info(
        "Schema applied to %s@%s:%s: %s",
        settings.dbname,
        settings.host,
        settings.port,
        ", ".join(applied),
    )


if __name__ == "__main__":
    main()
