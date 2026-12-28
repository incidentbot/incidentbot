import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from sqlmodel import Session

from incidentbot import startup
from incidentbot.api.main import create_app
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import tokens
from incidentbot.core.policy import SCOPES
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.core.conftest import (  # noqa: F401
    OWNER,
    engine,
    open_incident,
    people,
    recorder,
    session,
    workspace,
)

BASE = "https://bot.example.com"


def turn(**changes) -> None:
    execute(c.ChangePreferences(changes=changes), OWNER)


@pytest.fixture
def configure(monkeypatch):
    def configure(**values):
        for name, value in values.items():
            monkeypatch.setattr(settings, name, value)

    configure(PUBLIC_URL=None, SLACK_CLIENT_ID=None, SLACK_CLIENT_SECRET=None)
    configure(CORS_ORIGINS="", ENABLE_API_DOCS=False)
    return configure


@pytest.fixture
def token(workspace):  # noqa: F811
    """Make a token that acts for someone."""

    def make(user="U0ALICE", scopes=tuple(SCOPES), lifetime=timedelta(days=1)) -> str:
        with Session(db.engine) as opened:
            made, _ = tokens.issue(
                opened,
                kind="personal",
                client_name="Sample client",
                user_id=user,
                user_name=workspace.people[user].name,
                created_by=user,
                scopes=list(scopes),
                lifetime=lifetime,
            )
            opened.commit()
        return made

    return make


@pytest.fixture
def web(workspace, configure):  # noqa: F811
    """The app, as somebody without a token sees it."""
    turn(api_enabled=True, mcp_enabled=True)
    return TestClient(create_app(), base_url=BASE, raise_server_exceptions=False)


@pytest.fixture
def api(web, token):
    """Call the API as a client that acts for someone."""

    def call(method, path, *, user="U0ALICE", scopes=tuple(SCOPES), **kwargs):
        headers = {"Authorization": f"Bearer {token(user, scopes)}"}
        headers |= kwargs.pop("headers", {})
        return web.request(method, f"/api/v3{path}", headers=headers, **kwargs)

    return call


@pytest.fixture
def tool(web, token, monkeypatch):
    """Call MCP tools with the SDK's own client, over HTTP."""
    monkeypatch.setattr(startup, "start", lambda: None)
    monkeypatch.setattr(startup, "stop", lambda: None)

    @asynccontextmanager
    async def connect(user, scopes):
        app = create_app()
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app),
                headers={"Authorization": f"Bearer {token(user, scopes)}"},
            ) as http,
            Client(
                streamable_http_client("http://localhost:3000/mcp", http_client=http)
            ) as client,
        ):
            yield client

    def call(name=None, *, user="U0ALICE", scopes=tuple(SCOPES), **arguments):
        async def run():
            async with connect(user, scopes) as client:
                if name is None:
                    return client.instructions, (await client.list_tools()).tools
                return await client.call_tool(name, arguments)

        result = asyncio.run(run())
        if name is None:
            return result
        text = result.content[0].text
        return text if result.is_error else json.loads(text)

    return call
