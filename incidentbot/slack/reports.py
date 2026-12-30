"""Reporting a problem, which anyone in the workspace can do."""

from incidentbot.chat.message import esc
from incidentbot.core import commands as c
from incidentbot.core import queries
from incidentbot.core.access import Level
from incidentbot.core.errors import Conflict
from incidentbot.slack import forms
from incidentbot.slack.app import Interaction, action, notice, shortcut, view


def open_form(it: Interaction, text: str = "") -> None:
    blocks = [
        forms.text(
            "description",
            "What is wrong?",
            initial=text or None,
            placeholder="What did you see, and when did it start?",
            long=True,
            limit=3000,
        ),
        forms.text(
            "impact",
            "Who does it affect, and how badly?",
            long=True,
            optional=True,
            limit=1000,
        ),
    ]
    it.open(
        forms.modal("report.form", "Report a problem", blocks, submit="Send report")
    )


@action("report.form", level=Level.REPORTER)
def show_form(it: Interaction) -> None:
    open_form(it)


@shortcut("report_problem", level=Level.REPORTER)
def from_shortcut(it: Interaction) -> None:
    open_form(it)


@view("report.form", level=Level.REPORTER)
def submit(it: Interaction) -> dict:
    number = it.run(c.SubmitReport(**it.fields)).data["report_id"]
    return notice(
        "Thank you",
        f":white_check_mark: The team has your report (#{number}). I'll message you "
        "when they have looked at it.",
    )


def _undecided(it: Interaction):
    with it.session() as session:
        report = queries.report(session, it.actor, int(it.value))
    if report.status != "new":
        raise Conflict(f"This report was already {report.status}.")
    return report


@action("report.open_incident")
def open_incident(it: Interaction) -> None:
    from incidentbot.slack.incidents import declare_view

    it.open(declare_view(it, _undecided(it)))


@action("report.close")
def show_close(it: Interaction) -> None:
    report = _undecided(it)
    it.open(
        forms.modal(
            "report.close",
            "Close the report",
            [
                forms.words(f">{esc(report.description[:1000])}"),
                forms.text(
                    "reply",
                    "What should the reporter know?",
                    long=True,
                    limit=2000,
                    hint="Incident Bot sends them this.",
                ),
            ],
            submit="Close report",
            meta={"report": report.id},
        )
    )


@view("report.close")
def submit_close(it: Interaction) -> None:
    it.run(c.CloseReport(report_id=it.meta["report"], **it.fields))
