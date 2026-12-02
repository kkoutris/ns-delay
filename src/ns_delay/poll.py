"""Poll the NS departures API and store the results in Postgres.

Per station, in this order:
1. send the request, and record when the response arrived (observed_at);
2. store the raw response in poll_requests and commit, whatever happened (errors too);
3. parse it into live_departure_snapshots and fill in the parse status, as one transaction.

Because the raw response is committed before parsing, a parser bug never loses data: fix the
parser and run `python -m ns_delay.poll --reparse`.

Run once:        python -m ns_delay.poll            (make poll)
Run every 5 min: python -m ns_delay.poll --loop     (make poll-loop; Airflow replaces this)
"""

import argparse
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from ns_delay.config import get_config
from ns_delay.db import connect
from ns_delay.ns_api import Departure, parse_departures, request_departures

POLL_INTERVAL_SECONDS = 300
MAX_ERROR_BODY_CHARS = 200

# Anything that turns a station code into an HTTP response. Tests pass a fake one.
Fetch = Callable[[str], httpx.Response]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ParseResult:
    n_departures: int | None
    n_inserted: int | None
    error: str | None


@dataclass(frozen=True)
class StationResult:
    station_code: str
    request_id: int
    http_status: int | None
    error: str | None  # request error (network, HTTP status, not JSON)
    parse: ParseResult | None  # None when there was nothing to parse

    @property
    def ok(self) -> bool:
        return self.error is None and self.parse is not None and self.parse.error is None


def _now() -> datetime:
    return datetime.now(UTC)


# --- Step 1 + 2: request and store the raw response -----------------------------------------


def store_request(
    conn: psycopg.Connection,
    station: str,
    run_id: str | None = None,
    fetch: Fetch = request_departures,
) -> int:
    """Request departures for one station and store the outcome in poll_requests.

    Network and HTTP errors are recorded in the row, not raised: one failing station must
    not stop the others. Returns the new poll_requests id.

    Raises:
        MissingApiKeyError: if the NS API key is missing. A setup problem, so it should stop
            the whole run instead of being recorded 20 times.
    """
    requested_at = _now()
    responded_at: datetime | None = None
    http_status: int | None = None
    payload: Any = None
    error: str | None = None

    try:
        response = fetch(station)
    except httpx.HTTPError as err:  # timeout, DNS, connection refused, ...: no response
        error = f"{type(err).__name__}: {err}"
    else:
        responded_at = _now()  # observed_at: when we had the data, never earlier
        http_status = response.status_code
        try:
            payload = response.json()
        except ValueError:
            error = f"response is not JSON: {response.text[:MAX_ERROR_BODY_CHARS]!r}"
        if not response.is_success:
            error = f"HTTP {http_status}"

    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO poll_requests (
                run_id, station_code, requested_at, responded_at, http_status, payload, error
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                run_id,
                station.upper(),
                requested_at,
                responded_at,
                http_status,
                Jsonb(payload) if payload is not None else None,
                error,
            ),
        ).fetchone()
    assert row is not None  # RETURNING always gives a row
    return row[0]


# --- Step 3: parse a stored response into snapshots -----------------------------------------

_INSERT_SNAPSHOT = """
    INSERT INTO live_departure_snapshots (
        station_code, planned_departure, train_number, observed_at, poll_request_id,
        actual_departure, planned_track, actual_track, cancelled, departure_status,
        direction, category_code, category_name, operator_code, product_type,
        route_uic, messages
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT DO NOTHING
"""

_UPDATE_PARSE_STATUS = """
    UPDATE poll_requests
    SET parsed_at = %s, parse_error = %s, n_departures = %s, n_inserted = %s
    WHERE id = %s
"""


def _snapshot_row(d: Departure, observed_at: datetime, request_id: int) -> tuple[Any, ...]:
    """One Departure as a row for _INSERT_SNAPSHOT (same column order)."""
    return (
        d.station,
        d.planned_departure,
        d.train_number,
        observed_at,
        request_id,
        d.actual_departure,
        d.planned_track,
        d.actual_track,
        d.cancelled,
        d.departure_status,
        d.direction,
        d.category,
        d.category_name,
        d.operator_code,
        d.product_type,
        list(d.route_uic),
        Jsonb(list(d.messages)) if d.messages else None,  # NULL, not [], when there are none
    )


def parse_request(conn: psycopg.Connection, request_id: int) -> ParseResult:
    """Parse one stored response into snapshots and record the outcome on its poll_requests row.

    Reads the payload back from the database, so live polling and --reparse share this code.
    A parse error is recorded, not raised. Snapshots and parse status are written in one
    transaction: n_inserted always matches the rows that are really there.
    """
    row = conn.execute(
        "SELECT station_code, responded_at, payload FROM poll_requests WHERE id = %s",
        (request_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"poll_requests has no row with id {request_id}")
    station, observed_at, payload = row

    try:
        departures = parse_departures(payload, station)
    except (ValueError, ValidationError) as err:
        message = f"{type(err).__name__}: {err}"
        with conn.transaction():
            conn.execute(_UPDATE_PARSE_STATUS, (_now(), message, None, None, request_id))
        return ParseResult(n_departures=None, n_inserted=None, error=message)

    with conn.transaction():
        with conn.cursor() as cur:
            cur.executemany(
                _INSERT_SNAPSHOT, [_snapshot_row(d, observed_at, request_id) for d in departures]
            )
            n_inserted = max(cur.rowcount, 0)  # rows skipped by ON CONFLICT aren't counted
        conn.execute(_UPDATE_PARSE_STATUS, (_now(), None, len(departures), n_inserted, request_id))
    if n_inserted < len(departures):
        logger.warning(
            "request %s: %d departures but %d inserted (duplicate keys in one response)",
            request_id,
            len(departures),
            n_inserted,
        )
    return ParseResult(n_departures=len(departures), n_inserted=n_inserted, error=None)


# --- Putting it together ---------------------------------------------------------------------


def poll_station(
    conn: psycopg.Connection,
    station: str,
    run_id: str | None = None,
    fetch: Fetch = request_departures,
) -> StationResult:
    """Request, store and parse one station. Only successful JSON responses are parsed."""
    request_id = store_request(conn, station, run_id, fetch)
    http_status, error = conn.execute(
        "SELECT http_status, error FROM poll_requests WHERE id = %s", (request_id,)
    ).fetchone() or (None, None)
    parse = parse_request(conn, request_id) if error is None else None
    return StationResult(station.upper(), request_id, http_status, error, parse)


def poll_stations(
    conn: psycopg.Connection,
    stations: Sequence[str],
    run_id: str | None = None,
    fetch: Fetch = request_departures,
) -> list[StationResult]:
    """Poll every station once and log one line per station."""
    results = []
    for station in stations:
        result = poll_station(conn, station, run_id, fetch)
        results.append(result)
        if result.ok:
            assert result.parse is not None
            logger.info(
                "%-4s %s: %d departures, %d new snapshots",
                result.station_code,
                result.http_status,
                result.parse.n_departures,
                result.parse.n_inserted,
            )
        else:
            problem = result.error or (result.parse.error if result.parse else "unknown")
            logger.warning("%-4s failed: %s", result.station_code, problem)
    n_ok = sum(r.ok for r in results)
    logger.info("Polled %d stations: %d ok, %d failed", len(results), n_ok, len(results) - n_ok)
    return results


def reparse_pending(conn: psycopg.Connection) -> list[int]:
    """Parse every successful response that was never parsed or failed to parse.

    Use after fixing a parser bug. Returns the poll_requests ids that were processed.
    """
    ids = [
        row[0]
        for row in conn.execute(
            """
            SELECT id FROM poll_requests
            WHERE error IS NULL AND (parsed_at IS NULL OR parse_error IS NOT NULL)
            ORDER BY id
            """
        ).fetchall()
    ]
    for request_id in ids:
        result = parse_request(conn, request_id)
        logger.info("request %s: %s", request_id, result)
    return ids


# --- Command line ----------------------------------------------------------------------------


def _poll_once(stations: Sequence[str]) -> None:
    # A new connection per round: a database restart between rounds doesn't break the loop.
    with connect(autocommit=True) as conn:
        poll_stations(conn, stations)


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll NS live departures into Postgres.")
    parser.add_argument(
        "--stations",
        nargs="+",
        default=list(get_config().scope.stations),
        help="station codes (default: the 20 from config.toml)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--loop",
        action="store_true",
        help=f"keep polling every {POLL_INTERVAL_SECONDS} s until Ctrl-C",
    )
    mode.add_argument(
        "--reparse", action="store_true", help="parse stored responses again, then exit"
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.reparse:
        with connect(autocommit=True) as conn:
            ids = reparse_pending(conn)
        logger.info("Re-parsed %d responses", len(ids))
        return

    # The first round is unguarded: setup errors (no API key, database down) stop at once.
    _poll_once(args.stations)
    if not args.loop:
        return

    try:
        while True:
            time.sleep(POLL_INTERVAL_SECONDS)
            try:
                _poll_once(args.stations)
            except Exception:
                # Later rounds keep going (e.g. Postgres restarted); the gap shows in the data.
                logger.exception(
                    "Polling round failed; trying again in %d s", POLL_INTERVAL_SECONDS
                )
    except KeyboardInterrupt:
        logger.info("Stopped")


if __name__ == "__main__":
    main()
