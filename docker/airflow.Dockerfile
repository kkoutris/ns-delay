# Airflow image that can import the ns_delay package.
#
# Build (from the repo root): docker compose build   (or docker build -f docker/airflow.Dockerfile .)
#
# Our dependencies are installed with Airflow's constraints file: Airflow pins the exact version
# of every package it was tested with, and ours must fit those pins instead of upgrading them.

# Exact versions: an Airflow upgrade changes its metadata tables and needs `airflow db migrate`.
# Python matches the project (.python-version), because our code runs in this image.
ARG AIRFLOW_VERSION=3.4.0
ARG PYTHON_VERSION=3.12

FROM apache/airflow:${AIRFLOW_VERSION}-python${PYTHON_VERSION}

# ARGs declared before FROM are not visible after it unless declared again.
ARG AIRFLOW_VERSION
ARG PYTHON_VERSION
ARG CONSTRAINTS_URL=https://raw.githubusercontent.com/apache/airflow/constraints-${AIRFLOW_VERSION}/constraints-${PYTHON_VERSION}.txt

# Layer 1: dependencies, read from pyproject.toml so the list lives in one place.
# Only pyproject.toml is copied here, so editing code doesn't invalidate this (slow) layer.
# apache-airflow is named with its exact version so pip can never up- or downgrade it.
COPY --chown=airflow:0 pyproject.toml /opt/ns-delay/pyproject.toml
RUN python -c "import tomllib; deps = tomllib.load(open('/opt/ns-delay/pyproject.toml', 'rb'))['project']['dependencies']; print(*deps, sep='\n')" \
        > /tmp/requirements.txt \
    && pip install --no-cache-dir \
        "apache-airflow==${AIRFLOW_VERSION}" \
        --requirement /tmp/requirements.txt \
        --constraint "${CONSTRAINTS_URL}"

# Layer 2: our code. Importable through PYTHONPATH instead of being pip-installed, so in
# development docker-compose.yml can mount ./src over this folder and edits apply without a
# rebuild. (config.toml and the SQL files are found next to the code.)
COPY --chown=airflow:0 src /opt/ns-delay/src
ENV PYTHONPATH=/opt/ns-delay/src
