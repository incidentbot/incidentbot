"""Turns a v2 config into a v3 one, and says what it could not carry over."""

from pathlib import Path
from typing import Any

import yaml

Data = dict[str, Any]

# Settings that only v2 had.
_GONE = {
    "api": None,
    "integrations": None,
    "matrix": None,
    "jobs": {"update_slack_cache", "update_pagerduty_oc_data"},
    "options": {
        "include_private_channels",
        "skip_logs_for_user_agent",
        "slack_items_pagination_per_page",
    },
}


def leftovers(content: Any) -> list[str]:
    """Names of the v2 settings in a config, such as options.include_private_channels."""
    if not isinstance(content, dict):
        return []
    found = []
    for section, names in _GONE.items():
        if section not in content:
            continue
        if names is None:
            found.append(section)
        elif isinstance(content[section], dict):
            found += [f"{section}.{n}" for n in sorted(names & set(content[section]))]
    return found


def convert(old: Data) -> tuple[Data, list[str]]:
    """Return the v3 config, and notes for whoever runs the bot."""
    new = {k: v for k, v in old.items() if _GONE.get(k, ...) is not None}
    notes: list[str] = []
    for section, names in _GONE.items():
        if names and isinstance(new.get(section), dict):
            new[section] = {k: v for k, v in new[section].items() if k not in names}
            if not new[section]:
                del new[section]

    integrations = old.get("integrations") or {}
    atlassian = integrations.get("atlassian") or {}
    addons: Data = {}
    for name, section, change in (
        ("confluence", atlassian.get("confluence"), _confluence),
        ("jira", atlassian.get("jira"), _jira),
        ("statuspage", atlassian.get("statuspage"), _same),
        ("gitlab", integrations.get("gitlab"), _gitlab),
        ("pagerduty", integrations.get("pagerduty"), _same),
        ("phare", integrations.get("phare"), _same),
        ("zoom", integrations.get("zoom"), _zoom),
        ("matrix", old.get("matrix"), _matrix),
    ):
        if section:
            addons[name] = change(dict(_without_none(section)), notes)
    if "matrix" in addons and old.get("platform") != "matrix":
        # v2 ignored it on Slack. v3 would ask for its access token.
        addons["matrix"]["enabled"] = False
    if addons:
        new["addons"] = addons

    if "api" in old:
        notes.append(
            "The api section is gone. An owner turns the API on in the app, under "
            "Settings."
        )
    if (old.get("platform") or "slack") == "slack":
        notes.append(
            "Update your Slack app from manifest.yaml. SLACK_USER_TOKEN is no longer "
            "used, so you can remove it."
        )
    notes.append(
        "Incident channels are now private, and only people an owner picks can see "
        "incidents. Set OWNER_USER_IDS, or set up the bot from its App Home."
    )
    return new, notes


def _without_none(section: Data) -> Data:
    return {k: v for k, v in section.items() if v is not None}


def _same(section: Data, notes: list[str]) -> Data:
    return section


def _zoom(section: Data, notes: list[str]) -> Data:
    section.pop("auto_creating_meeting", None)  # v2 never read it
    return section


def _confluence(section: Data, notes: list[str]) -> Data:
    if section.get("auto_create_postmortem"):
        notes.append(_private_note("confluence", "write postmortems"))
    return section


def _private_note(addon: str, what: str) -> str:
    return (
        f"v2 let {addon} {what} for private and security incidents too. v3 does not, "
        f"unless you set addons.{addon}.include_private_incidents to true."
    )


def _pairs(mapping: Any, incident_key: str):
    """v2 read one way of writing these, and its sample file showed another."""
    for item in mapping or []:
        if incident_key in item:
            yield (
                item[incident_key],
                {k: v for k, v in item.items() if k != incident_key},
            )
        else:
            yield from ((name, value) for name, value in item.items())


def _jira(section: Data, notes: list[str]) -> Data:
    section["status_mapping"] = [
        {
            "incident_status": status,
            "jira_status": to["jira_status"] if isinstance(to, dict) else to,
        }
        for status, to in _pairs(section.get("status_mapping"), "incident_status")
    ]
    if section.get("auto_create_issue"):
        notes.append(_private_note("jira", "create issues"))
    return section


def _gitlab(section: Data, notes: list[str]) -> Data:
    if section.pop("priorities", None):
        notes.append("GitLab priorities are left out, because v2 never used them.")
    statuses = []
    for status, to in _pairs(section.get("status_mapping"), "incident_status"):
        entry: Data = {"incident_status": status}
        if not isinstance(to, dict):
            to = {"gitlab_labels": [to]}
        if labels := to.get("gitlab_labels"):
            entry["gitlab_labels"] = labels
        action = to.get("gitlab_status")
        if action in {"close", "reopen"}:
            entry["gitlab_status"] = action
        elif action:
            notes.append(
                f"GitLab status {action!r} for {status} is left out. GitLab only knows "
                "close and reopen."
            )
        statuses.append(entry)
    section["status_mapping"] = statuses
    severities = []
    for severity, to in _pairs(section.get("severity_mapping"), "incident_severity"):
        to = dict(to) if isinstance(to, dict) else {"gitlab_severity": to}
        if to.get("gitlab_severity"):
            to["gitlab_severity"] = str(to["gitlab_severity"]).upper()
        severities.append({"incident_severity": severity, **_without_none(to)})
    section["severity_mapping"] = severities
    if section.get("security_labels"):
        # These only make sense if security incidents get an issue at all.
        section["include_private_incidents"] = True
    elif section.get("auto_create_incident") or section.get("auto_create_postmortem"):
        notes.append(_private_note("gitlab", "create issues and postmortems"))
    return section


def _matrix(section: Data, notes: list[str]) -> Data:
    section["enabled"] = True
    if section.pop("access_token", None):
        notes.append(
            "The Matrix access token is not copied, because v3 keeps secrets out of "
            "the config. Put it in MATRIX_ACCESS_TOKEN."
        )
    return section


def convert_file(source: Path, target: Path) -> list[str]:
    """Write the new config next to the old one, which stays as it is."""
    old = yaml.safe_load(source.read_text()) or {}
    if not isinstance(old, dict):
        raise ValueError(f"{source} is not a config file")
    if not leftovers(old):
        return [f"{source} has nothing in it that only v2 used. No file was written."]
    new, notes = convert(old)
    if target.exists():
        raise FileExistsError(f"{target} already exists")
    header = f"# Converted from {source.name}. Comments were not carried over.\n"
    target.write_text(header + yaml.safe_dump(new, sort_keys=False, allow_unicode=True))
    return [f"Wrote {target}. {source} was not changed.", *notes]
