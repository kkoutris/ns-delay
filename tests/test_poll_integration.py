"""Integration tests for the poller: real Postgres, fake NS API (no network, no API key).

Each test runs in a transaction that is rolled back at the end. The poller's own
`conn.transaction()` blocks become savepoints inside it, so they behave as in production
(each block succeeds or fails as a unit) but nothing is kept.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from ns_delay.db import connect, init_schema
from ns_delay.poll import Fetch, poll_station, poll_stations, reparse_pending, store_request

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).parent / "fixtures" / "departures_asd.json"


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    with connect() as conn:
        init_schema(conn)


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    with connect() as connection, connection.transaction(force_rollback=True):
        yield connection


@pytest.fixture
def asd_payload() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def fake_api(status: int = 200, body: Any = None, text: str | None = None) -> Fetch:
    """A stand-in for request_departures that always returns the same response."""

    def fetch(station: str) -> httpx.Response:
        if text is not None:
            return httpx.Response(status, text=text)
        return httpx.Response(status, json=body)

    return fetch


def failing_api(station: str) -> httpx.Response:
    raise httpx.ConnectError("connection refused")


def request_row(conn: psycopg.Connection, request_id: int) -> dict[str, Any]:
    cur = conn.execute("SELECT * FROM poll_requests WHERE id = %s", (request_id,))
    assert cur.description is not None
    row = cur.fetchone()
    assert row is not None
    return dict(zip([c.name for c in cur.description], row, strict=True))


def snapshot_count(conn: psycopg.Connection, request_id: int) -> int:
    row = conn.execute(
        "SELECT count(*) FROM live_departure_snapshots WHERE poll_request_id = %s",
        (request_id,),
    ).fetchone()
    assert row is not None
    return row[0]


# --- Successful poll ----------------------------------------------------------------------------


def test_successful_poll_stores_raw_and_snapshots(
    conn: psycopg.Connection, asd_payload: dict[str, Any]
) -> None:
    result = poll_station(conn, "asd", run_id="test-run", fetch=fake_api(body=asd_payload))

    assert result.ok
    req = request_row(conn, result.request_id)
    assert (req["station_code"], req["http_status"], req["error"]) == ("ASD", 200, None)
    assert req["run_id"] == "test-run"
    assert req["payload"] == asd_payload  # raw response kept exactly
    assert req["parsed_at"] is not None and req["parse_error"] is None
    assert req["n_departures"] == 40
    assert req["n_inserted"] == snapshot_count(conn, result.request_id)


def test_snapshots_are_observed_when_the_response_arrived(
    conn: psycopg.Connection, asd_payload: dict[str, Any]
) -> None:
    result = poll_station(conn, "ASD", fetch=fake_api(body=asd_payload))

    row = conn.execute(
        """
        SELECT count(*) FILTER (WHERE s.observed_at <> r.responded_at), count(*)
        FROM live_departure_snapshots s JOIN poll_requests r ON r.id = s.poll_request_id
        WHERE r.id = %s
        """,
        (result.request_id,),
    ).fetchone()
    assert row is not None
    mismatched, total = row
    assert total > 0
    assert mismatched == 0


def test_snapshot_columns_are_filled_from_the_departure(
    conn: psycopg.Connection, asd_payload: dict[str, Any]
) -> None:
    result = poll_station(conn, "ASD", fetch=fake_api(body=asd_payload))

    row = conn.execute(
        """
        SELECT train_number, category_code, category_name, operator_code, route_uic, messages
        FROM live_departure_snapshots WHERE poll_request_id = %s AND train_number = 3069
        """,
        (result.request_id,),
    ).fetchone()
    assert row == (
        3069,
        "IC",
        "Intercity",
        "NS",
        ["8400057", "8400621", "8400200", "8400071"],
        None,
    )


def test_messages_are_stored_as_json_when_present(
    conn: psycopg.Connection, asd_payload: dict[str, Any]
) -> None:
    result = poll_station(conn, "ASD", fetch=fake_api(body=asd_payload))

    row = conn.execute(
        """
        SELECT count(*) FILTER (WHERE messages IS NOT NULL),
               sum(jsonb_array_length(messages))
        FROM live_departure_snapshots WHERE poll_request_id = %s
        """,
        (result.request_id,),
    ).fetchone()
    assert row is not None
    with_messages, total_messages = row
    assert with_messages > 0
    assert total_messages == 7


# --- Failures are recorded, not lost --------------------------------------------------------


def test_http_error_is_recorded_with_its_body(conn: psycopg.Connection) -> None:
    body = {"code": 500, "message": "Internal server error"}
    result = poll_station(conn, "ASD", fetch=fake_api(status=500, body=body))

    assert not result.ok
    req = request_row(conn, result.request_id)
    assert (req["http_status"], req["error"], req["payload"]) == (500, "HTTP 500", body)
    assert req["parsed_at"] is None  # nothing to parse
    assert snapshot_count(conn, result.request_id) == 0


def test_network_error_is_recorded(conn: psycopg.Connection) -> None:
    result = poll_station(conn, "ASD", fetch=failing_api)

    req = request_row(conn, result.request_id)
    assert req["http_status"] is None
    assert req["responded_at"] is None  # no response ever arrived
    assert req["error"] == "ConnectError: connection refused"


def test_non_json_response_is_recorded(conn: psycopg.Connection) -> None:
    result = poll_station(conn, "ASD", fetch=fake_api(text="<html>Gateway timeout</html>"))

    req = request_row(conn, result.request_id)
    assert req["payload"] is None
    assert req["error"].startswith("response is not JSON: '<html>")


def test_parse_error_keeps_the_raw_response(conn: psycopg.Connection) -> None:
    bad = {"payload": {"departures": [{"unexpected": "shape"}]}}
    result = poll_station(conn, "ASD", fetch=fake_api(body=bad))

    assert result.parse is not None and result.parse.error is not None
    req = request_row(conn, result.request_id)
    assert req["payload"] == bad  # kept, so it can be parsed again after a fix
    assert req["parsed_at"] is not None
    assert req["parse_error"].startswith("ValidationError")
    assert snapshot_count(conn, result.request_id) == 0


def test_one_failing_station_does_not_stop_the_others(
    conn: psycopg.Connection, asd_payload: dict[str, Any]
) -> None:
    def fetch(station: str) -> httpx.Response:
        if station == "UT":
            return httpx.Response(503, json={"message": "unavailable"})
        return httpx.Response(200, json=asd_payload)

    results = poll_stations(conn, ["ASD", "UT", "RTD"], fetch=fetch)

    assert [(r.station_code, r.ok) for r in results] == [
        ("ASD", True),
        ("UT", False),
        ("RTD", True),
    ]


# --- Re-parsing -------------------------------------------------------------------------------


def test_reparse_fills_in_unparsed_responses(
    conn: psycopg.Connection, asd_payload: dict[str, Any]
) -> None:
    # Raw response stored, but never parsed (as if the poller crashed right after step 2).
    request_id = store_request(conn, "ASD", fetch=fake_api(body=asd_payload))
    assert snapshot_count(conn, request_id) == 0

    processed = reparse_pending(conn)

    assert request_id in processed
    assert request_row(conn, request_id)["n_departures"] == 40
    assert snapshot_count(conn, request_id) > 0


def test_reparse_skips_failed_requests(conn: psycopg.Connection) -> None:
    request_id = store_request(conn, "ASD", fetch=fake_api(status=500, body={}))

    assert request_id not in reparse_pending(conn)
