"""
Asks a knowledge base what it knows when an incident opens, and shows it as a lead.

The other system is either a web address that takes a query (``type: http``), or a tool
on an MCP server (``type: mcp``). The bot has no model of its own: it passes the
incident's description on and shows what comes back, marked as not checked.

Nothing is asked until an owner turns this on in the app. Private and security
incidents are never looked up.
"""

import asyncio
import json
from typing import Any, Literal
from urllib.parse import urlparse

import requests
from pydantic import Field as Setting
from pydantic import field_validator, model_validator

from incidentbot.addons.base import (
    TIMEOUT,
    Action,
    Addon,
    AddonConfig,
    Field,
    Problem,
    Permissions,
    calling,
    is_private,
    variable,
)
from incidentbot.addons.webhooks import must_be_safe
from incidentbot.chat.message import Header, Message, Note, Text, clip, esc
from incidentbot.core import preferences
from incidentbot.core.outbox import Permanent
from incidentbot.logging import logger

UNCHECKED = "Possibly related. Nobody has checked this."


class Config(AddonConfig):
    type: Literal["http", "mcp"] = "http"
    url: str
    # The environment variable that holds the token. It decides what can turn up here,
    # so use one that sees only what everyone who manages incidents may see.
    token_env: str = "CONTEXT_LOOKUP_TOKEN"
    limit: int = Setting(default=3, ge=1, le=10)
    # For MCP: the tool, the name of its search argument, and any fixed ones.
    tool: str | None = None
    query_argument: str = "query"
    arguments: dict[str, Any] = {}
    permissions: Permissions | None = None

    _safe = field_validator("url")(must_be_safe)

    @model_validator(mode="after")
    def _names_a_tool(self) -> "Config":
        if self.type == "mcp" and not self.tool:
            raise ValueError("type mcp needs a tool")
        return self


def _first(item: dict, *names: str) -> str | None:
    return next((str(item[n]) for n in names if item.get(n)), None)


def _link(url: str | None, label: str) -> str:
    """A link, unless the address is not one or would break the markup."""
    label = esc(clip(" ".join(label.split()), 150)).replace("|", "¦")
    safe = url and urlparse(url).scheme in {"http", "https"}
    if not safe or any(c in url for c in "<>| \n"):
        return f"*{label}*"
    return f"<{esc(url)}|{label}>"


class ContextLookup(Addon):
    name = "context_lookup"
    title = "Context lookup"
    events = frozenset({"incident.ready"})

    def missing(self) -> list[str]:
        name = self.config.token_env
        return [] if variable(name) else [name]

    def check(self) -> list[Problem]:
        try:
            if self.config.type == "mcp":
                asyncio.run(self._tool_exists())
            else:
                self._search("incidentbot check")
        except Exception as error:
            return [
                Problem(
                    f"Could not look up context at {self.config.url}: {_reason(error)}",
                    f"Check addons.context_lookup and {self.config.token_env}.",
                )
            ]
        return []

    def actions(self) -> list[Action]:
        return [
            Action(
                "search",
                "Look Up Context",
                "look up related context",
                run=lambda incident, params, by, delivery: self._look(
                    incident, params["query"], delivery, asked=True
                ),
                form=lambda incident: [
                    Field(
                        "query",
                        "What to look for",
                        initial=incident and incident.description,
                    )
                ],
                offered=self._allowed,
            )
        ]

    @staticmethod
    def _allowed(incident) -> bool:
        return not is_private(incident) and preferences.load().context_lookup_enabled

    def on_incident_ready(self, event, incident, delivery) -> None:
        parts = [incident.description, incident.components]
        query = clip(". ".join(p.strip() for p in parts if p), 500)
        self._look(incident, query, delivery, asked=False)

    def _look(self, incident, query: str, delivery, *, asked: bool) -> None:
        if not self._allowed(incident):
            if asked:
                raise Permanent("context lookup is off, or the incident is private")
            return
        found = delivery.step("search", lambda: self._search(query), repeatable=True)
        if not found:
            if asked:
                self.say(delivery, incident, "said", Message("Nothing related found."))
            return
        parts = [Header("🔎 Possibly related")]
        for item in found:
            date = f" · {esc(item['date'])}" if item["date"] else ""
            title = _link(item["url"], item["title"]) if item["title"] else ""
            text = esc(clip(item["text"], 600)) if item["text"] else ""
            parts.append(Text("\n".join(p for p in (title + date, text) if p)))
        parts.append(Note(UNCHECKED))
        self.say(delivery, incident, "said", Message(UNCHECKED, parts))

    # ── Asking ────────────────────────────────────────────────────────────────

    def _search(self, query: str) -> list[dict[str, str | None]]:
        with calling(self.title):
            if self.config.type == "mcp":
                answer = asyncio.run(self._call_tool(query))
            else:
                answer = self._post(query)
        return self._results(answer)

    def _post(self, query: str) -> Any:
        answer = requests.post(
            self.config.url,
            json={"query": query, "limit": self.config.limit},
            headers={"Authorization": f"Bearer {variable(self.config.token_env)}"},
            timeout=TIMEOUT,
            allow_redirects=False,
        )
        if answer.is_redirect:
            raise requests.HTTPError("it answered with a redirect", response=answer)
        answer.raise_for_status()
        return answer.json()

    def _connect(self):
        from mcp import Client
        from mcp.client.streamable_http import (
            create_mcp_http_client,
            streamable_http_client,
        )

        token = variable(self.config.token_env)
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
        http.follow_redirects = False
        return Client(streamable_http_client(self.config.url, http_client=http))

    async def _tool_exists(self) -> None:
        async with asyncio.timeout(sum(TIMEOUT)), self._connect() as client:
            names = [tool.name for tool in (await client.list_tools()).tools]
        if self.config.tool not in names:
            raise Permanent(f"it has no tool called {self.config.tool}")

    async def _call_tool(self, query: str) -> Any:
        arguments = self.config.arguments | {self.config.query_argument: query}
        async with asyncio.timeout(sum(TIMEOUT)), self._connect() as client:
            answer = await client.call_tool(self.config.tool, arguments)
        text = "\n".join(c.text for c in answer.content if c.type == "text")
        if answer.is_error:
            raise Permanent(f"the tool failed: {clip(text, 300)}")
        if answer.structured_content:
            return answer.structured_content
        try:
            return json.loads(text)
        except ValueError:
            return {"results": [{"text": text}]}

    def _results(self, answer: Any) -> list[dict[str, str | None]]:
        """Accept the common names for the same few things, and drop the rest."""
        items = answer
        if isinstance(answer, dict):
            keys = ("results", "items", "result")
            items = next((answer[k] for k in keys if answer.get(k)), [])
        if isinstance(items, str):  # how MCP wraps a tool that returns text
            items = [{"text": items}]
        if not isinstance(items, list):
            logger.warning("context lookup answered in a form this does not know")
            return []
        found = []
        for item in items[: self.config.limit]:
            if not isinstance(item, dict):
                continue
            result = {
                "title": _first(item, "title", "name"),
                "url": _first(item, "url", "link"),
                "text": _first(item, "text", "snippet", "summary", "content"),
                "date": _first(item, "date", "updated_at", "created_at"),
            }
            if result["title"] or result["text"]:
                found.append(result)
        return found


def _reason(error: BaseException) -> str:
    """The first real error inside the groups that async code wraps them in."""
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return str(error) or type(error).__name__


def addon(section: dict) -> ContextLookup:
    return ContextLookup(Config(**section))
