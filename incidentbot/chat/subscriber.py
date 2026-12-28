"""Keeps chat in step with the record."""

import re
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlmodel import Session

from incidentbot.chat import postmortem, views
from incidentbot.chat.message import Message, clip, esc
from incidentbot.chat.port import current
from incidentbot.configuration.settings import settings
from incidentbot.core import (
    access,
    extensions,
    preferences,
    proposals,
    provisioning,
    queries,
)
from incidentbot.core import commands as c
from incidentbot.core.actor import Actor
from incidentbot.core.handlers import title
from incidentbot.core.outbox import Delivery, Event, Permanent, Subscriber
from incidentbot.core.service import execute
from incidentbot.logging import logger
from incidentbot.models import database as db


# What to say in the incident's channel when something never went through.
_LOST = {
    "incident.update_posted": "The update was saved, but I could not post it to the "
    "digest channel.",
    "channel.export_requested": "I could not export this channel.",
    "channel.archive_requested": "I could not archive this channel.",
    "postmortem.requested": "I could not write the postmortem.",
}


def channel_name(incident: db.IncidentRecord, comms: bool = False) -> str:
    """inc-12-checkout-is-slow, with a date in it if the config asks for one."""
    words = re.sub(r"[^A-Za-z0-9\s]", "", incident.description).lower().split()
    parts = [settings.options.channel_name_prefix, str(incident.id)]
    if settings.options.channel_name_use_date_prefix:
        pattern = settings.options.channel_name_date_format
        for name, code in (("YYYY", "%Y"), ("MM", "%m"), ("DD", "%d")):
            pattern = pattern.replace(name, code)
        parts.append(local_time().strftime(pattern))
    # Slack allows 80 characters. Leave room for the suffix.
    name = "-".join(parts + words)[:74].strip("-")
    return f"{name}-comms" if comms else name


def local_time(moment: datetime | None = None) -> datetime:
    return (moment or datetime.now(UTC)).astimezone(ZoneInfo(settings.options.timezone))


def clock(moment: datetime | None = None) -> str:
    return local_time(moment).strftime("%Y-%m-%d %H:%M %Z")


def is_private(incident: db.IncidentRecord) -> bool:
    return bool(incident.restricted or incident.is_security_incident)


class ChatSubscriber(Subscriber):
    name = "chat"
    events = frozenset(
        {
            "access.changed",
            "incident.contacts_changed",
            "incident.details_changed",
            "incident.opened",
            "incident.role_assigned",
            "incident.role_removed",
            "incident.severity_changed",
            "incident.status_changed",
            "incident.timeline_added",
            "incident.update_posted",
            "incident.workaround_recorded",
            "postmortem.created",
            "proposal.created",
            "proposal.decided",
            "proposal.edited",
            "report.closed",
            "report.opened",
            "report.submitted",
        }
    )

    def handle(self, event: Event, delivery: Delivery) -> None:
        # incident.status_changed is handled by on_incident_status_changed.
        handler = getattr(self, "on_" + event.name.replace(".", "_"))
        with Session(db.engine, expire_on_commit=False) as session:
            incident = None
            if event.incident_id is not None:
                incident = session.get(db.IncidentRecord, event.incident_id)
                if incident is None:
                    return
                session.expunge(incident)
        handler(event, delivery, incident)

    def gave_up(self, event: Event) -> None:
        """Someone is told, because nothing in chat may vanish without a word."""
        with Session(db.engine, expire_on_commit=False) as session:
            if event.name == "incident.opened":
                provisioning.ready(event.incident_id)
            elif event.name in {"report.submitted", "proposal.created"}:
                people = access.owners(session)
                what = event.name.partition(".")[0]
                text = (
                    f":warning: A {what} is waiting, but I could not post it for "
                    "review. Open my Home tab to see it."
                )
                for person in sorted(people):
                    self._try(lambda p=person: current().tell(p, Message(text)))
            elif lost := _LOST.get(event.name):
                incident = session.get(db.IncidentRecord, event.incident_id)
                if incident and incident.channel_id:
                    text = Message(f":warning: {lost} The bot's logs say more.")
                    self._try(lambda: current().post(incident.channel_id, text))

    @staticmethod
    def _try(call) -> None:
        try:
            call()
        except Exception as error:
            logger.warning("a courtesy message failed", error=str(error))

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _digest(incident: db.IncidentRecord) -> tuple[str | None, Message | None]:
        """Where to announce an incident, and how much to say there."""
        if is_private(incident):
            return None, None
        channel = current().digest_channel()
        if channel is None:
            return None, None
        with Session(db.engine) as session:
            details = channel["private"] or (
                preferences.load(session).public_digest_details
            )
            url = queries.postmortem_url(session, incident.id)
        return channel["id"], views.digest(incident, details=details, postmortem=url)

    def _refresh_digest(self, delivery: Delivery, incident) -> None:
        if not incident.digest_message_ts:
            return
        with delivery.part("digest channel"):
            channel, message = self._digest(incident)
            if channel:
                delivery.step(
                    "digest",
                    lambda: current().edit(
                        channel, incident.digest_message_ts, message
                    ),
                    repeatable=True,
                )

    @staticmethod
    def _participants(incident) -> list[db.IncidentParticipant]:
        with Session(db.engine) as session:
            return queries.participants(session, Actor.system("chat"), incident.id)

    def _refresh_topic(self, delivery: Delivery, incident) -> None:
        if incident.channel_id:
            topic = views.topic(incident, self._participants(incident))
            delivery.attempt(
                "topic",
                lambda: current().set_topic(incident.channel_id, topic),
                repeatable=True,
            )

    def _refresh_details(self, delivery: Delivery, incident) -> None:
        ref = incident.boilerplate_message_ts
        if incident.channel_id and ref:
            card = views.details(incident, self._service(incident))
            delivery.attempt(
                "details",
                lambda: current().edit(incident.channel_id, ref, card),
                repeatable=True,
            )

    @staticmethod
    def _service(incident) -> db.ServiceProfile | None:
        if not incident.service_id:
            return None
        with Session(db.engine) as session:
            return session.get(db.ServiceProfile, incident.service_id)

    @staticmethod
    def _say(delivery: Delivery, incident, step: str, message: Message) -> str | None:
        if not incident.channel_id:
            return None
        return delivery.attempt(
            step, lambda: current().post(incident.channel_id, message)
        )

    @staticmethod
    def _tell(delivery: Delivery, step: str, user_id: str | None, text: str) -> None:
        if user_id:
            delivery.attempt(step, lambda: current().tell(user_id, Message(text)))

    @staticmethod
    def _proposal(session: Session, proposal: db.Proposal, incident) -> Message:
        subjects = queries.subjects(session, proposal)
        return views.proposal(proposal, incident, subjects)

    # ── Opening ───────────────────────────────────────────────────────────────

    def on_incident_opened(self, event, delivery, incident) -> None:
        chat = current()
        with Session(db.engine) as session:
            public = preferences.load(session).public_incident_channels
        private = is_private(incident) or not public

        # Nothing else is possible without the channel, so this one may raise.
        try:
            made = delivery.step(
                "channel",
                lambda: chat.create_channel(channel_name(incident), private),
                repeatable=True,
            )
        except Exception:
            if delivery.attempts:
                # The chat platform is down, not just slow. Paging cannot wait for it.
                provisioning.ready(incident.id)
            raise
        channel = made["id"]
        provisioning.record(
            incident.id,
            channel_id=channel,
            channel_name=made["name"],
            link=made["link"],
            has_private_channel=private,
        )
        incident.channel_id, incident.channel_name = channel, made["name"]
        incident.has_private_channel = private

        people = {event.actor.get("user_id"), event.payload.get("approved_by")} - {None}
        for user in sorted(people):
            delivery.attempt(f"invite {user}", lambda u=user: chat.invite(channel, [u]))
            delivery.attempt(
                f"admin {user}",
                lambda u=user: chat.make_admin(channel, u),
                repeatable=True,
            )

        # The channel's name gives away what a private incident is about.
        topic = incident.slug if is_private(incident) else made["name"]
        meeting = delivery.attempt(
            "meeting", lambda: extensions.current().meeting_link(topic)
        )
        incident.meeting_link = meeting or settings.options.meeting_link
        if incident.meeting_link:
            provisioning.record(incident.id, meeting_link=incident.meeting_link)

        with delivery.part("digest channel"):
            digest, message = self._digest(incident)
            if digest:
                ref = delivery.step("announce", lambda: chat.post(digest, message))
                if ref:
                    provisioning.record(incident.id, digest_message_ts=ref)

        self._refresh_topic(delivery, incident)
        service = self._service(incident)
        card = views.details(incident, service)
        if ref := self._say(delivery, incident, "card", card):
            provisioning.record(incident.id, boilerplate_message_ts=ref)
        if service:
            self._say(delivery, incident, "service", views.service_card(service))
        if questions := views.first_questions(incident):
            self._say(delivery, incident, "questions", questions)
        self._say(delivery, incident, "welcome", views.welcome(incident))
        if ref := self._say(
            delivery, incident, "roles", views.roles_panel(incident, [])
        ):
            provisioning.role_panel(channel, ref)
        if incident.is_security_incident:
            self._say(
                delivery,
                incident,
                "security",
                Message(
                    "This incident was flagged as a security incident and the channel "
                    "is private. You must invite other users to this channel manually."
                ),
            )
        if incident.meeting_link:
            self._share_meeting(delivery, incident)
        if incident.additional_comms_channel:
            self._comms_channel(delivery, incident)
        for number, extra in enumerate(
            settings.options.additional_welcome_messages or []
        ):
            ref = self._say(
                delivery, incident, f"extra {number}", Message(extra.message)
            )
            if ref and extra.pin:
                delivery.attempt(
                    f"pin extra {number}",
                    lambda r=ref: chat.pin(channel, r),
                    repeatable=True,
                )
        delivery.attempt("platform", lambda: chat.on_ready(incident), repeatable=True)
        provisioning.ready(incident.id)

    def _share_meeting(self, delivery, incident) -> None:
        link, channel = incident.meeting_link, incident.channel_id
        provider = "Zoom" if "zoom" in link.lower() else "Audio"
        delivery.attempt(
            "bookmark", lambda: current().bookmark(channel, f"{provider} Meeting", link)
        )
        if settings.options.pin_meeting_link_to_channel:
            text = Message(f"Join the meeting here: {link}")
            if ref := self._say(delivery, incident, "meeting link", text):
                delivery.attempt(
                    "pin meeting", lambda: current().pin(channel, ref), repeatable=True
                )

    def _comms_channel(self, delivery, incident) -> None:
        # As private as the incident: it is where the same people talk to others.
        made = delivery.attempt(
            "comms channel",
            lambda: current().create_channel(
                channel_name(incident, comms=True), incident.has_private_channel
            ),
        )
        if not made:
            return
        provisioning.record(
            incident.id,
            additional_comms_channel_id=made["id"],
            additional_comms_channel_link=made["link"],
        )
        if incident.created_by:
            delivery.attempt(
                "comms invite",
                lambda: current().invite(made["id"], [incident.created_by]),
            )
        text = Message(f"Dedicated communications channel/room: {made['link']}")
        if ref := self._say(delivery, incident, "comms link", text):
            delivery.attempt(
                "pin comms",
                lambda: current().pin(incident.channel_id, ref),
                repeatable=True,
            )

    # ── Changes ───────────────────────────────────────────────────────────────

    def on_incident_status_changed(self, event, delivery, incident) -> None:
        self._refresh_digest(delivery, incident)
        self._refresh_topic(delivery, incident)
        self._say(
            delivery, incident, "notice", views.status_changed(event.payload["to"])
        )
        if event.payload["final"]:
            with Session(db.engine) as session:
                url = queries.postmortem_url(session, incident.id)
            can_sync = extensions.current().postmortem_syncer() is not None
            self._say(
                delivery, incident, "resolved", views.resolved(incident, url, can_sync)
            )

    def on_incident_severity_changed(self, event, delivery, incident) -> None:
        self._refresh_digest(delivery, incident)
        self._say(
            delivery, incident, "notice", views.severity_changed(event.payload["to"])
        )
        self._refresh_topic(delivery, incident)

    def on_incident_details_changed(self, event, delivery, incident) -> None:
        self._refresh_digest(delivery, incident)
        self._refresh_details(delivery, incident)
        fields = event.payload["fields"]
        if "service_id" in fields and (service := self._service(incident)):
            self._say(delivery, incident, "service", views.service_card(service))
        named = " and ".join(f for f in fields if f != "service_id")
        if named:
            who = views.by_line(event.actor)
            self._say(
                delivery,
                incident,
                "notice",
                Message(f"The incident {named} was updated by {who}."),
            )

    def on_incident_contacts_changed(self, event, delivery, incident) -> None:
        self._refresh_details(delivery, incident)
        lines = "\n".join(views.contact_lines(incident.release_contacts))
        self._say(delivery, incident, "notice", Message(f"🔑 {lines}"))

    def on_incident_workaround_recorded(self, event, delivery, incident) -> None:
        self._refresh_details(delivery, incident)
        by = views.by_line(event.actor)
        self._say(delivery, incident, "notice", views.workaround_recorded(incident, by))

    def on_incident_timeline_added(self, event, delivery, incident) -> None:
        with Session(db.engine) as session:
            entry = session.get(db.IncidentEvent, uuid.UUID(event.payload["entry_id"]))
            if entry is None:
                return
            message = views.timeline_added(entry, clock(queries.happened_at(entry)))
        self._say(delivery, incident, "notice", message)

    def on_incident_role_assigned(self, event, delivery, incident) -> None:
        user, role = event.payload["user_id"], event.payload["role"]
        if incident.channel_id:
            channel = incident.channel_id
            delivery.attempt("invite", lambda: current().invite(channel, [user]))
        self._say(delivery, incident, "notice", views.role_changed(user, role, True))
        about = settings.roles[role].description if role in settings.roles else ""
        text = f"You have joined this incident as {title(role)}. {about}".strip()
        self._roles(event, delivery, incident, text)

    def on_incident_role_removed(self, event, delivery, incident) -> None:
        user, role = event.payload["user_id"], event.payload["role"]
        self._say(delivery, incident, "notice", views.role_changed(user, role, False))
        self._roles(event, delivery, incident, f"You are no longer {title(role)}.")

    def _roles(self, event, delivery, incident, text: str) -> None:
        channel = incident.channel_id
        if not channel:
            return
        user = event.payload["user_id"]
        # Fails for someone who just left. Their role is in the channel anyway.
        self._try(lambda: current().tell_in_channel(channel, user, text))
        if event.payload["lead"]:
            self._refresh_topic(delivery, incident)
        if ref := provisioning.role_panel(channel):
            panel = views.roles_panel(incident, self._participants(incident))
            delivery.attempt(
                "panel", lambda: current().edit(channel, ref, panel), repeatable=True
            )

    def on_incident_update_posted(self, event, delivery, incident) -> None:
        digest, _ = self._digest(incident)
        by = views.by_line(event.actor, event.payload.get("approved_by"))
        message = views.update(incident, event.payload, by, clock(event.created_at))
        if digest is None:
            # It was approved and saved, so it must not vanish without a word.
            self._say(
                delivery,
                incident,
                "nowhere",
                Message(
                    "The update was saved, but there is no digest channel to send it to. "
                    "An owner can choose one in the app's settings."
                ),
            )
            return
        thread = (
            incident.digest_message_ts if settings.options.updates_in_threads else None
        )
        ref = delivery.step(
            "update", lambda: current().post(digest, message, thread=thread)
        )
        if ref is None:
            unsure = "The update may not have been posted. Check the digest channel."
            self._say(delivery, incident, "unsure", Message(f":warning: {unsure}"))

    # ── On request ────────────────────────────────────────────────────────────

    def on_channel_export_requested(self, event, delivery, incident) -> None:
        name = f"{incident.channel_name} Chat Transcript"
        text = current().transcript(incident)
        delivery.step(
            "upload",
            lambda: current().upload(
                incident.channel_id,
                f"{name}.txt",
                name,
                text,
                "As requested, here is the chat transcript. Remember - while this is "
                "useful, it will likely need cultivation before being added to a "
                "postmortem.",
            ),
        )

    def on_channel_archive_requested(self, event, delivery, incident) -> None:
        if incident.channel_id:
            delivery.step(
                "archive",
                lambda: current().archive(incident.channel_id),
                repeatable=True,
            )

    def on_postmortem_requested(self, event, delivery, incident) -> None:
        """No add-on writes postmortems, so share one as a file."""
        with Session(db.engine) as session:
            if not delivery.steps and queries.postmortem_url(session, incident.id):
                return  # two people asked
        current().collect_pins(incident)
        with Session(db.engine) as session:
            text = postmortem.markdown(session, incident.id)
        url = delivery.step(
            "upload",
            lambda: current().upload(
                incident.channel_id,
                f"{incident.slug}-postmortem.md",
                f"{incident.slug.upper()} postmortem",
                text,
                "Here is a draft postmortem, built from the timeline.",
            ),
        )
        if url:
            execute(
                c.RecordPostmortem(incident_id=incident.id, url=url, provider="chat"),
                Actor.system("Incident Bot"),
            )

    def on_postmortem_created(self, event, delivery, incident) -> None:
        self._refresh_digest(delivery, incident)
        if event.payload["provider"] == "chat":
            return  # the file is already in the channel
        message = views.postmortem_created(event.payload["url"])
        if ref := self._say(delivery, incident, "notice", message):
            delivery.attempt(
                "pin",
                lambda: current().pin(incident.channel_id, ref),
                repeatable=True,
            )

    # ── Reports ───────────────────────────────────────────────────────────────

    @staticmethod
    def _review_channel() -> str | None:
        """The team's channel, unless anyone in the workspace could read along."""
        with Session(db.engine) as session:
            channel = preferences.load(session).review_channel
        if not channel:
            return None
        if current().is_private(channel):
            return channel
        logger.warning("the review channel is not private, so owners are told instead")
        return None

    def _to_reviewers(self, delivery, message: Message, *also: str | None):
        """Post where the team decides, or else to each owner in private."""
        if channel := self._review_channel():
            try:
                ref = delivery.step("review", lambda: current().post(channel, message))
                return channel, ref
            except Permanent as error:
                logger.warning("the review channel cannot be used", error=str(error))
        return self._to_owners(delivery, message, *also)

    @staticmethod
    def _to_owners(delivery, message: Message, *also: str | None):
        with Session(db.engine) as session:
            people = access.owners(session) | {a for a in also if a}
        for user in sorted(people):
            delivery.attempt(f"owner {user}", lambda u=user: current().tell(u, message))
        return None, None

    @staticmethod
    def _report_view(session: Session, report: db.Report) -> Message:
        service = report.service_id and session.get(
            db.ServiceProfile, report.service_id
        )
        incident = report.incident_id and session.get(
            db.IncidentRecord, report.incident_id
        )
        return views.report(
            report,
            service.name if service else None,
            incident.slug if incident and not is_private(incident) else None,
        )

    def on_report_submitted(self, event, delivery, incident) -> None:
        with Session(db.engine) as session:
            report = session.get(db.Report, event.payload["report_id"])
            channel, ref = self._to_reviewers(
                delivery, self._report_view(session, report)
            )
            if ref:
                report.message_channel, report.message_ts = channel, ref
                session.add(report)
                session.commit()

    def _report_done(self, event, delivery, text: str) -> None:
        with Session(db.engine) as session:
            report = session.get(db.Report, event.payload["report_id"])
            if report.message_ts:
                message = self._report_view(session, report)
                delivery.attempt(
                    "report",
                    lambda: current().edit(
                        report.message_channel, report.message_ts, message
                    ),
                    repeatable=True,
                )
            what = clip(" ".join(report.description.split()), 500)
            self._tell(
                delivery,
                "reporter",
                report.reporter_id,
                text.format(reply=esc(report.reply), what=esc(what)),
            )

    def on_report_opened(self, event, delivery, incident) -> None:
        self._report_done(
            event,
            delivery,
            "Thank you for your report. The team is working on it.\n>{what}",
        )

    def on_report_closed(self, event, delivery, incident) -> None:
        self._report_done(
            event,
            delivery,
            "The team looked at your report and closed it.\n>{what}\n*Reply:* {reply}",
        )

    # ── Proposals ─────────────────────────────────────────────────────────────

    def on_proposal_created(self, event, delivery, incident) -> None:
        with Session(db.engine) as session:
            proposal = session.get(db.Proposal, event.payload["proposal_id"])
            message = self._proposal(session, proposal, incident)
            if incident and incident.channel_id:
                channel = incident.channel_id
                ref = self._say(delivery, incident, "proposal", message)
            elif incident and is_private(incident):
                # No channel, and reviewers may not know the incident exists.
                self._to_person(delivery, proposal.proposed_by, message)
                return
            elif proposals.is_private(proposal):
                self._to_owners(delivery, message, proposal.proposed_by)
                return
            else:
                channel, ref = self._to_reviewers(
                    delivery, message, proposal.proposed_by
                )
            if ref:
                proposal.message_channel, proposal.message_ts = channel, ref
                session.add(proposal)
                session.commit()

    @staticmethod
    def _to_person(delivery, user_id: str | None, message: Message) -> None:
        if user_id:
            delivery.attempt("person", lambda: current().tell(user_id, message))

    def _refresh_proposal(self, event, delivery, incident) -> None:
        with Session(db.engine) as session:
            proposal = session.get(db.Proposal, event.payload["proposal_id"])
            message = self._proposal(session, proposal, incident)
        if proposal.message_ts:
            if incident is None and proposals.is_private(proposal):
                # An edit made it private after everyone there could read it.
                self._to_owners(delivery, message, proposal.proposed_by)
                message = Message("This proposal is now private. The owners have it.")
            delivery.attempt(
                "proposal",
                lambda: current().edit(
                    proposal.message_channel, proposal.message_ts, message
                ),
                repeatable=True,
            )

    on_proposal_decided = _refresh_proposal
    on_proposal_edited = _refresh_proposal

    # ── Access ────────────────────────────────────────────────────────────────

    def on_access_changed(self, event, delivery, incident) -> None:
        """Owners always hear when someone becomes, or stops being, an owner."""
        change, level = event.payload["change"], event.payload["level"]
        user = event.payload["subject_id"]
        if level == "owner":
            by = views.by_line(event.actor)
            verb = "is now" if change == "granted" else "is no longer"
            text = f"{views.mention(user)} {verb} an owner of Incident Bot ({by})."
            with Session(db.engine) as session:
                people = access.owners(session) | {user}
            for owner in sorted(people - {event.actor.get("user_id")}):
                self._tell(delivery, f"owner {owner}", owner, text)
