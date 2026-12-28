# syntax=docker/dockerfile:1

ARG PYTHON_VERSION=3.15.2
ARG ALPINE_VERSION=3.23

# ── build: resolve locked dependencies into a virtualenv ──────────────────────
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS build

WORKDIR /app
ENV POETRY_VIRTUALENVS_IN_PROJECT=true

RUN pip install --no-cache-dir "poetry>=2.5,<3"

COPY pyproject.toml poetry.lock ./
RUN poetry install --only main --all-extras --no-root --no-interaction

# ── app: runtime image, without build tools or dev dependencies ───────────────
FROM python:${PYTHON_VERSION}-alpine${ALPINE_VERSION} AS app

WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1

RUN adduser -D -H -u 10001 incidentbot

COPY --from=build /app/.venv /app/.venv
COPY alembic.ini main.py entrypoint.sh ./
COPY alembic ./alembic
COPY incidentbot ./incidentbot
RUN chmod +x entrypoint.sh

# Set via --build-arg APP_VERSION=... in CI; "dev" for local builds.
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

USER incidentbot
EXPOSE 3000

CMD ["/app/entrypoint.sh"]
