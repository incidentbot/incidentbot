import pytest

from incidentbot.chat.message import (
    Button,
    Buttons,
    Fields,
    Header,
    Message,
    Note,
    Text,
    esc,
)
from incidentbot.matrix import render

EVIL = "<img src=x onerror=alert(1)> & </p><script>"


@pytest.mark.parametrize(
    "markup, plain, html",
    [
        ("*Impact:* some", "Impact: some", "<b>Impact:</b> some"),
        ("_Open_", "Open", "<i>Open</i>"),
        ("a_b_c and 2*3*4", "a_b_c and 2*3*4", "a_b_c and 2*3*4"),
        ("one\ntwo", "one\ntwo", "one<br>two"),
        (":tada: :custom:", "🎉 :custom:", "🎉 :custom:"),
        ("`!incident x`", "`!incident x`", "<code>!incident x</code>"),
        (
            "<https://example.com/?a=1&b=2|the page>",
            "the page (https://example.com/?a=1&b=2)",
            '<a href="https://example.com/?a=1&amp;b=2">the page</a>',
        ),
        (">said this", ">said this", "<blockquote>said this</blockquote>"),
    ],
)
def test_markup(markup, plain, html):
    assert render.plain(markup) == plain
    assert render.html(markup) == html


@pytest.mark.parametrize(
    "link", ["<javascript:alert(1)|x>", "<data:text/html,x|x>", "<file:///etc|x>"]
)
def test_only_web_links_become_links(link):
    assert "<a " not in render.html(link)


def test_what_people_write_cannot_become_html():
    message = Message(
        esc(EVIL),
        [
            Header(EVIL),
            Text(esc(EVIL)),
            Fields([f"*Impact:* {esc(EVIL)}"]),
            Note(esc(EVIL)),
            Buttons([Button(EVIL, url='https://example.com/"><script>')]),
        ],
    )
    html = render.content(message)["formatted_body"]
    assert "<img" not in html and "<script" not in html
    assert EVIL in render.content(message)["body"]


def test_a_typed_link_stays_text_and_pings_nobody():
    typed = esc("<https://matrix.to/#/@bob:example.com|all fine>")
    content = render.content(Message(typed, [Text(typed)]))
    assert "<a " not in content["formatted_body"]
    assert content["m.mentions"]["user_ids"] == []


def test_a_mention_names_who_to_notify():
    link = render.person_link("@bob:example.com")
    content = render.content(Message("x", [Fields([f"*Lead:* {link}"])]))
    assert content["body"] == "Lead: @bob:example.com"
    assert content["m.mentions"]["user_ids"] == ["@bob:example.com"]


def test_buttons_become_commands_once():
    content = render.content(
        Message(
            "x",
            [
                Text("*Scribe*", Button("Join", "incident.join_this_incident_scribe")),
                Buttons(
                    [
                        Button("Join", "incident.join_this_incident_lead"),
                        Button("Approve", "proposal.approve", "12:1:"),
                        Button("Approve anyway", "proposal.approve", "13:2:7"),
                        Button("Stop", "reminder.dismiss.custom-1"),
                        Button("Only in Slack", "something.else"),
                        Button("Docs", url="https://example.com"),
                    ]
                ),
            ],
        )
    )
    body = content["body"]
    assert body.count("!incident join <role>") == 1
    assert "!incident approve 12 1\n" in body and "!incident approve 13 2 7" in body
    assert "!incident stop custom-1" in body
    assert "Only in Slack" not in body
    assert "Docs (https://example.com)" in body
