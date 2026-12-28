"""
Signing in, for MCP and API clients. Imported only when it is set up.

A client registers, a person agrees to it on our own page and signs in with Slack,
and the client gets a token that acts for them. The page comes first and is tied to
the person's browser. Otherwise anyone could send someone a link that Slack, already
signed in, would wave through.

One ``ApiToken`` row lasts for the whole sign-in, and each refresh gives it a new
secret. Revoking that row, in chat or here, therefore ends everything at once.
"""

import hashlib
import hmac
import secrets
import uuid
from collections.abc import Callable
from datetime import timedelta
from html import escape
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import (
    build_metadata,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from slack_sdk import WebClient
from sqlmodel import Session, col, delete, update
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from incidentbot.api.door import API, MCP, Limit, public_url
from incidentbot.configuration.settings import settings
from incidentbot.core import access, directory, policy, tokens
from incidentbot.core.access import Level
from incidentbot.core.clock import now
from incidentbot.logging import logger
from incidentbot.models import database as db

SLACK = "https://slack.com"
CONSENT, CALLBACK = "/oauth/consent", "/oauth/slack/callback"
COOKIE = "incidentbot_sign_in"

LOGIN_TIME = timedelta(minutes=10)
CODE_TIME = timedelta(minutes=2)
ACCESS_TIME = timedelta(hours=1)
REFRESH_TIME = timedelta(days=30)  # unused for this long, and it ends
SIGN_IN_TIME = timedelta(days=90)  # then the person agrees again
UNUSED_CLIENT_TIME = timedelta(days=1)

registrations = Limit(20, 3600)  # from one address
all_registrations = Limit(200, 3600)
logins = Limit(60, 60)


# ── Stored state. Whatever is secret is stored as a hash. ─────────────────────


def _put(session, kind: str, secret: str, data: dict, lasts: timedelta) -> None:
    key = secret if kind == "client" else tokens.hash_token(secret)
    session.add(
        db.OAuthRecord(
            kind=kind,
            key=key,
            data=data,
            created_at=now(),
            expires_at=now() + lasts,
        )
    )


def _peek(session, kind: str, secret: str) -> db.OAuthRecord | None:
    key = secret if kind == "client" else tokens.hash_token(secret)
    row = session.get(db.OAuthRecord, (key, kind))
    return row if row and row.expires_at > now() else None


def _take(session, kind: str, secret: str) -> dict[str, Any] | None:
    """Use something that works once. Of two takers, one gets it."""
    row = _peek(session, kind, secret)
    if row is None:
        return None
    data = dict(row.data)
    r = db.OAuthRecord
    gone = session.execute(
        delete(r).where(col(r.key) == row.key, col(r.kind) == kind),
        execution_options={"synchronize_session": False},
    )
    session.expunge(row)
    return data if gone.rowcount == 1 else None


def _revoke(session, token_id: str, by: str = "sign-in") -> None:
    row = session.get(db.ApiToken, uuid.UUID(token_id))
    if row and row.revoked_at is None:
        row.revoked_at, row.revoked_by = now(), by
        session.add(row)


def clean_up() -> None:
    """Forget sign-in state that has expired. Call it now and then."""
    record, token = db.OAuthRecord, db.ApiToken
    with Session(db.engine) as session:
        session.execute(delete(record).where(col(record.expires_at) < now()))
        # Nobody can refresh these any more, so they need not be listed either.
        session.execute(
            update(token)
            .where(
                col(token.kind) == "oauth",
                col(token.revoked_at).is_(None),
                col(token.expires_at) < now() - REFRESH_TIME,
            )
            .values(revoked_at=now(), revoked_by="expired")
        )
        session.commit()


def _in_thread(method: Callable) -> Callable:
    """The SDK awaits these, and the database blocks."""

    async def run(*args):
        return await run_in_threadpool(method, *args)

    return run


def _may_return_to(uri: str) -> bool:
    parts = urlsplit(uri)
    if parts.fragment or parts.username or parts.password or not parts.hostname:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in {
        "localhost",
        "127.0.0.1",
        "::1",
    }


# ── What the SDK's routes ask ─────────────────────────────────────────────────


class Provider:
    """The SDK checks PKCE, redirect addresses, scopes and expiry before these."""

    @_in_thread
    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with Session(db.engine) as session:
            row = _peek(session, "client", client_id)
            return row and OAuthClientInformationFull(**row.data)

    @_in_thread
    def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(uri) for uri in client_info.redirect_uris or []]
        if not uris or len(uris) > 10 or not all(map(_may_return_to, uris)):
            raise RegistrationError(
                "invalid_redirect_uri",
                "Use up to 10 redirect addresses with https, or http on this computer.",
            )
        kept = client_info.model_dump(
            mode="json",
            exclude_none=True,
            include={
                "client_id",
                "client_id_issued_at",
                "client_name",
                # Anyone can register, so this secret protects nothing by itself.
                "client_secret",
                "client_secret_expires_at",
                "grant_types",
                "redirect_uris",
                "response_types",
                "scope",
                "token_endpoint_auth_method",
            },
        )
        kept["client_name"] = " ".join((kept.get("client_name") or "").split())[:100]
        with Session(db.engine) as session:
            _put(session, "client", client_info.client_id, kept, UNUSED_CLIENT_TIME)
            session.commit()

    @_in_thread
    def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        ours = {public_url(), public_url(MCP), public_url(API)}
        if params.resource and params.resource.rstrip("/") not in ours:
            raise AuthorizeError("invalid_target", "This is not that server.")
        login = secrets.token_urlsafe(32)
        data = {
            "client_id": client.client_id,
            "client_name": client.client_name or "",
            "params": params.model_dump(mode="json"),
            "scopes": params.scopes or list(policy.SCOPES),
        }
        with Session(db.engine) as session:
            _put(session, "login", login, data, LOGIN_TIME)
            session.commit()
        return f"{public_url(CONSENT)}?{urlencode({'login': login})}"

    @_in_thread
    def load_authorization_code(self, client, authorization_code: str):
        with Session(db.engine) as session:
            row = _peek(session, "code", authorization_code)
            if row is None:
                self._reused(session, authorization_code)
                return None
            data, params = row.data, row.data["params"]
            return AuthorizationCode(
                code=authorization_code,
                client_id=data["client_id"],
                scopes=data["scopes"],
                expires_at=row.expires_at.timestamp(),
                code_challenge=params["code_challenge"],
                redirect_uri=params["redirect_uri"],
                redirect_uri_provided_explicitly=params[
                    "redirect_uri_provided_explicitly"
                ],
                resource=params["resource"],
            )

    @_in_thread
    def exchange_authorization_code(self, client, authorization_code) -> OAuthToken:
        with Session(db.engine) as session:
            code = authorization_code.code
            data = _take(session, "code", code)
            if data is None:
                raise TokenError("invalid_grant", "This code was already used.")
            _, row = tokens.issue(
                session,
                kind="oauth",
                client_name=data["client_name"] or "A client without a name",
                user_id=data["user_id"],
                user_name=data["user_name"],
                created_by=client.client_id,  # says which client may revoke it
                scopes=data["scopes"],
                lifetime=ACCESS_TIME,
            )
            answer = self._new_secrets(session, client.client_id, row)
            _put(session, "spent", code, {"token_id": str(row.id)}, SIGN_IN_TIME)
            session.commit()
            return answer

    @_in_thread
    def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        with Session(db.engine) as session:
            row = _peek(session, "refresh", refresh_token)
            if row is None:
                self._reused(session, refresh_token)
                return None
            token = session.get(db.ApiToken, uuid.UUID(row.data["token_id"]))
            if token is None or token.revoked_at:
                return None
            return RefreshToken(
                token=refresh_token,
                client_id=row.data["client_id"],
                scopes=token.scopes,
                expires_at=int(row.expires_at.timestamp()),
            )

    @_in_thread
    def exchange_refresh_token(self, client, refresh_token, scopes) -> OAuthToken:
        with Session(db.engine) as session:
            data = _take(session, "refresh", refresh_token.token)
            if data is None:
                raise TokenError("invalid_grant", "This token was already used.")
            row = session.get(
                db.ApiToken, uuid.UUID(data["token_id"]), with_for_update=True
            )
            if row is None or row.revoked_at:
                raise TokenError("invalid_grant", "This sign-in was revoked.")
            if row.created_at + SIGN_IN_TIME <= now():
                raise TokenError("invalid_grant", "Sign in again.")
            row.scopes = sorted(set(scopes))
            answer = self._new_secrets(session, client.client_id, row)
            _put(session, "spent", refresh_token.token, data, SIGN_IN_TIME)
            session.commit()
            return answer

    @staticmethod
    def _new_secrets(session, client_id: str, row: db.ApiToken) -> OAuthToken:
        """Replace the access token, and hand out the refresh token that follows it."""
        token = tokens.PREFIX + secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        row.token_hash = tokens.hash_token(token)
        row.expires_at = now() + ACCESS_TIME
        session.add(row)
        data = {"client_id": client_id, "token_id": str(row.id)}
        _put(session, "refresh", refresh, data, REFRESH_TIME)
        # A client that is in use is not forgotten.
        if known := _peek(session, "client", client_id):
            known.expires_at = now() + SIGN_IN_TIME
            session.add(known)
        return OAuthToken(
            access_token=token,
            token_type="Bearer",
            expires_in=int(ACCESS_TIME.total_seconds()),
            refresh_token=refresh,
            scope=" ".join(row.scopes),
        )

    @staticmethod
    def _reused(session, secret: str) -> None:
        """A used code or token came back, so someone may have copied it. End it all."""
        if spent := _peek(session, "spent", secret):
            logger.warning(
                "a used sign-in token came back, so that sign-in was ended",
                token=spent.data["token_id"],
            )
            _revoke(session, spent.data["token_id"], "reuse")
            session.commit()

    @_in_thread
    def load_access_token(self, token: str) -> AccessToken | None:
        with Session(db.engine) as session:
            row = tokens.find(session, token)
            if row is None or row.kind != "oauth":
                return None
            return AccessToken(token=token, client_id=row.created_by, scopes=row.scopes)

    @_in_thread
    def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with Session(db.engine) as session:
            if isinstance(token, RefreshToken):
                data = _take(session, "refresh", token.token)
                token_id = data and data["token_id"]
            else:
                row = tokens.find(session, token.token)
                token_id = row and str(row.id)
            if token_id:
                _revoke(session, token_id, token.client_id)
            session.commit()


# ── The pages a person sees ───────────────────────────────────────────────────

_STYLE = """
body{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;
color:#1d1c1d;background:#fff}h1{font-size:1.4rem}li{margin:.3rem 0}
.where{padding:.8rem 1rem;background:#f4f4f4;border-radius:.4rem;word-break:break-word}
button{font:inherit;padding:.6rem 1.2rem;border-radius:.4rem;border:1px solid #888;
background:#fff;cursor:pointer;margin-right:.5rem}
button.yes{background:#4a154b;border-color:#4a154b;color:#fff}
"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang=en><meta charset=utf-8><title>{escape(title)}"
        f"</title><meta name=viewport content='width=device-width'><style>{_STYLE}"
        f"</style><h1>{escape(title)}</h1>{body}",
        status,
        headers={
            "Cache-Control": "no-store",
            # No form-action: browsers would apply it to the way back from Slack too.
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
            "base-uri 'none'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


def _sorry(message: str, status: int = 400) -> HTMLResponse:
    return _page("You were not signed in", f"<p>{escape(message)}</p>", status)


_STALE = "This link has expired or belongs to another browser. Start again in your app."


def _form_key(browser: str, login: str) -> str:
    """Proves that a form came from the page we showed in this very browser."""
    message = f"consent:{browser}:{login}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def _back_to_client(data: dict, **answer: str) -> RedirectResponse:
    params = data["params"]
    url = construct_redirect_uri(
        params["redirect_uri"], state=params["state"], iss=public_url(), **answer
    )
    return RedirectResponse(url, 303, headers={"Cache-Control": "no-store"})


def _ask(request: Request) -> Response:
    login = request.query_params.get("login", "")
    with Session(db.engine) as session:
        row = _peek(session, "login", login)
        if row is None or "browser" in row.data:
            return _sorry(_STALE)
        data = row.data
    browser = request.cookies.get(COOKIE) or secrets.token_urlsafe(32)
    name = escape(data["client_name"] or "An app that gave no name")
    where = escape(urlsplit(data["params"]["redirect_uri"]).netloc)
    wants = "".join(f"<li>{escape(policy.SCOPES[s])}</li>" for s in data["scopes"])
    page = _page(
        "Let this app use Incident Bot as you?",
        f"<div class=where><strong>{name}</strong><br>will be sent back to "
        f"<strong>{where}</strong></div><p>It could:</p><ul>{wants}</ul>"
        "<p>It only sees what you can see, and a person still has to approve what it "
        "wants to change. The name is what the app calls itself, so continue only if "
        "you just started this yourself.</p><form method=post>"
        f"<input type=hidden name=login value='{escape(login)}'>"
        f"<input type=hidden name=key value='{_form_key(browser, login)}'>"
        "<button class=yes name=answer value=yes>Continue with Slack</button>"
        "<button name=answer value=no>Cancel</button></form>",
    )
    page.set_cookie(
        COOKIE,
        browser,
        max_age=int(LOGIN_TIME.total_seconds()),
        secure=public_url().startswith("https://"),
        httponly=True,
        samesite="lax",
    )
    return page


def _answer(browser: str | None, form: dict[str, str]) -> Response:
    login = form.get("login", "")
    if not browser or not hmac.compare_digest(
        form.get("key", "").encode(), _form_key(browser, login).encode()
    ):
        return _sorry(_STALE)
    with Session(db.engine) as session:
        data = _take(session, "login", login)
        if data is None or "browser" in data:
            return _sorry(_STALE)
        if form.get("answer") != "yes":
            session.commit()
            return _back_to_client(data, error="access_denied")
        state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        data |= {"browser": tokens.hash_token(browser), "nonce": nonce}
        _put(session, "login", state, data, LOGIN_TIME)
        session.commit()
    query = {
        "response_type": "code",
        "client_id": settings.SLACK_CLIENT_ID,
        "scope": "openid",
        "redirect_uri": public_url(CALLBACK),
        "state": state,
        "nonce": nonce,
        "team": _team(),
    }
    return RedirectResponse(
        f"{SLACK}/openid/connect/authorize?{urlencode(query)}",
        303,
        headers={"Cache-Control": "no-store"},
    )


async def consent(request: Request) -> Response:
    if request.method != "POST":
        return await run_in_threadpool(_ask, request)
    form = {k: str(value) for k, value in (await request.form()).items()}
    return await run_in_threadpool(_answer, request.cookies.get(COOKIE), form)


def _team() -> str:
    from incidentbot.slack.client import identity

    return identity()["team_id"]


def _slack_user(code: str, nonce: str) -> str:
    """Ask Slack who signed in. Raises when anything about the answer is off."""
    answer = WebClient().openid_connect_token(
        client_id=settings.SLACK_CLIENT_ID,
        client_secret=settings.SLACK_CLIENT_SECRET,
        code=code,
        redirect_uri=public_url(CALLBACK),
    )
    # It came straight from Slack over TLS, which OpenID Connect accepts in place of
    # checking the signature. Everything else is checked.
    claims = jwt.decode(
        answer["id_token"],
        options={
            "verify_signature": False,
            "verify_aud": True,
            "verify_exp": True,
            "verify_iss": True,
            "require": ["aud", "exp", "iss", "nonce"],
        },
        audience=settings.SLACK_CLIENT_ID,
        issuer=SLACK,
        leeway=60,
    )
    if not hmac.compare_digest(str(claims["nonce"]).encode(), nonce.encode()):
        raise ValueError("the nonce is not ours")
    if claims.get(f"{SLACK}/team_id") != _team():
        raise ValueError("this person signed in to another workspace")
    return claims[f"{SLACK}/user_id"]


def _returned(request: Request) -> Response:
    sent, browser = request.query_params, request.cookies.get(COOKIE)
    with Session(db.engine) as session:
        data = _take(session, "login", sent.get("state", ""))
        mine = (
            data
            and browser
            and hmac.compare_digest(data.get("browser", ""), tokens.hash_token(browser))
        )
        if not mine:
            return _sorry(_STALE)  # not committed, so its owner can still finish
        session.commit()
    if "code" not in sent:
        return _back_to_client(data, error="access_denied")
    try:
        user_id = _slack_user(sent["code"], data["nonce"])
    except Exception as error:
        logger.warning("a sign-in with Slack was refused", error=str(error))
        return _sorry("Slack did not confirm who you are in this workspace.", 403)

    with Session(db.engine) as session:
        level = access.level_of(session, user_id)
        allowed = set(policy.SCOPES)
        if level < Level.MANAGER:
            allowed = {policy.REPORT} if level is Level.REPORTER else set()
        scopes = [s for s in data["scopes"] if s in allowed]
        if not scopes:
            return _sorry(
                "You do not have access to incidents. An owner of Incident Bot can "
                "give it to you.",
                403,
            )
        person = directory.current().person(user_id)
        code = secrets.token_urlsafe(32)
        kept = {k: data[k] for k in ("client_id", "client_name", "params")}
        kept |= {"scopes": scopes, "user_id": user_id, "user_name": person.name}
        _put(session, "code", code, kept, CODE_TIME)
        session.commit()
    return _back_to_client(data, code=code)


async def returned(request: Request) -> Response:
    return await run_in_threadpool(_returned, request)


# ── Putting it together ───────────────────────────────────────────────────────


def _limited(app, reached: Callable[[str], bool]):
    async def run(scope, receive, send):
        client = scope.get("client")
        if scope["method"] != "OPTIONS" and reached(client[0] if client else ""):
            answer = JSONResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "Too many requests. Try again later.",
                },
                429,
                headers={"Retry-After": "60"},
            )
            await answer(scope, receive, send)
            return
        await app(scope, receive, send)

    return run


def mount(app) -> None:
    provider = Provider()
    scopes = list(policy.SCOPES)
    chosen = AuthSettings(
        issuer_url=public_url(),
        resource_server_url=public_url(MCP),
        # Every token this server knows was issued by it, for it.
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=scopes, default_scopes=scopes
        ),
        revocation_options=RevocationOptions(enabled=True),
    )
    metadata = build_metadata(
        chosen.issuer_url,
        None,
        chosen.client_registration_options,
        chosen.revocation_options,
    )
    metadata.authorization_response_iss_parameter_supported = True

    async def describe(request: Request) -> JSONResponse:
        return JSONResponse(
            metadata.model_dump(mode="json", exclude_none=True),
            headers={"Access-Control-Allow-Origin": "*"},
        )

    limits = {
        "/register": lambda who: (
            registrations.reached(who) or all_registrations.reached("")
        ),
        "/authorize": logins.reached,
    }
    # Ours comes first, because it also says that answers name their issuer.
    routes = [Route("/.well-known/oauth-authorization-server", describe)]
    for route in create_auth_routes(
        provider,
        chosen.issuer_url,
        client_registration_options=chosen.client_registration_options,
        revocation_options=chosen.revocation_options,
    ):
        if reached := limits.get(route.path):
            route.app = _limited(route.app, reached)
        routes.append(route)
    for path in (MCP, API):
        resource = AuthSettings(
            issuer_url=public_url(),
            resource_server_url=public_url(path),
            validate_token_resource=False,
        ).resource_server_url
        routes += create_protected_resource_routes(
            resource, [chosen.issuer_url], scopes, "Incident Bot"
        )
    routes += [
        Route(CONSENT, consent, methods=["GET", "POST"]),
        Route(CALLBACK, returned),
    ]
    app.router.routes.extend(routes)
