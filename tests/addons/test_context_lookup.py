import pytest

from incidentbot.addons import context_lookup
from incidentbot.core import commands as c
from incidentbot.core.service import execute
from tests.addons.samples import SAMPLES
from tests.chat.conftest import delivery_to
from tests.core.conftest import ALICE, OWNER

URL = "https://kb.example.com/search"
FOUND = {
    "results": [
        {
            "title": "Checkout was slow in May <!channel>",
            "url": "https://kb.example.com/1",
            "text": "The pool was too small.",
            "date": "2026-05-02",
        },
        {"title": "A trick", "url": "javascript:alert(1)", "text": "x" * 5000},
    ]
}


def allow():
    execute(c.ChangePreferences(changes={"context_lookup_enabled": True}), OWNER)


@pytest.fixture
def lookup(turn_on, requests_mock):
    turn_on({"context_lookup": {"url": URL}}, SAMPLES["context_lookup"][1])
    return requests_mock.post(URL, json=FOUND)


def test_nothing_is_asked_until_an_owner_turns_it_on(lookup, open_incident):
    open_incident()
    assert not lookup.called


def test_related_context_is_shown_as_a_lead(lookup, chat, open_incident):
    allow()
    incident = open_incident()
    asked = lookup.last_request
    assert asked.json() == {"query": "Checkout is slow. Checkout", "limit": 3}
    assert asked.headers["Authorization"] == "Bearer test"
    said = chat.said_in(incident.channel_id)[-1]
    assert "Nobody has checked this" in said
    link = "<https://kb.example.com/1|Checkout was slow in May &lt;!channel&gt;>"
    assert link in said
    assert "javascript" not in said
    assert len(said) < 2000


@pytest.mark.parametrize("kind", ["restricted", "is_security_incident"])
def test_private_incidents_are_never_looked_up(lookup, chat, open_incident, kind):
    allow()
    incident = open_incident(**{kind: True})
    look(incident)
    assert not lookup.called


def look(incident, query="pool"):
    command = c.RunAddonAction(
        incident_id=incident.id,
        addon="context_lookup",
        action="search",
        params={"query": query},
    )
    execute(command, ALICE)


def test_people_can_look_for_something_else(lookup, open_incident):
    allow()
    look(open_incident(), "connection pool")
    assert lookup.last_request.json()["query"] == "connection pool"


@pytest.mark.parametrize("answer", [{}, {"results": []}, {"results": 3}, [1]])
def test_strange_answers_are_ignored(
    lookup, chat, open_incident, requests_mock, answer
):
    allow()
    requests_mock.post(URL, json=answer)
    incident = open_incident()
    assert "related" not in "".join(chat.said_in(incident.channel_id))
    assert delivery_to("context_lookup").status == "done"


def test_a_failure_does_not_get_in_the_way(lookup, open_incident, requests_mock):
    allow()
    requests_mock.post(URL, status_code=500)
    assert open_incident().boilerplate_message_ts


# ── Over MCP ──────────────────────────────────────────────────────────────────


@pytest.fixture
def server(turn_on, monkeypatch):
    """A real MCP server, reached without a network."""
    from mcp import Client
    from mcp.server import MCPServer

    made = MCPServer("Knowledge base")
    asked = []

    @made.tool()
    def recall(query: str, scope: str = "all") -> dict:
        asked.append((query, scope))
        if query == "break":
            raise ValueError("no")
        return FOUND

    @made.tool()
    def plain(query: str) -> str:
        return "The pool was too small."

    monkeypatch.setattr(
        context_lookup.ContextLookup, "_connect", lambda self: Client(made)
    )

    def on(tool="recall", **section):
        section = {"type": "mcp", "url": "https://kb.example.com/mcp"} | section
        env = SAMPLES["context_lookup"][1]
        loaded = turn_on({"context_lookup": section | {"tool": tool}}, env)
        allow()
        return loaded.addons["context_lookup"], asked

    return on


def test_a_tool_on_an_mcp_server(server, chat, open_incident):
    addon, asked = server(arguments={"scope": "ops"})
    assert addon.check() == []
    incident = open_incident()
    assert asked == [("Checkout is slow. Checkout", "ops")]
    assert "Checkout was slow in May" in chat.said_in(incident.channel_id)[-1]


def test_a_tool_that_answers_in_plain_text(server, chat, open_incident):
    server("plain")
    incident = open_incident()
    assert "The pool was too small." in chat.said_in(incident.channel_id)[-1]


def test_a_missing_or_failing_tool(server, chat, open_incident):
    addon, _ = server("nothing")
    assert "no tool called nothing" in addon.check()[0].what
    server()
    incident = open_incident()
    look(incident, "break")
    assert "I could not look up" in chat.said_in(incident.channel_id)[-1]


def test_the_check_names_the_real_cause(turn_on, monkeypatch):
    section = {"type": "mcp", "url": "https://kb.example.com/mcp", "tool": "recall"}
    loaded = turn_on({"context_lookup": section}, SAMPLES["context_lookup"][1])
    what = loaded.addons["context_lookup"].check()[0].what
    assert "tests cannot reach" in what  # see conftest


def test_mcp_needs_a_tool(monkeypatch):
    from incidentbot.addons import registry

    monkeypatch.setenv("CONTEXT_LOOKUP_TOKEN", "test")
    loaded = registry.Registry()
    section = {"enabled": True, "type": "mcp", "url": "https://kb.example.com/mcp"}
    loaded.load({"context_lookup": section})
    assert "needs a tool" in loaded.problems["context_lookup"][0].what
