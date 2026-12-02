"""Tests for the database settings. No running database needed: these never connect."""

import pytest
from pydantic import ValidationError

from ns_delay.db import DbSettings, schema_files

FULL_ENV = {
    "POSTGRES_HOST": "postgres",
    "POSTGRES_PORT": "5433",
    "POSTGRES_USER": "someone",
    "POSTGRES_PASSWORD": "secret",
    "POSTGRES_DB": "somedb",
}


def test_reads_every_variable() -> None:
    settings = DbSettings.from_env(FULL_ENV)
    assert settings.host == "postgres"
    assert settings.port == 5433  # converted from the string in the environment
    assert settings.user == "someone"
    assert settings.dbname == "somedb"


def test_only_password_is_required() -> None:
    settings = DbSettings.from_env({"POSTGRES_PASSWORD": "secret"})
    assert (settings.host, settings.port, settings.user, settings.dbname) == (
        "localhost",
        5432,
        "ns_delay",
        "ns_delay",
    )


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({}, id="missing"),
        pytest.param({"POSTGRES_PASSWORD": ""}, id="empty"),
    ],
)
def test_missing_password_is_rejected(env: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="password"):
        DbSettings.from_env(env)


def test_invalid_port_is_rejected() -> None:
    with pytest.raises(ValidationError, match="port"):
        DbSettings.from_env({**FULL_ENV, "POSTGRES_PORT": "not-a-port"})


def test_password_is_hidden_when_printed() -> None:
    settings = DbSettings.from_env(FULL_ENV)
    assert "secret" not in repr(settings)
    assert "secret" not in str(settings)


def test_schema_files_are_found_in_numbered_order() -> None:
    names = [f.name for f in schema_files()]
    assert names, "no .sql files in src/ns_delay/sql"
    assert names == sorted(names)
    assert all(name[:3].isdigit() for name in names), f"need a 3-digit prefix: {names}"
