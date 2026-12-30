"""
Pages inside Matrix rooms, for reporting, opening and managing incidents.

Everyone in a room can read a widget's address, so the token in it only says which
room the page is for. Who is looking is a separate question: the person's client gets
them a short-lived proof from their homeserver (Matrix OpenID), the bot asks its own
homeserver whose it is, and only then hands out a session.

The proof does not say which widget it was made for. That is how Matrix works, so
another widget someone signs in to could pass it on. The docs say so.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import jwt
import requests
from sqlmodel import Session, col, select

from incidentbot.configuration.settings import settings
from incidentbot.core import directory, preferences
from incidentbot.core.actor import Actor
from incidentbot.core.errors import Denied
from incidentbot.core.handlers import is_final
from incidentbot.core.outbox import Delivery, Event, Subscriber
from incidentbot.logging import logger
from incidentbot.matrix import config
from incidentbot.matrix.directory import server_of
from incidentbot.models import database as db

if TYPE_CHECKING:
    from incidentbot.matrix.client import MatrixClient

STATE = "im.vector.modular.widgets"
LIFETIME = timedelta(hours=1)
_ROOM, _SESSION = "widget-room", "widget-session"


def available() -> bool:
    return bool(
        settings.platform == "matrix"
        and config.current().widget_base_url
        and preferences.load().widgets_enabled
    )


# ── Putting them in rooms ─────────────────────────────────────────────────────


class WidgetSubscriber(Subscriber):
    """Keeps the widgets in step with what an owner chose."""

    name = "matrix_widgets"
    events = frozenset({"preferences.changed"})

    def handle(self, event: Event, delivery: Delivery) -> None:
        if {"widgets_enabled", "digest_channel"} & set(event.payload["keys"]):
            delivery.step("widgets", refresh, repeatable=True)


def _put(client: "MatrixClient", room: str, id: str, name: str, show: bool) -> None:
    content: dict[str, Any] = {}  # an empty one takes the widget away
    if show:
        base = config.current().widget_base_url.rstrip("/")
        content = {
            "id": id,
            "type": "m.custom",
            "name": name,
            "url": f"{base}/widget?token={_sign(_ROOM, room=room)}",
            "creatorUserId": client.user_id,
        }
    client.set_state(room, STATE, content, key=id)


def register_controls(client: "MatrixClient", incident: db.IncidentRecord) -> None:
    if available():
        _put(client, incident.channel_id, "incidentbot-controls", "Incident", True)


def refresh() -> None:
    """Show or remove the widgets everywhere, as the owner chose."""
    from incidentbot.chat.port import current

    chat, show = current(), available()
    wanted = []
    if digest := chat.digest_room():
        wanted.append((digest, "incidentbot-create", "Incidents"))
    i = db.IncidentRecord
    with Session(db.engine) as session:
        final = [name for name in settings.statuses if is_final(name)]
        rooms = session.exec(
            select(i.channel_id).where(
                col(i.channel_id).is_not(None), col(i.status).not_in(final)
            )
        )
        wanted += [(room, "incidentbot-controls", "Incident") for room in rooms]
    for room, id, name in wanted:
        try:
            _put(chat.client, room, id, name, show)
        except Exception as error:
            logger.warning("could not change a widget", room=room, error=error)


# ── Who is looking ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Visitor:
    actor: Actor
    room_id: str


def _sign(kind: str, **claims: Any) -> str:
    return jwt.encode({"aud": kind} | claims, settings.SECRET_KEY, algorithm="HS256")


def _read(kind: str, token: str, *required: str) -> dict[str, Any]:
    try:
        return jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=["HS256"],
            audience=kind,
            options={"require": list(required)},
        )
    except jwt.InvalidTokenError as error:
        raise Denied("This page has expired. Close it and open it again.") from error


def _verified(openid_token: str, server_name: str) -> str:
    """Ask the bot's own homeserver whose token this is."""
    at = config.current()
    ours = server_of(at.user_id)
    refused = Denied("Incident Bot could not confirm who you are.")
    if server_name != ours:
        # Any other server could claim to know anyone.
        raise refused
    base = (at.federation_url or at.homeserver).rstrip("/")
    try:
        answer = requests.get(
            f"{base}/_matrix/federation/v1/openid/userinfo",
            params={"access_token": openid_token},
            timeout=(5, 10),
            allow_redirects=False,
        )
        user = answer.json().get("sub") if answer.status_code == 200 else None
    except (requests.RequestException, ValueError, AttributeError):
        # Without the error itself, because it holds the token.
        logger.warning("the homeserver could not confirm a widget's visitor")
        raise refused from None
    if not isinstance(user, str) or server_of(user) != ours:
        raise refused
    if directory.current().person(user) is None:
        raise refused
    return user


def sign_in(room_token: str, openid_token: str, server_name: str) -> str:
    room = _read(_ROOM, room_token, "room")["room"]
    user = _verified(openid_token, server_name)
    return _sign(_SESSION, room=room, sub=user, exp=datetime.now(UTC) + LIFETIME)


def visitor(session_token: str) -> Visitor:
    claims = _read(_SESSION, session_token, "room", "sub", "exp")
    person = directory.current().person(claims["sub"])
    name = person.name if person else None
    return Visitor(Actor.person(claims["sub"], name, "widget"), claims["room"])
