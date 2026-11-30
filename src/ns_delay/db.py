"""Postgres connection: settings from the environment (.env), and a connect() helper."""

import os
from collections.abc import Mapping

import psycopg
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, SecretStr

CONNECT_TIMEOUT_SECONDS = 5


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


def connect(settings: DbSettings | None = None) -> psycopg.Connection:
    """Open a new connection. Use it as a context manager so it is always closed:

        with connect() as conn:
            conn.execute("SELECT 1")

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
    )
