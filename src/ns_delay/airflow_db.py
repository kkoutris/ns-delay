"""Create Airflow's metadata database and user on our Postgres server. Safe to re-run.

Airflow keeps its own state (DAG runs, task states, users) in a database. It lives on the same
server as our data, but in a separate database owned by a separate user, so Airflow can't touch
our tables and we can't break Airflow's.

Run `python -m ns_delay.airflow_db` (make airflow-db). It connects with the POSTGRES_* settings
(our superuser) and reads AIRFLOW_DB_USER / AIRFLOW_DB_PASSWORD / AIRFLOW_DB_NAME from .env.
"""

import logging
import os

import psycopg
from dotenv import load_dotenv
from psycopg import sql

from ns_delay.db import connect, get_db_settings

logger = logging.getLogger(__name__)


def ensure_airflow_database(
    conn: psycopg.Connection, user: str, password: str, dbname: str, app_dbname: str
) -> None:
    """Make sure the Airflow user and database exist, and that each database is private.

    `conn` must be an autocommit connection as a superuser: CREATE DATABASE can't run inside a
    transaction. Every step checks first or is harmless to repeat:
    - the user is created, or its password is reset to `password` (so .env stays the truth);
    - the database is created owned by that user, if missing;
    - CONNECT is revoked from PUBLIC on both databases, so the Airflow user can't log in to
      ours (`app_dbname`) and other users can't log in to Airflow's.
    """
    if not conn.autocommit:
        raise ValueError("ensure_airflow_database needs an autocommit connection")

    # Identifiers (names) and literals (values) can't be %s parameters in DDL statements;
    # sql.Identifier / sql.Literal quote them safely instead.
    role_exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
    verb = "ALTER" if role_exists else "CREATE"
    conn.execute(
        sql.SQL(verb + " ROLE {} WITH LOGIN PASSWORD {}").format(
            sql.Identifier(user), sql.Literal(password)
        )
    )
    logger.info("%s user %s", "Updated" if role_exists else "Created", user)

    # Postgres has no CREATE DATABASE IF NOT EXISTS, so look it up first.
    db_exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone()
    if db_exists:
        logger.info("Database %s already exists", dbname)
    else:
        conn.execute(
            sql.SQL("CREATE DATABASE {} OWNER {}").format(
                sql.Identifier(dbname), sql.Identifier(user)
            )
        )
        logger.info("Created database %s owned by %s", dbname, user)

    # By default every user may connect to every database (the PUBLIC pseudo-role). Owners and
    # superusers keep access after this, nobody else.
    for db in (dbname, app_dbname):
        conn.execute(
            sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(db))
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_dotenv()
    password = os.getenv("AIRFLOW_DB_PASSWORD")
    if not password:
        raise SystemExit("AIRFLOW_DB_PASSWORD is not set. Add it to .env (see .env.example).")
    user = os.getenv("AIRFLOW_DB_USER") or "airflow"
    dbname = os.getenv("AIRFLOW_DB_NAME") or "airflow"

    settings = get_db_settings()
    with connect(settings, autocommit=True) as conn:
        ensure_airflow_database(conn, user, password, dbname, app_dbname=settings.dbname)
    logger.info("Airflow database ready on %s:%s", settings.host, settings.port)


if __name__ == "__main__":
    main()
