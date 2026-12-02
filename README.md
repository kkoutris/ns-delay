# NS Delay Predictor

Predicts whether a Dutch train departure will be **5 or more minutes late**, 30 minutes before it
is planned to leave.

## Problem definition

| | Choice | Why |
|---|---|---|
| **Target** | Departure delay ≥ 5 min, **given that the train runs** | Cancellations are excluded: the archive doesn't record when a cancellation became known, and announced ones (strikes, planned works) already show in the live API. |
| **Prediction time** | 30 min before the planned departure ([`config.toml`](src/ns_delay/config.toml)) | Enough time to act on it. Every feature must be known at that moment. |
| **Scope** | 20 stations ([`config.toml`](src/ns_delay/config.toml)), domestic passenger trains | Trips that stop abroad are excluded (22.8% late vs 4.9% domestic, delay caused outside the Dutch network). So are replacement buses (their delay isn't measured). |
| **Split** | Train 2024-01 to 2025-06, validate 2025 H2, test 2026-01 to 2026-10 | Time-based: bad days come in runs, so a random split would leak. |
| **Metrics** | PR-AUC, Brier score, calibration | 4.9% positives; the predicted probabilities are shown to users, so they must be calibrated. |

Features must be known 30 minutes before departure: `Service:Maximum delay` and the trip-level
cancellation flags are excluded because they describe the future.

The reasoning behind these choices is in [`notebooks/02_eda.ipynb`](notebooks/02_eda.ipynb).

## Setup

Requires [uv](https://docs.astral.sh/uv/), Python 3.12 and
[Docker](https://docs.docker.com/get-docker/) (for Postgres).

```bash
cp .env.example .env    # then fill in POSTGRES_PASSWORD (and NS_API_KEY, see below)
make install            # create .venv, install dependencies and git hooks
make test               # run the fast tests (no services needed)
make download           # download the monthly train archive (~1 GB)
make process            # convert it to Parquet in data/processed/
```

### Database and Airflow

Postgres 17 and Airflow 3.4 run in Docker ([`docker-compose.yml`](docker-compose.yml)). Airflow
(LocalExecutor) keeps its own state in a separate `airflow` database on the same server, and
imports the `ns_delay` package from [`src/`](src/) (image: [`docker/airflow.Dockerfile`](docker/airflow.Dockerfile)).
Data lives in Docker volumes, so it survives restarts. Docker needs about 4–5 GB of memory.

```bash
make up                 # start Postgres + Airflow (UI: http://localhost:8080), wait until healthy
make db-init            # create our tables (safe to re-run)
make poll               # poll the NS API once for the 20 stations (needs NS_API_KEY)
make poll-loop          # poll every 5 minutes until Ctrl-C
make test-integration   # run the tests that need the database
make db-shell           # open psql
make airflow-logs       # follow the Airflow logs
make down               # stop everything (data is kept; `docker compose down -v` deletes it)
```

`make db-up` starts Postgres alone, when Airflow isn't needed. The Airflow secrets in `.env`
(`AIRFLOW_FERNET_KEY`, `AIRFLOW_JWT_SECRET`) are generated once; see `.env.example`.

If port 5432 is already in use on your machine (e.g. by a local Postgres install), set
`POSTGRES_PORT` in `.env` to a free port such as 5433.

The notebooks also need
[`stations-2023-09-nl.csv`](https://opendata.rijdendetreinen.nl/public/stations/stations-2023-09-nl.csv)
in `data/raw/`. For the live NS API, copy `.env.example` to `.env` and add a key from
[apiportal.ns.nl](https://apiportal.ns.nl/).

## Live data model

The poller stores NS live departures in Postgres
([`001_live_departures.sql`](src/ns_delay/sql/001_live_departures.sql)):

| Table / view | One row per | Notes |
|---|---|---|
| `poll_requests` | HTTP request to the NS API, failed ones too | Raw response kept as `jsonb`; parse status filled in afterwards |
| `live_departure_snapshots` | departure per poll | Append-only. Key: station, planned departure, train number, `observed_at` |
| `live_departures_latest` | departure (view) | Newest snapshot of each departure, plus `delay_minutes` |

Design choices:

1. **Keep every snapshot, never overwrite.** Polled history can't be fetched again, and
   point-in-time questions ("what was known 30 minutes before departure?") need it. The current
   state is a view on top.
2. **Key built from API fields only.** The archive's `service_date` isn't in the live API and
   can't be derived from the clock: between 02:00 and 04:00 a departure can belong to either day.
3. **`observed_at` is when the response arrived**, never an earlier time such as the scheduler's
   run time. An earlier label would let a query see data before it existed (leakage).
4. **Store raw facts, be lenient with NS's values.** Plain `text` and nullable columns, so a new
   value from NS never makes inserts fail; the data-quality checks are strict instead. Derived
   values (the delay) are computed in the view, not stored.
5. **Raw response first, then parse.** A parser bug never loses data: fix it and parse again.
6. **One row per HTTP attempt.** Observations are never updated; only the parse-status columns
   (our own processing state) are.

At this volume (~230k snapshots and ~6k raw responses a day, roughly 2–3 GB a month) a single
Postgres is enough. To keep it small long-term: export old raw payloads to compressed files and
set `payload` to `NULL`, which keeps the request metadata and the foreign keys intact.

## Data

- Train services and stations: [Rijden de Treinen](https://www.rijdendetreinen.nl/en/open-data),
  licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- Live departures: [NS API](https://apiportal.ns.nl/).
