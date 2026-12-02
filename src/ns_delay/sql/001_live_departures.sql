-- Live departures from the NS API: raw responses, parsed snapshots, and a "latest" view.
-- Applied by `make db-init` (ns_delay.db.init_schema). Safe to re-run: every statement is
-- idempotent. It does NOT change tables that already exist: a changed column needs a new file.

-- ------------------------------------------------------------------------------------------
-- One row per HTTP request sent to the NS departures API (including failed ones).
-- The request columns are written once; the parse columns are filled in after parsing.
-- ------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS poll_requests (
    id            bigint       GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id        text,                    -- Airflow run id; NULL for manual runs
    station_code  text         NOT NULL,
    requested_at  timestamptz  NOT NULL,   -- just before sending
    responded_at  timestamptz,             -- when the response arrived (= snapshot observed_at)
    http_status   integer,                 -- NULL if no response at all (timeout, network error)
    payload       jsonb        COMPRESSION lz4,  -- response body as sent, error bodies too
    error         text,                    -- exception message if the request failed

    -- Processing state: filled in after parsing (the only columns that are ever updated).
    parsed_at     timestamptz,             -- NULL = not parsed yet
    parse_error   text,
    n_departures  integer,                 -- departures found by the parser
    n_inserted    integer,                 -- snapshot rows inserted (fewer = duplicate keys)

    UNIQUE (station_code, requested_at),
    -- Our own invariants: strict, unlike the columns that hold NS's values.
    CHECK (responded_at >= requested_at),
    CHECK (http_status IS NOT NULL OR error IS NOT NULL),  -- every row says how it ended
    CHECK (n_inserted <= n_departures)
);

-- Data-quality checks ask "what happened in the last N minutes?" across all stations.
CREATE INDEX IF NOT EXISTS poll_requests_requested_at_idx ON poll_requests (requested_at);

COMMENT ON TABLE poll_requests IS
    'One row per HTTP request sent to the NS departures API. Raw payload kept for re-parsing.';

-- ------------------------------------------------------------------------------------------
-- One row per departure per poll. Append-only: rows are never updated or deleted.
-- Values from NS are stored leniently (text, nullable): the data-quality step is strict.
-- ------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS live_departure_snapshots (
    station_code       text         NOT NULL,
    planned_departure  timestamptz  NOT NULL,
    train_number       integer      NOT NULL,
    observed_at        timestamptz  NOT NULL,  -- copy of poll_requests.responded_at
    poll_request_id    bigint       NOT NULL REFERENCES poll_requests (id),

    actual_departure   timestamptz,            -- NS's estimate at observed_at
    planned_track      text,
    actual_track       text,
    cancelled          boolean      NOT NULL,
    departure_status   text,                   -- e.g. UNKNOWN, ON_STATION
    direction          text         NOT NULL,  -- destination; changes if the train is short-turned
    category_code      text         NOT NULL,  -- SPR, IC, EST, ...
    category_name      text,                   -- Sprinter, Intercity, ... (config scope filter)
    operator_code      text         NOT NULL,  -- NS, NS Int, ...
    product_type       text,                   -- TRAIN; replacement buses to be filtered out
    route_uic          text[]       NOT NULL,  -- major intermediate stops only, no destination
    messages           jsonb,                  -- NULL when there are none

    -- Order matters: serves "station X between 18:00 and 19:00" and "this departure as of T".
    PRIMARY KEY (station_code, planned_departure, train_number, observed_at)
);

COMMENT ON TABLE live_departure_snapshots IS
    'One row per departure per poll of the NS departures API. Append-only.';

-- ------------------------------------------------------------------------------------------
-- The newest snapshot of every departure, plus the derived delay.
-- ------------------------------------------------------------------------------------------
CREATE OR REPLACE VIEW live_departures_latest AS
SELECT DISTINCT ON (station_code, planned_departure, train_number)
    *,
    -- Floor to whole minutes, as in ns_api.Departure.delay_minutes (provisional: must match
    -- the archive's rounding). Derived here, not stored, so the rule can change in one place.
    CASE
        WHEN NOT cancelled AND actual_departure IS NOT NULL
        THEN floor(extract(epoch FROM actual_departure - planned_departure) / 60)::integer
    END AS delay_minutes
FROM live_departure_snapshots
ORDER BY station_code, planned_departure, train_number, observed_at DESC;
