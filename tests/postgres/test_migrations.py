"""Moves a database full of v2 data to v3 and back, on a real Postgres."""

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlmodel import Session

from incidentbot.models import database as db
from tests.databases import postgres_database, postgres_url

pytestmark = pytest.mark.postgres

ROOT = Path(__file__).parents[2]
V2 = "eeebefcd37d6"

OLD_DATA = """
INSERT INTO incidentrecord
  (id, slug, description, components, impact, status, severity, channel_id,
   channel_name, has_private_channel, is_security_incident, created_at, updated_at)
VALUES
  (1, 'inc-1', 'Checkout is slow', 'Checkout', 'Orders fail', 'resolved', 'sev2',
   'C1', 'inc-1', false, false, '2025-01-01 10:00', '2025-03-01 09:00'),
  (2, 'inc-2', 'Search is down', 'Search', NULL, 'investigating', 'sev1',
   'C2', 'inc-2', true, false, '2025-01-02 10:00', NULL),
  (3, 'inc-3', 'Leaked key', 'Auth', NULL, 'resolved', 'sev1',
   'C3', 'inc-3', false, true, '2025-01-03 10:00', '2025-01-04 10:00');

INSERT INTO incidentevent (id, parent, incident_slug, source, text, created_at) VALUES
  ('00000000-0000-0000-0000-000000000001', 1, 'inc-1', 'system',
   'The incident status was changed to resolved', '2025-01-01 11:00'),
  ('00000000-0000-0000-0000-000000000002', 1, 'inc-1', 'system',
   'The incident status was changed to Resolved', '2025-01-01 12:30'),
  ('00000000-0000-0000-0000-000000000003', 1, 'inc-1', 'user',
   'We rolled back', '2025-01-01 12:00');

INSERT INTO incidentparticipant
  (parent, role, is_lead, user_id, user_name) VALUES
  (1, 'incident_commander', true, 'U0ALICE', 'Alice Ash'),
  (99, 'scribe', false, 'U0BOB', 'Bob Birch');

INSERT INTO postmortemrecord (id, parent, url) VALUES
  (gen_random_uuid(), 1, 'https://wiki.example.com/pm/1');
"""


def alembic(database: str, *arguments: str) -> str:
    done = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=ROOT,
        env=os.environ | {"POSTGRES_DB": database},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def rows(engine, query: str) -> list[dict]:
    with engine.connect() as connection:
        return [dict(r) for r in connection.execute(text(query)).mappings()]


def snapshot(engine) -> dict[str, list]:
    """Every v2 column of every v2 row."""
    tables = rows(
        engine,
        "SELECT table_name AS t, column_name AS c FROM information_schema.columns "
        "WHERE table_schema = 'public' ORDER BY 1, 2",
    )
    columns: dict[str, list[str]] = {}
    for row in tables:
        if row["t"] != "alembic_version":
            columns.setdefault(row["t"], []).append(row["c"])
    return {t: _read(engine, t, names) for t, names in columns.items()}


def _read(engine, table: str, names: list[str]) -> list[str]:
    quoted = ", ".join(f'"{n}"' for n in names)
    found = rows(engine, f'SELECT {quoted} FROM "{table}"')
    return sorted(json.dumps(r, default=str, sort_keys=True) for r in found)


@pytest.fixture
def v2():
    with postgres_database() as name:
        alembic(name, "upgrade", V2)
        engine = create_engine(postgres_url(name))
        with engine.begin() as connection:
            connection.exec_driver_sql(OLD_DATA)
        try:
            yield name, engine
        finally:
            engine.dispose()


def test_v2_data_survives_the_upgrade_and_the_way_back(v2):
    name, engine = v2
    before = snapshot(engine)
    columns = {
        r["t"]: r["c"]
        for r in rows(
            engine,
            "SELECT table_name AS t, array_agg(column_name::text ORDER BY 1) AS c "
            "FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name <> 'alembic_version' GROUP BY 1",
        )
    }

    alembic(name, "upgrade", "head")
    for table, names in columns.items():
        assert _read(engine, table, names) == before[table]

    incidents = {
        r["id"]: r
        for r in rows(
            engine,
            "SELECT id, restricted, resolved_at, workaround_status FROM incidentrecord",
        )
    }
    # From the timeline, not from updated_at, which later edits moved.
    assert incidents[1]["resolved_at"] == datetime(2025, 1, 1, 12, 30)
    # Resolved, but nothing says when. Better empty than wrong.
    assert incidents[3]["resolved_at"] is None
    assert incidents[2]["resolved_at"] is None
    assert [incidents[i]["restricted"] for i in (1, 2, 3)] == [False, True, True]
    assert incidents[1]["workaround_status"] == "unknown"

    alembic(name, "downgrade", V2)
    assert snapshot(engine) == before


def test_upgrading_again_does_not_hide_ordinary_incidents(v2):
    name, engine = v2
    alembic(name, "upgrade", "head")
    with engine.begin() as connection:
        # As v3 opens them: the channel is private, the incident is not.
        connection.exec_driver_sql(
            "INSERT INTO incidentrecord (id, slug, description, components, status, "
            "severity, has_private_channel, restricted, created_by, revision, "
            "workaround_status) VALUES (4, 'inc-4', 'Slow', 'Search', "
            "'investigating', 'sev3', true, false, 'U0ALICE', 1, 'unknown')"
        )
    alembic(name, "downgrade", V2)
    alembic(name, "upgrade", "head")
    (row,) = rows(engine, "SELECT restricted FROM incidentrecord WHERE id = 4")
    assert row["restricted"] is False


def test_the_models_can_read_v2_rows_and_carry_on_numbering(v2, monkeypatch):
    name, engine = v2
    # v2 rows were numbered by the sequence, so move it past the ones above.
    with engine.begin() as connection:
        connection.exec_driver_sql("SELECT setval('incidentrecord_id_seq', 3)")
    alembic(name, "upgrade", "head")
    with Session(engine) as session:
        incident = session.get(db.IncidentRecord, 1)
        assert len(incident.events) == 3
        new = db.IncidentRecord(description="New", components="New")
        session.add(new)
        session.commit()
        assert new.id == 4


def test_new_rows_need_an_incident_but_old_strays_stay(v2):
    name, engine = v2
    alembic(name, "upgrade", "head")
    assert rows(engine, "SELECT 1 AS x FROM incidentparticipant WHERE parent = 99")
    with pytest.raises(Exception, match="foreign key"), engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO incidentparticipant (parent, role, user_id, user_name, is_lead) "
            "VALUES (77, 'scribe', 'U0BOB', 'Bob', false)"
        )


def test_the_migrations_build_what_the_models_describe():
    with postgres_database() as name:
        alembic(name, "upgrade", "head")
        alembic(name, "check")


def test_there_is_one_head():
    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    assert len(script.get_heads()) == 1
