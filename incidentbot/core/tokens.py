"""Tokens for API and MCP clients. Whoever holds one acts as a client, not a person."""

import hashlib
import secrets
from datetime import timedelta

from sqlmodel import Session, select

from incidentbot.core.actor import Actor
from incidentbot.core.clock import now
from incidentbot.models import database as db

PREFIX = "ibt_"


def hash_token(token: str) -> str:
    # The tokens are long and random, so a plain fast hash is enough.
    return hashlib.sha256(token.encode()).hexdigest()


def issue(
    session: Session,
    *,
    kind: str,
    client_name: str,
    user_id: str,
    user_name: str | None,
    created_by: str,
    scopes: list[str],
    lifetime: timedelta,
) -> tuple[str, db.ApiToken]:
    token = PREFIX + secrets.token_urlsafe(32)
    row = db.ApiToken(
        kind=kind,
        client_name=client_name,
        user_id=user_id,
        user_name=user_name,
        created_by=created_by,
        scopes=sorted(set(scopes)),
        token_hash=hash_token(token),
        created_at=now(),
        expires_at=now() + lifetime,
    )
    session.add(row)
    session.flush()
    return token, row


def find(session: Session, token: str) -> db.ApiToken | None:
    """Return a token that still works."""
    row = session.exec(
        select(db.ApiToken).where(db.ApiToken.token_hash == hash_token(token))
    ).first()
    if row is None or row.revoked_at or (row.expires_at and row.expires_at <= now()):
        return None
    return row


def actor_for(token: str, via: str) -> Actor | None:
    with Session(db.engine) as session:
        row = find(session, token)
        if row is None:
            return None
        actor = Actor.for_client(
            row.client_name,
            row.user_id,
            row.user_name,
            via,
            frozenset(row.scopes),
            str(row.id),
        )
        # Once a minute is precise enough, and saves a write on every request.
        if not row.last_used_at or now() - row.last_used_at > timedelta(minutes=1):
            row.last_used_at = now()
            session.add(row)
            session.commit()
        return actor
