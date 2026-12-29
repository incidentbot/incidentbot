"""Nobody gets in without permission, whatever they ask for."""

import pytest
from sqlmodel import Session

from incidentbot.core import access, policy, queries
from incidentbot.core import commands as c
from incidentbot.core.access import Level
from incidentbot.core.actor import Actor
from incidentbot.core.errors import CoreError, Denied, NotFound, Invalid
from incidentbot.core.policy import Client
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.core.conftest import ALICE, BOB, NOBODY, OWNER, client, person

EXAMPLES = {
    c.OpenIncident: {"description": "x", "components": "y"},
    c.SetStatus: {"status": "identified"},
    c.SetSeverity: {"severity": "sev1"},
    c.UpdateDetails: {"impact": "x"},
    c.AssignRole: {"role": "scribe", "user_id": "U0ALICE"},
    c.RemoveRole: {"role": "scribe", "user_id": "U0ALICE"},
    c.RecordWorkaround: {"text": "x"},
    c.SetReleaseContacts: {"release": "x"},
    c.PostUpdate: {"message": "x"},
    c.AddTimelineEntry: {"text": "x"},
    c.CaptureMessage: {"message_ts": "1.0", "text": "x"},
    c.SetCertainty: {"entry_id": "x", "certainty": "confirmed"},
    c.RemoveTimelineEntry: {"entry_id": "x"},
    c.CreatePostmortem: {},
    c.SyncPostmortem: {},
    c.RecordPostmortem: {"url": "https://example.com", "provider": "x"},
    c.SetReminder: {"message": "x", "minutes": 5},
    c.SnoozeReminder: {"key": "x", "minutes": 5},
    c.StopReminder: {"key": "x"},
    c.ExportChannel: {},
    c.ArchiveChannel: {},
    c.RunAddonAction: {"addon": "x", "action": "y"},
    c.SubmitReport: {"description": "x"},
    c.CloseReport: {"report_id": 1, "reply": "x"},
    c.ApproveProposal: {"proposal_id": 1},
    c.EditProposal: {"proposal_id": 1, "changes": {}},
    c.DiscardProposal: {"proposal_id": 1},
    c.ClaimOwnership: {},
    c.GrantAccess: {"subject_type": "user", "subject_id": "U0NOBODY", "level": "owner"},
    c.RevokeAccess: {
        "subject_type": "user",
        "subject_id": "U0ALICE",
        "level": "manager",
    },
    c.ChangePreferences: {"changes": {"api_enabled": True}},
    c.SaveService: {"name": "x"},
    c.DeleteService: {"service_id": 1},
    c.CreateToken: {"client_name": "x", "scopes": [policy.READ]},
    c.RevokeToken: {"token_id": "x"},
}


def make(kind, incident_id=1):
    fields = dict(EXAMPLES[kind])
    if issubclass(kind, c.IncidentCommand):
        fields["incident_id"] = incident_id
    return kind(**fields)


def test_every_command_has_a_rule_and_an_example():
    commands = {
        v
        for v in vars(c).values()
        if isinstance(v, type)
        and issubclass(v, c.Command)
        and v not in (c.Command, c.IncidentCommand)
    }
    assert commands == set(policy.RULES) == set(EXAMPLES)


@pytest.mark.parametrize("kind", EXAMPLES, ids=lambda k: k.__name__)
def test_people_without_access_are_refused(kind, workspace, open_incident):
    incident_id = open_incident()
    if policy.RULES[kind].level is Level.REPORTER:
        outsiders = ("U0GUEST", "U0EXT", "U0BOT", "U0GONE", "U0UNKNOWN")
    else:
        outsiders = ("U0NOBODY", "U0GUEST", "U0EXT", "U0BOT", "U0GONE", "U0UNKNOWN")
    for user in outsiders:
        for actor in (person(user), client(user)):
            with pytest.raises(Denied):
                execute(make(kind, incident_id), actor)


@pytest.mark.parametrize("kind", EXAMPLES, ids=lambda k: k.__name__)
def test_a_client_never_does_more_than_the_table_says(kind, workspace, open_incident):
    incident_id = open_incident()
    # Even when it acts for the owner.
    actor = client("U0OWNER")
    rule = policy.RULES[kind]
    if rule.client is Client.DENY:
        with pytest.raises(Denied):
            execute(make(kind, incident_id), actor)
        return
    try:
        result = execute(make(kind, incident_id), actor)
    except CoreError as error:
        # The example's IDs are made up. What matters is that nothing was done.
        assert not isinstance(error, Denied)
        return
    assert result.proposed == (rule.client is Client.PROPOSE)


def test_clients_may_only_note_and_report_without_approval():
    allowed = {k for k, r in policy.RULES.items() if r.client is Client.ALLOW}
    assert allowed == {c.AddTimelineEntry, c.SubmitReport}


@pytest.mark.parametrize("certainty", ["confirmed", "ruled_out"])
def test_only_a_person_can_say_that_a_finding_is_certain(
    certainty, workspace, open_incident, session
):
    at = {"incident_id": open_incident(), "kind": "finding"}
    bot = client("U0ALICE")
    assert not execute(c.AddTimelineEntry(**at, text="A bad index?"), bot).proposed

    sure = c.AddTimelineEntry(**at, text="It is the index", certainty=certainty)
    asked = execute(sure, bot)
    assert asked.proposed

    def found():
        session.expire_all()
        entries = queries.timeline(session, ALICE, at["incident_id"])
        return [(e.text, e.certainty) for e in entries if e.kind == "finding"]

    assert found() == [("A bad index?", "suspected")]
    number = int(asked.data["proposal_id"])
    execute(c.ApproveProposal(proposal_id=number), ALICE)
    assert found()[-1] == ("It is the index", certainty)
    # A person needs nobody's approval.
    assert not execute(sure, ALICE).proposed


def test_a_note_cannot_be_certain(workspace, open_incident):
    note = c.AddTimelineEntry(
        incident_id=open_incident(), text="x", certainty="confirmed"
    )
    for actor in (ALICE, client("U0ALICE")):
        with pytest.raises(Invalid, match="Only findings"):
            execute(note, actor)


@pytest.mark.parametrize("kind", EXAMPLES, ids=lambda k: k.__name__)
def test_a_client_without_scopes_can_do_nothing(kind, workspace, open_incident):
    with pytest.raises(Denied):
        execute(make(kind, open_incident()), client("U0OWNER", scopes=()))


def test_owner_commands_need_an_owner(workspace):
    for kind, rule in policy.RULES.items():
        if rule.level is Level.OWNER:
            with pytest.raises(Denied):
                execute(make(kind), ALICE) if kind is not c.RecordPostmortem else (
                    policy.decide(Session(db.engine), ALICE, make(kind))
                )


@pytest.mark.parametrize(
    "read",
    [
        queries.incidents,
        queries.reports,
        queries.pending_proposals,
        queries.services,
        queries.metrics,
        lambda s, a: queries.incident(s, a, 1),
        lambda s, a: queries.timeline(s, a, 1),
        lambda s, a: queries.participants(s, a, 1),
        lambda s, a: queries.reminders(s, a, 1),
        lambda s, a: queries.proposal(s, a, 1),
    ],
)
def test_reading_needs_access_and_scope(read, workspace, open_incident, session):
    open_incident()
    for actor in (
        NOBODY,
        client("U0NOBODY"),
        client("U0ALICE", scopes=[policy.WRITE]),
        person("U0GUEST"),
    ):
        with pytest.raises(Denied):
            read(session, actor)


def test_losing_access_takes_effect_at_once(workspace, open_incident):
    incident_id = open_incident()
    note = c.AddTimelineEntry(incident_id=incident_id, text="hello")
    execute(note, client("U0ALICE"))
    execute(
        c.RevokeAccess(subject_type="user", subject_id="U0ALICE", level="manager"),
        OWNER,
    )
    for actor in (ALICE, client("U0ALICE")):
        with pytest.raises(Denied):
            execute(note, actor)


def test_when_the_directory_is_down_nobody_gets_in(workspace, open_incident):
    incident_id = open_incident()
    workspace.broken = True
    for actor in (ALICE, OWNER, client("U0OWNER")):
        with pytest.raises(Denied):
            execute(c.SetSeverity(incident_id=incident_id, severity="sev1"), actor)


def test_groups_grant_access_but_not_to_guests(workspace, session):
    workspace.groups["S1"] = {"U0CAROL", "U0GUEST", "U0EXT"}
    execute(
        c.GrantAccess(subject_type="group", subject_id="S1", level="manager"), OWNER
    )
    assert access.level_of(session, "U0CAROL") is Level.MANAGER
    assert access.level_of(session, "U0GUEST") is Level.NONE
    assert access.level_of(session, "U0EXT") is Level.NONE

    execute(
        c.GrantAccess(subject_type="user", subject_id="U0GUEST", level="manager"), OWNER
    )
    assert access.level_of(session, "U0GUEST") is Level.MANAGER

    workspace.groups["S1"].remove("U0CAROL")
    assert access.level_of(session, "U0CAROL") is Level.REPORTER


def test_guests_can_report_only_if_an_owner_allows_it(workspace):
    report = c.SubmitReport(description="It broke")
    with pytest.raises(Denied):
        execute(report, person("U0GUEST"))
    execute(c.ChangePreferences(changes={"guests_can_report": True}), OWNER)
    execute(report, person("U0GUEST"))
    with pytest.raises(Denied):
        execute(report, person("U0EXT"))


# ── Private incidents ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("field", ["restricted", "is_security_incident"])
def test_private_incidents_are_hidden(field, workspace, open_incident, session):
    incident_id = open_incident(ALICE, **{field: True})

    assert queries.incidents(session, BOB).items == []
    assert queries.metrics(session, BOB).open == 0
    for call in (
        lambda: queries.incident(session, BOB, incident_id),
        lambda: queries.timeline(session, BOB, incident_id),
        lambda: execute(c.SetStatus(incident_id=incident_id, status="identified"), BOB),
        lambda: execute(
            c.AddTimelineEntry(incident_id=incident_id, text="x"), client("U0BOB")
        ),
    ):
        # The same answer as for an incident that does not exist.
        with pytest.raises(NotFound):
            call()

    for actor in (ALICE, OWNER, client("U0ALICE")):
        assert queries.incident(session, actor, incident_id).id == incident_id


def test_private_incidents_open_to_role_holders_and_channel_members(
    workspace, open_incident, session
):
    incident_id = open_incident(ALICE, restricted=True)
    execute(
        c.AssignRole(incident_id=incident_id, role="scribe", user_id="U0BOB"), ALICE
    )
    assert queries.incident(session, BOB, incident_id)
    execute(
        c.RemoveRole(incident_id=incident_id, role="scribe", user_id="U0BOB"), ALICE
    )
    session.expire_all()
    with pytest.raises(NotFound):
        queries.incident(session, BOB, incident_id)

    row = session.get(db.IncidentRecord, incident_id)
    row.channel_id = "C1"
    session.add(row)
    session.commit()
    workspace.channels["C1"] = {"U0BOB", "U0NOBODY"}
    assert queries.incident(session, BOB, incident_id)
    # Being in the channel is not enough without access to incidents.
    with pytest.raises(Denied):
        queries.incident(session, NOBODY, incident_id)


def test_proposals_on_private_incidents_are_hidden_too(
    workspace, open_incident, session
):
    incident_id = open_incident(ALICE, restricted=True)
    proposal = execute(
        c.SetStatus(incident_id=incident_id, status="resolved"), client("U0ALICE")
    ).data["proposal_id"]
    assert queries.pending_proposals(session, BOB) == []
    with pytest.raises(NotFound):
        execute(c.ApproveProposal(proposal_id=proposal), BOB)


# ── The first owner ───────────────────────────────────────────────────────────


def test_only_a_workspace_owner_can_claim_an_unowned_bot(engine, people, recorder):
    for user in ("U0ALICE", "U0GUEST", "U0EXT"):
        with pytest.raises(Denied):
            execute(c.ClaimOwnership(), person(user))
    with pytest.raises(Denied):
        execute(c.ClaimOwnership(), client("U0WSOWNER"))

    execute(c.ClaimOwnership(), person("U0WSOWNER"))
    with Session(engine) as session:
        assert access.owners(session) == {"U0WSOWNER"}


def test_nobody_can_claim_a_bot_that_has_an_owner(workspace):
    with pytest.raises(Denied, match="already has an owner"):
        execute(c.ClaimOwnership(), person("U0WSOWNER"))


def test_recovery_when_the_owner_leaves(engine, people, recorder, monkeypatch):
    from incidentbot.configuration.settings import settings

    execute(c.ClaimOwnership(), person("U0WSOWNER"))
    people.people["U0WSOWNER"] = people.people["U0GONE"]
    with pytest.raises(Denied):
        execute(c.ChangePreferences(changes={"api_enabled": True}), person("U0WSOWNER"))

    # Whoever deploys the bot can name a new owner.
    monkeypatch.setattr(settings, "OWNER_USER_IDS", " U0BOB , ")
    execute(c.ChangePreferences(changes={"api_enabled": True}), BOB)


def test_the_last_owner_cannot_be_removed(engine, people, recorder):
    execute(c.ClaimOwnership(), person("U0WSOWNER"))
    gone = c.RevokeAccess(subject_type="user", subject_id="U0WSOWNER", level="owner")
    with pytest.raises(Invalid, match="needs an owner"):
        execute(gone, person("U0WSOWNER"))
    execute(
        c.GrantAccess(subject_type="user", subject_id="U0ALICE", level="owner"),
        person("U0WSOWNER"),
    )
    execute(gone, person("U0WSOWNER"))
    with Session(engine) as session:
        assert access.owners(session) == {"U0ALICE"}


@pytest.mark.parametrize(
    "grant",
    [
        {"subject_type": "group", "subject_id": "S1", "level": "owner"},
        {"subject_type": "user", "subject_id": "U0EXT", "level": "manager"},
        {"subject_type": "user", "subject_id": "U0BOT", "level": "manager"},
        {"subject_type": "user", "subject_id": "U0GUEST", "level": "owner"},
        {"subject_type": "user", "subject_id": "U0UNKNOWN", "level": "manager"},
    ],
)
def test_some_grants_make_no_sense(grant, workspace):
    with pytest.raises(Invalid):
        execute(c.GrantAccess(**grant), OWNER)


def test_the_system_cannot_change_settings(workspace, open_incident):
    robot = Actor.system("Automation")
    with pytest.raises(Denied):
        execute(c.ChangePreferences(changes={"api_enabled": True}), robot)
    with pytest.raises(Denied):
        execute(c.SetStatus(incident_id=open_incident(), status="resolved"), robot)


def test_a_group_that_cannot_be_read_does_not_stop_reports(workspace, monkeypatch):
    grant = c.GrantAccess(subject_type="group", subject_id="S0GONE", level="manager")
    execute(grant, OWNER)

    def broken(group_id):
        raise RuntimeError("no_such_subteam")

    monkeypatch.setattr(workspace, "group_members", broken)
    assert execute(c.SubmitReport(description="Slow"), NOBODY).status == "done"
    with pytest.raises(Denied):
        execute(c.OpenIncident(description="Slow", components="Web"), NOBODY)
