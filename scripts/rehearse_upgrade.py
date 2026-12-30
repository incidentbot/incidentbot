"""Upgrades the copy, goes back to v2 and upgrades again. See rehearse_upgrade.sh."""

import subprocess
import sys

from sqlalchemy import inspect, text
from sqlmodel import Session, SQLModel, select

from incidentbot.models import database as db

V2 = "eeebefcd37d6"  # the last migration of v2


def alembic(*arguments: str) -> None:
    done = subprocess.run(["alembic", *arguments], capture_output=True, text=True)
    if done.returncode:
        sys.exit(f"✗ alembic {' '.join(arguments)} failed:\n{done.stderr}")


def columns() -> dict[str, list[str]]:
    found = inspect(db.engine)
    return {
        table: [c["name"] for c in found.get_columns(table)]
        for table in sorted(found.get_table_names())
        if table != "alembic_version"
    }


def snapshot(tables: dict[str, list[str]]) -> dict[str, tuple[int, str | None]]:
    """How many rows each table has, and a fingerprint of what is in them."""
    quote = db.engine.dialect.identifier_preparer.quote
    result = {}
    with db.engine.connect() as connection:
        for table, names in tables.items():
            wanted = ", ".join(quote(n) for n in names)
            row = connection.execute(
                text(
                    "SELECT count(*), md5(string_agg(h, '' ORDER BY h)) FROM "
                    f"(SELECT md5(t::text) AS h FROM (SELECT {wanted} "
                    f"FROM {quote(table)}) t) hashes"
                )
            ).one()
            result[table] = tuple(row)
    return result


def compare(before: dict, after: dict, when: str) -> None:
    if changed := [t for t in before if before[t] != after[t]]:
        sys.exit(f"✗ {when}, these tables are not as v2 left them: {changed}")
    print(f"✓ {when}, every v2 row and column is as it was.")


def read_everything() -> None:
    """Load each row the way v3 does, which fails if a value does not fit."""
    total = 0
    with Session(db.engine) as session:
        for mapper in SQLModel._sa_registry.mappers:
            total += len(session.exec(select(mapper.class_)).all())
        incidents = session.exec(select(db.IncidentRecord)).all()
        hidden = sum(1 for i in incidents if i.restricted or i.is_security_incident)
    print(f"✓ v3 can read all {total} rows.")
    print(
        f"  {len(incidents)} incidents, {hidden} of them private: only owners and "
        "the people in them see those."
    )


def main() -> None:
    tables = columns()
    if "incidentrecord" not in tables:
        sys.exit("✗ This dump has no incidents table, so it is not from Incident Bot.")
    if "outboxevent" in tables:
        sys.exit("✗ This dump is from v3 already.")
    before = snapshot(tables)
    for table, (count, _) in before.items():
        print(f"  {count:>8}  {table}")

    alembic("upgrade", "head")
    compare(before, snapshot(tables), "After the upgrade")
    read_everything()
    alembic("downgrade", V2)
    compare(before, snapshot(tables), "After going back to v2")
    alembic("upgrade", "head")
    compare(before, snapshot(tables), "After upgrading again")
    print("\nThe upgrade works on this database. The copy is deleted now.")


if __name__ == "__main__":
    main()
