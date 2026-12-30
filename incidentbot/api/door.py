"""
Stands in front of the API, MCP and sign-in, before anything reads the request.

What an owner has not turned on does not seem to exist. Everything else needs a
token, and whoever holds one is a client acting for a person, never that person.
"""

import time
from collections import deque

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from incidentbot.api.errors import answer, not_found
from incidentbot.configuration.settings import settings
from incidentbot.core import preferences, tokens
from incidentbot.core.policy import SCOPES

API, MCP = "/api/v3", "/mcp"
DOCS = {f"{API}/docs", f"{API}/openapi.json"}
RESOURCE = "/.well-known/oauth-protected-resource"
SIGN_IN = (
    "/.well-known/oauth-authorization-server",
    "/authorize",
    "/oauth/",
    "/register",
    "/revoke",
    "/token",
)
MAX_BODY = 256 * 1024


class Limit:
    """At most so many times in so many seconds, for each key."""

    def __init__(self, times: int, seconds: float) -> None:
        self.times, self.seconds = times, seconds
        self._seen: dict[str, deque[float]] = {}

    def reached(self, key: str) -> bool:
        """Count one more, and say whether that is too many."""
        now = time.monotonic()
        if len(self._seen) > 10_000:
            self._seen.clear()
        seen = self._seen.setdefault(key, deque(maxlen=self.times + 1))
        while seen and now - seen[0] > self.seconds:
            seen.popleft()
        seen.append(now)
        return len(seen) > self.times


def public_url(path: str = "") -> str:
    return (settings.PUBLIC_URL or "").rstrip("/") + path


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


class Door:
    def __init__(self, app: ASGIApp, *, sign_in: bool = False) -> None:
        self.app = app
        self.sign_in = sign_in
        self.failures = Limit(100, 60)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        refusal = None
        via = self._via(path)
        if via or any(_under(path, p) for p in (*SIGN_IN, RESOURCE)):
            chosen = await run_in_threadpool(preferences.load)
            on = {"api": chosen.api_enabled, "mcp": chosen.mcp_enabled}
            if not (on[via] if via else any(on.values())):
                refusal = not_found()
            elif via and path not in DOCS:
                refusal = await self._identify(scope, via)
        if refusal is None:
            receive, refusal = await _read(scope, receive)
        await (refusal or self.app)(scope, receive, send)

    @staticmethod
    def _via(path: str) -> str | None:
        if _under(path, "/api"):
            return "api"
        return "mcp" if _under(path, MCP) else None

    async def _identify(self, scope: Scope, via: str):
        """Find out who is asking, or return the refusal."""
        kind, _, token = Headers(scope=scope).get("authorization", "").partition(" ")
        if kind.lower() != "bearer" or not token:
            return self._challenge("Send a token as Authorization: Bearer <token>.")
        actor = None
        if token.startswith(tokens.PREFIX):
            actor = await run_in_threadpool(tokens.actor_for, token, via)
        if actor is None:
            # Only bad tokens are slowed down. Many people can share an address, and
            # one of them must not be able to lock out the rest.
            client = scope.get("client")
            if self.failures.reached(client[0] if client else ""):
                return answer(
                    429,
                    "Too many wrong tokens. Try again in a minute.",
                    headers={"Retry-After": "60"},
                )
            return self._challenge(
                "This token does not work. It may have expired or been revoked.",
                'error="invalid_token"',
            )
        scope["actor"] = actor
        return None

    def _challenge(self, message: str, *details: str):
        parts = ['realm="incidentbot"', *details]
        if self.sign_in:
            where = public_url(RESOURCE + MCP)
            parts += [f'resource_metadata="{where}"', f'scope="{" ".join(SCOPES)}"']
        return answer(
            401, message, headers={"WWW-Authenticate": "Bearer " + ", ".join(parts)}
        )


async def _read(scope: Scope, receive: Receive):
    """Read a request's body, but not an endless one."""
    if scope["method"] in {"GET", "HEAD", "OPTIONS"}:
        return receive, None
    body, more = b"", True
    while more:
        message = await receive()
        if message["type"] != "http.request":
            return receive, None  # the caller left
        body += message.get("body", b"")
        more = message.get("more_body", False)
        if len(body) > MAX_BODY:
            return receive, answer(413, "That is too long.")
    sent = False

    async def again() -> Message:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return again, None
