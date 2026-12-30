"""Real databases for tests: in-memory SQLite, and Postgres when there is one."""

import os
import uuid
from contextlib import contextmanager
from functools import lru_cache

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine


def _connect():
    return psycopg.connect(
        host=os.environ["POSTGRES_HOST"],
        port=os.environ["POSTGRES_PORT"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        dbname=os.environ["POSTGRES_DB"],
        connect_timeout=2,
        autocommit=True,
    )


@lru_cache
def postgres_problem() -> str | None:
    try:
        _connect().close()
    except psycopg.Error as error:
        return str(error).strip()
    return None


@contextmanager
def postgres_database():
    """A new, empty database, dropped afterwards. Yields its name."""
    if problem := postgres_problem():
        message = f"no Postgres for this test: {problem}"
        if os.getenv("REQUIRE_POSTGRES"):
            pytest.fail(message)
        pytest.skip(message)
    name = f"incidentbot_test_{uuid.uuid4().hex[:12]}"
    with _connect() as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield name
    finally:
        with _connect() as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


def postgres_url(name: str) -> str:
    env = os.environ
    return (
        f"postgresql+psycopg://{env['POSTGRES_USER']}:{env['POSTGRES_PASSWORD']}"
        f"@{env['POSTGRES_HOST']}:{env['POSTGRES_PORT']}/{name}"
    )


@contextmanager
def engine_for(kind: str):
    if kind == "sqlite":
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine)
        yield engine
        engine.dispose()
        return
    with postgres_database() as name:
        engine = create_engine(postgres_url(name))
        SQLModel.metadata.create_all(engine)
        try:
            yield engine
        finally:
            engine.dispose()
